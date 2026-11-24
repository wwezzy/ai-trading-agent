"""Local operator controls. Secrets are never included in snapshots."""

import os
import re
import secrets
from pathlib import Path


def paper_only():
    for key in ("TRADING_MODE", "EXECUTION_MODE"):
        if os.environ.get(key, "PAPER_TRADING").upper() not in {"PAPER", "PAPER_TRADING"}:
            raise ValueError(f"{key}: only PAPER_TRADING is supported")


def operator_token(state: Path) -> str:
    token = os.environ.get("PAPER_CONTROL_TOKEN")
    if token is not None:
        if not re.fullmatch(r"[a-zA-Z0-9_-]{32,256}", token):
            raise ValueError("PAPER_CONTROL_TOKEN requires at least 32 URL-safe characters")
        return token
    path = state / ".operator-token"
    try:
        return _read(path)
    except FileNotFoundError:
        # Publish a complete private token file atomically even with concurrent starts.
        temp = state / (".operator-" + secrets.token_hex(12))
        try:
            with open(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
                file.write(secrets.token_urlsafe(32))
            try:
                if os.name == "nt":
                    # Windows rename fails if another process already published the file.
                    temp.rename(path)
                else:
                    os.link(temp, path)
            except FileExistsError:
                pass
        finally:
            temp.unlink(missing_ok=True)
        return _read(path)


def _read(path):
    token = path.read_text().strip()
    if not re.fullmatch(r"[a-zA-Z0-9_-]{32,256}", token):
        raise ValueError("Invalid local control token file")
    return token
