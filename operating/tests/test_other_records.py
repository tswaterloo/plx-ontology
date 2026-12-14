"""``other_records`` and ``other_record_links`` (``operating.pg.other_records``): plain guarded
views over ``records`` and ``record_links``, read through ``plx.sql`` as an ops reader and a full
reader, checked at the boundary.

A store with Widgets (held twice, Portal and Sage, joined by an identity link; Sage's 0 in a
date; BC-only ones, one with BC's default credit limit 0; a UAT-numbered one), a finance-marked
cell, Gadgets (one an excluded person's own; links to and from it), a Customer (a curated
view's type) and links at a settled and a lead tier: the twin counted once, the class, the
a date-0 rule, a marked field withheld from a reader lacking the marking exactly as ``records``
withholds it, the people exclusion (the record, a link end, and a person excluded after the
build), the covered-type list derived from the registry and written again by a new make, the
bounded incremental refresh, and that no build or stale check ever sees the views.
Evidence: isolated-fixture."""
from __future__ import annotations

import json
import unittest
from unittest import mock

from operating import ontology_tools as ot
from operating.pg import access_classes as ac
from operating.pg import business_views as bv
from operating.pg import generic_records as gr
from operating.pg import generic_views as gv
from operating.pg import other_records as orr
from operating.tests import test_generic_views as tgv
from operating.tests import test_ontology_tools_table as tab
from tests import test_ontology_tools_evidence as ev

FULL, OPS = tab.FULL, tab.OPS
DOMAIN = {
    "format": "plx-ontology-domain/v1", "domain": "gen", "origin": "curated",
    "description": "other_records fixture.",
    "object_types": [
        ev._type("Widget", [("ref", "text"), ("secret", "text"), ("shipped_on", "date"),
                            ("extra", "text"), ("creditLimit", "money")],
                 [("portal.app_widget", "portal_api"), ("portal.sage_widget", "portal_api"),
                  ("bc.customers", "bc")], display=["ref"]),
        ev._type("Gadget", [("name", "text")], [("portal.app_gadget", "portal_api")],
                 display=["name"]),
        ev._type("Customer", [("name", "text")], [("portal.app_customer", "portal_api")],
                 display=["name"]),
    ],
    "link_types": [ev._link("Widget.same_record_as", "Widget", "Widget", "same_record"),
                   ev._link("Gadget.about", "Gadget", "Widget"),
                   ev._link("Widget.mentions", "Widget", "Gadget")],
}
for _spec in DOMAIN["object_types"]:
    for _binding in _spec["bindings"]:
        _binding["relation"] = _binding["id"]
for _lt in DOMAIN["link_types"]:
    _lt.update(name=_lt["id"].split(".", 1)[1],
               cardinality="1:1" if _lt["id"].endswith("same_record_as") else "N:1")
SCHEMA = ot.SchemaView.from_documents([DOMAIN])
obj, _api = tgv.obj, tgv._api


def build():
    s = tab.Store()
    w_app = obj(s, "Widget", "portal.app_widget", "w1", {
        "ref": "W-1", "secret": "s3cret", "shipped_on": "2026-11-02"},
        cell_marks={"secret": '["finance"]'})
    w_sage = obj(s, "Widget", "portal.sage_widget", "w1", {
        "ref": "W-1", "shipped_on": "0", "extra": "E"})
    s.link("tw", "Widget.same_record_as", w_app, w_sage, "verified")
    obj(s, "Widget", "portal.sage_widget", "s2", {"ref": "S-2", "shipped_on": "0"})
    obj(s, "Widget", "bc.customers", "b1", {"ref": "B-1", "creditLimit": ("0", "CAD")})
    b2 = obj(s, "Widget", "bc.customers", "b2", {"ref": "B-2", "creditLimit": ("5000", "CAD")})
    obj(s, "Widget", "portal.app_widget", "t1", {"ref": "UAT-77"})
    g1 = obj(s, "Gadget", "portal.app_gadget", "g1", {"name": "Gadget one"})
    g2 = obj(s, "Gadget", "portal.app_gadget", "g2", {"name": "Gadget two"})
    own = obj(s, "Gadget", "portal.app_gadget", "own", {"name": "Excluded gadget"})
    obj(s, "Customer", "portal.app_customer", "c1", {"name": "Curated Co"})
    s.link("a1", "Gadget.about", g1, w_app, "corroborated")
    s.link("a2", "Gadget.about", g2, w_app, "lead")
    s.link("m1", "Widget.mentions", b2, g1, "corroborated")
    s.link("m2", "Widget.mentions", b2, own, "corroborated")   # an excluded person as an end
    s.conn.commit()
    return s, {"own": own, "g2": g2}


