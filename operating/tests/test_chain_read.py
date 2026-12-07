"""``plx.sql {"chain": ...}`` (Ask spec 16.10 mechanism 2) at its boundary: a record followed
through its links both ways in one read, as each reader's door allows, over the generic
fixture (``test_generic_views``) plus hubs of 1, 10 and 60 linked records.

Checked: a handle and a number each find the record; every linked record is a row once (none
lost, none twice at N = 1, 10, 60), cited and paged; the profile and ``chain.reached`` give the
exact counts; hop 2 walks a neighbour's links; a guess-tier link is listed with its tier and
not walked from; a number that fits two records returns both and walks neither until a party
or a type picks one; a reader sees no record or link its door hides; unknown input and a
record that is not there fail closed with a typed error."""
from __future__ import annotations

import json
import time
import unittest
from unittest import mock

from ontology.json_contract import validate
from operating import ontology_tools_sql as ts
from operating import ontology_tools_sql_rows as rows_mod
from operating.tests import test_generic_views as tgv
from operating.tests.test_generic_views import FULL, NOBODY, OPS, Fixture, obj
from tests import test_ontology_tools_evidence as ev


_BUILD = tgv.build


def build_with_hubs():
    s, ids = _BUILD()
    hubs = {}
    for n in (1, 10, 60):
        hubs[n] = obj(s, "Customer", "portal.app_customer", f"hub{n}",
                      {"name": f"Hub {n}", "code": f"H{n}"})
        for k in range(n):
            t = obj(s, "MCTask", "mission_control.tasks", f"h{n}-{k}",
                    {"title": f"Hub task {n}-{k}", "status": "open", "due": "2026-11-20"},
                    audience="api:mc.tasks", handle=f"mc://tasks/h{n}-{k}")
            s.link(f"hl{n}-{k}", "MCTask.about", t, hubs[n], "corroborated")
    # a guess: hub L --lead-- task L --about--> hub Z (the second hop must not follow it)
    hubs["L"] = obj(s, "Customer", "portal.app_customer", "hubL", {"name": "Hub L"})
    hubs["Z"] = obj(s, "Customer", "portal.app_customer", "hubZ", {"name": "Hub Z"})
    guess = obj(s, "MCTask", "mission_control.tasks", "lead1", {"title": "Guessed task",
                                                                 "status": "open"},
                audience="api:mc.tasks", handle="mc://tasks/lead1")
    s.link("lg1", "MCTask.about", guess, hubs["L"], "lead")
    s.link("lg2", "MCTask.about", guess, hubs["Z"], "corroborated")
    for tag, job in (("a", "Alpha job"), ("b", "Beta job")):   # one name, two unlinked records
        twin = obj(s, "Customer", "portal.app_customer", f"twin{tag}", {"name": "Twin Co"})
        t = obj(s, "MCTask", "mission_control.tasks", f"twin-{tag}", {"title": job,
                                                                       "status": "open"},
                audience="api:mc.tasks", handle=f"mc://tasks/twin-{tag}")
        s.link(f"tw-{tag}", "MCTask.about", t, twin, "corroborated")
    lead = [obj(s, "Customer", "portal.app_customer", f"lead{c}", {"name": "Lead Co"})
            for c in "ab"]
    s.link("ld-same", "Customer.same_record_as", lead[0], lead[1], "lead")
    for c, o in zip("ab", lead):
        t = obj(s, "MCTask", "mission_control.tasks", f"lead-{c}", {"title": f"Lead job {c}",
                                                                     "status": "open"},
                audience="api:mc.tasks", handle=f"mc://tasks/lead-{c}")
        s.link(f"ld-{c}", "MCTask.about", t, o, "corroborated")
    s.conn.commit()
    return s, ids


