"""Page numbers through the read door (``operating.page_reads`` = ``plx.page``,
``operator_api.page_sql``): every number a page shows equals the SQL truth for a full and a
restricted reader; unknown reads and parameters are refused before any SQL; the reads go
through ``plx.sql``'s own scope code and transaction (no second permission implementation)
on their own pooled connections (never waiting on the store connection's lock); late POs
page without a row lost or repeated at N = 1, 10 and 60. Postgres (the business views
fixture of ``operating.tests.test_business_views`` plus 60 more late POs)."""
from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from operating import ontology_tools_sql as door
from operating import page_reads as pr
from operating.pg import business_views as bv
from operating.pg import sql_views
from operating.tests import test_business_views as tbv
from operating.tests import test_ontology_tools_table as tab
from operator_api import page_sql as ps

FULL, OPS, NOBODY = tab.FULL, tab.OPS, tab.NOBODY
MORE = 60              # more late POs beside the fixture's
FINANCE_EVERY = 5      # every fifth of them finance-marked (OPS may not see it)


def build():
    s = tbv.build()
    # suppliers held once under one name (the fixture's Croda is held under names its copies
    # state differently, so its orders name no supplier: value_copies, never a pick); every
    # fourth order names none, as an order with no supplier link does
    named = [tbv.obj(s, "Supplier", "portal.app_supplier", f"ls{i}",
                     {"name": f"Late Supplier {i}", "code": f"LS{i}"}) for i in range(3)]
    for k in range(MORE):
        due = (tbv.AS_OF - dt.timedelta(days=10 + k)).isoformat()
        tbv.purchase(s, f"pl{k}", f"PO-L{k:02d}", (named + [None])[k % 4], due, [("2", "0")],
                     markings='["finance"]' if k % FINANCE_EVERY == 0 else "[]")
    s.conn.commit()
    return s


from operating.measures import where_sql  # noqa: E402


