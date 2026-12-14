"""A tile's card is the model's own choice of presentation, bound to the results its answer
read (``operator_api.tile_presentation``): the run takes the ```tile block out of the answer's
words, prints every figure and row from the session's results, and refuses (said, never
silent) a choice it cannot bind. Driven through ``simple_ask.run`` and ``answer_payload``,
the path a tile's ask takes."""
from __future__ import annotations

import json
import unittest
from types import SimpleNamespace

from operating.agent_session import AgentRun
from operator_api import simple_ask as sa
from operator_api import tile_presentation as tp
from operator_api.tests.test_simple_ask import OCT, sql

RID = "sql://0123456789abcdef0123"


def _run(final_text, events=(OCT,), tile=True):
    class Agent:
        def run(self, prompt, host):
            return AgentRun(events=list(events), final_text=final_text,
                            usage={"subtype": "success"})
    asker = SimpleNamespace(_host_for=lambda s: SimpleNamespace(close=lambda: None),
                            _agent_for=lambda on: Agent())
    ran = sa.run(asker, object(), "How much did we invoice in October?", tile=tile,
                 context=tp.PROMPT_LINES if tile else ())
    return ran, sa.answer_payload(ran, "q", "c1", 10, "a" * 24)


def _block(**choice):
    return "```tile\n" + json.dumps(choice) + "\n```"


