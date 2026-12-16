"""Tests for ``operator_api.adoption`` and its host-side summary:
content-free per-person usage counts, kinds and times, real ``PeopleExclusion`` fail-closed
checks, and automatic route recording without logging warm/service/view-as reads."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from integrations.people_exclusion import PeopleExclusion
from operator_api import adoption as ad
from operator_api.app import create_app
from operator_api.auth import DevAuth, fixture_identity
from operator_api.mock import MockBackend


EXCLUDED_OID = "11111111-1111-1111-1111-111111111111"


def _real_guard(*, unavailable: bool = False) -> PeopleExclusion:
    if unavailable:
        return PeopleExclusion(unavailable="excluded_people_oids_absent")
    guard = PeopleExclusion([EXCLUDED_OID])
    guard.attach_directory([
        (EXCLUDED_OID, "excluded@petra.local", []),
        ("22222222-2222-2222-2222-222222222222", "alice@petra.local", []),
        ("33333333-3333-3333-3333-333333333333", "owner@petra.local", []),
    ])
    return guard


class AdoptionStoreTests(unittest.TestCase):
    def test_records_only_allowed_kinds_and_targets_and_no_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "adoption" / "adoption.sqlite"
            log = ad.AdoptionLog(db, guard=_real_guard())
            now = datetime(2026, 12, 7, 19, 30, 0, tzinfo=timezone.utc)   # 2:30 PM ET
            self.assertTrue(log.record("staff:alice", "page_open", "home", reader_name="Alice", at=now))
            self.assertTrue(log.record("staff:alice", "page_open", "insights", reader_name="Alice", at=now))
            self.assertTrue(log.record("staff:alice", "question_asked", "ask", reader_name="Alice", at=now))
            self.assertTrue(log.record("staff:alice", "answer_saved", "save_answer", reader_name="Alice", at=now))
            self.assertTrue(log.record("staff:alice", "answer_used", "action_sent", reader_name="Alice", at=now))
            self.assertTrue(log.record("staff:owner", "page_open", "home", reader_name="Owner", at=now))

            with self.assertRaises(ValueError):
                log.record("staff:alice", "bad_kind", "home", at=now)
            with self.assertRaises(ValueError):
                log.record("staff:alice", "question_asked", "what is revenue for acme?", at=now)

            # Schema has strictly no content columns
            with sqlite3.connect(str(db)) as c:
                cols = [r[1] for r in c.execute("PRAGMA table_info(adoption_events)").fetchall()]
            self.assertEqual(cols, ["id", "at", "day", "reader_key", "reader_name", "kind", "target"])

            got = log.summary(days=1, exclude_readers=("staff:owner",), now=now)
            self.assertEqual(got["today"], "2026-12-07")
            self.assertTrue(got["anyone_queried_today"])
            self.assertEqual(got["people_active_today"], 1)
            self.assertEqual(got["questions_today"], 1)
            self.assertEqual(got["totals"], {
                "page_opens": 2, "questions_asked": 1, "answers_used": 1, "answers_saved": 1})
            self.assertEqual(len(got["people"]), 1)
            p = got["people"][0]
            self.assertEqual(p["reader_key"], "staff:alice")
            self.assertEqual(p["name"], "Alice")
            self.assertEqual(p["pages"], {"home": 1, "insights": 1})
            self.assertEqual(p["questions_today"], 1)
            self.assertEqual(p["answers_used"], 1)
            self.assertEqual(p["answers_saved"], 1)

    def test_business_day_uses_company_timezone(self):
        log = ad.AdoptionLog(guard=_real_guard())
        # 2026-12-08 01:15 UTC is still 2026-12-07 20:15 ET
        late_et = datetime(2026, 12, 8, 1, 15, 0, tzinfo=timezone.utc)
        log.record("staff:bob", "question_asked", "ask", reader_name="Bob", at=late_et)
        got = log.summary(days=1, now=late_et)
        self.assertEqual(got["today"], "2026-12-07")
        self.assertTrue(got["anyone_queried_today"])
        self.assertEqual(got["questions_today"], 1)

    def test_real_people_exclusion_guard_fails_closed(self):
        now = datetime(2026, 12, 7, 19, 0, 0, tzinfo=timezone.utc)
        log = ad.AdoptionLog(guard=_real_guard())
        self.assertFalse(log.record(EXCLUDED_OID, "question_asked", "ask",
                                    reader_email="excluded@petra.local", at=now))
        self.assertTrue(log.record("staff:alice", "question_asked", "ask",
                                   reader_email="alice@petra.local", at=now))
        self.assertEqual(log.summary(days=1, now=now)["questions_today"], 1)

        # Comma-joined Reader.key containing an excluded UUID must be blocked on record and summary
        combo = f"aad:{EXCLUDED_OID},staff:alice"
        self.assertFalse(log.record(combo, "question_asked", "ask", at=now))
        # Direct insert bypassing record() still filtered by summary()
        with log._lock:
            log._connect().execute(
                "INSERT INTO adoption_events (at, day, reader_key, reader_name, kind, target) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("2026-12-07T19:00:00Z", "2026-12-07", combo, "Combo", "question_asked", "ask"),
            )
            log._connect().commit()
        self.assertEqual([p["reader_key"] for p in log.summary(days=1, now=now)["people"]],
                         ["staff:alice"])

        # Callable guard supplier (like WorkspaceBackend.people_guard) works and fails closed on error
        supplied = ad.AdoptionLog(guard=lambda: _real_guard())
        self.assertTrue(supplied.record("staff:alice", "page_open", "home", at=now))
        self.assertFalse(supplied.record(combo, "page_open", "home", at=now))
        self.assertEqual(len(supplied.summary(days=1, now=now)["people"]), 1)

        broken = ad.AdoptionLog(guard=lambda: (_ for _ in ()).throw(RuntimeError("boom")))
        self.assertFalse(broken.record("staff:alice", "page_open", "home", at=now))

        # Unavailable guard fails closed on both record and summary
        down = ad.AdoptionLog(guard=_real_guard(unavailable=True))
        self.assertFalse(down.record("staff:alice", "question_asked", "ask", at=now))
        self.assertEqual(log.summary(days=1, guard=_real_guard(unavailable=True), now=now)["people"], [])


class _OwnerMockBackend(MockBackend):
    def __init__(self, owner_key: str) -> None:
        super().__init__()
        self._owner_key = owner_key
        self.adoption_log = ad.AdoptionLog(guard=_real_guard())

    def _is_owner(self, who) -> bool:
        return who.key == self._owner_key


def _client(backend, principal: str) -> TestClient:
    app = create_app(backend, DevAuth(fixture_identity("plx", [principal]), mode="mock"),
                     secure_cookie=False)
    client = TestClient(app, base_url="http://testserver")
    assert client.post("/api/auth/dev-login", json={}).status_code == 200
    return client


class AdoptionApiTests(unittest.TestCase):
    def test_a_slow_adoption_write_never_holds_the_page_or_the_event_loop(self):
        import asyncio
        import time
        from unittest import mock
        backend = _OwnerMockBackend(owner_key="staff:owner")
        client = _client(backend, "staff:alice")
        real = ad.AdoptionLog.record
        seen = []

        def slow(log, *args, **kwargs):
            try:
                asyncio.get_running_loop()
                seen.append("event loop")
            except RuntimeError:
                seen.append("writer thread")
            time.sleep(0.4)
            return real(log, *args, **kwargs)
        with mock.patch.object(ad.AdoptionLog, "record", slow):
            for _ in range(2):   # an uncached read, then a hot-cache hit
                started = time.perf_counter()
                self.assertEqual(client.get("/api/home").status_code, 200)
                self.assertLess(time.perf_counter() - started, 0.35)
            people = backend.adoption_log.summary(days=1)["people"]
        self.assertEqual(seen, ["writer thread", "writer thread"])
        self.assertEqual(people[0]["pages"], {"home": 2})

    def test_batch_records_each_real_open_once_and_skips_prefetch(self):
        backend = _OwnerMockBackend(owner_key="staff:owner")
        client = _client(backend, "staff:alice")
        params = {"p": ["/api/home", "/api/autopilot", "/api/not-a-page"]}
        for url, query in (("/api/home", {}), ("/api/batch", params)):
            response = client.get(url, params=query, headers={"X-PLX-Ahead": "1"})
            self.assertEqual(response.status_code, 200)
        self.assertEqual(backend.adoption_log.summary(days=1)["people"], [])

        # Opening the same URLs counts even when served directly from hot cache.
        response = client.get("/api/batch", params=params)
        self.assertEqual([item["status"] for item in response.json()["items"]], [200, 200, 404])
        people = backend.adoption_log.summary(days=1)["people"]
        self.assertEqual([p["reader_key"] for p in people], ["staff:alice"])
        self.assertEqual(people[0]["pages"], {"home": 1, "autopilot": 1})
        cold = client.get("/api/batch", params={"p": ["/api/home?refresh=1"]})
        self.assertEqual(cold.json()["items"][0]["status"], 200)
        people = backend.adoption_log.summary(days=1)["people"]
        self.assertEqual(people[0]["pages"], {"home": 2, "autopilot": 1})

    def test_records_pages_and_questions_without_content_and_serves_no_route(self):
        backend = _OwnerMockBackend(owner_key="staff:owner")
        alice = _client(backend, "staff:alice")
        owner = _client(backend, "staff:owner")

        secret_question = "CONFIDENTIAL_QUESTION_TEXT_SHOULD_NEVER_APPEAR"
        r_home = alice.get("/api/home")
        self.assertEqual(r_home.status_code, 200, r_home.text)
        r_ask = alice.post("/api/ask", json={"question": secret_question})
        self.assertEqual(r_ask.status_code, 200, r_ask.text)

        # the log is read on the host (``python3 -m operator_api.adoption``); the HTTP read no
        # screen called was removed 12-15, for the owner and everyone else
        self.assertEqual(alice.get("/api/adoption").status_code, 404)
        self.assertEqual(owner.get("/api/adoption?days=1").status_code, 404)

        log = backend.adoption_log
        body = log.summary(days=1, exclude_readers=("staff:owner",))
        self.assertNotIn(secret_question, json.dumps(body))
        self.assertTrue(body["anyone_queried_today"])
        self.assertEqual(body["people_active_today"], 1)
        self.assertEqual(body["questions_today"], 1)
        self.assertEqual([p["reader_key"] for p in body["people"]], ["staff:alice"])
        self.assertEqual(body["people"][0]["pages"].get("home"), 1)
        self.assertEqual(body["people"][0]["questions_asked"], 1)

        # Owner opens Home too: left out when asked, counted otherwise
        self.assertEqual(owner.get("/api/home").status_code, 200)
        excl = log.summary(days=1, exclude_readers=("staff:owner",))
        self.assertEqual([p["reader_key"] for p in excl["people"]], ["staff:alice"])
        incl = log.summary(days=1)
        self.assertEqual({p["reader_key"] for p in incl["people"]}, {"staff:alice", "staff:owner"})

if __name__ == "__main__":
    unittest.main()
