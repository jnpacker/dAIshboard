#!/usr/bin/env python3
"""SQLite persistence for the Agent & Inference Dashboard.

Stores OpenCode agents and sessions (with cost and token totals in dedicated
columns so usage can be aggregated with plain SQL), per-message usage
metadata attributed to local calendar days, the dashboard's notification
history, and the one-way hash of the dashboard's sign-in password, so all
of it survives restarts.

Standard library only (sqlite3), Python 3.9+.
"""

import datetime
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path

# Schema history: 2 added viewed_ms columns (with _migrate() for v1
# databases); 3 added the usage_messages table; 4 added dashboard-only session
# Done state. Later changes are additive, so existing databases pick them up.
SCHEMA_VERSION = 4

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agents (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL DEFAULT '',
    first_seen_ms INTEGER NOT NULL,
    last_seen_ms  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id               TEXT PRIMARY KEY,
    parent_id        TEXT,
    project_id       TEXT,
    directory        TEXT NOT NULL DEFAULT '',
    title            TEXT NOT NULL DEFAULT '',
    agent_id         TEXT,
    model_id         TEXT,
    outcome          TEXT,
    status           TEXT NOT NULL DEFAULT 'idle',
    tokens_in        INTEGER NOT NULL DEFAULT 0,
    tokens_out       INTEGER NOT NULL DEFAULT 0,
    tokens_reasoning INTEGER NOT NULL DEFAULT 0,
    cache_read       INTEGER NOT NULL DEFAULT 0,
    cache_write      INTEGER NOT NULL DEFAULT 0,
    cost             REAL NOT NULL DEFAULT 0,
    created_ms       INTEGER,
    updated_ms       INTEGER,
    busy_ms          INTEGER,
    viewed_ms        INTEGER,
    done_state       INTEGER,
    done_activity_ms INTEGER,
    first_seen_ms    INTEGER NOT NULL,
    last_synced_ms   INTEGER NOT NULL,
    deleted          INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sessions_updated ON sessions(updated_ms);
CREATE INDEX IF NOT EXISTS idx_sessions_agent ON sessions(agent_id);
CREATE INDEX IF NOT EXISTS idx_sessions_model ON sessions(model_id);
CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project_id);
CREATE INDEX IF NOT EXISTS idx_sessions_parent ON sessions(parent_id);

