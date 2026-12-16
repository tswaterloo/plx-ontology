"""The number check (``operating.numbers_check``) at its boundaries: how two sides are compared,
what a figure that cannot be read becomes, the wrong numbers of the 12-01 walk being caught, the
status file, the alarm and the sender. Evidence label: isolated-fixture (a fake app and a fake
database; ``python3 -m operating.numbers_check run``)."""

from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from urllib.parse import quote
import unittest.mock
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Mapping

from operating import numbers_check as nc
from operator_api.panel_answers import stored_face as STORED_FACE
from operating import numbers_checks as checks
from operating import ops_alarms_numbers as alarm
from operating.measure_sender import API_BASE, SenderRefused, allowed, measure_request

NOW = datetime(2026, 12, 2, 6, 20, tzinfo=timezone.utc)


class FakeApp:
    """The app's API: path (after /api/) -> body, or a callable(path) -> (status, body)."""

    def __init__(self, routes: Mapping[str, Any]) -> None:
        self.routes, self.calls, self.logins = dict(routes), [], 0

    def send(self, method, url, headers, body, timeout):
        assert url.startswith(API_BASE)
        path = url[len(API_BASE):]
        if method == "POST":
            self.logins += 1
            return 200, {"set-cookie": "plx=abc; Path=/"}, b"{}"
        self.calls.append(path)
        hit = self.routes.get(path)
        if hit is None:
            return 404, {}, json.dumps({"error": {"code": "not_found"}}).encode()
        status, out = hit(path) if callable(hit) else (200, hit)
        return status, {}, json.dumps(out).encode()


class FakeDb:
    """SQL answered by the ``numbers_check:<name>`` marker each query carries."""

    dsn = "fake"

    def __init__(self, answers: Mapping[str, Any]) -> None:
        self.answers, self.asked, self.sqls = dict(answers), [], {}

    def q(self, sql, params=()):
        if "information_schema" in sql:
            return []
        name = re.search(r"numbers_check:(\w+)", sql).group(1)
        self.asked.append(name)
        self.sqls[name] = sql
        got = self.answers[name]
        if isinstance(got, Exception):
            raise got
        return got(params) if callable(got) else got


def api_for(app: FakeApp, **kw) -> nc.Api:
    return nc.Api(send=app.send, mint=lambda: "ticket", sleep=lambda s: None,
                  pause_s=0, wait_s=kw.pop("wait_s", 0), **kw)


class Compare(unittest.TestCase):
    def ctx(self) -> nc.Ctx:
        return nc.Ctx(api_for(FakeApp({})), FakeDb({}), NOW)

    def test_count_exact_and_money_to_the_cent(self):
        c = self.ctx()
        self.assertEqual(c.compare("a", "a", "r", "count", lambda: "87", lambda: 87).status, "match")
        self.assertEqual(c.compare("a", "a", "r", "count", lambda: 87, lambda: 88).status, "mismatch")
        self.assertEqual(c.compare("m", "m", "r", "money", lambda: "421,442.37",
                                   lambda: Decimal("421442.370")).status, "match")
        off = c.compare("m", "m", "r", "money", lambda: "421442.37", lambda: Decimal("421442.38"))
        self.assertEqual(off.status, "mismatch")
        self.assertIn("421442.37", off.detail)
        # per currency: a currency the page lacks is a difference, not skipped
        res = c.compare("m", "m", "r", "money", lambda: {"CAD": "1.00"},
                        lambda: {"CAD": "1.00", "USD": "2.00"})
        self.assertEqual(res.status, "mismatch")
        self.assertIn("USD", res.detail)

    def test_set_difference_is_counted_both_ways(self):
        res = self.ctx().compare("s", "s", "r", "set", lambda: {"1", "2", "3"}, lambda: {"2", "9"})
        self.assertEqual(res.status, "mismatch")
        self.assertIn("2 on the page but not in the database", res.detail)
        self.assertIn("1 in the database but not on the page", res.detail)

    def test_unreadable_is_never_a_pass_and_names_its_side(self):
        c = self.ctx()
        bad = c.compare("x", "x", "r", "count", lambda: None, lambda: 1)
        self.assertEqual((bad.status, bad.detail.split(":")[0]), ("unreadable", "page"))
        for value in ("n/a", 1.5):
            self.assertEqual(c.compare("x", "x", "r", "count", lambda v=value: v, lambda: 1).status,
                             "unreadable")
        boom = c.compare("x", "x", "r", "count", lambda: 1, lambda: 1 / 0)
        self.assertEqual(boom.status, "unreadable")
        self.assertTrue(boom.detail.startswith("database: ZeroDivisionError"))
        self.assertEqual(c.compare("x", "x", "r", "date", lambda: "soon", lambda: "2026-12-01").status,
                         "unreadable")


class ApiReads(unittest.TestCase):
    def test_sign_in_failure_and_refusals_are_typed(self):
        app = FakeApp({"home": {"a": 1}})
        api = nc.Api(send=app.send, mint=lambda: None)
        with self.assertRaises(nc.ApiError) as ctx:
            api.get("home")
        self.assertEqual(ctx.exception.code, "sign_in_failed")
        api = api_for(app)
        self.assertEqual(api.get("home"), {"a": 1})
        with self.assertRaises(nc.ApiError) as ctx:
            api.get("nothing")
        self.assertEqual(ctx.exception.code, "not_found")
        self.assertEqual(app.logins, 1)   # one sign-in serves the run

    def test_a_tile_being_filled_and_a_page_being_read_are_waited_for_then_unreadable(self):
        seen = {"n": 0}

        def filling(_p):
            seen["n"] += 1
            return (200, {"error": {"code": "insight_filling"}}) if seen["n"] < 3 else (200, {"rows": []})
        clock = iter(range(0, 1000))
        app = FakeApp({"insights/t": filling, "object/X/1": {"reading": True}})
        api = nc.Api(send=app.send, mint=lambda: "t", sleep=lambda s: None, pause_s=0,
                     wait_s=10, clock=lambda: next(clock))
        self.assertEqual(api.get("insights/t"), {"rows": []})
        with self.assertRaises(nc.ApiError) as ctx:
            api.get("object/X/1", settled=lambda b: not b.get("reading"))
        self.assertEqual(ctx.exception.code, "still_reading")
        calls = len(app.calls)
        with self.assertRaises(nc.ApiError):          # not waited on twice in a run
            api.get("object/X/1", settled=lambda b: not b.get("reading"))
        self.assertEqual(len(app.calls), calls)

    def test_stale_snapshot_is_waited_until_refreshed_and_never_compared_stale(self):
        # After a biz.state rebuild, _serving returns a stale-while-revalidate copy with
        # stale_since set while refreshing in the background. numbers_check must poll until
        # stale_since clears rather than comparing the pre-rebuild snapshot against fresh SQL.
        seen = {"n": 0}

        def refreshing(_p):
            seen["n"] += 1
            if seen["n"] < 3:
                return (200, {
                    "stale_since": "2026-12-03T06:00:00Z",
                    "supplier": {"last_message": {"at": "2026-12-01T17:00:00+00:00", "source": {"handle": "m1"}}},
                })
            return (200, {
                "stale_since": None,
                "supplier": {"last_message": {"at": "2026-12-02T21:08:51+00:00", "source": {"handle": "m2"}}},
            })

        clock = iter(range(0, 1000))
        app = FakeApp({
            "object/Supplier/V1?quick=1": refreshing,
            "object/Customer/C1?quick=1": {"stale_since": "2026-12-03T06:00:00Z", "customer": {"open_orders": 1}},
        })
        api = nc.Api(send=app.send, mint=lambda: "t", sleep=lambda s: None, pause_s=0,
                     wait_s=5, clock=lambda: next(clock))
        got = api.get("object/Supplier/V1?quick=1")
        self.assertIsNone(got["stale_since"])
        self.assertEqual(got["supplier"]["last_message"]["at"], "2026-12-02T21:08:51+00:00")
        self.assertEqual(seen["n"], 3)
        with self.assertRaises(nc.ApiError) as ctx:
            api.get("object/Customer/C1?quick=1")
        self.assertEqual(ctx.exception.code, "still_stale")


