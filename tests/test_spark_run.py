"""The Spark launcher's boundaries (deploy/spark): what of the box's state may go to a Spark,
what of the caller's environment goes with a run, and what spark_run.sh refuses to ship,
checked without a Spark (every refusal happens before any connection)."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy" / "spark"))
import spark_run_remote as remote  # noqa: E402
import spark_run_spec as spec  # noqa: E402
import spark_state_sync as sync  # noqa: E402


def _db(path: Path, wal: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(path)
    if wal:
        c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE t (a)")
    c.commit()
    c.close()


class StatePlan(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.root)]))

    def put(self, rel: str, text: str = "x") -> None:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def test_only_allowed_stores_go_never_sessions_keys_heldout_or_blobs(self):
        _db(self.root / "mail-capture" / "capture.db", wal=True)
        _db(self.root / "session-replay.sqlite", wal=False)
        _db(self.root / "projection" / "delta" / "delta-20261119T010508869306.sqlite", False)
        for rel in ("app-sessions.json", "console-ticket-audit.jsonl", "eval-heldout/items.json",
                    "ts-petra/ssh_config", "ts-petra/id_ed25519", "ops-alarms/status.json",
                    "jobq/q.json", "view-as/audit.jsonl", "host/workbench.env",
                    "host/api-token.json", "mail-capture/blobs/ab/abcd",
                    "mail-capture/capture.db-wal", "mail-capture/capture.db.new",
                    "app-data/known-readers.json", "projection/delta/work-20261119T0552/x",
                    "projection/delta/.store-facts-66306-8781899.json",
                    "projection/.chunk-runs-66305-8534773.json",
                    "projection/ontology.sqlite.gap-inbox.sqlite.st-01e69c2697813ffefa0cf95ef3401a02.sqlite",
                    "host/notify-wake/teams.json",
                    "mail-capture/people_prep_cache.json",
                    "mail-capture/mailbox-locks/abc.lock",
                    "sharepoint-capture/.lookup.sqlite.lock", "autopilot/queue.json",
                    # derived per-code-version caches: a Spark run builds its own
                    "sharepoint-capture/.sharepoint-lookup-ac558b02c1fb0ba8.sqlite",
                    "sharepoint-capture/.sharepoint-lookup.sqlite",
                    "sharepoint-capture/.identifier-index-3fabce4b6b99e1c7.json",
                    "sharepoint-capture/.file-facts.json",
                    "answer-bank/bank.json", "host/logs/a.log", "case-runtime/cases.sqlite"):
            self.put(rel)
        got = {r["rel"]: r["kind"] for r in sync.plan(self.root)}
        self.assertEqual(got, {"mail-capture/capture.db": "wal",
                               "session-replay.sqlite": "rollback",
                               "autopilot/queue.json": "file",
                               "answer-bank/bank.json": "file",
                               "case-runtime/cases.sqlite": "file"})
        with_blobs = {r["rel"] for r in sync.plan(self.root, blobs=True)}
        self.assertEqual(with_blobs - set(got), {"mail-capture/blobs/ab/abcd"})
        self.assertEqual({r["rel"] for r in sync.plan(self.root, only=("mail-capture",))},
                         {"mail-capture/capture.db"})

    def test_text_blobs_go_alone_only_the_text_a_store_still_holds(self):
        """HARD20 h07 (11-21): a Spark run had no text of any captured file (its blob folder
        is never copied), so plx.open said "no text was extracted" for files the box reads.
        --text-blobs adds the blobs of kind text a store still holds, never a file body, a
        dropped blob, a name that is not a digest or one missing on disk."""
        db = self.root / "sharepoint-capture" / "capture.db"
        _db(db, wal=True)
        shas = {k: (f"{i:x}" * 64)[:64] for i, k in enumerate(
            ("text", "content", "dropped", "missing", "unknown"), start=1)}
        c = sqlite3.connect(db)
        c.execute("CREATE TABLE blobs (sha256 TEXT PRIMARY KEY, kind TEXT, bytes INTEGER, "
                  "stored_at TEXT, dropped_at TEXT, stored_bytes INTEGER)")
        for k, sha in shas.items():
            c.execute("INSERT INTO blobs VALUES (?, ?, 1, 'x', ?, 1)",
                      (sha, "text" if k in ("text", "dropped", "missing") else "content",
                       "2026-11-16" if k == "dropped" else None))
        c.execute("INSERT INTO blobs VALUES ('../../etc/passwd', 'text', 1, 'x', NULL, 1)")
        c.commit()
        c.close()
        for k in ("text", "content", "dropped"):
            self.put(f"sharepoint-capture/blobs/sha256/{shas[k][:2]}/{shas[k]}")
        # a mail capture: its attachment text is a loose compressed file (a symlinked blob folder)
        mail = self.root / "mail-capture"
        _db(mail / "capture.db", wal=True)
        c = sqlite3.connect(mail / "capture.db")
        c.execute("CREATE TABLE blobs (sha256 TEXT PRIMARY KEY, kind TEXT, bytes INTEGER, "
                  "stored_at TEXT, dropped_at TEXT, stored_bytes INTEGER)")
        mtext, mbody = "e" * 64, "f" * 64
        c.execute("INSERT INTO blobs VALUES (?, 'text', 1, 'x', NULL, 1)", (mtext,))
        c.execute("INSERT INTO blobs VALUES (?, 'body', 1, 'x', NULL, 1)", (mbody,))
        c.commit()
        c.close()
        self.put(f"mail-capture/blobs.nvme/sha256/ee/{mtext}.z")
        (mail / "blobs").symlink_to("blobs.nvme")
        base = {r["rel"] for r in sync.plan(self.root)}
        got = {r["rel"]: r["kind"] for r in sync.plan(self.root, text_blobs=True)}
        extra = set(got) - base
        self.assertEqual(extra, {f"sharepoint-capture/blobs/sha256/{shas['text'][:2]}/"
                                 f"{shas['text']}", f"mail-capture/blobs/sha256/ee/{mtext}.z"})
        self.assertEqual({got[r] for r in extra}, {"file"})
        self.assertEqual(base, {r["rel"] for r in sync.plan(self.root)})   # off by default

    def test_a_folder_outside_the_list_never_goes_whatever_it_holds(self):
        _db(self.root / "spark" / "x.sqlite", wal=True)
        self.put("unknown-new-dir/data.json")
        self.put("windows/holds/x")
        self.assertEqual(sync.plan(self.root), [])

    def test_the_second_spark_is_synced_from_the_first_over_the_lan_never_from_the_box(self):
        # 12-05: the copy went from the box to each Spark in turn, twice across AWS a run
        from unittest import mock
        home = self.root / "s7d3d-home"
        (home / "plx-state-copy").mkdir(parents=True)
        fake = self.root / "fake-ssh"   # "ssh <opts> s7d3d <cmd>": runs <cmd> as s7d3d would
        fake.write_text('#!/bin/sh\nwhile [ "$1" != s7d3d ]; do shift; done; shift\n'
                        f'HOME={home} exec sh -c "$1"\n')
        fake.chmod(0o755)
        err = io.StringIO()
        with mock.patch.object(sync, "ssh_base", lambda config=None: [str(fake)]), \
                redirect_stderr(err):
            # no LAN settings on s7d3d: fails closed (the box never sends sb4ec's copy itself)
            code = sync.main(["--host", "sb4ec", "--via", "s7d3d", "--text-blobs"])
        self.assertEqual(code, 2)
        self.assertEqual((home / sync.RELAY_SCRIPT).read_bytes(),
                         (ROOT / "deploy/spark/spark_state_sync.py").read_bytes())
        # with them, the script runs on s7d3d over its copy toward sb4ec, with those settings
        # (a Host sb4ec that cannot connect: the run stops at reaching sb4ec, never the box)
        (home / ".ssh").mkdir()
        (home / sync.RELAY_SSH_CONFIG).write_text("Host sb4ec\n  ProxyCommand false\n")
        (home / "plx-ai/bin/sqlite3_rsync").write_text("#!/bin/sh\nexit 0\n")
        (home / "plx-ai/bin/sqlite3_rsync").chmod(0o755)
        _db(home / "plx-state-copy" / "mail-capture" / "capture.db", wal=True)
        proc = subprocess.run(["sh", "-c", sync.relay_command(sync.argparse.Namespace(
            host="sb4ec", via="s7d3d", dest="plx-state-copy", jobs=2, blobs=False,
            text_blobs=True, only=[]))], env={**os.environ, "HOME": str(home)},
            capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("cannot reach sb4ec", proc.stderr)
        with self.assertRaises(SystemExit):   # --via names the other Spark
            sync.main(["--host", "s7d3d", "--via", "s7d3d"])

    def test_a_run_says_what_it_sent(self):
        got = sync.sent_summary([{"rel": "a.db", "sent": 5}, {"rel": "<files>", "sent": 7},
                                 {"rel": "b.db", "state": "failed", "sent": None}])
        self.assertEqual(got, {"sent_bytes": 12, "sent_top": [["<files>", 7], ["a.db", 5]],
                               "sent_unknown": 1})
        self.assertEqual(sync._rsync_sent("Number of files: 3\nTotal bytes sent: 1,234,567\n"),
                         1234567)

    def test_a_bad_destination_refuses(self):
        for dest in ("../x", "/home/x", "a b", "x;rm"):
            with self.assertRaises(SystemExit):
                sync.main(["--host", "s7d3d", "--dest", dest, "--dry-run",
                           "--state", str(self.root)])

    def test_vanished_wal_and_plain_files_skip_or_retry_while_real_errors_still_fail(self):
        from unittest import mock

        # sync_wal skips when the store disappeared between plan() and sqlite3_rsync
        with mock.patch.object(sync, "_run", return_value=(1, "no such file")):
            res = sync.sync_wal(self.root, "projection/gone.sqlite", "s7d3d", "dest", "/bin/ssh")
        self.assertEqual(res, {"state": "skipped", "why": "gone_since_listed"})

        # sync_wal still fails when the store still exists on disk
        _db(self.root / "projection" / "present.sqlite", wal=True)
        with mock.patch.object(sync, "_run", return_value=(1, "ssh broken")):
            res = sync.sync_wal(self.root, "projection/present.sqlite", "s7d3d", "dest", "/bin/ssh")
        self.assertEqual(res["state"], "failed")
        self.assertIn("ssh broken", res["error"])

        # sync_files retries once when rsync exits 23 because a listed file vanished mid-run
        self.put("host/keep.json", "{}")
        calls = []

        def fake_run(cmd, *, timeout, keep=""):
            lst_path = cmd[cmd.index("--files-from") + 1]
            batch = Path(lst_path).read_text().splitlines()
            calls.append(batch)
            return (23, "link_stat failed") if len(calls) == 1 else (0, "")

        with mock.patch.object(sync, "_run", side_effect=fake_run):
            res = sync.sync_files(self.root, ["host/keep.json", "host/vanished.json"], "s7d3d", "dest")
        self.assertEqual(res, {"state": "ok", "files": 1, "sent": None, "vanished": 1})
        self.assertEqual(calls, [["host/keep.json", "host/vanished.json"], ["host/keep.json"]])

        # sync_files still fails when rsync exits 23 and every listed file still exists
        with mock.patch.object(sync, "_run", return_value=(23, "permission denied")):
            res = sync.sync_files(self.root, ["host/keep.json"], "s7d3d", "dest")
        self.assertEqual(res["state"], "failed")
        self.assertIn("permission denied", res["error"])

        # sync_files accepts rsync exit 24 (vanished source files warning) as ok
        with mock.patch.object(sync, "_run", return_value=(24, "file has vanished")):
            res = sync.sync_files(self.root, ["host/keep.json"], "s7d3d", "dest")
        self.assertEqual(res["state"], "ok")
        self.assertTrue(res.get("vanished_warning"))


class RunEnvironment(unittest.TestCase):
    ENV = {"PLX_ONTOLOGY_PG": "only", "PLX_WORKBENCH_SESSION_SECRET": "s3",
           "PLX_EVAL_READER": '{"email": "x"}', "PLX_API_KEY": "k", "PLX_PG_DSN": "dsn",
           "PLX_AGENT_SESSION_TICKET": "t", "PLX_SPARK_SSH_CONFIG": "/c", "HOME": "/h",
           "AZURE_CLIENT_SECRET": "a", "TZ": "America/New_York", "OTHER": "o",
           "SPEC_SHA": "a" * 40, "SPEC_TREE": "/t", "SPEC_CWD": "/t", "SPEC_STATE": "copy",
           "SPEC_NAME": "n"}

    def test_secrets_go_only_by_name_and_nothing_outside_plx(self):
        self.assertEqual(spec.passed_env(self.ENV, []),
                         {"PLX_ONTOLOGY_PG": "only", "PLX_EVAL_READER": '{"email": "x"}',
                          "TZ": "America/New_York"})
        got = spec.passed_env(self.ENV, ["PLX_WORKBENCH_SESSION_SECRET", "ABSENT"])
        self.assertEqual(got["PLX_WORKBENCH_SESSION_SECRET"], "s3")
        self.assertNotIn("ABSENT", got)
        self.assertNotIn("PLX_API_KEY", got)

    def test_a_bad_name_or_no_command_refuses(self):
        for named in (["A B"], ["X=1"], ["$(id)"]):
            with self.assertRaises(ValueError):
                spec.passed_env(self.ENV, named)
        with self.assertRaises(ValueError):
            spec.build(["0", "0", "0"], self.ENV)
        got = spec.build(["1", "/data/scratch/x", "1", "/data/scratch/o", "0", "python3", "-c",
                          "1"], self.ENV)
        self.assertEqual((got["ship"], got["out"], got["cmd"], got["state"]),
                         (["/data/scratch/x"], ["/data/scratch/o"], ["python3", "-c", "1"],
                          "copy"))


    def test_the_people_exclusion_goes_with_every_run_or_nothing(self):
        # the Spark's state copy has no exclusion: the box's list travels in the spec
        oid = "3f2504e0-4f89-41d3-9a0c-0305e82c3301"
        cmd = ["0", "0", "0", "python3", "-c", "1"]
        with tempfile.TemporaryDirectory() as d:
            env_file = Path(d) / "proactive.env"
            env_file.write_text(f"PLX_EXCLUDED_PEOPLE_OIDS={oid}\n")
            env_file.chmod(0o600)
            env = {**self.ENV, "PLX_EXCLUSION_ENV_FILE": str(env_file)}
            got = spec.build(cmd, env)
            self.assertEqual(got["env"]["PLX_EXCLUDED_PEOPLE_OIDS"], oid)
            # a box path to a list file is replaced by the ids it names
            listed = Path(d) / "ids.json"
            from integrations.people_exclusion import SCHEMA
            listed.write_text(json.dumps({"schema": SCHEMA, "object_ids": [oid]}))
            got = spec.build(cmd, {**self.ENV, "PLX_EXCLUDED_PEOPLE_FILE": str(listed)})
            self.assertEqual(got["env"].get("PLX_EXCLUDED_PEOPLE_OIDS"), oid)
            self.assertNotIn("PLX_EXCLUDED_PEOPLE_FILE", got["env"])
            # an invalid, absent or unreadable list passes nothing: the run fails closed
            for bad in ({"PLX_EXCLUDED_PEOPLE_OIDS": "not-an-id"},
                        {"PLX_EXCLUDED_PEOPLE_OIDS": ""},
                        {"PLX_EXCLUDED_PEOPLE_FILE": str(Path(d) / "missing.json")},
                        {"PLX_EXCLUSION_ENV_FILE": ""}):
                got = spec.build(cmd, {**self.ENV, **bad})
                self.assertNotIn("PLX_EXCLUDED_PEOPLE_OIDS", got["env"], bad)
                self.assertNotIn("PLX_EXCLUDED_PEOPLE_FILE", got["env"], bad)

class Metering(unittest.TestCase):
    def test_the_sparks_exporter_settings_pass_with_the_run_name_never_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "otel.env"
            self.assertEqual(remote.telemetry_env("x", path), {})
            path.write_text("# metering\nCLAUDE_CODE_ENABLE_TELEMETRY=1\n"
                            "OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318\n"
                            "OTEL_LOG_USER_PROMPTS=1\nOTEL_EXPORTER_OTLP_HEADERS=a=b\n"
                            "PLX_WORKBENCH_API_KEY=k\n"
                            "OTEL_RESOURCE_ATTRIBUTES=plx.source=spark-run,plx.host=s7d3d\n")
            self.assertEqual(remote.telemetry_env("bench a", path), {
                "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
                "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318",
                "OTEL_RESOURCE_ATTRIBUTES": "plx.source=spark-run,plx.host=s7d3d,plx.run=bench_a"})
            path.write_text("CLAUDE_CODE_ENABLE_TELEMETRY=0\nOTEL_LOGS_EXPORTER=otlp\n")
            self.assertEqual(remote.telemetry_env("x", path), {})


class VanishedStore(unittest.TestCase):
    def test_a_store_gone_since_the_listing_is_skipped_and_a_broken_one_fails(self):
        """12-03: a projection's staged store removed mid-sync failed the whole sync (and
        would fail its timer); a store that is still there and cannot be read still fails."""
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(root)]))
        got = sync.sync_rollback(root, "projection/gone.sqlite", "h", "d", 10, str(root))
        self.assertEqual(got, {"state": "skipped", "why": "gone_since_listed"})
        (root / "projection").mkdir()
        (root / "projection" / "bad.sqlite").write_bytes(b"not sqlite" * 100)
        got = sync.sync_rollback(root, "projection/bad.sqlite", "h", "d", 10, str(root))
        self.assertEqual(got["state"], "failed")


class StateCopyAge(unittest.TestCase):
    """A run on the state copy reads the captures as the last sync left them: a copy that
    fell behind the box made a bench refuse the files Postgres indexes (12-03: s7d3d's
    SharePoint copy was 14 days old, 81,480 of 356,145 indexed files absent, one plx.search
    326 s). Such a copy refuses the run, unless the run says it reads it anyway."""

    def setUp(self):
        self.copy = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.copy)]))
        self.now = 2_000_000_000.0

    def put(self, store: str, hours: float) -> None:
        db = self.copy / store / "capture.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        db.write_bytes(b"")
        os.utime(db, (self.now - hours * 3600, self.now - hours * 3600))

    def check(self, spec_: dict):
        err = io.StringIO()
        with redirect_stderr(err):
            said = remote.state_copy_checked(spec_, self.copy, self.now)
        return said, err.getvalue()

    def test_a_fresh_copy_runs_and_its_age_is_said(self):
        for store in remote.LIVE_CAPTURES:
            self.put(store, 2)
        said, err = self.check({"state": "copy"})
        self.assertIn("sharepoint-capture 2.0", said)
        self.assertIn("state copy age", err)

    def test_a_stale_or_missing_capture_refuses_the_run(self):
        self.put("mail-capture", 2)
        self.put("teams-capture", 2)
        self.put("sharepoint-capture", 24 * 14)
        for missing in (False, True):
            if missing:
                self.put("sharepoint-capture", 1)
                (self.copy / "teams-capture" / "capture.db").unlink()
            with self.assertRaises(SystemExit) as ctx, redirect_stderr(io.StringIO()) as err:
                remote.state_copy_checked({"state": "copy"}, self.copy, self.now)
            self.assertEqual(ctx.exception.code, 96)
            self.assertIn("teams-capture" if missing else "sharepoint-capture", err.getvalue())
            self.assertIn("spark_state_sync.py", err.getvalue())

    def test_stale_ok_runs_and_says_so_and_no_state_is_not_checked(self):
        self.put("sharepoint-capture", 100)
        said, err = self.check({"state": "copy", "stale_ok": True})
        self.assertIn("STALE", said)
        self.assertIn("mail-capture missing", err)
        self.assertEqual(self.check({"state": "none"}), ("", ""))

    def test_the_launcher_flag_reaches_the_run(self):
        env = {**RunEnvironment.ENV, "SPEC_STALE_OK": "1"}
        self.assertTrue(spec.build(["0", "0", "0", "true"], env)["stale_ok"])
        self.assertFalse(spec.build(["0", "0", "0", "true"], RunEnvironment.ENV)["stale_ok"])


class Sandbox(unittest.TestCase):
    def test_every_sudo_on_the_spark_is_the_shim_whatever_path_the_job_sets(self):
        """A bench whose command sets its own PATH and calls the Workbench's
        ``sudo -n -u plx-workbench ... claude`` wrapper must reach the shim: the real sudo
        cannot run in the sandbox, so each Claude session exited 1 before its first turn."""
        home = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(home)]))
        fake = home / "fs"
        for real in ("/usr/bin/sudo", "/usr/local/sbin/sudo"):
            (fake / real.lstrip("/")).parent.mkdir(parents=True, exist_ok=True)
            (fake / real.lstrip("/")).write_text("real")
        (home / "plx-state-copy").mkdir()
        saved = {k: getattr(remote, k) for k in ("HOME", "RUN", "TESTS", "AI", "STATE_COPY",
                                                  "SUDO_PATHS")}
        self.addCleanup(lambda: [setattr(remote, k, v) for k, v in saved.items()])
        remote.HOME, remote.RUN, remote.TESTS = home, home / "plx-run", home / "plx-tests"
        remote.AI, remote.STATE_COPY = home / "plx-ai", home / "plx-state-copy"
        remote.SUDO_PATHS = tuple(str(fake) + p for p in saved["SUDO_PATHS"])
        for p in ("/data/scratch/in", "/data/scratch/out"):
            (home / "plx-run" / "files" / p.lstrip("/")).mkdir(parents=True)
        binds = remote.mounts({"state": "copy", "ship": ["/data/scratch/in"],
                               "out": ["/data/scratch/out"], "name": "t"}, home / "wt",
                              home / "plx-ai" / "standby-run")
        # Postgres is the standby's socket folder and nothing else (no path to the box)
        self.assertEqual([src for src, dst, _ in binds if dst.startswith("/run/")],
                         [str(home / "plx-ai" / "standby-run")])
        # only the out folder, the run's own /tmp, the Claude homes and the state copy (the
        # Spark's replica) are writable; never the checkout or a shipped path
        self.assertEqual(sorted(dst for _, dst, ro in binds if not ro),
                         ["/data/plx-state", "/data/scratch/out", "/tmp",
                          "/var/lib/plx-autopilot/claude-home", "/var/lib/plx-workbench"])
        tmp = next(src for src, dst, _ in binds if dst == "/tmp")
        self.assertTrue(tmp.startswith(str(home / "plx-run" / "tmp" / "t-")))
        # the Spark's own folders go in read-only
        args = remote.bwrap_args([(str(home), "/nonexistent-x/y", False)], root=str(fake))
        self.assertIn(["--ro-bind", str(fake / "usr"), str(fake / "usr")],
                      [args[i:i + 3] for i in range(len(args))])
        self.assertNotIn("--bind", args[:-4])
        shim = str(home / "plx-ai" / "shim" / "sudo")
        over = {dst for src, dst, ro in binds if src == shim and ro}
        self.assertEqual(over, {str(fake) + "/usr/bin/sudo", str(fake) + "/usr/local/sbin/sudo"})
        # the shim drops sudo's options and runs the command as the sandbox's own user
        got = subprocess.run(["sh", shim, "-n", "-u", "plx-workbench", "-g", "plx-workbench",
                              "env", "-i", "HOME=/x", "sh", "-c", "echo $HOME; id -u"],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(got.stdout.split(), ["/x", str(os.getuid())])

    def test_bwrap_args_skips_ephemeral_run_files_and_uses_ro_bind_try_under_run(self):
        """Ephemeral files under /run (like pam_motd's /run/motd.dynamic.new) vanish between
        os.listdir and bwrap exec: skip them and bind remaining /run entries with
        --ro-bind-try so transient files never kill a Spark job."""
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(root)]))
        run_dir = root / "run"
        (run_dir / "systemd" / "resolve").mkdir(parents=True)
        (run_dir / "systemd" / "resolve" / "stub-resolv.conf").write_text("nameserver 127.0.0.53\n")
        for ephemeral in ("motd.dynamic", "motd.dynamic.new", "sshd.pid", "x.lock", "y.tmp",
                          "utmp", "nologin"):
            (run_dir / ephemeral).write_text("ephemeral")
        pg_src = root / "pg-src"
        pg_src.mkdir()
        pg_dst = str(run_dir / "postgresql")   # does not exist -> expands /run
        args = remote.bwrap_args([(str(pg_src), pg_dst, True)], root=str(root))
        triples = [args[i:i + 3] for i in range(len(args) - 2)]
        pairs = [args[i:i + 2] for i in range(len(args) - 1)]
        self.assertIn(["--dir", str(run_dir)], pairs)
        self.assertIn(["--ro-bind-try", str(run_dir / "systemd"), str(run_dir / "systemd")],
                      triples)
        for ephemeral in ("motd.dynamic", "motd.dynamic.new", "sshd.pid", "x.lock", "y.tmp",
                          "utmp", "nologin"):
            self.assertNotIn(str(run_dir / ephemeral), args, ephemeral)
        self.assertIn(["--ro-bind", str(pg_src), pg_dst], triples)

    def test_bwrap_args_expands_usr_local_bin_when_claude_missing_or_symlink(self):
        """Binding /usr/local/bin/claude must expand /usr/local/bin with --dir when the host
        path is absent, a dangling symlink, OR a valid symlink (s7d3d's node symlink), so
        bwrap never fails with 'Can't create file at /usr/local/bin/claude'."""
        for mode in ("missing", "valid_symlink", "dangling_symlink", "regular_file"):
            with self.subTest(mode=mode):
                root = Path(tempfile.mkdtemp())
                self.addCleanup(lambda r=root: subprocess.run(["rm", "-rf", str(r)]))
                bin_dir = root / "usr" / "local" / "bin"
                bin_dir.mkdir(parents=True)
                (bin_dir / "other-tool").write_text("bin")
                src = root / "claude-bin"
                src.write_text("#!/bin/sh\n")
                dst = bin_dir / "claude"
                if mode == "valid_symlink":
                    real_target = root / "usr" / "local" / "lib" / "node-claude"
                    real_target.parent.mkdir(parents=True)
                    real_target.write_text("node")
                    dst.symlink_to(real_target)
                elif mode == "dangling_symlink":
                    dst.symlink_to("/nonexistent/node/claude")
                elif mode == "regular_file":
                    dst.write_text("old")
                args = remote.bwrap_args([(str(src), str(dst), True)], root=str(root))
                pairs = [args[i:i + 2] for i in range(len(args) - 1)]
                triples = [args[i:i + 3] for i in range(len(args) - 2)]
                self.assertIn(["--ro-bind", str(src), str(dst)], triples)
                if mode == "regular_file":
                    # regular file on host can be bound directly without expanding /usr
                    self.assertIn(["--ro-bind", str(root / "usr"), str(root / "usr")], triples)
                else:
                    self.assertIn(["--dir", str(bin_dir)], pairs)
                    self.assertIn(["--ro-bind", str(bin_dir / "other-tool"),
                                   str(bin_dir / "other-tool")], triples)
                    # the host symlink for claude itself must NOT be re-created before binding
                    self.assertFalse(
                        any(t[0] == "--symlink" and t[2] == str(dst) for t in triples),
                        mode)


class ShipRefusals(unittest.TestCase):
    def test_state_secrets_and_code_are_never_shipped(self):
        env = {k: v for k, v in os.environ.items() if not spec.SECRET.search(k)}
        env["PLX_SPARK_SSH_CONFIG"] = "/nonexistent"
        home = "/home/" + "operator"   # a fixture user's home: any /home/<user> path is refused
        for path in ("/data/plx-state/app-sessions.json", "/data/plx-state", "/etc/plx",
                     f"{home}/.ssh", f"{home}/.claude/.credentials.json",
                     f"{home}/.config/plx/workbench-session.env", "/root/x",
                     "/data/OntologyProject/operating", "/var/lib/plx-workbench",
                     "/data/scratch/../plx-state/x"):
            got = subprocess.run(["bash", str(ROOT / "deploy/spark/spark_run.sh"), "--ship",
                                  path, "--", "true"], cwd=ROOT, env=env,
                                 capture_output=True, text=True, timeout=60)
            self.assertEqual(got.returncode, 2, (path, got.stderr))
            self.assertIn("refused", got.stderr, path)
        got = subprocess.run(["bash", str(ROOT / "deploy/spark/spark_run.sh"), "--state",
                              "all", "--", "true"], cwd=ROOT, env=env, capture_output=True,
                             text=True, timeout=60)
        self.assertEqual(got.returncode, 2)


class LoginPreflight(unittest.TestCase):
    """A Spark whose Claude login is missing or expired stops the run at its start (exit 95)
    with the reason, instead of every Claude call answering "Not logged in"."""

    def run_with(self, expires_in, skip=False, *, profile=None, missing=None):
        import json
        import time
        home = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(home)]))
        for d in ("plx-workbench", "autopilot"):
            cred = home / "plx-ai/home" / d / ".claude/.credentials.json"
            cred.parent.mkdir(parents=True)
            if expires_in is not None and d != missing:
                cred.write_text(json.dumps({"claudeAiOauth": {
                    "accessToken": "x", "expiresAt": (time.time() + expires_in) * 1000}}))
        # a stand-in ssh that runs the remote python here (HOME = the fake Spark home) and
        # fails everything else (the push after the check)
        bin_ = home / "bin"
        bin_.mkdir()
        (bin_ / "ssh").write_text(
            '#!/bin/sh\nwhile [ "$#" -gt 0 ]; do case "$1" in true) exit 0;; python3) exec "$@";; esac; shift; '
            'done\nexit 1\n')
        (bin_ / "ssh").chmod(0o755)
        env = {k: v for k, v in os.environ.items() if not spec.SECRET.search(k)}
        env.update(PATH=f"{bin_}:{env['PATH']}", HOME=str(home), PLX_SPARK_SSH_CONFIG="/dev/null")
        env.pop("SPARK_LOGIN_PROFILE", None)
        env.pop("SPARK_SKIP_LOGIN_CHECK", None)
        if profile:
            env["SPARK_LOGIN_PROFILE"] = profile
        if skip:
            env["SPARK_SKIP_LOGIN_CHECK"] = "1"
        return subprocess.run(["bash", str(ROOT / "deploy/spark/spark_run.sh"), "--", "true"],
                              cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)

    def test_single_profile_preflight_ignores_only_the_unused_profile(self):
        from operating import chat_ask_model as cam
        for profile, unused, home in (
                ("autopilot", "plx-workbench", "/var/lib/plx-autopilot/claude-home"),
                ("plx-workbench", "autopilot", "/var/lib/plx-workbench")):
            # The Spark receives the same effective home as the wrapper selects.
            override = {} if profile == "autopilot" else {cam.HOME_ENV: home}
            self.assertEqual(spec.passed_env(override, []).get(cam.HOME_ENV, cam.CLAUDE_HOME), home)
            self.assertEqual(self.run_with(3600, profile=profile, missing=unused).returncode, 97)
            self.assertEqual(self.run_with(3600, profile=profile, missing=profile).returncode, 95)
            self.assertEqual(self.run_with(3600, missing=unused).returncode, 95)
        self.assertEqual(self.run_with(3600, profile="unmapped").returncode, 2)

    def test_missing_or_expired_login_stops_the_run_a_valid_one_goes_on(self):
        for left in (None, -50, 30):
            got = self.run_with(left)
            self.assertEqual(got.returncode, 95, (left, got.stderr))
            self.assertIn("Claude login", got.stderr)
        self.assertEqual(self.run_with(3600).returncode, 97)   # past the check: the push fails
        self.assertEqual(self.run_with(None, skip=True).returncode, 97)


