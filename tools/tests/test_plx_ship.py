"""deploy/ops/lander/plx_ship.py, the lander and deployer (isolated fixture: a temporary bare origin,
clone and scratch dir; stand-ins for spark_test.sh, land_shard.py, main_ci.py and plx-release that
decide from the tree: a module fails where the tree holds ``red/<module>``).

Land a batch whose failure is red on main before it too; deploy main after landing with the overlays of the
deployed commit's ship.json, restarting plx-ingest only for capture code; stop deploys (not
landings) on ship.pause; never retry a main whose deploy failed; finish the batch in flight on
SIGTERM."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
SHIP = ROOT / "deploy" / "ops" / "lander" / "plx_ship.py"
PASSING = "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        pass\n"


def failing(*names: str) -> str:
    """A test module whose tests ``names`` fail."""
    return "import unittest\n\n\nclass T(unittest.TestCase):\n" + "".join(
        f"    def {n}(self):\n        self.fail('{n} broken')\n" for n in names)

# spark_test.sh <sha> --ids <file> | --app <what>: a module fails when the tree at <sha> has red/<module>
FAKE_SPARK = r"""#!/bin/bash
sha=$1; shift
echo "$sha $*" >> "$FAKE_DIR/spark.calls"
[ -n "${FAKE_SPARK_RC:-}" ] && { echo "spark setup failed"; exit "$FAKE_SPARK_RC"; }
[ -n "${FAKE_SPARK_SLEEP:-}" ] && sleep "$FAKE_SPARK_SLEEP"
if [ "$1" = --app ]; then   # auto: the calmer Spark, here always sb4ec (a loaded one would time tests out)
  [ "$SPARK_HOST" = auto ] && echo "app host: sb4ec (sb4ec load 45 on 20 cores; s7d3d load 2 on 20 cores)"
  host=${SPARK_HOST/auto/sb4ec}; echo "$host $sha $*" >> "$FAKE_DIR/app.calls"
  if git -C "$LAND_REPO" cat-file -e "$sha:red/app" 2>/dev/null; then   # its lines: tsc errors file:line:code
    echo "typecheck: FAIL"; git -C "$LAND_REPO" show "$sha:red/app" | sed '/^$/d; s/^/typecheck error: /'; exit 1; fi
  [ "$2" = test ] || echo "typecheck: ok"
  if git -C "$LAND_REPO" cat-file -e "$sha:red/app-vitest" 2>/dev/null; then   # its lines: failing vitest tests
    echo "vitest: FAIL"; git -C "$LAND_REPO" show "$sha:red/app-vitest" | sed '/^$/d; s/^/vitest fail: /'; exit 1; fi
  if git -C "$LAND_REPO" cat-file -e "$sha:red/app-timeout" 2>/dev/null && { [ "$host" = sb4ec ] || \
       git -C "$LAND_REPO" cat-file -e "$sha:red/app-timeout-everywhere" 2>/dev/null; }; then
    echo "vitest: FAIL"; echo "vitest fail: src/q.test.tsx > Quotes > margin"
    echo "vitest timeout: src/q.test.tsx > Quotes > margin"; exit 1
  fi
  echo "vitest: ok"; exit 0
fi
ids=$2; log="$FAKE_DIR/spark-$(date +%s%N).log"; n=0; f=0; : > "$log"
while read -r id; do [ -n "$id" ] || continue; n=$((n+1))
  if git -C "$LAND_REPO" cat-file -e "$sha:red/$id" 2>/dev/null; then f=$((f+1)); echo "FAIL    1.0s $id" >> "$log"
  else echo "pass    1.0s $id" >> "$log"; fi
done < "$ids"
echo "$n modules: $((n-f)) pass, 0 known red, $f FAIL"
echo "spark run done; log $log"
[ $f = 0 ]
"""
# the tree's own tools/main_ci.py: the local re-run, the same rule
FAKE_MAIN_CI = r"""import argparse, json, os
p = argparse.ArgumentParser()
p.add_argument("--repo"); p.add_argument("--workers"); p.add_argument("--no-audit", action="store_true")
p.add_argument("--timings"); p.add_argument("--report"); p.add_argument("--modules")
a = p.parse_args()
ids = [x.strip() for x in open(a.modules[1:]) if x.strip()]
res = [{"module": i, "passed": not os.path.exists(os.path.join(a.repo, "red", i)), "known_red": False,
        "seconds": 1, "tail": ""} for i in ids]
