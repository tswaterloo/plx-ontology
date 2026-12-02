"""L8: plx.schema / plx.find / plx.object over a fixture projection store.

The store is created with the frozen DDL (ontology/store_ddl.py) and filled by
hand; the identifier grammar and the domain schema are small fixtures in this
file (the real ones live on the identifiers and schema-domains branches). Every
output is validated against operating/ontology_tool_contracts.json with
ontology/json_contract.py. All identifiers are synthetic.
"""

from __future__ import annotations

from contextlib import closing
import copy
import datetime as dt
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest
from unittest import mock
from collections import namedtuple

from ontology import store_ddl
from ontology.json_contract import check_schema, validate
from ontology.types import Actor
from operating import ontology_tools as ot
from operating import ontology_tools_identity
from operating import ontology_tools_policy
from operating import ontology_tools_results

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS = json.loads((ROOT / "operating/ontology_tool_contracts.json").read_text("utf-8"))
FORMAT = json.loads((ROOT / "ontology/schema/_format.schema.json").read_text("utf-8"))
NOW = dt.datetime(2099, 2, 1, 12, 0, tzinfo=dt.timezone.utc)


# --------------------------------------------------------------------------- fixture grammar

Mention = namedtuple("Mention", "kind normalized start end")


class FixtureGrammar:
    """Three kinds with the identifiers.py interface (kinds/normalize/
    find_identifiers/kind_spec). PO1xxxxx parses as two kinds, as BC-renumbered
    Petra POs do."""

    _WHOLE = {
        "so_number": (re.compile(r"^\s*SO[-\s]?(\d{4})[-\s]?(\d{4})\s*$", re.I),
                      lambda m: f"SO-{m.group(1)}-{m.group(2)}"),
        "petra_po": (re.compile(r"^\s*(?:our\s+)?P\.?O\.?\s*#?\s*(\d{1,9})\s*$", re.I),
                     lambda m: f"PO{int(m.group(1))}"),
        "bc_document_no": (re.compile(r"^\s*(PSI|PO)[-\s]?(\d{6,9})\s*$", re.I),
                           lambda m: f"{m.group(1).upper()}{m.group(2)}"),
    }
    # Like several real kinds (customer PO, lot, item code), one fixture kind
    # accepts nearly any short text, so parsing alone never proves an identifier.
    _PERMISSIVE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9 #:.\-]{2,39})\s*$")
    _MENTION = {
        "so_number": re.compile(r"\bSO[-\s]?\d{4}[-\s]?\d{4}\b", re.I),
        "petra_po": re.compile(r"\b(?:our\s+)?P\.?O\.?\s*#?\s*\d{1,9}\b", re.I),
    }

    def kinds(self):
        return tuple(self._WHOLE) + ("customer_po",)

    def normalize(self, kind, value):
        if kind == "customer_po":
            found = self._PERMISSIVE.match(value) if isinstance(value, str) else None
            return found.group(1).upper() if found else None
        pattern, fmt = self._WHOLE[kind]
        found = pattern.match(value) if isinstance(value, str) else None
        return fmt(found) if found else None

    def find_identifiers(self, text):
        out = []
        for kind, pattern in self._MENTION.items():
            for found in pattern.finditer(text):
                out.append(Mention(kind, self.normalize(kind, found.group(0)),
                                   found.start(), found.end()))
        return out

    def kind_spec(self, kind):
        return {"alias_kinds": ["bc_document_no"] if kind == "petra_po" else []}


# --------------------------------------------------------------------------- fixture schema

EVIDENCE = [{"kind": "workbench_code", "path": "tests/test_ontology_tools.py",
             "note": "Synthetic fixture."}]


def _binding(bid, source, relation, lineage):
    lin = {"from_capture": "bc_company"} if source == "bc" else {"default": lineage}
    return {"id": bid, "source": source, "relation": relation, "key": ["id"], "lineage": lin,
            "evidence": EVIDENCE}


def _prop(name, value_type, binding, path, **extra):
    source = {"binding": binding, "path": path}
    if value_type == "money":
        source["tax_basis"] = "unknown"  # the frozen format requires one on money
    out = {"name": name, "value_type": value_type, "sources": [source]}
    out.update(extra)
    return out


def _type(tid, bindings, properties, display, **extra):
    out = {"id": tid, "description": f"Fixture {tid}.", "availability": {"state": "served"},
           "bindings": bindings, "properties": properties, "display": display,
           "evidence": EVIDENCE}
    out.update(extra)
    return out


DOMAIN = {
    "format": "plx-ontology-domain/v1", "domain": "fixture", "origin": "curated",
    "description": "L8 test fixture.",
    "object_types": [
        _type("SalesOrder",
              [_binding("portal.app_sales_order", "portal_api", "public.app_sales_order",
                        "gold_etl_from_fm"),
               _binding("fm.order_entry", "portal_api", "public.order_entry", "fm_bronze")],
              [_prop("order_number", "identifier", "portal.app_sales_order", "order_number",
                     identifier_kind="so_number"),
               _prop("customer_po", "text", "portal.app_sales_order", "po_reference"),
               _prop("total_amount", "money", "portal.app_sales_order", "total_amount",
                     currency="CAD", markings=["finance"]),
               _prop("ordered_quantity", "quantity", "portal.app_sales_order", "qty",
                     unit="each", quantity_role="ordered"),
               _prop("promised_date", "date", "portal.app_sales_order", "promised",
                     availability="not_served", availability_reason="Not in the API.")],
              ["order_number"]),
        _type("SalesInvoice",
              [_binding("bc.sales_invoices", "bc", "salesInvoices", None)],
              [_prop("number", "identifier", "bc.sales_invoices", "number",
                     identifier_kind="bc_document_no"),
               _prop("external_document_number", "identifier", "bc.sales_invoices",
                     "externalDocumentNumber", identifier_kind="so_number")],
              ["number"]),
        _type("PurchaseOrder",
              [_binding("portal.app_purchase_order", "portal_api", "public.app_purchase_order",
                        "gold_etl_from_fm"),
               _binding("bc.purchase_orders", "bc", "purchaseOrders", None)],
              [_prop("po_number", "identifier", "portal.app_purchase_order", "po_number",
                     identifier_kind="petra_po")],
              ["po_number"]),
        _type("MailMessage",
              [_binding("mail.po_inbox", "graph_mail", "messages", "mail")],
              [_prop("subject", "text", "mail.po_inbox", "subject")], ["subject"]),
        _type("Document",
              [_binding("sharepoint.docs", "sharepoint", "driveItems", "sharepoint")],
              [_prop("file_name", "text", "sharepoint.docs", "name")], ["file_name"]),
        {"id": "Formulation", "description": "Fixture not-served type.",
         "availability": {"state": "not_served", "reason": "Not exposed by the API."},
         "bindings": [], "properties": [], "evidence": EVIDENCE},
    ],
    "link_types": [
        {"id": "SalesInvoice.invoices_order", "from": "SalesInvoice", "to": "SalesOrder",
         "name": "invoices_order", "reverse_name": "invoices", "cardinality": "N:1",
         "description": "BC invoice externalDocumentNumber carries the Portal order number.",
         "bindings": [{"kind": "fk", "tier_ceiling": "verified",
                       "from_binding": "bc.sales_invoices",
                       "to_binding": "portal.app_sales_order",
                       "pairs": [{"from": "externalDocumentNumber", "to": "order_number",
                                  "compare": "identifier", "identifier_kind": "so_number"}],
                       "evidence": EVIDENCE}]},
        {"id": "SalesOrder.same_record_as", "from": "SalesOrder", "to": "SalesOrder",
         "name": "same_record_as", "reverse_name": "same_record_as", "cardinality": "1:1",
         "description": "Gold order and its FM source row.",
         "bindings": [{"kind": "same_record", "tier_ceiling": "verified",
                       "from_binding": "portal.app_sales_order", "to_binding": "fm.order_entry",
                       "pairs": [{"from": "fm_id", "to": "id", "compare": "integer_id"}],
                       "evidence": EVIDENCE}]},
    ],
    "event_types": [{"id": "SalesOrder.required", "object_type": "SalesOrder",
                     "description": "Required date.", "time_basis": "planned",
                     "time": {"binding": "portal.app_sales_order", "path": "required_date"},
                     "qualifiers": [{"qualifier": "order", "object_type": "SalesOrder",
                                     "via": "self"}], "evidence": EVIDENCE}],
}
SCHEMA = ot.SchemaView.from_documents([DOMAIN])


# --------------------------------------------------------------------------- fixture store

def _h(text):
    return hashlib.sha256(text.encode()).hexdigest()


class Store:
    def __init__(self):
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        store_ddl.create(self.conn)
        self.conn.execute("INSERT INTO store_meta VALUES ('schema_digest', ?)",
                          ("sha256:" + SCHEMA.digest_hex,))
        fresh = [{"source": s, "captured_at": "2099-02-01T11:00:00Z", "lag_seconds": 3600,
                  "completeness": "complete", "stale": False}
                 for s in ("portal_api", "bc", "graph_mail", "sharepoint")]
        self.conn.execute("INSERT INTO store_meta VALUES ('freshness', ?)", (json.dumps(fresh),))

    def obj(self, object_id, audience, handle, lineage, *, markings="[]",
            recorded="2099-01-01T00:00:00Z", superseded=None, missing=None, add_object=True):
        otype, binding, native = object_id.split(":", 2)
        if add_object:
            self.conn.execute("INSERT INTO objects VALUES (?,?,?,?,?,?,?)",
                              (object_id, otype, binding, json.dumps([native]), audience,
                               recorded, missing))
        self.conn.execute("INSERT INTO object_versions VALUES (?,?,?,?,?,?,?)",
                          (object_id, handle, _h(handle), lineage, markings, recorded,
                           superseded))

    def val(self, object_id, prop, value_type, value, handle, path, lineage, *, unit=None,
            role=None, currency=None, rank=0, markings="[]", recorded="2099-01-01T00:00:00Z",
            superseded=None):
        binding = object_id.split(":")[1]
        self.conn.execute(
            "INSERT INTO object_values VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (object_id, prop, value_type, value, unit, role, currency, None, None, handle,
             path, _h(f"{handle}|{path}|{value}"), lineage, binding, "as_is", rank, markings,
             recorded, superseded))

    def ident(self, object_id, kind, normalized, raw, prop, handle, path, lineage, *,
              role="primary", markings="[]"):
        self.conn.execute("INSERT INTO identifiers VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                          (kind, normalized, raw, role, object_id, prop, handle, path, lineage,
                           markings, "2099-01-01T00:00:00Z", None))

    def link(self, link_id, link_type, src, dst, tier, kind, handles, reason=None):
        reason = reason or [{"feature": "stored_key", "agrees": True}]
        self.conn.execute(
            "INSERT INTO links(link_id, link_type, from_object, to_object, tier, binding_kind, "
            "reason, why_not, evidence_handles, markings, recorded_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (link_id, link_type, src, dst, tier, kind, json.dumps(reason), "[]",
             json.dumps(handles), "[]", "2099-01-01T00:00:00Z"))


SO = "SalesOrder:portal.app_sales_order:so-1"
SO_V1 = "api://public.app_sales_order/%7B%22id%22%3A%22so-1%22%7D@0000000000000001-1"
SO_V2 = "api://public.app_sales_order/%7B%22id%22%3A%22so-1%22%7D@0000000000000001-2"
FM = "SalesOrder:fm.order_entry:9001"
FM_H = "api://public.order_entry/%7B%22id%22%3A9001%7D@0000000000000001-3"
INV = "SalesInvoice:bc.sales_invoices:inv-1"
INV_H = "bc://company_a/salesInvoices/inv-1@cap-1"
PO = "PurchaseOrder:portal.app_purchase_order:po-1"
PO_H = "api://public.app_purchase_order/%7B%22id%22%3A%22po-1%22%7D@0000000000000001-4"
PO2 = "PurchaseOrder:portal.app_purchase_order:po-2"
PO2_H = "api://public.app_purchase_order/%7B%22id%22%3A%22po-2%22%7D@0000000000000001-5"
BCPO = "PurchaseOrder:bc.purchase_orders:bcpo-1"
BCPO_H = "bc://company_a/purchaseOrders/bcpo-1@cap-2"
MAIL = "MailMessage:mail.po_inbox:m-1"
MAIL_H = "graph-mail://mbx-1/m-1@ck1"
DOC = "Document:sharepoint.docs:d-1"
DOC_H = "sharepoint://drive-1/item-1@etag1"


def sage_customer(store, currency="CAD"):
    """SO's customer's Sage account, stating its currency: a Portal copy's currency cells
    are its entry default (order_value), so an order no Sage header or invoice holds is in
    this account's currency."""
    acct = "Customer:portal.sage_ar_customer:cur"
    acct_h = "api://sage.ar_customer/cur@0000000000000001-7"
    store.obj(acct, "api:sage.ar_customer", acct_h, "gold_etl_from_fm")
    store.val(acct, "currency", "text", currency, acct_h, "row.codecurn", "gold_etl_from_fm")
    store.link("lnk-ob-cur", "SalesOrder.ordered_by", SO, acct, "verified", "fk",
               [SO_V2, acct_h])


def build(skip=frozenset()):
    """The fixture store; ``skip`` names objects to leave out entirely (to
    compare a denied reader's answer with a store that never held them)."""
    s = Store()
    if SO not in skip:
        s.obj(SO, "api:public.app_sales_order", SO_V1, "gold_etl_from_fm",
              superseded="2099-01-05T00:00:00Z")
        s.obj(SO, "api:public.app_sales_order", SO_V2, "gold_etl_from_fm",
              recorded="2099-01-05T00:00:00Z", add_object=False)
        s.val(SO, "customer_po", "text", "old reference", SO_V1, "row.po_reference",
              "gold_etl_from_fm", superseded="2099-01-05T00:00:00Z")
        for handle, recorded in ((SO_V1, "2099-01-01T00:00:00Z"), (SO_V2, "2099-01-05T00:00:00Z")):
            sup = "2099-01-05T00:00:00Z" if handle == SO_V1 else None
            s.val(SO, "order_number", "identifier", "SO-2099-0042", handle, "row.order_number",
                  "gold_etl_from_fm", recorded=recorded, superseded=sup)
        s.val(SO, "customer_po", "text", "Jane at receiving", SO_V2, "row.po_reference",
              "gold_etl_from_fm", rank=1, recorded="2099-01-05T00:00:00Z")
        s.val(SO, "total_amount", "money", "1250.50", SO_V2, "row.total_amount",
              "gold_etl_from_fm", currency="CAD", markings='["finance"]',
              recorded="2099-01-05T00:00:00Z")
        s.val(SO, "ordered_quantity", "quantity", "1920", SO_V2, "row.qty", "gold_etl_from_fm",
              unit="each", role="ordered", recorded="2099-01-05T00:00:00Z")
        s.ident(SO, "so_number", "SO-2099-0042", "SO-2099-0042", "order_number", SO_V2,
                "row.order_number", "gold_etl_from_fm")
        s.val(SO, "fm_id", "integer", "9001", SO_V2, "row.fm_id", "gold_etl_from_fm",
              recorded="2099-01-05T00:00:00Z")
    if FM not in skip:
        s.obj(FM, "api:public.order_entry", FM_H, "fm_bronze")
        s.val(FM, "customer_po", "text", "PO 7781", FM_H, "row.custpocode", "fm_bronze")
        if SO not in skip:
            s.link("lnk-same-1", "SalesOrder.same_record_as", SO, FM, "verified", "same_record",
                   [SO_V2, FM_H],
                   [{"feature": "fm_id", "agrees": True,
                     "citations": [{"l1_handle": SO_V2, "field_path": "row.fm_id",
                                    "digest": _h("x"), "lineage": "gold_etl_from_fm"}]},
                    {"feature": "amount_close", "agrees": True,
                     "citations": [{"l1_handle": SO_V2, "field_path": "row.total_amount",
                                    "digest": _h("y"), "lineage": "gold_etl_from_fm"}]}])
    if INV not in skip:
        s.obj(INV, "bc:company_a/salesInvoices", INV_H, "bc_company_a")
        s.val(INV, "number", "identifier", "PSI2099001", INV_H, "row.number", "bc_company_a")
        s.val(INV, "external_document_number", "identifier", "SO-2099-0042", INV_H,
              "row.externalDocumentNumber", "bc_company_a")
        s.ident(INV, "bc_document_no", "PSI2099001", "PSI2099001", "number", INV_H,
                "row.number", "bc_company_a")
        s.ident(INV, "so_number", "SO-2099-0042", "SO-2099-0042", "external_document_number",
                INV_H, "row.externalDocumentNumber", "bc_company_a", role="alias")
        if SO not in skip:
            s.link("lnk-inv-1", "SalesInvoice.invoices_order", INV, SO, "verified", "fk",
                   [INV_H, SO_V2])
    if PO not in skip:
        s.obj(PO, "api:public.app_purchase_order", PO_H, "gold_etl_from_fm")
        s.val(PO, "po_number", "identifier", "PO100012", PO_H, "row.po_number",
              "gold_etl_from_fm")
        s.ident(PO, "petra_po", "PO100012", "PO100012", "po_number", PO_H, "row.po_number",
                "gold_etl_from_fm")
        s.ident(PO, "petra_po", "PO4821", "PO#4821", "po_number", PO_H,
                "row.custom_fields.fmPoNumber", "gold_etl_from_fm", role="alias")
    if PO2 not in skip:
        s.obj(PO2, "api:public.app_purchase_order", PO2_H, "gold_native_staging")
        s.ident(PO2, "petra_po", "PO100012", "PO 100012", "po_number", PO2_H,
                "row.custom_fields.renumberedTo", "gold_native_staging", role="alias")
    if BCPO not in skip:
        s.obj(BCPO, "bc:company_a/purchaseOrders", BCPO_H, "bc_company_a")
        s.ident(BCPO, "bc_document_no", "PO100012", "PO100012", "po_number", BCPO_H,
                "row.number", "bc_company_a")
    if MAIL not in skip:
        s.obj(MAIL, "mail:po-inbox@example.test", MAIL_H, "mail")
        s.val(MAIL, "subject", "text", "Order confirmation for blue widgets", MAIL_H,
              "row.subject", "mail")
    if DOC not in skip:
        s.obj(DOC, "sharepoint:drive-1", DOC_H, "sharepoint", recorded="2099-01-10T00:00:00Z",
              missing="2099-01-20T00:00:00Z")
        s.val(DOC, "file_name", "text", "Quality report 2099.pdf", DOC_H, "row.name",
              "sharepoint", recorded="2099-01-10T00:00:00Z")
    s.conn.commit()
    return s


