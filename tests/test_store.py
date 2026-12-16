"""Tests for the dashboard's SQLite persistence layer (store.py).

Covers session and notification persistence, restart survival, event-id
dedupe, filters/pagination, and cost aggregation. Uses temporary databases
only; no network.

Run from the project root:

    python3 -m unittest discover -s tests -t . -v
"""

import datetime
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import server
import store


def temp_store(testcase):
    directory = tempfile.TemporaryDirectory()
    testcase.addCleanup(directory.cleanup)
    return store.DashboardStore(Path(directory.name) / "dashboard.db")


def session_record(**overrides):
    """A minimal valid session record; overrides tweak individual columns."""
    record = {
        "id": "ses_a",
        "parent_id": None,
        "project_id": "proj-1",
        "directory": "/home/x/alpha",
        "title": "Session A",
        "agent_id": "build",
        "model_id": "prov/glm-5",
        "outcome": "succeeded",
        "status": "completed",
        "tokens_in": 100,
        "tokens_out": 50,
        "tokens_reasoning": 20,
        "cache_read": 10,
        "cache_write": 5,
        "cost": 1.25,
        "created_ms": 1000,
        "updated_ms": 2000,
        "busy_ms": 1500,
    }
    record.update(overrides)
    return record


class TestSessionPersistence(unittest.TestCase):
    def setUp(self):
        self.store = temp_store(self)

    def test_upsert_and_query_roundtrip(self):
        self.store.upsert_sessions([session_record()])
        items, total = self.store.query_sessions()
        self.assertEqual(total, 1)
        row = items[0]
        self.assertEqual(row["id"], "ses_a")
        self.assertEqual(row["cost"], 1.25)  # cost lives in its own column
        self.assertEqual(row["tokens_in"], 100)
        self.assertEqual(row["tokens_out"], 50)
        self.assertEqual(row["tokens_reasoning"], 20)
        self.assertEqual(row["cache_read"], 10)
        self.assertEqual(row["cache_write"], 5)
        self.assertEqual(row["model"], "glm-5")  # display label strips provider
        self.assertEqual(row["model_id"], "prov/glm-5")
        self.assertEqual(row["directory"], "/home/x/alpha")
        self.assertEqual(row["project_id"], "proj-1")
        self.assertFalse(row["deleted"])

    def test_reupsert_updates_counters_and_preserves_first_seen(self):
        self.store.upsert_sessions([session_record()])
        self.store.upsert_sessions([session_record(cost=2.5, updated_ms=3000)])
        items, _ = self.store.query_sessions()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["cost"], 2.5)
        self.assertEqual(items[0]["updated_ms"], 3000)
        with self.store.lock:
            first_seen = self.store._conn.execute(
                "SELECT first_seen_ms, last_synced_ms FROM sessions WHERE id = 'ses_a'"
            ).fetchone()
        self.assertLessEqual(first_seen["first_seen_ms"], first_seen["last_synced_ms"])

    def test_records_without_id_are_skipped(self):
        written = self.store.upsert_sessions([session_record(id=""), {"no_id": True}, "junk"])
        self.assertEqual(written, 0)
        _, total = self.store.query_sessions()
        self.assertEqual(total, 0)

    def test_agent_names_are_joined_into_history_rows(self):
        self.store.upsert_agents([{"id": "build", "name": "Build"}])
        self.store.upsert_sessions([session_record()])
        items, _ = self.store.query_sessions()
        self.assertEqual(items[0]["agent"], "Build")

    def test_mark_unseen_deleted_flags_missing_sessions(self):
        self.store.upsert_sessions(
            [session_record(id="ses_a"), session_record(id="ses_b"), session_record(id="ses_c")]
        )
        removed = self.store.mark_unseen_deleted({"ses_a", "ses_b"})
        self.assertEqual(removed, 1)
        by_id = {row["id"]: row for row in self.store.query_sessions()[0]}
        self.assertFalse(by_id["ses_a"]["deleted"])
        self.assertTrue(by_id["ses_c"]["deleted"])
        # a later upsert clears the deleted flag again
        self.store.upsert_sessions([session_record(id="ses_c", updated_ms=4000)])
        by_id = {row["id"]: row for row in self.store.query_sessions()[0]}
        self.assertFalse(by_id["ses_c"]["deleted"])

    def test_mark_deleted_single_session(self):
        self.store.upsert_sessions([session_record()])
        self.store.mark_deleted("ses_a")
        items, _ = self.store.query_sessions()
        self.assertTrue(items[0]["deleted"])

    def test_query_sessions_hides_children_unless_asked(self):
        # The merged sessions panel shows top-level sessions only, like the
        # live view; children stay stored for cost aggregation.
        self.store.upsert_sessions(
            [
                session_record(id="ses_parent"),
                session_record(id="ses_kid", parent_id="ses_parent"),
            ]
        )
        items, total = self.store.query_sessions()
        self.assertEqual(total, 1)
        self.assertEqual([row["id"] for row in items], ["ses_parent"])
        items, total = self.store.query_sessions(include_children=True)
        self.assertEqual(total, 2)
        self.assertEqual(sorted(row["id"] for row in items), ["ses_kid", "ses_parent"])

    def test_persistence_survives_restart(self):
        self.store.upsert_sessions([session_record()])
        self.store.close()
        reopened = store.DashboardStore(self.store.path)
        self.addCleanup(reopened.close)
        items, total = reopened.query_sessions()
        self.assertEqual(total, 1)
        self.assertEqual(items[0]["cost"], 1.25)

    def test_done_override_survives_restart_and_new_activity_clears_it(self):
        old_update = store.now_ms() - 26 * 60 * 60 * 1000
        self.store.upsert_sessions([session_record(updated_ms=old_update)])
        self.assertTrue(self.store.set_session_done("ses_a", False))
        self.assertFalse(self.store.query_sessions()[0][0]["is_done"])

        self.store.close()
        reopened = store.DashboardStore(self.store.path)
        self.addCleanup(reopened.close)
        item = reopened.query_sessions()[0][0]
        self.assertEqual(item["done_state"], 0)
        self.assertFalse(item["is_done"])

        reopened.upsert_sessions([session_record(updated_ms=old_update + 1)])
        item = reopened.query_sessions()[0][0]
        self.assertNotIn("done_state", item)
        self.assertTrue(item["is_done"])

    def test_manual_done_state_can_be_cleared_to_automatic(self):
        old_update = store.now_ms() - 26 * 60 * 60 * 1000
        self.store.upsert_sessions([session_record(updated_ms=old_update)])
        self.assertTrue(self.store.set_session_done("ses_a", True))
        self.assertTrue(self.store.query_sessions()[0][0]["is_done"])
        self.assertTrue(self.store.set_session_done("ses_a", None))
        item = self.store.query_sessions()[0][0]
        self.assertNotIn("done_state", item)
        self.assertTrue(item["is_done"])