json.dump({"results": res}, open(a.report, "w"))
"""
FAKE_SHARD = "import sys\nprint('\\n'.join(sorted({'tests.test_ok', *sys.argv[1:]})))\n"
FAKE_RUN_CACHE = "print('')\n"
# plx-release build|migrate|switch|restart: a release dir with RELEASE.json; current relinked on switch
FAKE_RELEASE = r"""#!/bin/bash
echo "$*" >> "$FAKE_DIR/release.calls"
case $1 in
  build) sha=$(git -C "$SHIP_REPO" rev-parse "$2"); shift 2; ov=()
    while [ $# -gt 0 ]; do ov+=("$2"); shift 2; done
    id=${sha:0:12}; [ ${#ov[@]} = 0 ] || id="$id-o1"
    mkdir -p "$SHIP_RELEASES/$id"
    python3 -c 'import json,sys; json.dump({"sha": sys.argv[2], "overlays": sys.argv[3:]}, open(sys.argv[1], "w"))' \
      "$SHIP_RELEASES/$id/RELEASE.json" "$sha" "${ov[@]}"
    echo "$id" ;;
  migrate) exit "${FAKE_MIGRATE_RC:-0}" ;;
  switch) ln -sfn "$2" "$SHIP_RELEASES/current" ;;
  restart) if [ "${FAKE_RESTART_RC:-0}" != 0 ]; then echo "plx-release: API not serving: rolled back" >&2; exit "$FAKE_RESTART_RC"; fi
    echo "restarted on $(basename "$(readlink "$SHIP_RELEASES/current")"): health=200 auth=ok migrations=none-pending (warm switch)" ;;
