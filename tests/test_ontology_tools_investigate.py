"""Declarative plans over the generic primitives, on the fixture world.

The world is the synthetic oracle world the frozen dev items were drawn from
(``evals/oracle/fixture_world.py``), mirrored through the GET-only Portal client with an
injected transport and projected by the one projector (``scripts.eval_dev_baseline.
build_product``), so plx.find/object/around/timeline/process run their real code. Each
family's plan runs on a dev item of that family and the cited values are compared with the
item's oracle outcome. Every output is validated against the tool contract.
Evidence label: isolated-fixture (synthetic rows, never live PLX data).
"""

from __future__ import annotations

from collections import Counter
import copy
import datetime as dt
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import unquote

from ontology import store_ddl
from ontology.json_contract import validate
from ontology.types import Actor
from operating import ontology_tools as ot
from operating import ontology_tools_results
from operating import ontology_tools_investigate as oi
from operating import ontology_tools_investigate_follow_ups
from operating import ontology_tools_investigate_gaps
from operating import ontology_tools_investigate_host
from operating import ontology_tools_investigate_pages
from operating import ontology_tools_investigate_plans
from operating import ontology_tools_process as op
from operating import ontology_tools_traverse as tt

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS = json.loads((ROOT / "operating/ontology_tool_contracts.json").read_text("utf-8"))
PLAN_FORMAT = json.loads((ROOT / "ontology/plans/_plan.schema.json").read_text("utf-8"))
DEV = ROOT / "evals" / "dev"


def _item(item_id: str) -> dict:
    return json.loads((DEV / f"{item_id}.json").read_text("utf-8"))


def _row(handle: str) -> tuple[str, str]:
    """(relation, canonical key) of an api:// citation: the row, any capture."""
    body = handle[len("api://"):].rsplit("@", 1)[0]
    relation, key = body.split("/", 1)
    return relation, json.dumps(json.loads(unquote(key)), sort_keys=True)


def _text(value):
    """A value as text: source text arrives as an untrusted_text envelope."""
    return value.get("untrusted_text") if isinstance(value, dict) else value


def _ok(test: unittest.TestCase, result: dict) -> None:
    test.assertEqual(validate(result, CONTRACTS["tools"]["plx.investigate"]["output"],
                              root=CONTRACTS), [])
    test.assertNotEqual((result.get("error") or {}).get("code"), "contract_violation", result)


class FixtureWorld:
    """One projection of the fixture world shared by the tests (built once)."""
    product = None
    tmp = None
    runtime = None
    schema = None

    @classmethod
    def build(cls) -> None:
        if cls.product is not None:
            return
        from evals import runner
        from ontology.schema import load_schema
        from operating.case_runtime import CaseRuntime
        from scripts import eval_dev_baseline as script
        cls.tmp = tempfile.TemporaryDirectory(prefix="plx-investigate-test-")
        items = runner.load_items(DEV, split="dev")
        relations = script.reachable_relations(
            load_schema(), {i["root"]["relation"] for i in items}, script.DEFAULT_LINK_DEPTH)
        cls.product = script.build_product(script.fixture_client(), Path(cls.tmp.name) / "w",
                                           relations, budget_seconds=None,
                                           clock=script.fixture_clock)
        cls.runtime = CaseRuntime(cls.product.state_dir, client=None,
                                  audience=cls.product.audience, tenant=script.TENANT)
        cls.schema = ot.default_schema()


def tearDownModule() -> None:  # noqa: N802 - unittest hook
    if FixtureWorld.runtime is not None:
        FixtureWorld.runtime.close()
    if FixtureWorld.tmp is not None:
        FixtureWorld.tmp.cleanup()
    # Unbuilt again: another module sharing the world in this process rebuilds it.
    FixtureWorld.product = FixtureWorld.tmp = FixtureWorld.runtime = None


class Base(unittest.TestCase):
    TENANT = "plx"
    PRINCIPAL = "eval:dev-baseline"  # the fixture product's mirror audience principal

    @classmethod
    def setUpClass(cls) -> None:
        FixtureWorld.build()
        from scripts.eval_oracle_dev import FIXTURE_NOW
        cls.at = FIXTURE_NOW
        cls.actor = Actor(cls.TENANT, frozenset({cls.PRINCIPAL}))

    def table(self, *, grants: dict | None = None, process: bool = False,
              drop: tuple[str, ...] = (), rows: bool = True,
              complete: bool = False) -> tuple[dict, oi.InvestigateTools]:
        reader = ot.StoreReader.open(FixtureWorld.product.store)
        self.addCleanup(reader.conn.close)
        who = {self.PRINCIPAL}
        audiences = grants if grants is not None else {
            key: set(who) for key in reader.audience_keys()}
        policy = ot.ReadPolicy(tenant=self.TENANT, audiences=audiences,
                               markings={m: set(who) for m in store_ddl.MARKINGS})
        base = ot.OntologyTools(reader, policy, schema=FixtureWorld.schema,
                                grammar=ot.default_grammar())
        table: dict = {}
        ontology_tools_results.register(table, base)
        tt.register(table, tt.TraverseTools(base))
        if process:
            op.register(table, op.ProcessTools(base))
        for name in drop:
            table.pop(name)
        tools = oi.InvestigateTools(
            table, schema=FixtureWorld.schema,
            rows=oi.citation_rows(FixtureWorld.runtime) if rows else None,
            complete=ontology_tools_investigate_host.relation_complete(base) if complete else None)
        self.hook = ontology_tools_investigate_host.relation_complete(base)
        oi.register(table, tools)
        return table, tools

    def investigate(self, table: dict, family: str, root, actor: Actor | None = None,
                    **extra) -> dict:
        arguments = {"family": family, "root": root, "as_known_at": self.at, **extra}
        result = table["plx.investigate"]["handler"](arguments, actor or self.actor)
        _ok(self, result)
        return result

    def assert_process_decides(self, result: dict, process: dict) -> None:
        """The three_way_match plan ran its plx.process step and publishes exactly that
        primitive's verdicts (dev-F4-0001: it decides none), never step_unavailable."""
        match = next(s for s in result["trace"] if s["step"] == "match")
        self.assertEqual((match["tool"], match["status"]), ("plx.process", "ok"))
        self.assertNotIn("step_unavailable", {g["reason"] for g in result["gaps"]})
        self.assertNotIn("step_unavailable", result["answerability"]["reasons"])
        verdicts = {e["name"]: e["value"] for e in result["answer"] if e["kind"] == "select"}
        for name, roles in (("ordered_vs_received", ["ordered", "received"]),
                            ("received_vs_invoiced", ["received", "invoiced"])):
            agrees = [c["agree"] for c in process["quantity_checks"] if c["roles"] == roles]
            decided = (False if False in agrees else None if None in agrees or not agrees
                       else True)
            self.assertEqual(verdicts[name], decided, name)
        self.assertLessEqual({g["reason"] for g in process["gaps"]},
                             {g["reason"] for g in result["gaps"]})

    @staticmethod
    def root_of(item: dict) -> dict:
        root = {"identifier": item["root"]["identifier"]}
        if item["root"].get("identifier_kind"):
            root["identifier_kind"] = item["root"]["identifier_kind"]
        return root

    @staticmethod
    def answer(result: dict, name: str) -> list[dict]:
        return [e for e in result["answer"]
                if e["name"] == name or e["name"].startswith(name + "_")
                and e["name"][len(name) + 1:].isdigit()]

    def assert_cites_expected_row(self, entry: dict, expected: dict) -> None:
        """The entry cites the same row and field as one of the oracle's citations."""
        wanted = {(_row(c["l1_handle"]), c["field_path"]) for c in expected["citations"]}
        got = (_row(entry["citation"]["l1_handle"]), entry["citation"]["field_path"])
        self.assertIn(got, wanted)


# =========================================================================== plans

class PlansAreDataTests(unittest.TestCase):
    def test_plans_validate_and_cover_the_four_eval_families(self):
        schema = ot.default_schema()
        plans = oi.load_plans(schema=schema)
        families = {f: p.id for p in plans.values() for f in p.doc["families"]}
        # F1-F4 are the evaluated families, F7 landed cost, F10 order margin, F11 decision
        # evidence, F12 commercial chain links, F13 item lineage,
        # F14 late PO, F15 counterparty position, F16 impact chain, F17 lot impact, F18 people
        # on a record, F19 what we last said to a party, F26-F28 vendor terms (provenance,
        # proposed updates, follow-ups), F30 an item's purchase price history and trend, F31
        # Sage order margin; held-out F5/F6 have no plan.
        self.assertEqual(set(families),
                         {"F1", "F2", "F3", "F4", "F7", "F10", "F11", "F12", "F13", "F14", "F15",
                          "F16", "F17", "F18", "F19", "F26", "F27", "F28", "F30",
                          "F31"})
        evaluated = {json.loads(p.read_text("utf-8"))["family"]
                     for p in DEV.glob("dev-*.json")}
        self.assertLessEqual(evaluated, set(families))
        for plan in plans.values():
            self.assertRegex(plan.procedure, CONTRACTS["tools"]["plx.investigate"]["output"]
                             ["oneOf"][0]["properties"]["procedure"]["pattern"])
            self.assertEqual(validate(dict(plan.doc), PLAN_FORMAT, root=PLAN_FORMAT), [])

    def test_the_executor_names_no_type_link_or_property(self):
        """Plans are data: no object type, link type, plan id or family appears in the
        executor's code."""
        schema = ot.default_schema()
        code = "".join(path.read_text("utf-8").split('"""', 2)[2]  # past each module docstring
                       for path in sorted((ROOT / "operating").glob("ontology_tools_investigate*.py")))
        for name in list(schema.object_types) + list(schema.link_types):
            self.assertNotIn(f'"{name}"', code, name)
        output_keys = set(CONTRACTS["tools"]["plx.investigate"]["output"]["oneOf"][0]
                          ["properties"])
        for plan in oi.load_plans(schema=schema).values():
            if plan.id not in output_keys:  # "chain" is also the contract's output key
                self.assertNotIn(f'"{plan.id}"', code)
            for family in plan.doc["families"]:
                self.assertNotIn(f'"{family}"', code)

    def _broken(self, mutate) -> list[str]:
        doc = copy.deepcopy(json.loads((ROOT / "ontology/plans/order_quantities.json")
                                       .read_text("utf-8")))
        mutate(doc)
        return oi.check_plan(doc, ot.default_schema(), CONTRACTS)

    def test_loader_refuses_names_the_schema_or_contracts_do_not_declare(self):
        self.assertEqual(self._broken(lambda d: None), [])

        def undeclared_link(d):
            d["steps"][1]["args"]["path"][0]["link_type"] = "SalesOrderLine.made_up"
        def unknown_tool(d):
            d["steps"][1]["tool"] = "plx.sql"
        def bad_args(d):
            d["steps"][1]["args"]["limit"] = 999
        def disconnected(d):
            d["steps"][3]["from"] = "root"  # AssemblyOrder.for_order_line starts at a line
        def unknown_property(d):
            d["evidence"][0]["properties"] = ["made_up_quantity"]
        def forward_reference(d):
            d["steps"][2]["from"] = "shipments"
        def self_call(d):
            d["steps"][0]["tool"] = "plx.investigate"
        def links_beside_a_path(d):
            d["steps"][1]["links"] = {"binding_kind": "mention", "direction": "reverse"}
        def links_reaching_nothing(d):
            del d["steps"][1]["args"]["path"]
            d["steps"][1]["links"] = {"binding_kind": "made_up", "direction": "reverse"}
        def one_unknown_source(d):
            d["steps"][2]["from"] = ["root", "nowhere"]
        def distinct_property(d):
            d["evidence"][0]["distinct"] = "content"
        def party_check_off_around(d):
            d["steps"][0]["party_check"] = {}
        def party_check_against_unknown(d):
            d["steps"][1]["party_check"] = {"against": ["root", "later_or_nowhere"]}
        def zero_on_a_property(d):
            d["evidence"][0]["zero"] = "complete_search"
        def zero_on_a_collection_count(d):
            d["evidence"].append({"name": "roots", "kind": "count", "from": "root",
                                  "zero": "complete_search"})
        def zero_of_another_kind(d):
            d["evidence"].append({"name": "n", "kind": "count", "object_type": "SalesOrder",
                                  "bindings": ["portal.app_sales_order"], "zero": "assumed"})
        def total_without_a_role(d):
            del d["evidence"][0]["quantity_role"]
        def total_numbered(d):
            d["evidence"][0]["numbering"] = "value"
        def total_on_a_count(d):
            d["evidence"].append({"name": "n", "kind": "count", "object_type": "SalesOrder",
                                  "bindings": ["portal.app_sales_order"], "total": "sum"})
        def prefer_without_total(d):
            del d["evidence"][1]["total"]
        def prefer_over_an_undeclared_link(d):
            d["evidence"][1]["prefer"]["via"] = ["AssemblyOrder.no_such_link"]
        def prefer_of_an_unknown_property(d):
            d["evidence"][1]["prefer"]["property"] = "no_such_property"
        for mutate in (total_without_a_role, total_numbered, total_on_a_count,
                       prefer_without_total, prefer_over_an_undeclared_link,
                       prefer_of_an_unknown_property):
            with self.subTest(mutate.__name__):
                self.assertTrue(self._broken(mutate))
        for mutate in (undeclared_link, unknown_tool, bad_args, disconnected,
                       unknown_property, forward_reference, self_call, links_beside_a_path,
                       links_reaching_nothing, one_unknown_source, distinct_property,
                       party_check_off_around, party_check_against_unknown,
                       zero_on_a_property, zero_on_a_collection_count, zero_of_another_kind):
            with self.subTest(mutate.__name__):
                self.assertTrue(self._broken(mutate))

    def test_an_if_declared_step_waits_for_its_links_and_is_checked_once_declared(self):
        """A step for links a coming schema adds keeps the plan valid until then; misused,
        or once its links are declared and its path is wrong, it is refused as any step."""
        def coming(d):   # a link the schema does not declare yet, and a step it feeds
            d["steps"] += [
                {"id": "later", "tool": "plx.around", "from": "lines", "bind": "from",
                 "if_declared": True, "args": {"path": [
                     {"link_type": "SalesOrderLine.made_up", "direction": "forward"}]}},
                {"id": "later_orders", "tool": "plx.around", "from": "later", "bind": "from",
                 "if_declared": True, "args": {"path": [
                     {"link_type": "SalesOrderLine.line_of", "direction": "forward"}]}}]
        self.assertEqual(self._broken(coming), [])

        def coming_feeds_a_plain_path(d):
            coming(d)
            del d["steps"][-1]["if_declared"]
        def on_an_object_read(d):
            d["steps"][0]["if_declared"] = True
        def declared_but_disconnected(d):
            coming(d)
            d["steps"][-1]["from"] = "root"   # SalesOrderLine.line_of starts at a line
        for mutate in (coming_feeds_a_plain_path, on_an_object_read,
                       declared_but_disconnected):
            with self.subTest(mutate.__name__):
                self.assertTrue(self._broken(mutate))

    def test_a_family_claimed_twice_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("_plan.schema.json", "order_quantities.json"):
                (Path(tmp) / name).write_text(
                    (ROOT / "ontology/plans" / name).read_text("utf-8"), encoding="utf-8")
            doc = json.loads((Path(tmp) / "order_quantities.json").read_text("utf-8"))
            doc["id"] = "copy_of_quantities"
            (Path(tmp) / "copy_of_quantities.json").write_text(json.dumps(doc), "utf-8")
            with self.assertRaises(oi.PlanError):
                oi.load_plans(tmp, schema=ot.default_schema())


