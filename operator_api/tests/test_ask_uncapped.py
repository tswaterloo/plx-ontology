"""The Ask has no caps but permissions and no steering (owner 12-08): its prompt states what
data exists and where, never how to think; its reads run under one safety ceiling; its agent
has no tool-call or error-streak stop; plx.sql can query an earlier result further and its
schema list follows L1's reach seam (Postgres grants still decide every read)."""
from __future__ import annotations

import re
import types
import unittest
from unittest import mock

from operating import agent_definitions as ad
from operating import ontology_tools_search as search
from operating import ontology_tools_sql as sql
from operating import ontology_tools_sql_limits as limits
from operating import runaway
from operating.ontology_tools_identity import ToolError
from operating.ontology_tools_sql_check import check
from operating.ontology_tools_sql_rows import RESULTS, _actor_key
from operating.pg import sql_views
from operator_api import simple_ask as sa


def _actor(*principals: str) -> object:
    return types.SimpleNamespace(tenant="plx", principals=set(principals))


class PromptStatesDataNotMethod(unittest.TestCase):
    def test_prompt_holds_no_definitions_measures_or_recipes(self) -> None:
        prompt = sa.system_prompt()
        self.assertIn(sa.DATA, prompt)
        self.assertNotIn("Cleaned views", prompt)
        self.assertIn("The source systems (plx.sql, schema.relation)", prompt)
        self.assertIn("The captures (plx.sql, bare names)", prompt)
        # no measure catalogue, no definitions, no routing words, no step method
        self.assertNotIn("Definitions:", prompt)
        self.assertNotIn("Measures (plx.sql", prompt)
        self.assertNotIn("How to work", prompt)
        for steer in (r"\bFIRST\b", r"\bfollows its measure\b", r"\bPrefer\b",
                      r"\bAnswer directly\b", r"\bBefore reading\b", r"second, independent",
                      r"\bThen write the answer\b", r"\bKeep reading\b"):
            self.assertIsNone(re.search(steer, prompt), steer)
        self.assertEqual(sa.DEEP_METHOD, "The person asked you to think this one through.")

    def test_question_goes_in_verbatim_with_no_host_reading_of_the_thread(self) -> None:
        asked = "  and theirs in NOVEMBER?? "
        history = [types.SimpleNamespace(role="user", text="What did Acme owe?"),
                   types.SimpleNamespace(role="assistant", text="CA$1,200 on 3 invoices.")]
        made = sa.task(asked, history)
        self.assertTrue(made.endswith("Question: " + asked))
        self.assertNotIn("Active Thread State", made)
        self.assertNotIn("resolve follow-up", made)

    def test_model_and_effort_are_settings(self) -> None:
        env = {sa.MODEL_ENV: "claude-sonnet-5-5", sa.EFFORT_ENV: "high"}
        self.assertEqual(sa.settings(env), ("claude-sonnet-5-5", "high"))
        self.assertEqual(sa.settings({}), (sa.MODEL, sa.EFFORT))
        # an unknown name or level falls back, never reaches the CLI as typed
        self.assertEqual(sa.settings({sa.MODEL_ENV: "x; rm -rf /"})[0], sa.MODEL)
        self.assertEqual(sa.effort({sa.EFFORT_ENV: "ultra"}), sa.EFFORT)

    def test_no_pattern_prereads(self) -> None:
        self.assertFalse(sa.PREREADS)


