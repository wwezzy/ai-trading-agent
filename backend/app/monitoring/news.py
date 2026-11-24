"""Point-in-time Fed press-release journal, separate from forecasts and broker execution."""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import time
import unicodedata
from contextlib import closing
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from http.client import HTTPSConnection
from pathlib import Path
from xml.etree import ElementTree

HOST = "www.federalreserve.gov"
FEED = "/feeds/press_monetary.xml"
SOURCE = "Federal Reserve Board — Monetary Policy"
CREDIBILITY = "PRIMARY_OFFICIAL"
MAX_BYTES = 512 * 1024
ARTICLE = re.compile(r"https://www\.federalreserve\.gov/newsevents/pressreleases/[a-zA-Z0-9_-]+\.htm")


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _plain(value, size):
    parser = PlainText()
    parser.feed(value)
    parser.close()
    text = " ".join(parser.parts)
    text = "".join(c if not unicodedata.category(c).startswith("C") else " " for c in text)
    return " ".join(text.split())[:size]


def _download():
    con = HTTPSConnection(HOST, timeout=8)
    try:
        con.request(
            "GET",
            FEED,
            headers={
                "User-Agent": "ai-trading-agent/0.1 (public macro feed)",
                "Accept": "application/rss+xml, text/xml",
            },
        )
        reply = con.getresponse()
        if reply.status != 200:
            raise RuntimeError(f"Feed HTTP {reply.status}")
        raw = reply.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("Feed exceeds size limit")
        return raw
    finally:
        con.close()


def _items(raw):
    if len(raw) > MAX_BYTES:
        raise ValueError("Feed exceeds size limit")
    # Decode before checking markup, forbidding alternate encodings and DTD/entity declarations.
    xml = raw.decode("utf-8-sig")
    if re.search(r"<!\s*(DOCTYPE|ENTITY)\b", xml, re.IGNORECASE) or "\0" in xml:
        raise ValueError("Unsupported XML declarations")
    root = ElementTree.fromstring(xml)
    items = root.findall("./channel/item")
    if root.tag != "rss" or not 0 < len(items) <= 512:
        raise ValueError("Invalid RSS channel")
    rows = {}
    for item in items:
        url = (item.findtext("link") or "").strip()
        if not ARTICLE.fullmatch(url):
            raise ValueError("Unexpected article URL")
        title = _plain(item.findtext("title") or "", 350)
        summary = _plain(item.findtext("description") or "", 1500)
        pub = parsedate_to_datetime(item.findtext("pubDate") or "")
        if not title or not pub or not pub.tzinfo:
            raise ValueError("Missing title or publication timezone")
        metadata = (int(pub.timestamp()), title, summary)
        if url in rows and rows[url] != metadata:
            raise ValueError("Conflicting simultaneous article versions")
        rows[url] = metadata
    return rows


class NewsJournal:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS releases(
                    id INTEGER PRIMARY KEY, url TEXT NOT NULL, published INTEGER NOT NULL,
                    received INTEGER NOT NULL, title TEXT NOT NULL, summary TEXT NOT NULL,
                    source TEXT NOT NULL, credibility TEXT NOT NULL, response_sha256 TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS release_versions ON releases(url,received DESC,id DESC);
            """)

    def collect(self):
        raw = _download()
        # Runtime receipt is recorded only AFTER all response bytes were successfully read.
        return self._record(raw, int(time.time()))

    def _record(self, raw, received):
        rows = _items(raw)
        fingerprint = hashlib.sha256(raw).hexdigest()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            count = 0
            for url, fields in rows.items():
                latest = db.execute(
                    "SELECT published,title,summary,received FROM releases WHERE url=? ORDER BY received DESC,id DESC LIMIT 1",
                    (url,),
                ).fetchone()
                if latest and (latest[:3] == fields or latest[3] > received):
                    continue
                pub, title, summary = fields
                db.execute(
                    """INSERT INTO releases(url,published,received,title,summary,source,credibility,response_sha256)
                              VALUES(?,?,?,?,?,?,?,?)""",
                    (url, pub, received, title, summary, SOURCE, CREDIBILITY, fingerprint),
                )
                count += 1
        return {"seen": len(rows), "new_versions": count, "received": received, "response_sha256": fingerprint}

    def visible(self, as_of, limit=100):
        if type(as_of) is not int or type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("Invalid query cutoff or limit")
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                """
                SELECT url,published,received,title,summary,source,credibility,response_sha256 FROM (
                    SELECT *,row_number() OVER(PARTITION BY url ORDER BY received DESC,id DESC) AS version_rank
                    FROM releases WHERE received <= ?
                ) WHERE version_rank=1 AND published <= ? ORDER BY published DESC,url LIMIT ?""",
                (as_of, as_of, limit),
            )
            return [dict(row) for row in rows]


def main():
    parser = argparse.ArgumentParser(
        description="Local journal of official Federal Reserve monetary policy releases"
    )
    parser.add_argument("action", choices=("collect", "list"))
    parser.add_argument("--db", type=Path, default=Path(os.environ.get("PAPER_STATE_DIR", "var")) / "news.sqlite")
    parser.add_argument("--as-of", type=int, help="UTC Unix seconds for local queries")
    args = parser.parse_args()
    journal = NewsJournal(args.db)
    output = (
        journal.collect()
        if args.action == "collect"
        else journal.visible(int(time.time()) if args.as_of is None else args.as_of)
    )
    print(json.dumps(output, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
