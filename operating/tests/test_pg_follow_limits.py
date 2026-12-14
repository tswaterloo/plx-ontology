"""The Postgres follower's connections carry connect, statement and lock-wait limits
(operating/pg/ontology_delta.py ``FOLLOW_LIMITS``), so a hung server or a held lock ends
a cycle instead of the follower. Evidence label: ``isolated-fixture`` (a made-up served
store; the connection is refused before any statement)."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

try:
    import psycopg
    from operating.pg import ontology_delta
except ImportError:  # psycopg not installed
    ontology_delta = None


class Refused(Exception):
    pass


@unittest.skipIf(ontology_delta is None, "psycopg not installed")
class FollowLimitTests(unittest.TestCase):
    def test_the_follower_connects_with_its_limits(self):
        with tempfile.TemporaryDirectory() as root:
            projection = Path(root) / "projection"
            projection.mkdir()
            with sqlite3.connect(projection / "ontology.sqlite") as conn:
                conn.execute("CREATE TABLE store_meta(key TEXT, value TEXT)")
                conn.execute("INSERT INTO store_meta VALUES ('content_digest', 'sha256:00')")
            seen = []

            def connect(dsn, **kwargs):
                seen.append(kwargs)
                raise Refused()
            with mock.patch.object(psycopg, "connect", side_effect=connect):
                with self.assertRaises(Refused):
                    ontology_delta.follow(root, "postgresql://made-up/db")
        self.assertEqual(seen, [ontology_delta.FOLLOW_LIMITS])
        self.assertIn("statement_timeout", ontology_delta.FOLLOW_LIMITS["options"])
        self.assertIn("lock_timeout", ontology_delta.FOLLOW_LIMITS["options"])
        self.assertTrue(ontology_delta.FOLLOW_LIMITS["connect_timeout"])


@unittest.skipIf(ontology_delta is None, "psycopg not installed")
class DeltaLockBusyTests(unittest.TestCase):
    """12-13: 15 of 16 plx-ontology-pg-follow failures were its 60 s wait for the delta
    appliers' lock running out while plx-delta (which applies the same listed layers) held
    it. Another session holding that lock ends the pass 'busy'; any other lock timeout
    still fails the run."""

    @classmethod
    def setUpClass(cls):
        from operating.tests import pg_testdb
        from operating.pg import ontology_load
        name, cls.dsn = pg_testdb.create_db()
        cls.addClassCleanup(pg_testdb.drop_db, name)
        with psycopg.connect(cls.dsn, autocommit=True) as pg:   # Postgres holds the served generation
            pg.execute("CREATE SCHEMA ontology")
            pg.execute("CREATE TABLE ontology.load_state (name text PRIMARY KEY, value jsonb)")
            pg.execute("INSERT INTO ontology.load_state VALUES ('generation', "
                       "'{\"content_digest\": \"sha256:00\"}')")
            for table in ontology_load.ORDER:
                pg.execute("INSERT INTO ontology.load_state VALUES (%s, '{}')", (f"table:{table}",))

    def _served(self, root):
        projection = Path(root) / "projection"
        (projection / "delta").mkdir(parents=True)
        with sqlite3.connect(projection / "ontology.sqlite") as conn:
            conn.execute("CREATE TABLE store_meta(key TEXT, value TEXT)")
            conn.execute("INSERT INTO store_meta VALUES ('content_digest', 'sha256:00')")
        (projection / "delta" / "CURRENT.json").write_text(
            '{"base_digest": "sha256:00", "layers": [{"store": "x.sqlite"}]}')

    def _follow(self, root):
        timeout = psycopg.errors.LockNotAvailable("canceling statement due to lock timeout")
        with mock.patch.object(ontology_delta, "apply_listed", side_effect=timeout), \
                mock.patch.object(ontology_delta, "_upkeep_or_window_yield", return_value=None):
            return ontology_delta.follow(root, self.dsn, reload=False)

    def test_holder_is_named_and_none_when_free(self):
        self.assertIsNone(ontology_delta.delta_lock_holder(self.dsn))
        with psycopg.connect(self.dsn, autocommit=True, application_name="plx-delta.service") as other:
            other.execute("SELECT pg_advisory_lock(hashtext('ontology_delta'))")
            self.assertEqual(ontology_delta.delta_lock_holder(self.dsn), "plx-delta.service")
            # a different advisory lock is not the delta lock
            other.execute("SELECT pg_advisory_unlock(hashtext('ontology_delta'))")
            other.execute("SELECT pg_advisory_lock(hashtext('something_else'))")
            self.assertIsNone(ontology_delta.delta_lock_holder(self.dsn))
        self.assertIsNone(ontology_delta.delta_lock_holder("postgresql:///no_such_db_x"))

    def test_lock_timeout_while_the_delta_cycle_applies_is_busy_else_raised(self):
        with tempfile.TemporaryDirectory() as root:
            self._served(root)
            with mock.patch.object(ontology_delta, "delta_lock_holder",
                                   return_value="plx-delta.service"):
                try:
                    got = self._follow(root)
                except psycopg.errors.LockNotAvailable:
                    self.fail("contention with the delta cycle failed the run")
            self.assertEqual((got["state"], got["lock_holder"]), ("busy", "plx-delta.service"))
            with mock.patch.object(ontology_delta, "delta_lock_holder", return_value=None):
                with self.assertRaises(psycopg.errors.LockNotAvailable):
                    self._follow(root)


if __name__ == "__main__":
    unittest.main()
