"""Files the model makes outside a chat (``operator_api.model_files``): a chart as Word,
PowerPoint or PDF, a brief's attachment, an answer to save. It runs in the background and
the page follows it; the file is the model's own (an Ask run for the person), kept for them
only; a run that made nothing says what the model answered. Evidence: isolated-fixture."""
from __future__ import annotations

import time
import unittest
from unittest import mock

from operator_api import model_files as mf
from operator_api.tests.test_instruct import Desk

CHART = {"kind": "bar", "title": "Open POs by supplier", "x": "supplier",
         "labels": ["Acme", "Beta"], "series": [{"name": "open", "values": [10.5, 3]}],
         "rows": 2, "sql": "SELECT supplier, sum(open) FROM po GROUP BY 1"}


class ModelFiles(Desk):
    def setUp(self):
        super().setUp()
        self.runs = []
        self.backend._model_file_spawn = self.runs.append

    def backend_reader(self):
        from types import SimpleNamespace
        return SimpleNamespace(key="staff:ana", session=SimpleNamespace(view_as=False))

    def start(self, client=None, **body):
        return (client or self.ana).post("/api/model-files", json=body)

    def test_a_chart_as_word_is_the_models_own_file_followed_until_made(self):
        got = self.start(kind="docx", name="Open POs", chart=CHART).json()
        self.assertEqual(got["status"], "running", got)
        self.assertIn("Still making the Word file", got["message"])
        state = self.ana.get(f"/api/model-files/{got['job_id']}").json()
        self.assertEqual(state["status"], "running")
        self.assertEqual(len(self.runs), 1)
        self.runs[0]()
        asked = self.backend.asked[-1]
        self.assertTrue(asked.startswith("Make the file Open POs.docx (docx) "), asked)
        for shown in ("Open POs by supplier", "Acme\t10.5", "Beta\t3",
                      "SELECT supplier, sum(open) FROM po GROUP BY 1"):
            self.assertIn(shown, asked)
        made = self.ana.get(f"/api/model-files/{got['job_id']}").json()
        self.assertEqual(made["status"], "made", made)
        self.assertEqual(self.ana.get(made["download_url"]).status_code, 200)
        # theirs only: another reader neither follows it nor opens the file
        self.assertEqual(self.ben.get(f"/api/model-files/{got['job_id']}").status_code, 404)
        self.assertEqual(self.ben.get(made["download_url"]).status_code, 404)

    def test_the_same_request_while_its_run_goes_on_joins_it(self):
        first = self.start(kind="docx", name="Open POs", chart=CHART).json()
        again = self.start(kind="docx", name="Open POs", chart=CHART).json()   # a double click
        self.assertEqual(again["job_id"], first["job_id"])
        self.assertEqual(len(self.runs), 1)
        other = self.start(kind="pdf", name="Open POs", chart=CHART).json()   # another request
        self.assertNotEqual(other["job_id"], first["job_id"])
        self.assertEqual(len(self.runs), 2)
        self.runs[0]()
        # done: the same request again is a new run (a new file wanted)
        later = self.start(kind="docx", name="Open POs", chart=CHART).json()
        self.assertNotEqual(later["job_id"], first["job_id"])
        self.assertEqual(len(self.runs), 3)
        # racing requests (one process or several): exactly one run starts
        import threading
        got: list = []
        body = {"kind": "docx", "name": "Race", "text": "Spend is up."}
        threads = [threading.Thread(target=lambda: got.append(
            self.backend.model_file_start(self.backend_reader(), body)["job_id"]))
            for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(set(got)), 1, got)
        self.assertEqual(len(self.runs), 4)

    def test_another_readers_job_is_none_of_theirs(self):
        mine = self.start(kind="docx", name="Open POs", chart=CHART).json()
        self.assertEqual(self.ben.get(f"/api/model-files/{mine['job_id']}").status_code, 404)
        # the same request from another person is their own run, never a join to Ana's
        theirs = self.start(self.ben, kind="docx", name="Open POs", chart=CHART).json()
        self.assertNotEqual(theirs["job_id"], mine["job_id"])
        self.assertEqual(self.ana.get(f"/api/model-files/{theirs['job_id']}").status_code, 404)

    def test_a_run_that_made_nothing_or_died_or_stalled_is_said(self):
        def idle(reader, request, **kw):
            yield "answer", {"direct_answer": "I could not draw it.", "documents": []}
        got = self.start(kind="pdf", name="x", text="Spend is up.").json()
        with mock.patch.object(self.backend, "ask", idle):
            self.runs[-1]()
        state = self.ana.get(f"/api/model-files/{got['job_id']}").json()
        self.assertEqual(state["status"], "not_made")
        self.assertIn("I could not draw it.", state["why"])

        def broken(reader, request, **kw):
            raise RuntimeError("down")
            yield
        got = self.start(kind="pdf", name="x", text="Spend is up.").json()
        with mock.patch.object(self.backend, "ask", broken):
            self.runs[-1]()
        self.assertIn("RuntimeError", self.ana.get(f"/api/model-files/{got['job_id']}").json()["why"])

        got = self.start(kind="pdf", name="x", text="Spend is up.").json()
        with mock.patch.object(mf, "STALE_SECONDS", 0):
            stale = self.ana.get(f"/api/model-files/{got['job_id']}").json()
        self.assertEqual(stale["status"], "not_made")

    def test_bad_or_too_large_requests_are_refused_with_why(self):
        for body in ({"kind": "odt", "name": "x", "text": "y"},
                     {"kind": "docx", "name": "x"},
                     {"kind": "docx", "name": "x", "chart": dict(CHART, labels=["only"])},
                     {"kind": "docx", "name": "x", "chat": "not-a-chat"},
                     {"kind": "docx", "name": "x", "text": "y", "extra": 1}):
            self.assertEqual(self.start(**body).status_code, 422, body)
        with mock.patch.object(mf, "MAX_BRIEF", 10):
            big = self.start(kind="docx", name="x", text="y" * 11)
        self.assertEqual(big.status_code, 422)
        self.assertIn("at most 10", big.json()["error"]["message"])   # said, never cut
        self.assertEqual(self.runs, [])
        self.assertEqual(self.ana.get("/api/model-files/mf_" + "0" * 20).status_code, 404)

    def test_a_chat_answer_is_read_from_the_readers_own_log(self):
        self.backend._sp_chat_details = lambda reader, chat: (
            [{"direct_answer": "Late PO exposure is $142,500."}] if chat == "chat:c42" else [])
        got = self.start(kind="docx", name="Exposure", chat="chat:c42").json()
        self.runs[-1]()
        self.assertIn("Late PO exposure is $142,500.", self.backend.asked[-1])
        self.assertEqual(self.ana.get(f"/api/model-files/{got['job_id']}").json()["status"],
                         "made")
        self.assertEqual(self.start(kind="docx", name="x", chat="chat:other").status_code, 404)


if __name__ == "__main__":
    unittest.main()