class Sender(unittest.TestCase):
    def test_only_loopback_gets_and_the_login_post(self):
        self.assertTrue(allowed("GET", API_BASE + "home"))
        self.assertTrue(allowed("POST", API_BASE + "auth/service-login"))
        for method, url in (("POST", API_BASE + "ask"), ("DELETE", API_BASE + "home"),
                            ("PUT", API_BASE + "home"), ("GET", "http://example.com/api/home"),
                            ("GET", API_BASE + "../x"), ("GET", API_BASE), ("GET", API_BASE + "a\nb"),
                            ("GET", "https://127.0.0.1:8780/api/home")):
            self.assertFalse(allowed(method, url), (method, url))
            with self.assertRaises(SenderRefused):
                measure_request(method, url, {}, b"{}" if method != "GET" else None, 1)
        with self.assertRaises(SenderRefused):   # a GET with a body
            measure_request("GET", API_BASE + "home", {}, b"x", 1)


# ---- a healthy world, then the 12-01 walk's wrong numbers --------------------------------------

MONTHS = ["2026-10-01", "2026-11-01"]


def tile_body(columns, rows):
    return {"columns": columns, "rows": rows}


def world(**broken):
    """(routes, answers) of an app and database that agree; ``broken`` names what to break."""
    late = [{"label": "PO 106001", "supplier": "DSM"}]
    if broken.get("test_po"):
        late.append({"label": "PO 100109", "supplier": "Croda"})
    routes = {
        "home": {"needs_attention": {"late_total": len(late), "late_pos": late}},
        "sidebar": {"late_total": len(late) + (1 if broken.get("sidebar_apart") else 0)},
        # the measure session holds the owner reader's claims (``owner_late`` reads whose
        # pinned answer by it)
        "me": {"owner": True, "principal": OWNER},
        "late?offset=0&limit=100": {"total": len(late), "items": late, "more": False},
        # what the late count can judge (12-02 audit: Home said "1 late" while nothing dated
        # 112 of 131 open orders); ``undated`` breaks it to the count the page left unsaid
        "late?offset=0&limit=1": {"total": len(late), "items": late[:1], "more": len(late) > 1,
                                  "buckets": [{"id": "header_requested_date", "kind": "listed",
                                               "count": len(late)}],
                                  **({} if broken.get("undated") else {"dating": {
                                      "open": 131, "undated": 112, "delivered": 3,
                                      "status_unknown": 78}})},
        # Overdue receivables by customer: PHILLIP ADAM's unapplied receipts (989 days) read
        # -CA$157 over 60 days on 12-02; ``over_60`` serves that again
        "insights/receivables_to_chase": tile_body(
            ["customer", "currency", "overdue", "overdue_over_60"],
            [["PHILLIP ADAM INC (NA)", "CAD", "120481.07",
              "-157.19" if broken.get("over_60") else None],
             ["A1 American", "USD", "396553.00", "159242.00"]]),
        "insights/measure_revenue": tile_body(
            ["month", "revenue_currency", "value", "row_count", "unread_cells"],
            [["2026-10-01", "CAD", "100.10", "3", "0"], ["2026-11-01", "CAD", "200.20", "4", "0"]]),
        "insights/measure_gross_margin": tile_body(
            ["month", "margin_currency", "value"], [["2026-11-01", "CAD", "50.00"]]),
        "insights/measure_orders_booked": tile_body(["month", "value"],
                                                    [["2026-10-01", "5"], ["2026-11-01", "7"]]),
        "insights/measure_invoices_issued": tile_body(["month", "value"], [["2026-11-01", "9"]]),
        "insights/measure_customers_invoiced": tile_body(["month", "value"], [["2026-11-01", "4"]]),
        "insights/measure_late_orders": tile_body(["value"], [["59"]]),
        "insights/measure_open_orders": tile_body(["value"], [["713"]]),
        "insights/measure_late_purchase_orders": tile_body(["value"], [[str(len(late))]]),
        "insights/measure_receivables_overdue_net": tile_body(["amount_due_currency", "value"],
                                                              [["CAD", "442021.080"]]),
        "insights/measure_batches_on_hold": tile_body(["value"], [["3"]]),
        "insights/measure_batches_produced": tile_body(["month", "value"], [["2026-11-01", "84"]]),
        "insights/measure_batches_rejected": tile_body(["month", "value"], [["2026-11-01", "0"]]),
        "insights/measure_purchase_orders_placed": tile_body(["month", "value"],
                                                             [["2026-11-01", "107"]]),
        "insights/measure_purchases_ordered": tile_body(
            ["month", "lines_total_currency", "value"], [["2026-11-01", "CAD", "1200.50"],
                                                   ["2026-11-01", "USD", "300.00"]]),
        "insights/measure_payables_open": tile_body(["amount_due_currency", "value"],
                                                    [["CAD", "1550085.06"], ["USD", "-200055.34"]]),
        "insights/measure_payables_overdue": tile_body(["amount_due_currency", "value"],
                                                       [["CAD", "978079.49"]]),
        # the Schedule's late orders: the late_orders measure, as the tile (12-02 walk: the
        # Schedule said 29 by its own rule while Home said 35)
        "schedule/overview?limit=1&offset=0": {"open_backlog": {
            "late_active_count": 29 if broken.get("schedule") else 59}},
        "brief/weekly": {"when": "2026-11-23", "sections": [{"figures": [
            {"label": "Orders booked", "value": "87"}, {"label": "Invoices issued", "value": "105"},
            {"label": "Invoiced (CAD)", "value": "376595.09"},
            {"label": "Invoiced (USD)", "value": "130050.75"},
            {"label": "Late purchase orders", "value": str(len(late))}]}]},
        "team": {"window_to": "2026-12-01", "people": [
            {"name": "Vince Alton", "shared": False,
             "d28": {"mail_received": 3 if broken.get("vince") else 2039}}]},
        "object/Supplier/V06940?quick=1": {"complete": True, "reading": False,
                                   "related": [{"type": "PurchaseOrder"}] * (5 if broken.get("croda") else 109),
                                   "linked": [{"kind": "email", "at": "2021-09-07T10:00:00Z" if
                                               broken.get("croda") else "2026-12-01T15:17:35Z"}]},
        "object/SalesInvoice/IN1?quick=1": {"reading": False, "facts": [
            {"text": "Line count: 2"}, {"text": "Subtotal: 100.00 USD"},
            {"text": "Total amount: 100.00 USD"},
            {"text": "Line 1: A · 1 EA × $60.00 USD · $60.00 USD"},
            {"text": "Line 2: B · 1 EA × $40.00 USD · $" + ("30.00" if broken.get("lines") else "40.00") + " USD"}]},
        "object/Customer/C%3A1?quick=1": {"reading": False, "customer": {
            "orders_total": 8 if broken.get("crown") else 698, "open_orders": 8}},
        "biz/page?kind=customer&h=hc": {"sections": [{"key": "years",
            "columns": ["Currency", "2026 to 12-01", "2025 to 12-01"],
            "rows": [[{"text": "CAD"}, {"money": {"amount": "231194.29"}}, {"money": {"amount": "1"}}]]}]},
    }
    # the audit behind the combined CAD total on the revenue and margin cards: November CAD 821,661.03
    # and USD 490,964.95 at the invoices' own 1.25 is CA$1,435,367.22 (the 12-02 Vince question: the
    # card showed the CAD part alone); ``combined`` breaks it to the unconverted sum
    def bucket(period, cad, usd, total, mcad, musd, mtotal):
        return {"period": period, "cad_amount": cad, "usd_amount": usd, "functional_cad": total,
                "margin_cad": mcad, "margin_usd": musd, "margin_functional_cad": mtotal}
    routes["finance/currency-audit?since=2025-10-01&until=2027-01-01"] = {"months": [
        bucket("2026-10", 637051.47, 688513.34, 1497693.15, 243068.49, 214793.08, 511559.84),
        bucket("2026-11", 821661.03, 490964.95, 1312626.0 if broken.get("combined") else 1435367.22,
               280225.51, 78205.21 if not broken.get("margin") else 175702.18, 377982.02)]}
    routes["records/list?view=batches&f=on_hold:yes&limit=1&facets=false"] = {"total": 3}
    routes["records/list?view=purchase_orders&f=verdict:late&limit=1&facets=false"] = {
        "total": len(late)}
    answers = {
        # the invariants (operating/numbers_invariants.py): the measure's stored value of the
        # late orders is the late count, of any other measure 3; every view rule holds
        "measure_values": lambda p: [("now", "", len(late) if p[0] == "late_purchase_orders" else 3,
                                      0)],
        "po_value_lines": [(578, 0)], "po_value": [(6000, 0, 0)],
        "po_stated_unpriced": [(36000, 0)], "po_outstanding": [(5329, 0)],
        "owed": [(100, 90, 0, 0)], "owed_empty": [(10, 0)], "currency_rows": [(100, 0)],
        # open receivables against Sage's open ledger: (currency, customers, customers apart, ours less Sage's)
        "ar_invoices_vs_ledger": [("CAD", 110, 0, Decimal("0")), ("USD", 22, 0, Decimal("0"))],
        "ar_balances_vs_ledger": [("CAD", 130, 0, Decimal("0")), ("USD", 28, 0, Decimal("0"))],
        "late_pos": [("106001", "DSM")], "test_pos": [("PO100109",)],
        # the late list's orders the database holds (by number); ``not_held``: one it does not
        "late_listed_held": lambda p: [(n,) for n in p[0]
                                       if not (broken.get("not_held") and n == "106001")],
        "po_dating": [(131, 112, 3, 78)],
        # the listed number another order also carries (BC PO100439 / the Portal's PO100439)
        "po_number_shared": [("100439",)] if broken.get("shared") else [],
        "receivables_by_customer": [
            ("PHILLIP ADAM INC (NA)", "CAD", Decimal("120481.07"), Decimal("0")),
            ("A1 American", "USD", Decimal("396553.00"), Decimal("159242.00"))],
        "revenue": [(date(2026, 10, 1), "CAD", Decimal("100.10")), (date(2026, 11, 1), "CAD", Decimal("200.20"))],
        "gross_margin": [(date(2026, 11, 1), "CAD", Decimal("50.00"))],
        "orders_booked": [(date(2026, 10, 1), 5), (date(2026, 11, 1), 7)],
        "invoices_issued": [(date(2026, 11, 1), 9)], "customers_invoiced": [(date(2026, 11, 1), 4)],
        "late_orders": [(59,)], "open_orders": [(713,)], "batches_on_hold": [(3,)],
        "batches_produced": [(date(2026, 11, 1), 84)],
        "batches_rejected": [(date(2026, 11, 1), 0)],
        "purchase_orders_placed": [(date(2026, 11, 1), 107)],
        "purchases_ordered": [(date(2026, 11, 1), "CAD", Decimal("1200.50")),
                              (date(2026, 11, 1), "USD", Decimal("300.00"))],
        "payables_open": [("CAD", Decimal("1550085.06")), ("USD", Decimal("-200055.34"))],
        "payables_overdue": [("CAD", Decimal("978079.49"))],
        "overdue_receivables": [("CAD", Decimal("442021.08"))],
        "weekly_orders": [(87,)], "weekly_invoices": [(105,)],
        "weekly_invoiced": lambda p: [(Decimal("376595.09") if p["c"] == "CAD" else Decimal("130050.75"),)],
        "top_suppliers": [("hs", "Croda Canada Ltd", "V06940", 109)],
        "last_message": [(date(2026, 12, 1), date(2026, 12, 1))],
        "top_customers": [("hc", "Crown Grooming Ltd.", 698)],
        # the record each account's lineage names first: the id its page is opened by
        "customers_records": [("C:1",)],
        "suppliers_records": lambda p: [("V" + p[1][1:] if p[1] != "hs" else "V06940",)],
        "open_orders_of": [(8,)], "sales_ytd": [("CAD", Decimal("231194.29"))],
        "top_mailboxes": [("Vince Alton", "vince@x.com")], "person_mail": [(2039,)],
        "invoice_subjects": [("hi", "IN1", Decimal("100.00"), "USD", Decimal("100.00"))],
        "invoice_receivables_only": [(2680, 84717)],
        "stock_reconcile": [("reconciles", 100)],
        "revenue_combined": [
            (date(2026, 10, 1), "CAD", Decimal("637051.47"), Decimal("637051.47")),
            (date(2026, 10, 1), "USD", Decimal("688513.34"), Decimal("860641.675")),
            (date(2026, 11, 1), "CAD", Decimal("821661.03"), Decimal("821661.03")),
            (date(2026, 11, 1), "USD", Decimal("490964.95"), Decimal("613706.1875"))],
        "margin_combined": [
            (date(2026, 10, 1), "CAD", Decimal("243068.49"), Decimal("243068.49")),
            (date(2026, 10, 1), "USD", Decimal("214793.08"), Decimal("268491.35")),
            (date(2026, 11, 1), "CAD", Decimal("280225.51"), Decimal("280225.51")),
            (date(2026, 11, 1), "USD", Decimal("78205.21"), Decimal("97756.5125"))],
    }
    # the app's own Insights list names the tiles it serves: the ones this world serves
    routes["insights"] = {"items": [{"id": k[len("insights/"):]} for k in routes
                                    if k.startswith("insights/")], "hidden": []}
    return routes, answers


