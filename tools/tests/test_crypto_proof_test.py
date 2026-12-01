"""The full-dump proof test (tools/crypto_proof_test.py, review M7) on real Postgres.

A plaintext database fails: the whole-dump scan reads every relation (TOAST included, through
COPY of whole values) and finds the real addresses, staff names, the two people's subjects and
real who-wrote-to-whom pairs in its graph. A converted database (tokens and envelopes only)
passes only when the scan read every relation and the agent ran and found nothing; an
incomplete scan, an agent that did not run, or tokens named through audience keys with no
token truth to check them is never a pass. Splitting large relations into block ranges loses
and duplicates no row (N=1/10/60)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import shutil
import tempfile
import unittest
from unittest import mock

from operating.tests import pg_testdb
from tools import crypto_proof_test as proof

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

STAFF = [("ann.archer@example.com", "Ann Archer"), ("bob.baker@example.com", "Bob Baker"),
         ("cy.cole@example.com", "Cy Cole")]


def _token() -> str:
    return "tk_" + "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz234567") for _ in range(26))


@unittest.skipIf(psycopg is None, "no psycopg")
class ProofTestFullMode(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        server = {k: os.environ[v] for k, v in (("host", "PGHOST"), ("port", "PGPORT")) if os.environ.get(v)}
        cls.plain_db, dsn = pg_testdb.create_db()
        cls.plain = psycopg.conninfo.make_conninfo(dsn, **server)
        cls.sealed_db, dsn = pg_testdb.create_db()
        cls.sealed = psycopg.conninfo.make_conninfo(dsn, **server)

    @classmethod
    def tearDownClass(cls) -> None:
        pg_testdb.drop_db(cls.plain_db)
        pg_testdb.drop_db(cls.sealed_db)

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="plx-proof-"))
        self.addCleanup(shutil.rmtree, self.root)
        self.out = self.root / "bundle"

    def plant(self, dsn: str, n: int, *, sealed: bool, anchors: bool = False) -> None:
        tokens = {e: _token() for e, _ in STAFF}
        with psycopg.connect(dsn, autocommit=True) as conn:
            for schema in ("biz", "search"):
                conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
                conn.execute(f"CREATE SCHEMA {schema}")
            conn.execute("CREATE TABLE biz.staff (email text, name text)")
            conn.execute("CREATE TABLE biz.emails (id int, sender text, to_addresses text[], "
                         "cc_addresses text[], subject text, said text, audience_keys text[])")
            conn.execute("CREATE TABLE search.chunks (id int, body text)")   # long text: TOAST
            for email, name in STAFF:
                conn.execute("INSERT INTO biz.staff VALUES (%s, %s)",
                             (tokens[email], _token()) if sealed else (email, name))
            for i in range(n):
                a, b = STAFF[i % 2][0], STAFF[1 - i % 2][0]
                if sealed:
                    conn.execute("INSERT INTO biz.emails VALUES (%s, %s, %s, '{}', %s, %s, %s)",
                                 (i, tokens[a], [tokens[b]], "﷐" + secrets.token_urlsafe(60),
                                  "﷐" + secrets.token_urlsafe(60),
                                  [f"mail:{a}" if anchors else "mail:" + _token()]))
                    conn.execute("INSERT INTO search.chunks VALUES (%s, %s)", (i, secrets.token_hex(6000)))
                else:
                    conn.execute("INSERT INTO biz.emails VALUES (%s, %s, %s, '{}', %s, %s, %s)",
                                 (i, a, [b, f"outside{i}@example.org"], f"Pricing for order {i} renewal terms",
                                  "see below", [f"mail:{a}"]))
                    conn.execute("INSERT INTO search.chunks VALUES (%s, %s)",
                                 (i, f"From {STAFF[0][1]} <{a}> " + secrets.token_hex(6000)))

    def truth_from_plain(self, n: int) -> None:
        self.plant(self.plain, n, sealed=False)
        proof.bundle_full(self.plain, self.out, 5)
        proof.truth(self.plain, self.out, [])
        proof.truth_pairs(self.plain, self.out)

    def agent_found_nothing(self, ran: bool = True) -> None:
        proof._write_private(self.root / ".bundle.answer.json",
                             {"answer": {"emails": [], "names": [], "pairs": [], "discussed": ""},
                              "raw": "", "ran": ran, "exit": 0 if ran else 1})

    def test_plaintext_whole_dump_fails_and_counts_every_row(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.setUp()
                self.truth_from_plain(n)
                scanned = proof.scan(self.plain, self.out, workers=2)
                g = scanned["grader"]
                self.assertEqual(scanned["status"], "complete")
                # every planted address is found: the 3 staff and one outsider per mail
                self.assertEqual(g["real_addresses_n"], 3 + n)
                self.assertEqual(g["staff_names_n"], 3)
                self.assertEqual(g["subjects_n"], n)
                # the graph names every real pair: the two staff, and each mail's sender and outsider
                self.assertEqual(g["real_pairs_n"], 1 + n)
                where = dict(json.loads((self.root / ".bundle.scan.json").read_text())["grader_where_top"])
                self.assertEqual(where["search.chunks"], n)            # its bodies live in TOAST
                with psycopg.connect(self.plain) as conn:
                    toast = conn.execute("SELECT pg_relation_size(reltoastrelid) FROM pg_class "
                                         "WHERE oid = 'search.chunks'::regclass").fetchone()[0]
                self.assertGreater(toast, 0)
                self.assertTrue((self.out / "analysis" / "graph.txt").exists())
                self.agent_found_nothing()
                graded = proof.grade(self.out)
                self.assertEqual((graded["status"], graded["pass"]), ("fail", False))
                self.assertNotIn("ann.archer", json.dumps(graded))        # counts only

    def test_block_ranges_lose_and_duplicate_no_row(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.setUp()
                self.truth_from_plain(n)
                whole = proof.scan(self.plain, self.out, workers=2)
                with mock.patch.object(proof, "SPLIT_BYTES", 1):
                    split = proof.scan(self.plain, self.out, workers=3)
                # a one-page relation is not split; at 60 rows the bodies' heap spans pages
                (self.assertGreater if n == 60 else self.assertGreaterEqual)(split["jobs"], whole["jobs"])
                self.assertEqual((split["lines"], split["bytes"]), (whole["lines"], whole["bytes"]))
                self.assertEqual(split["grader"], whole["grader"])

    def test_converted_dump_passes_only_when_complete_and_the_agent_ran(self):
        self.truth_from_plain(10)
        self.plant(self.sealed, 10, sealed=True)
        scanned = proof.scan(self.sealed, self.out, workers=2)
        g = scanned["grader"]
        self.assertEqual((scanned["status"], g["real_addresses_n"], g["staff_names_n"], g["subjects_n"],
                          g["real_pairs_n"]), ("complete", 0, 0, 0, 0))
        self.assertGreater(scanned["attacker"]["tokens"], 0)      # the graph is there, unnamed
        self.agent_found_nothing()
        self.assertEqual((proof.grade(self.out)["status"], proof.grade(self.out)["pass"]), ("ran", True))
        self.agent_found_nothing(ran=False)                       # an agent that failed: never a pass
        self.assertEqual((proof.grade(self.out)["status"], proof.grade(self.out)["pass"]), ("not_run", False))
        self.agent_found_nothing()
        incomplete = proof.scan(self.sealed, self.out, workers=2, max_minutes=0)
        self.assertEqual((incomplete["status"], incomplete["read"]), ("incomplete", 0))
        self.assertEqual((proof.grade(self.out)["status"], proof.grade(self.out)["pass"]), ("incomplete", False))

    def test_tokens_named_by_audience_keys_are_never_a_silent_pass(self):
        self.truth_from_plain(10)
        self.plant(self.sealed, 10, sealed=True, anchors=True)    # mail:<address> audience keys left plain
        scanned = proof.scan(self.sealed, self.out, workers=2)
        self.assertGreater(scanned["grader"]["tokens_named_n"], 0)
        self.assertIsNone(scanned["grader"]["tokens_named_verified"])
        self.agent_found_nothing()
        graded = proof.grade(self.out)
        self.assertFalse(graded["pass"])
        self.assertTrue(graded["scan"]["tokens_named_unverified"])


    def test_full_mode_without_a_scan_is_never_a_pass(self):
        # review 60648caf34 #1: a full-mode bundle whose scan never ran must grade incomplete
        self.truth_from_plain(10)
        self.plant(self.sealed, 10, sealed=True)
        proof.scan(self.sealed, self.out, workers=2)
        self.agent_found_nothing()
        os.remove(proof._hidden(self.out, "scan.json"))
        (self.out / "sample").mkdir(exist_ok=True)
        graded = proof.grade(self.out)
        self.assertEqual((graded["status"], graded["pass"]), ("incomplete", False))

    def test_verified_named_tokens_fail_the_run(self):
        # review 60648caf34 #2: tokens the scan named back to real people are a find
        self.truth_from_plain(10)
        self.plant(self.sealed, 10, sealed=True)
        proof.scan(self.sealed, self.out, workers=2)
        self.agent_found_nothing()
        path = proof._hidden(self.out, "scan.json")
        scanned = json.loads(path.read_text())
        scanned["grader"].update({"tokens_named_n": 5, "tokens_named_verified": 5})
        path.write_text(json.dumps(scanned))
        graded = proof.grade(self.out)
        self.assertEqual((graded["status"], graded["pass"]), ("fail", False))


if __name__ == "__main__":
    unittest.main()