class TestViewedState(unittest.TestCase):
    def setUp(self):
        self.store = temp_store(self)
        self.store.upsert_sessions([session_record(id="ses_a"), session_record(id="ses_b")])

    def note(self, **overrides):
        record = {
            "ts": 1000,
            "kind": "ok",
            "text": "Session completed",
            "detail": "Build · Session A",
            "session_id": "ses_a",
        }
        record.update(overrides)
        return record

    def test_mark_session_viewed_ages_session_and_its_notes(self):
        self.store.record_notification(self.note())
        self.store.record_notification(
            self.note(
                kind="question",
                text="Question needs response",
                event_id="ses_a:form_1",
                form_id="form_1",
                form_status="pending",
            )
        )
        self.store.record_notification(self.note(session_id="ses_b"))

        self.store.mark_session_viewed("ses_a")

        by_id = {row["id"]: row for row in self.store.query_sessions()[0]}
        self.assertIn("viewed_ms", by_id["ses_a"])
        self.assertNotIn("viewed_ms", by_id["ses_b"])
        self.assertEqual(set(self.store.viewed_sessions()), {"ses_a"})
        notes = {note["session_id"]: note for note in self.store.query_notifications()[0]}
        self.assertIn("viewed_ms", notes["ses_a"])  # completion dims
        self.assertNotIn("viewed_ms", notes["ses_b"])
        # pending questions keep their attention color
        pending = self.store.pending_form_notes()[0]
        self.assertNotIn("viewed_ms", pending)

    def test_clear_session_viewed_keeps_notes_viewed(self):
        self.store.record_notification(self.note())
        self.store.mark_session_viewed("ses_a")

        self.store.clear_session_viewed("ses_a")

        self.assertEqual(self.store.viewed_sessions(), {})
        by_id = {row["id"]: row for row in self.store.query_sessions()[0]}
        self.assertNotIn("viewed_ms", by_id["ses_a"])
        # the notification the user already opened stays dimmed
        notes = {note["session_id"]: note for note in self.store.query_notifications()[0]}
        self.assertIn("viewed_ms", notes["ses_a"])

    def test_viewed_state_survives_restart(self):
        self.store.record_notification(self.note())
        self.store.mark_session_viewed("ses_a")
        self.store.close()

        reopened = store.DashboardStore(self.store.path)
        self.addCleanup(reopened.close)
        self.assertEqual(set(reopened.viewed_sessions()), {"ses_a"})
        notes = reopened.recent_notifications()
        self.assertIn("viewed_ms", notes[0])

    def test_reupsert_preserves_viewed_state(self):
        self.store.mark_session_viewed("ses_a")

        # the collector refreshes counters every poll; viewed_ms must survive
        self.store.upsert_sessions([session_record(id="ses_a", cost=2.5)])

        by_id = {row["id"]: row for row in self.store.query_sessions()[0]}
        self.assertIn("viewed_ms", by_id["ses_a"])
        self.assertEqual(by_id["ses_a"]["cost"], 2.5)

    def test_v1_database_is_migrated(self):
        """Databases created before viewed_ms existed are upgraded in place."""
        self.store.close()
        path = self.store.path
        conn = sqlite3.connect(str(path))
        with conn:
            conn.execute("ALTER TABLE sessions DROP COLUMN viewed_ms")
            conn.execute("ALTER TABLE notifications DROP COLUMN viewed_ms")
            conn.execute("ALTER TABLE sessions DROP COLUMN done_state")
            conn.execute("ALTER TABLE sessions DROP COLUMN done_activity_ms")
        conn.close()

        reopened = store.DashboardStore(path)
        self.addCleanup(reopened.close)
        reopened.mark_session_viewed("ses_a")
        self.assertEqual(set(reopened.viewed_sessions()), {"ses_a"})
        items, _ = reopened.query_sessions()
        by_id = {row["id"]: row for row in items}
        self.assertIn("viewed_ms", by_id["ses_a"])
        self.assertNotIn("done_state", by_id["ses_a"])


