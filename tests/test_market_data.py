"""Synthetic public-market protocol fixtures. These are never used by application providers."""
import io
import json
import unittest
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.message import Message
from email.utils import format_datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from backend.app.data.archive import aggregate, month_range, write_dataset
from backend.app.data.market import (
    Candle, DataError, MarketUnavailable, PublicMarket, Quote, RateLimited, checked_series,
    parse_kline, verify_quote,
)
from backend.app.data.stream import closed_candles, closed_event, repair_gap
from backend.app.data.verify import compare_aggregates, verify_dataset


T0 = 1704067200
BAR = Candle("BTCUSDT", "1h", T0, 100, 101, 99, 100, 10)


def raw(ts, duration=3600, scale=1000):
    return [ts * scale, "100", "101", "99", "100", "10", (ts + duration) * scale - 1]


def stream_event(ts, closed=True):
    kline = dict(zip(("t", "o", "h", "l", "c", "v", "T"), raw(ts), strict=True))
    kline.update(s="BTCUSDT", i="1h", x=closed)
    return json.dumps({"e": "kline", "s": "BTCUSDT", "E": (ts + 3600) * 1000, "k": kline})


class MarketQuality(unittest.TestCase):
    def test_ohlc_empty_corrupt_and_gap_rejected(self):
        for case in ([], [replace(BAR, high=98)], [replace(BAR, open=float("nan"))],
                     [replace(BAR, volume=-1)], [replace(BAR, ts=BAR.ts + 1)],
                     [BAR, replace(BAR, ts=BAR.ts + 7200)], [BAR, replace(BAR, close=99.5)],
                     [BAR, replace(BAR, symbol="ETHUSDT", ts=BAR.ts + 3600)]):
            with self.subTest(case=case), self.assertRaises(DataError):
                checked_series(case)

    def test_duplicates_deduped(self):
        self.assertEqual(checked_series([BAR, BAR, replace(BAR, ts=T0 + 3600)]),
                         [BAR, replace(BAR, ts=T0 + 3600)])

    def test_raw_time_precision_and_boundaries(self):
        for scale in (1000, 1_000_000):
            self.assertEqual(parse_kline("BTCUSDT", "1h", raw(T0, scale=scale)), BAR)
        row = raw(T0)
        row[6] += 1
        for bad in (row, [], ["x"]):
            with self.subTest(bad=bad), self.assertRaises(DataError):
                parse_kline("BTCUSDT", "1h", bad)

    def test_book_rejects_invalid_or_crossed(self):
        quote = Quote("BTCUSDT", 100, 101, 1, 2, T0)
        verify_quote(quote)
        for bad in (replace(quote, ask=99), replace(quote, bid_qty=0),
                    replace(quote, ask_qty=float("inf"))):
            with self.assertRaises(DataError):
                verify_quote(bad)

    def test_aggregate_is_aligned_and_complete(self):
        fine = [replace(BAR, interval="15m", ts=T0 + i*900, volume=2.5) for i in range(4)]
        self.assertEqual(aggregate(fine, "1h"), [BAR])
        compare_aggregates(fine, [BAR])
        with self.assertRaises(DataError):
            compare_aggregates(fine, [replace(BAR, high=101.5)])
        with self.assertRaises(DataError):
            aggregate(fine[:-1], "1h")

    def test_partial_months_refused(self):
        self.assertEqual(month_range("2024-12", "2025-01"), ["2024-12", "2025-01"])
        with self.assertRaises(DataError):
            month_range("2030-01", "2030-02")

    def test_archive_manifest_enforces_filename_scheme(self):
        with TemporaryDirectory() as location:
            folder = Path(location)
            source = {"url": "https://data.binance.vision/data/spot/monthly/klines/BTCUSDT/1h/wrong.zip",
                      "sha256": "0" * 64, "rows": 1}
            write_dataset(folder, [BAR], [source], "1h")
            with self.assertRaisesRegex(DataError, "noncanonical archive URL"):
                verify_dataset(folder, "BTCUSDT", "1h")