class OneSafetyCeiling(unittest.TestCase):
    def test_every_read_bound_is_the_runaway_ceiling(self) -> None:
        for name in ("ATTACH_FIRST_MS", "WIDEN_MS", "SP_NAMES_MS", "RECORDS_MS",
                     "RECORDS_SUBLEG_MS", "SP_TEXT_MAX_MS", "SP_ANY_TEXT_MAX_MS",
                     "SQL_READ_TIMEOUT_MS_DEFAULT", "COMMS_MAIL_TIMEOUT_MS_DEFAULT",
                     "COMMS_SOURCE_TIMEOUT_MS_DEFAULT"):
            self.assertEqual(getattr(limits, name), runaway.RUNAWAY_MS, name)
        for name in ("ATTACH_WAIT_FULL_SECONDS", "ATTACH_WAIT_FEW_SECONDS",
                     "ATTACH_PAGE_SECONDS", "MEANING_WAIT_SECONDS", "COUNT_SECONDS"):
            self.assertEqual(getattr(limits, name), runaway.RUNAWAY_SECONDS, name)
        self.assertGreaterEqual(runaway.RUNAWAY_SECONDS, 600)   # minutes, not seconds
        # statement < leg < whole search < the Ask's hung-session guard
        self.assertLess(runaway.RUNAWAY_SECONDS, search.MAIL_SOURCE_TIMEOUT_DEFAULT_SECONDS)
        self.assertLess(search.MAIL_SOURCE_TIMEOUT_DEFAULT_SECONDS,
                        search.OUTER_TIMEOUT_DEFAULT_SECONDS)
        self.assertLess(search.OUTER_TIMEOUT_DEFAULT_SECONDS, sa.SECONDS)
        # the env override is clamped to the ceiling, 0 still means none
        self.assertEqual(limits._sql_read_timeout_ms({limits.SQL_READ_TIMEOUT_ENV: "1e12"}),
                         limits.SQL_READ_TIMEOUT_MS_DEFAULT)
        self.assertEqual(limits._sql_read_timeout_ms({limits.SQL_READ_TIMEOUT_ENV: "9999999999"}),
                         runaway.RUNAWAY_MS)
        self.assertEqual(limits._sql_read_timeout_ms({limits.SQL_READ_TIMEOUT_ENV: "0"}), 0)

    def test_a_slow_statement_is_not_refused(self) -> None:
        slow = ("SELECT e.handle FROM emails e JOIN attachments a "
                "ON e.handle LIKE '%' || a.message_ref || '%'")
        self.assertEqual(check(slow), slow)


class AskAgentHasNoStop(unittest.TestCase):
    def test_no_call_or_error_streak_stop(self) -> None:
        d = ad.load().get("plx.agent.ask")
        self.assertEqual(d.limits, {"max_tool_calls": None, "max_consecutive_errors": None})
        run = ad.AgentRun(d, served=frozenset(d.tools), plan_tools=frozenset())
        for _ in range(1200):
            run.record("plx.sql", error=True, host_code=False)
        self.assertIsNone(run.stop_reason)
        # a tool outside the definition is still refused (permissions stay)
        self.assertIsNotNone(run.refusal("plx.act", None, host_code=False))

    def test_other_agents_keep_their_limits(self) -> None:
        others = [a for a in ad.load().agents.values() if a.id != "plx.agent.ask"]
        self.assertTrue(others)
        for a in others:
            self.assertTrue(all(v is not None for v in a.limits.values()), a.id)

    def test_a_null_limit_must_not_be_a_stop_condition(self) -> None:
        doc = ad.document()
        entry = next(a for a in doc["agents"] if a["id"] == "plx.agent.ask")
        bad = {**entry, "stop": {**entry["stop"], "when": ["max_tool_calls"]}}
        with self.assertRaises(ad.AgentDefinitionError):
            ad._definition(bad)