class TestSessionQueries(unittest.TestCase):
    def setUp(self):
        self.store = temp_store(self)
        self.store.upsert_sessions(
            [
                session_record(id="ses_work", title="Fix login", status="working", updated_ms=5000),
                session_record(
                    id="ses_done", title="100% done", status="completed", updated_ms=4000
                ),
                session_record(id="ses_idle", title="100x idle", status="idle", updated_ms=3000),
                session_record(
                    id="ses_fail", title="Broken thing", status="failed", updated_ms=2000
                ),
                session_record(
                    id="ses_gone", title="Deleted thing", status="completed", updated_ms=1000
                ),
            ]
        )
        self.store.mark_deleted("ses_gone")

    def test_default_query_includes_deleted_and_orders_by_updated(self):
        items, total = self.store.query_sessions()
        self.assertEqual(total, 5)
        self.assertEqual(
            [row["id"] for row in items],
            ["ses_work", "ses_done", "ses_idle", "ses_fail", "ses_gone"],
        )

    def test_status_filter_excludes_deleted(self):
        items, total = self.store.query_sessions(status="completed")
        self.assertEqual(total, 1)
        self.assertEqual(items[0]["id"], "ses_done")

    def test_deleted_status_filter_selects_only_deleted(self):
        items, total = self.store.query_sessions(status="deleted")
        self.assertEqual(total, 1)
        self.assertEqual(items[0]["id"], "ses_gone")
        self.assertTrue(items[0]["deleted"])

    def test_search_is_case_insensitive(self):
        # LIKE is ASCII-case-insensitive in both the query and the stored title
        items, total = self.store.query_sessions(q="LOGIN")
        self.assertEqual(total, 1)
        self.assertEqual(items[0]["id"], "ses_work")
        _, total = self.store.query_sessions(q="thing")
        self.assertEqual(total, 2)  # "Broken thing" and "Deleted thing"

    def test_search_escapes_like_wildcards(self):
        # "%" must match literally: "100% done" matches, "100x idle" must not
        items, total = self.store.query_sessions(q="100%")
        self.assertEqual(total, 1)
        self.assertEqual(items[0]["id"], "ses_done")
        # "_" must match literally too: no stored title contains an underscore,
        # so an unescaped "_" would wrongly match "100% done" via "100_ done"
        _, total = self.store.query_sessions(q="100_ done")
        self.assertEqual(total, 0)

    def test_pagination(self):
        items, total = self.store.query_sessions(limit=2, offset=0)
        self.assertEqual(total, 5)
        self.assertEqual([row["id"] for row in items], ["ses_work", "ses_done"])
        items, _ = self.store.query_sessions(limit=2, offset=4)
        self.assertEqual([row["id"] for row in items], ["ses_gone"])

    def test_query_groups_pending_working_viewed_and_old_sessions_before_paging(self):
        target = temp_store(self)
        old = store.now_ms() - 26 * 60 * 60 * 1000
        recent = store.now_ms() - 60 * 60 * 1000
        target.upsert_sessions(
            [
                session_record(id="ses_question", status="completed", updated_ms=old),
                session_record(id="ses_unviewed", status="completed", updated_ms=recent + 3000),
                session_record(id="ses_working", status="working", updated_ms=old),
                session_record(id="ses_recent_failure", status="failed", updated_ms=recent + 2000),
                session_record(id="ses_viewed", status="completed", updated_ms=recent + 1000),
                session_record(id="ses_old", status="completed", updated_ms=old),
            ]
        )
        target.mark_session_viewed("ses_viewed")
        target.record_notification(
            {
                "ts": store.now_ms(),
                "kind": "question",
                "text": "Question needs response",
                "session_id": "ses_question",
                "form_id": "form_q",
                "form_status": "pending",
            }
        )

        first, total = target.query_sessions(limit=3)
        self.assertEqual(total, 6)
        self.assertEqual(
            [row["id"] for row in first],
            ["ses_question", "ses_unviewed", "ses_working"],
        )
        rest, _ = target.query_sessions(limit=3, offset=3)
        self.assertEqual(
            [row["id"] for row in rest],
            ["ses_viewed", "ses_recent_failure", "ses_old"],
        )
        self.assertTrue(rest[-1]["is_done"])

    def test_draft_ids_prevent_automatic_aging(self):
        old = store.now_ms() - 26 * 60 * 60 * 1000
        self.store.upsert_sessions(
            [
                session_record(id="ses_draft", updated_ms=old),
                session_record(id="ses_old", updated_ms=old),
            ]
        )
        items, _ = self.store.query_sessions(draft_ids=["ses_draft"])
        by_id = {item["id"]: item for item in items}
        self.assertFalse(by_id["ses_draft"]["is_done"])
        self.assertTrue(by_id["ses_old"]["is_done"])

    def test_agent_and_project_filters(self):
        _, total = self.store.query_sessions(agent_id="build")
        self.assertEqual(total, 5)
        _, total = self.store.query_sessions(agent_id="nobody")
        self.assertEqual(total, 0)
        _, total = self.store.query_sessions(project_id="proj-1")
        self.assertEqual(total, 5)
        _, total = self.store.query_sessions(project_id="proj-2")
        self.assertEqual(total, 0)


