#!/usr/bin/env python3
"""Start the dashboard against a temporary database and probe its endpoints.

`make smoke` runs this; CI runs it after `make build`. The server is started
with LLAMA_URL and OPENCODE_SERVICE_JSON pointed at addresses that do not
exist and OPENCODE_URL blanked, so it needs no llama.cpp or OpenCode
services: the test only verifies that the server boots, stays up, and runs
its sign-in flow — first-run setup, the 8-hour session, the five-strike
lockout, and a restart that clears the lock while keeping the password —
before serving its static assets and JSON API over loopback HTTPS.

Exits 0 when every probe passes, 1 otherwise.
"""

import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
SERVER = BASE_DIR / "server.py"
STARTUP_TIMEOUT_S = 15.0
POLL_INTERVAL_S = 0.25
DASH_PASSWORD = "smoke-test-dashboard-password"  # 8+ chars: the gate insists


def free_port() -> int:
    """Reserve an unused loopback port so the smoke test never fights port 7860."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Keep 303 redirects from being followed so they can be probed."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


TLS_CONTEXT = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
TLS_CONTEXT.check_hostname = False
TLS_CONTEXT.verify_mode = ssl.CERT_NONE
NO_REDIRECT_OPENER = urllib.request.build_opener(
    _NoRedirect, urllib.request.HTTPSHandler(context=TLS_CONTEXT)
)


def fetch(url, timeout=5.0, payload=None, cookie=None, origin=None):
    """Request; returns (status, body bytes, response-like headers)."""
    headers = {"Cache-control": "no-store"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    if cookie:
        headers["Cookie"] = cookie
    if origin:
        headers["Origin"] = origin
    method = "POST" if data is not None else "GET"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=TLS_CONTEXT) as response:
            return response.status, response.read(), response.headers
    except urllib.error.HTTPError as exc:
        body = exc.read()
        exc.close()
        return exc.code, body, exc.headers


def fetch_json(*args, **kwargs):
    """(status, parsed JSON body) via fetch()."""
    status, body, _ = fetch(*args, **kwargs)
    try:
        parsed = json.loads(body) if body else {}
    except ValueError:
        parsed = {"_raw": body.decode("utf-8", "replace")}
    return status, parsed


def fetch_status_noredirect(url, timeout=5.0):
    """(status, Location) without following the redirect."""
    try:
        with NO_REDIRECT_OPENER.open(url, timeout=timeout) as response:
            return response.status, None
    except urllib.error.HTTPError as exc:
        location = exc.headers.get("Location") if exc.code // 100 == 3 else None
        exc.close()
        return exc.code, location


def has_keys(payload, *keys: str) -> bool:
    return isinstance(payload, dict) and all(key in payload for key in keys)


def print_server_log(log_path: Path) -> None:
    """Show the server's captured output when something went wrong."""
    text = log_path.read_text(encoding="utf-8", errors="replace").strip()
    if text:
        print("--- server log ---")
        print(text)


