"""Wave 19D tests: Assist 'Use this' reply-from-line on redrafted/stub cards (with fail-closed
people/unit/audience screening), operational suggestion ownership routing (role + record-level
purchaser/salesperson + fail-closed DB/unmatched), and low-signal passive FYI link-drop /
vague internal-chat casual-ping filtering. Synthetic fixtures only."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from operating import assist_plan_hygiene as aph, assist_readings as ar_read, briefing as bf
from operating.card_actions import Journal
from operator_api import home_needs as hn, page_sql
from operator_api.autopilot_area import REDRAFTS_FILE
from operator_api.tests import test_autopilot_area_line as _line_tests
from operator_api.tests.test_autopilot_area import OWNER, ap, reply_card


SYNTH_STAFF = [
    {"person_id": "10000000-0000-4000-8000-000000000001", "email": "dev.admin@synth.example",
     "name": "Dev Admin", "department": "Production", "title": "", "reports_count": 0, "manager": "Ops Lead"},
    {"person_id": "10000000-0000-4000-8000-000000000002", "email": "gm.lead@synth.example",
     "name": "Morgan Lee", "department": "IT", "title": "", "reports_count": 27, "manager": ""},
    {"person_id": "10000000-0000-4000-8000-000000000003", "email": "prod.mgr@synth.example",
     "name": "Jordan Park", "department": "Production", "title": "", "reports_count": 2, "manager": "Morgan Lee"},
    {"person_id": "10000000-0000-4000-8000-000000000004", "email": "casey@synth.example",
     "name": "Casey Brooks", "department": "Customer Service", "title": "", "reports_count": 0, "manager": "Morgan Lee"},
    {"person_id": "10000000-0000-4000-8000-000000000005", "email": "buyer@synth.example",
     "name": "Taylor Nguyen", "department": "Customer Service",
     "title": "Sourcing and Procurement Coordinator", "reports_count": 0, "manager": "Morgan Lee"},
    {"person_id": "10000000-0000-4000-8000-000000000006", "email": "fin@synth.example",
     "name": "Samira Patel", "department": "Finance", "title": "", "reports_count": 0, "manager": ""},
    {"person_id": "10000000-0000-4000-8000-000000000007", "email": "ap.clerk@synth.example",
     "name": "Nora Chen", "department": "Finance", "title": "Accounts Payable Clerk", "reports_count": 0, "manager": ""},
    {"person_id": "10000000-0000-4000-8000-000000000008", "email": "acct.exec@synth.example",
     "name": "Elena Rivera", "department": "IT", "title": "Account Executive", "reports_count": 0, "manager": "Morgan Lee"},
    {"person_id": "10000000-0000-4000-8000-000000000009", "email": "qa.mgr@synth.example",
     "name": "Devon Cole", "department": "QA/QC", "title": "QA/QC Manager", "reports_count": 6, "manager": "Morgan Lee"},
]


def _mk_reader(email: str, *, pid: str | None = None, name: str = "") -> SimpleNamespace:
    row = next((r for r in SYNTH_STAFF if r["email"] == email), None)
    resolved_pid = pid or (row["person_id"] if row else "99999999-0000-4000-8000-000000000099")
    resolved_name = name or (row["name"] if row else "Unknown Person")
    return SimpleNamespace(
        key=f"emp:{resolved_pid}",
        email=email,
        display_name=resolved_name,
        session=SimpleNamespace(
            subject_oid=resolved_pid,
            identities=frozenset({resolved_pid, email}),
            principals=frozenset({f"employee:{resolved_pid}"}),
            view_as=False,
        ),
    )


class ReplyFromLineRedraftAndStubTests(unittest.TestCase):
    """Bug #1: clicking 'Use this' on a redrafted Teams your_call card or stub-downgraded
    card succeeds cleanly while strictly enforcing live fail-closed people/unit/audience ACLs."""

    setUp = _line_tests.ReplyFromLine.setUp
    tearDown = _line_tests.ReplyFromLine.tearDown
    client = _line_tests.ReplyFromLine.client
    card = staticmethod(reply_card)
    writer = _line_tests.ReplyFromLine.writer
    ask = _line_tests.ReplyFromLine.ask
    _chat_item = _line_tests.ReplyFromLine._chat_item

    def _clear_people(self, *, barred_people=(), barred_units=()):
        barred_p = set(barred_people)
        barred_u = set(barred_units)

        class ClearPeople(self.People):
            def __init__(self) -> None:
                super().__init__(barred_p)

            def unit_clear(self, unit: str) -> bool:
                return bool(unit) and unit not in barred_u

        return ClearPeople()

    def test_reply_from_line_succeeds_on_redrafted_teams_your_call_card(self) -> None:
        item_id = self._chat_item()
        owner = self.client(OWNER)
        self.backend.autopilot_people = self._clear_people()
        redraft_model = self.Model(answer={
            "kind": "your_call",
            "ask": "Say when you will review the guide",
            "facts": ["Kindly go through these"],
            "options": [
                {"label": "This week", "reply": "I will review the guide this week."},
                {"label": "Next week", "reply": "I will review the guide next week."},
            ],
        })
        self.backend.autopilot_writer = self.ad.Writer(
            "opus", binary=self.BIN, home=self.HOME, seconds=5, per_cycle=4, call=redraft_model
        )
        self.assertEqual(owner.post(f"/api/autopilot/items/{item_id}/draft").status_code, 200)

        self.backend.autopilot_writer, line_model = self.writer(
            "The link points to the encryption guide; I can review it this week."
        )
        got = self.ask(owner, item_id, "Can you read and explain them for me?")
        self.assertEqual(got.status_code, 200, got.text)
        body = got.json()
        self.assertEqual(body["state"], "edited")
        self.assertIn("encryption guide", body["decision"]["text"])
        self.assertFalse(body["decision"]["sent"])
        self.assertIn("Can you read and explain them for me?", line_model.prompts[0])

    def test_reply_from_line_succeeds_on_legacy_redraft_row_without_saved_material(self) -> None:
        """An already-stored redrafts.jsonl row written before material/source_event were
        persisted still reconstructs Material cleanly and succeeds on 'Use this'."""
        item_id = self._chat_item()
        owner = self.client(OWNER)
        self.backend.autopilot_people = self._clear_people()
        redraft_model = self.Model(answer={
            "kind": "your_call",
            "ask": "Pick a reply",
            "facts": ["Kindly go through these"],
            "options": [{"label": "Later", "reply": "Will check later."}],
        })
        self.backend.autopilot_writer = self.ad.Writer(
            "opus", binary=self.BIN, home=self.HOME, seconds=5, per_cycle=4, call=redraft_model
        )
        self.assertEqual(owner.post(f"/api/autopilot/items/{item_id}/draft").status_code, 200)

        rf = self.backend._apa_state() / REDRAFTS_FILE
        kept_rows = [
            {k: v for k, v in r.items() if k not in ("material", "source_event", "prev", "hash", "seq")}
            for r in Journal(rf).rows()
        ]
        rf.unlink()
        with Journal(rf).locked() as held:
            for row in kept_rows:
                held.append(row)

        self.backend.autopilot_writer, _ = self.writer("Sure, I will read it Tuesday.")
        got = self.ask(owner, item_id, "Tell them Tuesday")
        self.assertEqual(got.status_code, 200, got.text)
        self.assertIn("Tuesday", got.json()["decision"]["text"])

    def test_reply_from_line_succeeds_on_stub_downgraded_draft_card(self) -> None:
        item = self.card("ap_stub_line", OWNER[1])
        item["body"]["prepared"].pop("your_call", None)
        item["body"]["prepared"]["draft"]["body"] = "Hi, the quote terms are [quote terms]."
        q = ap.Queue(self.backend.autopilot_queue)
        with q.conn:
            q.add_item(item)
        q.close()
        owner = self.client(OWNER)
        self.backend.autopilot_people = self._clear_people()
        self.backend.autopilot_writer, _ = self.writer("Hi, we can defer until next week.")
        got = self.ask(owner, "ap_stub_line", "Defer until next week")
        self.assertEqual(got.status_code, 200, got.text)
        self.assertIn("next week", got.json()["decision"]["text"])

    def test_reply_from_line_fails_closed_on_cross_reader_redraft_excluded_cc_and_unclear_unit(self) -> None:
        item_id = self._chat_item()
        owner = self.client(OWNER)
        self.backend.autopilot_people = self._clear_people()
        redraft_model = self.Model(answer={
            "kind": "your_call",
            "ask": "Pick a reply",
            "facts": ["Kindly go through these"],
            "options": [{"label": "Later", "reply": "Will check later."}],
        })
        self.backend.autopilot_writer = self.ad.Writer(
            "opus", binary=self.BIN, home=self.HOME, seconds=5, per_cycle=4, call=redraft_model
        )
        self.assertEqual(owner.post(f"/api/autopilot/items/{item_id}/draft").status_code, 200)

        # 1. If the Teams unit later fails live unit_clear, stored redraft MUST fail closed (never call model)
        self.backend.autopilot_people = self._clear_people(barred_units={"teams:chat:19:rishi@thread.v2"})
        self.backend.autopilot_writer, line_model = self.writer("Should not run")
        got = self.ask(owner, item_id, "Tell them Tuesday")
        self.assertEqual(got.status_code, 422, got.text)
        self.assertEqual(line_model.prompts, [])

        # 2. If a redraft belongs to another reader ("by"), it is ignored (422 bad_request, never calls model)
        rf = self.backend._apa_state() / REDRAFTS_FILE
        other_rows = [
            {**{k: v for k, v in r.items() if k not in ("prev", "hash", "seq")}, "by": "other-reader-id"}
            for r in Journal(rf).rows()
        ]
        rf.unlink()
        with Journal(rf).locked() as held:
            for row in other_rows:
                held.append(row)
        self.backend.autopilot_people = self._clear_people()
        self.backend.autopilot_writer, line_model2 = self.writer("Should not run")
        got_other = self.ask(owner, item_id, "Tell them Tuesday")
        self.assertEqual(got_other.status_code, 422, got_other.text)
        self.assertEqual(line_model2.prompts, [])

        # 3. Excluded Cc participant on stub-downgraded card fails closed (never calls model)
        stub = self.card("ap_stub_cc_barred", OWNER[1])
        stub["body"]["prepared"].pop("your_call", None)
        stub["body"]["prepared"]["draft"]["body"] = "Hi, pricing is [quote terms]."
        stub["body"]["prepared"]["draft"]["cc"] = [{"address": "barred.cc@synth.example"}]
        q = ap.Queue(self.backend.autopilot_queue)
        with q.conn:
            q.add_item(stub)
        q.close()
        self.backend.autopilot_people = self._clear_people(barred_people={"barred.cc@synth.example"})
        self.backend.autopilot_writer, cc_model = self.writer("Should not run")
        got_cc = self.ask(owner, "ap_stub_cc_barred", "Say ok")
        self.assertEqual(got_cc.status_code, 422, got_cc.text)
        self.assertEqual(cc_model.prompts, [])


class OperationalSuggestionOwnershipTests(unittest.TestCase):
    """Bug #2: late-PO vendor chases and Finance negative-margin drafts strictly narrow routed
    alerts by functional role + ERP record ownership, and fail closed on unmatched users / DB errors."""

    def test_load_staff_rows_populates_name_from_pg(self) -> None:
        class FakeConn:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def execute(self, sql, *a):
                class Res:
                    def __init__(self, val): self._val = val
                    def fetchone(self): return self._val
                    def fetchall(self): return self._val
                if "to_regclass" in sql:
                    return Res((True,))
                assert "name" in sql.lower()
                return Res([("pid-1", "Casey Brooks", "casey@synth.example", "Customer Service", "", 0, "Morgan Lee")])

        class FakeBackend:
            pg_dsn = "postgresql://synth"
            def pg(self):
                return SimpleNamespace(connection=lambda: FakeConn())

        rows = hn._load_staff_rows(FakeBackend())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "Casey Brooks")
        self.assertEqual(rows[0]["email"], "casey@synth.example")

    def test_ownership_routing_by_role_record_owner_and_fail_closed_unmatched(self) -> None:
        alerts = [
            ("po_late", "casey"),         # PO owned explicitly by Casey
            ("po_late", "cb"),            # 2-letter initial MUST NOT match PO purchaser
            ("po_late", ""),              # Unassigned PO -> Purchasing buyer only
            ("negative_margin", "elen"),  # SO owned by Account Exec Elena + Finance
            ("negative_margin", "ml"),    # SO with exec salesperson -> Finance only
            ("customer_order_late", "elen"),
            ("customer_order_late", ""),
        ]
        with patch.object(hn, "_load_staff_rows", return_value=SYNTH_STAFF), \
                patch("operator_api.feedback.owner_open", return_value=True), \
                patch("operator_api.feedback.has_full_read_access", return_value=True):
            # Fixture reader bypasses ownership (returns None)
            self.assertIsNone(hn.reader_suggestion_ownership(None, _mk_reader("dev.admin@synth.example"), is_fixture=True))

            # Unmatched real non-fixture reader fails closed (empty ownership dict -> 0 alerts!)
            unmatched = hn.reader_suggestion_ownership(None, _mk_reader("stranger@synth.example"), is_fixture=False)
            self.assertIsNotNone(unmatched)
            self.assertEqual(
                [a for a in alerts if hn.suggestion_row_owned_by_reader(a[0], a[1], unmatched)],
                [],
            )

            # Empty staff directory for real non-fixture reader ALSO fails closed
            with patch.object(hn, "_load_staff_rows", return_value=[]):
                empty_dir = hn.reader_suggestion_ownership(None, _mk_reader("casey@synth.example"), is_fixture=False)
                self.assertIsNotNone(empty_dir)
                self.assertEqual(
                    [a for a in alerts if hn.suggestion_row_owned_by_reader(a[0], a[1], empty_dir)],
                    [],
                )

            # Non-operational / IT / Exec / Production staff get empty tokens & 0 alerts (no 2-letter collision!)
            for em in ("dev.admin@synth.example", "gm.lead@synth.example", "prod.mgr@synth.example",
                       "ap.clerk@synth.example", "qa.mgr@synth.example"):
                own = hn.reader_suggestion_ownership(None, _mk_reader(em))
                self.assertEqual(own["po_tokens"], frozenset(), em)
                self.assertEqual(
                    [a for a in alerts if hn.suggestion_row_owned_by_reader(a[0], a[1], own)],
                    [],
                    em,
                )

            # Casey: matches explicit purchaser="casey" (NOT 2-letter "cb") + unassigned CS orders, 0 Finance margin
            casey_own = hn.reader_suggestion_ownership(None, _mk_reader("casey@synth.example"))
            self.assertEqual(
                [a for a in alerts if hn.suggestion_row_owned_by_reader(a[0], a[1], casey_own)],
                [("po_late", "casey"), ("customer_order_late", "")],
            )

            # Taylor (Sourcing & Procurement Coordinator): unassigned PO only
            buyer_own = hn.reader_suggestion_ownership(None, _mk_reader("buyer@synth.example"))
            self.assertEqual(
                [a for a in alerts if hn.suggestion_row_owned_by_reader(a[0], a[1], buyer_own)],
                [("po_late", "")],
            )

            # Samira (Finance): all negative-margin alerts only
            fin_own = hn.reader_suggestion_ownership(None, _mk_reader("fin@synth.example"))
            self.assertEqual(
                [a for a in alerts if hn.suggestion_row_owned_by_reader(a[0], a[1], fin_own)],
                [("negative_margin", "elen"), ("negative_margin", "ml")],
            )

            # Elena (Account Executive): her own negative-margin & customer orders only
            ae_own = hn.reader_suggestion_ownership(None, _mk_reader("acct.exec@synth.example"))
            self.assertEqual(
                [a for a in alerts if hn.suggestion_row_owned_by_reader(a[0], a[1], ae_own)],
                [("negative_margin", "elen"), ("customer_order_late", "elen"), ("customer_order_late", "")],
            )

    def test_alert_suggestion_items_strictly_narrows_routing_and_fails_closed_on_owner_db_error(self) -> None:
        now = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
        rows = [
            {"rule": "po_late", "kind": "po_late", "handle": "po://1", "why": "PO9001 late", "since": now, "record_table": "purchase_orders"},
            {"rule": "po_late", "kind": "po_late", "handle": "po://2", "why": "PO9002 late", "since": now, "record_table": "purchase_orders"},
            {"rule": "negative_margin", "kind": "negative_margin", "handle": "so://1", "why": "OR9001 lost cost", "since": now, "record_table": "sales_orders"},
        ]
        counts = {"po_late": 2, "negative_margin": 1}
        runs = {"po_late": (True, now), "negative_margin": (True, now)}
        exec_scope = page_sql.ReaderScope(
            visit=None,
            routing=bf.Routing(departments=frozenset({"EXEC"}), role="admin", basis="employee", is_owner=True),
            enabled=(),
            rules=None,
        )
        cs_only_scope = page_sql.ReaderScope(
            visit=None,
            routing=bf.Routing(departments=frozenset({"ACCTMGMT"}), role="employee", basis="employee", is_owner=False),
            enabled=(),
            rules=None,
        )
        with patch.object(hn, "_load_staff_rows", return_value=SYNTH_STAFF), \
                patch.object(page_sql, "alerts_read", return_value=(counts, rows, {}, runs)), \
                patch.object(page_sql, "_suggestion_record_owners", return_value={"po://1": "casey", "po://2": "", "so://1": "elen"}):
            with patch.object(page_sql, "reader_scope", return_value=exec_scope):
                dev_out = page_sql.alert_suggestion_items(None, _mk_reader("dev.admin@synth.example"), {"po_late", "negative_margin"})
                self.assertEqual(dev_out["items"], [])
                buyer_out = page_sql.alert_suggestion_items(None, _mk_reader("buyer@synth.example"), {"po_late", "negative_margin"})
                self.assertEqual([i["object_id"] for i in buyer_out["items"]], ["po://2"])
                casey_out = page_sql.alert_suggestion_items(None, _mk_reader("casey@synth.example"), {"po_late", "negative_margin"})
                self.assertEqual([i["object_id"] for i in casey_out["items"]], ["po://1"])

            # Strictly narrowing: if routing does NOT route po_late, buyer never gets po_late widened in
            with patch.object(page_sql, "reader_scope", return_value=cs_only_scope):
                narrow_out = page_sql.alert_suggestion_items(None, _mk_reader("buyer@synth.example"), {"po_late"})
                self.assertEqual(narrow_out["items"], [])

        # Fail closed when _suggestion_record_owners returns None (DB lookup error)
        with patch.object(hn, "_load_staff_rows", return_value=SYNTH_STAFF), \
                patch.object(page_sql, "reader_scope", return_value=exec_scope), \
                patch.object(page_sql, "alerts_read", return_value=(counts, rows, {}, runs)), \
                patch.object(page_sql, "_suggestion_record_owners", return_value=None):
            err_out = page_sql.alert_suggestion_items(None, _mk_reader("buyer@synth.example"), {"po_late"})
            self.assertEqual((err_out["status"], err_out["items"], err_out["complete"]), ("unavailable", [], False))


class LowSignalFyiAndCasualPingTests(unittest.TestCase):
    """Bug #3: passive FYI link shares and vague internal chat pings stay out of Needs you /
    Decisions, while 100% of attachments, deadline reviews, urgent calls, external emails,
    and real business asks remain."""

    def test_filters_passive_fyi_link_drops_and_vague_internal_chat_pings(self) -> None:
        junk = [
            {
                "channel": "teams",
                "summary": "Teammate asks you to go through three encryption links.",
                "message": "https://docs.example/a\nhttps://docs.example/b\nKindly go through these",
                "ask": "Say when you will go through the links",
                "options": [{"label": "This week", "reply": "Will read this week."}],
            },
            {
                "channel": "teams",
                "summary": "Colleague shared two articles for your reading",
                "message": "FYI\nhttps://blog.example/post-1",
                "ask": "",
            },
            {
                "channel": "teams",
                "summary": "Manager asks in chat for a status update on how the work is looking.",
                "message": "How's it looking",
                "ask": "Confirm before sending: draft prompt.",
            },
            {
                "channel": "teams",
                "summary": "Quick ping",
                "message": "Checking in",
                "ask": "",
            },
        ]
        for item in junk:
            self.assertTrue(aph.is_low_signal_fyi_or_casual_ping(item), item)

    def test_preserves_attachments_reviews_urgent_calls_external_emails_and_real_asks(self) -> None:
        real = [
            # No URL -> could be attached artwork proof or wire form; NEVER drop!
            {
                "channel": "mail",
                "subject": "Artwork proof",
                "summary": "Vendor sent files",
                "message": "Kindly go through these",
                "ask": "",
            },
            # Has attachment -> NEVER drop even with URL!
            {
                "channel": "mail",
                "subject": "Wire form",
                "summary": "Teammate asks you to go through these links",
                "message": "Kindly go through these https://docs.example/a",
                "sources_detail": {"attachments": ["wire.pdf"]},
            },
            # Time/review/SOP/feedback cue -> NEVER drop!
            {
                "channel": "teams",
                "summary": "Teammate asks you to go through the SOP doc for feedback by 3pm",
                "message": "https://docs.example/sop\nKindly go through these",
                "ask": "",
            },
            # Urgent "Call my cell" -> NEVER drop!
            {
                "channel": "teams",
                "summary": "Manager asks you to call his cell",
                "message": "Call my cell",
                "ask": "",
            },
            # External email "Checking in" -> NEVER drop!
            {
                "channel": "mail",
                "subject": "Re: Q4 supply",
                "summary": "Buyer checking in",
                "message": "Checking in",
                "sources_detail": {"side": "customer"},
            },
            # Real approval link with deadline
            {
                "channel": "teams",
                "summary": "Colleague asks you to approve the quote link before Friday",
                "message": "https://docs.example/quote\nCan you approve this by Friday?",
                "ask": "Approve quote?",
                "options": [{"label": "Approve", "reply": "Approved."}],
            },
            # Structured decision
            {
                "channel": "mail",
                "summary": "Buyer asks to confirm qty needed for PO90412",
                "message": "Please confirm qty needed?",
                "ask": "",
                "decisions": [{"question": "Confirm qty?", "options": [{"label": "500"}]}],
            },
            # Explicit due date
            {
                "channel": "teams",
                "summary": "Status check",
                "message": "How's it looking",
                "due_at": "2026-12-05T17:00:00Z",
            },
        ]
        for item in real:
            self.assertFalse(aph.is_low_signal_fyi_or_casual_ping(item), item)

    def test_readings_prompt_explicitly_excludes_passive_fyi_links_and_casual_pings(self) -> None:
        prompt = ar_read.system_prompt()
        self.assertIn("passive FYI link", prompt)
        self.assertIn("casual chat check-ins", prompt)


if __name__ == "__main__":
    unittest.main()
