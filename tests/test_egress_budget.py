"""Box egress (AWS, $0.09/GB): every box-to-Spark path has a budget, and the meter's alarm and
kill switch act on the measured pace (deploy/ops/egress/egress_meter.py,
deploy/spark/egress_budget.json, operating/ops_alarms_egress.py)."""
from __future__ import annotations

import json
import re
import signal
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy" / "ops" / "egress"))
import egress_meter as meter  # noqa: E402

REGISTRY = json.loads((ROOT / "deploy/spark/egress_budget.json").read_text())
# what makes a unit move data from the box to a Spark (the Petra tailnet and its tools)
SPARK_PATH = re.compile(r"ts-petra/ssh_config|PLX_SPARK_SSH_CONFIG|127\.0\.0\.1:1055|"
                        r"spark_run\.sh|spark_test\.sh|offbox_copy")


def tracked_units() -> list[Path]:
    out = subprocess.run(["git", "ls-files", "deploy"], cwd=ROOT, capture_output=True,
                         text=True, check=True).stdout.split()
    return [ROOT / p for p in out if p.endswith(".service")]


def _py_without_comments(text: str) -> str:
    """A Python file with its comments taken out, trailing ones too (12-18: the trailing
    comment "# spark_run.sh: the run did not start" in spark_run_remote.py, reached through
    install.py's imports, made plx-host-drift look like a box-to-Spark unit). A file the
    tokenizer cannot read is kept whole (it then matches as before: never fewer units)."""
    import io
    import tokenize
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, SyntaxError, IndentationError):
        return text
    lines = text.splitlines(keepends=True)
    for tok in reversed([t for t in tokens if t.type == tokenize.COMMENT]):
        row, col = tok.start
        line = lines[row - 1]
        lines[row - 1] = line[:col] + line[col + len(tok.string):]
    return "".join(lines)


def _code(text: str, python: bool = False) -> str:
    """Lines that run: no comments, no docstring prose (a module's doc naming another
    file is not a call of it)."""
    if python:
        text = _py_without_comments(text)
    out, in_doc = [], False
    for line in text.splitlines():
        stripped = line.strip()
        quotes = stripped.count('"""') + stripped.count("'''")
        if in_doc:
            in_doc = quotes % 2 == 0
            continue
        if quotes % 2 == 1:
            in_doc = True
            continue
        if stripped.startswith("#") or (quotes and stripped[:3] in ('"""', "'''")):
            continue
        out.append(line)
    return "\n".join(out)


def unit_text(path: Path, depth: int = 3) -> str:
    """The unit's Exec lines and the code they run, followed through the repository: scripts
    named on Exec lines, then scripts those run and Python modules they import (by file name
    under deploy/), ``depth`` levels, comments and docstrings left out (12-05:
    restore_test.sh -> plx_backup.py -> spark_restore.py streamed the nightly dump to a Spark
    and was in no budget)."""
    text = "\n".join(line for line in path.read_text().splitlines() if line.startswith("Exec"))
    seen: set[Path] = set()
    frontier = text
    for _ in range(depth):
        names = set(re.findall(r"([A-Za-z0-9_.-]+\.(?:sh|py))\b", frontier))
        names |= {f"{m}.py" for m in re.findall(
            r"^\s*(?:import|from)\s+(?:[\w.]+\s+import\s+)?([a-z_][a-z0-9_]*)", frontier, re.M)}
        frontier = ""
        for name in names:
            for hit in ROOT.joinpath("deploy").rglob(name):
                if hit not in seen:
                    seen.add(hit)
                    body = _code(hit.read_text(errors="replace"), python=hit.suffix == ".py")
                    text += "\n" + body
                    frontier += "\n" + body
    return text