class FakeHostTests(unittest.TestCase):
    """The executor alone over canned primitive outputs (no store): every verdict is the
    deciding primitive's own, a crashing primitive is a gap, leads are labelled per entry,
    and the output still meets the contract."""
    DIGEST = "a" * 64
    PO = 'PurchaseOrder:portal.app_purchase_order:{"id":"p"}'
    LINES = {"PurchaseOrderLine.line_of": ["PurchaseOrderLine:portal.app_purchase_order_line:o"],
             "ReceiptLine.line_of": ["ReceiptLine:portal.app_receipt_line:r"]}
    ITEM = "Product:portal.app_product:i"

    def _meta(self):
        return {"schema_digest": self.DIGEST, "as_known_at": "2099-01-02", "freshness": []}

    def _ref(self, oid):
        return {"object_id": oid, "object_type": oid.split(":")[0], "display": None,
                "lineage": "gold_etl_from_fm"}

    def _edge(self, link, frm, to, tier):
        return {"link_id": f"L:{frm}:{to}", "link_type": link, "from": frm, "to": to,
                "tier": tier, "reason": [{"feature": "fk", "agrees": True}], "why_not": []}

    def table(self, checks=None, *, tiers=None, truncated=False, gaps=(), item=None,
              item_cites=(), tick=None):
        """``checks``: plx.process quantity_checks as (roles, agree) pairs (None: plx.process
        is not served); ``tiers``: link type -> edge tier (default verified); ``gaps``:
        plx.process's own gaps; ``item``: the product a line is for (default ``ITEM``),
        ``item_cites``: the feature citations of that for_item edge; ``tick``: called on
        every primitive call (a test clock)."""
        item = item or self.ITEM
        relation = {"PurchaseOrderLine": "app_purchase_order_line",
                    "ReceiptLine": "app_receipt_line"}
        done = {"complete": True, "truncated": False, "returned": 1}
        tiers = tiers or {}

        def obj(arguments, actor):
            oid = arguments["object_id"]
            kind = oid.split(":")[0]
            values = []
            if kind in relation:
                prop, role = (("ordered_quantity", "ordered") if kind == "PurchaseOrderLine"
                              else ("received_quantity", "received"))
                values.append({"property": prop, "value_type": "quantity", "value": "5",
                               "unit": "kg", "quantity_role": role, "markings": [],
                               "citation": {"l1_handle": f"api://public.{relation[kind]}/x@g-1",
                                            "field_path": "row.quantity", "digest": "b" * 64,
                                            "lineage": "gold_etl_from_fm"}})
            return {"object": self._ref(oid), "values": values, "conflicts": [],
                    "identity": [], "linked_counts": [], "gaps": [], "completeness": done,
                    "meta": self._meta()}

        def around(arguments, actor):
            last = arguments["path"][-1]["link_type"]
            start = arguments["from"]
            tier = tiers.get(last, "verified")
            if last.endswith(".for_item"):
                ends = [item]
                edges = [self._edge(last, start, item, tier)]
                if item_cites:
                    edges[0]["reason"][0]["citations"] = [dict(c) for c in item_cites]
            else:
                ends = self.LINES.get(last, [])
                edges = [self._edge(last, e, start, tier) for e in ends]
            # No set handle: the executor then starts each next step per object.
            return {"hops": [{"link_type": last, "direction": "reverse", "count": len(ends)}],
                    "edges": edges, "objects": [self._ref(e) for e in ends], "gaps": [],
                    "completeness": dict(done, returned=len(ends)), "meta": self._meta()}

        def process(arguments, actor):
            value = {"value_type": "quantity", "value": "5", "markings": [], "property":
                     "ordered_quantity", "citation": {
                         "l1_handle": "api://public.app_purchase_order_line/x@g-1",
                         "field_path": "row.quantity", "digest": "b" * 64,
                         "lineage": "gold_etl_from_fm"}}
            return {"process": "purchase_to_invoice", "stages": [],
                    "quantity_checks": [{"roles": list(roles), "values": [value], "agree": agree}
                                        for roles, agree in checks],
                    "gaps": list(gaps), "completeness": dict(done, truncated=truncated),
                    "meta": self._meta()}

        def boom(arguments, actor):
            raise RuntimeError("primitive crashed")
        table = {"plx.object": {"handler": obj}, "plx.around": {"handler": around},
                 "plx.timeline": {"handler": boom}}
        if checks is not None:
            table["plx.process"] = {"handler": process}
        if tick is not None:
            def ticking(handler):
                def call(arguments, actor):
                    tick()
                    return handler(arguments, actor)
                return call
            table = {name: {"handler": ticking(spec["handler"])} for name, spec in table.items()}
        return table

    def plan(self):
        def around(sid, frm, *hops):
            return {"id": sid, "tool": "plx.around", "from": frm, "bind": "from",
                    "args": {"path": [{"link_type": l, "direction": d} for l, d in hops]}}

        def verdict(name, roles=None):
            item = {"name": name, "kind": "select", "required": True, "step": "match",
                    "path": "quantity_checks.*.agree", "reduce": "all"}
            if roles:
                item["where"] = {"roles": roles}
            return item
        doc = {"$schema": "_plan.schema.json", "format": ontology_tools_investigate_plans.PLAN_FORMAT, "id": "fake_match",
               "families": ["F7"], "title": "t", "description": "d",
               "root": {"object_types": ["PurchaseOrder"]}, "step_budget": 20,
               "steps": [
                   around("pol", "root", ("PurchaseOrderLine.line_of", "reverse")),
                   {"id": "pol_read", "tool": "plx.object", "from": "pol", "bind": "object_id"},
                   around("pol_item", "pol", ("PurchaseOrderLine.for_item", "forward")),
                   around("rl", "root", ("Receipt.receives", "reverse"),
                          ("ReceiptLine.line_of", "reverse")),
                   {"id": "rl_read", "tool": "plx.object", "from": "rl", "bind": "object_id"},
                   {"id": "events", "tool": "plx.timeline", "from": "root", "bind": "from"},
                   {"id": "match", "tool": "plx.process", "from": "root", "bind": "from",
                    "args": {"process": "purchase_to_invoice"}, "required": True}],
               "evidence": [
                   {"name": "ordered", "kind": "property", "object_type": "PurchaseOrderLine",
                    "properties": ["ordered_quantity"], "quantity_role": "ordered"},
                   {"name": "received", "kind": "property", "object_type": "ReceiptLine",
                    "properties": ["received_quantity"], "quantity_role": "received"},
                   verdict("ordered_vs_received", ["ordered", "received"]),
                   verdict("received_vs_invoiced", ["received", "invoiced"]),
                   verdict("three_way_match")]}
        self.assertEqual(validate(doc, PLAN_FORMAT, root=PLAN_FORMAT), [])
        self.assertEqual(oi.check_plan(doc, ot.default_schema(), CONTRACTS), [])
        return {"fake_match": oi.Plan(doc, "procedure:fake_match@" + "0" * 16)}

    def run_with(self, checks=None, **table):
        tools = oi.InvestigateTools(self.table(checks, **table), plans=self.plan(),
                                    schema=ot.default_schema(), rows=lambda h, a: None)
        result = tools.call("plx.investigate", {"family": "F7", "root": self.PO},
                            Actor("plx", frozenset({"x"})))
        _ok(self, result)
        return result

    @staticmethod
    def verdicts(result):
        return {e["name"]: e["value"] for e in result["answer"] if e["kind"] == "select"}

    # ---- time budget: the caller's clock stops the run like a spent step budget

    def timed_run(self, **arguments):
        clock = [0.0]

        def tick():
            clock[0] += 1.0   # every primitive call takes one second
        tools = oi.InvestigateTools(self.table([(("ordered", "received"), True)], tick=tick),
                                    plans=self.plan(), schema=ot.default_schema(),
                                    rows=lambda h, a: None, timer=lambda: clock[0])
        result = tools.call("plx.investigate", {"family": "F7", "root": self.PO, **arguments},
                            Actor("plx", frozenset({"x"})))
        _ok(self, result)
        return result

    def test_a_time_budget_stops_the_run_and_says_so(self):
        """A plan whose primitives outlast the caller's time budget stops calling them
        once it passes (the item still finishes before the run's deadline): the answer is
        partial, names time_budget_exhausted and a time_budget gap, and the steps not run are
        in the trace; without a time budget the same plan runs every step."""
        whole = self.timed_run()
        self.assertNotIn("time_budget_exhausted", whole["answerability"]["reasons"])
        self.assertFalse(any(s["status"] == "budget_exhausted" for s in whole["trace"]))
        cut = self.timed_run(time_budget_ms=2500)
        self.assertIn("time_budget_exhausted", cut["answerability"]["reasons"])
        self.assertNotEqual(cut["answerability"]["state"], "answerable")
        self.assertIn(("unknown", "time_budget"),
                      {(g["state"], g["reason"]) for g in cut["gaps"]})
        self.assertLessEqual(cut["steps"]["used"], 3)
        self.assertLess(cut["steps"]["used"], whole["steps"]["used"])
        self.assertIn("budget_exhausted", {s["status"] for s in cut["trace"]})
        # match (plx.process, required) never ran, so no verdict is published as decided
        self.assertEqual(set(self.verdicts(cut).values()) - {None}, set())

    def test_a_time_budget_outside_the_contract_is_refused(self):
        for bad in (0, -5, 600001, "30s", 1.5, True):
            with self.subTest(bad=bad):
                result = self.timed_run(time_budget_ms=bad)
                self.assertEqual(result["error"]["code"], "invalid_input")

    # ---- a counted record cited by the edge that reached it

    def count_plan(self):
        def around(sid, frm, *hops):
            return {"id": sid, "tool": "plx.around", "from": frm, "bind": "from",
                    "args": {"path": [{"link_type": l, "direction": d} for l, d in hops]}}
        doc = {"$schema": "_plan.schema.json", "format": ontology_tools_investigate_plans.PLAN_FORMAT, "id": "fake_count",
               "families": ["F8"], "title": "t", "description": "d",
               "root": {"object_types": ["PurchaseOrder"]}, "step_budget": 20,
               "steps": [around("pol", "root", ("PurchaseOrderLine.line_of", "reverse")),
                         around("pol_item", "pol", ("PurchaseOrderLine.for_item", "forward"))],
               "evidence": [{"name": "product_count", "kind": "count",
                             "object_type": "Product", "bindings": ["portal.app_product"]}]}
        self.assertEqual(validate(doc, PLAN_FORMAT, root=PLAN_FORMAT), [])
        self.assertEqual(oi.check_plan(doc, ot.default_schema(), CONTRACTS), [])
        return {"fake_count": oi.Plan(doc, "procedure:fake_count@" + "0" * 16)}

    def counted(self, cites):
        product = 'Product:portal.app_product:{"id":"i"}'
        tools = oi.InvestigateTools(self.table(item=product, item_cites=cites),
                                    plans=self.count_plan(), schema=ot.default_schema(),
                                    rows=lambda h, a: None)
        result = tools.call("plx.investigate", {"family": "F8", "root": self.PO},
                            Actor("plx", frozenset({"x"})))
        _ok(self, result)
        return next(e for e in result["answer"] if e["name"] == "product_count")

    def test_a_count_cites_a_record_by_the_edge_that_reached_it(self):
        """A counted object with no value or display of its own (its plx.object read cites
        nothing) is cited by the reference row the reader was shown on the edge that reached
        it, only when that row is the object's own record: its binding's Portal relation
        under exactly its own key. Any other row, relation or scheme cites nothing, and the
        count then lists no records (never another row's citation)."""
        own = {"l1_handle": "api://public.app_product/%7B%22id%22%3A%22i%22%7D@00000000000000aa-1",
               "field_path": "row.id", "digest": "c" * 64, "lineage": "gold_etl_from_fm"}
        self.assertNotIn("records", self.counted(()))
        entry = self.counted([own])
        self.assertEqual(entry["value"], 1)
        self.assertEqual(entry["records"], [{"l1_handle": own["l1_handle"],
                                             "field_path": "row.id"}])
        for other in (dict(own, l1_handle="api://public.app_product/%7B%22id%22%3A%22j%22%7D@00000000000000aa-1"),
                      dict(own, l1_handle="api://public.app_supplier/%7B%22id%22%3A%22i%22%7D@00000000000000aa-1"),
                      dict(own, l1_handle="bc://prod/c1/items/%7B%22id%22%3A%22i%22%7D@00000000000000aa-1"),
                      dict(own, l1_handle="api://public.app_product/not-json@00000000000000aa-1")):
            with self.subTest(handle=other["l1_handle"]):
                entry = self.counted([other])
                self.assertEqual(entry["value"], 1)
                self.assertNotIn("records", entry)

    def test_verdicts_are_the_process_primitives_per_role_pair(self):
        result = self.run_with([(("ordered", "received"), True), (("ordered", "received"), True),
                                (("received", "invoiced"), False)])
        self.assertEqual(self.verdicts(result), {"ordered_vs_received": True,
                                                 "received_vs_invoiced": False,
                                                 "three_way_match": False})

    def test_an_undecided_check_is_never_read_as_agreement(self):
        result = self.run_with([(("ordered", "received"), True), (("ordered", "received"), None),
                                (("received", "invoiced"), True)])
        self.assertEqual(self.verdicts(result), {"ordered_vs_received": None,
                                                 "received_vs_invoiced": True,
                                                 "three_way_match": None})
        self.assertIn(("unknown", "not_decided", "ordered_vs_received"),
                      {(g["state"], g["reason"], g["subject"]) for g in result["gaps"]})
        self.assertIn("missing_ordered_vs_received", result["answerability"]["reasons"])
        # A decided disagreement settles "all" even next to an undecided item.
        result = self.run_with([(("ordered", "received"), None), (("ordered", "received"), False)])
        self.assertIs(self.verdicts(result)["ordered_vs_received"], False)
        # A truncated process result never yields agreement.
        result = self.run_with([(("ordered", "received"), True)], truncated=True)
        self.assertIsNone(self.verdicts(result)["ordered_vs_received"])

    def test_no_process_check_decides_nothing(self):
        """plx.process decided nothing: the plan publishes no verdict although the cited
        ordered and received quantities are equal (the executor never compares them)."""
        result = self.run_with([])
        self.assertEqual({e["value"] for e in self.answer_of(result, "ordered", "received")},
                         {"5"})
        self.assertEqual(set(self.verdicts(result).values()), {None})

    def test_without_plx_process_every_verdict_is_step_unavailable(self):
        result = self.run_with(None)
        self.assertEqual(set(self.verdicts(result).values()), {None})
        gaps = {(g["reason"], g["subject"]) for g in result["gaps"]}
        for name in ("ordered_vs_received", "received_vs_invoiced", "three_way_match"):
            self.assertIn(("step_unavailable", name), gaps)
        self.assertIn(("step_unavailable", "plx.process (match)"), gaps)
        self.assertIn("required_step_incomplete", result["answerability"]["reasons"])
        # a crashing primitive is a gap too, never a crash
        events = next(s for s in result["trace"] if s["step"] == "events")
        self.assertEqual((events["status"], events["reason"]), ("error", "tool_exception"))
        self.assertIn(("step_failed", "plx.timeline (events)"), gaps)
        # A row reader that reads nothing: the claim gate fails the claims, never passes.
        self.assertTrue(result["claim_checks"]["checked"])
        self.assertFalse(result["claim_checks"]["passed"])

    def test_entries_resting_on_lead_links_are_labelled(self):
        verified = self.run_with([])
        self.assertFalse(any("lead_basis" in e for e in verified["answer"]))
        lead = self.run_with([], tiers={"ReceiptLine.line_of": "lead"})
        marked = {e["name"]: e.get("lead_basis") for e in lead["answer"]
                  if e["kind"] == "property"}
        self.assertEqual(marked, {"ordered": None, "received": True})

    def test_a_refused_relation_leaves_short_only_an_answer_that_reads_it(self):
        # Every Portal answer carries the family's freshness, so each lists every relation
        # the live source refuses: the gap counts only for a relation the chain read.
        def run(relation):
            refused = [{"state": "inaccessible", "reason": "relation_unavailable",
                        "subject": relation, "detail": "the live source refuses it now"}]
            return self.run_with([(("ordered", "received"), True)], gaps=refused)

        untouched = run("public.order_entry")
        self.assertNotIn("gap_inaccessible", untouched["answerability"]["reasons"])
        self.assertNotIn("relation_unavailable", {g["reason"] for g in untouched["gaps"]})
        read = run("public.app_purchase_order")  # the root's own relation
        self.assertIn("gap_inaccessible", read["answerability"]["reasons"])
        self.assertIn(("inaccessible", "relation_unavailable", "public.app_purchase_order"),
                      {(g["state"], g["reason"], g["subject"]) for g in read["gaps"]})

    def test_the_listing_follows_the_recorder_and_host_state_gaps_ask_nobody(self):
        """A host that records
        follow-ups lists plx.investigate as a writer, as its contract's read_only says; one
        that does not lists it read-only and refuses the option, writing nothing. A gap about
        the host's own state (a source it configures no reader for, a capture state its
        projection does not state) stays in the answer and is never a follow-up, whoever the
        resolver names for it (an undeclared owner, or the root's department as here); a gap
        a department answers is."""
        written = []

        class Cases:
            def get(self, actor, case_id):
                return {"gaps": [], "findings": {}}

        class Path:  # an ActionPath's two calls the recorder makes, recording what it writes
            cases = Cases()

            def execute_internal(self, actor, action, case_id, parameters, *, session=None):
                written.append(parameters)
                return {"read_back": {"record_id": f"G{len(written)}", "outcome": "verified"}}
        host_state = [{"state": "unknown", "reason": "freshness_unknown", "subject": "bc",
                       "detail": "the projection does not state this source's capture state"},
                      {"state": "not_ingested", "reason": "source_not_configured",
                       "subject": "graph_mail", "detail": "this host configures no reader"}]
        self.assertIs(CONTRACTS["tools"]["plx.investigate"]["read_only"], False)
        arguments = {"family": "F7", "root": self.PO,
                     "follow_ups": {"case_id": "case-" + "0" * 32}}
        for recorder in (None, ontology_tools_investigate_follow_ups.follow_up_recorder(Path(), None)):
            with self.subTest(recorder=recorder is not None):
                tools = oi.InvestigateTools(
                    self.table([(("ordered", "received"), None)], gaps=host_state),
                    plans=self.plan(), schema=ot.default_schema(), rows=lambda h, a: None,
                    follow_ups=recorder)
                listed: dict = {}
                oi.register(listed, tools)
                self.assertIs(listed["plx.investigate"]["annotations"]["readOnlyHint"],
                              recorder is None)
                result = listed["plx.investigate"]["handler"](arguments,
                                                              Actor("plx", frozenset({"x"})))
                _ok(self, result)
                if recorder is None:
                    self.assertEqual(result["error"]["code"], "follow_ups_not_configured")
                    self.assertEqual(written, [])
                    continue
                # In the answer, each naming whom the resolver found (here the root's).
                self.assertTrue(all({g["reason"]: g for g in result["gaps"]}[gap["reason"]]
                                    ["who_can_answer"] for gap in host_state))
                recorded = [w["missing"].rsplit(": ", 1)[1] for w in written]
                self.assertIn("NOT_DECIDED", recorded)
                self.assertFalse({"FRESHNESS_UNKNOWN", "SOURCE_NOT_CONFIGURED"} & set(recorded))

    @staticmethod
    def answer_of(result, *names):
        return [e for e in result["answer"] if e["name"] in names]

    def test_the_plan_format_has_no_comparison_of_its_own(self):
        doc = self.plan()["fake_match"].doc
        broken = copy.deepcopy(dict(doc))
        broken["evidence"].append({"name": "match", "kind": "check", "left": "ordered",
                                   "right": "received"})
        self.assertTrue(validate(broken, PLAN_FORMAT, root=PLAN_FORMAT))
        # A count over a type with several bindings must name them (twins never add up).
        counted = copy.deepcopy(dict(doc))
        counted["evidence"].append({"name": "order_count", "kind": "count",
                                    "object_type": "PurchaseOrderLine"})
        self.assertTrue(any("several bindings" in p for p in
                            oi.check_plan(counted, ot.default_schema(), CONTRACTS)))
        counted["evidence"][-1]["bindings"] = ["portal.app_purchase_order_line"]
        self.assertEqual(oi.check_plan(counted, ot.default_schema(), CONTRACTS), [])
        # where filters the elements of a select path's `*` only
        filtered = copy.deepcopy(dict(doc))
        filtered["evidence"][2]["path"] = "process"
        self.assertTrue(oi.check_plan(filtered, ot.default_schema(), CONTRACTS))
        # per groups a select path's `*`, numbered only as a property item listed before
        grouped = copy.deepcopy(dict(doc))
        grouped["evidence"][2].update(per="group", number_as="received")
        self.assertEqual(oi.check_plan(grouped, ot.default_schema(), CONTRACTS), [])
        grouped["evidence"][2]["number_as"] = "three_way_match"
        self.assertTrue(oi.check_plan(grouped, ot.default_schema(), CONTRACTS))

    # ------------------------------------------------------------- cited inputs

    def _cited(self, rel, key, value, role=None, prop="quantity", value_type="quantity"):
        out = {"property": prop, "value_type": value_type, "value": value, "markings": [],
               "citation": {"l1_handle": f"api://public.{rel}/{key}@g-1",
                            "field_path": f"row.{prop}", "digest": "b" * 64,
                            "lineage": "gold_etl_from_fm"}}
        if value_type == "quantity":
            out["unit"] = "ea"
        if role:
            out["quantity_role"] = role
        return out

    def _cited_run(self, evidence, steps, *, ends, checks=(), budget=40, displays=True):
        """plx.investigate over a fake host: plx.around from the root reaches ``ends``
        (pages of 50), each read by plx.object with one cited value; plx.process answers
        ``checks``."""
        done = {"complete": True, "truncated": False, "returned": 1}

        def obj(arguments, actor):
            oid = arguments["object_id"]
            key = oid.rsplit(":", 1)[1]
            values = [] if oid == self.PO else [self._cited(
                "app_product", key, {"untrusted_text": key.upper(), "origin": {
                    "citation": f"api://public.app_product/{key}@g-1"}}, prop="code",
                value_type="text")]
            return {"object": self._ref(oid), "values": values, "conflicts": [],
                    "identity": [], "linked_counts": [], "gaps": [], "completeness": done,
                    "meta": self._meta()}

        def around(arguments, actor):
            start = int(arguments.get("cursor") or 0)
            page = ends[start:start + 50]
            more = start + 50 < len(ends)
            return {"hops": [{"link_type": "PurchaseOrderLine.line_of", "direction": "reverse",
                              "count": len(ends)}],
                    "edges": [self._edge("PurchaseOrderLine.line_of", e, self.PO, "verified")
                              for e in page],
                    "objects": [dict(self._ref(e), display=None if not displays else {
                        "untrusted_text": e, "origin": {
                            "citation": f"api://public.x/{e.rsplit(':', 1)[1]}@g-1",
                            "field_path": "row.id"}}) for e in page],
                    "gaps": [], "completeness": dict(done, returned=len(page), complete=not more,
                                                     next_cursor=str(start + 50) if more
                                                     else None),
                    "meta": self._meta()}

        def process(arguments, actor):
            return {"process": "purchase_to_invoice", "stages": [],
                    "quantity_checks": list(checks), "gaps": [], "completeness": done,
                    "meta": self._meta()}
        table = {"plx.object": {"handler": obj}, "plx.around": {"handler": around},
                 "plx.process": {"handler": process}}
        doc = {"$schema": "_plan.schema.json", "format": ontology_tools_investigate_plans.PLAN_FORMAT, "id": "fake_cited",
               "families": ["F7"], "title": "t", "description": "d",
               "root": {"object_types": ["PurchaseOrder"]}, "step_budget": budget,
               "steps": steps, "evidence": evidence}
        self.assertEqual(validate(doc, PLAN_FORMAT, root=PLAN_FORMAT), [])
        self.assertEqual(oi.check_plan(doc, ot.default_schema(), CONTRACTS), [])
        tools = oi.InvestigateTools(table, plans={"fake_cited": oi.Plan(
                                        doc, "procedure:fake_cited@" + "0" * 16)},
                                    schema=ot.default_schema(), rows=lambda h, a: None)
        result = tools.call("plx.investigate", {"family": "F7", "root": self.PO},
                            Actor("plx", frozenset({"x"})))
        _ok(self, result)
        self.assertEqual(result["steps"]["used"], sum(s["calls"] for s in result["trace"]))
        return result

    def test_per_item_verdicts_carry_the_cells_plx_process_compared(self):
        """One verdict per plx.process check group, numbered as the item entries (by code,
        not by key), each with the cited cells its checks compared; a price check is not a
        quantity verdict (where_any keeps the two quantity role pairs), an ungrouped check is
        a gap, the overall verdict stays whole."""
        a, b = "Product:portal.app_product:a", "Product:portal.app_product:b"
        cells = {n: self._cited("app_purchase_order_line", n, v, r) for n, v, r in (
            ("c1", "5", "ordered"), ("c2", "5", "received"), ("c3", "5", "invoiced"),
            ("c4", "3", "ordered"), ("c5", "2", "received"))}
        checks = [
            {"roles": ["ordered", "received"], "values": [cells["c1"], cells["c2"]],
             "agree": True, "group": a},
            {"roles": ["received", "invoiced"], "values": [cells["c2"], cells["c3"]],
             "agree": True, "group": a},
            {"roles": ["ordered", "invoiced"], "values": [cells["c1"]], "agree": False,
             "group": a},
            {"roles": ["ordered", "received"], "values": [cells["c4"], cells["c5"]],
             "agree": False, "group": b},
            {"roles": ["received", "invoiced"], "values": [], "agree": None}]
        result = self._cited_run(
            [{"name": "item", "kind": "property", "object_type": "Product",
              "properties": ["code"], "numbering": "value"},
             {"name": "match", "kind": "select", "required": True, "step": "match",
              "path": "quantity_checks.*.agree", "where_any": [
                  {"roles": ["ordered", "received"]}, {"roles": ["received", "invoiced"]}],
              "reduce": "all", "per": "group", "number_as": "item"},
             {"name": "three_way_match", "kind": "select", "step": "match",
              "path": "quantity_checks.*.agree", "reduce": "all"}],
            [{"id": "items", "tool": "plx.around", "from": "root", "bind": "from",
              "args": {"path": [{"link_type": "PurchaseOrderLine.line_of",
                                 "direction": "reverse"},
                                {"link_type": "PurchaseOrderLine.for_item",
                                 "direction": "forward"}]}},
             {"id": "item_read", "tool": "plx.object", "from": "items", "bind": "object_id"},
             {"id": "match", "tool": "plx.process", "from": "root", "bind": "from",
              "args": {"process": "purchase_to_invoice"}}],
            ends=[a, b], checks=checks)
        by_name = {e["name"]: e for e in result["answer"]}
        self.assertEqual({n: _text(by_name[n]["value"]) for n in ("item_1", "item_2")},
                         {"item_1": "B", "item_2": "A"} if a > b else
                         {"item_1": "A", "item_2": "B"})
        self.assertEqual(by_name["item_2"]["object_id"], b)  # numbered by code, not key
        self.assertEqual((by_name["match_1"]["value"], by_name["match_2"]["value"]),
                         (True, False))
        self.assertEqual([c["citation"] for c in by_name["match_1"]["cells"]],
                         [cells[n]["citation"] for n in ("c1", "c2", "c3")])
        self.assertEqual([c["citation"] for c in by_name["match_2"]["cells"]],
                         [cells[n]["citation"] for n in ("c4", "c5")])
        self.assertIs(by_name["three_way_match"]["value"], False)
        self.assertNotIn("cells", by_name["three_way_match"])  # an element compared nothing
        self.assertIn(("not_grouped", "match"),
                      {(g["reason"], g["subject"]) for g in result["gaps"]})

    def test_a_count_cites_each_counted_record_at_any_cardinality(self):
        """Every counted object gets a citation of its own record (its display, else a
        plx.object read within the step budget); none when one is missing or over 100."""
        lines = [f"PurchaseOrderLine:portal.app_purchase_order_line:l{i:03d}"
                 for i in range(101)]
        steps = [{"id": "lines", "tool": "plx.around", "from": "root", "bind": "from",
                  "args": {"path": [{"link_type": "PurchaseOrderLine.line_of",
                                     "direction": "reverse"}]}}]
        evidence = [{"name": "root_record_count", "kind": "count", "from": "root"},
                    {"name": "line_count", "kind": "count", "object_type": "PurchaseOrderLine",
                     "bindings": ["portal.app_purchase_order_line"]}]
        for n, displays in ((1, False), (10, True), (60, False), (60, True)):
            with self.subTest(n=n, displays=displays):
                result = self._cited_run(evidence, steps, ends=lines[:n], budget=128,
                                         displays=displays)
                counted = {e["name"]: e for e in result["answer"]}
                entry = counted["line_count"]
                self.assertEqual((entry["value"], len(entry["basis"])), (n, n))
                keys = [oid.rsplit(":", 1)[1] for oid in entry["basis"]]
                self.assertEqual([r["l1_handle"] for r in entry["records"]], [
                    f"api://public.{'x' if displays else 'app_product'}/{k}@g-1" for k in keys])
                # The root shows no value of its record, even when read: counted, uncited.
                self.assertEqual(counted["root_record_count"]["value"], 1)
                self.assertNotIn("records", counted["root_record_count"])
                reads = [s for s in result["trace"] if s["step"] == ontology_tools_investigate_plans.RECORD_READS]
                self.assertEqual(sum(s["calls"] for s in reads), 1 + (0 if displays else n))
        # A budget too small to read every counted record: the count stands, uncited.
        result = self._cited_run(evidence, steps, ends=lines[:10], budget=6, displays=False)
        entry = next(e for e in result["answer"] if e["name"] == "line_count")
        self.assertEqual(entry["value"], 10)
        self.assertNotIn("records", entry)
        self.assertIn(("step_budget", "line_count"),
                      {(g["reason"], g["subject"]) for g in result["gaps"]})
        # Over 100 counted objects: the basis is capped, so no records either.
        result = self._cited_run(evidence, steps, ends=lines, budget=128)
        entry = next(e for e in result["answer"] if e["name"] == "line_count")
        self.assertEqual((entry["value"], len(entry["basis"])), (101, 100))
        self.assertNotIn("records", entry)


