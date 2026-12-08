"""Contract census C9, the door's static half: no built-in tile, measure or catalog line names
a raw relation (``sql_views.RAW``: the generic records, their links and type catalog, the build
stamps); the AI's reader is granted them itself (owner 12-08, migration 0118) and no grant path
can hand one to a person's page reader. Derived from the declarations
themselves (the built-in tiles, the measures catalogue, the catalog the model is shown, the
grant functions); no relation is named here beyond the raw ones. The store's half (each
path role's grants as Postgres holds them) is ``operating.tests.test_raw_door_store``.
Evidence label: isolated-fixture (no store, no network).
"""
from __future__ import annotations

import json
import unittest

from operating import measures as M
from operating import measure_sources
from operating import ontology_tools_sql as ts
from operating import ontology_tools_sql_catalog as cat
from operating.pg import generic_views as gv
from operating.pg import sql_views
from operator_api import insights as ins


class _Write:
    """A writer that keeps every statement sent (no store)."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    def execute(self, sql: str, *_a: object) -> None:
        self.sent.append(sql)


def _refused(sql: str) -> bool:
    """Whether the model's plx.sql refuses ``sql`` for naming a raw relation (before any
    store is read: the statement's own names)."""
    tool = ts.SqlTool.__new__(ts.SqlTool)
    try:
        tool._read(None, None, sql, None)
    except ts.ToolError as exc:
        return exc.code == "not_readable"
    except AttributeError:   # past the names check: the store (none here) would be read
        return False
    return False


class RawRelationsStayInternal(unittest.TestCase):
    def test_every_builtin_tile_reads_no_raw_relation(self):
        tiles = json.loads(ins.BUILTIN_FILE.read_text(encoding="utf-8"))["insights"]
        with_sql = [t for t in tiles if t.get("sql")]
        self.assertTrue(with_sql)
        for tile in with_sql:
            sql = M.fill(str(tile["sql"]))
            self.assertFalse(sql_views.reads_raw(sql), tile["id"])
            self.assertFalse(_refused(sql), tile["id"])

    def test_every_measure_reads_no_raw_relation(self):
        measures = M.measures()
        self.assertTrue(measures)
        for mid, m in measures.items():
            texts = [M.from_of(m), *(str(m[k]) for k in ("sql", "where", "rate_where",
                                                           "value", "denominator") if m.get(k))]
            for text in texts:
                self.assertFalse(sql_views.reads_raw(text), mid)
            if m.get("source"):
                self.assertEqual(set(measure_sources.views_of(m)) & set(sql_views.RAW), set(),
                                 mid)
            else:
                self.assertNotIn(m.get("view"), sql_views.RAW, mid)

    def test_the_catalog_offers_no_raw_relation(self):
        offered = set(cat.view_names())
        self.assertTrue(offered)
        self.assertEqual(offered & set(sql_views.RAW), set())
        self.assertEqual(set(cat._dictionary()) & set(sql_views.RAW), set())
        for rules in (cat.RULES, cat.RULES_GENERIC):
            self.assertFalse(sql_views.reads_raw(rules))   # no statement in them
        # owner 12-08: the catalog says where every record is (records, record_links, as
        # captured) beside other_records; it never routes the model away from them
        self.assertNotIn("other_records, not records", cat.RULES_GENERIC)
        self.assertNotIn("other_record_links, not record_links", cat.RULES_GENERIC)
        self.assertNotIn("Prefer a curated view", cat.RULES_GENERIC)
        self.assertNotIn("FIRST", cat.RULES)
        for name in ("records", "record_links", "record_types"):
            self.assertRegex(cat.RULES_GENERIC, rf"\b{name}\b")
        # the contracted views over the generic tables are offered: they are no raw relation
        for name in ("other_records", "other_record_links"):
            self.assertIn(name, offered)
            self.assertNotIn(name, sql_views.RAW)
            self.assertEqual(sql_views.reader_of(sql_views.ROLE, f"biz_sql.{name}"),
                             sql_views.ROLE)
            self.assertFalse(sql_views.reads_raw(f"SELECT 1 FROM {name}"))
            self.assertFalse(_refused(f"SELECT count(*) FROM {name}"))
        self.assertIn("plx.search", cat.RULES)

    def test_the_model_path_names_each_raw_relation_freely(self):
        # owner 12-08 (migration 0118): the reader's grant and the door decide; plx.sql
        # refuses no relation by its name (test_raw_door_store: the grants as held)
        for name in sql_views.RAW:
            for sql in (f"SELECT count(*) FROM {name}",
                        f"SELECT 1 FROM {name} r JOIN {name} o ON true"):
                self.assertFalse(_refused(sql), sql)

    def test_no_grant_path_hands_the_page_reader_a_raw_relation(self):
        # owner 12-08 (migration 0118): the AI's reader reads every guarded relation itself;
        # a person's saved page statements still read the raw ones only through the internal
        # role
        self.assertEqual(sql_views.RAW_INTERNAL_ONLY, frozenset({sql_views.PAGE_ROLE}))
        for reader, internal in sql_views.INTERNAL_OF.items():
            self.assertNotEqual(reader, internal)
            schema = sql_views.guarded_schema() if reader == sql_views.ROLE \
                else sql_views.page_schema()
            to = internal if reader in sql_views.RAW_INTERNAL_ONLY else reader
            for name in sql_views.RAW:
                rel = f"{schema}.{name}"
                for grant in (lambda w: sql_views.grant_select(w, reader, rel),
                              lambda w: sql_views._grant(w, (reader,), f"SELECT ON {rel}"),
                              lambda w: gv._grant(w, reader, rel)):
                    w = _Write()
                    grant(w)
                    granted = [s for s in w.sent if "GRANT SELECT" in s]
                    self.assertTrue(granted, rel)
                    for s in granted:
                        self.assertIn(f"TO {to}'", s, s)
                    if to == reader:
                        self.assertFalse(any("REVOKE" in s for s in w.sent), w.sent)
            # a curated view is still the reader's own
            w = _Write()
            sql_views.grant_select(w, reader, f"{schema}.sales_orders_probe")
            self.assertTrue(any(f"TO {reader}'" in s for s in w.sent), w.sent)
            self.assertFalse(any("REVOKE" in s for s in w.sent), w.sent)

    def test_reads_raw_names_only_a_raw_relation_read(self):
        self.assertTrue(sql_views.reads_raw('SELECT 1 FROM "biz_page".records r'))
        self.assertTrue(sql_views.reads_raw("SELECT 1 FROM a JOIN view_state v ON true"))
        self.assertFalse(sql_views.reads_raw("SELECT a.records FROM attachments a"))
        self.assertFalse(sql_views.reads_raw("SELECT * FROM records_search_probe"))


if __name__ == "__main__":
    unittest.main()
