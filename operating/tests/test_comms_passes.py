"""plx.search's mail and Teams leg, its passes' cost: a pass started beside another and not
needed is stopped on its own connection (``operating.pg.speculative``), over the served
comms fixture of ``test_biz_comms`` (the guarded views, plx.sql's own pool)."""
from __future__ import annotations

import unittest
from unittest import mock

from operating import ontology_tools_sql as ts
from operating.tests import test_biz_comms as tbc
from operating.tests import test_table_mail_parity as tmp


class PassesThroughTheDoor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tbc.EmailsThroughTheDoor.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        tbc.EmailsThroughTheDoor.tearDownClass.__func__(cls)

    tool = tbc.EmailsThroughTheDoor.tool
    search = tbc.EmailsThroughTheDoor.search

    def test_a_stem_pass_the_word_pass_made_needless_is_stopped_not_run_on(self):
        """The stem pass starts beside the word pass; when the word pass finds a full page
        its rows are never used, so its running statement is cancelled on its own pooled
        connection (12-02: up to 17 s of the primary for nothing) and the search answers
        the same rows at once."""
        import threading
        import time as _time
        import psycopg
        from operating import call_phases
        from operating.pg import comms_search as cs
        want = self.search(tmp.OWNER, query="communicate", limit=1)
        self.assertEqual(len(want["documents"]), 1)   # a full page as typed
        real_served = cs.served

        def served(pg, guarded, **kw):
            if threading.current_thread().name.startswith("plx-attach"):
                pg.execute("SELECT pg_sleep(60)")   # the stem pass, slow
            else:
                _time.sleep(0.5)   # the word pass: the stem statement is running by then
            return real_served(pg, guarded, **kw)
        began = _time.monotonic()
        with mock.patch.object(cs, "served", served), \
                mock.patch.object(cs, "stem_tsquery", lambda stems: "'communic':*"), \
                call_phases.record() as phases:
            got = self.search(tmp.OWNER, query="communicate", limit=1)
            took = _time.monotonic() - began
            for _ in range(50):   # the cancelled statement ends on the server too
                with psycopg.connect(self.dsn, autocommit=True) as pg:
                    left = pg.execute("SELECT count(*) FROM pg_stat_activity WHERE query "
                                      "LIKE 'SELECT pg_sleep(60)%'").fetchone()[0]
                if not left:
                    break
                _time.sleep(0.1)
        self.assertEqual([h["citation"] for h in got["documents"]],
                         [h["citation"] for h in want["documents"]])
        self.assertLess(took, 30)
        self.assertEqual(left, 0)
        # Lazy stems: when the word pass already returned a full page (limit=1), the stem pass
        # is never even launched (zero wasted GIN scan or standby CPU).
        self.assertEqual(phases.get("comms.stems", [0])[0], 0, phases)

    def test_passes_waiting_on_their_rankings_never_hold_back_a_needed_stem_pass(self):
        """A meaning-rows pass holds its pass thread while its ranking runs (seconds, live);
        with 4 parallel searches those held every thread and a search's needed stem pass
        waited behind them. Four passes held now: the stem pass still runs at once."""
        import threading
        import time as _time
        release = threading.Event()
        self.addCleanup(release.set)
        for _ in range(4):
            ts._ATTACH_POOL.submit(release.wait, 60)
        began = _time.monotonic()
        got = self.search(tmp.OWNER, query="zzzcommunicating", limit=5)   # few: stems needed
        took = _time.monotonic() - began
        release.set()
        self.assertLess(took, 30)
        self.assertIn("documents", got)



class RankingQueue(unittest.TestCase):
    def test_a_ranking_that_waited_for_a_search_thread_says_how_long(self):
        """Rankings share a per-host pool of search threads: one that had to wait for a
        free thread is logged with its wait (``search_rank_queue``), so the live log says
        whether parallel searches' rankings queue."""
        import json
        import threading
        from operating.search import plug
        release = threading.Event()
        self.addCleanup(release.set)
        for _ in range(plug._POOL._max_workers):
            plug._POOL.submit(release.wait, 60)
        threading.Timer(0.3, release.set).start()
        with mock.patch.object(plug, "_rank", lambda *a, **k: "ranked"), \
                self.assertLogs("operating.search.plug", "INFO") as logs:
            self.assertEqual(plug.submit_rank(None, "owner", "q").result(timeout=30), "ranked")
        said = json.loads(logs.records[-1].getMessage().split(" ", 1)[1])
        self.assertGreaterEqual(said["waited_ms"], 250)
        self.assertEqual(said["threads"], plug._POOL._max_workers)


if __name__ == "__main__":
    unittest.main()
