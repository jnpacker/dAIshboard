#!/usr/bin/env python3
"""Agent & Inference Dashboard.

A dependency-free local dashboard that combines:
  * OpenCode agent/session/permission state (local OpenCode service API)
  * llama.cpp inference server state (/health, /slots, /props)
  * Host hardware: CPU + RAM from /proc, GPUs from nvidia-smi

Run:
    python3 server.py
    # then open http://127.0.0.1:7860

Configuration (environment variables):
    DASH_PORT               dashboard port             (default 7860)
    DASH_HOST               bind address               (default 0.0.0.0)
    DASH_TLS_CERT           TLS certificate path       (optional signed certificate)
    DASH_TLS_KEY            TLS private key path       (optional signed certificate key)
    DASH_TLS_DIR            generated certificate dir
                            (default ~/.local/state/llamacpp-dashboard/certs)
    DASH_TLS_HOSTNAMES      extra generated-cert DNS names (comma-separated)
    DASH_TLS_IPS            extra generated-cert IP addresses (comma-separated)
    DASH_POLL               poll interval, seconds     (default 2)
    DASH_SYNC_INTERVAL      full session sync interval (default 1800)
    DASH_SESSION_SECONDS    sign-in session length     (default 28800 = 8h)
    DASH_PBKDF2_ITERATIONS  password hash work factor  (default 600000)
    DASH_DB                 SQLite database path
                            (default ~/.local/state/llamacpp-dashboard/dashboard.db)
    LLAMA_URL               llama.cpp server base URL  (default http://127.0.0.1:8080)
    OPENCODE_SERVICE_JSON   path to opencode service.json
    OPENCODE_URL            explicit OpenCode server URL (overrides service.json)
    OPENCODE_PASSWORD       explicit OpenCode password   (overrides service.json)

Sign-in: the dashboard asks for a password on first run (setup screen) and
gates every page and API behind a session that lasts DASH_SESSION_SECONDS,
defaulting to 8 hours. Only a salted one-way hash is stored, in DASH_DB.
Five consecutive wrong passwords lock the dashboard until it restarts.

Python 3.9+, standard library only.
"""

import base64
import binascii
import csv
import fcntl
import hashlib
import hmac
import io
import ipaddress
import json
import math
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from store import MONTH_RE, DashboardStore, default_db_path, local_day, local_month

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
PUBLIC_DIR = BASE_DIR / "public"

DASH_HOST = os.environ.get("DASH_HOST", "0.0.0.0")  # noqa: S104 — intentional network access
DASH_PORT = int(os.environ.get("DASH_PORT", "7860"))
POLL_SECONDS = float(os.environ.get("DASH_POLL", "2"))

LLAMA_URL = os.environ.get("LLAMA_URL", "http://127.0.0.1:8080").rstrip("/")

SERVICE_JSON = os.environ.get(
    "OPENCODE_SERVICE_JSON",
    str(Path.home() / ".local" / "state" / "opencode" / "service.json"),
)
OPENCODE_URL = os.environ.get("OPENCODE_URL", "").rstrip("/")
OPENCODE_PASSWORD = os.environ.get("OPENCODE_PASSWORD", "")
PROJECT_ROOT = Path(
    os.environ.get("DASH_PROJECT_ROOT", str(Path.home() / "workspace_git"))
).expanduser()

DB_PATH = default_db_path()
SYNC_INTERVAL_SECONDS = float(os.environ.get("DASH_SYNC_INTERVAL", "1800"))
SYNC_PAGE_LIMIT = 100  # sessions per page during a full sync
MAX_SYNC_PAGES = 100  # safety cap: 100 pages x 100 sessions

# Sign-in: 8-hour sessions; five wrong passwords lock until a restart.
SESSION_SECONDS = int(os.environ.get("DASH_SESSION_SECONDS", str(8 * 3600)))
PBKDF2_ITERATIONS = max(1_000, int(os.environ.get("DASH_PBKDF2_ITERATIONS", "600000")))
MIN_PASSWORD_CHARS = 8
MAX_PASSWORD_CHARS = 256
MAX_LOGIN_FAILURES = 5
AUTH_COOKIE = "dashboard_session"
MAX_AUTH_BODY_BYTES = 4096
LOCKED_MESSAGE = (
    "Too many failed sign-in attempts. The dashboard stays locked until it is restarted."
)
PASSWORD_RULES_MESSAGE = (
    f"The password must be a text field of {MIN_PASSWORD_CHARS}-{MAX_PASSWORD_CHARS} characters."
)

GPU_VRAM_ALERT_PCT = 90.0
GPU_ALERT_COOLDOWN_S = 600.0
MAX_NOTIFICATIONS = 50
MAX_SESSION_ROWS = 14
MAX_FORM_REPLY_BYTES = 1024 * 1024
MAX_PROJECT_REQUEST_BYTES = 4096
# New-session agent lookup: OpenCode registers a project location lazily, and
# the first agent listing for a cold location comes back empty. The location
# warm-up plus this bounded read-only retry hides that startup race.
AGENT_LOOKUP_ATTEMPTS = 3
AGENT_LOOKUP_RETRY_SECONDS = 0.25
MAX_TRANSCRIPT_PROMPT_BYTES = 64 * 1024
MAX_TRANSCRIPT_ACTION_BYTES = 14 * 1024 * 1024
MAX_TRANSCRIPT_IMAGE_BYTES = 5 * 1024 * 1024
MAX_TRANSCRIPT_IMAGES = 4
MAX_TRANSCRIPT_IMAGES_TOTAL_BYTES = 10 * 1024 * 1024
TRANSCRIPT_IMAGE_MIMES = {"image/jpeg", "image/png", "image/webp"}
FORM_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,200}$")
TRANSCRIPT_MESSAGE_ID_RE = re.compile(r"^msg_[A-Za-z0-9_-]{1,190}$")

# Read-only transcript proxy: one page of OpenCode session messages at a time.
# Messages pass through to the browser and are never written to the store.
# The cursor is opaque and only ever echoed back to OpenCode fully URL-encoded
# as a query value, so a generous charset just avoids rejecting valid tokens.
TRANSCRIPT_ROUTE_RE = re.compile(r"^/api/opencode/session/([^/]+)/messages$")
TRANSCRIPT_ACTION_ROUTE_RE = re.compile(
    r"^/api/opencode/session/([^/]+)/(choices|agent|model|prompt|compact)$"
)
TRANSCRIPT_CURSOR_RE = re.compile(r"^[A-Za-z0-9_+=/:.-]{0,2000}$")
TRANSCRIPT_PAGE_DEFAULT = 20
TRANSCRIPT_PAGE_MAX = 50

SESSION_STATUSES = ("working", "completed", "failed", "idle", "deleted")
NOTE_KINDS = ("warn", "question", "err", "ok", "gpu", "system")

STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/auth.js": ("auth.js", "text/javascript; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
    "/notification-beaver.svg": ("notification-beaver.svg", "image/svg+xml"),
    "/notification-moose.svg": ("notification-moose.svg", "image/svg+xml"),
}

# Served without a session: the page shell, its stylesheet, the sign-in
# gate itself, icons, and the sign-in API. Everything else — app.js, the
# data APIs, the form proxy — needs a valid session.
PUBLIC_PATHS = frozenset(
    {"/", "/index.html", "/style.css", "/auth.js", "/favicon.ico", "/favicon.svg"}
)
PUBLIC_API_PATHS = frozenset({"/api/auth/status", "/api/auth/setup", "/api/auth/login"})


def now_ms() -> int:
    return int(time.time() * 1000)


# Process start time — identifies this dashboard run so the frontend can tell
# a page refresh (keep saved UI state) from a dashboard restart (reset it).
STARTED_MS = now_ms()


def log(msg: str) -> None:
    print(f"[dashboard] {msg}", flush=True)


# --------------------------------------------------------------------------
# Shared state
# --------------------------------------------------------------------------


class State:
    """Thread-safe snapshot of all collector sections + notification feed.

    When a DashboardStore is provided, notifications are persisted to it and
    the most recent ones are reloaded on startup, so the feed (including the
    status of pending OpenCode questions) survives restarts.
    """

    def __init__(self, store: DashboardStore = None) -> None:
        self.lock = threading.Lock()
        self.store = store
        self.data = {
            "hardware": {"cpu": {}, "ram": {}, "gpus": [], "gpu_error": None},
            "llamacpp": {"connected": False},
            "opencode": {"connected": False},
            "notifications": [],
        }
        self._last_note = None  # (kind, text, ts) for dedupe
        self._seen_event_ids = set()
        self._event_id_order = deque()
        self._viewed = {}  # session_id -> viewed_ms for sessions the user opened
        self._done_states = {}  # session_id -> dashboard-only 0/1 override
        if store is not None:
            self._viewed.update(store.viewed_sessions())
            # recent_notifications is newest-first; the in-memory feed appends.
            for note in reversed(store.recent_notifications(MAX_NOTIFICATIONS)):
                self.data["notifications"].append(note)
                if note.get("event_id"):
                    self._seen_event_ids.add(note["event_id"])
                    self._event_id_order.append(note["event_id"])

    def update(self, section: str, payload: dict) -> None:
        with self.lock:
            self.data[section] = payload

    def notify(
        self,
        kind: str,
        text: str,
        detail: str = "",
        event_id: str = "",
        session_id: str = "",
        form_id: str = "",
        open_url: str = "",
    ) -> None:
        ts = now_ms()
        with self.lock:
            if event_id and event_id in self._seen_event_ids:
                return
            last = self._last_note
            if (
                not event_id
                and last
                and last[0] == kind
                and last[1] == text
                and ts - last[2] < 3000
            ):
                return
            self._last_note = (kind, text, ts)
            notes = self.data["notifications"]
            note = {"ts": ts, "kind": kind, "text": text, "detail": detail}
            if open_url:
                note["open_url"] = open_url
            if event_id:
                note["event_id"] = event_id
                self._seen_event_ids.add(event_id)
                self._event_id_order.append(event_id)
                if len(self._event_id_order) > 256:
                    expired_id = self._event_id_order.popleft()
                    self._seen_event_ids.discard(expired_id)
            if session_id:
                # Linked notes (completions, failures) carry only a session id;
                # question notes additionally carry the form id and its status.
                note["session_id"] = session_id
                if form_id:
                    note["form_id"] = form_id
                    note["form_status"] = "pending"
            if self.store is not None:
                result, note_id = self.store.record_notification(note)
                if result == "duplicate":
                    return
                if note_id is not None:
                    note["id"] = note_id
            notes.append(note)
            if len(notes) > MAX_NOTIFICATIONS:
                del notes[:-MAX_NOTIFICATIONS]

    def set_form_status(self, session_id: str, form_id: str, status: str) -> None:
        """Update the matching question notification after OpenCode settles it."""
        with self.lock:
            for note in self.data["notifications"]:
                if note.get("session_id") == session_id and note.get("form_id") == form_id:
                    note["form_status"] = status
        if self.store is not None:
            self.store.set_form_status(session_id, form_id, status)

    def mark_session_viewed(self, session_id: str) -> None:
        """Record that the user opened a session; it ages at once.

        Ages the session card (blue to grey) and dims its notification rows;
        pending questions keep their attention color until they are settled.
        """
        if not session_id:
            return
        ts = now_ms()
        with self.lock:
            self._viewed[session_id] = ts
            for note in self.data["notifications"]:
                if (
                    note.get("session_id") == session_id
                    and not note.get("viewed_ms")
                    and note.get("form_status") != "pending"
                ):
                    note["viewed_ms"] = ts
        if self.store is not None:
            self.store.mark_session_viewed(session_id)

    def clear_session_viewed(self, session_id: str) -> None:
        """A session that runs again reads fresh until it is opened once more."""
        if not session_id:
            return
        with self.lock:
            self._viewed.pop(session_id, None)
        if self.store is not None:
            self.store.clear_session_viewed(session_id)

    def set_session_done(self, session_id: str, done: bool | None) -> bool:
        """Persist a dashboard-only Done choice without changing OpenCode state."""
        if not session_id:
            return False
        if self.store is not None:
            if not self.store.set_session_done(session_id, done):
                return False
        else:
            with self.lock:
                if not any(
                    row.get("id") == session_id
                    for row in self.data.get("opencode", {}).get("sessions", [])
                ):
                    return False
        with self.lock:
            self._done_states[session_id] = 1 if done else 0
        return True

    def snapshot(self) -> dict:
        with self.lock:
            data = json.loads(json.dumps(self.data))
            viewed = dict(self._viewed)
            done_states = dict(self._done_states)
        session_rows = data.get("opencode", {}).get("sessions", [])
        pending_sessions = {
            note.get("session_id")
            for note in data.get("notifications", [])
            if note.get("session_id") and note.get("form_status") == "pending"
        }
        if self.store is not None:
            done_states.update(
                self.store.session_done_states(row.get("id") for row in session_rows)
            )
        # The collector rebuilds session rows every poll, so the viewed state
        # is merged back in here rather than living in the rows themselves.
        for row in session_rows:
            viewed_ms = viewed.get(row.get("id"))
            if viewed_ms:
                row["viewed_ms"] = viewed_ms
            if row.get("id") in done_states and done_states[row.get("id")] is not None:
                row["done_state"] = done_states[row["id"]]
            row["has_question"] = row.get("id") in pending_sessions
        data["server"] = {"started_ms": STARTED_MS}
        return data

    def session_label(self, session_id: str):
        """Best-effort (title, agent) lookup for a session id."""
        with self.lock:
            for row in self.data.get("opencode", {}).get("sessions", []):
                if row.get("id") == session_id:
                    return row.get("title", ""), row.get("agent", "")
        return None, None