POLICY = ot.ReadPolicy(
    tenant="plx",
    audiences={"api:*": {"sales", "finance_clerk"}, "bc:*": {"finance_clerk"},
               "mail:*": {"sales"}, "sharepoint:*": {"sales"}},
    markings={"finance": {"finance_clerk"}})
FULL = Actor("plx", frozenset({"sales", "finance_clerk"}))
SALES = Actor("plx", frozenset({"sales"}))
OUTSIDER = Actor("plx", frozenset({"nobody"}))
OTHER_TENANT = Actor("other", frozenset({"sales", "finance_clerk"}))


def gate_denying(*handles):
    """An item gate (the host's per-reader item ACL re-check) that denies these handles."""
    denied = set(handles)
    return lambda actor, handle: handle not in denied


def tools(store=None, policy=POLICY, **kwargs):
    store = store or build()
    kwargs.setdefault("schema", SCHEMA)
    kwargs.setdefault("grammar", FixtureGrammar())
    kwargs.setdefault("item_gate", gate_denying())
    return ot.OntologyTools(ot.StoreReader(store.conn), policy, clock=lambda: NOW, **kwargs)


def without_set(result):
    out = copy.deepcopy(result)
    out.pop("set", None)
    return out


class ContractMixin:
    def assertContract(self, tool, result):
        problems = validate(result, CONTRACTS["tools"][tool]["output"], root=CONTRACTS)
        self.assertEqual(problems, [], json.dumps(result)[:2000])
        self.assertLessEqual(ot._envelope_bytes(result), CONTRACTS["limits"]["max_result_bytes"])
        self.assertLessEqual(len(json.dumps(result).encode()),
                             CONTRACTS["limits"]["max_result_bytes"])

    def ok(self, t, tool, arguments, actor=FULL):
        result = t.call(tool, arguments, actor)
        self.assertContract(tool, result)
        self.assertNotIn("error", result, result)
        return result


# --------------------------------------------------------------------------- tests

class FixtureTests(unittest.TestCase):
    def test_fixture_domain_matches_the_frozen_format(self):
        self.assertEqual(validate(DOMAIN, FORMAT, root=FORMAT), [])


