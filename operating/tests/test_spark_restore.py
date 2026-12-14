import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy" / "backup"))
import spark_restore as sr  # noqa: E402


class Fake:
    def __init__(self, fail_on=None, counts="biz.a|5\nbiz.b|7\n", free="  900G\n"):
        self.calls, self.fail_on, self.counts, self.free = [], fail_on, counts, free

    def __call__(self, argv, **kw):
        script = argv[-1]
        self.calls.append(script)
        if self.fail_on and self.fail_on in script:
            return subprocess.CompletedProcess(argv, 3, "", "secret value")
        out = self.free if "df -BG" in script else self.counts if "psql" in script else ""
        return subprocess.CompletedProcess(argv, 0, out, "")


class SparkRestore(unittest.TestCase):
    def dump(self):
        d = tempfile.NamedTemporaryFile(delete=False)
        d.write(b"x")
        d.close()
        return Path(d.name)

    def test_counts_come_back_and_the_database_is_always_dropped(self):
        f = Fake()
        got = sr.restore_on("sb4ec", self.dump(), {"biz.a": 5, "biz.b": 7, "biz.c": None},
                            "plx_restore_test_1", runner=f)
        self.assertEqual(got, {"biz.a": 5, "biz.b": 7})
        self.assertIn("dropdb --if-exists --force plx_restore_test_1", f.calls[-1])
        self.assertTrue(any("pg_restore --exit-on-error" in c for c in f.calls))
        # its own cluster, never the test runner's (which sits at its connection limit during a
        # test batch): made and started before the database, stopped after it is dropped
        start = next(c for c in f.calls if "createdb" in c)
        self.assertIn("initdb", start)
        self.assertIn("PGPORT=5434", start)
        self.assertNotIn("5433", start)
        self.assertIn("pg_ctl -D $HOME/plx-restore/data -m fast stop", f.calls[-1])

    def test_failed_restore_still_drops_and_never_prints_remote_output(self):
        f = Fake(fail_on="pg_restore")
        with self.assertRaises(sr.SparkRestoreError) as e:
            sr.restore_on("sb4ec", self.dump(), {"biz.a": 5}, "plx_restore_test_1", runner=f)
        self.assertNotIn("secret", str(e.exception))
        self.assertIn("dropdb", f.calls[-1])

    def test_low_disk_refuses_before_anything_is_created(self):
        f = Fake(free="  50G\n")
        with self.assertRaises(sr.SparkRestoreError):
            sr.restore_on("sb4ec", self.dump(), {"biz.a": 5}, "plx_restore_test_1", runner=f)
        self.assertEqual(len(f.calls), 1)

    def test_unexpected_names_are_refused(self):
        for table in ("biz.a; drop", "a"):
            with self.assertRaises(sr.SparkRestoreError):
                sr.restore_on("sb4ec", self.dump(), {table: 1}, "plx_restore_test_1", runner=Fake())
        with self.assertRaises(sr.SparkRestoreError):
            sr.restore_on("sb4ec", self.dump(), {"biz.a": 1}, "x; rm", runner=Fake())

    def test_extensions_the_spark_lacks_are_left_out_of_the_list_only(self):
        toc = ("6; 3079 209622031 EXTENSION - pg_repack \n6339; 0 0 COMMENT - EXTENSION pg_repack \n"
               "3; 3079 16714 EXTENSION - pg_trgm \n10; 1259 5 TABLE biz alerts me\n"
               "2; 3079 1 EXTENSION - plpgsql \n")
        out, left = sr.without_unavailable_extensions(toc, ["pg_trgm"])
        self.assertEqual(left, ["pg_repack"])
        self.assertIn("pg_trgm", out)
        self.assertIn("TABLE biz alerts", out)
        self.assertNotIn("pg_repack", out)
        self.assertIn("plpgsql", out)


if __name__ == "__main__":
    unittest.main()


class PolicyRoles(unittest.TestCase):
    """Row-security policies name roles, and roles are cluster-wide (never in a dump): a
    restore into another cluster creates them first, or pg_restore stops at the first policy
    (12-11: the nightly restore test failed on every set after policies named plx_rls_*)."""

    SQL = '''
CREATE POLICY plx_rls_class ON biz.customers AS PERMISSIVE FOR SELECT TO plx_rls_reader
  USING (access_class = ANY (current_setting('plx.classes')::text[]));
CREATE POLICY plx_rls_full ON biz.customers TO plx_rls_full, "plx_rls_auditor" USING (true);
CREATE POLICY open_all ON biz.notes TO PUBLIC USING (true);
CREATE POLICY ins ON biz.notes FOR INSERT TO plx_rls_full WITH CHECK (true);
'''

    def test_the_roles_named_by_policies_public_left_out(self):
        self.assertEqual(sr.policy_roles(self.SQL),
                         ["plx_rls_auditor", "plx_rls_full", "plx_rls_reader"])
        self.assertEqual(sr.policy_roles("CREATE TABLE x (a int);"), [])

    def test_the_roles_are_created_before_the_restore_and_bad_names_refused(self):
        f = Fake()
        d = tempfile.NamedTemporaryFile(delete=False)
        d.write(b"x")
        d.close()
        sr.restore_on("sb4ec", Path(d.name), {"biz.a": 5}, "plx_restore_test_1", runner=f,
                      roles=["plx_rls_full", "plx_rls_reader"])
        made = [i for i, c in enumerate(f.calls) if "CREATE ROLE" in c]
        restore = next(i for i, c in enumerate(f.calls) if "pg_restore --exit-on-error" in c)
        self.assertEqual(len(made), 2)
        self.assertTrue(all(i < restore for i in made))
        self.assertTrue(any("CREATE ROLE plx_rls_full NOLOGIN" in f.calls[i] for i in made))
        with self.assertRaises(sr.SparkRestoreError):
            sr.restore_on("sb4ec", Path(d.name), {"biz.a": 5}, "plx_restore_test_1",
                          runner=Fake(), roles=["x; DROP DATABASE plx"])
