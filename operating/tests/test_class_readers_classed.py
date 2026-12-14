"""Every business view a reader filters by record class carries ``record_class``.

``measures.record_class_sql`` reads the stored column plain, so a view a reader applies it to
(through ``test_record_sql``, ``bc_pilot_sql`` or ``record_class_sql``) must be registered
``classed``; otherwise the reader's SQL fails on the missing column. Two reads of the same
rule: the source of every non-test reader (a call naming a view, or an alias its FROM/JOIN
binds to one), and the SQL the stated-figure readers build."""
from __future__ import annotations

import importlib
import pkgutil
import re
import unittest
from pathlib import Path

import operating.pg as pg_pkg
from operating.pg import business_views as bv
from operating.pg import cash_reads, po_line_reads, po_price_reads, receivable_reads, stock_reads

ROOT = Path(__file__).resolve().parents[2]
CALL = re.compile(r"\b(?:\w+\.)?(?:test_record_sql|bc_pilot_sql|record_class_sql|_test_record)"
                  r"\(\s*['\"](\w+)['\"]\s*\)")
RELATION = r"(?:FROM|JOIN)\s+(?:[\w{}]+\.)?(\w+)\s+(?:AS\s+)?ALIAS\b"


def _views() -> dict:
    for m in pkgutil.iter_modules(pg_pkg.__path__):
        if m.name.startswith("business_views"):
            importlib.import_module(f"operating.pg.{m.name}")
    return bv.VIEWS


def _sources() -> list[Path]:
    return [p for top in ("operating", "operator_api") for p in sorted((ROOT / top).rglob("*.py"))
            if "tests" not in p.parts and not p.name.startswith("test_")]


def unclassed_reads(sql: str, views: dict) -> list[str]:
    """The views ``sql`` reads the record class of (``coalesce(<rel>.record_class``) that are
    not classed: ``rel`` is the view or the alias its FROM/JOIN binds."""
    bad = []
    for rel in set(re.findall(r"coalesce\((\w+)\.record_class", sql)):
        names = {rel} | set(re.findall(RELATION.replace("ALIAS", re.escape(rel)), sql, re.I))
        bad += [n for n in names if n in views and not views[n].classed]
    return sorted(set(bad))


class ClassReadersClassed(unittest.TestCase):
    def test_every_view_a_reader_classes_is_classed(self) -> None:
        views = _views()
        checked, bad = 0, []
        for path in _sources():
            text = path.read_text(encoding="utf-8")
            for m in CALL.finditer(text):
                rel = m.group(1)
                names = {rel} | set(re.findall(RELATION.replace("ALIAS", re.escape(rel)), text, re.I))
                for name in names & views.keys():
                    checked += 1
                    if not views[name].classed:
                        bad.append(f"{path.relative_to(ROOT)}: {name}")
        self.assertGreater(checked, 20, "the scan no longer finds the readers")
        self.assertEqual(sorted(set(bad)), [], "views read by record class but not classed")

    def test_stated_figure_readers_read_classed_views(self) -> None:
        views = _views()
        for kind in (stock_reads.ITEM, stock_reads.LOT):
            sql = stock_reads._sql(kind, None, False)
            self.assertIn("record_class", sql)
            self.assertEqual(unclassed_reads(sql, views), [], kind)
        self.assertIn("record_class", po_price_reads._SQL)
        self.assertEqual(unclassed_reads(po_price_reads._SQL, views), [])
        for sql in (po_line_reads._SQL, po_line_reads._HEADER):
            self.assertIn("record_class", sql)
            self.assertEqual(unclassed_reads(sql, views), [])
        # receivable_reads._SQL holds (view, statement) pairs (dfa81b6877), cash_reads' statements
        for sql in (*(q[1] for q in receivable_reads._SQL), *cash_reads._SQL):
            self.assertIn("record_class", sql)
            self.assertEqual(unclassed_reads(sql, views), [])

    def test_the_check_catches_an_unclassed_view(self) -> None:
        sql = stock_reads._sql(stock_reads.ITEM, None, False)
        fake = {"stock": bv.View("stock", "", [], lambda rd, d: iter(()), (), ())}
        self.assertEqual(unclassed_reads(sql, fake), ["stock"])


if __name__ == "__main__":
    unittest.main()