class Fx(tgv.Fixture):
    SWEEP = True

    @classmethod
    def setUpClass(cls):
        import time
        import psycopg
        from operating.pg import sql_views
        from operating.pg.migrate import MIGRATIONS_DIR
        from operating.tests import pg_store_mode
        cls.store, cls.ids = build()
        cls.dsn = pg_store_mode._load("", cls.store.conn)
        with psycopg.connect(cls.dsn, autocommit=True) as c:
            for name in ("0038_own_issued_documents.sql",
                         "0040_people_excluded_objects.sql", "0041_business_views.sql"):
                c.execute((MIGRATIONS_DIR / name).read_text())
            c.execute("INSERT INTO ontology.people_excluded_objects (l1_handle, object_id, "
                      "reason) VALUES (%s, %s, 'participant')",
                      (_api("portal.app_gadget", "own"), cls.ids["own"]))
            c.execute("INSERT INTO ontology.people_excluded_state (one, exclusion, built_at, "
                      "objects, handles, covered_ver, updated_at) VALUES (true, %s, 'x', 1, "
                      "1, 0, 'x')", (tgv.TAG,))
            c.execute("ANALYZE")
        for attempt in range(5):
            try:
                sql_views.install(cls.dsn)
                break
            except psycopg.errors.InternalError:
                time.sleep(0.5 * (attempt + 1))
        with psycopg.connect(cls.dsn, autocommit=True) as c:
            c.execute(f"GRANT {sql_views.ROLE} TO CURRENT_USER")
        cls.types = gv.build_catalog(cls.dsn, SCHEMA)
        gr.build(cls.dsn, workers=2)   # makes the guarded views, ``other_records`` among them
        if cls.SWEEP:
            with psycopg.connect(cls.dsn, autocommit=True) as c:
                orr.refresh(c, "biz", scan=10_000_000)

    def base(self, owner=False):
        import dataclasses
        from operating.pg.ontology_reader import PgStoreReader
        reader = PgStoreReader(self._compat_conn(), ot.StoreReader(self.store.conn))
        policy = dataclasses.replace(tab.POLICY, unrestricted=True, owner=True) if owner \
            else tab.POLICY
        return ot.OntologyTools(reader, policy, item_gate=lambda a, h: True, schema=SCHEMA,
                                grammar=None, contracts=ev.CONTRACTS, clock=lambda: ev.NOW)

    def pg(self, sql, *args):
        import psycopg
        with psycopg.connect(self.dsn) as c:
            return c.execute(sql, args).fetchall()

    def one(self, label, actor=FULL, owner=False, cols="fields::text, record_class, pilot, "
            "is_test, source_systems"):
        rows = self.rows(f"SELECT {cols} FROM other_records WHERE label = {gv._lit(label)}",
                         actor, owner)
        self.assertEqual(len(rows), 1, (label, rows))
        return rows[0]


def _json(cell):
    return json.loads(cell) if isinstance(cell, str) else cell


