"""Verify local research CSVs, archive hashes and candle alignment without network access."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import re
from datetime import UTC, datetime
from pathlib import Path

from .archive import BASE, ROOT, aggregate
from .market import FIELDS, INTERVALS, SYMBOLS, Candle, DataError, checked_series, verify_symbol


def load_csv(path: Path, symbol: str, interval: str) -> list[Candle]:
    with path.open(encoding="ascii", newline="") as stream:
        reader = csv.DictReader(stream)
        if tuple(reader.fieldnames or ()) != FIELDS:
            raise DataError("unexpected CSV header")
        bars = checked_series(Candle(row["symbol"], row["interval"], int(row["ts"]),
                                     *(float(row[k]) for k in FIELDS[3:])) for row in reader)
    if (bars[0].symbol, bars[0].interval) != (symbol, interval):
        raise DataError("dataset identity mismatch")
    return bars


def verify_dataset(root: Path, symbol: str, interval: str) -> list[Candle]:
    verify_symbol(symbol)
    if interval not in INTERVALS:
        raise DataError("unsupported dataset interval")
    path = root / f"{symbol}-{interval}.csv"
    manifest = json.loads(path.with_suffix(".manifest.json").read_text(encoding="ascii"))
    if (manifest["symbol"], manifest["interval"], manifest["dataset"]) != (symbol, interval, path.name):
        raise DataError("manifest identity mismatch")
    if hashlib.sha256(path.read_bytes()).hexdigest() != manifest["sha256"]:
        raise DataError(f"CSV SHA-256 mismatch {path.name}")
    source_interval = manifest["source_interval"]
    if source_interval not in INTERVALS or not manifest["sources"]:
        raise DataError("invalid source metadata")
    source_months = []
    for source in manifest["sources"]:
        name = source["url"].split("/")[-1]
        match = re.fullmatch(rf"{symbol}-{source_interval}-(\d{{4}}-(?:0[1-9]|1[0-2]))\.zip", name)
        if not match or source["url"] != f"{BASE}/{symbol}/{source_interval}/{name}":
            raise DataError("noncanonical archive URL")
        source_months.append(match[1])
        raw = root / "raw" / symbol / source_interval / name
        with raw.open("rb") as archive:
            digest = hashlib.file_digest(archive, "sha256").hexdigest()
        checksum = raw.with_suffix(".zip.CHECKSUM").read_text(encoding="ascii").split()
        if (len(checksum) != 2 or checksum[1].lstrip("*") != name or
                digest != checksum[0] or digest != source["sha256"]):
            raise DataError(f"archive checksum mismatch {name}")
    bars = load_csv(path, symbol, interval)
    first = datetime.fromtimestamp(bars[0].ts, UTC)
    end = datetime.fromtimestamp(bars[-1].ts + INTERVALS[interval], UTC)
    expected = list(dict.fromkeys(datetime.fromtimestamp(b.ts, UTC).strftime("%Y-%m") for b in bars))
    if (len(bars) != manifest["rows"] or manifest["synthetic"] is not False or
            first != datetime.fromisoformat(manifest["start_utc"]) or
            end != datetime.fromisoformat(manifest["end_exclusive_utc"]) or source_months != expected):
        raise DataError("invalid manifest count, source range or period")
    return bars


def compare_aggregates(fine: list[Candle], coarse: list[Candle]) -> None:
    combined = aggregate(fine, coarse[0].interval)
    if len(combined) != len(coarse):
        raise DataError("independent timeframes cover different periods")
    for a, b in zip(combined, coarse, strict=True):
        if ((a.ts, a.open, a.high, a.low, a.close) != (b.ts, b.open, b.high, b.low, b.close)
                or not math.isclose(a.volume, b.volume, rel_tol=1e-12, abs_tol=1e-8)):
            raise DataError(f"aggregation mismatch {b.symbol} {b.interval} {b.ts}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    for symbol in SYMBOLS:
        datasets = {i: verify_dataset(args.root, symbol, i) for i in ("15m", "1h", "4h")}
        compare_aggregates(datasets["15m"], datasets["1h"])
        compare_aggregates(datasets["1h"], datasets["4h"])
        print(symbol, {i: len(bars) for i, bars in datasets.items()}, "hashes, quality and aggregation OK")


if __name__ == "__main__":
    main()
