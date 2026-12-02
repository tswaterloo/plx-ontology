"""One tile per catalogue measure (the agreed definitions in ``operating/measures.json``):
none dropped, none twice, each states the catalogue's own definition and runs the
catalogue's own statement, each passes the SQL checker, and each is read ahead after the
declared tiles, for a signed-in reader (never a directory employee's round)."""
from __future__ import annotations

import json
import unittest
from types import SimpleNamespace

from operating import measures as ms
from operating.ontology_tools_sql import ToolError, check
from operator_api import insights as ins


class MeasureTiles(unittest.TestCase):
    def test_every_agreed_measure_has_exactly_one_tile_with_its_own_definition_and_statement(self):
        tiles = {s.id: s for s in ins.declared() if s.id.startswith(ins.MEASURE_TILE)}
        catalogue = ms.measures()
        self.assertEqual(sorted(tiles), sorted(f"{ins.MEASURE_TILE}{n}" for n in catalogue))
        ids = [s.id for s in ins.declared()]
        self.assertEqual(len(ids), len(set(ids)))   # none twice
        for name, entry in catalogue.items():
            tile = tiles[f"{ins.MEASURE_TILE}{name}"]
            self.assertTrue(tile.about.startswith(str(entry["definition"])))
            self.assertEqual(tile.sql, ins.tile_statement(name, entry.get("tile_by") or ("month" if entry.get("date") else None), unchecked=True)[0])
            check(tile.sql)
            self.assertIn(str(entry.get("owner")), tile.group)
            self.assertEqual(tile.scope, "everyone")   # the reader's door decides the rows

    def test_every_built_in_tile_has_an_owner_and_is_in_the_one_registry_or_is_a_people_tile(self):
        """One definition (A9): a built-in tile's statement lives in the registry
        (``measures.reports()``: id, owner = its group, definition) unless it is a people tile
        (a person column or a rolled-up count), which the Team rule cuts per viewer after the
        door and so is not a company-wide report. None is outside both, none without an owner."""
        reports = ms.reports()
        for spec in ins.builtin():
            self.assertTrue(spec.group and spec.group != "Mine", spec.id)       # owner named
            self.assertTrue(spec.about, spec.id)                                # a definition
            people = bool(spec.person or spec.rollup)
            if spec.scope in ("everyone", "full") and not people:
                self.assertIn(spec.id, reports, spec.id)
                self.assertEqual(reports[spec.id]["sql"], ms.fill(spec.sql), spec.id)
            else:
                self.assertTrue(people or spec.scope in ("self", "org"), spec.id)

    def test_a_measure_the_data_cannot_support_keeps_its_tile_and_says_why(self):
        """Not measurable (``requires`` below its fill on the measured data): the tile stays,
        its statement is the measure's own, and it reads the reason, never a figure."""
        from operating import fill_contract
        tiles = {s.id: s for s in ins.declared() if s.id.startswith(ins.MEASURE_TILE)}
        thin = {n for n, m in ms.measures().items() if fill_contract.problems(m, fill_contract.health())}
        self.assertTrue(thin)                       # the data does hold thin measures today
        for name in ms.measures():
            tile = tiles[f"{ins.MEASURE_TILE}{name}"]
            self.assertEqual(bool(tile.unmeasurable), name in thin, name)
            if name in thin:
                self.assertTrue(tile.unmeasurable.startswith("not measurable: "), name)
                with self.assertRaises(ToolError) as e:
                    ms.statement(name)
                self.assertEqual(e.exception.code, "not_measurable")

    def test_each_measure_states_its_definition_owner_version_and_the_day_it_was_set(self):
        """The definition line a measure's tile and answer show: the catalogue records each
        measure's version beside the day it was set, and the version is what it counts
        now; an edit that does not restate both shows no day (never an older one's), and
        a saved or declared tile names no measure."""
        catalogue = ms.measures()
        listed = {e.id: e for e in ins.measure_list()}
        self.assertEqual(sorted(listed), sorted(catalogue))
        for name, entry in catalogue.items():
            self.assertEqual(entry.get("version"), ms.version(entry), name)
            self.assertRegex(str(entry.get("defined_on")), r"^\d{4}-\d{2}-\d{2}$", name)
            got = ins.info(next(s for s in ins.declared()
                                if s.id == f"{ins.MEASURE_TILE}{name}")).measure
            self.assertEqual((got.id, got.definition, got.owner, got.version, got.defined_on),
                             (name, entry["definition"], entry["owner"], entry["version"],
                              entry["defined_on"]))
            self.assertEqual((listed[name].version, listed[name].defined_on),
                             (entry["version"], entry["defined_on"]))
            self.assertEqual(ms.statement(name, unchecked=True)[1]["defined_on"], entry["defined_on"])
        edited = {**catalogue["revenue"], "where": "TRUE"}
        self.assertEqual(ms.defined_on(edited), "")
        self.assertEqual(ms.defined_on({**catalogue["revenue"], "defined_on": "soon"}), "")
        self.assertIsNone(ins.info(next(s for s in ins.builtin())).measure)
        saved = ins.Spec(id="s1", title="t", about="", sql="SELECT 1", chart={}, group="",
                         person="", scope="everyone", saved=True)
        self.assertIsNone(ins.info(saved).measure)

    def test_a_dated_measure_with_no_currency_draws_a_line_by_month_and_the_rest_a_table(self):
        tiles = {s.id: s for s in ins.declared()}
        self.assertEqual(tiles["measure_invoices_issued"].chart.get("kind"), "line")
        self.assertFalse(tiles["measure_revenue"].chart)   # per currency: a table, never mixed currencies on one line
        self.assertFalse(tiles["measure_open_orders"].chart)

    def test_measure_tiles_are_read_ahead_after_every_declared_tile_and_never_for_a_directory_round(self):
        self.assertFalse([s for s in ins.builtin() if s.id.startswith(ins.MEASURE_TILE)])
        specs = list(ins.declared())
        measures = [ins.ref(s) for s in specs if s.id.startswith(ins.MEASURE_TILE)]
        priority = [ins.ref(s) for s in specs if s.id in ins.PRIORITY_TILES]
        first = [ins.ref(s) for s in specs
                 if s.id not in ins.PRIORITY_TILES and not s.id.startswith(ins.MEASURE_TILE)]
        self.assertTrue(measures and priority and first)
        # a saved tile listed last is still read before any measure
        saved = ins.Spec(id="s1", title="Mine", about="", sql="SELECT 1", chart={}, group="",
                         person="", scope="everyone", saved=True)
        got = ins.ahead_refs(specs + [saved])
        self.assertEqual(got, priority + first + ["SELECT 1"] + measures)
        self.assertEqual(ins.ahead_refs(specs + [saved], measures=False),
                         priority + first + ["SELECT 1"])

    def test_the_warm_up_reads_measure_tiles_only_for_a_signed_in_reader(self):
        from unittest import mock
        from types import SimpleNamespace

        class Host(ins.InsightsMixin):
            def _insight_scope(self, reader):
                return (True,)

            def insight_store(self):
                return None

        host, asked = Host(), []
        keeper = SimpleNamespace(ahead=lambda reader, sqls: asked.append(list(sqls)) or [])
        reader = SimpleNamespace(key="k", session=SimpleNamespace(view_as=False))
        with mock.patch.object(Host, "_insight_keeper", lambda self: keeper), \
                mock.patch.object(Host, "_findings_open", staticmethod(lambda r: True)), \
                mock.patch("operator_api.insights_cache.reader_key", lambda r: ("k",)):
            host._insights_ahead(reader)
            host._insights_ahead(reader, later=True)
        tiles = [ins.ref(s) for s in ins.declared() if s.id.startswith(ins.MEASURE_TILE)]
        self.assertTrue(set(tiles) <= set(asked[0]))
        self.assertFalse(set(tiles) & set(asked[1]))
        self.assertTrue(asked[1])

