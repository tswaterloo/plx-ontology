"""Backups on a tiny throwaway database: backup.sh writes a complete set (dump, state
archive, manifest with exact row counts), restore_test.sh restores it into another
throwaway database and finds every count; a tampered dump, a missing or oversized state
store and a failing off-site hook are reported, never passed; rotation keeps 4 daily and
4 weekly sets. The default set dumps the big schemas' DDL only, keeps config modes and never
holds a secret in plain text; the disk guard refuses a run before writing anything."""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from operating.tests import pg_testdb

try:
    import psycopg
    from operating.pg import migrate
except ImportError:  # pragma: no cover
    psycopg = None

ROOT = Path(__file__).resolve().parents[2]
BACKUP = ROOT / "deploy" / "backup"
_spec = importlib.util.spec_from_file_location("plx_backup", BACKUP / "plx_backup.py")
plx_backup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plx_backup)


class BackupRestoreTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not shutil.which("pg_dump") and not Path("/usr/lib/postgresql/17/bin").is_dir():
            raise unittest.SkipTest("no pg_dump")
        # The tools the scripts run: PG_BIN when set, else the packaged 17 (the tool's own
        # default), else the pg_dump on PATH (a host whose Postgres is not the package).
        cls.pg_bin = os.environ.get("PG_BIN") or (
            "/usr/lib/postgresql/17/bin" if Path("/usr/lib/postgresql/17/bin").is_dir()
            else str(Path(shutil.which("pg_dump")).resolve().parent))
        cls.db, cls.dsn = pg_testdb.create_db()
        # The backup tool drops PG* variables and the scripts run in a clean environment:
        # name the server (socket directory and port) in every DSN they get, or a run on a
        # host whose test cluster has its own socket directory reaches the default server.
        server = {k: os.environ[v] for k, v in (("host", "PGHOST"), ("port", "PGPORT"))
                  if os.environ.get(v)}
        cls.dsn = psycopg.conninfo.make_conninfo(cls.dsn, **server)
        cls.admin_dsn = psycopg.conninfo.make_conninfo("dbname=postgres", **server)
        with psycopg.connect(cls.dsn) as conn:
            migrate.migrate(conn, values={"embed_model": "m", "embed_dim": 3})
            for i in range(5):
                conn.execute(
                    "INSERT INTO search.chunks (chunk_id, source_handle, kind, header, body, "
                    "content_sha, audience_key, authority, embedding, embed_model, updated_at)"
                    " VALUES (%s, 'original://x', 'mail', 'h', 'b', %s, 'mail:a@x.com', 2, "
                    "'[1,0,0]', 'm', now())", (f"c{i}", f"{i:064x}"))
            conn.execute("INSERT INTO search.feedback (actor, rating) VALUES ('a', 1)")
            conn.commit()

    @classmethod
    def tearDownClass(cls) -> None:
        pg_testdb.drop_db(cls.db)

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="plx-backup-test-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.state = self.tmp / "state"
        (self.state / "case-runtime").mkdir(parents=True)
        store = sqlite3.connect(self.state / "case-runtime" / "cases.sqlite")
        store.execute("CREATE TABLE cases (id TEXT)")
        store.executemany("INSERT INTO cases VALUES (?)", [("a",), ("b",)])
        store.commit()
        self.addCleanup(store.close)  # held open while backed up: online backup
        (self.state / "label.json").write_text('{"label": "x"}')
        self.config = self.tmp / "config"
        self.config.mkdir(mode=0o700)
        (self.config / "host.json").write_text('{"tenant": "plx"}')
        (self.config / "plx-demo.service").write_text("[Service]\nExecStart=/bin/true\n")
        (self.config / "plx-demo.service").chmod(0o640)
        (self.config / "plx.env").write_text("PLX_X_API_KEY=k3yVALUE\n")
        (self.config / "plx.env").chmod(0o600)
        (self.config / "leak.json").write_text('{"PLX_PG_DSN": "x"}')
        self.env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "HOME": os.environ.get("HOME", "/tmp"),
                    "PLX_PYTHON": sys.executable, "PLX_PG_DSN": self.dsn,
                    "PLX_BACKUP_DIR": str(self.tmp / "backups"),
                    "PLX_STATE_DIR": str(self.state),
                    "PLX_BACKUP_STATE_FILES": "case-runtime/cases.sqlite,label.json",
                    "PLX_BACKUP_EXTRA_FILES": "", "PLX_BACKUP_CONFIG_PATHS": str(self.config),
                    "PLX_BACKUP_PG_SCHEMA_ONLY": "", "PLX_BACKUP_MIN_FREE_GB": "0",
                    "PLX_RESTORE_ADMIN_DSN": self.admin_dsn, "PG_BIN": self.pg_bin}

    def migrations(self) -> int:
        with psycopg.connect(self.dsn) as conn:
            return conn.execute("SELECT count(*) FROM plx_meta.migrations").fetchone()[0]

    def run_script(self, name: str, **env: str) -> tuple[int, dict]:
        if name == "backup.sh" and "PLX_BACKUP_DIR" not in env and getattr(self, "used", False):
            # One set per second per directory: a fresh directory per extra run.
            env["PLX_BACKUP_DIR"] = tempfile.mkdtemp(dir=self.tmp)
        self.used = True
        result = subprocess.run([str(BACKUP / name)], env={**self.env, **env},
                                capture_output=True, text=True, timeout=120)
        self.assertNotIn(self.dsn, result.stdout + result.stderr)
        return result.returncode, json.loads(result.stdout)

    def test_v1_dump_and_state_restore_without_config(self) -> None:
        code, out = self.run_script("backup.sh")
        self.assertEqual(code, 0, out)
        daily = self.tmp / "backups" / "daily"
        path = next(daily.glob("manifest-*.json"))
        body = json.loads(path.read_text())
        stamp = body["stamp"]
        legacy = {k: body[k] for k in ("stamp", "table_counts", "state_files", "state_problems")}
        legacy["format"] = "plx-backup/v1"
        legacy["files"] = {name: body["files"][name] for name in
                           (f"plx-{stamp}.dump", f"state-{stamp}.tar.gz")}
        path.write_text(json.dumps(legacy))
        self.assertTrue(plx_backup._healthy(daily, stamp))
        code, out = self.run_script("restore_test.sh")
        self.assertEqual((code, out["problems"]), (0, []), out)
        legacy["files"].pop(f"state-{stamp}.tar.gz")
        path.write_text(json.dumps(legacy))
        self.assertFalse(plx_backup._healthy(daily, stamp))

    def test_backup_then_restore_test_round_trip(self) -> None:
        code, out = self.run_script("backup.sh")
        self.assertEqual(code, 0, out)
        self.assertEqual((out["state_files"], out["state_problems"], out["offsite"]),
                         (2, [], "not_configured"))
        self.assertTrue(out["weekly_promoted"])
        daily = self.tmp / "backups" / "daily"
        manifest = json.loads(next(daily.glob("manifest-*.json")).read_text())
        self.assertEqual(manifest["table_counts"]["search.chunks"], 5)
        self.assertEqual(manifest["table_counts"]["search.feedback"], 1)
        self.assertEqual(manifest["table_counts"]["plx_meta.migrations"], self.migrations())
        for path in daily.iterdir():
            self.assertEqual(path.stat().st_mode & 0o077, 0, path.name)
        code, out = self.run_script("restore_test.sh")
        self.assertEqual(code, 0, out)
        self.assertEqual((out["problems"], out["rows"], out["state_files"]),
                         ([], sum(manifest["table_counts"].values()), 2))
        # The throwaway restore database is gone.
        with psycopg.connect(pg_testdb.ADMIN_DSN) as admin:
            left = admin.execute("SELECT datname FROM pg_database WHERE datname LIKE "
                                 "'plx_restore_test_%'").fetchall()
        self.assertEqual(left, [])
        # A tampered dump is caught.
        dump = next(daily.glob("plx-*.dump"))
        with dump.open("ab") as handle:
            handle.write(b"\0")
        code, out = self.run_script("restore_test.sh")
        self.assertEqual(code, 1)
        self.assertIn(f"digest_mismatch:{dump.name}", out["problems"])

    def test_newer_failed_attempts_never_displace_the_restorable_set(self) -> None:
        """12-14: three attempts failed on a pg_dump DDL race and each left a set with no dump,
        newer than the good one; the restore test restored the newest (tables 0) and failed.
        It restores the newest set holding a whole dump, names every set it passed over, and
        holds that set to the age bound."""
        code, out = self.run_script("backup.sh")
        self.assertEqual(code, 0, out)
        good = out["stamp"]
        daily = self.tmp / "backups" / "daily"
        made = plx_backup._stamp_time(good)
        for n in (1, 10):
            with self.subTest(failed_attempts=n):
                failed = [(made + dt.timedelta(minutes=10 * (i + 1))).strftime("%Y%m%dT%H%M%SZ")
                          for i in range(n)]
                for stamp in failed:
                    state = daily / f"state-{stamp}.tar.gz"
                    shutil.copyfile(daily / f"state-{good}.tar.gz", state)
                    (daily / f"manifest-{stamp}.json").write_text(json.dumps({
                        "format": "plx-backup/v2", "stamp": stamp, "table_counts": {},
                        "pg_problem": "ddl_race: relation vanished", "state_problems": [],
                        "state_files": {}, "files": {state.name: {
                            "bytes": state.stat().st_size, "sha256": plx_backup._sha256(state)}}}))
                code, out = self.run_script("restore_test.sh")
                self.assertEqual((code, out["stamp"], out["problems"]), (0, good, []), out)
                self.assertGreater(out["tables"], 0)
                self.assertEqual([s["stamp"] for s in out["skipped_newer"]],
                                 sorted(failed, reverse=True))
                for s in out["skipped_newer"]:
                    self.assertEqual(s["why"][0], "no_dump: ddl_race: relation vanished", s)
                record = json.loads((self.tmp / "backups" / "restore-test.json").read_text())
                self.assertEqual((record["ok"], record["stamp"], record["skipped_newer"]),
                                 (True, good, sorted(failed, reverse=True)))
                for stamp in failed:
                    for path in plx_backup._set_files(daily, stamp):
                        path.unlink(missing_ok=True)
        # the bound holds the tested set, not the newest attempt: a run of failed nights fails
        (daily / f"manifest-{(made + dt.timedelta(hours=1)).strftime('%Y%m%dT%H%M%SZ')}.json"
         ).write_text(json.dumps({"format": "plx-backup/v2", "pg_problem": "x", "files": {}}))
        code, out = self.run_script("restore_test.sh", PLX_BACKUP_MAX_AGE_HOURS="0")
        self.assertEqual((code, out["stamp"]), (1, good), out)
        self.assertTrue(any(p.startswith("set_too_old:") for p in out["problems"]), out)
        self.assertEqual(out["skipped_newer"][0]["why"], ["invalid_backup_manifest"])

    def test_sealed_set_holds_no_plaintext_and_restores_whole(self) -> None:
        """PLX_BACKUP_ENCRYPT=on: dump, state and config archives are sealed for the backup
        recipient (nothing of the rows, the state store or the config readable in the set's
        bytes), the restore test opens them (dump into the throwaway database, every count
        equal) and a sealed file that was cut, relabelled or opened without the recipient is
        a failed restore, never a pass."""
        from operating.crypto import filestream
        with mock.patch.dict(os.environ, {"PLX_CRYPTO_LOCAL_DEV": "1"}):
            recipient = filestream.dev_keygen(self.tmp / "keys")
        sealed_env = {"PLX_BACKUP_ENCRYPT": "on", "PLX_BACKUP_RECIPIENT": str(recipient),
                      "PLX_CRYPTO_LOCAL_DEV": "1", "PLX_BACKUP_PLAIN_STAGE": str(self.tmp)}
        code, out = self.run_script("backup.sh", **sealed_env)
        self.assertEqual(code, 0, out)
        daily = self.tmp / "backups" / "daily"
        manifest_path = next(daily.glob("manifest-*.json"))
        manifest = json.loads(manifest_path.read_text())
        stamp = manifest["stamp"]
        parts = [f"plx-{stamp}.dump", f"state-{stamp}.tar.gz", f"config-{stamp}.tar.gz"]
        self.assertEqual(sorted(manifest["sealed"]), sorted(parts))
        self.assertEqual(sorted(out["sealed"]), sorted(parts))
        for name in parts:
            data = (daily / name).read_bytes()
            self.assertTrue(data.startswith(b"PLXF"), name)
            for needle in (b"mail:a@x.com", b"original://x", b'"tenant": "plx"', b"plx-demo"):
                self.assertNotIn(needle, data, name)
        self.assertEqual(list(daily.glob("*.sealing")) + list(self.tmp.glob("plx-state-*")), [])
        code, back = self.run_script("restore_test.sh", **sealed_env)
        self.assertEqual(code, 0, back)
        self.assertEqual((back["problems"], back["rows"], back["state_files"], back["sealed"]),
                         ([], sum(manifest["table_counts"].values()), 2, sorted(parts)))
        self.assertGreater(back["config_files"], 0)
        # a sealed set without its recipient is a failed restore test, not a skipped check
        no_key = {k: v for k, v in sealed_env.items() if k != "PLX_BACKUP_RECIPIENT"}
        code, back = self.run_script("restore_test.sh", **no_key)
        self.assertEqual((code, back["problems"]), (1, ["sealed_no_recipient"]))
        # the dump cut at a chunk edge, its manifest digest made to agree: the sealed file
        # does not open whole, so the restore fails
        dump = daily / parts[0]
        blob = dump.read_bytes()
        dump.write_bytes(blob[:len(blob) - 17])
        files = manifest["files"]
        files[parts[0]]["sha256"] = plx_backup._sha256(dump)
        manifest_path.write_text(json.dumps(manifest))
        code, back = self.run_script("restore_test.sh", **sealed_env)
        self.assertEqual(code, 1, back)
        self.assertTrue(any(p.startswith(f"sealed_open_failed:{parts[0]}")
                            for p in back["problems"]), back)
        # the state archive swapped for the config archive (both sealed, digests made to
        # agree): the label check refuses the stranger
        dump.write_bytes(blob)
        files[parts[0]]["sha256"] = plx_backup._sha256(dump)
        state, config = daily / parts[1], daily / parts[2]
        state.write_bytes(config.read_bytes())
        files[parts[1]]["sha256"] = plx_backup._sha256(state)
        manifest_path.write_text(json.dumps(manifest))
        code, back = self.run_script("restore_test.sh", **sealed_env)
        self.assertEqual(code, 1, back)
        self.assertTrue(any(p.startswith(f"sealed_open_failed:{parts[1]}")
                            for p in back["problems"]), back)

    def test_the_seal_switch_fails_closed(self) -> None:
        """An unknown switch value, or on without a usable recipient: the run fails before
        writing anything (never a plain set while sealing was asked)."""
        for env in ({"PLX_BACKUP_ENCRYPT": "yes"}, {"PLX_BACKUP_ENCRYPT": "on"},
                    {"PLX_BACKUP_ENCRYPT": "on", "PLX_BACKUP_RECIPIENT": str(self.tmp / "none")}):
            target = tempfile.mkdtemp(dir=self.tmp)
            code, out = self.run_script("backup.sh", PLX_BACKUP_DIR=target, **env)
            self.assertEqual(code, 1, (env, out))
            self.assertEqual(list(Path(target).rglob("*-*.*")), [], env)

    def test_made_stores_are_kept_whole_and_come_back_from_a_restore(self) -> None:
        # what people and Ask make (12-15: none was in the set): every file of each store,
        # the shared-items SQLite store online while held open, and a restore returns each
        # store with the same count; a store this run cannot read is said, never skipped
        (self.state / "instruct" / "files").mkdir(parents=True)
        (self.state / "instruct" / "files" / "f_1").write_bytes(b"made")
        (self.state / "instruct" / "uploads.jsonl").write_text('{"file_id": "f_1"}\n')
        (self.state / "assist-docs" / "doc_1").mkdir(parents=True)
        (self.state / "assist-docs" / "doc_1" / "Batch card.docx").write_bytes(b"PK")
        (self.state / "shared-items").mkdir()
        shared = sqlite3.connect(self.state / "shared-items" / "shared.sqlite")
        shared.execute("PRAGMA journal_mode=WAL")
        shared.execute("CREATE TABLE items (id TEXT)")
        shared.execute("INSERT INTO items VALUES ('i1')")
        shared.commit()
        self.addCleanup(shared.close)
        code, out = self.run_script("backup.sh")
        self.assertEqual((code, out["state_problems"]), (0, []), out)
        self.assertEqual(out["made_stores"],
                         {"instruct": 2, "assist-docs": 1, "shared-items": 1})
        code, out = self.run_script("restore_test.sh")
        self.assertEqual((code, out["problems"]), (0, []), out)
        self.assertEqual(out["made_stores"],
                         {"instruct": 2, "assist-docs": 1, "shared-items": 1})
        # a restore that brings back fewer files than the backup read fails
        daily = self.tmp / "backups" / "daily"
        path = next(daily.glob("manifest-*.json"))
        body = json.loads(path.read_text())
        body["made_stores"]["assist-docs"]["files"] = 2
        path.write_text(json.dumps(body))
        code, out = self.run_script("restore_test.sh")
        self.assertEqual(code, 1)
        self.assertIn("made_store_count:assist-docs:2!=1", out["problems"])
        if os.geteuid() != 0:   # root reads any file
            (self.state / "instruct" / "files").chmod(0o300)
            self.addCleanup((self.state / "instruct" / "files").chmod, 0o700)
            code, out = self.run_script("backup.sh")
            self.assertEqual(code, 3)
            self.assertEqual(out["state_problems"], ["state_unreadable:instruct:PermissionError"])

    def test_missing_or_large_store_and_failing_hook_are_reported(self) -> None:
        code, out = self.run_script(
            "backup.sh", PLX_BACKUP_STATE_FILES="case-runtime/cases.sqlite,gone.sqlite,../x")
        self.assertEqual(code, 3)
        self.assertEqual(out["state_problems"], ["state_missing:gone.sqlite",
                                                 "state_path_invalid:../x"])
        code, out = self.run_script("backup.sh", PLX_BACKUP_STATE_MAX_MB="0")
        self.assertEqual(code, 3)
        self.assertEqual(len(out["state_problems"]), 2)
        self.assertTrue(all(p.startswith("state_too_large:") for p in out["state_problems"]))
        hook = self.tmp / "hook.sh"
        seen = self.tmp / "hook-args"
        hook.write_text(f'#!/bin/sh\necho "$@" > {seen}\nexit 9\n')
        hook.chmod(0o700)
        code, out = self.run_script("backup.sh", PLX_BACKUP_OFFSITE_HOOK=str(hook))
        self.assertEqual((code, out["offsite"]), (4, "failed:9"))
        args = seen.read_text().split()
        self.assertEqual([Path(a).name.split("-")[0] for a in args],
                         ["plx", "state", "config", "manifest"])
        self.assertTrue(all(Path(a).is_file() for a in args))  # the local set is kept
        # no database: the state and config are still kept, the run fails (6)
        code, out = self.run_script("backup.sh", PLX_PG_DSN=psycopg.conninfo.make_conninfo(
            self.dsn, dbname="plx_test_a_absent_db"))
        self.assertEqual((code, out["pg_problem"], out["state_files"]),
                         (6, "OperationalError", 2))

    def test_the_dsn_never_reaches_a_command_line(self) -> None:
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        log = self.tmp / "argv.log"
        real = Path(self.pg_bin)
        for tool in ("pg_dump", "pg_restore"):
            wrapper = bin_dir / tool
            wrapper.write_text(f'#!/bin/sh\necho "{tool} $*" >> {log}\n'
                               f'[ -n "$PGPASSWORD" ] && echo "{tool} password-in-env" >> {log}\n'
                               f'exec {real / tool} "$@"\n')
            wrapper.chmod(0o700)
        secret = "s3cretX9"
        dsn = f"{self.dsn} password={secret}"
        code, out = self.run_script("backup.sh", PLX_PG_DSN=dsn, PG_BIN=str(bin_dir))
        self.assertEqual(code, 0, out)
        code, out = self.run_script("restore_test.sh", PG_BIN=str(bin_dir),
                                    PLX_RESTORE_ADMIN_DSN=f"{self.admin_dsn} password={secret}",
                                    PLX_BACKUP_DIR=self.env["PLX_BACKUP_DIR"])
        self.assertEqual((code, out["problems"]), (0, []))
        lines = log.read_text().splitlines()
        self.assertIn("pg_dump password-in-env", lines)
        self.assertIn("pg_restore password-in-env", lines)
        self.assertTrue(any(l.startswith("pg_restore ") and "-d plx_restore_test_" in l
                            for l in lines))
        self.assertFalse([l for l in lines if secret in l or "dbname" in l])
        self.assertNotIn(secret, json.dumps(out))
        with self.assertRaisesRegex(ValueError, "dsn_keyword_unsupported"):
            plx_backup._pg_env("dbname=x keepalives=1")

    def test_default_set_schema_only_config_without_secrets_and_disk_guard(self) -> None:
        code, out = self.run_script("backup.sh", PLX_BACKUP_DIR=str(self.tmp / "d"),
                                    PLX_BACKUP_MIN_FREE_GB="1e9")
        self.assertEqual((code, out["error"]), (5, "disk_guard"))
        self.assertEqual(list((self.tmp / "d" / "daily").iterdir()), [])
        env = dict(self.env)
        del env["PLX_BACKUP_PG_SCHEMA_ONLY"]   # the default: search and ontology DDL only
        self.env = env
        code, out = self.run_script("backup.sh", PLX_BACKUP_DIR=str(self.tmp / "backups"))
        self.assertEqual((code, out["config_files"], out["config_secret_files"],
                          out["config_secrets"]), (0, 2, 2, "omitted"), out)   # env and unfamiliar json are withheld; units and host.json are plain
        daily = self.tmp / "backups" / "daily"
        manifest = json.loads(next(daily.glob("manifest-*.json")).read_text())
        self.assertIsNone(manifest["table_counts"]["search.chunks"])
        self.assertEqual(manifest["table_counts"]["plx_meta.migrations"], self.migrations())
        config = next(daily.glob("config-*.tar.gz"))
        raw = subprocess.run(["tar", "-xzOf", str(config)], capture_output=True).stdout
        self.assertNotIn(b"k3yVALUE", raw)
        self.assertNotIn(b"k3yVALUE", json.dumps(manifest).encode())
        import tarfile
        with tarfile.open(config) as tar:
            member = tar.getmember(str(self.config / "plx-demo.service").lstrip("/"))
        self.assertEqual(member.mode & 0o777, 0o640)
        code, out = self.run_script("restore_test.sh")
        self.assertEqual((code, out["problems"], out["config_files"]), (0, [], 2), out)

    def test_a_dropin_and_the_policy_files_are_in_the_restorable_archive(self) -> None:
        dropin = self.config / "plx-demo.service.d"
        dropin.mkdir()
        (dropin / "zz-mem.conf").write_text("[Service]\nMemoryMax=8G\n")
        (self.config / "employee_policy.json").write_text('{"p": 1}')
        code, out = self.run_script("backup.sh", PLX_BACKUP_DIR=str(self.tmp / "backups"))
        self.assertEqual((code, out["restore_files_missing"]), (0, []), out)
        config = next((self.tmp / "backups" / "daily").glob("config-*.tar.gz"))
        import tarfile
        with tarfile.open(config) as tar:
            names = {Path(m.name).name for m in tar.getmembers() if m.isfile()}
        self.assertTrue({"zz-mem.conf", "host.json", "employee_policy.json"} <= names, names)
        code, out = self.run_script("restore_test.sh")
        self.assertEqual((code, out["problems"]), (0, []), out)

    def test_the_backup_fails_when_a_restore_needed_file_is_left_out(self) -> None:
        dropin = self.config / "plx-demo.service.d"
        dropin.mkdir()
        (dropin / "zz-pg.conf").write_text("[Service]\nEnvironment=PLX_PG_DSN=postgresql://u:pw@h/x\n")
        code, out = self.run_script("backup.sh", PLX_BACKUP_DIR=str(self.tmp / "backups"))
        self.assertEqual(code, 7, out)
        self.assertEqual([Path(p).name for p in out["restore_files_missing"]], ["zz-pg.conf"])
        code, restored = self.run_script("restore_test.sh")
        self.assertEqual(code, 1)
        self.assertIn("restore_files_missing", restored["problems"])
        self.assertNotIn("zz-pg.conf", json.dumps(restored))

    def test_rotation_keeps_four_daily_and_four_weekly(self) -> None:
        root = self.tmp / "rot"
        daily = root / "daily"
        daily.mkdir(parents=True)
        start = dt.datetime(2026, 9, 1, 2, 30, tzinfo=dt.timezone.utc)
        promoted = []
        for day in range(40):
            stamp = (start + dt.timedelta(days=day)).strftime("%Y%m%dT%H%M%SZ")
            for path in plx_backup._set_files(daily, stamp):
                path.write_text(stamp)
            if plx_backup.rotate(root, stamp)["weekly_promoted"]:
                promoted.append(day)
        self.assertEqual(promoted, [0, 7, 14, 21, 28, 35])
        self.assertEqual(len(plx_backup._sets(daily)), 4)
        self.assertEqual(plx_backup._sets(daily)[0], "20261007T023000Z")
        weekly = plx_backup._sets(root / "weekly")
        self.assertEqual(weekly, ["20260915T023000Z", "20260922T023000Z",
                                  "20260929T023000Z", "20261006T023000Z"])
        per_set = len(plx_backup._set_files(daily, "x"))
        self.assertEqual(len(os.listdir(daily)), 4 * per_set)
        self.assertEqual(len(os.listdir(root / "weekly")), 4 * per_set)
        # An interrupted older set (no manifest) is cleared on the next run.
        (daily / "plx-20261001T000000Z.dump").write_text("partial")
        plx_backup.rotate(root, "20261010T023000Z")
        self.assertFalse((daily / "plx-20261001T000000Z.dump").exists())


