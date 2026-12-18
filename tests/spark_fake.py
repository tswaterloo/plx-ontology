"""A stand-in Spark for tests of the job protocol (docs/spark-protocol.md): a box signing key
made for the test, a Spark home holding only its public line, and an ``ssh`` on PATH that runs
the remote command HERE as that Spark would (HOME = the Spark home; the box's protocol config
is not passed). ``systemd-run``, ``systemctl`` and ``choom`` stand-ins log their arguments;
``systemd-run`` runs its command unless the test gives it a script of its own.

No key path is in the code: each one is made under a fresh temporary folder per test."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy" / "spark"))
import spark_protocol as sp  # noqa: E402


class FakeSpark:
    def __init__(self, *, systemd_run: Optional[str] = None, fail_first: int = 0,
                 fail_calls: int = 0, down: tuple[str, ...] = (), allowed: bool = True) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="plx-fake-spark-"))
        self.box, self.home, self.bin = self.dir / "box", self.dir / "spark", self.dir / "bin"
        for d in (self.box, self.home / ".config/plx", self.bin):
            d.mkdir(parents=True)
        self.box.chmod(0o700)
        self.key = self.box / "job_ed25519"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "test", "-f", str(self.key)],
                       check=True, stdin=subprocess.DEVNULL)
        self.config = self.box / "spark-protocol.json"
        self.config.write_text(json.dumps({"signing_key": str(self.key), "signer": "plx-box"}))
        self.allowed = self.home / "allowed_signers"
        pub = self.key.with_suffix(".pub").read_text().split()
        self.allowed.write_text(f'plx-box namespaces="{sp.NAMESPACE}" {pub[0]} {pub[1]}\n')
        if allowed:
            (self.home / ".config/plx/spark-protocol.json").write_text(
                json.dumps({"allowed_signers": str(self.allowed)}))
        self.log = self.dir / "ssh.log"
        count, calls = self.dir / "connects", self.dir / "call-count"
        # ssh: drop the options, the host is the first word after them. A shared connection's
        # open (-N) fails for a DOWN host and for the first FAIL_FIRST opens, else succeeds; its
        # control (-O) succeeds; any other call to a DOWN host, and the first FAIL_CALLS other
        # calls, fail 255; the rest run here.
        (self.bin / "ssh").write_text(
            '#!/bin/bash\n{ printf "%q " "$@"; echo; } >> "' + str(self.log) + '"\n'
            'open=0\n'
            'while [ $# -gt 0 ]; do case "$1" in -O) exit 0;; -N) open=1; shift;; -F|-o|-i|-p|-l|-S|-J) shift 2;;\n'
            '  -*) shift;; *) host=$1; shift; break;; esac; done\n'
            'for d in ' + " ".join(down) + '; do [ "$host" = "$d" ] && { echo "Connection timed out during banner exchange" >&2; exit 255; }; done\n'
            'if [ $open = 1 ]; then n=$(( $(cat "' + str(count) + '" 2>/dev/null || echo 0) + 1 )); echo $n > "' + str(count) + '"\n'
            f'  [ $n -le {fail_first} ] && {{ echo "Connection timed out during banner exchange" >&2; exit 255; }}\n'
            '  exit 0; fi\n'
            'k=$(( $(cat "' + str(calls) + '" 2>/dev/null || echo 0) + 1 )); echo $k > "' + str(calls) + '"\n'
            f'[ $k -le {fail_calls} ] && {{ echo "Connection timed out during banner exchange" >&2; exit 255; }}\n'
            'cd "' + str(self.home) + '" && exec env -u PLX_SPARK_PROTOCOL_CONFIG HOME="' + str(self.home)
            + '" PATH="' + str(self.bin) + ':$PATH" bash -c "$*"\n')
        self.calls = self.dir / "calls.log"
        (self.bin / "systemd-run").write_text(
            '#!/bin/bash\nprintf "systemd-run %s\\n" "$*" >> "' + str(self.calls) + '"\n'
            + (systemd_run if systemd_run is not None else
               'while [ $# -gt 0 ] && [ "$1" != -- ]; do shift; done; shift; exec "$@"\n'))
        (self.bin / "systemctl").write_text(
            '#!/bin/bash\nprintf "systemctl %s\\n" "$*" >> "' + str(self.calls) + '"\nexit 0\n')
        (self.bin / "choom").write_text('#!/bin/bash\nshift 3; exec "$@"\n')
        for f in self.bin.iterdir():
            f.chmod(0o755)
        sp._staged.clear()

    def env(self, **extra: str) -> dict:
        """A child's environment: this fake's ssh first on PATH, the box config, no secret."""
        env = {k: v for k, v in os.environ.items()
               if not any(w in k.upper() for w in ("KEY", "SECRET", "TOKEN", "PASSWORD", "CREDENTIAL"))}
        env.update(PATH=f"{self.bin}:{env['PATH']}", PLX_SPARK_PROTOCOL_CONFIG=str(self.config))
        env.update(extra)
        return env

    def patched(self):
        """In-process: os.environ as ``env()`` while the block runs."""
        from unittest import mock
        sp._staged.clear()
        return mock.patch.dict(os.environ, {"PATH": f"{self.bin}:{os.environ['PATH']}",
                                            "PLX_SPARK_PROTOCOL_CONFIG": str(self.config)})

    def bundle(self) -> Path:
        """The bundle installed in the Spark home as staging leaves it; its folder."""
        code, tar = sp.bundle_tar()
        folder = self.home / sp.JOB_DIR / f"b-{code}"
        if not folder.exists():
            folder.mkdir(parents=True)
            subprocess.run(["tar", "-x", "-C", str(folder)], input=tar, check=True)
        return folder

    def entry(self, line: bytes, extra: bytes = b"", *, raw: bool = False) -> subprocess.CompletedProcess:
        """``spark_job.py`` on the Spark with ``line`` framed as the box frames an envelope (``raw``:
        as is) and ``extra`` after it on its stdin."""
        if not raw:
            line = f"{sp.PROTOCOL} {len(line)}\n".encode() + line
        folder = self.bundle()
        env = {k: v for k, v in self.env().items() if k != "PLX_SPARK_PROTOCOL_CONFIG"}
        env["HOME"] = str(self.home)
        return subprocess.run([sys.executable, "-I", str(folder / "spark_job.py")], input=line + b"\n" + extra,
                              capture_output=True, env=env, cwd=self.home, timeout=120)

    def envelope(self, job_type: str, inputs: dict, **kw) -> dict:
        code, _ = sp.bundle_tar()
        return sp.make_envelope(job_type, inputs, code=code,
                                environ={sp.CONFIG_ENV: str(self.config)}, **kw)

    def close(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)