class FindTests(ContractMixin, unittest.TestCase):
    def setUp(self):
        self.t = tools()

    def test_exact_identifier_of_another_system_is_found_with_key_binding_reason_tier(self):
        result = self.ok(self.t, "plx.find", {"query": "PSI2099001"})
        self.assertEqual(result["status"], "found")
        (cand,) = result["candidates"]
        self.assertEqual(cand["object"]["object_id"], INV)
        self.assertEqual(cand["object"]["lineage"], "bc_company_a")
        self.assertEqual(cand["matched"]["identifier_kind"], "bc_document_no")
        self.assertEqual(cand["matched"]["binding"], "bc.sales_invoices")
        self.assertEqual(cand["matched"]["raw"]["origin"],
                         {"citation": INV_H, "field_path": "row.number"})
        self.assertEqual((cand["tier"], cand["reason"], cand["rank"]),
                         ("verified", "exact_identifier", 1))
        self.assertEqual(cand["object"]["display"]["untrusted_text"], "PSI2099001")
        self.assertTrue(result["completeness"]["complete"])
        self.assertEqual(self.t.resolve_set(result["set"], FULL), (INV,))

    def test_ambiguous_returns_ranked_candidates_and_never_a_winner(self):
        result = self.ok(self.t, "plx.find", {"query": "PO100012"})
        self.assertEqual(result["status"], "ambiguous")
        ids = [c["object"]["object_id"] for c in result["candidates"]]
        self.assertEqual(sorted(ids), sorted([PO, PO2, BCPO]))
        self.assertEqual([c["rank"] for c in result["candidates"]], [1, 2, 3])
        by_id = {c["object"]["object_id"]: c for c in result["candidates"]}
        # gold_native_staging is never authority: its match is a lead, ranked last.
        self.assertEqual(by_id[PO2]["tier"], "lead")
        self.assertEqual(ids[-1], PO2)
        self.assertEqual({by_id[PO]["matched"]["binding"], by_id[BCPO]["matched"]["binding"]},
                         {"portal.app_purchase_order", "bc.purchase_orders"})
        self.assertEqual(set(self.t.resolve_set(result["set"], FULL)), {PO, PO2, BCPO})
        self.assertIsNone(self.t.resolve_set(result["set"], SALES))

    def test_the_owning_systems_literal_match_ranks_before_a_normalized_one(self):
        """find-root-exact-compare (b): one exact rule (ontology_tools.exact_match over
        identifiers.json exact_compare). A typed match whose stored text is not the asked
        text ranks after an equally strong literal one, whatever its object id."""
        store = build()
        po0 = "PurchaseOrder:portal.app_purchase_order:po-0"
        po0_h = "api://public.app_purchase_order/%7B%22id%22%3A%22po-0%22%7D@0000000000000001-6"
        store.obj(po0, "api:public.app_purchase_order", po0_h, "gold_etl_from_fm")
        store.ident(po0, "petra_po", "PO100012", "po 100012", "po_number", po0_h,
                    "row.po_number", "gold_etl_from_fm")
        store.conn.commit()
        result = self.ok(tools(store), "plx.find", {"query": "PO100012"})
        ranks = {c["object"]["object_id"]: c["rank"] for c in result["candidates"]}
        same = {c["object"]["object_id"]: (c["tier"], c["reason"])
                for c in result["candidates"]}
        self.assertEqual(same[po0], same[PO])
        self.assertLess(ranks[PO], ranks[po0])

    def test_exact_match_follows_each_kinds_declared_compare(self):
        from ontology import identifiers
        self.assertTrue(ontology_tools_identity.exact_match("petra_po", " PO100012 ", "po100012", identifiers))
        self.assertFalse(ontology_tools_identity.exact_match("petra_po", "PO100012", "PO1000%", identifiers))
        self.assertTrue(ontology_tools_identity.exact_match("so_number", "SO100201 ", " SO100201", identifiers))
        self.assertFalse(ontology_tools_identity.exact_match("so_number", "SO100201", "so100201", identifiers))
        self.assertFalse(ontology_tools_identity.exact_match("petra_po", "PO#4821", "PO4821", identifiers))
        # No grammar (or one without exact_compare): trimmed, case-sensitive only.
        self.assertFalse(ontology_tools_identity.exact_match("petra_po", "PO100012", "po100012", None))
        self.assertTrue(ontology_tools_identity.exact_match("petra_po", "PO100012", " PO100012", FixtureGrammar()))

    def test_alias_written_in_text_form_is_found_through_the_grammar(self):
        result = self.ok(self.t, "plx.find", {"query": "Our P.O. #4821"})
        self.assertEqual(result["status"], "found")
        cand = result["candidates"][0]
        self.assertEqual(cand["object"]["object_id"], PO)
        self.assertEqual((cand["reason"], cand["matched"]["role"]), ("alias_match", "alias"))
        self.assertEqual(cand["matched"]["raw"]["untrusted_text"], "PO#4821")

    def test_free_text_finds_mail_subject_and_file_name_as_leads(self):
        mail = self.ok(self.t, "plx.find", {"query": "confirmation for blue"})
        self.assertEqual(mail["status"], "found")
        self.assertEqual(mail["candidates"][0]["object"]["object_id"], MAIL)
        self.assertEqual((mail["candidates"][0]["tier"], mail["candidates"][0]["reason"]),
                         ("lead", "display_text"))
        doc = self.ok(self.t, "plx.find", {"query": "quality report"})
        self.assertEqual(doc["candidates"][0]["object"]["object_id"], DOC)

    def test_a_typed_find_reads_a_mention_its_type_never_carries_as_text(self):
        # dev 11-10: "PO#4803.pdf" of a SharePoint file was searched as the word "pdf"
        # alone (the PO number taken as an identifier no file carries): every PDF's name
        # read, 95 s, live. The mention stays in the type's text query, its written form
        # read by the grammar ("PO#4821" is PO4821).
        from ontology import identifiers
        store = build()
        for n, name in enumerate(("PO#4821.pdf", "Receipt 4821-9.pdf", "PO#4822.pdf"), 2):
            oid, handle = f"Document:sharepoint.docs:d-{n}", f"sharepoint://drive-1/item-{n}@e"
            store.obj(oid, "sharepoint:drive-1", handle, "sharepoint",
                      recorded="2099-01-10T00:00:00Z")
            store.val(oid, "file_name", "text", name, handle, "row.name", "sharepoint",
                      recorded="2099-01-10T00:00:00Z")
        store.conn.commit()
        t = tools(store, grammar=identifiers, item_gate=lambda actor, handle: True)
        asked, real = [], t.store.text_matches
        with mock.patch.object(t.store, "text_matches",
                               lambda scope, words, *a, **k: asked.append(words)
                               or real(scope, words, *a, **k)):
            found = self.ok(t, "plx.find", {"query": "PO#4821.pdf", "object_type": "Document"})
        self.assertEqual([c["object"]["object_id"] for c in found["candidates"]],
                         ["Document:sharepoint.docs:d-2"])
        # every word query holds the number: none reads every name holding "pdf"
        self.assertTrue(asked and all("4821" in words for words in asked), asked)
        # untyped, the number still finds its purchase order by its identifier
        whole = self.ok(t, "plx.find", {"query": "PO#4821"})
        self.assertIn(PO, [c["object"]["object_id"] for c in whole["candidates"]])

    def test_text_with_an_identifier_mention_returns_both_without_a_winner(self):
        result = self.ok(self.t, "plx.find", {"query": "Re: PO#4821 confirmation for blue"})
        self.assertEqual(result["status"], "ambiguous")
        by_id = {c["object"]["object_id"]: c for c in result["candidates"]}
        self.assertEqual(set(by_id), {PO, MAIL})
        self.assertEqual(result["candidates"][0]["object"]["object_id"], PO)
        self.assertEqual(by_id[MAIL]["tier"], "lead")

    def test_a_label_kind_conflict_secondary_is_searched_as_a_lead_never_exact(self):
        """men-2 open decision: "Customer PO: 4821" is a customer PO by its label, but
        the grammar also reads the Petra PO form "PO: 4821" (secondary,
        label_kind_conflict). plx.find searches that reading too, as a lead only."""
        from ontology import identifiers
        t = tools(grammar=identifiers)
        result = self.ok(t, "plx.find", {"query": "Customer PO: 4821"})
        (cand,) = [c for c in result["candidates"] if c["object"]["object_id"] == PO]
        self.assertEqual((cand["tier"], cand["reason"]), ("lead", "secondary_reading"))
        self.assertEqual(cand["why_not"], [{"feature": "label_kind_conflict", "agrees": False}])
        self.assertEqual((cand["matched"]["identifier_kind"], cand["matched"]["normalized"]),
                         ("petra_po", "PO4821"))
        # A PO shape under the label: every candidate is a lead, none exact.
        shaped = self.ok(t, "plx.find", {"query": "Customer PO: PO100012"})
        self.assertEqual(shaped["status"], "ambiguous")
        self.assertEqual({c["object"]["object_id"] for c in shaped["candidates"]}, {PO, PO2})
        self.assertTrue(all(c["tier"] == "lead" and c["reason"] == "secondary_reading"
                            for c in shaped["candidates"]))
        # Without the conflicting label the same value is the reading: exact, no why_not.
        plain = self.ok(t, "plx.find", {"query": "PO 4821"})
        (cand,) = plain["candidates"]
        self.assertEqual((cand["object"]["object_id"], cand["tier"], cand["reason"]),
                         (PO, "verified", "alias_match"))
        self.assertNotIn("why_not", cand)
        # A query holding the value as a reading too keeps the exact tier.
        both = self.ok(t, "plx.find", {"query": "Customer PO: 4821 for PO 4821"})
        (cand,) = [c for c in both["candidates"] if c["object"]["object_id"] == PO]
        self.assertEqual((cand["tier"], cand["reason"]), ("verified", "alias_match"))

    def test_a_label_whose_kind_aliases_the_shape_binds_the_typed_identifier(self):
        """"Business Central document PO100012": the label's kind (bc_document_no) aliases
        the Petra PO its shape reads, so the reading agrees with the label: the typed
        identifier binds as it does bare, never a secondary-reading lead."""
        from ontology import identifiers
        t = tools(grammar=identifiers)
        bare = self.ok(t, "plx.find", {"query": "PO100012"})
        labelled = self.ok(t, "plx.find", {"query": "Business Central document PO100012"})
        self.assertLessEqual({PO, PO2}, {c["object"]["object_id"] for c in labelled["candidates"]})
        self.assertEqual([(c["object"]["object_id"], c["tier"], c["reason"])
                          for c in labelled["candidates"]],
                         [(c["object"]["object_id"], c["tier"], c["reason"])
                          for c in bare["candidates"]])
        self.assertTrue(all(c["reason"] in ot.ROOT_REASONS and "why_not" not in c
                            for c in labelled["candidates"]))

    def test_identifier_kind_and_object_type_narrow_the_search(self):
        result = self.ok(self.t, "plx.find", {"query": "SO-2099-0042"})
        self.assertEqual(result["status"], "ambiguous")  # order + invoice alias
        narrowed = self.ok(self.t, "plx.find", {"query": "SO 2099 0042",
                                                "object_type": "SalesOrder"})
        self.assertEqual(narrowed["status"], "found")
        self.assertEqual(narrowed["candidates"][0]["object"]["object_id"], SO)

    def test_not_found_states_what_was_searched(self):
        result = self.ok(self.t, "plx.find", {"query": "PO 99999"})
        self.assertEqual(result["status"], "not_found")
        # Mail and SharePoint items carry their own ACLs: absence is not proven.
        (gap,) = [g for g in result["gaps"] if g["reason"] == "no_visible_match"]
        self.assertEqual(gap["state"], "unknown")
        self.assertEqual(gap["subject"], "query:PO 99999")
        self.assertEqual(gap["searched"]["queries"][0], "PO 99999")
        self.assertIn("petra_po:PO99999", gap["searched"]["queries"])
        self.assertEqual(gap["searched"]["sources"], ["bc", "graph_mail", "portal_api",
                                                      "sharepoint"])

    def test_absence_is_claimed_only_with_full_coverage_now_and_a_complete_scan(self):
        whole = ot.ReadPolicy(tenant="plx", audiences={"api:*": {"sales"}})
        result = self.ok(tools(policy=whole), "plx.find", {"query": "PO 99999"}, SALES)
        (gap,) = [g for g in result["gaps"] if g["reason"] == "no_match"]
        self.assertEqual((gap["state"], gap["searched"]["sources"]),
                         ("absent_in_source", ["portal_api"]))
        # One unit of the family taken out -> a permission limit,
        # never "absent in source", although the reader cannot see what is missing.
        partial = ot.ReadPolicy(tenant="plx", audiences={
            "api:*": {"sales"}, "api:public.app_purchase_order": set()})
        cut = self.ok(tools(policy=partial), "plx.find",
                      {"query": "PO100012", "object_type": "PurchaseOrder"}, SALES)
        self.assertEqual(cut["status"], "not_found")
        self.assertEqual([g["state"] for g in cut["gaps"] if "match" in g["reason"]], ["unknown"])
        past = self.ok(tools(policy=whole), "plx.find",
                       {"query": "PO 99999", "as_known_at": "2099-01-03"}, SALES)
        self.assertNotIn("absent_in_source", [g["state"] for g in past["gaps"]])

    def test_a_key_no_match_is_absent_only_over_every_identifier_carrier(self):
        """Wire-host decision A (one absence prover): a key no-match is unknown
        (no_match) unless access is proven and the search covered every identifier
        carrier of the type: a carrier kind narrowed away, or a carrier value the build
        could not parse, leaves absence unshown."""
        whole = ot.ReadPolicy(tenant="plx", audiences={"api:*": {"sales"}})
        result = self.ok(tools(policy=whole), "plx.find", {"query": "PO 99999"}, SALES)
        (gap,) = [g for g in result["gaps"] if g["reason"] == "no_match"]
        self.assertEqual(gap["state"], "absent_in_source")
        self.assertEqual(gap["searched"]["scopes"], ["PurchaseOrder.po_number"])
        # PO1000999 also reads as a Petra PO, the kind the PO number carrier holds:
        # narrowing the search to BC document numbers leaves that carrier unsearched.
        narrowed = self.ok(tools(policy=whole), "plx.find",
                           {"query": "PO 1000999", "object_type": "PurchaseOrder",
                            "identifier_kind": "bc_document_no"}, SALES)
        (gap,) = [g for g in narrowed["gaps"] if g["reason"] == "no_match"]
        self.assertEqual(gap["state"], "unknown")
        self.assertIn("PurchaseOrder.po_number", gap["detail"])
        full = self.ok(tools(policy=whole), "plx.find",
                       {"query": "PO 1000999", "object_type": "PurchaseOrder"}, SALES)
        self.assertEqual([g["state"] for g in full["gaps"] if g["reason"] == "no_match"],
                         ["absent_in_source"])
        # A carrier value the projector could not parse may be the asked key.
        store = build()
        store.conn.execute("INSERT INTO store_meta VALUES ('build_report', ?)", (json.dumps(
            {"gaps": [{"code": "parse_not_identifier",
                       "where": "PurchaseOrder.po_number@portal.app_purchase_order",
                       "count": 1, "samples": []}]}),))
        unparsed = self.ok(tools(store, policy=whole), "plx.find", {"query": "PO 99999"},
                           SALES)
        (gap,) = [g for g in unparsed["gaps"] if g["reason"] == "no_match"]
        self.assertEqual(gap["state"], "unknown")
        self.assertIn("PurchaseOrder.po_number", gap["detail"])
        # A query no carrier kind reads as searched no carrier: unknown, typed or not.
        for extra in ({}, {"object_type": "PurchaseOrder"}):
            words = self.ok(tools(policy=whole), "plx.find", {"query": "zzzz qqqq", **extra},
                            SALES)
            self.assertNotIn("absent_in_source", [g["state"] for g in words["gaps"]], extra)

    def test_an_unparsed_carrier_is_named_only_to_a_reader_of_its_binding(self):
        """The readable check behind an unparsed carrier (``_binding_readable``) gives the
        same answer whether the store's kept facts answer it, the store is read, or an
        earlier answer of this store state is reused; facts of another store state are
        never used, and a reader holding none of the binding's keys never sees it."""
        whole = ot.ReadPolicy(tenant="plx", audiences={"api:*": {"sales"}})
        other = ot.ReadPolicy(tenant="plx", audiences={"bc:*": {"sales"}})
        store = build()
        store.conn.execute("INSERT INTO store_meta VALUES ('build_report', ?)", (json.dumps(
            {"gaps": [{"code": "parse_not_identifier",
                       "where": "PurchaseOrder.po_number@portal.app_purchase_order",
                       "count": 1, "samples": []}]}),))
        store.conn.commit()

        def named(policy, facts=None, stale=False):
            reader = tools(store, policy=policy)
            if facts is not None:
                stamp = reader._store_stamp()
                reader.store.facts = ((stamp[0] + 1, stamp[1]) if stale else stamp,
                                      {"audiences": facts})
            found = []
            for _ in range(2):   # the second call reuses the first's answer
                result = self.ok(reader, "plx.find", {"query": "PO 99999"}, SALES)
                found.append(any("PurchaseOrder.po_number" in g["detail"]
                                 for g in result["gaps"]
                                 if g["reason"] == "identifier_unparsed"))
            self.assertEqual(found[0], found[1])
            return found[0]
        held = {"PurchaseOrder": ("api:public.app_purchase_order",)}
        self.assertTrue(named(whole))
        self.assertTrue(named(whole, held))
        self.assertFalse(named(other))
        self.assertFalse(named(other, held))
        # facts of another store state claiming the type holds nothing are not used
        self.assertTrue(named(whole, {"PurchaseOrder": ()}, stale=True))
        self.assertFalse(named(whole, {"PurchaseOrder": ()}))

    def test_a_postgres_store_keeps_its_binding_answers_per_state(self):
        """On Postgres (the compatibility connection, not a SQLite one) the readable check
        behind an unparsed carrier is kept per store state as on SQLite: the second find
        probes no binding again, a new state (a delta layer) probes again, and the answer
        to a reader holding none of the binding's keys stays no. It once read no stamp
        there, so every untyped find probed every binding (a 51 s mail probe each)."""
        class PgLike:   # the compatibility connection's shape: execute, postgres, changes
            postgres = True

            def __init__(self, conn):
                self._conn, self.version, self.probes = conn, 1, 0

            def execute(self, sql, *args):
                if re.match(r"(?is)^PRAGMA\s+data_version\s*$", sql.strip()):
                    return self._conn.execute(f"SELECT {self.version}")
                if "binding_id = :bid" in sql:
                    self.probes += 1
                return self._conn.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self._conn, name)

            def __setattr__(self, name, value):   # row_factory and the like: the wrapped
                if name in ("_conn", "version", "probes"):
                    object.__setattr__(self, name, value)
                else:
                    setattr(self._conn, name, value)

        whole = ot.ReadPolicy(tenant="plx", audiences={"api:*": {"sales"}})
        other = ot.ReadPolicy(tenant="plx", audiences={"bc:*": {"sales"}})
        store = build()
        store.conn.execute("INSERT INTO store_meta VALUES ('build_report', ?)", (json.dumps(
            {"gaps": [{"code": "parse_not_identifier",
                       "where": "PurchaseOrder.po_number@portal.app_purchase_order",
                       "count": 1, "samples": []}]}),))
        store.conn.commit()
        for policy, expected in ((whole, True), (other, False)):
            conn = PgLike(store.conn)
            reader = ot.OntologyTools(ot.StoreReader(conn), policy, clock=lambda: NOW,
                                      schema=SCHEMA, grammar=FixtureGrammar(),
                                      item_gate=gate_denying())
            self.assertIsNotNone(reader._store_stamp())
            seen = []
            for version in (1, 1, 2):
                conn.version = version
                before = conn.probes
                result = self.ok(reader, "plx.find", {"query": "PO 99999"}, SALES)
                seen.append((any("PurchaseOrder.po_number" in g["detail"]
                                 for g in result["gaps"]
                                 if g["reason"] == "identifier_unparsed"),
                             conn.probes - before))
            self.assertEqual([named for named, _ in seen], [expected] * 3, policy)
            self.assertEqual(seen[1][1], 0, seen)   # same state: the kept answer
            if expected:
                self.assertGreater(seen[0][1], 0, seen)
                self.assertGreater(seen[2][1], 0, seen)   # a new state reads again

    def test_unparsed_carriers_over_many_bindings_are_probed_alike(self):
        """The readable checks of many bindings run in batches (one statement for up to
        400): a readable binding among hundreds that are not is named once, to a reader of
        it only, wherever in the batches it falls."""
        whole = ot.ReadPolicy(tenant="plx", audiences={"api:*": {"sales"}})
        other = ot.ReadPolicy(tenant="plx", audiences={"bc:*": {"sales"}})
        for count in (1, 10, 899):
            store = build()
            where = [f"PurchaseOrder.po_number@portal.none_{n:04d}" for n in range(count)]
            where.insert(count // 2, "PurchaseOrder.po_number@portal.app_purchase_order")
            store.conn.execute("INSERT INTO store_meta VALUES ('build_report', ?)", (
                json.dumps({"gaps": [{"code": "parse_not_identifier", "where": w,
                                      "count": 1, "samples": []} for w in where]}),))
            store.conn.commit()
            for policy, expected in ((whole, 1), (other, 0)):
                result = self.ok(tools(store, policy=policy), "plx.find",
                                 {"query": "PO 99999"}, SALES)
                self.assertEqual(sum("PurchaseOrder.po_number" in g["detail"]
                                     for g in result["gaps"]
                                     if g["reason"] == "identifier_unparsed"),
                                 expected, (count, policy))

    def test_a_kind_narrowed_away_without_a_type_never_proves_absence(self):
        """Review f732d09 M1: PO1000999 also reads as a Petra PO; narrowing to BC
        document numbers without object_type leaves PurchaseOrder.po_number unsearched,
        and a readable PO holding PO1000999 would be reported absent."""
        whole = ot.ReadPolicy(tenant="plx", audiences={"api:*": {"sales"}})
        store = build()
        po9, po9_h = PO.replace("po-1", "po-9"), PO_H.replace("po-1", "po-9")
        store.obj(po9, "api:public.app_purchase_order", po9_h, "gold_etl_from_fm")
        store.ident(po9, "petra_po", "PO1000999", "PO1000999", "po_number", po9_h,
                    "row.po_number", "gold_etl_from_fm")
        store.conn.commit()
        plain = self.ok(tools(store, policy=whole), "plx.find", {"query": "PO 1000999"}, SALES)
        self.assertEqual(plain["status"], "found")
        found = self.ok(tools(store, policy=whole), "plx.find",
                        {"query": "PO 1000999", "identifier_kind": "bc_document_no"}, SALES)
        (gap,) = [g for g in found["gaps"] if g["reason"] == "no_match"]
        self.assertEqual(gap["state"], "unknown")
        self.assertIn("PurchaseOrder.po_number", gap["detail"])

    def test_a_carrier_out_of_the_readers_sources_or_degraded_was_not_searched(self):
        """SalesInvoice is bound only to BC. A reader
        granted the Portal API alone never searched it, so a BC document number no-match
        is unknown, typed or not; a degraded carrier was not searched either."""
        api_only = ot.ReadPolicy(tenant="plx", audiences={"api:*": {"sales"}})
        for extra in ({}, {"object_type": "SalesInvoice"}):
            result = self.ok(tools(policy=api_only), "plx.find",
                             {"query": "PSI 1000999", **extra}, SALES)
            (gap,) = [g for g in result["gaps"] if g["reason"] == "no_match"]
            self.assertEqual(gap["state"], "unknown", extra)
            self.assertIn("SalesInvoice.number", gap["detail"], extra)
        document = copy.deepcopy(DOMAIN)
        po = next(t for t in document["object_types"] if t["id"] == "PurchaseOrder")
        po["properties"][0].update(availability="degraded",
                                   availability_reason="Fixture: partly served.")
        degraded = ot.SchemaView.from_documents([document])
        result = self.ok(tools(policy=api_only, schema=degraded), "plx.find",
                         {"query": "PO 99999"}, SALES)
        (gap,) = [g for g in result["gaps"] if g["reason"] == "no_match"]
        self.assertEqual(gap["state"], "unknown")
        self.assertIn("PurchaseOrder.po_number", gap["detail"])
        # A typed no-match names the type it searched in its subject.
        typed = self.ok(tools(policy=api_only), "plx.find",
                        {"query": "PO 99999", "object_type": "PurchaseOrder"}, SALES)
        (gap,) = [g for g in typed["gaps"] if g["reason"] == "no_match"]
        self.assertEqual((gap["state"], gap["subject"]),
                         ("absent_in_source", "PurchaseOrder query:PO 99999"))

    def test_a_key_match_a_filter_excludes_is_never_absent(self):
        """Review f732d09 M3: the order exists and its key matches; a filter that
        excludes it says nothing about the source holding it."""
        whole = ot.ReadPolicy(tenant="plx", audiences={"api:*": {"sales"}})
        result = self.ok(tools(policy=whole), "plx.find", {
            "query": "SO-2099-0042", "object_type": "SalesOrder",
            "filters": [{"property": "ordered_quantity", "op": "gte",
                         "value": "999999999"}]}, SALES)
        self.assertEqual(result["status"], "not_found")
        states = {g["reason"]: g["state"] for g in result["gaps"]}
        self.assertNotIn("absent_in_source", states.values())
        self.assertEqual(states.get("excluded_by_filter"), "unknown")

    def test_filters_list_objects_of_one_type(self):
        result = self.ok(self.t, "plx.find", {"object_type": "SalesOrder", "filters": [
            {"property": "ordered_quantity", "op": "gte", "value": "1000"}]})
        self.assertEqual([c["object"]["object_id"] for c in result["candidates"]], [SO])
        none = self.ok(self.t, "plx.find", {"object_type": "SalesOrder", "filters": [
            {"property": "ordered_quantity", "op": "lt", "value": "1000"}]})
        self.assertEqual(none["status"], "not_found")

    def test_a_filter_only_no_match_is_absent_only_when_the_filtered_carrier_was_read(self):
        """A filter-only no-match is absent_in_source over a served property read in
        full; a degraded one (or one outside the reader's sources) was not, so unknown."""
        whole = ot.ReadPolicy(tenant="plx", audiences={"api:*": {"sales"}})
        asked = {"object_type": "SalesOrder", "filters": [
            {"property": "ordered_quantity", "op": "lt", "value": "1"}]}
        served = self.ok(tools(policy=whole), "plx.find", asked, SALES)
        (gap,) = [g for g in served["gaps"] if g["reason"] == "no_match"]
        self.assertEqual(gap["state"], "absent_in_source")
        document = copy.deepcopy(DOMAIN)
        order = next(t for t in document["object_types"] if t["id"] == "SalesOrder")
        next(p for p in order["properties"] if p["name"] == "ordered_quantity").update(
            availability="degraded", availability_reason="Fixture: partly served.")
        degraded = self.ok(tools(policy=whole, schema=ot.SchemaView.from_documents([document])),
                           "plx.find", asked, SALES)
        (gap,) = [g for g in degraded["gaps"] if g["reason"] == "no_match"]
        self.assertEqual(gap["state"], "unknown")
        self.assertIn("not read in full", gap["detail"])

    def test_not_served_type_is_an_actionable_error(self):
        result = self.t.call("plx.find", {"object_type": "Formulation", "filters": [
            {"property": "code", "op": "eq", "value": "F-1"}]}, FULL)
        self.assertContract("plx.find", result)
        self.assertEqual(result["error"]["code"], "not_served")

    def test_paging_keeps_ambiguous_pages_at_two_or_more_and_cursor_is_bound(self):
        first = self.ok(self.t, "plx.find", {"query": "PO100012", "limit": 1})
        self.assertEqual(first["status"], "ambiguous")
        self.assertGreaterEqual(len(first["candidates"]), 2)
        self.assertFalse(first["completeness"]["complete"])
        cursor = first["completeness"]["next_cursor"]
        second = self.ok(self.t, "plx.find", {"query": "PO100012", "limit": 1, "cursor": cursor})
        self.assertEqual(second["candidates"][-1]["rank"], 3)
        self.assertTrue(second["completeness"]["complete"])
        other = self.t.call("plx.find", {"query": "PO4821", "cursor": cursor}, FULL)
        self.assertEqual(other["error"]["code"], "invalid_cursor")

    def test_invalid_input_is_refused_by_the_contract(self):
        result = self.t.call("plx.find", {"query": "x", "bogus": 1}, FULL)
        self.assertContract("plx.find", result)
        self.assertEqual(result["error"]["code"], "invalid_input")

    def test_without_grammar_literal_identifiers_still_resolve(self):
        t = tools(grammar=None)
        result = self.ok(t, "plx.find", {"query": "psi2099001"})
        self.assertEqual(result["candidates"][0]["object"]["object_id"], INV)
        self.assertEqual(result["candidates"][0]["tier"], "lead")
        self.assertIn("grammar_unavailable", [g["reason"] for g in result["gaps"]])


class PermissionTests(ContractMixin, unittest.TestCase):
    QUERIES = ({"query": "PSI2099001"}, {"query": "PO100012"}, {"query": "SO-2099-0042"},
               {"query": "confirmation for blue"}, {"query": "PO 99999"},
               {"object_type": "SalesOrder", "filters": [{"property": "ordered_quantity",
                                                          "op": "present"}]})

    def test_denied_actor_sees_nothing_and_counts_nothing(self):
        full, empty = tools(), tools(build(skip={SO, FM, INV, PO, PO2, BCPO, MAIL, DOC}))
        for actor in (OUTSIDER, OTHER_TENANT):
            for arguments in self.QUERIES:
                denied = full.call("plx.find", arguments, actor)
                self.assertContract("plx.find", denied)
                self.assertEqual(denied["status"], "not_found")
                self.assertEqual(denied, empty.call("plx.find", arguments, actor))
                self.assertEqual(denied["withheld"],
                                 {"properties": None, "objects": None,
                                  "reason": "marking_and_audience"})

    def test_partial_grant_equals_a_store_without_the_denied_rows(self):
        # SALES has no BC grant: the invoice and the BC purchase order do not exist for it,
        # not even as a lower count, a shorter page or a different status.
        full, cut = tools(), tools(build(skip={INV, BCPO}))
        for arguments in self.QUERIES:
            self.assertEqual(without_set(full.call("plx.find", arguments, SALES)),
                             without_set(cut.call("plx.find", arguments, SALES)), arguments)
        result = full.call("plx.find", {"query": "SO-2099-0042"}, SALES)
        self.assertEqual(result["status"], "found")  # the invoice alias is not a rival

    def test_marked_value_is_not_searchable_without_the_marking(self):
        result = tools().call("plx.find", {"object_type": "SalesOrder", "filters": [
            {"property": "total_amount", "op": "present"}]}, SALES)
        self.assertEqual(result["status"], "not_found")
        found = tools().call("plx.find", {"object_type": "SalesOrder", "filters": [
            {"property": "total_amount", "op": "present"}]}, FULL)
        self.assertEqual(found["status"], "found")

    def test_audience_keys_are_read_once_per_store_change(self):
        """The store's audience keys (each call's scope) are kept until the store changes:
        a commit on another connection shows its new audience at the next call."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "store.sqlite"
            with closing(sqlite3.connect(path)) as writer:
                store_ddl.create(writer)
                insert = "INSERT INTO objects VALUES (?,?,?,?,?,?,?)"
                writer.execute(insert, ("PurchaseOrder:b:1", "PurchaseOrder", "b", "[1]",
                                        "portal_api:x", "2099-01-01T00:00:00Z", None))
                writer.commit()
                reader = ot.StoreReader.open(path)
                self.addCleanup(reader.conn.close)
                self.assertEqual(reader.audience_keys(), ["portal_api:x"])
                scans = []
                reader.conn.set_trace_callback(
                    lambda sql: scans.append(sql) if "DISTINCT audience_key" in sql else None)
                self.assertEqual(reader.audience_keys(), ["portal_api:x"])
                self.assertEqual(scans, [])
                writer.execute(insert, ("PurchaseOrder:b:2", "PurchaseOrder", "b", "[2]",
                                        "bc:y", "2099-01-01T00:00:00Z", None))
                writer.commit()
                self.assertEqual(reader.audience_keys(), ["bc:y", "portal_api:x"])
                self.assertEqual(len(scans), 1)

    def test_object_outside_the_audience_reads_like_a_missing_object(self):
        t = tools()
        denied = t.call("plx.object", {"object_id": INV}, SALES)
        missing = t.call("plx.object", {"object_id": "SalesInvoice:bc.sales_invoices:nope"},
                         SALES)
        self.assertContract("plx.object", denied)
        self.assertEqual(denied, missing)
        self.assertEqual(denied["error"]["code"], "object_not_found")

    def test_markings_trim_values_before_counting_and_links_to_hidden_objects_vanish(self):
        t = tools()
        result = self.ok(t, "plx.object", {"object_id": SO}, SALES)
        self.assertNotIn("total_amount", [v["property"] for v in result["values"]])
        self.assertEqual(result["withheld"], {"properties": 1, "objects": None,
                                              "reason": "marking"})
        self.assertNotIn("1250.50", json.dumps(result))
        self.assertEqual(result["linked_counts"], [])  # the invoice is BC, not granted
        full = self.ok(t, "plx.object", {"object_id": SO}, FULL)
        self.assertNotIn("withheld", full)
        self.assertEqual(full["linked_counts"],
                         [{"link_type": "SalesInvoice.invoices_order", "direction": "reverse",
                           "count": 1, "tiers": {"verified": 1}}])


class ObjectTests(ContractMixin, unittest.TestCase):
    def setUp(self):
        self.t = tools()

    def test_a_bc_record_carries_its_company_and_two_of_one_number_are_told_apart(self):
        """C-07 (live 2026-11-12: 1,751 distribution customers repeat manufacturing numbers):
        plx.object names a BC record's company from its lineage and handle by the pinned
        books; a lineage the handle's company disagrees with, an unpinned company or another
        source carries none (never guessed)."""
        store = build()
        made = {"m": ("fbd2ba74-f148-f111-b476-7ced8db443c4", "bc_manufacturing"),
                "d": ("ca41a27f-809d-f111-8072-6045bd5bf768", "bc_distribution"),
                "x": ("ca41a27f-809d-f111-8072-6045bd5bf768", "bc_manufacturing"),
                "u": ("00000000-0000-0000-0000-00000000000a", "bc_manufacturing")}
        for key, (company, lineage) in made.items():
            oid = f"Customer:bc.customers:c-{key}"
            handle = f"bc://production/{company}/customers/c-{key}@cap"
            store.obj(oid, f"bc:production:{lineage[3:]}:customers", handle, lineage)
            store.val(oid, "name", "text", "Delta Hospitality", handle, "row.displayName",
                      lineage)
        store.conn.commit()
        t = tools(store, policy=ot.ReadPolicy(tenant="plx", audiences={"bc:*": {"sales"}}))
        got = {key: self.ok(t, "plx.object", {"object_id": f"Customer:bc.customers:c-{key}"},
                            SALES)["object"].get("company") for key in made}
        self.assertEqual((got["m"]["book"], got["m"]["name"]), ("manufacturing", "My Company"))
        self.assertEqual((got["d"]["book"], got["d"]["name"]),
                         ("distribution", "PLX Distribution"))
        self.assertTrue(got["d"]["l1_handle"].startswith("bc://production/ca41a27f"))
        self.assertIsNone(got["x"])   # lineage and handle disagree
        self.assertIsNone(got["u"])   # a company the books do not pin
        self.assertIsNone(self.ok(tools(), "plx.object", {"object_id": SO}, FULL)["object"]
                          .get("company"))
        self.assertIsNone(ot.bc_company("bc_manufacturing", "api://x/1@c"))

    def test_a_zeroed_order_total_shows_its_derived_value_only_from_what_the_reader_reads(self):
        """C-01 (live 11-11: 73,472 of 75,189 Sage headers read 0 once invoiced): a sales
        order whose header total is 0 is shown the value its invoices (closed) or priced
        lines (open) derive, labelled derived and cited, beside the source copy; a reader
        who may not read an invoice gets no derived value, never a smaller one."""
        def zeroed(closed: bool) -> Store:
            store = build()
            store.conn.execute("UPDATE object_values SET value = '0' WHERE object_id = ? "
                               "AND property = 'total_amount'", (SO,))
            if closed:
                store.val(SO, "status", "text", "Closed", SO_V2, "row.status",
                          "gold_etl_from_fm", recorded="2099-01-05T00:00:00Z")
            return store
        store = zeroed(True)
        bill = "SalesInvoice:bc.sales_invoices:inv-9"
        bill_h = "bc://company_a/salesInvoices/inv-9@cap-9"
        store.obj(bill, "bc:company_a/salesInvoices", bill_h, "bc_company_a")
        store.val(bill, "subtotal", "money", "1100.25", bill_h, "row.totalAmountExcludingTax",
                  "bc_company_a", currency="CAD", markings='["finance"]')
        store.link("lnk-bills-9", "SalesInvoice.bills", bill, SO, "verified", "fk",
                   [bill_h, SO_V2])
        store.conn.commit()
        full = self.ok(tools(store), "plx.object", {"object_id": SO}, FULL)
        (got,) = full["derived"]
        self.assertEqual((got["property"], got["value"], got["currency"], got["derived_from"]),
                         ("order_value", "1100.25", "CAD", "invoices"))
        self.assertEqual([c["l1_handle"] for c in got["inputs"]], [bill_h])
        self.assertEqual(got["source_total"]["value"], "0")
        self.assertEqual(got["markings"], ["finance"])
        # the source copy stays as stored
        self.assertIn(("total_amount", "0"), [(v["property"], v["value"])
                                              for v in full["values"]])
        # finance held, the invoice's BC audience not: no derived value at all
        split = ot.ReadPolicy(tenant="plx", audiences={"api:*": {"sales", "finance_clerk"},
                                                       "bc:*": {"bc_only"}},
                              markings={"finance": {"finance_clerk"}})
        hidden = self.ok(tools(store, policy=split), "plx.object", {"object_id": SO}, FULL)
        self.assertNotIn("derived", hidden)
        self.assertNotIn("derived", self.ok(tools(store), "plx.object", {"object_id": SO},
                                            SALES))
        # an open order: its lines, each ordered quantity x unit price in its unit
        store = zeroed(False)
        for n, (qty, price) in enumerate((("3", "199.95"), ("3", "23.68"))):
            line = f"SalesOrderLine:portal.app_sales_order_line:z-{n}"
            line_h = f"api://public.app_sales_order_line/z-{n}@0000000000000001-7"
            store.obj(line, "api:public.app_sales_order_line", line_h, "gold_etl_from_fm")
            store.val(line, "ordered_quantity", "quantity", qty, line_h, "row.quantity",
                      "gold_etl_from_fm", unit="CSE", role="ordered")
            store.val(line, "unit_price", "money", price, line_h, "row.unit_price",
                      "gold_etl_from_fm", unit="CSE", currency="CAD", markings='["finance"]')
            store.link(f"lnk-z{n}", "SalesOrderLine.line_of", line, SO, "verified", "fk",
                       [line_h, SO_V2])
        # a Portal copy's own currency cells are its entry default (order_value): an order
        # no Sage copy or invoice holds is in its customer's Sage account's currency
        acct = "Customer:portal.sage_ar_customer:z"
        acct_h = "api://sage.ar_customer/z@0000000000000001-7"
        store.obj(acct, "api:sage.ar_customer", acct_h, "gold_etl_from_fm")
        store.val(acct, "currency", "text", "CAD", acct_h, "row.codecurn", "gold_etl_from_fm")
        store.link("lnk-ob-z", "SalesOrder.ordered_by", SO, acct, "verified", "fk",
                   [SO_V2, acct_h])
        store.conn.commit()
        (got,) = self.ok(tools(store), "plx.object", {"object_id": SO}, FULL)["derived"]
        self.assertEqual((got["value"], got["currency"], got["derived_from"],
                          len(got["inputs"])), ("670.89", "CAD", "order_lines", 4))

    def test_a_header_total_its_lines_contradict_is_said_with_both_figures_to_its_reader(self):
        """CC-NY-1 (live 11-14: 117 of 297 Portal app orders with a total disagree with
        their lines): plx.object states the disagreement as a gap with both figures and
        that neither is the order's value; Portal lines repeated by the import, counted
        once, that match say the header's total stands. A reader without finance, or who
        may not see a line, gets no figure and no check."""
        def order(amounts, descriptions, audience="api:public.app_sales_order_line"):
            store = build()
            store.val(SO, "subtotal", "money", "1250.50", SO_V2, "row.subtotal",
                      "gold_etl_from_fm", currency="CAD", markings='["finance"]',
                      recorded="2099-01-05T00:00:00Z")
            for n, (amount, words) in enumerate(zip(amounts, descriptions)):
                line = f"SalesOrderLine:portal.app_sales_order_line:c-{n}"
                line_h = f"api://public.app_sales_order_line/c-{n}@0000000000000001-7"
                store.obj(line, audience, line_h, "gold_etl_from_fm")
                store.val(line, "line_total", "money", amount, line_h, "row.total_price",
                          "gold_etl_from_fm", currency="CAD", markings='["finance"]')
                store.val(line, "description", "text", words, line_h, "row.description",
                          "gold_etl_from_fm")
                store.link(f"lnk-c{n}", "SalesOrderLine.line_of", line, SO, "verified", "fk",
                           [line_h, SO_V2])
            sage_customer(store)
            store.conn.commit()
            return store

        def checks(result):
            return [g for g in result["gaps"] if g["reason"].startswith("order_")]
        store = order(["1000.00", "1556.61"], ["Lid", "Jar"])
        full = self.ok(tools(store), "plx.object", {"object_id": SO}, FULL)
        (gap,) = checks(full)
        self.assertEqual((gap["reason"], gap["subject"]),
                         ("order_total_disagrees_with_lines", f"{SO}.total_amount"))
        self.assertIn("1,250.50 CAD", gap["detail"])
        self.assertIn("2,556.61 CAD", gap["detail"])
        self.assertTrue(gap["detail"].startswith("No order value is given"))
        self.assertNotIn("derived", full)
        # the source copy stays, as stored
        self.assertIn(("total_amount", "1250.50"),
                      [(v["property"], v["value"]) for v in full["values"]])
        sales = self.ok(tools(store), "plx.object", {"object_id": SO}, SALES)
        self.assertEqual(checks(sales), [])
        self.assertNotIn("2556.61", json.dumps(sales))
        self.assertNotIn("2,556.61", json.dumps(sales))
        # finance held, the lines' audience not: the header unchecked, nothing about lines
        store = order(["1000.00", "1556.61"], ["Lid", "Jar"], audience="bc:company_a/lines")
        self.assertEqual(len(checks(self.ok(tools(store), "plx.object", {"object_id": SO},
                                            FULL))), 1)
        split = ot.ReadPolicy(tenant="plx", audiences={"api:*": {"sales", "finance_clerk"},
                                                       "bc:*": {"bc_only"}},
                              markings={"finance": {"finance_clerk"}})
        hidden = self.ok(tools(store, policy=split), "plx.object", {"object_id": SO}, FULL)
        self.assertEqual(checks(hidden), [])
        self.assertNotIn("2,556.61", json.dumps(hidden))
        self.assertIn(("total_amount", "1250.50"),
                      [(v["property"], v["value"]) for v in hidden["values"]])
        # three copies of one 1250.50 line: the header's total stands, the repeats said
        store = order(["1250.50"] * 3, ["Lid"] * 3)
        (gap,) = checks(self.ok(tools(store), "plx.object", {"object_id": SO}, FULL))
        self.assertEqual(gap["reason"], "order_lines_repeated")
        self.assertIn("2 of them repeat another line exactly", gap["detail"])
        # lines that add up to the header: no gap
        store = order(["1000.25", "250.25"], ["Lid", "Jar"])
        self.assertEqual(checks(self.ok(tools(store), "plx.object", {"object_id": SO}, FULL)),
                         [])

    def test_a_header_holding_the_value_still_to_ship_gives_the_lines_value(self):
        """CC-NY-1 (host mirror 11-14: 221 of 228 non-zero Sage headers that differ from
        their lines' ordered value equal the value still to ship): plx.object values the
        open order from its lines, says the header's total is what is still to ship, and
        never states that figure as the order's value. A reader without finance sees
        neither; a line whose quantity still to ship is unreadable leaves no value."""
        def order(left=("4", "0"), outstanding_marks='[]'):
            store = build()
            store.val(SO, "subtotal", "money", "1250.50", SO_V2, "row.subtotal",
                      "gold_etl_from_fm", currency="CAD", markings='["finance"]',
                      recorded="2099-01-05T00:00:00Z")
            # ordered 10 x 200 less 10% + 5 x 50 = 2050; still to ship 4 x 180 + 0 = 720
            for n, (qty, price, disc, rest) in enumerate(
                    (("10", "200", "10", left[0]), ("5", "50", "0", left[1]))):
                line = f"SalesOrderLine:portal.sage_oe_order_detail:s-{n}"
                line_h = f"api://sage.oe_order_detail/s-{n}@0000000000000001-7"
                store.obj(line, "api:sage.oe_order_detail", line_h, "sage_bronze")
                store.val(line, "ordered_quantity", "quantity", qty, line_h, "row.origqty",
                          "sage_bronze", unit="EA", role="ordered")
                store.val(line, "unit_price", "money", price, line_h, "row.unitprice",
                          "sage_bronze", unit="EA", currency="CAD",
                          markings='["finance"]')
                store.val(line, "line_discount_percent", "decimal", disc, line_h,
                          "row.discper", "sage_bronze", markings='["finance"]')
                if rest is not None:
                    store.val(line, "outstanding_quantity", "decimal", rest, line_h,
                              "row.qtyordered", "sage_bronze",
                              markings=outstanding_marks)
                store.link(f"lnk-s{n}", "SalesOrderLine.line_of", line, SO, "verified",
                           "fk", [line_h, SO_V2])
            sage_customer(store)
            store.conn.commit()
            return store

        def checks(result):
            return [g for g in result["gaps"] if g["reason"].startswith("order_")]
        store = order(left=("4", "0"))
        store.conn.execute("UPDATE object_values SET value = '720.00' WHERE object_id = ? "
                           "AND property IN ('subtotal', 'total_amount')", (SO,))
        store.conn.commit()
        full = self.ok(tools(store), "plx.object", {"object_id": SO}, FULL)
        (gap,) = checks(full)
        self.assertEqual((gap["reason"], gap["subject"]),
                         ("order_total_is_value_still_to_ship", f"{SO}.total_amount"))
        self.assertTrue(gap["detail"].startswith(
            "The order's value is what its item lines ordered, 2,050.00 CAD."), gap["detail"])
        self.assertIn("still to ship", gap["detail"])
        self.assertIn("720.00 CAD", gap["detail"])
        (got,) = full["derived"]
        self.assertEqual((got["value"], got["derived_from"], got["source_total"]["value"]),
                         ("2050.0", "order_lines", "720.00"))
        # no finance: no figure, no check, no derived value
        sales = self.ok(tools(store), "plx.object", {"object_id": SO}, SALES)
        self.assertEqual(checks(sales), [])
        self.assertNotIn("derived", sales)
        self.assertNotIn("2050", json.dumps(sales))
        # the quantity still to ship hidden from the reader: the header disagrees, no value
        store = order(left=("4", "0"), outstanding_marks='["l5"]')
        store.conn.execute("UPDATE object_values SET value = '720.00' WHERE object_id = ? "
                           "AND property IN ('subtotal', 'total_amount')", (SO,))
        store.conn.commit()
        hidden = self.ok(tools(store), "plx.object", {"object_id": SO}, FULL)
        self.assertEqual([g["reason"] for g in checks(hidden)],
                         ["order_total_disagrees_with_lines"])
        self.assertNotIn("derived", hidden)
        self.assertNotIn("720.00 CAD is what", json.dumps(hidden))
        # a header matching neither the ordered nor the remaining value: no value
        store = order(left=("4", "0"))
        store.conn.execute("UPDATE object_values SET value = '999.00' WHERE object_id = ? "
                           "AND property IN ('subtotal', 'total_amount')", (SO,))
        store.conn.commit()
        self.assertEqual([g["reason"] for g in checks(self.ok(
            tools(store), "plx.object", {"object_id": SO}, FULL))],
            ["order_total_disagrees_with_lines"])

    def test_what_the_linked_records_link_to_is_counted_one_link_further(self):
        """plx.object counts what the records linked to it link to in turn (an invoice of
        the order, and the purchase order that invoice names), firm links only and only
        where the reader may read both ends: never through a mention."""
        store = build()
        store.link("lnk-inv-po", "SalesInvoice.names_po", INV, PO, "verified", "fk",
                   [INV_H, PO_H])
        store.link("lnk-inv-mail", "Email.mentions_sales_invoice", MAIL, INV, "lead",
                   "mention", [MAIL_H])
        store.conn.commit()
        t = tools(store)
        full = self.ok(t, "plx.object", {"object_id": SO}, FULL)
        self.assertEqual(full["linked_beyond"], [
            {"via": "SalesInvoice.invoices_order", "link_type": "SalesInvoice.names_po",
             "direction": "forward", "count": 1}])
        # the invoice is a BC record this reader is not granted: nothing beyond it
        self.assertNotIn("linked_beyond", self.ok(t, "plx.object", {"object_id": SO}, SALES))

    def test_the_links_of_many_records_are_read_at_once_as_each_reads_them(self):
        """``links_of_many`` gives each record exactly its ``links_of`` links (the hop
        columns), in order (a link between two of them is each one's, a link to itself
        once), for 1, 10 and 60 records in one statement; inside ``snapshot_reads`` a record
        read before (by either) is not read again."""
        store = build()
        kids = [f"SalesOrderLine:portal.app_sales_order_line:l-{n}" for n in range(60)]
        for n, kid in enumerate(kids):
            store.obj(kid, "api:public.app_sales_order_line",
                      f"api://public.app_sales_order_line/l-{n}@0000000000000001-9",
                      "gold_etl_from_fm")
            store.link(f"lnk-l{n}-so", "SalesOrderLine.line_of", kid, SO, "verified", "fk",
                       [SO_V1])
            store.link(f"lnk-l{n}-po", "SalesOrderLine.supplied_by", kid, PO, "verified",
                       "fk", [PO_H])
            if n:
                store.link(f"lnk-l{n}-prev", "SalesOrderLine.follows", kid, kids[n - 1],
                           "verified", "fk", [SO_V1])
        store.conn.commit()
        reader = ot.StoreReader(store.conn)
        statements: list[str] = []
        store.conn.set_trace_callback(statements.append)
        for size in (1, 10, 60):
            wanted = [*kids[:size], kids[0]]   # one named twice: read once
            statements.clear()
            got = reader.links_of_many(wanted)
            self.assertEqual(len([q for q in statements if "FROM links" in q]), 1, size)
            self.assertEqual(list(got), kids[:size])
            for kid in kids[:size]:
                self.assertEqual([{c: r[c] for c in reader.HOP_COLUMNS} for r in got[kid]],
                                 [{c: r[c] for c in reader.HOP_COLUMNS}
                                  for r in reader.links_of(kid)], kid)
                self.assertTrue(got[kid])
        with ontology_tools_policy.snapshot_reads():
            reader.links_of(kids[0])
            statements.clear()
            self.assertEqual(len(reader.links_of_many(kids[:2])[kids[1]]),
                             len(reader.links_of(kids[1])))
            self.assertIn(json.dumps([kids[1]]), " ".join(statements))   # only the new one
            statements.clear()
            reader.links_of_many(kids[:2])
            self.assertEqual(statements, [])
        store.conn.set_trace_callback(None)

    def test_per_source_values_with_lineage_citations_and_envelopes(self):
        result = self.ok(self.t, "plx.object", {"object_id": SO, "response_format": "detailed"})
        values = {v["property"]: v for v in result["values"]}
        self.assertEqual(values["total_amount"]["value"], "1250.50")
        self.assertEqual(values["total_amount"]["currency"], "CAD")
        self.assertEqual(values["total_amount"]["markings"], ["finance"])
        self.assertEqual(values["ordered_quantity"]["quantity_role"], "ordered")
        text = values["customer_po"]
        # REC-07: a po_reference value that is not PO-like (a person's name) is withheld,
        # its citation kept.
        self.assertEqual(text["value"], {"untrusted_text": "",
                                         "origin": {"citation": SO_V2,
                                                    "field_path": "row.po_reference"},
                                         "withheld": "not_po_like"})
        self.assertNotIn("Jane", json.dumps(result))
        self.assertEqual(text["citation"]["lineage"], "gold_etl_from_fm")
        self.assertEqual(text["authority_rank"], 1)
        for value in result["values"]:
            self.assertEqual(value["citation"]["l1_handle"], SO_V2)
            self.assertRegex(value["citation"]["field_path"], r"^row\.")

    def test_values_cite_handles_claim_checks_accept(self):
        from operating import claim_checks
        from operating import claim_checks_grammar
        from operating.case_runtime import SUPPORTED_SCHEMES
        result = self.ok(self.t, "plx.object", {"object_id": SO})
        for value in result["values"]:
            self.assertTrue(value["citation"]["l1_handle"].startswith(SUPPORTED_SCHEMES))
            self.assertTrue(claim_checks_grammar._FIELD.match(value["citation"]["field_path"]))

    def test_conflict_with_identity_peer_is_reported_never_resolved(self):
        result = self.ok(self.t, "plx.object", {"object_id": SO})
        (conflict,) = result["conflicts"]
        self.assertEqual((conflict["kind"], conflict["subject"]),
                         ("value_disagreement", "SalesOrder.customer_po"))
        texts = sorted((v["value"]["untrusted_text"], v["value"].get("withheld"))
                       for v in conflict["values"])
        # The po_reference side is withheld (REC-07); the disagreement is still reported.
        self.assertEqual(texts, [("", "not_po_like"), ("PO 7781", None)])
        self.assertNotIn("Jane", json.dumps(result))
        # Which side is trusted, by which rule and why: every value stays listed.
        resolution = conflict["resolution"]
        self.assertIn(resolution["rule"], ("system_of_record", "newest", "undecided"))
        self.assertTrue(set(resolution["trusted"]) <= set(range(len(conflict["values"]))))
        self.assertEqual(len(resolution["as_of"]), len(conflict["values"]))
        self.assertNotIn("PO 7781", resolution["note"])
        (edge,) = result["identity"]
        self.assertEqual((edge["from"], edge["to"], edge["tier"]), (SO, FM, "verified"))
        self.assertNotIn("citations", edge["reason"][0])  # concise
        detailed = self.ok(self.t, "plx.object", {"object_id": SO, "response_format": "detailed"})
        self.assertIn("citations", detailed["identity"][0]["reason"][0])
        self.assertIn("citations", detailed["identity"][0]["reason"][1])
        # A citation of a value the reader may not read is not echoed by the link.
        sales = self.ok(self.t, "plx.object", {"object_id": SO, "response_format": "detailed"},
                        SALES)
        reason = sales["identity"][0]["reason"]
        self.assertIn("citations", reason[0])
        self.assertNotIn("citations", reason[1])
        self.assertNotIn("row.total_amount", json.dumps(sales))

    def test_object_names_its_twins_with_their_tier_to_the_readers_who_see_them(self):
        """11-07 dev 0047: a name check read the billed record, whose name lacked the word
        asked about, and missed its copy in another system that held it over a lead link.
        plx.object lists each identity twin with its type, display and tier (a lead stays
        a lead); a twin under a marking the reader does not hold is never named."""
        store = build()
        lead = "SalesOrder:fm.order_entry:9002"
        store.obj(lead, "api:public.order_entry", FM_H, "fm_bronze", markings='["finance"]')
        store.link("lnk-same-2", "SalesOrder.same_record_as", SO, lead, "lead",
                   "same_record", [SO_V2, FM_H])
        t = tools(store)
        twins = self.ok(t, "plx.object", {"object_id": SO})["twins"]
        self.assertEqual([(w["object_id"], w["object_type"], w["link_type"], w["tier"])
                          for w in twins],
                         [(FM, "SalesOrder", "SalesOrder.same_record_as", "verified"),
                          (lead, "SalesOrder", "SalesOrder.same_record_as", "lead")])
        self.assertTrue(all("display" in w for w in twins))
        seen = self.ok(t, "plx.object", {"object_id": SO}, SALES)
        self.assertNotIn(lead, json.dumps(seen))
        self.assertEqual([w["object_id"] for w in seen.get("twins", [])], [FM])
        alone = self.ok(tools(build(skip={FM})), "plx.object", {"object_id": SO})
        self.assertNotIn("twins", alone)

    def test_dropped_bc_versions_surface_a_gap_not_fewer_versions_silently(self):
        store = build()
        binding = SO.split(":")[1]
        store.conn.execute("INSERT INTO store_meta VALUES ('build_report', ?)", (json.dumps(
            {"gaps": [{"code": "bc_company_unknown", "where": binding, "count": 3,
                       "samples": ["bc:x"]}]}),))
        t = tools(store)
        result = self.ok(t, "plx.object", {"object_id": SO})
        (gap,) = [g for g in result["gaps"]
                  if g["reason"] == "versions_dropped_bc_company_unknown"]
        self.assertEqual((gap["state"], gap["subject"]), ("unknown", SO))
        self.assertNotIn("3", gap["detail"])  # no count
        clean = self.ok(self.t, "plx.object", {"object_id": SO})
        self.assertFalse([g for g in clean["gaps"]
                          if g["reason"] == "versions_dropped_bc_company_unknown"])

    def test_as_known_at_reads_the_version_known_then(self):
        result = self.ok(self.t, "plx.object", {"object_id": SO, "as_known_at": "2099-01-03"})
        values = {v["property"]: v for v in result["values"]}
        # The old version's po_reference ("old reference", not PO-like) is withheld; its
        # citation names the version known then.
        self.assertEqual(values["customer_po"]["value"],
                         {"untrusted_text": "", "withheld": "not_po_like",
                          "origin": {"citation": SO_V1, "field_path": "row.po_reference"}})
        self.assertNotIn("old reference", json.dumps(result))
        self.assertEqual(values["order_number"]["citation"]["l1_handle"], SO_V1)
        self.assertEqual(result["meta"]["as_known_at"], "2099-01-03T23:59:59.999Z")
        early = self.t.call("plx.object", {"object_id": DOC, "as_known_at": "2099-01-03"}, FULL)
        self.assertEqual(early["error"]["code"], "object_not_found")

    def test_gaps_name_not_served_missing_and_unvalued_properties(self):
        result = self.ok(self.t, "plx.object", {"object_id": SO})
        reasons = {(g["reason"], g["subject"]) for g in result["gaps"]}
        self.assertIn(("not_served", "SalesOrder.promised_date"), reasons)
        doc = self.ok(self.t, "plx.object", {"object_id": DOC})
        self.assertIn("missing_from_source", [g["reason"] for g in doc["gaps"]])
        asked = self.ok(self.t, "plx.object", {"object_id": INV, "properties": ["amount"]})
        # No stored read of a property never reads as absent in the source.
        self.assertIn(("unknown", "no_value", "SalesInvoice.amount"),
                      {(g["state"], g["reason"], g["subject"]) for g in asked["gaps"]})

    def test_freshness_and_stale_source_become_gaps(self):
        store = build()
        store.conn.execute("UPDATE store_meta SET value = ? WHERE key = 'freshness'",
                           (json.dumps({"portal_api": {"captured_at": "2099-01-01T00:00:00Z",
                                                       "completeness": "partial",
                                                       "stale": True}}),))
        result = self.ok(tools(store), "plx.object", {"object_id": SO})
        self.assertEqual(result["meta"]["freshness"][0]["source"], "portal_api")
        self.assertIn(("stale", "stale_source"),
                      {(g["state"], g["reason"]) for g in result["gaps"]})

    def test_a_capture_older_than_the_hosts_bound_is_stale_once_with_its_age(self):
        # Decision 2026-10-27: a projected source is judged by the host's
        # capture bound (its ingest cadence); past it, one stale_source with its age.
        store = build()

        def answer(captured_at, bounds, **entry):
            store.conn.execute("UPDATE store_meta SET value = ? WHERE key = 'freshness'", (
                json.dumps([{"source": "portal_api", "captured_at": captured_at,
                             "completeness": "complete", "stale": False, **entry}]),))
            result = self.ok(tools(store, freshness_bounds=bounds), "plx.object",
                             {"object_id": SO})
            (fresh,) = [f for f in result["meta"]["freshness"] if f["source"] == "portal_api"]
            return fresh, [(g["reason"], g["subject"], g["detail"]) for g in result["gaps"]
                           if g["state"] == "stale"]

        old = "2099-02-01T09:30:00Z"   # 9000 s before NOW
        fresh, stale = answer(old, {"portal_api": 3480})
        label = ("host captures as of 2099-02-01T09:30:00Z, 9000 s old, past this host's "
                 "capture bound of 3480 s")
        self.assertEqual((fresh["stale"], fresh["label"]), (True, label))
        self.assertEqual(stale, [("stale_source", "portal_api", label)])
        # Within the bound, and with no bound configured, the capture is not stale.
        for bounds in ({"portal_api": 9001}, {}, {"graph_mail": 60}):
            fresh, stale = answer(old, bounds)
            self.assertEqual((fresh["stale"], "label" in fresh, stale), (False, False, []))
        # A copy served while the live source was out keeps its own label.
        outage = ("source-mirror captures as of 2099-02-01T09:30:00Z, live source "
                  "unavailable (500, internal)")
        fresh, stale = answer(old, {"portal_api": 60}, stale=True, label=outage,
                              served_from="persisted_capture")
        self.assertEqual(stale, [("stale_source", "portal_api", outage)])

    def test_a_find_over_many_copied_units_keeps_whole_labels_within_the_contract(self):
        # Live defect (v6 runs): six host-capture labels joined and cut at 599 chars broke
        # the "host captures as of" label bound, so every free-text plx.find erred with
        # contract_violation. The joined label now holds whole labels, then "+N more".
        from integrations.mirror_capture import capture_label, stale_label
        from ontology.resolve import Resolution, scope_entry

        pattern = CONTRACTS["$defs"]["freshness"]["properties"]["label"]["pattern"]
        tail = int(re.search(r"\{1,(\d+)\}\$$", pattern).group(1))

        def realistic(i):   # the longest each real label form gets
            at = f"2026-10-26T23:35:{i % 60:02d}.380798Z"
            return (capture_label(at, 10 ** 9 + i, 10 ** 9) if i % 2 else
                    stale_label(at, None, f"{i:02d}" + "x" * 62))

        def maximal(i):      # the longest label the contract's pattern accepts
            prefix = "host captures as of " if i % 2 else "source-mirror captures as of "
            return prefix + f"{i:02d}" + "y" * (tail - 2)

        class Copies:
            def __init__(self, labels):
                self.labels = labels

            def resolve(self, *args, **kwargs):
                units = {f"public.rel_{i:02d}": scope_entry(
                    f"public.rel_{i:02d}", "cached_mirror" if i % 2 else "persisted_capture",
                    f"2026-10-26T23:35:{i % 60:02d}Z", label=label, http_status=None,
                    error_code="source_unavailable") for i, label in enumerate(self.labels)}
                return Resolution(None, {}, 0, [], ("portal_api",), 1,
                                  scope_freshness={"portal_api": units})

        # 60 realistic units: the cardinality probe (32 listed units of maximal labels
        # pass the response bound and fail closed as result_too_large instead).
        for form, counts in ((realistic, [*range(1, 13), 60]), (maximal, range(1, 13))):
            for count in counts:
                labels = [form(i) for i in range(count)]
                self.assertTrue(all(re.search(pattern, label) for label in labels))
                result = self.ok(tools(sources=Copies(labels)), "plx.find",
                                 {"query": "PO999999"})
                (fresh,) = [f for f in result["meta"]["freshness"]
                            if f["source"] == "portal_api"]
                parts = fresh["label"].split("; ")
                more = re.fullmatch(r"\+(\d+) more", parts[-1])
                shown = parts[:-1] if more else parts
                left = int(more.group(1)) if more else 0
                # Whole labels only, in order, and the count names every one left out.
                self.assertEqual(shown, sorted(labels)[:len(shown)], (form, count))
                if form is realistic or count == 1:
                    self.assertEqual(len(shown) + left, count, (form, count))
                    self.assertTrue(len(shown) == count or more, (form, count))
                else:   # no room for a count beside one maximal label: the first, whole
                    self.assertEqual((shown, left), (sorted(labels)[:1], 0))
                # The full detail stays structured: every unit's whole label (up to the
                # contract's 32 listed units).
                listed = {u["relation"]: u.get("label") for u in fresh["relations"]}
                self.assertEqual(len(listed), min(count, 32))
                for relation, label in listed.items():
                    self.assertEqual(label, labels[int(relation.rsplit("_", 1)[1])])
                self.assertIn(("stale", "stale_source", "portal_api", fresh["label"]),
                              {(g["state"], g["reason"], g["subject"], g.get("detail"))
                               for g in result["gaps"]})

    def test_a_relation_the_live_source_refuses_is_inaccessible_although_a_copy_is_held(self):
        # The source no longer serves a relation the mirror still holds rows of: the copy
        # is stale, and the relation itself is inaccessible now (a refusal, not an
        # outage); a held copy kept for an outage is only stale.
        store = build()

        def gaps(code):
            store.conn.execute("UPDATE store_meta SET value = ? WHERE key = 'freshness'", (
                json.dumps([{"source": "portal_api", "captured_at": "2099-01-01T00:00:00Z",
                             "completeness": "complete", "stale": True,
                             "served_from": "cached_mirror",
                             "relations": [{"relation": "public.order_entry",
                                            "served_from": "cached_mirror",
                                            "captured_at": "2099-01-01T00:00:00Z",
                                            "http_status": None, "error_code": code}]}]),))
            result = self.ok(tools(store), "plx.object", {"object_id": SO})
            return {(g["state"], g["reason"], g["subject"]) for g in result["gaps"]
                    if g["subject"] in ("portal_api", "public.order_entry")}

        self.assertEqual(gaps("relation_unavailable"), {
            ("stale", "stale_source", "portal_api"),
            ("inaccessible", "relation_unavailable", "public.order_entry")})
        self.assertEqual(gaps("source_unavailable"),
                         {("stale", "stale_source", "portal_api")})

    def test_large_object_is_cut_to_48kb_and_says_so(self):
        store = build()
        for index in range(300):
            store.val(SO, f"note_{index:03d}", "text", "x" * 900, SO_V2, f"row.note_{index}",
                      "gold_etl_from_fm", recorded="2099-01-05T00:00:00Z")
        result = self.ok(tools(store), "plx.object", {"object_id": SO})
        self.assertTrue(result["completeness"]["truncated"])
        self.assertEqual(result["completeness"]["reason"], "result_size")
        self.assertEqual(result["completeness"]["total"], 305)  # 5 fixture values + 300
        self.assertGreater(result["completeness"]["returned"], 10)

    def test_long_source_text_is_enveloped_and_truncated(self):
        store = build()
        store.val(MAIL, "body", "text", "y" * 30000, MAIL_H, "row.body", "mail")
        result = self.ok(tools(store), "plx.object", {"object_id": MAIL})
        body = [v for v in result["values"] if v["property"] == "body"][0]["value"]
        self.assertTrue(body["truncated"])
        self.assertEqual(len(body["untrusted_text"]), CONTRACTS["limits"]["max_untrusted_text_chars"])

    def test_malformed_store_value_is_withheld_with_a_gap(self):
        store = build()
        store.val(SO, "weird_amount", "decimal", "1,250.5", SO_V2, "row.weird",
                  "gold_etl_from_fm", recorded="2099-01-05T00:00:00Z")
        result = self.ok(tools(store), "plx.object", {"object_id": SO})
        self.assertNotIn("weird_amount", [v["property"] for v in result["values"]])
        self.assertIn(("unparseable_value", "SalesOrder.weird_amount"),
                      {(g["reason"], g["subject"]) for g in result["gaps"]})


class ReviewL81Tests(ContractMixin, unittest.TestCase):
    """Regressions for deep review l8-1 (each reproduced the defect before the fix)."""

    def _mails(self, store, count, *, markings="[]", prefix="h", subject="blue widgets"):
        handles = []
        for index in range(count):
            oid = f"MailMessage:mail.po_inbox:{prefix}{index}"
            handle = f"graph-mail://mbx-1/{prefix}{index}@ck"
            store.obj(oid, "mail:po-inbox@example.test", handle, "mail", markings=markings)
            store.val(oid, "subject", "text", f"{subject} {prefix}{index}", handle, "row.subject",
                      "mail", markings=markings)
            handles.append(handle)
        return handles

    def test_hidden_rows_never_fill_the_text_scan_cap(self):
        def store(hidden):
            s = build()
            self._mails(s, 1, prefix="zz", subject="more blue widgets")
            if hidden == "marked":
                self._mails(s, 450, markings='["finance"]')
            elif hidden == "item_acl":
                return s, self._mails(s, 450)
            return s, []

        clean = tools(store(None)[0]).call("plx.find", {"query": "blue widgets"}, SALES)
        self.assertEqual(clean["status"], "ambiguous")
        self.assertEqual({c["object"]["object_id"] for c in clean["candidates"]},
                         {MAIL, "MailMessage:mail.po_inbox:zz0"})
        marked = tools(store("marked")[0]).call("plx.find", {"query": "blue widgets"}, SALES)
        self.assertContract("plx.find", marked)
        self.assertEqual(without_set(marked), without_set(clean))
        acl_store, denied = store("item_acl")
        gated = tools(acl_store, item_gate=gate_denying(*denied)).call(
            "plx.find", {"query": "blue widgets"}, SALES)
        self.assertEqual(without_set(gated), without_set(clean))

    def test_a_capped_text_scan_reports_no_exact_total(self):
        s = build()
        self._mails(s, 3, prefix="v")
        original = ot.TEXT_SCAN_CAP
        ot.TEXT_SCAN_CAP = 2
        try:
            result = self.ok(tools(s), "plx.find", {"query": "blue widgets", "limit": 1})
        finally:
            ot.TEXT_SCAN_CAP = original
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual(result["completeness"]["total"], None)
        self.assertEqual(result["completeness"]["reason"], "scan_cap")
        self.assertTrue(result["completeness"]["truncated"])
        self.assertIn("scan_cap", [g["reason"] for g in result["gaps"]])

    def test_records_named_by_the_query_are_read_first_and_said_whole_before_a_cap(self):
        # dev F29-0049 on main-d98492: "Pet Alliance" listed mail attachments first and
        # stopped at the cap with no word on whether the customer named so was read.
        def found(cap, named=3, marked=1):
            s = build()
            self._mails(s, 6, prefix="n", subject="more acme sprockets")   # words, no name
            self._mails(s, named, prefix="v", subject="Acme Sprockets")      # named
            self._mails(s, marked, prefix="s", subject="ACME SPROCKETS", markings='["finance"]')
            original = ot.TEXT_SCAN_CAP
            ot.TEXT_SCAN_CAP = cap
            try:
                return tools(s).call("plx.find", {"query": "acme  sprockets", "limit": 10},
                                     SALES)
            finally:
                ot.TEXT_SCAN_CAP = original

        for named in (1, 3):
            cut = found(named + 1, named)
            self.assertContract("plx.find", cut)
            ids = [c["object"]["object_id"] for c in cut["candidates"]]
            self.assertEqual(ids[:named], [f"MailMessage:mail.po_inbox:v{at}"
                                           for at in range(named)])
            self.assertNotIn("MailMessage:mail.po_inbox:s0", ids)   # marked: never read
            # never complete: the cap still cut the words' other records
            self.assertEqual((cut["completeness"]["total"], cut["completeness"]["reason"],
                              cut["completeness"]["complete"]), (None, "scan_cap", False))
            caps = [g for g in cut["gaps"] if g["reason"] == "scan_cap"]
            self.assertEqual(len(caps), 1)
            self.assertIn(f"begins with these words ({named})", str(caps[0]))
        # The cap falls inside the named records: nothing is said of them as whole.
        inside = found(2, 3)
        caps = [g for g in inside["gaps"] if g["reason"] == "scan_cap"]
        self.assertEqual(len(caps), 1)
        self.assertNotIn("begins with these words", str(caps[0]))
        # Under the cap nothing is cut and every record is listed, the named first.
        whole = found(50)
        self.assertEqual((whole["completeness"]["total"], whole["completeness"]["complete"]),
                         (9, True))
        self.assertEqual([c["object"]["object_id"] for c in whole["candidates"]][:3],
                         [f"MailMessage:mail.po_inbox:v{at}" for at in range(3)])
        self.assertNotIn("scan_cap", [g["reason"] for g in whole["gaps"]])

    def test_text_passes_narrowed_by_layout_return_what_the_word_scan_returns(self):
        # Cold "SO 470" took 20-25 s: each display pass read every value row holding a
        # common number before testing its property. Narrowed (layout test, layout-index
        # candidates read in chunks), each pass returns the same rows, order and cap.
        def run(narrow_rows, chunk, cap, gated, window=80000, factor=8):
            s = build()
            self._mails(s, 6, prefix="n", subject="more acme sprockets")
            self._mails(s, 3, prefix="v", subject="Acme Sprockets")
            self._mails(s, 2, prefix="s", subject="ACME SPROCKETS", markings='["finance"]')
            denied = self._mails(s, 2, prefix="d", subject="acme sprockets denied")
            s.obj("MailMessage:mail.po_inbox:x1", "mail:po-inbox@example.test",
                  "graph-mail://mbx-1/x1@ck", "mail")
            s.val("MailMessage:mail.po_inbox:x1", "notes", "text", "acme sprockets noted",
                  "graph-mail://mbx-1/x1@ck", "row.notes", "mail")
            saved = (ot.TEXT_LAYOUT_NARROW_ROWS, ot.TEXT_LAYOUT_CHUNK, ot.TEXT_SCAN_CAP,
                     ot.TEXT_LAYOUT_WINDOW_MAX, ot.TEXT_LAYOUT_RANGE_FACTOR)
            (ot.TEXT_LAYOUT_NARROW_ROWS, ot.TEXT_LAYOUT_CHUNK, ot.TEXT_SCAN_CAP,
             ot.TEXT_LAYOUT_WINDOW_MAX, ot.TEXT_LAYOUT_RANGE_FACTOR) = (
                narrow_rows or 1, chunk, cap, window, factor)
            narrowed = []
            plain = ot.StoreReader._layout_candidates

            def spy(reader, *args):
                found = None if narrow_rows is None else plain(reader, *args)
                narrowed.append(found is not None)
                return found
            ot.StoreReader._layout_candidates = spy
            try:
                found = tools(s, item_gate=gate_denying(*denied) if gated else None).call(
                    "plx.find", {"query": "acme sprockets", "limit": 20}, SALES)
            finally:
                ot.StoreReader._layout_candidates = plain
                (ot.TEXT_LAYOUT_NARROW_ROWS, ot.TEXT_LAYOUT_CHUNK, ot.TEXT_SCAN_CAP,
                 ot.TEXT_LAYOUT_WINDOW_MAX, ot.TEXT_LAYOUT_RANGE_FACTOR) = saved
            self.assertContract("plx.find", found)
            return without_set(found), any(narrowed)

        for cap in (2, 4, 50):
            for gated in (False, True):
                scanned, used = run(None, 2000, cap, gated)   # the plain word scan
                self.assertFalse(used)
                for chunk in (1, 3, 2000):
                    narrowed, used = run(0, chunk, cap, gated)
                    self.assertTrue(used)
                    self.assertEqual(narrowed, scanned, (cap, gated, chunk))
                # read lazily in windows of word matches (the first one also the
                # threshold), doubling up to the largest, each window's cells read by row
                # number (factor 0) or by layout range (a large factor): the same rows,
                # order and cap
                for narrow_rows, window in ((1, 1), (1, 2), (2, 3), (5, 10 ** 6), (10 ** 9, 1)):
                    for factor in (0, 1, 10 ** 6):
                        narrowed, used = run(narrow_rows, 2, cap, gated, window, factor)
                        self.assertTrue(used)
                        self.assertEqual(narrowed, scanned,
                                         (cap, gated, narrow_rows, window, factor))
        whole, _used = run(0, 1, 50, True)
        ids = [c["object"]["object_id"] for c in whole["candidates"]]
        self.assertEqual(ids[:3], [f"MailMessage:mail.po_inbox:v{at}" for at in range(3)])
        self.assertNotIn("MailMessage:mail.po_inbox:s0", ids)   # marked: never read
        self.assertNotIn("MailMessage:mail.po_inbox:d0", ids)   # item ACL: never read
        self.assertIn("MailMessage:mail.po_inbox:x1", ids)   # other text: the last pass

    def test_a_narrowed_text_page_reads_only_the_word_matches_it_needs(self):
        # A broad "purchase order" read every word match's layout cell (79,000) for a
        # page of 401, on every page: 16-25 s. A page now stops at the window that
        # fills it, and the next page resumes after it.
        s = build()
        self._mails(s, 40, prefix="n", subject="acme sprockets")
        saved = (ot.TEXT_LAYOUT_NARROW_ROWS, ot.TEXT_SCAN_CAP, ot.TEXT_LAYOUT_WINDOW_MAX)
        ot.TEXT_LAYOUT_NARROW_ROWS, ot.TEXT_SCAN_CAP, ot.TEXT_LAYOUT_WINDOW_MAX = 2, 3, 2
        read = []
        plain = ot.StoreReader._word_windows

        def spy(reader, *args):
            for rows in plain(reader, *args):
                read.extend(rows)
                yield rows
        ot.StoreReader._word_windows = spy
        try:
            found = tools(s).call("plx.find", {"query": "acme sprockets", "limit": 20}, SALES)
            total = sum(map(len, plain(tools(s).store, '"acme"* AND "sprockets"*', 0)))
        finally:
            ot.StoreReader._word_windows = plain
            ot.TEXT_LAYOUT_NARROW_ROWS, ot.TEXT_SCAN_CAP, ot.TEXT_LAYOUT_WINDOW_MAX = saved
        self.assertContract("plx.find", found)
        self.assertEqual(len(found["candidates"]), 3)
        self.assertGreaterEqual(total, 40)
        self.assertTrue(read)
        self.assertLess(len(read), total // 2, (len(read), total))

    def test_filter_listing_uses_the_same_tier_rule_and_drops_no_object(self):
        by_id = {}
        for op in ("absent", "present"):   # between them, every PurchaseOrder
            result = self.ok(tools(), "plx.find", {"object_type": "PurchaseOrder", "filters": [
                {"property": "po_number", "op": op}], "limit": 50})
            by_id.update({c["object"]["object_id"]: c
                          for c in result.get("candidates") or [result]
                          if "object" in c})
        self.assertEqual(set(by_id), {PO, PO2, BCPO})
        self.assertEqual(by_id[PO2]["tier"], "lead")  # gold_native_staging is never authority
        self.assertEqual(by_id[PO]["tier"], "verified")
        self.assertEqual(by_id[PO2]["matched"]["identifier_kind"], "object_key")

    def test_a_value_narrowed_filter_scan_lists_what_a_whole_scan_lists(self):
        """A filter listing reads only the objects a stored value can match
        (``_value_narrowing``) and lists exactly what reading every object lists: dates
        and offset timestamps near a bound, text in any case or spacing, values outside
        ASCII, a withheld value, a number."""
        s = build()
        forms = [("promised_date", "date", "2026-06-30"), ("promised_date", "timestamp",
                                                         "2026-07-01T02:30:00Z"),
                 ("promised_date", "timestamp", "2026-06-30T23:30:00-05:00"),
                 ("promised_date", "date", "2026-07-01"), ("promised_date", "text", "July 2026"),
                 ("customer_po", "text", "ACME  Widgets Ltd"),
                 ("customer_po", "text", "acme widgets"), ("customer_po", "text", "Äcme"),
                 ("customer_po", "text", "Widget Acme"), ("total_amount", "money", "1200.50")]
        for index, (prop, value_type, value) in enumerate(forms):
            oid = f"SalesOrder:portal.app_sales_order:narrow-{index:02d}"
            handle = f"api://public.app_sales_order/narrow-{index:02d}@0000000000000001-9"
            s.obj(oid, "api:public.app_sales_order", handle, "gold_etl_from_fm")
            s.val(oid, prop, value_type, value, handle, f"row.{prop}", "gold_etl_from_fm",
                  markings='["finance"]' if index == 9 else "[]")
        t = tools(s)
        asked = [[{"property": "promised_date", "op": "gte", "value": "2026-07-01"}],
                 [{"property": "promised_date", "op": "lt", "value": "2026-07-01T00:00:00Z"}],
                 [{"property": "customer_po", "op": "eq", "value": "acme widgets ltd"}],
                 [{"property": "customer_po", "op": "prefix", "value": "acme"}],
                 [{"property": "customer_po", "op": "prefix", "value": "äc"}],
                 [{"property": "customer_po", "op": "in", "value": ["Widget  acme", "x"]}],
                 [{"property": "total_amount", "op": "eq", "value": "1200.5"}],
                 [{"property": "total_amount", "op": "present"}],
                 [{"property": "customer_po", "op": "present"},
                  {"property": "customer_po", "op": "prefix", "value": "ACME"}]]

        def listed(filters):
            out = self.ok(t, "plx.find", {"object_type": "SalesOrder",
                                          "filters": filters, "limit": 50})
            return sorted(c["object"]["object_id"] for c in out.get("candidates") or [out]
                          if "narrow-" in (c.get("object") or {}).get("object_id", ""))
        # every filter narrows but the prefix outside ASCII (case folding decides it)
        self.assertEqual([bool(ot._value_narrowing(f)) for f in asked],
                         [True] * 4 + [False] + [True] * 4)
        narrowed = [listed(f) for f in asked]
        with mock.patch.object(ot, "_value_narrowing", lambda filters: []):
            whole = [listed(f) for f in asked]
        self.assertEqual(narrowed, whole)
        self.assertEqual([[oid[-2:] for oid in n] for n in narrowed],
                         [["01", "02", "03", "04"], ["00"], ["05"], ["05", "06"],
                          ["07"], ["08"], ["09"], ["09"], ["05", "06"]])
        # contains (a name that mentions a word), over and at most: the same either way
        more = [[{"property": "customer_po", "op": "contains", "value": "WIDGETS"}],
                [{"property": "customer_po", "op": "contains", "value": "cme wid"}],
                [{"property": "total_amount", "op": "gt", "value": "1200.5"}],
                [{"property": "total_amount", "op": "gt", "value": "1200"}],
                [{"property": "total_amount", "op": "lte", "value": "1200.5"}],
                [{"property": "promised_date", "op": "lte", "value": "2026-06-30"}]]
        narrowed = [listed(f) for f in more]
        with mock.patch.object(ot, "_value_narrowing", lambda filters: []):
            whole = [listed(f) for f in more]
        self.assertEqual(narrowed, whole)
        self.assertEqual([[oid[-2:] for oid in n] for n in narrowed[:5]],
                         [["05", "06"], ["05", "06"], [], ["09"], ["09"]])
        self.assertIn("SalesOrder:portal.app_sales_order:narrow-00", narrowed[5])

    def test_a_filter_names_related_records_by_link(self):
        """A filter on a link keeps the records it joins to the named ones: their ids,
        or a name their display property begins with, either way along the link; a
        property some sources never record says which sources it leaves out."""
        t = tools()
        by_id = self.ok(t, "plx.find", {"object_type": "SalesInvoice", "filters": [
            {"property": "invoices_order", "op": "in", "value": [SO]}]})
        by_name = self.ok(t, "plx.find", {"object_type": "SalesInvoice", "filters": [
            {"property": "invoices_order", "op": "prefix", "value": "so-2099"}]})
        back = self.ok(t, "plx.find", {"object_type": "SalesOrder", "filters": [
            {"property": "invoices", "op": "eq", "value": INV}]})
        self.assertEqual([[c["object"]["object_id"] for c in r.get("candidates") or [r]]
                          for r in (by_id, by_name, back)], [[INV], [INV], [SO]])
        none = self.ok(t, "plx.find", {"object_type": "SalesInvoice", "filters": [
            {"property": "invoices_order", "op": "prefix", "value": "SO-1999"}]})
        self.assertEqual(none["status"], "not_found")
        refused = t.call("plx.find", {"object_type": "SalesInvoice", "filters": [
            {"property": "invoices_order", "op": "present"}]}, FULL)
        self.assertEqual(refused["error"]["code"], "invalid_input")
        unknown = t.call("plx.find", {"object_type": "SalesInvoice", "filters": [
            {"property": "invoiced_order", "op": "eq", "value": "x"}]}, FULL)
        self.assertIn("or a link", unknown["error"]["hint"])
        self.assertIn("invoices_order", unknown["error"]["hint"])
        listed = self.ok(t, "plx.find", {"object_type": "SalesOrder", "filters": [
            {"property": "customer_po", "op": "present"}]})
        [gap] = [g for g in listed["gaps"] if g["reason"] == "filter_not_sourced"]
        self.assertIn("fm.order_entry", gap["detail"])

    def test_a_link_filter_never_reads_a_withheld_link_or_a_cut_lookup_as_exact(self):
        """A record only a link the reader may not read joins to the named records is
        neither matched nor read as unlinked: the filter is withheld for it (a gap, a
        partial count). A name lookup cut short is refused, never answered as exact."""
        from operating import ontology_tools_aggregate as oa
        s = build()
        s.conn.execute("UPDATE links SET markings = '[\"finance\"]' WHERE link_id = 'lnk-inv-1'")
        policy = ot.ReadPolicy(tenant="plx", audiences={"api:*": {"sales"}, "bc:*": {"sales"}},
                               markings={"finance": {"finance_clerk"}})
        t = tools(s, policy=policy)
        found = t.call("plx.find", {"object_type": "SalesInvoice", "filters": [
            {"property": "invoices_order", "op": "in", "value": [SO]}]}, SALES)
        self.assertEqual(found.get("candidates") or [], [])
        self.assertIn("invoices_order", json.dumps([g for g in found["gaps"]
                                                    if g["reason"] != "no_visible_match"]))
        counted = oa.AggregateTools(t).call("plx.aggregate", {
            "object_type": "SalesInvoice", "measure": {"op": "count"},
            "filters": [{"property": "invoices_order", "op": "in", "value": [SO]}]}, SALES)
        self.assertTrue(counted["partial"])
        self.assertIsNone(counted["groups"][0]["value"])
        self.assertFalse(counted["completeness"]["complete"])
        # the reader who holds the link's marking finds it
        full = tools(s).call("plx.find", {"object_type": "SalesInvoice", "filters": [
            {"property": "invoices_order", "op": "in", "value": [SO]}]}, FULL)
        self.assertEqual([c["object"]["object_id"] for c in full["candidates"]], [INV])
        # a name lookup that cannot reach the end of its type is refused
        with mock.patch.object(ot, "LINK_TARGET_SEGMENTS", 1), \
                mock.patch.object(ot, "FILTER_SCAN_CAP", 0):
            cut = tools(s).call("plx.find", {"object_type": "SalesInvoice", "filters": [
                {"property": "invoices_order", "op": "prefix", "value": "SO-2099"}]}, FULL)
        self.assertEqual(cut["error"]["code"], "link_targets_cut")

    def test_a_link_filters_targets_are_never_kept_past_a_store_change(self):
        """Link targets resolved once are reused only while the store is unchanged: after
        the link is superseded (a delta layer, a rebuild) the same call reads it anew."""
        s = build()
        t = tools(s)
        asked = {"object_type": "SalesInvoice", "filters": [
            {"property": "invoices_order", "op": "in", "value": [SO]}]}
        first = self.ok(t, "plx.find", asked)
        self.assertEqual([c["object"]["object_id"] for c in first["candidates"]], [INV])
        s.conn.execute("UPDATE links SET superseded_at = '2099-01-15T00:00:00Z' "
                       "WHERE link_id = 'lnk-inv-1'")
        again = self.ok(t, "plx.find", asked)
        self.assertEqual(again["status"], "not_found")

    def test_a_filter_on_an_event_reads_its_times(self):
        """A date a record holds only as its event (``SalesOrder.required``) is filtered
        by the event's name: its times decide, a time the reader may not read decides
        nothing, and a record without one never matches a bound."""
        s = build()
        for n, (oid, time, marks) in enumerate(((SO, "2099-03-05", "[]"),
                                                (FM, "2099-02-20T23:00:00-05:00", "[]"))):
            s.conn.execute(
                "INSERT INTO events (event_id, event_type, time_basis, time, l1_handle, "
                "field_path, digest, lineage, markings, recorded_at) VALUES "
                "(?, 'SalesOrder.required', 'planned', ?, ?, 'row.required_date', ?, "
                "'gold_etl_from_fm', ?, '2099-01-01T00:00:00Z')",
                (f"E:{n}", time, SO_V2, "a" * 64, marks))
            s.conn.execute("INSERT INTO event_objects VALUES (?, ?, 'order')", (f"E:{n}", oid))
        t = tools(s)

        def listed(filters):
            out = self.ok(t, "plx.find", {"object_type": "SalesOrder", "filters": filters})
            return sorted(c["object"]["object_id"] for c in out.get("candidates") or ())
        self.assertEqual(listed([{"property": "required", "op": "gte", "value": "2099-03-01"}]),
                         [SO])
        # 23:00 -05:00 is 04:00 UTC on the 21st, and the 20th in the business day
        self.assertEqual(listed([{"property": "required", "op": "lt", "value": "2099-02-21"}]),
                         [FM])
        self.assertEqual(listed([{"property": "required", "op": "eq", "value": "2099-02-20"}]),
                         [FM])
        self.assertEqual(listed([{"property": "required", "op": "lt",
                                  "value": "2099-02-21T00:00:00Z"}]), [])
        self.assertEqual(listed([{"property": "required", "op": "present"}]), sorted([SO, FM]))
        hint = t.call("plx.find", {"object_type": "SalesOrder", "filters": [
            {"property": "required_date", "op": "gte", "value": "2099-01-01"}]}, FULL)
        self.assertIn("or an event's date: required", hint["error"]["hint"])

    def test_a_narrowed_scan_short_of_time_answers_what_it_decided_and_resumes(self):
        """With little of the call's time left, a narrowed filter scan stops between its
        statements and lists what it decided, with a cursor; following it lists the rest,
        none twice."""
        import time as clock
        from operating import call_limits
        s = build()
        s.conn.execute("INSERT INTO store_meta VALUES ('content_digest', 'made-up-gen-1')")
        for index in range(7):
            oid = f"PurchaseOrder:portal.app_purchase_order:short-{index}"
            handle = f"api://public.app_purchase_order/short-{index}@0000000000000001-9"
            s.obj(oid, "api:public.app_purchase_order", handle, "gold_etl_from_fm")
            s.val(oid, "po_number", "identifier", f"PO{300000 + index}", handle,
                  "row.po_number", "gold_etl_from_fm")
        t = tools(s)
        asked = {"object_type": "PurchaseOrder", "limit": 50,
                 "filters": [{"property": "po_number", "op": "prefix", "value": "PO3"}]}
        with mock.patch.object(ot, "NARROWED_SPAN", 2), \
                call_limits.sql_deadline(clock.monotonic() + 1.0):
            first = self.ok(t, "plx.find", asked)
        self.assertTrue(first["completeness"]["truncated"], first)
        seen = [c["object"]["object_id"] for c in first["candidates"]]
        cursor = first["completeness"]["next_cursor"]
        self.assertTrue(len(seen) < 7 and cursor, first)
        while cursor:
            page = self.ok(t, "plx.find", dict(asked, cursor=cursor))
            seen += [c["object"]["object_id"] for c in page.get("candidates") or ()]
            cursor = page["completeness"]["next_cursor"]
        self.assertEqual(sorted(seen), sorted(set(seen)))
        self.assertEqual(len(seen), 7)

    def test_filter_listing_pages_through_every_match_beyond_five_hundred(self):
        s = build()
        for index in range(602):
            oid = f"PurchaseOrder:portal.app_purchase_order:bulk-{index:04d}"
            handle = f"api://public.app_purchase_order/bulk-{index:04d}@0000000000000001-9"
            s.obj(oid, "api:public.app_purchase_order", handle, "gold_etl_from_fm")
            s.val(oid, "po_number", "identifier", f"PO{200000 + index}", handle,
                  "row.po_number", "gold_etl_from_fm")
        t = tools(s)
        arguments = {"object_type": "PurchaseOrder",
                     "filters": [{"property": "po_number", "op": "present"}], "limit": 50}
        seen, cursor = set(), None
        while True:
            page = self.ok(t, "plx.find", dict(arguments, **({"cursor": cursor} if cursor else {})))
            self.assertEqual(page["completeness"]["total"], 603)
            seen |= {c["object"]["object_id"] for c in page["candidates"]}
            cursor = page["completeness"]["next_cursor"]
            if cursor is None:
                self.assertTrue(page["completeness"]["complete"])
                break
        self.assertEqual(len(seen), 603)
        original = ot.FILTER_SCAN_CAP
        ot.FILTER_SCAN_CAP = 100
        try:
            capped = self.ok(t, "plx.find", arguments)
        finally:
            ot.FILTER_SCAN_CAP = original
        self.assertEqual((capped["completeness"]["total"], capped["completeness"]["reason"]),
                         (None, "scan_cap"))

    def test_as_known_at_never_reads_around_a_later_marking(self):
        s = build()
        oid = "PurchaseOrder:portal.app_purchase_order:po-3"
        v1 = "api://public.app_purchase_order/po-3@0000000000000001-6"
        v2 = "api://public.app_purchase_order/po-3@0000000000000001-7"
        s.obj(oid, "api:public.app_purchase_order", v1, "gold_etl_from_fm",
              superseded="2099-01-10T00:00:00Z")
        s.obj(oid, "api:public.app_purchase_order", v2, "gold_etl_from_fm",
              markings='["finance"]', recorded="2099-01-10T00:00:00Z", add_object=False)
        s.val(oid, "po_number", "identifier", "PO3333", v1, "row.po_number", "gold_etl_from_fm",
              superseded="2099-01-10T00:00:00Z")
        s.ident(oid, "petra_po", "PO3333", "PO3333", "po_number", v1, "row.po_number",
                "gold_etl_from_fm")
        t = tools(s)
        for at in (None, "2099-01-05"):
            extra = {"as_known_at": at} if at else {}
            obj = t.call("plx.object", dict({"object_id": oid}, **extra), SALES)
            self.assertEqual(obj["error"]["code"], "object_not_found", at)
            found = t.call("plx.find", dict({"query": "PO 3333"}, **extra), SALES)
            self.assertEqual(found["status"], "not_found", at)
        self.assertEqual(t.call("plx.find", {"query": "PO 3333", "as_known_at": "2099-01-05"},
                                FULL)["status"], "found")

    def test_item_acl_is_rechecked_per_reader_and_denies_by_default(self):
        gated = tools(item_gate=gate_denying(DOC_H))
        cut = tools(build(skip={DOC}))
        for arguments in ({"query": "quality report"}, {"query": "confirmation for blue"}):
            self.assertEqual(without_set(gated.call("plx.find", arguments, SALES)),
                             without_set(cut.call("plx.find", arguments, SALES)))
        self.assertEqual(gated.call("plx.object", {"object_id": DOC}, SALES)["error"]["code"],
                         "object_not_found")
        ungated = tools(item_gate=None)
        self.assertEqual(ungated.call("plx.find", {"query": "confirmation for blue"},
                                      FULL)["status"], "not_found")
        self.assertEqual(ungated.call("plx.object", {"object_id": MAIL}, FULL)["error"]["code"],
                         "object_not_found")
        self.assertEqual(ungated.call("plx.find", {"query": "PSI2099001"}, FULL)["status"],
                         "found")  # bc:// records carry no item ACL

    def test_item_decisions_are_kept_for_one_run_only_and_per_reader(self):
        # A plan run (plx.investigate) or a console request decides an item's ACL once
        # per reader (ot.run_memo); outside one each call decides afresh, and a
        # revocation applies to the next run.
        calls, allowed = [], {"open": True}

        def gate(actor, handle):
            calls.append((actor, handle))
            return allowed["open"] or handle != DOC_H
        t = tools(item_gate=gate)
        for _ in range(2):
            self.assertNotIn("error", t.call("plx.object", {"object_id": DOC}, SALES))
        self.assertGreaterEqual(calls.count((SALES, DOC_H)), 2)
        del calls[:]
        with ontology_tools_policy.run_memo():
            for _ in range(3):
                self.assertNotIn("error", t.call("plx.object", {"object_id": DOC}, SALES))
            self.assertEqual(calls.count((SALES, DOC_H)), 1)
            # another reader in the same run is decided for itself, under its own grants
            other = t.call("plx.object", {"object_id": DOC}, OUTSIDER)
            self.assertEqual(other["error"]["code"], "object_not_found")
        allowed["open"] = False
        with ontology_tools_policy.run_memo():
            self.assertEqual(t.call("plx.object", {"object_id": DOC}, SALES)["error"]["code"],
                             "object_not_found")
        # every reader's answers inside a run are the ones it gets outside one
        allowed["open"] = True
        for actor in (FULL, SALES, OUTSIDER):
            for name, arguments in (("plx.find", {"query": "confirmation for blue"}),
                                    ("plx.object", {"object_id": DOC})):
                with self.subTest(actor=sorted(actor.principals), tool=name):
                    outside = without_set(t.call(name, arguments, actor))
                    with ontology_tools_policy.run_memo():
                        t.call(name, arguments, FULL)   # a fuller reader decided first
                        inside = without_set(t.call(name, arguments, actor))
                    self.assertEqual(inside, outside)

    def test_the_result_bound_measures_the_envelope_byte_for_byte(self):
        for value in ({}, {"a": "é\"\\\n\x01 😀", "b": [1, 2.5, None, True, {"x": "y"}]},
                      {"t": "ß😀\"\\" * 500, "n": list(range(50))}):
            text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            envelope = json.dumps({"content": [{"type": "text", "text": text}],
                                   "structuredContent": value, "isError": False},
                                  ensure_ascii=False, separators=(",", ":"))
            self.assertEqual(ot._envelope_bytes(value), len(envelope.encode("utf-8")))

    def test_case_runtime_item_gate_denies_on_any_refusal(self):
        class Runtime:
            def resolve_citation(self, handle, actor):
                if "denied" in handle:
                    raise PermissionError("employee_acl_denied")
                return {"citation": handle}

        gate = ontology_tools_results.item_gate_from_case_runtime(Runtime())
        self.assertTrue(gate(SALES, "sharepoint://drive-1/ok@e"))
        self.assertFalse(gate(SALES, "sharepoint://drive-1/denied@e"))

    def test_unreadable_store_time_is_a_gap_not_a_silent_drop(self):
        s = build()
        s.val(SO, "broken_count", "integer", "5", SO_V2, "row.broken", "gold_etl_from_fm",
              recorded="garbage")
        result = self.ok(tools(s), "plx.object", {"object_id": SO})
        self.assertIn(("unreadable_store_time", "SalesOrder.broken_count"),
                      {(g["reason"], g["subject"]) for g in result["gaps"]})


class UnfamiliarOrderTests(ContractMixin, unittest.TestCase):
    """case.unfamiliar_order shape: from a BC sales invoice number to the Portal
    order through the schema's declared key binding; no step names a kind."""

    def test_invoice_number_reaches_the_portal_order_via_declared_key_binding(self):
        t = tools()
        start = self.ok(t, "plx.find", {"query": "PSI2099001"})
        self.assertEqual(start["status"], "found")
        root = start["candidates"][0]["object"]
        # Every declared link type leaving the root's type, with its key pairs.
        links = [l for l in SCHEMA.link_types.values() if l["from"] == root["object_type"]]
        found = []
        for link in links:
            for binding in link["bindings"]:
                if binding["kind"] not in ("fk", "json_path"):
                    continue
                for pair in binding["pairs"]:
                    page = self.ok(t, "plx.object", {"object_id": root["object_id"]})
                    for value in page["values"]:
                        if value["citation"]["field_path"] == f"row.{pair['from']}":
                            hit = self.ok(t, "plx.find", {"query": value["value"],
                                                          "object_type": link["to"]})
                            found.append((link["id"], hit))
        ((link_id, hit),) = found
        self.assertEqual(link_id, "SalesInvoice.invoices_order")
        self.assertEqual(hit["status"], "found")
        self.assertEqual(hit["candidates"][0]["object"]["object_id"], SO)
        self.assertEqual(hit["candidates"][0]["object"]["lineage"], "gold_etl_from_fm")
        counts = self.ok(t, "plx.object", {"object_id": root["object_id"]})["linked_counts"]
        self.assertIn({"link_type": link_id, "direction": "forward", "count": 1,
                       "tiers": {"verified": 1}}, counts)


class SchemaToolTests(ContractMixin, unittest.TestCase):
    def test_lists_types_and_one_type_in_detail(self):
        t = tools()
        listing = self.ok(t, "plx.schema", {})
        self.assertEqual(listing["schema_digest"], SCHEMA.digest_hex)
        listed = [o["id"] for o in listing["object_types"]]
        self.assertIn("SalesOrder", listed)
        # A type no source serves is not offered in the map (no read reaches a record of
        # it), nor a link to it; named, it is described with why it is not served.
        self.assertNotIn("Formulation", listed)
        unserved = self.ok(t, "plx.schema", {"object_type": "Formulation"})["object_types"]
        self.assertEqual([(o["id"], o["availability"]) for o in unserved],
                         [("Formulation", "not_served")])
        one = self.ok(t, "plx.schema", {"object_type": "SalesOrder"})
        (entry,) = one["object_types"]
        props = {p["name"]: p for p in entry["properties"]}
        self.assertEqual(props["total_amount"]["markings"], ["finance"])
        self.assertEqual(props["promised_date"]["availability"], "not_served")
        self.assertEqual({l["id"] for l in one["link_types"]},
                         {"SalesInvoice.invoices_order", "SalesOrder.same_record_as"})
        self.assertEqual(one["event_types"][0]["time_basis"], "planned")
        links = self.ok(t, "plx.schema", {"section": "links"})
        self.assertNotIn("object_types", links)

    def test_unknown_type_and_missing_schema_are_errors(self):
        result = tools().call("plx.schema", {"object_type": "Nope"}, FULL)
        self.assertContract("plx.schema", result)
        self.assertEqual(result["error"]["code"], "unknown_object_type")
        bare = ot.OntologyTools(ot.StoreReader(build().conn), POLICY, schema=None,
                                grammar=FixtureGrammar(), clock=lambda: NOW)
        self.assertEqual(bare.call("plx.schema", {}, FULL)["error"]["code"], "schema_unavailable")

    def test_large_schema_fits_one_response(self):
        big = ot.SchemaView(object_types={f"Type{i:03d}": {"id": f"Type{i:03d}",
                                                            "description": "d" * 1500,
                                                            "availability": {"state": "served"}}
                                          for i in range(200)}, digest="a" * 64)
        result = self.ok(tools(schema=big), "plx.schema", {})
        self.assertEqual(result["completeness"]["total"], 200)


class HostWiringTests(unittest.TestCase):
    def test_tool_specs_are_read_only_with_self_contained_schemas(self):
        specs = ontology_tools_results.tool_specs()
        self.assertEqual([spec["name"] for spec in specs], list(ot.TOOL_NAMES))
        for spec in specs:
            self.assertLessEqual(len(spec["description"]),
                                 CONTRACTS["limits"]["max_description_chars"])
            check_schema(spec["inputSchema"])  # every $ref resolves inside it
            self.assertTrue(spec["annotations"]["readOnlyHint"])
        result = tools().call("plx.find", {"query": "PSI2099001"}, FULL)
        self.assertEqual(result["status"], "found")

    def test_retirement_plan_matches_the_case_host(self):
        from operating.mcp_server_catalog import CASE_RUNTIME_TOOLS
        from operating.mcp_server_results import FRESHNESS_META_KEY

        host = set(CASE_RUNTIME_TOOLS)
        self.assertLessEqual(set(ot.TOOL_NAMES), host)
        self.assertFalse(ontology_tools_results.DIRECTIVE_RETIRED & host)
        self.assertFalse(set(ontology_tools_results.HOST_RETIREMENTS) & host)
        self.assertLessEqual({"plx.around", "plx.timeline"}, host)
        self.assertEqual(FRESHNESS_META_KEY.split("/")[0], "plx")
        for name, plan in ontology_tools_results.HOST_RETIREMENTS.items():
            self.assertIn(plan["basis"], {"directive", "lead", "merge"}, name)
            # A successor exists now: a tool on the host, or the freshness _meta.
            self.assertTrue(plan["successor"] in host or plan["successor"] == "_meta",
                            (name, plan))
        budget = CONTRACTS["limits"]["max_case_host_tools"]
        self.assertLessEqual(len(host), budget)


class GenericityTests(unittest.TestCase):
    def test_module_names_no_kind_type_or_binding(self):
        # the module and the siblings split out of it (not the other ontology_tools_* tools)
        parts = ("", "_find", "_identity", "_object", "_policy", "_reader", "_results", "_scope")
        source = "".join((ROOT / f"operating/ontology_tools{part}.py").read_text("utf-8")
                         for part in parts)
        words = set(FixtureGrammar().kinds()) | set(SCHEMA.object_types) | {
            b["id"] for t in DOMAIN["object_types"] for b in t["bindings"]}
        real = ROOT / "ontology/schema/identifiers.json"
        if real.is_file():
            words |= set(json.loads(real.read_text("utf-8"))["kinds"])
        for word in sorted(words):
            self.assertIsNone(re.search(rf"(?<![A-Za-z0-9_.]){re.escape(word)}(?![A-Za-z0-9_])",
                                        source), word)


class IdentifiersByValueTests(unittest.TestCase):
    """The store read behind a generic label's number ("order 465"): the types asked are
    filtered in the statement, before the cap, in a set order."""

    def test_types_filtered_before_the_cap_in_a_set_order(self):
        s = build()
        for n in range(70):   # many records of another type carry the same number
            oid = f"Lot:portal.fm_lot:{n:03d}"
            handle = f"api://public.fm_lot/{n}@0000000000000001-{100 + n}"
            s.obj(oid, "api:public.fm_lot", handle, "fm_bronze")
            s.ident(oid, "fm_id", "465", "465", "fm_id", handle, "row.id", "fm_bronze")
        s.ident(FM, "fm_id", "465", "465", "fm_id", FM_H, "row.id", "fm_bronze")
        s.conn.commit()
        t = tools(s)
        scope = t._scope(FULL, NOW)
        reader = t.store
        rows = reader.identifiers_by_value(scope, ["465"], types=["SalesOrder"], cap=60)
        self.assertEqual([r["object_id"] for r in rows], [FM])
        capped = reader.identifiers_by_value(scope, ["465"], types=["Lot", "SalesOrder"],
                                             cap=60)
        ids = [r["object_id"] for r in capped]
        self.assertEqual(len(ids), 60)
        self.assertEqual(ids, sorted(ids))   # Lot before SalesOrder, then by object
        self.assertEqual(ids, [r["object_id"] for r in reader.identifiers_by_value(
            scope, ["465"], types=["SalesOrder", "Lot"], cap=60)])
        # without types: every readable carrier, as before
        self.assertEqual(len(reader.identifiers_by_value(scope, ["465"])), 71)
        # a reader who may read none of them gets none
        self.assertEqual(reader.identifiers_by_value(
            t._scope(OUTSIDER, NOW), ["465"], types=["SalesOrder"], cap=60), [])


class LiveIdCapTests(unittest.TestCase):
    def test_one_readers_large_live_find_does_not_evict_another_readers_ids(self):
        sets = ot.SetRegistry()
        sets.new(SALES, ["obj:keep"], live=True)
        sets.new(FULL, [f"obj:{i}" for i in range(ot.MAX_SET_OBJECTS)], live=True)
        self.assertTrue(sets.live_id("obj:keep", SALES))
        self.assertTrue(sets.live_id(f"obj:{ot.MAX_SET_OBJECTS - 1}", FULL))
        sets.new(FULL, ["obj:later"], live=True)  # over the cap: FULL's oldest goes
        self.assertFalse(sets.live_id("obj:0", FULL))
        self.assertTrue(sets.live_id("obj:later", FULL))
        self.assertTrue(sets.live_id("obj:keep", SALES))



class LiveIdCeilingTests(unittest.TestCase):
    def registry(self):
        clock = {"t": 0.0}

        def tick():
            clock["t"] += 1.0
            return clock["t"]
        return ot.SetRegistry(monotonic=tick, ttl=10_000.0)

    def test_overall_ceiling_evicts_the_oldest_ids_across_readers(self):
        sets = self.registry()
        self.assertGreater(ot.MAX_LIVE_IDS, ot.MAX_SET_OBJECTS)
        readers = [Actor("t2", frozenset({f"p{i}"}))
                   for i in range(ot.MAX_LIVE_IDS // ot.MAX_SET_OBJECTS + 1)]
        for n, reader in enumerate(readers):
            sets.new(reader, [f"{n}:{i}" for i in range(ot.MAX_SET_OBJECTS)], live=True)
        self.assertLessEqual(len(sets._live_ids), ot.MAX_LIVE_IDS)
        self.assertFalse(sets.live_id("0:0", readers[0]))     # oldest reader's ids go first
        last = len(readers) - 1
        self.assertTrue(sets.live_id(f"{last}:0", readers[last]))
        self.assertTrue(sets.live_id(f"{last}:{ot.MAX_SET_OBJECTS - 1}", readers[last]))

    def test_expired_and_overflowing_sets_go_oldest_first(self):
        """new() drops from the front (12-01: no scan of every set per call): the same sets
        expire and overflow as a scan by expiry would choose."""
        clock = {"t": 0.0}
        sets = ot.SetRegistry(monotonic=lambda: clock["t"], ttl=1000.0)
        handles = []
        for i in range(ot.MAX_SETS + 10):
            clock["t"] = float(i)
            handles.append(sets.new(FULL, [f"o:{i}"], live=False, complete=True))
        self.assertEqual(len(sets._sets), ot.MAX_SETS)
        kept = [h for h in handles if sets.resolve(h, FULL) is not None]
        self.assertEqual(kept, handles[10:])          # the 10 oldest overflowed
        clock["t"] = 1000.0 + 137.5                  # every set made before t=137.5 expired
        later = sets.new(FULL, ["o:late"], live=False, complete=True)
        alive = [i for i, h in enumerate(handles) if h in sets._sets]
        self.assertEqual(alive, list(range(138, len(handles))))
        self.assertIn(later, sets._sets)

    def test_evicting_a_set_drops_the_live_ids_only_it_held(self):
        sets = self.registry()
        first = sets.new(SALES, ["only-first", "shared"], live=True)
        sets.new(SALES, ["shared", "second"], live=True)
        for i in range(ot.MAX_SETS - 1):   # pushes only the first set out of the limit
            sets.new(FULL, [f"x:{i}"], live=False, complete=True)
        self.assertIsNone(sets.resolve(first, SALES))
        self.assertFalse(sets.live_id("only-first", SALES))
        self.assertTrue(sets.live_id("shared", SALES))
        self.assertTrue(sets.live_id("second", SALES))


if __name__ == "__main__":
    unittest.main()


class StructuredLeadTests(ContractMixin, unittest.TestCase):
    """A free-text find names the system-of-record properties whose declared values the
    query's words name, so a question about a status is read from the records holding it
    before the documents that mention it; documents' own properties are never leads."""

    def setUp(self):
        domain = copy.deepcopy(DOMAIN)
        types = {t["id"]: t for t in domain["object_types"]}
        types["SalesOrder"]["properties"].append(_prop(
            "stage", "text", "portal.app_sales_order", "stage",
            description="The order's stage in the Portal (Draft, Released, Shipped, "
                        "Cancelled)."))
        types["MailMessage"]["properties"].append(_prop(
            "folder", "text", "mail.po_inbox", "folder",
            description="Mail folder (Inbox/Shipped/Archive)."))
        self.t = tools(schema=ot.SchemaView.from_documents([domain]))

    def test_a_status_word_leads_to_the_records_holding_that_value(self):
        result = self.ok(self.t, "plx.find", {"query": "which orders have we shipped"})
        self.assertEqual(result["structured"], [{
            "object_type": "SalesOrder", "property": "stage", "value": "Shipped",
            "find": {"object_type": "SalesOrder",
                     "filters": [{"property": "stage", "op": "eq", "value": "Shipped"}]}}])
        listed = self.ok(self.t, "plx.find", result["structured"][0]["find"])
        self.assertNotIn("structured", listed)

    def test_no_declared_value_named_or_an_identifier_gives_no_lead(self):
        for query in ("confirmation for blue", "PO100012"):
            self.assertNotIn("structured", self.ok(self.t, "plx.find", {"query": query}))
