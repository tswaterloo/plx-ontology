"""The coverage ledger (Ask plan A3, ``operator_api.ask_legs``): the parts the session
declares are ticked only by reads that ran (HARD20 h02, h10: Teams never searched)."""
import json
import unittest

from operator_api import ask_legs as al

VIEWS = ["emails", "purchase_orders", "teams_messages"]


def legs(*parts):
    return {"type": "tool_call", "name": "mcp__plx__plx_legs",
            "arguments": {"legs": [{"part": p, "sources": s} for p, s in parts]},
            "result": json.dumps({"legs": len(parts)})}


def sql(views, rows):
    return {"type": "tool_call", "name": "plx.sql", "arguments": {"sql": "x"},
            "result": json.dumps({"result": "sql://" + "a" * 20, "views": views,
                                  "profile": {"rows": rows}, "rows": []})}


def search(sources=None, hits=2, error=False):
    out = {"error": {"code": "x"}} if error else {"documents": [{}] * hits, "searched": {
        "sources": sources or list(al.SEARCH_SOURCES)}}
    return {"type": "tool_call", "name": "plx.search",
            "arguments": {"query": "croda", **({"sources": sources} if sources else {})},
            "result": json.dumps(out)}


def opened(*citations):
    return {"type": "tool_call", "name": "plx.open", "arguments": {"citations": ["r1"]},
            "result": json.dumps({"items": [{"citation": c, "text": "x"} for c in citations]})}


