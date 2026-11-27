"""Prepare the public paper report for GitHub Pages using only the standard library."""

import argparse
import json
import re
from html import escape
from pathlib import Path
from shutil import copyfile
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = ROOT / "artifacts" / "verification" / "paper-review-2026-11-27.json"
REPORTS = ("NET_EXPECTANCY_CHECK.md", "ALTCOIN_CHECK.md", "PROJECT_GUIDE.md")


def build(output, repository, revision, terminal_url):
    if output.exists() and any(p.name not in {"index.html", SNAPSHOT.name} for p in output.iterdir()):
        raise ValueError("Choose a dedicated output directory for the Pages artifact.")
    snapshot = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    if snapshot["scope"] != "PAPER_ONLY":
        raise ValueError("The public snapshot must contain paper data.")
    html = (ROOT / "docs" / "demo.html").read_text(encoding="utf-8")
    links = {f"../artifacts/verification/{SNAPSHOT.name}": SNAPSHOT.name}
    for filename in REPORTS:
        if not (ROOT / "docs" / filename).is_file():
            raise FileNotFoundError(filename)
        links[filename] = f"https://github.com/{repository}/blob/{revision}/docs/{filename}"
    local_links = {link for link in re.findall(r'href="([^"]+)"', html) if not link.startswith("#")}
    if local_links != set(links):
        raise ValueError(f"Update the publication targets for changed report links: {local_links ^ set(links)}")
    for source, target in links.items():
        html = html.replace(f'href="{source}"', f'href="{escape(target, quote=True)}"')
    replay_link = '<a id="try-replay" class="terminal-link" href="#trainer" hidden>Попробовать бумажную сделку</a>'
    cloud_link = ""
    cloud_note = ""
    if terminal_url:
        url = urlsplit(terminal_url)
        if url.scheme != "https" or not url.hostname or url.username or url.password:
            raise ValueError("Use the public HTTPS address of the paper terminal.")
        cloud_link = (
            f'<a href="{escape(terminal_url, quote=True)}" target="_blank" '
            'rel="noopener noreferrer">Открыть работающий терминал ↗</a>'
            f'<a href="{escape(terminal_url.rstrip("/"), quote=True)}/account/" '
            'target="_blank" rel="noopener noreferrer">Личный кабинет ↗</a>'
        )
        cloud_note = '<p class="terminal-start">После простоя запуск сервера может занять около минуты.</p>'
    marker = "<!-- pages-terminal -->"
    if html.count(marker) != 1:
        raise ValueError("The report's terminal link insertion point is missing or duplicated.")
    html = html.replace(marker, f'<div class="try-links">{replay_link}{cloud_link}</div>{cloud_note}')
    episodes = json.dumps(snapshot["accounts"]["scale"]["closed_positions"], ensure_ascii=False).replace(
        "<", "\\u003c"
    )
    replay_js = (ROOT / "docs" / "paper-replay.js").read_text(encoding="utf-8")
    html = html.replace(
        "</body>",
        f'<script type="application/json" id="paper-episodes">{episodes}</script>\n<script>{replay_js}</script>\n</body>',
    )
    output.mkdir(parents=True, exist_ok=True)
    (output / "index.html").write_text(html, encoding="utf-8", newline="\n")
    copyfile(SNAPSHOT, output / SNAPSHOT.name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="dedicated Pages output directory")
    parser.add_argument("--repository", default="wwezzy/ai-trading-agent", help="GitHub owner/repository")
    parser.add_argument("--revision", default="main", help="commit or branch for documentation links")
    parser.add_argument("--terminal-url", help="public HTTPS URL of the running paper terminal")
    args = parser.parse_args()
    build(args.output, args.repository, args.revision, args.terminal_url)