class BudgetRatchet(unittest.TestCase):
    def test_every_box_to_spark_unit_has_a_budget(self):
        paths = REGISTRY["paths"]
        missing = sorted(p.name for p in tracked_units()
                         if SPARK_PATH.search(unit_text(p)) and p.name not in paths)
        self.assertEqual(missing, [], "a unit moves box data to a Spark without an egress budget "
                         "in deploy/spark/egress_budget.json (Spark runs never read the box)")
        names = {p.name for p in tracked_units()}
        for name, entry in paths.items():
            self.assertIsInstance(entry.get("budget_gb_day"), (int, float), name)
            self.assertGreaterEqual(entry["budget_gb_day"], 0, name)
            self.assertIsInstance(entry.get("kill"), bool, name)
            self.assertTrue(entry.get("what"), name)
            self.assertTrue(name in names or entry["what"].startswith("host-only"),
                            f"{name}: no such unit in deploy/ (or say host-only)")

    def test_a_trailing_comment_is_no_path_but_code_is(self):
        said = 'X = 94   # spark_run.sh: the run did not start\n'
        ran = 'CMD = ["bash", "deploy/spark/spark_run.sh"]  # the job\n'
        self.assertIsNone(SPARK_PATH.search(_code(said, python=True)))
        self.assertIsNotNone(SPARK_PATH.search(_code(ran, python=True)))
        # a file the tokenizer cannot read keeps its trailing comments (never fewer units)
        self.assertIsNotNone(SPARK_PATH.search(_code("x = (1  # spark_run.sh\n", python=True)))

    def test_a_measured_budget_holds_every_run_it_measured(self):
        # 12-15: the restore test's 12.5 GB/day budget sat under its own measured runs (a
        # 10.9 GB dump); a budget set from measured runs is at least the largest of them
        measured = {n: e["measured"] for n, e in REGISTRY["paths"].items() if "measured" in e}
        self.assertIn("plx-restore-test.service", measured)
        self.assertIn("plx-doc-style.service", measured)
        for name, runs in measured.items():
            self.assertTrue(runs, name)
            for run in runs:
                self.assertIsInstance(run.get("gb"), (int, float), name)
                self.assertTrue(run.get("run") and run.get("how"), name)
            self.assertGreaterEqual(REGISTRY["paths"][name]["budget_gb_day"],
                                    max(r["gb"] for r in runs), name)

    def test_the_relay_to_the_box_postgres_is_gone(self):
        for p in tracked_units():
            self.assertNotIn("plx-spark-pg", p.name)
        self.assertFalse((ROOT / "deploy/spark/spark_pg_balance.py").exists())


def _ss(rows):
    """``ss -tinpH`` text for (local, remote, comm, pid, acked)."""
    return "".join(f"0 0 {loc} {rem} users:((\"{comm}\",pid={pid},fd=3))\n\t cubic bytes_sent:{a} "
                   f"bytes_acked:{a} bytes_received:1\n" for loc, rem, comm, pid, a in rows)


def _dev(tx):
    return ("Inter-|\n face |\n" f"  enp39s0: 1 2 0 0 0 0 0 0 {tx} 9 0 0 0 0 0 0\n")