class Dashboard:
    """One dashboard process serving from a temporary database directory."""

    def __init__(self, tmp_dir: Path) -> None:
        self.tmp_dir = tmp_dir
        self.port = free_port()
        self.base = f"https://127.0.0.1:{self.port}"
        self.log_path = tmp_dir / f"server-{self.port}.log"
        env = dict(
            os.environ,
            DASH_HOST="127.0.0.1",
            DASH_PORT=str(self.port),
            DASH_TLS_CERT="",
            DASH_TLS_KEY="",
            DASH_TLS_DIR=str(tmp_dir / "certs"),
            DASH_DB=str(tmp_dir / "dashboard.db"),
            LLAMA_URL="http://127.0.0.1:1",  # nothing listens: collectors report disconnected
            OPENCODE_SERVICE_JSON=str(tmp_dir / "service.json"),  # never exists
            OPENCODE_URL="",
            OPENCODE_PASSWORD="",
            # low work factor keeps the smoke's sign-ins fast; the default
            # (600k) is for real passwords
            DASH_PBKDF2_ITERATIONS="2000",
        )
        with open(self.log_path, "wb") as log_file:
            self.proc = subprocess.Popen(  # noqa: S603 — fixed argv: this checkout's server.py
                [sys.executable, str(SERVER)],
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )

    def wait_until_up(self) -> bool:
        """Poll the public /api/auth/status until the server answers."""
        deadline = time.monotonic() + STARTUP_TIMEOUT_S
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                print(f"FAIL server exited during startup (code {self.proc.returncode})")
                print_server_log(self.log_path)
                return False
            try:
                status, _, _ = fetch(f"{self.base}/api/auth/status", timeout=1.0)
                if status == 200:
                    return True
            except OSError:
                pass
            time.sleep(POLL_INTERVAL_S)
        print(f"FAIL no answer from {self.base}/api/auth/status within {STARTUP_TIMEOUT_S:.0f}s")
        print_server_log(self.log_path)
        return False

    def stop(self) -> None:
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()

    def exited_during_probes(self) -> bool:
        if self.proc.poll() is None:
            return False
        print(f"FAIL server exited during probes (code {self.proc.returncode})")
        print_server_log(self.log_path)
        return True


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="dash-smoke-") as tmp:
        tmp_dir = Path(tmp)
        run = Dashboard(tmp_dir)
        original = run  # the list of probes below targets this instance
        failed = False

        def check(label, ok):
            nonlocal failed
            if ok:
                print(f"OK   {label}")
            else:
                failed = True
                print(f"FAIL {label}")

        try:
            if not run.wait_until_up():
                return 1

            base = run.base

            # -- first run: nothing is configured yet ------------------

            status, body = fetch_json(f"{base}/api/auth/status")
            check(
                "GET /api/auth/status (first run)",
                status == 200
                and body.get("configured") is False
                and body.get("authenticated") is False
                and body.get("locked") is False,
            )

            status, body = fetch_json(f"{base}/api/summary")
            check("GET /api/summary rejected without a session", status == 401)

            status, location = fetch_status_noredirect(f"{base}/app.js")
            check("GET /app.js redirects to the gate", status == 303 and location == "/")

            status, body, headers = fetch(
                f"{base}/api/auth/login", payload={"password": DASH_PASSWORD}
            )
            check("POST /api/auth/login before setup refused", status == 409)

            status, body = fetch_json(f"{base}/api/auth/setup", payload={"password": "short"})
            check("POST /api/auth/setup rejects a short password", status == 400)

            # the closed gate still serves its own page and assets
            for path, fragment in (
                ("/", b"auth-gate"),
                ("/style.css", b".auth-gate"),
                ("/auth.js", b"/api/auth/status"),
                ("/favicon.ico", b""),
            ):
                status, body, _ = fetch(f"{base}{path}")
                check(
                    f"GET {path} (public gate asset)",
                    status in (200, 204) and fragment in body,
                )

            # -- setup signs the browser straight in -------------------

            status, body_bytes, headers = fetch(
                f"{base}/api/auth/setup", payload={"password": DASH_PASSWORD}
            )
            body = json.loads(body_bytes) if body_bytes else {}
            set_cookie = headers.get("Set-Cookie", "")
            check(
                "POST /api/auth/setup creates the password and a session",
                status == 200
                and body.get("ok") is True
                and "dashboard_session=" in set_cookie
                and "HttpOnly" in set_cookie
                and "Secure" in set_cookie
                and "SameSite=Strict" in set_cookie,
            )
            cookie = "dashboard_session=" + set_cookie.split("dashboard_session=")[1].split(";")[0]

            status, body = fetch_json(f"{base}/api/auth/status", cookie=cookie)
            check(
                "GET /api/auth/status (signed in)",
                status == 200
                and body.get("configured") is True
                and body.get("authenticated") is True
                and isinstance(body.get("expires_in_s"), int),
            )

            status, body = fetch_json(
                f"{base}/api/auth/setup", payload={"password": "other-pass-123"}, cookie=cookie
            )
            check("POST /api/auth/setup is first-run only", status == 409)

            # -- the open dashboard, now with a session -----------------

            status, body, _ = fetch(f"{base}/")
            check(
                "GET /",
                status == 200 and b"Agent &amp; Inference Dashboard" in body,
            )
            status, body, _ = fetch(f"{base}/app.js", cookie=cookie)
            check("GET /app.js", status == 200 and bool(body))
            status, body, _ = fetch(f"{base}/style.css", cookie=cookie)
            check("GET /style.css", status == 200 and bool(body))
            status, body, _ = fetch(f"{base}/favicon.ico", cookie=cookie)
            check("GET /favicon.ico", status == 204 and not body)

            status, body = fetch_json(f"{base}/api/summary", cookie=cookie)
            check(
                "GET /api/summary",
                status == 200
                and has_keys(body, "hardware", "llamacpp", "opencode", "notifications"),
            )
            check(
                "     summary carries the session expiry",
                isinstance(body.get("session", {}).get("expires_ms"), int),
            )
            status, body = fetch_json(f"{base}/api/history/sessions", cookie=cookie)
            check(
                "GET /api/history/sessions",
                status == 200 and has_keys(body, "items", "total", "limit", "offset"),
            )
            status, body = fetch_json(f"{base}/api/history/notifications", cookie=cookie)
            check(
                "GET /api/history/notifications",
                status == 200 and has_keys(body, "items", "total", "limit", "offset"),
            )
            status, body = fetch_json(f"{base}/api/costs", cookie=cookie)
            check(
                "GET /api/costs",
                status == 200
                and has_keys(body, "total_cost", "session_count", "by_agent", "by_model"),
            )
            status, body, _ = fetch(f"{base}/nope", cookie=cookie)
            check("GET /nope", status == 404)

            # cross-site attempts are refused even with the right password
            status, _, _ = fetch(
                f"{base}/api/auth/login",
                payload={"password": DASH_PASSWORD},
                origin="http://attacker.example",
            )
            check("POST /api/auth/login from a foreign origin refused", status == 403)

            # -- sign-out, sign-in, and the five-strike lockout ----------

            status, body, headers = fetch(f"{base}/api/auth/logout", payload={}, cookie=cookie)
            check(
                "POST /api/auth/logout",
                status == 200
                and "Max-Age=0" in headers.get("Set-Cookie", "")
                and "Secure" in headers.get("Set-Cookie", ""),
            )
            status, _ = fetch_json(f"{base}/api/summary", cookie=cookie)
            check("     the ended session opens nothing", status == 401)

            # log back in before the lockout section, then lock for good
            status, body_bytes, headers = fetch(
                f"{base}/api/auth/login", payload={"password": DASH_PASSWORD}
            )
            body = json.loads(body_bytes) if body_bytes else {}
            set_cookie = headers.get("Set-Cookie", "")
            check(
                "POST /api/auth/login (ok)",
                status == 200 and body.get("ok") is True and "dashboard_session=" in set_cookie,
            )
            cookie = "dashboard_session=" + set_cookie.split("dashboard_session=")[1].split(";")[0]

            for attempt, expected_left in enumerate((4, 3, 2, 1), start=1):
                status, body = fetch_json(
                    f"{base}/api/auth/login", payload={"password": "wrong-password"}
                )
                check(
                    f"POST /api/auth/login (wrong #{attempt})",
                    status == 401 and body.get("attempts_left") == expected_left,
                )
            status, body = fetch_json(
                f"{base}/api/auth/login", payload={"password": "wrong-password"}
            )
            check(
                "POST /api/auth/login (wrong #5) locks out",
                status == 423 and body.get("locked") is True,
            )
            status, body = fetch_json(f"{base}/api/auth/login", payload={"password": DASH_PASSWORD})
            check("     even the right password stays locked", status == 423)
            status, body = fetch_json(f"{base}/api/summary", cookie=cookie)
            check("     live sessions died with the lockout", status == 423)
            status, body = fetch_json(f"{base}/api/auth/status")
            check(
                "GET /api/auth/status (locked)",
                status == 200 and body.get("locked") is True and body.get("authenticated") is False,
            )

            if run.exited_during_probes():
                failed = True

            # -- a restart clears the lockout, keeps the password --------
            # the temporary database directory is shared, so the next
            # process boots like a systemd restart of the same dashboard

            if failed:  # no point wardriving a second instance at a broken one
                return 1

            run.stop()
            run = Dashboard(tmp_dir)
            if not run.wait_until_up():
                return 1
            base = run.base

            status, body = fetch_json(f"{base}/api/auth/status")
            check(
                "restart: configured, lock cleared",
                status == 200 and body.get("configured") is True and body.get("locked") is False,
            )
            status, body_bytes, headers = fetch(
                f"{base}/api/auth/login", payload={"password": DASH_PASSWORD}
            )
            set_cookie = headers.get("Set-Cookie", "")
            check(
                "restart: the saved password signs in",
                status == 200 and "dashboard_session=" in set_cookie,
            )
            cookie = "dashboard_session=" + set_cookie.split("dashboard_session=")[1].split(";")[0]
            status, body = fetch_json(f"{base}/api/summary", cookie=cookie)
            check("restart: the dashboard serves again", status == 200)

            if run.exited_during_probes():
                failed = True

            if not failed:
                print("smoke test passed")
            return 1 if failed else 0
        finally:
            run.stop()
            if original.proc.poll() is None:
                original.stop()


if __name__ == "__main__":
    sys.exit(main())