# --------------------------------------------------------------------------
# Small HTTP helper
# --------------------------------------------------------------------------


def http_json(url: str, password: str = "", timeout: float = 3.0):
    req = urllib.request.Request(url)
    if password:
        token = base64.b64encode(f"opencode:{password}".encode()).decode()
        req.add_header("Authorization", f"Basic {token}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def opencode_api_request(url: str, password: str, method: str, body=None):
    """Call a local OpenCode API route using server-side credentials."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if password:
        token = base64.b64encode(f"opencode:{password}".encode()).decode()
        req.add_header("Authorization", f"Basic {token}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=8) as resp:
        payload = resp.read()
    return json.loads(payload.decode()) if payload else {}


def valid_form_answer(answer) -> bool:
    """Accept OpenCode's field-keyed scalar or string-array answer values."""
    if not isinstance(answer, dict) or not answer or len(answer) > 100:
        return False
    for key, value in answer.items():
        if not isinstance(key, str) or not key or len(key) > 200:
            return False
        if isinstance(value, str):
            if len(value) > 100_000:
                return False
        elif isinstance(value, (bool, int)) or (isinstance(value, float) and math.isfinite(value)):
            continue
        elif isinstance(value, list):
            if len(value) <= 100 and all(
                isinstance(item, str) and len(item) <= 10_000 for item in value
            ):
                continue
            return False
        else:
            return False
    return True


def unwrap(payload):
    """OpenCode endpoints return bare values or {location?, data, cursor?} wrappers."""
    if isinstance(payload, dict) and "data" in payload:
        return payload["data"]
    return payload


def unwrap_page(payload):
    """Return (data, next_cursor) from a paginated {data, cursor} wrapper."""
    if isinstance(payload, dict) and isinstance(payload.get("data"), list):
        cursor = payload.get("cursor")
        next_cursor = cursor.get("next") if isinstance(cursor, dict) else None
        return payload["data"], next_cursor
    if isinstance(payload, list):
        return payload, None
    return [], None


def find_plan_agent(available_agents):
    """Pick the eligible Plan agent from an OpenCode agent listing."""
    return next(
        (
            agent
            for agent in (available_agents if isinstance(available_agents, list) else [])
            if isinstance(agent, dict)
            and isinstance(agent.get("id"), str)
            and isinstance(agent.get("name"), str)
            and not agent.get("hidden", False)
            and agent.get("mode") in (None, "primary", "all")
            and (agent["id"].casefold() == "plan" or agent["name"].casefold() == "plan")
        ),
        None,
    )


# Retryable failures treated by collectors as "remote endpoint unavailable".
NETWORK_ERRORS = (urllib.error.URLError, OSError, ValueError, TimeoutError)


# --------------------------------------------------------------------------
# Hardware collector (CPU, RAM, GPUs)
# --------------------------------------------------------------------------


def find_nvidia_smi():
    found = shutil.which("nvidia-smi")
    if found:
        return found
    for candidate in (
        "/usr/lib/wsl/lib/nvidia-smi",
        "/usr/bin/nvidia-smi",
        "/usr/local/cuda/bin/nvidia-smi",
    ):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


NVIDIA_SMI = find_nvidia_smi()
GPU_QUERY = (
    "index,name,utilization.gpu,utilization.memory,"
    "memory.used,memory.total,temperature.gpu,power.draw"
)


def read_proc_stat():
    """Return (idle_ticks, total_ticks) from the aggregate /proc/stat line."""
    with open("/proc/stat") as fh:
        parts = fh.readline().split()[1:]
    vals = [int(x) for x in parts]
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    return idle, sum(vals)


def cpu_delta_percent(prev, cur):
    """CPU utilization between two (idle, total) samples, clamped to 0..100."""
    if not prev or cur[1] <= prev[1]:
        return 0.0
    d_idle = cur[0] - prev[0]
    d_total = cur[1] - prev[1]
    if d_total <= 0:
        return 0.0
    return max(0.0, min(100.0, 100.0 * (1.0 - d_idle / d_total)))


def parse_meminfo(text):
    """Parse /proc/meminfo content into {total_mb, used_mb, percent}."""
    info = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        fields = rest.strip().split()
        if key and fields:
            info[key] = int(fields[0])  # kB
    total = info.get("MemTotal", 0)
    avail = info.get("MemAvailable", info.get("MemFree", 0))
    used = max(0, total - avail)
    return {
        "total_mb": total // 1024,
        "used_mb": used // 1024,
        "percent": round(100.0 * used / total, 1) if total else 0.0,
    }


def parse_nvidia_smi_output(text):
    """Parse `nvidia-smi --query-gpu ... --format=csv,noheader,nounits` output."""

    def num(value):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    gpus = []
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 8:
            continue
        cells = [c.strip() for c in row]
        mem_total = num(cells[5])
        mem_used = num(cells[4])
        gpus.append(
            {
                "index": int(num(cells[0]) or 0),
                "name": cells[1],
                "util": num(cells[2]),
                "mem_util": num(cells[3]),
                "mem_used_mb": mem_used,
                "mem_total_mb": mem_total,
                "mem_percent": round(100.0 * mem_used / mem_total, 1)
                if mem_used is not None and mem_total
                else None,
                "temp_c": num(cells[6]),
                "power_w": num(cells[7]),
            }
        )
    return gpus


class HardwareCollector:
    def __init__(self, state: State) -> None:
        self.state = state
        self.cpu_prev = None  # (idle, total)
        self.gpu_last_alert = {}  # index -> ts

    def _cpu_percent(self) -> float:
        cur = read_proc_stat()
        pct = cpu_delta_percent(self.cpu_prev, cur)
        self.cpu_prev = cur
        return pct

    @staticmethod
    def _loadavg() -> float:
        try:
            with open("/proc/loadavg") as fh:
                return float(fh.read().split()[0])
        except (OSError, ValueError, IndexError):
            return 0.0

    @staticmethod
    def _ram():
        with open("/proc/meminfo") as fh:
            return parse_meminfo(fh.read())

    def _gpus(self):
        if not NVIDIA_SMI:
            return [], "nvidia-smi not found"
        try:
            # argv is built entirely from constants; NVIDIA_SMI comes from
            # PATH or known absolute locations, never from user input.
            proc = subprocess.run(  # noqa: S603
                [NVIDIA_SMI, f"--query-gpu={GPU_QUERY}", "--format=csv,noheader,nounits"],
                capture_output=True,
                text=True,
                timeout=6,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return [], f"nvidia-smi failed: {exc}"
        if proc.returncode != 0:
            return [], "nvidia-smi failed"
        return parse_nvidia_smi_output(proc.stdout), None

    def _check_gpu_alerts(self, gpus) -> None:
        ts = now_ms()
        for gpu in gpus:
            idx = gpu["index"]
            pct = gpu.get("mem_percent")
            if pct is None or pct < GPU_VRAM_ALERT_PCT:
                continue
            if ts - self.gpu_last_alert.get(idx, 0) < GPU_ALERT_COOLDOWN_S * 1000:
                continue
            self.gpu_last_alert[idx] = ts
            self.state.notify(
                "gpu",
                f"GPU {idx} VRAM above {GPU_VRAM_ALERT_PCT:.0f}%",
                f"{gpu['mem_used_mb']:.0f} / {gpu['mem_total_mb']:.0f} MiB "
                f"({pct:.0f}%) · {gpu['name']}",
            )

    def collect(self) -> None:
        cpu = {
            "percent": round(self._cpu_percent(), 1),
            "cores": os.cpu_count(),
            "load1": self._loadavg(),
        }
        gpus, gpu_error = self._gpus()
        self._check_gpu_alerts(gpus)
        self.state.update(
            "hardware",
            {"cpu": cpu, "ram": self._ram(), "gpus": gpus, "gpu_error": gpu_error, "ts": now_ms()},
        )


# --------------------------------------------------------------------------
# llama.cpp collector
# --------------------------------------------------------------------------


def slot_totals(slots):
    """Aggregate llama.cpp /slots entries into token/context counters."""
    return {
        "prompt": sum(s.get("n_prompt_tokens_processed") or 0 for s in slots),
        "decoded": sum(
            sum(seg.get("n_decoded") or 0 for seg in (s.get("next_token") or [])) for s in slots
        ),
        "cached": sum(s.get("n_prompt_tokens_cache") or 0 for s in slots),
        "ctx_total": sum(s.get("n_ctx") or 0 for s in slots),
        "processing": sum(1 for s in slots if s.get("is_processing")),
    }


def token_rates(prev, totals, now):
    """(prompt_tok_s, gen_tok_s) between the previous sample and this one."""
    if not prev:
        return 0.0, 0.0
    dt = max(0.001, now - prev[0])
    return (
        max(0.0, totals["prompt"] - prev[1]) / dt,
        max(0.0, totals["decoded"] - prev[2]) / dt,
    )


class LlamaCollector:
    def __init__(self, state: State) -> None:
        self.state = state
        self.prev_totals = None  # (ts, prompt, gen)
        self.ema_prompt = 0.0
        self.ema_gen = 0.0
        self.props = {}
        self.props_ts = 0.0
        self.was_connected = None

    def _fetch_props(self, now: float) -> None:
        if now - self.props_ts < 20:
            return
        try:
            self.props = http_json(f"{LLAMA_URL}/props", timeout=4)
        except NETWORK_ERRORS as exc:
            log(f"llama.cpp /props unavailable: {exc}")  # keep old values, retry later
        self.props_ts = now

    def collect(self) -> None:
        now = time.time()
        try:
            health = http_json(f"{LLAMA_URL}/health", timeout=3)
            slots = http_json(f"{LLAMA_URL}/slots", timeout=3)
            if not isinstance(slots, list):
                slots = []
        except NETWORK_ERRORS as exc:
            self.state.update(
                "llamacpp",
                {"connected": False, "error": str(exc), "url": LLAMA_URL, "ts": now_ms()},
            )
            self._maybe_notify(False)
            self.prev_totals = None
            return

        self._fetch_props(now)
        totals = slot_totals(slots)
        rate_p, rate_g = token_rates(self.prev_totals, totals, now)
        self.ema_prompt = rate_p if not self.prev_totals else 0.6 * self.ema_prompt + 0.4 * rate_p
        self.ema_gen = rate_g if not self.prev_totals else 0.6 * self.ema_gen + 0.4 * rate_g
        self.prev_totals = (now, totals["prompt"], totals["decoded"])

        props = self.props or {}
        model_path = props.get("model_path") or ""
        sleeping = bool(props.get("is_sleeping"))

        self.state.update(
            "llamacpp",
            {
                "connected": True,
                "status": health.get("status", "unknown") if isinstance(health, dict) else "ok",
                "sleeping": sleeping,
                "model": os.path.basename(model_path) if model_path else None,
                "alias": props.get("model_alias"),
                "build": props.get("build_info"),
                "slots_total": len(slots),
                "slots_processing": totals["processing"],
                "prompt_tok_s": round(self.ema_prompt, 1),
                "gen_tok_s": round(self.ema_gen, 1),
                "ctx_used": totals["prompt"] + totals["decoded"],
                "ctx_total": totals["ctx_total"],
                "cached_tokens": totals["cached"],
                "url": LLAMA_URL,
                "ts": now_ms(),
            },
        )
        self._maybe_notify(True)

    def _maybe_notify(self, connected: bool) -> None:
        if self.was_connected is None:
            self.was_connected = connected
            return
        if connected != self.was_connected:
            self.was_connected = connected
            if connected:
                self.state.notify("system", "llama.cpp connected", LLAMA_URL)
            else:
                self.state.notify("warn", "llama.cpp disconnected", LLAMA_URL)


# --------------------------------------------------------------------------
# OpenCode collector
# --------------------------------------------------------------------------


def opencode_auth():
    """Return (url, password) for the local OpenCode service."""
    if OPENCODE_URL and OPENCODE_PASSWORD:
        return OPENCODE_URL, OPENCODE_PASSWORD
    try:
        with open(SERVICE_JSON) as fh:
            doc = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return "", ""  # service not registered (yet) — collectors report it as offline
    url = OPENCODE_URL or doc.get("url", "")
    password = OPENCODE_PASSWORD or doc.get("password", "")
    if url and password:
        return url.rstrip("/"), password
    return "", ""


def session_status(sess, active) -> str:
    """Derive the display status: working / completed / failed / idle."""
    if sess.get("id") in active:
        return "working"
    outcome = sess.get("outcome")
    if outcome == "failed":
        return "failed"
    if outcome:
        return "completed"
    return "idle"


def session_record(sess, active) -> dict:
    """Full persistence record for a session (children included)."""
    toks = sess.get("tokens") or {}
    cache = toks.get("cache") or {}
    when = sess.get("time") or {}
    directory = ((sess.get("location") or {}).get("directory") or "").rstrip("/")
    return {
        "id": sess.get("id", ""),
        "parent_id": sess.get("parentID"),
        "project_id": sess.get("projectID"),
        "directory": directory,
        "title": sess.get("title") or "(untitled)",
        "agent_id": sess.get("agent"),
        "model_id": (sess.get("model") or {}).get("id"),
        "outcome": sess.get("outcome"),
        "status": session_status(sess, active),
        "tokens_in": (toks.get("input") or 0) + (toks.get("reasoning") or 0),
        "tokens_out": toks.get("output") or 0,
        "tokens_reasoning": toks.get("reasoning") or 0,
        "cache_read": cache.get("read") or 0,
        "cache_write": cache.get("write") or 0,
        "cost": float(sess.get("cost") or 0.0),
        "created_ms": when.get("created"),
        "updated_ms": when.get("updated"),
        "busy_ms": when.get("busy"),
    }


def message_usage_record(session_id: str, msg) -> dict:
    """Metadata-only usage record for one OpenCode message.

    Messages carry final token counts, cost, and a creation time, so daily
    totals can be attributed to the day the usage happened. Message and
    reasoning content is never read or stored.
    """
    if not isinstance(msg, dict):
        return None
    msg_id = msg.get("id")
    created = ((msg.get("time") or {}).get("created")) or 0
    if not msg_id or not created:
        return None
    toks = msg.get("tokens") or {}
    cache = toks.get("cache") or {}
    return {
        "id": msg_id,
        "session_id": session_id,
        "day": local_day(created),
        "tokens_in": (toks.get("input") or 0) + (toks.get("reasoning") or 0),
        "tokens_out": toks.get("output") or 0,
        "tokens_reasoning": toks.get("reasoning") or 0,
        "cache_read": cache.get("read") or 0,
        "cache_write": cache.get("write") or 0,
        "cost": float(msg.get("cost") or 0.0),
        "created_ms": created,
    }


def sync_session_usage(
    dashboard_store,
    url: str,
    password: str,
    session_id: str,
    page_limit: int = 100,
    max_pages: int = 40,
) -> int:
    """Persist a session's per-message usage metadata, newest pages first.

    Pages are walked (order=desc) until one arrives entirely unchanged, so a
    steady-state sync costs a single request per session while the first run
    backfills full history. Returns message rows written; network failures
    are logged and return what was written so far.
    """
    if dashboard_store is None or not session_id:
        return 0
    base_endpoint = f"{url}/api/session/{urllib.parse.quote(session_id, safe='')}/message"
    cursor = ""
    written = 0
    try:
        for _ in range(max_pages):
            # The cursor token carries the direction itself, so `order` may
            # only be sent on the first (cursor-less) request.
            endpoint = f"{base_endpoint}?limit={page_limit}"
            if cursor:
                endpoint += "&cursor=" + urllib.parse.quote(cursor, safe="")
            else:
                endpoint += "&order=desc"
            page, cursor = unwrap_page(http_json(endpoint, password, timeout=10))
            records = [
                record
                for record in (message_usage_record(session_id, msg) for msg in page)
                if record
            ]
            changed = dashboard_store.sync_usage_messages(records)
            written += changed
            if not page or not cursor or changed == 0:
                break
        return written
    except NETWORK_ERRORS as exc:
        log(f"usage sync for {session_id} failed: {exc}")
        return written


def build_session_rows(sessions, active, agent_names, limit=MAX_SESSION_ROWS):
    """Merge the session list + active map into display rows (top-level only)."""
    sessions = [s for s in sessions if isinstance(s, dict)]
    sessions.sort(key=lambda s: (s.get("time") or {}).get("updated") or 0, reverse=True)

    rows = []
    for sess in sessions:
        if sess.get("parentID"):
            continue  # skip subagent children
        sid = sess.get("id", "")
        status = session_status(sess, active)
        toks = sess.get("tokens") or {}
        model = (sess.get("model") or {}).get("id") or ""
        directory = ((sess.get("location") or {}).get("directory") or "").rstrip("/")
        rows.append(
            {
                "id": sid,
                "title": sess.get("title") or "(untitled)",
                "agent": agent_names.get(sess.get("agent"), sess.get("agent") or ""),
                "model": model.rsplit("/", 1)[-1] if model else "",
                "status": status,
                "updated": (sess.get("time") or {}).get("updated") or 0,
                "tokens_in": (toks.get("input") or 0) + (toks.get("reasoning") or 0),
                "tokens_out": toks.get("output") or 0,
                "cost": sess.get("cost") or 0.0,
                "directory": os.path.basename(directory) or directory,
            }
        )
        if len(rows) >= limit:
            break
    return rows


def opencode_session_url(server_url: str, session_id: str) -> str:
    """Build the native OpenCode web URL for a session."""
    server_url = server_url.rstrip("/")
    if not server_url or not session_id:
        return ""
    parsed = urllib.parse.urlsplit(server_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""

    encoded_server = base64.b64encode(server_url.encode("utf-8")).decode("ascii").rstrip("=")
    return (
        f"{parsed.scheme}://{parsed.netloc}/server/{urllib.parse.quote(encoded_server, safe='')}"
        f"/session/{urllib.parse.quote(session_id, safe='')}"
    )


def _canonical_project_directory(directory):
    """Return an existing absolute directory in canonical form, or None."""
    if not isinstance(directory, str) or not directory or len(directory) > 4096:
        return None
    if "\x00" in directory:
        return None
    path = Path(directory).expanduser()
    if not path.is_absolute():
        return None
    try:
        canonical = path.resolve(strict=True)
        return canonical if canonical.is_dir() else None
    except (OSError, RuntimeError):
        return None


def project_options(opencode_projects, project_root):
    """Merge OpenCode's known projects with direct workspace folders.

    Only existing directories are exposed. Workspace children that resolve
    outside the configured root (for example symlinks to other locations) are
    excluded. Canonical paths deduplicate projects found through both sources.
    """
    options = {}

    def add(directory, name, source):
        canonical = _canonical_project_directory(directory)
        if canonical is None:
            return
        path = str(canonical)
        row = options.get(path)
        if row is None:
            label = name.strip() if isinstance(name, str) else ""
            options[path] = {
                "directory": path,
                "name": label[:200] or canonical.name or path,
                "sources": [source],
            }
        elif source not in row["sources"]:
            row["sources"].append(source)

    for project in opencode_projects if isinstance(opencode_projects, list) else []:
        if not isinstance(project, dict):
            continue
        add(project.get("canonical"), project.get("name"), "OpenCode")

    root = _canonical_project_directory(str(Path(project_root).expanduser()))
    if root is not None:
        try:
            children = sorted(root.iterdir(), key=lambda child: child.name.casefold())
        except OSError:
            children = []
        for child in children:
            canonical = _canonical_project_directory(str(child))
            if canonical is None or canonical.parent != root:
                continue
            add(str(canonical), canonical.name, "Workspace")

    return sorted(
        options.values(),
        key=lambda row: (row["name"].casefold(), row["directory"].casefold()),
    )


def opencode_project_options():
    """Return eligible locations and OpenCode availability for the dashboard."""
    url, password = opencode_auth()
    remote_projects = []
    connected = bool(url)
    error = "" if connected else "OpenCode is not available."
    if connected:
        try:
            payload = unwrap(http_json(f"{url}/api/project", password, timeout=5))
            if isinstance(payload, list):
                remote_projects = payload
            else:
                connected = False
                error = "OpenCode returned an invalid project list."
        except NETWORK_ERRORS:
            connected = False
            error = "Could not load projects from OpenCode."
    return project_options(remote_projects, PROJECT_ROOT), connected, error


class OpenCodeCollector:
    def __init__(self, state: State, on_reconnect=None) -> None:
        self.state = state
        self.was_connected = None
        self.on_reconnect = on_reconnect  # called when OpenCode comes back
        # session id -> last observed time.updated; sessions whose timestamp
        # advances between polls get their message usage refreshed inline
        self.session_updated = {}

    def collect(self) -> None:
        url, password = opencode_auth()
        if not url:
            self.state.update(
                "opencode",
                {
                    "connected": False,
                    "error": "OpenCode service not found "
                    f"(looked for {SERVICE_JSON}; set OPENCODE_URL/OPENCODE_PASSWORD to override)",
                    "sessions": [],
                    "pending_permissions": 0,
                    "ts": now_ms(),
                },
            )
            self._maybe_notify(False)
            return
        try:
            info = http_json(f"{url}/api/info", password, timeout=4)
            sessions = unwrap(http_json(f"{url}/api/session", password, timeout=6))
            active = unwrap(http_json(f"{url}/api/session/active", password, timeout=4)) or {}
            agents = unwrap(http_json(f"{url}/api/agent", password, timeout=4)) or []
            perms = unwrap(http_json(f"{url}/api/permission/request", password, timeout=4)) or []
        except NETWORK_ERRORS as exc:
            self.state.update(
                "opencode",
                {
                    "connected": False,
                    "error": str(exc),
                    "sessions": [],
                    "pending_permissions": 0,
                    "ts": now_ms(),
                },
            )
            self._maybe_notify(False)
            return

        if isinstance(sessions, dict):
            sessions = list(sessions.values())

        agent_names = {}
        for agent in agents:
            if isinstance(agent, dict) and agent.get("id"):
                agent_names[agent["id"]] = agent.get("name") or agent["id"]

        rows = build_session_rows(sessions, active, agent_names)
        for row in rows:
            row["open_url"] = opencode_session_url(url, row["id"])

        if self.state.store is not None:
            # Persist everything seen this poll (children included) so cost
            # and token history accumulates between full syncs.
            self.state.store.upsert_agents(
                [
                    {"id": agent["id"], "name": agent.get("name") or agent["id"]}
                    for agent in agents
                    if isinstance(agent, dict) and agent.get("id")
                ]
            )
            self.state.store.upsert_sessions(
                [session_record(s, active) for s in sessions if isinstance(s, dict)]
            )
            # Refresh per-message usage for sessions that advanced since the
            # last poll; first sightings wait for the full sync's backfill.
            for sess in sessions:
                if not isinstance(sess, dict):
                    continue
                sid = sess.get("id")
                when = (sess.get("time") or {}).get("updated") or 0
                previous = self.session_updated.get(sid)
                self.session_updated[sid] = when
                if previous is not None and when > previous:
                    sync_session_usage(self.state.store, url, password, sid)

        self.state.update(
            "opencode",
            {
                "connected": True,
                "version": info.get("version"),
                "hostname": info.get("hostname"),
                "url": url,
                "sessions": rows,
                "agents": agent_names,
                "pending_permissions": len(perms) if isinstance(perms, list) else 0,
                "ts": now_ms(),
            },
        )
        self._maybe_notify(True)

    def _maybe_notify(self, connected: bool) -> None:
        if self.was_connected is None:
            self.was_connected = connected
            return
        if connected != self.was_connected:
            self.was_connected = connected
            if connected:
                self.state.notify("system", "OpenCode connected")
                if self.on_reconnect is not None:
                    self.on_reconnect()
            else:
                self.state.notify("warn", "OpenCode disconnected")


# --------------------------------------------------------------------------
# Session history sync (full backfill into the store)
# --------------------------------------------------------------------------


def fetch_all_sessions(url, password, limit=SYNC_PAGE_LIMIT, max_pages=MAX_SYNC_PAGES):
    """Walk /api/session pages (newest first) until the listing is exhausted.

    Returns (sessions, complete); complete is False when the page cap was hit,
    in which case callers must not treat absent sessions as deleted.
    """
    sessions = []
    cursor = ""
    for _ in range(max_pages):
        endpoint = f"{url}/api/session?order=desc&limit={limit}"
        if cursor:
            endpoint += "&cursor=" + urllib.parse.quote(cursor, safe="")
        payload = http_json(endpoint, password, timeout=15)
        page, cursor = unwrap_page(payload)
        sessions.extend(s for s in page if isinstance(s, dict))
        if not cursor:
            return sessions, True
    return sessions, False


def full_sync(state: State, url: str, password: str) -> None:
    """Backfill every OpenCode session (children and archived included).

    Sessions stored locally but absent from the complete upstream listing are
    flagged deleted but retained, and pending question notifications are
    reconciled against forms that were settled while the dashboard was down.
    """
    store = state.store
    if store is None:
        return
    sessions, complete = fetch_all_sessions(url, password)
    active = unwrap(http_json(f"{url}/api/session/active", password, timeout=6)) or {}
    if not isinstance(active, dict):
        active = {}
    agents = unwrap(http_json(f"{url}/api/agent", password, timeout=6)) or []
    if not isinstance(agents, list):
        agents = []

    records = [session_record(s, active) for s in sessions if isinstance(s, dict)]
    store.upsert_agents(
        [
            {"id": a["id"], "name": a.get("name") or a["id"]}
            for a in agents
            if isinstance(a, dict) and a.get("id")
        ]
    )
    store.upsert_sessions(records)
    removed = 0
    if complete:
        removed = store.mark_unseen_deleted({r["id"] for r in records})
    usage_rows = 0
    for sess in sessions:
        if isinstance(sess, dict) and sess.get("id"):
            usage_rows += sync_session_usage(store, url, password, sess["id"])
    # Marks that this dashboard run finished a full usage backfill; the
    # frontend shows "collecting history" until it sees a fresh marker.
    store.set_meta("usage_sync_ms", now_ms())
    log(
        f"session sync: {len(records)} sessions stored, {removed} flagged deleted, "
        f"{usage_rows} usage messages"
    )
    reconcile_pending_forms(state, url, password)


def reconcile_pending_forms(state: State, url: str, password: str) -> None:
    """Settle stored question notifications whose forms OpenCode already closed.

    OpenCode's event stream is volatile, so replies or cancellations that
    happened while the dashboard was down are recovered here by re-reading
    each pending form: a settled form reports state.status answered/cancelled,
    and a missing (404/410) form is marked closed.
    """
    store = state.store
    if store is None:
        return
    for note in store.pending_form_notes():
        session_id = note.get("session_id") or ""
        form_id = note.get("form_id") or ""
        if not (session_id and form_id):
            continue
        endpoint = (
            f"{url}/api/session/{urllib.parse.quote(session_id, safe='')}"
            f"/form/{urllib.parse.quote(form_id, safe='')}"
        )
        try:
            result = unwrap(opencode_api_request(endpoint, password, "GET"))
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code in (404, 410):
                state.set_form_status(session_id, form_id, "closed")
            continue
        except NETWORK_ERRORS:
            continue  # unreachable right now — retry on the next sync
        if isinstance(result, dict):
            status = ((result.get("state") or {}).get("status") or "").lower()
            if status in ("answered", "cancelled"):
                state.set_form_status(session_id, form_id, status)


def sync_loop(state: State, interval: float, wakeup: threading.Event) -> None:
    """Run full_sync on startup, on OpenCode reconnects, and every interval."""
    if state.store is None:
        return
    next_attempt = 0.0  # sync as soon as the service is reachable
    while True:
        now = time.time()
        if now < next_attempt and not wakeup.is_set():
            wakeup.wait(next_attempt - now)
            continue
        wakeup.clear()
        url, password = opencode_auth()
        if not url:
            next_attempt = now + 5  # service not registered (yet)
            continue
        try:
            full_sync(state, url, password)
        except Exception as exc:  # noqa: BLE001 — last resort: the syncer must never die
            log(f"session sync failed: {exc}")
        next_attempt = time.time() + interval


# --------------------------------------------------------------------------
# OpenCode event listener (SSE -> notifications)
# --------------------------------------------------------------------------

WATCHED_EVENTS = {
    "permission.asked": ("warn", "Permission needed"),
    "form.created": ("question", "Question needs response"),
    "form.replied": ("question", "Question answered"),
    "form.cancelled": ("question", "Question cancelled"),
    "session.execution.succeeded": ("ok", "Session completed"),
    "session.execution.failed": ("err", "Session failed"),
}

# Notification texts whose rows link to the matching OpenCode web UI session.
LINKED_NOTE_TEXTS = {"Session completed", "Session failed"}


def attach_note_links(summary: dict, opencode_url: str) -> None:
    """Rebuild open_url for linked notifications that lack one.

    Notes reloaded from the store after a restart keep their session id but
    not the URL built from the live event stream; /api/summary calls this
    before serving the feed.
    """
    if not opencode_url:
        return
    for note in summary.get("notifications", []):
        if (
            not note.get("open_url")
            and note.get("session_id")
            and note.get("text") in LINKED_NOTE_TEXTS
        ):
            note["open_url"] = opencode_session_url(opencode_url, note["session_id"])


def event_listener(state: State) -> None:
    while True:
        url, password = opencode_auth()
        if not url:
            time.sleep(5)
            continue
        try:
            req = urllib.request.Request(f"{url}/api/event")
            req.add_header("Accept", "text/event-stream")
            token = base64.b64encode(f"opencode:{password}".encode()).decode()
            req.add_header("Authorization", f"Basic {token}")
            with urllib.request.urlopen(req, timeout=90) as resp:
                for raw in resp:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue  # skip heartbeats/comments
                    try:
                        event = json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        continue
                    handle_event(state, event, url)
        except NETWORK_ERRORS:
            time.sleep(5)  # service gone away — reconnect shortly


def handle_event(state: State, event: dict, opencode_url: str = "") -> None:
    etype = event.get("type", "")
    if etype == "session.deleted":
        session_id = (event.get("data") or {}).get("sessionID") or ""
        if session_id and state.store is not None:
            state.store.mark_deleted(session_id)
        return
    if etype not in WATCHED_EVENTS:
        return
    data = event.get("data") or {}
    form = data.get("form") or {}
    if etype in ("form.replied", "form.cancelled"):
        session_id = data.get("sessionID") or form.get("sessionID") or ""
        form_id = data.get("id") or data.get("formID") or form.get("id") or ""
        if session_id and form_id:
            state.set_form_status(
                session_id,
                form_id,
                "answered" if etype == "form.replied" else "cancelled",
            )
        return

    kind, text = WATCHED_EVENTS[etype]
    session_id = form.get("sessionID") or data.get("sessionID") or ""
    title, agent = state.session_label(session_id)
    if title is None:
        title = f"session …{session_id[-6:]}" if session_id else "unknown session"
    detail_bits = [bit for bit in (agent, title) if bit]
    form_id = form.get("id", "") if etype == "form.created" else ""
    event_id = f"{session_id}:{form_id}" if form_id else ""
    # Completed and failed sessions link to the OpenCode web UI, so their
    # notes carry the session id (persisted for restarts) and that link.
    linked = etype in ("session.execution.succeeded", "session.execution.failed")
    if linked and session_id:
        # A new run reads fresh again until the user opens it once more.
        state.clear_session_viewed(session_id)
    open_url = opencode_session_url(opencode_url, session_id) if linked and session_id else ""
    state.notify(
        kind,
        text,
        " · ".join(detail_bits),
        event_id=event_id,
        session_id=session_id if form_id or linked else "",
        form_id=form_id,
        open_url=open_url,
    )


# --------------------------------------------------------------------------
# Authentication
# --------------------------------------------------------------------------


def hash_password(password: str, salt_hex: str, iterations: int) -> str:
    """One-way PBKDF2-HMAC-SHA256 digest of the password, hex-encoded."""
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), iterations
    ).hex()


class AuthManager:
    """The password gate: one stored hash, timed sessions, hard lockout.

    The salted one-way password hash lives in the SQLite store (falling back
    to memory when no store is available), so setup survives restarts while
    the password itself is never stored. Sessions and the consecutive-failure
    counter live in memory only: restarting the dashboard expires every open
    session, clears a lockout, and keeps the configured password.
    """

    def __init__(
        self,
        store: DashboardStore = None,
        session_seconds=None,
        max_failures=None,
        pbkdf2_iterations=None,
    ) -> None:
        self.lock = threading.Lock()
        self.store = store
        self.session_seconds = session_seconds if session_seconds is not None else SESSION_SECONDS
        self.max_failures = max_failures if max_failures is not None else MAX_LOGIN_FAILURES
        self.iterations = pbkdf2_iterations if pbkdf2_iterations is not None else PBKDF2_ITERATIONS
        self._credential = store.get_auth_credential() if store is not None else None
        self._sessions = {}  # token -> expires_ms
        self._failures = 0
        self.locked = False  # five strikes; only a restart clears this

    def is_configured(self) -> bool:
        with self.lock:
            return self._credential is not None

    def set_password(self, password: str) -> bool:
        """Set the first password only; never replace an existing credential."""
        salt_hex = secrets.token_hex(16)
        record = {
            "hash": hash_password(password, salt_hex, self.iterations),
            "salt": salt_hex,
            "iterations": self.iterations,
            "set_ms": now_ms(),
        }
        with self.lock:
            if self._credential is not None:
                return False
            if self.store is not None and not self.store.set_auth_credential_if_absent(record):
                # Another handler may have won setup. Refresh the local view
                # so the HTTP layer can report "already configured."
                self._credential = self.store.get_auth_credential()
                return False
            self._credential = record
        return True

    def verify_password(self, password: str) -> bool:
        record = self._credential
        if record is None:
            return False
        iterations = int(record.get("iterations") or self.iterations)
        digest = hash_password(password, record["salt"], iterations)
        return hmac.compare_digest(digest, record["hash"])

    def create_session(self):
        """(token, expires_ms) — a session lives session_seconds from now."""
        token = secrets.token_urlsafe(32)
        now = now_ms()
        expires = now + self.session_seconds * 1000
        with self.lock:
            self._prune_expired(now)
            self._sessions[token] = expires
        return token, expires

    def validate_session(self, token: str):
        """expires_ms while the token is live, None once it expired."""
        if not token:
            return None
        now = now_ms()
        with self.lock:
            self._prune_expired(now)
            expires = self._sessions.get(token)
        return expires if expires is not None and expires > now else None

    def end_session(self, token: str) -> None:
        with self.lock:
            self._sessions.pop(token, None)

    def _prune_expired(self, now: int) -> None:
        expired = [token for token, expires in self._sessions.items() if expires <= now]
        for token in expired:
            del self._sessions[token]

    def record_failure(self):
        """Count a wrong password; returns (locked, failures_so_far)."""
        with self.lock:
            self._failures += 1
            if self._failures >= self.max_failures:
                self.locked = True
                self._sessions.clear()  # a lockout ends every open session
            return self.locked, self._failures

    def reset_failures(self) -> None:
        with self.lock:
            self._failures = 0


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------


def make_handler(state: State, store: DashboardStore = None, auth: AuthManager = None):
    auth = auth or AuthManager(store)

    class DashboardHandler(BaseHTTPRequestHandler):
        server_version = "AgentDashboard/1.0"

        def log_message(self, *args):
            pass

        def _send(self, code: int, body: bytes, ctype: str, extra_headers=None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for name, value in extra_headers or []:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, code: int, payload: dict, extra_headers=None) -> None:
            self._send(
                code,
                json.dumps(payload).encode(),
                "application/json; charset=utf-8",
                extra_headers,
            )

        def _cookie_token(self):
            """The dashboard session cookie's token, when the browser sent one."""
            for part in self.headers.get("Cookie", "").split(";"):
                name, _, value = part.strip().partition("=")
                if name == AUTH_COOKIE:
                    return value.strip()
            return None

        def _session_cookie(self, token: str, max_age: int):
            secure = "; Secure" if isinstance(self.connection, ssl.SSLSocket) else ""
            return (
                "Set-Cookie",
                f"{AUTH_COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/; "
                f"Max-Age={max_age}{secure}",
            )

        def _cleared_cookie(self):
            secure = "; Secure" if isinstance(self.connection, ssl.SSLSocket) else ""
            return (
                "Set-Cookie",
                f"{AUTH_COOKIE}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0{secure}",
            )

        def _same_origin(self) -> bool:
            """True unless the request carries a foreign Origin header.

            Browsers attach Origin to cross-site POSTs; a mismatch means the
            request did not originate from the dashboard page, so it is
            refused outright. SameSite=Strict already keeps the session
            cookie home; this check is defense in depth.
            """
            origin = self.headers.get("Origin")
            if not origin:
                return True
            return urllib.parse.urlsplit(origin).netloc == self.headers.get("Host", "")

        def _redirect_to_root(self) -> None:
            """Bounce unauthenticated asset requests back to the sign-in page."""
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _allowed(self, path: str, api: bool) -> bool:
            """The password gate; refuses (and answers) by itself."""
            if path in PUBLIC_PATHS or path in PUBLIC_API_PATHS:
                return True
            if auth.locked:
                if api:
                    self._send_json(423, {"error": LOCKED_MESSAGE, "locked": True})
                else:
                    self._redirect_to_root()
                return False
            if auth.validate_session(self._cookie_token()) is None:
                if api:
                    self._send_json(401, {"error": "Sign in to use the dashboard."})
                else:
                    self._redirect_to_root()
                return False
            return True

        def _read_auth_password(self):
            """A {password: str} JSON body of 8-256 characters, else None."""
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return None
            if length <= 0 or length > MAX_AUTH_BODY_BYTES:
                return None
            try:
                payload = json.loads(self.rfile.read(length))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return None
            if not isinstance(payload, dict):
                return None
            password = payload.get("password")
            if not isinstance(password, str):
                return None
            if not MIN_PASSWORD_CHARS <= len(password) <= MAX_PASSWORD_CHARS:
                return None
            return password

        def _grant_session(self, payload: dict) -> None:
            """Sign the browser in and answer 200 with the session cookie."""
            token, expires = auth.create_session()
            remaining = max(1, (expires - now_ms()) // 1000)
            self._send_json(
                200,
                {**payload, "ok": True, "expires_in_s": remaining},
                [self._session_cookie(token, remaining)],
            )

        def _auth_status(self) -> None:
            expiry = auth.validate_session(self._cookie_token())
            self._send_json(
                200,
                {
                    "configured": auth.is_configured(),
                    "authenticated": expiry is not None,
                    "locked": auth.locked,
                    "session_seconds": auth.session_seconds,
                    "expires_in_s": (expiry - now_ms()) // 1000 if expiry is not None else None,
                },
            )

        def _auth_setup(self) -> None:
            if auth.locked:
                self._send_json(423, {"error": LOCKED_MESSAGE, "locked": True})
                return
            if auth.is_configured():
                self._send_json(409, {"error": "A password is already set. Sign in instead."})
                return
            password = self._read_auth_password()
            if password is None:
                self._send_json(400, {"error": PASSWORD_RULES_MESSAGE})
                return
            if not auth.set_password(password):
                if auth.is_configured():
                    self._send_json(409, {"error": "A password is already set. Sign in instead."})
                    return
                self._send_json(500, {"error": "The password could not be saved."})
                return
            auth.reset_failures()
            self._grant_session({"configured": True})

        def _auth_login(self) -> None:
            if auth.locked:
                self._send_json(423, {"error": LOCKED_MESSAGE, "locked": True})
                return
            if not auth.is_configured():
                self._send_json(409, {"error": "No password is set up yet.", "configured": False})
                return
            password = self._read_auth_password()
            if password is None:
                # A malformed body is not a password attempt: refuse it
                # without spending one of the five strikes, so a broken
                # client cannot lock the dashboard on its own.
                self._send_json(400, {"error": PASSWORD_RULES_MESSAGE})
                return
            if auth.verify_password(password):
                auth.reset_failures()
                self._grant_session({})
                return
            locked, failures = auth.record_failure()
            if locked:
                self._send_json(423, {"error": LOCKED_MESSAGE, "locked": True})
                return
            remaining = auth.max_failures - failures
            plural = "" if remaining == 1 else "s"
            self._send_json(
                401,
                {
                    "error": f"Wrong password. {remaining} attempt{plural} left before "
                    "the dashboard locks.",
                    "attempts_left": remaining,
                },
            )

        def _auth_logout(self) -> None:
            token = self._cookie_token()
            if auth.validate_session(token) is None:
                self._send_json(401, {"error": "Sign in to use the dashboard."})
                return
            auth.end_session(token)
            self._send_json(200, {"ok": True}, [self._cleared_cookie()])

        def _form_route(self):
            match = re.fullmatch(
                r"/api/opencode/session/([^/]+)/form/([^/]+)(/reply)?",
                urllib.parse.urlsplit(self.path).path,
            )
            if not match:
                return None
            session_id, form_id, reply = match.groups()
            if not FORM_ID_RE.fullmatch(session_id) or not FORM_ID_RE.fullmatch(form_id):
                return None
            return session_id, form_id, bool(reply)

        def _read_form_answer(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return None
            if length <= 0 or length > MAX_FORM_REPLY_BYTES:
                return None
            try:
                payload = json.loads(self.rfile.read(length))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return None
            if not isinstance(payload, dict) or not valid_form_answer(payload.get("answer")):
                return None
            return {"answer": payload["answer"]}

        def _read_project_directory(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return None
            if length <= 0 or length > MAX_PROJECT_REQUEST_BYTES:
                return None
            try:
                payload = json.loads(self.rfile.read(length))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return None
            if not isinstance(payload, dict):
                return None
            directory = payload.get("directory")
            if not isinstance(directory, str) or not directory or len(directory) > 4096:
                return None
            return directory

        def _project_options(self) -> None:
            projects, connected, error = opencode_project_options()
            self._send_json(
                200,
                {"projects": projects, "connected": connected, "error": error},
            )

        def _warm_opencode_location(self, url: str, password: str, location_query: str) -> bool:
            """Resolve the project location before listing its agents.

            OpenCode registers a directory's location lazily: the first
            /api/agent call for a cold location returns an empty list, so a
            first New-session attempt would report a missing Plan agent.
            GET /api/location resolves the location first; a 404 is not an
            error here — the agent lookup still runs and decides.
            """
            try:
                unwrap(
                    opencode_api_request(f"{url}/api/location?{location_query}", password, "GET")
                )
            except urllib.error.HTTPError as exc:
                status_code = exc.code
                exc.close()
                if status_code == 404:
                    return True
                self._send_json(502, {"error": "Could not load agents for this project."})
                return False
            except NETWORK_ERRORS:
                self._send_json(502, {"error": "Could not reach OpenCode to load agents."})
                return False
            return True

        def _create_session(self) -> None:
            directory = self._read_project_directory()
            if directory is None:
                self._send_json(400, {"error": "Select a valid project."})
                return

            url, password = opencode_auth()
            if not url:
                self._send_json(503, {"error": "OpenCode is not available."})
                return

            projects, connected, _ = opencode_project_options()
            if not connected:
                self._send_json(503, {"error": "Could not verify projects with OpenCode."})
                return
            if directory not in {project["directory"] for project in projects}:
                self._send_json(
                    400,
                    {"error": "That project is no longer available. Refresh and try again."},
                )
                return

            location_query = urllib.parse.urlencode({"location[directory]": directory})
            if not self._warm_opencode_location(url, password, location_query):
                return
            plan_agent = None
            for attempt in range(AGENT_LOOKUP_ATTEMPTS):
                try:
                    available_agents = unwrap(
                        opencode_api_request(f"{url}/api/agent?{location_query}", password, "GET")
                    )
                except urllib.error.HTTPError as exc:
                    exc.close()
                    self._send_json(502, {"error": "Could not load agents for this project."})
                    return
                except NETWORK_ERRORS:
                    self._send_json(502, {"error": "Could not reach OpenCode to load agents."})
                    return
                plan_agent = find_plan_agent(available_agents)
                if plan_agent is not None:
                    break
                if attempt + 1 < AGENT_LOOKUP_ATTEMPTS:
                    time.sleep(AGENT_LOOKUP_RETRY_SECONDS)
            if plan_agent is None:
                self._send_json(
                    409,
                    {"error": "This project does not have an available Plan agent."},
                )
                return

            try:
                result = unwrap(
                    opencode_api_request(
                        f"{url}/api/session",
                        password,
                        "POST",
                        {
                            "location": {"directory": directory},
                            "agent": plan_agent["id"],
                        },
                    )
                )
            except urllib.error.HTTPError as exc:
                exc.close()
                self._send_json(502, {"error": "OpenCode could not create the session."})
                return
            except NETWORK_ERRORS:
                self._send_json(502, {"error": "Could not reach OpenCode to create the session."})
                return

            session_id = result.get("id") if isinstance(result, dict) else None
            if not isinstance(session_id, str) or not FORM_ID_RE.fullmatch(session_id):
                self._send_json(502, {"error": "OpenCode returned an invalid session."})
                return
            open_url = opencode_session_url(url, session_id)
            if not open_url:
                self._send_json(502, {"error": "Could not build the OpenCode session link."})
                return
            self._send_json(
                201,
                {
                    "session_id": session_id,
                    "title": result.get("title") if isinstance(result.get("title"), str) else "",
                    "agent": plan_agent["id"],
                    "open_url": open_url,
                },
            )

        def _serve_transcript(self, query: dict) -> None:
            """Proxy one page of a session's OpenCode message history.

            Read-only: the page flows straight to the browser; nothing is
            persisted. `cursor` is OpenCode's opaque pagination token and
            carries the direction, so `order` is only sent on the first
            (cursor-less) request — same contract as the usage sync.
            """
            match = TRANSCRIPT_ROUTE_RE.fullmatch(urllib.parse.urlsplit(self.path).path)
            session_id = match.group(1) if match else ""
            if not FORM_ID_RE.fullmatch(session_id):
                self._send_json(404, {"error": "Session not found."})
                return
            try:
                limit = int((query.get("limit") or [str(TRANSCRIPT_PAGE_DEFAULT)])[0])
            except ValueError:
                self._send_json(400, {"error": "limit must be an integer."})
                return
            limit = max(1, min(TRANSCRIPT_PAGE_MAX, limit))
            cursor = (query.get("cursor") or [""])[0]
            if cursor and not TRANSCRIPT_CURSOR_RE.fullmatch(cursor):
                self._send_json(400, {"error": "Invalid cursor."})
                return

            url, password = opencode_auth()
            if not url:
                self._send_json(503, {"error": "OpenCode is not available."})
                return
            endpoint = (
                f"{url}/api/session/{urllib.parse.quote(session_id, safe='')}/message?limit={limit}"
            )
            if cursor:
                endpoint += "&cursor=" + urllib.parse.quote(cursor, safe="")
            else:
                endpoint += "&order=desc"
            try:
                result = opencode_api_request(endpoint, password, "GET")
            except urllib.error.HTTPError as exc:
                status_code = exc.code
                exc.close()
                if status_code in (404, 410):
                    self._send_json(404, {"error": "Session not found."})
                elif status_code in (400, 422):
                    self._send_json(400, {"error": "OpenCode rejected this request."})
                else:
                    self._send_json(502, {"error": "OpenCode could not load the conversation."})
                return
            except NETWORK_ERRORS:
                self._send_json(502, {"error": "Could not reach OpenCode."})
                return
            items, next_cursor = unwrap_page(result)
            self._send_json(
                200,
                {
                    "items": items if isinstance(items, list) else [],
                    "cursor": next_cursor if isinstance(next_cursor, str) else None,
                },
            )

        def _transcript_route(self):
            match = TRANSCRIPT_ACTION_ROUTE_RE.fullmatch(urllib.parse.urlsplit(self.path).path)
            if not match:
                return None
            session_id, action = match.groups()
            if not FORM_ID_RE.fullmatch(session_id):
                return None
            return session_id, action

        def _read_transcript_action(self):
            """Read a bounded JSON action body; prompt attachment bytes are never logged."""
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return None
            if length <= 0 or length > MAX_TRANSCRIPT_ACTION_BYTES:
                return None
            try:
                payload = json.loads(self.rfile.read(length))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return None
            return payload if isinstance(payload, dict) else None

        def _transcript_upstream_error(self, exc, action):
            status_code = exc.code
            exc.close()
            if status_code == 404:
                self._send_json(404, {"error": "Session or OpenCode resource not found."})
            elif status_code in (400, 422):
                self._send_json(400, {"error": "OpenCode rejected this request."})
            elif status_code == 409:
                self._send_json(
                    409,
                    {
                        "error": (
                            "OpenCode could not apply this action in the session's current state."
                        )
                    },
                )
            else:
                description = {
                    "agent": "switch the session agent",
                    "model": "switch the session model",
                    "prompt": "accept the reply",
                    "compact": "compact the session",
                    "load the session": "load the session",
                    "load available agents": "load available agents",
                }.get(action, action)
                self._send_json(502, {"error": f"OpenCode could not {description}."})

        def _serve_transcript_choices(self, session_id):
            """Return the session's current choices and project agents/models."""
            url, password = opencode_auth()
            if not url:
                self._send_json(503, {"error": "OpenCode is not available."})
                return
            session_endpoint = f"{url}/api/session/{urllib.parse.quote(session_id, safe='')}"
            try:
                session = unwrap(opencode_api_request(session_endpoint, password, "GET"))
            except urllib.error.HTTPError as exc:
                self._transcript_upstream_error(exc, "load the session")
                return
            except NETWORK_ERRORS:
                self._send_json(502, {"error": "Could not reach OpenCode."})
                return
            if not isinstance(session, dict):
                self._send_json(502, {"error": "OpenCode returned an invalid session."})
                return
            location = session.get("location")
            directory = location.get("directory") if isinstance(location, dict) else None
            if not isinstance(directory, str) or not directory:
                self._send_json(502, {"error": "OpenCode did not return the session project."})
                return
            query = urllib.parse.urlencode({"location[directory]": directory})
            try:
                result = unwrap(opencode_api_request(f"{url}/api/agent?{query}", password, "GET"))
            except urllib.error.HTTPError as exc:
                self._transcript_upstream_error(exc, "load available agents")
                return
            except NETWORK_ERRORS:
                self._send_json(502, {"error": "Could not reach OpenCode."})
                return
            if not isinstance(result, list):
                self._send_json(502, {"error": "OpenCode returned an invalid agent list."})
                return
            agents = []
            for agent in result:
                if (
                    not isinstance(agent, dict)
                    or not isinstance(agent.get("id"), str)
                    or not isinstance(agent.get("name"), str)
                    or agent.get("hidden", False)
                    or agent.get("mode") not in (None, "primary", "all")
                ):
                    continue
                item = {
                    "id": agent["id"],
                    "name": agent["name"],
                    "mode": agent.get("mode"),
                }
                configured_model = agent.get("model")
                configured_model_id = None
                if isinstance(configured_model, dict):
                    configured_model_id = configured_model.get("id")
                    if not isinstance(configured_model_id, str):
                        configured_model_id = configured_model.get("modelID")
                if (
                    isinstance(configured_model, dict)
                    and isinstance(configured_model_id, str)
                    and 1 <= len(configured_model_id) <= 200
                    and isinstance(configured_model.get("providerID"), str)
                    and 1 <= len(configured_model["providerID"]) <= 200
                    and not any(
                        ord(char) < 32
                        for value in (configured_model_id, configured_model["providerID"])
                        for char in value
                    )
                ):
                    item["model"] = {
                        "id": configured_model_id,
                        "providerID": configured_model["providerID"],
                        **(
                            {"variant": configured_model["variant"]}
                            if isinstance(configured_model.get("variant"), str)
                            and len(configured_model["variant"]) <= 200
                            and not any(ord(char) < 32 for char in configured_model["variant"])
                            else {}
                        ),
                    }
                agents.append(item)
            model_error = ""
            try:
                model_result = unwrap(
                    opencode_api_request(f"{url}/api/model?{query}", password, "GET")
                )
            except urllib.error.HTTPError as exc:
                exc.close()
                model_result = []
                model_error = "Could not load available models from OpenCode."
            except NETWORK_ERRORS:
                model_result = []
                model_error = "Could not reach OpenCode to load models."
            if not isinstance(model_result, list):
                model_result = []
                model_error = "OpenCode returned an invalid model list."
            models = [
                {
                    "id": model["id"],
                    "providerID": model["providerID"],
                    "modelID": model.get("modelID", model["id"]),
                    "name": model["name"],
                    "status": model.get("status", "active"),
                }
                for model in model_result
                if isinstance(model, dict)
                and isinstance(model.get("id"), str)
                and isinstance(model.get("providerID"), str)
                and isinstance(model.get("name"), str)
                and model.get("enabled") is not False
                and model.get("status") != "deprecated"
            ]
            current_model = session.get("model")
            model_ref = (
                {
                    "id": current_model["id"],
                    "providerID": current_model["providerID"],
                    **(
                        {"variant": current_model["variant"]}
                        if isinstance(current_model.get("variant"), str)
                        else {}
                    ),
                }
                if isinstance(current_model, dict)
                and isinstance(current_model.get("id"), str)
                and isinstance(current_model.get("providerID"), str)
                else None
            )
            self._send_json(
                200,
                {
                    "agents": agents,
                    "agent": session.get("agent") if isinstance(session.get("agent"), str) else "",
                    "models": models,
                    "model": model_ref,
                    "model_error": model_error,
                },
            )

        def _proxy_transcript_action(self, session_id, action):
            """Proxy prompt, agent-switch, or context-compaction requests."""
            payload = self._read_transcript_action()
            if payload is None:
                self._send_json(400, {"error": "A valid request body is required."})
                return

            if action == "prompt":
                text = payload.get("text")
                message_id = payload.get("id")
                files = payload.get("files", [])
                try:
                    text_size = len(text.encode("utf-8")) if isinstance(text, str) else 0
                except UnicodeEncodeError:
                    text_size = MAX_TRANSCRIPT_PROMPT_BYTES
                valid_files = isinstance(files, list) and len(files) <= MAX_TRANSCRIPT_IMAGES
                total_image_bytes = 0
                if valid_files:
                    for attachment in files:
                        if not isinstance(attachment, dict) or set(attachment) - {
                            "uri",
                            "mime",
                            "name",
                        }:
                            valid_files = False
                            break
                        uri = attachment.get("uri")
                        mime = attachment.get("mime")
                        name = attachment.get("name", "")
                        match = (
                            re.fullmatch(
                                r"data:(image/(?:jpeg|png|webp));base64,([A-Za-z0-9+/]*={0,2})",
                                uri,
                            )
                            if isinstance(uri, str)
                            else None
                        )
                        if (
                            not match
                            or match.group(1) != mime
                            or mime not in TRANSCRIPT_IMAGE_MIMES
                            or len(match.group(2)) > ((MAX_TRANSCRIPT_IMAGE_BYTES + 2) // 3) * 4
                            or not isinstance(name, str)
                            or len(name) > 200
                            or any(ord(char) < 32 for char in name)
                        ):
                            valid_files = False
                            break
                        try:
                            image = base64.b64decode(match.group(2), validate=True)
                        except (ValueError, binascii.Error):
                            valid_files = False
                            break
                        if (
                            not image
                            or len(image) > MAX_TRANSCRIPT_IMAGE_BYTES
                            or total_image_bytes + len(image) > MAX_TRANSCRIPT_IMAGES_TOTAL_BYTES
                        ):
                            valid_files = False
                            break
                        total_image_bytes += len(image)
                if (
                    set(payload) - {"id", "text", "files"}
                    or not isinstance(text, str)
                    or (not text.strip() and not files)
                    or "\x00" in text
                    or text_size > MAX_TRANSCRIPT_PROMPT_BYTES - 512
                    or not isinstance(message_id, str)
                    or not TRANSCRIPT_MESSAGE_ID_RE.fullmatch(message_id)
                    or not valid_files
                ):
                    self._send_json(400, {"error": "A valid message and retry ID are required."})
                    return
                body = {"id": message_id, "text": text, "delivery": "queue"}
                if files:
                    body["files"] = files
            elif action == "agent":
                agent_id = payload.get("agent")
                if (
                    set(payload) != {"agent"}
                    or not isinstance(agent_id, str)
                    or not 1 <= len(agent_id) <= 200
                    or agent_id.strip() != agent_id
                    or any(ord(char) < 32 for char in agent_id)
                ):
                    self._send_json(400, {"error": "A valid agent is required."})
                    return
                body = {"agent": agent_id}
            elif action == "model":
                model = payload.get("model")
                if (
                    set(payload) != {"model"}
                    or not isinstance(model, dict)
                    or set(model) - {"id", "providerID", "variant"}
                    or not isinstance(model.get("id"), str)
                    or not 1 <= len(model["id"]) <= 200
                    or not isinstance(model.get("providerID"), str)
                    or not 1 <= len(model["providerID"]) <= 200
                    or ("variant" in model and not isinstance(model["variant"], str))
                    or ("variant" in model and len(model["variant"]) > 200)
                    or any(
                        ord(char) < 32
                        for value in (model["id"], model["providerID"], model.get("variant", ""))
                        for char in value
                    )
                ):
                    self._send_json(400, {"error": "A valid model is required."})
                    return
                body = {"model": model}
            elif action == "compact":
                message_id = payload.get("id")
                if (
                    set(payload) != {"id"}
                    or not isinstance(message_id, str)
                    or not TRANSCRIPT_MESSAGE_ID_RE.fullmatch(message_id)
                ):
                    self._send_json(400, {"error": "A valid compaction request ID is required."})
                    return
                body = {"id": message_id, "delivery": "steer"}
            else:
                self._send_json(404, {"error": "Not found."})
                return

            url, password = opencode_auth()
            if not url:
                self._send_json(503, {"error": "OpenCode is not available."})
                return
            endpoint = f"{url}/api/session/{urllib.parse.quote(session_id, safe='')}/{action}"
            try:
                opencode_api_request(endpoint, password, "POST", body)
            except urllib.error.HTTPError as exc:
                self._transcript_upstream_error(exc, action)
                return
            except NETWORK_ERRORS:
                self._send_json(
                    502,
                    {"error": "Could not reach OpenCode; delivery is unconfirmed."},
                )
                return
            # Do not echo prompt bodies or persist message/compaction content.
            self._send_json(200, {"ok": True})

        def _proxy_form(self, method: str) -> None:
            route = self._form_route()
            if not route:
                self._send_json(404, {"error": "Form route not found."})
                return
            session_id, form_id, is_reply = route
            if (method == "POST") != is_reply:
                self._send_json(405, {"error": "Method not allowed."})
                return

            body = self._read_form_answer() if is_reply else None
            if is_reply and body is None:
                self._send_json(400, {"error": "A valid form answer is required."})
                return

            url, password = opencode_auth()
            if not url:
                self._send_json(503, {"error": "OpenCode is not available."})
                return
            endpoint = (
                f"{url}/api/session/{urllib.parse.quote(session_id, safe='')}"
                f"/form/{urllib.parse.quote(form_id, safe='')}"
            )
            if is_reply:
                endpoint += "/reply"
            try:
                result = opencode_api_request(endpoint, password, method, body)
            except urllib.error.HTTPError as exc:
                status_code = exc.code
                exc.close()
                if status_code in (404, 410):
                    self._send_json(410, {"error": "This question is no longer pending."})
                elif status_code in (400, 422):
                    self._send_json(400, {"error": "OpenCode rejected this answer."})
                else:
                    self._send_json(502, {"error": "OpenCode could not process this question."})
                return
            except NETWORK_ERRORS:
                self._send_json(502, {"error": "Could not reach OpenCode."})
                return

            if is_reply:
                # Only a successful OpenCode reply confirms the answer.
                state.set_form_status(session_id, form_id, "answered")
            result = unwrap(result)
            self._send_json(200, result if isinstance(result, dict) else {"data": result})

        def _serve_history(self, path: str, query: dict) -> None:
            """Read-only views over the persistent history."""
            if store is None:
                self._send_json(503, {"error": "History storage is not available."})
                return
            if path == "/api/costs":
                month = (query.get("month") or [""])[0].strip()
                if month and not MONTH_RE.fullmatch(month):
                    self._send_json(400, {"error": "month must look like YYYY-MM."})
                    return
                now = now_ms()
                current_month = local_month(now)
                # Month-scoped totals from message history (see month_summary);
                # the daily totals card data rides along regardless of month.
                payload = store.month_summary(month or current_month)
                payload["current_month"] = current_month
                payload["today"] = store.today_usage(now, since_ms=STARTED_MS)
                self._send_json(200, payload)
                return

            def int_param(name, default):
                raw = query.get(name, [str(default)])[0]
                try:
                    return int(raw)
                except ValueError:
                    return None

            limit = int_param("limit", 50)
            offset = int_param("offset", 0)
            if limit is None or offset is None:
                self._send_json(400, {"error": "limit and offset must be integers."})
                return
            limit = max(1, min(200, limit))
            offset = max(0, offset)

            if path == "/api/history/sessions":
                status = (query.get("status") or [""])[0]
                if status and status not in SESSION_STATUSES:
                    self._send_json(400, {"error": "Unknown session status filter."})
                    return
                draft_ids = [
                    item
                    for item in (query.get("drafts") or [""])[0].split(",")
                    if FORM_ID_RE.fullmatch(item)
                ][:50]
                items, total = store.query_sessions(
                    limit=limit,
                    offset=offset,
                    status=status or None,
                    agent_id=(query.get("agent") or [""])[0] or None,
                    model_id=(query.get("model") or [""])[0] or None,
                    project_id=(query.get("project") or [""])[0] or None,
                    q=(query.get("q") or [""])[0] or None,
                    draft_ids=draft_ids,
                )
                oc_url, _ = opencode_auth()
                if oc_url:
                    for item in items:
                        item["open_url"] = opencode_session_url(oc_url, item["id"])
            else:
                kind = (query.get("kind") or [""])[0]
                if kind and kind not in NOTE_KINDS:
                    self._send_json(400, {"error": "Unknown notification kind filter."})
                    return
                items, total = store.query_notifications(
                    limit=limit, offset=offset, kind=kind or None
                )
            self._send_json(200, {"items": items, "total": total, "limit": limit, "offset": offset})

        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            if path == "/api/auth/status":
                self._auth_status()
                return
            if not self._allowed(path, path.startswith("/api/")):
                return
            if TRANSCRIPT_ROUTE_RE.fullmatch(path):
                self._serve_transcript(urllib.parse.parse_qs(parsed.query))
                return
            transcript_route = self._transcript_route()
            if transcript_route:
                session_id, action = transcript_route
                if action != "choices":
                    self._send_json(405, {"error": "Method not allowed."})
                    return
                self._serve_transcript_choices(session_id)
                return
            if path.startswith("/api/opencode/session/"):
                self._proxy_form("GET")
                return
            if path == "/api/opencode/projects":
                self._project_options()
                return
            if path == "/api/summary":
                summary = state.snapshot()
                oc_url, _ = opencode_auth()
                attach_note_links(summary, oc_url)
                expiry = auth.validate_session(self._cookie_token())
                if expiry is not None:
                    # Timestamps are ms; the header shows the remaining time.
                    summary["session"] = {"expires_ms": expiry}
                body = json.dumps(summary).encode()
                self._send(200, body, "application/json; charset=utf-8")
                return
            if path in ("/api/history/sessions", "/api/history/notifications", "/api/costs"):
                self._serve_history(path, urllib.parse.parse_qs(parsed.query))
                return
            if path == "/favicon.ico":
                self._send(204, b"", "text/plain")
                return
            entry = STATIC_FILES.get(path)
            if entry:
                try:
                    body = (PUBLIC_DIR / entry[0]).read_bytes()
                    self._send(200, body, entry[1])
                except FileNotFoundError:
                    self._send(404, b"missing asset", "text/plain")
                return
            self._send(404, b"not found", "text/plain")

        def do_POST(self):
            path = urllib.parse.urlsplit(self.path).path
            if not self._same_origin():
                self._send_json(403, {"error": "Cross-site requests are not allowed."})
                return
            if path == "/api/auth/setup":
                self._auth_setup()
                return
            if path == "/api/auth/login":
                self._auth_login()
                return
            if path == "/api/auth/logout":
                self._auth_logout()
                return
            if not self._allowed(path, True):
                return
            transcript_route = self._transcript_route()
            if transcript_route:
                session_id, action = transcript_route
                if action == "choices":
                    self._send_json(405, {"error": "Method not allowed."})
                    return
                self._proxy_transcript_action(session_id, action)
                return
            viewed = re.fullmatch(r"/api/opencode/session/([^/]+)/viewed", path)
            if viewed:
                session_id = viewed.group(1)
                if not FORM_ID_RE.fullmatch(session_id):
                    self._send_json(404, {"error": "Session not found."})
                    return
                state.mark_session_viewed(session_id)
                self._send_json(200, {"ok": True, "session_id": session_id})
                return
            done = re.fullmatch(r"/api/opencode/session/([^/]+)/done", path)
            if done:
                session_id = done.group(1)
                if not FORM_ID_RE.fullmatch(session_id):
                    self._send_json(404, {"error": "Session not found."})
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    payload = json.loads(self.rfile.read(length)) if 0 < length <= 128 else None
                except (ValueError, json.JSONDecodeError):
                    payload = None
                if (
                    not isinstance(payload, dict)
                    or set(payload) != {"done"}
                    or (payload["done"] is not None and not isinstance(payload["done"], bool))
                ):
                    self._send_json(400, {"error": "A boolean done value is required."})
                    return
                if not state.set_session_done(session_id, payload["done"]):
                    self._send_json(404, {"error": "Session not found."})
                    return
                self._send_json(
                    200, {"ok": True, "session_id": session_id, "done": payload["done"]}
                )
                return
            if path.startswith("/api/opencode/session/"):
                self._proxy_form("POST")
                return
            if path == "/api/opencode/session":
                self._create_session()
                return
            self._send_json(404, {"error": "Not found."})

    return DashboardHandler


# --------------------------------------------------------------------------
# HTTPS
# --------------------------------------------------------------------------


class TlsConfigError(RuntimeError):
    """HTTPS cannot be set up; never serve plain HTTP instead."""


def _tls_subject_alt_names(env) -> str:
    """Return OpenSSL SAN entries for local names/IPs and configured aliases."""
    dns_names = {"localhost"}
    ip_addresses = {"127.0.0.1", "::1"}

    def add_dns_name(value: str, *, configured: bool = False) -> None:
        name = value.strip().rstrip(".")
        labels = name.split(".")
        valid = len(name) <= 253 and all(
            label
            and len(label) <= 63
            and re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", label)
            for label in labels
        )
        if not valid:
            if configured:
                raise TlsConfigError(f"invalid DNS name in DASH_TLS_HOSTNAMES: {value!r}")
            return
        dns_names.add(name.lower())

    hostname = socket.gethostname()
    if hostname:
        add_dns_name(hostname)
        try:
            # A UDP connect selects the local route without sending a packet;
            # include the primary interface address in the certificate SANs.
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.connect(("192.0.2.1", 9))
                local_ip = str(ipaddress.ip_address(probe.getsockname()[0]))
                if not ipaddress.ip_address(local_ip).is_unspecified:
                    ip_addresses.add(local_ip)
        except OSError:
            pass
        try:
            with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as probe:
                probe.connect(("2001:db8::1", 9))
                local_ip = str(ipaddress.ip_address(probe.getsockname()[0].split("%", 1)[0]))
                if not ipaddress.ip_address(local_ip).is_unspecified:
                    ip_addresses.add(local_ip)
        except OSError:
            pass

    for name in env.get("DASH_TLS_HOSTNAMES", "").split(","):
        if name.strip():
            add_dns_name(name, configured=True)
    for value in env.get("DASH_TLS_IPS", "").split(","):
        if not value.strip():
            continue
        try:
            address = value.strip()
            if "%" in address:
                raise ValueError("scoped addresses are not valid certificate SANs")
            ip_addresses.add(str(ipaddress.ip_address(address)))
        except ValueError as exc:
            raise TlsConfigError(f"invalid IP address in DASH_TLS_IPS: {value!r}") from exc

    entries = [f"DNS:{name}" for name in sorted(dns_names)]
    entries.extend(f"IP:{address}" for address in sorted(ip_addresses))
    return ",".join(entries)


def _generate_self_signed_tls_pair(cert_path: Path, key_path: Path, env) -> None:
    """Create a persistent self-signed TLS certificate and private key."""
    try:
        cert_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        cert_path.parent.chmod(0o700)
    except OSError as exc:
        raise TlsConfigError(
            f"cannot create TLS certificate directory {cert_path.parent}: {exc}"
        ) from exc

    lock_path = cert_path.parent / ".certificate-generation.lock"
    try:
        with lock_path.open("a+b") as lock_file:
            os.chmod(lock_path, 0o600)
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            cert_exists = cert_path.is_file()
            key_exists = key_path.is_file()
            if cert_exists and key_exists:
                os.chmod(key_path, 0o600)
                return
            if cert_exists or key_exists:
                raise TlsConfigError(
                    f"incomplete generated TLS certificate pair in {cert_path.parent}; "
                    "remove both generated files to regenerate them"
                )
            openssl = shutil.which("openssl")
            if not openssl:
                raise TlsConfigError(
                    "OpenSSL is required to generate a default HTTPS certificate; "
                    "install OpenSSL or configure DASH_TLS_CERT and DASH_TLS_KEY"
                )

            with tempfile.TemporaryDirectory(prefix=".tls-", dir=cert_path.parent) as tmp:
                tmp_dir = Path(tmp)
                tmp_cert = tmp_dir / "dashboard-cert.pem"
                tmp_key = tmp_dir / "dashboard-key.pem"
                command = [
                    openssl,
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-sha256",
                    "-days",
                    "3650",
                    "-keyout",
                    str(tmp_key),
                    "-out",
                    str(tmp_cert),
                    "-subj",
                    "/CN=llamacpp-dashboard",
                    "-addext",
                    f"subjectAltName={_tls_subject_alt_names(env)}",
                    "-addext",
                    "basicConstraints=critical,CA:TRUE",
                    "-addext",
                    "keyUsage=critical,digitalSignature,keyEncipherment,keyCertSign,cRLSign",
                    "-addext",
                    "extendedKeyUsage=serverAuth",
                ]
                try:
                    subprocess.run(  # noqa: S603 — fixed OpenSSL command, arguments are validated
                        command,
                        check=True,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                except subprocess.CalledProcessError as exc:
                    detail = (exc.stderr or exc.stdout or str(exc)).strip()
                    raise TlsConfigError(
                        f"OpenSSL could not generate a TLS certificate: {detail}"
                    ) from exc
                except (OSError, subprocess.TimeoutExpired) as exc:
                    raise TlsConfigError(
                        f"OpenSSL could not generate a TLS certificate: {exc}"
                    ) from exc

                os.chmod(tmp_key, 0o600)
                os.chmod(tmp_cert, 0o644)
                os.replace(tmp_key, key_path)
                os.replace(tmp_cert, cert_path)
    except TlsConfigError:
        raise
    except OSError as exc:
        raise TlsConfigError(
            f"cannot save generated TLS certificate in {cert_path.parent}: {exc}"
        ) from exc


def load_tls_context(env=None):
    """Build the dashboard SSL context from a configured or generated keypair.

    Configured certificate/key paths are used when provided together. Otherwise
    a persistent self-signed pair is generated under DASH_TLS_DIR. Empty or
    whitespace-only values count as unset. Startup fails on every TLS error;
    the server never silently falls back to plain HTTP.
    """
    if env is None:
        env = os.environ
    cert = env.get("DASH_TLS_CERT", "").strip()
    key = env.get("DASH_TLS_KEY", "").strip()
    if bool(cert) != bool(key):
        missing = "DASH_TLS_CERT" if not cert else "DASH_TLS_KEY"
        raise TlsConfigError(f"HTTPS needs both DASH_TLS_CERT and DASH_TLS_KEY; {missing} is unset")
    if cert and key:
        cert_path = Path(os.path.expanduser(cert))
        key_path = Path(os.path.expanduser(key))
    else:
        configured_dir = env.get("DASH_TLS_DIR", "").strip()
        cert_dir = (
            Path(os.path.expanduser(configured_dir))
            if configured_dir
            else Path.home() / ".local" / "state" / "llamacpp-dashboard" / "certs"
        )
        cert_path = cert_dir / "dashboard-cert.pem"
        key_path = cert_dir / "dashboard-key.pem"
        _generate_self_signed_tls_pair(cert_path, key_path, env)
    for label, path in (("certificate", cert_path), ("key", key_path)):
        if not path.is_file():
            raise TlsConfigError(f"TLS {label} does not exist: {path}")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        context.load_cert_chain(cert_path, key_path)
    except (ssl.SSLError, OSError) as exc:
        raise TlsConfigError(
            f"cannot load TLS certificate/key ({cert_path}, {key_path}): {exc}"
        ) from exc
    return context


def make_server(host, port, handler, tls_context=None):
    """Build the dashboard's ThreadingHTTPServer, TLS-wrapped when a context is given.

    Wrapping the listening socket is the standard-library pattern: accepted
    connections are TLS server-side sockets, so every endpoint the handler
    serves — page assets, JSON API, and the OpenCode form proxy — is encrypted.
    """
    httpd = ThreadingHTTPServer((host, port), handler)
    if tls_context is not None:
        httpd.socket = tls_context.wrap_socket(httpd.socket, server_side=True)
    return httpd


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------


def run_loop(interval: float, fn) -> None:
    while True:
        started = time.time()
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 — last resort: a collector must never die
            log(f"{getattr(fn, '__name__', fn)} error: {exc}")
        remaining = interval - (time.time() - started)
        if remaining > 0:
            time.sleep(remaining)


def main() -> None:
    try:
        tls_context = load_tls_context()
    except TlsConfigError as exc:
        log(f"error: {exc}")
        raise SystemExit(2) from None
    scheme = "https" if tls_context is not None else "http"

    store = DashboardStore(DB_PATH)
    state = State(store)
    auth_manager = AuthManager(store)
    state.notify("system", "Dashboard started", f"llama.cpp: {LLAMA_URL}")

    hardware = HardwareCollector(state)
    llama = LlamaCollector(state)
    reconnect = threading.Event()
    opencode = OpenCodeCollector(state, on_reconnect=reconnect.set)

    threads = [
        threading.Thread(target=run_loop, args=(POLL_SECONDS, hardware.collect), daemon=True),
        threading.Thread(target=run_loop, args=(POLL_SECONDS, llama.collect), daemon=True),
        threading.Thread(target=run_loop, args=(POLL_SECONDS, opencode.collect), daemon=True),
        threading.Thread(
            target=sync_loop, args=(state, SYNC_INTERVAL_SECONDS, reconnect), daemon=True
        ),
        threading.Thread(target=event_listener, args=(state,), daemon=True),
    ]
    for thread in threads:
        thread.start()

    server = make_server(
        DASH_HOST, DASH_PORT, make_handler(state, store, auth_manager), tls_context=tls_context
    )
    log(f"serving {scheme}://{DASH_HOST}:{DASH_PORT}  (llama.cpp: {LLAMA_URL})")
    log(f"history database: {DB_PATH}")
    if auth_manager.is_configured():
        log(
            f"sign-in: password set  (sessions last "
            f"{auth_manager.session_seconds // 3600}h from sign-in)"
        )
    else:
        log("sign-in: first run — create a password on first visit")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("stopped")


if __name__ == "__main__":
    main()