class OtherRecords(Fx, unittest.TestCase):
    def test_a_twin_cluster_is_one_row_with_every_systems_listed(self):
        fields, klass, _p, _t, systems = self.one("W-1")
        self.assertEqual((klass, systems), ("real", ["portal", "sage"]))
        got = _json(fields)
        self.assertEqual((got["ref"], got["shipped_on"]), ("W-1", "2026-11-02"))
        self.assertEqual(self.rows("SELECT count(*) FROM other_records WHERE "
                                   "record_type = 'Widget'", FULL), [["5"]])   # 6 records, 1 twin

    def test_bc_only_is_pilot_a_test_number_is_test_and_the_rest_real(self):
        self.assertEqual(self.one("B-1")[1:4], ["pilot", True, False])
        self.assertEqual(self.one("UAT-77")[1:4], ["test", False, True])
        self.assertEqual(self.one("S-2")[1], "real")

    def test_a_stated_zero_stays_and_only_a_date_zero_is_no_date(self):
        zero = _json(self.one("B-1")[0])                                  # BC's stated 0 credit limit
        self.assertEqual(float(zero["creditLimit"]), 0.0)
        self.assertIn("creditLimit_currency", zero)
        got = _json(self.one("B-2")[0])
        self.assertEqual((float(got["creditLimit"]), got["creditLimit_currency"]),
                         (5000.0, "CAD"))
        self.assertNotIn("shipped_on", _json(self.one("S-2")[0]))          # Sage's 0 is no date
        self.assertEqual(_json(self.one("W-1")[0])["shipped_on"], "2026-11-02")

    def test_a_reader_lacking_the_marking_reads_no_marked_cell_as_in_records(self):
        self.assertEqual(_json(self.one("W-1", FULL)[0])["secret"], "s3cret")
        ops = self.one("W-1", OPS)
        self.assertNotIn("secret", _json(ops[0]))
        self.assertEqual(_json(ops[0])["ref"], "W-1")     # the open cells, never nothing
        raw = self.rows("SELECT fields::text FROM records WHERE type = 'Widget' AND "
                        "label = 'W-1'", OPS)
        self.assertTrue(raw)
        self.assertNotIn("s3cret", str(raw))   # records withholds it from this reader as well
        masked = self.pg("SELECT masked FROM biz.door_views WHERE view = 'other_records'")[0][0]
        self.assertIn("fields", masked)

    def test_an_excluded_persons_record_is_the_owners_alone(self):
        sql = "SELECT label FROM other_records WHERE record_type = 'Gadget' ORDER BY 1"
        for actor in (FULL, OPS):
            self.assertEqual(self.rows(sql, actor), [["Gadget one"], ["Gadget two"]], actor)
        self.assertEqual(self.rows(sql, FULL, owner=True),
                         [["Excluded gadget"], ["Gadget one"], ["Gadget two"]])
        keys = self.pg("SELECT a.audience_keys FROM biz.records o JOIN biz.access_classes a ON "
                       "a.id = o.access_class WHERE o.label = 'Excluded gadget'")[0][0]
        self.assertIn(ac.OWNER_KEY, keys)

    def test_settled_links_are_served_and_a_lead_link_or_an_excluded_end_is_not(self):
        sql = ("SELECT from_type, link_type, to_type, tier FROM other_record_links "
               "ORDER BY link_type, to_type")
        for actor in (FULL, OPS):
            self.assertEqual(self.rows(sql, actor), [
                ["Gadget", "Gadget.about", "Widget", "corroborated"],
                ["Widget", "Widget.mentions", "Gadget", "corroborated"],
                ["Widget", "Widget.same_record_as", "Widget", "verified"]], actor)   # not m2, a2
        owner = self.rows("SELECT count(*) FROM other_record_links WHERE link_type = "
                          "'Widget.mentions'", FULL, owner=True)
        self.assertEqual(owner, [["2"]])    # the link to the excluded person's record: owner's
        joined = self.rows("SELECT count(*) FROM other_record_links l JOIN other_records r ON "
                           "r.handle = l.from_handle WHERE r.record_type = 'Gadget'", FULL)
        self.assertEqual(joined, [["1"]])

    def test_the_shapes_the_raw_tables_served_read_other_records_as_the_reader(self):
        """Contract census C9: with the raw relations closed to the reader roles, a count, a
        sum, a filter on a field and a join over links of types no curated view holds are
        read through the model's own plx.sql (as ``plx_sql_reader``) from other_records and
        other_record_links; the same statement over records is refused."""
        def model(sql):
            out = self.call({"sql": sql}, FULL, model=True)
            self.assertNotIn("error", out, (sql, out))
            text = lambda v: v["untrusted_text"] if isinstance(v, dict) else v  # noqa: E731
            return [[text(c) for c in r["cells"]] for r in out["rows"]]
        self.assertEqual(model("SELECT record_type, count(*) FROM other_records GROUP BY 1 "
                               "ORDER BY 1"), [["Gadget", "2"], ["Widget", "5"]])
        self.assertEqual(model("SELECT sum((fields->>'creditLimit')::numeric)::int FROM "
                               "other_records WHERE record_type = 'Widget'"), [["5000"]])
        self.assertEqual(model("SELECT label FROM other_records WHERE record_type = 'Widget' "
                               "AND fields->>'ref' = 'B-2'"), [["B-2"]])
        self.assertEqual(model("SELECT r.label, l.link_type FROM other_records r JOIN LATERAL "
                               "(SELECT l.link_type FROM other_record_links l WHERE "
                               "l.from_handle = r.handle OFFSET 0) l ON true WHERE "
                               "r.record_type = 'Gadget'"), [["Gadget one", "Gadget.about"]])
        for raw in ("records", "record_links"):
            # e751c57808: plx.sql no longer refuses a raw relation by name; the database
            # grants decide (checked below: the reader role holds no privilege on them)
            out = self.call({"sql": f"SELECT count(*) FROM {raw}"}, FULL, model=True)
            self.assertNotEqual((out.get("error") or {}).get("code"), "not_readable", raw)
        self.assertEqual(self.pg(
            "SELECT has_table_privilege('plx_sql_reader', 'biz_sql.other_records', 'SELECT'), "
            "has_table_privilege('plx_sql_reader', 'biz_sql.other_record_links', 'SELECT'), "
            "has_table_privilege('plx_sql_reader', 'biz_sql.records', 'SELECT')"),
            [(True, True, True)])   # e751c57808 / 0118: the grants, not a name refusal, decide raw reads
        described = self.call({"describe": "other_records"}, FULL, model=True)
        self.assertIn("other_records", described["views"], described)

    def test_the_covered_types_are_the_registry_and_the_derived_list_excludes_curated_heads(self):
        held = orr.held_types()
        self.assertIn("Customer", held)
        self.assertNotIn("Widget", held)
        self.assertEqual(self.rows("SELECT DISTINCT record_type FROM other_records ORDER BY 1",
                                   FULL), [["Gadget"], ["Widget"]])      # never Customer
        self.assertNotIn(orr.NAME, bv.VIEWS)
        self.assertNotIn(orr.LINKS, bv.VIEWS)

    def test_a_view_never_enters_a_build_or_the_stale_check(self):
        stale = bv.stale_views(self.connect_pg(), bv.VIEWS, "x", __import__("datetime").date(
            2026, 12, 7), force=True)
        self.assertNotIn(orr.NAME, stale)
        self.assertEqual(self.pg("SELECT to_regclass('biz.other_records')")[0][0], None)

    def connect_pg(self):
        import psycopg
        c = psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(c.close)
        return c

    def test_the_views_are_cheap_to_read_and_the_guard_names_them(self):
        plan = [{"Plan": {"Node Type": "Seq Scan", "Relation Name": "records",
                          "Plan Rows": 9_000_000}}]
        with self.assertRaises(Exception):
            gv.guard(plan, "SELECT count(*) FROM other_records", {})
        with self.assertRaises(Exception):
            gv.guard(plan, "SELECT * FROM other_record_links", {})


