"""Wave 30A Pass J P0/P1 regression tests:
1. prepared_area._pw_mail_attachment logs a WARNING on PermissionError instead of silently
   swallowing it.
2. team_view.TeamViewMixin.team_person uses the directory-bound people_guard() +
   feedback._excluded_address() so internal/external non-excluded counterparts are kept,
   excluded people and unknown tenant-domain addresses are blocked, and unbound/missing
   directories fail closed.
3. record_state_tools (plx.po_lifecycle, plx.production, plx.projects, plus their live SQL
   fallbacks) keep the combined serialized payload (envelope + items/pos + _table) strictly
   under 36_000 chars on every page without losing any entry across pagination.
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
from operator_api import record_state_tools as rst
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


class RecordStateToolsPayloadCeilingTest(unittest.TestCase):
    """Pass J P1: combined serialized payload (envelope + pos/items + _table) must ALWAYS
    stay strictly < 36_000 chars across po_lifecycle, production, and projects."""

    CEILING = 36_000

    def _reader(self) -> SimpleNamespace:
        return SimpleNamespace(
            key="r",
            session=SimpleNamespace(
                principals=["box-ross"],
                identities=[],
                subject_oid=None,
                view_as=True,
            ),
        )

    def _assert_paged_under_ceiling(self, fetch_page, list_key: str | None, expected_total: int) -> None:
        offset: int | None = 0
        seen = 0
        pages = 0
        while offset is not None:
            got = fetch_page(offset)
            self.assertTrue(got["ok"], got)
            raw = json.dumps(got, default=str)
            self.assertLess(
                len(raw),
                self.CEILING,
                f"page {pages} (offset={offset}) serialized to {len(raw)} chars >= {self.CEILING}",
            )
            rows = got["rows"]
            if list_key is not None:
                self.assertEqual(len(got[list_key]), len(rows))
            seen += len(rows)
            pages += 1
            nxt = got["next_offset"]
            if nxt is not None:
                self.assertGreater(nxt, offset)
            offset = nxt
        self.assertEqual(seen, expected_total)
        self.assertGreater(pages, 1, "expected multi-page dataset to exercise ceiling")

    def test_po_lifecycle_stays_under_36k_and_preserves_pos_and_table(self) -> None:
        from dataclasses import dataclass, field

        @dataclass
        class _Cit:
            handle: str
            label: str
            date: str
            snippet: str

        @dataclass
        class _Step:
            step: str
            state: str
            date: str
            detail: str
            confidence: str
            citations: list[_Cit] = field(default_factory=list)

        @dataclass
        class _Update:
            key: str
            kind: str
            title: str
            reason: str
            system: str
            change: dict
            flag: str
            citations: list[_Cit] = field(default_factory=list)

        @dataclass
        class _Item:
            po_handle: str
            po_number: str
            supplier_po_number: str
            portal_po_number: str
            supplier: str
            status: str
            stage: str
            order_date: str
            eta_date: str
            open_url: str
            mailboxes: list[str]
            steps: list[_Step]
            updates: list[_Update]

        items = []
        for i in range(60):
            cit = _Cit(
                handle=f"graph-mail://box-ross/msg-{i:04d}@ck",
                label=f"Supplier confirmation {i}",
                date="2026-12-01",
                snippet="Confirmed shipment for PO with tracking and pallet breakdown " + ("x" * 120),
            )
            items.append(
                _Item(
                    po_handle=f"api://portal.po/{i:04d}@v1",
                    po_number=f"PO{100000 + i}",
                    supplier_po_number=f"SUP-{i:04d}",
                    portal_po_number=f"P-{i:04d}",
                    supplier=f"Acme Packaging Supply Corp #{i}",
                    status="open",
                    stage="awaiting_ack",
                    order_date="2026-11-15",
                    eta_date="2026-12-10",
                    open_url=f"https://portal.example/po/{i}",
                    mailboxes=["box-ross"],
                    steps=[
                        _Step("ordered", "recorded", "2026-11-15", "Issued", "high", [cit]),
                        _Step("acknowledged", "found", "2026-11-16", "Acked", "high", [cit]),
                    ],
                    updates=[
                        _Update(
                            key=f"u-{i}",
                            kind="eta",
                            title="Update ETA",
                            reason="Supplier email updated ETA " + ("y" * 80),
                            system="portal",
                            change={"eta": "2026-12-10"},
                            flag="",
                            citations=[cit],
                        )
                    ],
                )
            )
        report = SimpleNamespace(as_of=date(2026, 12, 4), events_status="ok", items=items)

        def fake_lifecycle_po(item, is_mine):
            return SimpleNamespace(
                po_number=item.po_number,
                supplier_po_number=item.supplier_po_number,
                portal_po_number=item.portal_po_number,
                supplier=item.supplier,
                status=item.status,
                stage=item.stage,
                order_date=item.order_date,
                eta_date=item.eta_date,
                mine=is_mine,
                po_handle=item.po_handle,
                open_url=item.open_url,
                steps=item.steps,
                updates=item.updates,
            )

        with mock.patch("operator_api.purchasing_routes.lifecycle_report", return_value=report), \
                mock.patch("operator_api.purchasing_routes._lifecycle_po", side_effect=fake_lifecycle_po), \
                mock.patch("operator_api.purchasing_routes.my_pos", return_value=SimpleNamespace(
                    evaluated=len(items),
                    counts={"awaiting_ack": len(items)},
                    groups={"awaiting_ack": [fake_lifecycle_po(it, True) for it in items]},
                )):
            self._assert_paged_under_ceiling(
                lambda off: rst.po_lifecycle(SimpleNamespace(), self._reader(), {"scope": "all", "offset": off}),
                "pos",
                len(items),
            )

    def test_production_sections_stay_under_36k(self) -> None:
        from dataclasses import dataclass

        @dataclass
        class _Run:
            code: str
            kind: str
            product: str
            scheduled_date: str
            week: str
            verdict: str
            verdict_label: str
            batch_code: str
            order_ref: str
            status: str
            handle: str
            checks: list[dict]

        @dataclass
        class _Hold:
            batch_code: str
            product: str
            made_date: str
            days_waiting: int
            blocked_orders: list[str]
            waiting_runs: list[str]
            tested_by: str
            checked_by: str
            stale: bool
            handle: str

        @dataclass
        class _Order:
            order_number: str
            customer: str
            risk: str
            required_date: str
            days: int
            value: str
            currency: str
            why: str
            stale: bool
            handle: str

        @dataclass
        class _Blocker:
            category: str
            severity: str
            title: str
            why: str
            owner_name: str
            age_days: int
            due_date: str
            impact: str
            stale: bool
            handle: str

        runs = [
            _Run(
                code=f"RUN-{i:04d}",
                kind="fill",
                product=f"Botanical Shampoo Formula #{i} " + ("A" * 80),
                scheduled_date="2026-12-05",
                week="this_week",
                verdict="blocked",
                verdict_label="Waiting on bulk and QC release " + ("B" * 60),
                batch_code=f"B-{i:04d}",
                order_ref=f"SO-{i:04d}",
                status="open",
                handle=f"api://portal.run/{i:04d}@v1",
                checks=[
                    {"key": "bulk", "state": "blocked", "label": "Bulk lot still mixing " + ("C" * 50)},
                    {"key": "qc", "state": "waiting", "label": "Micro test pending " + ("D" * 50)},
                    {"key": "materials", "state": "ready", "label": "All components in stock"},
                ],
            )
            for i in range(80)
        ]
        holds = [
            _Hold(
                batch_code=f"LOT-{i:04d}",
                product=f"Conditioner Base #{i} " + ("P" * 80),
                made_date="2026-11-20",
                days_waiting=14,
                blocked_orders=[f"SO-{i:04d}-A", f"SO-{i:04d}-B"],
                waiting_runs=[f"RUN-{i:04d}"],
                tested_by="QA Lab Tech",
                checked_by="QA Lead",
                stale=False,
                handle=f"api://fm.batch/{i:04d}@v1",
            )
            for i in range(90)
        ]
        orders = [
            _Order(
                order_number=f"SO-{10000 + i}",
                customer=f"Customer Account North America #{i} " + ("C" * 70),
                risk="late",
                required_date="2026-11-28",
                days=6,
                value="12345.67",
                currency="USD",
                why="Waiting on packaging delivery and QC release " + ("W" * 80),
                stale=False,
                handle=f"api://portal.so/{i:04d}@v1",
            )
            for i in range(90)
        ]
        blockers = [
            _Blocker(
                category="qc_hold",
                severity="high",
                title=f"QC hold blocking shipment #{i} " + ("T" * 70),
                why="Lab results delayed at external micro testing facility " + ("R" * 80),
                owner_name="Quality Team",
                age_days=8,
                due_date="2026-12-06",
                impact="3 customer orders held ($45,000 USD)",
                stale=False,
                handle=f"api://portal.blocker/{i:04d}@v1",
            )
            for i in range(90)
        ]
        ov = SimpleNamespace(
            as_of=date(2026, 12, 4),
            run_summary=None,
            runs=runs,
            qc_holds=holds,
            inbound=None,
            blockers=blockers,
            stale_blockers=[],
            blocker_summary=sr._mock_schedule_overview().blocker_summary,
            data_notes=[],
        )
        backend = SimpleNamespace(schedule_overview=lambda who: ov)
        with mock.patch("operator_api.schedule_routes._load_overview_for_reader", return_value=ov), \
                mock.patch("operator_api.schedule_routes._orders_for_page", return_value=orders):
            for section, expected_n in (
                ("runs", len(runs)),
                ("qc_holds", len(holds)),
                ("orders_at_risk", len(orders)),
                ("blockers", len(blockers)),
            ):
                with self.subTest(section=section):
                    self._assert_paged_under_ceiling(
                        lambda off, s=section: rst.production(backend, self._reader(), {"section": s, "offset": off}),
                        "items",
                        expected_n,
                    )

    def test_projects_stays_under_36k(self) -> None:
        raw_projects = [
            {
                "id": f"mc:proj-{i:04d}",
                "title": f"Packaging Line Automation Phase #{i} " + ("X" * 80),
                "source": "mc",
                "stage": "blocked",
                "owner": "Operations Lead",
                "collaborators": ["Alice", "Bob", "Carol"],
                "ball_in_court": "Vendor Engineering",
                "waiting_on": "Electrical schematic signoff " + ("Y" * 60),
                "blockers": [{"label": "Control panel lead time extended " + ("Z" * 80)}],
                "progress_pct": 45,
                "measure": {"done": 9, "total": 20},
                "measure_note": "9 of 20 milestones complete",
                "health": "amber",
                "last_activity": "2026-12-03T18:00:00Z",
                "notes": "Detailed project status note " + ("N" * 120),
                "open_url": f"https://mc.example/projects/proj-{i:04d}",
                "open_label": "Open in Mission Control",
            }
            for i in range(80)
        ]

        class _Store:
            def list_projects(self, *a, **k):
                return {
                    "as_of": "2026-12-04",
                    "items": raw_projects,
                    "counts": {"blocked": len(raw_projects)},
                    "source_counts": {"mc": len(raw_projects)},
                    "parts": [{"source": "mc", "status": "ok"}],
                }

        backend = SimpleNamespace()
        with mock.patch("operator_api.projects_routes._store_for", return_value=_Store()):
            self._assert_paged_under_ceiling(
                lambda off: rst.projects(backend, self._reader(), {"offset": off}),
                "items",
                len(raw_projects),
            )


if __name__ == "__main__":
    unittest.main()