OWNER = "employee:owner"
_STORES: list[Any] = []


def owner_store(rows=None, *, status_text="The answer.", question=None) -> Path:
    """An app data folder whose tile store holds the owner's pinned late-PO answer: ``rows``
    as the model's list card (None: never asked)."""
    from operating.saved_tiles import TileStore
    from operator_api import panel_answers as pa
    tmp = tempfile.TemporaryDirectory()
    _STORES.append(tmp)
    if rows is None:
        return Path(tmp.name)
    (panel,) = pa.serving("home.late")
    pid = panel["id"]
    question = question or pa.panels()[pid]["question"]
    store, tid = TileStore(tmp.name), pa.tile_id(pid)
    store.ask(OWNER, "owner", tid, question, "asked")
    answer = {"answer_id": tid + "-1", "question": question, "direct_answer": status_text,
              "presentation": {"show": "list", "title": "Late POs", "left_off": [],
                               "table": {"columns": ["PO", "Supplier", "Late", "Why"],
                                         "rows": [list(r) for r in rows],
                                         "total": len(rows), "complete": True}}}
    assert store.pin(OWNER, tid, answer=answer, marks={"s": "v1"}, door_mark="d",
                     as_of="2026-12-09T17:00:00Z", question=question,
                     reason={"why": "asked", "by": "person"})
    return Path(tmp.name)


