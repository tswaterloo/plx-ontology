"""Live-added Portal relations: ``merge-live`` adds every relation a recorded
``GET /v1/relations`` body serves that the pinned manifest catalog lacks (structure only),
the registry lists each citing the live read, and the committed files agree."""

from __future__ import annotations

import copy
import json
import re
import tempfile
import unittest
from pathlib import Path

from scripts import gen_ontology_skeleton as gen
from scripts import source_registry as sr

CATALOG_PATH = sr.PORTAL_CATALOG_PATH
SECRET_OR_PAY = re.compile(r"wage|salary|pay_?rate|hourly|password|secret|token|hash|(?:^|_)ssn(?:_|$)", re.I)
# Columns the pattern names that are no secret and no pay (2026-12-04 read): content and
# change digests and a token count. Prisma notes say so for quick_xor_hash (Graph's
# quickXorHash of the stored bytes) and app_theoretical_fg's structural/price/freshness
# hashes (the costing engine's change detectors); the rest by name and table (an artwork
# basis, artifact and risk-source digest, Sage's metric and view checksums, a text chunk's
# token count). The capture keeps them; the sensitive-column rule
# (integrations/source_mirror_rules.py) still drops any credential column.
NOT_SECRET = frozenset({
    ("public.app_artwork_version_basis", "il_hash"),
    ("public.app_attachment", "quick_xor_hash"),
    ("public.app_document", "quick_xor_hash"),
    ("public.app_document_chunk", "token_count"),
    ("public.app_theoretical_fg", "structural_hash"),
    ("public.app_theoretical_fg", "price_hash"),
    ("public.app_theoretical_fg", "freshness_live_hash"),
    ("public.artifacts", "content_hash"),
    ("public.project_risks", "source_hash"),
    ("sage.tx_stateh", "hashmetric"),
    ("sage.vi_views", "hash"),
})


def _row(name, columns, key, domain="purchasing"):
    schema, relation = name.split(".", 1)
    return {"name": name, "schema": schema, "relation": relation, "domain": domain,
            "columns": columns, "key": key, "since": None, "unavailable": None}


BASE = {"format": "plx-portal-catalog-snapshot/v1", "evidence_mode": "upstream-manifest",
        "note": "n", "source": {"repo": "plx-customer-portal", "commit": "52c9116f77ab", "paths": []},
        "relations": [dict(_row("public.app_a", ["id", "gone", "name"], ["id"]),
                           key_source="primary-key", relkind="r",
                           column_types={"id": "text", "gone": "text"})]}
LIVE = {"relations": [_row("public.app_a", ["id", "name", "extra"], ["id"]),
                      _row("sage.z_new", ["_sage_pk", "descr"], ["_sage_pk"]),
                      _row("public.other_lane", ["id"], ["id"])]}
REF = "live GET /v1/relations@2026-10-26"


class MergeTests(unittest.TestCase):
    def merge(self, **kw):
        return gen.merge_live_catalog(copy.deepcopy(BASE), copy.deepcopy(LIVE), REF,
                                      as_of="2026-10-26", **kw)

    def test_new_relations_are_added_structure_only_and_a_skipped_one_is_left_to_its_lane(self):
        merged = self.merge(skip=["public.other_lane"])
        by = {r["name"]: r for r in merged["relations"]}
        self.assertEqual(sorted(by), ["public.app_a", "sage.z_new"])
        self.assertEqual(merged["live_added"]["relations"], ["sage.z_new"])
        self.assertEqual(set(by["sage.z_new"]),
                         {"name", "schema", "relation", "domain", "columns", "key", "since",
                          "unavailable", "live_added"})

    def test_a_manifest_relation_keeps_its_facts_and_takes_the_live_columns(self):
        old = {r["name"]: r for r in self.merge()["relations"]}["public.app_a"]
        self.assertEqual(old["columns"], ["id", "name", "extra"])
        self.assertEqual((old["key_source"], old["relkind"]), ("primary-key", "r"))
        self.assertEqual(old["column_types"], {"id": "text"})   # the column no longer served is gone
        self.assertNotIn("live_added", old)

    def test_merge_records_the_served_count_and_structure_digest_of_the_live_read(self):
        block = self.merge()["live_added"]
        self.assertEqual(block["live_served"], 3)
        self.assertEqual(block["live_digest"], gen.served_structure_digest(LIVE["relations"]))
        changed = copy.deepcopy(LIVE)
        changed["relations"][1]["columns"].append("added_later")
        self.assertNotEqual(gen.served_structure_digest(changed["relations"]),
                            block["live_digest"])

    def test_merge_is_idempotent(self):
        once = self.merge()
        again = gen.merge_live_catalog(once, copy.deepcopy(LIVE), REF, as_of="2026-10-26")
        self.assertEqual(once, again)

    def test_a_broken_live_body_fails_closed(self):
        for bad in ({}, {"relations": "x"},
                    {"relations": [_row("public.t", ["id", "id"], ["id"])]},
                    {"relations": [_row("public.t", ["id"], ["nokey"])]},
                    {"relations": [_row("public.t", ["id"], ["id"])] * 2}):
            with self.subTest(bad=str(bad)[:40]), self.assertRaises(ValueError):
                gen.merge_live_catalog(copy.deepcopy(BASE), bad, REF, as_of="2026-10-26")