class ChainRead(Fixture, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with mock.patch.object(tgv, "build", build_with_hubs):
            super().setUpClass()

    def chain(self, args, actor=FULL):
        out = self.call({"chain": args} if isinstance(args, str) else args, actor)
        if "error" not in out:
            self.assertEqual(validate(out, ts._CONTRACT["output"], root=ev.CONTRACTS), [],
                             json.dumps(out)[:1500])
        return out

    @staticmethod
    def cells(out):
        text = lambda v: v["untrusted_text"] if isinstance(v, dict) else v  # noqa: E731
        return [dict(zip(out["columns"], [text(c) for c in r["cells"]])) for r in out["rows"]]

    def test_the_record_card_is_the_chain_at_one_hop_and_says_what_it_could_not_look_up(self):
        """ASK-GENIE 20 #3: ``{"record": X}`` answers where X is in one read: hop 0 the record
        with its declared facts, hop 1 its linked records (the chain read at one hop, same
        rows for the same reader), and ``card`` for the messages naming it, which here (no
        mail or Teams views in this fixture) is said unavailable, never an empty list; a
        number that fits unlinked records is not walked and looks up no messages; party and
        type go with it; hops does not; a reader's door hides what it hides."""
        card = self.call({"record": "IN-2"}, FULL)
        self.assertNotIn("error", card, card)
        want = self.chain({"chain": "IN-2", "hops": 1})
        self.assertEqual(self.cells(card), self.cells(want))
        self.assertEqual(card["card"]["records_named"], 1)
        self.assertIn("messages_unavailable", card["card"])
        self.assertIn("card.newest", card["note"])
        twin = self.call({"record": "Twin Co"}, FULL)
        self.assertTrue(twin["chain"]["ambiguous"])
        self.assertEqual(twin["card"]["records_named"], 0)
        self.assertIn("note", twin["card"])
        picked = self.call({"record": "Twin Co", "party": "Alpha job"}, FULL)
        self.assertFalse(picked["chain"]["ambiguous"])
        self.assertEqual(self.call({"record": "IN-2", "hops": 2}, FULL)["error"]["code"],
                         "invalid_request")
        self.assertEqual(self.call({"record": "IN-2", "sql": "SELECT 1"}, FULL)["error"]["code"],
                         "invalid_request")
        self.assertEqual(self.call({"record": "nothing-by-this-name"}, FULL)["error"]["code"],
                         "not_found")
        for actor in (OPS, NOBODY):
            got = self.call({"record": "IN-2"}, actor)
            base = self.call({"chain": "IN-2"}, actor)
            if "error" in base:
                self.assertEqual(got["error"]["code"], base["error"]["code"])
            else:
                self.assertEqual(self.cells(got), self.cells(base))

    def test_a_handle_and_a_number_find_the_same_record_and_every_link_is_one_row(self):
        by_handle = self.chain("mc://tasks/t10-9")
        self.assertNotIn("error", by_handle, by_handle)
        rows = self.cells(by_handle)
        self.assertEqual(rows[0]["direction"], "start")
        self.assertEqual(rows[0]["handle"], "mc://tasks/t10-9")
        self.assertTrue(all(r["cite"].startswith(by_handle["result"] + "#row=")
                            for r in by_handle["rows"]))
        by_label = self.chain("Task 10-9")
        self.assertEqual(self.cells(by_label), rows)
        # the task is about acme_p (corroborated): one link out, the record at its far end
        far = [r for r in rows if r["hop"] == "1"]
        self.assertEqual([(r["direction"], r["link_type"], r["type"], r["label"])
                          for r in far], [("out", "MCTask.about", "Customer", "Acme Ltd")])
        self.assertEqual(by_handle["chain"]["reached"], {"Customer": 1, "MCTask": 1})

    def test_facts_carry_the_declared_amounts_with_their_currency(self):
        rows = self.cells(self.chain("IN-2"))
        start = next(r for r in rows if r["direction"] == "start")
        facts = json.loads(start["facts"])
        self.assertEqual(float(facts["total_amount"]), 12.5)
        self.assertEqual(facts["total_amount_currency"], "USD")
        self.assertNotEqual({r["facts"] for r in rows}, {"{}"})

    def test_chain_and_card_results_carry_their_own_scope_line_including_on_pages(self):
        """A17: chain scope states start, hops, filters, types reached and ambiguity, and
        survives paging."""
        out = self.chain({"chain": "mc://tasks/t10-9", "hops": 1})
        self.assertIn("chain from 'mc://tasks/t10-9' (hops=1)", out["scope"])
        self.assertIn("reached Customer (1), MCTask (1)", out["scope"])
        # paging preserves the chain scope line
        paged = self.call({"page": out["result"], "offset": 1}, FULL)
        self.assertNotIn("error", paged, paged)
        self.assertIn("chain from 'mc://tasks/t10-9' (hops=1)", paged["scope"])
        self.assertIn("reached Customer (1), MCTask (1)", paged["scope"])
        self.assertIn("from row 1", paged["scope"])
        # ambiguous chain says ambiguous + candidates
        twin = self.chain("Twin Co")
        self.assertIn("ambiguous, not walked", twin["scope"])
        self.assertIn("candidates:", twin["scope"])
        # party filter appears in scope
        picked = self.chain({"chain": "Twin Co", "party": "Alpha job"})
        self.assertIn("party='Alpha job'", picked["scope"])
        # record card inherits the chain scope line
        card = self.call({"record": "IN-2"}, FULL)
        self.assertIn("chain from 'IN-2' (hops=1)", card["scope"])

    def test_candidates_joined_only_by_a_guess_each_walk_their_own_links(self):
        out = self.chain("Lead Co")
        rows = self.cells(out)
        self.assertFalse(out["chain"]["ambiguous"])
        self.assertIn("guess-tier", out["note"])
        self.assertEqual(sorted(r["label"] for r in rows if r["hop"] == "1"
                                and r["type"] == "MCTask"), ["Lead job a", "Lead job b"])
        self.assertEqual([r["tier"] for r in rows if r["link_type"] == "Customer.same_record_as"],
                         ["lead"])

    def test_both_directions_and_two_hops(self):
        one = self.cells(self.chain({"chain": "IN-2"}))
        self.assertEqual([(r["direction"], r["type"]) for r in one if r["hop"] == "1"],
                         [("out", "Customer")])
        two = self.chain({"chain": "IN-2", "hops": 2})
        rows = self.cells(two)
        hop2 = [r for r in rows if r["hop"] == "2"]
        # acme_s (Sage) is held twice with acme_p (identity link) and billed on IN-1 and IN-2
        self.assertIn(("in", "SalesInvoice", "IN-1"),
                      [(r["direction"], r["type"], r["label"]) for r in hop2])
        self.assertIn(("in", "Customer", "Acme Ltd"),
                      [(r["direction"], r["type"], r["label"]) for r in hop2])
        # a link seen from both ends is one row
        handles = [(r["via"], r["handle"], r["link_type"]) for r in rows]
        self.assertEqual(len(handles), len(set(handles)))
        self.assertEqual(two["profile"]["rows"], len(rows))
        self.assertEqual(sum(two["chain"]["reached"].values()), len(rows))

    def test_cardinality_1_10_60_no_row_lost_or_doubled_and_paged(self):
        for n in (1, 10, 60):
            started = time.monotonic()
            out = self.chain(f"Hub {n}")
            self.assertNotIn("error", out, out)
            rows = self.cells(out)
            self.assertEqual(out["profile"]["rows"], n + 1)
            self.assertEqual(sorted(r["handle"] for r in rows if r["hop"] == "1"),
                             sorted(f"mc://tasks/h{n}-{k}" for k in range(n)))
            self.assertEqual(out["chain"]["reached"], {"Customer": 1, "MCTask": n})
            self.assertLess(time.monotonic() - started, 30)
        # the rest of a long result is read by paging it, every row once
        with mock.patch.object(rows_mod, "SHOWN_ROWS", 25):
            first = self.chain("Hub 60")
            self.assertEqual(first["row_count"], 25)
            seen = [r["cite"] for r in first["rows"]]
            offset = 25
            while offset < first["profile"]["rows"]:
                page = self.call({"page": first["result"], "offset": offset})
                seen += [r["cite"] for r in page["rows"]]
                offset += page["row_count"]
            self.assertEqual(len(seen), 61)
            self.assertEqual(len(set(seen)), 61)

    def test_a_guess_link_is_listed_with_its_tier_and_not_walked_from(self):
        out = self.chain({"chain": "Hub L", "hops": 2})
        rows = self.cells(out)
        guessed = [r for r in rows if r["handle"] == "mc://tasks/lead1"]
        self.assertEqual([(r["hop"], r["tier"]) for r in guessed], [("1", "lead")])
        # hub Z is reachable only through the guess link: not in the chain
        self.assertNotIn("Hub Z", [r["label"] for r in rows])
        self.assertEqual(out["chain"]["guess_links_listed_not_walked"], 1)

    def test_records_that_are_linked_to_one_another_are_walked_as_one_chain(self):
        both = self.chain("ACME LTD")   # the Portal and the Sage copy, joined by a verified link
        rows = self.cells(both)
        self.assertEqual([r["direction"] for r in rows if r["hop"] == "0"], ["start", "start"])
        self.assertFalse(both["chain"]["ambiguous"])
        self.assertIn("linked to one another", both["note"])
        self.assertIn("IN-2", [r["label"] for r in rows])

    def test_a_number_that_fits_two_unlinked_records_is_never_resolved_by_taking_one(self):
        both = self.chain("Twin Co")
        rows = self.cells(both)
        self.assertEqual({r["direction"] for r in rows}, {"candidate"})
        self.assertEqual(len(rows), 2)
        self.assertTrue(both["chain"]["ambiguous"])
        self.assertIn("pick one", both["note"])
        self.assertEqual(both["chain"]["records"], 2)
        # a party picks the one linked to a record whose label holds it
        picked = self.chain({"chain": "Twin Co", "party": "Beta"})
        self.assertFalse(picked["chain"]["ambiguous"])
        self.assertEqual([r["label"] for r in self.cells(picked) if r["hop"] == "1"],
                         ["Beta job"])
        # a type that is not the record's finds nothing, and says so
        wrong = self.chain({"chain": "Twin Co", "type": "SalesInvoice"})
        self.assertEqual(wrong["error"]["code"], "not_found")
        # a party no neighbour holds leaves the candidates, never a guess
        none = self.chain({"chain": "Twin Co", "party": "no such name"})
        self.assertTrue(none["chain"]["ambiguous"])
        self.assertIn("matched no linked record", none["note"])

    def test_each_reader_sees_only_what_its_door_allows(self):
        full = json.dumps(self.chain("IN-1"))
        self.assertIn("Hidden Co", full)    # the finance-marked customer, to a reader holding it
        ops = json.dumps(self.chain("IN-1", OPS))
        for secret in tgv.OPS_SECRET:
            self.assertNotIn(secret, ops)
        # a record the reader's door hides is no record to it
        gone = self.chain("Hidden Co", OPS)
        self.assertEqual(gone["error"]["code"], "not_found")
        nobody = self.chain("IN-1", NOBODY)
        self.assertTrue("error" in nobody or all(
            r["direction"] != "out" for r in self.cells(nobody)), nobody)
        # never a record nobody may read, whatever the reader
        for name in ("GONE-9", "Excluded task"):
            self.assertEqual(self.chain(name)["error"]["code"], "not_found")

    def test_a_number_is_found_by_the_label_index_then_read_through_each_readers_door(self):
        """12-02: a label match through the guarded records view (a security barrier; ILIKE is
        not leakproof) scanned every record (30-41 s live). The start is now found by the
        store's label index and read through the reader's door by handle with the same match:
        the same rows, card and errors for every reader as the door-only read."""
        seen = []
        real = ts.SqlTool._label_handles

        def spy(tool, *a, **k):
            got = real(tool, *a, **k)
            seen.append(got)
            return got
        for key in ("Task 10-9", "Twin Co", "nothing-by-this-name", "hub 10"):
            for actor in (FULL, OPS, NOBODY):
                with mock.patch.object(ts.SqlTool, "_label_handles", spy):
                    got = self.call({"chain": key}, actor)
                with mock.patch.object(ts.SqlTool, "_label_handles",
                                       lambda *a, **k: None):   # the door-only read
                    base = self.call({"chain": key}, actor)
                if "error" in base:
                    self.assertEqual(got.get("error", {}).get("code"), base["error"]["code"])
                else:
                    self.assertEqual(self.cells(got), self.cells(base), (key, actor))
                    self.assertEqual(got["chain"]["ambiguous"], base["chain"]["ambiguous"])
        # the index read ran (a list, never the fallback) and found the record numbers
        self.assertTrue(seen and all(isinstance(h, list) for h in seen), seen)
        self.assertTrue(any(h for h in seen))

    def test_unknown_and_malformed_input_fails_closed(self):
        for args in ({"chain": "IN-1", "sql": "SELECT 1"},
                     {"chain": "IN-1", "hops": 0}, {"chain": "IN-1", "hops": "2"},
                     {"chain": "IN-1", "hops": True}, {"chain": ""}, {"chain": 7},
                     {"chain": "IN-1", "party": ""}, {"chain": "IN-1", "by": "x"},
                     {"hops": 2}, {"party": "x", "sql": "SELECT 1"}):
            out = self.call(args)
            self.assertIn("error", out, args)
            self.assertIn(out["error"]["code"], ("invalid_request", "invalid_sql"), args)
        missing = self.call({"chain": "NO-SUCH-NUMBER-77"})
        self.assertEqual(missing["error"]["code"], "not_found")
        # a quote or a LIKE wildcard in the number is text, never part of the statement
        for odd in ("IN-1' OR '1'='1", "%", "_N-1", "IN-1\\"):
            self.assertEqual(self.call({"chain": odd})["error"]["code"], "not_found", odd)


    def test_the_statement_text_carries_quotes_backslashes_and_wildcards_as_data(self):
        """The chain builds its statements as text: every value it quotes reads back from
        Postgres exactly as given, and a pattern matches only itself."""
        import psycopg
        from operating.ontology_tools_chain import _ids, _like
        from operating.pg.sql_views import _literal
        odd = ["'", "''", "\\", "\\'", "%", "_", "IN-1' OR '1'='1", "a'b\\c%d_e",
               "IN-1\\", "x;--"]
        with psycopg.connect(self.dsn) as c:
            for v in odd:
                self.assertEqual(c.execute(f"SELECT {_literal(v)}").fetchone()[0], v, v)
                self.assertTrue(c.execute(f"SELECT {_literal(v)} ILIKE {_like(v)}")
                                .fetchone()[0], v)
            # a wildcard in the key is a character, never "anything"
            for key, other in (("%", "IN-1"), ("_N-1", "IN-1"), ("IN-1\\", "IN-1"),
                               ("a%", "abc"), ("a_c", "abc")):
                self.assertFalse(c.execute(f"SELECT {_literal(other)} ILIKE {_like(key)}")
                                 .fetchone()[0], key)
            got = c.execute(f"SELECT ARRAY(SELECT unnest({_ids(odd)}))").fetchone()[0]
            self.assertEqual(got, odd)


if __name__ == "__main__":
    unittest.main()
