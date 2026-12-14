"""Ask's mail and Teams text from Microsoft 365 behind ``PLX_COMMS_TEXT``
(``operating.comms_live_text``): only what the reader's statement served is read live (a NULL
stays NULL, a withheld item is never asked for), a failed read is said and falls back to the
stored copy only while one exists, and every live result says how it was read.

The reader's door itself (guarded views over Postgres) is exercised end to end in
``operating.tests.test_biz_comms`` (``EmailsThroughTheDoor.test_live_text_*``).

Evidence label: isolated-fixture (an injected live reader; no network)."""
from __future__ import annotations

import hashlib
import unittest
import zlib

from integrations import comms_live as cl
from operating import comms_live_text as lt
from operating.pg import comms_search as cs

BOX = "99999999-8888-7777-6666-555555555555"


def h(i: int) -> str:
    return f"graph-mail://{BOX}/AAMkMSG{i}=@ck{i}"


class FakeReader:
    """A live reader answering from ``texts`` (handle -> text, or a status string to fail
    with); records every handle asked."""

    def __init__(self, texts: dict) -> None:
        self.texts = texts
        self.asked: list[str] = []

    def read(self, handles, *, reply_to=None):
        out = {}
        for handle in dict.fromkeys(handles):
            self.asked.append(handle)
            got = self.texts.get(handle, cl.NOT_FOUND)
            if got in cl.STATUSES:
                out[handle] = cl.Got(handle, got)
            else:
                out[handle] = cl.Got(handle, cl.OK, text=got, preview="pv:" + got[:20],
                                     sha256=hashlib.sha256(got.encode()).hexdigest())
        return out


def stored_row(handle: str, text: str | None, field: int = 7) -> tuple:
    head = ("emails", handle, "Subject", "a@x.com", None, ["b@x.com"], [])
    if text is None:
        return head + (None,) * 6
    raw = text.encode()
    return head + (field, 0, zlib.compress(raw), "external", "row.body_text",
                   hashlib.sha256(raw).hexdigest())


class Open(unittest.TestCase):
    def field(self, text: str) -> list:
        return [(7, "row.body_text", hashlib.sha256(text.encode()).hexdigest(), "external",
                 None)]

    def test_the_body_is_read_live_and_says_so(self):
        live = FakeReader({h(1): "Live body, PO5598 agreed"})
        rows, src = lt.opened_rows([stored_row(h(1), "Stored body")], self.field("Stored body"),
                                   reader=live)
        out = cs.opened(rows, offset=0, most=1000)
        self.assertEqual(out["text"]["untrusted_text"], "Live body, PO5598 agreed")
        self.assertEqual(src["source"], lt.SOURCE_LIVE)
        self.assertIn("application credential", src["note"])
        self.assertFalse(src["same_as_stored"])
        self.assertEqual(out["fields_served"][0]["version"],
                         hashlib.sha256(b"Live body, PO5598 agreed").hexdigest())
        # unchanged message: the live text's digest is the stored one
        same = FakeReader({h(1): "Stored body"})
        _rows, src = lt.opened_rows([stored_row(h(1), "Stored body")],
                                    self.field("Stored body"), reader=same)
        self.assertTrue(src["same_as_stored"])

    def test_text_without_stored_chunks_is_still_read_from_the_kept_field(self):
        # after the stored text is deleted the field (digest, markings) remains
        live = FakeReader({h(1): "Live body"})
        rows, src = lt.opened_rows([stored_row(h(1), None)], self.field("gone"), reader=live)
        self.assertEqual(cs.opened(rows, offset=0, most=100)["text"]["untrusted_text"],
                         "Live body")
        self.assertEqual(src["source"], lt.SOURCE_LIVE)

    def test_a_failed_read_falls_back_to_stored_only_while_it_exists_and_says_so(self):
        for status in (cl.NOT_FOUND, cl.THROTTLED, cl.FAILED, cl.PERSON_NOT_CONFIGURED):
            with self.subTest(status=status):
                live = FakeReader({h(1): status})
                rows, src = lt.opened_rows([stored_row(h(1), "Stored body")],
                                           self.field("Stored body"), reader=live)
                self.assertEqual(cs.opened(rows, offset=0, most=100)["text"]["untrusted_text"],
                                 "Stored body")
                self.assertEqual((src["source"], src["live_status"]),
                                 (lt.SOURCE_STORED_FALLBACK, status))
                rows, src = lt.opened_rows([stored_row(h(1), None)], self.field("x"),
                                           reader=live)
                out = cs.opened(rows, offset=0, most=100)
                self.assertEqual(out["text"]["untrusted_text"], "")
                self.assertIsNone(src["source"])
                self.assertIn(status, src["note"])

    def test_no_served_text_field_reads_nothing(self):
        # a marked field is not served (``live_fields_sql`` returns no unmarked field)
        live = FakeReader({h(1): "secret"})
        rows, src = lt.opened_rows([stored_row(h(1), None)], [], reader=live)
        self.assertEqual(live.asked, [])
        self.assertEqual(cs.opened(rows, offset=0, most=100)["text"]["untrusted_text"], "")
        self.assertEqual(src["source"], lt.SOURCE_STORED)