def late_rows(broken: Mapping[str, Any]) -> list[list[str]]:
    rows = [["PO 106001", "DSM", "6 days", "none received"]]
    if broken.get("test_po"):
        rows.append(["PO 100109", "Croda", "2 days", "a test order"])
    return rows


def run_world(**broken):
    routes, answers = world(**broken)
    app = FakeApp(routes)
    db = FakeDb(answers)
    ctx_extra = {"invoice_reader": lambda dsn: (10, []),
                 "app_data": owner_store(late_rows(broken)),
                 "face_reader": STORED_FACE}
    ctx = nc.Ctx(api_for(app), db, NOW, **ctx_extra)
    return {r.id: r for r in nc.run_checks(ctx)}, ctx


class Fixture(unittest.TestCase):
    def test_a_healthy_world_matches_everywhere_it_can_be_read(self):
        results, _ctx = run_world()
        wrong = {k: (r.status, r.detail) for k, r in results.items()
                 if r.status not in ("match", "retired")}
        # the only figures not readable in this fixture: nothing (every route is served)
        self.assertEqual(wrong, {}, wrong)
        self.assertIn("customer.1.orders", results)
        self.assertGreaterEqual(len(results), 30)

    def test_the_wrong_numbers_of_the_walk_are_each_caught(self):
        results, _ = run_world(test_po=True, vince=True, croda=True, crown=True, lines=True,
                               schedule=True, sidebar_apart=True)
        for key in ("schedule.late_orders", "late_pos.no_test_po",
                    "tile.late_purchase_orders", "people_mail.1",
                    "supplier.1.pos", "supplier.1.last_message", "customer.1.orders",
                    "invoice.IN1.lines"):
            self.assertEqual(results[key].status, "mismatch", (key, results[key].detail))
        self.assertIn("2021-09-07", results["supplier.1.last_message"].detail)
        # Home and the list state the model's one answer (two rows here): they agree
        self.assertEqual(results["late_pos.home_total"].status, "match")
        # what was not broken still matches: no check turns red because another did
        self.assertEqual(results["customer.1.open_orders"].status, "match")
        self.assertEqual(results["tile.revenue"].status, "match")

    def test_every_listed_late_order_is_one_real_purchase_order_on_record(self):
        """The late list is the model's judgement; what is checked is that each order it
        lists is a purchase order the database holds, under a number only it carries (no
        date rule decides lateness here: no "dating" figures are read)."""
        healthy, ctx = run_world()
        for key in ("late_pos.listed_on_record", "late_pos.number_one_order"):
            self.assertEqual(healthy[key].status, "match", key)
        self.assertFalse([k for k in healthy if k.startswith("late_pos.dating")])
        self.assertNotIn("po_dating", ctx.db.asked)
        missing, _ = run_world(not_held=True)
        self.assertEqual(missing["late_pos.listed_on_record"].status, "mismatch")
        shared, _ = run_world(shared=True)
        self.assertEqual(shared["late_pos.number_one_order"].status, "mismatch")

    def test_open_receivables_short_of_sage_are_counted_per_customer_and_stated_per_currency(self):
        """12-07: 14 invoices keyed straight into AR were no sales_invoices row, so our open
        invoices fell CA$294,038.36 and US$262,934.04 short of Sage's open ledger (5 and 6
        customers): the rule counts the customers apart and says the delta per currency."""
        routes, answers = world()
        answers["ar_invoices_vs_ledger"] = [("CAD", 110, 5, Decimal("-294038.36")),
                                            ("USD", 22, 6, Decimal("-262934.04"))]
        ctx = nc.Ctx(api_for(FakeApp(routes)), FakeDb(answers), NOW)
        got = {r.id: r for r in nc.run_checks(ctx, "invariant.ar_open")}
        short, whole = got["invariant.ar_open.invoices_vs_ledger"], got["invariant.ar_open.balances_vs_ledger"]
        self.assertEqual((ctx.disagreements["ar_open.invoices_vs_ledger"]["count"],
                          ctx.disagreements["ar_open.invoices_vs_ledger"]["of"]), (11, 132))
        self.assertIn("CAD -294038.36", short.detail)
        self.assertIn("USD -262934.04", short.detail)
        self.assertEqual(ctx.disagreements["ar_open.balances_vs_ledger"]["count"], 0)   # no rule turns red for another
        self.assertIn("CAD +0.00", whole.detail)
        sqls = FakeDb(answers)
        nc.run_checks(nc.Ctx(api_for(FakeApp(routes)), sqls, NOW), "invariant.ar_open")
        self.assertIn("biz.receivable_documents", sqls.sqls["ar_invoices_vs_ledger"])
        self.assertIn("biz.sales_invoices", sqls.sqls["ar_invoices_vs_ledger"])
        self.assertIn("biz.customer_balances", sqls.sqls["ar_balances_vs_ledger"])

    def test_an_unapplied_receipt_never_reads_as_a_debt_over_60_days(self):
        healthy, _ = run_world()
        self.assertEqual(healthy["tile.receivables_to_chase.overdue_over_60"].status, "match")
        wrong, _ = run_world(over_60=True)
        got = wrong["tile.receivables_to_chase.overdue_over_60"]
        self.assertEqual(got.status, "mismatch")
        self.assertIn("PHILLIP ADAM", got.detail)
        self.assertEqual(wrong["tile.receivables_to_chase.overdue"].status, "match")

    def test_the_combined_cad_total_and_the_margin_by_currency_are_checked_to_the_cent(self):
        healthy, _ = run_world()
        for key in ("home_card.revenue_combined", "home_card.margin_combined"):
            self.assertEqual(healthy[key].status, "match", healthy[key].detail)
        # the 12-02 wrong figure: the two currencies added unconverted (1,312,626.00)
        wrong, _ = run_world(combined=True)
        self.assertEqual(wrong["home_card.revenue_combined"].status, "mismatch")
        self.assertIn("2026-11|total in CAD", wrong["home_card.revenue_combined"].detail)
        self.assertEqual(wrong["home_card.margin_combined"].status, "match")   # no check turns red for another
        # the 12-02 margin shift: USD margin 175,702.18 on the page, 78,205.21 in the database
        shifted, _ = run_world(margin=True)
        self.assertEqual(shifted["home_card.margin_combined"].status, "mismatch")
        self.assertIn("2026-11|USD", shifted["home_card.margin_combined"].detail)
        self.assertEqual(shifted["home_card.revenue_combined"].status, "match")

    def test_a_panel_that_says_none_found_is_a_shown_value_not_an_unreadable_one(self):
        routes, answers = world()
        routes["object/Supplier/V06940?quick=1"]["linked"] = []
        got = {r.id: r for r in nc.run_checks(nc.Ctx(api_for(FakeApp(routes)), FakeDb(answers), NOW),
                                              "supplier")}
        self.assertEqual(got["supplier.1.last_message"].status, "mismatch")
        self.assertEqual(got["supplier.1.last_message"].page, "None found")

    def test_a_group_with_no_amount_is_no_unreadable_figure_but_a_wrong_one_still_is(self):
        # 12 purchase orders hold no total, so no currency: the tile shows a month's row with
        # neither (live 12-02: "page: no value" for the whole tile); every priced group is
        # still compared to the cent
        routes, answers = world()
        routes["insights/measure_purchases_ordered"]["rows"].append(["2026-11-01", None, None])
        answers["purchases_ordered"] = answers["purchases_ordered"] + [(date(2026, 11, 1), None, None)]
        ctx = nc.Ctx(api_for(FakeApp(routes)), FakeDb(answers), NOW)
        got = {r.id: r for r in nc.run_checks(ctx, "tile.purchases_ordered")}
        self.assertEqual(got["tile.purchases_ordered"].status, "match")
        routes["insights/measure_purchases_ordered"]["rows"][0][2] = "1200.51"
        ctx = nc.Ctx(api_for(FakeApp(routes)), FakeDb(answers), NOW)
        got = {r.id: r for r in nc.run_checks(ctx, "tile.purchases_ordered")}
        self.assertEqual(got["tile.purchases_ordered"].status, "mismatch")

    def test_a_truncated_first_month_is_a_difference(self):
        routes, answers = world()
        answers["revenue"] = [(date(2026, 10, 1), "CAD", Decimal("112.10")),
                              (date(2026, 11, 1), "CAD", Decimal("200.20"))]
        ctx = nc.Ctx(api_for(FakeApp(routes)), FakeDb(answers), NOW)
        got = {r.id: r for r in nc.run_checks(ctx, "tile.revenue")}["tile.revenue"]
        self.assertEqual(got.status, "mismatch")
        self.assertIn("2026-10-01|CAD", got.detail)

    def test_a_missing_route_or_query_is_unreadable_not_silent(self):
        routes, answers = world()
        del routes["team"]
        answers["batches_on_hold"] = RuntimeError("standby gone")
        answers["top_suppliers"] = []
        results, _ = (lambda ctx: ({r.id: r for r in nc.run_checks(ctx)}, ctx))(
            nc.Ctx(api_for(FakeApp(routes)), FakeDb(answers), NOW))
        self.assertEqual(results["people_mail"].status, "unreadable")
        self.assertEqual(results["tile.batches_on_hold"].status, "unreadable")
        self.assertIn("standby gone", results["tile.batches_on_hold"].detail)
        self.assertEqual(results["supplier"].status, "unreadable")
        self.assertIn("no supplier", results["supplier"].detail)

    def test_a_person_the_page_hides_is_passed_over_and_none_listed_is_unreadable(self):
        routes, answers = world()
        routes["team"]["people"] = []
        got = {r.id: r for r in nc.run_checks(nc.Ctx(api_for(FakeApp(routes)), FakeDb(answers), NOW),
                                              "people_mail")}
        self.assertEqual(got["people_mail"].status, "unreadable")

    def test_one_person_within_the_declared_tolerance_only(self):
        routes, answers = world()
        for page, status in ((1990, "match"), (1900, "mismatch")):
            routes["team"]["people"][0]["d28"]["mail_received"] = page
            got = {r.id: r for r in nc.run_checks(
                nc.Ctx(api_for(FakeApp(routes)), FakeDb(answers), NOW), "people_mail")}
            self.assertEqual(got["people_mail.1"].status, status, page)

    def owner_late(self, app_data, me=None):
        api = api_for(FakeApp({"me": me or {"owner": True, "principal": OWNER}}))
        return {r.id: r for r in nc.run_checks(
            nc.Ctx(api, FakeDb({"late_listed_held": lambda p: [(n,) for n in p[0]],
                                "test_pos": [], "po_number_shared": []}), NOW,
                   app_data=app_data, face_reader=STORED_FACE), "late_pos")}

    def test_no_face_reader_given_the_late_checks_say_unreadable_never_zero(self):
        api = api_for(FakeApp({"me": {"owner": True, "principal": OWNER}}))
        got = {r.id: r for r in nc.run_checks(
            nc.Ctx(api, FakeDb({"late_listed_held": [], "test_pos": [],
                                "po_number_shared": []}), NOW,
                   app_data=owner_store([["PO 1", "S", "x", "y"]])), "late_pos")}
        for cid in ("late_pos.home_total", "late_pos.sidebar_total", "late_pos.list_total"):
            self.assertEqual(got[cid].status, "unreadable", cid)
            self.assertIn("reader of the stored panel answer", got[cid].detail or "")

    def test_the_owners_pinned_answer_is_read_from_the_store_no_row_lost_at_1_10_60(self):
        for n in (1, 10, 60):
            rows = [[f"PO {i}", "S", "1 day", "x"] for i in range(n)]
            got = self.owner_late(owner_store(rows))
            for cid in ("late_pos.home_total", "late_pos.sidebar_total", "late_pos.list_total"):
                self.assertEqual((got[cid].status, got[cid].page, got[cid].truth),
                                 ("match", str(n), str(n)), (n, cid, got[cid].detail))
            self.assertEqual(got["late_pos.listed_on_record"].status, "match")

    def test_an_answer_never_asked_is_said_never_a_zero_and_a_failed_list_unreadable(self):
        got = self.owner_late(owner_store(None))
        for cid in ("late_pos.home_total", "late_pos.sidebar_total", "late_pos.list_total"):
            self.assertEqual((got[cid].status, got[cid].page), ("match", "Not asked"), cid)
        # an answer pinned to other words is not this question's: not asked
        got = self.owner_late(owner_store([["PO 1", "S", "x", "y"]], question="Other words?"))
        self.assertEqual(got["late_pos.home_total"].page, "Not asked")
        # a session that is not the owner's: whose answer is unknown, said
        got = self.owner_late(owner_store(None), me={"owner": False, "principal": "employee:x"})
        self.assertEqual(got["late_pos.home_total"].status, "unreadable")
        self.assertIn("not the owner reader", got["late_pos.home_total"].detail)
        # no app data folder: said
        got = self.owner_late(None)
        self.assertIn("no app data folder", got["late_pos.list_total"].detail)

    def test_a_failed_answer_leaves_the_list_total_unreadable(self):
        from operating import panel_store as pa
        app = owner_store(None)
        with unittest.mock.patch.object(pa, "status_of", return_value=("failed", "it broke")):
            got = self.owner_late(app)
        self.assertEqual(got["late_pos.list_total"].status, "unreadable")
        self.assertIn("it broke", got["late_pos.list_total"].detail)

    def test_the_panel_stores_not_asked_words_are_the_tiles(self):
        from operating import panel_store
        from operator_api import tiles
        self.assertEqual(panel_store._TILE_NOT_ASKED, tiles._NOT_ASKED)

    def test_the_subject_cap_holds_with_many_busy_suppliers(self):
        routes, answers = world()
        answers["top_suppliers"] = [(f"h{i}", f"S{i}", f"V{i}", 10 + i) for i in range(60)][:checks.SUBJECTS]
        for i in range(60):
            routes[f"object/Supplier/V{i}?quick=1"] = {"reading": False, "related": [{"type": "PurchaseOrder"}] * (10 + i),
                                              "linked": [{"kind": "email", "at": "2026-12-01T00:00:00Z"}]}
        got = [r for r in nc.run_checks(nc.Ctx(api_for(FakeApp(routes)), FakeDb(answers), NOW),
                                        "supplier")]
        self.assertEqual(len(got), 2 * checks.SUBJECTS)
        self.assertTrue(all(r.status == "match" for r in got), [r.detail for r in got])