# =========================================================================== families

class PartyCheckTests(unittest.TestCase):
    """A plx.around step's ``party_check`` over canned primitives: records reached because
    they share a number with the root but whose reference identifier (the BC invoice's
    vendor number, ``ontology.resolve.corroborations``) conflicts with the root's party
    and agrees with none leave the collection and become one declared ``party_differs``
    gap, never a silent pick; a side this reader cannot read proves nothing (the record
    stays, no gap); records the step budget leaves unchecked stay and are said to be
    unchecked. Evidence label: isolated-fixture."""
    PO = 'PurchaseOrder:portal.app_purchase_order:{"id":"p"}'
    SUPPLIER = 'Supplier:portal.app_supplier:{"id":"s"}'

    @staticmethod
    def invoice(i):
        return 'PurchaseInvoice:bc.purchase_invoices:{"id":"i%02d"}' % i

    def table(self, n, *, supplier_visible=True):
        meta = {"schema_digest": "a" * 64, "as_known_at": "2099-01-02", "freshness": []}
        invoices = [self.invoice(i) for i in range(n)]
        calls = {"object": [], "around": []}

        def ref(oid):
            return {"object_id": oid, "object_type": oid.split(":")[0], "display": None,
                    "lineage": "gold_etl_from_fm"}

        def ident(prop, value, handle, path):
            return {"property": prop, "value_type": "identifier", "value": value,
                    "markings": [], "citation": {"l1_handle": handle, "field_path": path,
                                                 "digest": "b" * 64, "lineage": "bc"}}

        def obj(arguments, actor):
            oid = arguments["object_id"]
            calls["object"].append(oid)
            values = []
            if oid in invoices:
                i = invoices.index(oid)
                values.append(ident("vendor_number", "V1" if i % 2 == 0 else "V2",
                                    f"bc://prod/c1/purchaseInvoices/i{i:02d}@g-1",
                                    "row.vendorNumber"))
            elif oid == self.SUPPLIER and supplier_visible:
                values.append(ident("code", "V1", "api://public.app_supplier/s@g-1",
                                    "row.code"))
            return {"object": ref(oid), "values": values, "conflicts": [], "identity": [],
                    "linked_counts": [], "gaps": [], "meta": meta,
                    "completeness": {"complete": True, "truncated": False, "returned": 1}}

        def around(arguments, actor):
            link = arguments["path"][-1]["link_type"]
            calls["around"].append((arguments["from"], link))
            if link == "PurchaseInvoice.names_order" and arguments["from"] == self.PO:
                ends = invoices
            elif link == "PurchaseOrder.ordered_from" and arguments["from"] == self.PO \
                    and supplier_visible:
                ends = [self.SUPPLIER]
            else:
                ends = []
            edges = [{"link_id": f"L:{e}", "link_type": link, "from": e, "to": self.PO,
                      "tier": "lead", "reason": [{"feature": "number", "agrees": True}],
                      "why_not": []} for e in ends]
            return {"hops": [{"link_type": link, "direction": "reverse", "count": len(ends)}],
                    "edges": edges, "objects": [ref(e) for e in ends], "gaps": [], "meta": meta,
                    "completeness": {"complete": True, "truncated": False,
                                     "returned": len(ends)}}
        return {"plx.object": {"handler": obj}, "plx.around": {"handler": around}}, calls

    def plan(self, budget):
        doc = {"$schema": "_plan.schema.json", "format": ontology_tools_investigate_plans.PLAN_FORMAT, "id": "fake_party",
               "families": ["F9"], "title": "t", "description": "d",
               "root": {"object_types": ["PurchaseOrder"]}, "step_budget": budget,
               "steps": [{"id": "named", "tool": "plx.around", "from": "root", "bind": "from",
                          "args": {"path": [{"link_type": "PurchaseInvoice.names_order",
                                             "direction": "reverse"}]},
                          "party_check": {}}],
               "evidence": [{"name": "invoice_count", "kind": "count", "from": "named"}]}
        self.assertEqual(validate(doc, PLAN_FORMAT, root=PLAN_FORMAT), [])
        self.assertEqual(oi.check_plan(doc, ot.default_schema(), CONTRACTS), [])
        return {"fake_party": oi.Plan(doc, "procedure:fake_party@" + "0" * 16)}

    def run_plan(self, n, *, budget=128, supplier_visible=True):
        table, calls = self.table(n, supplier_visible=supplier_visible)
        tools = oi.InvestigateTools(table, plans=self.plan(budget),
                                    schema=ot.default_schema(), rows=lambda h, a: None)
        result = tools.call("plx.investigate", {"family": "F9", "root": self.PO},
                            Actor("plx", frozenset({"x"})))
        _ok(self, result)
        return result, calls

    @staticmethod
    def kept(result):
        entry = next(e for e in result["answer"] if e["name"] == "invoice_count")
        return entry["value"], list(entry.get("basis") or ())

    def test_another_partys_same_number_records_are_a_declared_gap(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                result, calls = self.run_plan(n)
                value, basis = self.kept(result)
                own = {self.invoice(i) for i in range(n) if i % 2 == 0}
                other = {self.invoice(i) for i in range(n) if i % 2 == 1}
                self.assertEqual(value, len(own))
                self.assertEqual(set(basis), own)
                self.assertEqual(len(basis), len(set(basis)))
                gaps = [g for g in result["gaps"] if g["reason"] == "party_differs"]
                if other:
                    self.assertEqual(len(gaps), 1, gaps)
                    self.assertTrue(gaps[0]["subject"].startswith(
                        f"{len(other)} bc:purchaseInvoices records share the number"),
                        gaps[0])
                    # The detail names them (as many as its length allows), only those.
                    left_out = gaps[0]["detail"].split("left out: ", 1)[1]
                    for oid in other:
                        self.assertNotIn(oid, basis)
                    for oid in own:
                        self.assertNotIn(oid, left_out)
                else:
                    self.assertEqual(gaps, [])
                # Never in the chain either, and every record accounted for once.
                chain = json.dumps(result["chain"])
                for oid in other:
                    self.assertNotIn(json.dumps(oid)[1:-1], chain)
                self.assertEqual(value + len(other), n)
                self.assertLessEqual(result["steps"]["used"], result["steps"]["budget"])
                # The root, one check read per invoice, the root's supplier hop and read
                # once, and one record read per counted invoice: linear in N.
                self.assertEqual(len(calls["object"]), 2 + n + len(own))
                self.assertEqual(calls["around"].count((self.PO, "PurchaseOrder.ordered_from")),
                                 1)

    def test_a_record_left_out_for_another_party_leaves_the_answer_partial(self):
        """Which of the same-number records is the root's own rests on a corroboration a
        person may overturn, so the answer is partial whenever one was left out, and only
        then (the oracle's ``bc_vendor_differs``)."""
        for n, differs in ((1, False), (10, True)):
            with self.subTest(n=n):
                result, _ = self.run_plan(n)
                reasons = result["answerability"]["reasons"]
                self.assertEqual("party_differs" in reasons, differs, result["answerability"])
                if differs:
                    self.assertEqual(result["answerability"]["state"], "partial")

    def test_a_spent_budget_keeps_the_unchecked_records_and_says_so(self):
        result, _ = self.run_plan(60, budget=20)
        value, basis = self.kept(result)
        self.assertLessEqual(result["steps"]["used"], 20)
        gaps = {(g["state"], g["reason"], g["subject"]) for g in result["gaps"]}
        self.assertIn(("unknown", "step_budget", "named: party check"), gaps)
        dropped = sum(int(g["subject"].split(" ", 1)[0]) for g in result["gaps"]
                      if g["reason"] == "party_differs")
        self.assertEqual(value + dropped, 60)
        self.assertEqual(len(basis), len(set(basis)))
        self.assertNotEqual(result["answerability"]["state"], "answerable")

    def test_a_reader_who_cannot_see_the_roots_party_drops_nothing(self):
        result, _ = self.run_plan(10, supplier_visible=False)
        value, basis = self.kept(result)
        self.assertEqual(value, 10)
        self.assertEqual(set(basis), {self.invoice(i) for i in range(10)})
        self.assertNotIn("party_differs", {g["reason"] for g in result["gaps"]})
        self.assertNotIn("app_supplier", json.dumps(result))


class UnaskedNotServedTests(unittest.TestCase):
    """A property its source never serves (BC purchaseInvoices remainingAmount) is a gap
    of every whole-record read of its type, the same for every reader: it stays listed,
    but leaves the answer short only when the plan asks for that property (a read that
    names it, or evidence of it). An F1 chain over a BC purchase invoice is answerable
    though BC serves no remaining amount. Evidence label: isolated-fixture."""
    ROOT = 'PurchaseInvoice:bc.purchase_invoices:{"id":"i"}'
    NOT_SERVED = {"state": "inaccessible", "reason": "not_served",
                  "subject": "PurchaseInvoice.remaining_amount",
                  "detail": "BC does not serve remainingAmount on purchaseInvoices"}

    def run_plan(self, *, args=None, evidence=None):
        meta = {"schema_digest": "a" * 64, "as_known_at": "2099-01-02", "freshness": []}

        def obj(arguments, actor):
            wanted = arguments.get("properties")
            gaps = [dict(self.NOT_SERVED)] \
                if wanted is None or "remaining_amount" in wanted else []
            return {"object": {"object_id": arguments["object_id"],
                               "object_type": "PurchaseInvoice", "display": None,
                               "lineage": "bc_manufacturing"},
                    "values": [{"property": "bc_number", "value_type": "identifier",
                                "value": "108008", "markings": [],
                                "citation": {"l1_handle": "bc://prod/c1/purchaseInvoices/i@g-1",
                                             "field_path": "row.number", "digest": "b" * 64,
                                             "lineage": "bc_manufacturing"}}],
                    "conflicts": [], "identity": [], "linked_counts": [], "gaps": gaps,
                    "meta": meta,
                    "completeness": {"complete": True, "truncated": False, "returned": 1}}

        step = {"id": "root_read", "tool": "plx.object", "from": "root", "bind": "object_id"}
        if args is not None:
            step["args"] = args
        doc = {"$schema": "_plan.schema.json", "format": ontology_tools_investigate_plans.PLAN_FORMAT, "id": "fake_unasked",
               "families": ["F9"], "title": "t", "description": "d",
               "root": {"object_types": ["PurchaseInvoice"]}, "step_budget": 8,
               "steps": [step],
               "evidence": evidence or [{"name": "root_record_count", "kind": "count",
                                         "from": "root"}]}
        self.assertEqual(validate(doc, PLAN_FORMAT, root=PLAN_FORMAT), [])
        self.assertEqual(oi.check_plan(doc, ot.default_schema(), CONTRACTS), [])
        tools = oi.InvestigateTools(
            {"plx.object": {"handler": obj}},
            plans={"fake_unasked": oi.Plan(doc, "procedure:fake_unasked@" + "0" * 16)},
            schema=ot.default_schema(), rows=lambda h, a: None)
        result = tools.call("plx.investigate", {"family": "F9", "root": self.ROOT},
                            Actor("plx", frozenset({"x"})))
        _ok(self, result)
        return result

    def test_an_unasked_unserved_property_leaves_the_answer_whole_and_listed(self):
        result = self.run_plan()
        self.assertEqual(result["answerability"], {"state": "answerable", "reasons": []})
        self.assertIn(("inaccessible", "not_served", "PurchaseInvoice.remaining_amount"),
                      {(g["state"], g["reason"], g["subject"]) for g in result["gaps"]})

    def test_a_read_that_names_the_unserved_property_leaves_the_answer_short(self):
        result = self.run_plan(args={"properties": ["bc_number", "remaining_amount"]})
        self.assertEqual(result["answerability"]["state"], "partial")
        self.assertIn("gap_inaccessible", result["answerability"]["reasons"])

    def test_evidence_of_the_unserved_property_leaves_the_answer_short(self):
        result = self.run_plan(evidence=[
            {"name": "owed", "kind": "property", "object_type": "PurchaseInvoice",
             "properties": ["remaining_amount"]}])
        self.assertEqual(result["answerability"], {"state": "partial",
                                                   "reasons": ["gap_inaccessible"]})
        result = self.run_plan(evidence=[
            {"name": "owed", "kind": "property", "object_type": "PurchaseInvoice",
             "properties": ["remaining_amount"], "required": True}])
        self.assertNotEqual(result["answerability"]["state"], "answerable")
        self.assertIn("missing_owed", result["answerability"]["reasons"])
        self.assertIsNone(next(e for e in result["answer"] if e["name"] == "owed")["value"])


class FamilyTests(Base):
    def test_f3_a_blank_proven_only_by_a_readable_empty_cell(self):
        """AUD08-GAPSTATE: the produced gap reads absent in source only when the reader's
        own re-read of the cell shows it empty. A 0 (a value its tests fail), a withheld
        column, an absent field, a refused row or no row reader: still not carried."""
        item = _item("dev-F3-0001-fixture")
        table, tools = self.table()
        real = tools.rows

        def produced(rows):
            tools.rows = rows
            result = self.investigate(table, "F3", self.root_of(item))
            return {(g["state"], g["reason"]) for g in result["gaps"]
                    if g.get("concerns") == "produced"}

        def edited(change):
            def read(handle, actor):
                view = real(handle, actor)
                if isinstance(view, dict) and "app_manufacturing_order" in handle:
                    view = change(json.loads(json.dumps(view)))
                return view
            return read

        def cell(value):
            def change(view):
                view["row"]["yield_actual"] = value
                return view
            return change

        self.assertEqual(produced(real), {("absent_in_source", "value_empty")})
        self.assertEqual(produced(edited(cell("  "))), {("absent_in_source", "value_empty")})
        for name, rows in (("zero", edited(cell("0"))), ("zero number", edited(cell(0))),
                           ("withheld", edited(lambda v: {**v, "withheld_fields":
                                                          ["row.yield_actual"]})),
                           ("absent", edited(lambda v: {**v, "row": {
                               k: x for k, x in v["row"].items() if k != "yield_actual"}})),
                           ("refused", edited(lambda v: None)), ("no reader", None)):
            self.assertEqual(produced(rows), {("unknown", "not_carried")}, name)

    def test_f3_quantities_cite_the_ordered_line_and_report_missing_roles(self):
        item = _item("dev-F3-0001-fixture")
        table, _ = self.table()
        result = self.investigate(table, "F3", self.root_of(item))
        self.assertTrue(result["procedure"].startswith("procedure:order_quantities@"))
        expected = {v["name"]: v for v in item["known_outcome"]["values"]}
        ordered = self.answer(result, "ordered")
        self.assertEqual(len(ordered), 1)
        self.assertEqual(ordered[0]["quantity_role"], "ordered")
        self.assertEqual(float(ordered[0]["value"]), float(expected["ordered"]["value"]))
        self.assertEqual(ordered[0]["unit"], expected["ordered"]["unit"])
        self.assert_cites_expected_row(ordered[0], expected["ordered"])
        # The claim gate re-read the row: the value holds; the role contract for this
        # column is not declared yet, so the role is unverified (never a silent pass).
        self.assertIn(ordered[0]["check"], ("passed", "unverified"))
        self.assertNotEqual(ordered[0].get("code"), "claim_value_mismatch")
        # produced: the assembly order's yield is empty in the source; shipped: nothing
        for name in ("produced", "shipped"):
            self.assertIsNone(expected[name]["value"])
            self.assertTrue(all(e["value"] is None for e in self.answer(result, name)), name)
        # Each gap names the answer entry it leaves null (``concerns``): the oracle's gaps
        # name the same values in their own words, so a scorer ties them by value.
        gaps = {(g["state"], g["reason"], g["subject"], g.get("concerns"))
                for g in result["gaps"]}
        # Since AUD-08 a blank or 0 final quantity is never stored (the binding's test is
        # unmet on this record); the reader re-reads the cell and, blank, says so
        # (AUD08-GAPSTATE): absent in source, as the oracle says, never 'not carried'.
        self.assertIn(("unknown", "source_condition_unmet", "AssemblyOrder.final_quantity",
                       None), gaps)
        self.assertIn(("absent_in_source", "value_empty", "AssemblyOrder.final_quantity",
                       "produced"), gaps)
        self.assertNotIn("not_carried", {g[1] for g in gaps if g[3] == "produced"})
        # No shipment of the order is not ingested, never absence; named by its role.
        self.assertIn(("not_ingested", "no_object_reached", "shipped quantity", "shipped"), gaps)
        self.assertEqual({g["concerns"] for g in item["known_outcome"]["gaps"]},
                         {"produced", "shipped"})
        self.assertEqual(result["answerability"]["state"], "partial")
        self.assertIn("missing_produced", result["answerability"]["reasons"])
        self.assertTrue(result["claim_checks"]["checked"])
        self.assertTrue(result["claim_checks"]["passed"])
        # Every cited answer value is also in values with its citation.
        cited = {(v["citation"]["l1_handle"], v["citation"]["field_path"])
                 for v in result["values"]}
        for entry in result["answer"]:
            if entry.get("citation") and entry["value"] is not None:
                self.assertIn((entry["citation"]["l1_handle"],
                               entry["citation"]["field_path"]), cited)

    def test_f3_mixed_unit_lines_state_the_canonical_unit_of_the_line_each_cites(self):
        from ontology.units import UOM_CANONICAL, unit_token
        table, _ = self.table()
        rows = oi.citation_rows(FixtureWorld.runtime)
        item = _item("dev-F3-0005-fixture")   # one cse and one ea line, shipped alike
        result = self.investigate(table, "F3", self.root_of(item))
        # Every quantity read whole: no unserved column the question never asked for
        # (FM totalprodqty_c, statusqc) makes the answer partial.
        self.assertEqual(result["answerability"], {"state": "answerable", "reasons": []})
        self.assertNotIn("not_served", {g["reason"] for g in result["gaps"]})
        quantities = [e for e in result["answer"] if e.get("quantity_role")]
        self.assertEqual(len(quantities), 5)
        for entry in quantities:
            cell = rows(entry["citation"]["l1_handle"], self.actor)["row"]
            # The unit stated is the canonical spelling of the very row the entry cites.
            self.assertIn(entry["unit"], UOM_CANONICAL)
            self.assertEqual(entry["unit"], unit_token(cell["uom"]), entry["name"])
        for expected in item["known_outcome"]["values"]:
            entry = next(e for e in quantities if (_row(e["citation"]["l1_handle"]),
                                                   e["citation"]["field_path"]) in
                         {(_row(c["l1_handle"]), c["field_path"])
                          for c in expected["citations"]})
            self.assertEqual((float(entry["value"]), entry["unit"], entry["quantity_role"]),
                             (float(expected["value"]), expected["unit"],
                              expected["quantity_role"]), expected["name"])
        # The produced figure is recorded in "each": stated as ea, while the claim gate
        # checked the cited cell in its own spelling and passed it.
        produced = self.answer(result, "produced")[0]
        read = table["plx.object"]["handler"](
            {"object_id": produced["object_id"], "properties": ["final_quantity"],
             "as_known_at": self.at}, self.actor)
        self.assertEqual([v["unit"] for v in read["values"]], ["each"])
        self.assertEqual(produced["unit"], "ea")
        self.assertTrue(result["claim_checks"]["checked"])
        self.assertTrue(result["claim_checks"]["passed"], result["claim_checks"])
        # An order no assembly order is linked to: produced is not ingested (the FM ETL never
        # links one), named by its role, and the answer is partial.
        result = self.investigate(table, "F3", self.root_of(_item("dev-F3-0004-fixture")))
        self.assertIn(("not_ingested", "no_object_reached", "produced quantity", "produced"),
                      {(g["state"], g["reason"], g["subject"], g.get("concerns"))
                       for g in result["gaps"]})
        self.assertEqual(result["answerability"]["state"], "partial")

    def test_f3_produced_sums_the_status_entries_of_the_one_fm_assembly_order(self):
        """Produced is the Portal's qty manufactured: the valued FM status entries of the
        manufacturing order's one FM assembly order, summed (in the order's unit: an entry
        carries none), as one computed entry over the cited entries."""
        table, _ = self.table()
        result = self.investigate(table, "F3", self.root_of(_item("dev-F3-0003-fixture")))
        (total,) = [e for e in result["answer"] if e["name"] == "produced"]
        lines = [e for e in result["answer"] if e["name"].startswith("produced_line_")]
        self.assertEqual((total["kind"], total["quantity_role"]), ("computed", "produced"))
        self.assertEqual(total["inputs"], [e["name"] for e in lines])
        self.assertEqual(len(lines), 2)
        self.assertEqual({e["object_type"] for e in lines}, {"AssemblyOrderStatusEntry"})
        self.assertEqual({e["unit"] for e in lines}, {total["unit"]})
        self.assertEqual(sum(Decimal(e["value"]) for e in lines), Decimal(total["value"]))
        self.assertRegex(total["digest"], "^[0-9a-f]{64}$")
        self.assertTrue(result["claim_checks"]["passed"], result["claim_checks"])
        # An answer with an assembly order no status entry values keeps its own figure.
        result = self.investigate(table, "F3", self.root_of(_item("dev-F3-0005-fixture")))
        self.assertEqual([e["object_type"] for e in self.answer(result, "produced")],
                         ["AssemblyOrder"])

    def test_f2_customer_po_reports_every_carrying_order_with_cited_status(self):
        item = _item("dev-F2-0001-fixture")
        table, _ = self.table()
        result = self.investigate(table, "F2", self.root_of(item))
        self.assertNotEqual(result["answerability"]["state"], "blocked", result["answerability"])
        expected = {v["name"]: v for v in item["known_outcome"]["values"]}
        numbers = self.answer(result, "order_number")
        match = [e for e in numbers if _text(e["value"])
                 == expected["order_number"]["value"]]
        self.assertEqual(len(match), 1, numbers)
        self.assert_cites_expected_row(match[0], expected["order_number"])
        status = [e for e in self.answer(result, "order_status")
                  if _row(e["citation"]["l1_handle"]) ==
                  _row(expected["order_status"]["citations"][0]["l1_handle"])]
        self.assertEqual([_text(e["value"]) for e in status],
                         [expected["order_status"]["value"]])
        shipped = self.answer(result, "shipment_status")
        self.assertTrue(any(_text(e["value"]) == expected["shipment_statuses"]["value"]
                            for e in shipped))
        # Counts are of reached, visible records and say which ones.
        count = self.answer(result, "order_count")[0]
        self.assertEqual(count["value"], len(count["basis"]))
        self.assertTrue(all(oid.startswith("SalesOrder:") for oid in count["basis"]))
        for entry in result["answer"]:
            if entry["kind"] == "property" and entry["value"] is not None:
                self.assertEqual(entry["check"], "passed", entry)

    def test_f2_follows_the_twin_of_a_carrier_recorded_in_another_system(self):
        """dev-F2-0004: the verified carrier is the FileMaker order entry; the Portal order
        (the oracle's answer) carries the PO only as a lead, so it is reached as the FM
        order's twin, with its cited number, status and shipment labelled lead_basis."""
        item = _item("dev-F2-0004-fixture")
        table, _ = self.table()
        result = self.investigate(table, "F2", self.root_of(item))
        expected = {v["name"]: v for v in item["known_outcome"]["values"]}
        numbers = self.answer(result, "order_number")
        self.assertEqual([_text(e["value"]) for e in numbers], [expected["order_number"]["value"]])
        self.assert_cites_expected_row(numbers[0], expected["order_number"])
        # The oracle's status is the Portal twin's (lead_basis); the FM carrier states its own
        # status text (the fixture catalog declares order_entry.status as live serves it),
        # cited from its own row and never labelled a lead.
        statuses = self.answer(result, "order_status")
        portal = [e for e in statuses if e["property"] == "status"]
        self.assertEqual([_text(e["value"]) for e in portal], [expected["order_status"]["value"]])
        self.assertTrue(portal[0].get("lead_basis"))
        fm = [e for e in statuses if e["property"] == "fm_status"]
        self.assertEqual([_text(e["value"]) for e in fm], ["Complete"])
        self.assertTrue(fm[0]["object_id"].startswith("SalesOrder:portal.fm_order_entry:"))
        self.assertTrue(fm[0]["citation"]["l1_handle"].startswith("api://public.order_entry/"))
        self.assertEqual(fm[0]["citation"]["field_path"], "row.status")
        self.assertNotIn("lead_basis", fm[0])
        self.assertEqual(len(statuses), 2)
        self.assertEqual([_text(e["value"]) for e in self.answer(result, "shipment_status")],
                         [expected["shipment_statuses"]["value"]])
        counted = {e["name"]: e for e in result["answer"] if e["kind"] == "count"}
        for name in ("order_count", "shipment_count"):
            self.assertEqual(counted[name]["value"], expected[name]["value"], name)
        self.assertEqual(counted["fm_order_entry_count"]["value"], 1)
        self.assertTrue(all(e.get("lead_basis") for e in numbers + [counted["order_count"]]))
        self.assertNotIn("lead_basis", counted["fm_order_entry_count"])
        weaker = next(g for g in result["gaps"] if g["reason"] == "weaker_candidates_not_followed")
        self.assertIn("(lead)", weaker["detail"])
        # Every hop read whole: the lead label is a gap and entries' lead_basis, not a reason
        # to call the answer partial.
        self.assertIn("lead_tier_links_followed", {g["reason"] for g in result["gaps"]})
        self.assertEqual(result["answerability"], {"state": "answerable", "reasons": []})
        # A hop answered short of its evidence makes the same answer partial; a gap state
        # outside the contract fails closed (never answerable). Evidence read from a stale
        # copy was read: the answer states the stale gap and stays answerable.
        around = table["plx.around"]["handler"]
        for state in ("stale", "inaccessible", "not_ingested", "absent_in_source", "lost"):
            with self.subTest(state=state):
                def short(arguments, actor, state=state):
                    out = around(arguments, actor)
                    return dict(out, gaps=list(out.get("gaps") or ()) + [
                        {"state": state, "reason": "probe", "subject": "probe"}])
                table["plx.around"]["handler"] = short
                probed = table["plx.investigate"]["handler"](
                    {"family": "F2", "root": self.root_of(item), "as_known_at": self.at},
                    self.actor)
                if state == "lost":
                    self.assertEqual(probed["error"]["code"], "contract_violation")
                elif state in ("absent_in_source", "stale"):
                    self.assertEqual(probed["answerability"], {"state": "answerable",
                                                               "reasons": []})
                    self.assertIn((state, "probe"), {(g["state"], g["reason"])
                                                     for g in probed["gaps"]})
                else:
                    self.assertEqual(probed["answerability"],
                                     {"state": "partial", "reasons": [f"gap_{state}"]})
        table["plx.around"]["handler"] = around

    def test_f1_chain_counts_each_system_once_and_labels_lead_links(self):
        for item_id in ("dev-F1-0002-fixture", "dev-F1-0009-fixture"):
            with self.subTest(item_id):
                item = _item(item_id)
                table, _ = self.table()
                result = self.investigate(table, "F1", self.root_of(item))
                self.assertEqual(result["root"]["object_type"], "SalesOrder")
                expected = {v["name"]: v["value"] for v in item["known_outcome"]["values"]}
                counted = {e["name"]: e for e in result["answer"] if e["kind"] == "count"}
                for name in ("customer_count", "sales_order_line_count", "shipment_count",
                             "sales_order_count"):
                    self.assertIn(name, counted)
                rows = oi.citation_rows(FixtureWorld.runtime)
                for name, entry in counted.items():
                    self.assertEqual(entry["value"], len(entry["basis"]))
                    if name in expected:
                        self.assertEqual(entry["value"], expected[name], name)
                    if "records" not in entry:
                        # No partial list: a count lists no records when a counted object
                        # shows this reader no cited value (the fixture's bare FM lines).
                        self.assertTrue(any(not table["plx.object"]["handler"](
                            {"object_id": oid, "as_known_at": self.at}, self.actor
                        ).get("values") for oid in entry["basis"]), name)
                        continue
                    # each counted object cites its own record, readable by this reader
                    self.assertEqual(len(entry["records"]), entry["value"], name)
                    for oid, record in zip(entry["basis"], entry["records"]):
                        self.assertEqual(_row(record["l1_handle"])[1], json.dumps(
                            json.loads(oid.split(":", 2)[2]), sort_keys=True))
                        self.assertIsNotNone(rows(record["l1_handle"], self.actor))
                self.assertEqual(counted["root_record_count"]["basis"],
                                 [result["root"]["object_id"]])
                # Leads are labelled as a gap per step and on each entry resting on one, never
                # as an answerability reason; a hop the capture does not hold (this world has
                # no BC) makes the answer partial.
                # Only the cross-source twin hop is a lead; the Portal's own foreign keys (its
                # customer, lines, shipments, products) are links, whatever the rows' lineage.
                self.assertEqual({g["subject"] for g in result["gaps"]
                                  if g["reason"] == "lead_tier_links_followed"},
                                 {"so_twin", "so_twin_of"})
                self.assertEqual(result["answerability"],
                                 {"state": "partial", "reasons": ["gap_not_ingested"]})
                self.assertTrue(any(g["state"] == "not_ingested" for g in result["gaps"]))
                self.assertNotIn("lead_basis", counted["customer_count"])
                self.assertNotIn("lead_basis", counted["sales_order_count"])
                # Steps that do not fit the root's type were skipped without a call.
                skipped = [s for s in result["trace"] if s["status"] == "skipped"]
                self.assertTrue(skipped)
                self.assertTrue(all(s["calls"] == 0 for s in skipped))
                self.assertEqual(result["steps"]["used"], sum(s["calls"] for s in result["trace"]))
        # dev-F1-0009 reaches the Portal order's FileMaker twin: one sales order and one FM
        # order entry, as the oracle counts them, never two sales orders.
        self.assertEqual(expected["fm_order_entry_count"], 1)
        self.assertEqual(counted["fm_order_entry_count"]["value"], 1)
        self.assertTrue(all(":portal.app_sales_order:" in oid
                            for oid in counted["sales_order_count"]["basis"]))
        # ... and one more hop from the twin's lines: the FM allocations and the FM assembly
        # orders they allocate, each counted per binding with its record cited.
        for name in ("fm_order_entry_item_assembly_count", "fm_assembly_order_count"):
            self.assertEqual(counted[name]["value"], expected[name], name)
            self.assertEqual(len(counted[name]["records"]), expected[name], name)

    def test_f4_verdicts_are_plx_process_verdicts(self):
        """dev-F4-0001: plx.process decides no three-way check (lead links, evidence not
        fully visible); the plan publishes exactly that, never a verdict of its own, while
        the ordered and received quantities stay cited context."""
        item = _item("dev-F4-0001-fixture")
        po = "PurchaseOrder:portal.app_purchase_order:" + json.dumps(
            item["root"]["key"], separators=(",", ":"))
        table, _ = self.table(process=True)
        result = self.investigate(table, "F4", po)
        self.assertEqual(next(s for s in result["trace"] if s["step"] == "match")["status"], "ok")
        expected = {v["name"]: v for v in item["known_outcome"]["values"]}
        for role in ("ordered", "received"):
            entries = self.answer(result, role)
            self.assertEqual(len(entries), 2, role)
            for entry in entries:
                twin = [e for n, e in expected.items() if n.startswith(role + "_") and
                        {_row(c["l1_handle"]) for c in e["citations"]}
                        == {_row(entry["citation"]["l1_handle"])}]
                self.assertEqual(len(twin), 1, entry)
                self.assertEqual(float(entry["value"]), float(twin[0]["value"]))
                self.assertEqual(entry["unit"], twin[0]["unit"])
                self.assertIn(entry["check"], ("passed", "unverified"))
        process = table["plx.process"]["handler"](
            {"from": po, "process": "purchase_to_invoice", "as_known_at": self.at}, self.actor)
        verdicts = {e["name"]: e["value"] for e in result["answer"] if e["kind"] == "select"}
        for name, roles in (("ordered_vs_received", ["ordered", "received"]),
                            ("received_vs_invoiced", ["received", "invoiced"])):
            agrees = [c["agree"] for c in process["quantity_checks"] if c["roles"] == roles]
            decided = (False if False in agrees else None if None in agrees or not agrees
                       else True)
            self.assertEqual(verdicts[name], decided, name)
        self.assertEqual({c["agree"] for c in process["quantity_checks"]} - {None}, set())
        self.assertEqual(set(verdicts.values()), {None})
        self.assertIn("missing_ordered_vs_received", result["answerability"]["reasons"])
        # plx.process's own reasons reach the answer's gaps.
        reasons = {g["reason"] for g in result["gaps"]}
        self.assertLessEqual({g["reason"] for g in process["gaps"]}, reasons)
        # plx.process is not on this host: every verdict is step_unavailable, never a crash.
        table, _ = self.table()
        result = self.investigate(table, "three_way_match", po)
        self.assertEqual(next(s for s in result["trace"] if s["step"] == "match")["status"],
                         "step_unavailable")
        gaps = {(g["state"], g["reason"], g["subject"]) for g in result["gaps"]}
        for name in ("ordered_vs_received", "received_vs_invoiced", "three_way_match"):
            self.assertIn(("unknown", "step_unavailable", name), gaps)
        self.assertIn(("unknown", "step_unavailable", "plx.process (match)"), gaps)
        self.assertEqual({e["value"] for e in result["answer"] if e["kind"] == "select"}, {None})
        self.assertIn("required_step_incomplete", result["answerability"]["reasons"])
        # No BC invoice twin in this world: invoiced is an explicit gap, not a number.
        self.assertIn("missing_invoiced", result["answerability"]["reasons"])

    def test_f4_po_number_the_projection_does_not_carry_blocks_root_not_found(self):
        """The identifier grammar declares PO numbers (petra_po). The fixture world's row
        renumbered to a BC No. outside the PO series (FXBC9001) is not of that grammar, so
        the projection carries no po_number for it: the root blocks with an explicit gap
        after the plan's fallback filter."""
        table, _ = self.table()
        po = 'PurchaseOrder:portal.app_purchase_order:{"id":"fx-po-bc-1"}'
        read = table["plx.object"]["handler"]({"object_id": po, "as_known_at": self.at},
                                              self.actor)
        self.assertEqual(read["object"]["object_id"], po)
        self.assertNotIn("po_number", {v["property"] for v in read["values"]})
        root = {"identifier": "FXBC9001", "identifier_kind": "po_number"}
        result = self.investigate(table, "F4", root)
        self.assertEqual(result["answerability"], {"state": "blocked",
                                                   "reasons": ["root_not_found"]})
        self.assertEqual(result["answer"], [])
        self.assertIn(("unknown", "root_not_found", "root:FXBC9001"),
                      {(g["state"], g["reason"], g["subject"]) for g in result["gaps"]})
        # the plan's fallback filter was tried too
        self.assertEqual(next(s for s in result["trace"] if s["step"] == "root")["calls"], 2)

    def test_f4_portal_form_po_root_resolves_through_plx_find(self):
        """A dev F4 root in the Portal's PO form (formatPoNumber PO{n}) is one exact
        plx.find hit on its own row, and the plan resolves it instead of blocking."""
        item = _item("dev-F4-0001-fixture")
        table, _ = self.table()
        po = "PurchaseOrder:portal.app_purchase_order:" + json.dumps(
            item["root"]["key"], separators=(",", ":"))
        found = table["plx.find"]["handler"](
            {"query": item["root"]["identifier"], "as_known_at": self.at}, self.actor)
        exact = [c for c in found["candidates"] if c["reason"] == "exact_identifier"]
        self.assertEqual([c["object"]["object_id"] for c in exact], [po])
        self.assertEqual(exact[0]["matched"]["identifier_kind"], "petra_po")
        result = self.investigate(table, "F4", self.root_of(item))
        self.assertNotIn("root_not_found", result["answerability"]["reasons"])
        self.assertEqual(next(s for s in result["trace"] if s["step"] == "root")["status"], "ok")

    def test_ambiguous_single_root_blocks_with_candidates(self):
        table, _ = self.table()
        result = self.investigate(table, "chain", {"identifier": "AO-98038A"})
        self.assertEqual(result["answerability"],
                         {"state": "blocked", "reasons": ["ambiguous_root"]})
        self.assertGreaterEqual(len(result["candidates"]), 2)
        self.assertEqual(result["answer"], [])
        self.assertEqual(result["chain"]["objects"], [])


# =========================================================================== safety

class ProvenZeroTests(Base):
    """A count is 0 only on a proven-complete search (``zero: complete_search``): the
    root's identifier search answered complete, the counted relation carries that
    identifier, and the host proves the relation wholly captured for this reader now
    (``oi.relation_complete``). Otherwise "no record reached" stays a gap (never 0).
    The customer PO of dev-F2-0004 has no Sage order header. Evidence label:
    isolated-fixture."""
    BINDING = "portal.sage_oe_order_header"

    def count(self, result):
        return next(e for e in result["answer"] if e["name"] == "sage_order_count")

    def assert_gap_not_zero(self, result):
        """No proof: the count is not stated (the item is optional), never 0."""
        entries = [e for e in result["answer"] if e["name"] == "sage_order_count"]
        self.assertFalse([e for e in entries if e["value"] == 0 or "proof" in e], entries)

    def run_f2(self, **table):
        tbl, _ = self.table(**table)
        return self.investigate(tbl, "F2", self.root_of(_item("dev-F2-0004-fixture")))

    def test_a_complete_search_proves_a_zero(self):
        entry = self.count(self.run_f2(complete=True))
        self.assertEqual(entry["value"], 0, entry)
        self.assertEqual(entry["basis"], [])
        proof = entry["proof"]
        self.assertEqual(proof["kind"], "complete_search")
        self.assertEqual(proof["identifier_kinds"], ["customer_po"])
        self.assertEqual([r["binding"] for r in proof["relations"]], [self.BINDING])
        self.assertLessEqual(proof["relations"][0]["complete_at"], self.at)

    def test_no_proof_leaves_the_count_a_gap(self):
        # No host proof at all: the zero is not a count.
        self.assert_gap_not_zero(self.run_f2())
        # A reader without the relation's grant: its records may be hidden from the search.
        reader = ot.StoreReader.open(FixtureWorld.product.store)
        keys = reader.audience_keys()
        reader.conn.close()
        hidden = [k for k in keys if "oe_order_header" in k]
        self.assertTrue(hidden, keys)
        self.assert_gap_not_zero(self.run_f2(complete=True, grants={
            k: {self.PRINCIPAL} for k in keys if k not in hidden}))

    def test_the_host_proves_a_relation_only_now_for_a_reader_who_holds_it(self):
        self.table()
        hook = self.hook
        self.assertIsNotNone(hook(self.BINDING, self.actor, self.at))
        stranger = Actor(self.TENANT, frozenset({"someone:else"}))
        for binding, actor, at in ((self.BINDING, stranger, self.at),
                                   (self.BINDING, self.actor, "2020-01-01T00:00:00Z"),
                                   (self.BINDING, self.actor, "not a time"),
                                   ("bc.sales_orders", self.actor, self.at),
                                   ("portal.made_up", self.actor, self.at)):
            with self.subTest(binding=binding, actor=sorted(actor.principals), at=at):
                self.assertIsNone(hook(binding, actor, at))


class DegradationAndPermissionTests(Base):
    def test_missing_primitives_degrade_to_step_unavailable(self):
        item = _item("dev-F3-0001-fixture")
        table, _ = self.table(drop=("plx.around", "plx.timeline"))
        result = self.investigate(table, "F3", self.root_of(item))
        statuses = {s["step"]: s["status"] for s in result["trace"]}
        self.assertEqual(statuses["lines"], "step_unavailable")
        self.assertIn("step_unavailable", {g["reason"] for g in result["gaps"]})
        self.assertIn("required_step_incomplete", result["answerability"]["reasons"])
        self.assertIn(result["answerability"]["state"], ("partial", "blocked"))
        self.assertTrue(all(e["value"] is None for e in result["answer"]))
        # without plx.find the root itself is unavailable, still an answer with gaps
        table, _ = self.table(drop=("plx.find",))
        result = self.investigate(table, "F3", self.root_of(item))
        self.assertEqual(result["answerability"]["state"], "blocked")
        self.assertIn("step_unavailable", result["answerability"]["reasons"])

    def test_permission_trimming_is_the_primitives(self):
        item = _item("dev-F3-0001-fixture")
        reader = ot.StoreReader.open(FixtureWorld.product.store)
        keys = reader.audience_keys()
        reader.conn.close()
        hidden = "api:public.app_sales_order_line"
        self.assertIn(hidden, keys)
        grants = {k: {self.PRINCIPAL} for k in keys if k != hidden}
        table, _ = self.table(grants=grants)
        result = self.investigate(table, "F3", self.root_of(item))
        # Nothing of the withheld relation reaches the answer: no object, edge end,
        # citation or value (a primitive's own gap may name the relation it searched).
        text = json.dumps({k: v for k, v in result.items() if k != "gaps"})
        self.assertNotIn("app_sales_order_line", text)
        self.assertNotIn("SalesOrderLine:", text)
        self.assertNotIn(item["known_outcome"]["values"][0]["value"] + ".0", text)
        self.assertIn("missing_ordered", result["answerability"]["reasons"])
        self.assertIn("withheld", result)
        # A count lists records only of what this reader was shown (F1 over the same grants).
        chain = self.investigate(table, "F1", self.root_of(item))
        self.assertNotIn("app_sales_order_line", json.dumps(
            {k: v for k, v in chain.items() if k != "gaps"}))
        self.assertTrue(any(e.get("records") for e in chain["answer"]))
        # A reader granted nothing sees no root at all.
        table, _ = self.table(grants={})
        result = self.investigate(table, "F3", self.root_of(item))
        self.assertEqual(result["answerability"]["state"], "blocked")
        self.assertEqual(result["chain"]["objects"], [])
        self.assertEqual(result["values"], [])

    def test_claims_go_through_the_claim_gate(self):
        item = _item("dev-F3-0001-fixture")
        # A row reader that disagrees with the projection: the gate fails the claim.
        table, tools = self.table()
        real = tools.rows

        def tampered(handle, actor):
            view = real(handle, actor)
            if view and "row" in view and "quantity" in view["row"]:
                view = dict(view, row=dict(view["row"], quantity="1.0"))
            return view
        tools.rows = tampered
        result = self.investigate(table, "F3", self.root_of(item))
        ordered = self.answer(result, "ordered")[0]
        self.assertEqual(ordered["check"], "failed")
        self.assertEqual(ordered["code"], "claim_value_mismatch")
        self.assertIn("claim_check_failed", result["answerability"]["reasons"])
        self.assertEqual(result["claim_checks"]["failures"],
                         [{"name": "ordered", "code": "claim_value_mismatch"}])
        # No row reader: nothing is called checked and the answer is at most partial.
        table, _ = self.table(rows=False)
        result = self.investigate(table, "F3", self.root_of(item))
        self.assertEqual(self.answer(result, "ordered")[0]["check"], "not_checked")
        self.assertFalse(result["claim_checks"]["checked"])
        self.assertIn("claims_not_checked", result["answerability"]["reasons"])

    def test_step_budget_stops_the_run_and_says_so(self):
        item = _item("dev-F3-0001-fixture")
        table, _ = self.table()
        result = self.investigate(table, "F3", self.root_of(item), step_budget=2)
        self.assertEqual(result["steps"], {"used": 2, "budget": 2})
        self.assertIn("step_budget_exhausted", result["answerability"]["reasons"])
        self.assertTrue(result["completeness"]["truncated"])
        self.assertIn("budget_exhausted", {s["status"] for s in result["trace"]})

    def test_an_answer_over_the_cap_sheds_edge_citations_before_edges(self):
        root = self.root_of(_item("dev-F3-0001-fixture"))
        table, tools = self.table()
        whole = self.investigate(table, "F3", root)
        cited = [e["link_id"] for e in whole["chain"]["edges"]
                 if any("citations" in f for f in e["reason"] + e["why_not"])]
        self.assertTrue(cited)
        tools.limits = dict(tools.limits, max_result_bytes=ot._envelope_bytes(whole) - 1)
        cut = self.investigate(table, "F3", root)
        self.assertEqual([e["link_id"] for e in cut["chain"]["edges"]],
                         [e["link_id"] for e in whole["chain"]["edges"]])
        self.assertLessEqual(ot._envelope_bytes(cut), tools.limits["max_result_bytes"])
        self.assertLess(sum(any("citations" in f for f in e["reason"] + e["why_not"])
                            for e in cut["chain"]["edges"]), len(cited))
        self.assertTrue(cut["completeness"]["truncated"])
        self.assertFalse(cut["completeness"]["complete"])
        # AUD-11: what the first page shed is on the pages after it, every page in the
        # contract and the bound, read with the same arguments and next_cursor
        pages, cursor = [cut], cut["completeness"]["next_cursor"]
        self.assertIsNotNone(cursor)
        while cursor:
            page = self.investigate(table, "F3", root, cursor=cursor)
            self.assertLessEqual(ot._envelope_bytes(page), tools.limits["max_result_bytes"])
            pages.append(page)
            cursor = page["completeness"]["next_cursor"]
            self.assertLess(len(pages), 50)
        shown = [e for page in pages[1:] for e in page["chain"]["edges"]]
        self.assertEqual(shown, whole["chain"]["edges"])   # every edge whole, citations too
        self.assertEqual([v for page in pages[1:] for v in page["values"]], whole["values"])
        self.assertEqual({p["answer_page"]["pages"] for p in pages}, {len(pages)})


class NoPlanTests(Base):
    def test_unknown_family_is_no_plan_with_suggested_calls(self):
        table, _ = self.table()
        result = self.investigate(table, "F9", {"identifier": "FXSO100097"})
        self.assertEqual(result["error"]["code"], "no_plan")
        self.assertEqual([s["tool"] for s in result["suggested_calls"]], ["plx.find"])
        for call in result["suggested_calls"]:
            self.assertEqual(validate(call["arguments"], CONTRACTS["tools"][call["tool"]]
                                      ["input"], root=CONTRACTS), [])
        self.assertNotIn("answer", result)

    def test_root_type_no_plan_covers_is_no_plan_with_schema_derived_calls(self):
        item = _item("dev-F1-0002-fixture")
        table, _ = self.table()
        resolved = self.investigate(table, "F1", self.root_of(item))
        customer = next(o["object_id"] for o in resolved["chain"]["objects"]
                        if o["object_type"] == "Customer")
        result = self.investigate(table, "F3", customer)
        self.assertEqual(result["error"]["code"], "no_plan")
        tools = [s["tool"] for s in result["suggested_calls"]]
        self.assertEqual(tools[:2], ["plx.object", "plx.timeline"])
        self.assertIn("plx.around", tools)
        self.assertLessEqual(len(tools), 8)
        schema = FixtureWorld.schema
        for call in result["suggested_calls"]:
            self.assertEqual(validate(call["arguments"], CONTRACTS["tools"][call["tool"]]
                                      ["input"], root=CONTRACTS), [])
            for hop in call["arguments"].get("path", ()):
                link = schema.link_types[hop["link_type"]]
                start = link["from"] if hop["direction"] == "forward" else link["to"]
                self.assertEqual(start, "Customer")
        # Only tools the host serves are suggested.
        table, _ = self.table(drop=("plx.timeline",))
        result = self.investigate(table, "F3", customer)
        self.assertNotIn("plx.timeline", [s["tool"] for s in result["suggested_calls"]])


# =========================================================================== host

class CaseHostToolsTests(Base):
    """``operating.ontology_host.CaseHostTools.call``: plx.investigate on the case host's
    generic-tool table, under the policy the host decides per call from the readers'
    audiences, with claims checked against the runtime's per-reader citation reads."""

    def host(self, actor: Actor):
        from operating.ontology_host import CaseHostTools
        host = CaseHostTools(FixtureWorld.runtime, actor, store_path=FixtureWorld.product.store,
                             schema=FixtureWorld.schema)
        self.addCleanup(host.close)
        return host

    def test_case_host_serves_plx_investigate_over_its_own_primitives(self):
        item = _item("dev-F3-0001-fixture")
        host = self.host(self.actor)
        self.assertEqual(set(host.table), {"plx.schema", "plx.find", "plx.object",
                                           "plx.around", "plx.timeline", "plx.process",
                                           "plx.investigate", "plx.agenda", "plx.changes",
                                           "plx.query", "plx.table", "plx.business", "plx.sql",
                                           "plx.page", "plx.sql_comms_search",
                                           "plx.sql_comms_open", "plx.sql_records_search",
                                           "plx.purchase_order_package",
                                           "plx.party_relationship_brief",
                                           "plx.shipment_cost_package",
                                           "plx.pricing_catalog_brief",
                                           # da9691551e / 4f8b2f924d (12-08): the captured source
                                           # rows and the GET-only live read, same doors
                                           "plx.source", "plx.live"})
        from operating.ontology_host import table_tool_names
        self.assertEqual(set(host.table), table_tool_names())
        result = host.call("plx.investigate", {"family": "F3", "root": self.root_of(item),
                                               "as_known_at": self.at}, self.actor)
        _ok(self, result)
        ordered = self.answer(result, "ordered")
        self.assertEqual(len(ordered), 1)
        self.assertIn(ordered[0]["check"], ("passed", "unverified"))
        self.assertTrue(result["claim_checks"]["checked"])
        # plx.process is on the host's table: the three_way_match verdicts are its own,
        # never step_unavailable.
        po = "PurchaseOrder:portal.app_purchase_order:" + json.dumps(
            _item("dev-F4-0001-fixture")["root"]["key"], separators=(",", ":"))
        table_result = host.call("plx.investigate", {
            "family": "three_way_match", "root": po, "as_known_at": self.at}, self.actor)
        _ok(self, table_result)
        self.assert_process_decides(table_result, host.call("plx.process", {
            "from": po, "process": "purchase_to_invoice", "as_known_at": self.at},
            self.actor))
        with self.assertRaises(KeyError):
            host.call("plx.case_get", {}, self.actor)

    def test_case_host_policy_applies_to_every_plan_step(self):
        item = _item("dev-F3-0001-fixture")
        stranger = Actor(self.TENANT, frozenset({"someone:else"}))
        host = self.host(stranger)
        result = host.call("plx.investigate", {"family": "F3", "root": self.root_of(item),
                                               "as_known_at": self.at}, stranger)
        _ok(self, result)
        self.assertEqual(result["answerability"]["state"], "blocked")
        self.assertEqual(result["values"], [])
        self.assertEqual(result["chain"]["objects"], [])

    def test_a_broken_plan_file_is_an_error_answer_not_a_host_failure(self):
        from unittest import mock
        host = self.host(self.actor)
        with mock.patch.object(oi, "load_plans", side_effect=oi.PlanError("bad plan")):
            host.close()
            result = host.call("plx.investigate", {"family": "F3",
                                                   "root": {"identifier": "x"}}, self.actor)
            self.assertEqual(result["error"]["code"], "plans_invalid")
            found = host.call("plx.find", {"query": "x"}, self.actor)
            self.assertNotIn("error", found)


class McpHostTests(Base):
    """plx.investigate listed on the stdio case host: an MCP
    client's call passes ``MCPServer.handle`` (the employee gate, the per-call policy of
    ``CaseHostTools``, the output boundary) and its plans run over the host's own table,
    plx.process included."""

    def test_an_mcp_client_gets_plx_process_verdicts_for_three_way_match(self):
        from operating.mcp_server import MCPServer
        from operating.mcp_server_catalog import TOOLS
        from operating.ontology_host import CaseHostTools
        from operating.tests.firewall_view import client_result
        spec = next(tool for tool in TOOLS if tool["name"] == "plx.investigate")
        self.assertTrue(spec["annotations"]["readOnlyHint"])
        listed = dict(spec["inputSchema"]["properties"])
        # The family argument names every plan the host runs (a client never guesses a
        # family into no_plan); the schema is otherwise the contract's.
        menu = listed["family"].pop("description")
        for plan in sorted((ROOT / "ontology" / "plans").glob("[!_]*.json")):
            self.assertIn(json.loads(plan.read_text("utf-8"))["id"] + ":", menu)
        self.assertEqual(listed, CONTRACTS["tools"]["plx.investigate"]["input"]["properties"])
        host = CaseHostTools(FixtureWorld.runtime, self.actor,
                             store_path=FixtureWorld.product.store, schema=FixtureWorld.schema)
        server = MCPServer(case_runtime=FixtureWorld.runtime, actor=self.actor, ontology=host)
        self.addCleanup(server.close)
        server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                       "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                                  "clientInfo": {"name": "investigate-test", "version": "1"}}})
        server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})

        def call(request_id: int, name: str, arguments: dict) -> dict:
            reply = server.handle({"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                                   "params": {"name": name, "arguments": arguments}})
            result = client_result(name, reply["result"])
            self.assertFalse(result["isError"], result)
            return result["structuredContent"]

        po = "PurchaseOrder:portal.app_purchase_order:" + json.dumps(
            _item("dev-F4-0001-fixture")["root"]["key"], separators=(",", ":"))
        result = call(2, "plx.investigate", {"family": "three_way_match", "root": po,
                                             "as_known_at": self.at})
        _ok(self, result)
        process = call(3, "plx.process", {"from": po, "process": "purchase_to_invoice",
                                          "as_known_at": self.at})
        self.assert_process_decides(result, process)
        # The ordered quantities stay cited context, as the in-process run gives them.
        self.assertEqual(len(self.answer(result, "ordered")), 2)


# =========================================================================== evals

class BcHostClaimTests(unittest.TestCase):
    """Fresh BC roots on a host-built projection (``operating.host run`` over a BC-only
    config: the real GET-only ``BcCapture`` into the host's capture store, the projection
    built from it), investigated through ``CaseHostTools`` as the MCP host serves it. The
    values cite BC capture handles; the claim gate re-reads exactly those revisions from
    the host's capture store for the reader. Evidence label: injected-transport (the BC
    fake of ``integrations/tests/test_bc_capture.py``, synthetic records)."""

    @classmethod
    def setUpClass(cls) -> None:
        import io
        import shutil
        from contextlib import redirect_stderr, redirect_stdout
        from unittest import mock
        from integrations.live_source_guard import LiveSourceAudience
        from integrations.tests import test_bc_capture as tb
        from integrations.tests.test_live_source_adapters import ENV
        from ontology.tests.test_project_bc import DIST, MAN, gid, purchase_world, record
        from operating import host as hm
        from operating.case_runtime import CaseRuntime, LiveReaders

        def refuse(*args, **kwargs):
            raise AssertionError("network access attempted in an offline test")
        for target in ("socket.socket.connect", "socket.create_connection"):
            patcher = mock.patch(target, refuse)
            patcher.start()
            cls.addClassCleanup(patcher.stop)
        tmp = tempfile.TemporaryDirectory(prefix="plx-investigate-bc-host-")
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name)
        fake = purchase_world()
        fake.data[(MAN, "salesOrders")] = [record(
            gid(1, 21), number="SO-1", externalDocumentNumber="CPO-77", customerNumber="C-1",
            status="Open", orderDate="2026-09-01")]
        fake.data[(MAN, "salesShipments")] = [record(
            gid(1, 22), number="SS-1", orderNumber="SO-1", customerNumber="C-1",
            shipmentDate="2026-09-25", postingDate="2026-09-25")]
        files = {"audience.json": {"schema": "plx-live-source-audience/v1", "tenant": "plx",
                                   "default_classification": "restricted",
                                   "audiences": {"bc:production:*": ["svc:host",
                                                                     "staff:manager"],
                                                 # A reader granted another company only.
                                                 f"bc:production:{DIST}:*": [
                                                     "svc:host", "staff:manager",
                                                     "staff:distribution"]}},
                 # The manager holds the Portal too (a reader the Portal is withheld
                 # from never decides a BC side past its uncaptured twin hops).
                 "mirror.json": {"schema": "plx-source-mirror-audience/v1", "tenant": "plx",
                                 "audiences": {family: ["staff:manager"] for family in
                                               ("public.*", "sage.*", "silver.*")}},
                 "books.json": {"schema": "plx-bc-company-books/v1", "environments": tb.BOOKS},
                 "host.json": {"schema": hm.CONFIG_SCHEMA, "tenant": "plx",
                               "capture_principal": "svc:host",
                               "capture_audience": "audience.json",
                               "live_audience": "audience.json",
                               "mirror_audience": "mirror.json", "bc": {"books": "books.json"}}}
        for name, doc in files.items():
            (root / name).write_text(json.dumps(doc), "utf-8")
        state = root / "state"

        def cycle() -> None:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = hm.main(["run", "--state-dir", str(state), "--config",
                                str(root / "host.json")], environ=ENV, sender=fake,
                               sleep=lambda s: None)
            assert code == 0, err.getvalue()
        cycle()
        cls.between = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        # The first generation, kept as a projection that cites what BC then held.
        cls.before = root / "projection-before.sqlite"
        shutil.copyfile(hm.projection_path(state), cls.before)
        # The item record changes in BC; the next cycle captures its new revision.
        fake.data[(MAN, "items")][0].update({"@odata.etag": 'W/"changed"',
                                             "displayName": "Widget v2",
                                             "lastModifiedDateTime": "2099-01-01T00:00:00Z"})
        cycle()
        cls.store = hm.projection_path(state)
        cls.capture = state / hm.BC_DIR / hm.BC_FILE
        cls.live = LiveReaders(audience=LiveSourceAudience.from_file(root / "audience.json"))
        cls.root_dir = root
        cls.runtime = CaseRuntime(state, client=None, audience=root / "mirror.json",
                                  tenant="plx", live=cls.live)
        cls.addClassCleanup(cls.runtime.close)
        cls.manager = Actor("plx", frozenset({"staff:manager"}), "restricted")
        cls.outsider = Actor("plx", frozenset({"staff:outsider"}), "restricted")
        cls.other_company = Actor("plx", frozenset({"staff:distribution"}), "restricted")
        cls.po = 'PurchaseOrder:bc.purchase_orders:{"id":"%s"}' % gid(1, 1)

    def ask(self, actor: Actor, family: str, root, store=None, **extra) -> dict:
        from operating.ontology_host import CaseHostTools
        host = CaseHostTools(self.runtime, actor, store_path=store or self.store)
        self.addCleanup(host.close)
        result = host.call("plx.investigate", {"family": family, "root": root, **extra},
                           actor)
        _ok(self, result)
        return result

    def test_cited_bc_values_resolve_for_the_manager_and_never_for_an_outsider(self):
        from integrations.capture_store import is_capture_handle
        rows = oi.citation_rows(self.runtime)
        for family, root in (("three_way_match", self.po),
                             ("customer_po_status", {"identifier": "CPO-77"})):
            with self.subTest(family=family):
                result = self.ask(self.manager, family, root)
                cited = [e for e in result["answer"] if e["kind"] == "property"
                         and e["value"] is not None]
                self.assertTrue(cited)
                self.assertEqual(result["claim_checks"],
                                 {"checked": True, "passed": True, "claims": len(cited),
                                  "failures": []})
                self.assertNotIn("claim_check_failed", result["answerability"]["reasons"])
                handles = {e["citation"]["l1_handle"] for e in cited}
                self.assertTrue(all(h.startswith("bc://") and is_capture_handle(h)
                                    for h in handles), handles)
                # Every value is checked against its re-read row: passed, or unverified
                # only for a quantity role no BC role contract grounds yet.
                for entry in cited:
                    self.assertIn((entry["check"], entry.get("code")),
                                  (("passed", None), ("unverified", "claim_role_unverified")))
                self.assertTrue(any(e["check"] == "passed" for e in cited))
                # Every value the plan needs is cited, and each opens through plx.read.
                # The one verdict left is the price check: unit costs carry the finance
                # marking, which no case-host reader holds (and BC line prices declare no
                # tax basis), so it is undecided and listed, never read as agreement. The
                # Portal twin is not captured on this BC-only host: a not_ingested gap, so
                # the answer is partial, never answerable on one system alone.
                self.assertEqual(result["answerability"]["reasons"], {
                    "three_way_match": ["gap_not_ingested", "missing_three_way_match"],
                    "customer_po_status": ["gap_not_ingested"]}[family])
                self.assertEqual(result["answerability"]["state"], "partial")
                # Correctly partial: decided (order-quantities-answers) that a system the
                # host never captured stays not_ingested, never unknown. Each such gap is on
                # a hop the plan follows into that system (the Portal twin holds the
                # order's own status and shipments), never on a call that does not read it.
                short = {(g["state"], g["subject"]) for g in result["gaps"]
                         if g["state"] not in ("unknown", "absent_in_source")}
                self.assertEqual(short, {
                    "three_way_match": {("not_ingested", side)
                                        for side in ("ordered", "received", "invoiced")},
                    "customer_po_status": {("not_ingested",
                                            "SalesOrder.same_record_as reverse")}}[family])
                self.assertTrue(all("Portal" in g.get("detail", "") or "portal." in
                                    g.get("detail", "") for g in result["gaps"]
                                    if g["state"] == "not_ingested"))
                names = {e["name"]: e for e in result["answer"]}
                for name in {"three_way_match": ("item_1", "ordered", "received", "invoiced"),
                             "customer_po_status": ("order_number", "order_status",
                                                    "shipment_status")}[family]:
                    self.assertIn(names[name], cited, name)
                if family == "three_way_match":
                    self.assertEqual([names[n]["value"] for n in (
                        "ordered_vs_received", "received_vs_invoiced", "three_way_match")],
                        [True, True, None])
                    self.assertIn("marking_withheld", {g["reason"] for g in result["gaps"]})
                    # The item's own verdict, with exactly the three cells plx.process
                    # compared: the cited ordered, received and invoiced quantities.
                    self.assertIs(names["match_1"]["value"], True)
                    self.assertEqual([c["citation"] for c in names["match_1"]["cells"]],
                                     [names[n]["citation"] for n in
                                      ("ordered", "received", "invoiced")])
                else:
                    self.assertEqual((_text(names["order_status"]["value"]),
                                      names["order_status"]["property"],
                                      names["shipment_status"]["value"],
                                      names["shipment_status"]["property"]),
                                     ("Open", "bc_status", "2026-09-25", "ship_date"))
                for entry in cited:
                    self.assertEqual(self.plx_read(self.manager, entry["citation"]["l1_handle"])
                                     ["status"], "resolved")
                # A reader without the BC grant: refused at the root, no value, no claim,
                # and the claim gate's row reader refuses each row the manager read.
                refused = self.ask(self.outsider, family, root)
                self.assertEqual(refused["answerability"]["state"], "blocked")
                self.assertEqual((refused["values"], refused["chain"]["objects"],
                                  refused["claim_checks"]["failures"]), ([], [], []))
                for handle in handles:
                    self.assertIsNotNone(rows(handle, self.manager))
                    self.assertIsNone(rows(handle, self.outsider))
        # Fails closed: a handle of another capture store generation, or a capture store
        # that is not there (never created by the read).
        self.assertIsNone(rows(handle.rsplit("@", 1)[0] + "@" + "0" * 16 + "-1", self.manager))
        from operating.case_runtime import CaseRuntime
        bare = CaseRuntime(self.root_dir / "no-capture", client=None,
                           audience=self.root_dir / "mirror.json", tenant="plx", live=self.live)
        self.addCleanup(bare.close)
        self.assertIsNone(oi.citation_rows(bare)(handle, self.manager))
        self.assertFalse((self.root_dir / "no-capture" / "bc-capture").exists())

    def passed_values(self) -> list:
        passed = [e for family, root in (("three_way_match", self.po),
                                         ("customer_po_status", {"identifier": "CPO-77"}))
                  for e in self.ask(self.manager, family, root)["answer"]
                  if e["kind"] == "property" and e["check"] == "passed"]
        self.assertTrue(passed)
        return passed

    def plx_read(self, actor: Actor, handle: str, runtime=None, host=None) -> dict:
        from operating.ontology_host import CaseHostTools
        if host is None:
            host = CaseHostTools(runtime or self.runtime, actor, store_path=self.store)
            self.addCleanup(host.close)
        return host.call("plx.read", {"citation": handle}, actor)

    def employee_runtime(self, department_ids):
        from operating.case_runtime import CaseRuntime
        from operating.tests import test_employee_permissions as te
        policy = {**te.POLICY, "principals": {"staff:manager":
                                              te.POLICY["principals"]["staff:operations"]}}
        runtime = CaseRuntime(self.capture.parents[1], client=None,
                              audience=self.root_dir / "mirror.json", tenant="plx",
                              live=self.live, require_employee=True,
                              employee_permissions=te.resolver(
                                  te.portal_user(role="SUPER_ADMIN",
                                                 department_ids=frozenset(department_ids)),
                                  policy=policy))
        self.addCleanup(runtime.close)
        return runtime, Actor("plx", frozenset({"employee:" + te.OID}))

    def test_plx_read_and_a_case_open_exactly_the_bc_values_the_gate_passed(self):
        from operating.cases import _digest
        from operating.tests.test_employee_permissions import DEPT_OPS
        passed = self.passed_values()
        employee_runtime, employee = self.employee_runtime({DEPT_OPS})
        opener = Actor("plx", frozenset({"staff:manager", "staff:distribution"}), "restricted")
        case_id = self.runtime.cases.open(opener, "three-way match",
                                          audience=["staff:manager", "staff:distribution"])
        for runtime, reader in ((self.runtime, self.manager), (employee_runtime, employee)):
            rows = oi.citation_rows(runtime)
            for entry in passed:
                handle, path = entry["citation"]["l1_handle"], entry["citation"]["field_path"]
                with self.subTest(reader=sorted(reader.principals), handle=handle):
                    out = self.plx_read(reader, handle, runtime)
                    self.assertEqual(validate(out, CONTRACTS["tools"]["plx.read"]["output"],
                                              root=CONTRACTS), [])
                    self.assertEqual(out["status"], "resolved", out)
                    self.assertEqual(_text(out["fields"][path]), _text(entry["value"]))
                    # The digest a case records; the gate checked the same view, less the
                    # columns a marking withholds from this reader (it holds none here).
                    from ontology.raw_markings import mark_view
                    self.assertEqual(out["digest"],
                                     _digest(runtime.resolve_citation(handle, reader)))
                    self.assertEqual(rows(handle, reader), mark_view(
                        handle, runtime.resolve_citation(handle, reader), ()))
                    self.assertTrue(runtime.read_live(handle, reader)["captured"])
        for entry in passed:
            self.runtime.cases.finding(opener, case_id, f"{entry['name']} is "
                                       f"{entry['value']}", "fact", "supported",
                                       citations=[entry["citation"]["l1_handle"]])
        digests = {e["citation"]["l1_handle"]: self.plx_read(self.manager,
                                                             e["citation"]["l1_handle"])
                   ["digest"] for e in passed}
        findings = self.runtime.cases.get(self.manager, case_id)["findings"]
        self.assertEqual({c["handle"]: (c["status"], c["digest"]) for f in
                          findings["supported"] for c in f["citations"]},
                         {h: ("resolved", d) for h, d in digests.items()})
        # A case reader granted another BC company only: every finding withheld, no
        # statement, handle or digest.
        hidden = self.runtime.cases.get(self.other_company, case_id)["findings"]
        self.assertEqual(hidden["supported"], [])
        self.assertEqual(len(hidden["withheld"]), len(passed))
        self.assertTrue(all(f["statement"] is None and "handle" not in json.dumps(
            f["citations"]) for f in hidden["withheld"]))

    def test_an_outsider_is_refused_the_bc_values_on_every_path(self):
        from ontology.core import ValidationError
        from operating.cases import CitationUnresolvable
        from operating.employee_permissions import EmployeeAccessRefused
        passed = self.passed_values()
        refused_runtime, refused_employee = self.employee_runtime(set())
        readers = ((self.runtime, self.outsider), (self.runtime, self.other_company),
                   (refused_runtime, refused_employee))
        for runtime, reader in readers:
            rows = oi.citation_rows(runtime)
            for entry in passed:
                handle = entry["citation"]["l1_handle"]
                with self.subTest(reader=sorted(reader.principals), handle=handle):
                    out = self.plx_read(reader, handle, runtime)
                    self.assertIn(out["status"], ("withheld", "unresolvable"))
                    self.assertNotIn("fields", out)
                    self.assertNotIn("digest", out)
                    self.assertIsNone(rows(handle, reader))
                    self.assertFalse(runtime.read_live(handle, reader)["ok"])
                    with self.assertRaises((CitationUnresolvable, EmployeeAccessRefused)):
                        runtime.resolve_citation(handle, reader)
                    if reader is self.other_company:
                        case_id = runtime.cases.open(reader, "three-way match")
                        with self.assertRaises((ValidationError, CitationUnresolvable)):
                            runtime.cases.finding(reader, case_id, "a value", "fact",
                                                  "supported", citations=[handle])

    def test_reads_write_nothing_and_never_wait_on_a_held_capture_write_lock(self):
        import hashlib
        import sqlite3
        import time
        passed = self.passed_values()
        handles = [e["citation"]["l1_handle"] for e in passed]

        def on_disk() -> tuple:
            wal = self.capture.with_name(self.capture.name + "-wal")
            return (hashlib.sha256(self.capture.read_bytes()).hexdigest(),
                    wal.stat().st_size if wal.exists() else 0)
        from operating.ontology_host import CaseHostTools
        host = CaseHostTools(self.runtime, self.manager, store_path=self.store)
        self.addCleanup(host.close)
        before = on_disk()
        writer = sqlite3.connect(str(self.capture), isolation_level=None)
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")  # a capture holding the write lock
        try:
            started = time.monotonic()
            for handle in handles * 20:  # 60+ cited reads on every path
                self.assertEqual(self.plx_read(self.manager, handle, host=host)["status"],
                                 "resolved")
                self.assertIsNotNone(oi.citation_rows(self.runtime)(handle, self.manager))
                self.runtime.resolve_citation(handle, self.manager)
            elapsed = time.monotonic() - started
        finally:
            writer.execute("ROLLBACK")
        self.assertLess(elapsed, 20.0)  # a read-write open waited 30 s per handle
        self.assertEqual(on_disk(), before)

    def test_a_revision_the_capture_superseded_is_reported_changed_since(self):
        result = self.ask(self.manager, "three_way_match", self.po, store=self.before)
        item = next(e for e in result["answer"] if e["name"] == "item_1")
        self.assertEqual((item["value"], item["check"], item["code"]),
                         ("ITEM-A", "failed", "claim_changed_since"))
        self.assertEqual(result["claim_checks"]["failures"],
                         [{"name": "item_1", "code": "claim_changed_since"}])
        self.assertIn("claim_check_failed", result["answerability"]["reasons"])
        # The current generation cites the new revision, which passes.
        fresh = self.ask(self.manager, "three_way_match", self.po)
        self.assertNotEqual(next(e for e in fresh["answer"] if e["name"] == "item_1")
                            ["citation"]["l1_handle"], item["citation"]["l1_handle"])
        self.assertTrue(fresh["claim_checks"]["passed"])
        # plx.read and a case read the superseded revision alike: its own values, marked
        # changed_since with the current revision, never support.
        from ontology.core import ValidationError
        cited, current = (e["citation"]["l1_handle"] for e in (item, next(
            e for e in fresh["answer"] if e["name"] == "item_1")))
        out = self.plx_read(self.manager, cited)
        self.assertEqual((out["status"], out["current_citation"]), ("changed_since", current))
        self.assertEqual(_text(out["fields"][item["citation"]["field_path"]]), "ITEM-A")
        case_id = self.runtime.cases.open(self.manager, "item")
        with self.assertRaisesRegex(ValidationError, "citation_changed_since"):
            self.runtime.cases.finding(self.manager, case_id, "item ITEM-A", "fact",
                                       "supported", citations=[cited])
        # Asked as known before the change, the revision current then is the answer's own.
        then = self.ask(self.manager, "three_way_match", self.po, as_known_at=self.between)
        self.assertEqual(next(e for e in then["answer"] if e["name"] == "item_1")
                         ["citation"]["l1_handle"], item["citation"]["l1_handle"])
        self.assertTrue(then["claim_checks"]["passed"])


class PurchaseOrderTwinTests(unittest.TestCase):
    """dev-F1-0005-live's shape: a Portal PO loaded from FileMaker whose FM twin holds an
    item and a raw receipt received against it (the oracle walks po.fm_po, fm_po.items and
    fm_po_item.raw_receipts). The chain reaches the twin's items and their raw receipts and
    counts each per binding, as it counts a sales order's FM twin lines. Synthetic rows
    projected by the real build. Evidence label: isolated-fixture."""

    @classmethod
    def setUpClass(cls) -> None:
        from ontology import identifiers
        from ontology import schema as schema_loader
        from ontology.project import CapturedRecord, build_store
        t0 = "2026-09-25T10:00:00.000000Z"

        def row(table, key, fields, n):
            relation = f"public.{table}"
            return CapturedRecord("portal_api", relation, json.dumps({"id": key}),
                                  {"id": key, **fields}, f"api://{relation}/{key}@g-1", "row",
                                  f"{n:064x}", t0, None, t0, f"api:{relation}")

        class Static:
            source = "portal_api"

            def records(self, relations):
                return {r: [x for x in rows if x.relation == r] for r in relations}

            def describe(self):
                return {"generation": "static", "relations": {}}

        rows = [
            row("app_purchase_order", "p1", {
                "po_number": "PO#9401", "supplier_id": "v1",
                "custom_fields": {"fmGeneratedPoId": 9402, "fmPoNumber": "PO#9401"}}, 1),
            row("app_purchase_order_line", "l1", {"purchase_order_id": "p1"}, 2),
            row("generated_purchase_order", 9402, {"ponumber": "PO#9401"}, 3),
            row("generated_purchase_order_item", 9403, {"idpogen": 9402}, 4),
            row("receipt_raw_material", 9404, {"idpogenitem": 9403, "idlabid": "R9404"}, 5)]
        cls.tmp = tempfile.TemporaryDirectory(prefix="plx-investigate-po-twin-")
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.path = Path(cls.tmp.name) / "ontology.sqlite"
        cls.compiled = schema_loader.load_schema()
        cls.now = dt.datetime(2026, 10, 6, 12, 0, tzinfo=dt.timezone.utc)
        build_store(cls.path, cls.compiled, {"portal_api": Static()},
                    normalizer=identifiers.normalize, clock=lambda: cls.now)

    def test_the_fm_twins_items_and_their_raw_receipts_are_counted(self):
        policy = ot.ReadPolicy(tenant="plx", audiences={"api:*": {"staff"}},
                               markings={m: {"staff"} for m in store_ddl.MARKINGS})
        reader = ot.StoreReader.open(self.path)
        self.addCleanup(reader.conn.close)
        base = ot.OntologyTools(reader, policy,
                                schema=ot.SchemaView.from_compiled(self.compiled),
                                grammar=None, contracts=CONTRACTS, clock=lambda: self.now)
        table: dict = {}
        ontology_tools_results.register(table, base)
        tt.register(table, tt.TraverseTools(base))
        oi.register(table, oi.InvestigateTools(table, rows=lambda h, a: None,
                                               scope=ontology_tools_investigate_host.read_scope(base),
                                               clock=lambda: self.now))
        result = table["plx.investigate"]["handler"](
            {"family": "F1", "root": 'PurchaseOrder:portal.app_purchase_order:{"id":"p1"}'},
            Actor("plx", frozenset({"staff"})))
        _ok(self, result)
        counted = {e["name"]: e for e in result["answer"] if e["kind"] == "count"}
        self.assertEqual(counted["fm_purchase_order_count"]["value"], 1)
        self.assertEqual(counted["purchase_order_line_count"]["value"], 1)
        self.assertEqual(counted["fm_purchase_order_item_count"]["basis"],
                         ['PurchaseOrderLine:portal.fm_generated_purchase_order_item:{"id":9403}'])
        self.assertEqual(counted["fm_raw_receipt_count"]["basis"],
                         ['ReceiptLine:portal.fm_receipt_raw_material:{"id":9404}'])


class NamedOrderInvoiceTests(unittest.TestCase):
    """A Portal PO that BC no longer holds as a purchase order (BC deletes a PO once it is
    fully invoiced and posted) while a posted BC invoice names its number: the three-way
    plan reaches that invoice's lines through PurchaseInvoice.names_order, as the Portal
    finds a PO's invoices and plx.process's invoiced side already reads them. The link is a
    lead (the BC company is not known on the Portal row), so the lines are labelled and
    the plan says so; every verdict stays plx.process's. The world is the frozen dev set's
    fixture world with its BC capture (the GET-only BC client over the fixture BC fake), as
    ``scripts.eval_dev_baseline fixture`` builds it. Evidence label: injected-transport."""

    @classmethod
    def setUpClass(cls) -> None:
        from evals import runner
        from ontology.schema import load_schema
        from scripts import eval_dev_baseline as script
        from scripts import eval_oracle_dev as dev
        tmp = tempfile.TemporaryDirectory(prefix="plx-investigate-names-order-")
        cls.addClassCleanup(tmp.cleanup)
        items = [i for i in runner.load_items(DEV, split="dev") if i["family"] == "F4"]
        schema = load_schema()
        relations = sorted(set(script.reachable_relations(
            schema, {i["root"]["relation"] for i in items}, script.DEFAULT_LINK_DEPTH))
            | set(script.plan_relations(schema, ["F4"]) or ()))
        capture, environment = script.fixture_bc_capture(dev.eval_world())
        cls.product = script.build_product(script.fixture_client(), Path(tmp.name) / "w",
                                           relations, budget_seconds=None,
                                           clock=script.fixture_clock, bc_capture=capture,
                                           bc_environment=environment)
        assert (cls.product.info.get("bc_capture") or {}).get("status") == "captured"
        cls.at = dev.FIXTURE_NOW
        cls.principal = script.PRINCIPAL

    def table(self, actor_principal: str, *, bc: bool = True) -> dict:
        reader = ot.StoreReader.open(self.product.store)
        self.addCleanup(reader.conn.close)
        keys = [k for k in reader.audience_keys() if bc or not k.startswith("bc:")]
        policy = ot.ReadPolicy(tenant="plx", audiences={k: {actor_principal} for k in keys},
                               markings={m: {actor_principal} for m in store_ddl.MARKINGS})
        base = ot.OntologyTools(reader, policy, schema=ot.default_schema(),
                                grammar=ot.default_grammar())
        table: dict = {}
        ontology_tools_results.register(table, base)
        tt.register(table, tt.TraverseTools(base))
        op.register(table, op.ProcessTools(base))
        oi.register(table, oi.InvestigateTools(table, schema=ot.default_schema(), rows=None))
        return table

    def run_plan(self, table: dict, item: dict) -> dict:
        actor = Actor("plx", frozenset({self.principal}))
        root = {"identifier": item["root"]["identifier"],
                "identifier_kind": item["root"]["identifier_kind"]}
        result = table["plx.investigate"]["handler"](
            {"family": "F4", "root": root, "as_known_at": self.at}, actor)
        _ok(self, result)
        return result

    def test_invoice_lines_named_by_the_po_number_are_cited_as_leads(self):
        item = _item("dev-F4-0001-fixture")
        table = self.table(self.principal)
        actor = Actor("plx", frozenset({self.principal}))
        po = "PurchaseOrder:portal.app_purchase_order:" + json.dumps(
            item["root"]["key"], separators=(",", ":"))
        # The shape under test: no BC purchase order (its twins are not BC records and no
        # invoice is linked to it or to them), and a BC invoice that names the PO's number.
        twins = table["plx.around"]["handler"](
            {"from": po, "path": [{"link_type": "PurchaseOrder.same_record_as",
                                   "direction": "forward"}],
             "tier_floor": "lead", "as_known_at": self.at}, actor)
        from operating.ontology_tools_traverse import with_leads
        twins = with_leads(twins)
        self.assertFalse([o for o in twins["objects"] if ":bc." in o["object_id"]])
        for start in [po] + [o["object_id"] for o in twins["objects"]]:
            hop = table["plx.around"]["handler"](
                {"from": start, "path": [{"link_type": "PurchaseInvoice.invoices",
                                          "direction": "reverse"}],
                 "tier_floor": "lead", "as_known_at": self.at}, actor)
            self.assertEqual(hop["hops"][-1]["count"], 0, start)
            self.assertNotIn("possibly_related", hop, start)
        named = table["plx.around"]["handler"](
            {"from": po, "path": [{"link_type": "PurchaseInvoice.names_order",
                                   "direction": "reverse"}],
             "tier_floor": "lead", "as_known_at": self.at}, actor)
        # only a lead link names the invoice: set apart, never in the hop's count
        self.assertEqual(named["hops"][-1]["count"], 0, named)
        self.assertGreater(named["possibly_related"]["count"], 0, named)

        result = self.run_plan(table, item)
        expected = {v["name"]: v for v in item["known_outcome"]["values"]
                    if v["name"].startswith("invoiced") and v["value"] is not None}
        self.assertTrue(expected)
        invoiced = self.answer(result, "invoiced")
        matched = []
        for entry in invoiced:
            handle = entry["citation"]["l1_handle"]
            self.assertTrue(handle.startswith("bc://"), handle)
            self.assertEqual(entry["quantity_role"], "invoiced")
            # Reached only through a lead link: labelled on the entry, never silent.
            self.assertTrue(entry.get("lead_basis"), entry)
            twin = [e for e in expected.values()
                    if {c["l1_handle"].rsplit("@", 1)[0] for c in e["citations"]}
                    == {handle.rsplit("@", 1)[0]}]
            if twin:
                self.assertEqual(len(twin), 1, entry)
                self.assertEqual(float(entry["value"]), float(twin[0]["value"]))
                matched.append(twin[0]["name"])
            else:
                # Any other line of those invoices is one of no item (a freight charge),
                # as on a BC twin's invoices: context, never an item's invoiced quantity.
                items = table["plx.around"]["handler"](
                    {"from": entry["object_id"], "path": [
                        {"link_type": "PurchaseInvoiceLine.for_item", "direction": "forward"}],
                     "tier_floor": "lead", "as_known_at": self.at}, actor)
                self.assertEqual(items["hops"][-1]["count"], 0, entry)
        self.assertEqual(sorted(matched), sorted(expected))
        self.assertNotIn("missing_invoiced", result["answerability"]["reasons"])
        lead_steps = {g["subject"] for g in result["gaps"]
                      if g["reason"] == "lead_tier_links_followed"}
        named_steps = {s["step"] for s in result["trace"] if s["tool"] == "plx.around"
                       and s["status"] == "ok"} & lead_steps
        self.assertTrue(any("named" in s for s in named_steps), lead_steps)
        # Every verdict is still plx.process's own, never the plan's.
        process = table["plx.process"]["handler"](
            {"from": po, "process": "purchase_to_invoice", "as_known_at": self.at}, actor)
        verdicts = {e["name"]: e["value"] for e in result["answer"] if e["kind"] == "select"}
        for name, roles in (("ordered_vs_received", ["ordered", "received"]),
                            ("received_vs_invoiced", ["received", "invoiced"])):
            agrees = [c["agree"] for c in process["quantity_checks"] if c["roles"] == roles]
            self.assertEqual(verdicts[name], False if False in agrees else
                             None if None in agrees or not agrees else True, name)
        self.assertLessEqual({g["reason"] for g in process["gaps"]},
                             {g["reason"] for g in result["gaps"]})
        self.assertLessEqual(result["steps"]["used"], result["steps"]["budget"])
        self.assertNotIn("step_budget_exhausted", {g["reason"] for g in result["gaps"]})

    def test_a_reader_without_the_bc_grant_sees_no_named_invoice(self):
        item = _item("dev-F4-0001-fixture")
        result = self.run_plan(self.table(self.principal, bc=False), item)
        self.assertTrue(all(e["value"] is None for e in self.answer(result, "invoiced")))
        self.assertIn("missing_invoiced", result["answerability"]["reasons"])
        dumped = json.dumps(result)
        self.assertNotIn("bc://", dumped)
        self.assertNotIn("PurchaseInvoice", json.dumps(result["chain"]))

    def test_a_result_over_the_cap_drops_a_lead_edges_citations_before_a_verified_edges(self):
        """Fitting the envelope strips a lead edge's feature citations (they back no counted
        value) before those of a verified edge further down the chain, so the chain rows the
        claim gate counts stay cited when the lead's bytes are enough."""
        def edge(tier, ref):
            return {"from": f"o{ref}", "to": f"p{ref}", "tier": tier, "reason": [
                {"feature": "number", "citations": [f"bc://co/purchaseInvoices/{ref}" * 20]}]}
        out = {"chain": {"edges": [edge("lead", 1), edge("verified", 2)], "objects": []},
               "values": [], "answer": [], "gaps": [],
               "completeness": {"complete": True, "truncated": False}}
        lead_bare = copy.deepcopy(out)
        del lead_bare["chain"]["edges"][0]["reason"][0]["citations"]
        lead_bare["completeness"] = {"complete": False, "truncated": True,
                                     "reason": "result_too_large"}
        tools = object.__new__(oi.InvestigateTools)
        tools.limits = {"max_result_bytes": ot._envelope_bytes(lead_bare)}
        fitted = tools._fit(out)
        lead, verified = fitted["chain"]["edges"]
        self.assertNotIn("citations", lead["reason"][0])
        self.assertIn("citations", verified["reason"][0])
        self.assertEqual(fitted["completeness"]["reason"], "result_too_large")

    def test_a_result_over_the_cap_drops_chain_objects_before_its_edges(self):
        """An edge is the chain's evidence and names its ends by id; an object is only their
        display. Fitting the envelope drops objects first, so every edge stays when the
        objects' bytes are enough."""
        edges = [{"from": f"o{n}", "to": f"p{n}", "tier": "verified", "reason": []}
                 for n in range(4)]
        objects = [{"id": f"o{n}", "label": "x" * 400} for n in range(4)]
        out = {"chain": {"edges": edges, "objects": objects},
               "values": [], "answer": [], "gaps": [],
               "completeness": {"complete": True, "truncated": False}}
        bare = copy.deepcopy(out)
        bare["chain"]["objects"] = []
        bare["completeness"] = {"complete": False, "truncated": True,
                                "reason": "result_too_large"}
        tools = object.__new__(oi.InvestigateTools)
        tools.limits = {"max_result_bytes": ot._envelope_bytes(bare)}
        fitted = tools._fit(out)
        self.assertEqual(fitted["chain"]["edges"], edges)
        self.assertLess(len(fitted["chain"]["objects"]), len(objects))
        self.assertEqual(fitted["completeness"]["reason"], "result_too_large")

    def test_fitting_marks_only_the_entries_whose_value_rested_on_a_cell_it_cut(self):
        """The biggest entries lose their cells first. An entry whose value a cell held
        (a date read from a line) is marked ``inputs_cut``: it can no longer be cited from
        what it carries. A verdict no cell holds is not marked: nothing citable was lost."""
        def cell(n, value):
            return {"property": "p", "value": value, "citation": {
                "l1_handle": f"bc://co/lines/{n}@v-{n}" + "x" * 300, "field_path": "row.d"}}
        dated = {"name": "open_line_1", "kind": "select", "value": "2099-01-01",
                 "check": "not_applicable", "cells": [cell(1, "2099-01-01")]}
        verdict = {"name": "why_1", "kind": "select", "value": "a > b",
                   "check": "not_applicable", "cells": [cell(2, "x"), cell(3, "y")]}
        out = {"chain": {"edges": [], "objects": []}, "values": [], "gaps": [],
               "answer": [dated, verdict],
               "completeness": {"complete": True, "truncated": False}}
        bare = copy.deepcopy(out)
        for entry in bare["answer"]:
            entry.pop("cells")
        tools = object.__new__(oi.InvestigateTools)
        tools.limits = {"max_result_bytes": ot._envelope_bytes(bare) + 600}
        fitted = tools._fit(out)
        by_name = {e["name"]: e for e in fitted["answer"]}
        self.assertNotIn("cells", by_name["why_1"])
        self.assertNotIn("inputs_cut", by_name["why_1"])
        self.assertEqual(fitted["completeness"]["reason"], "result_too_large")
        # when the dated entry's cell goes too, the entry says so
        tools.limits = {"max_result_bytes": ot._envelope_bytes(bare)}
        fitted = tools._fit(copy.deepcopy(out))
        by_name = {e["name"]: e for e in fitted["answer"]}
        self.assertIs(by_name["open_line_1"]["inputs_cut"], True)
        self.assertNotIn("cells", by_name["open_line_1"])

    answer = staticmethod(Base.answer)


class FitOrderTests(unittest.TestCase):
    """The size cut keeps the evidence last (review-90e00433da): gaps are merged first, then
    the extra rows go, and only then the records behind a figure, which is then named
    unsupported. Plain dicts through ``_fit``, no host."""

    @staticmethod
    def _cite(n: int) -> dict:
        return {"l1_handle": f"bc://co/salesShipments/{n}@v-{n}", "field_path": "row.no"}

    def _result(self, gaps: int = 40) -> dict:
        def gap(n):
            return {"state": "absent_in_source" if n % 2 else "unknown", "reason": "no_match",
                    "subject": f"Shipment.line_{n} forward",
                    "detail": f"hop {n} reached nothing in the captured shipments " + "z" * 250,
                    "searched": {"sources": [f"source_{n % 3}"]},
                    "who_can_answer": [f"undeclared:owner {n % 3}"]}
        edges = [{"from": f"o{n}", "to": f"p{n}", "tier": "verified", "reason": [
            {"feature": "number", "citations": [self._cite(n)["l1_handle"]]}]}
            for n in range(6)]
        return {"chain": {"edges": edges,
                          "objects": [{"id": f"o{n}", "label": "y" * 300} for n in range(6)]},
                "values": [{"property": "no", "value": str(n), "citation": self._cite(n)}
                           for n in range(6)],
                "answer": [{"name": "shipments", "kind": "count", "value": 13,
                            "records": [self._cite(n) for n in range(13)]}],
                "gaps": [gap(n) for n in range(gaps)],
                "completeness": {"complete": True, "truncated": False}}

    @staticmethod
    def _tools(cap: int) -> oi.InvestigateTools:
        tools = object.__new__(oi.InvestigateTools)
        tools.limits = {"max_result_bytes": cap}
        return tools

    def test_join_empty_hops_merges_one_gap_per_state_keeping_every_search(self):
        """A links step's empty hops become one gap per state naming every link type, with
        how many, the union of what each hop searched and who can answer, so a follow-up
        routes to the searched source's owner; a gap of another reason, or one before the
        step, stays as it was."""
        class Run:
            add_gap = oi._Run.add_gap

            def __init__(self, gaps):
                self.gaps = gaps
        before = oi._gap("unknown", "no_match", "Order.lines forward")
        hops = [dict(oi._gap(state, "no_match", f"{link} forward", "nothing linked"),
                     searched={"sources": [source]})
                for state, link, source in (("absent_in_source", "Order.ships", "bc"),
                                            ("absent_in_source", "Order.bills", "portal"),
                                            ("absent_in_source", "Order.packs", "bc"),
                                            ("stale", "Order.quotes", "filemaker"),
                                            ("stale", "Order.notes", "mail"))]
        other = oi._gap("unknown", "page_cap", "s2")
        run = Run([before, *hops, other])
        ontology_tools_investigate_plans._join_empty_hops(run, "s2", 1, {h["subject"] for h in hops})
        self.assertIs(run.gaps[0], before)
        self.assertIn(other, run.gaps)
        joined = {g["state"]: g for g in run.gaps if g.get("subject", "").startswith("s2: ")}
        self.assertEqual(set(joined), {"absent_in_source", "stale"})
        self.assertEqual(joined["absent_in_source"]["subject"],
                         "s2: Order.bills, Order.packs, Order.ships")
        self.assertEqual(joined["absent_in_source"]["count"], 3)
        self.assertEqual(joined["absent_in_source"]["searched"], {"sources": ["bc", "portal"]})
        self.assertEqual(joined["stale"]["subject"], "s2: Order.notes, Order.quotes")
        self.assertEqual(joined["stale"]["searched"], {"sources": ["filemaker", "mail"]})
        self.assertEqual(joined["stale"]["detail"],
                         "2 declared link types reached nothing: nothing linked")
        self.assertEqual(len(run.gaps), 4)

    def test_merging_gaps_keeps_held_gaps_and_moves_follow_up_indices(self):
        """Merging never touches a gap a follow-up records nor a cut-list note, and the
        follow-up's index still names its gap after the gaps before it merged."""
        out = self._result(gaps=6)
        held = dict(out["gaps"][5])
        out["gaps"].append({"state": "unknown", "reason": ontology_tools_investigate_pages.CONFLICTS_CUT,
                            "subject": "conflicts", "detail": "2 conflict(s) ..."})
        out["follow_ups"] = [{"gaps": [5], "record_id": "r1"}]
        self.assertTrue(ontology_tools_investigate_gaps._merge_one_group(out))
        self.assertEqual(out["gaps"][out["follow_ups"][0]["gaps"][0]], held)
        self.assertEqual(sum(g.get("reason") == ontology_tools_investigate_pages.CONFLICTS_CUT for g in out["gaps"]), 1)
        merged = next(g for g in out["gaps"] if g.get("count"))
        self.assertEqual(merged["count"], 3)   # gaps 0, 2, 4 (unknown); 5 is held
        self.assertEqual(merged["subject"], "; ".join(
            f"Shipment.line_{n} forward" for n in (0, 2, 4)))
        self.assertEqual(merged["searched"]["sources"], ["source_0", "source_2", "source_1"])
        self.assertEqual(merged["who_can_answer"],
                         ["undeclared:owner 0", "undeclared:owner 2", "undeclared:owner 1"])

    def test_a_chain_with_many_gaps_keeps_every_citation_within_the_cap(self):
        """40 gaps over a counted chain: what the detail pages list whole goes first (the
        chain and values, ``_detail_lost`` then offers them), then the gaps are merged one
        per state and reason (all 40 counted), so the count keeps its 13 records and every
        entry its citation within the cap; no figure is marked unsupported. Before
        review-90e00433da the records went first (dev-F1-0006 0/13). The room beside the
        bare result holds the two merged gaps (about 2.8 kB) with margin."""
        out = self._result()
        whole = copy.deepcopy(out)
        bare = dict(copy.deepcopy(out), gaps=[], values=[], chain={"objects": [], "edges": []})
        cap = ot._envelope_bytes(bare) + 4000
        self.assertGreater(ot._envelope_bytes(out), cap + 8000)
        fitted = self._tools(cap)._fit(out)
        self.assertLessEqual(ot._envelope_bytes(fitted), cap)
        self.assertEqual(fitted["answer"], whole["answer"])
        self.assertEqual(len(fitted["answer"][0]["records"]), 13)
        self.assertTrue(ontology_tools_investigate_pages._detail_lost(fitted, ontology_tools_investigate_pages._detail_of(whole), whole["answer"]))
        self.assertEqual(len(fitted["gaps"]), 2)
        self.assertEqual(sum(g["count"] for g in fitted["gaps"]), 40)
        self.assertEqual({g["state"] for g in fitted["gaps"]}, {"absent_in_source", "unknown"})
        self.assertNotIn(ontology_tools_investigate_pages.EVIDENCE_CUT, {g["reason"] for g in fitted["gaps"]})
        self.assertEqual(fitted["completeness"]["reason"], "result_too_large")
        self.assertEqual(validate(fitted["gaps"], {"type": "array", "items": {
            "$ref": "#/$defs/gap"}}, root=CONTRACTS, limit=5), [])

    def test_an_over_cap_answer_degrades_rows_then_gaps_then_records(self):
        """At every cap from whole down: the gaps are touched only once the chain and values
        (which the detail pages list whole) are gone; a count's records go only once no two
        gaps share a state and a reason and every gap detail is at its floor; and then the
        entry says inputs_cut and one evidence_truncated gap names it unsupported."""
        out = self._result(gaps=12)
        full = ot._envelope_bytes(out)
        floor = ot._envelope_bytes(self._tools(1)._fit(copy.deepcopy(out))) + 200
        seen = set()
        for cap in range(full, floor, -20):
            fitted = self._tools(cap)._fit(copy.deepcopy(out))
            self.assertLessEqual(ot._envelope_bytes(fitted), cap, cap)
            chain, values = fitted["chain"], fitted["values"]
            rows_cut = chain != out["chain"] or values != out["values"]
            rows_gone = not chain["objects"] and not chain["edges"] and not values
            gaps_cut = fitted["gaps"] != out["gaps"]
            gaps = [g for g in fitted["gaps"] if not g["reason"].endswith("_truncated")]
            pairs = [(g["state"], g["reason"]) for g in gaps]
            gaps_done = len(pairs) == len(set(pairs)) and all(
                len(g.get("detail") or "") <= ontology_tools_investigate_plans._GAP_DETAIL_FLOOR for g in gaps)
            records_cut = "records" not in fitted["answer"][0]
            note = [g for g in fitted["gaps"] if g["reason"] == ontology_tools_investigate_pages.EVIDENCE_CUT]
            if gaps_cut:
                self.assertTrue(rows_gone, cap)
            if records_cut:
                self.assertTrue(gaps_done, cap)
                self.assertIs(fitted["answer"][0]["inputs_cut"], True)
                self.assertEqual(len(note), 1, cap)
                self.assertIn("unsupported", note[0]["detail"])
                self.assertIn("shipments", note[0]["detail"])
                self.assertLessEqual(len(note[0]["detail"]), 600)
            else:
                self.assertEqual(note, [], cap)
                self.assertEqual(fitted["answer"], out["answer"], cap)
            seen.add((rows_cut, gaps_cut, records_cut))
        # the sweep went through every stage, records last
        self.assertIn((False, False, False), seen)
        self.assertIn((True, False, False), seen)
        self.assertIn((True, True, False), seen)
        self.assertIn((True, True, True), seen)

    def test_squeezing_an_entrys_working_names_it_unsupported(self):
        """An entry wider than any page loses its working (``_squeeze``): it says
        inputs_cut and the evidence_truncated gap names it."""
        out = {"chain": {"edges": [], "objects": []}, "values": [], "gaps": [],
               "answer": [{"name": "margin", "kind": "computed", "value": "1.00",
                           "steps": ["x" * 3000]}],
               "completeness": {"complete": True, "truncated": False}}
        bare = copy.deepcopy(out)
        del bare["answer"][0]["steps"]
        squeezed = self._tools(ot._envelope_bytes(bare) + 800)._squeeze(out)
        self.assertIs(squeezed["answer"][0]["inputs_cut"], True)
        note = [g for g in squeezed["gaps"] if g["reason"] == ontology_tools_investigate_pages.EVIDENCE_CUT]
        self.assertEqual(len(note), 1)
        self.assertIn("margin", note[0]["detail"])


class EvalRunnerTests(Base):
    def test_the_eval_runner_records_and_scores_a_plx_investigate_run(self):
        from evals import baseline as bl
        from evals import runner
        from evals import score as scoring
        from scripts import eval_dev_baseline as script
        item = _item("dev-F3-0001-fixture")
        case_host = runner.CaseHost(FixtureWorld.product.state_dir,
                                    FixtureWorld.product.audience, script.TENANT,
                                    [self.PRINCIPAL])
        table = bl.ontology_tool_table(FixtureWorld.product.store, tenant=script.TENANT,
                                       principals=[self.PRINCIPAL])
        oi.register(table, oi.InvestigateTools(
            table, schema=FixtureWorld.schema, rows=oi.citation_rows(FixtureWorld.runtime)))
        host = bl.ToolHost(case_host, table, script.TENANT, [self.PRINCIPAL])
        root = self.root_of(item)
        at = self.at

        def script_fn(prompt, call):
            out = call("plx.investigate", {"family": item["family"], "root": root,
                                           "as_known_at": at})
            values = []
            for entry in out["answer"]:
                if entry["kind"] != "property":
                    continue
                value = {"name": entry["name"], "value": entry["value"]}
                if entry["value"] is not None:
                    value["citations"] = [{"l1_handle": entry["citation"]["l1_handle"],
                                           "field_path": entry["citation"]["field_path"]}]
                for key in ("unit", "quantity_role"):
                    if entry.get(key):
                        value[key] = entry[key]
                values.append(value)
            answer = {"format": scoring.ANSWER_FORMAT,
                      "answerability": out["answerability"]["state"],
                      "text": "Quantities as cited.", "values": values,
                      "gaps": [{"state": g["state"], "subject": g["subject"],
                                "reason": g["reason"]} for g in out["gaps"]]}
            return "```json\n" + json.dumps(answer) + "\n```"
        with runner.MirrorPinReader(FixtureWorld.product.mirror_path) as reader:
            pin = runner.make_run_pin(item, reader)
        try:
            transcript = runner.record(item, runner.ScriptedAgent(script_fn), host,
                                       evidence_label="isolated-fixture", run_pin=pin)
        finally:
            host.close()
        self.assertEqual([e["name"] for e in transcript["events"]], ["plx.investigate"])
        self.assertIsNotNone(transcript["answer"], transcript["answer_error"])
        self.assertIn("plx.investigate", {t["name"] for t in transcript["host"]["tools"]})
        result = scoring.score(item, transcript)
        ordered = next(v for v in result["values"] if v["name"] == "ordered")
        self.assertTrue(ordered["passed"], ordered)
        self.assertTrue(runner.verify_seal(transcript))


class TwinConflictTests(unittest.TestCase):
    """An order read through its twins in two systems (live 2026-10-27: a BC order, the
    Portal order it was posted from and that order's FileMaker record) disagrees on many
    properties, and several plan items read each one. The disagreements are listed once,
    and when they and the gaps alone leave a page no room for one entry, the answer pages
    with the conflicts no entry cites dropped, never ``result_too_large`` for the whole
    answer (landed cost on two of three live late orders)."""

    ACTOR = Actor("plx", frozenset({"x"}))

    @staticmethod
    def value(record, field="row.currency", text="CAD"):
        handle = f"bc://production/co/purchaseOrders/{record}@v-1"
        return {"property": "currency", "value_type": "text", "markings": [],
                "value": {"untrusted_text": text, "origin": {"citation": handle,
                                                             "field_path": field}},
                "citation": {"l1_handle": handle, "field_path": field,
                             "digest": "d" * 64, "lineage": "bc_manufacturing"}}

    def test_a_disagreement_is_listed_once_and_a_fuller_one_replaces_its_part(self):
        a, b, c = (self.value(r, text=t) for r, t in (("a", "CAD"), ("b", "CAD$"), ("c", "US")))
        conflicts: list = []
        oi._add_conflict(conflicts, {"kind": "value_disagreement", "subject": "PO.currency",
                                     "values": [a, b]})
        # the same records in the other order, and a part of a later fuller one: nothing
        oi._add_conflict(conflicts, {"kind": "value_disagreement", "subject": "PO.currency",
                                     "values": [b, a]})
        self.assertEqual(len(conflicts), 1)
        oi._add_conflict(conflicts, {"kind": "value_disagreement", "subject": "PO.currency",
                                     "values": [a, b, c]})
        self.assertEqual([len(x["values"]) for x in conflicts], [3])
        oi._add_conflict(conflicts, {"kind": "value_disagreement", "subject": "PO.currency",
                                     "values": [c, a]})
        self.assertEqual(len(conflicts), 1)
        # another subject, another note, or records partly the same: their own conflicts
        oi._add_conflict(conflicts, {"kind": "value_disagreement", "subject": "PO.total",
                                     "values": [a, b]})
        oi._add_conflict(conflicts, {"kind": "value_disagreement", "subject": "PO.currency",
                                     "note": "attested", "values": [a, b]})
        d = self.value("d", text="EUR")
        oi._add_conflict(conflicts, {"kind": "value_disagreement", "subject": "PO.currency",
                                     "values": [c, d]})
        self.assertEqual(len(conflicts), 4)
        # a value without a citation is never merged away
        bare = dict(a)
        del bare["citation"]
        oi._add_conflict(conflicts, {"kind": "value_disagreement", "subject": "PO.currency",
                                     "values": [bare, b]})
        self.assertEqual(len(conflicts), 5)

    def result(self, lines: int, conflicts: int) -> dict:
        """A landed-cost-shaped answer: a total over ``lines`` line units (each a computed
        entry and its own cited input), ``conflicts`` twin conflicts (the first on the
        total's cited record) and gaps with long details."""
        answer = [{"name": "landed_cost", "kind": "computed", "value": "1.00",
                   "inputs": [f"line_{i}" for i in range(lines)], "check": "not_checked"},
                  {"name": "po", "kind": "property", "value": "PO1", "value_type": "text",
                   "citation": {"l1_handle": "bc://production/co/purchaseOrders/r0@v-1",
                                "field_path": "row.currency"}, "check": "passed"}]
        for i in range(lines):
            answer += [{"name": f"line_{i}", "kind": "computed", "value": "1.00",
                        "inputs": [f"price_{i}"], "check": "not_checked"},
                       {"name": f"price_{i}", "kind": "property", "value": "1.00",
                        "value_type": "money", "check": "passed", "citation": {
                            "l1_handle": f"bc://production/co/lines/l{i}@v-1",
                            "field_path": "row.unitCost"}}]
        found = [{"kind": "value_disagreement", "subject": f"PurchaseOrder.p{n}",
                  "values": [self.value(f"r{n}"), self.value(f"s{n}" + "x" * 600, text="CAD$")]}
                 for n in range(conflicts)]
        gaps = [{"state": "unknown", "reason": "no_match", "subject": f"S{n}.link reverse",
                 "detail": "d" * 400, "who_can_answer": ["PROC"]} for n in range(12)]
        return {"answer": answer, "values": [], "chain": {"objects": [], "edges": []},
                "gaps": gaps, "conflicts": found, "trace": [],
                "completeness": {"complete": True, "truncated": False}}

    def pages(self, out: dict, cap: int) -> list[dict]:
        tools = object.__new__(oi.InvestigateTools)
        tools.limits = {"max_result_bytes": cap}
        arguments = {"family": "landed_cost", "root": "PurchaseOrder:bc.purchase_orders:x"}
        found, cursor = [], None
        while True:
            page = tools._page(copy.deepcopy(out), arguments, self.ACTOR, cursor)
            self.assertNotIn("error", page, f"page {len(found) + 1}")
            self.assertLessEqual(ot._envelope_bytes(page), cap)
            found.append(page)
            nxt = page["completeness"].get("next_cursor")
            if not nxt:
                return found
            cursor = oi._read_cursor(nxt, oi._question(arguments, self.ACTOR))

    def test_conflicts_too_large_for_any_page_page_the_answer_never_refuse_it(self):
        for lines in (1, 10, 60):
            with self.subTest(lines=lines):
                out = self.result(lines, conflicts=20)
                shared = dict(out, answer=out["answer"][:2] + out["answer"][2:4])
                # the conflicts alone are over the cap: no page held one entry before
                cap = ot._envelope_bytes(dict(shared, conflicts=out["conflicts"][:1])) + 2000
                self.assertGreater(ot._envelope_bytes(shared), cap)
                pages = self.pages(out, cap)
                # AUD-11: the conflicts no answer page has room for are never only cut:
                # detail pages after the answer's last page list every one of them
                details = [page for page in pages if not page["answer"]]
                pages = [page for page in pages if page["answer"]]
                self.assertTrue(details)
                self.assertEqual(pages + details, self.pages(out, cap))   # stable
                self.assertEqual(sorted(c["subject"] for d in details for c in d["conflicts"]),
                                 sorted(c["subject"] for c in out["conflicts"]))
                for page in details:
                    self.assertEqual((page["gaps"], page["answer_page"]["returned"],
                                      page["answer_page"]["gaps_on_page"]), ([], 0, 1))
                    self.assertEqual(page["answer_page"]["pages"], len(pages) + len(details))
                self.assertIsNone(details[-1]["completeness"]["next_cursor"])
                names = [e["name"] for page in pages for e in page["answer"]]
                for i in range(lines):   # each line and its input on exactly one page
                    self.assertEqual((names.count(f"line_{i}"), names.count(f"price_{i}")),
                                     (1, 1))
                for page in pages:
                    self.assertIn("landed_cost", [e["name"] for e in page["answer"]])
                    # the conflict on an answer entry's cited record stays on its page
                    self.assertEqual(
                        "PurchaseOrder.p0" in [c["subject"] for c in page["conflicts"]],
                        page is pages[0] or "po" in [e["name"] for e in page["answer"]])
                    self.assertTrue(page["completeness"]["truncated"])
                # the drop is stated on the first page, which lists the conflicts, with how
                # many are not shown; a later page lists only those its entries cite
                (note,) = [g for g in pages[0]["gaps"] if g["reason"] == "conflicts_truncated"]
                self.assertTrue(note["detail"].startswith(
                    f"{20 - len(pages[0]['conflicts'])} conflict(s)"), note)
                self.assertIn("detail pages", note["detail"])
                for page in pages[1:]:
                    self.assertEqual((page["gaps"], page["answer_page"]["gaps_on_page"]),
                                     ([], 1))
                    self.assertEqual([c["subject"] for c in page["conflicts"]],
                                     ["PurchaseOrder.p0"] * ("po" in [
                                         e["name"] for e in page["answer"]]))
                self.assertLess(len(pages[0]["conflicts"]), 20)
                # an answer that fits drops nothing and says nothing about it
                (whole,) = self.pages(out, 10 ** 6)
                self.assertEqual(len(whole["conflicts"]), 20)
                self.assertNotIn("conflicts_truncated", [g["reason"] for g in whole["gaps"]])
                if lines > 1:   # the room is made once: pages pack lines, never one each
                    self.assertLess(len(pages), lines)


    def test_gaps_that_fill_every_page_are_summarised_never_refused(self):
        """Live defect (dev F29 item_lineage): 50 long gaps left no page room for one unit
        and the answer was refused result_too_large. It now pages (each unit split first,
        losing nothing), then summarises the gaps: merged per state and reason, any past
        ``MIN_GAPS_KEPT`` counted by reason in one ``gaps_truncated`` gap, so every one of
        the 50 is still counted under its reason and the answer says result_too_large."""
        for lines in (1, 10, 60):
            with self.subTest(lines=lines):
                out = self.result(lines, conflicts=0)
                out["gaps"] = [{"state": "unknown", "reason": f"r{n % 3}",
                                "subject": "S" * 600 + str(n), "detail": "d" * 500,
                                "who_can_answer": ["PROC"]} for n in range(50)]
                cap = 24000
                self.assertGreater(ot._envelope_bytes(dict(out, answer=[])), cap)
                pages = self.pages(out, cap)
                names = [e["name"] for page in pages for e in page["answer"]]
                for i in range(lines):   # no line or input lost or duplicated
                    self.assertEqual((names.count(f"line_{i}"), names.count(f"price_{i}")),
                                     (1, 1))
                first = pages[0]
                self.assertEqual(first["completeness"]["reason"], "result_too_large")
                counted: Counter = Counter()
                for gap in first["gaps"]:
                    if gap["reason"] == ontology_tools_investigate_pages.GAPS_CUT:
                        counted.update({r: int(n) for r, n in
                                        ontology_tools_investigate_pages._CUT_COUNT.findall(gap["detail"])})
                    elif gap["reason"] in ("r0", "r1", "r2"):
                        counted[gap["reason"]] += gap.get("count", 1)
                self.assertEqual(dict(counted), {"r0": 17, "r1": 17, "r2": 16})
                self.assertLess(len(first["gaps"]), 50)
                self.assertTrue(any(g.get("count", 1) > 1 for g in first["gaps"]))

    def test_a_long_answer_lists_its_notes_once_and_pages_its_rows_densely(self):
        """Live defect (dev F29 price history: 74, 49 and 93 pages): every page repeated the
        gaps, the trace and every conflict (each a resolved twin disagreement on one row's
        record), so each page held one row. The first page now carries the answer-level
        values, the gaps and trace whole and every unresolved conflict; a later page the
        shared values, the rest of the rows and the conflicts on its own rows, with
        gaps_on_page 1. 1, 10 and 60 rows: none lost or doubled, each resolved conflict on
        its row's page, every page in bounds and the pages few."""
        cap = 46000
        for rows in (1, 10, 60):
            with self.subTest(rows=rows):
                out = self.result(1, conflicts=1)   # unresolved, on the po row
                out["answer"] += [{"name": f"order_price_{i}", "kind": "property",
                                   "value": "2.50", "value_type": "money", "check": "passed",
                                   "citation": {"l1_handle": f"bc://production/co/purchaseOrders/"
                                                             f"o{i}@v-1",
                                                "field_path": "row.currency"}}
                                  for i in range(rows)]
                out["conflicts"] += [
                    {"kind": "value_disagreement", "subject": f"PurchaseOrder.o{i}",
                     "values": [self.value(f"o{i}"), self.value(f"t{i}")],
                     "resolution": {"rule": "system_of_record", "trusted": [0]}}
                    for i in range(rows)]
                out["trace"] = [{"step": f"s{n}", "tool": "plx.around", "status": "ok",
                                 "calls": 1, "objects": 1} for n in range(30)]
                whole = copy.deepcopy(out)
                pages = self.pages(out, cap)
                names = [e["name"] for page in pages for e in page["answer"]]
                for i in range(rows):
                    self.assertEqual(names.count(f"order_price_{i}"), 1)
                    (page,) = [p for p in pages if f"order_price_{i}" in
                               [e["name"] for e in p["answer"]]]
                    self.assertIn(f"PurchaseOrder.o{i}", [c["subject"] for c in page["conflicts"]])
                listed = [c["subject"] for page in pages for c in page["conflicts"]]
                self.assertEqual(sorted(set(listed)), sorted(c["subject"]
                                                            for c in whole["conflicts"]))
                first = pages[0]
                self.assertEqual((first["gaps"], first["trace"]), (whole["gaps"], whole["trace"]))
                self.assertIn("PurchaseOrder.p0", [c["subject"] for c in first["conflicts"]])
                if rows == 60:
                    self.assertGreaterEqual(len([n for n in names[:len(first["answer"])]
                                                 if n.startswith("order_price_")]), 8)
                    # one row a page (61 pages) when every page repeated the notes
                    self.assertLessEqual(len(pages), 5)
                for page in pages[1:]:
                    self.assertIn("landed_cost", [e["name"] for e in page["answer"]])
                    self.assertEqual((page["gaps"], page["answer_page"]["gaps_on_page"]),
                                     ([], 1))
                    self.assertNotIn("trace", page)
                    on = {e["citation"]["l1_handle"] for e in page["answer"]
                          if e.get("citation")}
                    for conflict in page["conflicts"]:   # only those on its own rows
                        self.assertTrue(on & {v["citation"]["l1_handle"]
                                              for v in conflict["values"]})

    def test_a_default_answer_too_large_pages_its_chain_and_values_never_cuts_them(self):
        """AUD-11 (audit C section 6, live 11-05): late_po, chain, order_margin and
        counterparty_position came back ``truncated, result_too_large``: an answer of
        property entries alone (never paged) whose chain and values did not fit had them
        halved away, with no way to read the rest. The first page now keeps the answer
        whole, and detail pages after it list every chain object, edge, value and
        conflict, each page within the bound, reached by next_cursor. 1, 10, 60 and 100
        records: none lost or doubled."""
        cap = 30000
        for size in (1, 10, 60, 100):
            with self.subTest(size=size):
                out = self.result(0, conflicts=0)
                out["answer"] = out["answer"][1:]   # the po entry: no computed entry
                out["chain"] = {
                    "objects": [{"object_id": f"PurchaseOrder:bc.purchase_orders:o{n}",
                                 "object_type": "PurchaseOrder", "label": "x" * 300}
                                for n in range(size)],
                    "edges": [{"from": f"PurchaseOrder:bc.purchase_orders:o{n}",
                               "to": "Supplier:bc.vendors:v1", "tier": "verified",
                               "reason": [{"feature": "stored_key",
                                           "citations": ["bc://co/v/" + "c" * 200]}]}
                              for n in range(size)]}
                out["values"] = [self.value(f"o{n}", text=f"CAD-{n}") for n in range(size)]
                whole = copy.deepcopy(out)
                pages = self.pages(out, cap)
                first, rest = pages[0], pages[1:]
                self.assertEqual(first["answer"], whole["answer"])
                self.assertEqual(first["gaps"], whole["gaps"])
                if ot._envelope_bytes(whole) <= cap:
                    self.assertEqual(pages, [whole])   # an answer that fits is as before
                    continue
                self.assertEqual(first["completeness"]["reason"], "answer_paged")
                self.assertTrue(rest)
                for page in pages:
                    self.assertEqual(page["answer_page"]["pages"], len(pages))
                    self.assertTrue(page["completeness"]["truncated"])
                for n, page in enumerate(rest, start=2):
                    self.assertEqual((page["answer"], page["gaps"], page["answer_page"]["page"],
                                      page["answer_page"]["returned"]), ([], [], n, 0))
                    self.assertEqual(page["completeness"]["reason"], "answer_paged")
                self.assertIsNone(pages[-1]["completeness"]["next_cursor"])
                for key, held in (("objects", lambda p: p["chain"]["objects"]),
                                  ("edges", lambda p: p["chain"]["edges"]),
                                  ("values", lambda p: p["values"])):
                    listed = [item for page in rest for item in held(page)]
                    full = whole["chain"][key] if key != "values" else whole["values"]
                    self.assertEqual(listed, full, key)   # every one, once, in order

    def test_a_detail_cursor_is_bound_to_its_answer_and_fails_closed(self):
        cap = 30000
        out = self.result(0, conflicts=0)
        out["answer"] = out["answer"][1:]
        out["values"] = [self.value(f"o{n}", text="CAD" + "y" * 200) for n in range(60)]
        arguments = {"family": "landed_cost", "root": "PurchaseOrder:bc.purchase_orders:x"}
        tools = object.__new__(oi.InvestigateTools)
        tools.limits = {"max_result_bytes": cap}
        first = tools._page(copy.deepcopy(out), arguments, self.ACTOR, None)
        token = first["completeness"]["next_cursor"]
        fingerprint = oi._question(arguments, self.ACTOR)
        cursor = oi._read_cursor(token, fingerprint)
        self.assertIsNotNone(cursor[3])
        # another reader or question: not this answer's cursor
        self.assertIsNone(oi._read_cursor(token, oi._question(dict(arguments, root="x"),
                                                              self.ACTOR)))
        # the same page twice is the same page
        again = [tools._page(copy.deepcopy(out), arguments, self.ACTOR, cursor)
                 for _ in range(2)]
        self.assertEqual(again[0], again[1])
        # values changed since: stale, never a page of another answer
        changed = copy.deepcopy(out)
        changed["values"][0] = self.value("o0", text="USD")
        stale = tools._page(changed, arguments, self.ACTOR, cursor)
        self.assertEqual(stale["error"]["code"], "cursor_stale")
        # past the last detail page, or forged: refused
        past = (cursor[0], cursor[1], cursor[2], (99, cursor[3][1]))
        self.assertEqual(tools._page(copy.deepcopy(out), arguments, self.ACTOR, past)
                         ["error"]["code"], "invalid_cursor")
        forged = ontology_tools_investigate_pages._write_cursor(2, 0, cursor[2], fingerprint, (-1, cursor[3][1]))
        self.assertIsNone(oi._read_cursor(forged, fingerprint))
        # an answer whose first page holds everything has no detail page to ask for
        small = self.result(0, conflicts=0)
        self.assertEqual(tools._page(copy.deepcopy(small), arguments, self.ACTOR, cursor)
                         ["error"]["code"], "cursor_stale")

    def test_an_entry_wider_than_any_page_keeps_its_value_and_drops_its_working(self):
        out = self.result(2, conflicts=0)
        out["answer"][0]["steps"] = ["s" * 390] * 40
        pages = self.pages(out, 20000)
        totals = [e for page in pages for e in page["answer"] if e["name"] == "landed_cost"]
        self.assertTrue(totals)
        for total in totals:
            self.assertEqual((total["value"], total.get("inputs_cut")), ("1.00", True))
            self.assertNotIn("steps", total)


if __name__ == "__main__":
    unittest.main()


class PlanMenuTests(unittest.TestCase):
    """The family menu read from the plan files is read again only when a plan file
    changed (each host's tool table is built anew per store state)."""

    def test_the_menu_is_read_once_and_again_on_a_changed_file(self):
        import shutil
        from unittest import mock
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder)
        plan = folder / "a.json"
        plan.write_text(json.dumps({"id": "fam_a", "title": "First title"}), "utf-8")
        (folder / "_skip.json").write_text(json.dumps({"id": "x", "title": "no"}), "utf-8")
        reads = []
        real = Path.read_text

        def counted(path, *args, **kwargs):
            reads.append(path.name)
            return real(path, *args, **kwargs)
        with mock.patch.object(Path, "read_text", counted):
            first = ontology_tools_investigate_host.plan_menu(directory=folder)
            again = ontology_tools_investigate_host.plan_menu(directory=folder)
            self.assertEqual(first, again)
            self.assertIn("fam_a: First title", first)
            self.assertNotIn("no", first.split("fam_a")[0])
            self.assertEqual(reads, ["a.json"])            # the second build read nothing
            plan.write_text(json.dumps({"id": "fam_a", "title": "Second title, longer"}),
                            "utf-8")
            self.assertIn("fam_a: Second title", ontology_tools_investigate_host.plan_menu(directory=folder))
            (folder / "b.json").write_text(json.dumps({"id": "fam_b", "title": "B"}), "utf-8")
            self.assertIn("fam_b: B", ontology_tools_investigate_host.plan_menu(directory=folder))
