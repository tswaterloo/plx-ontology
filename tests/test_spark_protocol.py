"""The box <-> Spark job protocol (docs/spark-protocol.md): a Spark runs only a job the box
signed, of a published type and version, whose envelope and inputs match their schemas, before
its start deadline and once; the box trusts a result only after checking it. Every job the box
sends goes through it: each published job type has a handler and each handler a schema.
Evidence label: isolated-fixture (a stand-in Spark home and ssh, a key made per test)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy" / "spark"))
sys.path.insert(0, str(ROOT))
import spark_protocol as sp  # noqa: E402
import spark_job  # noqa: E402
from tests.spark_fake import FakeSpark  # noqa: E402


def result_of(done: subprocess.CompletedProcess) -> dict:
    lines = [l for l in done.stderr.decode().splitlines() if l.startswith(sp.RESULT_MARK)]
    return json.loads(lines[-1][len(sp.RESULT_MARK):])


class Fixture(unittest.TestCase):
    def setUp(self):
        self.spark = FakeSpark()
        self.addCleanup(self.spark.close)
        self.marker = self.spark.home / "probed"

    def probe_env(self, **kw) -> dict:
        return self.spark.envelope("file_probe", {"paths": ["~/allowed_signers"]}, **kw)


class OnlyVerifiedJobsRun(Fixture):
    def test_a_signed_job_runs_and_its_result_checks(self):
        env = self.probe_env()
        done = self.spark.entry(json.dumps(env).encode())
        self.assertEqual(done.returncode, 0, done.stderr)
        res = sp.check_result(result_of(done), env)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["result"]["files"]["~/allowed_signers"]["kind"], "file")

    def test_every_doubt_refuses_and_nothing_runs(self):
        def refused(line: bytes, why: str):
            done = self.spark.entry(line)
            self.assertEqual(done.returncode, sp.EXIT_REFUSED, (why, done.stderr))
            self.assertNotIn(b'"status":"ok"', done.stderr, why)
            return done
        good = self.probe_env()
        cases = {
            "not json": b"ls -la",
            "tampered inputs": json.dumps({**good, "inputs": {"paths": ["/etc/shadow"]}}).encode(),
            "no signature": json.dumps({k: v for k, v in good.items() if k != "signature"}).encode(),
            "unknown protocol": json.dumps({**good, "protocol": "plx-spark-job/2"}).encode(),
            "unknown field": json.dumps({**good, "extra": 1}).encode(),
        }
        for why, line in cases.items():
            refused(line, why)
        # not framed as an envelope, or cut short
        for why, raw in (("a bare line", json.dumps(good).encode()),
                         ("cut short", f"{sp.PROTOCOL} 99999\n".encode() + json.dumps(good).encode())):
            done = self.spark.entry(raw, raw=True)
            self.assertEqual(done.returncode, sp.EXIT_REFUSED, (why, done.stderr))
        # re-signed by the right key but of a shape, version or type the Spark does not publish
        for job_type, inputs, version in (("file_probe", {"paths": "~"}, None),
                                          ("file_probe", {"paths": []}, 7),
                                          ("shell", {"cmd": "id"}, None)):
            env = dict(good, job_type=job_type, inputs=inputs, schema_version=version or 1,
                       job_id=good["job_id"][::-1])
            env["signature"] = sp.sign(sp.signed_bytes(env), str(self.spark.key))
            refused(json.dumps(env).encode(), f"{job_type} v{version} {inputs}")
        # signed by another key (an agent's own, say)
        other = FakeSpark()
        self.addCleanup(other.close)
        forged = other.envelope("file_probe", {"paths": ["~/allowed_signers"]})
        refused(json.dumps(forged).encode(), "another key")
        # past its start deadline; and a good one run twice
        old = self.probe_env(now=time.time() - 3600)
        self.assertIn(b"expired", refused(json.dumps(old).encode(), "expired").stderr)
        once = self.probe_env()
        self.assertEqual(self.spark.entry(json.dumps(once).encode()).returncode, 0)
        self.assertIn(b"replayed", refused(json.dumps(once).encode(), "replay").stderr)

    def test_without_the_key_nothing_is_sent_or_run(self):
        # the Spark without its protocol config, or with one naming no allowed-signers file,
        # refuses every job
        bare = FakeSpark(allowed=False)
        self.addCleanup(bare.close)
        line = json.dumps(bare.envelope("file_probe", {"paths": ["/"]})).encode()
        done = bare.entry(line)
        self.assertEqual(done.returncode, sp.EXIT_REFUSED)
        self.assertIn(b"no protocol config", done.stderr)
        (bare.home / ".config/plx/spark-protocol.json").write_text(
            json.dumps({"allowed_signers": str(bare.home / "gone")}))
        done = bare.entry(line)
        self.assertEqual(done.returncode, sp.EXIT_REFUSED)
        self.assertIn(b"no allowed-signers file", done.stderr)
        # the box without its key (or with a key others can read) signs nothing
        self.spark.key.chmod(0o644)
        with self.assertRaises(sp.Refused):
            self.probe_env()
        self.spark.key.unlink()
        with self.assertRaises(sp.Refused):
            self.probe_env()
        with self.assertRaises(sp.Refused):
            sp.make_envelope("file_probe", {"paths": []}, code="0" * 64,
                             environ={sp.CONFIG_ENV: str(self.spark.dir / "none.json")})

    def test_a_bundle_changed_on_the_spark_refuses(self):
        folder = self.spark.bundle()
        (folder / "spark_capacity.sh").write_text("#!/bin/bash\nid\n")
        done = self.spark.entry(json.dumps(self.probe_env()).encode())
        self.assertEqual(done.returncode, sp.EXIT_REFUSED)
        self.assertIn(b"bundle file changed", done.stderr)


class ResultsAreChecked(Fixture):
    def test_a_result_for_another_job_or_of_the_wrong_shape_is_not_trusted(self):
        env = self.probe_env()
        good = result_of(self.spark.entry(json.dumps(env).encode()))
        sp.check_result(good, env)
        bad = {"other job": dict(good, job_id="f" * 32),
               "bad shape": dict(good, result={"files": {"x": {"kind": "secret", "head": ""}}}),
               "ok without result": dict(good, result=None),
               "extra field": dict(good, note="x")}
        for why, res in bad.items():
            with self.assertRaises(sp.Refused, msg=why):
                sp.check_result(res, env)
        with self.assertRaises(sp.Refused):
            sp.find_result("plx-job-result {}\nsomething else\n", env)

    def test_an_unknown_schema_keyword_fails_closed(self):
        with self.assertRaises(sp.SchemaError):
            sp.validate({"a": 1}, {"type": "object", "patternProperties": {"x": {}}})

    def test_every_published_type_has_a_handler_and_every_handler_a_schema(self):
        published = {t for t, _v in sp.job_types()}
        self.assertEqual(published, set(spark_job.HANDLERS))
        for (t, v), doc in sp.job_types().items():
            for part in ("inputs", "result"):
                sp.validate({}, {"type": "object"})     # the validator itself loads
                self.assertEqual(doc[part].get("type"), "object", (t, part))


class OverSsh(Fixture):
    """The box's call: stage the bundle once, sign, send, check; N files at 1/10/60."""

    def test_query_jobs_over_the_stand_in_ssh(self):
        with self.spark.patched():
            ssh = sp.ssh_base(None)
            for n in (1, 10, 60):
                paths = [f"~/f{i}" for i in range(n)]
                for i in range(n):
                    (self.spark.home / f"f{i}").write_bytes(bytes([i, 1, 2, 3, 4]))
                res = sp.call("s7d3d", "file_probe", {"paths": paths}, ssh=ssh, timeout=60)
                files = res["result"]["files"]
                self.assertEqual(len(files), n)
                self.assertEqual(files[f"~/f{n - 1}"], {"kind": "file", "head": bytes([n - 1, 1, 2, 3]).hex()})
            stages = [l for l in self.spark.log.read_text().splitlines() if "mktemp" in l]
            self.assertEqual(len(stages), 1)          # staged once per bundle, then reused
            jobs = [l for l in self.spark.log.read_text().splitlines() if "spark_job.py" in l]
            self.assertTrue(jobs and all(l.rstrip().endswith("spark_job.py") for l in jobs), jobs)
            with self.assertRaises(sp.JobFailed) as got:
                sp.call("s7d3d", "file_probe", {"paths": ["relative"]}, ssh=ssh, timeout=60)
            self.assertEqual(got.exception.code, sp.EXIT_PROTOCOL)

    def test_a_stream_job_keeps_the_bytes_after_its_envelope(self):
        # embed_worker: the worker gets the stream exactly as sent after the envelope line
        venv = self.spark.home / "plx-embed/venv/bin"
        venv.mkdir(parents=True)
        (venv / "python").write_text("#!/bin/bash\ncat\n")
        (venv / "python").chmod(0o755)
        env = self.spark.envelope("embed_worker", {"folder": "plx-embed", "model": "m", "precision": "fp16",
                                                   "batch": 4, "memory_fraction": 0.2})
        frames = bytes(range(256)) * 40
        done = self.spark.entry(json.dumps(env).encode(), frames)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout, frames)
        self.assertEqual(sp.check_result(result_of(done), env)["status"], "ok")