def summary_page(n, at="2026-12-01T15:17:35Z", not_established=()):
    """A supplier page as the API serves it with the account summary (``supplier``)."""
    return {"complete": True, "reading": False, "related": [{"type": "PurchaseOrder"}] * 3,
            "linked": [{"kind": "email", "at": "2021-05-11T10:00:00Z"}],
            "supplier": {"orders_total": n, "drafts": 12, "pilot": 12,
                         "last_message": {"kind": "email", "at": at, "label": "RE: COA",
                                          "source": {"handle": "graph-mail://b/m@c"}} if at else None,
                         "not_established": list(not_established)}}


class InvoiceReconciliation(unittest.TestCase):
    def test_partial_coverage_reaches_status_without_masking_incidents(self):
        from operating import ops_alarms_invoices as inv
        missing = {"subtotal": None, "pilot": True}
        known = {"handle": "si://1", "invoice_number": "IN1", "pilot": True,
                 "subtotal": Decimal("10.00"), "currency": "CAD", "lines": 2, "priced": 2,
                 "revenue": Decimal("9.00"), "currencies": 1, "lines_currency": "CAD"}
        for n, rows, status, state in (
                (0, [], "unreadable", "breach"), (1, [missing], "unreadable", "breach"),
                (100, [missing], "match", "ok"), (2, [], "match", "ok"),
                (100, [missing, known], "mismatch", "breach")):
            with self.subTest(total=n, findings=len(rows)), tempfile.TemporaryDirectory() as tmp:
                db = unittest.mock.Mock(dsn="fixture")
                db.q.return_value = [(True,)]
                state_dir = Path(tmp)
                check = ("invoice_lines_reconcile", checks.invoice_lines_reconcile)
                with unittest.mock.patch.object(checks, "REGISTRY", [check]), \
                        unittest.mock.patch.object(inv, "read", return_value=(n, rows)):
                    receipt = nc.run(state_dir, api=FakeApp({}), db=db, now=NOW)
                result, = receipt["results"]
                self.assertEqual(result["status"], status)
                got = alarm.numbers_check(state_dir, NOW, True)
                self.assertEqual(got["state"], state)
                self.assertEqual(got["value"], int(state == "breach"))
                if rows:
                    self.assertIn(f"{n - 1} of {n} invoices evaluated", result["detail"])
                    self.assertIn("1 without a subtotal", nc.lines(receipt)[0])
                if status == "mismatch":
                    self.assertEqual(result["page"], 1)
                    self.assertIn("invoice_lines_reconcile", got["detail"])
                    # the differing invoice is named with why (12-15: "page 18" named none)
                    self.assertIn("first: IN1 (line total below subtotal)", result["detail"])


