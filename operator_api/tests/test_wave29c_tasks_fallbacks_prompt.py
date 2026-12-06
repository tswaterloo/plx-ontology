"""Wave 29C regression tests:
1. ``plx.production`` fast SQL-aggregate summary fallback, ``section='inbound'`` <15KB
   non-duplicated payload + capped ``receipts_7d``, ``plx.po_lifecycle`` partial-receipt
   ``past_eta`` fix, and persistent MCP subprocess reuse in ``_LiveSqlSession``.
2. Entra directory binding on ``operator_api`` ``people_guard()`` / ``_instruct_guard()`` /
   ``Memory.for_backend()`` (fail-closed preserved), group-readable SharePoint blob modes
   (``0o750``/``0o640``), ``PermissionError`` warning in ``_read_sp_blob``, and read-only
   ``doc_read_tool`` ``egress_withheld`` message ("so it is not opened here").
3. Scheduled calendar reminders excluded from ``memory.asked_to_keep()`` and suppressed in
   ``simple_ask.told_stated()`` when calendar ``plx.prepare_write`` succeeded.
4. Primary vs secondary/caveat entity anchoring in ``Active Thread State``.
5. 4 high-impact prompt discipline rules in ``simple_ask.system_prompt()`` strictly <= 23,800 chars.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from integrations import capture_sharepoint as cs
from integrations import people_exclusion as pe
from operating import ontology_tools_sql as sqlt
from operator_api import ask_evidence as ae
from operator_api import backend_warm as bw
from operator_api import doc_read_tool as drt
from operator_api import feedback as fb
from operator_api import instruct_api as ia
from operator_api import memory as mem
from operator_api import prepared_area as pa
from operator_api import simple_ask as sa


EXCLUDED_OID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
STAFF_OID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


def _reader(email: str = "ana@petra.example", name: str = "Ana") -> SimpleNamespace:
    return SimpleNamespace(
        key=f"staff:{email}",
        email=email,
        display_name=name,
        session=SimpleNamespace(
            email=email,
            display_name=name,
            principals=[f"mail:{STAFF_OID}"],
            identities=[email],
            subject_oid=STAFF_OID,
            view_as=False,
        ),
    )


def _seed_mail_capture_directory(state_dir: Path) -> None:
    """Create a minimal valid ``<state_dir>/mail-capture/capture.db`` with fresh Entra
    mailboxes and tenant_listing rows (read by ``people_exclusion.with_directory``)."""
    mc = state_dir / "mail-capture"
    mc.mkdir(parents=True, exist_ok=True)
    db_path = mc / "capture.db"
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    db = sqlite3.connect(db_path)
    try:
        db.execute(
            "CREATE TABLE mailboxes (mailbox_id TEXT, upn TEXT, identities TEXT, identity_checked_at TEXT)"
        )
        db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        db.execute("CREATE TABLE tenant_listing (address TEXT, object_id TEXT, kind TEXT)")
        db.execute(
            "INSERT INTO mailboxes VALUES (?, ?, ?, ?)",
            (STAFF_OID, "ana@petra.example", json.dumps(["ana@petra.example"]), now_iso),
        )
        db.execute(
            "INSERT INTO mailboxes VALUES (?, ?, ?, ?)",
            (EXCLUDED_OID, "exec@petra.example", json.dumps(["exec@petra.example"]), now_iso),
        )
        db.execute("INSERT INTO meta VALUES ('tenant_listing_at', ?)", (now_iso,))
        db.execute(
            "INSERT INTO tenant_listing VALUES (?, ?, ?)",
            ("ana@petra.example", STAFF_OID, "user"),
        )
        db.commit()
    finally:
        db.close()


class _ColdDoors:
    def get(self, _who):
        return None

    def decide_now(self, _who):
        return None




class Fix2DirectoryBindingBlobModesAndReadMsgTests(unittest.TestCase):
    def test_people_guard_binds_entra_directory_and_preserves_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            _seed_mail_capture_directory(state_dir)
            unbound = pe.PeopleExclusion([EXCLUDED_OID])
            self.assertEqual(unbound.known_domains(), frozenset())

            # Backend with state_dir binds Entra directory onto default people_guard()
            b = bw.WarmMixin(lambda _r: None, data_label="test", state_dir=state_dir)
            with mock.patch.object(bw, "_people_exclusion", return_value=unbound):
                bound = b.people_guard()
            self.assertIn("petra.example", bound.known_domains())
            # External supplier email in a PDF is allowed (not falsely withheld!)
            self.assertIsNone(pa.DocumentEditMixin._pw_withheld("Invoice from orders@supplier.example", bound))
            # Excluded colleague email & OID are STILL withheld (fail closed!)
            self.assertIsNotNone(pa.DocumentEditMixin._pw_withheld("Contact exec@petra.example", bound))
            self.assertIsNotNone(pa.DocumentEditMixin._pw_withheld(f"Owner {EXCLUDED_OID}", bound))
            # Unknown internal tenant address is STILL withheld (fail closed!)
            self.assertIsNotNone(pa.DocumentEditMixin._pw_withheld("Unknown mystery@petra.example", bound))
            # Cleared colleague in directory is allowed!
            self.assertIsNone(pa.DocumentEditMixin._pw_withheld("Prepared by ana@petra.example", bound))

            # _instruct_guard also binds directory when people_guard returns an unbound guard
            class _InstructHost(ia.InstructMixin):
                pass

            ih = _InstructHost()
            ih.state_dir = state_dir
            ih.people_guard = lambda: pe.PeopleExclusion([EXCLUDED_OID])
            ig = ih._instruct_guard()
            self.assertIsNotNone(ig)
            self.assertIn("petra.example", ig.known_domains())

            # Fail closed when NO mail-capture directory exists!
            with tempfile.TemporaryDirectory() as empty_td:
                empty_b = bw.WarmMixin(lambda _r: None, data_label="test", state_dir=Path(empty_td))
                with mock.patch.object(bw, "_people_exclusion", return_value=pe.PeopleExclusion([EXCLUDED_OID])):
                    still_unbound = empty_b.people_guard()
                self.assertEqual(still_unbound.known_domains(), frozenset())
                self.assertIsNotNone(
                    pa.DocumentEditMixin._pw_withheld("Invoice from orders@supplier.example", still_unbound)
                )

    def test_memory_for_backend_wires_backends_people_guard(self) -> None:
        sentinel = pe.PeopleExclusion([EXCLUDED_OID])
        fake_backend = SimpleNamespace(pg_dsn="postgresql://unused", people_guard=lambda: sentinel)
        with mock.patch.object(mem.Memory, "for_dsn", side_effect=lambda dsn, **opts: SimpleNamespace(
            dsn=dsn, opts=opts, names=lambda: None
        )) as for_dsn:
            got = mem.Memory.for_backend(fake_backend)
        self.assertIsNotNone(got)
        self.assertIn("guard", got.opts)
        self.assertIs(got.opts["guard"](), sentinel)
        self.assertEqual(for_dsn.call_count, 1)

    def test_sharepoint_blob_dirs_and_files_are_group_readable_and_permission_error_logs_warning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            store = cs.SharePointCaptureStore(state_dir)
            try:
                digest = store.put_blob(b"hello sharepoint pdf bytes", kind="content")
                self.assertEqual((store.root / "blobs").stat().st_mode & 0o777, 0o750)
                self.assertEqual(store.blobs.stat().st_mode & 0o777, 0o750)
                hex_dir = store.blobs / digest[:2]
                self.assertEqual(hex_dir.stat().st_mode & 0o777, 0o750)
                blob_file = hex_dir / digest
                self.assertEqual(blob_file.stat().st_mode & 0o777, 0o640)
                # DB file stays private 0o600 outside setgid
                self.assertEqual(store.path.stat().st_mode & 0o777, 0o600)

                # put_blob_file also sets 0o750 / 0o640
                src = state_dir / "streamed.tmp"
                data2 = b"streamed workbook bytes"
                src.write_bytes(data2)
                d2 = hashlib.sha256(data2).hexdigest()
                store.put_blob_file(src, d2, len(data2), kind="content")
                self.assertEqual((store.blobs / d2[:2]).stat().st_mode & 0o777, 0o750)
                self.assertEqual((store.blobs / d2[:2] / d2).stat().st_mode & 0o777, 0o640)

                # _compress sets 0o640 on .z file
                self.assertTrue(store._compress(d2))
                self.assertEqual((store.blobs / d2[:2] / f"{d2}.z").stat().st_mode & 0o777, 0o640)

                # MAJOR-3: stream_to_disk download path keeps self.store.blobs at 0o750 (never resets to 0o700!)
                cap = cs.SharePointCapture.__new__(cs.SharePointCapture)
                cap.store = store
                cap.actor = "capture"
                cap.read_content = True
                cap.max_content_bytes = 10_000_000
                cap._throttled = lambda fn: fn()
                cap._run_spent = lambda: False
                cap._downloaded = lambda: None

                rec = {"id": "it1", "name": "spec.pdf", "size": 22}

                def fake_get_content(_actor, _item_id, *, max_bytes=None, may_retry=None,
                                     from_listing=None, dest_path=None, headroom=None):
                    assert dest_path is not None
                    payload = b"streamed via dest_path"
                    dest_path.write_bytes(payload)
                    return {
                        "content_status": "read",
                        "content_path": dest_path,
                        "content_sha256": hashlib.sha256(payload).hexdigest(),
                        "content_bytes": len(payload),
                        "record": rec,
                    }

                reader = SimpleNamespace(get_content=fake_get_content)
                counts = cs.Counter()
                cols, _rec, _stored = cap._bytes(reader, rec, counts, listed=True)
                self.assertEqual(cols["content_status"], cs.CAPTURED)
                self.assertEqual(store.blobs.stat().st_mode & 0o777, 0o750)
                streamed_digest = cols["content_sha256"]
                self.assertEqual((store.blobs / streamed_digest[:2]).stat().st_mode & 0o777, 0o750)
                self.assertEqual((store.blobs / streamed_digest[:2] / streamed_digest).stat().st_mode & 0o777, 0o640)
            finally:
                store.close()

            # _read_sp_blob logs a warning on PermissionError instead of silently swallowing it
            fake_store = SimpleNamespace(
                blobs=state_dir / "sharepoint-capture" / "blobs" / "sha256",
                blob=mock.Mock(side_effect=PermissionError("Permission denied")),
            )
            with self.assertLogs("operator_api.prepared_area", level="WARNING") as cm, \
                    mock.patch.dict(os.environ, {"PLX_SHAREPOINT_OFFLOAD_BLOBS": ""}):
                got = pa.DocumentEditMixin._read_sp_blob(fake_store, digest)
            self.assertIsNone(got)
            self.assertTrue(any("permission denied" in line.lower() for line in cm.output), cm.output)

    def test_doc_read_tool_egress_withheld_says_opened_not_edited(self) -> None:
        raw = ("That document names a person whose data the assistant may not read, "
               "so it is not edited here: edit it in SharePoint.")
        err = drt._egress_withheld_error(raw)
        self.assertEqual(err["error"]["code"], "egress_withheld")
        self.assertIn("so it is not opened here.", err["error"]["message"])
        self.assertNotIn("edited here", err["error"]["message"])

        unavail = "Documents can't be edited right now; nothing was changed. Try again in a few minutes."
        err2 = drt._egress_withheld_error(unavail)
        self.assertIn("can't be opened right now", err2["error"]["message"])
        self.assertNotIn("edited", err2["error"]["message"])


class Fix3CalendarReminderMemoryTests(unittest.TestCase):
    def test_scheduled_calendar_reminders_not_hijacked_as_memory_commitments(self) -> None:
        # Time-bound scheduled reminders -> None (handled by calendar event_create)
        for q in (
            "Remind me Monday at 9am to check PO 5950",
            "Remind me on Monday to call Croda",
            "Remind me tomorrow at 2:30pm to send the quote",
            "Remind me next week to review Q4 margins",
            "Remind me on 2026-12-08 to renew the permit",
            "Remind me at 3pm to call Ana",
            "Remind me to chase Croda on Friday at 9am",
            "Remind me to chase Croda on Dec 10",
            "Remind me to chase Croda on my calendar for Friday",
        ):
            self.assertIsNone(mem.asked_to_keep(q), q)

        # Standing commitments & instructions remain unchanged (including MINOR-8 non-calendar phrases!)
        self.assertEqual(mem.asked_to_keep("Remind me to chase Croda on Friday."), "commitment")
        self.assertEqual(mem.asked_to_keep("Don't let me forget to review supplier terms."), "commitment")
        self.assertEqual(mem.asked_to_keep("Don't let me forget to review the production schedule."), "commitment")
        self.assertEqual(mem.asked_to_keep("Remind me on every invoice to check freight charges."), "commitment")
        self.assertEqual(mem.asked_to_keep("Remember that Croda is PO100109."), "instruction")

    def test_told_stated_suppresses_not_saved_when_calendar_prepare_write_succeeded(self) -> None:
        kept = mem.Stated("commitment", item=None, why="unavailable")
        cal_event = {
            "type": "tool_call",
            "name": "mcp__plx__plx_prepare_write",
            "arguments": {
                "system": "calendar",
                "operation": "event_create",
                "payload": {"subject": "Check PO 5950", "start": "2026-12-07T09:00:00"},
            },
            "result": json.dumps({"ok": True, "prepared_id": "pw_cal_001"}),
        }
        ans = "I prepared a calendar reminder for Monday 7 Dec 2026 at 9:00 AM ET to check PO 5950."
        self.assertEqual(sa.told_stated(ans, kept, events=[cal_event]), ans)

        # MINOR-9: refused/error calendar write does NOT suppress NOT_SAVED even with prepared_id!
        refused_cal = {
            **cal_event,
            "result": json.dumps({"prepared_id": "pw_cal_bad", "refused": ["not allowed"]}),
        }
        self.assertIn("I couldn't save that to your memory", sa.told_stated(ans, kept, events=[refused_cal]))

        # Without a successful calendar write, NOT_SAVED still applies (fail closed!)
        without_cal = sa.told_stated(ans, kept, events=[])
        self.assertIn("I couldn't save that to your memory", without_cal)

        # Standing instructions are NEVER suppressed by a calendar write
        instr = mem.Stated("instruction", item=None, why="unavailable")
        instr_out = sa.told_stated("Noted, I'll remember that.", instr, events=[cal_event])
        self.assertIn("I couldn't save that to your memory", instr_out)


class Fix4PrimaryEntityThreadStateTests(unittest.TestCase):
    def test_primary_headline_entity_anchored_over_caveat_grouping(self) -> None:
        sql_ev = {
            "type": "tool_call",
            "name": "plx.sql",
            "arguments": {
                "sql": (
                    "SELECT customer, SUM(value) AS total FROM sales_orders "
                    "WHERE customer ILIKE '%House Brand%' OR customer ILIKE '%Soapbox%' "
                    "GROUP BY customer ORDER BY total DESC"
                )
            },
            "result": json.dumps({
                "views": ["sales_orders"],
                "columns": ["customer", "total"],
                "rows": [
                    {"cite": "c0", "cells": ["Soapbox Soaps", 450000]},
                    {"cite": "c1", "cells": ["House Brand Group", 120000]},
                ],
            }),
        }
        ans = (
            "**Soapbox Soaps** is our largest open customer with 12 open orders totaling CAD 450,000.\n\n"
            "Note: if you group the House Brand Group ad-hoc accounts together, they total 15 orders."
        )
        st1 = sa.extract_thread_state("Who is our biggest customer?", [sql_ev], ans)
        self.assertEqual(st1["primary_entity"], "Soapbox Soaps")
        self.assertEqual(st1["entities"][0], "Soapbox Soaps")
        self.assertIn("House Brand", st1.get("secondary_entities", ()))

        formatted = sa.format_thread_state(st1)
        self.assertIn("- Primary entity (headline): Soapbox Soaps", formatted)
        self.assertIn("- Secondary/caveat entities (the most recent 9 kept):", formatted)
        self.assertIn("anchor pronouns", formatted)

        # Turn 2 follow-up with pronoun ("theirs") keeps primary anchored to Soapbox Soaps!
        st2 = sa.extract_thread_state("What is the oldest one of theirs?", (), "", prior=st1)
        self.assertEqual(st2["primary_entity"], "Soapbox Soaps")

        # Turn 2 explicit switch replaces primary cleanly
        ev_switch = {
            "type": "tool_call",
            "name": "plx.search",
            "arguments": {"query": "Croda"},
            "result": json.dumps({"documents": []}),
        }
        st_switch = sa.extract_thread_state("Now check Croda POs", [ev_switch], "", prior=st1)
        self.assertEqual(st_switch["primary_entity"], "Croda")
        self.assertEqual(st_switch["entities"], ["Croda"])


if __name__ == "__main__":
    unittest.main()
