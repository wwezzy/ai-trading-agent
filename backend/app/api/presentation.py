"""Read-only presentation assets, research reports and response headers."""

from http.server import BaseHTTPRequestHandler
import json

from backend.app.core.engine import ROOT

ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}


def research_summary(interval="1h"):
    directory = ROOT / "artifacts/research"
    if interval in ("15m", "4h"):
        directory = directory / interval
    path = directory / "summary.json"
    if not path.is_file():
        return {"status": "NO_COMPLETED_EXPERIMENT", "results": []}
    archive = json.loads(path.read_text(encoding="utf-8"))
    trials = []
    for filename, label, days in (
        ("net_expectancy_portfolio.json", "BTC, ETH", 207),
        ("altcoin_expectancy.json", "BNB, SOL, XRP, ADA, DOGE, LINK", 61),
    ):
        source = ROOT / "artifacts/research" / filename
        if source.is_file():
            report = json.loads(source.read_bytes())
            for capital, p in report["scenarios"]["base"]["portfolios"].items():
                trials.append(
                    {
                        "assets": label,
                        "days": days,
                        "capital": float(capital),
                        "closed": p["closed_positions"],
                        "ending": p["ending_equity_marked_bid_usdt"],
                        "pnl": p["net_pnl_vs_cash_usdt"],
                        "net_return": p["net_return_fraction"],
                        "max_drawdown": p["max_marked_drawdown_fraction"],
                    }
                )
    archive["expectancy_trials"] = trials
    return archive


class PresentationHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, data, content_type="application/json; charset=utf-8", *, allow=None, headers=()):
        if not isinstance(data, bytes):
            data = json.dumps(data, allow_nan=False, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for name, value in headers:
            self.send_header(name, value)
        if allow is not None:
            self.send_header("Allow", allow)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'none'",
        )
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)