class Meter(unittest.TestCase):
    UNITS = {11: "plx-spark-standby-tunnel@s7d3d.service", 12: "plx-new-tunnel.service",
             13: "user:tmux-spawn-x.scope", 14: "plx-search-follow.service", 15: "plx-api.service",
             16: "plx-spark-cred-sync.service", 17: "plx-portal-replica-tunnel.service",
             18: "plx-restore-test.service", 19: "plx-new-nightly.service",
             20: "plx-standby-read-tunnel.service", 21: "user:tmux-spawn-y.scope",
             22: "user:tmux-spawn-z.scope", 23: "plx-ask-standby-tunnel.service"}

    def charges(self, rate_by_pid, minutes=12, start=1000.0):
        """One sample a minute; each pid's socket grows by its rate (bytes/s)."""
        out, prev = [], None
        acked = {pid: 10**12 for pid in rate_by_pid}   # long-lived: a big history
        for i in range(minutes + 1):
            t = start + 60 * i
            tx = sum(acked.values())
            rows = [("127.0.0.1:%d" % (40000 + pid), "127.0.0.1:1055" if pid != 15 else "1.2.3.4:443",
                     "ssh", pid, acked[pid]) for pid in rate_by_pid]
            cur = meter.sample(_dev(tx), _ss(rows), t, lambda pid: self.UNITS[pid])
            if prev:
                out.append(meter.charge(prev, cur))
            prev = cur
            for pid, r in rate_by_pid.items():   # (rate, from minute): idle before it
                r, start_min = r if isinstance(r, tuple) else (r, 0)
                acked[pid] += int(r * 60) if i >= start_min else 0
        return out, prev

    def test_cost_and_first_seen_sockets(self):
        self.assertAlmostEqual(meter.usd_day(1e6, 0.09), 7.776)
        prev = meter.sample(_dev(0), _ss([]), 0, lambda p: "a.service")
        cur = meter.sample(_dev(5000), _ss([("1.1.1.1:5", "2.2.2.2:443", "ssh", 11, 10**12)]), 60,
                           lambda p: "a.service")
        got = meter.charge(prev, cur)
        self.assertEqual(got["units"], {})             # a socket's history is never charged
        self.assertEqual(got["unattributed"], 5000)    # but the interface's bytes are, said
        self.assertFalse(meter.is_egress("10.201.0.1:5", "10.201.0.2:1055"))   # proxy leg
        self.assertFalse(meter.is_egress("127.0.0.1:1055", "127.0.0.1:5"))     # proxy server side

    def test_a_socket_opened_between_samples_is_charged_whole(self):
        # 12-05: rsync/ssh connections opened between two samples were never charged, so the
        # hour's bytes showed up as "unattributed" instead of under the unit that sent them
        unit = lambda p: "plx-spark-state-sync.service"   # noqa: E731
        prev = meter.sample(_dev(0), _ss([]), 0, unit)
        cur = meter.sample(_dev(5000), _ss([("1.1.1.1:5", "127.0.0.1:1055", "ssh", 11, 3000)]), 60, unit)
        got = meter.charge(prev, cur)
        self.assertEqual(got["units"], {"plx-spark-state-sync.service": 3000})
        self.assertEqual(got["tailnet"], {"plx-spark-state-sync.service": 3000})
        self.assertEqual(got["unattributed"], 2000)
        # the last listing failed (ss error): a socket seen now may be old, never charged whole
        blind = meter.sample(_dev(0), "", 0, unit, ss_ok=False)
        self.assertEqual(meter.charge(blind, cur)["units"], {})
        # an address pair reused by a new connection (its count went back): charged as new
        again = meter.sample(_dev(9000), _ss([("1.1.1.1:5", "127.0.0.1:1055", "ssh", 11, 1000)]), 120, unit)
        self.assertEqual(meter.charge(cur, again)["units"], {"plx-spark-state-sync.service": 1000})

    def test_a_unit_with_a_ledger_is_charged_its_own_count(self):
        # the WAL shipper opens one ssh per batch (6-60 s), between the minute's samples:
        # its bytes are charged from its own count, never also from a socket seen in passing
        ship = "plx-standby-wal-ship@s7d3d.service"
        units = {11: ship, 12: "plx-api.service"}
        rows = lambda a, b: _ss([("1.1.1.1:5", "127.0.0.1:1055", "ssh", 11, a),   # noqa: E731
                                 ("1.1.1.1:6", "2.2.2.2:443", "node", 12, b)])
        l0 = {ship: {"sent": 10_000, "run": 1.0, "missing": False}}
        l1 = {ship: {"sent": 60_000, "run": 1.0, "missing": False}}
        prev = meter.sample(_dev(0), rows(100, 100), 0, units.get, ledger=l0)
        cur = meter.sample(_dev(80_000), rows(40_100, 2_100), 60, units.get, ledger=l1)
        got = meter.charge(prev, cur)
        self.assertEqual(got["units"], {ship: 50_000, "plx-api.service": 2_000})
        self.assertEqual(got["tailnet"], {ship: 50_000})
        self.assertEqual(got["unattributed"], 28_000)
        # restarted (a new run): its whole new count is this interval's
        l2 = {ship: {"sent": 7_000, "run": 2.0, "missing": False}}
        nxt = meter.sample(_dev(90_000), rows(40_100, 2_100), 120, units.get, ledger=l2)
        self.assertEqual(meter.charge(cur, nxt)["units"], {ship: 7_000})
        # a ledger first seen: its count so far is history, not charged
        self.assertEqual(meter.charge(meter.sample(_dev(0), rows(100, 100), 0, units.get), cur)
                         ["units"], {ship: 40_000, "plx-api.service": 2_000})
        # an unreadable ledger: left out, said, and the unit's sockets count again
        lost = meter.sample(_dev(90_000), rows(45_100, 2_100), 120, units.get,
                            ledger={ship: {"missing": True}})
        self.assertEqual(meter.charge(cur, lost)["units"], {ship: 5_000})

    def test_ledgers_read_from_the_registry_glob(self):
        with tempfile.TemporaryDirectory() as d:
            for name, body in (("s7d3d", {"sent_bytes": 123, "started_at": 5.0}),
                               ("sb4ec", "not json")):
                Path(d, name).mkdir()
                Path(d, name, "status.json").write_text(json.dumps(body) if isinstance(body, dict) else body)
            reg = {"paths": {"plx-standby-wal-ship@.service": {
                "budget_gb_day": 1, "kill": False, "what": "x",
                "ledger": {"glob": f"{d}/*/status.json", "sent": "sent_bytes", "run": "started_at"}}}}
            got = meter.ledgers(reg)
        self.assertEqual(got["plx-standby-wal-ship@s7d3d.service"],
                         {"sent": 123, "run": 5.0, "missing": False})
        self.assertEqual(got["plx-standby-wal-ship@sb4ec.service"], {"missing": True})
        # the live registry names the shipper's real status file
        spec = REGISTRY["paths"]["plx-standby-wal-ship@.service"]["ledger"]
        self.assertEqual(spec["glob"], "/data/plx-state/wal-ship/*/status.json")
        src = (ROOT / "deploy/spark/standby_wal_ship.py").read_text()
        self.assertIn('"started_at": self.started_at', src)
        self.assertIn('"sent_bytes": 0', src)

    def test_alarm_and_kill_switch(self):
        # 3 MB/s of WAL ($23/day, kill:false) keeps the box over the kill line; beside it an
        # unlisted plx- service, a listed job over budget, a small session ssh (0.2 MB/s),
        # a session ssh streaming 2 MB/s, a spark_test push at 2 MB/s, a runaway read tunnel
        # (its own 2 MB/s) and the Ask's standby tunnel a little over its 1 GB/day (12-15 05:55)
        charges, cur = self.charges({11: 3e6, 12: 5e5, 13: 2e5, 14: 1e5, 15: 1e4, 16: 50, 17: 1e5,
                                     18: 2e5, 19: 1e5, 20: 2e6, 21: 2e6, 22: 2e6, 23: 1.5e4})
        lineage = {22: "ssh -F cfg s7d3d git-receive-pack | git push | bash deploy/spark/spark_test.sh abc"}
        status = meter.decide(charges, cur["t"], REGISTRY, cur, lambda pid: lineage.get(pid, "ssh x"))
        self.assertTrue(status["alarm"])
        self.assertTrue(status["kill_due"])
        stop = {s["unit"] for s in status["stop"]}
        # scheduled jobs are never killed, listed or not: their bytes are needed anyway
        for unit in ("plx-spark-standby-tunnel@s7d3d.service", "plx-api.service",
                     "plx-new-tunnel.service", "plx-new-nightly.service", "plx-search-follow.service",
                     "plx-restore-test.service", "plx-spark-cred-sync.service",
                     "plx-portal-replica-tunnel.service"):
            self.assertNotIn(unit, stop)
        self.assertNotIn("user:tmux-spawn-x.scope", stop)       # small: the box pace alone never ends it
        self.assertIn("user:tmux-spawn-y.scope", stop)          # its own 2 MB/s for 5 min: ended
        self.assertNotIn("user:tmux-spawn-z.scope", stop)       # a spark_test push: logged only
        self.assertEqual([e["pid"] for e in status["exempt"]], [22])
        self.assertIn("plx-standby-read-tunnel.service", stop)  # a kill:true path, its own runaway
        # a kill:true path over its budget but small is never stopped for the box's pace: named
        self.assertNotIn("plx-ask-standby-tunnel.service", stop)
        self.assertIn("plx-ask-standby-tunnel.service", " ".join(status["over_budget"]))
        flagged = " ".join(status["over_budget"])
        for unit in ("plx-new-tunnel.service", "plx-new-nightly.service", "plx-search-follow.service"):
            self.assertIn(unit, flagged)
        calls, killed = [], []

        def run(args, user=False):
            calls.append((tuple(args), user))
            return 1 if args[0] == "is-active" else 0
        done = meter.enforce(status, cur, run, lambda pid, sig: killed.append((pid, sig)))
        self.assertIn((("stop", "plx-standby-read-tunnel.service"), False), calls)
        self.assertFalse(any("tmux-spawn" in " ".join(a) for a, _ in calls))   # a session never stopped
        self.assertEqual(killed, [(21, signal.SIGTERM)])                       # only that runaway ssh
        self.assertEqual(len(done), 2)

    def test_a_short_burst_is_not_a_runaway(self):
        # the box over the kill line for 12 minutes; a session ssh at 2 MB/s for its last 3
        charges, cur = self.charges({11: 3e6, 21: (2e6, 9)})
        status = meter.decide(charges, cur["t"], REGISTRY, cur, lambda pid: "ssh x")
        self.assertTrue(status["kill_due"])
        self.assertEqual(status["stop"], [])

    def test_quiet_box_does_nothing(self):
        charges, cur = self.charges({11: 2e5, 15: 1e4})           # ~$1.5/day
        status = meter.decide(charges, cur["t"], REGISTRY, cur)
        self.assertFalse(status["alarm"] or status["kill_due"] or status["stop"])
        self.assertAlmostEqual(status["pace_10m"], 1.63, places=1)
        short, cur = self.charges({11: 9e6}, minutes=3)          # 3 minutes: not a 10-min pace
        self.assertIsNone(meter.decide(short, cur["t"], REGISTRY, cur)["pace_10m"])

    def test_a_nightly_job_is_held_to_its_own_day_not_the_box_pace(self):
        # 12-10: the dump restore test sends ~8.6 GB in ~50 min (3 MB/s = $23/day of pace)
        # inside its 10 GB/day; the box alarm held for its whole run every night
        charges, cur = self.charges({18: 3e6, 15: 1e4})
        status = meter.decide(charges, cur["t"], REGISTRY, cur)
        self.assertGreater(status["pace_15m"], 20)              # the whole pace is still said
        self.assertLess(status["pace_15m_paced"], 1)
        self.assertFalse(status["alarm"])
        self.assertEqual([j["unit"] for j in status["day_judged"]], ["plx-restore-test.service"])
        self.assertNotIn("plx-restore-test", " ".join(status["over_budget"]))
        # the same job past its own day budget alarms and says so
        budget = REGISTRY["paths"]["plx-restore-test.service"]["budget_gb_day"]
        over = meter.decide(charges, cur["t"], REGISTRY, cur,
                            day={"plx-restore-test.service": int(budget * 1.1 * 10**9)})
        self.assertTrue(over["alarm"])
        self.assertIn(f"plx-restore-test.service {budget * 1.1:.1f} GB over the last day",
                      " ".join(over["over_budget"]))
        # an unlisted sender at the same rate keeps the pace rule
        unlisted, cur = self.charges({19: 3e6})
        self.assertTrue(meter.decide(unlisted, cur["t"], REGISTRY, cur)["alarm"])

    def test_a_daily_burst_job_is_held_to_its_measured_day(self):
        # 12-15: doc-style ships ~0.5 GB in one burst a day; read as an hour's pace it was
        # "12.2 GB/day over its budget 0.5". Its largest measured run, sent in minutes, is
        # inside its day and outside the box pace; twice that in a day alarms, said
        entry = REGISTRY["paths"]["plx-doc-style.service"]
        self.assertTrue(meter.judged_by_day(entry))
        run_gb = max(r["gb"] for r in entry["measured"])
        self.UNITS[24] = "plx-doc-style.service"
        try:
            charges, cur = self.charges({24: run_gb * 1e9 / 600}, minutes=10)
        finally:
            del self.UNITS[24]
        day = {"plx-doc-style.service": int(run_gb * 1e9)}
        status = meter.decide(charges, cur["t"], REGISTRY, cur, day=day)
        self.assertFalse(status["alarm"])
        self.assertNotIn("plx-doc-style", " ".join(status["over_budget"]))
        twice = meter.decide(charges, cur["t"], REGISTRY, cur,
                             day={"plx-doc-style.service": int(2 * run_gb * 1e9)})
        self.assertTrue(twice["alarm"])
        self.assertIn("plx-doc-style.service", " ".join(twice["over_budget"]))

    def test_the_day_is_the_hourly_tally_of_the_last_24_hours(self):
        held = {}
        now = 100 * 3600.0
        for h in range(30):                                   # 30 hours, 1 GB each hour
            t1 = now - (29 - h) * 3600 + 10
            held = meter.add_hours(held, {"t1": t1, "units": {"plx-restore-test.service": 10**9}}, t1)
        self.assertLessEqual(len(held), meter.DAY_HOURS + 1)
        self.assertEqual(meter.day_bytes(held, now + 10)["plx-restore-test.service"], 24 * 10**9)