class SupplierPanels(unittest.TestCase):
    """The supplier panel reads the account summary (12-02 live: "POs on record 0" and "Last
    message None found" or 2021-05-11 against the database's 1,893 POs and 2026-12-01)."""

    def run_supplier(self, routes, answers):
        return {r.id: r for r in nc.run_checks(
            nc.Ctx(api_for(FakeApp(routes)), FakeDb(answers), NOW), "supplier")}

    def test_the_account_summary_is_what_the_panel_shows_not_the_records_it_lists(self):
        routes, answers = world()
        routes["object/Supplier/V06940?quick=1"] = summary_page(109)
        got = self.run_supplier(routes, answers)
        self.assertEqual((got["supplier.1.pos"].status, got["supplier.1.last_message"].status),
                         ("match", "match"), [r.detail for r in got.values()])
        routes["object/Supplier/V06940?quick=1"] = summary_page(3, at="2021-05-11T10:00:00Z")
        got = self.run_supplier(routes, answers)
        self.assertEqual(got["supplier.1.pos"].status, "mismatch")
        self.assertIn("2021-05-11", got["supplier.1.last_message"].detail)

    def test_a_summary_that_could_not_count_or_read_is_a_difference_never_zero(self):
        routes, answers = world()
        routes["object/Supplier/V06940?quick=1"] = summary_page(None, at=None, not_established=[
            "Purchase orders: could not be counted", "Last message: could not be read (x)"])
        got = self.run_supplier(routes, answers)
        # a count the panel says it could not make is no number: unreadable, said
        self.assertEqual(got["supplier.1.pos"].status, "unreadable")
        self.assertIn("Not counted", got["supplier.1.pos"].detail)
        self.assertEqual(got["supplier.1.last_message"].status, "mismatch")
        self.assertEqual(got["supplier.1.last_message"].page, "Not read")

    def test_no_tagged_message_and_none_found_agree(self):
        routes, answers = world()
        routes["object/Supplier/V06940?quick=1"] = summary_page(109, at=None)
        answers["last_message"] = [(None, None)]
        got = self.run_supplier(routes, answers)
        self.assertEqual(got["supplier.1.last_message"].status, "match")
        self.assertEqual(got["supplier.1.last_message"].page, "None found")
        # the database has a message and the panel says none: a difference
        answers["last_message"] = [(date(2026, 12, 1), date(2026, 12, 1))]
        self.assertEqual(self.run_supplier(routes, answers)["supplier.1.last_message"].status,
                         "mismatch")

    def test_the_page_is_opened_at_the_accounts_own_record_never_by_its_joined_code(self):
        routes, answers = world()
        # a merged account: its code joins two copies' codes and opens no page (12-14 live)
        answers["top_suppliers"] = [("hs", "PETRA-1, LP", "PETR11 / V04400", 109)]
        bc_id = 'Supplier:bc.vendors:{"id":"a8"}'
        routes["object/Supplier/" + quote(bc_id, safe="") + "?quick=1"] = summary_page(109)
        answers["suppliers_records"] = [(bc_id,), ('Supplier:portal.app_supplier:{"id":"c1"}',)]
        got = self.run_supplier(routes, answers)
        self.assertEqual({r.status for r in got.values()}, {"match"}, [r.detail for r in got.values()])
        # a lineage naming no record: unreadable, never a 0
        answers["suppliers_records"] = []
        got = self.run_supplier(routes, answers)
        self.assertEqual(got["supplier.1.pos"].status, "unreadable")
        self.assertIn("lineage names no record", got["supplier.1.pos"].detail)


class OrderDefinition(unittest.TestCase):
    """What the truth side counts as a sales order, evaluated over one row of each kind the
    sales orders hold (12-02 live: quotes and FileMaker order-entry forms were counted)."""

    ROWS = [  # (name, of_record, order_type, status, source_systems, open_state, is_test)
        ("sage order", 1, "order", "open", "sage", "live", 0),
        ("sage and portal order", 1, "order", "open", "portal,sage", "live", None),
        ("sage quote", 1, "quote", "open", "sage", "live", 0),
        ("filemaker form", 0, None, "open", "filemaker", "live", 0),
        ("portal only", 0, None, "open", "portal", "live", 0),
        ("bc pilot copy", 0, None, "open", "bc", "copy_of_record", 0),
        ("unknown kind", None, None, "open", None, None, 0),
        ("closed sage order", 1, "order", "closed", "sage", None, 0),
        ("test sage order", 1, "order", "open", "sage", "live", 1),
        ("test portal order", 0, None, "open", "portal", "live", 1),
    ]

    def names(self, cond):
        import sqlite3
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE so (name, of_record, order_type, status, source_systems, open_state, is_test)")
        db.executemany("INSERT INTO so VALUES (?, ?, ?, ?, ?, ?, ?)", self.ROWS)
        return {r[0] for r in db.execute(f"SELECT name FROM so t WHERE {cond}")}

    def test_booked_is_a_sage_order_never_a_quote_a_form_or_an_order_held_elsewhere(self):
        self.assertEqual(self.names(checks.order_booked("t")),
                         {"sage order", "sage and portal order", "closed sage order"})
        self.assertEqual(self.names(checks.ORDER_BOOKED), self.names(checks.order_booked("t")))

    def test_open_counts_orders_held_elsewhere_but_no_quote_or_filemaker_form(self):
        self.assertEqual(self.names(checks.order_open("t")),
                         {"sage order", "sage and portal order", "portal only", "bc pilot copy"})