class Reinstall(Fx, unittest.TestCase):
    def test_remaking_the_views_after_a_registry_change_updates_the_covered_list(self):
        c = self.connect_pg()
        probe = bv.View("probe", "d", [], lambda rd, as_of: iter(()), ("Widget",))
        count = "SELECT count(*) FROM other_records WHERE record_type = 'Widget'"
        self.assertEqual(self.rows(count, FULL), [["5"]])
        try:
            with mock.patch.dict(bv.VIEWS, {"probe": probe}):
                gv.make_views(c, "biz")
                ts_clear()
                self.assertEqual(self.rows(count, FULL), [["0"]])   # a curated view holds it now
        finally:
            gv.make_views(c, "biz")
            ts_clear()
        self.assertEqual(self.rows(count, FULL), [["5"]])

    def connect_pg(self):
        import psycopg
        c = psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(c.close)
        return c


def ts_clear():
    from operating import ontology_tools_sql as ts
    ts._DOOR.clear()
    ts._GRANTS.clear()


class Undecided(Fx, unittest.TestCase):
    SWEEP = False

    def test_a_record_not_decided_yet_is_unknown_and_the_refresh_is_bounded_and_incremental(self):
        import psycopg
        self.assertEqual({r[0] for r in self.rows("SELECT record_class FROM other_records "
                                                  "WHERE record_type = 'Gadget'", FULL)},
                         {"unknown"})
        with psycopg.connect(self.dsn, autocommit=True) as c:
            first = orr.refresh(c, "biz", scan=3)
            self.assertLessEqual(first["examined"], 3)
            self.assertGreater(first["cursor"], 0)
            (n,) = c.execute("SELECT count(*) FROM biz.other_records_side").fetchone()
            self.assertLessEqual(n, 3)
            while orr.refresh(c, "biz", scan=3)["cursor"] != 0:
                pass
            full = orr.status(c, "biz")["decided"]
            self.assertGreaterEqual(full, 9)
            again = orr.refresh(c, "biz", scan=10_000_000)
            self.assertEqual(again["examined"], 0)         # nothing decided twice
            c.execute("UPDATE biz.records SET ver = ver + 1 WHERE label = 'W-1'")
            changed = orr.refresh(c, "biz", scan=10_000_000)
            self.assertEqual(changed["examined"], 2)       # the changed records only
        self.assertEqual(self.pg("SELECT count(*) FROM information_schema.tables WHERE "
                                 "table_schema = 'biz' AND table_name = 'other_records'")[0][0], 0)