class PageDoor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from operating.tests import pg_store_mode
        import psycopg
        from operating.pg.migrate import MIGRATIONS_DIR
        # the builders' writes reserve through the one disk budget: a state file of the test's
        # own, never the host's live reservations
        import tempfile
        budget = mock.patch.dict(os.environ, {"PLX_STATE_DIR": tempfile.mkdtemp()})
        budget.start()
        cls.addClassCleanup(budget.stop)
        # the build's disk floor is the host's, not what this module tests
        floor = mock.patch.dict(os.environ, {"PLX_BIZ_MIN_FREE_GB": "0"})
        floor.start()
        cls.addClassCleanup(floor.stop)
        cls.store = build()
        cls.dsn = pg_store_mode._load("", cls.store.conn)
        with psycopg.connect(cls.dsn, autocommit=True) as c:
            for name in ("0038_own_issued_documents.sql", "0040_people_excluded_objects.sql",
                         "0041_business_views.sql"):
                c.execute((MIGRATIONS_DIR / name).read_text())
        bv.build(cls.dsn, None, schema=tbv.SCHEMA, as_of=tbv.AS_OF)
        from operating.pg import generic_records
        # every record's own row (an alert's subject is its name there), as served
        generic_records.build(cls.dsn, bv.SCHEMA, workers=1, uncovered=True, business=True)
        for attempt in range(5):   # the role is the cluster's: parallel modules may race
            try:
                sql_views.install(cls.dsn)
                break
            except psycopg.errors.InternalError:
                time.sleep(0.5 * (attempt + 1))
        with psycopg.connect(cls.dsn, autocommit=True) as c:
            c.execute(f"GRANT {sql_views.ROLE} TO CURRENT_USER")
            c.execute(f"GRANT {sql_views.PAGE_ROLE} TO CURRENT_USER")
            c.execute(f"GRANT {sql_views.PAGE_INTERNAL_ROLE} TO CURRENT_USER")

    def base(self):
        return tbv.BusinessViews.base(self)

    def truth(self, sql, args=()):
        """The business table itself, read as the build's role (no scope)."""
        import psycopg
        with psycopg.connect(self.dsn) as c:
            return c.execute(sql.format(biz=bv.SCHEMA), args).fetchall()

    def page(self, args, actor=FULL, base=None):
        return pr.PageReads(base or self.base()).call(args, actor)

    def plx_sql(self, sql, actor):
        out = door.SqlTool(self.base()).call("plx.sql", {"sql": sql}, actor)
        self.assertNotIn("error", out, out)
        return out

    def late_list(self, actor, limit, offset=0):
        out = self.page({"reads": [{"name": "late_po_list", "params": {"closed": "", "alive": "", 
            "limit": limit, "offset": offset}}]}, actor)
        self.assertNotIn("error", out, out)
        got = out["reads"]["late_po_list"]
        return [r[got["columns"].index("po_number")] for r in got["rows"]]

    # ---- truth: every number equals the SQL truth for each reader ----------------------

    def test_counts_equal_the_sql_truth_for_full_restricted_and_no_reader(self):
        late_all = self.truth("SELECT count(DISTINCT handle) FROM {biz}.purchase_orders "
                              "WHERE " + where_sql("late_purchase_orders"))[0][0]
        orders_all = self.truth("SELECT count(DISTINCT handle) FROM {biz}.sales_orders "
                                "WHERE " + where_sql("late_orders"))[0][0]
        marked = len(range(0, MORE, FINANCE_EVERY)) + 1          # + the fixture's PO-FIN
        self.assertGreaterEqual(late_all, MORE + 2)
        self.assertGreaterEqual(orders_all, 1)
        reads = {"reads": [{"name": "late_po_count", "params": {"closed": "", "alive": ""}}, {"name": "late_order_count"}]}
        for actor, late, orders in ((FULL, late_all, orders_all),
                                    (OPS, late_all - marked, None), (NOBODY, 0, 0)):
            with self.subTest(actor=sorted(actor.principals)):
                t0 = time.monotonic()
                out = self.page(reads, actor)
                ms = (time.monotonic() - t0) * 1000
                self.assertNotIn("error", out, out)
                got = {k: v["rows"][0][0] for k, v in out["reads"].items()}
                self.assertEqual(got["late_po_count"], late)
                if orders is not None:
                    self.assertEqual(got["late_order_count"], orders)
                # the same number plx.sql gives this reader (the same door)
                for name, sql in (("late_po_count", "SELECT count(DISTINCT handle) AS n FROM purchase_orders "
                                   "WHERE " + where_sql("late_purchase_orders")),
                                  ("late_order_count", "SELECT count(DISTINCT handle) AS n "
                                   "FROM sales_orders WHERE " + where_sql("late_orders"))):
                    if actor is NOBODY:
                        continue
                    sql_out = self.plx_sql(sql, actor)
                    self.assertEqual(int(sql_out["rows"][0]["cells"][0]), got[name], (name, sql_out))
                self.assertLess(ms, 2000, f"page reads took {ms:.0f} ms")

    def test_restricted_reader_never_sees_a_row_it_may_not(self):
        full = set(self.late_list(FULL, pr.MAX_ROWS))
        ops = set(self.late_list(OPS, pr.MAX_ROWS))
        hidden = {f"PO-L{k:02d}" for k in range(0, MORE, FINANCE_EVERY)} | {"PO-FIN"}
        self.assertEqual(ops, full - hidden)
        self.assertTrue(hidden <= full)
        out = self.page({"reads": [{"name": "late_po_list", "params": {"closed": "", "alive": "", 
            "limit": pr.MAX_ROWS, "offset": 0}}], "ids": True}, OPS)
        text = json.dumps(out, default=str)
        for word in sorted(hidden) + list(tbv.SECRET):
            self.assertNotIn(word, text)
        self.assertEqual(self.late_list(NOBODY, 10), [])

    def test_late_pos_page_without_loss_or_repeat_at_1_10_60(self):
        truth = [r[0] for r in self.truth(
            "SELECT po_number FROM {biz}.purchase_orders WHERE "
            + where_sql("late_purchase_orders")
            + " ORDER BY days_late DESC NULLS LAST, po_number, handle")]
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.assertEqual(self.late_list(FULL, n), truth[:n])
                walked, offset = [], 0
                while True:
                    got = self.late_list(FULL, n, offset)
                    walked += got
                    offset += len(got)
                    if len(got) < n:
                        break
                self.assertEqual(walked, truth)
                self.assertEqual(len(set(walked)), len(walked))

    def test_ids_open_the_record_of_each_shown_row(self):
        out = self.page({"reads": [{"name": "late_po_list", "params": {"closed": "", "alive": "", 
            "limit": 5, "offset": 0}}], "ids": True}, OPS)
        rows = out["reads"]["late_po_list"]
        handles = [r[rows["columns"].index("handle")] for r in rows["rows"]]
        self.assertEqual(sorted(out["ids"]), sorted(handles))
        for h in handles:
            self.assertEqual(out["ids"][h]["object_type"], "PurchaseOrder")
            self.assertTrue(out["ids"][h]["object_id"].startswith("PurchaseOrder:"))

    # ---- input: unknown or unexpected fails closed --------------------------------------

    def test_unknown_reads_and_parameters_are_refused_before_any_sql(self):
        bad = [
            {}, {"reads": []}, {"reads": "late_po_count"}, {"reads": [{"name": "x"}]},
            {"reads": [{"name": "late_po_count"}], "sql": "SELECT 1"},
            {"reads": [{"name": "late_po_count"}], "ids": "yes"},
            {"reads": [{"name": "late_po_count", "params": {"limit": 1}}]},
            {"reads": [{"name": "late_po_count", "sql": "SELECT 1"}]},
            {"reads": [{"name": "late_po_list", "params": {"limit": 5}}]},
            {"reads": [{"name": "late_po_list", "params": {"limit": 0, "offset": 0}}]},
            {"reads": [{"name": "late_po_list", "params": {"limit": pr.MAX_ROWS + 1,
                                                           "offset": 0}}]},
            {"reads": [{"name": "late_po_list", "params": {"limit": True, "offset": 0}}]},
            {"reads": [{"name": "late_po_list", "params": {"limit": "5", "offset": 0}}]},
            {"reads": [{"name": "late_po_list", "params": {"limit": 5, "offset": -1}}]},
            {"reads": [{"name": "late_po_list", "params": {"limit": 5, "offset": 0,
                                                           "where": "1=1"}}]},
            {"reads": [{"name": "late_po_count"}] * (pr.MAX_READS + 1)},
            {"reads": [{"name": "SELECT * FROM purchase_orders"}]},
        ]
        with mock.patch.object(door, "scoped_read", side_effect=AssertionError("ran")):
            for args in bad:
                with self.subTest(args=args):
                    out = self.page(args)
                    self.assertIn(out["error"]["code"], ("invalid_request", "unknown_read"),
                                  out)

    def test_a_sqlite_store_is_refused(self):
        base = SimpleNamespace(store=SimpleNamespace(conn=object()))
        out = self.page({"reads": [{"name": "late_po_count", "params": {"closed": "", "alive": ""}}]}, base=base)
        self.assertEqual(out["error"]["code"], "not_served")

    # ---- the same door, its own connections ---------------------------------------------

    def test_the_scope_and_transaction_are_plx_sqls_own(self):
        base = self.base()
        seen = []
        real = door.scoped_read

        def spy(pg, reader, work, seconds, **kw):
            seen.append(reader)
            # a person's page: the page views; a read of a raw relation (the quiet test reads
            # the records and their links) runs as the page's internal role (C9)
            self.assertEqual(kw, {"person": True, "raw": True})
            return real(pg, reader, work, seconds, **kw)
        with mock.patch.object(door, "scoped_read", spy):
            self.assertNotIn("error", self.page({"reads": [{"name": "late_po_stale_count", "params": {"closed": "", "alive": ""}}]},
                                                OPS, base))
        # plx.sql's door exactly (the same grant, decided in the read's own transaction);
        # none of the communications views' settings (``COMMS_SETTINGS``) beside it
        from operating.pg import door as pg_door
        conn, scope = door.SqlTool(base)._reader(OPS)
        self.assertEqual(len(seen), 1)
        self.assertIsInstance(seen[0], door.Door)
        self.assertEqual(seen[0].grant.digest, door.reader_grant(scope).digest)
        settings = seen[0].decided["settings"]
        self.assertFalse(set(settings) & door.COMMS_SETTINGS)
        self.assertIn(pg_door.HELD, settings)

    def test_a_page_never_waits_on_the_store_connection_lock(self):
        """The reads run on the page pool, never on the store connection an Ask's plx.sql
        holds for its whole statement. (The reader's scope is computed by the runtime that
        serves the call: the API's access worker, its own runtime and connection.)"""
        base = self.base()
        reader = door.reader_door(base, FULL)   # the scope, read by the serving runtime
        held, release = threading.Event(), threading.Event()

        def ask_holding_the_store():
            with base.store.conn._lock:      # an Ask's plx.sql statement in progress
                held.set()
                release.wait(20)
        t = threading.Thread(target=ask_holding_the_store, daemon=True)
        t.start()
        try:
            self.assertTrue(held.wait(5))
            t0 = time.monotonic()
            with mock.patch.object(door, "reader_door", return_value=reader):
                out = self.page({"reads": [{"name": "late_po_count", "params": {"closed": "", "alive": ""}}]}, FULL, base)
            self.assertNotIn("error", out, out)
            self.assertLess(time.monotonic() - t0, 5)
            self.assertTrue(t.is_alive())    # the lock was held all along
        finally:
            release.set()
            t.join(5)

    def test_not_a_model_tool(self):
        from pathlib import Path
        from operating import mcp_server_catalog, ontology_host
        self.assertIn(pr.TOOL_NAME, ontology_host.table_tool_names())
        listed = set()
        for value in vars(mcp_server_catalog).values():
            if isinstance(value, (frozenset, set, tuple, list)):
                listed |= {v for v in value if isinstance(v, str)}
            elif isinstance(value, dict):
                listed |= {k for k in value if isinstance(k, str)}
        self.assertNotIn(pr.TOOL_NAME, listed)
        agents = Path(mcp_server_catalog.__file__).with_name("agent_definitions.json")
        self.assertNotIn(pr.TOOL_NAME, agents.read_text(encoding="utf-8"))

    # ---- the endpoints: Home and the late list --------------------------------------------

    def screens(self, actor, routing=None):
        from operating import briefing as bf
        from operator_api.backend_screens import ScreensMixin
        from operator_api import models as m
        base = self.base()
        routed = routing or bf.Routing(basis="not_an_employee", everything=True)

        class View:
            def _call(self, name, args):
                assert name == pr.TOOL_NAME
                return pr.PageReads(base).call(args, actor)

            def routing(self):
                return routed

        class Worker:
            def run(self, reader, job, timeout=0, priority=0):
                return job(View())

        class Screens(ScreensMixin):
            def __init__(self):
                self._lock, self._recent = threading.Lock(), {}
                self.access_worker, self.reads = Worker(), None
                self.warmed = []

            def warm(self, reader, **kw):
                self.warmed.append(reader.key)
                return False

            def freshness(self, *a, **k):
                return m.Freshness()

            def _serving(self, reader, name, read, inputs_of=None, reading=None):
                return read()   # nothing kept here: the read itself

            def _screen_inputs(self, **kw):
                return lambda: None
        return Screens(), SimpleNamespace(key="r", display_name="Pat Reader", session=None)

    def test_home_and_late_list_numbers_are_the_truth_for_each_reader(self):
        from operator_api.serving import LATE_LIST_LIMIT
        late_all = self.truth("SELECT count(*) FROM {biz}.purchase_orders "
                              "WHERE " + where_sql("late_purchase_orders"))[0][0]
        marked = len(range(0, MORE, FINANCE_EVERY)) + 1
        with mock.patch.dict("os.environ", {"PLX_PAGES_DOOR": "1"}):
            for actor, total in ((FULL, late_all), (OPS, late_all - marked)):
                with self.subTest(actor=sorted(actor.principals)):
                    screens, reader = self.screens(actor)
                    t0 = time.monotonic()
                    home = screens.home(reader)
                    ms = (time.monotonic() - t0) * 1000
                    na = home.needs_attention
                    # Home's late count is the model's pinned answer (12-09), never the late
                    # measure: none here (no tile store), so no count and no list, said
                    self.assertEqual((na.late_total, na.late_pos), (None, []))
                    self.assertNotEqual(na.status, "read")
                    self.assertLess(ms, 2000)
                    # the late view's facts (the orders past a stated date the model's rows
                    # are matched to) are the reader's door rows, each opening its PO page
                    first = screens.late_list(reader, offset=0, limit=LATE_LIST_LIMIT).items
                    self.assertEqual([p.label for p in first],
                                     [ps._numbered("PO", n)
                                      for n in self.late_list(actor, LATE_LIST_LIMIT)])
                    self.assertTrue(all(p.object_id.startswith("PurchaseOrder:")
                                        and p.open_url == ps.account_url(
                                            "purchase_order", p.sources[0].handle)
                                        for p in first), [p.open_url for p in first])
                    seen, offset = [], 0
                    while True:
                        page = screens.late_list(reader, offset=offset, limit=25)
                        self.assertEqual(page.total, total)
                        seen += [p.label for p in page.items]
                        offset = page.next_offset
                        if not page.more:
                            break
                    self.assertEqual(len(seen), total)
                    self.assertEqual(len(set(seen)), total)
                    side = screens.sidebar(reader)   # no answer: no count, never the measure's
                    self.assertEqual((side.late_total, side.late_suppliers), (None, []))
            one = screens.late_list(reader, offset=0, limit=25).items[0]
            self.assertTrue(one.amount is None or one.amount.currency)

    def test_a_number_several_rows_hold_lists_one_choice_per_row_for_its_reader(self):
        """A PO number several records hold (two suppliers' orders; 11-22: 308 numbers live)
        lists one choice per door row: copies of one order are one choice, each labelled by
        its number and opening its row's page; a row the reader may not read is left out
        (its handle never shown), and none readable is not found."""
        from operator_api import errors
        q = ("SELECT p.handle, l.object_ids FROM {biz}.purchase_orders p JOIN {biz}.lineage "
             "l ON l.view = 'purchase_orders' AND l.handle = p.handle WHERE p.po_number = %s")
        (mh, mids), (h, ids) = self.truth(q, ("PO-L00",))[0], self.truth(q, ("PO-L01",))[0]
        every = [*mids, *ids, *ids]   # each copy, one of them twice
        with mock.patch.dict("os.environ", {"PLX_PAGES_DOOR": "1"}):
            screens, reader = self.screens(FULL)
            got = ps.choices(screens, reader, every)
            self.assertEqual(sorted(c.open_url for c in got),
                             sorted([ps.account_url("purchase_order", mh, record=mids[0]),
                                     ps.account_url("purchase_order", h, record=ids[0])]))
            self.assertEqual(sorted(c.label.split(" ")[0] for c in got), ["PO-L00", "PO-L01"])
            ops_screens, ops_reader = self.screens(OPS)
            mine = ps.choices(ops_screens, ops_reader, every)
            self.assertEqual([c.open_url for c in mine], [ps.account_url("purchase_order", h, record=ids[0])])
            self.assertNotIn(mh, repr(mine))
            page = ps.choices_page(ops_screens, ops_reader, "purchase_order", "PO-L0", every)
            self.assertEqual((page.status.state, len(page.choices)), ("choose", 1))
            with self.assertRaises(errors.RecordNotFound):
                ps.choices_page(ops_screens, ops_reader, "purchase_order", "PO-L00", mids)

    def doors_screens(self, actor, held):
        """``screens(actor)`` with the reader's door held ahead (``backend.doors``) and a worker
        that fails the test if it is asked anything (speed specs 9.3 V1)."""
        screens, reader = self.screens(actor)
        test = self

        class NoWorker:
            def run(self, *a, **k):
                test.fail("a page read with a door ahead asked the worker")
        screens.access_worker = NoWorker()
        screens.doors = SimpleNamespace(get=lambda r: held, decide_now=lambda r: held)
        return screens, reader

    def test_a_door_ahead_reads_every_page_as_the_worker_did_for_each_reader(self):
        """V1: ``page_sql`` reads with the reader's door held ahead, on the request's thread:
        every purchase order, sales order, customer and supplier page and every record id's
        resolve equal the worker's for FULL, OPS and NOBODY (no more, no less), and OPS's
        pages through its own door differ from FULL's where the door hides rows."""
        kinds = (("purchase_order", "purchase_orders"), ("sales_order", "sales_orders"),
                 ("customer", "customers"), ("supplier", "suppliers"))
        seen = {}
        for name, actor in (("FULL", FULL), ("OPS", OPS), ("NOBODY", NOBODY)):
            old, reader = self.screens(actor)
            new, _ = self.doors_screens(actor, (door.reader_door(self.base(), actor), self.dsn,
                                                None))
            for kind, view in kinds:
                rows = self.truth(f"SELECT p.handle, l.object_ids[1] FROM {{biz}}.{view} p "
                                  f"JOIN {{biz}}.lineage l ON l.view = '{view}' AND "
                                  "l.handle = p.handle ORDER BY p.handle")
                self.assertGreaterEqual(len(rows), 1, view)
                for handle, oid in rows:
                    got = []
                    for screens in (old, new):
                        try:
                            at = ps.resolve(screens, reader, kind, oid)
                        except ps.NotFound:
                            at = None
                        try:
                            page = (ps.order(screens, reader, kind, handle)
                                    if kind in ("purchase_order", "sales_order")
                                    else ps.account(screens, reader, kind, handle=handle))
                            page = page.model_dump(mode="json")
                            page.pop("took_ms")   # the read's own time, not the page
                        except ps.NotFound:
                            page = "not_found"
                        got.append((at, page))
                    self.assertEqual(got[0], got[1], (name, kind, handle))
                    seen[(name, kind, handle)] = got[1][1]
        for kind, view in kinds:
            full = {k[2]: v for k, v in seen.items() if k[:2] == ("FULL", kind)}
            nobody = {k[2]: v for k, v in seen.items() if k[:2] == ("NOBODY", kind)}
            self.assertTrue(any(v != "not_found" for v in full.values()), kind)
            self.assertNotEqual(full, nobody, kind)
        ops = {k: v for k, v in seen.items() if k[0] == "OPS"}
        self.assertNotEqual(ops, {("OPS", *k[1:]): v for k, v in seen.items() if k[0] == "FULL"})

    def test_a_reader_whose_door_cannot_be_decided_is_refused_never_read(self):
        screens, reader = self.doors_screens(FULL, None)
        h = self.truth("SELECT handle FROM {biz}.purchase_orders ORDER BY handle LIMIT 1")[0][0]
        for call in (lambda: ps.order(screens, reader, "purchase_order", h),
                     lambda: ps.resolve(screens, reader, "purchase_order", "x"),
                     lambda: ps.late_pos(screens, reader)):
            with self.assertRaises(ps.PageDoorUnavailable) as got:
                call()
            self.assertEqual(got.exception.code, "not_ready")

    def test_a_door_ahead_without_its_store_is_refused(self):
        out = pr.PageReads(None).call({"reads": [{"name": "late_po_list", "params": {"closed": "", "alive": "", 
            "limit": 1, "offset": 0}}]}, None, door=door.reader_door(self.base(), FULL))
        self.assertEqual(out["error"]["code"], "invalid_request")
        out = pr.PageReads(None).call({"decide_door": True}, None, door=door.reader_door(
            self.base(), FULL), dsn=self.dsn)
        self.assertEqual(out["error"]["code"], "invalid_request")

    def test_an_undated_open_po_says_so_and_a_zero_total_is_never_a_dollar_amount(self):
        row = self.truth("SELECT handle, status, requested_date, promised_date, portal_total, "
                         "filemaker_total, bc_total FROM {biz}.purchase_orders "
                         "WHERE po_number = %s", ("PO-L01",))[0]
        handle, status, requested, promised, *totals = row
        screens, reader = self.screens(FULL)
        page = ps.order(screens, reader, "purchase_order", handle)
        labels = {f.label: f.value.text for f in page.facts}
        undated = status == "open" and requested is None and promised is None
        self.assertEqual("No date on record" in (labels.get("Needed by") or ""), undated)
        # a system's header total of zero is said in words under that system's Total, never
        # shown as an amount (be3013a121 12-16; each system's own figure since c3f67fdddf)
        if any(t is not None and t == 0 for t in totals):
            said = [f for f in page.facts if f.label.startswith("Total (")
                    and f.value.text == ps.NO_HEADER_TOTAL]
            self.assertEqual(len(said), 1, labels)
            self.assertIsNone(said[0].value.money)

    def test_a_record_id_opens_its_rows_page_only_for_a_reader_who_may_read_it(self):
        """A link naming a record (the old record page's id) opens the page of the door's
        row it was read into; a reader who may not read the row, an id no row was read
        from and a kind the door has no page for all say not found (the handle found for
        the record never reaches the reader)."""
        from operator_api import backend_serving
        marked = self.truth("SELECT p.handle, l.object_ids FROM {biz}.purchase_orders p "
                            "JOIN {biz}.lineage l ON l.view = 'purchase_orders' AND "
                            "l.handle = p.handle WHERE p.po_number = %s", ("PO-L00",))
        plain = self.truth("SELECT p.handle, l.object_ids FROM {biz}.purchase_orders p "
                           "JOIN {biz}.lineage l ON l.view = 'purchase_orders' AND "
                           "l.handle = p.handle WHERE p.po_number = %s", ("PO-L01",))
        (mh, mids), (h, ids) = marked[0], plain[0]
        screens, reader = self.screens(FULL)
        for oid in ids:
            self.assertEqual(ps.resolve(screens, reader, "purchase_order", oid), h)
        page = ps.order(screens, reader, "purchase_order", ps.resolve(
            screens, reader, "purchase_order", ids[0]))
        self.assertEqual(page.title, "PO-L01")
        # the page names the systems the order comes from, never "the business records"
        held = self.truth("SELECT source_systems FROM {biz}.purchase_orders WHERE handle = %s",
                          (h,))[0][0]
        if held:
            self.assertNotIn("the business records", page.sources)
            for system in str(held).split(","):
                self.assertIn(ps._SYSTEMS.get(system.strip().lower(), system.strip().title()),
                              page.sources)
        with mock.patch.dict("os.environ", {"PLX_PAGES_DOOR": "1"}):
            got = backend_serving.ServingMixin.biz_page(screens, reader, "purchase_order",
                                                        record=ids[0])
            self.assertEqual(got.title, page.title)
            ops_screens, ops_reader = self.screens(OPS)
            from operator_api import errors
            with self.assertRaises(errors.UserFacing) as no:
                backend_serving.ServingMixin.biz_page(ops_screens, ops_reader,
                                                      "purchase_order", record=mids[0])
            self.assertEqual(no.exception.status, 404)
            self.assertNotIn(mh, str(no.exception))
            for kind, oid in (("purchase_order", "PurchaseOrder:none:{}"),
                              ("sales_order", ids[0]), ("chain", ids[0])):
                with self.subTest(kind=kind, oid=oid), self.assertRaises(errors.UserFacing):
                    backend_serving.ServingMixin.biz_page(screens, reader, kind, record=oid)
        # one page kind at a time: the kinds named are on, every other says pages_off and
        # its links stay on the record's own page; the search box and Home need them all
        with mock.patch.dict("os.environ", {"PLX_PAGES_DOOR": "customer,chain,sales_order"}):
            self.assertEqual((ps.on("customer"), ps.on("sales_order"), ps.on("purchase_order"),
                              ps.on("bogus"), ps.on()), (True, True, False, False, False))
            with self.assertRaises(errors.UserFacing) as off:
                backend_serving.ServingMixin.biz_page(screens, reader, "purchase_order",
                                                      record=ids[0])
            self.assertEqual(off.exception.code, "pages_off")
            self.assertEqual(ps.record_url("purchase_orders", h, "PurchaseOrder", ids[0]),
                             ps.object_url("PurchaseOrder", ids[0]))
            self.assertEqual(ps.record_url("sales_orders", "api://so/1"),
                             ps.account_url("sales_order", "api://so/1"))
        for bad in ({"resolve": {"view": "lineage", "object_id": "x"}},
                    {"resolve": {"view": "purchase_orders", "object_id": ""}},
                    {"resolve": {"view": "purchase_orders", "object_id": "x"}, "reads": []}):
            self.assertEqual(pr.PageReads(self.base()).call(bad, FULL)["error"]["code"],
                             "invalid_request")

    def test_a_failed_read_says_unavailable_never_none(self):
        from operator_api import errors
        with mock.patch.dict("os.environ", {"PLX_PAGES_DOOR": "1"}):
            screens, reader = self.screens(FULL)
            with mock.patch.object(pr.PageReads, "call", return_value={
                    "error": {"code": "timeout", "message": "x"}}):
                home = screens.home(reader)
                self.assertNotEqual(home.needs_attention.status, "read")
                self.assertIsNone(home.needs_attention.late_total)
                self.assertEqual(home.needs_attention.late_pos, [])
                with self.assertRaises(errors.UserFacing):
                    screens.late_list(reader)

    def test_alerts_switch_home_and_late_list_show_only_the_orders_a_reader_may_read(self):
        """PLX_ALERTS_SQL=1: the late view's facts are the orders past a stated date the reader's
        door shows (no alert rows): the list pages without loss, NOBODY sees nothing; Home's
        and the sidebar's late count is the model's pinned answer (none asked here: no count,
        never the measure's); Home's at-risk lines are the reader's own model alerts (none
        judged here: none, never another rule's), and a failed read says unavailable."""
        from operator_api import errors
        truth = {r[0] for r in self.truth(
            "SELECT handle FROM {biz}.purchase_orders "
            "WHERE " + where_sql("late_purchase_orders") + " AND days_late > 0")}
        self.assertGreaterEqual(len(truth), MORE)
        with mock.patch.dict("os.environ", {"PLX_ALERTS_SQL": "1"}):
            for actor in (FULL, OPS, NOBODY):
                with self.subTest(actor=sorted(actor.principals)):
                    listed_by_door = self.page({"reads": [{"name": "late_po_list", "params": {
                        "closed": "", "alive": "", "limit": pr.MAX_ROWS, "offset": 0}}]},
                        actor)["reads"]["late_po_list"]
                    handles = {r[listed_by_door["columns"].index("handle")]
                               for r in listed_by_door["rows"]} & truth
                    screens, reader = self.screens(actor)
                    na = screens.home(reader).needs_attention
                    self.assertEqual((na.late_total, na.late_pos), (None, []))
                    # Home still reads the reader's other screens ahead
                    self.assertEqual(screens.warmed, ["r"])
                    self.assertEqual(na.at_risk, [])
                    listed, offset = [], 0
                    while True:
                        pg = screens.late_list(reader, offset=offset, limit=25)
                        self.assertEqual(pg.total, len(handles))
                        listed += [p.sources[0].handle for p in pg.items]
                        offset = pg.next_offset
                        if not pg.more:
                            break
                    self.assertEqual(sorted(listed), sorted(handles))
                    side = screens.sidebar(reader)
                    self.assertEqual((side.late_total, side.late_suppliers), (None, []))
                    if actor is NOBODY:
                        self.assertEqual(listed, [])
            screens, reader = self.screens(FULL)
            with mock.patch.object(pr.PageReads, "call", return_value={
                    "error": {"code": "timeout", "message": "x"}}):
                home = screens.home(reader)
                self.assertEqual((home.needs_attention.status,
                                  home.needs_attention.late_pos,
                                  home.needs_attention.at_risk), ("unavailable", [], []))
                with self.assertRaises(errors.UserFacing):
                    screens.late_list(reader)
                # the sidebar not read: no count at all, never "0 late"
                side = screens.sidebar(reader)
                self.assertEqual((side.late_total, side.late_suppliers), (None, []))


    # ---- the alerts at READ time: exclusion, markings, staleness, runs, routing ------------

    def test_alerts_switch_a_failed_judged_read_says_unavailable_never_500(self):
        from operator_api import errors
        with mock.patch.dict("os.environ", {"PLX_ALERTS_SQL": "1"}):
            screens, reader = self.screens(FULL)
            with mock.patch.object(ps, "judged_alerts",
                                   return_value=("unavailable", [], None, "down")):
                with self.assertRaises(errors.UserFacing) as cm:
                    screens.briefing_items(reader, "model_alert")
                self.assertEqual(cm.exception.code, "alerts_not_read")

    def test_alerts_switch_a_failed_routing_read_says_unavailable_never_empty_complete(self):
        from operator_api import errors, page_sql
        with mock.patch.dict("os.environ", {"PLX_ALERTS_SQL": "1"}):
            screens, reader = self.screens(FULL)
            for bad in (RuntimeError("boom"), TimeoutError("5 s")):
                with mock.patch.object(screens.access_worker, "run", side_effect=bad):
                    got = page_sql.alert_briefing(screens, reader, since_visit=False)
                    self.assertEqual(got.status, "unavailable")
                    self.assertFalse(got.complete)
                    with self.assertRaises(errors.UserFacing) as cm:
                        screens.briefing_items(reader, "model_alert")
                    self.assertEqual(cm.exception.code, "alerts_not_read")