class StatusAndAlarm(unittest.TestCase):
    def test_run_writes_status_and_a_partial_run_does_not(self):
        routes, answers = world(test_po=True)
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            status = nc.run(state, api=api_for(FakeApp(routes)), db=FakeDb(answers), now=NOW)
            self.assertEqual(status["match"] + status["mismatch"] + status["unreadable"], status["total"])
            self.assertGreater(status["mismatch"], 0)
            path = state / "numbers-check" / "status.json"
            # owner and group read: the alarms and the quality watch read it as other users of
            # the state dir's group (at 0600 both said "has not run", 12-10)
            self.assertEqual(oct(path.stat().st_mode & 0o777), "0o640")
            kept = json.loads(path.read_text())
            self.assertEqual(kept["total"], status["total"])
            # the definition versions it checked: Insights' Trusted mark is tied to them
            from operating import measures as ms
            self.assertEqual(kept["measure_versions"]["revenue"], ms.version(ms.measures()["revenue"]))
            nc.run(state, api=api_for(FakeApp(routes)), db=FakeDb(answers), now=NOW, only="tile.revenue")
            self.assertEqual(json.loads(path.read_text())["total"], status["total"])
            self.assertEqual(len(kept["history"]), 1)

    def test_exit_code_is_nonzero_for_a_difference_or_an_unreadable_figure(self):
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.object(
                nc, "run", return_value={"mismatch": 0, "unreadable": 1, "total": 3, "match": 2,
                                         "results": []}), unittest.mock.patch("builtins.print"):
            self.assertEqual(nc.main(["run", "--state-dir", tmp]), 1)
        with unittest.mock.patch.object(nc, "run", return_value={"mismatch": 0, "unreadable": 0,
                                                                 "total": 3, "match": 3, "results": []}), \
                unittest.mock.patch("builtins.print"):
            self.assertEqual(nc.main(["run"]), 0)

    def test_the_alarm_names_what_differs_and_reads_only_a_complete_recent_run(self):
        def status(**kw):
            base = {"checked_at": "2026-12-02T06:30:00Z", "ok": True, "total": 40, "match": 38,
                    "mismatch": 1, "unreadable": 1,
                    "results": [{"id": "late_pos.no_test_po", "status": "mismatch"},
                                {"id": "supplier.2.pos", "status": "unreadable"}]}
            return {**base, **kw}
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)

            def put(value):
                (state / "numbers-check").mkdir(exist_ok=True)
                (state / "numbers-check" / "status.json").write_text(json.dumps(value))

            self.assertIsNone(alarm.numbers_check(state, NOW, False))           # not installed, never ran
            self.assertEqual(alarm.numbers_check(state, NOW, True)["state"], "breach")
            put(status())
            found = alarm.numbers_check(state, NOW, False)
            self.assertEqual((found["state"], found["level"]), ("breach", "high"))
            self.assertIn("late_pos.no_test_po", found["detail"])
            self.assertIn("38 of 40", found["detail"])
            self.assertIn("could not be read: supplier.2.pos", found["detail"])
            self.assertIn("Numbers: 38 of 40", alarm.digest_line(found))
            put(status(mismatch=0, unreadable=0, match=40, results=[]))
            self.assertEqual(alarm.numbers_check(state, NOW, False)["state"], "ok")
            put(status(mismatch=0, unreadable=0, match=40, checked_at="2026-11-30T06:30:00Z"))
            stale = alarm.numbers_check(state, NOW, False)
            self.assertEqual(stale["state"], "breach")
            self.assertIn("last ran", stale["detail"])
            put(status(total=0, match=0, mismatch=0, unreadable=0))
            self.assertEqual(alarm.numbers_check(state, NOW, False)["state"], "breach")
            put({"checked_at": "garbage"})
            self.assertEqual(alarm.numbers_check(state, NOW, False)["state"], "breach")
            # a status this reader cannot open is said as unreadable, never "has not run"
            put(status(mismatch=0, unreadable=0, match=40, results=[]))
            (state / "numbers-check" / "status.json").chmod(0)
            try:
                if os.access(state / "numbers-check" / "status.json", os.R_OK):
                    self.skipTest("running as root: every file is readable")
                denied = alarm.numbers_check(state, NOW, True)
            finally:
                (state / "numbers-check" / "status.json").chmod(0o640)
            self.assertEqual((denied["state"], denied["level"]), ("breach", "high"))
            self.assertIn("cannot be read here (PermissionError)", denied["detail"])
            self.assertNotIn("has not run", denied["detail"])

    def test_stock_history_that_does_not_add_up_is_information_a_rising_cause_is_the_breach(self):
        """Some Sage items' history can never add up to on hand (stock that predates it), so the
        check cannot be a difference against 0 that never closes: the items that do not, by
        cause, are standing disagreements; the alarm stays open only on a cause whose share of
        items rose against the last earlier day, and a count that rises with the items does not."""
        routes, answers = world()

        def night(day, opening, items=1000):
            answers["stock_reconcile"] = [
                ("reconciles", items - opening - 16), ("opening_balance_before_history", opening),
                ("unit_not_convertible", 16)]
            status = nc.run(state, api=api_for(FakeApp(routes)), db=FakeDb(answers),
                            now=NOW + timedelta(days=day))
            path = state / "numbers-check" / "status.json"
            kept = json.loads(path.read_text())
            kept.update(mismatch=0, unreadable=0, results=[])   # this fixture's other checks: none
            path.write_text(json.dumps(kept))
            return status, alarm.numbers_check(state, NOW + timedelta(days=day, hours=1), True)

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            first, found = night(0, 229)
            self.assertEqual([r["status"] for r in first["results"]
                              if r["id"] == "stock_reconcile"], ["match"])   # information
            self.assertIn("229 of 1000 items", found["detail"])
            self.assertEqual(found["state"], "ok")                           # a first run: no change
            for day, opening, items in ((1, 229, 1000), (2, 458, 2000)):     # standing; a count that
                status, found = night(day, opening, items)                   # rises with the table
                d = status["disagreements"]["stock_opening_balance_before_history"]
                self.assertEqual(d["share_change"], 0.0)
                self.assertEqual(found["state"], "ok", day)
            status, found = night(3, 600, 2000)                              # a share that rose
            self.assertGreater(status["disagreements"]["stock_opening_balance_before_history"]
                               ["share_change"], 0)
            self.assertEqual((found["state"], found["value"]), ("breach", 1))
            status, found = night(4, 500, 2000)                              # a fall closes it
            self.assertEqual(found["state"], "ok")

    def test_the_alarm_is_wired_into_the_pass_and_the_daily_mail(self):
        from operating import ops_alarms
        self.assertIn("numbers_check", ops_alarms.LABELS)
        src = Path(ops_alarms.__file__).read_text() + Path(
            ops_alarms.__file__).with_name("ops_alarms_outcomes.py").read_text()
        self.assertIn("_numbers.numbers_check(", src)
        self.assertIn("_numbers.digest_line", src)

    def test_truth_check_numbers_runs_the_number_check(self):
        from operating import truth_check
        with unittest.mock.patch.object(nc, "main", return_value=7) as m:
            self.assertEqual(truth_check.main(["numbers", "run", "--only", "tile"]), 7)
        m.assert_called_once_with(["run", "--only", "tile"])

    def test_default_dsn_uses_plx_eval_role_for_po_events_access(self):
        self.assertIn("user=plx_eval", nc.DEFAULT_DSN)
        self.assertNotIn("user=plx_api", nc.DEFAULT_DSN)

    def test_the_retired_weekly_check_is_said_never_counted_and_the_note_is_a_line(self):
        res = {r.id: r for r in nc.run_checks(nc.Ctx(api_for(FakeApp({})), FakeDb({}), NOW),
                                              only="weekly")}
        self.assertEqual((res["weekly"].status, res["weekly"].detail),
                         ("retired", "retired: the weekly review is free text (12-09)"))
        counts = nc.summary([*res.values(), nc.Result("x", "x", "", "count", nc.MATCH)])
        self.assertEqual((counts["total"], counts["match"], counts["unreadable"],
                          counts["retired"]), (1, 1, 0, 1))
        status = {"checked_at": NOW.isoformat(), "ok": True, **counts,
                  "notes": ["2680 of 84717 invoice rows are held only as a Sage receivables "
                            "document (no invoice record or page; Ask reads them)"],
                  "results": [r.public() for r in res.values()]}
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "numbers-check"
            home.mkdir()
            (home / "status.json").write_text(json.dumps(status))
            got = alarm.numbers_check(Path(tmp), NOW, True)
        self.assertEqual(got["state"], "ok")
        self.assertIn("weekly retired: the weekly review is free text (12-09)", got["detail"])
        self.assertIn("2680 of 84717 invoice rows are held only as a Sage receivables",
                      got["detail"])
        self.assertIn("2680 of 84717", "\n".join(nc.lines(status)))