class StandbyChoice(unittest.TestCase):
    """A Spark run reads the standby its Spark is set to when the guard passes; otherwise it
    fails (exit 94). It never reads the box's Postgres (AWS egress), whatever it asks."""

    def setUp(self):
        saved = remote.AI
        self.addCleanup(setattr, remote, "AI", saved)
        remote.AI = Path("/home/x/plx-ai")
        import standby_guard
        for name, val in (("HOME", Path("/home/x")), ("CONFIG", Path("/nonexistent/standby.json"))):
            old = getattr(standby_guard, name)
            self.addCleanup(setattr, standby_guard, name, old)
            setattr(standby_guard, name, val)

    def refused(self, spec, pick):
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as got:
            remote.database(spec, pick)
        self.assertEqual(got.exception.code, remote.NO_STANDBY_EXIT)
        return err.getvalue()

    def test_each_spark_reads_its_own_standby_settings(self):
        import json
        import tempfile
        import standby_guard as guard
        self.assertEqual(guard.host_standby(), ("/home/x/plx-ai/standby-run", "plx_s7d3d"))   # no file
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "standby.json"
            guard.CONFIG = cfg
            cfg.write_text(json.dumps({"socket": "peer-standby-run", "slot": "plx_s7d3d"}))
            self.assertEqual(guard.host_standby(cfg), ("/home/x/plx-ai/peer-standby-run", "plx_s7d3d"))
            pg, env = remote.database({"pg": "standby"}, lambda: (True, "ok"))
            self.assertEqual((pg, env), (Path("/home/x/plx-ai/peer-standby-run"), {}))
            # anything unreadable or unknown fails the run, said with the alarm's marker
            for bad in ("{not json", json.dumps({"socket": "x"}), json.dumps({"socket": "a", "slot": "b c"}),
                        json.dumps({"socket": "a", "slot": "b", "extra": 1}), "[]"):
                cfg.write_text(bad)
                with self.assertRaises((ValueError, OSError)):
                    guard.host_standby(cfg)
                said = self.refused({"pg": "standby"}, lambda: (True, "ok"))
                self.assertIn("spark_run: postgres = none: " + guard.MARKER, said)
            # the guard reads the standby named in the file, and only it
            seen = []
            def fake_ask(psql, host, user, sql):
                seen.append(host)
                return ["t", "0/1", "1"]
            cfg.write_text(json.dumps({"socket": "peer-standby-run", "slot": "plx_s7d3d"}))
            old_ask = guard.ask
            guard.ask = fake_ask
            try:
                self.assertTrue(guard.pick()[0])
            finally:
                guard.ask = old_ask
            self.assertEqual(seen, ["/home/x/plx-ai/peer-standby-run"])

    def test_never_the_box(self):
        pg, env = remote.database({"state": "copy"}, lambda: (True, "caught up"))   # the default
        self.assertEqual((pg, env), (Path("/home/x/plx-ai/standby-run"), {}))      # no key-set DSN to the box
        self.assertIn("never the box", self.refused({"pg": "box"}, lambda: (True, "")))
        self.assertIn("lag", self.refused({"pg": "standby"}, lambda: (False, "lag")))

        def broken():
            raise OSError("no psql")
        self.assertIn("standby guard failed", self.refused({"pg": "standby"}, broken))
        for path in ("spark_run_remote.py", "standby_guard.py", "spark_run.sh", "spark_run_spec.py"):
            text = (ROOT / "deploy/spark" / path).read_text()
            for gone in ("plx-ai/run", 'AI / "run"', "plx-primary", "PRIMARY_IN_SANDBOX",
                         "PLX_PG_KEYSET_DSN", "pgtun"):
                self.assertNotIn(gone, text, (path, gone))

    def test_the_guard_refuses_a_promoted_or_cut_off_standby(self):
        import standby_guard as guard
        self.assertTrue(guard.choose(["t", "0/3000000", "30"], 600)[0])
        self.assertFalse(guard.choose(["t", "0/3000000", "900"], 600)[0])   # no commit replayed in 15 min
        self.assertFalse(guard.choose(["t", "0/3000000", ""], 600)[0])      # never replayed one
        self.assertFalse(guard.choose(["f", "0/3000000", "1"], 600)[0])     # promoted
        self.assertEqual(guard.pick(psql="/nonexistent/psql")[0], False)
        out = subprocess.run([sys.executable, str(ROOT / "deploy/spark/standby_guard.py"),
                              "--psql", "/nonexistent/psql"], capture_output=True, text=True)
        self.assertEqual((out.returncode, out.stdout), (3, ""))             # no PGHOST: nothing to read


