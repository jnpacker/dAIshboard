"""Runtime tests for the Agent & Inference Dashboard.

Covers parsing helpers, notification pipeline, session row building, the
llama.cpp and OpenCode collectors against fake HTTP services, session
history sync and persistence, the history/cost HTTP endpoints, the
dashboard's own HTTP server, and the password gate (first-run setup,
8-hour sessions, cross-site refusal, and the five-strike lockout).
Loopback only; no external network.

Run from the project root:

    python3 -m unittest discover -s tests -t . -v
"""

import base64
import concurrent.futures
import contextlib
import copy
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar
from unittest.mock import patch

import server
import store


class TestAlertSoundRules(unittest.TestCase):
    """Model sound-policy scenarios; app.js is syntax-checked separately."""

    COOLDOWN_MS = 60_000

    def setUp(self):
        self.last_notification_at = None

    def notification(self, kind, timestamp, question_muted=False, completion_muted=False):
        question_allowed = (
            self.last_notification_at is None
            or timestamp - self.last_notification_at >= self.COOLDOWN_MS
        )
        self.last_notification_at = timestamp
        return {
            "popup": True,
            "question_sound": kind == "question" and question_allowed and not question_muted,
            "completion_beep": kind == "completion" and not completion_muted,
        }

    def test_question_cooldown_boundary(self):
        self.assertTrue(self.notification("question", 0)["question_sound"])
        self.assertFalse(self.notification("question", 59_999)["question_sound"])
        self.assertTrue(self.notification("question", 119_999)["question_sound"])

    def test_completion_notification_resets_question_cooldown(self):
        self.assertTrue(self.notification("question", 0)["question_sound"])
        completion = self.notification("completion", 59_000)
        self.assertTrue(completion["completion_beep"])
        self.assertTrue(completion["popup"])
        self.assertFalse(self.notification("question", 118_999)["question_sound"])
        self.assertTrue(self.notification("question", 178_999)["question_sound"])

    def test_completion_beep_is_not_throttled_by_cooldown(self):
        self.notification("question", 0)
        self.assertTrue(self.notification("completion", 1)["completion_beep"])

    def test_muting_sounds_does_not_hide_popups_or_mute_other_category(self):
        question = self.notification("question", 0, question_muted=True)
        self.assertTrue(question["popup"])
        self.assertFalse(question["question_sound"])
        completion = self.notification("completion", 1)
        self.assertTrue(completion["popup"])
        self.assertTrue(completion["completion_beep"])
        question = self.notification("question", 60_001)
        self.assertTrue(question["question_sound"])
        completion = self.notification("completion", 60_002, completion_muted=True)
        self.assertTrue(completion["popup"])
        self.assertFalse(completion["completion_beep"])


class TestQuestionSubmitFlow(unittest.TestCase):
    """Model question-form submit gating; app.js is syntax-checked separately."""

    @staticmethod
    def answerable(fields):
        return [f for f in fields if f.get("type") != "external" and not f.get("hidden")]

    @classmethod
    def needs_submit_card(cls, fields):
        # Mirrors questionNeedsSubmitCard(): several questions always collect
        # answers behind the Submit answer card, and so do single-question
        # forms that render a multi-select list or a typed input.
        answerable = cls.answerable(fields)
        if len(answerable) > 1:
            return True
        return any(
            f.get("type") == "multiselect" or (f.get("type") != "boolean" and not f.get("options"))
            for f in answerable
        )

    @classmethod
    def single_select_submits_immediately(cls, fields):
        return not cls.needs_submit_card(fields)

    def test_single_choice_question_submits_immediately(self):
        fields = [{"type": "string", "key": "q1", "options": ["a", "b"], "required": True}]
        self.assertTrue(self.single_select_submits_immediately(fields))

    def test_single_boolean_question_submits_immediately(self):
        fields = [{"type": "boolean", "key": "q1", "required": True}]
        self.assertTrue(self.single_select_submits_immediately(fields))

    def test_multi_question_form_keeps_dialog_open(self):
        fields = [
            {"type": "string", "key": "q1", "options": ["a", "b"], "required": True},
            {"type": "string", "key": "q2", "options": ["c", "d"], "required": True},
        ]
        self.assertFalse(self.single_select_submits_immediately(fields))
        self.assertTrue(self.needs_submit_card(fields))

    def test_conditional_second_question_requires_submit_card(self):
        # A when-gated field still counts as a question: selecting an answer
        # must not submit while another question can still appear.
        fields = [
            {"type": "string", "key": "q1", "options": ["a", "b"], "required": True},
            {"type": "string", "key": "q2", "when": [{"key": "q1", "value": "a"}]},
        ]
        self.assertTrue(self.needs_submit_card(fields))

    def test_single_multiselect_requires_submit_card(self):
        fields = [{"type": "multiselect", "key": "q1", "options": ["a", "b"]}]
        self.assertTrue(self.needs_submit_card(fields))

    def test_single_typed_question_requires_submit_card(self):
        fields = [{"type": "string", "key": "q1", "required": True}]
        self.assertTrue(self.needs_submit_card(fields))

    def test_hidden_and_external_fields_do_not_count_as_questions(self):
        fields = [
            {"type": "string", "key": "q1", "options": ["a", "b"], "required": True},
            {"type": "string", "key": "q2", "hidden": True, "default": "x"},
            {"type": "external", "key": "link", "url": "https://example.com"},
        ]
        self.assertTrue(self.single_select_submits_immediately(fields))


class TestQuestionDelineation(unittest.TestCase):
    """Model question-form delineation; app.js is syntax-checked separately."""

    @classmethod
    def visible_fields(cls, fields, answers):
        # Mirrors updateQuestionVisibility(): static hidden flags always hide a
        # field, and when-gated fields hide until a current answer satisfies a
        # condition (an unanswered key keeps the gated field hidden).
        def hidden(field):
            if field.get("hidden"):
                return True
            conditions = field.get("when")
            if not isinstance(conditions, list):
                return False
            for condition in conditions:
                value = answers.get(condition["key"])
                if value is None:
                    return True
                matches = (
                    condition["value"] in value
                    if isinstance(value, list)
                    else value == condition["value"] or str(value) == str(condition["value"])
                )
                if condition.get("op") == "neq":
                    if matches:
                        return True
                elif not matches:
                    return True
            return False

        return [field for field in fields if not hidden(field)]

    @classmethod
    def delineated(cls, fields, answers):
        # Mirrors the has-multiple toggle: numbered headings and dividers
        # apply only when more than one field group is visible.
        return len(cls.visible_fields(fields, answers)) > 1

    def test_single_question_stays_compact(self):
        fields = [{"type": "string", "key": "q1", "options": ["a", "b"], "required": True}]
        self.assertFalse(self.delineated(fields, {}))

    def test_multiple_questions_are_delineated(self):
        fields = [
            {"type": "string", "key": "q1", "options": ["a", "b"], "required": True},
            {"type": "string", "key": "q2", "options": ["c", "d"], "required": True},
        ]
        self.assertTrue(self.delineated(fields, {}))

    def test_conditional_question_delineates_only_when_visible(self):
        fields = [
            {"type": "string", "key": "q1", "options": ["a", "b"], "required": True},
            {"type": "string", "key": "q2", "when": [{"key": "q1", "value": "a"}]},
        ]
        # The gated field stays hidden before q1 is answered and when the
        # answer does not satisfy the condition; it is delineated once shown.
        self.assertFalse(self.delineated(fields, {}))
        self.assertFalse(self.delineated(fields, {"q1": "b"}))
        self.assertTrue(self.delineated(fields, {"q1": "a"}))

    def test_hidden_field_does_not_trigger_delineation(self):
        fields = [
            {"type": "string", "key": "q1", "options": ["a", "b"], "required": True},
            {"type": "string", "key": "q2", "hidden": True, "default": "x"},
        ]
        self.assertFalse(self.delineated(fields, {}))

    def test_external_step_counts_as_a_visible_group(self):
        # External steps render like questions (label plus link), so a form
        # mixing a question and a link still delineates the two groups.
        fields = [
            {"type": "string", "key": "q1", "options": ["a", "b"], "required": True},
            {"type": "external", "key": "link", "url": "https://example.com"},
        ]
        self.assertTrue(self.delineated(fields, {}))


# --------------------------------------------------------------------------
# Fixtures (shapes captured from llama.cpp b11669 and OpenCode 2.4.5)
# --------------------------------------------------------------------------

NVIDIA_SMI_SAMPLE = (
    "0, NVIDIA RTX PRO 2000 Blackwell Generation Laptop GPU, 58, 8, 7288, 8151, 67, 30.57\n"
    "1, NVIDIA RTX PRO 2000 Blackwell Generation Laptop GPU, 12, 3, 1024, 8151, 61, 18.02\n"
)

NVIDIA_SMI_NA = "0, GPU X, N/A, N/A, 7288, 8151, [Not Supported], 30.57\n"

MEMINFO_SAMPLE = (
    "MemTotal:       24000000 kB\n"
    "MemFree:         4000000 kB\n"
    "MemAvailable:   18000000 kB\n"
    "Buffers:          500000 kB\n"
)

SLOTS_SAMPLE = [
    {
        "id": 0,
        "n_ctx": 32768,
        "speculative": False,
        "is_processing": True,
        "id_task": 4112,
        "n_prompt_tokens": 13806,
        "n_prompt_tokens_processed": 13294,
        "n_prompt_tokens_cache": 512,
        "next_token": [
            {"has_next_token": True, "has_new_line": False, "n_remain": 4096, "n_decoded": 120}
        ],
    },
    {
        "id": 1,
        "n_ctx": 8192,
        "is_processing": False,
        "n_prompt_tokens": 0,
        "n_prompt_tokens_processed": 0,
        "n_prompt_tokens_cache": 0,
        "next_token": [],
    },
]

PROPS_SAMPLE = {
    "model_path": "/home/me/models/Qwen3.6-35B-A3B-UD-IQ4_XS.gguf",
    "model_alias": "qwen3.6-35b-a3b",
    "is_sleeping": False,
    "build_info": "b11669-620d2225c",
    "total_slots": 2,
}

OC_SESSIONS_SAMPLE = [
    {
        "id": "ses_work",
        "agent": "Build-GLM",
        "model": {"id": "rits/zai-org/glm-5-3"},
        "outcome": None,
        "time": {"created": 1000, "updated": 2000},
        "title": "Working session",
        "location": {"directory": "/home/x/proj"},
        "tokens": {"input": 1000, "output": 200, "reasoning": 50},
        "cost": 0.5,
    },
    {
        "id": "ses_fail",
        "agent": "build",
        "outcome": "failed",
        "time": {"updated": 3000},
        "title": "Failed session",
        "location": {"directory": "/home/x/other"},
        "tokens": {},
        "cost": 0.0,
    },
    {
        "id": "ses_done",
        "agent": "build",
        "outcome": "succeeded",
        "time": {"updated": 4000},
        "title": "Done session",
        "location": {"directory": "/home/x/other"},
        "tokens": {},
        "cost": 0.0,
    },
    {
        "id": "ses_child",
        "parentID": "ses_work",
        "agent": "explore",
        "time": {"updated": 9999},
        "title": "subagent child (must be skipped)",
        "location": {},
        "tokens": {},
    },
]

OC_AGENTS_SAMPLE = [
    {"id": "plan", "name": "Plan"},
    {"id": "build", "name": "Build"},
    {"id": "Build-GLM", "name": "Build-GLM"},
    {"id": "explore", "name": "Explore"},
]

OC_PERMS_SAMPLE = [{"sessionID": "ses_work", "type": "bash"}]

# Newest-first message pages (as OpenCode serves them) for the transcript
# proxy: a user turn, a tool-carrying assistant turn, and a plain one.
TRANSCRIPT_MESSAGES_SAMPLE = [
    {
        "id": "msg_3",
        "type": "assistant",
        "agent": "build",
        "time": {"created": 3000},
        "content": [
            {"type": "text", "text": "Organized the files."},
            {
                "type": "tool",
                "id": "tl_1",
                "name": "shell",
                "state": {
                    "status": "completed",
                    "input": {"command": "ls /tmp"},
                    "content": [{"type": "text", "text": "file-a\nfile-b"}],
                },
            },
        ],
    },
    {
        "id": "msg_2",
        "type": "user",
        "time": {"created": 2000},
        "text": "List the files",
        "metadata": {"displayText": "List the files"},
    },
    {
        "id": "msg_1",
        "type": "assistant",
        "agent": "build",
        "time": {"created": 1000},
        "content": [{"type": "text", "text": "Hello!"}],
    },
]


class TestOpenLatestNotification(unittest.TestCase):
    """Model latest-note selection and 'n' key gating; app.js is syntax-checked separately."""

    @staticmethod
    def completion_key(note):
        # Mirrors completionNoteKey(): persisted notes keep their database id,
        # live notes fall back to the attention-tracking composite.
        if note.get("id"):
            return f"id:{note['id']}"
        return "|".join(
            str(part)
            for part in (note.get("ts"), note.get("kind"), note.get("text"), note.get("detail"))
        )

    @classmethod
    def actionable_question(cls, note):
        return (
            note.get("kind") == "question"
            and note.get("form_status") == "pending"
            and note.get("session_id")
            and note.get("form_id")
        )

    @classmethod
    def actionable_completion(cls, note, muted_keys=frozenset()):
        return (
            note.get("kind") == "ok"
            and note.get("text") == "Session completed"
            and note.get("open_url")
            and note.get("session_id")
            and not note.get("viewed_ms")
            and cls.completion_key(note) not in muted_keys
        )

    @classmethod
    def latest(cls, notes, muted_keys=frozenset()):
        # Newest-first across both kinds: whatever actionable note is newest.
        for note in reversed(notes):
            if cls.actionable_question(note):
                return ("question", note)
            if cls.actionable_completion(note, muted_keys):
                return ("completion", note)
        return None

    @staticmethod
    def shortcut_fires(event, dialog_open=False):
        if dialog_open:
            return False
        if event.get("ctrl") or event.get("alt") or event.get("meta"):
            return False
        if event.get("repeat") or event.get("composing"):
            return False
        if str(event.get("key", "")).lower() != "n":
            return False
        return not (
            event.get("target_tag") in {"INPUT", "TEXTAREA", "SELECT"}
            or event.get("content_editable")
        )

    def test_newest_actionable_wins_across_kinds(self):
        notes = [
            {
                "kind": "question",
                "form_status": "pending",
                "session_id": "s1",
                "form_id": "f1",
                "ts": 1,
            },
            {
                "kind": "ok",
                "text": "Session completed",
                "session_id": "s2",
                "open_url": "http://x/2",
                "ts": 2,
            },
        ]
        self.assertEqual(self.latest(notes)[0], "completion")

    def test_newer_pending_question_wins_over_older_completion(self):
        notes = [
            {
                "kind": "ok",
                "text": "Session completed",
                "session_id": "s1",
                "open_url": "http://x/1",
                "ts": 1,
            },
            {
                "kind": "question",
                "form_status": "pending",
                "session_id": "s2",
                "form_id": "f2",
                "ts": 2,
            },
        ]
        self.assertEqual(self.latest(notes)[0], "question")

    def test_failures_warnings_and_system_notes_are_never_actionable(self):
        notes = [
            {"kind": "warn", "text": "GPU warm", "ts": 1},
            {
                "kind": "err",
                "text": "Session failed",
                "session_id": "s1",
                "open_url": "http://x/1",
                "ts": 2,
            },
            {"kind": "gpu", "text": "VRAM high", "ts": 3},
            {"kind": "system", "text": "Dashboard started", "ts": 4},
        ]
        self.assertIsNone(self.latest(notes))

    def test_settled_or_incomplete_questions_are_skipped(self):
        notes = [
            {
                "kind": "question",
                "form_status": "answered",
                "session_id": "s1",
                "form_id": "f1",
                "ts": 1,
            },
            {
                "kind": "question",
                "form_status": "cancelled",
                "session_id": "s2",
                "form_id": "f2",
                "ts": 2,
            },
            {
                "kind": "question",
                "form_status": "closed",
                "session_id": "s3",
                "form_id": "f3",
                "ts": 3,
            },
            {
                "kind": "question",
                "form_status": "pending",
                "session_id": "s4",
                "form_id": "",
                "ts": 4,
            },
        ]
        self.assertIsNone(self.latest(notes))

    def test_attended_completion_falls_through_to_older_question(self):
        notes = [
            {
                "kind": "question",
                "form_status": "pending",
                "session_id": "s1",
                "form_id": "f1",
                "ts": 1,
            },
            {
                "kind": "ok",
                "text": "Session completed",
                "session_id": "s2",
                "open_url": "http://x/2",
                "viewed_ms": 99,
                "ts": 2,
            },
        ]
        kind, note = self.latest(notes)
        self.assertEqual(kind, "question")
        self.assertEqual(note["session_id"], "s1")

    def test_locally_muted_completion_skips_to_older_one(self):
        older = {
            "kind": "ok",
            "text": "Session completed",
            "session_id": "s1",
            "open_url": "http://x/1",
            "id": 6,
            "ts": 1,
        }
        newer = {
            "kind": "ok",
            "text": "Session completed",
            "session_id": "s2",
            "open_url": "http://x/2",
            "id": 7,
            "ts": 2,
        }
        kind, note = self.latest([older, newer], muted_keys={"id:7"})
        self.assertEqual(kind, "completion")
        self.assertEqual(note["session_id"], "s1")

    def test_completion_without_open_url_is_skipped(self):
        notes = [{"kind": "ok", "text": "Session completed", "session_id": "s1", "ts": 1}]
        self.assertIsNone(self.latest(notes))

    def test_empty_feed_has_nothing_actionable(self):
        self.assertIsNone(self.latest([]))

    def test_plain_and_shifted_n_fire(self):
        self.assertTrue(self.shortcut_fires({"key": "n", "target_tag": "BODY"}))
        self.assertTrue(self.shortcut_fires({"key": "N", "target_tag": "BODY"}))

    def test_modifiers_repeat_composing_and_other_keys_do_not_fire(self):
        base = {"key": "n", "target_tag": "BODY"}
        self.assertFalse(self.shortcut_fires({**base, "ctrl": True}))
        self.assertFalse(self.shortcut_fires({**base, "alt": True}))
        self.assertFalse(self.shortcut_fires({**base, "meta": True}))
        self.assertFalse(self.shortcut_fires({**base, "repeat": True}))
        self.assertFalse(self.shortcut_fires({**base, "composing": True}))
        self.assertFalse(self.shortcut_fires({"key": "Enter", "target_tag": "BODY"}))
        self.assertFalse(self.shortcut_fires({"key": "a", "target_tag": "BODY"}))

    def test_shortcut_does_not_fire_while_typing(self):
        for tag in ("INPUT", "TEXTAREA", "SELECT"):
            self.assertFalse(self.shortcut_fires({"key": "n", "target_tag": tag}))
        self.assertFalse(
            self.shortcut_fires({"key": "n", "target_tag": "BODY", "content_editable": True})
        )
        # Focused buttons and notification rows are not typing contexts.
        self.assertTrue(self.shortcut_fires({"key": "n", "target_tag": "BUTTON"}))
        self.assertTrue(self.shortcut_fires({"key": "n", "target_tag": "LI"}))

    def test_shortcut_does_not_fire_while_dialog_open(self):
        base = {"key": "n", "target_tag": "BODY"}
        self.assertFalse(self.shortcut_fires(base, dialog_open=True))


def oc_message(
    msg_id,
    created_ms,
    cost=0.0,
    input_tokens=0,
    output_tokens=0,
    reasoning=0,
    cache_read=0,
    cache_write=0,
):
    """A minimal OpenCode message carrying usage metadata (no content)."""
    return {
        "id": msg_id,
        "type": "assistant",
        "time": {"created": created_ms},
        "cost": cost,
        "tokens": {
            "input": input_tokens,
            "output": output_tokens,
            "reasoning": reasoning,
            "cache": {"read": cache_read, "write": cache_write},
        },
    }


def temp_store(testcase):
    """A DashboardStore backed by a per-test temporary directory."""
    directory = tempfile.TemporaryDirectory()
    testcase.addCleanup(directory.cleanup)
    return store.DashboardStore(Path(directory.name) / "dashboard.db")


# --------------------------------------------------------------------------
# Pure helper tests
# --------------------------------------------------------------------------


class TestUnwrap(unittest.TestCase):
    def test_bare_list(self):
        self.assertEqual(server.unwrap([1, 2]), [1, 2])

    def test_location_data_wrapper(self):
        self.assertEqual(server.unwrap({"location": {}, "data": [1]}), [1])

    def test_data_cursor_wrapper(self):
        # regression: /api/session returns {"data": [...], "cursor": ...}
        payload = {"data": OC_SESSIONS_SAMPLE, "cursor": "abc"}
        self.assertEqual(server.unwrap(payload), OC_SESSIONS_SAMPLE)

    def test_data_map(self):
        # /api/session/active returns {"data": {id: status}}
        payload = {"data": {"ses_x": {"type": "running"}}}
        self.assertEqual(server.unwrap(payload), {"ses_x": {"type": "running"}})

    def test_plain_dict_without_data(self):
        payload = {"version": "2.4.5"}
        self.assertEqual(server.unwrap(payload), payload)


class TestFormAnswerValidation(unittest.TestCase):
    def test_field_keyed_values_are_accepted(self):
        self.assertTrue(
            server.valid_form_answer(
                {"text": "hello", "count": 2, "enabled": False, "choices": ["a", "b"]}
            )
        )

    def test_invalid_or_unbounded_values_are_rejected(self):
        self.assertFalse(server.valid_form_answer(["not", "an", "object"]))
        self.assertFalse(server.valid_form_answer({}))
        self.assertFalse(server.valid_form_answer({"field": float("nan")}))
        self.assertFalse(server.valid_form_answer({"field": "x" * 100_001}))