class TestMonthSummary(unittest.TestCase):
    def setUp(self):
        self.store = temp_store(self)
        self.store.upsert_agents([{"id": "build", "name": "Build"}, {"id": "plan", "name": "Plan"}])
        self.store.upsert_sessions(
            [
                session_record(
                    id="ses_a",
                    agent_id="build",
                    model_id="prov/glm-5",
                    project_id="p1",
                    directory="/w/alpha",
                    cost=1.5,
                    tokens_in=100,
                    tokens_out=50,
                ),
                session_record(
                    id="ses_b",
                    agent_id="build",
                    model_id="prov/glm-5",
                    project_id="p1",
                    directory="/w/alpha",
                    cost=0.5,
                    tokens_in=10,
                    tokens_out=5,
                ),
                session_record(
                    id="ses_c",
                    agent_id="plan",
                    model_id="prov/gpt-6",
                    project_id="p2",
                    directory="/w/beta",
                    cost=3.0,
                    tokens_in=7,
                    tokens_out=3,
                ),
                session_record(
                    id="ses_dead",
                    agent_id="build",
                    model_id="prov/glm-5",
                    project_id="p1",
                    directory="/w/alpha",
                    cost=99.0,
                ),
            ]
        )
        self.store.mark_deleted("ses_dead")
        # Month totals come from per-message usage, attributed to the day
        # each message was created — not from the session-level totals above.
        self.store.sync_usage_messages(
            [
                usage_record(
                    id="m_a1",
                    session_id="ses_a",
                    day="2026-01-05",
                    cost=1.5,
                    tokens_in=100,
                    tokens_out=50,
                    created_ms=local_ms(2026, 1, 5),
                ),
                usage_record(
                    id="m_a2",
                    session_id="ses_a",
                    day="2025-12-20",
                    cost=7.0,
                    tokens_in=700,
                    tokens_out=70,
                    created_ms=local_ms(2025, 12, 20),
                ),
                usage_record(
                    id="m_b1",
                    session_id="ses_b",
                    day="2026-01-20",
                    cost=0.5,
                    tokens_in=10,
                    tokens_out=5,
                    created_ms=local_ms(2026, 1, 20),
                ),
                usage_record(
                    id="m_c1",
                    session_id="ses_c",
                    day="2026-01-10",
                    cost=3.0,
                    tokens_in=7,
                    tokens_out=3,
                    created_ms=local_ms(2026, 1, 10),
                ),
                usage_record(
                    id="m_d1",
                    session_id="ses_dead",
                    day="2026-01-15",
                    cost=99.0,
                    created_ms=local_ms(2026, 1, 15),
                ),
            ]
        )

    def test_totals_are_scoped_to_one_month_and_exclude_deleted(self):
        summary = self.store.month_summary("2026-01")
        self.assertEqual(summary["month"], "2026-01")
        self.assertEqual(summary["total_cost"], 5.0)  # December usage stays out
        self.assertEqual(summary["total_tokens_in"], 117)
        self.assertEqual(summary["total_tokens_out"], 58)
        self.assertEqual(summary["session_count"], 3)
        self.assertEqual(summary["earliest_month"], "2025-12")

    def test_sessions_spanning_months_split_across_them(self):
        december = self.store.month_summary("2025-12")
        self.assertEqual(december["total_cost"], 7.0)
        self.assertEqual(december["session_count"], 1)
        february = self.store.month_summary("2026-02")
        self.assertEqual(february["total_cost"], 0.0)
        self.assertEqual(february["session_count"], 0)
        self.assertEqual(february["by_agent"], [])

    def test_invalid_month_returns_empty_totals(self):
        for bad in ("2026-13", "20261", "not-a-month", ""):
            summary = self.store.month_summary(bad)
            self.assertEqual(summary["total_cost"], 0.0)
            self.assertEqual(summary["session_count"], 0)

    def test_by_agent_groups_and_sorts_by_cost(self):
        summary = self.store.month_summary("2026-01")
        self.assertEqual(
            [(row["key"], row["cost"], row["sessions"]) for row in summary["by_agent"]],
            [("plan", 3.0, 1), ("build", 2.0, 2)],
        )
        self.assertEqual(summary["by_agent"][0]["label"], "Plan")

    def test_by_model_uses_short_labels(self):
        summary = self.store.month_summary("2026-01")
        self.assertEqual(
            [(row["label"], row["cost"]) for row in summary["by_model"]],
            [("gpt-6", 3.0), ("glm-5", 2.0)],
        )

    def test_by_project_labels_from_directory(self):
        summary = self.store.month_summary("2026-01")
        self.assertEqual(
            [(row["key"], row["label"], row["cost"]) for row in summary["by_project"]],
            [("p2", "beta", 3.0), ("p1", "alpha", 2.0)],
        )


