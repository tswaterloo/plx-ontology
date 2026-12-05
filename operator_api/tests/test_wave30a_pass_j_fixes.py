"""Wave 30A Pass J P0/P1 regression tests:
1. prepared_area._pw_mail_attachment logs a WARNING on PermissionError instead of silently
   swallowing it.
2. team_view.TeamViewMixin.team_person uses the directory-bound people_guard() +
   feedback._excluded_address() so internal/external non-excluded counterparts are kept,
   excluded people and unknown tenant-domain addresses are blocked, and unbound/missing
   directories fail closed.
3. (record_state_tools tests removed with the module, 2026-12-05)
"""
from __future__ import annotations

from datetime import date
import json
import logging
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from integrations.capture_mail import MailCaptureStore
from integrations.people_exclusion import PeopleExclusion
from operator_api import prepared_area as pa
from operator_api import schedule_routes as sr
from operator_api import team_view as tv


class PreparedMailAttachmentPermissionLogTest(unittest.TestCase):
    def test_permission_error_logs_warning_for_original_and_text_blobs(self) -> None:
        digest = "a" * 64
        text_digest = "b" * 64
        citation = f"graph-mail://box/m1@ck1#attachment=att1&sha256={digest}"
        fake_row = {
            "metadata": json.dumps({"name": "quote.pdf"}),
            "content_sha256": digest,
            "text_status": "extracted",
            "text_sha256": text_digest,
        }
        fake_store = SimpleNamespace(
            db=SimpleNamespace(
                execute=lambda sql, params: SimpleNamespace(fetchone=lambda: fake_row)
            ),
            original_dropped=lambda d: False,
            blob=mock.Mock(side_effect=PermissionError(13, "Permission denied")),
            close=lambda: None,
        )
        mixin = pa.PreparedWritesMixin()
        mixin.prepared_mail_attachment = None
        mixin._mail_store_dir = lambda: Path("/tmp/fake-state")  # type: ignore[assignment]
        mixin._host_opens = lambda reader, cit: True  # type: ignore[attr-defined]
        with mock.patch.object(MailCaptureStore, "open_read_only", return_value=fake_store):
            with self.assertLogs(pa.LOG, level=logging.WARNING) as logs:
                result = mixin._pw_mail_attachment(object(), citation)
        self.assertIsNone(result)
        self.assertGreaterEqual(len(logs.output), 2)
        self.assertTrue(any("mail attachment blob unreadable" in line for line in logs.output))
        self.assertTrue(any("mail attachment text blob unreadable" in line for line in logs.output))
        # Privacy: never log attachment filename
        self.assertFalse(any("quote.pdf" in line for line in logs.output))