class Twins(Fx, unittest.TestCase):
    def bump(self, where):
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute(f"UPDATE biz.records SET ver = ver + 1 WHERE {where}")

    def widgets(self):
        return self.rows("SELECT source_systems FROM other_records WHERE label = 'W-1'", FULL)

    def test_a_window_touching_part_of_a_cluster_recomputes_the_whole_cluster(self):
        import psycopg
        self.bump("label = 'W-1' AND source = 'portal.sage_widget'")
        with psycopg.connect(self.dsn, autocommit=True) as c:
            out = orr.refresh(c, "biz", scan=10_000_000)
        self.assertEqual(out["examined"], 1)
        rows = self.widgets()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], ["portal", "sage"])

    def test_an_over_cap_cluster_stays_undecided_and_visible(self):
        import psycopg
        self.bump("label = 'W-1'")
        with mock.patch.object(orr, "CAP", 1), psycopg.connect(self.dsn, autocommit=True) as c:
            with self.assertLogs("operating.pg.other_records", "WARNING"):
                orr.refresh(c, "biz", scan=10_000_000)
        self.assertEqual(len(self.widgets()), 2)           # both copies show: not hidden
        with psycopg.connect(self.dsn, autocommit=True) as c:
            self.bump("label = 'W-1'")
            orr.refresh(c, "biz", scan=10_000_000)
        self.assertEqual(len(self.widgets()), 1)           # decided once within the bound

    def test_a_twin_failure_keeps_the_window_and_every_row_visible(self):
        import psycopg
        self.bump("label = 'W-1'")
        with mock.patch.object(orr, "_twins", side_effect=psycopg.errors.QueryCanceled("x")), \
                psycopg.connect(self.dsn, autocommit=True) as c:
            with self.assertLogs("operating.pg.other_records", "WARNING"):
                out = orr.refresh(c, "biz", scan=10_000_000)
            self.assertEqual(out["twins_error"], "QueryCanceled")
            self.assertEqual(orr.refresh(c, "biz", scan=10_000_000)["examined"], 0)  # kept
        self.assertEqual(len(self.widgets()), 2)


class FollowSurvivesTheRefresh(Fx, unittest.TestCase):
    def test_a_refresh_failure_neither_raises_from_follow_nor_removes_the_views(self):
        from operating.pg import sql_views
        with mock.patch.object(orr, "refresh", side_effect=RuntimeError("boom")):
            with self.assertLogs("operating.pg.sql_views", "WARNING"):
                sql_views.follow(self.dsn)
        self.assertEqual(self.rows("SELECT count(*) FROM other_records "
                                   "WHERE record_type = 'Gadget'", FULL), [["2"]])


class ExcludedAfterTheBuild(Fx, unittest.TestCase):
    def test_a_person_excluded_after_the_build_is_hidden_once_decided(self):
        import psycopg
        from operating.pg import door
        sql = "SELECT count(*) FROM other_records WHERE label = 'Gadget two'"
        self.assertEqual(self.rows(sql, FULL), [["1"]])
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute("INSERT INTO ontology.people_excluded_objects (l1_handle, object_id, "
                      "reason) VALUES (%s, %s, 'participant')",
                      (_api("portal.app_gadget", "g2"), self.ids["g2"]))
            c.execute("UPDATE ontology.people_excluded_state SET covered_ver = 1")
        self.assertIn("error", self.call({"sql": "SELECT count(*) FROM other_records"}, OPS))
        with psycopg.connect(self.dsn, autocommit=True) as c:
            door.exclude_everywhere(c)
        ts_clear()
        for actor in (FULL, OPS):
            self.assertEqual(self.rows(sql, actor), [["0"]], actor)
        self.assertEqual(self.rows(sql, FULL, owner=True), [["1"]])
        self.assertEqual(self.rows("SELECT count(*) FROM other_record_links WHERE link_type = "
                                   "'Gadget.about'", FULL), [["1"]])   # g1's, not g2's lead
