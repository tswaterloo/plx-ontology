"""Wave 19E regression tests:
1. Chat-reopen speed & reliability:
   - ``ask_reopen_door.kept_out`` materializes int4multirange/text[] casts once (CTE)
     instead of re-parsing per row of ``biz.class_counts``.
   - ``ask_reopen_door._covers`` runs in O(|a| + |b|) time over large multiranges.
   - ``ask_withheld`` does not let ``feedback_grant`` starve ``host_opens`` budget,
     preserves already-spent ``Budget(0)`` fail-closed behavior, and checks multiple
     hosted handles concurrently via ``ask_reopen.hosts_open``.
   - ``door_ahead.read_ahead`` separates ``sharepoint://`` from mail handles so
     ``_set_ahead`` is not defeated by a mixed batch.
2. Home / Assist truth & count parity:
   - Live SQL ``po_late`` alerts never have ``days_late``, due date, or PO label
     overwritten by stale precomputed ``biz.plan_section_items`` trails.
   - ``WorkspaceBackend._precomputed_po_trails`` reconciles stale trail lateness
     against live governed ``biz.purchase_orders`` (respecting reader ACLs).
   - ``ScreensMixin._cached_sidebar_counts`` includes warm ready-to-send suggestions
     in ``assist_ready`` so Home's Assist badge matches ``/assist``'s ``Needs you`` count.
"""
from __future__ import annotations

import contextlib
import json
import threading
import time
import unittest
from datetime import date, datetime, timezone
from types import MethodType, SimpleNamespace as NS

from operating import proactive_suggestions as ps
from operator_api import ask_reopen as ar
from operator_api import ask_reopen_door as ard
from operator_api import backend as be
from operator_api import backend_screens as bs
from operator_api.workspace import door_ahead