def usage_record(**overrides):
    """A minimal valid usage-message record; overrides tweak columns."""
    record = {
        "id": "msg_1",
        "session_id": "ses_a",
        "day": "2026-01-16",
        "tokens_in": 120,
        "tokens_out": 40,
        "tokens_reasoning": 20,
        "cache_read": 500,
        "cache_write": 60,
        "cost": 0.25,
        "created_ms": 2000,
    }
    record.update(overrides)
    return record


def local_ms(year, month, day, hour=0, minute=0):
    """Local-time epoch milliseconds for a fixed calendar timestamp."""
    return int(datetime.datetime(year, month, day, hour, minute).timestamp() * 1000)


class TestDailyUsage(unittest.TestCase):
    def setUp(self):
        self.store = temp_store(self)
        # Fixed "now" inside a known local day keeps bucketing deterministic.
        self.now = local_ms(2026, 1, 16, 12, 0)
        self.store.upsert_sessions(
            [
                session_record(id="ses_a", updated_ms=self.now),
                session_record(id="ses_b", updated_ms=self.now),
            ]
        )
        self.store.mark_deleted("ses_b")

    def test_today_totals_from_message_history(self):
        written = self.store.sync_usage_messages(
            [
                usage_record(id="m1", created_ms=self.now - 1000),
                usage_record(id="m2", created_ms=self.now - 500, cost=0.1),
            ]
        )
        self.assertEqual(written, 2)
        today = self.store.today_usage(self.now)
        self.assertEqual(today["day"], "2026-01-16")
        self.assertAlmostEqual(today["cost"], 0.35)
        self.assertEqual(today["tokens_in"], 240)
        self.assertEqual(today["tokens_out"], 80)
        self.assertEqual(today["tokens_reasoning"], 40)
        self.assertEqual(today["cache_read"], 1000)
        self.assertEqual(today["cache_write"], 120)
        self.assertEqual(today["sessions"], 1)
        self.assertEqual(today["messages"], 2)

    def test_deleted_sessions_are_excluded_from_daily_totals(self):
        self.store.sync_usage_messages(
            [
                usage_record(id="m1", session_id="ses_a", created_ms=self.now),
                usage_record(id="m2", session_id="ses_b", created_ms=self.now),
            ]
        )
        today = self.store.today_usage(self.now)
        self.assertEqual(today["messages"], 1)
        self.assertEqual(today["sessions"], 1)
        self.assertAlmostEqual(today["cost"], 0.25)

    def test_sync_is_idempotent_and_refreshes_grown_messages(self):
        first = self.store.sync_usage_messages(
            [usage_record(id="m1", created_ms=self.now, tokens_out=10)]
        )
        again = self.store.sync_usage_messages(
            [usage_record(id="m1", created_ms=self.now, tokens_out=10)]
        )
        self.assertEqual((first, again), (1, 0))
        # a streaming message that grew must rewrite the stored row
        refreshed = self.store.sync_usage_messages(
            [usage_record(id="m1", created_ms=self.now, tokens_out=25, cost=0.4)]
        )
        self.assertEqual(refreshed, 1)
        today = self.store.today_usage(self.now)
        self.assertEqual(today["tokens_out"], 25)
        self.assertAlmostEqual(today["cost"], 0.4)

    def test_day_buckets_split_at_local_midnight(self):
        late = local_ms(2026, 1, 15, 23, 59)
        early = local_ms(2026, 1, 16, 0, 1)
        self.store.sync_usage_messages(
            [
                usage_record(id="m_late", day=store.local_day(late), created_ms=late),
                usage_record(id="m_early", day=store.local_day(early), created_ms=early),
            ]
        )
        today = self.store.today_usage(self.now)
        self.assertEqual(today["messages"], 1)  # only the after-midnight row
        days = {row["day"]: row for row in today["recent_days"]}
        self.assertAlmostEqual(days["2026-01-15"]["cost"], 0.25)
        self.assertAlmostEqual(days["2026-01-16"]["cost"], 0.25)

    def test_recent_days_fills_missing_days(self):
        self.store.sync_usage_messages([usage_record(id="m1", created_ms=self.now)])
        today = self.store.today_usage(self.now)
        self.assertEqual(len(today["recent_days"]), 7)
        self.assertEqual(
            [row["day"] for row in today["recent_days"]],
            [f"2026-01-{day}" for day in range(10, 17)],
        )
        self.assertTrue(all(row["cost"] == 0 for row in today["recent_days"][:-1]))
        self.assertAlmostEqual(today["recent_days"][-1]["cost"], 0.25)

    def test_month_total_runs_from_the_first(self):
        first = local_ms(2026, 1, 1, 9, 0)
        previous_month = local_ms(2025, 12, 20, 9, 0)
        self.store.sync_usage_messages(
            [
                usage_record(id="m_first", day="2026-01-01", created_ms=first, cost=0.1),
                usage_record(id="m_mid", day="2026-01-10", created_ms=self.now - 1000, cost=0.2),
                usage_record(id="m_prev", day="2025-12-20", created_ms=previous_month, cost=5.0),
            ]
        )
        month = self.store.today_usage(self.now)["month"]
        self.assertAlmostEqual(month["cost"], 0.3)  # both January rows; December stays out
        self.assertEqual(month["tokens_in"], 240)
        self.assertEqual(month["tokens_out"], 80)
        self.assertEqual(month["sessions"], 1)

    def test_month_total_resets_on_the_first(self):
        january = local_ms(2026, 1, 31, 23, 0)
        february = local_ms(2026, 2, 1, 1, 0)
        self.store.sync_usage_messages(
            [
                usage_record(id="m_jan", day="2026-01-31", created_ms=january, cost=5.0),
                usage_record(id="m_feb", day="2026-02-01", created_ms=february, cost=0.75),
            ]
        )
        month = self.store.today_usage(february)["month"]
        self.assertAlmostEqual(month["cost"], 0.75)  # January's spend no longer counts
        self.assertEqual(month["sessions"], 1)

    def test_complete_flag_requires_this_runs_backfill(self):
        self.store.sync_usage_messages([usage_record(id="m1", created_ms=self.now)])
        started = self.now - 60_000
        self.assertFalse(self.store.today_usage(self.now, since_ms=started)["complete"])
        self.store.set_meta("usage_sync_ms", started - 1000)  # previous run's sync
        self.assertFalse(self.store.today_usage(self.now, since_ms=started)["complete"])
        self.store.set_meta("usage_sync_ms", self.now)
        self.assertTrue(self.store.today_usage(self.now, since_ms=started)["complete"])
        self.assertEqual(self.store.today_usage(self.now, since_ms=started)["synced_ms"], self.now)

    def test_invalid_records_are_skipped(self):
        written = self.store.sync_usage_messages(
            [
                usage_record(),
                usage_record(id="", created_ms=self.now),
                usage_record(id="no_time", created_ms=None),
                "junk",
                {"no_id": True},
            ]
        )
        self.assertEqual(written, 1)

    def test_usage_survives_restart(self):
        self.store.sync_usage_messages([usage_record(id="m1", created_ms=self.now)])
        self.store.set_meta("usage_sync_ms", self.now)
        self.store.close()
        reopened = store.DashboardStore(self.store.path)
        self.addCleanup(reopened.close)
        today = reopened.today_usage(self.now, since_ms=self.now - 1000)
        self.assertAlmostEqual(today["cost"], 0.25)
        self.assertTrue(today["complete"])


