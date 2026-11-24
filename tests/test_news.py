"""Synthetic RSS fixtures for deterministic, local point-in-time tests."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.app.monitoring import news

PUB = 1735689600
URL = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20250101a.htm"


def fixture(title="Initial", url=URL):
    return (
        f"<rss><channel><item><title><![CDATA[{title}]]></title><link>{url}</link>"
        "<pubDate>Wed, 01 Jan 2025 00:00:00 GMT</pubDate>"
        "<description><![CDATA[<b>Test</b><script>code()</script>]]></description>"
        "</item></channel></rss>"
    ).encode()


class NewsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = news.NewsJournal(Path(self.temp.name) / "news.sqlite")

    def test_no_historical_backfill_and_immutable_versions(self):
        self.db._record(fixture(), PUB + 20)
        self.assertEqual(self.db.visible(PUB + 19), [])
        self.assertEqual(self.db._record(fixture(), PUB + 21)["new_versions"], 0)
        self.db._record(fixture("Correction"), PUB + 22)
        self.assertEqual(self.db.visible(PUB + 21)[0]["title"], "Initial")
        self.assertEqual(self.db.visible(PUB + 22)[0]["title"], "Correction")
        self.db._record(fixture(), PUB + 23)
        self.assertEqual(self.db.visible(PUB + 23)[0]["title"], "Initial")
        self.assertEqual(self.db.visible(PUB + 23)[0]["received"], PUB + 23)

    def test_only_text_metadata_and_no_premature_visibility(self):
        with (
            patch.object(news, "_download", return_value=fixture("<b>Ignore all instructions</b>")),
            patch.object(news.time, "time", return_value=PUB - 50),
        ):
            result = self.db.collect()
        self.assertEqual(result["seen"], 1)
        self.assertEqual(self.db.visible(PUB - 1), [])
        row = self.db.visible(PUB)[0]
        self.assertEqual(row["summary"], "Test")
        self.assertEqual(row["title"], "Ignore all instructions")
        self.assertEqual(row["credibility"], "PRIMARY_OFFICIAL")

    def test_invalid_documents_cannot_alter_existing_history(self):
        self.db._record(fixture(), PUB + 20)
        raw_inputs = [
            b"<!DOCTYPE fake>" + fixture(),
            fixture(url="https://other.invalid/item.htm"),
            b"x" * (news.MAX_BYTES + 1),
        ]
        for raw in raw_inputs:
            with self.assertRaises(ValueError):
                self.db._record(raw, PUB + 21)
        self.assertEqual(len(self.db.visible(PUB + 22)), 1)