class RegistryTests(unittest.TestCase):
    def registry(self):
        return {"format": sr.FORMAT, "upstream": {}, "counts": {}, "entries_digest": "",
                "entries": [{"id": "portal-reporting-api.relation:public.app_a",
                             "system": "portal-reporting-api", "kind": "relation",
                             "name": "public.app_a", "evidence": ["x"]}]}

    def test_live_added_relations_are_listed_citing_the_live_read_and_the_step_is_idempotent(self):
        catalog = gen.merge_live_catalog(copy.deepcopy(BASE), copy.deepcopy(LIVE), REF,
                                         as_of="2026-10-26", skip=["public.other_lane"])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "catalog.json"
            path.write_text(json.dumps(catalog), encoding="utf-8")
            once = sr.with_live_relations(self.registry(), path)
            twice = sr.with_live_relations(once, path)
        self.assertEqual(once, twice)
        entry = next(e for e in once["entries"] if e["name"] == "sage.z_new")
        self.assertEqual(entry["evidence"], [
            "plx-customer-portal:live GET /v1/relations@2026-10-26 (read-only catalog; not in "
            "the pinned allowlist.json@52c9116f77ab)"])
        self.assertEqual(once["counts"]["by_system"]["portal-reporting-api"], {"relation": 2})
        self.assertEqual(once["entries_digest"], sr.entries_digest(once["entries"]))


class CommittedFilesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
        cls.added = set(cls.catalog["live_added"]["relations"])

    def test_every_live_added_relation_is_in_the_registry_the_host_config_and_the_catalog(self):
        registry = {e["name"] for e in sr.load_registry()["entries"] if e["kind"] == "relation"}
        # the capture reads every served relation the mirror audience grants (no hand list,
        # scripts/ingest_continuous_config.py): a bound relation must be one it captures
        from integrations.source_mirror import AudienceMap
        audience = AudienceMap.from_file(
            sr.ROOT / "examples/host.all-sources.mirror-audience.live-check.json")
        names = {r["name"] for r in self.catalog["relations"]}
        self.assertLessEqual(self.added, names)
        self.assertLessEqual(self.added, registry)
        self.assertEqual(sorted(n for n in self.added if not audience.principals_for(n)), [])
        self.assertEqual(sr.with_live_relations(sr.load_registry())["entries_digest"],
                         sr.load_registry()["entries_digest"])

    def test_the_pinned_catalog_is_exactly_what_the_live_api_served_on_the_recorded_date(self):
        # 1,043 relations GET /v1/relations served on 2026-12-04 that the mirror audience
        # captures (its denials applied), less the ``skipped`` ones: the four whose curated
        # types names.json reserves, the seventeen whose types hold a property the mention and
        # sender steps read store-wide (bound with their step migration) and, in this first
        # migration, every new relation but the six production/QC ones (the rest are bound
        # by the next migration, rehearsed and sized on its own; step B1 binds eight more:
        # FileMaker's formula, formula_item, formula_procedure, batch_item, requisition,
        # inci_name, inci_raw_material, document_raw_supplier; step B2a eight more: project,
        # tier_pricing, app_product_selling_price, warehouse_location, warehouse_movement,
        # warehouse_location_product, app_production_groups, app_group_tasks; step C 83 more:
        # the inventory ledgers and monthly counts, Portal lots and bins, Sage IC history and
        # item locations, small production and product relations and the empty QMS, planning
        # and warehouse tables; step D 230 more: the Sage OE, PO, IC, tax, bin-tracking,
        # inter-entity, AR/AP and common-services tables and FileMaker's legacy purchase
        # orders, shipments and retained samples; step D2 five more: the Sage tables with a column
        # named email, po_porl, po_rcpl, ic_warehouse, oe_via and po_via, served as contact_email): the
        # catalog's names, columns and keys reproduce the recorded digest of that read, so
        # a relation dropped, added or changed by hand fails here.
        block = self.catalog["live_added"]
        skipped = set(block["skipped"])
        read = [r for r in self.catalog["relations"] if r["name"] not in skipped]
        self.assertEqual(block["as_of"], "2026-12-04")
        self.assertEqual(block["live_served"], 587)
        self.assertEqual(len(read), block["live_served"])
        self.assertEqual(gen.served_structure_digest(read), block["live_digest"])
        self.assertEqual(len(self.added), 484)
        reserved = json.loads((sr.ROOT / "ontology/schema/overrides/names.json")
                              .read_text("utf-8"))["sources"]["portal_api"]
        self.assertEqual(set(reserved) & {r["name"] for r in self.catalog["relations"]}, set())

    def test_every_served_relation_has_a_mirror_lineage_and_bc_snapshots_are_not_fm_bronze(self):
        from integrations import source_mirror as sm
        rules = sm.load_ingest_config()["lineage_rules"]
        for row in self.catalog["relations"]:
            with self.subTest(relation=row["name"]):
                lineage, rule = sm.classify_lineage(rules, row["name"], {})
                self.assertIn(lineage, sm.LINEAGES, rule)
                if row["name"].startswith("public.bc_"):
                    self.assertEqual(lineage, "gold_native_staging")

    def test_no_live_added_column_is_a_secret_or_pay_column_and_people_access_is_withheld(self):
        for row in self.catalog["relations"]:
            if row["name"] in self.added:
                with self.subTest(relation=row["name"]):
                    self.assertEqual([c for c in row["columns"] if SECRET_OR_PAY.search(c)
                                      and (row["name"], c) not in NOT_SECRET], [])
        marks = json.loads((sr.ROOT / "ontology/schema/overrides/markings.json").read_text("utf-8"))
        self.assertEqual([(d["domain"], d["markings"]) for d in marks["domain_markings"]],
                         [("people-access", ["pii"])])


if __name__ == "__main__":
    unittest.main()
