"""Download closed, official monthly spot archives and build a verified research dataset."""
from __future__ import annotations

import argparse
import calendar
import csv
import hashlib
import io
import json
import os
import re
import tempfile
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import astuple
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .market import FIELDS, INTERVALS, SYMBOLS, Candle, DataError, checked_series, parse_kline, verify_symbol

BASE = "https://data.binance.vision/data/spot/monthly/klines"
ROOT = Path(__file__).resolve().parents[3] / "artifacts" / "data"


def month_start(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m").replace(tzinfo=UTC)


def next_month(dt: datetime) -> datetime:
    return dt.replace(year=dt.year + (dt.month == 12), month=dt.month % 12 + 1)


def month_range(start: str, end: str) -> list[str]:
    first, last = month_start(start), month_start(end)
    if first > last or next_month(last) > datetime.now(UTC):
        raise DataError("range must consist of complete past months")
    months = []
    while first <= last:
        months.append(first.strftime("%Y-%m"))
        first = next_month(first)
    return months


def fetch(url: str, cap: int) -> bytes:
    request = Request(url, headers={"User-Agent": "ai-trading-agent-archive/1"})
    for attempt in range(3):
        try:
            with urlopen(request, timeout=20) as response:
                content = response.read(cap + 1)
            if len(content) > cap:
                raise DataError("archive exceeds size limit")
            return content
        except HTTPError as exc:
            if exc.code < 500 or attempt == 2:
                raise
            time.sleep(1 + attempt)
        except OSError:
            if attempt == 2:
                raise
            time.sleep(1 + attempt)
    raise RuntimeError("unreachable")


def atomic_bytes(destination: Path, content: bytes) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as temp:
        temp.write(content)
        name = temp.name
    try:
        os.replace(name, destination)
    finally:
        Path(name).unlink(missing_ok=True)


def load_month(symbol: str, interval: str, month: str, root: Path, *, offline: bool = False) -> tuple[list[Candle], dict]:
    verify_symbol(symbol)
    if interval not in INTERVALS or month != month_start(month).strftime("%Y-%m"):
        raise DataError("invalid archive identity")
    stem = f"{symbol}-{interval}-{month}"
    filename = stem + ".zip"
    url = f"{BASE}/{symbol}/{interval}/{filename}"
    raw_dir = root / "raw" / symbol / interval
    source, checksum = raw_dir / filename, raw_dir / (filename + ".CHECKSUM")
    if offline and (not checksum.is_file() or not source.is_file()):
        raise FileNotFoundError(f"offline archive missing: {filename}")
    if not checksum.exists():
        atomic_bytes(checksum, fetch(url + ".CHECKSUM", 1024))
    match = re.fullmatch(r"([0-9a-f]{64})\s+\*?([^\s]+)\s*", checksum.read_text("ascii"))
    if not match or match.group(2) != filename:
        raise DataError(f"invalid checksum record for {filename}")
    digest = match.group(1)
    payload = source.read_bytes() if source.exists() else fetch(url, 24_000_000)
    if hashlib.sha256(payload).hexdigest() != digest:
        raise DataError(f"SHA-256 mismatch for {filename}")
    if not source.exists():
        atomic_bytes(source, payload)
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        info = archive.getinfo(stem + ".csv")
        if info.file_size > 50_000_000 or len(archive.infolist()) != 1:
            raise DataError("unexpected archive layout")
        with archive.open(info) as raw:
            rows = csv.reader(io.TextIOWrapper(raw, encoding="ascii"))
            bars = checked_series(parse_kline(symbol, interval, row) for row in rows)
    first = month_start(month)
    expected_rows = calendar.monthrange(first.year, first.month)[1] * 86400 // INTERVALS[interval]
    if bars[0].ts != int(first.timestamp()) or len(bars) != expected_rows:
        raise DataError(f"incomplete month {stem}")
    return bars, {"url": url, "sha256": digest, "rows": len(bars)}


def aggregate(bars: list[Candle], interval: str) -> list[Candle]:
    source_secs = INTERVALS[bars[0].interval]
    target_secs = INTERVALS[interval]
    width, rem = divmod(target_secs, source_secs)
    if width < 1 or rem or len(bars) % width or bars[0].ts % target_secs:
        raise DataError("cannot build complete aligned target candles")
    result: list[Candle] = []
    for i in range(0, len(bars), width):
        group = bars[i:i + width]
        result.append(Candle(group[0].symbol, interval, group[0].ts, group[0].open,
                             max(x.high for x in group), min(x.low for x in group),
                             group[-1].close, sum(x.volume for x in group)))
    return checked_series(result)


def write_dataset(root: Path, bars: list[Candle], sources: list[dict], source_interval: str) -> None:
    first = bars[0]
    path = root / f"{first.symbol}-{first.interval}.csv"
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(FIELDS)
    writer.writerows(astuple(bar) for bar in bars)
    data = output.getvalue().encode("utf-8")
    manifest = {
        "venue": "Binance spot public archive", "symbol": first.symbol, "interval": first.interval,
        "source_interval": source_interval, "dataset": path.name, "sha256": hashlib.sha256(data).hexdigest(),
        "start_utc": datetime.fromtimestamp(first.ts, UTC).isoformat(),
        "end_exclusive_utc": datetime.fromtimestamp(bars[-1].ts + INTERVALS[first.interval], UTC).isoformat(),
        "rows": len(bars), "gaps": 0, "synthetic": False, "sources": sources,
    }
    atomic_bytes(path, data)
    atomic_bytes(path.with_suffix(".manifest.json"), json.dumps(manifest, indent=2).encode() + b"\n")
    print(path.name, len(bars), manifest["sha256"], flush=True)


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--start", required=True, help="first full UTC month YYYY-MM")
    cli.add_argument("--end", required=True, help="last full UTC month inclusive YYYY-MM")
    cli.add_argument("--interval", choices=INTERVALS, default="1h")
    cli.add_argument("--symbols", choices=SYMBOLS, nargs="+", default=SYMBOLS)
    cli.add_argument("--aggregate", choices=INTERVALS, nargs="*", default=[])
    cli.add_argument("--output", type=Path, default=ROOT)
    args = cli.parse_args()
    months = month_range(args.start, args.end)
    for symbol in args.symbols:
        all_bars, sources = [], []
        with ThreadPoolExecutor(max_workers=4) as workers:
            jobs = [workers.submit(load_month, symbol, args.interval, m, args.output) for m in months]
            for job in jobs:
                bars, provenance = job.result()
                all_bars.extend(bars)
                sources.append(provenance)
        checked_series(all_bars)
        write_dataset(args.output, all_bars, sources, args.interval)
        for target in args.aggregate:
            write_dataset(args.output, aggregate(all_bars, target), sources, args.interval)


if __name__ == "__main__":
    main()