if __name__ == "__main__":
    unittest.main()


class ReaderScopeBurst(unittest.TestCase):
    """11-18 walk: one Home visit asked the reader's scope (visit, routing, rule types) 7
    times on the access workers (at-risk, briefing, each group's next page). It is read
    once per reader for SCOPE_SECONDS; never shared between readers, sign-in modes or
    backends; a visit marked seen reads it again; a scope that could not be read is not
    kept."""

    def test_one_read_per_reader_burst_and_none_shared(self):
        jobs = []

        class Worker:
            served: set = set()

            def run(self, reader, job, timeout, priority=0):
                jobs.append(reader.key)
                if reader.key == "broken":
                    raise TimeoutError("busy")
                return ps.ReaderScope("2026-11-18", {"routed": reader.key}, [])

        def who(key, mode="dev"):
            return SimpleNamespace(key=key, mode=mode,
                                   session=SimpleNamespace(principals=(key,)))
        one, other = SimpleNamespace(access_worker=Worker()), SimpleNamespace(
            access_worker=Worker())
        for _ in range(7):
            self.assertEqual(ps.reader_scope(one, who("a")).routing, {"routed": "a"})
        self.assertEqual(jobs, ["a"])
        self.assertEqual(ps.reader_scope(one, who("b")).routing, {"routed": "b"})
        ps.reader_scope(one, who("a", mode="entra"))
        ps.reader_scope(other, who("a"))
        self.assertEqual(jobs, ["a", "b", "a", "a"])
        ps.forget_scope(one, who("a"))       # their visit marked seen
        ps.reader_scope(one, who("a"))
        self.assertEqual(jobs[-1:], ["a"])
        self.assertEqual(len(jobs), 5)
        with mock.patch.object(ps, "SCOPE_SECONDS", 0):
            time.sleep(0.01)
            ps.reader_scope(one, who("b"))
        self.assertEqual(len(jobs), 6)
        for _ in range(2):   # unreadable: refused each time, never kept
            with self.assertRaises(ps.PageDoorUnavailable):
                ps.reader_scope(one, who("broken"))
        self.assertEqual(jobs[-2:], ["broken", "broken"])

    def test_a_watch_rule_added_is_read_on_the_next_screen_not_after_the_burst(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            rules = Path(tmp) / "watch.sqlite"
            rules.write_text("one rule")
            jobs = []

            class Worker:
                def run(self, reader, job, timeout, priority=0):
                    jobs.append(1)
                    return ps.ReaderScope(None, None, [str(len(jobs))],
                                          (rules, ps._file_stamp(rules)))
            backend = SimpleNamespace(access_worker=Worker())
            reader = SimpleNamespace(key="r", mode="dev",
                                     session=SimpleNamespace(principals=("r",)))
            self.assertEqual(ps.reader_scope(backend, reader).enabled, ("1",))
            self.assertEqual(ps.reader_scope(backend, reader).enabled, ("1",))
            Path(str(rules) + "-wal").write_text("a rule added")   # a SQLite write
            self.assertEqual(ps.reader_scope(backend, reader).enabled, ("2",))
            rules.write_text("two rules, checkpointed")
            self.assertEqual(ps.reader_scope(backend, reader).enabled, ("3",))
            self.assertEqual(ps.reader_scope(backend, reader).enabled, ("3",))


class ColdReaderBudget(unittest.TestCase):
    """A reader's first door read on a worker also decides their workspace and policy:
    it waits up to PAGE_COLD_TIMEOUT (11-18 walk: the late list's first read ran past 5 s
    and said "could not be read"); once the worker holds their workspace, PAGE_TIMEOUT."""

    def test_only_a_reader_served_on_every_access_worker_gets_the_short_budget(self):
        # a workspace made but its first job still deciding (in ``cache``, not ``served``)
        # is cold too: 11-18 walk, the sign-in's policy job held it and the late list's
        # first read ran out at 5 s behind it; with several access workers on one queue
        # the read goes to whichever is free, so it is warm only once warm on each
        from operator_api.serving import Worker
        first = Worker(lambda session: None)
        second = Worker(lambda session: None, first.jobs)
        first.cache = {"p:a,p:b": object(), "p:c": object()}
        first.served = {"p:a,p:b"}
        warm = SimpleNamespace(session=SimpleNamespace(principals=("p:b", "p:a")))
        cold = SimpleNamespace(session=SimpleNamespace(principals=("p:c",)))
        self.assertEqual(ps._timeout(first, warm), ps.PAGE_COLD_TIMEOUT)   # not on second
        second.served = {"p:a,p:b", "p:c"}
        self.assertEqual(ps._timeout(first, warm), ps.PAGE_TIMEOUT)
        self.assertEqual(ps._timeout(second, warm), ps.PAGE_TIMEOUT)
        self.assertEqual(ps._timeout(second, cold), ps.PAGE_COLD_TIMEOUT)
        self.assertGreater(ps.PAGE_COLD_TIMEOUT, ps.PAGE_TIMEOUT)
        self.assertEqual(ps._timeout(SimpleNamespace(), cold), ps.PAGE_TIMEOUT)   # unknown
        self.assertEqual(ps._timeout(first, None), ps.PAGE_TIMEOUT)
        lone = Worker(lambda session: None)   # a queue of its own: its own served only
        lone.served = {"p:c"}
        self.assertEqual(ps._timeout(lone, cold), ps.PAGE_TIMEOUT)

    def test_the_watchlist_on_the_access_worker_gets_the_same_cold_budget(self):
        """11-18 staff walk: Home's Watching read (/api/watch) 503'd at 5 s while the
        reader's first job on the access worker was still deciding their policy."""
        from operator_api import watch
        asked = []

        class Worker:
            stopped = threading.Event()

            def warm_for(self, reader):
                return tuple(reader.session.principals) == ("p:a",)

            def run(self, reader, job, timeout, priority=0):
                asked.append(timeout)
                return "ok"

        backend = SimpleNamespace(access_worker=Worker())
        for principals in (("p:a",), ("p:c",)):
            reader = SimpleNamespace(session=SimpleNamespace(principals=principals))
            self.assertEqual(watch.WatchMixin._watch(backend, reader, lambda c: c, fast=True),
                             "ok")
        self.assertEqual(asked, [watch.WATCH_SECONDS, ps.PAGE_COLD_TIMEOUT])




class AlertRunsAsScreenInput(unittest.TestCase):
    """A screen kept from the alert rules stops being current when the rules stop running."""

    def pool(self, rows):
        class Conn:
            def execute(self_, sql, params=None):
                self.sql = sql
                return SimpleNamespace(fetchall=lambda: rows(),
                                       fetchone=lambda: (rows() or [None])[0])

            def __enter__(self_):
                return self_

            def __exit__(self_, *a):
                return False
        return SimpleNamespace(connection=lambda: Conn())


    def test_an_old_held_value_is_read_again_off_the_request_and_never_served_past_its_age(self):
        now = dt.datetime.now(dt.timezone.utc)
        ok = [now]
        reads = []
        backend = SimpleNamespace(pg_dsn="x")
        backend.pg = lambda: self.pool(lambda: reads.append(1) or [(ok[0],)])    # the model run's ok_at
        if True:
            before = ps.runs_fresh(backend)
            ok[0] = now - dt.timedelta(hours=3)          # the rules stopped running
            at, held = backend.__dict__["_runs_fresh"]
            # past RUNS_AHEAD_SECONDS, under RUNS_SECONDS: the held value at once, the read
            # started off the request (exactly one, however many ask)
            backend.__dict__["_runs_fresh"] = (at - ps.RUNS_AHEAD_SECONDS - 1, held)
            self.assertEqual(ps.runs_fresh(backend), before)
            ps.runs_fresh(backend)
            deadline = time.monotonic() + 5
            while backend.__dict__.get("_runs_ahead") and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(len(reads), 2)              # the first read, the one ahead
            self.assertNotEqual(ps.runs_fresh(backend), before)
            # at RUNS_SECONDS the request reads for itself: never a value older than that
            ok[0] = now
            at, held = backend.__dict__["_runs_fresh"]
            backend.__dict__["_runs_fresh"] = (at - ps.RUNS_SECONDS - 1, held)
            self.assertEqual(ps.runs_fresh(backend), ("judged", str(now)))

    def test_an_unreadable_table_is_one_constant_never_a_failure(self):
        backend = SimpleNamespace(pg_dsn="x", pg=lambda: 1 / 0)
        self.assertEqual(ps.runs_fresh(backend), "unread")
        self.assertEqual(ps.runs_fresh(SimpleNamespace(pg_dsn=None)), "unread")


def _late_none(*a, **k):
    from operator_api.late_page import LatePage
    return LatePage(0, [], None, [])










class RoutingLatenessAndCosAlerts(unittest.TestCase):
    def test_routed_is_the_readers_choice_or_suggestion_never_a_role_or_department(self):
        from operating import briefing as bf
        self.assertFalse(ps.routed("lot_on_hold", bf.Routing().choosing()))
        self.assertTrue(ps.routed("lot_on_hold", bf.Routing(is_owner=True)))
        self.assertTrue(ps.routed("lot_on_hold", bf.Routing().choosing(chosen=("lot_on_hold",))))
        self.assertTrue(ps.routed("quality_hold_aging", bf.Routing().choosing(
            suggested={"quality_hold_aging": "you chase held batches"})))
        self.assertFalse(ps.routed("quality_hold_aging", bf.Routing().choosing(
            suggested={"quality_hold_aging": "x"}, declined=("quality_hold_aging",))))
        self.assertTrue(ps.routed("lot_on_hold", bf.Routing(basis="not_an_employee", everything=True)))
        self.assertFalse(ps.routed("lot_on_hold", None))


    def test_copy_of_record_so_and_late_bc_only_po_days_late_consistently(self):
        self.assertIsNone(ps._sales_order_live_days_late({"status": "open", "open_state": "copy_of_record", "days_late": 42}))
        # Genuinely overdue BC-only POs (e.g. PO100109, $664k Croda) keep live days_late
        self.assertEqual(ps._purchase_order_live_days_late({"status": "open", "verdict": "late", "source_systems": "bc", "days_late": 133}), 133)
        self.assertIsNone(ps._purchase_order_live_days_late({"status": "open", "verdict": "late", "handle": "bc://po/100109", "days_late": 133}, {"bc://po/100109"}))
        self.assertEqual(ps._purchase_order_live_days_late({"status": "open", "verdict": "late", "source_systems": "bc,portal", "days_late": 14}), 14)

    def test_alert_item_uses_earlier_since_for_first_seen_while_preserving_new_flag(self):
        t_since = dt.datetime(2026, 10, 21, 0, 0, tzinfo=dt.timezone.utc)
        t_seen = dt.datetime(2026, 11, 18, 21, 0, tzinfo=dt.timezone.utc)
        item = ps.alert_item(
            {"rule": "lot_on_hold", "kind": "quality_hold", "handle": "api://batch/1", "topic": "",
             "why": "Batch B1 is on quality hold.", "since": t_since, "first_seen": t_seen,
             "record_table": "batches"},
            {}, 1, "2026-11-17T00:00:00+00:00",
        )
        self.assertTrue(item.new_since_visit)
        self.assertEqual(item.first_seen, t_since.isoformat())


class StatedQuantitiesAreSaidOrWithheld(unittest.TestCase):
    """A stock or lot quantity no source states reads "Not stated"; one the reader's door masks
    reads withheld like every other masked cell, in the lists and on the item page alike."""

    def cell(self, col, **row):
        from operating import record_lists as rl
        return ps._cell(rl.Column(col, col, "number"), {"withheld": [], **row}, None)

    def test_a_list_cell_says_not_stated_or_withheld_never_blank(self):
        for col in ("on_hand", "remaining_quantity"):
            said = self.cell(col, **{col: None})
            self.assertEqual((said.text, said.hidden), ("Not stated", False), col)
            masked = self.cell(col, **{col: None, "withheld": [col]})
            self.assertEqual((masked.text, masked.hidden), (None, True), col)
            self.assertEqual(self.cell(col, **{col: 12}).number, "12")

    def test_the_item_page_says_the_same_and_the_source_and_day_of_a_stated_quantity(self):
        from operator_api import page_item
        base = {"on_hand_unit": "KG", "stock_source": "sage", "as_of": dt.date(2026, 12, 5)}
        (no_fact,) = page_item.with_units([], {"uom": "KG"}, [{
            **base, "on_hand": None, "status_reason": "no_source_states_stock", "withheld": []}])
        self.assertEqual((no_fact.value.text, no_fact.value.hidden), ("Not stated", False))
        self.assertTrue(no_fact.value.why)
        (masked,) = page_item.with_units([], {"uom": "KG"}, [{
            **base, "on_hand": None, "status_reason": None, "withheld": ["on_hand"]}])
        self.assertEqual((masked.value.text, masked.value.hidden), (None, True))
        (stated,) = page_item.with_units([], {"uom": "KG"}, [{
            **base, "on_hand": 12, "status_reason": None, "withheld": []}])
        self.assertEqual(stated.value.number, "12 KG")
        self.assertEqual(stated.value.why, "Sage, as of Dec 5, 2026")
        # expired lots are said beside the figure, which is unchanged; none, no line
        row = {**base, "on_hand": 12, "status_reason": None, "withheld": []}
        none = page_item.with_units([], {"uom": "KG"}, [row], [])
        self.assertEqual([f.label for f in none], ["On hand"])
        both = page_item.with_units([], {"uom": "KG"}, [row], [
            {"unit": "KG", "quantity": 4}, {"unit": "L", "quantity": 2}])
        self.assertEqual([f.label for f in both], ["On hand", "Expired stock"])
        self.assertEqual((both[0].value.number, both[1].value.text),
                         ("12 KG", "4 KG and 2 L in expired lots"))



class StockListSaysExpiredLots(unittest.TestCase):
    """The stock list says, beside an item's on hand, how much of it sits in expired lots: one
    read for the whole page, the figure unchanged, nothing said where none or not known."""

    def spec(self):
        from operating import record_lists as rl
        return rl.specs()["stock"]

    def read(self, rows, asked):
        def read(_backend, _reader, reads):
            asked.extend(reads)
            return {"stock_expired_lots": rows}, {}
        return read

    def test_one_batched_read_names_the_items_with_a_figure_and_says_each_unit(self):
        from operator_api import page_expired
        asked: list = []
        lines = page_expired.for_rows(self.read([
            {"handle": "h1", "unit": "kg", "quantity": 4}, {"handle": "h1", "unit": "L", "quantity": 2},
            {"handle": "h2", "unit": "kg", "quantity": 0}], asked), None, None, [
            {"handle": "h1", "on_hand": 20}, {"handle": "h2", "on_hand": 3},
            {"handle": "h3", "on_hand": None}, {"handle": "h4", "on_hand": 1}])
        self.assertEqual(len(asked), 1)
        self.assertEqual(asked[0]["params"]["handles"], "h1\nh2\nh4")   # no figure, not asked
        self.assertEqual(lines, {"h1": "4 kg and 2 L in expired lots"})

    def test_the_words_go_on_the_on_hand_cell_beside_the_unchanged_figure(self):
        from operator_api import page_expired
        spec = self.spec()
        cells = [ps._cell(c, {"handle": "h1", "on_hand": 20, "withheld": []}, None)
                 for c in spec.columns]
        at = [c.name for c in spec.columns].index("on_hand")
        page_expired.say(spec, {"handle": "h1"}, cells, {"h1": "4 kg in expired lots"})
        self.assertEqual((cells[at].number, cells[at].why), ("20", "4 kg in expired lots"))
        again = [ps._cell(c, {"handle": "h2", "on_hand": 20, "withheld": []}, None)
                 for c in spec.columns]
        page_expired.say(spec, {"handle": "h2"}, again, {"h1": "4 kg in expired lots"})
        self.assertIsNone(again[at].why)             # an item with none expired: no line

    def test_a_masked_or_unstated_figure_carries_no_expired_line(self):
        from operator_api import page_expired
        spec = self.spec()
        at = [c.name for c in spec.columns].index("on_hand")
        for row in ({"handle": "h1", "on_hand": None, "withheld": ["on_hand"]},
                    {"handle": "h1", "on_hand": None, "withheld": []}):
            cells = [ps._cell(c, row, None) for c in spec.columns]
            page_expired.say(spec, row, cells, {"h1": "4 kg in expired lots"})
            self.assertIsNone(cells[at].why)

    def test_a_failed_read_says_nothing_and_the_list_stands(self):
        from operator_api import page_expired

        def broken(*_a, **_k):
            raise RuntimeError("down")
        self.assertEqual(page_expired.for_rows(broken, None, None,
                                               [{"handle": "h1", "on_hand": 1}]), {})