if __name__ == "__main__":
    unittest.main()


class WholeMonths(unittest.TestCase):
    def test_a_dated_tile_by_month_starts_on_the_first_of_a_month_never_365_days_back(self):
        """The numbers check of 12-01 found every dated tile's first month cut short (365 days
        back from today, still labelled as the whole month): a month tile reads whole
        calendar months, the 12 before this one and this one so far."""
        for name, entry in ms.measures().items():
            if not entry.get("date") or (entry.get("tile_by") or "month") != "month":
                continue
            sql, cite = ins.tile_statement(name, "month", unchecked=True)
            self.assertIn("date_trunc('month'", sql, name)
            self.assertNotIn("365", sql, name)
            first = str(cite.get("period", "")).split("(", 1)[-1][:10]
            self.assertTrue(first.endswith("-01"), (name, cite.get("period")))


class Trusted(unittest.TestCase):
    """``measure_checks``: Trusted only when the nightly number check is current and every
    figure it compared for that measure matched; anything else is not verified, with why."""

    NOW = __import__("datetime").datetime(2026, 12, 2, 12, 0, tzinfo=__import__("datetime").timezone.utc)

    def state(self, results=None, **top):
        import json
        import tempfile
        from pathlib import Path
        d = Path(tempfile.mkdtemp())
        (d / "numbers-check").mkdir()
        body = {"checked_at": "2026-12-02T06:20:00Z", "ok": True, "partial": False,
                "total": len(results or []), "results": results or [],
                "measure_versions": {i: ms.version(e) for i, e in ms.measures().items()}, **top}
        (d / "numbers-check" / "status.json").write_text(json.dumps(body))
        return d

    def r(self, id, route, status="match"):
        return {"id": id, "route": route, "status": status, "detail": "page 2, database 1"}

    def test_trusted_only_when_every_figure_of_the_measure_matched_in_a_current_run(self):
        st = self.state([self.r("tile.revenue", "insights/measure_revenue"),
                         self.r("home_card.revenue", "home, insights/measure_revenue"),
                         self.r("tile.late_orders", "insights/measure_late_orders", "mismatch"),
                         self.r("tile.batches_on_hold", "insights/measure_batches_on_hold",
                                "unreadable")])
        got = ins.measure_checks(st, ["revenue", "late_orders", "batches_on_hold", "payables_open"],
                                 now=self.NOW)
        self.assertEqual(got["revenue"].status, "trusted")
        self.assertEqual(got["late_orders"].status, "not_verified")
        self.assertIn("differed", got["late_orders"].why)
        self.assertEqual(got["batches_on_hold"].status, "not_verified")
        self.assertIn("could not be read", got["batches_on_hold"].why)
        self.assertEqual(got["payables_open"].status, "not_verified")   # no check covers it
        self.assertIn("No nightly check", got["payables_open"].why)
        # the card's face says "differs from check" only for a real mismatch, never for a gap
        self.assertIsNone(got["revenue"].result)
        self.assertEqual(got["late_orders"].result, "differs")
        self.assertEqual(got["batches_on_hold"].result, "not_checked")
        self.assertEqual(got["payables_open"].result, "not_checked")

    def test_a_definition_changed_since_the_check_is_not_trusted(self):
        ok = [self.r("tile.revenue", "insights/measure_revenue")]
        for versions in ({"revenue": "v00000000"}, {}):
            st = self.state(ok, measure_versions=versions)
            got = ins.measure_checks(st, ["revenue"], now=self.NOW)["revenue"]
            self.assertEqual(got.status, "not_verified", versions)
            self.assertIn("definition changed", got.why)

    def test_no_run_an_old_run_or_a_failed_run_trusts_nothing(self):
        import datetime as dt
        import tempfile
        from pathlib import Path
        ok = [self.r("tile.revenue", "insights/measure_revenue")]
        cases = {
            "never": Path(tempfile.mkdtemp()),
            "old": self.state(ok),
            "failed": self.state(ok, ok=False, error="the app did not answer"),
            "partial": self.state(ok, partial=True),
            "no time": self.state(ok, checked_at="yesterday"),
        }
        for label, st in cases.items():
            now = self.NOW + (dt.timedelta(hours=40) if label == "old" else dt.timedelta(0))
            got = ins.measure_checks(st, ["revenue"], now=now)["revenue"]
            self.assertEqual(got.status, "not_verified", label)
            self.assertTrue(got.why, label)
        self.assertEqual(ins.measure_checks(None, ["revenue"])["revenue"].status, "not_verified")

    def test_the_measures_list_carries_each_measures_check_and_synonyms(self):
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
        st = self.state([self.r("tile.revenue", "insights/measure_revenue")], checked_at=now)
        listed = {m.id: m for m in ins.measure_list(st)}
        self.assertEqual(listed["revenue"].checked.status, "trusted")
        self.assertIn("sales", listed["revenue"].synonyms)
        self.assertEqual(listed["late_orders"].checked.status, "not_verified")