class TestNotificationPersistence(unittest.TestCase):
    def setUp(self):
        self.store = temp_store(self)

    def note(self, **overrides):
        note = {
            "ts": 1000,
            "kind": "question",
            "text": "Question needs response",
            "detail": "Build · Fix login",
            "event_id": "ses_a:form_1",
            "session_id": "ses_a",
            "form_id": "form_1",
            "form_status": "pending",
        }
        note.update(overrides)
        return note

    def test_record_and_dedupe_by_event_id(self):
        result, note_id = self.store.record_notification(self.note())
        self.assertEqual(result, "new")
        self.assertIsNotNone(note_id)
        result, existing_id = self.store.record_notification(self.note(ts=2000))
        self.assertEqual(result, "duplicate")
        self.assertEqual(existing_id, note_id)

    def test_notes_without_event_id_are_never_deduped(self):
        plain = {"ts": 1, "kind": "ok", "text": "note", "detail": ""}
        self.assertEqual(self.store.record_notification(plain)[0], "new")
        self.assertEqual(self.store.record_notification(plain)[0], "new")

    def test_set_form_status_and_pending_form_notes(self):
        self.store.record_notification(self.note())
        self.store.record_notification(
            self.note(event_id="ses_b:form_2", session_id="ses_b", form_id="form_2")
        )
        pending = self.store.pending_form_notes()
        self.assertEqual(len(pending), 2)
        self.store.set_form_status("ses_a", "form_1", "answered")
        pending = self.store.pending_form_notes()
        self.assertEqual([note["form_id"] for note in pending], ["form_2"])
        items, _ = self.store.query_notifications()
        by_form = {note["form_id"]: note for note in items}
        self.assertEqual(by_form["form_1"]["form_status"], "answered")

    def test_recent_notifications_newest_first(self):
        for i in range(5):
            self.store.record_notification(
                {"ts": 1000 + i, "kind": "ok", "text": f"note {i}", "detail": ""}
            )
        recent = self.store.recent_notifications(3)
        self.assertEqual([note["text"] for note in recent], ["note 4", "note 3", "note 2"])

    def test_query_notifications_kind_filter_and_pagination(self):
        for i in range(4):
            self.store.record_notification(
                {"ts": i, "kind": "ok" if i % 2 else "warn", "text": f"note {i}", "detail": ""}
            )
        items, total = self.store.query_notifications(kind="warn")
        self.assertEqual(total, 2)
        self.assertTrue(all(note["kind"] == "warn" for note in items))
        items, _ = self.store.query_notifications(limit=2, offset=3)
        self.assertEqual(len(items), 1)

    def test_persistence_survives_restart(self):
        self.store.record_notification(self.note())
        self.store.close()
        reopened = store.DashboardStore(self.store.path)
        self.addCleanup(reopened.close)
        pending = reopened.pending_form_notes()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["session_id"], "ses_a")


