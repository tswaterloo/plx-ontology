"""The lander's app gate (12-06): on 12-05 a batch landed app/ changes that broke two vitest tests because the
lander never ran the app's vitest. A batch whose diff touches app/
plans the Spark app job "both" (typecheck + vitest); the Spark script names the failing tests."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
GATE = ROOT / "deploy" / "ops" / "lander" / "app_gate.sh"
BATCH = ROOT / "deploy" / "ops" / "lander" / "batch_land.sh"
REMOTE = ROOT / "deploy" / "spark" / "spark_app_remote.sh"

VITEST_OUT = """ RUN  v2.1.0

 FAIL  src/lib/style.test.ts > style rules > no rounded cards
 FAIL  src/lib/copy.test.ts > copy rules > no AI tells
 FAIL  src/lib/copy.test.ts > copy rules > no AI tells
 Test Files  2 failed | 80 passed (82)
"""


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, text=True, capture_output=True).stdout.strip()


def sh(script: str, **env: str) -> str:
    full = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    full.update(env)
    return subprocess.run(["bash", "-c", f'. "{GATE}"; {script}'], env=full, text=True, capture_output=True,
                          check=True).stdout.strip()


class AppPlanTests(unittest.TestCase):
    def test_app_touched_plans_typecheck_and_vitest(self) -> None:
        self.assertEqual(sh("app_plan $'a.py\\napp/src/x.ts'"), "both")

    def test_an_app_module_token_plans_the_app_job_without_an_app_diff(self) -> None:
        self.assertEqual(sh("app_plan $'a.py' 'ontology.tests.test_x app:src/lib/y.ts'"), "both")

    def test_operator_api_alone_keeps_the_typecheck_only(self) -> None:
        self.assertEqual(sh("app_plan $'operator_api/x.py'"), "typecheck")

    def test_a_python_only_batch_plans_no_app_job(self) -> None:
        self.assertEqual(sh("app_plan $'tools/x.py\\nappendix/notes.md'"), "none")   # not a prefix match on "app"

    def test_which_lane_touched_app(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            repo = Path(t)
            subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
            git(repo, "config", "user.name", "T"); git(repo, "config", "user.email", "t@example.invalid")
            (repo / "a.txt").write_text("a"); git(repo, "add", "-A"); git(repo, "commit", "-q", "-m", "base")
            base = git(repo, "rev-parse", "HEAD")
            (repo / "app").mkdir(); (repo / "app" / "x.ts").write_text("x"); git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "app"); app_sha = git(repo, "rev-parse", "HEAD")
            git(repo, "checkout", "-q", "-B", "other", base)
            (repo / "b.txt").write_text("b"); git(repo, "add", "-A"); git(repo, "commit", "-q", "-m", "py")
            py_sha = git(repo, "rev-parse", "HEAD")
            yes = lambda sha, mods="": sh(f'lane_touches_app {repo} {base} {sha} "{mods}" && echo yes || echo no')
            self.assertEqual(yes(app_sha), "yes")
            self.assertEqual(yes(py_sha), "no")
            self.assertEqual(yes(py_sha, "app:src/x.ts"), "yes")

    def test_the_failure_line_names_the_failing_tests(self) -> None:
        out = "typecheck: ok\n" + VITEST_OUT + "vitest: FAIL\nvitest failing tests:\n  FAIL  src/lib/style.test.ts > a\n  FAIL  src/lib/copy.test.ts > b\napp abc123 both exit 1 (40 s)\n"
        line = sh(f"app_fail_summary '{out}'")
        self.assertEqual(line, "app vitest failed: FAIL  src/lib/style.test.ts > a;FAIL  src/lib/copy.test.ts > b")
        self.assertEqual(sh("app_fail_summary $'typecheck: FAIL\\nvitest: ok'"), "app typecheck failed")

    def test_a_failure_with_no_recognised_output_still_says_so(self) -> None:
        self.assertEqual(sh("app_fail_summary $'vitest: FAIL'"), "app vitest failed: no test named")


class SparkAppScriptTests(unittest.TestCase):
    def test_the_script_prints_each_failing_test_name_once_and_exits_1(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            home = tmp / "home"; (home / "plx-tests").mkdir(parents=True)
            repo = tmp / "src"
            subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
            git(repo, "config", "user.name", "T"); git(repo, "config", "user.email", "t@example.invalid")
            (repo / "app").mkdir(); (repo / "app" / "package.json").write_text("{}"); (repo / "app" / "package-lock.json").write_text("{}")
            git(repo, "add", "-A"); git(repo, "commit", "-q", "-m", "c"); sha = git(repo, "rev-parse", "HEAD")
            subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(home / "plx-tests" / "repo.git")], check=True)
            bin_ = tmp / "bin"; bin_.mkdir()
            # a stand-in npm: ci makes node_modules, run typecheck passes, test prints vitest's output (with colour codes) and fails
            (bin_ / "npm").write_text(
                '#!/bin/bash\ncase "$1" in ci) mkdir node_modules;; run) exit 0;; test) printf \'%s\\n\' "$FAKE_VITEST"; exit 1;; esac\n')
            (bin_ / "npm").chmod(0o755)
            colored = VITEST_OUT.replace(" FAIL ", " \x1b[41m FAIL \x1b[49m ", 1)
            env = {**{k: v for k, v in os.environ.items() if k != "PYTHONPATH"}, "HOME": str(home),
                   "PATH": f"{bin_}:{os.environ['PATH']}", "FAKE_VITEST": colored}
            proc = subprocess.run(["bash", str(REMOTE), sha, "both"], env=env, text=True, capture_output=True)
            out = proc.stdout + proc.stderr
            self.assertEqual(proc.returncode, 1, out)
            self.assertIn("typecheck: ok", out)
            self.assertIn("vitest: FAIL", out)
            tail = out.split("vitest failing tests:")[1]
            self.assertIn("FAIL  src/lib/copy.test.ts > copy rules > no AI tells", tail)
            self.assertEqual(tail.count("no AI tells"), 1)   # de-duplicated
            self.assertIn("no rounded cards", tail)


class BatchDropsAppLanesTests(unittest.TestCase):
    """batch_land.sh with a stand-in land-fast.sh that refuses on the app's vitest."""

    def test_only_the_lane_that_touched_app_is_dropped_and_the_log_names_the_tests(self) -> None:
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            origin = tmp / "origin.git"; subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
            repo = tmp / "repo"; subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True, capture_output=True)
            git(repo, "config", "user.name", "L"); git(repo, "config", "user.email", "l@example.invalid")
            git(repo, "checkout", "-q", "-b", "main"); (repo / "base.txt").write_text("b")
            git(repo, "add", "-A"); git(repo, "commit", "-q", "-m", "base"); git(repo, "push", "-q", "origin", "main")
            scratch = tmp / "scratch"; scratch.mkdir()

            def lane(name: str, path: str) -> str:
                git(repo, "checkout", "-q", "-B", f"lane/{name}", "origin/main")
                (repo / path).parent.mkdir(parents=True, exist_ok=True); (repo / path).write_text(name)
                git(repo, "add", "-A"); git(repo, "commit", "-q", "-m", name); git(repo, "push", "-q", "origin", f"lane/{name}")
                sha = git(repo, "rev-parse", "HEAD"); git(repo, "checkout", "-q", "--detach"); return sha

            a, b = lane("a", "app/src/x.ts"), lane("b", "docs/y.txt")
            (scratch / "landq-batch.txt").write_text(f"lane/a|{a}|app:src/x.ts|lane a\nlane/b|{b}||lane b\n")
            fake = tmp / "fake_land.sh"
            fake.write_text('#!/bin/bash\necho "APPMODS=[$LAND_APP_MODULES]" >> "$FAKE_ARGS"\n'
                            'echo "NOT LANDED 2026-12-06 09:00 ET $1@x app vitest failed: FAIL  src/a.test.ts > one;FAIL  src/b.test.ts > two (30 s; log /x)"\n')
            (tmp / "quiet.sh").write_text("exit 0\n")
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            env.update({"BATCH_LAND_ROOT": str(scratch), "BATCH_LAND_REPO": str(repo), "LAND_SCRIPT": str(fake),
                        "LAND_QUIET": str(tmp / "quiet.sh"), "LAND_DEPLOY": "true", "LAND_ONCE": "1",
                        "FAKE_ARGS": str(tmp / "args")})
            self.assertEqual(subprocess.run(["bash", str(BATCH)], env=env, capture_output=True, timeout=120).returncode, 0)
            failed = (scratch / "landq-batch.failed").read_text()
            self.assertIn("lane/a|", failed)
            self.assertIn("FAIL  src/a.test.ts > one;FAIL  src/b.test.ts > two", failed)
            self.assertNotIn("lane/b|", failed)
            self.assertIn("lane/b|", (scratch / "landq-batch.txt").read_text())       # requeued, untouched
            log = (scratch / "landq-batch.log").read_text()
            self.assertIn("dropped lane/a", log)
            self.assertIn("FAIL  src/a.test.ts > one", log)
            self.assertIn("APPMODS=[ app:src/x.ts ", (tmp / "args").read_text())      # land-fast was told the app job is wanted


if __name__ == "__main__":
    unittest.main()