class KillIsAPause(unittest.TestCase):
    """12-13 and 12-14 near 5 AM ET the kill switch stopped plx-ask-standby-tunnel (kill:true,
    1.6 GB/day over its 1.0) while backup WAL held the box over the line; nothing started it
    again and the Ask read the box primary for hours. A stopped service comes back once the box
    has been under the kill line for resume_after_minutes, unless someone disabled it."""

    UNIT = "plx-ask-standby-tunnel.service"

    def systemd(self, active=False, enabled=True, start_ok=True):
        calls = []

        def run(args, user=False):
            calls.append((tuple(args), user))
            verb = args[0]
            if verb == "is-active":
                return 0 if active else 3
            if verb == "is-enabled":
                return 0 if enabled else 1
            if verb == "start":
                return 0 if start_ok else 1
            return 0
        return run, calls

    def test_stopped_then_held_through_the_kill_and_calm_window_then_started(self):
        resume_s = float(REGISTRY["resume_after_minutes"]) * 60
        self.assertGreaterEqual(resume_s, REGISTRY["kill_minutes"] * 60)
        state = {"units": {}}
        run, calls = self.systemd()
        status = {"stop": [{"unit": self.UNIT, "why": "1.6 GB/day over its budget 1.0 GB/day"}]}
        t0 = 1_000_000.0
        done = meter.enforce(status, {}, run, lambda *a: None, held=state["units"], now=t0)
        self.assertEqual(len(done), 1)
        self.assertIn(self.UNIT, state["units"])
        # the box stays over the line for 20 min, then is calm: no start until resume_s after
        for minute in range(0, 20):
            self.assertEqual(meter.resume_held(state, t0 + 60 * minute, True, resume_s, run), [])
        last_due = t0 + 60 * 19
        for t in (last_due + 60, last_due + resume_s - 1):
            self.assertEqual(meter.resume_held(state, t, False, resume_s, run), [])
        self.assertFalse(any(a[0] == "start" for a, _ in calls))
        said = meter.resume_held(state, last_due + resume_s, False, resume_s, run)
        self.assertIn((("start", self.UNIT), False), calls)
        self.assertEqual(state["units"], {})
        self.assertTrue(said[0].startswith(f"started {self.UNIT} again"), said)
        # nothing held: nothing more is done
        calls.clear()
        self.assertEqual(meter.resume_held(state, last_due + 2 * resume_s, False, resume_s, run), [])
        self.assertEqual(calls, [])

    def test_disabled_running_or_failing_units(self):
        for kind, kw, kept, started in (("disabled", {"enabled": False}, False, False),
                                        ("running", {"active": True}, False, False),
                                        ("start fails", {"start_ok": False}, True, True)):
            with self.subTest(kind):
                state = {"units": {f"user:{self.UNIT}": {"at": 0.0, "why": "x"}},
                         "last_kill_due_at": 0.0}
                run, calls = self.systemd(**kw)
                said = meter.resume_held(state, 3600.0, False, 1800.0, run)
                self.assertEqual(bool(state["units"]), kept)
                self.assertEqual(any(a[0] == "start" for a, _ in calls), started)
                self.assertTrue(all(user for _, user in calls))   # a user unit stays a user unit
                self.assertEqual(len(said), 1)

    def test_run_once_resumes_from_the_held_file_and_says_so(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "state").mkdir()
            (root / "net_dev").write_text(_dev(10**9))
            (root / "state" / meter.HELD_FILE).write_text(json.dumps(
                {"units": {self.UNIT: {"at": 0.0, "why": "over budget"}}, "last_kill_due_at": 0.0}))
            run, calls = self.systemd()
            raised = []

            def fake_run(argv, **kw):
                if argv[:1] == ["ss"]:
                    return subprocess.CompletedProcess(argv, 0, "", "")
                raised.append(argv)
                return subprocess.CompletedProcess(argv, 0, "", "")
            with mock.patch.object(meter, "STATE", root / "state"), \
                    mock.patch.object(meter, "NET_DEV", root / "net_dev"), \
                    mock.patch.object(meter, "STATUS", root / "status.json"), \
                    mock.patch.object(meter, "TSV", root / "x.tsv"), \
                    mock.patch.object(meter, "systemctl", run), \
                    mock.patch.object(meter.subprocess, "run", side_effect=fake_run):
                status = meter.run_once(False, ROOT / "deploy/spark/egress_budget.json")
            self.assertIn((("start", self.UNIT), False), calls, status)
            self.assertEqual(status["held"], [])
            self.assertTrue(status["resumed"][0].startswith(f"started {self.UNIT} again"))
            held = json.loads((root / "state" / meter.HELD_FILE).read_text())
            self.assertEqual(held["units"], {})
            self.assertTrue(any("after the kill switch" in " ".join(a) for a in raised), raised)
            # an unreadable held file is a fresh start, never a crash
            (root / "state" / meter.HELD_FILE).write_text("[1, 2")
            with mock.patch.object(meter, "STATE", root / "state"), \
                    mock.patch.object(meter, "NET_DEV", root / "net_dev"), \
                    mock.patch.object(meter, "STATUS", root / "status.json"), \
                    mock.patch.object(meter, "TSV", root / "x.tsv"), \
                    mock.patch.object(meter, "systemctl", run), \
                    mock.patch.object(meter.subprocess, "run", side_effect=fake_run):
                self.assertEqual(meter.run_once(False, ROOT / "deploy/spark/egress_budget.json")
                                 ["held"], [])