class PublicRest(unittest.TestCase):
    def setUp(self):
        self.market = PublicMarket(min_request_interval=0)

    def test_unfinished_candle_excluded(self):
        with patch.object(self.market, "_request", return_value=[raw(T0), raw(T0 + 3600)]), \
                patch("backend.app.data.market.time.time", return_value=T0 + 3700):
            self.assertEqual(self.market.candles("BTCUSDT", "1h", 1), [BAR])

    def test_stale_candles_refused(self):
        with patch.object(self.market, "_request", return_value=[raw(T0)]), \
                patch("backend.app.data.market.time.time", return_value=T0 + 100000):
            with self.assertRaises(DataError):
                self.market.candles("BTCUSDT", "1h", 1)

    def test_invalid_request_does_not_go_to_venue(self):
        with patch.object(self.market, "_request") as request:
            for args in [("XXX", "1h", 10), ("BTCUSDT", "25m", 1), ("BTCUSDT", "1h", 0)]:
                with self.assertRaises(DataError):
                    self.market.candles(*args)
            request.assert_not_called()

    def test_cached_quote_and_mismatched_symbol_refused(self):
        response = io.BytesIO(b"{}")
        response.headers = {"Date": format_datetime(datetime.now(UTC) - timedelta(seconds=30))}
        with patch("backend.app.data.market.urlopen", return_value=response), self.assertRaises(DataError):
            self.market.quote("BTCUSDT")
        with patch.object(self.market, "_request", return_value={"symbol": "ETHUSDT"}), self.assertRaises(DataError):
            self.market.quote("BTCUSDT")

    def test_timeout_retries_bounded(self):
        with patch("backend.app.data.market.urlopen", side_effect=URLError("timeout")) as request, \
                patch("backend.app.data.market.time.sleep"), self.assertRaises(MarketUnavailable):
            self.market.quote("BTCUSDT")
        self.assertEqual(request.call_count, 3)

    def test_rate_limit_honors_cooldown(self):
        headers = Message()
        headers["Retry-After"] = "60"
        failure = HTTPError("https://example.invalid", 429, "", headers, None)
        with patch("backend.app.data.market.urlopen", side_effect=failure) as request:
            for _ in range(2):
                with self.assertRaises(RateLimited):
                    self.market.quote("BTCUSDT")
            self.assertEqual(request.call_count, 1)

    def test_depth_malformed_and_sorted(self):
        book = {"lastUpdateId": 100, "bids": [["100", "1"], ["99", "2"]], "asks": [["101", "3"]]}
        with patch.object(self.market, "_request", return_value=book):
            self.assertEqual(self.market.depth("BTCUSDT")["bids"][0], (100, 1))
            book["bids"].reverse()
            with self.assertRaises(DataError):
                self.market.depth("BTCUSDT")

    def test_rule_lookup_market_state_and_tick(self):
        spot = {"symbol": "BTCUSDT", "status": "TRADING", "isSpotTradingAllowed": True,
                "orderTypes": ["MARKET"], "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": ".01"},
                    {"filterType": "LOT_SIZE", "minQty": ".001", "stepSize": ".001"},
                    {"filterType": "MARKET_LOT_SIZE", "minQty": ".002", "stepSize": "0"},
                    {"filterType": "NOTIONAL", "minNotional": "5"}]}
        with patch.object(self.market, "_request", return_value={"symbols": [spot]}):
            rules = self.market.rules("BTCUSDT")
            self.assertEqual((rules.min_qty, rules.step_size, rules.min_notional, rules.tick_size),
                             (.002, .001, 5, .01))
            spot["status"] = "HALT"
            with self.assertRaises(DataError):
                self.market.rules("BTCUSDT")


class WebSocketRecovery(unittest.TestCase):
    def test_current_event_ignored_closed_validated(self):
        self.assertIsNone(closed_event(stream_event(T0, False), "BTCUSDT", "1h", T0 + 3600))
        self.assertEqual(closed_event(stream_event(T0), "BTCUSDT", "1h", T0 + 3600), BAR)
        with self.assertRaises(DataError):
            closed_event(stream_event(T0), "BTCUSDT", "1h", T0 + 3700)

    def test_repair_requires_real_contiguous_history(self):
        middle, current = replace(BAR, ts=T0 + 3600), replace(BAR, ts=T0 + 7200)
        market = Mock()
        market.candles.return_value = [middle, current]
        with patch("backend.app.data.stream.time.time", return_value=T0 + 10801):
            self.assertEqual(repair_gap(BAR, current, market), [middle, current])
            self.assertEqual(repair_gap(current, current, market), [])
            market.candles.return_value = [current]
            with self.assertRaises(DataError):
                repair_gap(BAR, current, market)

    def test_disconnect_recovers_with_backoff(self):
        closed, stop = Mock(), Mock(spec=Event)
        stop.is_set.return_value = False
        closed.recv.return_value = stream_event(T0)
        with patch("backend.app.data.stream._connect", side_effect=[OSError("offline"), nullcontext(closed)]), \
                patch("backend.app.data.stream.time.time", return_value=T0 + 3601):
            generator = closed_candles("BTCUSDT", "1h", stop=stop)
            self.assertEqual(next(generator), BAR)
            generator.close()
            stop.wait.assert_called_once_with(1)


if __name__ == "__main__":
    unittest.main()