class StandbySettingsAlarm(unittest.TestCase):
    """A broken ~/plx-ai/standby.json is said with its path and reason, and alarmed once per change."""

    def test_the_reason_names_the_file_and_the_alarm_is_raised_once_per_change(self):
        import json
        import tempfile
        import standby_guard as guard
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            cfg = d / "standby.json"
            guard.CONFIG = cfg
            self.addCleanup(setattr, guard, "CONFIG", Path("/nonexistent/standby.json"))
            for text, why in (("{oops", "cannot be read as JSON"), (json.dumps({"socket": "a"}), "must both be given"),
                              (json.dumps({"socket": "a", "slot": "b", "x": 1}), "unknown setting")):
                cfg.write_text(text)
                use, said = guard.pick(psql="/nonexistent/psql")
                self.assertFalse(use)
                self.assertTrue(said.startswith(guard.MARKER), said)
                self.assertIn(str(cfg), said)
                self.assertIn(why, said)
            # the box side: a fake alarm records its calls
            alarm = d / "alarm.py"
            alarm.write_text("import sys\nopen(%r, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n" % str(d / "calls"))
            env = dict(os.environ, PLX_UNIT_ALARM=str(alarm), PLX_STANDBY_ALARM_STATE=str(d / "state"))
            err = d / "stderr"

            def run(text, *flags):
                err.write_text(text)
                subprocess.run([sys.executable, str(ROOT / "deploy/spark/standby_settings_alarm.py"), "sb4ec",
                                str(err), *flags], env=env, check=True)
                f = d / "calls"
                return f.read_text().splitlines() if f.exists() else []

            line = "spark_run: postgres = none: " + guard.MARKER + " /h/standby.json: unknown setting(s) ['x']\n"
            self.assertEqual(len(run(line, "--asked")), 1)
            self.assertIn("standby-settings:sb4ec", run(line, "--asked")[0])
            self.assertIn("/h/standby.json", run(line, "--asked")[0])
            self.assertEqual(len(run(line, "--asked")), 1)                       # same breakage: not again
            self.assertEqual(len(run(line.replace("unknown", "bad"), "--asked")), 2)   # changed: again
            self.assertEqual(len(run("job output mentions " + guard.MARKER + " x\n", "--asked")), 2)  # not ours
            run("spark_run: postgres = the standby: caught up\n", "--asked")     # fixed: state cleared
            self.assertEqual(len(run(line.replace("unknown", "bad"), "--asked")), 3)


if __name__ == "__main__":
    unittest.main()
