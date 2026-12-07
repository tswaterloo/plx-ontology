"""Assist's whole-job routes (``operator_api/assist_jobs.py``): a request, the list, Stop, a piece's
decision and one change's prepare, through the app with an in-memory job log.

Checked at the boundary: a request appends one ``requested`` row (card numbers masked) and nothing else;
the list shows the reader's own jobs only and a colleague's job is a 404 on every route; the API appends
only what the person does; Stop is one row and none once the job has ended; an edit of anything but a
message's subject or body is refused; a change is prepared through the one desk path with the person's
edit applied, its card id is logged, and a second ask answers the same card (no second preparation).
Evidence label: injected-transport (a fake job log, a fake desk)."""
from __future__ import annotations

import json
import unittest
from unittest import mock

from operating import assist_job as aj
from operator_api import models as m
from operator_api.tests import test_autopilot_area as base
from operator_api.tests.test_autopilot_area import COLLEAGUE, OWNER


class Log:
    """The job log in memory, answering exactly the statements ``operating.assist_job`` and the routes make."""

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.committed = 0
        self._out: list = []

    def connection(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def commit(self):
        self.committed += 1

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        if s.startswith("INSERT INTO assist.job_log"):
            job_id, person, what, detail, *origin = params
            self.rows.append({"seq": len(self.rows) + 1, "job_id": job_id, "person": person, "at": "2026-11-24T20:00:00+00:00",
                              "what": what, "detail": json.loads(detail), "origin": origin[0] if origin else None})
            self._out = []
        elif "WHERE job_id = %s" in s:
            self._out = [tuple(r[k] for k in ("seq", "job_id", "person", "at", "what", "detail", "origin")) for r in self.rows
                         if r["job_id"] == params[0]]
        elif "what = 'requested' AND person = ANY" in s:
            self._out = [(r["job_id"],) for r in reversed(self.rows) if r["what"] == "requested" and r["person"] in params[0]]
        elif "WHERE job_id = ANY" in s:
            self._out = [tuple(r[k] for k in ("seq", "job_id", "person", "at", "what", "detail", "origin")) for r in self.rows
                         if r["job_id"] in params[0]]
        else:
            raise AssertionError("unexpected statement: " + s)
        return self

    def fetchall(self):
        return self._out

    def fetchone(self):
        return self._out[0] if self._out else None

    def whats(self, job_id=None):
        return [r["what"] for r in self.rows if job_id in (None, r["job_id"])]


MAIL = {"tool": "plx.prepare_write", "arguments": {"system": "mail", "operation": "send_email", "target": {},
                                                   "change": {"to": ["b@x.example"], "subject": "PO", "body": "Where is it?"},
                                                   "reason": "chase"}}


class Jobs(unittest.TestCase):
    client = base.AutopilotArea.client

    def setUp(self) -> None:
        base.AutopilotArea.setUp(self)
        self.log = Log()
        self.backend.memory = type("M", (), {"pool": self.log})()

    def finished_job(self, person=OWNER[1], status="finished") -> str:
        jid = "j" * 24
        aj.append(self.log, jid, person, "requested", {"text": "chase DSM"}, origin="person")
        aj.append(self.log, jid, person, "started", {})
        aj.append(self.log, jid, person, "planned", {"summary": "s", "checklist": [], "found": "", "not_found": "",
                                                     "nothing": "", "pieces": 1})
        aj.append(self.log, jid, person, "piece", {"n": 1, "title": "Chase", "instruction": "i", "status": "prepared",
                                                   "proposals": [MAIL], "reads": ["po://1"], "tool_reads": []})
        if status:
            aj.append(self.log, jid, person, status, {})
        return jid

    def test_a_request_appends_one_requested_row_masks_a_card_and_writes_nothing_else(self):
        unconfirmed = self.client(OWNER).post("/api/assist/jobs", json={"text": "chase DSM"})
        self.assertEqual((unconfirmed.status_code, unconfirmed.json()["error"]["code"]), (428, "confirm_required"))
        self.assertEqual(self.log.rows, [])          # a job nobody confirmed starts nothing and logs nothing
        got = self.client(OWNER).post("/api/assist/jobs", json={"text": "chase DSM, card 4111 1111 1111 1111",
                                                                "confirmed": True})
        self.assertEqual(got.status_code, 200, got.text)
        body = got.json()
        self.assertEqual((body["status"], body["pieces"]), ("queued", []))
        self.assertNotIn("4111 1111 1111 1111", body["text"])
        self.assertEqual(self.log.whats(), ["requested"])
        self.assertEqual(self.log.rows[0]["person"], OWNER[1])
        self.assertGreaterEqual(self.log.committed, 1)
        self.assertEqual(self.bc.calls, [])
        self.assertEqual(self.log.rows[0]["origin"], "person")

    def test_the_list_hides_jobs_recorded_as_tests_and_shows_unknown_origin_whatever_their_words(self):
        owner = OWNER[1]
        for jid, text, origin in (("t" * 24, "Review pricing", "test"), ("u" * 24, "New Assist screen test", None),
                                  ("p" * 24, "chase DSM", "person")):
            self.log.rows.append({"seq": len(self.log.rows) + 1, "job_id": jid, "person": owner, "at": "2026-11-24T20:00:00+00:00",
                                  "what": "requested", "detail": {"text": text}, "origin": origin})
        got = self.client(OWNER).get("/api/assist/jobs")
        self.assertEqual(got.status_code, 200, got.text)
        self.assertEqual(sorted(j["text"] for j in got.json()["jobs"]), ["New Assist screen test", "chase DSM"])

    # ---- 12-02 walk: a job started from a card is that card's progress; its pieces show real evidence

    def _listed(self, *ids):
        return mock.patch("operator_api.assist_routes.matters_list",
                          return_value=m.AutopilotDrafts(items=[], never_senders=[]) if not ids else
                          type("L", (), {"items": [type("I", (), {"item_id": i})() for i in ids]})())

    def test_a_job_started_from_a_listed_card_carries_it_and_an_unlisted_card_is_a_404_that_logs_nothing(self):
        with self._listed("matter1"):
            got = self.client(OWNER).post("/api/assist/jobs", json={"text": "do it", "confirmed": True,
                                                                    "from_item": "matter1"})
        self.assertEqual(got.status_code, 200, got.text)
        self.assertEqual(got.json()["from_item"], "matter1")
        self.assertEqual(self.log.rows[-1]["detail"]["from_item"], "matter1")
        listed = self.client(OWNER).get("/api/assist/jobs").json()["jobs"]
        self.assertEqual([j["from_item"] for j in listed], ["matter1"])
        before = len(self.log.rows)
        with self._listed("matter1"):       # a colleague's card (or one that does not exist) is not on the list
            refused = self.client(OWNER).post("/api/assist/jobs", json={"text": "do it", "confirmed": True,
                                                                        "from_item": "someone-elses"})
        self.assertEqual((refused.status_code, refused.json()["error"]["code"]), (404, "not_found"))
        self.assertEqual(len(self.log.rows), before)
        plain = self.client(OWNER).post("/api/assist/jobs", json={"text": "no card", "confirmed": True})
        self.assertIsNone(plain.json()["from_item"])

    def test_piece_evidence_opens_each_cited_source_as_the_reader_and_counts_what_cannot_open(self):
        jid = "e" * 24
        mail = "graph-mail://mbx/MSG1@v1"
        aj.append(self.log, jid, OWNER[1], "requested", {"text": "do it"}, origin="person")
        aj.append(self.log, jid, OWNER[1], "piece", {
            "n": 1, "title": "Answer Ricardo on the key model", "why": "Ricardo asked which key model, 1A or 2A.",
            "status": "prepared", "proposals": [], "message": "Please choose 1A or 2A before I build",
            "reads": [mail, "teams-chat://r.abcdefghij", "sql://abc#row=3", "https://example.com/page"],
            "planned_records": [mail], "tool_reads": []})
        opened: list = []

        def source(reader, handle, offset):
            opened.append(handle)
            if handle == "sql://abc#row=3":
                raise LookupError("not a source")
            return type("S", (), {"handle": handle, "system": "Email", "label": "Email", "title": "Key model",
                                  "fields": {"sender": "Ricardo Savelli"}, "as_of": "2026-11-26T16:17:00+00:00",
                                  "text": "Hi. Please choose 1A or 2A before I build.", "external_url": None,
                                  "external_label": None, "copy_note": None})()   # every SourceView field

        self.backend.source = source
        got = self.client(OWNER).get(f"/api/assist/jobs/{jid}/pieces/1/evidence")
        self.assertEqual(got.status_code, 200, got.text)
        body = got.json()
        self.assertEqual(opened, [mail, "sql://abc#row=3"])     # the session-only ref is never opened
        self.assertEqual([e["handle"] for e in body["evidence"]], [mail])
        top = body["evidence"][0]
        self.assertEqual((top["who"], top["when"]), ("Ricardo Savelli", "2026-11-26T16:17:00+00:00"))
        self.assertIn("1A or 2A", top["excerpt"])
        # three cited records (the web page is not a record): one listed, two said not to have opened
        self.assertEqual((body["cited"], body["not_opened"]), (3, 2))
        self.assertEqual(self.client(OWNER).get(f"/api/assist/jobs/{jid}/pieces/9/evidence").status_code, 404)
        # a colleague's job is not found, as on every job route
        self.assertEqual(self.client(COLLEAGUE).get(f"/api/assist/jobs/{jid}/pieces/1/evidence").status_code, 404)

    def test_an_empty_job_is_refused_and_logs_nothing(self):
        for text in ("", "   "):
            self.assertIn(self.client(OWNER).post("/api/assist/jobs", json={"text": text, "confirmed": True}
                                                  ).status_code, (422, 400))
        self.assertEqual(self.log.rows, [])

    def test_the_list_is_the_readers_own_and_a_colleagues_job_is_404_everywhere(self):
        jid = self.finished_job(person=OWNER[1])
        mine = self.client(OWNER).get("/api/assist/jobs").json()["jobs"]
        self.assertEqual([j["job_id"] for j in mine], [jid])
        self.assertEqual(self.client(COLLEAGUE).get("/api/assist/jobs").json()["jobs"], [])
        c = self.client(COLLEAGUE)
        for method, path, kw in (("post", f"/api/assist/jobs/{jid}/stop", {}),
                                 ("post", f"/api/assist/jobs/{jid}/pieces/1/decision", {"json": {"decision": "approved"}}),
                                 ("post", f"/api/assist/jobs/{jid}/pieces/1/changes/0/prepare", {})):
            self.assertEqual(getattr(c, method)(path, **kw).status_code, 404, path)
        self.assertEqual(self.log.whats(jid), ["requested", "started", "planned", "piece", "finished"])

    def test_stop_is_one_row_and_none_once_the_job_has_ended(self):
        jid = self.finished_job(status="")
        for _ in range(2):
            got = self.client(OWNER).post(f"/api/assist/jobs/{jid}/stop")
            self.assertEqual((got.status_code, got.json()["status"]), (200, "stopping"))
        self.assertEqual(self.log.whats(jid).count("stop"), 1)
        done = self.finished_job(status="finished")
        self.assertEqual(self.client(OWNER).post(f"/api/assist/jobs/{'k' * 24}/stop").status_code, 404)
        before = len(self.log.rows)
        self.client(OWNER).post(f"/api/assist/jobs/{done}/stop")
        self.assertEqual(len(self.log.rows), before)

    def test_a_decision_is_recorded_only_and_a_wrong_edit_is_refused(self):
        jid = self.finished_job()
        c = self.client(OWNER)
        ok = c.post(f"/api/assist/jobs/{jid}/pieces/1/decision",
                    json={"decision": "edited", "text": "mine", "edits": {"0": {"body": "Hello"}}})
        self.assertEqual(ok.status_code, 200, ok.text)
        piece = ok.json()["pieces"][0]
        self.assertEqual((piece["decision"], piece["proposals"][0]["arguments"]["change"]["body"]), ("edited", "Hello"))
        for bad in ({"decision": "edited", "edits": {"0": {"bcc": ["z@evil.example"]}}},
                    {"decision": "edited", "edits": {"0": {"to": ["not-an-email"]}}},
                    {"decision": "edited", "edits": {"0": {"to": []}}},
                    {"decision": "edited", "edits": {"0": {"subject": ["not-a-str"]}}},
                    {"decision": "edited", "edits": {"7": {"body": "x"}}},
                    {"decision": "edited"}):
            self.assertEqual(c.post(f"/api/assist/jobs/{jid}/pieces/1/decision", json=bad).status_code, 422, bad)
        self.assertEqual(c.post(f"/api/assist/jobs/{jid}/pieces/9/decision", json={"decision": "approved"}).status_code, 404)
        self.assertEqual(self.log.whats(jid)[-1], "decided")
        self.assertEqual(self.bc.calls, [])

    def test_to_and_cc_edits_normalize_show_and_apply_on_prepare(self):
        jid = self.finished_job()
        c = self.client(OWNER)
        # Accept string (comma/semicolon) or list forms for to/cc, plus clearing cc
        res = c.post(
            f"/api/assist/jobs/{jid}/pieces/1/decision",
            json={
                "decision": "edited",
                "edits": {
                    "0": {
                        "to": "Vendor Rep <rep@vendor.example>, ops@vendor.example",
                        "cc": ["buyer@petrasoap.com", "BUYER@petrasoap.com"],
                        "subject": "Updated PO subject",
                        "body": "Updated body",
                    }
                },
            },
        )
        self.assertEqual(res.status_code, 200, res.text)
        change = res.json()["pieces"][0]["proposals"][0]["arguments"]["change"]
        self.assertEqual(change["to"], ["rep@vendor.example", "ops@vendor.example"])
        self.assertEqual(change["cc"], ["buyer@petrasoap.com"])
        self.assertEqual(change["subject"], "Updated PO subject")
        self.assertEqual(change["body"], "Updated body")

        # Clearing cc is allowed
        cleared = c.post(f"/api/assist/jobs/{jid}/pieces/1/decision",
                         json={"decision": "edited", "edits": {"0": {"cc": ""}}})
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertEqual(cleared.json()["pieces"][0]["proposals"][0]["arguments"]["change"]["cc"], [])

        # Prepare applies the edited to/cc/subject/body through backend.prepare_proposal
        prepared: list = []
        backend = self.backend
        backend.prepare_proposal = lambda who, proposal, origin, citations=(): (prepared.append(proposal) or "pw_to")
        desk = type("D", (), {"card": lambda s, person, pid: {"prepared_id": pid}})()
        backend._pw_desk = lambda who: desk
        backend._pw_person = lambda who: "person"
        backend._pw_do = lambda step: step()
        backend._apa_job_stage = lambda card: "open"
        backend._pw_card = lambda card: m.PreparedWrite(prepared_id=card["prepared_id"], state="prepared")
        got = c.post(f"/api/assist/jobs/{jid}/pieces/1/changes/0/prepare")
        self.assertEqual(got.status_code, 200, got.text)
        self.assertEqual(len(prepared), 1)
        sent_change = prepared[0]["arguments"]["change"]
        self.assertEqual(sent_change["to"], ["rep@vendor.example", "ops@vendor.example"])
        self.assertEqual(sent_change["cc"], [])
        self.assertEqual(sent_change["subject"], "Updated PO subject")
        self.assertEqual(sent_change["body"], "Updated body")

    def test_job_request_accepts_structured_options_and_strips_bracketed_metadata(self):
        got = self.client(OWNER).post(
            "/api/assist/jobs",
            json={
                "text": "Chase PO100109 with Croda [Prepare all required cross-system writes]",
                "options": {"prepare_writes": True, "note": "card 4111 1111 1111 1111"}, "confirmed": True,
            },
        )
        self.assertEqual(got.status_code, 200, got.text)
        body = got.json()
        self.assertEqual(body["text"], "Chase PO100109 with Croda")
        stored_detail = self.log.rows[-1]["detail"]
        self.assertEqual(stored_detail["options"]["prepare_writes"], True)
        self.assertNotIn("4111 1111 1111 1111", stored_detail["options"]["note"])

    def test_a_change_is_prepared_once_with_the_persons_edit_and_a_reopen_answers_the_same_card(self):
        jid = self.finished_job()
        aj.append(self.log, jid, OWNER[1], "decided", {"piece": 1, "decision": "edited", "text": "",
                                                       "edits": {"0": {"body": "Edited body"}}})
        prepared: list = []
        backend = self.backend
        backend.prepare_proposal = lambda who, proposal, origin, citations=(): (prepared.append((proposal, origin, list(citations))) or "pw_1")
        desk = type("D", (), {"card": lambda s, person, pid: {"prepared_id": pid}})()
        backend._pw_desk = lambda who: desk
        backend._pw_person = lambda who: "person"
        backend._pw_do = lambda step: step()
        backend._pw_card = lambda card: type("C", (), {"model_dump": lambda s, **k: card, "prepared_id": card["prepared_id"]})()
        backend._apa_job_stage = lambda card: "open"
        backend._pw_card = lambda card: m.PreparedWrite(prepared_id=card["prepared_id"], state="prepared")
        url = f"/api/assist/jobs/{jid}/pieces/1/changes/0/prepare"
        first = self.client(OWNER).post(url)
        self.assertEqual((first.status_code, first.json()["prepared_id"]), (200, "pw_1"), first.text)
        self.assertEqual(len(prepared), 1)
        proposal, origin, cites = prepared[0]
        self.assertEqual((origin, proposal["arguments"]["change"]["body"], cites), ("assist_job", "Edited body", ["po://1"]))
        self.assertEqual(self.log.rows[-1]["what"], "prepared")
        self.assertEqual(self.log.rows[-1]["detail"], {"piece": 1, "index": 0, "prepared_id": "pw_1"})
        again = self.client(OWNER).post(url)
        self.assertEqual((again.status_code, again.json()["prepared_id"]), (200, "pw_1"))
        self.assertEqual(len(prepared), 1)                          # the same card again, no second preparation
        self.assertEqual(self.client(OWNER).post(f"/api/assist/jobs/{jid}/pieces/1/changes/5/prepare").status_code, 404)

    def test_a_prepared_id_the_desk_does_not_hold_is_said_and_prepared_again(self):
        """Walk 12-01: a piece showed "Prepared" while /api/prepared/<id> was 404 (the prepare was logged by
        a server whose desk state is not this one's). The list names it missing; review prepares anew."""
        jid = self.finished_job()
        aj.append(self.log, jid, OWNER[1], "decided", {"piece": 1, "decision": "approved", "text": "", "edits": {}})
        aj.append(self.log, jid, OWNER[1], "prepared", {"piece": 1, "index": 0, "prepared_id": "pw_gone"})
        held: list = []

        class Desk:
            def mine(self, person, open_only=True):
                return [{"prepared_id": pid, "state": "prepared"} for pid in held]

            def card(self, person, pid):
                if pid not in held:
                    raise AssertionError("a card the desk does not hold was asked for")
                return {"prepared_id": pid, "state": "prepared"}
        backend = self.backend
        backend._pw_desk, backend._pw_person = (lambda who: Desk()), (lambda who: "person")
        backend._pw_do = lambda step: step()
        backend._apa_job_stage = lambda card: "open"
        backend._pw_card = lambda card: m.PreparedWrite(prepared_id=card["prepared_id"], state="prepared")
        backend.prepare_proposal = lambda who, proposal, origin, citations=(): (held.append("pw_new") or "pw_new")
        piece = self.client(OWNER).get("/api/assist/jobs").json()["jobs"][0]["pieces"][0]
        self.assertEqual((piece["prepared_ids"], piece["prepared_missing"]), ({}, ["pw_gone"]))
        again = self.client(OWNER).post(f"/api/assist/jobs/{jid}/pieces/1/changes/0/prepare")
        self.assertEqual((again.status_code, again.json()["prepared_id"]), (200, "pw_new"), again.text)
        piece = self.client(OWNER).get("/api/assist/jobs").json()["jobs"][0]["pieces"][0]
        self.assertEqual((piece["prepared_ids"], piece["prepared_missing"]), ({"0": "pw_new"}, []))

    def test_a_piece_a_cited_record_moved_under_is_outdated_never_ready_and_prepares_nothing(self):
        """Walk 12-01: a 6-day-old piece offered to ask QC to release batches QC had released. The list and
        every open re-check the piece's cited records; a change makes it ``outdated`` with what moved, and its
        change is not prepared; a check that cannot run says so and leaves the piece as it was."""
        from unittest import mock
        jid = self.finished_job()
        batch = "api://public.app_batch_record/b1@5a1c29f59e06162d-95142"
        self.log.rows[3]["detail"]["planned_records"] = [batch]
        moved = {"status": "changed", "checked_at": "2026-12-02T01:00:00+00:00", "changed": [
            {"record_id": "Batch:b1", "type": "Batch", "label": "BC-26323F", "changed_at": "2026-11-27T13:55:52+00:00",
             "fields": [{"name": "quality_status", "before": "On-Hold", "after": "Released", "shown": True}]}]}
        seen: list = []

        def check(pg, items, held=None):
            seen.append(dict(items))
            return {key: moved for key in items}
        self.backend.prepare_proposal = lambda *a, **k: self.fail("an outdated change was prepared")
        with mock.patch("operating.premise.check", side_effect=check):
            [job] = self.client(OWNER).get("/api/assist/jobs").json()["jobs"]
            refused = self.client(OWNER).post(f"/api/assist/jobs/{jid}/pieces/1/changes/0/prepare")
        self.assertEqual(seen[0], {(jid, 1): ([batch], "2026-11-24T20:00:00+00:00")})
        piece = job["pieces"][0]
        self.assertEqual(piece["status"], "outdated")
        self.assertEqual(piece["premise"]["changed"][0]["fields"][0]["after"], "Released")
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertIn("BC-26323F", refused.json()["error"]["message"])
        self.assertNotIn("prepared", self.log.whats(jid)[4:])
        unchecked = {"status": "unchecked", "checked_at": "", "changed": [], "reason": "could not re-read"}
        with mock.patch("operating.premise.check", side_effect=lambda pg, items, held=None: {k: unchecked for k in items}):
            piece = self.client(OWNER).get("/api/assist/jobs").json()["jobs"][0]["pieces"][0]
        self.assertEqual((piece["status"], piece["premise"]["status"]), ("prepared", "unchecked"))

    def test_missing_0082_table_returns_not_run_instead_of_500(self):
        class MissingTable(Exception):
            sqlstate = "42P01"

        class MissingLog(Log):
            def execute(self, sql, params=()):
                raise MissingTable('relation "assist.job_log" does not exist')

        self.backend.memory = type("M", (), {"pool": MissingLog()})()
        got = self.client(OWNER).get("/api/assist/jobs")
        self.assertEqual(got.status_code, 200, got.text)
        self.assertEqual(got.json()["status"], "not_run")
        self.assertIn("0082", got.json()["reason"])
        self.assertEqual(self.client(OWNER).post("/api/assist/jobs", json={"text": "chase", "confirmed": True}
                                                 ).status_code, 409)

    def test_piece_with_more_than_limit_changes_reports_over_limit_and_explains_refusal(self):
        from operating import autopilot_jobs as ajobs
        jid = "m" * 24
        total = ajobs.MOST + 2
        aj.append(self.log, jid, OWNER[1], "requested", {"text": "many changes"}, origin="person")
        aj.append(self.log, jid, OWNER[1], "started", {})
        aj.append(self.log, jid, OWNER[1], "planned", {"summary": "s", "checklist": [], "found": "", "not_found": "",
                                                       "nothing": "", "pieces": 1})
        aj.append(self.log, jid, OWNER[1], "piece", {"n": 1, "title": "Many", "instruction": "i", "status": "prepared",
                                                     "proposals": [MAIL] * total, "reads": ["po://1"], "tool_reads": []})
        aj.append(self.log, jid, OWNER[1], "finished", {})
        listed = self.client(OWNER).get("/api/assist/jobs").json()["jobs"]
        piece = listed[0]["pieces"][0]
        self.assertEqual((len(piece["proposals"]), piece["changes_over_limit"]), (total, 2))
        over = self.client(OWNER).post(f"/api/assist/jobs/{jid}/pieces/1/changes/{ajobs.MOST}/prepare")
        self.assertEqual(over.status_code, 409)
        self.assertIn(str(ajobs.MOST), over.json()["error"]["message"])


class Notes(unittest.TestCase):
    def test_a_person_with_no_memory_key_has_no_notes_and_the_session_goes_on(self):
        """The prepared sessions' notes read crashed with a NameError for a person without a key (11-24 pilot)."""
        from operator_api import autopilot_context as ac
        notes = ac.person_notes(type("Mem", (), {"pool": None})())
        with self.assertLogs("operator_api.autopilot_context", level="INFO"):
            self.assertEqual(notes("not-a-person-id"), [])

    def test_person_notes_includes_instructions_and_preferences(self):
        """Standing instructions and preferences in Memory must reach Assist jobs and prepared sessions."""
        from operator_api import autopilot_context as ac
        from operator_api.memory import CORE_KINDS
        seen: dict = {}

        class FakeMem:
            pool = None

            def items(self, reader, *, kinds=(), limit=None):
                seen["kinds"] = tuple(kinds)
                seen["limit"] = limit
                return [
                    {"kind": "instruction", "text": "Always CC purchasing on PO delays", "records": ["po://1"]},
                    {"kind": "preference", "text": "Keep replies under 4 lines", "records": []},
                    {"kind": "fact", "text": "Croda lead time is 6 weeks", "records": []},
                ]

        notes = ac.person_notes(FakeMem())
        # Patch DraftContext._key via closure cell
        from unittest import mock
        with mock.patch.object(ac.DraftContext, "_key", return_value="u-1"):
            got = notes("ana@plx.example")
        self.assertEqual(seen["kinds"], CORE_KINDS)
        self.assertEqual(got, [
            "[instruction] Always CC purchasing on PO delays (about po://1)",
            "[preference] Keep replies under 4 lines",
            "Croda lead time is 6 weeks",
        ])


if __name__ == "__main__":
    unittest.main()