class InvoiceSubjects(unittest.TestCase):
    def test_subjects_have_an_invoice_record_and_receivables_only_rows_are_counted(self):
        results, ctx = run_world()
        self.assertIn("lineage", ctx.db.sqls["invoice_subjects"])
        self.assertIn("SalesInvoice:", ctx.db.sqls["invoice_subjects"])
        self.assertIn("2680 of 84717 invoice rows are held only as a Sage receivables document",
                      " ".join(ctx.notes))
        self.assertEqual(results["invoice.IN1.total"].status, "match")


class StandbyReplayTests(unittest.TestCase):
    """12-16: one figure said unreadable for a day after the standby's replay cancelled its
    read once ("conflict with recovery"); the read is repeated (``standby_route.survive``)."""

    def test_a_read_the_replay_cancelled_is_read_again(self) -> None:
        import contextlib
        from unittest import mock

        class Cancelled(Exception):
            sqlstate = "40001"

        class Conn:
            def __init__(self) -> None:
                self.calls = 0

            def transaction(self):
                return contextlib.nullcontext()

            def execute(self, sql, params=()):
                self.calls += 1
                if self.calls == 1:
                    raise Cancelled("canceling statement due to conflict with recovery")
                return mock.Mock(fetchall=lambda: [(7,)])

        db = nc.Db("dbname=x")
        db.conn = Conn()
        with mock.patch("operating.pg.row_reads.resolve_on", lambda conn, sql, s: sql), \
                mock.patch("time.sleep", lambda s: None):
            self.assertEqual(db.q("SELECT 7"), [(7,)])
        self.assertEqual(db.conn.calls, 2)

    def test_any_other_error_is_said_at_once(self) -> None:
        import contextlib
        from unittest import mock

        class Conn:
            calls = 0

            def transaction(self):
                return contextlib.nullcontext()

            def execute(self, sql, params=()):
                Conn.calls += 1
                raise ValueError("no such column")

        db = nc.Db("dbname=x")
        db.conn = Conn()
        with mock.patch("operating.pg.row_reads.resolve_on", lambda conn, sql, s: sql):
            with self.assertRaises(ValueError):
                db.q("SELECT x")
        self.assertEqual(Conn.calls, 1)

if __name__ == "__main__":
    unittest.main()


class ExactParityRegressions(unittest.TestCase):
    """Regression guard: numbers_check must stay strict and flag missing late POs,
    undated/delivered-not-received drift, and missing newly-overdue CAD customers."""

    def test_missing_late_po_dating_shift_and_missing_cad_customers_are_all_mismatches(self):
        routes, answers = world()
        answers["late_pos"] = [("106001", "DSM"), ("5634", "Flavex Naturextrake")]
        answers["po_dating"] = [(132, 117, 5, 79)]
        routes["late?offset=0&limit=1"]["dating"] = {
            "open": 132, "undated": 119, "delivered": 3, "status_unknown": 79,
        }
        answers["receivables_by_customer"].append(
            ("Movati Athletic", "CAD", Decimal("2253.50"), Decimal("0")),
        )
        ctx = nc.Ctx(api_for(FakeApp(routes)), FakeDb(answers), NOW,
                     invoice_reader=lambda _dsn: (10, []))
        got = {r.id: r for r in nc.run_checks(ctx)}
        for cid in (
            "tile.late_purchase_orders",
            "tile.receivables_to_chase.overdue", "tile.receivables_to_chase.overdue_over_60",
        ):
            self.assertEqual(got[cid].status, "mismatch", (cid, got[cid].detail))
        self.assertIn("Movati Athletic|CAD", got["tile.receivables_to_chase.overdue"].detail)


class OnlyWhatTheAppServes(unittest.TestCase):
    """The tiles checked are the ones the app's Insights list names now, not a fixed list."""

    @staticmethod
    def run_without(drop, **kw):
        routes, answers = world()
        listed = [i for i in routes["insights"]["items"] if i["id"] not in drop]
        routes["insights"] = {"items": listed, "hidden": kw.get("hidden", [])}
        for k in drop:   # a tile no longer served answers 404, as the app does
            routes.pop(f"insights/{k}", None)
        ctx = nc.Ctx(api_for(FakeApp(routes)), FakeDb(answers), NOW,
                     invoice_reader=lambda dsn: (10, []), app_data=owner_store(late_rows({})),
                     face_reader=STORED_FACE)
        return {r.id: r for r in nc.run_checks(ctx)}

    def test_a_tile_the_app_stopped_serving_drops_out_and_nothing_else_changes(self):
        every, _ = run_world()
        got = self.run_without({"measure_revenue", "measure_gross_margin"})
        self.assertNotIn("tile.revenue", got)
        self.assertNotIn("home_card.revenue", got)
        self.assertNotIn("tile.gross_margin", got)
        self.assertEqual(set(every) - set(got),
                         {"tile.revenue", "tile.gross_margin", "home_card.revenue",
                          "home_card.gross_margin"})
        self.assertEqual({k: v.status for k, v in got.items()},
                         {k: every[k].status for k in got})

    def test_a_served_tile_with_a_wrong_number_is_still_caught(self):
        routes, answers = world()
        routes["insights/measure_open_orders"] = tile_body(["value"], [["999"]])
        ctx = nc.Ctx(api_for(FakeApp(routes)), FakeDb(answers), NOW,
                     invoice_reader=lambda dsn: (10, []))
        got = {r.id: r for r in nc.run_checks(ctx)}
        self.assertEqual(got["tile.open_orders"].status, "mismatch")

    def test_a_hidden_but_served_tile_is_still_checked(self):
        got = self.run_without(set(), hidden=[{"id": "extra"}])
        self.assertEqual(got["tile.revenue"].status, "match")

    def test_an_unreadable_list_is_said_not_taken_as_no_tiles(self):
        routes, answers = world()
        routes["insights"] = {"items": None}
        ctx = nc.Ctx(api_for(FakeApp(routes)), FakeDb(answers), NOW,
                     invoice_reader=lambda dsn: (10, []))
        got = {r.id: r for r in nc.run_checks(ctx)}
        self.assertEqual(got["tile.revenue"].status, "unreadable")
        self.assertIn("Insights list", got["tile.revenue"].detail)

    def test_an_empty_list_with_a_stated_problem_is_unreadable_not_no_tiles(self):
        for field in ("layout_problem", "problem"):
            routes, answers = world()
            routes["insights"] = {"items": [], field: "tiles could not be read"}
            ctx = nc.Ctx(api_for(FakeApp(routes)), FakeDb(answers), NOW,
                         invoice_reader=lambda dsn: (10, []))
            got = {r.id: r for r in nc.run_checks(ctx)}
            self.assertEqual(got["tile.revenue"].status, "unreadable")
            self.assertIn("could not be read", got["tile.revenue"].detail)