class InAppAlarm(unittest.TestCase):
    def test_states(self):
        from operating import ops_alarms_egress as egress
        now = datetime(2026, 12, 5, 6, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as d:
            state = Path(d)
            self.assertIsNone(egress.egress_check(state, now, False))
            self.assertEqual(egress.egress_check(state, now, True)["level"], "critical")
            (state / "egress").mkdir()
            f = state / "egress" / "status.json"
            base = {"checked_at": now.timestamp() - 60, "pace_15m": 2.0, "pace_60m": 1.5,
                    "alarm": False, "alarm_usd_per_day": 5.0,
                    "units": [{"unit": "plx-spark-standby-tunnel@s7d3d.service", "usd_day": 1.4}]}
            f.write_text(json.dumps(base))
            self.assertEqual(egress.egress_check(state, now, True)["state"], "ok")
            f.write_text(json.dumps({**base, "pace_15m": 22.0, "alarm": True}))
            got = egress.egress_check(state, now, True)
            self.assertEqual((got["state"], got["level"]), ("breach", "high"))
            self.assertIn("$22.0/day", got["detail"])
            f.write_text(json.dumps({**base, "stopped_log": [{"at": now.timestamp() - 300,
                                                               "what": ["stopped plx-x.service"]}]}))
            got = egress.egress_check(state, now, True)
            self.assertEqual((got["state"], got["level"]), ("breach", "critical"))
            judged = {**base, "pace_15m": 23.0, "pace_15m_paced": 0.4, "alarm": False,
                      "day_judged": [{"unit": "plx-restore-test.service", "gb_day": 8.6,
                                      "budget_gb_day": 10.0, "over": False}]}
            f.write_text(json.dumps(judged))
            got = egress.egress_check(state, now, True)
            self.assertEqual((got["state"], got["value"]), ("ok", 0.4))
            self.assertIn("plx-restore-test.service 8.6 of 10.0 GB/day", got["detail"])
            self.assertIn("$23.0/day with them", got["detail"])
            f.write_text(json.dumps({**base, "checked_at": now.timestamp() - 3600}))
            self.assertIn("last reported", egress.egress_check(state, now, True)["detail"])


if __name__ == "__main__":
    unittest.main()