class TestHardwareParsing(unittest.TestCase):
    def test_parse_nvidia_smi_two_gpus(self):
        gpus = server.parse_nvidia_smi_output(NVIDIA_SMI_SAMPLE)
        self.assertEqual(len(gpus), 2)
        gpu0, gpu1 = gpus
        self.assertEqual(gpu0["index"], 0)
        self.assertEqual(gpu0["util"], 58.0)
        self.assertEqual(gpu0["mem_used_mb"], 7288.0)
        self.assertEqual(gpu0["mem_total_mb"], 8151.0)
        self.assertEqual(gpu0["mem_percent"], 89.4)
        self.assertEqual(gpu0["temp_c"], 67.0)
        self.assertEqual(gpu0["power_w"], 30.57)
        self.assertEqual(gpu1["index"], 1)
        self.assertEqual(gpu1["util"], 12.0)

    def test_parse_nvidia_smi_na_values(self):
        gpus = server.parse_nvidia_smi_output(NVIDIA_SMI_NA)
        self.assertEqual(len(gpus), 1)
        self.assertIsNone(gpus[0]["util"])
        self.assertIsNone(gpus[0]["temp_c"])
        self.assertEqual(gpus[0]["mem_used_mb"], 7288.0)

    def test_parse_nvidia_smi_short_row_skipped(self):
        self.assertEqual(server.parse_nvidia_smi_output("0, GPU X\n"), [])

    def test_cpu_delta_percent(self):
        # 50 of 100 new ticks were busy -> 50%
        self.assertEqual(server.cpu_delta_percent((100, 1000), (150, 1100)), 50.0)
        self.assertEqual(server.cpu_delta_percent(None, (150, 1100)), 0.0)
        self.assertEqual(server.cpu_delta_percent((100, 1000), (100, 1000)), 0.0)
        self.assertEqual(server.cpu_delta_percent((100, 1000), (0, 1100)), 100.0)  # clamped

    def test_parse_meminfo(self):
        ram = server.parse_meminfo(MEMINFO_SAMPLE)
        self.assertEqual(ram["total_mb"], 24000000 // 1024)
        self.assertEqual(ram["used_mb"], 6000000 // 1024)
        self.assertEqual(ram["percent"], 25.0)


class TestSlotMath(unittest.TestCase):
    def test_slot_totals(self):
        totals = server.slot_totals(SLOTS_SAMPLE)
        self.assertEqual(totals["prompt"], 13294)
        self.assertEqual(totals["decoded"], 120)
        self.assertEqual(totals["cached"], 512)
        self.assertEqual(totals["ctx_total"], 40960)
        self.assertEqual(totals["processing"], 1)

    def test_slot_totals_empty(self):
        self.assertEqual(
            server.slot_totals([]),
            {"prompt": 0, "decoded": 0, "cached": 0, "ctx_total": 0, "processing": 0},
        )

    def test_token_rates(self):
        totals = {"prompt": 1000, "decoded": 100}
        self.assertEqual(server.token_rates(None, totals, 10.0), (0.0, 0.0))
        # 100 prompt tokens and 40 generated tokens over 2 seconds
        self.assertEqual(server.token_rates((8.0, 900, 60), totals, 10.0), (50.0, 20.0))
        # counters that went backwards (slot reset) clamp to zero
        self.assertEqual(server.token_rates((8.0, 2000, 500), totals, 10.0), (0.0, 0.0))


class TestSessionRows(unittest.TestCase):
    def test_build_session_rows(self):
        active = {"ses_work": {"type": "running"}}
        agent_names = {a["id"]: a["name"] for a in OC_AGENTS_SAMPLE}
        rows = server.build_session_rows(OC_SESSIONS_SAMPLE, active, agent_names)

        self.assertEqual([r["id"] for r in rows], ["ses_done", "ses_fail", "ses_work"])
        by_id = {r["id"]: r for r in rows}
        self.assertEqual(by_id["ses_done"]["status"], "completed")
        self.assertEqual(by_id["ses_fail"]["status"], "failed")
        self.assertEqual(by_id["ses_work"]["status"], "working")
        self.assertEqual(by_id["ses_fail"]["agent"], "Build")
        self.assertEqual(by_id["ses_work"]["model"], "glm-5-3")
        self.assertEqual(by_id["ses_work"]["tokens_in"], 1050)
        self.assertEqual(by_id["ses_work"]["tokens_out"], 200)
        self.assertEqual(by_id["ses_work"]["directory"], "proj")
        self.assertNotIn("ses_child", by_id)  # subagent children skipped

    def test_build_session_rows_limit(self):
        many = [
            dict(s, id=f"ses_{i}", time={"updated": i})
            for i, s in enumerate(OC_SESSIONS_SAMPLE * 6)
        ]
        rows = server.build_session_rows(many, {}, {}, limit=3)
        self.assertEqual(len(rows), 3)

    def test_build_session_rows_unsorted_input(self):
        rows = server.build_session_rows(list(reversed(OC_SESSIONS_SAMPLE)), {}, {})
        # newest first among top-level sessions (child is always skipped)
        self.assertEqual(rows[0]["id"], "ses_done")


class TestOpenCodeSessionUrl(unittest.TestCase):
    def test_builds_native_session_url(self):
        url = server.opencode_session_url(
            "http://127.0.0.1:49374/",
            "ses_da9756a29ffexV7l6P5cNkh6V3",
        )
        self.assertEqual(
            url,
            "http://127.0.0.1:49374/server/"
            "aHR0cDovLzEyNy4wLjAuMTo0OTM3NA/session/"
            "ses_da9756a29ffexV7l6P5cNkh6V3",
        )

    def test_encodes_server_and_session_as_single_path_segments(self):
        server_url = "https://example.test:8443/a path/π"
        session_id = "ses/a+b?c"
        url = server.opencode_session_url(server_url, session_id)
        parsed_url = urllib.parse.urlsplit(url)
        self.assertEqual(parsed_url.netloc, "example.test:8443")
        parts = parsed_url.path.split("/")
        encoded_server = urllib.parse.unquote(parts[-3])
        padded_server = encoded_server + "=" * (-len(encoded_server) % 4)
        self.assertEqual(base64.b64decode(padded_server).decode(), server_url)
        self.assertEqual(urllib.parse.unquote(parts[-1]), session_id)

    def test_rejects_non_http_server_urls_and_missing_session_ids(self):
        self.assertEqual(server.opencode_session_url("javascript:alert(1)", "ses_x"), "")
        self.assertEqual(server.opencode_session_url("http://localhost:49374", ""), "")


class TestSessionRecord(unittest.TestCase):
    """session_record() builds the full persistence row for every session."""

    def test_record_from_opencode_session(self):
        record = server.session_record(OC_SESSIONS_SAMPLE[0], {"ses_work": {"type": "running"}})
        self.assertEqual(record["id"], "ses_work")
        self.assertEqual(record["status"], "working")
        self.assertEqual(record["agent_id"], "Build-GLM")
        self.assertEqual(record["model_id"], "rits/zai-org/glm-5-3")
        self.assertEqual(record["directory"], "/home/x/proj")
        self.assertEqual(record["title"], "Working session")
        self.assertIsNone(record["parent_id"])
        # cost and token totals are dedicated columns
        self.assertEqual(record["cost"], 0.5)
        self.assertEqual(record["tokens_in"], 1050)  # input + reasoning
        self.assertEqual(record["tokens_out"], 200)
        self.assertEqual(record["tokens_reasoning"], 50)
        self.assertEqual(record["created_ms"], 1000)
        self.assertEqual(record["updated_ms"], 2000)

    def test_record_keeps_child_parent_and_cache(self):
        sess = {
            "id": "ses_child2",
            "parentID": "ses_work",
            "projectID": "proj_hash",
            "agent": "explore",
            "tokens": {"input": 5, "output": 6, "reasoning": 0, "cache": {"read": 7, "write": 8}},
            "time": {"updated": 42},
            "location": {"directory": "/home/x/proj/"},
        }
        record = server.session_record(sess, {})
        self.assertEqual(record["parent_id"], "ses_work")
        self.assertEqual(record["project_id"], "proj_hash")
        self.assertEqual(record["status"], "idle")
        self.assertEqual(record["cache_read"], 7)
        self.assertEqual(record["cache_write"], 8)
        self.assertEqual(record["directory"], "/home/x/proj")  # trailing slash stripped
        self.assertEqual(record["cost"], 0.0)
        self.assertIsNone(record["created_ms"])

    def test_status_derivation(self):
        self.assertEqual(server.session_status({"id": "s", "outcome": None}, {"s": 1}), "working")
        self.assertEqual(server.session_status({"id": "s", "outcome": "failed"}, {}), "failed")
        self.assertEqual(
            server.session_status({"id": "s", "outcome": "succeeded"}, {}), "completed"
        )
        self.assertEqual(server.session_status({"id": "s", "outcome": None}, {}), "idle")


class TestUnwrapPage(unittest.TestCase):
    def test_data_cursor_wrapper(self):
        payload = {"data": OC_SESSIONS_SAMPLE, "cursor": {"next": "cur_2", "previous": None}}
        page, cursor = server.unwrap_page(payload)
        self.assertEqual(page, OC_SESSIONS_SAMPLE)
        self.assertEqual(cursor, "cur_2")

    def test_wrapper_without_next_cursor_ends_pagination(self):
        page, cursor = server.unwrap_page({"data": [], "cursor": {"next": None}})
        self.assertEqual(page, [])
        self.assertIsNone(cursor)

    def test_bare_list(self):
        page, cursor = server.unwrap_page([{"id": "s"}])
        self.assertEqual(page, [{"id": "s"}])
        self.assertIsNone(cursor)

    def test_unexpected_payload(self):
        self.assertEqual(server.unwrap_page({"error": "x"}), ([], None))
        self.assertEqual(server.unwrap_page(None), ([], None))


# --------------------------------------------------------------------------
# Notification pipeline tests
# --------------------------------------------------------------------------


class TestNotifications(unittest.TestCase):
    def setUp(self):
        self.state = server.State()

    def test_notify_dedupe(self):
        self.state.notify("warn", "same text", "d1")
        self.state.notify("warn", "same text", "d1")
        self.assertEqual(len(self.state.data["notifications"]), 1)
        self.state.notify("warn", "other text", "d1")
        self.assertEqual(len(self.state.data["notifications"]), 2)

    def test_notify_cap(self):
        for i in range(server.MAX_NOTIFICATIONS + 10):
            self.state.notify("ok", f"note {i}")
        notes = self.state.data["notifications"]
        self.assertEqual(len(notes), server.MAX_NOTIFICATIONS)
        self.assertEqual(notes[-1]["text"], f"note {server.MAX_NOTIFICATIONS + 9}")

    def test_snapshot_is_isolated_copy(self):
        snap = self.state.snapshot()
        snap["notifications"].append({"ts": 0, "kind": "x", "text": "y", "detail": ""})
        self.assertEqual(len(self.state.snapshot()["notifications"]), 0)

    def test_handle_event(self):
        self.state.update(
            "opencode",
            {
                "connected": True,
                "sessions": [
                    {
                        "id": "ses_TEST1",
                        "title": "Dashboard build",
                        "agent": "Build-GLM",
                        "status": "working",
                    }
                ],
            },
        )
        events = [
            {"type": "server.connected", "data": {}},
            {
                "type": "session.reasoning.delta",
                "data": {"sessionID": "ses_TEST1", "delta": "private-reasoning-delta"},
            },
            {"type": "permission.asked", "data": {"sessionID": "ses_TEST1"}},
            {"type": "session.execution.succeeded", "data": {"sessionID": "ses_TEST1"}},
            {"type": "session.execution.failed", "data": {"sessionID": "ses_UNKNOWN9"}},
            {"type": "not.json", "data": "garbage-sentinel"},
        ]
        for event in events:
            server.handle_event(self.state, event, "http://127.0.0.1:49374")

        notes = self.state.data["notifications"]
        self.assertEqual([n["kind"] for n in notes], ["warn", "ok", "err"])
        self.assertEqual(notes[0]["text"], "Permission needed")
        self.assertEqual(notes[0]["detail"], "Build-GLM · Dashboard build")
        self.assertIn("ses_UNKNOWN9"[-6:], notes[2]["detail"])
        # completions link to their session like failures do
        self.assertEqual(notes[1]["text"], "Session completed")
        self.assertEqual(notes[1]["session_id"], "ses_TEST1")
        self.assertEqual(
            notes[1]["open_url"],
            server.opencode_session_url("http://127.0.0.1:49374", "ses_TEST1"),
        )
        self.assertEqual(
            notes[2]["open_url"],
            server.opencode_session_url("http://127.0.0.1:49374", "ses_UNKNOWN9"),
        )
        self.assertNotIn("open_url", notes[0])
        # message/reasoning content must never leak into notifications
        for note in notes:
            self.assertNotIn("private-reasoning-delta", note["text"] + note["detail"])

    def test_attach_note_links_rebuilds_restored_links(self):
        summary = {
            "notifications": [
                {"kind": "ok", "text": "Session completed", "session_id": "ses_a"},
                {"kind": "err", "text": "Session failed", "session_id": "ses_b"},
                {
                    "kind": "ok",
                    "text": "Session completed",
                    "session_id": "ses_c",
                    "open_url": "http://keep.example/",
                },
                {"kind": "ok", "text": "Session completed"},
                {"kind": "warn", "text": "Permission needed", "session_id": "ses_d"},
            ]
        }
        server.attach_note_links(summary, "http://127.0.0.1:49374")
        notes = summary["notifications"]
        self.assertEqual(
            notes[0]["open_url"], server.opencode_session_url("http://127.0.0.1:49374", "ses_a")
        )
        self.assertEqual(
            notes[1]["open_url"], server.opencode_session_url("http://127.0.0.1:49374", "ses_b")
        )
        self.assertEqual(notes[2]["open_url"], "http://keep.example/")
        self.assertNotIn("open_url", notes[3])
        self.assertNotIn("open_url", notes[4])

    def test_attach_note_links_without_opencode_url_is_noop(self):
        summary = {
            "notifications": [{"kind": "ok", "text": "Session completed", "session_id": "ses_a"}]
        }
        server.attach_note_links(summary, "")
        self.assertNotIn("open_url", summary["notifications"][0])

    def test_mark_session_viewed_ages_session_and_its_notes(self):
        self.state.update(
            "opencode",
            {
                "connected": True,
                "sessions": [
                    {"id": "ses_A", "title": "Alpha", "status": "completed", "updated": 1},
                    {"id": "ses_B", "title": "Beta", "status": "completed", "updated": 1},
                ],
            },
        )
        self.state.notify("ok", "Session completed", "Alpha", event_id="evt_a", session_id="ses_A")
        self.state.notify("ok", "Session completed", "Beta", event_id="evt_b", session_id="ses_B")
        self.state.notify(
            "question",
            "Question needs response",
            event_id="ses_A:form_1",
            session_id="ses_A",
            form_id="form_1",
        )

        self.state.mark_session_viewed("ses_A")

        summary = self.state.snapshot()
        rows = {row["id"]: row for row in summary["opencode"]["sessions"]}
        self.assertIn("viewed_ms", rows["ses_A"])
        self.assertNotIn("viewed_ms", rows["ses_B"])
        notes = {note["event_id"]: note for note in summary["notifications"]}
        self.assertIn("viewed_ms", notes["evt_a"])  # completion dims
        self.assertNotIn("viewed_ms", notes["evt_b"])  # other session untouched
        # a pending question keeps its attention color
        self.assertNotIn("viewed_ms", notes["ses_A:form_1"])

    def test_new_completion_clears_viewed_state(self):
        self.state.update(
            "opencode",
            {
                "connected": True,
                "sessions": [
                    {"id": "ses_A", "title": "Alpha", "status": "completed", "updated": 1}
                ],
            },
        )
        self.state.mark_session_viewed("ses_A")
        self.assertIn("viewed_ms", self.state.snapshot()["opencode"]["sessions"][0])

        server.handle_event(
            self.state,
            {"type": "session.execution.succeeded", "data": {"sessionID": "ses_A"}},
            "http://127.0.0.1:49374",
        )

        summary = self.state.snapshot()
        self.assertNotIn("viewed_ms", summary["opencode"]["sessions"][0])
        note = next(n for n in summary["notifications"] if n["text"] == "Session completed")
        self.assertNotIn("viewed_ms", note)

    def test_form_lifecycle_updates_question_notification(self):
        server.handle_event(
            self.state,
            {
                "type": "form.created",
                "data": {
                    "form": {
                        "id": "form_123",
                        "sessionID": "ses_TEST1",
                    }
                },
            },
        )
        note = self.state.snapshot()["notifications"][0]
        self.assertEqual(note["form_status"], "pending")
        self.assertEqual(note["session_id"], "ses_TEST1")
        self.assertEqual(note["form_id"], "form_123")

        server.handle_event(
            self.state,
            {
                "type": "form.replied",
                "data": {"id": "form_123", "sessionID": "ses_TEST1", "answer": {"choice": "yes"}},
            },
        )
        self.assertEqual(self.state.snapshot()["notifications"][0]["form_status"], "answered")

        server.handle_event(
            self.state,
            {
                "type": "form.cancelled",
                "data": {"id": "form_123", "sessionID": "ses_TEST1"},
            },
        )
        self.assertEqual(self.state.snapshot()["notifications"][0]["form_status"], "cancelled")

    def test_gpu_alert_and_cooldown(self):
        collector = server.HardwareCollector(self.state)
        hot = {
            "index": 0,
            "name": "X",
            "mem_percent": 95.0,
            "mem_used_mb": 7700.0,
            "mem_total_mb": 8151.0,
        }
        cool = {
            "index": 1,
            "name": "Y",
            "mem_percent": 40.0,
            "mem_used_mb": 3000.0,
            "mem_total_mb": 8151.0,
        }
        collector._check_gpu_alerts([hot, cool])
        collector._check_gpu_alerts([hot, cool])  # within cooldown — no duplicate
        notes = self.state.data["notifications"]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["kind"], "gpu")
        self.assertIn("GPU 0", notes[0]["text"])


# --------------------------------------------------------------------------
# Fake services for collector integration tests
# --------------------------------------------------------------------------


class FakeLlamaHandler(BaseHTTPRequestHandler):
    """Serves canned llama.cpp /health, /slots, /props responses."""

    slots: ClassVar[list] = list(SLOTS_SAMPLE)
    props: ClassVar[dict] = dict(PROPS_SAMPLE)

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/health":
            body, code = {"status": "ok"}, 200
        elif self.path == "/slots":
            body, code = self.slots, 200
        elif self.path == "/props":
            body, code = self.props, 200
        else:
            body, code = {"error": "not found"}, 404
        payload = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class FakeOpenCodeHandler(BaseHTTPRequestHandler):
    """Serves canned OpenCode API responses; enforces Basic auth."""

    password = "test-pw"
    posted_answer: ClassVar[object] = None
    # Full listing used by paginated sync requests (?order=desc&cursor=…).
    all_sessions: ClassVar[list] = list(OC_SESSIONS_SAMPLE)
    # Per-session message lists (newest first) served by /api/session/{id}/message.
    session_messages: ClassVar[dict] = {}
    # Sessions whose message route answers 404, mirroring OpenCode's unknown-
    # session error. Empty by default: other tests read unknown ids as empty.
    missing_message_sessions: ClassVar[set] = set()
    # Counts message-list requests so tests can assert incremental behavior.
    message_gets: ClassVar[int] = 0
    projects: ClassVar[list] = []
    session_details: ClassVar[dict] = {}
    transcript_agents: ClassVar[list] = []
    transcript_models: ClassVar[list] = []
    agent_queries: ClassVar[list] = []
    model_queries: ClassVar[list] = []
    # Cold-location simulation: /api/agent serves an empty list until
    # GET /api/location resolves the location (OpenCode registers lazily).
    agent_gets: ClassVar[int] = 0
    agent_list_sequence: ClassVar[list] = []
    agents_empty_until_location: ClassVar[bool] = False
    location_queries: ClassVar[list] = []
    location_status: ClassVar[int] = 200
    location_resolved: ClassVar[bool] = False
    posted_prompt: ClassVar[object] = None
    switched_agent: ClassVar[object] = None
    switched_model: ClassVar[object] = None
    compact_request: ClassVar[object] = None
    transcript_action_status: ClassVar[int] = 200
    created_session_payload: ClassVar[object] = None
    create_session_response: ClassVar[dict] = {
        "data": {"id": "ses_created", "title": "New session"}
    }
    create_session_status: ClassVar[int] = 201
    create_session_calls: ClassVar[int] = 0

    def log_message(self, *args):
        pass

    def _reply(self, body, code=200):
        payload = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _authorized(self):
        expected = "Basic " + base64.b64encode(f"opencode:{self.password}".encode()).decode()
        if self.headers.get("Authorization") != expected:
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False
        return True

    def _session_page(self, query):
        """Serve /api/session?order=desc&limit&cursor pages over all_sessions."""
        limit = int(query.get("limit", ["50"])[0])
        cursor = int(query.get("cursor", ["0"])[0])
        page = self.all_sessions[cursor : cursor + limit]
        next_cursor = cursor + limit
        self._reply(
            {
                "data": page,
                "cursor": {
                    "next": str(next_cursor) if next_cursor < len(self.all_sessions) else None,
                    "previous": None,
                },
            }
        )

    def _message_page(self, session_id, query):
        """Serve /api/session/{id}/message?order=desc&limit&cursor pages."""
        self.__class__.message_gets += 1
        if session_id in self.missing_message_sessions:
            self._reply({"error": "not found"}, 404)
            return
        limit = int(query.get("limit", ["50"])[0])
        cursor = int(query.get("cursor", ["0"])[0])
        messages = self.session_messages.get(session_id, [])
        page = messages[cursor : cursor + limit]
        next_cursor = cursor + limit
        self._reply(
            {
                "data": page,
                "cursor": {
                    "next": str(next_cursor) if next_cursor < len(messages) else None,
                    "previous": None,
                },
            }
        )

    def do_GET(self):
        if not self._authorized():
            return
        parsed = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        message_match = re.fullmatch(r"/api/session/([^/]+)/message", parsed.path)
        if message_match:
            self._message_page(message_match.group(1), query)
            return
        session_match = re.fullmatch(r"/api/session/([^/]+)", parsed.path)
        if session_match and session_match.group(1) != "active" and "order" not in query:
            session_id = session_match.group(1)
            if session_id in self.missing_message_sessions:
                self._reply({"error": "not found"}, 404)
                return
            detail = self.session_details.get(
                session_id,
                {
                    "id": session_id,
                    "agent": "build",
                    "location": {"directory": "/workspace/project"},
                },
            )
            self._reply({"data": detail})
            return
        if parsed.path == "/api/agent":
            self.__class__.agent_queries.append(query)
            agents = self.transcript_agents or OC_AGENTS_SAMPLE
            if self.agents_empty_until_location and not self.location_resolved:
                agents = []
            elif self.agent_list_sequence:
                agents = self.agent_list_sequence[
                    min(self.agent_gets, len(self.agent_list_sequence) - 1)
                ]
            self.__class__.agent_gets += 1
            self._reply({"location": {}, "data": agents})
            return
        if parsed.path == "/api/location":
            self.__class__.location_queries.append(query)
            if self.location_status != 200:
                self._reply({"error": "location unavailable"}, self.location_status)
                return
            self.__class__.location_resolved = True
            self._reply(
                {
                    "directory": query.get("location[directory]", [""])[0],
                    "project": None,
                }
            )
            return
        if parsed.path == "/api/model":
            self.__class__.model_queries.append(query)
            self._reply({"location": {}, "data": self.transcript_models})
            return
        if parsed.path == "/api/session" and "order" in query:
            self._session_page(query)
            return
        routes = {
            "/api/info": ({"version": "2.4.5", "hostname": "testhost"}, 200),
            "/api/project": ({"data": self.projects}, 200),
            "/api/session": ({"data": self.all_sessions, "cursor": "next"}, 200),
            "/api/session/active": ({"data": {"ses_work": {"type": "running"}}}, 200),
            "/api/agent": ({"location": {}, "data": OC_AGENTS_SAMPLE}, 200),
            "/api/permission/request": ({"location": {}, "data": OC_PERMS_SAMPLE}, 200),
            "/api/session/ses_form/form/form_123": (
                {
                    "data": {
                        "id": "form_123",
                        "sessionID": "ses_form",
                        "title": "Choose a response",
                        "fields": [
                            {
                                "key": "choice",
                                "type": "string",
                                "title": "Choice",
                                "options": [{"value": "yes", "label": "Yes"}],
                                "required": True,
                            }
                        ],
                    }
                },
                200,
            ),
            # A form OpenCode already settled reports its state.
            "/api/session/ses_form/form/form_settled": (
                {
                    "data": {
                        "id": "form_settled",
                        "sessionID": "ses_form",
                        "title": "Already answered elsewhere",
                        "fields": [],
                        "state": {"status": "answered", "answer": {}},
                    }
                },
                200,
            ),
        }
        body, code = routes.get(parsed.path, ({"error": "not found"}, 404))
        self._reply(body, code)

    def do_POST(self):
        if not self._authorized():
            return
        parsed = urllib.parse.urlsplit(self.path)
        if re.fullmatch(r"/api/session/([^/]+)/(prompt|agent|model|compact)", parsed.path):
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length)) if length else {}
            if parsed.path.endswith("/prompt"):
                self.__class__.posted_prompt = payload
            elif parsed.path.endswith("/agent"):
                self.__class__.switched_agent = payload
            elif parsed.path.endswith("/model"):
                self.__class__.switched_model = payload
            else:
                self.__class__.compact_request = payload
            if self.transcript_action_status != 200:
                self._reply({"error": "action rejected"}, self.transcript_action_status)
            elif parsed.path.endswith(("/agent", "/model")):
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self._reply({"data": {"ok": True}})
            return
        if parsed.path == "/api/session":
            self.__class__.create_session_calls += 1
            length = int(self.headers.get("Content-Length", "0"))
            self.__class__.created_session_payload = json.loads(self.rfile.read(length))
            self._reply(self.create_session_response, self.create_session_status)
            return
        if parsed.path != "/api/session/ses_form/form/form_123/reply":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        length = int(self.headers["Content-Length"])
        self.__class__.posted_answer = json.loads(self.rfile.read(length))
        self._reply({"data": {"ok": True}})


class ServiceTestCase(unittest.TestCase):
    """Base: run a fake HTTP service on an ephemeral loopback port."""

    handler_cls = FakeLlamaHandler

    @classmethod
    def start_service(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), cls.handler_cls)
        cls.base_url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def stop_service(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Stop urllib from following 303s so tests can assert them."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirect)

DASH_PASSWORD = "correct horse battery staple"  # 29 chars; the gate needs 8+


def make_auth(store=None, **kwargs):
    """A fast AuthManager (low PBKDF2 work factor) for the HTTP tests."""
    kwargs.setdefault("pbkdf2_iterations", 1_000)
    kwargs.setdefault("session_seconds", 3600)
    return server.AuthManager(store, **kwargs)


def http_sign_in(base, password=DASH_PASSWORD, endpoint="/api/auth/login"):
    """Sign in over HTTP; returns the Cookie header for the new session."""
    payload = json.dumps({"password": password}).encode()
    request = urllib.request.Request(
        base + endpoint,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        set_cookie = response.headers.get("Set-Cookie", "")
        match = re.search(r"dashboard_session=([^;]+)", set_cookie)
        assert match, f"no session cookie in {set_cookie!r}"
        return f"dashboard_session={match.group(1)}"


class TestLlamaCollector(ServiceTestCase):
    handler_cls = FakeLlamaHandler

    @classmethod
    def setUpClass(cls):
        cls.start_service()
        cls._orig_url = server.LLAMA_URL
        server.LLAMA_URL = cls.base_url

    @classmethod
    def tearDownClass(cls):
        server.LLAMA_URL = cls._orig_url
        cls.stop_service()

    def test_collect_connected_with_rates(self):
        state = server.State()
        collector = server.LlamaCollector(state)

        collector.collect()  # first sample: no previous -> zero rates
        llm = state.data["llamacpp"]
        self.assertTrue(llm["connected"])
        self.assertEqual(llm["status"], "ok")
        self.assertEqual(llm["model"], "Qwen3.6-35B-A3B-UD-IQ4_XS.gguf")
        self.assertEqual(llm["alias"], "qwen3.6-35b-a3b")
        self.assertEqual(llm["slots_total"], 2)
        self.assertEqual(llm["slots_processing"], 1)
        self.assertEqual(llm["ctx_used"], 13294 + 120)
        self.assertEqual(llm["ctx_total"], 40960)
        self.assertEqual(llm["cached_tokens"], 512)
        self.assertEqual(llm["prompt_tok_s"], 0.0)

        # simulate a previous sample 2s ago with 100 fewer prompt tokens,
        # 40 fewer decoded tokens -> instant rates (50, 20), EMA 0.4x
        totals = server.slot_totals(SLOTS_SAMPLE)
        collector.prev_totals = (time.time() - 2.0, totals["prompt"] - 100, totals["decoded"] - 40)
        collector.collect()
        llm = state.data["llamacpp"]
        self.assertAlmostEqual(llm["prompt_tok_s"], 20.0, places=1)
        self.assertAlmostEqual(llm["gen_tok_s"], 8.0, places=1)

    def test_collect_disconnected(self):
        state = server.State()
        collector = server.LlamaCollector(state)
        collector.was_connected = True  # pretend we were up -> expect a notification
        orig_url = server.LLAMA_URL
        try:
            server.LLAMA_URL = "http://127.0.0.1:1"  # nothing listens here
            collector.collect()
        finally:
            server.LLAMA_URL = orig_url
        llm = state.data["llamacpp"]
        self.assertFalse(llm["connected"])
        self.assertIn("error", llm)
        self.assertIsNone(collector.prev_totals)
        notes = state.data["notifications"]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["text"], "llama.cpp disconnected")


class TestOpenCodeCollector(ServiceTestCase):
    handler_cls = FakeOpenCodeHandler

    @classmethod
    def setUpClass(cls):
        cls.start_service()
        cls._orig_url = server.OPENCODE_URL
        cls._orig_pw = server.OPENCODE_PASSWORD
        server.OPENCODE_URL = cls.base_url
        server.OPENCODE_PASSWORD = FakeOpenCodeHandler.password

    @classmethod
    def tearDownClass(cls):
        server.OPENCODE_URL = cls._orig_url
        server.OPENCODE_PASSWORD = cls._orig_pw
        cls.stop_service()

    def test_collect(self):
        state = server.State()
        collector = server.OpenCodeCollector(state)
        collector.collect()

        oc = state.data["opencode"]
        self.assertTrue(oc["connected"])
        self.assertEqual(oc["version"], "2.4.5")
        self.assertEqual(oc["pending_permissions"], 1)
        by_id = {row["id"]: row for row in oc["sessions"]}
        self.assertEqual(by_id["ses_work"]["status"], "working")
        self.assertEqual(by_id["ses_fail"]["status"], "failed")
        self.assertEqual(by_id["ses_done"]["status"], "completed")
        self.assertNotIn("ses_child", by_id)
        self.assertEqual(oc["agents"]["build"], "Build")
        self.assertEqual(
            by_id["ses_work"]["open_url"],
            f"{self.base_url}/server/"
            f"{base64.b64encode(self.base_url.encode()).decode().rstrip('=')}"
            "/session/ses_work",
        )

    def test_collect_service_gone(self):
        state = server.State()
        collector = server.OpenCodeCollector(state)
        collector.was_connected = True
        orig_url = server.OPENCODE_URL
        try:
            server.OPENCODE_URL = "http://127.0.0.1:1"
            collector.collect()
        finally:
            server.OPENCODE_URL = orig_url
        oc = state.data["opencode"]
        self.assertFalse(oc["connected"])
        self.assertIn("error", oc)
        self.assertEqual(oc["sessions"], [])
        self.assertEqual(oc["pending_permissions"], 0)

    def test_collect_persists_sessions_including_children(self):
        dashboard_store = temp_store(self)
        state = server.State(dashboard_store)
        collector = server.OpenCodeCollector(state)
        collector.collect()

        items, total = dashboard_store.query_sessions()
        self.assertEqual(total, 3)  # the merged panel hides children, like the live view
        by_id = {row["id"]: row for row in items}
        self.assertNotIn("ses_child", by_id)
        # the store still keeps children for cost aggregation
        items, total = dashboard_store.query_sessions(include_children=True)
        self.assertEqual(total, 4)
        by_id = {row["id"]: row for row in items}
        self.assertIn("ses_child", by_id)
        self.assertEqual(by_id["ses_child"]["agent"], "Explore")  # agent names joined in
        self.assertEqual(by_id["ses_work"]["status"], "working")
        self.assertEqual(by_id["ses_work"]["cost"], 0.5)
        self.assertEqual(by_id["ses_fail"]["status"], "failed")

    def test_reconnect_triggers_on_reconnect_callback(self):
        calls = []
        collector = server.OpenCodeCollector(server.State(), on_reconnect=lambda: calls.append(1))
        collector.was_connected = False
        collector._maybe_notify(True)
        collector._maybe_notify(True)
        collector._maybe_notify(False)
        self.assertEqual(len(calls), 1)

    def test_collect_refreshes_usage_for_advanced_sessions(self):
        dashboard_store = temp_store(self)
        state = server.State(dashboard_store)
        collector = server.OpenCodeCollector(state)
        gets_before_first = FakeOpenCodeHandler.message_gets
        collector.collect()  # first sighting: baselines only, no message fetch
        self.assertEqual(FakeOpenCodeHandler.message_gets, gets_before_first)

        now = store.now_ms()
        listing = copy.deepcopy(FakeOpenCodeHandler.all_sessions)
        listing[0]["time"]["updated"] = 5000  # ses_work advanced since last poll
        original_listing = FakeOpenCodeHandler.all_sessions
        original_messages = FakeOpenCodeHandler.session_messages
        FakeOpenCodeHandler.all_sessions = listing
        FakeOpenCodeHandler.session_messages = {
            "ses_work": [oc_message("m_new", now, cost=0.2, input_tokens=50, output_tokens=10)],
        }
        try:
            collector.collect()
        finally:
            FakeOpenCodeHandler.all_sessions = original_listing
            FakeOpenCodeHandler.session_messages = original_messages

        # exactly one session advanced, so exactly one message-list request
        self.assertEqual(FakeOpenCodeHandler.message_gets, gets_before_first + 1)
        with dashboard_store.lock:
            rows = dashboard_store._conn.execute(
                "SELECT cost, tokens_in, tokens_out FROM usage_messages WHERE id = 'm_new'"
            ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["cost"], 0.2)
        self.assertEqual(rows[0]["tokens_in"], 50)
        self.assertEqual(rows[0]["tokens_out"], 10)


class TestSessionDeletedEvent(unittest.TestCase):
    def test_deleted_event_marks_store_row(self):
        dashboard_store = temp_store(self)
        state = server.State(dashboard_store)
        dashboard_store.upsert_sessions([server.session_record({"id": "ses_x"}, {})])
        server.handle_event(state, {"type": "session.deleted", "data": {"sessionID": "ses_x"}})
        items, _ = dashboard_store.query_sessions()
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]["deleted"])

    def test_deleted_event_without_store_is_ignored(self):
        state = server.State()
        server.handle_event(state, {"type": "session.deleted", "data": {"sessionID": "ses_x"}})
        self.assertEqual(state.data["notifications"], [])


