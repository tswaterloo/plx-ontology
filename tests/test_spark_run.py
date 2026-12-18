"""The Spark launcher's boundaries (deploy/spark): what of the box's state may go to a Spark,
what of the caller's environment goes with a run, and what spark_run.sh refuses to ship,
checked without a Spark (every refusal happens before any connection)."""
from __future__ import annotations

import io
import json
import re
import os
import sqlite3
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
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
                               "sent_unknown": 1, "wire_bytes": 12, "wire_unknown": 1})
        # a store through the zlib pipe counts what the pipe wrote, not its raw pages; a store
        # over plain ssh -C has no count of what crossed (never its raw pages taken for it)
        got = sync.sent_summary([{"rel": "m.db", "kind": "wal", "sent": 1000, "wire": 150},
                                 {"rel": "n.db", "kind": "wal", "sent": 400},
                                 {"rel": "<files>", "sent": 7}])
        self.assertEqual((got["sent_bytes"], got["wire_bytes"], got["wire_unknown"]),
                         (1407, 157, 1))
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
        from tests.spark_fake import FakeSpark
        spark = FakeSpark()
        self.addCleanup(spark.close)
        for d in ("plx-workbench", "autopilot"):
            cred = spark.home / "plx-ai/home" / d / ".claude/.credentials.json"
            cred.parent.mkdir(parents=True)
            if expires_in is not None and d != missing:
                cred.write_text(json.dumps({"claudeAiOauth": {
                    "accessToken": "x", "expiresAt": (time.time() + expires_in) * 1000}}))
        # the check is a run_login_check job on the stand-in Spark; the push after it fails
        # there (no repository), exit 97
        env = spark.env(PLX_SPARK_SSH_CONFIG="/dev/null")
        env = {k: v for k, v in env.items() if not spec.SECRET.search(k) or k == "PLX_SPARK_PROTOCOL_CONFIG"}
        env.pop("SPARK_LOGIN_PROFILE", None)
        env.pop("SPARK_SKIP_LOGIN_CHECK", None)
        if profile:
            env["SPARK_LOGIN_PROFILE"] = profile
        if skip:
            env["SPARK_SKIP_LOGIN_CHECK"] = "1"
        return subprocess.run(["bash", str(ROOT / "deploy/spark/spark_run.sh"), "--", "true"],
                              cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)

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


class StandbyRefusalSaysWhy(unittest.TestCase):
    """12-15: 10 of 97 refusals said only "CalledProcessError" while the reader role sat at its
    connection limit; the refusal now carries psql's own error line, never the command."""

    def test_psqls_error_reaches_the_refusal_and_the_stdin_run_the_health_timer_uses(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d) / "psql"
            fake.write_text("#!/bin/sh\necho 'psql: error: connection to server on socket "
                            "\"/home/x/plx-ai/standby-run/.s.PGSQL.5432\" failed: FATAL:  too many "
                            "connections for role \"plx_eval\"' >&2\nexit 2\n")
            fake.chmod(0o755)
            sock = Path(d) / "sock"
            sock.mkdir()
            import standby_guard as guard
            use, why = guard.pick(standby=str(sock), psql=str(fake))
            self.assertFalse(use)
            self.assertIn('too many connections for role "plx_eval"', why)
            self.assertNotIn("-At", why)                       # not the command line
            # the same file sent on stdin (operating.spark_worker's health probe): exit 3, said
            out = subprocess.run([sys.executable, "-I", "-", "--standby", str(sock), "--psql", str(fake)],
                                 input=(ROOT / "deploy/spark/standby_guard.py").read_text(),
                                 capture_output=True, text=True)
            self.assertEqual((out.returncode, out.stdout), (3, ""))
            self.assertIn("too many connections", out.stderr)
            fake.write_text("#!/bin/sh\necho 't|AEB/1|40'\n")
            out = subprocess.run([sys.executable, "-I", "-", "--standby", str(sock), "--psql", str(fake)],
                                 input=(ROOT / "deploy/spark/standby_guard.py").read_text(),
                                 capture_output=True, text=True)
            self.assertEqual((out.returncode, out.stdout.strip()), (0, f"PGHOST={sock}"))


