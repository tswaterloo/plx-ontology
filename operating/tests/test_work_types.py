"""Work types (``operating.work_types``): what a message is about is a MODEL's reading, stored once
per reading; ``workflows.classify`` only looks it up. No keyword decides anything: the vocabulary is
the workflows' meanings, an answer outside it is never stored, a message with no label is the
typed ``unclassified`` (counted), and a store that cannot be read is stated, never guessed around.
Every pending reading is labelled once at 1, 10 and 250 readings (several batches); a run's time
leaves the rest counted in ``left``.
Evidence label: isolated-fixture (a stand-in model; the live pilot is in the module doc)."""
from __future__ import annotations

import json
import unittest
from unittest import mock

from operating import work_types as wt
from operating import workflows as wf


class Cursor:
    def __init__(self, rows, cols):
        self.rows, self.description = rows, [type("D", (), {"name": c}) for c in cols]

    def fetchall(self):
        return list(self.rows)


class FakePG:
    """The pending readings in; every upsert's rows recorded."""

    def __init__(self, n):
        self.pending = [("emails", f"m{i}", "us", f"summary {i}", "") for i in range(n)]
        self.stored: list[dict] = []

    def execute(self, sql, params=None):
        if "INSERT INTO assist.work_types" in sql:
            self.stored.extend(json.loads(params["v"]))
            return Cursor([], [])
        assert "FROM assist.readings" in sql, sql
        return Cursor(self.pending, ["source", "message_key", "from_side", "summary", "act"])


def answering(pick):
    """A stand-in model: ``pick(n, reading)`` -> the id it answers (None: no answer)."""
    calls = []

    def call(batch):
        calls.append(len(batch))
        return {n: pick(n, r) for n, r in enumerate(batch, 1) if pick(n, r) is not None}
    call.calls = calls
    return call


class Read(unittest.TestCase):
    def test_every_pending_reading_is_labelled_once_at_1_10_250(self):
        for n in (1, 10, 250):
            pg = FakePG(n)
            out = wt.read(pg, answering(lambda i, r: "reporting"), "haiku", parallel=3)
            self.assertEqual(out["labelled"], n)
            self.assertEqual(sorted(r["message_key"] for r in pg.stored), sorted(f"m{i}" for i in range(n)))
            self.assertEqual(out["status"], "ok")

    def test_an_answer_outside_the_vocabulary_or_missing_is_counted_and_never_stored(self):
        pg = FakePG(4)

        def pick(n, r):
            return {1: "shipping_freight", 2: "purchase_orders", 3: None, 4: "reporting"}[n]
        out = wt.read(pg, answering(pick), "haiku")
        self.assertEqual({r["message_key"]: r["work_type"] for r in pg.stored},
                         {"m0": "shipping_freight", "m3": "reporting"})
        self.assertEqual((out["unknown_type"], out["unanswered"], out["status"]), (1, 1, "partial"))

    def test_a_failed_call_stores_nothing_and_says_so(self):
        pg = FakePG(3)
        out = wt.read(pg, lambda batch: None, "haiku")
        self.assertEqual((pg.stored, out["failed"], out["status"]), ([], 3, "partial"))

    def test_a_run_out_of_time_counts_what_it_left_for_the_next_run(self):
        pg = FakePG(250)
        ticks = iter([0.0] + [0.0] + [999.0] * 10)
        out = wt.read(pg, answering(lambda i, r: "reporting"), "haiku", parallel=1, seconds=60,
                      clock=lambda: next(ticks))
        self.assertEqual((out["labelled"], out["left"]), (100, 150))
        self.assertEqual(len(pg.stored), 100)

    def test_the_model_is_given_the_vocabulary_and_never_a_keyword_list(self):
        prompt = wt.system_prompt()
        for w in wf.load()["workflows"]:
            self.assertIn(f"- {w['id']}: {w['means']}", prompt)
        self.assertNotIn("families", wf.load())
        self.assertEqual(wt.parse('noise [{"n": 2, "type": "reporting"}, {"n": 9, "type": "x"}]', 3),
                         {2: "reporting"})
        self.assertEqual(wt.parse("not json", 3), {})


