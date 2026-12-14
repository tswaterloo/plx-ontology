"""The weekly review and the meeting prep brief as Ask answers (``operator_api.preset_answers``)
at their boundary: the routes, the tile runner that asks them, and the Ask context that reads
a kept brief. Who decides: the question is the only fixed thing; the Ask answers it as the
person (their door); reading asks nothing, opening asks once, a kept answer is never another
reader's, an unknown record or a tampered row fails closed. Evidence: isolated-fixture."""
from __future__ import annotations

import unittest
from datetime import date
from types import SimpleNamespace
from unittest import mock

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from operator_api import brief_context, preset_answers as pa, tiles
from operator_api.errors import UserFacing
from operator_api.tests.test_tiles import A, B, Harness

TODAY = date(2026, 12, 9)          # a Wednesday: last week starts Monday 2026-11-30
LAST_MONDAY = date(2026, 11, 30)
EVENT = "calendar-event://synth/ev-1"


class PresetAnswers(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict("os.environ", {tiles.MODEL_ENV: "", tiles.EFFORT_ENV: ""})
        env.start()
        self.addCleanup(env.stop)
        self.h = Harness(self)
        self.requests: list = []
        asked = self.h.ask

        def ask(reader, request, **kw):
            self.requests.append((reader.key, request, kw.get("tile")))
            return (yield from asked(reader, request, **kw))
        self.h.backend.ask = ask
        self.a, self.b = self.h.who(A), self.h.who(B)
        self.as_who = self.a

    def client(self, who=None) -> TestClient:
        app = FastAPI()
        app.add_exception_handler(UserFacing, lambda _r, e: JSONResponse(
            {"code": e.code, "message": e.message}, status_code=e.status))
        pa.install(app, self.h.backend, lambda: who or self.a, today=lambda: TODAY,
                   wait_seconds=0)
        return TestClient(app)

    def open_brief(self, client, record=EVENT, otype="CalendarEvent"):
        """The meeting page's own GET (it opens the brief)."""
        return client.get(f"/api/brief/{otype}/{record}")

    def test_opening_asks_once_as_the_person_and_the_page_gets_its_brief_payload(self):
        c = self.client()
        got = c.get("/api/brief/weekly")        # the screen's GET is the person opening it
        self.assertEqual(got.status_code, 200, got.text)
        self.assertEqual((got.json()["kind"], got.json()["reading"], got.json()["sections"]),
                         ("weekly", True, []))
        self.assertEqual(len(self.h.store.wanted()), 1)
        with mock.patch.object(tiles, "_offer") as offer, \
                mock.patch.object(tiles, "from_shared") as shared:
            tiles.run_due(self.h.backend)
        key, request, tile = self.requests[0]
        self.assertEqual(key, A)
        self.assertEqual(request.question, pa.weekly_question(LAST_MONDAY))
        self.assertIsNone(request.object_id)
        self.assertEqual(tile, "answer")
        offer.assert_not_called()      # kept per person: never offered to readers alike
        shared.assert_not_called()
        brief = c.get("/api/brief/weekly").json()
        self.assertFalse(brief.get("reading"))
        self.assertEqual(brief["title"], "Weekly review")
        self.assertEqual(brief["summary_question"], pa.weekly_question(LAST_MONDAY))
        self.assertEqual(brief["sections"][0]["rows"][0]["label"], "answer 1 for " + A)
        self.assertTrue(brief["stored_at"])
        # opened again with the same data: the kept answer stands, nothing is asked
        tiles.run_due(self.h.backend)
        self.assertEqual(len(self.requests), 1)
        # its data moved: opening shows the kept answer with its as-of and asks nothing
        # (owner 12-09: only recompute when the person asks)
        self.h.marks["view:invoices"] = "v2"
        again = c.get("/api/brief/weekly").json()
        tiles.run_due(self.h.backend)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(again["sections"][0]["rows"][0]["label"], "answer 1 for " + A)
        # any day of a week is that week; another week is its own review, asked on open
        c.get("/api/brief/weekly", params={"week": "2026-12-03"})
        self.assertEqual(len(self.h.store.wanted()), 0)
        c.get("/api/brief/weekly", params={"week": "2026-11-20"})
        self.assertEqual(len(self.h.store.wanted()), 1)

    def test_a_read_ahead_never_asks_and_never_shows_an_empty_brief(self):
        c = self.client()
        ahead = {"X-PLX-Ahead": "1"}
        got = c.get("/api/brief/weekly", headers=ahead)
        self.assertEqual(got.status_code, 425)       # nothing seeded in the app's cache
        self.assertEqual(c.get(f"/api/brief/CalendarEvent/{EVENT}", headers=ahead).status_code,
                         425)
        self.assertEqual(self.h.store.wanted(), [])
        c.get("/api/brief/weekly")                  # the open
        self.assertEqual(c.get("/api/brief/weekly", headers=ahead).status_code, 425)
        tiles.run_due(self.h.backend)
        self.assertEqual(c.get("/api/brief/weekly", headers=ahead).status_code, 200)
        self.assertEqual(len(self.requests), 1)

    def test_the_meeting_page_waits_for_the_answer_then_reads_it(self):
        c = self.client()
        path = f"/api/brief/CalendarEvent/{EVENT}"
        app = FastAPI()
        app.add_exception_handler(UserFacing, lambda _r, e: JSONResponse(
            {"code": e.code, "message": e.message}, status_code=e.status))
        pa.install(app, self.h.backend, lambda: self.a, today=lambda: TODAY, wait_seconds=3.0)
        waiting = TestClient(app)
        with mock.patch.object(pa, "_sleep", side_effect=lambda _s: tiles.run_due(
                self.h.backend)):
            got = waiting.get(path).json()
        self.assertEqual(got["sections"][0]["rows"][0]["label"], "answer 1 for " + A)
        self.assertEqual(got["subject"]["object_id"], EVENT)
        self.assertEqual(len(self.requests), 1)
        # not answered inside the budget: still reading, the answer comes when worked out
        other = f"/api/brief/CalendarEvent/{EVENT}-2"
        short = FastAPI()
        short.add_exception_handler(UserFacing, lambda _r, e: JSONResponse(
            {"code": e.code, "message": e.message}, status_code=e.status))
        pa.install(short, self.h.backend, lambda: self.a, today=lambda: TODAY,
                   wait_seconds=0.2)
        with mock.patch.object(pa, "_sleep"):
            got = TestClient(short).get(other).json()
        self.assertTrue(got["reading"])
        self.assertEqual(got["sections"], [])

    def test_the_brief_is_the_models_own_sections_with_the_sources_each_line_names(self):
        text = ("Intro line about **Acme** week.\n\n## What happened\n- Late PO PO-90412 "
                "from Bolt Co\n- Nothing else\n\n## Raise\nCall *Bolt Co* today.\n"
                "second line\n| a | b |\n|---|---|\n| 1 | 2 |\n")
        evidence = [{"handle": "bc://x/po/90412", "system": "BC", "title": "PO-90412",
                     "when": "2026-12-01", "open_url": "/source?handle=bc"},
                    {"handle": "graph-mail://m1", "system": "Email", "title": "Unnamed mail"},
                    {"handle": "x", "system": "Nope", "title": "Bad system PO-90412"}]
        face = {"status": "ready", "text": text, "as_of": "2026-12-09", "asked_at": 1.0,
                "assumptions": ["Week is Mon-Sun."], "answer": {"evidence": evidence}}
        brief = pa.brief_of(face, "weekly", pa.weekly_id(LAST_MONDAY),
                            pa.weekly_question(LAST_MONDAY))
        titles = [s.title for s in brief.sections]
        self.assertEqual(titles, ["Weekly review", "What happened", "Raise", "Also read"])
        self.assertEqual(brief.sections[0].rows[0].label, "Intro line about Acme week.")
        late = brief.sections[1].rows[0]
        self.assertEqual([x.handle for x in late.sources], ["bc://x/po/90412"])  # bad one dropped
        self.assertEqual([r.label for r in brief.sections[2].rows],
                         ["Call Bolt Co today. second line", "1"])
        self.assertEqual(brief.sections[2].rows[1].detail, "b: 2")
        self.assertEqual(brief.sections[3].rows[0].label, "Unnamed mail")   # read, never lost
        self.assertEqual(brief.basis, "Week is Mon-Sun.")
        self.assertEqual(brief.kind, "weekly")

    def test_a_markdown_table_reads_as_rows_from_its_own_header_and_no_markup_shows(self):
        text = ("## Numbers\n| Measure | This week | Last week | Change |\n"
                "|:--|--:|--:|--:|\n"
                "| **Revenue invoiced, CAD** | 337,213.35 {{sum(sql://ab12.total, CAD)}} | 373,773.84 | -36,560.49 |\n"
                "| Orders booked | 12 | 9 | +3 |\n"
                "After the table, see [the order](https://x/y) and **bold**.\n"
                "- Top\n  - nested **item** {{sql://ab12#row=1.n}}\n")
        brief = pa.brief_of({"status": "ready", "text": text, "answer": {}}, "weekly",
                            pa.weekly_id(LAST_MONDAY), pa.weekly_question(LAST_MONDAY))
        rows = brief.sections[0].rows
        self.assertEqual([r.label for r in rows], ["Revenue invoiced, CAD", "Orders booked",
                         "After the table, see the order and bold.", "Top", "nested item"])
        self.assertEqual(rows[0].detail, "This week: 337,213.35, Last week: 373,773.84, "
                                         "Change: -36,560.49")
        self.assertEqual(rows[1].detail, "This week: 12, Last week: 9, Change: +3")
        flat = " ".join(f"{r.label} {r.detail or ''}" for r in rows)
        for raw in ("|", "**", "{{", "](", "---"):
            self.assertNotIn(raw, flat)

    def test_a_failed_or_withheld_answer_says_so_never_reads_forever(self):
        face = {"status": "failed", "text": None, "note": "It could not be worked out."}
        brief = pa.brief_of(face, "weekly", "d-weekly_2026_11_30", "q")
        self.assertFalse(brief.reading)
        self.assertEqual((brief.sections[0].state, brief.sections[0].note),
                         ("unread", "It could not be worked out."))

    def test_a_meeting_brief_is_asked_about_its_record_and_kept_per_person(self):
        self.assertEqual(self.open_brief(self.client()).status_code, 200)
        tiles.run_due(self.h.backend)
        _key, request, tile = self.requests[0]
        self.assertEqual((request.object_id, tile), (EVENT, "answer"))
        self.assertEqual(request.question, pa.brief_question("CalendarEvent", EVENT))
        path = f"/api/brief/CalendarEvent/{EVENT}"
        self.assertEqual(self.client().get(path).json()["sections"][0]["rows"][0]["label"],
                         "answer 1 for " + A)
        # another person's brief of the same meeting is theirs, asked as them, never A's
        other = self.client(self.b)
        self.assertTrue(other.get(path).json()["reading"])
        tiles.run_due(self.h.backend)
        self.assertEqual(self.requests[-1][0], B)
        self.assertEqual(other.get(path).json()["sections"][0]["rows"][0]["label"],
                         "answer 2 for " + B)
        self.assertEqual(self.client().get(path).json()["sections"][0]["rows"][0]["label"],
                         "answer 1 for " + A)

    def test_unknown_input_fails_closed_and_a_tampered_row_is_never_asked(self):
        c = self.client()
        self.assertEqual(c.get("/api/brief/SalesInvoice/SalesInvoice:x:1").status_code, 404)
        self.assertEqual(self.open_brief(c, "Supplier:bc:1", "Customer").status_code, 422)
        self.assertEqual(c.get("/api/brief/weekly", params={"week": "2026-12-14"}).status_code,
                         422)
        self.assertEqual(c.get("/api/brief/weekly", params={"week": "nope"}).status_code, 422)
        self.assertEqual(c.get("/api/brief/Customer/" + "x" * 701).status_code, 422)
        self.assertEqual(self.h.store.wanted(), [])
        # a row whose words are not the ones its id is made for (another record's question)
        tid = pa.brief_id("Customer:bc:1")
        self.h.store.ask(A, "a" * 8, tid, pa.brief_question("Customer", "Customer:bc:2"),
                         "first")
        tiles.run_due(self.h.backend)
        self.assertEqual(self.requests, [])
        self.assertEqual(self.h.store.answer(A, tid)["status"], "failed")
        with self.assertRaises(pa.Refused):
            pa.request(pa.WEEKLY_PREFIX + "2026_02_30", "x")

    def test_a_view_as_session_neither_asks_nor_sees_and_a_moved_door_withholds(self):
        self.open_brief(self.client())
        tiles.run_due(self.h.backend)
        path = f"/api/brief/CalendarEvent/{EVENT}"
        viewer = self.client(self.h.who(A, view_as=True))
        face = viewer.get(path).json()
        self.assertFalse(face.get("reading"))
        self.assertEqual(face["sections"][0]["state"], "unread")
        self.assertIn("viewing as", face["sections"][0]["note"])
        self.open_brief(viewer)
        self.assertEqual(self.h.store.wanted(), [])
        # the person's access changed and a re-read only could not settle it (slow): their
        # own brief is shown with its as-of, nothing asked (12-09 loop)
        from operator_api import ask_reopen
        self.h.doors[A] = "door-a-slow"
        with mock.patch("operator_api.ask_reopen.withheld_now",
                        return_value=ask_reopen.UNREAD):
            face = self.client().get(path).json()
        self.assertIn("answer 1", str(face))
        tiles.run_due(self.h.backend)
        self.assertEqual(len(self.requests), 1)
        # a re-read positively shows it no longer opens for them: not shown, neither on the
        # page nor in an Ask asked from the brief
        self.h.doors[A] = "door-a-narrower"
        with mock.patch("operator_api.ask_reopen.withheld_now",
                        return_value=ask_reopen.MOVED):
            face = self.client().get(path).json()
            lines = brief_context.lines(self.h.backend, self.a, SimpleNamespace(
                context=SimpleNamespace(kind="brief", object_type="CalendarEvent",
                                        object_id=EVENT), question="what to raise?"))
        self.assertNotIn("answer 1", str(face))
        self.assertNotIn("answer 1", " ".join(lines))
        self.assertEqual(len(self.requests), 1)

    def test_an_ask_from_the_brief_reads_the_kept_brief_and_never_asks_one(self):
        self.open_brief(self.client())
        tiles.run_due(self.h.backend)
        ctx = SimpleNamespace(kind="meeting", object_type=None, meeting_id=EVENT, object_id=None)
        lines = brief_context.lines(self.h.backend, self.a,
                                    SimpleNamespace(context=ctx, question="who comes?"))
        self.assertIn("answer 1 for " + A, lines[0])
        ported = SimpleNamespace(context=None, question=f"[Ported context: Meeting {EVENT}]\n"
                                                        "---\nwhat is open?")
        self.assertIn("answer 1 for " + A, brief_context.lines(self.h.backend, self.a,
                                                               ported)[0])
        # a meeting nobody opened: said, never worked out for the question
        other = SimpleNamespace(context=SimpleNamespace(
            kind="brief", object_type="CalendarEvent", object_id=EVENT + "-2"), question="q")
        self.assertIn("no brief has been worked out", brief_context.lines(
            self.h.backend, self.a, other)[0])
        self.assertIn("no brief has been worked out", brief_context.lines(
            self.h.backend, self.b, SimpleNamespace(context=ctx, question="q"))[0])
        self.assertEqual(self.h.store.wanted(), [])
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(brief_context.lines(self.h.backend, self.a, SimpleNamespace(
            context=None, question="plain question")), [])

    def test_cardinality_each_opened_brief_asked_once_none_lost_or_doubled(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.requests.clear()
                c = self.client()
                records = [f"Customer:bc.customers:synth-{n}-{i}" for i in range(n)]
                for record in records:
                    self.assertEqual(self.open_brief(c, record, "Customer").status_code, 200)
                tiles.run_due(self.h.backend)
                self.assertEqual(sorted(r.object_id for _k, r, _t in self.requests),
                                 sorted(records))
                kept = {record: c.get(f"/api/brief/Customer/{record}").json()
                        for record in records}
                self.assertTrue(all(f["sections"] and not f.get("reading")
                                    for f in kept.values()))
                self.assertEqual(len({f["sections"][0]["rows"][0]["label"]
                                      for f in kept.values()}), n)
                self.assertEqual(len(self.requests), n)


if __name__ == "__main__":
    unittest.main()