class Search(unittest.TestCase):
    def test_only_served_mail_snippets_are_read_attachments_untouched(self):
        docs = [
            {"citation": h(1), "kind": "email", "snippet": {"untrusted_text": "stored one"}},
            {"citation": h(2), "kind": "email", "snippet": None},   # none served: not read
            {"citation": h(3), "kind": "email", "snippet": {"untrusted_text": "attach"},
             "match": "every word, in an attachment's text"},
            {"citation": "sharepoint://d/i@1", "kind": "file",
             "snippet": {"untrusted_text": "file"}},
            {"citation": h(4), "kind": "email", "snippet": {"untrusted_text": "stored four"}},
        ]
        live = FakeReader({h(1): "x " * 2000 + "the PO5598 is agreed", h(4): cl.THROTTLED})
        out = lt.snippets({"documents": docs}, ["agreed"], reader=live,
                          snippet=cs.snippet_text)
        self.assertEqual(live.asked, [h(1), h(4)])
        one, two, three, four, five = out["documents"]
        self.assertIn("PO5598 is agreed", one["snippet"]["untrusted_text"])
        self.assertTrue(one["snippet"]["truncated"])
        self.assertEqual(one["snippet"]["origin"], {"citation": h(1)})
        self.assertIsNone(two["snippet"])
        self.assertEqual(three["snippet"]["untrusted_text"], "attach")
        self.assertEqual(four["snippet"]["untrusted_text"], "file")
        self.assertEqual(five["snippet"]["untrusted_text"], "stored four")
        self.assertEqual(five["text_source"]["source"], lt.SOURCE_STORED_FALLBACK)
        self.assertEqual(out["text_source"]["failed"], {cl.THROTTLED: 1})


class FakePg:
    def __init__(self) -> None:
        self.statements = 0

    def execute(self, sql, params):
        self.statements += 1
        assert "regexp_replace" in sql     # the build's own said expression
        return type("R", (), {"fetchall": lambda s: [(x, "said:" + x) for x in params[0]]})()


class Sql(unittest.TestCase):
    def test_said_is_paired_with_its_own_views_handle_by_provenance(self):
        found = [("emails", "handle"), ("emails", "said"), ("teams_messages", "said"),
                 ("teams_messages", "handle"), (None, None), ("customers", "said")]
        self.assertEqual(lt.said_columns(found), [(1, 0, "emails"),
                                                  (2, 3, "teams_messages")])
        # a renamed or computed column has no provenance: never read live
        self.assertEqual(lt.said_columns([(None, None), ("emails", "subject")]), [])
        self.assertEqual(lt.said_columns([("emails", "said")]), [(0, -1, "emails")])

    def test_cells_read_live_null_stays_null_and_failures_are_counted(self):
        teams = "teams-chat://19%3Aabc%40thread.v2/17@v1"
        live = FakeReader({h(1): "Mail one", h(2): cl.FAILED, teams: "Teams text"})
        rows = [[h(1), "stored said 1", teams, "stored teams"],
                [h(2), "stored said 2", None, None],
                [h(3), None, teams, "stored teams"]]     # NULL said: withheld, not read
        cols = lt.said_columns([("emails", "handle"), ("emails", "said"),
                                ("teams_messages", "handle"), ("teams_messages", "said")])
        tally: dict = {}
        pg = FakePg()
        out = lt.said_cells(pg, rows, cols, tally, reader=live)
        self.assertEqual(out[0], [h(1), "said:pv:Mail one", teams, "Teams text"])
        self.assertEqual(out[1], [h(2), "stored said 2", None, None])
        self.assertEqual(out[2], [h(3), None, teams, "Teams text"])
        self.assertNotIn(h(3), live.asked)
        self.assertEqual(pg.statements, 1)          # one statement per batch
        self.assertEqual(tally, {"said_live": 3, "said_failed": 1})
        note = lt.said_note(tally)
        self.assertEqual(note["source"], lt.SOURCE_LIVE)
        self.assertIn("stored copy", note["fallback"])
        self.assertIsNone(lt.said_note({}))

    def test_unpaired_said_is_counted_not_read(self):
        live = FakeReader({})
        tally: dict = {}
        out = lt.said_cells(FakePg(), [["s1"], [None]], lt.said_columns([("emails", "said")]),
                            tally, reader=live)
        self.assertEqual(out, [["s1"], [None]])
        self.assertEqual(live.asked, [])
        self.assertEqual(tally, {"said_unpaired": 1})

    def test_cardinality_no_row_lost_or_duplicated(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                live = FakeReader({h(i): f"text {i}" for i in range(n)})
                rows = [[h(i), f"s{i}"] for i in range(n)] + [[h(0), "s0"]]
                tally: dict = {}
                out = lt.said_cells(FakePg(), rows, lt.said_columns(
                    [("emails", "handle"), ("emails", "said")]), tally, reader=live)
                self.assertEqual(len(out), n + 1)
                self.assertEqual([r[0] for r in out], [r[0] for r in rows])
                self.assertEqual(out[-1], out[0])
                self.assertEqual(sorted(live.asked), sorted({h(i) for i in range(n)}))
                self.assertEqual(tally, {"said_live": n + 1})


if __name__ == "__main__":
    unittest.main()