class AskReopenSpeedTests(unittest.TestCase):
    def test_covers_linear_time_and_edge_cases(self) -> None:
        # 1,500 disjoint ranges in then, all covered by slightly wider ranges in now
        then_lit = "{" + ",".join(f"[{i * 10},{i * 10 + 5})" for i in range(1500)) + "}"
        now_lit = "{" + ",".join(f"[{i * 10},{i * 10 + 7})" for i in range(1500)) + "}"
        t0 = time.monotonic()
        self.assertTrue(ard._covers(now_lit, then_lit))
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.25, f"_covers took {elapsed:.3f}s on 1500 ranges")

        # Adjacent ranges in now merge to cover a spanning range in then
        self.assertTrue(ard._covers("{[1,5),[5,10)}", "{[2,9)}"))
        # Single missing element fails closed
        self.assertFalse(ard._covers("{[1,5),[6,10)}", "{[2,9)}"))
        # Empty then is always covered by valid now
        self.assertTrue(ard._covers("{}", "{}"))
        self.assertTrue(ard._covers("{[1,3)}", "{}"))
        self.assertFalse(ard._covers("{}", "{[1,3)}"))
        # Invalid / inverted literal fails closed
        self.assertFalse(ard._covers("bad", "{}"))
        self.assertFalse(ard._covers("{}", "bad"))
        self.assertIsNone(ard._ranges("{[5,3)}"))
        self.assertFalse(ard._covers("{}", "{[5,3)}"))
        self.assertFalse(ard._covers("{[5,3)}", "{}"))
        self.assertFalse(ard._covers("{[1,10)}", "{[5,3)}"))

    def test_kept_out_materializes_multirange_once_and_preserves_decisions(self) -> None:
        import psycopg
        from operating.pg import business_views as bv, door
        from operating.tests import pg_testdb

        name, dsn = pg_testdb.create_db()
        try:
            with psycopg.connect(dsn, autocommit=True) as pg:
                pg.execute(f"CREATE SCHEMA {bv.SCHEMA}")
                pg.execute(
                    f"CREATE TABLE {bv.SCHEMA}.{door.COUNTS} "
                    "(view text, access_class integer, col_class integer, rows bigint)"
                )
                pg.execute(
                    f"CREATE TABLE {bv.SCHEMA}.{door.LINEAGE} (view text, handle text)"
                )
                pg.execute(
                    f"INSERT INTO {bv.SCHEMA}.{door.COUNTS} VALUES "
                    "('purchase_orders', 1, 0, 10), ('purchase_orders', 2, 0, 5), "
                    "('sales_orders', 3, 0, 4), ('sales_orders', 4, 0, 0)"
                )
                pg.execute(
                    f"INSERT INTO {bv.SCHEMA}.{door.LINEAGE} VALUES "
                    "('sales_orders', 'h-secret')"
                )
                decided_all = {
                    "settings": {
                        door.HELD: door.ranges([1, 2, 3]),
                        door.DHELD: "{}",
                        "plx.d_hidden": "{}",
                    },
                    "withheld": {},
                    "refused": [],
                }
                self.assertFalse(ard.kept_out(pg, decided_all, None))
                self.assertFalse(ard.kept_out(pg, decided_all, ["purchase_orders"]))

                decided_miss = {
                    **decided_all,
                    "settings": {
                        door.HELD: door.ranges([1, 3]),
                        door.DHELD: "{}",
                        "plx.d_hidden": "{}",
                    },
                }
                self.assertTrue(ard.kept_out(pg, decided_miss, ["purchase_orders"]))
                self.assertFalse(ard.kept_out(pg, decided_miss, ["sales_orders"]))

                decided_hidden = {
                    **decided_all,
                    "settings": {
                        door.HELD: door.ranges([1, 2, 3]),
                        door.DHELD: "{}",
                        "plx.d_hidden": '{"h-secret"}',
                    },
                }
                self.assertTrue(ard.kept_out(pg, decided_hidden, ["sales_orders"]))
                self.assertFalse(ard.kept_out(pg, decided_hidden, ["purchase_orders"]))

                # Verify CTE materialization appears in PG plan
                plan_lines = [
                    r[0]
                    for r in pg.execute(
                        "EXPLAIN WITH h AS MATERIALIZED ("
                        "SELECT NULLIF(%(held)s, '')::int4multirange AS held, "
                        "NULLIF(%(dheld)s, '')::int4multirange AS dheld) "
                        f"SELECT 1 FROM {bv.SCHEMA}.{door.COUNTS} c, h "
                        "WHERE c.rows > 0 AND NOT "
                        "((c.access_class <@ h.held OR c.access_class <@ h.dheld) IS TRUE) LIMIT 1",
                        {"held": door.ranges([1, 2, 3]), "dheld": "{}"},
                    ).fetchall()
                ]
                self.assertTrue(
                    any("CTE Scan on h" in line for line in plan_lines),
                    f"Expected materialized CTE scan in plan: {plan_lines}",
                )
        finally:
            pg_testdb.drop_db(name)

    def test_feedback_grant_latency_does_not_starve_host_opens_budget(self) -> None:
        from operator_api.workspace.object_workspace import ITEM_REFUSED, _withheld

        reads: list[str] = []

        def slow_grant(reader, handles):
            time.sleep(0.25)
            return frozenset(), {h: _withheld(ITEM_REFUSED) for h in handles}

        fake = NS(
            feedback_grant=slow_grant,
            agent_ask=NS(
                serves=lambda s: True,
                read_source=lambda s, h, o: (reads.append(h), {"text": "ok"})[1],
            ),
            _original_reads=lambda r: contextlib.nullcontext(),
        )
        for name in ("ask_withheld", "_host_opens"):
            setattr(fake, name, MethodType(getattr(be.WorkspaceBackend, name), fake))

        reader = NS(key="staff:test", session=None)
        # Budget starts at 0.20s, feedback_grant takes 0.25s — without budget preservation
        # host_opens would immediately see left <= 0.05 and return UNDECIDED.
        live_budget = ar.Budget(0.20)
        self.assertIsNone(
            fake.ask_withheld(reader, ["sharepoint://site/doc@1"], budget=live_budget)
        )
        self.assertEqual(reads, ["sharepoint://site/doc@1"])

        # An already-spent budget (Budget(0)) MUST remain fail-closed -> UNDECIDED.
        reads.clear()
        spent = ar.Budget(0.0)
        self.assertEqual(
            fake.ask_withheld(reader, ["sharepoint://site/doc@2"], budget=spent),
            ar.UNDECIDED,
        )
        self.assertEqual(reads, [])

    def test_hosts_open_checks_concurrently_and_preserves_revocation(self) -> None:
        from operator_api.workspace.object_workspace import ITEM_REFUSED, _withheld

        refused: set[str] = set()
        seen_lock = threading.Lock()
        seen: list[str] = []

        def host_read(session, handle, offset):
            time.sleep(0.15)
            with seen_lock:
                seen.append(handle)
            if handle in refused:
                raise KeyError("revoked")
            return {"text": "ok"}

        fake = NS(
            feedback_grant=lambda r, hs: (
                frozenset(),
                {h: _withheld(ITEM_REFUSED) for h in hs},
            ),
            agent_ask=NS(serves=lambda s: True, read_source=host_read),
            _original_reads=lambda r: contextlib.nullcontext(),
        )
        for name in ("ask_withheld", "_host_opens"):
            setattr(fake, name, MethodType(getattr(be.WorkspaceBackend, name), fake))

        reader = NS(key="staff:conc", session=None)
        handles = [f"sharepoint://site/f{i}@1" for i in range(6)]
        t0 = time.monotonic()
        res = fake.ask_withheld(reader, handles, budget=ar.Budget(4.0))
        elapsed = time.monotonic() - t0
        self.assertIsNone(res)
        self.assertEqual(set(seen), set(handles))
        # 6 x 0.15s serially would be >= 0.90s; concurrent in 8-worker pool is ~0.15-0.30s
        self.assertLess(elapsed, 0.65, f"Expected concurrent host checks, took {elapsed:.3f}s")

        # Revocation on next open is seen immediately (YES is never cached)
        refused.add(handles[-1])
        seen.clear()
        self.assertEqual(
            fake.ask_withheld(reader, handles, budget=ar.Budget(4.0)),
            ar.SOURCE_CLOSED,
        )
        self.assertIn(handles[-1], seen)

    def test_hosts_open_rolling_window_respects_per_reader_semaphore_2(self) -> None:
        from operator_api.workspace.object_workspace import ITEM_REFUSED, _withheld

        sem = threading.BoundedSemaphore(2)
        state_lock = threading.Lock()
        active = 0
        peak = 0
        seen: list[str] = []

        @contextlib.contextmanager
        def original_reads(_reader):
            # Strict non-blocking acquire mirrors ORIGINAL_READS_PER_READER = 2 without
            # allowing >2 concurrent host checks to contend/timeout into false SOURCE_CLOSED.
            if not sem.acquire(blocking=False):
                raise RuntimeError("workbench_busy")
            try:
                yield
            finally:
                sem.release()

        def host_read(_session, handle, _offset):
            nonlocal active, peak
            with state_lock:
                active += 1
                peak = max(peak, active)
            try:
                time.sleep(0.06)
                with state_lock:
                    seen.append(handle)
                return {"text": "ok"}
            finally:
                with state_lock:
                    active -= 1

        fake = NS(
            feedback_grant=lambda r, hs: (
                frozenset(),
                {h: _withheld(ITEM_REFUSED) for h in hs},
            ),
            agent_ask=NS(serves=lambda s: True, read_source=host_read),
            _original_reads=original_reads,
        )
        for name in ("ask_withheld", "_host_opens"):
            setattr(fake, name, MethodType(getattr(be.WorkspaceBackend, name), fake))

        reader = NS(key="staff:sem2", session=None)
        handles = [f"sharepoint://site/s{i}@1" for i in range(8)]
        self.assertIsNone(fake.ask_withheld(reader, handles, budget=ar.Budget(4.0)))
        self.assertEqual(set(seen), set(handles))
        self.assertLessEqual(peak, 2)
        self.assertEqual(peak, 2)

    def test_door_ahead_splits_sharepoint_from_mail_for_set_ahead(self) -> None:
        calls: list[list[str]] = []

        def gate(actor, handle):
            return True

        gate.prefetch = lambda actor, hs: calls.append(list(hs))  # type: ignore[attr-defined]
        mixed = [
            "graph-mail://box/m1@1",
            "graph-mail://box/m2@1",
            "sharepoint://drive/f1@1",
            "api://public.po/1@1",
        ]
        self.assertTrue(
            door_ahead.read_ahead(
                gate, "actor", mixed, ("graph-mail://", "sharepoint://", "original://")
            )
        )
        self.assertEqual(
            calls,
            [["graph-mail://box/m1@1", "graph-mail://box/m2@1"], ["sharepoint://drive/f1@1"]],
        )