class TestStateWithStore(unittest.TestCase):
    def test_notify_persists_and_survives_state_restart(self):
        store_a = temp_store(self)
        state = server.State(store_a)
        state.notify(
            "question",
            "Question needs response",
            event_id="ses_a:form_1",
            session_id="ses_a",
            form_id="form_1",
        )
        state.set_form_status("ses_a", "form_1", "answered")
        store_a.close()

        store_b = store.DashboardStore(store_a.path)
        self.addCleanup(store_b.close)
        revived = server.State(store_b)
        notes = revived.data["notifications"]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["form_status"], "answered")
        self.assertEqual(notes[0]["session_id"], "ses_a")

    def test_duplicate_event_is_not_re_appended_after_restart(self):
        store_a = temp_store(self)
        state = server.State(store_a)
        state.notify("ok", "Session completed", event_id="evt_1")
        store_a.close()

        store_b = store.DashboardStore(store_a.path)
        self.addCleanup(store_b.close)
        revived = server.State(store_b)
        revived.notify("ok", "Session completed", event_id="evt_1")
        self.assertEqual(len(revived.data["notifications"]), 1)
        # even without the in-memory seen-id cache, the store dedupes
        revived._seen_event_ids.clear()
        revived.notify("ok", "Session completed", event_id="evt_1")
        self.assertEqual(len(revived.data["notifications"]), 1)

    def test_completion_note_session_id_survives_restart(self):
        store_a = temp_store(self)
        state = server.State(store_a)
        state.notify("ok", "Session completed", "Build · Done", session_id="ses_done")
        store_a.close()

        store_b = store.DashboardStore(store_a.path)
        self.addCleanup(store_b.close)
        revived = server.State(store_b)
        notes = revived.data["notifications"]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["session_id"], "ses_done")
        self.assertNotIn("form_status", notes[0])

    def test_viewed_state_survives_state_restart(self):
        store_a = temp_store(self)
        state = server.State(store_a)
        state.notify("ok", "Session completed", "Build · Done", session_id="ses_a")
        store_a.upsert_sessions([session_record(id="ses_a")])
        state.mark_session_viewed("ses_a")
        store_a.close()

        store_b = store.DashboardStore(store_a.path)
        self.addCleanup(store_b.close)
        revived = server.State(store_b)
        notes = revived.data["notifications"]
        self.assertEqual(len(notes), 1)
        self.assertIn("viewed_ms", notes[0])
        # the viewed state reattaches to live rows rebuilt by the collector
        revived.update(
            "opencode",
            {"connected": True, "sessions": [{"id": "ses_a", "status": "completed"}]},
        )
        rows = revived.snapshot()["opencode"]["sessions"]
        self.assertIn("viewed_ms", rows[0])

    def test_state_without_store_behaves_as_before(self):
        state = server.State()
        state.notify("ok", "plain note")
        self.assertEqual(len(state.data["notifications"]), 1)