class QueryAnEarlierResult(unittest.TestCase):
    def setUp(self) -> None:
        self.me, self.other = _actor("oid:me"), _actor("oid:other")
        RESULTS.put("a" * 20, {"actor": _actor_key(self.me), "said":
                               "SELECT customer, amount FROM sales_invoices;",
                               "sql": "served", "columns": [], "rows": []})
        RESULTS.put("b" * 20, {"actor": _actor_key(self.me), "said": None,
                               "columns": [], "rows": []})

    def test_the_result_becomes_a_cte_and_is_checked_whole(self) -> None:
        made = sql.over_statement("sql://" + "a" * 20,
                                  "SELECT customer, sum(amount) FROM result GROUP BY 1",
                                  self.me)
        self.assertEqual(made, "WITH result AS (\nSELECT customer, amount FROM sales_invoices"
                               "\n)\nSELECT customer, sum(amount) FROM result GROUP BY 1")
        self.assertEqual(check(made), made)
        withed = sql.over_statement("sql://" + "a" * 20,
                                    "with t as (select * from result) select count(*) from t",
                                    self.me)
        self.assertTrue(withed.startswith("WITH result AS ("))
        self.assertIn("),\nt as (select * from result)", withed)
        check(withed)

    def test_another_readers_result_or_none_is_refused(self) -> None:
        with self.assertRaises(ToolError) as got:
            sql.over_statement("sql://" + "a" * 20, "SELECT 1 FROM result", self.other)
        self.assertEqual(got.exception.code, "not_found")
        with self.assertRaises(ToolError):
            sql.over_statement("sql://" + "c" * 20, "SELECT 1 FROM result", self.me)
        with self.assertRaises(ToolError) as got:
            sql.over_statement("sql://" + "b" * 20, "SELECT 1 FROM result", self.me)
        self.assertEqual(got.exception.code, "invalid_request")

    def test_over_goes_with_sql_only(self) -> None:
        tool = sql.SqlTool(types.SimpleNamespace())
        out = tool.call(sql.TOOL_NAME, {"describe": True, "over": "sql://" + "a" * 20}, self.me)
        self.assertEqual(out["error"]["code"], "invalid_request")


class ReachSeam(unittest.TestCase):
    def test_without_a_reach_hook_only_the_guarded_views(self) -> None:
        self.assertFalse(hasattr(sql_views, sql.REACH_HOOK))   # L1 added none
        self.assertEqual(sql.reach().schemas, ())
        with self.assertRaises(ToolError):
            check("SELECT 1 FROM biz.gl_postings", schemas=frozenset({"biz", "biz_sql"}),
                  allowed_schema=("biz_sql", *sql.reach().schemas))

    def test_raw_relations_are_not_refused_by_name(self) -> None:
        tool = sql.SqlTool.__new__(sql.SqlTool)
        for name in sql_views.RAW:
            with self.assertRaises(AttributeError):   # past every name check: the store
                tool._read(None, None, f"SELECT count(*) FROM {name}", None)

    def test_l1_reach_opens_the_schemas_it_names_and_no_other(self) -> None:
        hook = lambda: {"schemas": ["BIZ"]}  # noqa: E731
        with mock.patch.object(sql_views, sql.REACH_HOOK, hook, create=True):
            got = sql.reach()
            self.assertEqual(got.schemas, ("biz",))
            text = "SELECT sum(amount) FROM biz.gl_postings"
            self.assertEqual(check(text, schemas=frozenset({"biz", "biz_sql", "plx_state"}),
                                   allowed_schema=("biz_sql", *got.schemas)), text)
            with self.assertRaises(ToolError):
                check("SELECT 1 FROM plx_state.secrets",
                      schemas=frozenset({"biz", "biz_sql", "plx_state"}),
                      allowed_schema=("biz_sql", *got.schemas))