class Ledger(unittest.TestCase):
    def test_an_open_ticks_only_the_sources_of_what_it_opened(self):
        """A3b-1 (h02: Teams never read passed unseen when any open ticked every source)."""
        book = al.ledger([legs(("mail", ["graph_mail"]), ("Teams", ["teams"])),
                          opened("graph-mail://m/1")])
        self.assertEqual([leg.reads for leg in book.legs], [1, 0])
        book = al.ledger([legs(("Teams", ["teams"])), opened("teams-chat://c/9")])
        self.assertEqual(book.legs[0].reads, 1)

    def test_a_search_ticks_what_it_says_it_searched_and_no_legs_is_asked_for(self):
        """A3b-2/3: a search result's own sources tick, never its arguments; a session that
        read and declared no parts is asked to list them (the one repair)."""
        said = {"type": "tool_call", "name": "plx.search", "arguments": {},
                "result": json.dumps({"documents": [], "searched": {"sources": ["graph_mail"]}})}
        book = al.ledger([legs(("Teams", ["teams"])), said])
        self.assertEqual(book.legs[0].reads, 0)
        self.assertEqual(al.repair_part(al.ledger([said]), [said]), al.NO_LEGS)
        self.assertIsNone(al.repair_part(al.ledger([]), []))

    def test_the_ledger_is_one_pass_over_the_events(self):
        import time
        many = [sql(["emails"], 1)] * 60
        def took(events):
            t = time.perf_counter()
            al.ledger([legs(*[(f"p{i}", ["emails"]) for i in range(12)]), *events])
            return time.perf_counter() - t
        self.assertLess(took(many), 3 * max(took(many[:1]), 1e-4) * 60)
        self.assertEqual(al.ledger([legs(("p", ["emails"])), *many]).legs[0].reads, 60)
        self.assertEqual(len(al.ledger([legs(("p", ["emails"]))]).payload()), 1)

    def test_each_part_is_ticked_only_by_a_read_of_its_sources(self):
        events = [legs(("late POs", ["purchase_orders"]), ("angry mail", ["graph_mail"]),
                       ("Teams", ["teams"])),
                  sql(["purchase_orders"], 2), search(["graph_mail"], 3),
                  search(["teams"], error=True)]
        book = al.ledger(events)
        self.assertEqual([(leg.part, leg.reads, leg.found) for leg in book.legs],
                         [("late POs", 1, 2), ("angry mail", 1, 3), ("Teams", 0, 0)])
        self.assertIn("Teams (teams)", al.repair_part(book))
        self.assertEqual([(p["part"], p["reads"]) for p in book.payload()],
                         [("late POs", 1), ("angry mail", 1), ("Teams", 0)])
        # a search over every source reads them all; a read before the legs counts too
        book = al.ledger([search(), *events])
        self.assertIsNone(al.repair_part(book))
        self.assertEqual(book.unread, [])

    def test_a_search_is_one_row_for_its_sources_with_what_it_read(self):
        """Live chat 12-05: two searches of 20 over five sources showed "40 found" for each
        of Outlook, Teams, SharePoint, documents and records (a page size as a count)."""
        def page(cites, matched, cursor=None):
            out = {"documents": [{"citation": c, "kind": "email"} for c in cites],
                   "searched": {"sources": list(al.SEARCH_SOURCES)},
                   "coverage": {"matched": matched, "shown": len(cites),
                                "sources": list(al.SEARCH_SOURCES)},
                   "completeness": {"complete": cursor is None, "truncated": False,
                                    "returned": len(cites), "next_cursor": cursor,
                                    **({"reason": "page"} if cursor else {})}}
            return {"type": "tool_call", "name": "plx.search",
                    "arguments": {"query": "qc hold", "since": "2026-11-01"},
                    "result": json.dumps(out)}
        first = [f"graph-mail://m/{n}" for n in range(20)]
        second = [f"graph-mail://m/{n}" for n in range(15, 35)]   # 5 read twice
        rows = al.ledger([page(first, 54), page(second, 50), sql(["lots"], 62)]).payload()
        searched = [r for r in rows if len(r["sources"]) > 1]
        self.assertEqual(len(searched), 1)
        self.assertEqual((searched[0]["sources"], searched[0]["reads"], searched[0]["found"],
                          searched[0]["matched"], searched[0]["more"]),
                         (list(al.SEARCH_SOURCES), 2, 35, 54, True))
        self.assertFalse(any(r["part"] == "Read: sharepoint" for r in rows))
        self.assertEqual([r["found"] for r in rows if r["part"] == "Read: lots"], [62])
        # every match read: no "more"; a page not counted: more, no total
        whole = al.ledger([page(first, 20)]).payload()[0]
        self.assertEqual((whole["found"], whole["more"]), (20, False))
        cut = al.ledger([page(first, None, cursor="c2")]).payload()[0]
        self.assertEqual((cut["found"], cut["matched"], cut["more"]), (20, None, True))
        # N = 1 / 10 / 60 reads: each item once, nothing lost
        for n in (1, 10, 60):
            many = [page([f"graph-mail://m/{k}-{i}" for i in range(3)], 3) for k in range(n)]
            got = al.ledger(many).payload()
            self.assertEqual([(r["reads"], r["found"]) for r in got], [(n, 3 * n)])

    def test_no_legs_declared_is_nothing_to_tick_and_the_last_declaration_counts(self):
        self.assertEqual(al.ledger([sql(["emails"], 1)]).legs, [])
        book = al.ledger([legs(("a", ["emails"])), legs(("b", ["teams"]))])
        self.assertEqual([leg.part for leg in book.legs], ["b"])

    def test_the_rows_are_built_from_the_reads_when_no_parts_were_declared(self):
        """Step 6 (spec 15.3): an answer with no plx.legs call still carries a row per
        source it read, with the window each read covered; a source a declared part lists
        gets no second row; a read without a window says so, never a guessed one."""
        def dated(source, since=None, until=None, hits=3):
            out = {"documents": [{}] * hits, "searched": {"sources": [source]}}
            args = {"query": "croda", **({"since": since} if since else {}),
                    **({"until": until} if until else {})}
            return {"type": "tool_call", "name": "plx.search", "arguments": args,
                    "result": json.dumps(out)}
        events = [dated("teams", since="2026-09-01"), dated("graph_mail", "2026-01-01",
                                                            "2026-06-30", 4),
                  dated("graph_mail", since="2026-09-01", hits=2), sql(["purchase_orders"], 5)]
        rows = {r["sources"][0]: r for r in al.ledger(events).payload()}
        self.assertEqual(set(rows), {"teams", "graph_mail", "purchase_orders"})
        self.assertEqual((rows["teams"]["period"], rows["teams"]["reads"],
                          rows["teams"]["found"]), ("since 2026-09-01", 1, 3))
        self.assertEqual((rows["graph_mail"]["period"], rows["graph_mail"]["reads"],
                          rows["graph_mail"]["found"]),
                         ("2026-01-01 to 2026-06-30; since 2026-09-01", 2, 6))
        self.assertEqual(rows["purchase_orders"]["period"], al.NO_WINDOW)
        self.assertEqual(al.ledger([dated("teams")]).payload()[0]["period"], "any date")
        # a declared part listing teams owns that source's row; the other reads still show
        book = al.ledger([legs(("Teams", ["teams"])), *events])
        self.assertEqual([r["part"] for r in book.payload()],
                         ["Teams", "Read: graph_mail", "Read: purchase_orders"])
        self.assertEqual(al.ledger([]).payload(), [])

    def test_read_rows_at_1_10_60_reads_lose_and_double_nothing(self):
        for n in (1, 10, 60):
            rows = al.ledger([sql(["emails"], 2)] * n).payload()
            self.assertEqual([(r["reads"], r["found"]) for r in rows], [(n, 2 * n)])

    def test_an_unknown_source_is_refused_never_dropped(self):
        got = al.call({"legs": [{"part": "x", "sources": ["slack"]}]}, VIEWS)
        self.assertEqual(got["error"]["code"], "invalid_request")
        self.assertIn("slack", got["error"]["message"])
        self.assertEqual(al.call({"legs": [{"part": "x", "sources": ["teams"]}]}, VIEWS)["legs"], 1)
        enum = al.spec(VIEWS)["inputSchema"]["properties"]["legs"]["items"]["properties"][
            "sources"]["items"]["enum"]
        self.assertTrue({"emails", "graph_mail", "teams"} <= set(enum))


