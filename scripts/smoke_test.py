#!/usr/bin/env python3
"""Start the dashboard against a temporary database and probe its endpoints.

`make smoke` runs this; CI runs it after `make build`. The server is started
with LLAMA_URL and OPENCODE_SERVICE_JSON pointed at addresses that do not
exist and OPENCODE_URL blanked, so it needs no llama.cpp or OpenCode
services: the test only verifies that the server boots, stays up, serves its
static assets, and answers its JSON API over loopback.

Exits 0 when every probe passes, 1 otherwise.
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
SERVER = BASE_DIR / "server.py"
STARTUP_TIMEOUT_S = 15.0
POLL_INTERVAL_S = 0.25


def free_port() -> int:
    """Reserve an unused loopback port so the smoke test never fights port 7860."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def fetch(url: str, timeout: float = 5.0) -> tuple[int, bytes]:
    """GET a URL and return (status, body); HTTP errors come back as results."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def has_keys(body: bytes, *keys: str) -> bool:
    """True when the body is a JSON object that contains every key."""
    try:
        payload = json.loads(body)
    except ValueError:
        return False
    return isinstance(payload, dict) and all(key in payload for key in keys)


def print_server_log(log_path: Path) -> None:
    """Show the server's captured output when something went wrong."""
    text = log_path.read_text(encoding="utf-8", errors="replace").strip()
    if text:
        print("--- server log ---")
        print(text)


def wait_until_up(base: str, proc: subprocess.Popen, log_path: Path) -> bool:
    """Poll /api/summary until the server answers or the startup budget runs out."""
    deadline = time.monotonic() + STARTUP_TIMEOUT_S
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            print(f"FAIL server exited during startup (code {proc.returncode})")
            print_server_log(log_path)
            return False
        try:
            status, _ = fetch(f"{base}/api/summary", timeout=1.0)
            if status == 200:
                return True
        except OSError:
            pass
        time.sleep(POLL_INTERVAL_S)
    print(f"FAIL no answer from {base}/api/summary within {STARTUP_TIMEOUT_S:.0f}s")
    print_server_log(log_path)
    return False


# (label, path, expected status, body check) — mirrors what the dashboard serves.
PROBES = [
    ("GET /", "/", 200, lambda body: b"Agent &amp; Inference Dashboard" in body),
    ("GET /app.js", "/app.js", 200, bool),
    ("GET /style.css", "/style.css", 200, bool),
    ("GET /favicon.ico", "/favicon.ico", 204, lambda body: not body),
    (
        "GET /api/summary",
        "/api/summary",
        200,
        lambda body: has_keys(body, "hardware", "llamacpp", "opencode", "notifications"),
    ),
    (
        "GET /api/history/sessions",
        "/api/history/sessions",
        200,
        lambda body: has_keys(body, "items", "total", "limit", "offset"),
    ),
    (
        "GET /api/history/notifications",
        "/api/history/notifications",
        200,
        lambda body: has_keys(body, "items", "total", "limit", "offset"),
    ),
    (
        "GET /api/costs",
        "/api/costs",
        200,
        lambda body: has_keys(body, "total_cost", "session_count", "by_agent", "by_model"),
    ),
    ("GET /nope", "/nope", 404, lambda body: True),
]


def main() -> int:
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory(prefix="dash-smoke-") as tmp:
        tmp_dir = Path(tmp)
        env = dict(
            os.environ,
            DASH_HOST="127.0.0.1",
            DASH_PORT=str(port),
            DASH_TLS_CERT="",  # blanked: smoke always probes the plain-HTTP default
            DASH_TLS_KEY="",
            DASH_DB=str(tmp_dir / "dashboard.db"),
            LLAMA_URL="http://127.0.0.1:1",  # nothing listens: collectors report disconnected
            OPENCODE_SERVICE_JSON=str(tmp_dir / "service.json"),  # never exists
            OPENCODE_URL="",
            OPENCODE_PASSWORD="",
        )
        log_path = tmp_dir / "server.log"
        with open(log_path, "wb") as log_file:
            proc = subprocess.Popen(  # noqa: S603 — fixed argv: this checkout's server.py
                [sys.executable, str(SERVER)],
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )
            try:
                if not wait_until_up(base, proc, log_path):
                    return 1
                failed = False
                for label, path, expected, check in PROBES:
                    try:
                        status, body = fetch(base + path)
                    except OSError as exc:
                        failed = True
                        print(f"FAIL {label}: {exc}")
                        continue
                    if status != expected or not check(body):
                        failed = True
                        print(f"FAIL {label}: status {status} (expected {expected})")
                        continue
                    print(f"OK   {label}")
                if proc.poll() is not None:
                    failed = True
                    print(f"FAIL server exited during probes (code {proc.returncode})")
                    print_server_log(log_path)
                if not failed:
                    print("smoke test passed")
                return 1 if failed else 0
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


if __name__ == "__main__":
    sys.exit(main())