class TilePresentationTest(unittest.TestCase):
    def test_a_figure_is_printed_from_its_result_and_the_block_leaves_the_words(self):
        ran, payload = _run(
            f"October was {{{{{RID}#row=0.total}}}} in CAD.\n\n" + _block(
                show="figure", title="Revenue invoiced", area="finance",
                figure=f"{{{{{RID}#row=0.total}}}}", period="October",
                chart={"type": "bar", "result": RID, "x": "currency", "y": ["total"]}))
        self.assertNotIn("```tile", ran.text)
        self.assertNotIn("Revenue invoiced", ran.text)
        p = payload.presentation
        self.assertEqual((p.show, p.title, p.period, p.area), ("figure", "Revenue invoiced",
                                                               "October", "finance"))
        self.assertIn("703,058.44", p.figure)
        # the number and currency the cell holds, for the card to format (never the words
        # read back)
        self.assertEqual((p.figure_value.number, p.figure_value.currency), ("703058.44", "CAD"))
        self.assertEqual(p.chart.labels, ["CAD", "USD"])
        self.assertEqual(p.chart.series[0].values, [703058.44, 701688.25])
        self.assertIsNone(p.refused)

    def test_an_answer_that_draws_a_chart_still_finishes_with_its_card(self):
        # 12-08 dev: a tile whose answer drew a chart broke while it was put together
        ran, payload = _run(
            "By currency:\n```chart\n" + json.dumps(
                {"type": "bar", "title": "October", "result": RID, "x": "currency",
                 "y": ["total"]}) + "\n```\n" + _block(
                show="series", title="October by currency",
                chart={"type": "bar", "result": RID, "x": "currency", "y": ["total"]}))
        self.assertIsNone(ran.failure)
        self.assertEqual(len(payload.charts), 1)
        self.assertEqual(payload.presentation.show, "series")
        self.assertEqual(payload.presentation.chart.labels, ["CAD", "USD"])

    def test_a_typed_figure_no_result_holds_refuses_the_card_and_says_why(self):
        _ran, payload = _run("October was 703,058.44 CAD.\n" + _block(
            show="figure", title="Revenue", figure="1,250,000.00"))
        self.assertIsNone(payload.presentation.show)
        self.assertIn("figure", payload.presentation.refused)

    def test_an_optional_line_with_an_untraced_figure_is_left_off_and_named(self):
        _ran, payload = _run("October was 703,058.44 CAD.\n" + _block(
            show="figure", title="Revenue", figure=f"{{{{{RID}#row=0.total}}}}",
            compare="up 12.5% on September", direction="up"))
        p = payload.presentation
        self.assertEqual(p.show, "figure")
        self.assertIsNone(p.compare)
        self.assertEqual(p.left_off, ["compare"])
        # a figure written around its reference is printed, never given a bare number
        _ran, payload = _run("October was 703,058.44 CAD.\n" + _block(
            show="figure", title="Revenue", figure=f"about {{{{{RID}#row=0.total}}}}"))
        self.assertIsNone(payload.presentation.figure_value)
        self.assertIn("703,058.44", payload.presentation.figure)

    def test_a_list_holds_every_row_of_its_table_at_any_size(self):
        for n in (1, 10, 60):
            rows = [[f"PO{1000 + i}", f"Supplier {i}", f"{i}.50"] for i in range(n)]
            events = [sql(rows, columns=("po_number", "supplier", "total"))]
            _ran, payload = _run("These are late.\n" + _block(
                show="list", title="Late purchase orders",
                table=f"{{{{table({RID}; po_number, supplier, total)}}}}"), events=events)
            table = payload.presentation.table
            self.assertEqual(len(table.rows), n, n)
            self.assertIsNone(payload.presentation.note)
            self.assertEqual([r[0] for r in table.rows], [r[0] for r in rows])
            self.assertEqual(len(table.columns), 3)

    def test_a_choice_it_cannot_read_is_refused_whole(self):
        figure = f"{{{{{RID}#row=0.total}}}}"
        for bad, kind in (
                ("```tile\nnot json\n```", "not one JSON object"),
                (_block(show="gauge", title="x", figure=figure), "no presentation"),
                (_block(show="figure", title="x", figure=figure, direction="sideways"),
                 "may hold"),
                (_block(show="series", title="x"), "left out"),
                (_block(show="series", title="x", chart={
                    "type": "line", "result": "sql://ffffffffffffffffffff", "x": "currency",
                    "y": ["total"]}), "chart could not be drawn"),
                (_block(show="list", title="x", table="the rows"), "one table")):
            _ran, payload = _run("October was 703,058.44 CAD.\n" + bad)
            self.assertIn(kind, payload.presentation.refused, bad)
            self.assertIsNone(payload.presentation.show, bad)

    def test_a_visual_carries_one_note_line_printed_from_its_results(self):
        _ran, payload = _run("These are late.\n" + _block(
            show="list", title="Late purchase orders",
            table=f"{{{{table({RID}; currency, total)}}}}",
            note=f"October CAD was {{{{{RID}#row=0.total}}}}; the rest are estimates."))
        self.assertIn("703,058.44", payload.presentation.note)
        _ran, payload = _run("These are late.\n" + _block(
            show="list", title="Late", table=f"{{{{table({RID}; currency, total)}}}}",
            note="37 of them are 41.5% late"))
        self.assertIsNone(payload.presentation.note)          # untraced: left off, named
        self.assertEqual(payload.presentation.left_off, ["note"])

    def test_a_key_no_card_shows_is_left_off_and_named_and_the_rest_binds(self):
        _ran, payload = _run("October was 703,058.44 CAD.\n" + _block(
            show="figure", title="Revenue", figure=f"{{{{{RID}#row=0.total}}}}",
            figure_label="late POs", filter="open"))
        p = payload.presentation
        self.assertEqual(p.show, "figure")
        self.assertIn("703,058.44", p.figure)
        self.assertEqual(p.left_off, ["unknown: figure_label", "unknown: filter"])

    def test_only_a_tile_run_takes_a_block_and_asks_for_one(self):
        # an Ask that is no tile is never shaped as a card (and never told about one)
        ran, payload = _run("October was 703,058.44 CAD.", tile=False)
        self.assertIsNone(ran.presentation)
        self.assertIsNone(payload.presentation)
        ran, payload = _run("October was 703,058.44 CAD.")   # a tile run with no block
        self.assertIsNone(payload.presentation)
        self.assertTrue(any("```tile" in line for line in tp.PROMPT_LINES))

    def test_a_tile_run_is_told_the_persons_card_preference_and_its_look_is_new(self):
        """12-09 owner: the card shows only what the answer is sure of; what is unsure, the
        edge cases and the assumptions go in the whole answer it opens to. It reaches the
        model as the person's preference (who decides: the person), never as a rule about
        what data means, and the answers made before it carry the older look."""
        self.assertIn(tp.PREFERENCE_LINE, tp.PROMPT_LINES)
        self.assertIn("their preference", tp.PREFERENCE_LINE)
        self.assertIn("assumptions", tp.PREFERENCE_LINE)
        for word in ("late", "pilot", "measure", "remainder", "exclude"):
            self.assertNotIn(word, tp.PREFERENCE_LINE.lower())
        self.assertGreaterEqual(tp.LOOK, 3)


if __name__ == "__main__":
    unittest.main()