class HealthTest(unittest.TestCase):
    """OPS-001/008: a set the backup could not take whole fails the restore test, and the
    newest healthy set is never rotated or capped away behind failed ones."""

    def set(self, directory: Path, stamp: str, *, state_only: bool = False, **manifest) -> None:
        import tarfile
        directory.mkdir(parents=True, exist_ok=True)
        state = directory / f"state-{stamp}.tar.gz"
        with tarfile.open(state, "w:gz"):
            pass
        body = {"format": "plx-backup/v2", "stamp": stamp, "table_counts": {},
                "pg_problem": None, "state_files": {}, "state_problems": [],
                "files": {state.name: {"bytes": state.stat().st_size,
                                       "sha256": plx_backup._sha256(state)}}, **manifest}
        if not state_only:
            for name in (f"plx-{stamp}.dump", f"config-{stamp}.tar.gz"):
                member = directory / name
                member.write_bytes(b"fixture")
                body["files"][name] = {"bytes": member.stat().st_size,
                                       "sha256": plx_backup._sha256(member)}
        (directory / f"manifest-{stamp}.json").write_text(json.dumps(body))

    def test_damaged_latest_backup_cannot_displace_the_last_intact_set(self) -> None:
        first, last = "20260901T023000Z", "20260902T023000Z"
        for issue in ("missing", "short", "symlink", "no_state", "no_dump", "no_config",
                      "files_list", "metadata_list", "bad_hash", "bad_bytes", "unsafe", "stamp"):
            with self.subTest(issue=issue), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                daily = root / "daily"
                for stamp in (first, last):
                    self.set(daily, stamp)
                path = daily / f"manifest-{last}.json"
                body = json.loads(path.read_text())
                dump = daily / f"plx-{last}.dump"
                files = body["files"]
                if issue == "missing":
                    dump.unlink()
                elif issue == "short":
                    dump.write_bytes(b"f")
                elif issue == "symlink":
                    dump.unlink()
                    dump.symlink_to(daily / f"plx-{first}.dump")
                elif issue == "no_dump":
                    files.pop(dump.name)
                elif issue == "no_state":
                    files.pop(f"state-{last}.tar.gz")
                elif issue == "no_config":
                    files.pop(f"config-{last}.tar.gz")
                elif issue == "files_list":
                    body["files"] = [1]
                elif issue == "metadata_list":
                    files[dump.name] = [1]
                elif issue == "bad_hash":
                    files[dump.name]["sha256"] = "not a digest"
                elif issue == "bad_bytes":
                    files[dump.name]["bytes"] = True
                elif issue == "unsafe":
                    files["../escape"] = files[dump.name]
                else:
                    body["stamp"] = first
                path.write_text(json.dumps(body))
                self.assertFalse(plx_backup._healthy(daily, last))
                self.assertTrue(plx_backup._healthy(daily, first))
                with mock.patch.dict(os.environ, {"PLX_BACKUP_MAX_GB": "0"}):
                    plx_backup.rotate(root, last, keep_daily=1)
                self.assertEqual(plx_backup._sets(daily), [first, last])

    def test_invalid_version_or_missing_encrypted_component_cannot_be_whole(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            daily = Path(tmp)
            stamp = "20260901T023000Z"
            for extra in ({"format": None}, {"format": "other"}, {"format": []},
                          {"config": {"secrets": "encrypted"}},
                          {"config": {"root_staged": ["fixture"]}}):
                with self.subTest(extra=extra):
                    self.set(daily, stamp, **extra)
                    self.assertFalse(plx_backup._healthy(daily, stamp))

    def test_recent_intact_dump_and_state_survive_lost_config_then_lost_dump(self) -> None:
        first, middle, last = (f"2026090{i}T023000Z" for i in (1, 2, 3))
        for missing in (True, False):
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                daily = root / "daily"
                self.set(daily, first)
                self.set(daily, middle)
                self.set(daily, last, pg_problem="no_dump")
                config = daily / f"config-{middle}.tar.gz"
                if missing:
                    config.unlink()
                else:
                    config.write_bytes(b"x")
                self.assertFalse(plx_backup._healthy(daily, middle))
                self.assertTrue(plx_backup._healthy(daily, middle, allow_partial_config=True))
                with mock.patch.dict(os.environ, {"PLX_BACKUP_MAX_GB": "0"}):
                    plx_backup.rotate(root, last, keep_daily=1)
                self.assertEqual(plx_backup._sets(daily), [first, middle, last])

    def test_required_config_missing_preserves_last_whole_set_under_both_limits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            daily = root / "daily"
            first, second, third = (f"2026090{i}T023000Z" for i in (1, 2, 3))
            self.set(daily, first, config={"restore_files_missing": []})
            for stamp in (second, third):
                self.set(daily, stamp, config={"restore_files_missing": ["required.conf"]})
                plx_backup.rotate(root, stamp, keep_daily=1)
                self.assertEqual(plx_backup._sets(daily), [first, stamp])
            with mock.patch.dict(os.environ, {"PLX_BACKUP_MAX_GB": "0"}):
                plx_backup.rotate(root, third, keep_daily=1)
            self.assertEqual(plx_backup._sets(daily), [first, third])

    def test_mixed_failures_keep_both_recent_dump_and_last_whole_weekly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            daily = root / "daily"
            first, second, third = (f"2026090{i}T023000Z" for i in (1, 2, 3))
            self.set(daily, second, config={"restore_files_missing": ["required.conf"]})
            self.set(daily, third, pg_problem="no_dump")
            plx_backup.rotate(root, third, keep_daily=1)
            self.assertEqual(plx_backup._sets(daily), [second, third])
            self.set(root / "weekly", first)
            plx_backup._cap(root, third, cap=0)
            self.assertEqual(plx_backup._sets(daily), [second, third])
            self.assertIn(first, plx_backup._sets(root / "weekly"))

    def test_malformed_config_fails_restore_and_cannot_replace_a_healthy_set(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stamp = "20260901T023000Z"
            for config in ("invalid", {"restore_files_missing": None}):
                with self.subTest(config=config), mock.patch.dict(os.environ, {"PLX_BACKUP_DIR": tmp}):
                    self.set(root / "daily", stamp, state_only=True, config=config)
                    self.assertFalse(plx_backup._healthy(root / "daily", stamp))
                    code, out = plx_backup.restore_test()
                    self.assertEqual(code, 1)
                    self.assertIn("restore_config_invalid", out["problems"])

    def test_a_set_missing_state_files_fails_and_the_last_healthy_set_stays(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            start = dt.datetime(2026, 9, 1, 2, 30, tzinfo=dt.timezone.utc)
            stamps = [(start + dt.timedelta(days=d)).strftime("%Y%m%dT%H%M%SZ")
                      for d in range(12)]
            self.set(root / "daily", stamps[0])                 # the one healthy set
            for stamp in stamps[1:]:
                self.set(root / "daily", stamp, state_only=True, state_problems=["state_missing:x.sqlite"])
                plx_backup.rotate(root, stamp, keep_daily=7)
            self.assertEqual(plx_backup._sets(root / "daily"), [stamps[0]] + stamps[-7:])
            # no real restore of the fixture's fake dump: a full disk skips it (a named problem)
            admin = mock.MagicMock()
            admin.__enter__.return_value = admin
            admin.execute.return_value = mock.Mock(fetchall=lambda: [])
            with mock.patch.dict(os.environ, {"PLX_BACKUP_DIR": str(root)}), \
                    mock.patch.object(plx_backup.shutil, "disk_usage",
                                      return_value=mock.Mock(free=1)), \
                    mock.patch.object(plx_backup.psycopg, "connect", return_value=admin):
                code, out = plx_backup.restore_test()
            self.assertTrue(any(p.startswith("restore_skipped:disk_guard") for p in out["problems"]))
            # the newer sets hold no dump: the test restores the healthy one (and fails it
            # for its age) and names every set it passed over, with what each could not take
            self.assertEqual(code, 1)
            self.assertEqual(out["stamp"], stamps[0])
            self.assertTrue(any(p.startswith("set_too_old:") for p in out["problems"]), out)
            self.assertEqual([s["stamp"] for s in out["skipped_newer"]], stamps[-7:][::-1])
            for s in out["skipped_newer"]:
                self.assertIn("state_missing:x.sqlite", s["why"])
            # over the byte cap: the newest and the last healthy set stay
            with mock.patch.dict(os.environ, {"PLX_BACKUP_MAX_GB": "0"}):
                plx_backup.rotate(root, stamps[-1], keep_daily=7)
            self.assertEqual(plx_backup._sets(root / "daily"), [stamps[0], stamps[-1]])


class ExtraFilesTest(unittest.TestCase):
    """The app's data dir is kept whole: a directory stands for its files (no WAL or SHM
    sidecars), ``~`` and the XDG fallback expand, a relative path is never archived."""

    def test_a_directory_and_the_xdg_fallback_expand_to_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp, "state", "plx-workbench-app")
            (app / "sub").mkdir(parents=True)
            for name in ("feedback.jsonl", "known-readers.json", "sub/x.sqlite",
                         "sub/x.sqlite-wal"):
                (app / name).write_text("made-up")
            old = os.environ.get("XDG_STATE_HOME")
            os.environ["XDG_STATE_HOME"] = str(Path(tmp, "state"))
            try:
                found = plx_backup._extra_files(list(plx_backup.EXTRA_FILES) + ["relative/x"])
            finally:
                if old is None:
                    os.environ.pop("XDG_STATE_HOME")
                else:
                    os.environ["XDG_STATE_HOME"] = old
            self.assertEqual([p.relative_to(app).as_posix() for p in found],
                             ["feedback.jsonl", "known-readers.json", "sub/x.sqlite"])

    def test_the_ai_watcher_store_is_a_required_state_file(self) -> None:
        self.assertIn("ai-watcher/watcher.sqlite", plx_backup.STATE_FILES)


class GuardAndAgeTest(unittest.TestCase):
    """No database needed: the disk guard follows the set's size, the restore test fails a
    set that stopped being taken, and the small stores the app writes are in every set."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="plx-backup-guard-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.stamp = "20261106T054914Z"
        daily = self.tmp / "daily"
        daily.mkdir()
        import tarfile
        with tarfile.open(daily / f"state-{self.stamp}.tar.gz", "w:gz"):
            pass
        (daily / f"plx-{self.stamp}.dump").write_bytes(b"x" * 7_000_000)
        # A skipped dump still publishes the state member with its size and hash.
        state = daily / f"state-{self.stamp}.tar.gz"
        (daily / f"manifest-{self.stamp}.json").write_text(json.dumps(
            {"files": {state.name: {"bytes": state.stat().st_size, "sha256": plx_backup._sha256(state)}},
             "state_files": {}, "table_counts": {}, "pg_problem": "skipped"}))
        old = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(old)))
        os.environ["PLX_BACKUP_DIR"] = str(self.tmp)
        for name in ("PLX_BACKUP_MIN_FREE_GB", "PLX_BACKUP_MAX_AGE_HOURS"):
            os.environ.pop(name, None)

    def test_the_disk_guard_needs_twice_the_set_plus_ten_gb_not_a_fixed_200(self) -> None:
        from unittest import mock
        size = sum(f.stat().st_size for f in (self.tmp / "daily").iterdir())
        for free, refused in ((84_000_000_000, False), (2 * size + 10_000_000_000, False),
                              (2 * size + 10_000_000_000 - 1, True), (5_000_000_000, True)):
            usage = mock.Mock(free=free)
            with mock.patch.object(plx_backup.shutil, "disk_usage", return_value=usage):
                out = plx_backup.disk_guard(self.tmp)
            self.assertEqual(out is not None, refused, free)
            if refused:
                self.assertEqual((out["error"], out["min_free_bytes"]),
                                 ("disk_guard", 2 * size + 10_000_000_000))

    def test_a_killed_run_s_restore_database_is_dropped_by_the_next_run(self) -> None:
        """A throwaway restore whose run is gone (no process, or its id now another
        program's) is dropped before the next run's disk guard; a running one is kept."""
        import psycopg
        from psycopg import sql
        holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)",
                                   "plx_backup"])
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        names = [f"plx_restore_test_{pid}" for pid in (9999999, 1, holder.pid)]

        def _drop(name: str) -> None:
            with psycopg.connect(pg_testdb.ADMIN_DSN, autocommit=True) as admin:
                admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)")
                              .format(sql.Identifier(name)))
        with psycopg.connect(pg_testdb.ADMIN_DSN, autocommit=True) as admin:
            for name in names:
                admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
                self.addCleanup(lambda n=name: _drop(n))
            dropped = plx_backup.drop_stale_restores(admin)
            left = {r[0] for r in admin.execute(
                "SELECT datname FROM pg_database WHERE datname = ANY(%s)", (names,))}
        self.assertEqual(set(dropped) & set(names), set(names[:2]))
        self.assertEqual(left, {names[2]})

    def test_the_restore_guard_counts_what_the_restore_writes_not_just_the_dump(self) -> None:
        # 11-20: a 4 GB dump restored ~87 GB; 81 GB free passed the dump-only guard
        from unittest import mock
        dump = self.tmp / "daily" / f"plx-{self.stamp}.dump"
        live = 87_000_000_000
        for free, refused in ((81_000_000_000, True), (live + 40_000_000_000 - 1, True),
                              (live + 40_000_000_000, False)):
            with mock.patch.object(plx_backup.shutil, "disk_usage",
                                   return_value=mock.Mock(free=free)):
                out = plx_backup.restore_disk_guard(dump, live_bytes=live)
            self.assertEqual(out is not None, refused, free)
        with mock.patch.object(plx_backup.psycopg, "connect", side_effect=OSError("down")):
            self.assertIsNone(plx_backup.restored_bytes_estimate())

    def test_the_restore_guard_needs_the_dump_plus_40_gb_and_skips_with_a_problem(self) -> None:
        from unittest import mock
        dump = self.tmp / "daily" / f"plx-{self.stamp}.dump"
        size = dump.stat().st_size
        for free, refused in ((size + 40_000_000_000, False), (size + 40_000_000_000 - 1, True),
                              (13_000_000_000, True)):
            with mock.patch.object(plx_backup.shutil, "disk_usage",
                                   return_value=mock.Mock(free=free)):
                out = plx_backup.restore_disk_guard(dump)
            self.assertEqual(out is not None, refused, free)
        # a too-full disk: the throwaway database is never created, and the run is a failure
        # (the only statement is the look for a killed run's leftover, which frees space)
        manifest = self.tmp / "daily" / f"manifest-{self.stamp}.json"
        state = self.tmp / "daily" / f"state-{self.stamp}.tar.gz"
        files = {f.name: {"bytes": f.stat().st_size, "sha256": plx_backup._sha256(f)}
                 for f in (dump, state)}
        manifest.write_text(json.dumps({"files": files, "state_files": {}, "table_counts": {}}))
        statements: list[str] = []
        admin = mock.MagicMock()
        admin.__enter__.return_value = admin
        admin.execute.side_effect = lambda q, *a: (statements.append(str(q)),
                                                   mock.Mock(fetchall=lambda: []))[1]
        with mock.patch.object(plx_backup.shutil, "disk_usage",
                               return_value=mock.Mock(free=13_000_000_000)), \
                mock.patch.object(plx_backup.psycopg, "connect", return_value=admin):
            code, out = plx_backup.restore_test(now=plx_backup._stamp_time(self.stamp))
        self.assertEqual(len(statements), 1, statements)
        self.assertIn("SELECT datname FROM pg_database", statements[0])
        self.assertEqual(code, 1)
        self.assertTrue(any(p.startswith("restore_skipped:disk_guard") for p in out["problems"]), out)

    def test_invalid_manifest_never_starts_the_restore(self) -> None:
        from unittest import mock
        manifest = self.tmp / "daily" / f"manifest-{self.stamp}.json"
        dump = self.tmp / "daily" / f"plx-{self.stamp}.dump"
        for files in ({}, {dump.name: {"sha256": plx_backup._sha256(dump)}}):
            with self.subTest(files=tuple(files)), mock.patch.object(plx_backup.psycopg, "connect") as connect:
                manifest.write_text(json.dumps({"files": files}))
                code, out = plx_backup.restore_test(now=plx_backup._stamp_time(self.stamp))
                self.assertEqual((code, out["problems"]), (1, ["invalid_backup_manifest"]))
                connect.assert_not_called()

    def test_the_restore_test_fails_a_set_older_than_36_hours(self) -> None:
        made = plx_backup._stamp_time(self.stamp)
        for hours, old in ((1, False), (36, False), (37, True), (150, True)):
            code, out = plx_backup.restore_test(now=made + dt.timedelta(hours=hours))
            self.assertEqual(code, 1)   # the fixture set has no dump: always a problem
            self.assertEqual(f"set_too_old:{hours}h" in out["problems"], old, out)
            self.assertEqual(out["age_hours"], hours)

    def test_feedback_work_log_view_as_and_the_app_data_dir_are_kept(self) -> None:
        for rel in ("feedback/feedback.sqlite", "work-log/work-log.sqlite",
                    "view-as/audit.jsonl"):
            self.assertIn(rel, plx_backup.OPTIONAL_STATE_FILES)
        self.assertIn("${XDG_STATE_HOME:-~/.local/state}/plx-workbench-app",
                      plx_backup.EXTRA_FILES)


class StopTest(unittest.TestCase):
    """A stopped run (systemd's SIGTERM) unwinds through backup()'s cleanup and exits 143,
    never 0: a killed night never reads as a backup taken."""

    def test_sigterm_exits_143(self):
        code = ("import importlib.util, os, signal, sys, time\n"
                f"spec = importlib.util.spec_from_file_location('plx_backup', {str(BACKUP / 'plx_backup.py')!r})\n"
                "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
                "def backup():\n"
                "    try:\n"
                "        os.kill(os.getpid(), signal.SIGTERM); time.sleep(30)\n"
                "    except BaseException:\n"
                "        print('cleaned', flush=True); raise\n"
                "    return 0, {}\n"
                "m.backup = backup\n"
                "sys.exit(m.main(['backup']))\n")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(r.returncode, 143, r.stderr)
        self.assertIn("cleaned", r.stdout)


if __name__ == "__main__":
    unittest.main()