class TestFullSync(ServiceTestCase):
    handler_cls = FakeOpenCodeHandler

    @classmethod
    def setUpClass(cls):
        cls.start_service()
        cls._orig_url = server.OPENCODE_URL
        cls._orig_pw = server.OPENCODE_PASSWORD
        server.OPENCODE_URL = cls.base_url
        server.OPENCODE_PASSWORD = FakeOpenCodeHandler.password
        cls._orig_listing = FakeOpenCodeHandler.all_sessions
        # 120 sessions force two pages at the default sync page limit (100)
        FakeOpenCodeHandler.all_sessions = [
            {
                "id": f"ses_{i:03d}",
                "agent": "build",
                "model": {"id": "prov/glm-5-3"},
                "outcome": "succeeded",
                "time": {"created": i, "updated": i},
                "title": f"Session {i}",
                "location": {"directory": f"/home/x/proj{i % 3}"},
                "tokens": {"input": i, "output": 2 * i},
                "cost": i / 10.0,
            }
            for i in range(120)
        ]

    @classmethod
    def tearDownClass(cls):
        FakeOpenCodeHandler.all_sessions = cls._orig_listing
        server.OPENCODE_URL = cls._orig_url
        server.OPENCODE_PASSWORD = cls._orig_pw
        cls.stop_service()

    def test_full_sync_backfills_all_pages_and_flags_missing(self):
        dashboard_store = temp_store(self)
        state = server.State(dashboard_store)
        # a session recorded earlier that no longer exists upstream
        dashboard_store.upsert_sessions(
            [server.session_record({"id": "ses_ghost", "time": {"updated": 1}}, {})]
        )

        server.full_sync(state, server.OPENCODE_URL, server.OPENCODE_PASSWORD)

        _, total = dashboard_store.query_sessions()
        self.assertEqual(total, 121)  # 120 synced + 1 retained ghost
        by_id = {row["id"]: row for row in dashboard_store.query_sessions(limit=200)[0]}
        self.assertTrue(by_id["ses_ghost"]["deleted"])
        self.assertFalse(by_id["ses_119"]["deleted"])
        self.assertAlmostEqual(by_id["ses_119"]["cost"], 11.9)
        # Month totals come from per-message usage history; this fake serves
        # no messages, so the Costs & Usage month is empty even though the
        # session rows carry costs.
        month = dashboard_store.month_summary(store.local_month(store.now_ms()))
        self.assertEqual(month["month"], store.local_month(store.now_ms()))
        self.assertEqual(month["session_count"], 0)
        self.assertEqual(month["total_cost"], 0.0)
        self.assertIsNone(month["earliest_month"])

    def test_full_sync_reconciles_pending_questions(self):
        dashboard_store = temp_store(self)
        state = server.State(dashboard_store)
        for form_id in ("form_123", "form_settled", "form_missing"):
            state.notify(
                "question",
                "Question needs response",
                event_id=f"ses_form:{form_id}",
                session_id="ses_form",
                form_id=form_id,
            )

        server.full_sync(state, server.OPENCODE_URL, server.OPENCODE_PASSWORD)

        items, _ = dashboard_store.query_notifications(kind="question")
        by_form = {row["form_id"]: row for row in items}
        self.assertEqual(by_form["form_123"]["form_status"], "pending")  # still open upstream
        self.assertEqual(by_form["form_settled"]["form_status"], "answered")
        self.assertEqual(by_form["form_missing"]["form_status"], "closed")

    def test_fetch_all_sessions_reports_incomplete_when_page_capped(self):
        sessions, complete = server.fetch_all_sessions(
            server.OPENCODE_URL, server.OPENCODE_PASSWORD, limit=100, max_pages=1
        )
        self.assertEqual(len(sessions), 100)
        self.assertFalse(complete)
        sessions, complete = server.fetch_all_sessions(
            server.OPENCODE_URL, server.OPENCODE_PASSWORD, limit=100, max_pages=5
        )
        self.assertEqual(len(sessions), 120)
        self.assertTrue(complete)


class TestUsageSync(ServiceTestCase):
    """Per-message usage sync: daily totals from OpenCode message metadata."""

    handler_cls = FakeOpenCodeHandler

    @classmethod
    def setUpClass(cls):
        cls.start_service()
        cls._orig_url = server.OPENCODE_URL
        cls._orig_pw = server.OPENCODE_PASSWORD
        server.OPENCODE_URL = cls.base_url
        server.OPENCODE_PASSWORD = FakeOpenCodeHandler.password

    @classmethod
    def tearDownClass(cls):
        server.OPENCODE_URL = cls._orig_url
        server.OPENCODE_PASSWORD = cls._orig_pw
        cls.stop_service()

    def setUp(self):
        FakeOpenCodeHandler.session_messages = {}
        FakeOpenCodeHandler.message_gets = 0

    def tearDown(self):
        FakeOpenCodeHandler.session_messages = {}

    def test_message_usage_record_is_metadata_only(self):
        msg = {
            "id": "msg_x",
            "time": {"created": 1000},
            "cost": 0.5,
            "tokens": {
                "input": 10,
                "output": 5,
                "reasoning": 2,
                "cache": {"read": 7, "write": 3},
            },
            "content": [{"type": "reasoning", "text": "SECRET"}],
        }
        record = server.message_usage_record("ses_a", msg)
        self.assertEqual(record["day"], store.local_day(1000))
        self.assertEqual(record["session_id"], "ses_a")
        self.assertEqual(record["tokens_in"], 12)
        self.assertEqual(record["tokens_out"], 5)
        self.assertEqual(record["tokens_reasoning"], 2)
        self.assertEqual(record["cache_read"], 7)
        self.assertEqual(record["cache_write"], 3)
        self.assertEqual(record["cost"], 0.5)
        self.assertNotIn("content", record)
        self.assertIsNone(server.message_usage_record("ses_a", {"id": "x"}))
        self.assertIsNone(server.message_usage_record("ses_a", "junk"))

    def test_sync_walks_all_pages_then_costs_one_request(self):
        dashboard_store = temp_store(self)
        FakeOpenCodeHandler.session_messages = {
            "ses_a": [oc_message(f"m{i}", 2000 + i, cost=0.1, input_tokens=i) for i in range(5)],
        }
        written = server.sync_session_usage(
            dashboard_store, self.base_url, FakeOpenCodeHandler.password, "ses_a", page_limit=2
        )
        self.assertEqual(written, 5)
        self.assertEqual(FakeOpenCodeHandler.message_gets, 3)  # pages of 2, 2, 1

        # steady state: the first page is entirely known and unchanged
        again = server.sync_session_usage(
            dashboard_store, self.base_url, FakeOpenCodeHandler.password, "ses_a", page_limit=2
        )
        self.assertEqual(again, 0)
        self.assertEqual(FakeOpenCodeHandler.message_gets, 4)

    def test_sync_refreshes_grown_messages(self):
        dashboard_store = temp_store(self)
        FakeOpenCodeHandler.session_messages = {
            "ses_a": [oc_message("m1", 2000, cost=0.1, output_tokens=5)],
        }
        server.sync_session_usage(
            dashboard_store, self.base_url, FakeOpenCodeHandler.password, "ses_a"
        )
        # the message grew while streaming; the next sync must rewrite it
        FakeOpenCodeHandler.session_messages = {
            "ses_a": [oc_message("m1", 2000, cost=0.2, output_tokens=25)],
        }
        written = server.sync_session_usage(
            dashboard_store, self.base_url, FakeOpenCodeHandler.password, "ses_a"
        )
        self.assertEqual(written, 1)
        with dashboard_store.lock:
            row = dashboard_store._conn.execute(
                "SELECT cost, tokens_out FROM usage_messages WHERE id = 'm1'"
            ).fetchone()
        self.assertAlmostEqual(row["cost"], 0.2)
        self.assertEqual(row["tokens_out"], 25)

    def test_sync_failure_is_contained(self):
        dashboard_store = temp_store(self)
        written = server.sync_session_usage(
            dashboard_store, "http://127.0.0.1:1", FakeOpenCodeHandler.password, "ses_a"
        )
        self.assertEqual(written, 0)

    def test_full_sync_backfills_usage_and_marks_sync(self):
        dashboard_store = temp_store(self)
        state = server.State(dashboard_store)
        now = store.now_ms()
        original_listing = FakeOpenCodeHandler.all_sessions
        FakeOpenCodeHandler.all_sessions = [
            {
                "id": "ses_1",
                "agent": "build",
                "outcome": "succeeded",
                "time": {"created": now, "updated": now},
                "title": "Usage session",
                "location": {},
                "tokens": {},
                "cost": 0.0,
            }
        ]
        FakeOpenCodeHandler.session_messages = {
            "ses_1": [
                oc_message("m1", now, cost=0.2, input_tokens=80, output_tokens=30),
                oc_message(
                    "m2",
                    now,
                    cost=0.1,
                    input_tokens=20,
                    output_tokens=10,
                    reasoning=5,
                    cache_read=500,
                    cache_write=50,
                ),
            ],
        }
        try:
            server.full_sync(state, server.OPENCODE_URL, server.OPENCODE_PASSWORD)
        finally:
            FakeOpenCodeHandler.all_sessions = original_listing
            FakeOpenCodeHandler.session_messages = {}

        today = dashboard_store.today_usage(now, since_ms=now - 1000)
        self.assertTrue(today["complete"])  # this run finished its backfill
        self.assertAlmostEqual(today["cost"], 0.3)
        self.assertEqual(today["tokens_in"], 105)  # 80 + 20 input + 5 reasoning
        self.assertEqual(today["tokens_out"], 40)
        self.assertEqual(today["cache_read"], 500)
        self.assertEqual(today["cache_write"], 50)
        self.assertEqual(today["messages"], 2)
        self.assertEqual(today["sessions"], 1)
        self.assertEqual(len(today["recent_days"]), 7)
        month = today["month"]
        self.assertAlmostEqual(month["cost"], 0.3)  # both messages share today's month
        self.assertEqual(month["sessions"], 1)
        self.assertEqual(month["tokens_in"], 105)