class Lookup(unittest.TestCase):
    def test_classify_reads_the_label_and_an_unlabelled_message_is_unclassified_and_counted(self):
        with wt.use({"graph-mail://box/1": "quote_pricing"}):
            self.assertEqual(wf.classify("graph-mail://box/1"), "quote_pricing")
            self.assertEqual(wf.classify("graph-mail://box/2"), "unclassified")
            self.assertEqual(wf.classify(""), "unclassified")
            self.assertEqual(wt.status()["misses"], 2)
            self.assertIn("unclassified", wf.names())

    def test_an_item_with_no_autopilot_or_record_workflow_takes_its_messages_label(self):
        with wt.use({"teams-chat://c/1@00aa11bb22cc33dd-7": "shipping_freight"}):
            # another capture (version) of the same message has the same work type
            self.assertEqual(wf.of_item("no_such_autopilot", {"handles": ["teams-chat://c/1@00aa11bb22cc33dd-9"]}),
                             "shipping_freight")
            self.assertEqual(wf.of_item("teams_reply", {"handles": ["teams-chat://c/1"]}), "teams_chat")
            self.assertEqual(wf.of_item("no_such_autopilot", {}), "unclassified")

    def test_a_store_that_cannot_be_read_is_stated_not_guessed(self):
        saved = dict(wt._state)
        self.addCleanup(lambda: (wt._state.clear(), wt._state.update(saved)))
        wt._state.update(labels=None, error=None, hits=0, misses=0, loaded_at=None, pinned=False)
        with mock.patch("operating.pg.config.dsn", side_effect=RuntimeError("no store here")), \
                self.assertLogs("operating.work_types", "ERROR"):
            self.assertEqual(wf.classify("graph-mail://box/1"), "unclassified")
        self.assertIn("no store here", wt.status()["error"])

    def test_failed_read_retries_after_short_ttl_and_good_cache_refreshes_on_ttl(self):
        """AL3: a failed first read never caches empty until process restart, and good labels refresh on TTL."""
        saved = dict(wt._state)
        self.addCleanup(lambda: (wt._state.clear(), wt._state.update(saved)))
        wt._state.update(labels=None, error=None, hits=0, misses=0, loaded_at=None, pinned=False)

        now = [100.0]
        calls = [0]
        store_responses: list[object] = [
            RuntimeError("pg briefly unavailable"),
            {"graph-mail://box/1": "quote_pricing"},
            {"graph-mail://box/1": "quote_pricing", "graph-mail://box/2": "shipping_freight"},
        ]

        class _Conn:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_connect(*_a, **_kw):
            calls[0] += 1
            nxt = store_responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return _Conn()

        loaded_vals = [
            {"graph-mail://box/1": "quote_pricing"},
            {"graph-mail://box/1": "quote_pricing", "graph-mail://box/2": "shipping_freight"},
        ]

        with mock.patch("operating.pg.config.dsn", return_value="postgresql://test"), \
                mock.patch("psycopg.connect", side_effect=fake_connect), \
                mock.patch("operating.crypto.comms.attach"), \
                mock.patch.object(wt, "labels_of", side_effect=lambda _pg: loaded_vals.pop(0)):
            # 1. Initial failure logs error and caches empty during ERROR_RETRY_SECONDS
            with self.assertLogs("operating.work_types", "ERROR"):
                got1 = wt._load(clock=lambda: now[0])
            self.assertEqual(got1, {})
            self.assertEqual(calls[0], 1)
            self.assertIn("pg briefly unavailable", wt.status()["error"])

            # Still inside retry window: does not hammer Postgres
            now[0] += wt.ERROR_RETRY_SECONDS - 1.0
            self.assertEqual(wt._load(clock=lambda: now[0]), {})
            self.assertEqual(calls[0], 1)

            # 2. Past ERROR_RETRY_SECONDS: retries and recovers, clearing error
            now[0] += 2.0
            got2 = wt._load(clock=lambda: now[0])
            self.assertEqual(got2, {"graph-mail://box/1": "quote_pricing"})
            self.assertEqual(calls[0], 2)
            self.assertIsNone(wt.status()["error"])

            # Still inside normal CACHE_TTL_SECONDS: serves from cache without hitting Postgres
            now[0] += wt.CACHE_TTL_SECONDS - 1.0
            self.assertEqual(wt._load(clock=lambda: now[0]), {"graph-mail://box/1": "quote_pricing"})
            self.assertEqual(calls[0], 2)

            # 3. Past CACHE_TTL_SECONDS: refreshes labels from Postgres
            now[0] += 2.0
            got3 = wt._load(clock=lambda: now[0])
            self.assertEqual(got3["graph-mail://box/2"], "shipping_freight")
            self.assertEqual(calls[0], 3)

    def test_the_old_keyword_file_shape_is_refused(self):
        import tempfile
        from pathlib import Path
        raw = json.loads(Path(wf.FILE).read_text(encoding="utf-8"))
        raw["workflows"][0] = {"id": "cash_remittance", "any": ["remit"]}
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump(raw, fh)
        self.addCleanup(Path(fh.name).unlink)
        with self.assertRaises(wf.WorkflowsInvalid):
            wf.load(fh.name)


if __name__ == "__main__":
    unittest.main()
