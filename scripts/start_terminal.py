"""Start the local paper terminal or reopen its dashboard."""

import argparse
from contextlib import closing
import errno
import http.client
from importlib.metadata import PackageNotFoundError, version
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import time
import webbrowser


ROOT = Path(__file__).resolve().parents[1]
PORT = 8765


def is_running(port):
    # A refused localhost connection on Windows can take longer than an HTTP timeout.
    # Probe the bind first so a free port can start immediately and a silent owner is preserved.
    with socket.socket() as probe:
        if os.name == "nt":
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError as exc:
            if exc.errno not in (errno.EADDRINUSE, errno.EACCES):
                raise
        else:
            return False
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        connection.request("GET", "/")
        response = connection.getresponse()
        if response.status == 200 and response.getheader("Server", "").split(" ")[0] == "PaperTerminal/1":
            body = response.read(8192)
            if b"/app.js" in body and b"/style.css" in body:
                return True
        raise RuntimeError(f"Port {port} belongs to a different service. Leave that service running.")
    except ConnectionRefusedError:
        return False
    except TimeoutError as exc:
        raise RuntimeError(f"Port {port} is occupied and its service did not respond.") from exc
    finally:
        connection.close()


def dependencies_ready(requirements):
    for line in requirements.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, expected = line.split("==")
        try:
            if version(name) != expected:
                return False
        except PackageNotFoundError:
            return False
    return True


def open_dashboard(port, use_browser):
    url = f"http://127.0.0.1:{port}/"
    print(f"Paper trading dashboard: {url}", flush=True)
    if use_browser:
        webbrowser.open_new_tab(url)


def env_python(env_dir):
    if sys.version_info[:2] != (3, 12):
        raise RuntimeError("Install Python 3.12 and rerun Start-Terminal.cmd.")
    python = env_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not python.is_file():
        subprocess.run([sys.executable, "-m", "venv", str(env_dir)], check=True)
    check = subprocess.run([str(python), str(Path(__file__).resolve()), "--check-dependencies"], cwd=ROOT)
    if check.returncode == 1:
        subprocess.run([str(python), "-m", "pip", "install", "-r", "requirements.txt"], cwd=ROOT, check=True)
    elif check.returncode:
        raise RuntimeError("The project's .venv must use Python 3.12.")
    return python


def start(port, use_browser):
    if not 1 <= port <= 65535:
        raise ValueError("Choose a port between 1 and 65535.")
    if is_running(port):
        open_dashboard(port, use_browser)
        return 0
    env_dir = ROOT / ".venv"
    env_dir.mkdir(exist_ok=True)
    child = None
    try:
        # Serialize initial pip installation and server startup across simultaneous double-clicks.
        with closing(sqlite3.connect(env_dir / ".terminal-launch.sqlite", timeout=180)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            if is_running(port):
                open_dashboard(port, use_browser)
                return 0
            python = env_python(env_dir)
            print("Starting the paper terminal. Press Ctrl+C in this window to stop it.", flush=True)
            child = subprocess.Popen([str(python), "-m", "backend.app", "serve", "--port", str(port)], cwd=ROOT)
            while child.poll() is None:
                if is_running(port):
                    open_dashboard(port, use_browser)
                    break
                time.sleep(0.25)
        return child.wait()
    except KeyboardInterrupt:
        # Console Ctrl+C reaches the foreground process group, including the server.
        return child.wait() if child else 130


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--no-browser", action="store_true", help="print the dashboard URL without opening a tab")
    parser.add_argument("--check-dependencies", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.check_dependencies:
            if sys.version_info[:2] != (3, 12):
                sys.exit(2)
            sys.exit(0 if dependencies_ready(ROOT / "requirements.txt") else 1)
        sys.exit(start(args.port, not args.no_browser))
    except (
        OSError,
        RuntimeError,
        http.client.HTTPException,
        subprocess.CalledProcessError,
        sqlite3.Error,
        ValueError,
    ) as error:
        print(f"Terminal startup failed: {error}", file=sys.stderr)
        sys.exit(1)