class TestHistoryEndpoints(ServiceTestCase):
    handler_cls = FakeOpenCodeHandler

    @classmethod
    def setUpClass(cls):
        cls.start_service()
        cls._orig_url = server.OPENCODE_URL
        cls._orig_pw = server.OPENCODE_PASSWORD
        server.OPENCODE_URL = cls.base_url
        server.OPENCODE_PASSWORD = FakeOpenCodeHandler.password
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.store = store.DashboardStore(Path(directory.name) / "dashboard.db")
        cls.addClassCleanup(cls.store.close)
        cls.state = server.State(cls.store)
        active = {"ses_work": {"type": "running"}}
        cls.store.upsert_agents(OC_AGENTS_SAMPLE)
        cls.store.upsert_sessions(
            [server.session_record(sess, active) for sess in OC_SESSIONS_SAMPLE]
        )
        cls.state.notify("ok", "Session completed", "Build · Done session", event_id="evt_done")
        cls.state.notify(
            "question",
            "Question needs response",
            event_id="ses_form:form_123",
            session_id="ses_form",
            form_id="form_123",
        )
        cls.state.notify("warn", "Permission needed", "Build · Working session")
        # one usage message from ses_work (still alive upstream) for the
        # daily totals section served alongside the month cost summary
        cls.usage_inserted_at = store.now_ms()
        cls.store.sync_usage_messages(
            [
                {
                    "id": "msg_today",
                    "session_id": "ses_work",
                    "day": store.local_day(cls.usage_inserted_at),
                    "tokens_in": 100,
                    "tokens_out": 40,
                    "tokens_reasoning": 10,
                    "cache_read": 25,
                    "cache_write": 5,
                    "cost": 0.45,
                    "created_ms": cls.usage_inserted_at,
                }
            ]
        )
        # one usage message from two months back, for the month pager
        old_ms = store.now_ms() - 60 * 24 * 3600 * 1000
        cls.old_month = store.local_day(old_ms)[:7]
        cls.store.sync_usage_messages(
            [
                {
                    "id": "msg_old",
                    "session_id": "ses_done",
                    "day": store.local_day(old_ms),
                    "tokens_in": 10,
                    "tokens_out": 5,
                    "tokens_reasoning": 0,
                    "cache_read": 0,
                    "cache_write": 0,
                    "cost": 0.3,
                    "created_ms": old_ms,
                }
            ]
        )
        cls.auth = make_auth(cls.store)
        cls.auth.set_password(DASH_PASSWORD)
        cls.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), server.make_handler(cls.state, cls.store, cls.auth)
        )
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.cookie = http_sign_in(cls.base)

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        server.OPENCODE_URL = cls._orig_url
        server.OPENCODE_PASSWORD = cls._orig_pw
        cls.stop_service()

    def get_json(self, path):
        request = urllib.request.Request(self.base + path, headers={"Cookie": self.cookie})
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())

    def post_json(self, path):
        request = urllib.request.Request(
            self.base + path, method="POST", data=b"", headers={"Cookie": self.cookie}
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())

    def test_sessions_history(self):
        status, payload = self.get_json("/api/history/sessions")
        self.assertEqual(status, 200)
        self.assertEqual(payload["total"], 3)  # sub-agent children stay out of the panel
        self.assertEqual(payload["limit"], 50)
        self.assertEqual(payload["offset"], 0)
        self.assertNotIn("ses_child", {row["id"] for row in payload["items"]})
        by_id = {row["id"]: row for row in payload["items"]}
        self.assertEqual(by_id["ses_work"]["cost"], 0.5)
        self.assertEqual(by_id["ses_work"]["agent"], "Build-GLM")
        self.assertFalse(by_id["ses_work"]["deleted"])
        # history rows carry the same direct OpenCode link as the live panel
        self.assertTrue(by_id["ses_work"]["open_url"].startswith(self.base_url + "/server/"))

    def test_sessions_history_filters_and_pagination(self):
        _, payload = self.get_json("/api/history/sessions?status=failed")
        self.assertEqual([row["id"] for row in payload["items"]], ["ses_fail"])
        _, payload = self.get_json("/api/history/sessions?q=working")
        self.assertEqual([row["id"] for row in payload["items"]], ["ses_work"])
        _, payload = self.get_json("/api/history/sessions?limit=2&offset=1")
        self.assertEqual(payload["total"], 3)
        self.assertEqual([row["id"] for row in payload["items"]], ["ses_done", "ses_fail"])

    def test_notification_history(self):
        _, payload = self.get_json("/api/history/notifications?kind=question")
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["items"][0]["form_id"], "form_123")
        self.assertEqual(payload["items"][0]["form_status"], "pending")

    def test_notification_history_pagination(self):
        """The shared pager's backend pages stored notifications newest
        first and echoes the requested window."""
        # seed an isolated kind so nothing else in this shared-state class
        # can shift the window under this test
        for i in range(3):
            self.state.notify("gpu", f"pager note {i}", "pagination probe")
        _, payload = self.get_json("/api/history/notifications?kind=gpu&limit=2&offset=0")
        self.assertEqual(payload["total"], 3)
        self.assertEqual(payload["limit"], 2)
        self.assertEqual(payload["offset"], 0)
        self.assertEqual(len(payload["items"]), 2)
        self.assertEqual(payload["items"][0]["text"], "pager note 2")  # newest first
        self.assertEqual(payload["items"][1]["text"], "pager note 1")
        _, payload = self.get_json("/api/history/notifications?kind=gpu&limit=2&offset=2")
        self.assertEqual(payload["offset"], 2)
        self.assertEqual(len(payload["items"]), 1)
        self.assertEqual(payload["items"][0]["text"], "pager note 0")  # oldest last

    def test_summary_rebuilds_completion_links(self):
        # a note restored from the store keeps its session id but no URL;
        # /api/summary must rebuild the OpenCode web UI link before serving it
        self.state.notify(
            "ok",
            "Session completed",
            "Build · Done session",
            event_id="evt_link",
            session_id="ses_work",
        )
        _, payload = self.get_json("/api/summary")
        note = next(item for item in payload["notifications"] if item.get("event_id") == "evt_link")
        self.assertEqual(note["open_url"], server.opencode_session_url(self.base_url, "ses_work"))

    def test_mark_session_viewed_endpoint(self):
        # the live panel's rows are rebuilt by the collector every poll, so
        # /api/summary must merge the viewed state back into them
        self.state.update(
            "opencode",
            {
                "connected": True,
                "sessions": [{"id": "ses_done", "title": "Done session", "status": "completed"}],
            },
        )
        self.state.notify(
            "ok",
            "Session completed",
            "Build · Done session",
            event_id="evt_view_me",
            session_id="ses_done",
        )

        status, payload = self.post_json("/api/opencode/session/ses_done/viewed")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["session_id"], "ses_done")

        _, summary = self.get_json("/api/summary")
        row = next(r for r in summary["opencode"]["sessions"] if r["id"] == "ses_done")
        self.assertIn("viewed_ms", row)
        note = next(n for n in summary["notifications"] if n.get("event_id") == "evt_view_me")
        self.assertIn("viewed_ms", note)
        # a pending question keeps its attention color
        pending = next(n for n in summary["notifications"] if n.get("form_id") == "form_123")
        self.assertNotIn("viewed_ms", pending)

        # the persisted history carries the viewed state too
        _, history = self.get_json("/api/history/sessions")
        hist_row = next(r for r in history["items"] if r["id"] == "ses_done")
        self.assertIn("viewed_ms", hist_row)

    def test_session_done_endpoint_persists_override_and_reopen(self):
        self.state.update(
            "opencode",
            {
                "connected": True,
                "sessions": [
                    {
                        "id": "ses_done",
                        "title": "Done session",
                        "status": "completed",
                        "updated": 4000,
                    }
                ],
            },
        )
        request = urllib.request.Request(
            self.base + "/api/opencode/session/ses_done/done",
            method="POST",
            data=json.dumps({"done": True}).encode(),
            headers={"Cookie": self.cookie, "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertTrue(json.loads(response.read())["done"])

        _, summary = self.get_json("/api/summary")
        row = next(item for item in summary["opencode"]["sessions"] if item["id"] == "ses_done")
        self.assertEqual(row["done_state"], 1)
        _, history = self.get_json("/api/history/sessions")
        hist_row = next(item for item in history["items"] if item["id"] == "ses_done")
        self.assertEqual(hist_row["done_state"], 1)
        self.assertTrue(hist_row["is_done"])

        request = urllib.request.Request(
            self.base + "/api/opencode/session/ses_done/done",
            method="POST",
            data=json.dumps({"done": False}).encode(),
            headers={"Cookie": self.cookie, "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertFalse(json.loads(response.read())["done"])
        _, summary = self.get_json("/api/summary")
        row = next(item for item in summary["opencode"]["sessions"] if item["id"] == "ses_done")
        self.assertEqual(row["done_state"], 0)
        _, history = self.get_json("/api/history/sessions")
        hist_row = next(item for item in history["items"] if item["id"] == "ses_done")
        self.assertFalse(hist_row["is_done"])

    def test_session_done_endpoint_validates_payload_and_session(self):
        for path, payload in (
            ("/api/opencode/session/ses_done/done", {"done": "yes"}),
            ("/api/opencode/session/not%20valid/done", {"done": True}),
        ):
            request = urllib.request.Request(
                self.base + path,
                method="POST",
                data=json.dumps(payload).encode(),
                headers={"Cookie": self.cookie, "Content-Type": "application/json"},
            )
            with self.assertRaises(urllib.error.HTTPError) as raised:
                urllib.request.urlopen(request, timeout=5)
            self.assertIn(raised.exception.code, {400, 404})
            raised.exception.close()

    def test_mark_session_viewed_rejects_unknown_ids(self):
        request = urllib.request.Request(
            self.base + "/api/opencode/session/not%20a%20valid%20id/viewed",
            method="POST",
            data=b"",
            headers={"Cookie": self.cookie},
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(ctx.exception.code, 404)
        ctx.exception.close()

    def test_costs_default_to_the_current_month(self):
        _, payload = self.get_json("/api/costs")
        current = store.local_month(store.now_ms())
        self.assertEqual(payload["month"], current)
        self.assertEqual(payload["current_month"], current)
        self.assertEqual(payload["earliest_month"], self.old_month)
        # totals come from per-message usage: only msg_today is this month
        self.assertAlmostEqual(payload["total_cost"], 0.45)
        self.assertEqual(payload["session_count"], 1)
        agents = {row["key"]: row for row in payload["by_agent"]}
        self.assertEqual(agents["Build-GLM"]["cost"], 0.45)
        models = {row["key"]: row for row in payload["by_model"]}
        self.assertEqual(models["rits/zai-org/glm-5-3"]["cost"], 0.45)

    def test_costs_month_parameter_scopes_totals(self):
        _, payload = self.get_json(f"/api/costs?month={self.old_month}")
        self.assertEqual(payload["month"], self.old_month)
        self.assertAlmostEqual(payload["total_cost"], 0.3)
        self.assertEqual(payload["session_count"], 1)
        self.assertEqual(payload["earliest_month"], self.old_month)
        # the daily totals card still rides along regardless of the month
        self.assertIn("today", payload)

    def test_costs_rejects_bad_months(self):
        for month in ("2026-13", "26-1", "December", "2026-1", "2026-00"):
            request = urllib.request.Request(
                self.base + f"/api/costs?month={urllib.parse.quote(month)}",
                method="GET",
                headers={"Cookie": self.cookie},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(request, timeout=5)
            self.assertEqual(ctx.exception.code, 400)
            ctx.exception.close()

    def test_costs_include_today_usage(self):
        _, payload = self.get_json("/api/costs")
        today = payload["today"]
        inserted_day = store.local_day(self.usage_inserted_at)
        # if the request crossed local midnight after the insert, the bucket
        # moved to the new (empty) day; either way the payload stays honest
        possible_days = {inserted_day, store.local_day(store.now_ms())}
        self.assertIn(today["day"], possible_days)
        same_day = today["day"] == inserted_day
        self.assertAlmostEqual(today["cost"], 0.45 if same_day else 0.0, places=6)
        self.assertEqual(today["tokens_in"], 100 if same_day else 0)
        self.assertEqual(today["tokens_out"], 40 if same_day else 0)
        self.assertEqual(today["messages"], 1 if same_day else 0)
        self.assertFalse(today["complete"])  # no usage backfill ran for this server
        self.assertIsNone(today["synced_ms"])
        self.assertEqual(len(today["recent_days"]), 7)
        self.assertEqual([row["day"] for row in today["recent_days"]][-1], today["day"])
        # the month total spans the local 1st through today; a month flip
        # between insert and request moves the message out of the window
        month = today["month"]
        same_month = today["day"][:7] == inserted_day[:7]
        self.assertAlmostEqual(month["cost"], 0.45 if same_month else 0.0, places=6)
        self.assertEqual(month["sessions"], 1 if same_month else 0)
        self.assertEqual(month["tokens_in"], 100 if same_month else 0)

    def test_bad_params_rejected(self):
        for path in (
            "/api/history/sessions?status=bogus",
            "/api/history/sessions?limit=abc",
            "/api/history/notifications?kind=nope",
        ):
            request = urllib.request.Request(self.base + path, headers={"Cookie": self.cookie})
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(request, timeout=5)
            self.assertEqual(ctx.exception.code, 400)
            ctx.exception.close()

    def test_history_endpoints_require_store(self):
        auth = make_auth()
        auth.set_password(DASH_PASSWORD)
        httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), server.make_handler(server.State(), None, auth)
        )
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        cookie = http_sign_in(base)
        try:
            request = urllib.request.Request(base + "/api/costs", headers={"Cookie": cookie})
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(request, timeout=5)
            self.assertEqual(ctx.exception.code, 503)
            ctx.exception.close()
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)


class TestFormProxy(ServiceTestCase):
    handler_cls = FakeOpenCodeHandler

    @classmethod
    def setUpClass(cls):
        cls.start_service()
        cls._orig_url = server.OPENCODE_URL
        cls._orig_pw = server.OPENCODE_PASSWORD
        server.OPENCODE_URL = cls.base_url
        server.OPENCODE_PASSWORD = FakeOpenCodeHandler.password
        cls.state = server.State()
        cls.auth = make_auth()  # memory-only credential: no store in this test
        cls.auth.set_password(DASH_PASSWORD)
        cls.httpd_dashboard = ThreadingHTTPServer(
            ("127.0.0.1", 0), server.make_handler(cls.state, None, cls.auth)
        )
        cls.dashboard_base = f"http://127.0.0.1:{cls.httpd_dashboard.server_address[1]}"
        cls.dashboard_thread = threading.Thread(
            target=cls.httpd_dashboard.serve_forever, daemon=True
        )
        cls.dashboard_thread.start()
        cls.cookie = http_sign_in(cls.dashboard_base)

    @classmethod
    def tearDownClass(cls):
        cls.httpd_dashboard.shutdown()
        cls.httpd_dashboard.server_close()
        cls.dashboard_thread.join(timeout=5)
        server.OPENCODE_URL = cls._orig_url
        server.OPENCODE_PASSWORD = cls._orig_pw
        cls.stop_service()

    def test_get_form_is_proxied_and_unwrapped(self):
        request = urllib.request.Request(
            self.dashboard_base + "/api/opencode/session/ses_form/form/form_123",
            headers={"Cookie": self.cookie},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 200)
            form = json.loads(response.read())
        self.assertEqual(form["id"], "form_123")
        self.assertEqual(form["fields"][0]["key"], "choice")

    def test_reply_is_proxied_and_marks_answer_only_after_success(self):
        self.state.notify(
            "question",
            "Question needs response",
            event_id="ses_form:form_123",
            session_id="ses_form",
            form_id="form_123",
        )
        payload = json.dumps({"answer": {"choice": "yes"}}).encode()
        request = urllib.request.Request(
            self.dashboard_base + "/api/opencode/session/ses_form/form/form_123/reply",
            data=payload,
            headers={"Content-Type": "application/json", "Cookie": self.cookie},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.read()), {"ok": True})
        self.assertEqual(FakeOpenCodeHandler.posted_answer, {"answer": {"choice": "yes"}})
        self.assertEqual(self.state.snapshot()["notifications"][0]["form_status"], "answered")

    def test_stale_reply_does_not_mark_question_answered(self):
        self.state.notify(
            "question",
            "Question needs response",
            event_id="ses_gone:frm_gone",
            session_id="ses_gone",
            form_id="frm_gone",
        )
        payload = json.dumps({"answer": {"choice": "yes"}}).encode()
        request = urllib.request.Request(
            self.dashboard_base + "/api/opencode/session/ses_gone/form/frm_gone/reply",
            data=payload,
            headers={"Content-Type": "application/json", "Cookie": self.cookie},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(ctx.exception.code, 410)
        self.assertEqual(
            json.loads(ctx.exception.read()),
            {"error": "This question is no longer pending."},
        )
        ctx.exception.close()
        note = next(
            item
            for item in self.state.snapshot()["notifications"]
            if item.get("form_id") == "frm_gone"
        )
        self.assertEqual(note["form_status"], "pending")

    def test_invalid_answer_is_rejected_without_proxying(self):
        FakeOpenCodeHandler.posted_answer = None
        payload = json.dumps({"answer": ["not", "field-keyed"]}).encode()
        request = urllib.request.Request(
            self.dashboard_base + "/api/opencode/session/ses_form/form/form_123/reply",
            data=payload,
            headers={"Content-Type": "application/json", "Cookie": self.cookie},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(ctx.exception.code, 400)
        ctx.exception.close()
        self.assertIsNone(FakeOpenCodeHandler.posted_answer)

    def test_form_ids_are_restricted_to_single_path_segments(self):
        request = urllib.request.Request(
            self.dashboard_base + "/api/opencode/session/../form/form_123",
            headers={"Cookie": self.cookie},
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)
        self.assertIn(ctx.exception.code, (400, 404))
        ctx.exception.close()


# --------------------------------------------------------------------------
# Read-only session transcript proxy
# --------------------------------------------------------------------------


class TestTranscriptProxy(ServiceTestCase):
    """GET /api/opencode/session/{id}/messages proxies OpenCode message
    pages (cursor-paginated, newest first) behind the sign-in gate."""

    handler_cls = FakeOpenCodeHandler

    @classmethod
    def setUpClass(cls):
        cls.start_service()
        cls._orig_url = server.OPENCODE_URL
        cls._orig_pw = server.OPENCODE_PASSWORD
        server.OPENCODE_URL = cls.base_url
        server.OPENCODE_PASSWORD = FakeOpenCodeHandler.password
        cls._orig_messages = FakeOpenCodeHandler.session_messages
        cls._orig_missing = set(FakeOpenCodeHandler.missing_message_sessions)
        cls._orig_session_details = FakeOpenCodeHandler.session_details
        cls._orig_agents = FakeOpenCodeHandler.transcript_agents
        cls._orig_models = FakeOpenCodeHandler.transcript_models
        cls._orig_agent_queries = FakeOpenCodeHandler.agent_queries
        cls._orig_model_queries = FakeOpenCodeHandler.model_queries
        cls._orig_posted_prompt = FakeOpenCodeHandler.posted_prompt
        cls._orig_switched_agent = FakeOpenCodeHandler.switched_agent
        cls._orig_switched_model = FakeOpenCodeHandler.switched_model
        cls._orig_compact_request = FakeOpenCodeHandler.compact_request
        cls._orig_action_status = FakeOpenCodeHandler.transcript_action_status
        FakeOpenCodeHandler.session_messages = {
            "ses_transcript": copy.deepcopy(TRANSCRIPT_MESSAGES_SAMPLE),
        }
        FakeOpenCodeHandler.missing_message_sessions = {"ses_missing"}
        FakeOpenCodeHandler.session_details = {
            "ses_transcript": {
                "id": "ses_transcript",
                "agent": "Build-GLM",
                "model": {"id": "glm-5", "providerID": "zai"},
                "location": {"directory": "/workspace/with spaces/project"},
            }
        }
        FakeOpenCodeHandler.transcript_agents = [
            {
                "id": "plan",
                "name": "Plan",
                "mode": "primary",
                "hidden": False,
                "model": {
                    "providerID": "openai",
                    "modelID": "gpt-5",
                    "variant": "high",
                },
            },
            {
                "id": "build",
                "name": "Build",
                "mode": "primary",
                "hidden": False,
                "model": {"providerID": "zai", "modelID": "glm-5"},
            },
            {"id": "Build-GLM", "name": "Build-GLM", "mode": "all", "hidden": False},
            {"id": "explore", "name": "Explore", "mode": "subagent", "hidden": False},
            {"id": "hidden", "name": "Hidden", "mode": "primary", "hidden": True},
        ]
        FakeOpenCodeHandler.transcript_models = [
            {
                "id": "glm-5",
                "modelID": "glm-5",
                "providerID": "zai",
                "name": "GLM 5",
                "enabled": True,
                "status": "active",
            },
            {
                "id": "gpt-5",
                "modelID": "gpt-5",
                "providerID": "openai",
                "name": "GPT 5",
                "enabled": True,
                "status": "active",
            },
            {
                "id": "disabled-model",
                "modelID": "disabled-model",
                "providerID": "local",
                "name": "Disabled",
                "enabled": False,
                "status": "active",
            },
            {
                "id": "old-model",
                "modelID": "old-model",
                "providerID": "local",
                "name": "Deprecated",
                "enabled": True,
                "status": "deprecated",
            },
        ]
        FakeOpenCodeHandler.agent_queries = []
        FakeOpenCodeHandler.model_queries = []
        FakeOpenCodeHandler.posted_prompt = None
        FakeOpenCodeHandler.switched_agent = None
        FakeOpenCodeHandler.switched_model = None
        FakeOpenCodeHandler.compact_request = None
        FakeOpenCodeHandler.transcript_action_status = 200
        cls.state = server.State()
        cls.auth = make_auth()  # memory-only credential: no store in this test
        cls.auth.set_password(DASH_PASSWORD)
        cls.httpd_dashboard = ThreadingHTTPServer(
            ("127.0.0.1", 0), server.make_handler(cls.state, None, cls.auth)
        )
        cls.dashboard_base = f"http://127.0.0.1:{cls.httpd_dashboard.server_address[1]}"
        cls.dashboard_thread = threading.Thread(
            target=cls.httpd_dashboard.serve_forever, daemon=True
        )
        cls.dashboard_thread.start()
        cls.cookie = http_sign_in(cls.dashboard_base)

    def setUp(self):
        FakeOpenCodeHandler.posted_prompt = None
        FakeOpenCodeHandler.switched_agent = None
        FakeOpenCodeHandler.switched_model = None
        FakeOpenCodeHandler.compact_request = None
        FakeOpenCodeHandler.transcript_action_status = 200
        FakeOpenCodeHandler.agent_queries = []
        FakeOpenCodeHandler.model_queries = []

    @classmethod
    def tearDownClass(cls):
        cls.httpd_dashboard.shutdown()
        cls.httpd_dashboard.server_close()
        cls.dashboard_thread.join(timeout=5)
        FakeOpenCodeHandler.session_messages = cls._orig_messages
        FakeOpenCodeHandler.missing_message_sessions = cls._orig_missing
        FakeOpenCodeHandler.session_details = cls._orig_session_details
        FakeOpenCodeHandler.transcript_agents = cls._orig_agents
        FakeOpenCodeHandler.transcript_models = cls._orig_models
        FakeOpenCodeHandler.agent_queries = cls._orig_agent_queries
        FakeOpenCodeHandler.model_queries = cls._orig_model_queries
        FakeOpenCodeHandler.posted_prompt = cls._orig_posted_prompt
        FakeOpenCodeHandler.switched_agent = cls._orig_switched_agent
        FakeOpenCodeHandler.switched_model = cls._orig_switched_model
        FakeOpenCodeHandler.compact_request = cls._orig_compact_request
        FakeOpenCodeHandler.transcript_action_status = cls._orig_action_status
        server.OPENCODE_URL = cls._orig_url
        server.OPENCODE_PASSWORD = cls._orig_pw
        cls.stop_service()

    def fetch_json(self, path):
        request = urllib.request.Request(
            self.dashboard_base + path, headers={"Cookie": self.cookie}
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())

    def post_json(self, path, payload, authenticated=True, origin=None):
        headers = {"Content-Type": "application/json"}
        if authenticated:
            headers["Cookie"] = self.cookie
        if origin is not None:
            headers["Origin"] = origin
        request = urllib.request.Request(
            self.dashboard_base + path,
            data=json.dumps(payload).encode(),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())

    def assert_http_error(self, path, code, body=None):
        request = urllib.request.Request(
            self.dashboard_base + path, headers={"Cookie": self.cookie}
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(ctx.exception.code, code)
        payload = json.loads(ctx.exception.read())
        if body is not None:
            self.assertEqual(payload, body)
        ctx.exception.close()
        return payload

    def test_first_page_is_newest_first_with_older_cursor(self):
        status, payload = self.fetch_json("/api/opencode/session/ses_transcript/messages?limit=2")
        self.assertEqual(status, 200)
        self.assertEqual([item["id"] for item in payload["items"]], ["msg_3", "msg_2"])
        self.assertEqual(payload["cursor"], "2")

    def test_cursor_page_walks_older_messages_until_exhausted(self):
        status, payload = self.fetch_json(
            "/api/opencode/session/ses_transcript/messages?limit=2&cursor=2"
        )
        self.assertEqual(status, 200)
        self.assertEqual([item["id"] for item in payload["items"]], ["msg_1"])
        self.assertIsNone(payload["cursor"])

    def test_limit_is_clamped_not_rejected(self):
        status, payload = self.fetch_json("/api/opencode/session/ses_transcript/messages?limit=0")
        self.assertEqual(status, 200)
        self.assertEqual(len(payload["items"]), 1)

    def test_non_integer_limit_is_rejected(self):
        self.assert_http_error(
            "/api/opencode/session/ses_transcript/messages?limit=abc",
            400,
            {"error": "limit must be an integer."},
        )

    def test_malformed_cursor_is_rejected(self):
        self.assert_http_error(
            "/api/opencode/session/ses_transcript/messages?cursor=bad%20cursor%21",
            400,
            {"error": "Invalid cursor."},
        )

    def test_unknown_session_maps_to_404(self):
        self.assert_http_error(
            "/api/opencode/session/ses_missing/messages",
            404,
            {"error": "Session not found."},
        )

    def test_session_id_cannot_escape_the_route(self):
        self.assert_http_error(
            "/api/opencode/session/..%2F..%2Fetc/messages",
            404,
            {"error": "Session not found."},
        )

    def test_requires_sign_in(self):
        request = urllib.request.Request(
            self.dashboard_base + "/api/opencode/session/ses_transcript/messages"
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(ctx.exception.code, 401)
        ctx.exception.close()

    def test_opencode_unavailable_reports_503(self):
        with patch("server.opencode_auth", return_value=("", "")):
            self.assert_http_error(
                "/api/opencode/session/ses_transcript/messages",
                503,
                {"error": "OpenCode is not available."},
            )

    def test_choices_are_scoped_and_filter_agents_and_models(self):
        status, payload = self.fetch_json("/api/opencode/session/ses_transcript/choices")
        self.assertEqual(status, 200)
        self.assertEqual(payload["agent"], "Build-GLM")
        self.assertEqual(payload["model"], {"id": "glm-5", "providerID": "zai"})
        self.assertEqual(
            [(agent["id"], agent["name"]) for agent in payload["agents"]],
            [("plan", "Plan"), ("build", "Build"), ("Build-GLM", "Build-GLM")],
        )
        self.assertEqual(
            payload["agents"][0]["model"],
            {"id": "gpt-5", "providerID": "openai", "variant": "high"},
        )
        self.assertEqual(
            payload["agents"][1]["model"],
            {"id": "glm-5", "providerID": "zai"},
        )
        self.assertEqual(
            [(model["id"], model["name"]) for model in payload["models"]],
            [("glm-5", "GLM 5"), ("gpt-5", "GPT 5")],
        )
        expected_query = {"location[directory]": ["/workspace/with spaces/project"]}
        self.assertEqual(FakeOpenCodeHandler.agent_queries[-1], expected_query)
        self.assertEqual(FakeOpenCodeHandler.model_queries[-1], expected_query)

    def test_choices_require_sign_in_and_unknown_session_is_not_proxied(self):
        request = urllib.request.Request(
            self.dashboard_base + "/api/opencode/session/ses_transcript/choices"
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(ctx.exception.code, 401)
        ctx.exception.close()
        self.assert_http_error(
            "/api/opencode/session/ses_missing/choices",
            404,
            {"error": "Session or OpenCode resource not found."},
        )

    def test_prompt_is_validated_and_queued_with_idempotency_id(self):
        status, payload = self.post_json(
            "/api/opencode/session/ses_transcript/prompt",
            {"id": "msg_retry-1", "text": "Please explain\nthis result."},
        )
        self.assertEqual((status, payload), (200, {"ok": True}))
        self.assertEqual(
            FakeOpenCodeHandler.posted_prompt,
            {
                "id": "msg_retry-1",
                "text": "Please explain\nthis result.",
                "delivery": "queue",
            },
        )

    def test_prompt_forwards_valid_inline_image_attachment(self):
        screenshot = base64.b64encode(b"small screenshot").decode("ascii")
        status, payload = self.post_json(
            "/api/opencode/session/ses_transcript/prompt",
            {
                "id": "msg_image-1",
                "text": "",
                "files": [
                    {
                        "uri": f"data:image/png;base64,{screenshot}",
                        "mime": "image/png",
                        "name": "screen.png",
                    }
                ],
            },
        )
        self.assertEqual((status, payload), (200, {"ok": True}))
        self.assertEqual(
            FakeOpenCodeHandler.posted_prompt,
            {
                "id": "msg_image-1",
                "text": "",
                "delivery": "queue",
                "files": [
                    {
                        "uri": f"data:image/png;base64,{screenshot}",
                        "mime": "image/png",
                        "name": "screen.png",
                    }
                ],
            },
        )

    def test_invalid_prompt_is_not_forwarded(self):
        FakeOpenCodeHandler.posted_prompt = None
        for payload in (
            {"id": "bad", "text": "hello"},
            {"id": "msg_valid", "text": "  \n"},
            {"id": "msg_valid", "text": "hello", "resume": False},
            {"id": "msg_valid", "text": "\ud800"},
            {"id": "msg_valid", "text": "x" * 65_100},
        ):
            request = urllib.request.Request(
                self.dashboard_base + "/api/opencode/session/ses_transcript/prompt",
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json", "Cookie": self.cookie},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(request, timeout=5)
            self.assertEqual(ctx.exception.code, 400)
            ctx.exception.close()
        self.assertIsNone(FakeOpenCodeHandler.posted_prompt)

    def test_invalid_prompt_attachments_are_not_forwarded(self):
        png = base64.b64encode(b"image").decode("ascii")
        for files in (
            [{"uri": f"data:image/svg+xml;base64,{png}", "mime": "image/svg+xml"}],
            [{"uri": f"data:image/jpeg;base64,{png}", "mime": "image/png"}],
            [{"uri": "data:image/png;base64,not base64!", "mime": "image/png"}],
            [
                {
                    "uri": f"data:image/png;base64,{png}",
                    "mime": "image/png",
                    "name": "x",
                    "path": "unexpected-path",
                }
            ],
            [
                {"uri": f"data:image/png;base64,{png}", "mime": "image/png"}
                for _ in range(server.MAX_TRANSCRIPT_IMAGES + 1)
            ],
        ):
            request = urllib.request.Request(
                self.dashboard_base + "/api/opencode/session/ses_transcript/prompt",
                data=json.dumps({"id": "msg_valid", "text": "", "files": files}).encode(),
                headers={"Content-Type": "application/json", "Cookie": self.cookie},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(request, timeout=5)
            self.assertEqual(ctx.exception.code, 400)
            ctx.exception.close()
        self.assertIsNone(FakeOpenCodeHandler.posted_prompt)

    def test_prompt_requires_auth_and_rejects_cross_origin(self):
        request = urllib.request.Request(
            self.dashboard_base + "/api/opencode/session/ses_transcript/prompt",
            data=json.dumps({"id": "msg_valid", "text": "hello"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(ctx.exception.code, 401)
        ctx.exception.close()

        request = urllib.request.Request(
            self.dashboard_base + "/api/opencode/session/ses_transcript/prompt",
            data=json.dumps({"id": "msg_valid", "text": "hello"}).encode(),
            headers={
                "Content-Type": "application/json",
                "Cookie": self.cookie,
                "Origin": "https://not-the-dashboard.example",
            },
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(ctx.exception.code, 403)
        self.assertEqual(
            json.loads(ctx.exception.read()),
            {"error": "Cross-site requests are not allowed."},
        )
        ctx.exception.close()
        self.assertIsNone(FakeOpenCodeHandler.posted_prompt)

    def test_agent_model_switch_and_compaction_are_native_session_actions(self):
        self.assertEqual(
            self.post_json(
                "/api/opencode/session/ses_transcript/agent",
                {"agent": "Build-GLM"},
            ),
            (200, {"ok": True}),
        )
        self.assertEqual(FakeOpenCodeHandler.switched_agent, {"agent": "Build-GLM"})
        self.assertEqual(
            self.post_json(
                "/api/opencode/session/ses_transcript/model",
                {"model": {"id": "gpt-5", "providerID": "openai", "variant": "high"}},
            ),
            (200, {"ok": True}),
        )
        self.assertEqual(
            FakeOpenCodeHandler.switched_model,
            {"model": {"id": "gpt-5", "providerID": "openai", "variant": "high"}},
        )
        self.assertEqual(
            self.post_json(
                "/api/opencode/session/ses_transcript/compact",
                {"id": "msg_compact-1"},
            ),
            (200, {"ok": True}),
        )
        self.assertEqual(
            FakeOpenCodeHandler.compact_request,
            {"id": "msg_compact-1", "delivery": "steer"},
        )

    def test_agent_and_compaction_payloads_are_validated(self):
        FakeOpenCodeHandler.switched_agent = None
        FakeOpenCodeHandler.switched_model = None
        FakeOpenCodeHandler.compact_request = None
        for path, payload in (
            ("/agent", {"agent": " invalid"}),
            ("/model", {"model": {"id": "gpt-5"}}),
            ("/model", {"model": {"id": "gpt-5", "providerID": "openai", "extra": True}}),
            ("/model", {"model": {"id": "gpt-5", "providerID": "openai", "variant": 1}}),
            ("/compact", {"id": "wrong"}),
        ):
            request = urllib.request.Request(
                self.dashboard_base + f"/api/opencode/session/ses_transcript{path}",
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json", "Cookie": self.cookie},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(request, timeout=5)
            self.assertEqual(ctx.exception.code, 400)
            ctx.exception.close()
        self.assertIsNone(FakeOpenCodeHandler.switched_agent)
        self.assertIsNone(FakeOpenCodeHandler.switched_model)
        self.assertIsNone(FakeOpenCodeHandler.compact_request)

    def test_conflict_from_opencode_is_reported(self):
        FakeOpenCodeHandler.transcript_action_status = 409
        request = urllib.request.Request(
            self.dashboard_base + "/api/opencode/session/ses_transcript/compact",
            data=json.dumps({"id": "msg_conflict"}).encode(),
            headers={"Content-Type": "application/json", "Cookie": self.cookie},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(ctx.exception.code, 409)
        self.assertEqual(
            json.loads(ctx.exception.read()),
            {"error": "OpenCode could not apply this action in the session's current state."},
        )
        ctx.exception.close()


class TestTranscriptRendering(unittest.TestCase):
    """Model transcript message filtering and tool summaries; app.js is
    syntax-checked separately."""

    SYSTEM_TYPES: ClassVar[set] = {"system", "synthetic", "skill", "compaction"}
    TOOL_INPUT_KEYS: ClassVar[list] = [
        "command",
        "path",
        "file_path",
        "filePath",
        "pattern",
        "query",
        "url",
    ]

    @classmethod
    def renders(cls, msg):
        """Mirror transcriptMessageHtml(): which message types enter the
        reading flow; agent/model bookkeeping stays out."""
        kind = msg.get("type")
        return kind in ("user", "assistant") or kind in cls.SYSTEM_TYPES

    @classmethod
    def tool_text(cls, tool_input):
        """Mirror toolInputText(): preferred key, then any string, then a
        compact one-line JSON dump."""
        if tool_input is None:
            return ""
        if isinstance(tool_input, str):
            return tool_input
        if isinstance(tool_input, list):
            return json.dumps(tool_input, separators=(",", ":")) if tool_input else ""
        if isinstance(tool_input, dict):
            for key in cls.TOOL_INPUT_KEYS:
                value = tool_input.get(key)
                if isinstance(value, str) and value:
                    return value
            for value in tool_input.values():
                if isinstance(value, str) and value:
                    return value
            return json.dumps(tool_input, separators=(",", ":")) if tool_input else ""
        return ""

    @classmethod
    def tool_summary(cls, tool_input):
        """Mirror toolInputSummary(): first line, capped at 120 characters."""
        text = cls.tool_text(tool_input)
        if not text:
            return ""
        first_line = text.split("\n", 1)[0]
        return first_line[:117] + "…" if len(first_line) > 120 else first_line

    def test_reading_flow_types_render_and_bookkeeping_skipped(self):
        self.assertTrue(self.renders({"type": "user"}))
        self.assertTrue(self.renders({"type": "assistant"}))
        self.assertTrue(self.renders({"type": "system"}))
        self.assertTrue(self.renders({"type": "compaction"}))
        self.assertFalse(self.renders({"type": "agent-selected"}))
        self.assertFalse(self.renders({"type": "model-selected"}))
        self.assertFalse(self.renders({"type": "step"}))

    def test_user_message_prefers_display_text(self):
        # Mirror transcriptUserHtml(): metadata.displayText wins over text.
        msg = {"type": "user", "text": "raw draft", "metadata": {"displayText": "shown"}}
        chosen = (msg.get("metadata") or {}).get("displayText") or msg.get("text") or ""
        self.assertEqual(chosen, "shown")

    def test_tool_summary_prefers_command_over_other_strings(self):
        self.assertEqual(self.tool_summary({"command": "ls -la", "extra": "x"}), "ls -la")

    def test_tool_summary_falls_back_to_first_string_then_json(self):
        self.assertEqual(self.tool_summary({"weird": "/data/file"}), "/data/file")
        self.assertEqual(self.tool_summary({"count": 3}), '{"count":3}')
        self.assertEqual(self.tool_summary("plain command"), "plain command")
        self.assertEqual(self.tool_summary({}), "")

    def test_tool_summary_truncates_long_first_lines(self):
        summary = self.tool_summary({"command": "x" * 200})
        # 117 characters plus the ellipsis: a hair under the 120-char cap.
        self.assertEqual(len(summary), 118)
        self.assertTrue(summary.endswith("…"))

    def test_tool_output_joins_text_parts_and_truncates(self):
        # Mirror toolOutputText(): join text parts; cap expanded output.
        content = [
            {"type": "text", "text": "line1"},
            {"type": "other"},
            {"type": "text", "text": "line2"},
            {"type": "text", "text": ""},
        ]
        joined = "\n".join(
            part["text"] for part in content if part.get("type") == "text" and part.get("text")
        )
        self.assertEqual(joined, "line1\nline2")
        long_output = "y" * 9000
        truncated = long_output[:8000] + "\n… (output truncated)"
        self.assertEqual(len(truncated), 8000 + len("\n… (output truncated)"))


# --------------------------------------------------------------------------
# OpenCode session creation endpoints
# --------------------------------------------------------------------------


class TestProjectPicker(unittest.TestCase):
    """Model the project combobox filtering and submit gating; app.js is
    syntax-checked separately."""

    PROJECTS: ClassVar[list] = [
        {"name": "agent-swarm", "directory": "/home/jpacker/workspace_git/agent-swarm"},
        {"name": "swarm-helpers", "directory": "/home/jpacker/workspace_git/swarm-helpers"},
        {"name": "agent-swarm-pr186", "directory": "/home/jpacker/workspace_git/agent-swarm-pr186"},
        {"name": "ocm-fleet", "directory": "/home/jpacker/workspace_git/ocm-fleet"},
    ]

    @classmethod
    def matches(cls, projects, query):
        # Mirrors filterProjects(): case-insensitive substring match over the
        # project name and its directory; a blank query lists everything.
        needle = str(query or "").strip().lower()
        if not needle:
            return list(projects)
        return [
            project
            for project in projects
            if needle in project["name"].lower() or needle in project["directory"].lower()
        ]

    def test_filter_matches_names_and_paths_case_insensitively(self):
        self.assertEqual(
            [project["name"] for project in self.matches(self.PROJECTS, "swarm")],
            ["agent-swarm", "swarm-helpers", "agent-swarm-pr186"],
        )
        self.assertEqual(
            [project["name"] for project in self.matches(self.PROJECTS, "  SWARM  ")],
            [project["name"] for project in self.matches(self.PROJECTS, "swarm")],
        )
        self.assertEqual(self.matches(self.PROJECTS, "workspace_git/ocm")[0]["name"], "ocm-fleet")

    def test_blank_query_lists_every_project(self):
        self.assertEqual(self.matches(self.PROJECTS, ""), self.PROJECTS)
        self.assertEqual(self.matches(self.PROJECTS, "   "), self.PROJECTS)

    def test_no_match_yields_empty_list(self):
        self.assertEqual(self.matches(self.PROJECTS, "does-not-exist"), [])

    def test_submit_requires_connection_selection_and_idle_state(self):
        # Mirrors updateNewSessionSubmit(): typing clears the selection, so
        # Create & Open only enables once a project is picked while connected.
        def submit_enabled(connected, selected, submitting):
            return bool(connected) and bool(selected) and not submitting

        self.assertFalse(submit_enabled(True, None, False))
        self.assertFalse(submit_enabled(False, {"directory": "/x"}, False))
        self.assertFalse(submit_enabled(True, {"directory": "/x"}, True))
        self.assertTrue(submit_enabled(True, {"directory": "/x"}, False))


class TestOpenCodeSessionEndpoints(ServiceTestCase):
    handler_cls = FakeOpenCodeHandler

    @classmethod
    def setUpClass(cls):
        cls.start_service()
        cls._orig_url = server.OPENCODE_URL
        cls._orig_pw = server.OPENCODE_PASSWORD
        cls._orig_project_root = server.PROJECT_ROOT
        cls._orig_session_agents = FakeOpenCodeHandler.transcript_agents
        FakeOpenCodeHandler.transcript_agents = [
            {"id": "plan", "name": "Plan", "mode": "primary", "hidden": False},
            {"id": "build", "name": "Build", "mode": "primary", "hidden": False},
        ]
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.project_root = Path(directory.name) / "workspace_git"
        cls.project_root.mkdir()
        cls.workspace_repo = cls.project_root / "workspace-repo"
        cls.workspace_repo.mkdir()
        cls.workspace_only = cls.project_root / "workspace-only"
        cls.workspace_only.mkdir()
        cls.external_repo = Path(directory.name) / "external-repo"
        cls.external_repo.mkdir()
        cls.unlisted_repo = Path(directory.name) / "unlisted-repo"
        cls.unlisted_repo.mkdir()
        cls.symlink_target = Path(directory.name) / "outside-target"
        cls.symlink_target.mkdir()
        try:
            (cls.project_root / "workspace-alias").symlink_to(
                cls.workspace_repo, target_is_directory=True
            )
            (cls.project_root / "outside-link").symlink_to(
                cls.symlink_target, target_is_directory=True
            )
        except OSError:
            pass  # Symlink creation may be unavailable on some platforms.

        FakeOpenCodeHandler.projects = [
            {
                "id": "workspace-project",
                "canonical": str(cls.workspace_repo),
                "name": "Workspace Repo",
                "time": {},
                "sandboxes": [],
            },
            {
                "id": "external-project",
                "canonical": str(cls.external_repo),
                "name": "External Repo",
                "time": {},
                "sandboxes": [],
            },
            {
                "id": "missing-project",
                "canonical": str(Path(directory.name) / "missing"),
                "name": "Missing",
                "time": {},
                "sandboxes": [],
            },
            {
                "id": "relative-project",
                "canonical": "relative-project",
                "name": "Relative",
                "time": {},
                "sandboxes": [],
            },
        ]
        FakeOpenCodeHandler.created_session_payload = None
        FakeOpenCodeHandler.create_session_response = {
            "data": {"id": "ses_created", "title": "New session"}
        }
        FakeOpenCodeHandler.create_session_status = 201
        server.PROJECT_ROOT = cls.project_root
        server.OPENCODE_URL = cls.base_url
        server.OPENCODE_PASSWORD = FakeOpenCodeHandler.password
        cls.auth = make_auth()
        cls.auth.set_password(DASH_PASSWORD)
        cls.dashboard = ThreadingHTTPServer(
            ("127.0.0.1", 0), server.make_handler(server.State(), None, cls.auth)
        )
        cls.dashboard_base = f"http://127.0.0.1:{cls.dashboard.server_address[1]}"
        cls.dashboard_thread = threading.Thread(target=cls.dashboard.serve_forever, daemon=True)
        cls.dashboard_thread.start()
        cls.cookie = http_sign_in(cls.dashboard_base)

    @classmethod
    def tearDownClass(cls):
        cls.dashboard.shutdown()
        cls.dashboard.server_close()
        cls.dashboard_thread.join(timeout=5)
        server.OPENCODE_URL = cls._orig_url
        server.OPENCODE_PASSWORD = cls._orig_pw
        server.PROJECT_ROOT = cls._orig_project_root
        FakeOpenCodeHandler.projects = []
        FakeOpenCodeHandler.transcript_agents = cls._orig_session_agents
        FakeOpenCodeHandler.created_session_payload = None
        FakeOpenCodeHandler.create_session_status = 201
        cls.stop_service()

    def get_json(self, path, authenticated=True):
        headers = {"Cookie": self.cookie} if authenticated else {}
        request = urllib.request.Request(self.dashboard_base + path, headers=headers)
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())

    def post_json(self, path, payload, authenticated=True):
        headers = {"Content-Type": "application/json"}
        if authenticated:
            headers["Cookie"] = self.cookie
        request = urllib.request.Request(
            self.dashboard_base + path,
            data=json.dumps(payload).encode(),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())

    def test_project_list_merges_and_deduplicates_allowed_directories(self):
        status, payload = self.get_json("/api/opencode/projects")
        self.assertEqual(status, 200)
        self.assertTrue(payload["connected"])
        projects = {row["directory"]: row for row in payload["projects"]}
        self.assertEqual(
            set(projects),
            {
                str(self.workspace_repo.resolve()),
                str(self.workspace_only.resolve()),
                str(self.external_repo.resolve()),
            },
        )
        repo = projects[str(self.workspace_repo.resolve())]
        self.assertEqual(repo["sources"], ["OpenCode", "Workspace"])
        self.assertEqual(
            sum(
                row["directory"] == str(self.workspace_repo.resolve())
                for row in payload["projects"]
            ),
            1,
        )
        self.assertNotIn(str(self.unlisted_repo.resolve()), projects)
        self.assertNotIn(str(self.symlink_target.resolve()), projects)

    def test_project_list_requires_dashboard_authentication(self):
        request = urllib.request.Request(self.dashboard_base + "/api/opencode/projects")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(ctx.exception.code, 401)
        ctx.exception.close()

    def test_project_list_keeps_workspace_choices_when_opencode_is_offline(self):
        with patch("server.opencode_auth", return_value=("", "")):
            status, payload = self.get_json("/api/opencode/projects")
        self.assertEqual(status, 200)
        self.assertFalse(payload["connected"])
        self.assertIn("OpenCode", payload["error"])
        directories = {row["directory"] for row in payload["projects"]}
        self.assertIn(str(self.workspace_only.resolve()), directories)

    def test_create_session_proxies_selected_project_and_returns_open_url(self):
        status, payload = self.post_json(
            "/api/opencode/session", {"directory": str(self.workspace_repo.resolve())}
        )
        self.assertEqual(status, 201)
        self.assertEqual(payload["session_id"], "ses_created")
        self.assertEqual(payload["title"], "New session")
        self.assertEqual(
            payload["open_url"],
            server.opencode_session_url(self.base_url, "ses_created"),
        )
        self.assertEqual(
            FakeOpenCodeHandler.created_session_payload,
            {
                "location": {"directory": str(self.workspace_repo.resolve())},
                "agent": "plan",
            },
        )
        self.assertEqual(payload["agent"], "plan")
        self.assertNotIn(FakeOpenCodeHandler.password, json.dumps(payload))

    def test_create_session_requires_an_available_plan_agent(self):
        previous_agents = FakeOpenCodeHandler.transcript_agents
        FakeOpenCodeHandler.transcript_agents = [
            {"id": "build", "name": "Build", "mode": "primary", "hidden": False}
        ]
        FakeOpenCodeHandler.created_session_payload = None
        posts_before = FakeOpenCodeHandler.create_session_calls
        agent_gets_before = FakeOpenCodeHandler.agent_gets
        try:
            request = urllib.request.Request(
                self.dashboard_base + "/api/opencode/session",
                data=json.dumps({"directory": str(self.workspace_repo.resolve())}).encode(),
                headers={"Content-Type": "application/json", "Cookie": self.cookie},
                method="POST",
            )
            with (
                patch.object(server, "AGENT_LOOKUP_RETRY_SECONDS", 0),
                self.assertRaises(urllib.error.HTTPError) as ctx,
            ):
                urllib.request.urlopen(request, timeout=5)
            self.assertEqual(ctx.exception.code, 409)
            self.assertEqual(
                json.loads(ctx.exception.read()),
                {"error": "This project does not have an available Plan agent."},
            )
            ctx.exception.close()
            self.assertIsNone(FakeOpenCodeHandler.created_session_payload)
            # The read-only listing is retried the full budget before the 409,
            # and the session-creation POST is never sent.
            self.assertEqual(
                FakeOpenCodeHandler.agent_gets - agent_gets_before,
                server.AGENT_LOOKUP_ATTEMPTS,
            )
            self.assertEqual(FakeOpenCodeHandler.create_session_calls, posts_before)
        finally:
            FakeOpenCodeHandler.transcript_agents = previous_agents

    def test_create_session_warms_cold_location_before_listing_agents(self):
        """First New-session attempt succeeds even for a cold location.

        OpenCode registers a directory's location lazily: /api/agent returns
        an empty list until GET /api/location resolves the location. The
        create-session flow warms the location first, so one attempt is
        enough and the agent listing runs exactly once.
        """
        saved = (
            FakeOpenCodeHandler.agents_empty_until_location,
            FakeOpenCodeHandler.location_resolved,
            FakeOpenCodeHandler.location_queries,
            FakeOpenCodeHandler.agent_gets,
            FakeOpenCodeHandler.create_session_calls,
            FakeOpenCodeHandler.created_session_payload,
        )
        FakeOpenCodeHandler.agents_empty_until_location = True
        FakeOpenCodeHandler.location_resolved = False
        FakeOpenCodeHandler.location_queries = []
        FakeOpenCodeHandler.agent_gets = 0
        FakeOpenCodeHandler.create_session_calls = 0
        FakeOpenCodeHandler.created_session_payload = None
        try:
            status, payload = self.post_json(
                "/api/opencode/session", {"directory": str(self.workspace_repo.resolve())}
            )
            self.assertEqual(status, 201)
            self.assertEqual(payload["session_id"], "ses_created")
            self.assertEqual(payload["agent"], "plan")
            self.assertEqual(len(FakeOpenCodeHandler.location_queries), 1)
            self.assertEqual(FakeOpenCodeHandler.agent_gets, 1)
            self.assertEqual(FakeOpenCodeHandler.create_session_calls, 1)
        finally:
            (
                FakeOpenCodeHandler.agents_empty_until_location,
                FakeOpenCodeHandler.location_resolved,
                FakeOpenCodeHandler.location_queries,
                FakeOpenCodeHandler.agent_gets,
                FakeOpenCodeHandler.create_session_calls,
                FakeOpenCodeHandler.created_session_payload,
            ) = saved

    def test_create_session_retries_agent_listing_until_plan_agent_appears(self):
        """A slow location load still creates the session on one attempt.

        The first agent listing comes back empty and the second carries the
        Plan agent; the bounded read-only retry finds it without the user
        resubmitting, and the session POST happens exactly once.
        """
        agents = [{"id": "plan", "name": "Plan", "mode": "primary", "hidden": False}]
        saved = (
            FakeOpenCodeHandler.agent_list_sequence,
            FakeOpenCodeHandler.agent_gets,
            FakeOpenCodeHandler.create_session_calls,
            FakeOpenCodeHandler.created_session_payload,
        )
        FakeOpenCodeHandler.agent_list_sequence = [[], agents]
        FakeOpenCodeHandler.agent_gets = 0
        FakeOpenCodeHandler.create_session_calls = 0
        FakeOpenCodeHandler.created_session_payload = None
        try:
            with patch.object(server, "AGENT_LOOKUP_RETRY_SECONDS", 0):
                status, payload = self.post_json(
                    "/api/opencode/session", {"directory": str(self.workspace_repo.resolve())}
                )
            self.assertEqual(status, 201)
            self.assertEqual(payload["agent"], "plan")
            self.assertEqual(FakeOpenCodeHandler.agent_gets, 2)
            self.assertEqual(FakeOpenCodeHandler.create_session_calls, 1)
            self.assertEqual(
                FakeOpenCodeHandler.created_session_payload,
                {"location": {"directory": str(self.workspace_repo.resolve())}, "agent": "plan"},
            )
        finally:
            (
                FakeOpenCodeHandler.agent_list_sequence,
                FakeOpenCodeHandler.agent_gets,
                FakeOpenCodeHandler.create_session_calls,
                FakeOpenCodeHandler.created_session_payload,
            ) = saved

    def test_create_session_treats_unresolvable_location_as_nonfatal(self):
        """A 404 from the location warm-up falls through to the agent lookup."""
        saved = (
            FakeOpenCodeHandler.location_status,
            FakeOpenCodeHandler.location_queries,
            FakeOpenCodeHandler.create_session_calls,
        )
        FakeOpenCodeHandler.location_status = 404
        FakeOpenCodeHandler.location_queries = []
        posts_before = FakeOpenCodeHandler.create_session_calls
        try:
            status, payload = self.post_json(
                "/api/opencode/session", {"directory": str(self.workspace_repo.resolve())}
            )
            self.assertEqual(status, 201)
            self.assertEqual(payload["session_id"], "ses_created")
            self.assertEqual(len(FakeOpenCodeHandler.location_queries), 1)
            self.assertEqual(FakeOpenCodeHandler.create_session_calls, posts_before + 1)
        finally:
            (
                FakeOpenCodeHandler.location_status,
                FakeOpenCodeHandler.location_queries,
                FakeOpenCodeHandler.create_session_calls,
            ) = saved

    def test_create_session_reports_location_warmup_failure(self):
        """A hard warm-up failure surfaces the load-agents error, no POST."""
        saved = (
            FakeOpenCodeHandler.location_status,
            FakeOpenCodeHandler.agent_gets,
            FakeOpenCodeHandler.create_session_calls,
            FakeOpenCodeHandler.created_session_payload,
        )
        FakeOpenCodeHandler.location_status = 500
        agent_gets_before = FakeOpenCodeHandler.agent_gets
        posts_before = FakeOpenCodeHandler.create_session_calls
        FakeOpenCodeHandler.created_session_payload = None
        try:
            request = urllib.request.Request(
                self.dashboard_base + "/api/opencode/session",
                data=json.dumps({"directory": str(self.workspace_repo.resolve())}).encode(),
                headers={"Content-Type": "application/json", "Cookie": self.cookie},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(request, timeout=5)
            self.assertEqual(ctx.exception.code, 502)
            self.assertEqual(
                json.loads(ctx.exception.read()),
                {"error": "Could not load agents for this project."},
            )
            ctx.exception.close()
            self.assertEqual(FakeOpenCodeHandler.agent_gets, agent_gets_before)
            self.assertEqual(FakeOpenCodeHandler.create_session_calls, posts_before)
            self.assertIsNone(FakeOpenCodeHandler.created_session_payload)
        finally:
            (
                FakeOpenCodeHandler.location_status,
                FakeOpenCodeHandler.agent_gets,
                FakeOpenCodeHandler.create_session_calls,
                FakeOpenCodeHandler.created_session_payload,
            ) = saved

    def test_create_session_rejects_arbitrary_and_noncanonical_paths(self):
        for directory in (
            str(self.unlisted_repo.resolve()),
            str(self.workspace_repo / ".." / self.workspace_repo.name),
        ):
            FakeOpenCodeHandler.created_session_payload = None
            request = urllib.request.Request(
                self.dashboard_base + "/api/opencode/session",
                data=json.dumps({"directory": directory}).encode(),
                headers={"Content-Type": "application/json", "Cookie": self.cookie},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(request, timeout=5)
            self.assertEqual(ctx.exception.code, 400)
            ctx.exception.close()
            self.assertIsNone(FakeOpenCodeHandler.created_session_payload)

    def test_create_session_rejects_malformed_payload(self):
        request = urllib.request.Request(
            self.dashboard_base + "/api/opencode/session",
            data=b"[]",
            headers={"Content-Type": "application/json", "Cookie": self.cookie},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(ctx.exception.code, 400)
        ctx.exception.close()

    def test_create_session_reports_unavailable_opencode(self):
        with patch("server.opencode_auth", return_value=("", "")):
            request = urllib.request.Request(
                self.dashboard_base + "/api/opencode/session",
                data=json.dumps({"directory": str(self.workspace_repo.resolve())}).encode(),
                headers={"Content-Type": "application/json", "Cookie": self.cookie},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(request, timeout=5)
        self.assertEqual(ctx.exception.code, 503)
        self.assertEqual(
            json.loads(ctx.exception.read()),
            {"error": "OpenCode is not available."},
        )
        ctx.exception.close()

    def test_create_session_maps_opencode_failures(self):
        FakeOpenCodeHandler.create_session_status = 500
        try:
            request = urllib.request.Request(
                self.dashboard_base + "/api/opencode/session",
                data=json.dumps({"directory": str(self.workspace_repo.resolve())}).encode(),
                headers={"Content-Type": "application/json", "Cookie": self.cookie},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(request, timeout=5)
            self.assertEqual(ctx.exception.code, 502)
            self.assertEqual(
                json.loads(ctx.exception.read()),
                {"error": "OpenCode could not create the session."},
            )
            ctx.exception.close()
        finally:
            FakeOpenCodeHandler.create_session_status = 201


# --------------------------------------------------------------------------
# Dashboard HTTP server tests
# --------------------------------------------------------------------------


class TestDashboardServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.state = server.State()
        cls.state.update("llamacpp", {"connected": True, "alias": "test-model"})
        cls.state.notify("ok", "warm-up note", "fixture")
        cls.auth = make_auth()
        cls.auth.set_password(DASH_PASSWORD)
        cls.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), server.make_handler(cls.state, None, cls.auth)
        )
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.cookie = http_sign_in(cls.base)

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)

    def get(self, path):
        request = urllib.request.Request(self.base + path, headers={"Cookie": self.cookie})
        with urllib.request.urlopen(request, timeout=5) as resp:
            return resp.status, resp.read().decode(), resp.headers.get("Content-Type", "")

    def test_summary(self):
        status, body, ctype = self.get("/api/summary")
        self.assertEqual(status, 200)
        self.assertTrue(ctype.startswith("application/json"))
        data = json.loads(body)
        for key in ("hardware", "llamacpp", "opencode", "notifications"):
            self.assertIn(key, data)
        self.assertEqual(data["llamacpp"]["alias"], "test-model")
        self.assertEqual(data["notifications"][-1]["text"], "warm-up note")
        self.assertIsInstance(data["server"]["started_ms"], int)
        self.assertGreater(data["server"]["started_ms"], 0)
        # the signed-in summary carries the session's expiry timestamp
        self.assertIsInstance(data["session"]["expires_ms"], int)
        self.assertGreater(data["session"]["expires_ms"], 0)
        # The run id is stable within a dashboard run (refresh keeps card state).
        again = json.loads(self.get("/api/summary")[1])
        self.assertEqual(again["server"]["started_ms"], data["server"]["started_ms"])

    def test_summary_ignores_query_string(self):
        status, _, _ = self.get("/api/summary?fresh=1")
        self.assertEqual(status, 200)

    def test_index(self):
        status, body, ctype = self.get("/")
        self.assertEqual(status, 200)
        self.assertTrue(ctype.startswith("text/html"))
        self.assertIn("Agent &amp; Inference Dashboard", body)
        self.assertIn("app.js", body)
        self.assertIn("favicon.svg", body)
        self.assertIn('id="question-sound"', body)
        self.assertIn('id="completion-sound"', body)
        self.assertIn('class="bell-slash"', body)
        self.assertNotIn("Enable alerts", body)
        self.assertIn('id="question-form"', body)
        self.assertIn('id="question-submit"', body)
        self.assertIn('id="new-session-button"', body)
        self.assertIn('id="compact-new-session-button"', body)
        self.assertIn('id="new-session-dialog"', body)
        self.assertIn('id="new-session-project"', body)
        self.assertIn('role="combobox"', body)
        self.assertIn('id="new-session-project-list"', body)
        self.assertIn('role="listbox"', body)
        self.assertIn('id="font-decrease"', body)
        self.assertIn('id="font-reset"', body)
        self.assertIn('id="font-increase"', body)
        self.assertIn('aria-label="Dashboard text size"', body)
        self.assertIn("submit-card", body)
        self.assertNotIn('id="question-dismiss"', body)
        self.assertNotIn("question-actions", body)
        self.assertIn('id="card-hw"', body)
        self.assertIn('id="card-llm"', body)
        self.assertIn('id="hw-summary"', body)
        self.assertIn('id="llm-summary"', body)
        self.assertIn('id="hw-body"', body)
        self.assertIn('id="llm-body"', body)
        self.assertIn('id="hw-toggle"', body)
        self.assertIn('id="llm-toggle"', body)
        self.assertIn('aria-expanded="true"', body)
        self.assertIn('aria-controls="hw-body"', body)
        self.assertIn('aria-controls="llm-body"', body)
        self.assertIn('class="chevron"', body)
        self.assertIn("collapsible", body)

    def test_auth_gate_page_assets(self):
        """The served page ships the sign-in gate and its supporting assets."""
        _, body, _ = self.get("/")
        # the gate overlays the page until auth.js confirms a session
        self.assertIn('id="auth-gate"', body)
        self.assertIn('id="auth-setup-form"', body)
        self.assertIn('id="auth-login-form"', body)
        self.assertIn('id="auth-locked"', body)
        self.assertIn('id="auth-new-password"', body)
        self.assertIn('id="auth-confirm-password"', body)
        self.assertIn('id="auth-login-error"', body)
        self.assertIn('id="auth-theme-select" aria-label="Dashboard color theme"', body)
        self.assertIn("8 hours", body)
        self.assertIn("auth.js", body)
        # the header logoff control keeps the session countdown visible
        self.assertIn('id="session-lock"', body)
        self.assertIn(">Log off</span>", body)
        self.assertIn('id="session-lock-label"', body)
        self.assertIn('id="session-logout-error"', body)
        status, js, ctype = self.get("/auth.js")
        self.assertEqual(status, 200)
        self.assertTrue(ctype.startswith("text/javascript"))
        self.assertIn("/api/auth/status", js)
        self.assertIn("/api/auth/setup", js)
        self.assertIn("/api/auth/login", js)
        self.assertIn("persistThemePreference", js)
        self.assertIn("initializeGateTheme", js)
        _, js, _ = self.get("/app.js")
        self.assertIn("handleAuthLoss", js)
        self.assertIn("/api/opencode/projects", js)
        self.assertIn("/api/opencode/session", js)
        self.assertIn("function initializeNewSession()", js)
        self.assertIn("function filterProjects(", js)
        self.assertIn("updateSessionLock", js)
        self.assertIn("session-lock-label", js)
        self.assertIn("response.ok || response.status === 401 || response.status === 423", js)
        self.assertIn("Could not log off. Please try again.", js)
        _, css, _ = self.get("/style.css")
        self.assertIn(".auth-gate", css)
        self.assertIn(".auth-card", css)
        self.assertIn(".auth-card[hidden] { display: none; }", css)
        self.assertIn(".auth-theme-controls", css)
        self.assertIn(".session-lock", css)
        self.assertIn(".session-logout-error", css)
        self.assertIn(".session-picker-dialog", css)
        self.assertIn(".project-combobox", css)
        self.assertIn("height: calc(100dvh - 24px);", css)
        self.assertIn("overflow: hidden;", css)

    def test_merged_session_panel_and_month_costs(self):
        """Session history is browsed inside the main sessions panel, and
        monthly Costs & Usage lives inside the Today's
        Usage card with a correctly-labeled Older/Newer month pager."""
        _, body, _ = self.get("/")
        # the standalone Session History panel is gone; its controls and
        # pager live in the main sessions panel now
        self.assertNotIn('id="history-sessions"', body)
        self.assertNotIn("Session History", body)
        self.assertIn('id="sessions"', body)
        self.assertIn('id="history-status"', body)
        self.assertIn('id="history-search"', body)
        self.assertIn('id="history-prev"', body)
        self.assertIn('id="history-next"', body)
        self.assertIn('id="history-range"', body)
        # monthly Costs & Usage is a section of the Today's usage card, not a
        # standalone panel; the pager sits on the monthly heading line and is
        # labeled in its stepping direction (Older goes back, Newer forward)
        self.assertNotIn("<h2>Costs &amp; Usage", body)
        self.assertIn("Monthly costs &amp; usage", body)
        self.assertLess(body.index('id="today-body"'), body.index('id="costs"'))
        self.assertIn('id="cost-prev" disabled>\u2039 Older</button>', body)
        self.assertIn('id="cost-next" disabled>Newer \u203a</button>', body)
        self.assertIn('id="cost-month"', body)
        _, js, _ = self.get("/app.js")
        self.assertIn("renderMergedSessions", js)
        self.assertIn("mergeLiveRow", js)  # live rows overlay stored history
        self.assertIn("shiftMonth", js)
        self.assertIn('params.set("month", costs.month)', js)
        self.assertIn("monthLabel(", js)
        # the "sessions this month" headline only reads on the current month
        self.assertIn("costs.month === summary.current_month", js)
        # month pager buttons inside the collapsible card must not toggle it
        self.assertIn('"a, button, input, select, textarea, label', js)
        # items older than a day show an absolute date instead of "Nd ago"
        self.assertIn("return fmtDate(ts);", js)
        self.assertNotIn('"d ago"', js)
        _, css, _ = self.get("/style.css")
        # the sessions/notifications row spans exactly the cards' width
        self.assertIn("grid-template-columns: minmax(0, 1.6fr) minmax(0, 1fr)", css)
        self.assertIn(".sessions li.rule", css)
        self.assertIn(".costs-heading", css)
        self.assertIn(".costs-heading h3", css)

    def test_shared_history_pager_layout(self):
        """The always-visible Notifications column is gone; notifications
        live in the header bell's drawer, and each list pages only itself —
        the sessions panel and the drawer each carry a directional pair."""
        _, body, _ = self.get("/")
        # the always-visible Notifications panel is gone from the main layout
        main_view = body[body.index('<main id="main-view">') : body.index("</main>")]
        self.assertNotIn('id="notes"', main_view)
        self.assertNotIn('id="notes-status"', main_view)
        self.assertNotIn("<h2>Notifications</h2>", main_view)
        # the bell and its drawer carry the notifications surface
        self.assertIn('id="notifications-bell"', body)
        self.assertIn('aria-controls="notifications-drawer"', body)
        self.assertIn('id="bell-count"', body)
        self.assertIn('id="notifications-drawer"', body)
        self.assertIn('id="notifications-drawer-close"', body)
        drawer = body[
            body.index('id="notifications-drawer"') : body.index('<div class="session-control">')
        ]
        self.assertIn('id="notes-status"', drawer)
        self.assertIn('id="notes"', drawer)
        self.assertIn('id="notes-prev"', drawer)
        self.assertIn('id="notes-range"', drawer)
        self.assertIn('id="notes-next"', drawer)
        # the sessions panel keeps its own complete pager
        sessions_at = body.index('id="sessions-panel"')
        self.assertIn('id="history-prev">\u2039 Older</button>', body)
        self.assertIn('id="history-next">Newer \u203a</button>', body)
        self.assertIn('id="history-range"', body)
        self.assertLess(sessions_at, body.index('id="history-prev">'))
        # no reversed pager labels anywhere on the page
        self.assertNotIn("\u2039 Newer", body)
        self.assertNotIn("Older \u203a", body)
        _, js, _ = self.get("/app.js")
        # each list steps only itself from its own pair of buttons
        self.assertIn("renderNotesPanel", js)
        self.assertIn("sessionsCanGoOlder", js)
        self.assertIn("sessionsCanGoNewer", js)
        self.assertIn("notesCanGoOlder", js)
        self.assertIn("notesCanGoNewer", js)
        self.assertIn("resetNotesToLivePage", js)
        self.assertIn('$("history-prev").disabled = !sessionsCanGoOlder();', js)
        self.assertIn('$("history-next").disabled = !sessionsCanGoNewer();', js)
        self.assertIn('$("notes-prev").disabled = !notesCanGoOlder();', js)
        self.assertIn('$("notes-next").disabled = !notesCanGoNewer();', js)
        # the live page holds exactly one page, so stepping back never skips
        # recorded events
        self.assertIn("liveNotes.slice(-HISTORY_PAGE_SIZE)", js)
        # a list that runs out holds its empty state at its own boundary
        self.assertIn("No notifications on this page.", js)
        self.assertIn("No sessions on this page", js)
        self.assertNotIn("clampToLastPage", js)

    def test_cost_table_scroll_cap_and_collapsed_month(self):
        """Breakdown tables cap at eight rows inside a slim scrollbar region
        with the group header pinned outside it, and the collapsed usage
        summary carries the selected month's spend."""
        _, js, _ = self.get("/app.js")
        # rows scroll inside a focusable region; the h3 header stays outside
        self.assertIn('class="cost-rows"', js)
        self.assertIn('tabindex="0" role="region"', js)
        self.assertIn("sizeCostTables", js)
        self.assertIn("COST_TABLE_VISIBLE_ROWS = 8", js)
        self.assertIn("const rowHeight = first.offsetHeight;", js)
        self.assertIn("rowHeight * COST_TABLE_VISIBLE_ROWS", js)
        # the cap re-measures when the usage card is expanded from collapsed
        self.assertIn("if (cardState.today !== false) sizeCostTables();", js)
        # the collapsed summary shows the selected month's total spend
        self.assertIn("shortMonthLabel", js)
        self.assertIn("todaySummaryHtml(today, month)", js)
        self.assertIn("monthly allotment ${fmtCost(MONTHLY_USAGE_TARGET)}", js)
        self.assertIn("dailyUsageThresholdDetail", js)
        self.assertIn("monthlyUsageThresholdDetail", js)
        _, css, _ = self.get("/style.css")
        self.assertIn(".cost-rows", css)
        self.assertIn("overflow-y: auto", css)
        self.assertIn("scrollbar-width: thin", css)
        self.assertIn(".cost-rows::-webkit-scrollbar", css)

    def test_usage_budget_bar_thresholds(self):
        """Usage bars use the daily and monthly budget boundaries."""
        _, js, _ = self.get("/app.js")
        self.assertIn("const DAILY_USAGE_TARGET = 13;", js)
        self.assertIn("const MONTHLY_USAGE_TARGET = 300;", js)
        self.assertIn("const DAILY_USAGE_AMBER_MIN = 11.7;", js)
        self.assertIn("const DAILY_USAGE_RED_MIN = 14.3;", js)
        self.assertIn("const MONTHLY_USAGE_AMBER_MIN = 270;", js)
        self.assertIn("const MONTHLY_USAGE_RED_MIN = 285;", js)
        self.assertIn("cost > DAILY_USAGE_RED_MIN", js)
        self.assertIn("cost >= DAILY_USAGE_AMBER_MIN", js)
        self.assertIn("cost >= MONTHLY_USAGE_RED_MIN", js)
        self.assertIn("cost >= MONTHLY_USAGE_AMBER_MIN", js)
        self.assertIn("dailyUsageTone(cost)", js)
        self.assertIn("monthlyUsageTone(monthCost)", js)
        self.assertIn("daily target ${fmtCost(DAILY_USAGE_TARGET)}", js)
        self.assertIn("monthly allotment ${fmtCost(MONTHLY_USAGE_TARGET)}", js)
        self.assertIn('k === "Total cost" ? " cost-budget-stat" : ""', js)
        self.assertIn("monthlyBudgetHtml(totalCost)", js)

        _, css, _ = self.get("/style.css")
        self.assertIn(".usage-day .mini-fill.warn", css)
        self.assertIn(".usage-day .mini-fill.hot", css)
        self.assertIn(".cost-budget-stat .mini-track", css)

        fixture = (Path(__file__).parent / "browser" / "usage-budget.html").read_text()
        for boundary in (
            "dailyUsageTone(11.69)",
            "dailyUsageTone(11.70)",
            "dailyUsageTone(14.30)",
            "dailyUsageTone(14.31)",
            "monthlyUsageTone(269.99)",
            "monthlyUsageTone(270)",
            "monthlyUsageTone(284.99)",
            "monthlyUsageTone(285)",
            "monthlyBudgetHtml(270)",
            "monthlyBudgetHtml(285)",
        ):
            self.assertIn(boundary, fixture)

    def test_static_assets(self):
        status, body, ctype = self.get("/app.js")
        self.assertEqual(status, 200)
        self.assertTrue(ctype.startswith("text/javascript"))
        self.assertIn("api/summary", body)
        self.assertIn("processAttentionAlerts", body)
        self.assertIn("playCompletionChime", body)
        self.assertIn('SpeechSynthesisUtterance("Huh?")', body)
        self.assertIn("QUESTION_SOUND_COOLDOWN_MS = 60 * 1000", body)
        self.assertIn("lastDesktopNotificationAt = now", body)
        self.assertIn("now - lastDesktopNotificationAt >= QUESTION_SOUND_COOLDOWN_MS", body)
        self.assertIn('id="question-sound"', self.get("/")[1])
        self.assertIn('id="completion-sound"', self.get("/")[1])
        self.assertIn("!questionSoundEnabled || !questionSoundAllowed", body)
        self.assertIn("if (!completionSoundEnabled) return", body)
        self.assertIn("FONT_SIZE_PREFERENCE_KEY", body)
        self.assertIn("initializeFontControls", body)
        self.assertIn("THEME_PREFERENCE_KEY", body)
        self.assertIn("initializeThemeControls", body)
        self.assertIn("function applyTheme", body)
        self.assertIn("FONT_SIZE_MIN = 0.8", body)
        self.assertIn("FONT_SIZE_MAX = 1.5", body)
        self.assertIn("document.documentElement.style.fontSize", body)
        self.assertIn("markCompletionMuted(completionNoteKey(note))", body)
        self.assertIn('function openSessionInCurrentView(sessionId, openUrl = "")', body)
        self.assertIn('openTranscript(sessionId, openUrl || "")', body)
        self.assertNotIn('window.open(openUrl, "_blank", "noopener")', body)
        self.assertIn("NOTIFICATION_DISPLAY_MS = 30 * 1000", body)
        self.assertIn("function showDesktopNotification", body)
        self.assertIn("requireInteraction: true", body)
        self.assertIn(
            "window.setTimeout(() => notification.close(), NOTIFICATION_DISPLAY_MS)", body
        )
        self.assertIn('showDesktopNotification("Session complete"', body)
        self.assertIn('showDesktopNotification("OpenCode needs you"', body)
        self.assertIn("new Notification(title, { ...options, requireInteraction: true })", body)
        self.assertIn("getSoundBlockReason", body)
        self.assertIn('"Blocked"', body)
        self.assertIn('button.classList.toggle("is-blocked", blocked)', body)
        self.assertIn("ALERT_PREFERENCE_KEY", body)
        self.assertIn("initializeSavedAlerts", body)
        self.assertIn("localStorage.setItem", body)
        self.assertIn("COLLAPSIBLE_CARDS", body)
        self.assertIn("CARD_STATE_PREFERENCE_KEY", body)
        self.assertIn("initializeCollapsibleCards", body)
        self.assertIn("applyCardState", body)
        self.assertIn("toggleCard", body)
        self.assertIn("handleCardClick", body)
        self.assertIn("syncCardRun", body)
        self.assertIn("hardwareSummaryHtml", body)
        self.assertIn("llamaSummaryHtml", body)
        self.assertIn("started_ms", body)
        self.assertIn("getSelection", body)
        self.assertIn("aria-expanded", body)
        self.assertIn("function openQuestion", body)
        self.assertIn("function submitQuestion", body)
        self.assertIn("function submitCurrentQuestion", body)
        self.assertIn("function questionFormComplete", body)
        self.assertIn("function buildAnswerCards", body)
        self.assertIn("function chooseSingleCard", body)
        self.assertIn("function focusAnswerCard", body)
        self.assertIn("function questionNeedsSubmitCard", body)
        self.assertIn("!questionNeedsSubmitCard() && complete", body)
        self.assertIn('field.type !== "external" && !field.hidden', body)
        self.assertIn("option.description", body)
        self.assertIn("answer-card-description", body)
        self.assertIn('closest("li[data-session-id]")', body)
        self.assertIn("answer-card", body)
        self.assertIn("aria-pressed", body)
        self.assertIn("ArrowDown", body)
        self.assertIn("role", body)
        self.assertNotIn("question-link", body)
        self.assertNotIn("question-choices", body)
        self.assertIn('class="session-card"', body)
        self.assertIn('target="_blank" rel="noopener noreferrer"', body)
        self.assertIn('aria-label="Session: ${esc(s.title)}"', body)
        self.assertIn("session-open-hint", body)
        self.assertNotIn("session-open-link", body)
        self.assertIn('class="notification-session-link"', body)
        self.assertIn('n.text === "Session failed" && n.open_url', body)
        self.assertIn('n.text === "Session completed" && n.open_url', body)
        status, body, ctype = self.get("/style.css")
        self.assertEqual(status, 200)
        self.assertTrue(ctype.startswith("text/css"))
        self.assertIn(".font-controls", body)
        self.assertIn("font-size: 1.2143rem", body)
        self.assertNotIn("font-size: 17px", body)
        self.assertIn(".answer-card", body)
        self.assertIn(".answer-card-title", body)
        self.assertIn("font-size: 1.0714em", body)
        self.assertIn(".answer-card-description", body)
        self.assertIn("font-size: 0.9286em", body)
        self.assertIn("font-size: 14px;\n  width: min(560px, calc(100vw - 28px));", body)
        self.assertNotIn("font-size: 1.0714rem", body)
        self.assertIn("color: var(--text-soft)", body)
        self.assertIn(".submit-card", body)
        self.assertIn("li[data-session-id]", body)
        self.assertIn(".notification-session-link", body)
        self.assertIn(".session-card", body)
        self.assertIn(".answer-card[hidden]", body)
        self.assertIn("max-height: calc(100vh - 28px)", body)
        self.assertIn("max-height: calc(100dvh - 28px)", body)
        self.assertNotIn("760px", body)

    def test_theme_selector_and_persistent_palettes(self):
        """Both auth and dashboard theme selectors offer every palette."""
        _, page, _ = self.get("/")
        auth_gate = page[page.index('id="auth-gate"') : page.index('<div class="wrap">')]
        self.assertIn('id="auth-theme-select" aria-label="Dashboard color theme"', auth_gate)
        for theme in (
            "green",
            "amber",
            "black",
            "dark-grey",
            "lavender",
            "mint",
            "rose",
            "sky",
        ):
            self.assertIn(f'<option value="{theme}">', auth_gate)

        footer = page[page.index('<footer class="dashboard-footer">') :]
        self.assertIn('id="theme-select" aria-label="Dashboard color theme"', footer)
        for theme in (
            "green",
            "amber",
            "black",
            "dark-grey",
            "lavender",
            "mint",
            "rose",
            "sky",
        ):
            self.assertIn(f'<option value="{theme}">', footer)
        self.assertLess(footer.index('id="theme-select"'), footer.index("local dashboard"))

        _, js, _ = self.get("/app.js")
        self.assertIn('const THEME_PREFERENCE_KEY = "agent-dashboard.theme"', js)
        self.assertIn(
            '"green", "amber", "black", "dark-grey", "lavender", "mint", "rose", "sky"',
            js,
        )
        self.assertIn("THEMES.has(savedTheme)", js)
        self.assertIn('THEMES.has(theme) ? theme : "green"', js)
        self.assertIn("document.documentElement.dataset.theme = selectedTheme", js)
        self.assertIn("window.localStorage.getItem(THEME_PREFERENCE_KEY)", js)
        self.assertIn("window.localStorage.setItem(THEME_PREFERENCE_KEY, selectedTheme)", js)
        self.assertIn("if (!authGate || authGate.hidden)", js)
        self.assertIn('select.addEventListener("change"', js)

        _, auth_js, _ = self.get("/auth.js")
        self.assertIn('themeSelect.addEventListener("change"', auth_js)
        self.assertIn("window.localStorage.setItem(THEME_PREFERENCE_KEY, pendingTheme)", auth_js)
        submit_handler = auth_js[
            auth_js.index("async function submitForm") : auth_js.index(
                "submitForm(setupForm, SETUP_ENDPOINT"
            )
        ]
        self.assertIn("if (response.ok) {\n          persistThemePreference();", submit_handler)
        self.assertEqual(submit_handler.count("persistThemePreference();"), 1)

        _, css, _ = self.get("/style.css")
        for theme in ("amber", "black", "dark-grey", "lavender", "mint", "rose", "sky"):
            self.assertIn(f':root[data-theme="{theme}"]', css)
        self.assertIn("--accent: #4ade80", css)
        self.assertIn("--accent: #fbbf24", css)
        self.assertIn("color-scheme: light", css)
        self.assertIn("li.working .status { color: var(--green); }", css)

    def test_enabled_sound_controls_use_theme_green(self):
        """Question and Completion pills outline their border and bell in the
        theme green when on, in dark and light palettes alike, instead of
        following each theme's accent hue. Off and blocked states are
        untouched."""
        _, css, _ = self.get("/style.css")
        self.assertIn('.sound-control[aria-pressed="true"]', css)
        self.assertIn(
            '.sound-control[aria-pressed="true"] {\n'
            "  border-color: var(--green);\n"
            "  color: var(--green);\n"
            "}",
            css,
        )
        # The enabled state must not follow the palette accent, which is not
        # green in amber, dark-grey, lavender, mint, rose, sky, or black.
        self.assertNotIn(
            '.sound-control[aria-pressed="true"] {\n  border-color: var(--accent-soft);', css
        )
        # Muted/blocked styling keeps its own colors.
        self.assertIn(
            ".sound-control.is-blocked { border-color: var(--red); color: var(--red); }", css
        )
        # Every palette resolves a green: dark themes inherit the bright green
        # (:root) and light themes override it with a darker shade.
        self.assertIn("--green: #4ade80", css)
        self.assertIn("--green: #19734a", css)

    def test_collapsed_cards_single_line_metric_bars(self):
        """Collapsed cards are one compact row of small bar graphs: the
        summary renders bar markup, the chevron stays pinned to the right,
        and the collapsed heading drops its divider instead of leaving a
        line with nothing beneath it."""
        _, js, _ = self.get("/app.js")
        self.assertIn("function hardwareSummaryHtml", js)
        self.assertIn("function llamaSummaryHtml", js)
        self.assertIn("const miniStat =", js)
        self.assertIn('class="mini-track"', js)
        self.assertIn("const color = tone == null ? levelClass(pct) : tone;", js)
        self.assertIn('class="mini-fill ${color}"', js)
        self.assertIn("GPU${gpu.index} VRAM", js)
        self.assertIn("slots ${llm.slots_processing}/${llm.slots_total}", js)
        self.assertIn("ctx ${fmtTok(llm.ctx_used)}/${fmtTok(llm.ctx_total)}", js)
        self.assertIn('$("hw-summary").innerHTML = hardwareSummaryHtml(hw)', js)
        self.assertIn('$("llm-summary").innerHTML = llamaSummaryHtml(llm)', js)
        self.assertNotIn("hardwareSummaryText", js)
        self.assertNotIn("llamaSummaryText", js)
        _, css, _ = self.get("/style.css")
        self.assertIn(".mini-stat", css)
        self.assertIn(".mini-label", css)
        self.assertIn(".mini-text", css)
        self.assertIn(".mini-text.err", css)
        self.assertIn(".mini-track", css)
        self.assertIn(".mini-fill", css)
        self.assertIn(".mini-fill.hot", css)
        self.assertIn(".card-toggle {\n  flex: none;\n  margin-left: auto;", css)
        self.assertIn(".collapsible.collapsed .card-heading", css)
        self.assertIn("flex-wrap: wrap", css)

    def test_question_dialog_delineation(self):
        """Multiple visible questions are delineated; selection gains a checkmark."""
        _, js, _ = self.get("/app.js")
        self.assertIn('"has-multiple"', js)
        self.assertIn(".question-field:not([hidden])", js)
        _, css, _ = self.get("/style.css")
        # Numbered headings and dividers apply only to multi-question forms.
        self.assertIn("#question-fields.has-multiple", css)
        self.assertIn("counter-reset: question", css)
        self.assertIn("counter-increment: question", css)
        self.assertIn('content: counter(question) ". "', css)
        self.assertIn(":has(~ .question-field:not([hidden]))", css)
        self.assertIn("border-bottom: 1px solid var(--border-soft)", css)
        # Selection is also marked with a checkmark, not color alone.
        self.assertIn(".answer-card.selected .answer-card-title::after", css)
        self.assertIn('.answer-card[aria-pressed="true"] .answer-card-title::after', css)
        self.assertIn('content: "✓"', css)
        # Green is reserved for selection, actions, focus, and status.
        self.assertNotIn("border: 1px solid var(--green-soft)", css)

    def test_session_aging_and_failed_dot_pulse(self):
        """Completed sessions age when viewed or after ten minutes, and the
        failed dot pulses like the working dot (with a red glow)."""
        _, js, _ = self.get("/app.js")
        self.assertIn("SESSION_COMPLETED_FRESH_MS = 10 * 60 * 1000", js)
        self.assertIn("isAgedCompleted", js)
        self.assertIn('if (s.status !== "completed") return false', js)
        self.assertIn(
            "Boolean(s.viewed_ms) || Date.now() - updated >= SESSION_COMPLETED_FRESH_MS", js
        )
        self.assertIn('class="${status}${aged ? " aged" : ""}', js)
        _, css, _ = self.get("/style.css")
        self.assertIn("--aged: #748880", css)
        self.assertIn("li.completed.aged .sdot { background: var(--aged); }", css)
        self.assertIn("li.completed.aged .status { color: var(--aged); }", css)
        self.assertIn("li.failed .sdot { background: var(--red);", css)
        self.assertIn("--pulse: 248, 113, 113", css)
        self.assertIn("--pulse: 74, 222, 128", css)
        self.assertIn("rgba(var(--pulse, 74, 222, 128)", css)
        self.assertIn("@media (prefers-reduced-motion: reduce)", css)

    def test_settled_questions_and_attended_completions_render_muted(self):
        """Answered questions and clicked completions lose their attention colors."""
        _, js, _ = self.get("/app.js")
        self.assertIn('n.text === "Session completed" && n.open_url', js)
        self.assertIn("completionNoteKey", js)
        self.assertIn("markCompletionMuted", js)
        self.assertIn("MUTED_COMPLETIONS_PREFERENCE_KEY", js)
        self.assertIn("loadMutedCompletionKeys", js)
        self.assertIn("data-note-key", js)
        self.assertIn('aria-label="Open completed session conversation"', js)
        self.assertIn('status !== "pending"', js)
        self.assertIn("li[data-note-key]", js)
        _, css, _ = self.get("/style.css")
        self.assertIn(".notes li.muted .icon", css)
        self.assertIn(".notes li.muted .ntext", css)
        self.assertIn(".notes li.muted .form-status", css)

    def test_viewed_sessions_age_with_their_notifications(self):
        """Opening a session ages its card and dims its notification rows."""
        _, js, _ = self.get("/app.js")
        self.assertIn("s.viewed_ms", js)
        self.assertIn("function sessionViewedEndpoint", js)
        self.assertIn("function markSessionViewed", js)
        self.assertIn("/viewed`", js)
        # Viewed state updates locally before the server request completes.
        self.assertIn("const viewedAt = Date.now();", js)
        self.assertIn("row.viewed_ms = viewedAt;", js)
        self.assertIn("renderCompactStatus();\n  fetch(sessionViewedEndpoint(sessionId)", js)
        # The desktop completion pop-up opens the conversation in the shared
        # workspace, which selects the session and ages it.
        self.assertIn("markCompletionMuted(completionNoteKey(note));", js)
        self.assertIn("openSessionInCurrentView(note.session_id, note.open_url)", js)
        self.assertNotIn("advanceLastActioned", js)
        self.assertIn('data-view-session-id="${esc(n.session_id)}"', js)
        self.assertIn('closest("li[data-view-session-id]")', js)
        self.assertIn('closest(".session-card[data-session-id]")', js)
        self.assertIn('viewed ? "viewed" : ""', js)
        self.assertIn('data-session-id="${esc(s.id)}"', js)
        _, css, _ = self.get("/style.css")
        self.assertIn(".notes li.viewed .icon", css)
        self.assertIn(".notes li.viewed .ntext", css)
        self.assertIn(".notes li.viewed .form-status", css)
        self.assertIn("color: var(--aged);", css)

    def test_session_done_grouping_shortcut_drag_and_draft_indicator(self):
        _, js, _ = self.get("/app.js")
        for expected in (
            "SESSION_DONE_AFTER_MS = 24 * 60 * 60 * 1000",
            "function isSessionDone(s)",
            "<span>Done / older</span>",
            'label: "Yesterday"',
            'label: "Last week"',
            'label: "Last month"',
            'done ? "up" : "down"',
            'class="done-chevron-up"',
            'class="done-check"',
            'class="done-chevron-down"',
            "function sessionGroupKey(s)",
            '"Needs answer"',
            '"Completed · not viewed"',
            "function initializeSessionDoneInteractions()",
            "touchSessionDrag",
            "doneShortcutShouldFire",
            "function updateSessionDraftIndicator",
            "✎ Draft",
            "sessionDoneEndpoint",
        ):
            self.assertIn(expected, js)
        self.assertIn("data-session-done-toggle", js)
        self.assertNotIn('label: "Completed · not viewed"', js)
        self.assertNotIn("day-rule", js)
        self.assertNotIn("month-rule", js)
        self.assertIn("event.preventDefault();\n      event.stopPropagation();", js)
        _, body, _ = self.get("/")
        self.assertIn("<kbd>d</kbd>", body)
        self.assertIn("Mark the selected session Done or reopen it", body)
        _, css, _ = self.get("/style.css")
        for expected in (
            ".session-done-toggle svg",
            ".session-done-toggle--above-done",
            ".session-done-toggle--below-done",
            "--session-toggle-mark: #16a34a",
            "--session-toggle-bg: #dcfce7",
            "--session-toggle-mark: #2563eb",
            "--session-toggle-bg: #dbeafe",
            "--session-toggle-chevron-active: #334155",
            ".sessions:not(.session-dragging) li.reopen-drop-empty",
            '.session-dragging li.session-group-rule[data-drop-group="done"]',
            ".session-draft-indicator",
            ".session-action-feedback",
            "@media (hover: none)",
        ):
            self.assertIn(expected, css)
        fixture = (Path(__file__).parent / "browser" / "session-list.html").read_text()
        self.assertIn("markDownBounds.width >= 12", fixture)
        self.assertIn("rgb(220, 252, 231)", fixture)
        self.assertIn("rgb(219, 234, 254)", fixture)
        self.assertIn("rgb(51, 65, 85)", fixture)

    def test_compact_view_toggle_and_session_cards(self):
        """The compact view for short, wide touch displays: a floating toggle,
        the default stats/session split, the shared session list with its New
        session button, and question-aware conversation workspace."""
        status, body, _ = self.get("/")
        self.assertEqual(status, 200)
        # The toggle floats at the bottom of the page in both views.
        self.assertIn('class="view-toggle" id="view-toggle"', body)
        self.assertIn("toggle-line-1", body)
        self.assertIn("toggle-line-2", body)
        # The main sections are grouped so compact mode can swap them out.
        self.assertIn('id="main-view"', body)
        self.assertIn('id="compact-view"', body)
        # The compact header left-aligns the status graph; by default System
        # stats occupy the left and Agents & Sessions the right. The separate
        # conversation/question workspace appears on demand.
        self.assertIn('id="status-blocks"', body)
        self.assertIn('aria-label="Fifteen recent session statuses:', body)
        header_start = body.index("<header>")
        header_end = body.index("</header>", header_start)
        self.assertLess(header_start, body.index('id="status-blocks"'))
        self.assertLess(body.index('id="status-blocks"'), header_end)
        self.assertIn('id="status-detail"', body)
        self.assertIn('id="status-detail-heading"', body)
        self.assertNotIn('id="compact-session-detail"', body)
        self.assertIn('id="compact-question-host"', body)
        self.assertIn('id="compact-question-navigation"', body)
        self.assertIn('id="compact-question-prev"', body)
        self.assertIn('id="compact-question-next"', body)
        self.assertIn('class="mobile-only mobile-workspace-header"', body)
        self.assertIn('id="mobile-nav-sessions"', body)
        self.assertIn('id="mobile-nav-usage"', body)
        self.assertIn('id="compact-agent-count"', body)
        self.assertIn('id="transcript-compact"', body)
        self.assertIn('id="transcript-close"', body)
        self.assertIn(">\u2039 Close</button>", body)
        self.assertIn('aria-label="Close conversation and return to overview"', body)
        self.assertIn(
            'class="compact-question-arrow transcript-header-action transcript-open-link"',
            body,
        )
        self.assertIn(
            'class="compact-question-arrow transcript-header-action transcript-compact-button"',
            body,
        )
        self.assertIn(
            'class="compact-question-arrow transcript-header-action transcript-close-button"',
            body,
        )
        self.assertNotIn(">Shrink</button>", body)
        self.assertIn('id="transcript-choice-controls"', body)
        self.assertIn('id="transcript-agent-toggle"', body)
        self.assertEqual(body.count('id="transcript-agent-toggle"'), 1)
        self.assertIn('id="transcript-agent-menu"', body)
        self.assertIn('id="transcript-agent-options"', body)
        self.assertIn('<span class="transcript-choice-kind">Agent</span>', body)
        self.assertEqual(
            body.count('<span class="transcript-choice-caret" aria-hidden="true">⌃</span>'),
            2,
        )
        self.assertNotIn('id="transcript-agent"', body)
        self.assertIn('id="transcript-model-toggle"', body)
        self.assertEqual(body.count('id="transcript-model-toggle"'), 1)
        self.assertIn('<span class="transcript-choice-kind">Model</span>', body)
        self.assertIn('id="transcript-model-default"', body)
        self.assertIn('id="transcript-model-search"', body)
        self.assertIn('id="transcript-activity-spinner"', body)
        self.assertIn('id="transcript-using-status"', body)
        self.assertIn('id="transcript-prompt"', body)
        self.assertIn('id="transcript-prompt-resize"', body)
        self.assertIn('role="slider" aria-label="Reply box height"', body)
        self.assertIn('class="transcript-prompt-resize-grip" aria-hidden="true"', body)
        self.assertNotIn('<button class="transcript-prompt-resize"', body)
        self.assertIn('aria-keyshortcuts="ArrowUp ArrowDown PageUp PageDown Home End"', body)
        self.assertLess(
            body.index('id="status-detail-heading"'),
            body.index('id="compact-transcript-navigation"'),
        )
        self.assertLess(
            body.index('class="transcript-composer"'),
            body.index('class="transcript-context-row"'),
        )
        self.assertLess(
            body.index('class="transcript-context-row"'),
            body.index('id="transcript-choice-controls"'),
        )
        self.assertLess(
            body.index('id="transcript-choice-controls"'),
            body.index('id="transcript-prompt-form"'),
        )
        self.assertNotIn('id="transcript-agent-status"', body)
        self.assertNotIn('id="transcript-compact-status"', body)
        self.assertIn('id="transcript-attachments"', body)
        self.assertIn("paste a screenshot", body)
        self.assertIn('class="transcript-input-row"', body)
        self.assertIn('id="transcript-send"', body)
        self.assertIn("M12 19V5", body)
        self.assertNotIn("Send ↵", body)
        self.assertIn('id="transcript-compose-status"', body)
        self.assertIn('title="Enter to send · Shift+Enter for a new line"', body)
        self.assertIn('aria-label="Send reply"', body)
        _, js, _ = self.get("/app.js")
        self.assertIn("function transcriptPromptHeightAfterDrag(", js)
        self.assertIn("function initializeTranscriptPromptResize()", js)
        self.assertIn('case "ArrowUp":', js)
        self.assertIn('case "ArrowDown":', js)
        self.assertIn('case "PageUp":', js)
        self.assertIn('case "PageDown":', js)
        self.assertIn('case "Home":', js)
        self.assertIn('case "End":', js)
        self.assertIn("initializeTranscriptPromptResize();\ntick();", js)
        # System card: hardware first, llama.cpp last, each its own section.
        self.assertIn('id="compact-hw"', body)
        self.assertIn('id="compact-today"', body)
        self.assertIn('id="compact-llm-section"', body)
        self.assertIn('id="compact-llm"', body)
        # The same Agents & Sessions list, scrollable in its card, with the
        # same New session entry point as the full dashboard.
        self.assertIn('id="compact-sessions"', body)
        self.assertIn("compact-sessions-list", body)
        self.assertIn('class="new-session-button" id="compact-new-session-button"', body)
        self.assertIn("The new session opens here with OpenCode's Plan agent.", body)
        self.assertIn("async function changeTranscriptAgent", js)
        self.assertIn("Agent changes use their configured model when available.", js)
        self.assertIn("function transcriptNoticeMessage", js)
        self.assertIn("function setTranscriptStatus", js)
        self.assertIn("TRANSCRIPT_STATUS_NOTICE_MS = 4000", js)
        self.assertIn('t.statusErrors[field] = error && message ? message : "";', js)
        self.assertIn("t.statusErrors.agentStatus || t.statusErrors.modelStatus", js)
        self.assertIn("clearTranscriptStatusTimers(transcript)", js)
        self.assertIn("function restoreTranscriptAgentModel", js)
        # The toggle swaps body classes and remembers the choice. One shared
        # workspace panel moves between the active view's grid, and the full
        # view keeps an open conversation across the switch.
        self.assertIn("VIEW_MODE_PREFERENCE_KEY", js)
        self.assertIn("function applyViewMode", js)
        self.assertIn('document.body.classList.toggle("compact-view", compactView)', js)
        self.assertIn("function mountWorkspacePanel", js)
        self.assertIn("grid.insertBefore(panel, grid.firstChild)", js)
        self.assertIn('id="workspace-panel"', body)
        self.assertIn('id="workspace-empty"', body)
        self.assertIn("No conversation open", body)
        self.assertIn('$("workspace-empty").hidden = !emptyActive;', js)
        self.assertIn(
            "const emptyActive = Boolean(!compactView && !questionActive && !transcript);",
            js,
        )
        self.assertIn("workspaceRestorePending", js)
        self.assertNotIn("if (!compactView && transcript) closeTranscript();", js)
        self.assertIn("function initializeViewToggle", js)
        self.assertIn('button.setAttribute("aria-pressed", String(compactView))', js)
        # The status graph is bounded to fifteen sessions and prioritizes
        # pending questions over the underlying session state.
        self.assertIn("STATUS_BLOCK_COUNT = 15", js)
        self.assertIn("function statusBlockClass", js)
        self.assertIn('return "question"', js)
        self.assertIn("function statusBlocksHtml", js)
        self.assertIn("function renderCompactBlocks", js)
        self.assertIn("function handleStatusBlockClick", js)
        self.assertIn('$("status-blocks").addEventListener("click", handleStatusBlockClick)', js)
        self.assertIn("openQuestion(note.session_id, note.form_id)", js)
        self.assertIn("markSessionViewed(sessionId)", js)
        self.assertIn("function updatePendingQuestionMap", js)
        self.assertIn("pendingQuestionBySession", js)
        self.assertIn("function handleCompactSessionSelectClick", js)
        self.assertIn("function openSessionFromList(sessionId)", js)
        self.assertIn("function isMobileCompact()", js)
        self.assertIn("function applyMobileRoute(route, focus = true)", js)
        self.assertIn("function openMobileRoute(route)", js)
        self.assertIn("function renderMobileSessions(list, rows, liveRows)", js)
        self.assertIn(
            'if (row && !row.deleted && row.status === "completed") markSessionViewed(sessionId)',
            js,
        )
        self.assertIn(
            "if (transcript && transcript.sessionId === sessionId) {\n"
            "    closeTranscript();\n"
            "    return;\n"
            "  }",
            js,
        )
        self.assertLess(
            js.index("if (transcript && transcript.sessionId === sessionId)"),
            js.index(
                "markSessionViewed(sessionId)",
                js.index("function openSessionFromList"),
            ),
        )
        self.assertIn(
            '$("transcript-close").addEventListener("click", closeTranscriptFromControl)',
            js,
        )
        self.assertIn("function closeTranscriptFromControl()", js)
        self.assertIn(
            '(compactView ? $("compact-sessions-title") : $("sessions-title")).focus();',
            js,
        )
        self.assertIn("function fetchTranscriptChoices(t)", js)
        self.assertIn("function refreshTranscriptChoices(t)", js)
        self.assertIn("function changeTranscriptAgent(agentId)", js)
        self.assertIn("function changeTranscriptModel(model)", js)
        self.assertIn("function renderTranscriptModelOptions(t)", js)
        self.assertIn("function renderTranscriptAgentOptions(t)", js)
        self.assertIn("function handleTranscriptAgentPickerKeydown(event)", js)
        self.assertIn("function handleTranscriptModelPickerKeydown(event)", js)
        self.assertIn('event.key === "ArrowDown"', js)
        self.assertIn('event.key === "Enter"', js)
        self.assertIn('currentAgentId: ""', js)
        self.assertIn("if (t.agentId === agentId) void refreshTranscriptChoices(t)", js)
        self.assertIn("function renderTranscriptActivity(t)", js)
        self.assertIn('row.status === "working"', js)
        self.assertIn("function transcriptQuestionMarkerHtml(t, note)", js)
        self.assertIn('closest(".transcript-question-marker")', js)
        self.assertIn("haystack.toLocaleLowerCase().includes(query)", js)
        self.assertIn("function sendTranscriptPrompt()", js)
        self.assertIn("function compactTranscriptContext(commandDraft = null)", js)
        self.assertIn('text.trim() === "/compact"', js)
        self.assertIn("files: attempt.files.map(({ data, mime, name })", js)
        self.assertIn("function pasteTranscriptImages(event)", js)
        self.assertIn("function transcriptModelBlocksImages(t)", js)
        self.assertIn('ref.providerID.toLocaleLowerCase() !== "enmaas"', js)
        self.assertIn('identity.includes("glm-5-3")', js)
        paste_start = js.index("async function pasteTranscriptImages(event)")
        paste_end = js.index("\nfunction openTranscript(", paste_start)
        paste_handler = js[paste_start:paste_end]
        self.assertIn("if (transcriptModelBlocksImages(t))", paste_handler)
        self.assertLess(
            paste_handler.index('textarea.setRangeText(clipboardText, start, end, "end")'),
            paste_handler.index("if (transcriptModelBlocksImages(t))"),
        )
        self.assertIn(
            "EnMaaS GLM 5.3 does not support images. Choose a vision-capable model",
            paste_handler,
        )
        self.assertIn("transcriptDrafts.set(t.sessionId", js)
        self.assertIn("TRANSCRIPT_IMAGE_BYTES_MAX = 5 * 1024 * 1024", js)
        self.assertIn("body: JSON.stringify({ id: attempt.id })", js)
        self.assertIn("id: model.id,", js)
        self.assertIn("providerID: model.providerID,", js)
        self.assertIn('...(typeof model.variant === "string"', js)
        self.assertIn('transcriptActionEndpoint(t.sessionId, "choices")', js)
        self.assertIn('event.key !== "Enter"', js)
        self.assertIn("event.shiftKey", js)
        self.assertIn("transcriptDraft(transcript)", js)
        # Both New session buttons open the shared picker dialog.
        self.assertIn('$("new-session-button"), $("compact-new-session-button")', js)
        # A pending question outranks the session's own status in both views.
        self.assertIn('? "Question"', js)
        self.assertIn('<span class="sdot" aria-hidden="true">?</span>', js)
        self.assertIn("function compactQuestionEntries", js)
        self.assertIn("compactSessionRows.map((row, index)", js)
        self.assertIn("function navigateCompactQuestion", js)
        self.assertIn("function renderQuestionPage", js)
        self.assertIn("activeQuestion.currentFieldIndex = currentIndex + 1", js)
        self.assertIn("const onLastPage = visibleGroups.length <= 1", js)
        self.assertIn("function setQuestionPresentation", js)
        self.assertIn("function renderSessionSelection", js)
        self.assertIn("renderSessionSelection();\n  renderCompactStatus();", js)
        self.assertIn("markSessionViewed(sessionId)", js)
        # Tool calls from an assistant turn collapse under one group, while
        # the live transcript follows new messages only if already at the end.
        self.assertIn("function transcriptToolGroupHtml(parts)", js)
        self.assertIn("function transcriptMessagesHtml(messages)", js)
        self.assertIn("function transcriptAssistantRunHtml(turn)", js)
        # Both user and assistant prose should be readable Markdown, with
        # common block constructs supported by the local transcript renderer.
        self.assertIn('`<div class="tmsg-content">${renderMarkdown(text)}${images}</div>`', js)
        self.assertIn("function renderMarkdownBlocks(lines)", js)
        self.assertIn("function renderMarkdownList(lines, start)", js)
        self.assertIn("function isMarkdownTable(lines, index)", js)
        self.assertIn('html = esc(text).replace(/\\n/g, " ")', js)
        self.assertIn('.replace(/~~(?=\\S)([\\s\\S]*?\\S)~~/g, "<del>$1</del>")', js)
        self.assertIn("function transcriptUsageHtml(messages)", js)
        self.assertIn("`${transcriptUsageHtml(messages)}</div>`", js)
        self.assertIn("function renderMarkdownInline(raw, spans = [])", js)
        self.assertIn("renderMarkdownInline(label, spans)", js)
        self.assertIn("function safeMarkdownHref(href)", js)
        self.assertIn('messages[index].type !== "user"', js)
        self.assertIn('return [{ type: "transcript-system", message }]', js)
        self.assertIn('const toolParts = parts.filter((part) => part && part.type === "tool")', js)
        self.assertIn('class="ttool-group"', js)
        self.assertIn("parts.map(transcriptToolHtml).join", js)
        self.assertIn("TRANSCRIPT_REFRESH_MS", js)
        self.assertIn("function mergeTranscriptMessages", js)
        self.assertIn("function refreshTranscript(t)", js)
        self.assertIn("TRANSCRIPT_FOLLOW_PX", js)
        self.assertIn('mode === "refresh" && !wasAtEnd', js)
        self.assertIn("body.scrollTop = previousTop;", js)
        self.assertIn("details[open][data-transcript-key]", js)
        self.assertIn("detail.open = openDetails.has(detail.dataset.transcriptKey)", js)
        self.assertIn("body.clientHeight <= 0", js)
        # The last actioned session is tracked and persisted.
        self.assertIn("LAST_ACTIONED_PREFERENCE_KEY", js)
        self.assertIn("function selectLastActioned", js)
        self.assertIn("function loadLastActioned", js)
        # The system card reuses the collapsed-card summaries and drops
        # llama.cpp entirely while it is unreachable.
        self.assertIn("function renderCompactSystem", js)
        self.assertIn("hardwareSummaryHtml(hw)", js)
        self.assertIn("todaySummaryHtml(today.today, today.month)", js)
        self.assertIn("llamaSummaryHtml(llm)", js)
        self.assertIn('$("compact-llm-section").hidden = !connected', js)
        # The compact sessions list mirrors the main one and flags questions.
        self.assertIn("compactEl.innerHTML = html", js)
        self.assertIn('" has-question"', js)
        _, css, _ = self.get("/style.css")
        # Transcript header actions share a single box height in the wide
        # layout, with the mobile touch-target override applying equally.
        self.assertIn(
            ".transcript-header-action {\n"
            "  box-sizing: border-box;\n"
            "  display: inline-flex;\n"
            "  align-items: center;\n"
            "  justify-content: center;\n"
            "  width: auto;\n"
            "  height: 36px;\n"
            "  min-height: 36px;",
            css,
        )
        self.assertIn("body.mobile-compact .compact-question-arrow,\n", css)
        # Compact mode swaps the views and becomes a fixed-height strip.
        self.assertIn("body.compact-view #main-view { display: none; }", css)
        self.assertIn("body.compact-view #compact-view { display: block; }", css)
        self.assertIn("body.compact-view { overflow: hidden; }", css)
        self.assertIn("grid-template-columns: repeat(15, minmax(0, 1fr));", css)
        self.assertIn(".status-block.working { background: var(--green);", css)
        self.assertIn(".status-block.completed { background: var(--blue);", css)
        self.assertIn(".status-block.viewed { background: var(--aged);", css)
        self.assertIn(".status-block.question { background: var(--amber);", css)
        self.assertIn(".status-block.failed { background: var(--red);", css)
        self.assertIn(".status-block.empty { background: transparent;", css)
        self.assertIn(".status-blocks {\n  display: none;", css)
        self.assertIn(
            "body.compact-view header .status-blocks {\n  display: grid;\n  flex: 0 1 360px;",
            css,
        )
        # The title is visually hidden in compact view but kept for screen
        # readers; the strip anchors the left edge while the header's
        # space-between keeps the controls on the right.
        self.assertIn("body.compact-view header {\n  position: relative;", css)
        self.assertIn(
            "body.compact-view header h1 {\n  position: absolute;\n  width: 1px;",
            css,
        )
        self.assertIn("clip-path: inset(50%);", css)
        self.assertIn("body.compact-view header .header-actions { flex: none;", css)
        # The compact sessions heading keeps the panel underline across the
        # row with the button right-aligned, like the full dashboard.
        self.assertIn(".compact-grid .sessions-panel-heading h2", css)
        self.assertIn("grid-template-columns: minmax(0, 1fr) minmax(0, 2fr);", css)
        self.assertIn(".compact-grid .compact-status-panel { display: none; }", css)
        self.assertIn(
            'body.mobile-compact [data-screen="workspace"] .compact-status-panel',
            css,
        )
        # Pending questions turn the status dot into an amber ? and the label
        # reads Question in session rows.
        self.assertIn(".sessions li.has-question .sdot {", css)
        self.assertIn(".sessions li.has-question .status {", css)
        # Compact rows open the inline transcript and omit the external
        # OpenCode launch hint.
        self.assertIn(".sessions .session-open-hint { display: none; }", css)
        # Session cards with pending questions keep their orange row tint.
        self.assertIn("#compact-sessions li.has-question", css)
        # The lists scroll inside their cards, and the toggle mirrors its state.
        self.assertIn(".compact-sessions-list", css)
        self.assertIn(".compact-detail {", css)
        self.assertIn(
            "body.compact-view:not(.mobile-compact).compact-question-active .compact-grid",
            css,
        )
        self.assertIn("grid-template-columns: minmax(0, 2fr) minmax(0, 1fr);", css)
        self.assertIn(
            "body.compact-view:not(.mobile-compact).compact-question-active .compact-system-panel",
            css,
        )
        self.assertIn(".question-field.question-page-inactive { display: none; }", css)
        self.assertIn('.view-toggle[aria-pressed="true"] .toggle-line-2', css)
        # Verify the dashboard's updated toggle affordance as well as the
        # transcript's compact layout and disclosure styling.
        self.assertIn(".view-toggle .toggle-line-2 { visibility: hidden; }", css)
        self.assertIn(
            '.view-toggle[aria-pressed="true"] .toggle-line-2 { visibility: visible; }',
            css,
        )
        self.assertIn(
            '.view-toggle[aria-pressed="true"] .toggle-line-1 { transform: none; }',
            css,
        )
        # The session action toast floats above the view toggle in their
        # shared bottom-right corner and above the phone navigation bar.
        self.assertIn("bottom: 66px", css)
        self.assertIn("body.mobile-compact .session-action-feedback", css)
        self.assertIn(
            "bottom: calc(56px + env(safe-area-inset-bottom));",
            css,
        )
        # The transcript reuses the two-thirds workspace and scrolls inside
        # the left pane.
        self.assertIn(
            "body.compact-view:not(.mobile-compact).compact-transcript-active .compact-grid",
            css,
        )
        self.assertIn(
            "body.compact-view:not(.mobile-compact).compact-transcript-active "
            ".compact-system-panel",
            css,
        )
        self.assertIn(
            "body.compact-transcript-active .compact-detail {\n"
            "  display: flex;\n"
            "  flex-direction: column;\n"
            "  overflow: visible;\n"
            "}",
            css,
        )
        self.assertIn("#compact-transcript-host", css)
        self.assertIn(".transcript-composer {", css)
        self.assertIn(".transcript-choice-controls {", css)
        self.assertIn(".transcript-choice-menu {", css)
        self.assertIn(".transcript-agent-toggle:hover:not(:disabled)", css)
        self.assertIn("bottom: calc(100% + 5px);", css)
        self.assertIn(".transcript-choice-menu.transcript-choice-menu-viewport", css)
        self.assertIn("position: fixed;", css)
        self.assertIn("overflow-y: auto;", css)
        _, js, _ = self.get("/app.js")
        self.assertIn("function transcriptChoiceMenuPosition(", js)
        self.assertIn("function positionTranscriptChoiceMenu(kind)", js)
        self.assertIn("repositionOpenTranscriptChoiceMenus", js)
        self.assertIn(".transcript-agent-option", css)
        self.assertIn(".transcript-model-option", css)
        self.assertIn(".transcript-context-row {", css)
        self.assertIn(".transcript-input-row {", css)
        self.assertIn(".transcript-prompt-field {", css)
        self.assertIn(".transcript-prompt-resize {", css)
        self.assertIn("left: 50%;", css)
        self.assertIn(".transcript-prompt-resize-grip {", css)
        self.assertIn("max-height: min(320px, max(58px, 40dvh));", css)
        self.assertIn("max-height: max(44px, 24dvh);", css)
        self.assertRegex(
            css,
            r"#transcript-prompt\s*\{[^}]*resize:\s*none;",
        )
        self.assertIn("touch-action: none;", css)
        self.assertIn(".transcript-spinner {", css)
        self.assertIn("@keyframes transcript-grid-pulse", css)
        self.assertIn(".transcript-attachment {", css)
        self.assertIn("@media (prefers-reduced-motion: reduce)", css)
        self.assertIn(".transcript-question-marker {", css)
        self.assertIn("#transcript-prompt {", css)
        self.assertIn("--font-prose,", css)
        self.assertIn("font-size: 1rem;\n  line-height: 1.65;\n  letter-spacing: normal;", css)
        self.assertIn(".transcript-send {", css)
        self.assertIn(".transcript-body {", css)
        self.assertIn(".tmsg-user .tmsg-content", css)
        self.assertIn(".tmsg-assistant .tmsg-content", css)
        self.assertIn(".ttool summary", css)
        self.assertIn(".ttool-group > summary", css)
        self.assertIn(".ttool-group-body", css)
        self.assertIn(".tcode", css)
        self.assertIn(".tmd-table-wrap", css)
        self.assertIn(".tmd-task input", css)
        self.assertIn("font-family: var(--font-prose);", css)
        self.assertIn("font-family: var(--font-mono);", css)
        self.assertIn(".tmsg-usage", css)
        browser_test = Path(__file__).parent / "browser" / "transcript-renderer.html"
        self.assertTrue(browser_test.exists())
        browser_test_source = browser_test.read_text()
        self.assertIn(
            "resize affordance is a centered horizontal drag bar",
            browser_test_source,
        )
        self.assertIn(
            "dragging the centered handle upward grows the reply box",
            browser_test_source,
        )
        self.assertIn("keyboard resize is limited to the configured maximum", browser_test_source)
        self.assertIn("keyboard resize is limited to the configured minimum", browser_test_source)
        self.assertIn("upward drag height is clamped at both limits", browser_test_source)
        self.assertIn("inline-code link label remains visible", browser_test_source)
        self.assertIn("model menu is clamped to the viewport", browser_test_source)
        self.assertIn("response usage aggregates available tokens and cost", browser_test_source)
        self.assertIn(
            "completed question prompts and answers appear in the conversation",
            browser_test_source,
        )
        self.assertIn("question and answer content remains escaped", browser_test_source)
        self.assertIn(
            "accepted reply clears the completed-compaction notice",
            browser_test_source,
        )
        _, js, _ = self.get("/app.js")
        send = js[
            js.index("async function sendTranscriptPrompt") : js.index(
                "async function compactTranscriptContext"
            )
        ]
        self.assertIn(
            "if (accepted) {\n        clearCompletedTranscriptCompactionNotice(current);",
            send,
        )

    def test_compact_session_selection_and_inline_question_flow(self):
        """Session rows and status squares open chat/questions in one tap,
        toggle an open conversation closed, mark completed sessions viewed
        consistently, and return answered questions to their own conversation."""
        _, js, _ = self.get("/app.js")
        select = js[
            js.index("function handleCompactSessionSelectClick") : js.index(
                "function handleStatusBlockClick"
            )
        ]
        self.assertIn("event.preventDefault();", select)
        self.assertIn("openSessionFromList(sessionId)", select)
        self.assertIn('openMobileRoute({ screen: "workspace"', select)

        session_open = js[
            js.index("function openSessionFromList") : js.index(
                "function handleCompactSessionSelectClick"
            )
        ]
        self.assertIn("openQuestion(note.session_id, note.form_id)", session_open)
        self.assertIn("selectLastActioned(sessionId)", session_open)
        self.assertIn('row.status === "completed"', session_open)
        self.assertIn("markSessionViewed(sessionId)", session_open)
        self.assertIn("openTranscript(sessionId)", session_open)

        question_open = js[
            js.index("async function openQuestion") : js.index("function setQuestionInteractive")
        ]
        self.assertIn("Keep any covered transcript mounted", question_open)
        self.assertNotIn("closeTranscript()", question_open)
        self.assertIn("activeQuestion = { sessionId, formId, inline: true };", question_open)
        self.assertIn("setQuestionPresentation(true);", question_open)

        status = js[
            js.index("function handleStatusBlockClick") : js.index(
                "/* ---------- compact view: session transcript"
            )
        ]
        self.assertIn("openSessionFromList(block.dataset.sessionId)", status)

        # Creating a session opens the new Plan-agent session in the shared
        # conversation workspace from either view.
        creation = js[
            js.index("async function createAndOpenSession") : js.index(
                "function initializeNewSession"
            )
        ]
        self.assertNotIn("window.open(", creation)
        self.assertIn("openSessionInCurrentView(payload.session_id, payload.open_url)", creation)

        submit = js[
            js.index("async function submitCurrentQuestion") : js.index(
                "async function submitQuestion"
            )
        ]
        self.assertIn("markQuestionAnsweredLocally(answeredId, answeredFormId)", submit)
        self.assertIn("openTranscript(answeredId)", submit)
        self.assertIn("void refreshTranscript(transcript)", submit)
        self.assertNotIn("openQuestion(nextQuestion.session_id, nextQuestion.form_id)", submit)
        self.assertIn("if (activeQuestion !== submittedQuestion) return", submit)

        answered = js[
            js.index("function updateQuestionStatusLocally") : js.index("function statusBlockClass")
        ]
        self.assertIn("form_status: formStatus", answered)
        self.assertIn("updatePendingQuestionMap(liveNotifications)", answered)
        close = js[js.index("function closeQuestion") : js.index("function processAttentionAlerts")]
        self.assertIn("if (returnToChat || mobileRoute.fromChat)", close)
        self.assertIn("else if (mobileRoute.fromSessions)", close)
        self.assertIn("window.history.back()", close)
        self.assertIn("mobileRoute.questionOrigin", close)
        route = js[js.index("function openMobileRoute") : js.index("function showMobileChat")]
        self.assertIn("fromSessions: Boolean(route.formId && fromSessions)", route)
        self.assertIn("questionOrigin: route.formId ? { ...mobileRoute }", route)

    def test_full_view_workspace_and_selection(self):
        """The full view opens sessions in the shared workspace: rows select
        directly, linked notifications close the drawer and highlight their
        session, and questions always present inline."""
        _, body, _ = self.get("/")
        # The stats cards stay above the workspace + sessions grid, and the
        # grid hosts the shared workspace panel as its first cell.
        self.assertLess(body.index('id="card-llm"'), body.index('id="main-cols"'))
        self.assertIn('id="sessions-panel"', body)
        _, js, _ = self.get("/app.js")
        # Full-view session rows open the conversation in the workspace;
        # modified clicks keep the OpenCode Web UI handoff via the row link.
        sessions_click = js[
            js.index('$("sessions").addEventListener("click"') : js.index(
                '$("notes").addEventListener("click"'
            )
        ]
        self.assertIn('closest(".session-card[data-session-id]")', sessions_click)
        self.assertIn(
            "if (event.button !== 0 || event.metaKey || event.ctrlKey || "
            + "event.shiftKey || event.altKey)",
            sessions_click,
        )
        self.assertIn("event.preventDefault();", sessions_click)
        self.assertIn("openSessionFromList(card.dataset.sessionId)", sessions_click)
        # Selecting a session highlights its row in either list.
        self.assertIn("function renderSessionSelection", js)
        self.assertIn('for (const list of [$("sessions"), $("compact-sessions")])', js)
        self.assertIn('item.classList.toggle(\n        "selected"', js)
        # Answering a question marks the session viewed.
        self.assertIn("markSessionViewed(answeredId);", js)
        # The last-viewed conversation reopens once in the full view.
        self.assertIn("workspaceRestorePending = Boolean(lastActioned && lastActioned.id);", js)
        self.assertIn("openTranscript(lastActioned.id);", js)

    def test_session_launches_use_shared_workspace(self):
        """App-launched sessions open the shared conversation workspace from
        either view; only explicit escape hatches hand off to OpenCode."""
        _, js, _ = self.get("/app.js")
        open_view = js[
            js.index("function openSessionInCurrentView") : js.index(
                "function showDesktopNotification"
            )
        ]
        self.assertIn("if (activeQuestion) closeQuestion(false, true)", open_view)
        self.assertIn("if (isMobileCompact())", open_view)
        self.assertIn(
            'openMobileRoute({ screen: "workspace", sessionId, openUrl })',
            open_view,
        )
        self.assertIn("selectLastActioned(sessionId)", open_view)
        self.assertIn('openTranscript(sessionId, openUrl || "")', open_view)
        self.assertNotIn('window.open(openUrl, "_blank", "noopener")', open_view)

        completion = js[
            js.index("function alertForCompletedSession") : js.index("function alertForQuestion")
        ]
        self.assertIn("openSessionInCurrentView(note.session_id, note.open_url)", completion)
        self.assertNotIn("advanceLastActioned", completion)

        shortcut = js[
            js.index("function openLatestActiveNotification") : js.index("function isTypingTarget")
        ]
        self.assertIn("openSessionInCurrentView(note.session_id, note.open_url)", shortcut)
        self.assertNotIn("advanceLastActioned", shortcut)

        create = js[
            js.index("async function createAndOpenSession") : js.index(
                "function initializeNewSession"
            )
        ]
        self.assertNotIn("window.open(", create)
        self.assertIn("openSessionInCurrentView(payload.session_id, payload.open_url)", create)

    def test_dashboard_started_note_uses_green_dot(self):
        """The "Dashboard started" system notification renders a green dot in
        both the live feed and the history view; other system notes stay dim."""
        _, js, _ = self.get("/app.js")
        self.assertIn('n.kind === "system" && n.text === "Dashboard started"', js)
        self.assertIn('started ? "started" : ""', js)
        self.assertIn("noteRowHtml(n, false)", js)
        _, css, _ = self.get("/style.css")
        self.assertIn(".notes li.system .icon { color: var(--dim); }", css)
        self.assertIn(".notes li.system.started .icon { color: var(--green); }", css)

    def test_open_latest_notification_shortcut(self):
        """The n shortcut opens the newest actionable notification, and the
        notifications drawer explains keyboard navigation without redundant
        Open latest or shortcut-toggle controls."""
        _, body, _ = self.get("/")
        self.assertNotIn('id="open-latest"', body)
        self.assertNotIn('id="open-latest-key"', body)
        self.assertNotIn('id="shortcut-toggle"', body)
        self.assertIn('<details class="shortcut-help">', body)
        self.assertIn(
            '<summary class="sound-control shortcut-help-trigger">Shortcuts</summary>',
            body,
        )
        self.assertIn("<kbd>n</kbd>", body)
        self.assertIn("<kbd>↑</kbd> <kbd>↓</kbd><br><kbd>←</kbd> <kbd>→</kbd>", body)
        self.assertIn("<kbd>Enter</kbd>", body)
        self.assertIn("<kbd>Space</kbd>", body)
        self.assertIn("Move between choices in the current question.", body)
        self.assertIn("Select a single choice or submit an answer.", body)
        self.assertIn('id="completion-sound"', body)
        self.assertIn("<span>Completion</span>", body)
        self.assertIn('id="notes-status"', body)
        self.assertIn('role="status"', body)
        _, js, _ = self.get("/app.js")
        # Selection runs over the live feed (up to 50 notes the server keeps),
        # newest-first — not over the 20 rendered rows.
        self.assertIn("liveNotifications = summary.notifications", js)
        self.assertIn("function latestActionableNote", js)
        self.assertIn('note.form_status === "pending"', js)
        self.assertIn('note.text === "Session completed"', js)
        self.assertIn("!note.viewed_ms", js)
        self.assertIn("!mutedCompletionKeys.has(completionNoteKey(note))", js)
        # Questions and completions reuse the exact row interactions.
        self.assertIn("openQuestion(note.session_id, note.form_id)", js)
        self.assertIn("markCompletionMuted(completionNoteKey(note))", js)
        self.assertIn("openSessionInCurrentView(note.session_id, note.open_url)", js)
        # Quiet fallbacks instead of acting on stale or missing data; the
        # full view shows the drawer so the spoken feedback is visible.
        self.assertIn("No active notifications", js)
        self.assertIn("Backend offline — notifications may be stale", js)
        self.assertIn("Connecting to the dashboard backend", js)
        self.assertIn("if (!compactView) setNotificationsDrawer(true);", js)
        # The key never fires while typing, holding modifiers, mid-IME, or
        # while an inline answer pane is active.
        self.assertIn("event.ctrlKey || event.altKey || event.metaKey", js)
        self.assertIn("event.repeat || event.isComposing", js)
        self.assertIn('"INPUT" || tag === "TEXTAREA" || tag === "SELECT"', js)
        self.assertIn('event.key.toLowerCase() !== "n"', js)
        self.assertIn("if (activeQuestion) return false; // never steal keys mid-answer", js)
        # Selection is independent of the alert/sound preferences.
        block = js[
            js.index("function openLatestActiveNotification") : js.index(
                "function setQuestionStatus"
            )
        ]
        for preference in ("alertsEnabled", "questionSoundEnabled", "completionSoundEnabled"):
            self.assertNotIn(preference, block)
        # The shortcut remains enabled without an on/off preference or UI.
        self.assertNotIn("notificationShortcutEnabled", js)
        self.assertNotIn("notification-shortcut-enabled", js)
        self.assertIn("initializeNotificationShortcut", js)
        _, css, _ = self.get("/style.css")
        self.assertIn(".shortcut-help-popover", css)
        self.assertIn(".shortcut-help-trigger", css)
        self.assertIn(".notes-status", css)
        self.assertIn(".notes-status:empty", css)

    def test_notification_bell_and_drawer(self):
        """The full view carries notifications in a header bell drawer: an
        attention count badge, a dismissible panel with sound controls, and
        rows that open their session's conversation with the drawer closed."""
        _, body, _ = self.get("/")
        # the bell and drawer live in the header, not the main grid
        header = body[body.index("<header>") : body.index("</header>")]
        self.assertIn('id="notifications-bell"', header)
        self.assertIn('id="bell-count"', header)
        self.assertIn('id="notifications-drawer"', header)
        self.assertIn('aria-controls="notifications-drawer"', header)
        # the drawer keeps the sound controls, shortcut help, feed, and pager
        drawer = body[
            body.index('id="notifications-drawer"') : body.index('<div class="session-control">')
        ]
        self.assertIn('id="question-sound"', drawer)
        self.assertIn('id="completion-sound"', drawer)
        self.assertIn('<details class="shortcut-help">', drawer)
        self.assertIn('id="notes-status"', drawer)
        self.assertIn('id="notes"', drawer)
        self.assertIn('id="notes-prev"', drawer)
        self.assertIn('id="notes-range"', drawer)
        self.assertIn('id="notes-next"', drawer)
        _, js, _ = self.get("/app.js")
        # the badge counts pending questions plus unattended completions
        self.assertIn("function actionableNoteCount", js)
        self.assertIn("isActionableQuestion(note) || isActionableCompletion(note)", js)
        self.assertIn("function updateBellCount", js)
        self.assertIn("badge.textContent = String(count);", js)
        self.assertIn("badge.hidden = count === 0;", js)
        self.assertIn("Notifications — ${count} need attention", js)
        # opening resets to the live page and reflects in aria state
        self.assertIn("function setNotificationsDrawer", js)
        self.assertIn("resetNotesToLivePage();", js)
        self.assertIn("drawer.hidden = !open;", js)
        self.assertIn('$("notifications-bell").setAttribute("aria-expanded", String(open));', js)
        self.assertIn("function closeNotificationsDrawer", js)
        self.assertIn("function initializeNotificationsDrawer", js)
        # the drawer closes on outside click, Escape, its close button, and
        # any row interaction that opens a session
        self.assertIn('$("notifications-drawer-close")', js)
        self.assertIn('event.target.closest("#notifications-control")', js)
        self.assertIn("closeNotificationsDrawer({ focus: false });", js)
        # linked rows open the conversation and highlight their session
        notes_click = js[
            js.index('$("notes").addEventListener("click"') : js.index(
                '$("notes").addEventListener("keydown"'
            )
        ]
        self.assertIn('closest("li[data-note-key]")', notes_click)
        self.assertIn("markCompletionMuted(completion.dataset.noteKey);", notes_click)
        self.assertIn('closest("li[data-view-session-id]")', notes_click)
        self.assertIn("markSessionViewed(linked.dataset.viewSessionId);", notes_click)
        self.assertIn("openSessionInCurrentView(linked.dataset.viewSessionId);", notes_click)
        self.assertIn("openQuestion(item.dataset.sessionId, item.dataset.formId);", notes_click)
        _, css, _ = self.get("/style.css")
        self.assertIn(".notifications-control { position: relative; }", css)
        self.assertIn("body.compact-view .notifications-control { display: none; }", css)
        self.assertIn(".notifications-bell", css)
        self.assertIn(".bell-count", css)
        self.assertIn(".notifications-drawer", css)
        self.assertIn(".notifications-drawer[hidden] { display: none; }", css)

    def test_systemd_make_install_and_remove_targets(self):
        root = Path(server.BASE_DIR)
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            unit_dir = temp / "systemd-user"
            log_path = temp / "systemctl.log"
            fake_systemctl = temp / "systemctl"
            bashrc = temp / ".bashrc"
            old_alias = "alias llstart='systemctl --user start llama-cpp-wsl.service'"
            new_alias = (
                "alias llstart='systemctl --user start "
                "llama-cpp-wsl.service llamacpp-dashboard.service'"
            )
            bashrc.write_text(f"# unrelated setting\n{old_alias}\n", encoding="utf-8")
            fake_systemctl.write_text(
                f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{log_path}'\n",
                encoding="utf-8",
            )
            fake_systemctl.chmod(0o755)
            env = os.environ.copy()
            make_executable = shutil.which("make")
            self.assertIsNotNone(make_executable)

            subprocess.run(  # noqa: S603 - invokes the repository's fixed Makefile
                [
                    make_executable,
                    "install",
                    f"SYSTEMD_USER_DIR={unit_dir}",
                    f"BASHRC={bashrc}",
                    f"SYSTEMCTL={fake_systemctl}",
                ],
                cwd=root,
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )

            unit_path = unit_dir / "llamacpp-dashboard.service"
            unit = unit_path.read_text(encoding="utf-8")
            self.assertIn(f"WorkingDirectory={root}", unit)
            self.assertIn(f"ExecStart=/usr/bin/python3 {root}/server.py", unit)
            install_calls = log_path.read_text(encoding="utf-8")
            self.assertIn("--user daemon-reload", install_calls)
            self.assertIn("--user enable --now llamacpp-dashboard.service", install_calls)
            self.assertIn(new_alias, bashrc.read_text(encoding="utf-8"))

            subprocess.run(  # noqa: S603 - invokes the repository's fixed Makefile
                [
                    make_executable,
                    "systemctl-remove",
                    f"SYSTEMD_USER_DIR={unit_dir}",
                    f"BASHRC={bashrc}",
                    f"SYSTEMCTL={fake_systemctl}",
                ],
                cwd=root,
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )

            self.assertFalse(unit_path.exists())
            remove_calls = log_path.read_text(encoding="utf-8")
            self.assertIn("--user disable --now llamacpp-dashboard.service", remove_calls)
            self.assertIn("--user reset-failed llamacpp-dashboard.service", remove_calls)
            self.assertIn(old_alias, bashrc.read_text(encoding="utf-8"))
            self.assertIn("# unrelated setting", bashrc.read_text(encoding="utf-8"))

    def test_favicon_svg(self):
        status, body, ctype = self.get("/favicon.svg")
        self.assertEqual(status, 200)
        self.assertTrue(ctype.startswith("image/svg+xml"))
        self.assertIn("<svg", body)

    def test_notification_icon(self):
        status, body, ctype = self.get("/notification-moose.svg")
        self.assertEqual(status, 200)
        self.assertTrue(ctype.startswith("image/svg+xml"))
        self.assertIn("Friendly AI moose", body)

    def test_question_notification_icon(self):
        status, body, ctype = self.get("/notification-beaver.svg")
        self.assertEqual(status, 200)
        self.assertTrue(ctype.startswith("image/svg+xml"))
        self.assertIn("Beaver asking a question", body)

    def test_favicon_no_content(self):
        status, body, _ = self.get("/favicon.ico")
        self.assertEqual(status, 204)
        self.assertEqual(body, "")

    def test_unknown_path_404(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get("/definitely-not-a-file")
        self.assertEqual(ctx.exception.code, 404)
        ctx.exception.close()

    def test_no_store_cache_header(self):
        request = urllib.request.Request(
            self.base + "/api/summary", headers={"Cookie": self.cookie}
        )
        with urllib.request.urlopen(request, timeout=5) as resp:
            self.assertEqual(resp.headers.get("Cache-Control"), "no-store")

    def test_systemd_targets_install_at_invocation_directory(self):
        repo = Path(server.BASE_DIR)
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            alternate_repo = temp / "alternate-checkout"
            alternate_repo.mkdir()
            shutil.copy2(repo / "Makefile", alternate_repo / "Makefile")
            shutil.copytree(repo / "systemd", alternate_repo / "systemd")
            (alternate_repo / "scripts").mkdir()
            shutil.copy2(repo / "scripts" / "llstart_alias.py", alternate_repo / "scripts")

            unit_dir = temp / "systemd-user"
            log_path = temp / "systemctl.log"
            fake_systemctl = temp / "systemctl"
            bashrc = temp / ".bashrc"
            old_alias = "alias llstart='systemctl --user start llama-cpp-wsl.service'"
            new_alias = (
                "alias llstart='systemctl --user start "
                "llama-cpp-wsl.service llamacpp-dashboard.service'"
            )
            bashrc.write_text(f"# unrelated setting\n{old_alias}\n", encoding="utf-8")
            fake_systemctl.write_text(
                f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{log_path}'\n",
                encoding="utf-8",
            )
            fake_systemctl.chmod(0o755)
            make_executable = shutil.which("make")
            self.assertIsNotNone(make_executable)

            def run_make(cwd, target):
                subprocess.run(  # noqa: S603 - invokes the repository's fixed Makefile
                    [
                        make_executable,
                        target,
                        f"SYSTEMD_USER_DIR={unit_dir}",
                        f"BASHRC={bashrc}",
                        f"SYSTEMCTL={fake_systemctl}",
                    ],
                    cwd=cwd,
                    env=os.environ.copy(),
                    check=True,
                    capture_output=True,
                    text=True,
                )

            unit_path = unit_dir / "llamacpp-dashboard.service"
            run_make(repo, "install")
            unit = unit_path.read_text(encoding="utf-8")
            self.assertIn(f"WorkingDirectory={repo}", unit)
            self.assertIn(f"ExecStart=/usr/bin/python3 {repo}/server.py", unit)
            self.assertIn("EnvironmentFile=-%h/.config/llamacpp-dashboard/env", unit)
            self.assertIn(new_alias, bashrc.read_text(encoding="utf-8"))

            run_make(alternate_repo, "install")
            unit = unit_path.read_text(encoding="utf-8")
            self.assertIn(f"WorkingDirectory={alternate_repo}", unit)
            self.assertIn(f"ExecStart=/usr/bin/python3 {alternate_repo}/server.py", unit)

            for target in ("start", "stop", "restart", "status"):
                run_make(alternate_repo, target)
            calls = log_path.read_text(encoding="utf-8")
            for operation in ("start", "stop", "restart", "status"):
                self.assertIn(f"--user {operation} llamacpp-dashboard.service", calls)

            run_make(alternate_repo, "uninstall")
            self.assertFalse(unit_path.exists())
            self.assertIn("--user disable --now llamacpp-dashboard.service", log_path.read_text())
            self.assertIn(old_alias, bashrc.read_text(encoding="utf-8"))
            self.assertIn("# unrelated setting", bashrc.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------
# HTTPS (TLS) tests
# --------------------------------------------------------------------------


class TestHttps(unittest.TestCase):
    """Default HTTPS, configured certificates, fail-fast behavior, and cookies.

    The fixtures are a throwaway self-signed pair (CN=localhost, SANs for
    localhost/127.0.0.1/::1, valid to 2036) checked into tests/fixtures; the
    server never checks expiry and the test client does not verify it, so the
    fixtures keep working indefinitely.
    """

    FIXTURES = Path(__file__).resolve().parent / "fixtures"
    CERT = FIXTURES / "tls_cert.pem"
    KEY = FIXTURES / "tls_key.pem"

    def test_default_generates_and_reuses_a_private_certificate_pair(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"DASH_TLS_DIR": tmp}
            first_context = server.load_tls_context(env)
            cert = Path(tmp) / "dashboard-cert.pem"
            key = Path(tmp) / "dashboard-key.pem"
            cert_bytes = cert.read_bytes()
            key_bytes = key.read_bytes()

            self.assertIsNotNone(first_context)
            self.assertEqual(cert.stat().st_mode & 0o777, 0o644)
            self.assertEqual(key.stat().st_mode & 0o777, 0o600)
            self.assertEqual(Path(tmp).stat().st_mode & 0o777, 0o700)
            key.chmod(0o644)
            with patch("server.shutil.which", return_value=None):
                self.assertIsNotNone(server.load_tls_context(env))
            self.assertEqual(cert.read_bytes(), cert_bytes)
            self.assertEqual(key.read_bytes(), key_bytes)
            self.assertEqual(key.stat().st_mode & 0o777, 0o600)

    def test_generated_certificate_includes_configured_network_identities(self):
        sans = server._tls_subject_alt_names(
            {"DASH_TLS_HOSTNAMES": "dashboard.example.test", "DASH_TLS_IPS": "192.0.2.44"}
        )
        self.assertIn("DNS:dashboard.example.test", sans)
        self.assertIn("IP:192.0.2.44", sans)
        self.assertIn("DNS:localhost", sans)

    def test_generated_certificate_rejects_invalid_network_identities(self):
        with self.assertRaises(server.TlsConfigError):
            server._tls_subject_alt_names({"DASH_TLS_HOSTNAMES": "bad_name"})
        with self.assertRaises(server.TlsConfigError):
            server._tls_subject_alt_names({"DASH_TLS_IPS": "not-an-ip"})
        with self.assertRaises(server.TlsConfigError):
            server._tls_subject_alt_names({"DASH_TLS_IPS": "fe80::1%eth0"})

    def test_default_https_requires_openssl_when_no_certificate_is_configured(self):
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch("server.shutil.which", return_value=None))
            stack.enter_context(
                self.assertRaisesRegex(server.TlsConfigError, "OpenSSL is required")
            )
            server.load_tls_context({})

    def test_generated_certificate_is_trusted_for_loopback_https(self):
        with tempfile.TemporaryDirectory() as tmp:
            cert = Path(tmp) / "dashboard-cert.pem"
            context = server.load_tls_context({"DASH_TLS_DIR": tmp})
            httpd = server.make_server(
                "127.0.0.1", 0, server.make_handler(server.State()), tls_context=context
            )
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                client = ssl.create_default_context(cafile=str(cert))
                with urllib.request.urlopen(
                    f"https://127.0.0.1:{httpd.server_address[1]}/api/auth/status",
                    context=client,
                    timeout=5,
                ) as resp:
                    self.assertEqual(resp.status, 200)
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=5)

    def test_both_variables_required(self):
        with self.assertRaises(server.TlsConfigError) as ctx:
            server.load_tls_context({"DASH_TLS_CERT": str(self.CERT)})
        self.assertIn("DASH_TLS_KEY", str(ctx.exception))
        with self.assertRaises(server.TlsConfigError) as ctx:
            server.load_tls_context({"DASH_TLS_KEY": str(self.KEY)})
        self.assertIn("DASH_TLS_CERT", str(ctx.exception))

    def test_missing_file_fails_fast(self):
        with self.assertRaises(server.TlsConfigError) as ctx:
            server.load_tls_context(
                {"DASH_TLS_CERT": str(self.FIXTURES / "missing.pem"), "DASH_TLS_KEY": str(self.KEY)}
            )
        self.assertIn("does not exist", str(ctx.exception))

    def test_unparsable_key_fails_fast(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.pem"
            bad.write_text("not a PEM file", encoding="utf-8")
            with self.assertRaises(server.TlsConfigError):
                server.load_tls_context({"DASH_TLS_CERT": str(bad), "DASH_TLS_KEY": str(bad)})

    def test_main_refuses_to_start_without_falling_back(self):
        # A broken TLS configuration must abort startup with a clear message
        # (exit 2) — never silently serve plain HTTP.
        env = dict(
            os.environ,
            DASH_TLS_CERT=str(self.FIXTURES / "missing.pem"),
            DASH_TLS_KEY=str(self.FIXTURES / "missing-key.pem"),
        )
        proc = subprocess.run(  # noqa: S603 — fixed argv: this checkout's server.py
            [sys.executable, str(Path(server.__file__).resolve())],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("TLS certificate does not exist", proc.stdout + proc.stderr)

    def test_https_end_to_end(self):
        context = server.load_tls_context(
            {"DASH_TLS_CERT": str(self.CERT), "DASH_TLS_KEY": str(self.KEY)}
        )
        self.assertIsNotNone(context)
        httpd = server.make_server(
            "127.0.0.1", 0, server.make_handler(server.State()), tls_context=context
        )
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            # Fixture cert is self-signed: verify encryption, not identity.
            client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            client.check_hostname = False
            client.verify_mode = ssl.CERT_NONE
            opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=client))
            # The password gate guards /api/summary and friends, so the
            # end-to-end transport check probes the public status endpoint.
            with opener.open(f"https://127.0.0.1:{port}/api/auth/status", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                payload = json.loads(resp.read())
            for key in ("configured", "authenticated", "locked", "session_seconds"):
                self.assertIn(key, payload)
            setup_request = urllib.request.Request(
                f"https://127.0.0.1:{port}/api/auth/setup",
                data=json.dumps({"password": "test-dashboard-password"}).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Origin": f"https://127.0.0.1:{port}",
                },
                method="POST",
            )
            with opener.open(setup_request, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                session_cookie = resp.headers.get("Set-Cookie", "")
            self.assertIn("Secure", session_cookie)
            self.assertIn("HttpOnly", session_cookie)

            token = session_cookie.split("dashboard_session=", 1)[1].split(";", 1)[0]
            logout_request = urllib.request.Request(
                f"https://127.0.0.1:{port}/api/auth/logout",
                data=b"{}",
                headers={
                    "Content-Type": "application/json",
                    "Cookie": f"dashboard_session={token}",
                    "Origin": f"https://127.0.0.1:{port}",
                },
                method="POST",
            )
            with opener.open(logout_request, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                cleared_cookie = resp.headers.get("Set-Cookie", "")
            self.assertIn("Secure", cleared_cookie)
            self.assertIn("Max-Age=0", cleared_cookie)
            # The TLS listener replaces the HTTP one: plain HTTP must not work.
            with self.assertRaises(OSError):
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/auth/status", timeout=5)
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)

    def test_listener_can_bind_all_interfaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            context = server.load_tls_context({"DASH_TLS_DIR": tmp})
            httpd = server.make_server(
                "0.0.0.0",  # noqa: S104 — intentional listener test
                0,
                server.make_handler(server.State()),
                tls_context=context,
            )
            try:
                self.assertEqual(httpd.server_address[0], "0.0.0.0")  # noqa: S104
            finally:
                httpd.server_close()


# --------------------------------------------------------------------------
# Password gate tests
# --------------------------------------------------------------------------


class TestAuthGate(unittest.TestCase):
    """First-run setup, 8-hour sessions, and the five-strike lockout.

    The class server starts with a password already configured (test order
    then never matters); tests that need virgin state — first-run setup,
    the lockout, the restart story — spin isolated servers of their own.
    """

    PASSWORD = DASH_PASSWORD

    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        cls.store = store.DashboardStore(Path(cls.directory.name) / "dashboard.db")
        cls.addClassCleanup(cls.store.close)
        cls.state = server.State()
        cls.auth = server.AuthManager(
            cls.store,
            session_seconds=3600,  # 1h: shorter than the 8h default, same mechanics
            pbkdf2_iterations=1_000,
        )
        cls.auth.set_password(cls.PASSWORD)
        cls.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), server.make_handler(cls.state, cls.store, cls.auth)
        )
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)

    # -- helpers ----------------------------------------------------------

    def start_isolated(self, credential_store=None, with_password=False):
        """A dedicated dashboard server; returns (base, auth)."""

        def shutdown(httpd, thread):
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)

        auth = server.AuthManager(
            credential_store,
            session_seconds=3600,
            pbkdf2_iterations=1_000,
        )
        if with_password:
            auth.set_password(self.PASSWORD)
        httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), server.make_handler(server.State(), credential_store, auth)
        )
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(shutdown, httpd, thread)
        return base, auth

    @staticmethod
    def request(base, path, payload=None, cookie=None, origin=None, method=None):
        """(status, json body, Set-Cookie) for a GET or a JSON POST."""
        headers = {}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        if cookie:
            headers["Cookie"] = cookie
        if origin:
            headers["Origin"] = origin
        if method is None:
            method = "POST" if data is not None else "GET"
        request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                status = response.status
                raw = response.read()
                set_cookie = response.headers.get("Set-Cookie", "")
        except urllib.error.HTTPError as exc:
            status = exc.code
            raw = exc.read() or b""
            set_cookie = exc.headers.get("Set-Cookie", "")
            exc.close()
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            body = {"raw": raw.decode("utf-8", "replace")}
        return status, body, set_cookie

    @staticmethod
    def redirect_target(base, path):
        """(status, Location) for a request whose 303 must not be followed."""
        try:
            NO_REDIRECT_OPENER.open(base + path, timeout=5)
            return None, None
        except urllib.error.HTTPError as exc:
            target = exc.headers.get("Location", "") if exc.code // 100 == 3 else None
            exc.close()
            return exc.code, target

    @staticmethod
    def cookie_from(set_cookie):
        match = re.search(r"dashboard_session=([^;]+)", set_cookie)
        assert match, f"no session cookie in {set_cookie!r}"
        return f"dashboard_session={match.group(1)}"

    # -- gate coverage ----------------------------------------------------

    def test_unauthenticated_requests_stay_outside(self):
        """Everything but the gate page and its assets needs a session."""
        status, body, _ = self.request(self.base, "/api/auth/status")
        self.assertEqual(status, 200)
        self.assertTrue(body["configured"])
        self.assertFalse(body["authenticated"])
        self.assertFalse(body["locked"])
        # the data APIs answer 401 without a session cookie
        for path in ("/api/summary", "/api/history/sessions", "/api/costs"):
            status, _, _ = self.request(self.base, path)
            self.assertEqual(status, 401, path)
        # so does the form proxy, GET or POST
        status, _, _ = self.request(
            self.base, "/api/opencode/session/ses_x/form/frm_x/reply", payload={}
        )
        self.assertEqual(status, 401)
        # the dashboard script bounces back to the sign-in page
        status, target = self.redirect_target(self.base, "/app.js")
        self.assertEqual(status, 303)
        self.assertEqual(target, "/")
        # while the gate itself stays reachable so it can render
        for path, fragment in (
            ("/", "auth-gate"),
            ("/style.css", ".auth-gate"),
            ("/auth.js", "/api/auth/status"),
            ("/favicon.svg", "svg"),
        ):
            request = urllib.request.Request(self.base + path)
            with urllib.request.urlopen(request, timeout=5) as response:
                self.assertEqual(response.status, 200, path)
                self.assertIn(fragment.encode(), response.read())

    def test_first_run_setup_flow(self):
        """Fresh install: setup screen state, weak refusal, hash-only storage."""
        with tempfile.TemporaryDirectory() as temp_dir:
            fresh_store = store.DashboardStore(Path(temp_dir) / "dashboard.db")
            self.addCleanup(fresh_store.close)
            base, _ = self.start_isolated(credential_store=fresh_store)
            # status reports the first-run state the setup screen keys on
            status, body, _ = self.request(base, "/api/auth/status")
            self.assertEqual(status, 200)
            self.assertFalse(body["configured"])
            self.assertFalse(body["authenticated"])
            # sign-in before setup is a 409, not a password check
            status, _, _ = self.request(base, "/api/auth/login", {"password": self.PASSWORD})
            self.assertEqual(status, 409)
            # a too-short password is refused
            status, body, _ = self.request(base, "/api/auth/setup", {"password": "short"})
            self.assertEqual(status, 400)
            # the real setup signs the browser straight in
            status, body, set_cookie = self.request(
                base, "/api/auth/setup", {"password": self.PASSWORD}
            )
            self.assertEqual(status, 200)
            self.assertTrue(body["ok"])
            self.assertTrue(body["configured"])
            self.assertGreater(body["expires_in_s"], 0)
            self.assertLessEqual(body["expires_in_s"], 3600)
            cookie = self.cookie_from(set_cookie)
            status, body, _ = self.request(base, "/api/auth/status", cookie=cookie)
            self.assertTrue(body["authenticated"])
            # the stored credential is a salted one-way hash, never the password
            record = fresh_store.get_auth_credential()
            self.assertEqual(set(record), {"hash", "salt", "iterations", "set_ms"})
            self.assertNotIn(self.PASSWORD, json.dumps(record))
            # setup is first-run only: a second attempt is refused
            status, _, _ = self.request(
                base, "/api/auth/setup", {"password": "another-password-123"}, cookie=cookie
            )
            self.assertEqual(status, 409)
            self.assertEqual(fresh_store.get_auth_credential(), record)

    def test_concurrent_first_run_setup_only_accepts_one_password(self):
        """Separate handlers sharing a database cannot replace a setup winner."""
        with tempfile.TemporaryDirectory() as temp_dir:
            shared_store = store.DashboardStore(Path(temp_dir) / "dashboard.db")
            self.addCleanup(shared_store.close)
            auth_managers = [
                server.AuthManager(shared_store, pbkdf2_iterations=1_000) for _ in range(2)
            ]
            servers = []

            def shutdown(httpd, thread):
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=5)

            for auth in auth_managers:
                httpd = ThreadingHTTPServer(
                    ("127.0.0.1", 0), server.make_handler(server.State(), shared_store, auth)
                )
                thread = threading.Thread(target=httpd.serve_forever, daemon=True)
                thread.start()
                self.addCleanup(shutdown, httpd, thread)
                servers.append(f"http://127.0.0.1:{httpd.server_address[1]}")

            barrier = threading.Barrier(2)

            def setup(base, password):
                barrier.wait(timeout=5)
                return self.request(base, "/api/auth/setup", {"password": password})

            passwords = ("first-password-123", "second-password-456")
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                futures = [
                    pool.submit(setup, base, password)
                    for base, password in zip(servers, passwords, strict=True)
                ]
                results = [future.result(timeout=10) for future in futures]

            self.assertEqual(sorted(result[0] for result in results), [200, 409])
            self.assertIsNotNone(shared_store.get_auth_credential())
            verifier = server.AuthManager(shared_store, pbkdf2_iterations=1_000)
            self.assertEqual(sum(verifier.verify_password(password) for password in passwords), 1)

    def test_setup_does_not_replace_corrupt_stored_credential(self):
        """A corrupt credential row fails closed instead of being overwritten."""
        with tempfile.TemporaryDirectory() as temp_dir:
            corrupt_store = store.DashboardStore(Path(temp_dir) / "dashboard.db")
            self.addCleanup(corrupt_store.close)
            with corrupt_store.lock, corrupt_store._conn:
                corrupt_store._conn.execute(
                    "INSERT INTO meta(key, value) VALUES(?, ?)",
                    (corrupt_store.AUTH_CREDENTIAL_KEY, "not valid json"),
                )
            base, _ = self.start_isolated(credential_store=corrupt_store)
            status, _, _ = self.request(
                base, "/api/auth/setup", {"password": "attempted-password-123"}
            )
            self.assertEqual(status, 500)
            with corrupt_store.lock:
                row = corrupt_store._conn.execute(
                    "SELECT value FROM meta WHERE key = ?",
                    (corrupt_store.AUTH_CREDENTIAL_KEY,),
                ).fetchone()
            self.assertEqual(row["value"], "not valid json")

    def test_logout_and_login_cycle(self):
        cookie = http_sign_in(self.base, self.PASSWORD)
        status, body, _ = self.request(self.base, "/api/auth/logout", payload={}, cookie=cookie)
        self.assertEqual(status, 200)
        # the ended session no longer opens the APIs
        status, _, _ = self.request(self.base, "/api/summary", cookie=cookie)
        self.assertEqual(status, 401)
        # a wrong password is refused with the remaining-attempts warning
        self.auth.reset_failures()
        status, body, _ = self.request(
            self.base, "/api/auth/login", {"password": "totally-wrong-pass"}
        )
        self.assertEqual(status, 401)
        self.assertEqual(body["attempts_left"], 4)
        # the right password signs in again and clears the failure count
        status, body, set_cookie = self.request(
            self.base, "/api/auth/login", {"password": self.PASSWORD}
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertLessEqual(body["expires_in_s"], 3600)
        cookie = self.cookie_from(set_cookie)
        status, _, _ = self.request(self.base, "/api/summary", cookie=cookie)
        self.assertEqual(status, 200)
        # a wrong attempt after success reads four left again
        status, body, _ = self.request(
            self.base, "/api/auth/login", {"password": "totally-wrong-pass"}
        )
        self.assertEqual(status, 401)
        self.assertEqual(body["attempts_left"], 4)
        # restore a clean signed-in state for the tests that follow
        http_sign_in(self.base, self.PASSWORD)
        self.auth.reset_failures()

    def test_malformed_login_attempts_do_not_count(self):
        self.auth.reset_failures()
        # a non-string password and a non-JSON body are refused as 400s
        status, _, _ = self.request(self.base, "/api/auth/login", {"password": 12345678})
        self.assertEqual(status, 400)
        request = urllib.request.Request(
            self.base + "/api/auth/login",
            data=b"this is not json",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(ctx.exception.code, 400)
        ctx.exception.close()
        # neither spent one of the five strikes
        status, body, _ = self.request(
            self.base, "/api/auth/login", {"password": "totally-wrong-pass"}
        )
        self.assertEqual(status, 401)
        self.assertEqual(body["attempts_left"], 4)
        self.auth.reset_failures()

    def test_cross_site_posts_are_refused(self):
        # a foreign Origin is rejected outright, even with the right password
        status, _, _ = self.request(
            self.base,
            "/api/auth/login",
            {"password": self.PASSWORD},
            origin="http://attacker.example",
        )
        self.assertEqual(status, 403)
        # the session-gated OpenCode proxy routes refuse it as well
        cookie = http_sign_in(self.base, self.PASSWORD)
        status, _, _ = self.request(
            self.base,
            "/api/opencode/session/ses_x/viewed",
            payload={},
            cookie=cookie,
            origin="http://attacker.example",
        )
        self.assertEqual(status, 403)
        self.auth.reset_failures()

    def test_five_failures_lock_everything_until_restart(self):
        base, _ = self.start_isolated(with_password=True)
        cookie = http_sign_in(base, self.PASSWORD)
        status, _, _ = self.request(base, "/api/summary", cookie=cookie)
        self.assertEqual(status, 200)
        # four wrong passwords warn; the fifth locks
        for expected_left in (4, 3, 2, 1):
            status, body, _ = self.request(
                base, "/api/auth/login", {"password": "wrong-password-x"}
            )
            self.assertEqual(status, 401)
            self.assertEqual(body["attempts_left"], expected_left)
        status, body, _ = self.request(base, "/api/auth/login", {"password": "wrong-password-x"})
        self.assertEqual(status, 423)
        self.assertTrue(body["locked"])
        # even the right password cannot unlock it, and live sessions died
        status, _, _ = self.request(base, "/api/auth/login", {"password": self.PASSWORD})
        self.assertEqual(status, 423)
        status, _, _ = self.request(base, "/api/summary", cookie=cookie)
        self.assertEqual(status, 423)
        # the status endpoint reports the lock to the sign-in page
        status, body, _ = self.request(base, "/api/auth/status")
        self.assertEqual(status, 200)
        self.assertTrue(body["locked"])
        self.assertFalse(body["authenticated"])
        # the gate page itself keeps serving so the locked message renders
        status, _, _ = self.request(base, "/style.css")
        self.assertEqual(status, 200)
        status, _ = self.redirect_target(base, "/app.js")
        self.assertEqual(status, 303)

    def test_restart_clears_lockout_keeps_password_ends_sessions(self):
        """A fresh AuthManager over the same store is a software restart."""
        with tempfile.TemporaryDirectory() as temp_dir:
            shared_store = store.DashboardStore(Path(temp_dir) / "dashboard.db")
            self.addCleanup(shared_store.close)
            # instance 1 gets locked out through five wrong passwords
            base1, _ = self.start_isolated(credential_store=shared_store, with_password=True)
            for _ in range(5):
                self.request(base1, "/api/auth/login", {"password": "wrong-password-x"})
            # instance 2 boots on the same database: the lock died with the
            # restart, but the stored password hash survived it
            auth2 = server.AuthManager(shared_store, session_seconds=3600, pbkdf2_iterations=1_000)
            self.assertFalse(auth2.locked)
            self.assertTrue(auth2.is_configured())
            base2, _ = self.start_isolated(credential_store=shared_store)
            cookie2 = http_sign_in(base2, self.PASSWORD)
            status, body, _ = self.request(base2, "/api/summary", cookie=cookie2)
            self.assertEqual(status, 200)
            self.assertGreater(body["session"]["expires_ms"], 0)
            # the restarted registry starts empty: instance 3 does not know
            # instance 2's session, so a restart also ends open sessions
            base3, _ = self.start_isolated(credential_store=shared_store)
            status, _, _ = self.request(base3, "/api/summary", cookie=cookie2)
            self.assertEqual(status, 401)

    def test_forget_password_recovery(self):
        """Deleting the stored hash returns the dashboard to first-run setup."""
        with tempfile.TemporaryDirectory() as temp_dir:
            fresh = store.DashboardStore(Path(temp_dir) / "dashboard.db")
            self.addCleanup(fresh.close)
            self.assertTrue(fresh.set_auth_credential({"hash": "x", "salt": "y", "iterations": 5}))
            recovered = server.AuthManager(fresh, pbkdf2_iterations=1_000)
            self.assertTrue(recovered.is_configured())
            self.assertTrue(fresh.clear_auth_credential())
            recovered = server.AuthManager(fresh, pbkdf2_iterations=1_000)
            self.assertFalse(recovered.is_configured())  # back to first-run setup

    def test_cli_reset_clears_stored_password(self):
        """`make reset-password` clears the hash from the command line."""
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "dashboard.db"
            fresh = store.DashboardStore(db_path)
            fresh.set_auth_credential({"hash": "x", "salt": "y", "iterations": 5})
            fresh.close()
            script = Path(server.BASE_DIR) / "scripts" / "reset_password.py"
            result = subprocess.run(  # noqa: S603 — fixed argv: this checkout's reset script
                [sys.executable, str(script), "--db", str(db_path), "--yes"],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Password cleared", result.stdout)
            self.assertIn("Restart the dashboard", result.stdout)
            # the stored row is gone: a restart returns the dashboard to setup
            reopened = store.DashboardStore(db_path)
            self.addCleanup(reopened.close)
            self.assertIsNone(reopened.get_auth_credential())
            # idempotent: nothing stored reads as already-reset
            result = subprocess.run(  # noqa: S603 — fixed argv: this checkout's reset script
                [sys.executable, str(script), "--db", str(db_path), "--yes"],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("No password is stored", result.stdout)

    def test_cli_reset_refuses_without_confirmation(self):
        """Without --yes, a non-tty run must refuse and change nothing."""
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "dashboard.db"
            fresh = store.DashboardStore(db_path)
            fresh.set_auth_credential({"hash": "x", "salt": "y", "iterations": 5})
            fresh.close()
            script = Path(server.BASE_DIR) / "scripts" / "reset_password.py"
            result = subprocess.run(  # noqa: S603 — fixed argv: this checkout's reset script
                [sys.executable, str(script), "--db", str(db_path)],
                check=False,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("pass --yes", result.stdout)
            reopened = store.DashboardStore(db_path)
            self.addCleanup(reopened.close)
            self.assertIsNotNone(reopened.get_auth_credential())


if __name__ == "__main__":
    unittest.main()