class TestDefaultDbPath(unittest.TestCase):
    def test_env_override(self):
        with mock.patch("os.environ", {"DASH_DB": "/var/lib/dashboard/test.db"}):
            self.assertEqual(store.default_db_path(), Path("/var/lib/dashboard/test.db"))

    def test_default_under_user_state_dir(self):
        path = store.default_db_path()
        self.assertEqual(path.name, "dashboard.db")
        self.assertIn("llamacpp-dashboard", str(path))


class TestAuthCredential(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = store.DashboardStore(Path(directory.name) / "dashboard.db")
        self.addCleanup(self.store.close)

    def test_roundtrip_and_clear(self):
        record = {"hash": "deadbeef", "salt": "cafe", "iterations": 1000, "set_ms": 5}
        self.assertTrue(self.store.set_auth_credential(record))
        self.assertEqual(self.store.get_auth_credential(), record)
        # a fresh store over the same database sees it too (restart)
        reopened = store.DashboardStore(self.store.path)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.get_auth_credential(), record)
        self.assertTrue(self.store.clear_auth_credential())
        self.assertIsNone(self.store.get_auth_credential())
        self.assertTrue(reopened.clear_auth_credential())  # idempotent

    def test_set_auth_credential_if_absent_never_replaces_existing_row(self):
        original = {"hash": "original", "salt": "salt", "iterations": 1000}
        replacement = {"hash": "replacement", "salt": "salt", "iterations": 1000}
        self.assertTrue(self.store.set_auth_credential_if_absent(original))
        self.assertFalse(self.store.set_auth_credential_if_absent(replacement))
        self.assertEqual(self.store.get_auth_credential(), original)

    def test_set_auth_credential_if_absent_preserves_corrupt_existing_row(self):
        with self.store.lock, self.store._conn:
            self.store._conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?)",
                (self.store.AUTH_CREDENTIAL_KEY, "not valid json"),
            )
        replacement = {"hash": "replacement", "salt": "salt", "iterations": 1000}
        self.assertFalse(self.store.set_auth_credential_if_absent(replacement))
        with self.store.lock:
            row = self.store._conn.execute(
                "SELECT value FROM meta WHERE key = ?", (self.store.AUTH_CREDENTIAL_KEY,)
            ).fetchone()
        self.assertEqual(row["value"], "not valid json")

    def test_missing_and_corrupt_records_read_as_unset(self):
        self.assertIsNone(self.store.get_auth_credential())
        for value in ("not json at all", "[1, 2]", '{"hash": 5}', '{"salt": "x"}'):
            with self.store.lock, self.store._conn:
                self.store._conn.execute(
                    "INSERT INTO meta(key, value) VALUES('auth_credential', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (value,),
                )
            self.assertIsNone(self.store.get_auth_credential(), value)


if __name__ == "__main__":
    unittest.main()