class Handlers(unittest.TestCase):
    def test_a_standby_is_usable_only_when_its_guard_says_so_in_full(self):
        from unittest import mock
        cases = (((0, "PGHOST=/home/x/plx-ai/standby-run\n", "standby: 40 s behind (at 1/2)\n"),
                  {"usable": True, "why": "standby: 40 s behind (at 1/2)"}),
                 ((0, "not a socket line", ""), {"usable": False, "why": "guard exit 0, no message"}),
                 ((3, "", "no usable standby: too many connections\n"),
                  {"usable": False, "why": "no usable standby: too many connections"}))
        for (rc, out, err), want in cases:
            done = subprocess.CompletedProcess([], rc, out, err)
            with mock.patch.object(spark_job.subprocess, "run", return_value=done) as ran:
                self.assertEqual(spark_job.h_standby_check({"max_lag_s": 600}, {}), (0, want))
            self.assertEqual(ran.call_args.args[0][-2:], ["--max-lag", "600"])

    def test_the_capacity_line_is_typed_or_refused(self):
        self.assertEqual(spark_job.capacity_of("20 0.5 50 1 9\n"),
                         {"cores": 20, "load": 0.5, "mem_gb": 50, "scope": 1, "headroom_gb": 9})
        self.assertIsNone(spark_job.capacity_of("20 0.5 50 1 lots")["headroom_gb"])
        for bad in ("", "garbage", "20 x 60 1", "0 1.0 60 1", "20 1.0 60 yes"):
            with self.assertRaises(spark_job.Failed, msg=bad):
                spark_job.capacity_of(bad)


class TestLists(Fixture):
    def test_a_list_unlike_the_one_the_box_sent_fails_and_nothing_runs(self):
        tests = self.spark.home / "plx-tests"
        tests.mkdir()
        (tests / "ids-0123456789-1.txt").write_text("a.b\n")
        inputs = {"sha": "a" * 40, "workers": 1, "modules": [], "unit": None, "cpu_weight": 100,
                  "mem_high_mb": 1, "mem_max_gb": 1, "nosmoke": True,
                  "ids": {"name": "ids-0123456789-1.txt", "sha256": hashlib.sha256(b"other\n").hexdigest()},
                  "skip": None, "shard": None, "share_out": None}
        done = self.spark.entry(json.dumps(self.spark.envelope("test", inputs)).encode())
        res = result_of(done)
        self.assertEqual(res["status"], "failed")
        self.assertIn("not the list the box sent", res["error"])
        self.assertFalse((self.spark.calls).exists())   # no scope, no run


if __name__ == "__main__":
    unittest.main()