class WorkingSaysWhereRowsWereRead(unittest.TestCase):
    def test_standby_and_its_lag_or_the_primary_and_why_reach_the_sources_panel(self) -> None:
        from operator_api import models as m

        def ev(rid: str, dao: dict) -> dict:
            return {"type": "tool_call", "name": "plx.sql", "arguments": {"sql": "SELECT 1"},
                    "result": {"result": f"sql://{rid}", "columns": ["n"],
                               "rows": [{"cite": f"sql://{rid}#row=0", "cells": [1]}],
                               "row_count": 1, "views": [], "data_as_of": dao}}
        tables = sa.cited([
            ev("1" * 20, {"read_from": "standby", "as_of": "2026-12-08T12:00:00",
                          "standby_lag_seconds": 3.5}),
            ev("2" * 20, {"read_from": "primary", "as_of": "2026-12-08T12:00:00",
                          "note": "read on the primary: the standby lags"}),
            ev("3" * 20, {"read_from": "elsewhere"})])
        self.assertEqual((tables[0]["read_from"], tables[0]["standby_lag_seconds"]),
                         ("standby", 3.5))
        self.assertEqual((tables[1]["read_from"], tables[1]["read_note"]),
                         ("primary", "read on the primary: the standby lags"))
        self.assertNotIn("read_from", tables[2])   # an unknown place is never shown as one
        for t in tables:
            m.CitedTable(**t)


class AssumptionsAreShown(unittest.TestCase):
    """Owner 12-08: with no fixed definitions the answer lists the choices it rests on."""

    def test_the_prompt_describes_them_as_what_the_person_needs_to_see(self) -> None:
        from operator_api import ask_blocks
        prompt = sa.system_prompt()
        self.assertIn(ask_blocks.ASSUMPTIONS_LINE, prompt)
        self.assertIn("the person needs to see", ask_blocks.ASSUMPTIONS_LINE)

    def test_taken_out_of_the_text_and_carried_to_the_extras_and_charts(self) -> None:
        from operator_api import ask_blocks
        from operator_api import models as m
        text = ("Revenue was 1.07M.\n```assumptions\n[\"Revenue: GL 311* net of credits\", "
                "\"November in New York time\", \"Revenue: GL 311* net of credits\"]\n```\n")
        shown, got = ask_blocks.take_assumptions(text)
        self.assertEqual(shown, "Revenue was 1.07M.")
        self.assertEqual(got, ["Revenue: GL 311* net of credits", "November in New York time"])
        extras = m.AnswerExtras(**sa._with_assumptions(None, got))
        self.assertEqual(extras.assumptions, got)
        self.assertIsNone(sa._with_assumptions(None, []))
        # an unreadable block stays as written (never lost, never guessed)
        for bad in ("```assumptions\nnot json\n```", "```assumptions\n[1, 2]\n```",
                    "```assumptions\n{\"other\": [\"x\"]}\n```"):
            self.assertEqual(ask_blocks.take_assumptions("A.\n" + bad), ("A.\n" + bad, []))

    def test_why_this_answer_is_the_models_own_and_reaches_the_extras(self) -> None:
        """Owner 12-09: why this answer, in the model's words, beside its assumptions; asked
        of the Ask only (a draft or job session prints no extras)."""
        from operator_api import ask_blocks
        from operator_api import models as m
        self.assertIn(ask_blocks.WHY_LINE, sa.system_prompt())
        self.assertNotIn(ask_blocks.WHY_LINE, sa.system_prompt(blocks=False))
        text = ("Chase Azelis first.\n```why\n[\"Only late item blocking a customer order\"]\n```\n"
                "```assumptions\n[\"About 1 kg per litre\"]\n```\n")
        made = sa.compose(text, [], [])
        self.assertEqual(made.text, "Chase Azelis first.")
        self.assertEqual(made.why, ["Only late item blocking a customer order"])
        extras = m.AnswerExtras(**sa._with_assumptions(None, made.assumptions, made.why))
        self.assertEqual((extras.why, extras.assumptions),
                         (["Only late item blocking a customer order"], ["About 1 kg per litre"]))
        self.assertEqual(m.AnswerExtras(**sa._with_assumptions(None, [], ["W"])).assumptions, [])
        bad = "```why\nnot json\n```"
        self.assertEqual(ask_blocks.take_why("A.\n" + bad), ("A.\n" + bad, []))