class SessionGate(unittest.TestCase):
    """12-15: plx_eval sat at its connection limit (shared by every run on both Sparks) and
    refused ~19,000 logins in 3 h. A run's sessions are capped across all its processes by its
    own socket gate: past the cap a login waits, then gets Postgres's 53300; a cancel always
    goes through; a slot freed is reused."""

    STARTUP = (8 + 8).to_bytes(4, "big") + (196608).to_bytes(4, "big") + b"user\0x\0\0"
    CANCEL = (16).to_bytes(4, "big") + (80877102).to_bytes(4, "big") + b"\0" * 8

    def setUp(self):
        import socket
        import threading
        self.tmp = Path(tempfile.mkdtemp(prefix="gate-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        up = self.tmp / "up"
        up.mkdir()
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(str(up / ".s.PGSQL.5432"))
        self.server.listen(16)
        self.addCleanup(self.server.close)

        def echo():
            while True:
                try:
                    c, _ = self.server.accept()
                except OSError:
                    return
                def one(c=c):
                    try:
                        while (d := c.recv(4096)):
                            c.sendall(d)
                    except OSError:
                        pass
                    c.close()
                threading.Thread(target=one, daemon=True).start()
        threading.Thread(target=echo, daemon=True).start()
        self.live = True
        self.addCleanup(setattr, self, "live", False)
        gate = self.tmp / "gate"
        threading.Thread(target=remote.session_gate, args=(up, gate, 2, 0.5),
                         kwargs={"alive": lambda: self.live}, daemon=True).start()
        for _ in range(200):
            if (gate / ".s.PGSQL.5432").exists():
                break
            time.sleep(0.01)
        self.gate = str(gate / ".s.PGSQL.5432")

    def login(self, packet=None):
        import socket
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c.settimeout(5)
        c.connect(self.gate)
        self.addCleanup(c.close)
        c.sendall(packet or self.STARTUP)
        return c, c.recv(4096)

    def test_the_cap_holds_across_logins_cancel_passes_and_a_freed_slot_is_reused(self):
        a, got_a = self.login()
        b, got_b = self.login()
        self.assertEqual((got_a, got_b), (self.STARTUP, self.STARTUP))   # passed through as is
        t0 = time.monotonic()
        _, refused = self.login()
        self.assertGreaterEqual(time.monotonic() - t0, 0.45)            # it waited first
        self.assertEqual(refused[:1], b"E")
        self.assertIn(b"C53300\0", refused)                             # pool.at_limit's code
        self.assertIn(b"--pg-sessions", refused)
        _, cancel = self.login(self.CANCEL)                              # full, still passes
        self.assertEqual(cancel, self.CANCEL)
        a.close()
        time.sleep(0.2)
        _, again = self.login()
        self.assertEqual(again, self.STARTUP)

    def test_the_cap_is_an_integer_in_range_or_the_run_fails(self):
        self.assertEqual(remote.pg_sessions({}), remote.PG_SESSIONS_DEFAULT)
        self.assertEqual(remote.pg_sessions({"pg_sessions": 5}), 5)
        for bad in (0, -1, 129, "8", 2.5, True, None):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                remote.pg_sessions({"pg_sessions": bad})
        base = {"SPEC_SHA": "a", "SPEC_TREE": "/t", "SPEC_CWD": "/t", "SPEC_STATE": "none",
                "SPEC_NAME": "n"}
        args = ["0", "0", "0", "true"]
        none = lambda env: {}
        self.assertNotIn("pg_sessions", spec.build(args, base, exclusion=none))
        self.assertEqual(spec.build(args, {**base, "SPEC_PG_SESSIONS": "12"}, exclusion=none)["pg_sessions"], 12)
        with self.assertRaises(ValueError):
            spec.build(args, {**base, "SPEC_PG_SESSIONS": "lots"}, exclusion=none)
        for bad in ("0", "129", "x", "-3"):
            out = subprocess.run(["bash", str(ROOT / "deploy/spark/spark_run.sh"), "--pg-sessions", bad,
                                  "--", "true"], capture_output=True, text=True, timeout=30,
                                 env={"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/tmp")})
            self.assertEqual(out.returncode, 2, bad)
            self.assertIn("--pg-sessions must be", out.stderr)


class WalRetention(unittest.TestCase):
    """deploy/spark/walarch_prune.py keeps what the standby's restart and a local base backup
    can use and nothing else; anything it cannot read deletes nothing."""

    def setUp(self):
        import walarch_prune as wp
        self.wp = wp
        self.tmp = Path(tempfile.mkdtemp(prefix="walret-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.dir, self.pgdata, self.backups = self.tmp / "walarch", self.tmp / "pgdata", self.tmp / "bk"
        for d in (self.dir, self.pgdata, self.backups):
            d.mkdir()
        (self.pgdata / "standby.signal").write_text("")
        (self.pgdata / "postmaster.opts").write_text(
            f"postgres -c restore_command=lz4 -dc {self.dir}/%f.lz4 > %p\n")
        bin_ = self.tmp / "bin"
        bin_.mkdir()
        self.ctl = bin_ / "pg_controldata"
        self.redo("000000010000000A00000010")
        old = wp.PG17
        wp.PG17 = bin_
        self.addCleanup(setattr, wp, "PG17", old)

    def redo(self, name, code=0):
        self.ctl.write_text("#!/bin/sh\n" + (f"echo \"Latest checkpoint's REDO WAL file:    {name}\"\n"
                            "echo 'Bytes per WAL segment:                16777216'\n") + f"exit {code}\n")
        self.ctl.chmod(0o755)

    def segs(self, log, first, n, tl=1):
        for i in range(first, first + n):
            (self.dir / f"{tl:08X}{log:08X}{i:08X}.lz4").write_bytes(b"x" * 10)

    def run_(self, *extra):
        out = io.StringIO()
        with redirect_stdout(out):
            code = self.wp.main(["--dir", str(self.dir), "--pgdata", str(self.pgdata),
                                 "--backups", str(self.backups), *extra])
        return code, json.loads(out.getvalue())

    def left(self):
        return sorted(p.name for p in self.dir.iterdir())

    def test_dry_run_then_apply_keeps_redo_onward_bases_and_everything_not_a_segment(self):
        for n in (1, 10, 60):                      # cardinality: no segment lost or kept wrongly
            shutil.rmtree(self.dir)
            self.dir.mkdir()
            self.segs(0x5, 0, n)                   # old, before any base: go
            self.segs(0xA, 0x0C, 8)                # 0C..0F go, 10..13 kept (REDO 0A/10)
            self.segs(0x5, 0, 3, tl=2)             # another timeline: kept
            (self.dir / "00000002.history.lz4").write_text("h")
            (self.dir / ".plx-wal-ship-ledger").write_text("x")
            (self.dir / ".wal-ship-abc").mkdir()
            junk = self.dir / "\udcd2junk"
            junk.mkdir()
            (junk / "empty").write_bytes(b"")
            keep = self.dir / "notes"
            keep.mkdir()
            (keep / "data").write_text("not empty")
            before = self.left()
            code, dry = self.run_()
            self.assertEqual((code, dry["applied"], dry["drop"]), (0, False, n + 4))
            self.assertEqual(self.left(), before)  # a dry run deletes nothing
            code, done = self.run_("--apply")
            self.assertEqual((code, done["deleted"]), (0, n + 4))
            kept = self.left()
            self.assertEqual([k for k in kept if k.startswith("000000010000000A")],
                             [f"000000010000000A{i:08X}.lz4" for i in range(0x10, 0x14)])
            self.assertFalse([k for k in kept if k.startswith("0000000100000005")])
            self.assertEqual(len([k for k in kept if k.startswith("0000000200000005")]), 3)
            for k in ("00000002.history.lz4", ".plx-wal-ship-ledger", ".wal-ship-abc", "notes"):
                self.assertIn(k, kept)
            self.assertNotIn("\udcd2junk", kept)
        # a local base backup whose start segment is here keeps everything from it on
        self.segs(0x5, 0, 6)
        b = self.backups / "base-1"
        b.mkdir()
        (b / "backup_manifest").write_text(json.dumps({"WAL-Ranges": [
            {"Timeline": 1, "Start-LSN": "5/2000100", "End-LSN": "5/3000000"}]}))
        code, done = self.run_("--apply")
        self.assertEqual((done["bases_served"], done["deleted"]), (["base-1"], 2))
        # one whose start is not here cannot use the folder and protects nothing
        (b / "backup_manifest").write_text(json.dumps({"WAL-Ranges": [
            {"Timeline": 1, "Start-LSN": "4/0", "End-LSN": "4/100"}]}))
        code, done = self.run_("--apply")
        self.assertEqual((done["bases_not_servable"], done["deleted"]), (["base-1"], 4))

    def test_anything_unreadable_deletes_nothing(self):
        self.segs(0x5, 0, 4)
        before = self.left()
        (self.backups / "base-x").mkdir()          # a base with no readable manifest
        code, out = self.run_("--apply")
        self.assertEqual(code, 3)
        self.assertIn("manifest unreadable", out["refused"])
        (self.backups / "base-x").rmdir()
        self.redo("garbage")
        code, out = self.run_("--apply")
        self.assertEqual(code, 3)
        self.redo("000000010000000A00000010", code=1)
        self.assertEqual(self.run_("--apply")[0], 3)
        self.redo("000000010000000A00000010")
        (self.pgdata / "postmaster.opts").write_text("postgres -c restore_command=cp /elsewhere/%f %p")
        code, out = self.run_("--apply")
        self.assertEqual(code, 3)
        self.assertIn("does not read", out["refused"])
        (self.pgdata / "standby.signal").unlink()  # no standby here (sb4ec): skipped, said
        code, out = self.run_("--apply")
        self.assertEqual(code, 0)
        self.assertIn("no standby here", out["skipped"])
        self.assertEqual(self.left(), before)


class StandbyTemplate(unittest.TestCase):
    """deploy/spark/standby/postgresql.conf starts (or re-seeds) a standby: every line must be a
    comment or one ``name = value`` that Postgres parses, each setting once, and the replay
    delay is the 12-15 decision (30 s). ba10d7deec left a comment line uncommented and the old
    5 min after the new value: a start from it would fail, and the last value would win."""

    TEMPLATE = ROOT / "deploy/spark/standby/postgresql.conf"
    LINE = re.compile(r"""^\s*([A-Za-z_][A-Za-z0-9_.]*)\s*=?\s*('(?:[^'\\]|''|\\.)*'|[^\s#']+)\s*(?:#.*)?$""")

    def settings(self, text):
        out = []
        for n, line in enumerate(text.splitlines(), 1):
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            m = self.LINE.match(line)
            self.assertIsNotNone(m, f"line {n} is not a setting: {line!r}")
            out.append((m.group(1), m.group(2)))
        return out

    def test_every_line_parses_each_setting_once_and_the_delay_is_30s(self):
        got = self.settings(self.TEMPLATE.read_text())
        names = [n for n, _ in got]
        self.assertEqual(sorted({n for n in names if names.count(n) > 1}), [])
        self.assertEqual(dict(got)["max_standby_archive_delay"], "30s")
        with self.assertRaises(AssertionError):    # the strict reading refuses the 12-15 slip
            self.settings("primary_conninfo = '') every segment is replayed from\n")

    def test_postgres_itself_reads_the_template_and_takes_30s(self):
        import glob
        found = [str(Path.home() / "plx-tests/pg/bin/postgres"), shutil.which("postgres") or "",
                 *sorted(glob.glob("/usr/lib/postgresql/*/bin/postgres"))]
        postgres = next((b for b in found if b and os.access(b, os.X_OK)), None)
        if postgres is None:
            self.skipTest("no postgres binary on this host (the strict parse above still runs)")
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            (home / "plx-ai/pgdata").mkdir(parents=True)
            (home / "plx-ai/standby").mkdir(parents=True)
            for f in ("pg_hba.conf", "pg_ident.conf"):
                (home / "plx-ai/standby" / f).write_text("")
            conf = home / "postgresql.conf"
            conf.write_text(self.TEMPLATE.read_text().replace("@HOME@", str(home)))
            out = subprocess.run([postgres, "-C", "max_standby_archive_delay", "-c",
                                  f"config_file={conf}"], capture_output=True, text=True, timeout=60)
            self.assertEqual(out.returncode, 0, out.stderr[-500:])
            self.assertEqual(out.stdout.strip(), "30000")   # milliseconds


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


class CallerEndsFirst(unittest.TestCase):
    """12-14: plx-document-readings timed out on the box at 8 h while its export on sb4ec ran
    on for 14 h beside the next run, reading and paying for the same documents. A caller
    ended before the run returns stops the run's named scope on the Spark (a scope_stop job)."""

    def spark(self, systemd_run):
        from tests.spark_fake import FakeSpark
        spark = FakeSpark(systemd_run=systemd_run)
        self.addCleanup(spark.close)
        real_git = subprocess.run(["bash", "-c", "command -v git"], capture_output=True,
                                  text=True).stdout.strip()
        (spark.bin / "git").write_text(
            f'#!/bin/bash\nfor a in "$@"; do [ "$a" = push ] && exit 0; done\nexec {real_git} "$@"\n')
        (spark.bin / "git").chmod(0o755)
        env = spark.env(PLX_SPARK_SSH_CONFIG="/dev/null", SPARK_SKIP_LOGIN_CHECK="1")
        env.pop("PLX_MODEL_ACCOUNT_REQUIRED", None)
        return spark, env

    def test_a_terminated_caller_stops_its_scope_on_the_spark(self):
        import signal
        import time
        started = Path(tempfile.mkdtemp()) / "started"
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(started.parent)]))
        # the run itself (systemd-run, inside the run job) waits
        spark, env = self.spark(f'cat > /dev/null; touch "{started}"; exec sleep 60\n')
        proc = subprocess.Popen(
            ["bash", str(ROOT / "deploy/spark/spark_run.sh"), "--host", "sb4ec", "--state", "none",
             "--name", "plx-document-readings", "--", "true"],
            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True)
        try:
            for _ in range(600):
                if started.exists() or proc.poll() is not None:
                    break
                time.sleep(0.1)
            self.assertTrue(started.exists(), proc.stderr.read() if proc.poll() is not None else "")
            os.killpg(proc.pid, signal.SIGTERM)       # a unit's stop: the whole group
            _out, err = proc.communicate(timeout=120)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
        lines = spark.calls.read_text().splitlines()
        run = next(l for l in lines if l.startswith("systemd-run"))
        unit = run.split("--unit=")[1].split()[0]
        self.assertTrue(unit.startswith(f"plx-run-plx-document-readings-{proc.pid}-"), unit)
        self.assertIn(f"systemctl --user stop {unit}.scope", lines[-1])
        self.assertIn("stopped", err)
        self.assertEqual(proc.returncode, 143)

    def test_a_run_that_returns_stops_nothing_and_its_outputs_are_checked(self):
        out = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(out)]))
        # the run writes one file in its --out folder (as the Spark's copy of it)
        spark, env = self.spark('cat > /dev/null; mkdir -p "$HOME/plx-run/files' + str(out)
                                + '"; echo answer > "$HOME/plx-run/files' + str(out) + '/a.json"\n')
        real_rsync = subprocess.run(["bash", "-c", "command -v rsync"], capture_output=True,
                                    text=True).stdout.strip()
        # rsync to and from the stand-in Spark: its home's copy of the path
        (spark.bin / "rsync").write_text(
            '#!/bin/bash\na=(); for x in "$@"; do case "$x" in -e) skip=1; continue;; esac\n'
            '  [ "${skip:-}" = 1 ] && { skip=; continue; }\n'
            '  case "$x" in *:*) x="' + str(spark.home) + '/${x#*:}";; esac; a+=("$x"); done\n'
            f'exec {real_rsync} "${{a[@]}}"\n')
        (spark.bin / "rsync").chmod(0o755)
        args = ["bash", str(ROOT / "deploy/spark/spark_run.sh"), "--host", "sb4ec", "--state", "none",
                "--out", str(out), "--", "true"]
        got = subprocess.run(args, cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertEqual((out / "a.json").read_text(), "answer\n")
        self.assertEqual([p.name for p in out.iterdir()], ["a.json"])     # the manifest is removed
        self.assertFalse([l for l in spark.calls.read_text().splitlines() if "systemctl --user stop" in l])
        # a file changed on its way back is not the run's output: exit 97
        (spark.bin / "rsync").write_text(
            (spark.bin / "rsync").read_text().replace(f'exec {real_rsync} "${{a[@]}}"',
                                                     f'{real_rsync} "${{a[@]}}"; rc=$?; '
                                                     f'[ -f "{out}/a.json" ] && echo changed > "{out}/a.json"; exit $rc'))
        got = subprocess.run(args, cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(got.returncode, 97, got.stderr)
        self.assertIn("differs from what the Spark wrote", got.stderr)


class SparkReach(unittest.TestCase):
    """12-16: ~35 ssh calls to the Sparks timed out in the banner exchange in 3 hours; a run
    whose reach check had passed failed on its push seconds later (exit 97), and plx-suite saw
    both Sparks "unreachable" from one failed check each (exit 96). A run now opens ONE
    connection per Spark, tried again with backoff, and every later call rides it; a job that
    may run on either Spark runs on its fallback when its own cannot be reached."""

    def launch(self, *args, down=(), fail_first=0, tries=None):
        from tests.spark_fake import FakeSpark
        spark = FakeSpark(systemd_run="cat > /dev/null\n", fail_first=fail_first, down=down)
        self.addCleanup(spark.close)
        work = spark.dir
        log = spark.log
        real_git = subprocess.run(["bash", "-c", "command -v git"], capture_output=True,
                                  text=True).stdout.strip()
        (spark.bin / "git").write_text(
            '#!/bin/bash\nfor a in "$@"; do [ "$a" = push ] && { printf "git %s\\n" "$GIT_SSH_COMMAND" >> "'
            + str(log) + f'"; exit 0; }}; done\nexec {real_git} "$@"\n')
        (spark.bin / "git").chmod(0o755)
        env = spark.env(PLX_SPARK_SSH_CONFIG="/dev/null", SPARK_SKIP_LOGIN_CHECK="1", TMPDIR=str(work))
        env.pop("PLX_MODEL_ACCOUNT_REQUIRED", None)
        env.pop("SPARK_FALLBACK_HOST", None)
        if tries:
            env["SPARK_SSH_TRIES"] = str(tries)
        got = subprocess.run(["bash", str(ROOT / "deploy/spark/spark_run.sh"), "--state", "none",
                              *args, "--", "true"], cwd=ROOT, env=env, capture_output=True,
                             text=True, timeout=120)
        return got, (log.read_text().splitlines() if log.exists() else []), work

    def test_a_spark_missed_twice_is_reached_and_every_later_call_rides_one_connection(self):
        got, lines, work = self.launch("--host", "sb4ec", fail_first=2)
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertEqual(sum(" -N " in f" {l} " for l in lines), 3)
        self.assertIn("reached on try 3", got.stderr)
        later = [l for l in lines if " -N " not in f" {l} "]
        self.assertTrue(later and all("ControlPath=" in l for l in later), later)
        self.assertTrue(any(l.startswith("git ") for l in later))           # the push too
        self.assertFalse([p for p in work.iterdir() if p.name.startswith("plx-ssh.")])   # cleaned
        self.assertTrue(any(l.rstrip().endswith("spark_job.py") for l in later))  # the run: a job

    def test_an_unreached_spark_ends_96_or_runs_on_the_jobs_fallback(self):
        got, lines, _ = self.launch("--host", "sb4ec", down=("sb4ec",), tries=2)
        self.assertEqual(got.returncode, 96, got.stderr)
        self.assertIn("not reached after 2 tries", got.stderr)
        self.assertFalse([l for l in lines if "spark_job.py" in l])
        got, lines, _ = self.launch("--host", "sb4ec", "--fallback-host", "s7d3d",
                                    down=("sb4ec",), tries=2)
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertIn("running on s7d3d", got.stderr)
        run = next(l for l in lines if l.rstrip().endswith("spark_job.py"))
        self.assertIn(" s7d3d ", f" {run} ")
        self.assertIn("on s7d3d exit 0", got.stderr)
        got, _, _ = self.launch("--host", "sb4ec", "--fallback-host", "s7d3d",
                                down=("sb4ec", "s7d3d"), tries=1)
        self.assertEqual(got.returncode, 96, got.stderr)
        got, _, _ = self.launch("--host", "sb4ec", "--fallback-host", "box")
        self.assertEqual(got.returncode, 2)


class ZlibPipe(unittest.TestCase):
    """The transport the box runs ``sqlite3_rsync`` over (``--zpipe``): ssh without -C, one zlib
    stream per direction. 12-17: ssh -C packed source-mirror pages to 0.65 of their size, this
    pipe to 0.14. Checked end to end through a stand-in ssh that runs the far end locally, as
    sshd would (``sh -c`` of the joined words)."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.root)]))
        bin_ = self.root / "bin"
        bin_.mkdir()
        self.fake = bin_ / "ssh"
        self.write_fake("")
        self.env = {**os.environ, "PATH": f"{bin_}:{os.environ.get('PATH', '')}",
                    sync.STATS_ENV: str(self.root / "stats.jsonl")}

    def write_fake(self, through: str) -> None:
        """``through``: a filter the far end's output passes on its way back (a cut link)."""
        tail = f' | {through}' if through else ""
        self.fake.write_text(
            '#!/bin/sh\nwhile [ $# -gt 0 ]; do case "$1" in -F|-o|-e|-p) shift 2;; -*) shift;; '
            '*) break;; esac; done\nshift\n'
            + (f'sh -c "$*"{tail}\n' if through else 'exec sh -c "$*"\n'))
        self.fake.chmod(0o755)

    def pipe(self, *words: str, **kw) -> subprocess.Popen:
        return subprocess.Popen([sys.executable, "-I", str(ROOT / "deploy/spark/spark_state_sync.py"),
                                 "--zpipe", "-e", "none", "s7d3d", *words], env=self.env, **kw)

    def stats(self) -> list[dict]:
        return [json.loads(x) for x in (self.root / "stats.jsonl").read_text().splitlines()]

    def test_bytes_cross_whole_and_packed_and_the_far_exit_code_comes_back(self):
        rows = b"".join(b'{"relation":"public.app_production_task","key":%d,"status":"gone"}\n' % i
                        for i in range(60000)) + os.urandom(200_000)
        p = self.pipe("cat; exit 7", stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        out, _ = p.communicate(rows, timeout=120)
        self.assertEqual(p.returncode, 7)
        self.assertEqual(out, rows)
        st, = self.stats()
        self.assertEqual(st["raw_out"], len(rows))
        self.assertLess(st["wire_out"], len(rows) * 0.3)   # the text packs; the random tail cannot
        self.assertGreater(st["wire_out"], 200_000)

    def test_a_round_trip_protocol_never_waits_on_a_buffer(self):
        # sqlite3_rsync's protocol answers message by message: a pipe that held bytes until a
        # block filled would hang the sync. Each line must come back before the next is sent.
        echo = "python3 -u -c 'import sys\nfor l in sys.stdin: sys.stdout.write(l.upper()); sys.stdout.flush()'"
        p = self.pipe(echo, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
        try:
            for i in range(50):
                p.stdin.write(b"page %d\n" % i)
                p.stdin.flush()
                self.assertEqual(p.stdout.readline(), b"PAGE %d\n" % i)
        finally:
            p.stdin.close()
            p.wait(timeout=30)
        self.assertEqual(p.returncode, 0)

    def test_a_cut_stream_fails_and_an_unknown_ssh_option_is_refused(self):
        self.write_fake("head -c 40")   # the link drops the far end's packed reply part-way
        p = self.pipe("head -c 100000 /dev/zero", stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        out, _ = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 255)
        self.assertLess(len(out), 100000)
        self.assertTrue(self.stats()[0]["failed"])
        got = subprocess.run([sys.executable, "-I", str(ROOT / "deploy/spark/spark_state_sync.py"),
                              "--zpipe", "-L", "1:x:2", "s7d3d", "true"], env=self.env,
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(got.returncode, 255)
        self.assertIn("unknown ssh option", got.stderr)

    def test_a_store_synced_through_the_pipe_is_an_exact_copy(self):
        rsync = next((p for p in (sync.RSYNC_BIN, str(Path.home() / sync.REMOTE_RSYNC_BIN))
                      if os.access(p, os.X_OK)), None)
        if rsync is None:
            self.skipTest("no sqlite3_rsync on this host (deploy/spark/build_sqlite3_rsync.sh)")
        origin, replica = self.root / "o.db", self.root / "r.db"
        c = sqlite3.connect(origin)
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        c.executemany("INSERT INTO t (v) VALUES (?)", [(f"row {i} open",) for i in range(30000)])
        c.commit()
        wrapper = self.root / "zw"
        wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} -I "
                           f"{ROOT / 'deploy/spark/spark_state_sync.py'} --zpipe \"$@\"\n")
        wrapper.chmod(0o755)

        def run():
            return subprocess.run([rsync, str(origin), f"h:{replica}", "--exe", rsync,
                                   "--ssh", str(wrapper), "--wal-only", "-v"], env=self.env,
                                  capture_output=True, text=True, timeout=120)
        self.assertEqual(run().returncode, 0)
        c.execute("UPDATE t SET v = 'row gone' WHERE id % 97 = 0")
        c.commit()
        got = run()
        self.assertEqual(got.returncode, 0, got.stderr)
        r = sqlite3.connect(replica)
        self.assertEqual(list(r.execute("SELECT id, v FROM t ORDER BY id")),
                         list(c.execute("SELECT id, v FROM t ORDER BY id")))
        self.assertEqual(r.execute("PRAGMA integrity_check").fetchone(), ("ok",))
        r.close()
        c.close()
        self.assertTrue(all(s["code"] == 0 and not s["failed"] for s in self.stats()))

    def test_the_box_end_uses_the_pipe_and_the_lan_relay_keeps_plain_ssh(self):
        cmd = sync.relay_command(sync.argparse.Namespace(
            host="sb4ec", via="s7d3d", dest="plx-state-copy", jobs=2, blobs=False,
            text_blobs=True, only=[]))
        self.assertIn("--transport ssh", cmd)
        far = sync._far_source()
        compile(far, "<far end>", "exec")    # stands alone: nothing else from this file
        self.assertNotIn("spark_state_sync", far)