CREATE TABLE IF NOT EXISTS notifications (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms        INTEGER NOT NULL,
    kind         TEXT NOT NULL,
    text         TEXT NOT NULL,
    detail       TEXT NOT NULL DEFAULT '',
    event_id     TEXT,
    session_id   TEXT,
    form_id      TEXT,
    form_status  TEXT,
    viewed_ms    INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_notifications_event
    ON notifications(event_id) WHERE event_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_notifications_ts ON notifications(ts_ms);
CREATE INDEX IF NOT EXISTS idx_notifications_form ON notifications(session_id, form_id);

CREATE TABLE IF NOT EXISTS usage_messages (
    id               TEXT PRIMARY KEY,
    session_id       TEXT NOT NULL,
    day              TEXT NOT NULL,
    tokens_in        INTEGER NOT NULL DEFAULT 0,
    tokens_out       INTEGER NOT NULL DEFAULT 0,
    tokens_reasoning INTEGER NOT NULL DEFAULT 0,
    cache_read       INTEGER NOT NULL DEFAULT 0,
    cache_write      INTEGER NOT NULL DEFAULT 0,
    cost             REAL NOT NULL DEFAULT 0,
    created_ms       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_messages_day ON usage_messages(day);
CREATE INDEX IF NOT EXISTS idx_usage_messages_session ON usage_messages(session_id);
"""

SESSION_FIELDS = (
    "id",
    "parent_id",
    "project_id",
    "directory",
    "title",
    "agent_id",
    "model_id",
    "outcome",
    "status",
    "tokens_in",
    "tokens_out",
    "tokens_reasoning",
    "cache_read",
    "cache_write",
    "cost",
    "created_ms",
    "updated_ms",
    "busy_ms",
)

SESSION_UPSERT = """
INSERT INTO sessions (
    id, parent_id, project_id, directory, title, agent_id, model_id,
    outcome, status, tokens_in, tokens_out, tokens_reasoning,
    cache_read, cache_write, cost, created_ms, updated_ms, busy_ms,
    first_seen_ms, last_synced_ms, deleted
) VALUES (
    :id, :parent_id, :project_id, :directory, :title, :agent_id, :model_id,
    :outcome, :status, :tokens_in, :tokens_out, :tokens_reasoning,
    :cache_read, :cache_write, :cost, :created_ms, :updated_ms, :busy_ms,
    :now, :now, 0
)
ON CONFLICT(id) DO UPDATE SET
    parent_id        = excluded.parent_id,
    project_id       = excluded.project_id,
    directory        = excluded.directory,
    title            = excluded.title,
    agent_id         = excluded.agent_id,
    model_id         = excluded.model_id,
    outcome          = excluded.outcome,
    status           = excluded.status,
    tokens_in        = excluded.tokens_in,
    tokens_out       = excluded.tokens_out,
    tokens_reasoning = excluded.tokens_reasoning,
    cache_read       = excluded.cache_read,
    cache_write      = excluded.cache_write,
    cost             = excluded.cost,
    created_ms       = excluded.created_ms,
    updated_ms       = excluded.updated_ms,
    busy_ms          = excluded.busy_ms,
    done_state       = CASE
        WHEN excluded.updated_ms > COALESCE(sessions.done_activity_ms, sessions.updated_ms, 0)
        THEN NULL ELSE sessions.done_state END,
    done_activity_ms = CASE
        WHEN excluded.updated_ms > COALESCE(sessions.done_activity_ms, sessions.updated_ms, 0)
        THEN NULL ELSE sessions.done_activity_ms END,
    last_synced_ms   = excluded.last_synced_ms,
    deleted          = 0
"""

USAGE_FIELDS = (
    "id",
    "session_id",
    "day",
    "tokens_in",
    "tokens_out",
    "tokens_reasoning",
    "cache_read",
    "cache_write",
    "cost",
    "created_ms",
)

USAGE_UPSERT = """
INSERT INTO usage_messages (
    id, session_id, day, tokens_in, tokens_out, tokens_reasoning,
    cache_read, cache_write, cost, created_ms
) VALUES (
    :id, :session_id, :day, :tokens_in, :tokens_out, :tokens_reasoning,
    :cache_read, :cache_write, :cost, :created_ms
)
ON CONFLICT(id) DO UPDATE SET
    session_id       = excluded.session_id,
    day              = excluded.day,
    tokens_in        = excluded.tokens_in,
    tokens_out       = excluded.tokens_out,
    tokens_reasoning = excluded.tokens_reasoning,
    cache_read       = excluded.cache_read,
    cache_write      = excluded.cache_write,
    cost             = excluded.cost,
    created_ms       = excluded.created_ms
"""


# Calendar-month key ('YYYY-MM') as used by the Costs & Usage panel.
MONTH_RE = re.compile(r"\d{4}-(0[1-9]|1[0-2])")


def now_ms() -> int:
    return int(time.time() * 1000)


def local_day(ms: int) -> str:
    """Local calendar day ('YYYY-MM-DD') containing the given epoch ms."""
    return datetime.date.fromtimestamp((ms or 0) / 1000).isoformat()


def local_month(ms: int) -> str:
    """Local calendar month ('YYYY-MM') containing the given epoch ms."""
    return local_day(ms)[:7]


def recent_day_keys(now_ms_value: int, count: int = 7) -> list:
    """The last `count` local day keys, oldest first, ending today."""
    today = datetime.date.fromtimestamp((now_ms_value or 0) / 1000)
    return [
        (today - datetime.timedelta(days=back)).isoformat() for back in range(count - 1, -1, -1)
    ]


def month_start_key(now_ms_value: int) -> str:
    """Local calendar day ('YYYY-MM-01') of the month containing the time."""
    return datetime.date.fromtimestamp((now_ms_value or 0) / 1000).replace(day=1).isoformat()


def log(msg: str) -> None:
    print(f"[store] {msg}", flush=True)


def default_db_path() -> Path:
    """Database location: $DASH_DB or the user's state directory."""
    override = os.environ.get("DASH_DB", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".local" / "state" / "llamacpp-dashboard" / "dashboard.db"


def _escape_like(text: str) -> str:
    """Escape LIKE wildcards so user search text matches literally."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _model_label(model_id: str) -> str:
    return model_id.rsplit("/", 1)[-1] if model_id else ""


def _dir_label(directory: str) -> str:
    return directory.rstrip("/").rsplit("/", 1)[-1] if directory else ""


class DashboardStore:
    """Thread-safe SQLite persistence (one connection guarded by a lock).

    Every public method swallows sqlite3 errors after logging them: the
    dashboard must keep serving live data even when persistence breaks.
    """

    def __init__(self, path) -> None:
        self.path = Path(path)
        self.lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        with self._conn:
            self._conn.executescript(SCHEMA)
            self._migrate()
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(SCHEMA_VERSION),),
            )

    def _migrate(self) -> None:
        """Add columns introduced after the first release."""
        for table in ("sessions", "notifications"):
            columns = {row["name"] for row in self._conn.execute(f"PRAGMA table_info({table})")}
            if "viewed_ms" not in columns:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN viewed_ms INTEGER")
        columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(sessions)")}
        if "done_state" not in columns:
            self._conn.execute("ALTER TABLE sessions ADD COLUMN done_state INTEGER")
        if "done_activity_ms" not in columns:
            self._conn.execute("ALTER TABLE sessions ADD COLUMN done_activity_ms INTEGER")

    def close(self) -> None:
        with self.lock:
            self._conn.close()

    # ------------------------------------------------------------------
    # Agents
    # ------------------------------------------------------------------

    def upsert_agents(self, agents) -> None:
        """Persist [{id, name}] rows from OpenCode's /api/agent."""
        now = now_ms()
        rows = [
            (a["id"], a.get("name") or a["id"], now, now)
            for a in agents
            if isinstance(a, dict) and a.get("id")
        ]
        if not rows:
            return
        try:
            with self.lock, self._conn:
                self._conn.executemany(
                    "INSERT INTO agents (id, name, first_seen_ms, last_seen_ms) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(id) DO UPDATE SET "
                    "name = excluded.name, last_seen_ms = excluded.last_seen_ms",
                    rows,
                )
        except sqlite3.Error as exc:
            log(f"upsert_agents failed: {exc}")

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------

    def upsert_sessions(self, records) -> int:
        """Persist session records built by server.session_record().

        Re-upserting an existing session refreshes its counters and clears
        the deleted flag; first_seen_ms is preserved. Returns rows written.
        """
        now = now_ms()
        rows = []
        for rec in records:
            if not isinstance(rec, dict) or not rec.get("id"):
                continue
            row = {key: rec.get(key) for key in SESSION_FIELDS}
            row["cost"] = float(rec.get("cost") or 0.0)
            row["now"] = now
            rows.append(row)
        if not rows:
            return 0
        try:
            with self.lock, self._conn:
                self._conn.executemany(SESSION_UPSERT, rows)
        except sqlite3.Error as exc:
            log(f"upsert_sessions failed: {exc}")
            return 0
        return len(rows)

    def mark_deleted(self, session_id: str) -> None:
        """Flag a session as deleted upstream (the row itself is retained)."""
        if not session_id:
            return
        try:
            with self.lock, self._conn:
                self._conn.execute("UPDATE sessions SET deleted = 1 WHERE id = ?", (session_id,))
        except sqlite3.Error as exc:
            log(f"mark_deleted failed: {exc}")

    def mark_session_viewed(self, session_id: str) -> None:
        """Record that the user opened a session, aging it and its notes.

        Pending questions keep their attention color until they are settled.
        """
        if not session_id:
            return
        now = now_ms()
        try:
            with self.lock, self._conn:
                self._conn.execute(
                    "UPDATE sessions SET viewed_ms = ? WHERE id = ?", (now, session_id)
                )
                self._conn.execute(
                    "UPDATE notifications SET viewed_ms = ? "
                    "WHERE session_id = ? AND viewed_ms IS NULL "
                    "AND (form_status IS NULL OR form_status != 'pending')",
                    (now, session_id),
                )
        except sqlite3.Error as exc:
            log(f"mark_session_viewed failed: {exc}")

    def clear_session_viewed(self, session_id: str) -> None:
        """Make a session read fresh again; its earlier notes stay viewed."""
        if not session_id:
            return
        try:
            with self.lock, self._conn:
                self._conn.execute(
                    "UPDATE sessions SET viewed_ms = NULL WHERE id = ?", (session_id,)
                )
        except sqlite3.Error as exc:
            log(f"clear_session_viewed failed: {exc}")

    def set_session_done(self, session_id: str, done: bool | None) -> bool:
        """Persist a dashboard-only Done/reopen choice for an existing session.

        The activity timestamp snapshots the current upstream update time. A
        later session update clears the choice so a newly active session is
        automatically returned to the live groups.
        """
        if not session_id:
            return False
        try:
            with self.lock, self._conn:
                if done is None:
                    cursor = self._conn.execute(
                        "UPDATE sessions SET done_state = NULL, done_activity_ms = NULL WHERE id = ?",
                        (session_id,),
                    )
                else:
                    cursor = self._conn.execute(
                        "UPDATE sessions SET done_state = ?, "
                        "done_activity_ms = COALESCE(updated_ms, 0) WHERE id = ?",
                        (1 if done else 0, session_id),
                    )
                return cursor.rowcount > 0
        except sqlite3.Error as exc:
            log(f"set_session_done failed: {exc}")
            return False

    def session_done_states(self, session_ids) -> dict:
        """Return persisted manual Done overrides for the requested sessions."""
        ids = list(dict.fromkeys(session_ids))
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        try:
            with self.lock:
                rows = self._conn.execute(
                    f"SELECT id, done_state FROM sessions WHERE id IN ({placeholders})",
                    ids,
                ).fetchall()
            return {row["id"]: row["done_state"] for row in rows}
        except sqlite3.Error as exc:
            log(f"session_done_states failed: {exc}")
            return {}

    def viewed_sessions(self) -> dict:
        """session_id -> viewed_ms for every session the user has opened."""
        try:
            with self.lock:
                rows = self._conn.execute(
                    "SELECT id, viewed_ms FROM sessions WHERE viewed_ms IS NOT NULL"
                ).fetchall()
            return {row["id"]: row["viewed_ms"] for row in rows}
        except sqlite3.Error as exc:
            log(f"viewed_sessions failed: {exc}")
            return {}

    def mark_unseen_deleted(self, seen_ids) -> int:
        """Flag stored sessions absent from a complete upstream listing."""
        try:
            with self.lock, self._conn:
                self._conn.execute("CREATE TEMP TABLE IF NOT EXISTS seen_ids (id TEXT PRIMARY KEY)")
                self._conn.execute("DELETE FROM seen_ids")
                self._conn.executemany(
                    "INSERT OR IGNORE INTO seen_ids (id) VALUES (?)",
                    [(sid,) for sid in seen_ids],
                )
                cursor = self._conn.execute(
                    "UPDATE sessions SET deleted = 1 "
                    "WHERE deleted = 0 AND id NOT IN (SELECT id FROM seen_ids)"
                )
                return cursor.rowcount or 0
        except sqlite3.Error as exc:
            log(f"mark_unseen_deleted failed: {exc}")
            return 0

    def query_sessions(
        self,
        limit=50,
        offset=0,
        status=None,
        agent_id=None,
        model_id=None,
        project_id=None,
        q=None,
        draft_ids=None,
        include_children=False,
    ):
        """Return a group-ordered page and total from stored session history.

        Sub-agent child sessions are excluded by default — the merged
        sessions panel shows top-level sessions only, like the live view —
        while the store keeps them (include_children=True) for cost
        aggregation. Deleted sessions are included by default;
        status='deleted' selects only those, any other status excludes them.
        Attention groups are ordered before applying pagination; update time
        orders sessions within a group.
        """
        where, params = ["1=1"], []
        if not include_children:
            where.append("(s.parent_id IS NULL OR s.parent_id = '')")
        if status == "deleted":
            where.append("s.deleted = 1")
        elif status:
            where.append("s.deleted = 0")
            where.append("s.status = ?")
            params.append(status)
        if agent_id:
            where.append("s.agent_id = ?")
            params.append(agent_id)
        if model_id:
            where.append("s.model_id = ?")
            params.append(model_id)
        if project_id:
            where.append("COALESCE(s.project_id, '') = ?")
            params.append(project_id)
        if q:
            where.append("s.title LIKE ? ESCAPE '\\'")
            params.append("%" + _escape_like(q) + "%")
        draft_ids = list(dict.fromkeys(draft_ids or []))[:50]
        draft_clause = ""
        if draft_ids:
            draft_clause = f" AND s.id NOT IN ({','.join('?' for _ in draft_ids)})"
        clause = " AND ".join(where)
        try:
            with self.lock:
                total = self._conn.execute(
                    # clause is assembled from constant fragments; values are bound
                    f"SELECT COUNT(*) AS n FROM sessions s WHERE {clause}",  # noqa: S608
                    params,
                ).fetchone()["n"]
                # The WHERE clause is assembled from constant fragments only;
                # every value is bound via parameters (see noqa below).
                cutoff = now_ms() - 24 * 60 * 60 * 1000
                session_sql = (
                    "SELECT * FROM ("
                    "SELECT s.*, COALESCE(a.name, s.agent_id, '') AS agent_name, "
                    "EXISTS (SELECT 1 FROM notifications n "
                    "WHERE n.session_id = s.id AND n.kind = 'question' "
                    "AND n.form_status = 'pending') AS has_question, "
                    "CASE WHEN s.done_state = 1 OR (s.done_state IS NULL "
                    "AND s.status != 'working' "
                    "AND COALESCE(s.updated_ms, s.created_ms, s.first_seen_ms, 0) <= ? "
                    f"{draft_clause} "
                    "AND NOT EXISTS (SELECT 1 FROM notifications n "
                    "WHERE n.session_id = s.id AND n.kind = 'question' "
                    "AND n.form_status = 'pending')) THEN 1 ELSE 0 END AS is_done "
                    "FROM sessions s LEFT JOIN agents a ON a.id = s.agent_id "
                    f"WHERE {clause}"
                    ") grouped "
                    "ORDER BY CASE "
                    "WHEN has_question = 1 THEN 0 "
                    "WHEN status = 'completed' AND viewed_ms IS NULL AND is_done = 0 THEN 1 "
                    "WHEN status = 'working' THEN 2 "
                    "WHEN status = 'completed' AND viewed_ms IS NOT NULL AND is_done = 0 THEN 3 "
                    "WHEN status NOT IN ('working', 'completed') AND is_done = 0 THEN 4 "
                    "ELSE 5 END, COALESCE(updated_ms, 0) DESC, id DESC "
                    "LIMIT ? OFFSET ?"
                )
                rows = self._conn.execute(
                    session_sql, [cutoff, *draft_ids, *params, limit, offset]
                ).fetchall()
            return [_session_item(row) for row in rows], total
        except sqlite3.Error as exc:
            log(f"query_sessions failed: {exc}")
            return [], 0

    def month_summary(self, month: str) -> dict:
        """Cost and token totals for one calendar month, grouped for the UI.

        Totals come from the per-message usage history, so usage lands in
        the month it happened even when a session spans month boundaries.
        Sessions deleted upstream are excluded, matching the live panel.
        `earliest_month` is the oldest recorded usage month, for the pager.
        """
        empty = {
            "month": month,
            "total_cost": 0.0,
            "total_tokens_in": 0,
            "total_tokens_out": 0,
            "session_count": 0,
            "by_agent": [],
            "by_model": [],
            "by_project": [],
            "earliest_month": None,
        }
        if not month or not MONTH_RE.fullmatch(month):
            return empty
        day_prefix = month + "-%"
        try:
            with self.lock:
                total = self._conn.execute(
                    "SELECT COALESCE(SUM(um.cost), 0) AS cost, "
                    "COALESCE(SUM(um.tokens_in), 0) AS ti, "
                    "COALESCE(SUM(um.tokens_out), 0) AS t_out, "
                    "COUNT(DISTINCT um.session_id) AS n "
                    "FROM usage_messages um "
                    "LEFT JOIN sessions s ON s.id = um.session_id "
                    "WHERE um.day LIKE ? AND COALESCE(s.deleted, 0) = 0",
                    (day_prefix,),
                ).fetchone()

                by_agent = []
                for row in self._conn.execute(
                    "SELECT COALESCE(s.agent_id, '') AS agent_id, "
                    "COALESCE(a.name, s.agent_id, '(unknown)') AS label, "
                    "SUM(um.cost) AS cost, SUM(um.tokens_in) AS ti, "
                    "SUM(um.tokens_out) AS t_out, COUNT(DISTINCT um.session_id) AS n "
                    "FROM usage_messages um "
                    "LEFT JOIN sessions s ON s.id = um.session_id "
                    "LEFT JOIN agents a ON a.id = s.agent_id "
                    "WHERE um.day LIKE ? AND COALESCE(s.deleted, 0) = 0 "
                    "GROUP BY COALESCE(s.agent_id, '') "
                    "ORDER BY SUM(um.cost) DESC",
                    (day_prefix,),
                ):
                    by_agent.append(_breakdown_item(row, row["agent_id"], row["label"]))

                by_model = []
                for row in self._conn.execute(
                    "SELECT COALESCE(s.model_id, '') AS model_id, SUM(um.cost) AS cost, "
                    "SUM(um.tokens_in) AS ti, SUM(um.tokens_out) AS t_out, "
                    "COUNT(DISTINCT um.session_id) AS n "
                    "FROM usage_messages um "
                    "LEFT JOIN sessions s ON s.id = um.session_id "
                    "WHERE um.day LIKE ? AND COALESCE(s.deleted, 0) = 0 "
                    "GROUP BY COALESCE(s.model_id, '') "
                    "ORDER BY SUM(um.cost) DESC",
                    (day_prefix,),
                ):
                    by_model.append(
                        _breakdown_item(row, row["model_id"], _model_label(row["model_id"]))
                    )

                by_project = []
                for row in self._conn.execute(
                    "SELECT COALESCE(s.project_id, '') AS pid, SUM(um.cost) AS cost, "
                    "SUM(um.tokens_in) AS ti, SUM(um.tokens_out) AS t_out, "
                    "COUNT(DISTINCT um.session_id) AS n "
                    "FROM usage_messages um "
                    "LEFT JOIN sessions s ON s.id = um.session_id "
                    "WHERE um.day LIKE ? AND COALESCE(s.deleted, 0) = 0 "
                    "GROUP BY COALESCE(s.project_id, '') "
                    "ORDER BY SUM(um.cost) DESC",
                    (day_prefix,),
                ):
                    directory = ""
                    if row["pid"]:
                        found = self._conn.execute(
                            "SELECT directory FROM sessions "
                            "WHERE COALESCE(project_id, '') = ? AND directory != '' "
                            "ORDER BY COALESCE(updated_ms, 0) DESC, id DESC LIMIT 1",
                            (row["pid"],),
                        ).fetchone()
                        directory = found["directory"] if found else ""
                    label = _dir_label(directory) or row["pid"][:8] or "(no project)"
                    by_project.append(_breakdown_item(row, row["pid"], label))

                first_day = self._conn.execute(
                    "SELECT MIN(day) AS first FROM usage_messages"
                ).fetchone()["first"]

            return {
                "month": month,
                "total_cost": round(total["cost"], 6),
                "total_tokens_in": total["ti"],
                "total_tokens_out": total["t_out"],
                "session_count": total["n"],
                "by_agent": by_agent,
                "by_model": by_model,
                "by_project": by_project,
                "earliest_month": (first_day or "")[:7] or None,
            }
        except sqlite3.Error as exc:
            log(f"month_summary failed: {exc}")
            return empty

    # ------------------------------------------------------------------
    # Daily usage (per-message history)
    # ------------------------------------------------------------------

    def _get_meta(self, key: str):
        row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value) -> None:
        try:
            with self.lock, self._conn:
                self._conn.execute(
                    "INSERT INTO meta(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, str(value)),
                )
        except sqlite3.Error as exc:
            log(f"set_meta failed: {exc}")

    def sync_usage_messages(self, records) -> int:
        """Insert new / refresh changed usage-message rows; return rows written.

        OpenCode reports a message's final tokens and cost only once it has
        settled, so re-observed rows are compared field by field and rewritten
        when they grew (streaming convergence). Returns 0 when every record
        matches what is already stored, which lets callers stop walking
        upstream pages once they reach already-synced history.
        """
        rows = []
        for rec in records:
            if not isinstance(rec, dict):
                continue
            if not (
                rec.get("id") and rec.get("session_id") and rec.get("day") and rec.get("created_ms")
            ):
                continue
            rows.append(
                {
                    "id": rec["id"],
                    "session_id": rec["session_id"],
                    "day": rec["day"],
                    "tokens_in": int(rec.get("tokens_in") or 0),
                    "tokens_out": int(rec.get("tokens_out") or 0),
                    "tokens_reasoning": int(rec.get("tokens_reasoning") or 0),
                    "cache_read": int(rec.get("cache_read") or 0),
                    "cache_write": int(rec.get("cache_write") or 0),
                    "cost": float(rec.get("cost") or 0.0),
                    "created_ms": int(rec["created_ms"]),
                }
            )
        if not rows:
            return 0
        try:
            with self.lock, self._conn:
                written = 0
                for row in rows:
                    existing = self._conn.execute(
                        "SELECT * FROM usage_messages WHERE id = ?", (row["id"],)
                    ).fetchone()
                    if existing is not None and all(
                        existing[key] == row[key] for key in row if key != "id"
                    ):
                        continue
                    self._conn.execute(USAGE_UPSERT, row)
                    written += 1
                return written
        except sqlite3.Error as exc:
            log(f"sync_usage_messages failed: {exc}")
            return 0

    def today_usage(self, now_value=None, since_ms=None, days_count=7) -> dict:
        """Today's usage plus recent-days and month-to-date totals.

        Usage is attributed to the local calendar day each message was
        created; sessions deleted upstream are excluded, matching
        month_summary(). `since_ms` marks the start of the current dashboard
        run: `complete` is True only after a full usage backfill finished
        during this run, so the UI can tell "still collecting history" from
        settled numbers. The month total runs from the local 1st of the
        current month through today, so it resets at each month boundary.
        """
        now = now_value if now_value is not None else now_ms()
        day = local_day(now)
        days = recent_day_keys(now, days_count)
        month_start = month_start_key(now)
        empty = {
            "day": day,
            "cost": 0.0,
            "tokens_in": 0,
            "tokens_out": 0,
            "tokens_reasoning": 0,
            "cache_read": 0,
            "cache_write": 0,
            "sessions": 0,
            "messages": 0,
            "complete": False,
            "synced_ms": None,
            "recent_days": [],
            "month": {"cost": 0.0, "tokens_in": 0, "tokens_out": 0, "sessions": 0},
        }
        try:
            with self.lock:
                row = self._conn.execute(
                    "SELECT COALESCE(SUM(um.cost), 0) AS cost, "
                    "COALESCE(SUM(um.tokens_in), 0) AS ti, "
                    "COALESCE(SUM(um.tokens_out), 0) AS t_out, "
                    "COALESCE(SUM(um.tokens_reasoning), 0) AS tr, "
                    "COALESCE(SUM(um.cache_read), 0) AS cr, "
                    "COALESCE(SUM(um.cache_write), 0) AS cw, "
                    "COUNT(*) AS n, COUNT(DISTINCT um.session_id) AS sessions "
                    "FROM usage_messages um "
                    "LEFT JOIN sessions s ON s.id = um.session_id "
                    "WHERE um.day = ? AND COALESCE(s.deleted, 0) = 0",
                    (day,),
                ).fetchone()
                placeholders = ",".join("?" * len(days))
                recent = {
                    found["day"]: found
                    for found in self._conn.execute(
                        "SELECT um.day AS day, COALESCE(SUM(um.cost), 0) AS cost, "
                        "COALESCE(SUM(um.tokens_in), 0) AS ti, "
                        "COALESCE(SUM(um.tokens_out), 0) AS t_out, "
                        "COUNT(DISTINCT um.session_id) AS sessions "
                        "FROM usage_messages um "
                        "LEFT JOIN sessions s ON s.id = um.session_id "
                        f"WHERE um.day IN ({placeholders}) "  # noqa: S608
                        "AND COALESCE(s.deleted, 0) = 0 GROUP BY um.day",
                        days,
                    )
                }
                synced = self._get_meta("usage_sync_ms")
                month = self._conn.execute(
                    "SELECT COALESCE(SUM(um.cost), 0) AS cost, "
                    "COALESCE(SUM(um.tokens_in), 0) AS ti, "
                    "COALESCE(SUM(um.tokens_out), 0) AS t_out, "
                    "COUNT(DISTINCT um.session_id) AS sessions "
                    "FROM usage_messages um "
                    "LEFT JOIN sessions s ON s.id = um.session_id "
                    "WHERE um.day >= ? AND COALESCE(s.deleted, 0) = 0",
                    (month_start,),
                ).fetchone()
            complete = bool(synced is not None and (since_ms is None or int(synced) >= since_ms))
            return {
                "day": day,
                "cost": round(row["cost"], 6),
                "tokens_in": row["ti"],
                "tokens_out": row["t_out"],
                "tokens_reasoning": row["tr"],
                "cache_read": row["cr"],
                "cache_write": row["cw"],
                "sessions": row["sessions"],
                "messages": row["n"],
                "complete": complete,
                "synced_ms": int(synced) if synced is not None else None,
                "recent_days": [
                    {
                        "day": key,
                        "cost": round(recent[key]["cost"], 6) if key in recent else 0.0,
                        "tokens_in": recent[key]["ti"] if key in recent else 0,
                        "tokens_out": recent[key]["t_out"] if key in recent else 0,
                        "sessions": recent[key]["sessions"] if key in recent else 0,
                    }
                    for key in days
                ],
                "month": {
                    "cost": round(month["cost"], 6),
                    "tokens_in": month["ti"],
                    "tokens_out": month["t_out"],
                    "sessions": month["sessions"],
                },
            }
        except sqlite3.Error as exc:
            log(f"today_usage failed: {exc}")
            return empty

    # ------------------------------------------------------------------
    # Notifications
    # ------------------------------------------------------------------

    def record_notification(self, note: dict):
        """Insert a notification; returns ("new"|"duplicate"|"error", row id)."""
        event_id = note.get("event_id") or None
        try:
            with self.lock, self._conn:
                cursor = self._conn.execute(
                    "INSERT INTO notifications "
                    "(ts_ms, kind, text, detail, event_id, session_id, form_id, form_status) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        note.get("ts", 0),
                        note.get("kind", ""),
                        note.get("text", ""),
                        note.get("detail", ""),
                        event_id,
                        note.get("session_id"),
                        note.get("form_id"),
                        note.get("form_status"),
                    ),
                )
                return "new", cursor.lastrowid
        except sqlite3.IntegrityError:
            if event_id:
                with self.lock:
                    row = self._conn.execute(
                        "SELECT id FROM notifications WHERE event_id = ?", (event_id,)
                    ).fetchone()
                    if row:
                        return "duplicate", row["id"]
            return "duplicate", None
        except sqlite3.Error as exc:
            log(f"record_notification failed: {exc}")
            return "error", None

    def set_form_status(self, session_id: str, form_id: str, status: str) -> None:
        """Settle the question notifications matching a session/form pair."""
        if not (session_id and form_id and status):
            return
        try:
            with self.lock, self._conn:
                self._conn.execute(
                    "UPDATE notifications SET form_status = ? "
                    "WHERE session_id = ? AND form_id = ? AND form_status != ?",
                    (status, session_id, form_id, status),
                )
        except sqlite3.Error as exc:
            log(f"set_form_status failed: {exc}")

    def pending_form_notes(self) -> list:
        """Stored question notifications still marked pending."""
        try:
            with self.lock:
                rows = self._conn.execute(
                    "SELECT * FROM notifications "
                    "WHERE form_status = 'pending' "
                    "AND session_id IS NOT NULL AND form_id IS NOT NULL "
                    "ORDER BY id"
                ).fetchall()
            return [_note_item(row) for row in rows]
        except sqlite3.Error as exc:
            log(f"pending_form_notes failed: {exc}")
            return []

    def recent_notifications(self, limit=50) -> list:
        """Newest-first notification dicts, same shape State.notify() builds."""
        try:
            with self.lock:
                rows = self._conn.execute(
                    "SELECT * FROM notifications ORDER BY ts_ms DESC, id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [_note_item(row) for row in rows]
        except sqlite3.Error as exc:
            log(f"recent_notifications failed: {exc}")
            return []

    def query_notifications(self, limit=50, offset=0, kind=None):
        """(items, total) from notification history, newest first."""
        where, params = ["1=1"], []
        if kind:
            where.append("kind = ?")
            params.append(kind)
        clause = " AND ".join(where)
        try:
            with self.lock:
                total = self._conn.execute(
                    # clause is assembled from constant fragments; values are bound
                    f"SELECT COUNT(*) AS n FROM notifications WHERE {clause}",  # noqa: S608
                    params,
                ).fetchone()["n"]
                rows = self._conn.execute(
                    f"SELECT * FROM notifications WHERE {clause} "  # noqa: S608 — constant fragments
                    "ORDER BY ts_ms DESC, id DESC LIMIT ? OFFSET ?",
                    [*params, limit, offset],
                ).fetchall()
            return [_note_item(row) for row in rows], total
        except sqlite3.Error as exc:
            log(f"query_notifications failed: {exc}")
            return [], 0

    # ------------------------------------------------------------------
    # Auth credential (dashboard password)
    # ------------------------------------------------------------------

    AUTH_CREDENTIAL_KEY = "auth_credential"

    def get_auth_credential(self):
        """The stored password record, or None when no password is set.

        The record is {"hash", "salt", "iterations", "set_ms"}; only the
        one-way PBKDF2 digest is ever persisted, never the password.
        """
        try:
            with self.lock:
                row = self._conn.execute(
                    "SELECT value FROM meta WHERE key = ?", (self.AUTH_CREDENTIAL_KEY,)
                ).fetchone()
        except sqlite3.Error as exc:
            log(f"get_auth_credential failed: {exc}")
            return None
        if not row:
            return None
        try:
            record = json.loads(row["value"])
        except ValueError as exc:
            log(f"stored auth credential is corrupt: {exc}")
            return None
        if (
            not isinstance(record, dict)
            or not isinstance(record.get("hash"), str)
            or not isinstance(record.get("salt"), str)
            or not isinstance(record.get("iterations"), int)
        ):
            log("stored auth credential is invalid; ignoring it")
            return None
        return record

    def set_auth_credential(self, record: dict) -> bool:
        """Persist the password record; True on success."""
        try:
            with self.lock, self._conn:
                self._conn.execute(
                    "INSERT INTO meta(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (self.AUTH_CREDENTIAL_KEY, json.dumps(record)),
                )
            return True
        except sqlite3.Error as exc:
            log(f"set_auth_credential failed: {exc}")
            return False

    def set_auth_credential_if_absent(self, record: dict) -> bool:
        """Persist a password only when no credential row exists.

        Unlike set_auth_credential(), this does not replace an existing row,
        including one whose contents are corrupt. SQLite arbitrates concurrent
        setup attempts from separate handlers or processes.
        """
        try:
            with self.lock, self._conn:
                cursor = self._conn.execute(
                    "INSERT OR IGNORE INTO meta(key, value) VALUES(?, ?)",
                    (self.AUTH_CREDENTIAL_KEY, json.dumps(record)),
                )
            return cursor.rowcount == 1
        except sqlite3.Error as exc:
            log(f"set_auth_credential_if_absent failed: {exc}")
            return False

    def clear_auth_credential(self) -> bool:
        """Remove the stored password record (password recovery)."""
        try:
            with self.lock, self._conn:
                self._conn.execute("DELETE FROM meta WHERE key = ?", (self.AUTH_CREDENTIAL_KEY,))
            return True
        except sqlite3.Error as exc:
            log(f"clear_auth_credential failed: {exc}")
            return False


def _session_item(row) -> dict:
    model_id = row["model_id"] or ""
    item = {
        "id": row["id"],
        "title": row["title"],
        "agent": row["agent_name"] or "",
        "agent_id": row["agent_id"] or "",
        "model": _model_label(model_id),
        "model_id": model_id,
        "status": row["status"],
        "outcome": row["outcome"],
        "deleted": bool(row["deleted"]),
        "tokens_in": row["tokens_in"],
        "tokens_out": row["tokens_out"],
        "tokens_reasoning": row["tokens_reasoning"],
        "cache_read": row["cache_read"],
        "cache_write": row["cache_write"],
        "cost": round(row["cost"], 6),
        "created_ms": row["created_ms"],
        "updated_ms": row["updated_ms"],
        "directory": row["directory"] or "",
        "project_id": row["project_id"] or "",
    }
    if row["viewed_ms"]:
        item["viewed_ms"] = row["viewed_ms"]
    if row["done_state"] is not None:
        item["done_state"] = row["done_state"]
    item["is_done"] = bool(row["is_done"])
    item["has_question"] = bool(row["has_question"])
    return item


def _note_item(row) -> dict:
    note = {
        "id": row["id"],
        "ts": row["ts_ms"],
        "kind": row["kind"],
        "text": row["text"],
        "detail": row["detail"],
    }
    for key in ("event_id", "session_id", "form_id", "form_status", "viewed_ms"):
        if row[key]:
            note[key] = row[key]
    return note


def _breakdown_item(row, key: str, label: str) -> dict:
    return {
        "key": key,
        "label": label or "(unknown)",
        "cost": round(row["cost"], 6),
        "tokens_in": row["ti"],
        "tokens_out": row["t_out"],
        "sessions": row["n"],
    }