class BuilderFieldsHidden(unittest.TestCase):
    """12-02 review: a reader who is not the owner or a Team reader is never sent a
    measure's governed SQL or its source table (the page hides them, a hidden field travels)."""

    def test_sql_and_source_are_not_sent_and_the_rest_is_unchanged(self):
        listed = {"scope": "everyone", "items": [{"id": "a"}], "measures": [
            {"id": "revenue", "name": "Revenue", "source": "sales_invoice_lines",
             "sql": "SELECT 1 FROM biz.sales_invoice_lines", "checked": {"status": "trusted"}},
            {"id": "x", "name": "X", "source": "v", "sql": None}]}
        got = ins.hide_builder_fields(listed)
        for mi in got["measures"]:
            self.assertIsNone(mi["sql"])
            self.assertEqual(mi["source"], "")
        self.assertEqual(got["measures"][0]["checked"], {"status": "trusted"})
        self.assertEqual(got["measures"][0]["name"], "Revenue")
        self.assertEqual(got["items"], listed["items"])
        self.assertEqual(listed["measures"][0]["source"], "sales_invoice_lines")   # input untouched
        self.assertEqual(ins.hide_builder_fields({"items": []})["measures"], [])


class ChartStatementSentOnlyToBuilders(unittest.TestCase):
    """12-02 (owner): SQL and table names stay Advanced-only on the server as well. A chart's
    read (the dashboard stream, one chart, one chart re-read with filters) carries its statement
    and the views parsed from it only to the owner or a Team reader; everyone else gets the
    rows, the chart and the words."""

    def client(self, owner: bool):
        from fastapi.testclient import TestClient
        from operator_api.app import create_app
        from operator_api.auth import DevAuth, fixture_identity
        from operator_api.mock import MockBackend
        read = {"id": "t1", "title": "Revenue", "sql": "SELECT month FROM biz.sales_invoice_lines",
                "work": {"views": ["sales_invoice_lines"], "filters": [], "more_filters": 0},
                "columns": ["month"], "rows": [["2026-11"]], "people": [None], "row_count": 1,
                "truncated": False, "read_at": "2026-12-02T00:00:00Z"}

        class Dashboard(MockBackend):
            def _is_owner(self, who):
                return owner

            def insights_list(self, who):   # pragma: no cover - only its presence is checked
                raise AssertionError("not read")

            def insights_stream(self, who, eager=None, ids=None):
                yield {"list": {"items": [{"id": "t1"}], "measures": []}}
                yield {"id": "t1", "result": dict(read)}

            def insight_result(self, who, iid, again, stored_only=True):
                return SimpleNamespace(model_dump=lambda mode="json": dict(read))

            def insight_filtered(self, who, iid, edits):
                return SimpleNamespace(model_dump=lambda mode="json": dict(read))

        app = create_app(Dashboard(), DevAuth(fixture_identity("plx", ["staff:demo"]), mode="mock"),
                         secure_cookie=False)
        c = TestClient(app, base_url="http://testserver")
        self.assertEqual(c.post("/api/auth/dev-login", json={}).status_code, 200)
        return c

    def reads(self, c) -> list:
        import json as _json
        streamed = [_json.loads(x) for x in c.get("/api/insights/all/stream").text.splitlines()]
        return [streamed[1]["result"], c.get("/api/insights/t1").json(),
                c.get("/api/insights/t1?live=true").json(),
                c.post("/api/insights/t1/filtered", json={"edits": [{"index": 0, "text": None}]}).json()]

    def test_staff_get_rows_without_the_statement_and_builders_get_both(self):
        for got in self.reads(self.client(owner=False)):
            self.assertEqual(got["sql"], "")
            self.assertIsNone(got["work"])
            self.assertNotIn("sales_invoice_lines", json.dumps(got))
            self.assertEqual(got["rows"], [["2026-11"]])
        for got in self.reads(self.client(owner=True)):
            self.assertIn("biz.sales_invoice_lines", got["sql"])
            self.assertEqual(got["work"]["views"], ["sales_invoice_lines"])