esac
"""
SHIP_CONFIG = {"about": "test", "overlays": [{"commit": "", "path": "integrations/captured_text.py", "why": "pin"}],
               "ingest_paths": ["integrations/", "operating/capture"]}


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, text=True,
                          capture_output=True).stdout.strip()


class ShipTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.origin = self.tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        self.repo = self.tmp / "repo"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.repo)], check=True, capture_output=True)
        git(self.repo, "config", "user.name", "Lander")
        git(self.repo, "config", "user.email", "lander@example.invalid")
        git(self.repo, "checkout", "-q", "-b", "main")
        for rel, text in {"tests/__init__.py": "", "tests/test_ok.py": PASSING,
                          "integrations/captured_text.py": "pinned = 1\n",
                          "integrations/capture_x.py": "x = 1\n", "operator_api/auth.py": "auth = 1\n",
                          "tools/main_ci.py": FAKE_MAIN_CI}.items():
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / rel).write_text(text)
        for name in ("__init__.py", "import_graph.py", "reviews_ledger.py", "security-paths.json"):
            (self.repo / "tools" / name).write_text((ROOT / "tools" / name).read_text())
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "pin source")
        self.pin = git(self.repo, "rev-parse", "HEAD")
        config = json.loads(json.dumps(SHIP_CONFIG))
        config["overlays"][0]["commit"] = self.pin[:12]
        self.write_main({"deploy/release/ship.json": json.dumps(config)}, "base")
        self.scratch = self.tmp / "scratch"
        self.scratch.mkdir()
        self.releases = self.tmp / "releases"
        self.releases.mkdir()
        self.fake = self.tmp / "fake"
        self.fake.mkdir()
        for name, text in (("spark_test.sh", FAKE_SPARK), ("plx-release", FAKE_RELEASE),
                           ("land_shard.py", FAKE_SHARD), ("run_cache.py", FAKE_RUN_CACHE),
                           ("alarm.sh", f'#!/bin/bash\necho "$*" >> {self.fake}/alarms\n'),
                           ("systemctl", "#!/bin/bash\n[ -e \"$FAKE_DIR/old-lander-running\" ]\n")):
            (self.fake / name).write_text(text)
            (self.fake / name).chmod(0o755)
        self.live(git(self.repo, "rev-parse", "origin/main"))   # main as it is now serves
        self.queue = self.scratch / "landq-batch.txt"
        self.inflight = self.scratch / "landq-batch.txt.inflight"
        self.failed = self.scratch / "landq-batch.failed"
        self.held = self.scratch / "landq-batch.needs-review"

    # -- fixture helpers ------------------------------------------------------------------------
    def write_main(self, files: dict, message: str) -> str:
        git(self.repo, "checkout", "-q", "main")
        for rel, text in files.items():
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / rel).write_text(text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", message)
        git(self.repo, "push", "-q", "origin", "main")
        git(self.repo, "checkout", "-q", "--detach")
        return git(self.repo, "rev-parse", "origin/main")

    def live(self, sha: str) -> str:
        rid = sha[:12] + "-o1"
        (self.releases / rid).mkdir(exist_ok=True)
        (self.releases / rid / "RELEASE.json").write_text(json.dumps(   # built as ship.json says
            {"sha": sha, "overlays": [f"{self.pin[:12]}:integrations/captured_text.py"]}))
        current = self.releases / "current"
        if current.is_symlink():
            current.unlink()
        current.symlink_to(rid)
        return rid

    def lane(self, name: str, files: dict | None = None, moves: dict | None = None) -> str:
        git(self.repo, "checkout", "-q", "-B", f"lane/{name}", "origin/main")
        for old, new in (moves or {}).items():   # renames (git mv)
            (self.repo / new).parent.mkdir(parents=True, exist_ok=True)
            git(self.repo, "mv", old, new)
        for path, text in (files if files is not None else {} if moves else {f"{name}.txt": name + "\n"}).items():
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / path).write_text(text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", f"lane {name}")
        git(self.repo, "push", "-q", "origin", f"lane/{name}")
        sha = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "--detach")
        return sha

    def line(self, name: str, sha: str, modules: str = "tests.test_ok") -> str:
        return f"lane/{name}|{sha}|{modules}|lane {name}"

    def env(self, **extra: str) -> dict:
        # never the live lander's configuration (12-11: a test run by the live lander read its real ledger)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SHIP_", "LAND_", "REVIEWS_"))}
        env.update(SHIP_ROOT=str(self.scratch), SHIP_REPO=str(self.repo), SHIP_RELEASES=str(self.releases),
                   SHIP_RELEASE_TOOL=str(self.fake / "plx-release"), SHIP_SPARK_TEST=str(self.fake / "spark_test.sh"),
                   SHIP_SHARD=str(self.fake / "land_shard.py"), SHIP_RUN_CACHE=str(self.fake / "run_cache.py"),
                   SHIP_PYTHON=sys.executable, SHIP_LOCAL_ONLY=str(self.tmp / "none"), SHIP_SCOPE="",
                   SHIP_ALARM_CMD=str(self.fake / "alarm.sh"), SHIP_SYSTEMCTL=str(self.fake / "systemctl"),
                   SHIP_OLD_UNIT="plx-batch-land.service", SHIP_NAP_S="0", SHIP_ONCE="1",
                   SHIP_INGEST_RELEASE=os.path.basename(os.readlink(self.releases / "current")),
                   FAKE_DIR=str(self.fake))
        env.update(extra)
        return env

    def ship(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        # a new session: no controlling terminal, as an agent's shell or the service (never a person's tty)
        done = subprocess.run([sys.executable, str(SHIP), *(args or ("run",))], env=self.env(**env),
                              capture_output=True, text=True, timeout=600, start_new_session=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done

    def on_main(self, sha: str) -> bool:
        git(self.repo, "fetch", "-q", "origin")
        return subprocess.run(["git", "-C", str(self.repo), "merge-base", "--is-ancestor", sha, "origin/main"]
                              ).returncode == 0

    def text(self, path: Path) -> str:
        return path.read_text() if path.exists() else ""

    def calls(self, name: str) -> list[str]:
        return self.text(self.fake / name).splitlines()

    # -- landing --------------------------------------------------------------------------------
    def test_green_lanes_land_as_one_batch_merge_and_go_live_with_the_pinned_overlays(self) -> None:
        a, b = self.lane("a"), self.lane("b", {"integrations/new_capture.py": "x = 1\n"})
        before = git(self.repo, "rev-parse", "origin/main")
        self.queue.write_text(self.line("a", a) + "\n" + self.line("b", b) + "\n")
        self.ship()
        self.assertTrue(self.on_main(a) and self.on_main(b))
        main = git(self.repo, "rev-parse", "origin/main")
        self.assertEqual(git(self.repo, "rev-parse", "origin/main^1"), before, "not one merge on main")
        self.assertTrue(git(self.repo, "log", "-1", "--format=%s", main).startswith("Land batch"))
        self.assertFalse(self.inflight.exists())
        self.assertEqual(self.text(self.queue).strip(), "")
        log = self.text(self.scratch / "ship.log")
        self.assertIn(f"LANDED {main[:10]}", log)
        # the deploy: overlays of the landed commit's ship.json, warm restart (never --cold), drain for capture code
        release = self.calls("release.calls")
        self.assertEqual(release[0], f"build {main} --overlay {self.pin[:12]}:integrations/captured_text.py")
        self.assertEqual([c.split()[0] for c in release], ["build", "migrate", "switch", "restart"])
        self.assertEqual(release[-1], "restart --with-ingest")
        self.assertNotIn("--cold", " ".join(release))
        self.assertIn("LIVE", log)
        self.assertEqual(json.loads((self.releases / "current" / "RELEASE.json").read_text())["sha"], main)

    def test_no_capture_change_restarts_without_ingest_and_a_paused_deploy_still_lands(self) -> None:
        a = self.lane("a")
        self.queue.write_text(self.line("a", a) + "\n")
        (self.scratch / "ship.pause").write_text("")
        self.ship()
        self.assertTrue(self.on_main(a))
        self.assertEqual(self.calls("release.calls"), [], "a paused ship deployed")
        self.assertIn("deploys paused", self.text(self.scratch / "ship.log"))
        self.assertNotIn("ship-paused", self.text(self.fake / "alarms"))
        old = time.time() - 13 * 3600   # a pause expires: past its bound a person hears of it
        os.utime(self.scratch / "ship.pause", (old, old))
        self.ship()
        self.assertIn("raise ship-paused", self.text(self.fake / "alarms"))
        (self.scratch / "ship.pause").unlink()
        self.ship()
        self.assertEqual(self.calls("release.calls")[-1], "restart", "ingest restarted for no capture change")

    def test_a_failure_red_on_main_before_the_batch_does_not_block_and_is_said(self) -> None:
        self.write_main({"red/tests.test_x": "", "tests/test_x.py": failing("test_a")}, "main is red")
        self.live(git(self.repo, "rev-parse", "origin/main"))
        a = self.lane("a")
        self.queue.write_text(self.line("a", a, "tests.test_x") + "\n")
        self.ship()
        self.assertTrue(self.on_main(a))
        self.assertIn("red on main before the batch too (not the lanes'): tests.test_x",
                      self.text(self.scratch / "ship.log"))
        self.assertIn("raise ship-main-red", self.text(self.fake / "alarms"))
        self.assertEqual(self.text(self.failed), "")

    def test_a_new_broken_test_in_a_module_already_red_on_main_is_the_lanes(self) -> None:
        """Review 12-16 #1: pre-existing red is matched per test, not per module."""
        self.write_main({"red/tests.test_x": "", "tests/test_x.py": failing("test_a")}, "main is red")
        self.live(git(self.repo, "rev-parse", "origin/main"))
        bad = self.lane("bad", {"tests/test_x.py": failing("test_a", "test_b")})
        self.queue.write_text(self.line("bad", bad, "tests.test_x") + "\n")
        self.ship()
        self.assertFalse(self.on_main(bad))
        self.assertIn(f"lane/bad|{bad}|tests.test_x|lane bad|failed: tests.test_x", self.text(self.failed))
        self.assertIn("new failing tests: tests.test_x.T.test_b", self.text(self.scratch / "ship.log"))

    def test_a_new_failure_drops_only_the_lane_that_names_it_and_requeues_the_rest(self) -> None:
        bad = self.lane("bad", {"red/tests.test_x": "", "tests/test_x.py": PASSING})
        good = self.lane("good")
        self.queue.write_text(self.line("bad", bad, "tests.test_x") + "\n" + self.line("good", good) + "\n")
        self.ship()
        self.assertFalse(self.on_main(bad) or self.on_main(good))
        self.assertIn(f"lane/bad|{bad}|tests.test_x|lane bad|failed: tests.test_x", self.text(self.failed))
        self.assertEqual(self.text(self.queue).splitlines(), [self.line("good", good)])
        self.assertFalse(self.inflight.exists())
        self.ship()
        self.assertTrue(self.on_main(good))

    def test_a_new_failure_no_lane_owns_refuses_the_batch_with_why(self) -> None:
        bad = self.lane("bad", {"red/tests.test_ok": ""})   # breaks the smoke module, names nothing
        self.queue.write_text(self.line("bad", bad, "") + "\n")
        self.ship()
        self.assertFalse(self.on_main(bad))
        self.assertIn("no lane names it or affects it", self.text(self.failed))

    def test_an_app_failure_is_owned_by_the_lane_that_changed_app(self) -> None:
        app = self.lane("app", {"app/page.tsx": "x\n", "red/app": ""})
        py = self.lane("py")
        self.queue.write_text(self.line("app", app, "") + "\n" + self.line("py", py) + "\n")
        self.ship()
        self.assertIn("lane/app|", self.text(self.failed))
        self.assertIn("app typecheck failed", self.text(self.failed))
        self.assertEqual(self.text(self.queue).splitlines(), [self.line("py", py)])

    def test_vitest_timeouts_on_a_loaded_spark_are_rerun_once_on_the_other_and_land(self) -> None:
        app = self.lane("app", {"app/q.tsx": "x\n", "red/app-timeout": ""})
        self.queue.write_text(self.line("app", app, "") + "\n")
        self.ship()
        self.assertTrue(self.on_main(app), self.text(self.failed))
        calls = self.calls("app.calls")
        self.assertTrue(calls[0].startswith("sb4ec ") and calls[0].endswith("--app both"), calls)
        self.assertTrue(any(c.startswith("s7d3d ") and "--app test --app-files" in c for c in calls), calls)
        self.assertIn("timed out on sb4ec", self.text(self.scratch / "ship.log"))

    def test_vitest_timeouts_on_both_sparks_are_a_failure_by_name(self) -> None:
        app = self.lane("app", {"app/q.tsx": "x\n", "red/app-timeout": "", "red/app-timeout-everywhere": ""})
        py = self.lane("py")
        self.queue.write_text(self.line("app", app, "") + "\n" + self.line("py", py) + "\n")
        self.ship()
        self.assertFalse(self.on_main(app))
        self.assertIn("src/q.test.tsx > Quotes > margin (timed out on sb4ec, again on s7d3d)", self.text(self.failed))
        self.assertEqual(self.text(self.queue).splitlines(), [self.line("py", py)])

    def _app_red_on_main(self, red: dict, lane_red: dict) -> tuple[str, str]:
        self.write_main(red, "main's app is red")
        self.live(git(self.repo, "rev-parse", "origin/main"))
        app = self.lane("app", {"app/q.tsx": "x\n", **lane_red})
        self.queue.write_text(self.line("app", app, "") + "\n")
        self.ship()
        return app, self.text(self.failed)

    def test_app_failures_red_on_main_by_the_same_names_land(self) -> None:
        """Review 12-16 (re-review #1): app red is matched by name, not yes/no."""
        app, failed = self._app_red_on_main({"red/app-vitest": "src/a.test.tsx > A > one\n"}, {})
        self.assertTrue(self.on_main(app), failed)
        self.assertIn("red on main before the batch too", self.text(self.scratch / "ship.log"))

    def test_a_different_vitest_test_broken_beside_main_red_is_the_lanes(self) -> None:
        app, failed = self._app_red_on_main({"red/app-vitest": "src/a.test.tsx > A > one\n"},
                                            {"red/app-vitest": "src/a.test.tsx > A > one\nsrc/b.test.tsx > B > two\n"})
        self.assertFalse(self.on_main(app))
        self.assertIn(f"lane/app|{app}|", failed)
        self.assertIn("new: vitest src/b.test.tsx > B > two", self.text(self.scratch / "ship.log"))

    def test_a_new_typecheck_error_beside_main_red_is_the_lanes_and_the_same_one_is_not(self) -> None:
        app, failed = self._app_red_on_main({"red/app": "src/a.tsx:3:TS2322\n"},
                                            {"red/app": "src/a.tsx:3:TS2322\nsrc/c.tsx:9:TS2345\n"})
        self.assertFalse(self.on_main(app))
        self.assertIn("new: typecheck src/c.tsx:9:TS2345", self.text(self.scratch / "ship.log"))
        same = self.lane("same", {"app/r.tsx": "y\n"})
        self.queue.write_text(self.line("same", same, "") + "\n")
        self.ship()
        self.assertTrue(self.on_main(same), self.text(self.failed))

    def test_an_unnamed_app_failure_is_never_pre_existing(self) -> None:
        app, failed = self._app_red_on_main({"red/app": ""}, {})   # typecheck FAIL naming no error, on both
        self.assertFalse(self.on_main(app))
        self.assertIn(f"lane/app|{app}|", failed)

    def test_a_check_with_no_verdict_requeues_every_lane_untouched(self) -> None:
        a = self.lane("a")
        self.queue.write_text(self.line("a", a) + "\n")
        self.ship(FAKE_SPARK_RC="96")
        self.assertFalse(self.on_main(a))
        self.assertEqual(self.text(self.queue).splitlines(), [self.line("a", a)])
        self.assertEqual(self.text(self.failed), "")
        self.assertIn("no verdict", self.text(self.scratch / "ship.log"))

    def test_a_conflict_fails_the_lane_with_its_files(self) -> None:
        a = self.lane("a", {"shared.txt": "a\n"})
        b = self.lane("b", {"shared.txt": "b\n"})
        self.queue.write_text(self.line("a", a) + "\n" + self.line("b", b) + "\n")
        self.ship()
        self.assertTrue(self.on_main(a))
        self.assertIn(f"lane/b|{b}|tests.test_ok|lane b|conflict: shared.txt", self.text(self.failed))

    def test_a_killed_batch_is_recovered_and_a_landed_lane_is_not_requeued(self) -> None:
        landed, waiting = self.lane("landed"), self.lane("waiting")
        git(self.repo, "push", "-q", "origin", f"{landed}:refs/heads/main")
        self.inflight.write_text(self.line("landed", landed) + "\n" + self.line("waiting", waiting) + "\n")
        self.ship(SHIP_SPARK_TEST="/bin/false")   # recovered into the queue, then no verdict: kept queued
        self.assertEqual(self.text(self.queue).splitlines(), [self.line("waiting", waiting)])
        self.assertIn("already on origin/main: not requeued", self.text(self.scratch / "ship.log"))

    def test_sixty_lanes_land_once_each_none_lost(self) -> None:
        for n in (1, 10, 60):
            shas = [self.lane(f"n{n}-{i}") for i in range(n)]
            self.queue.write_text("".join(self.line(f"n{n}-{i}", s) + "\n" for i, s in enumerate(shas)))
            started = time.monotonic()
            self.ship()
            took = time.monotonic() - started
            self.assertTrue(all(self.on_main(s) for s in shas), f"N={n}: a lane is missing on main")
            merges = git(self.repo, "log", "--format=%s", "origin/main^1..origin/main")
            for i in range(n):
                self.assertEqual(merges.count(f"Batch: merge lane/n{n}-{i}@"), 1, f"N={n} lane {i}")
            self.assertEqual(self.text(self.failed), "")
            self.assertFalse(self.inflight.exists())
            self.assertLess(took, 120 + 2 * n, f"N={n} took {took:.0f} s")

    # -- the review hold ------------------------------------------------------------------------
    def test_only_a_risky_path_lane_waits_for_a_person_and_its_review_releases_it(self) -> None:
        plain = self.lane("plain")
        risky = self.lane("risky", {"operating/pg/migrations/0999_x.sql": "select 1;\n"})
        # The list is origin/main's
        unlist = self.lane("unlist", {"tools/security-paths.json": json.dumps({"why": "", "groups": {"x": ["nothing/"]}})})
        self.queue.write_text("\n".join([self.line("plain", plain), self.line("risky", risky),
                                         self.line("unlist", unlist)]) + "\n")
        self.ship()
        self.assertTrue(self.on_main(plain))
        self.assertFalse(self.on_main(risky) or self.on_main(unlist))
        self.assertEqual(sorted(self.text(self.held).splitlines()),
                         sorted([self.line("risky", risky), self.line("unlist", unlist)]))
        self.assertIn("needs review: held lane/risky", self.text(self.scratch / "ship.log"))
        done = self.ship("review", risky, "PASS", "reviewer-agent")   # migrations: needs review
        self.assertIn("released lane/risky", done.stdout)
        self.assertEqual(self.text(self.held).splitlines(), [self.line("unlist", unlist)])
        self.ship()
        self.assertTrue(self.on_main(risky))
        self.assertFalse(self.on_main(unlist))

    def test_a_reviewer_pass_releases_a_review_group_but_a_permission_path_needs_a_person(self) -> None:
        mig = self.lane("mig", {"operating/pg/migrations/0999_x.sql": "select 1;\n"})
        perm = self.lane("perm", {"operator_api/auth.py": "auth = 2\n"})
        self.queue.write_text(self.line("mig", mig) + "\n" + self.line("perm", perm) + "\n")
        self.ship()
        self.ship("review", mig, "PASS", "reviewer-agent")
        self.ship("review", perm, "PASS", "reviewer-agent")
        self.assertEqual(self.text(self.held).splitlines(), [self.line("perm", perm)])
        self.ship()
        self.assertTrue(self.on_main(mig))
        self.assertFalse(self.on_main(perm))
        # a person's PASS is never a bare name: without their own quoted words it is refused, nothing written
        done = subprocess.run([sys.executable, str(SHIP), "review", perm, "PASS", "supervisor", "--by", "Vince"],
                              env=self.env(), capture_output=True, text=True, timeout=120, start_new_session=True)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("--human needs --quote", done.stderr)
        self.assertNotIn("Vince", self.text(self.scratch / "reviews-ledger.jsonl"))
        # The ledger keeps them with the recorder and time
        self.ship("review", perm, "PASS", "supervisor", "--quote", "yes, ship the auth change", "--by", "Vince")
        entry = json.loads(self.text(self.scratch / "reviews-ledger.jsonl").splitlines()[-1])
        self.assertEqual((entry["human"], entry["quote"], entry["by"], entry["reviewer"]),
                         (True, "yes, ship the auth change", "Vince", "supervisor"))
        self.assertTrue(entry["recorder"] and entry["at"])
        self.ship()
        self.assertTrue(self.on_main(perm))
        log = self.text(self.scratch / "ship.log")   # every human PASS is in the log with its quote
        self.assertIn('HUMAN PASS ' + perm[:12] + ' by Vince: "yes, ship the auth change" (recorded by supervisor)', log)
        self.assertIn('HUMAN PASS used for lane/perm@' + perm[:10], log)

    def test_renaming_a_risky_file_off_the_list_is_held(self) -> None:
        """Review 12-16 #2: a rename counts at its old path too."""
        moved = self.lane("moved", moves={"operator_api/auth.py": "other/auth.py"})
        self.queue.write_text(self.line("moved", moved) + "\n")
        self.ship()
        self.assertFalse(self.on_main(moved))
        self.assertIn("operator_api/auth.py", self.text(self.scratch / "ship.log"))
        self.assertEqual(self.text(self.held).splitlines(), [self.line("moved", moved)])

    def test_renaming_capture_code_away_restarts_ingest(self) -> None:
        moved = self.lane("moved", moves={"integrations/capture_x.py": "other/capture_x.py"})
        self.queue.write_text(self.line("moved", moved) + "\n")
        self.ship()
        self.assertTrue(self.on_main(moved))
        self.assertEqual(self.calls("release.calls")[-1], "restart --with-ingest")

    def test_a_failed_review_keeps_the_lane_held(self) -> None:
        risky = self.lane("risky", {"deploy/ops/lander/x.sh": "echo\n"})
        self.queue.write_text(self.line("risky", risky) + "\n")
        self.ship()
        self.ship("review", risky, "FAIL", "reviewer-agent")
        self.assertEqual(self.text(self.held).splitlines(), [self.line("risky", risky)])
        self.assertEqual(self.text(self.queue).strip(), "")

    # -- the deployer ---------------------------------------------------------------------------
    def test_a_failed_restart_alarms_and_that_main_is_not_retried(self) -> None:
        a = self.lane("a")
        self.queue.write_text(self.line("a", a) + "\n")
        self.ship(FAKE_RESTART_RC="1")
        self.assertTrue(self.on_main(a), "a deploy failure must not hold the landing")
        log = self.text(self.scratch / "ship.log")
        self.assertIn("NOT LIVE", log)
        self.assertIn("raise ship-deploy", self.text(self.fake / "alarms"))
        builds = [c for c in self.calls("release.calls") if c.startswith("build")]
        self.ship()
        self.assertEqual([c for c in self.calls("release.calls") if c.startswith("build")], builds,
                         "the failed main was built again")
        b = self.lane("b")   # the next landing is tried
        self.queue.write_text(self.line("b", b) + "\n")
        self.ship()
        self.assertEqual(self.calls("release.calls")[-1], "restart")
        self.assertIn("clear ship-deploy", self.text(self.fake / "alarms"))

    def test_an_open_migration_window_waits_without_failing(self) -> None:
        a = self.lane("a")
        self.queue.write_text(self.line("a", a) + "\n")
        self.ship(FAKE_MIGRATE_RC="75")
        self.assertNotIn("switch", " ".join(self.calls("release.calls")))
        self.assertFalse((self.scratch / "ship-deploy-failed").exists())
        builds = len(self.calls("release.calls"))
        self.ship()   # backs off: no rebuild every minute while the window is open
        self.assertEqual(len(self.calls("release.calls")), builds)
        main, _due, wait = (self.scratch / "ship-deploy-window").read_text().split()
        self.assertEqual(wait, "300")
        (self.scratch / "ship-deploy-window").write_text(f"{main} 0 {wait}\n")   # the wait is over
        self.ship(FAKE_MIGRATE_RC="75")
        self.assertEqual((self.scratch / "ship-deploy-window").read_text().split()[2], "600", "no doubling")
        (self.scratch / "ship-deploy-window").write_text(f"{main} 0 600\n")
        self.ship()
        self.assertIn("LIVE", self.text(self.scratch / "ship.log"))

    def test_a_ship_config_of_unknown_shape_refuses_the_deploy(self) -> None:
        for bad in ({"overlays": "df54bb131484:x"}, {"overlays": [{"commit": "zz", "path": "x", "why": "y"}],
                                                      "ingest_paths": ["integrations/"]},
                    {"overlays": [], "ingest_paths": []}):
            self.write_main({"deploy/release/ship.json": json.dumps(bad)}, "bad config")
            self.ship()
            self.assertEqual([c for c in self.calls("release.calls") if c.startswith("build")], [])
            self.assertIn("config failed", self.text(self.scratch / "ship.log"))

    def test_nothing_is_taken_while_the_old_lander_runs(self) -> None:
        a = self.lane("a")
        self.queue.write_text(self.line("a", a) + "\n")
        b = self.lane("b")
        self.inflight.write_text(self.line("b", b) + "\n")   # the old lander's batch in flight
        (self.fake / "old-lander-running").write_text("")
        self.ship()
        self.assertFalse(self.on_main(a))
        self.assertEqual(self.text(self.queue).splitlines(), [self.line("a", a)])
        self.assertEqual(self.text(self.inflight).splitlines(), [self.line("b", b)], "touched the old lander's in-flight file")
        self.assertIn("plx-batch-land.service is running", self.text(self.scratch / "ship.log"))

    def test_sigterm_finishes_the_batch_in_flight(self) -> None:
        a = self.lane("a")
        self.queue.write_text(self.line("a", a) + "\n")
        proc = subprocess.Popen([sys.executable, str(SHIP), "run"], env=self.env(SHIP_ONCE="0", FAKE_SPARK_SLEEP="4"),
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 60
        while not (self.fake / "spark.calls").exists() and time.monotonic() < deadline:
            time.sleep(0.2)
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(timeout=300), 0)
        self.assertTrue(self.on_main(a), "the batch in flight did not finish")
        self.assertFalse(self.inflight.exists())
        self.assertIn("stopped (SIGTERM)", self.text(self.scratch / "ship.log"))


if __name__ == "__main__":
    unittest.main()