class TeamPersonAddressExclusionTest(unittest.TestCase):
    """Verify directory-bound people_guard() keeps valid counterparts, blocks excluded,
    and fails closed when unbound/missing."""

    OID = "11111111-2222-3333-4444-555555555555"
    EXCLUDED_OID = "99999999-2222-3333-4444-555555555555"

    def _bound_guard(self) -> PeopleExclusion:
        guard = PeopleExclusion([self.EXCLUDED_OID])
        guard.attach_directory([
            (self.OID, "ana@petra.example", ["ana@petra.example"]),
            ("22222222-2222-3333-4444-555555555555", "alice@petra.example", ["alice@petra.example"]),
            (self.EXCLUDED_OID, "hr@petra.example", ["hr@petra.example"]),
        ])
        return guard

    def _unbound_guard(self) -> PeopleExclusion:
        return PeopleExclusion([self.EXCLUDED_OID])

    def _gap(self, idx: int, counterpart: str) -> dict:
        return {
            "id": f"g{idx}",
            "kind": "reply_owed",
            "state": "open",
            "object_id": f"Email:{idx}",
            "object_type": "Email",
            "summary": f"Item {idx}",
            "citations": [f"Email:{idx}"],
            "first_seen": "2026-12-01T00:00:00Z",
            "event": {
                "days": idx,
                "asked_by": counterpart,
                "messages": [{"id": f"Email:{idx}", "subject": f"Subject {idx}", "channel": "mail"}],
            },
            "follow_up": {"owner": self.OID, "who_can_answer": []},
        }

    def _run_team_person(self, guard: object, gaps: list[dict]) -> list[str]:
        oid = self.OID
        key = tv.key_of(oid)
        row = {
            "name": "Ana",
            "days": {},
            "with": {},
            "hours": [0] * 24,
            "roles": [],
            "reply": {},
            "reply_n": {},
            "reply_weeks": [],
            "addresses": ["ana@petra.example"],
        }
        view = SimpleNamespace(
            gap_inbox=lambda **kw: {"status": "read", "gaps": gaps},
        )
        me = types.SimpleNamespace(
            people_guard=lambda: guard,
            _team_parts=lambda reader: (
                True,
                frozenset(),
                lambda o: False,
                {"window": {"to": date.today().isoformat()}},
                {oid: {"awaiting_reply": len(gaps)}},
                {},
                {oid: row},
                [oid],
                True,
                {},
            ),
            _brief_run=lambda reader, job, **kw: job(view),
            store_path="x",
        )
        with mock.patch.object(
            tv,
            "person_row",
            return_value={
                "key": key,
                "name": "Ana",
                "self": False,
                "team": None,
                "roles": [],
                "d7": {},
                "d28": {},
                "awaiting_reply": 0,
                "tasks": 0,
                "alerts": 0,
                "alerts_closed": 0,
                "replies_28": 0,
                "trend": [],
                "hours": [],
            },
        ), mock.patch(
            "operating.inbox_triage.open_rows",
            return_value=[{"owner": oid, "kind": "reply_owed"}],
        ), mock.patch(
            "operating.proactive_engine.inbox_path",
            return_value="x",
        ):
            detail = tv.TeamViewMixin.team_person(me, object(), key)
        return [it.id for it in detail.items]

    def test_directory_bound_guard_keeps_internal_and_external_and_blocks_excluded(self) -> None:
        gaps = [
            self._gap(1, "alice@petra.example"),          # internal non-excluded -> KEEP
            self._gap(2, "buyer@vendor-co.example"),      # external counterpart -> KEEP
            self._gap(3, "hr@petra.example"),             # excluded person -> BLOCK
            self._gap(4, "hr+payroll@petra.example"),     # excluded plus-address -> BLOCK
            self._gap(5, "HR Person <hr@petra.example>"), # excluded angled -> BLOCK
            self._gap(6, "ghost@petra.example"),          # unknown internal on tenant domain -> BLOCK
        ]
        kept = self._run_team_person(self._bound_guard(), gaps)
        self.assertEqual(sorted(kept), ["g1", "g2"])

    def test_unbound_or_missing_guard_fails_closed(self) -> None:
        gaps = [
            self._gap(1, "alice@petra.example"),
            self._gap(2, "buyer@vendor-co.example"),
        ]
        # Unbound guard (no Entra directory attached -> known_domains() empty): fail closed!
        self.assertEqual(self._run_team_person(self._unbound_guard(), gaps), [])
        # Missing guard (None): fail closed!
        self.assertEqual(self._run_team_person(None, gaps), [])

    def test_pg_path_receives_directory_bound_address_excluded(self) -> None:
        oid = self.OID
        key = tv.key_of(oid)
        captured: dict[str, object] = {}

        def fake_pg(self_arg, reader, *, person_name, match_tokens, address_excluded, today):
            captured["fn"] = address_excluded
            return []

        row = {
            "name": "Ana",
            "days": {},
            "with": {},
            "hours": [0] * 24,
            "roles": [],
            "reply": {},
            "reply_n": {},
            "reply_weeks": [],
            "addresses": ["ana@petra.example"],
        }
        me = types.SimpleNamespace(
            people_guard=self._bound_guard,
            _team_parts=lambda reader: (
                True, frozenset(), lambda o: False,
                {"window": {"to": date.today().isoformat()}},
                {oid: {}}, {}, {oid: row}, [oid], True, {},
            ),
        )
        with mock.patch.object(tv.TeamViewMixin, "_pg_team_person_items", side_effect=fake_pg), \
                mock.patch.object(tv, "person_row", return_value={
                    "key": key, "name": "Ana", "self": False, "team": None, "roles": [],
                    "d7": {}, "d28": {}, "awaiting_reply": 0, "tasks": 0, "alerts": 0,
                    "alerts_closed": 0, "replies_28": 0, "trend": [], "hours": []}):
            tv.TeamViewMixin.team_person(me, object(), key)
        fn = captured["fn"]
        assert callable(fn)
        self.assertFalse(fn("alice@petra.example"))
        self.assertFalse(fn("buyer@outside.example"))
        self.assertTrue(fn("hr@petra.example"))
        self.assertTrue(fn("ghost@petra.example"))




if __name__ == "__main__":
    unittest.main()