def paged_search(cursor, since="2026-11-24", sent=None):
    comp = {"truncated": bool(cursor), "next_cursor": cursor}
    return {"type": "tool_call", "name": "plx.search",
            "arguments": {"query": "mail", "since": since, **({"cursor": sent} if sent else {})},
            "result": json.dumps({"documents": [{}] * 40, "completeness": comp})}


def open_work(next_offset, offset=None):
    return {"type": "tool_call", "name": "plx.my_open_work",
            "arguments": {"offset": offset} if offset is not None else {},
            "result": json.dumps({"matters": [{}], "next_offset": next_offset})}


class PagesNotRead(unittest.TestCase):
    """11-24: the model stopped at the first page (40 mails) and then said older mail was
    not covered; the host knows a page exists that no call took."""

    def test_a_period_search_that_continues_and_was_not_continued_is_sent_back(self):
        got = al.more_part([paged_search("c1:abc")])
        self.assertIn("c1:abc", got)
        self.assertIn("since 2026-11-24", got)
        self.assertIn("truly could not be", got)    # a coverage line only for a real failure

    def test_a_followed_page_and_a_finished_list_say_nothing(self):
        self.assertIsNone(al.more_part([paged_search("c1:abc"), paged_search(None, sent="c1:abc")]))
        self.assertIsNone(al.more_part([paged_search(None)]))
        self.assertIsNone(al.more_part([open_work(None)]))

    def test_the_open_work_list_is_read_to_its_last_page(self):
        self.assertIn("from item 40", al.more_part([open_work(40)]))
        self.assertIn("from item 80", al.more_part([open_work(40), open_work(80, 40)]))
        self.assertIsNone(al.more_part([open_work(40), open_work(None, 40)]))

    def test_a_search_with_no_period_is_not_forced_to_the_end(self):
        # a name search over all time has no period asked: the model judges how far to read
        ev = paged_search("c1:abc")
        ev["arguments"].pop("since")
        self.assertIsNone(al.more_part([ev]))

    def test_every_unfollowed_cursor_of_many_legs_is_listed_once(self):
        for n in (1, 10, 60):
            lines = al.unfollowed([paged_search(f"c1:{i}") for i in range(n)])
            self.assertEqual(len(lines), n)


if __name__ == "__main__":
    unittest.main()