class HomeAssistParityTests(unittest.TestCase):
    def test_live_alert_days_late_never_overwritten_by_stale_trail(self) -> None:
        oid = 'PurchaseOrder:bc.purchase_orders:{"id":"41d2dd81-f57e-f111-8070-70a8a50a3146"}'
        handle = (
            "bc://production/fbd2ba74-f148-f111-b476-7ced8db443c4/purchaseOrders/"
            "41d2dd81-f57e-f111-8070-70a8a50a3146@ae9590e2cdcedba5-2124"
        )
        live_alert = {
            "rank": 1,
            "id": f"alert:po_late:{handle}:",
            "event_type": "po_late",
            "evidence": "live",
            "object_id": oid,
            "object_type": "PurchaseOrder",
            "counterpart": "Ningbo Passen Packaging Products Co. Ltd",
            "summary": (
                "PO4837 from Ningbo Passen Packaging Products Co. Ltd is 256 days past its "
                "requested date of Mar 22, 2026."
            ),
            "days": 256,
            "facts": {
                "due_date": {"value": "2026-03-22", "basis": "requested", "citation": handle},
            },
            "citations": [handle],
            "next_action": {"text": "Ask the supplier for a confirmed date.", "rule": "po_late"},
        }
        stale_trail = {
            "kind": "purchase_order",
            "built_at": "2026-11-24T05:03:50Z",
            "trails": [
                {
                    "subject": {"object_id": oid, "label": "PO100090"},
                    "state": "late",
                    "days_late": 133,
                    "due": {
                        "date": "2026-07-14",
                        "basis": "requested",
                        "source": {"handle": handle + "#line", "label": "BC line", "system": "BC"},
                    },
                    "vendor_number": {
                        "value": "PO4837",
                        "source": {"handle": handle, "label": "Portal PO", "system": "Portal"},
                    },
                    "verdict": "Late: open on 2026-11-24, past the requested-by date 2026-07-14 (133 days).",
                    "eta": {"state": "not_determined", "text": "Not determined.", "source": None},
                    "steps": [],
                    "next_action": None,
                    "hidden_steps": 0,
                    "may_hide_more": False,
                    "not_found": [],
                }
            ],
        }
        built = ps.build(
            [live_alert],
            labels={oid: "PO100090"},
            trails={oid: stale_trail},
            late_drafts={},
            supplier_contacts={
                oid: {
                    "name": "Ningbo Passen Packaging Products Co. Ltd",
                    "address": "sales7@passenpack.com",
                    "basis": "Supplier email address on record.",
                }
            },
        )
        card = built["suggestions"][0]
        # Headline, impact, and subject label match Home's live governed PO4837 / 256 days
        self.assertEqual(card["impact"]["days_late"], 256)
        self.assertEqual(card["subject"]["label"], "PO4837")
        self.assertIn("PO4837 is 256 days late", card["headline"])
        self.assertNotIn("133 days", card["headline"])
        # Draft body uses the governed requested date (Mar 22), not stale Jul 14
        self.assertIn("22 Mar", card["draft"]["body"])
        self.assertNotIn("14 Jul", card["draft"]["body"])
        # Reasoning never contradicts itself with stale 133-day / 2026-07-14 lines
        reasons_text = " ".join(r["text"] for r in card["reasoning"])
        self.assertIn("256 days", reasons_text)
        self.assertNotIn("133 days", reasons_text)
        self.assertNotIn("2026-07-14", reasons_text)

    def test_precomputed_po_trails_reconciles_against_live_biz_purchase_orders(self) -> None:
        import psycopg
        from operating.page_reads import pool_for
        from operating.tests import pg_testdb

        name, dsn = pg_testdb.create_db()
        oid_ok = 'PurchaseOrder:bc.purchase_orders:{"id":"po-open-1"}'
        oid_denied = 'PurchaseOrder:bc.purchase_orders:{"id":"po-secret-2"}'
        h_ok = "bc://production/co/purchaseOrders/po-open-1@v1"
        h_denied = "bc://production/co/purchaseOrders/po-secret-2@v1"
        try:
            with psycopg.connect(dsn, autocommit=True) as pg:
                pg.execute("CREATE SCHEMA biz")
                pg.execute(
                    "CREATE TABLE biz.plan_section_items "
                    "(record_id text, section text, payload jsonb, comm_handles text[], built_at timestamptz)"
                )
                pg.execute(
                    "CREATE TABLE biz.lineage (view text, handle text, object_ids text[])"
                )
                pg.execute(
                    "CREATE TABLE biz.purchase_orders ("
                    "po_number text, supplier_po_number text, requested_date date, "
                    "days_late integer, verdict text, as_of date, handle text)"
                )
                stale_payload_ok = {
                    "family": "po_trail",
                    "raw": {
                        "subject": oid_ok,
                        "label": "PO100090",
                        "state": "late",
                        "days_late": 133,
                        "due": {"date": "2026-07-14", "basis": "requested", "handle": h_ok},
                        "verdict": "Late: open on 2026-11-24, past the requested-by date 2026-07-14 (133 days).",
                        "steps": [],
                    },
                }
                stale_payload_denied = {
                    "family": "po_trail",
                    "raw": {
                        "subject": oid_denied,
                        "label": "PO-SEC",
                        "state": "late",
                        "days_late": 10,
                        "verdict": "Late: open on 2026-11-24 (10 days).",
                        "steps": [],
                    },
                }
                built_old = datetime(2026, 11, 24, 5, 0, tzinfo=timezone.utc)
                pg.execute(
                    "INSERT INTO biz.plan_section_items VALUES (%s, 'trail', %s::jsonb, %s, %s)",
                    (oid_ok, json.dumps(stale_payload_ok), [], built_old),
                )
                pg.execute(
                    "INSERT INTO biz.plan_section_items VALUES (%s, 'trail', %s::jsonb, %s, %s)",
                    (oid_denied, json.dumps(stale_payload_denied), [], built_old),
                )
                pg.execute(
                    "INSERT INTO biz.lineage VALUES ('purchase_orders', %s, %s), ('purchase_orders', %s, %s)",
                    (h_ok, [oid_ok], h_denied, [oid_denied]),
                )
                pg.execute(
                    "INSERT INTO biz.purchase_orders VALUES "
                    "('PO4837', 'PO4837', %s, 256, 'late', %s, %s), "
                    "('PO-SECRET', 'PO-SECRET', %s, 99, 'late', %s, %s)",
                    (date(2026, 3, 22), date(2026, 12, 3), h_ok,
                     date(2026, 8, 26), date(2026, 12, 3), h_denied),
                )

            pool = pool_for(dsn)

            from operator_api import models as m

            class FakeBackend:
                pg_dsn = dsn

                def pg(self):
                    return pool

                def _source(self, _view, handle, openable=None):
                    return m.Source(
                        system="BC",
                        handle=handle,
                        label="BC purchase order",
                        open_url=f"/source?handle={handle}",
                    )

            FakeBackend._precomputed_po_trails = be.WorkspaceBackend._precomputed_po_trails

            def fake_decide(handles):
                return {h: ({"reason": "not_granted"} if h == h_denied else None) for h in handles}

            view = NS(
                _request=contextlib.nullcontext,
                access=NS(decide=fake_decide, grant=lambda: (lambda _k: True, frozenset())),
                actor=NS(tenant="plx", principals=("staff:u1",)),
            )
            trails = FakeBackend()._precomputed_po_trails(
                view, [oid_ok, oid_denied], {oid_ok: "PO100090", oid_denied: "PO-SEC"}
            )
            po_ok = trails[oid_ok]["trails"][0]
            self.assertEqual(po_ok["days_late"], 256)
            self.assertEqual(po_ok["due"]["date"], "2026-03-22")
            self.assertEqual(po_ok["subject"]["label"], "PO4837")
            self.assertIn("256 days", po_ok["verdict"])

            # Denied handle must NOT receive live PO reconciliation (ACL fail-closed)
            po_denied = trails[oid_denied]["trails"][0]
            self.assertEqual(po_denied["days_late"], 10)
            self.assertNotIn("PO-SECRET", po_denied["subject"]["label"])
        finally:
            with contextlib.suppress(Exception):
                pool_for(dsn).close()
            pg_testdb.drop_db(name)

    def test_precomputed_po_trails_col_class_and_strict_decide_fail_closed(self) -> None:
        import psycopg
        from operating.page_reads import pool_for
        from operating.tests import pg_testdb
        from operator_api import models as m

        name, dsn = pg_testdb.create_db()
        oid_masked = 'PurchaseOrder:bc.purchase_orders:{"id":"po-masked"}'
        oid_col_refused = 'PurchaseOrder:bc.purchase_orders:{"id":"po-col-refused"}'
        oid_col_ok = 'PurchaseOrder:bc.purchase_orders:{"id":"po-col-ok"}'
        oid_omitted = 'PurchaseOrder:bc.purchase_orders:{"id":"po-omitted"}'
        h_masked = "bc://production/co/purchaseOrders/po-masked@v1"
        h_col_refused = "bc://production/co/purchaseOrders/po-col-refused@v1"
        h_col_ok = "bc://production/co/purchaseOrders/po-col-ok@v1"
        h_omitted = "bc://production/co/purchaseOrders/po-omitted@v1"
        mail_secret = "graph-mail://box/secret-eta@v1"
        mail_open = "graph-mail://box/open-eta@v1"
        try:
            with psycopg.connect(dsn, autocommit=True) as pg:
                pg.execute("CREATE SCHEMA biz")
                pg.execute(
                    "CREATE TABLE biz.plan_section_items "
                    "(record_id text, section text, payload jsonb, comm_handles text[], built_at timestamptz)"
                )
                pg.execute(
                    "CREATE TABLE biz.lineage "
                    "(view text, handle text, object_ids text[], col_objects jsonb, cites jsonb)"
                )
                pg.execute(
                    "CREATE TABLE biz.purchase_orders ("
                    "po_number text, supplier_po_number text, requested_date date, "
                    "days_late integer, verdict text, as_of date, handle text, col_class integer)"
                )
                built_old = datetime(2026, 11, 24, 5, 0, tzinfo=timezone.utc)
                for oid, label in (
                    (oid_masked, "PO-M"),
                    (oid_col_refused, "PO-R"),
                    (oid_col_ok, "PO-OK"),
                    (oid_omitted, "PO-OM"),
                ):
                    payload = {
                        "family": "po_trail",
                        "raw": {
                            "subject": oid,
                            "label": label,
                            "state": "late",
                            "days_late": 10,
                            "verdict": "Late: open on 2026-11-24 (10 days).",
                            "steps": [],
                        },
                    }
                    pg.execute(
                        "INSERT INTO biz.plan_section_items VALUES (%s, 'trail', %s::jsonb, %s, %s)",
                        (oid, json.dumps(payload), [], built_old),
                    )
                pg.execute(
                    "INSERT INTO biz.lineage VALUES "
                    "('purchase_orders', %s, %s, '{}'::jsonb, '{}'::jsonb), "
                    "('purchase_orders', %s, %s, %s::jsonb, %s::jsonb), "
                    "('purchase_orders', %s, %s, %s::jsonb, %s::jsonb), "
                    "('purchase_orders', %s, %s, '{}'::jsonb, '{}'::jsonb)",
                    (
                        h_masked, [oid_masked],
                        h_col_refused, [oid_col_refused],
                        json.dumps({"requested_date": ["Email:1"]}),
                        json.dumps({"requested_date": [mail_secret, "date"]}),
                        h_col_ok, [oid_col_ok],
                        json.dumps({"requested_date": ["Email:2"]}),
                        json.dumps({"requested_date": [mail_open, "date"]}),
                        h_omitted, [oid_omitted],
                    ),
                )
                pg.execute(
                    "INSERT INTO biz.purchase_orders VALUES "
                    "('PO-M-LIVE', 'PO-M-LIVE', %s, 99, 'late', %s, %s, 7), "
                    "('PO-R-LIVE', 'PO-R-LIVE', %s, 88, 'late', %s, %s, 0), "
                    "('PO-OK-LIVE', 'PO-OK-LIVE', %s, 77, 'late', %s, %s, 0), "
                    "('PO-OM-LIVE', 'PO-OM-LIVE', %s, 66, 'late', %s, %s, 0)",
                    (
                        date(2026, 8, 1), date(2026, 12, 3), h_masked,
                        date(2026, 9, 1), date(2026, 12, 3), h_col_refused,
                        date(2026, 9, 15), date(2026, 12, 3), h_col_ok,
                        date(2026, 9, 20), date(2026, 12, 3), h_omitted,
                    ),
                )

            pool = pool_for(dsn)

            class FakeBackend:
                pg_dsn = dsn

                def pg(self):
                    return pool

                def _source(self, _view, handle, openable=None):
                    return m.Source(
                        system="BC", handle=handle, label="BC PO",
                        open_url=f"/source?handle={handle}",
                    )

            FakeBackend._precomputed_po_trails = be.WorkspaceBackend._precomputed_po_trails

            def fake_decide(handles):
                out_d = {}
                for h in handles:
                    if h == h_omitted:
                        continue  # omitted key MUST fail closed, never treated as None/allowed
                    out_d[h] = {"reason": "item_refused"} if h == mail_secret else None
                return out_d

            view = NS(
                _request=contextlib.nullcontext,
                access=NS(decide=fake_decide, grant=lambda: (lambda _k: True, frozenset())),
                actor=NS(tenant="plx", principals=("staff:u1",)),
            )
            trails = FakeBackend()._precomputed_po_trails(
                view,
                [oid_masked, oid_col_refused, oid_col_ok, oid_omitted],
                {oid_masked: "PO-M", oid_col_refused: "PO-R", oid_col_ok: "PO-OK", oid_omitted: "PO-OM"},
            )
            # col_class != 0 without verifiable cites -> fail closed (stays at stale 10)
            self.assertEqual(trails[oid_masked]["trails"][0]["days_late"], 10)
            # col_objects cites refused mail -> fail closed (stays at stale 10)
            self.assertEqual(trails[oid_col_refused]["trails"][0]["days_late"], 10)
            # decide() omitted handle -> fail closed (stays at stale 10)
            self.assertEqual(trails[oid_omitted]["trails"][0]["days_late"], 10)
            # col_objects cites cleared mail -> reconciles live to 77 days
            self.assertEqual(trails[oid_col_ok]["trails"][0]["days_late"], 77)
            self.assertEqual(trails[oid_col_ok]["trails"][0]["due"]["date"], "2026-09-15")
        finally:
            with contextlib.suppress(Exception):
                pool_for(dsn).close()
            pg_testdb.drop_db(name)

    def test_cached_sidebar_counts_includes_warm_ready_suggestions(self) -> None:
        drafts = NS(items=[NS(kind="reply")])
        sugs = NS(
            items=[
                # Ready vendor chase (addressed email)
                NS(acknowledged=False, draft=NS(audience="vendor", to=NS(address="a@vendor.com"))),
                # Ready internal margin review
                NS(acknowledged=False, draft=NS(audience="internal", to=None)),
                # Unaddressed customer draft -> NOT ready to send
                NS(acknowledged=False, draft=NS(audience="customer", to=NS(address=None))),
                # Acknowledged -> NOT counted
                NS(acknowledged=True, draft=NS(audience="internal", to=None)),
            ]
        )

        class FakeScreens(bs.ScreensMixin):
            def _held_good(self, key):
                if key[2] == ("assist_drafts", False, "mine"):
                    return ("ts", drafts)
                if key[2] == ("suggestions",):
                    return ("ts", sugs)
                return None

            def assist_jobs(self, _reader):
                return {"jobs": [{"pieces": [{"status": "prepared", "decision": None}]}]}

        _home, assist_ready = FakeScreens()._cached_sidebar_counts(NS(key="r1", mode="dev"))
        # 1 job + 1 inbox reply + 2 ready-to-send unacknowledged suggestions = 4
        self.assertEqual(assist_ready, 4)


if __name__ == "__main__":
    unittest.main()