class LivePrimaryIsProtected(unittest.TestCase):
    """Coordinator 12-08 (system protection, never a reasoning limit): a read on the standby
    keeps the 30-minute ceiling; one that falls back to the live primary gets 5 minutes and
    one costly slot, and a cut says why; one Ask session stops at 2 hours, said plainly."""

    def tearDown(self) -> None:
        runaway.read_on("standby")

    def test_ceilings_by_where_the_read_runs(self) -> None:
        runaway.read_on("standby")
        self.assertEqual(runaway.cap_ms(runaway.RUNAWAY_MS), runaway.RUNAWAY_MS)
        self.assertEqual(runaway.cap_ms(0), 0)
        self.assertEqual(runaway.costly_slots(sql.FULL_COSTLY_SLOTS), sql.FULL_COSTLY_SLOTS)
        runaway.read_on("primary", "the standby could not be reached (OperationalError)")
        self.assertEqual(runaway.PRIMARY_MS, 300_000)
        for ms in (runaway.RUNAWAY_MS, 0, 10**9):
            self.assertEqual(runaway.cap_ms(ms), 300_000, ms)
        self.assertEqual(runaway.cap_ms(2_000), 2_000)
        self.assertEqual(runaway.costly_slots(sql.FULL_COSTLY_SLOTS), 1)

    def test_one_costly_slot_on_the_primary(self) -> None:
        tried: list[int] = []

        class Pg:
            def execute(self, _q, args):
                tried.append(args[1])
                return types.SimpleNamespace(fetchone=lambda: (False,))
        runaway.read_on("primary", "no standby is set for the Ask's reads")
        with self.assertRaises(sql._NoSlot):
            sql._costly_slot(Pg())
        self.assertEqual(tried, [0])
        tried.clear()
        runaway.read_on("standby")
        with self.assertRaises(sql._NoSlot):
            sql._costly_slot(Pg())
        self.assertEqual(len(tried), sql.FULL_COSTLY_SLOTS)

    def test_a_cut_says_where_and_why(self) -> None:
        runaway.read_on("primary", "the standby could not be reached (OperationalError)")
        err = sql.cut_short(300)
        self.assertEqual(err.code, "query_timeout")
        for said in ("standby copy was not available", "OperationalError",
                     "live database", "5 minutes", "not in this answer"):
            self.assertIn(said, err.message)
        gap = limits.apply_subleg_gaps({}, "records", ["typed"], [])["gaps"][0]["detail"]
        self.assertIn("live database", gap)
        runaway.read_on("standby")
        self.assertIn("safety ceiling (30 minutes)", sql.cut_short(1800).message)
        self.assertNotIn("live database", limits.apply_subleg_gaps(
            {}, "records", ["typed"], [])["gaps"][0]["detail"])

    def test_the_session_ceiling_is_a_setting_and_said_plainly(self) -> None:
        self.assertEqual(runaway.session_seconds({}), 7200.0)
        self.assertEqual(runaway.session_seconds({runaway.SESSION_ENV: "5400"}), 5400.0)
        for bad in ("0", "-5", "nan", "inf", "soon"):
            self.assertEqual(runaway.session_seconds({runaway.SESSION_ENV: bad}), 7200.0, bad)
        self.assertIn("ran 2 hours", sa.TIMEOUT_WORDS.format(hours=sa._ran_for(7200)))
        self.assertEqual(sa._ran_for(5400), "90 minutes")
        from operator_api import serving
        self.assertGreater(serving.ASK_TIMEOUT_SECONDS, sa.SECONDS)
        self.assertLess(search.OUTER_TIMEOUT_DEFAULT_SECONDS, sa.SECONDS)

    def test_facts_state_capture_grain_and_time_not_join_advice(self) -> None:
        self.assertIn("emails is one row per message", sa.FACTS)
        self.assertIn("teams_messages.created_at", sa.FACTS)
        self.assertNotIn("stock.product_handle = sales_order_lines.product_handle", sa.FACTS)
        self.assertNotIn("LEFT JOIN", sa.FACTS)


if __name__ == "__main__":
    unittest.main()
