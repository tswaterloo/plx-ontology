#!/usr/bin/env python3
"""live_env.py BENCH_HOST_JSON: the live Ask API's settings, as shell exports for the bench, or exit 4.

The bench must answer as live does. This reads what the running ``plx-api`` unit was started with, the
way systemd builds it: ``Environment=`` (all drop-ins), then each ``EnvironmentFile=`` in order (a later
one wins), then ``UnsetEnvironment=``; ``--ask-workers`` and ``--host-config`` from the running process's
command line. Every live ``PLX_*`` name is looked up in ``live_settings.json``:
  carry  -> exported with the live value     bench -> the bench sets its own     off -> never carried
It fails (exit 4, reasons on stderr, nothing on stdout) when:
  * a live PLX_* setting is in none of the lists (classify it first; a new setting is never guessed);
  * a carried setting sits in a file this user cannot read and that is not a digest-equal twin;
  * an environment file changed after the API started (live and file may differ);
  * the bench's host config differs from live's (``host_config`` in live_settings.json).
Secret values are never printed: only carried names are exported, and a carried name that looks like a
secret is refused. Unreadable files are read through ``sudo -n`` for their digest and NAMES only.
Rewritten 12-14 (the 11-22 original was lost with /data/scratch/hard20-1203r5)."""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional

HERE = Path(__file__).resolve().parent
SETTINGS = HERE / "live_settings.json"
SECRET_WORDS = ("KEY", "SECRET", "TOKEN", "PASSWORD", "CREDENTIAL", "DSN")
Runner = Callable[[list], "subprocess.CompletedProcess"]


class Drift(Exception):
    """The bench cannot be made to match live; the message says why."""


def _run(cmd: list) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60)


def parse_env_text(text: str) -> dict:
    """systemd EnvironmentFile syntax: KEY=VALUE lines, # or ; comments, optional quotes."""
    out = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        name, eq, value = line.partition("=")
        name = name.strip()
        if not eq or not name.replace("_", "").isalnum():
            continue
        value = value.strip()
        if value[:1] in "\"'":
            try:
                value = shlex.split(value)[0] if shlex.split(value) else ""
            except ValueError:
                pass
        out[name] = value
    return out


def show(unit: str, run: Runner) -> dict:
    """The unit's Environment, EnvironmentFiles, UnsetEnvironment, MainPID and start time (unix s)."""
    r = run(["systemctl", "show", unit, "--timestamp=unix", "-p", "Environment", "-p", "EnvironmentFiles",
             "-p", "UnsetEnvironment", "-p", "MainPID", "-p", "ExecMainStartTimestamp"])
    if r.returncode != 0:
        raise Drift(f"systemctl show {unit} failed: {r.stderr.strip()[:200]}")
    env, files, unset, pid, started = {}, [], [], 0, None
    for line in r.stdout.splitlines():
        key, _, val = line.partition("=")
        if key == "Environment" and val:
            for part in shlex.split(val):
                n, _, v = part.partition("=")
                env[n] = v
        elif key == "EnvironmentFiles" and val:
            path, _, flag = val.partition(" ")
            files.append((path, "ignore_errors=yes" in flag))
        elif key == "UnsetEnvironment" and val:
            unset += shlex.split(val)
        elif key == "MainPID":
            pid = int(val or 0)
        elif key == "ExecMainStartTimestamp" and val.startswith("@"):
            started = float(val[1:])
    if not pid or started is None:
        raise Drift(f"{unit} is not running (MainPID {pid}): there is no live setting to match")
    return {"env": env, "files": files, "unset": unset, "pid": pid, "started": started}


class Files:
    """Reads env files as this user, or through their digest twin, or (names only) through sudo -n."""

    def __init__(self, run: Runner, twins: dict):
        self.run = run
        self.twins = {k: os.path.expanduser(v) for k, v in twins.items()}

    def mtime(self, path: str) -> Optional[float]:
        try:
            return os.stat(path).st_mtime
        except FileNotFoundError:
            return None
        except PermissionError:
            r = self.run(["sudo", "-n", "stat", "-c", "%Y", path])
            if r.returncode != 0:
                raise Drift(f"{path}: cannot tell when it changed (not readable, sudo -n stat failed)")
            return float(r.stdout.strip())

    def read(self, path: str) -> tuple[dict, set]:
        """(known values, names whose value is unknown). Missing file: FileNotFoundError."""
        try:
            return parse_env_text(Path(path).read_text()), set()
        except PermissionError:
            pass
        twin = self.twins.get(path)
        if twin:
            r = self.run(["sudo", "-n", "sha256sum", path])
            try:
                same = r.returncode == 0 and r.stdout.split()[0] == hashlib.sha256(Path(twin).read_bytes()).hexdigest()
            except OSError:
                same = False
            if same:
                return parse_env_text(Path(twin).read_text()), set()
        r = self.run(["sudo", "-n", "grep", "-hoE", r"^(export )?[A-Za-z_][A-Za-z0-9_]*=", path])
        if r.returncode not in (0, 1):
            raise Drift(f"{path}: not readable, no digest-equal twin, and sudo -n could not list its names")
        names = {ln.replace("export ", "").rstrip("=").strip() for ln in r.stdout.splitlines() if ln.strip()}
        return {}, names


def live_environment(unit_info: dict, files: Files) -> tuple[dict, set]:
    """The unit's effective environment: (known values, names with unknown values)."""
    env = dict(unit_info["env"])
    unknown: set = set()
    for path, ignore_errors in unit_info["files"]:
        try:
            vals, names = files.read(path)
        except FileNotFoundError:
            if ignore_errors:
                continue
            raise Drift(f"{path}: missing, and the unit does not ignore that")
        m = files.mtime(path)
        if m is not None and m > unit_info["started"]:
            raise Drift(f"{path} changed after plx-api started: the running API may not hold what the file says")
        for n, v in vals.items():
            env[n] = v
            unknown.discard(n)
        for n in names:
            env.pop(n, None)
            unknown.add(n)
    for n in unit_info["unset"]:
        env.pop(n, None)
        unknown.discard(n)
    return env, unknown


def cmdline_args(pid: int, read: Callable[[str], bytes]) -> dict:
    args = [a.decode() for a in read(f"/proc/{pid}/cmdline").split(b"\0") if a]
    out = {}
    for flag in ("--ask-workers", "--host-config"):
        if flag in args and args.index(flag) + 1 < len(args):
            out[flag] = args[args.index(flag) + 1]
    if "--ask-workers" not in out:
        raise Drift("the running API's command line has no --ask-workers")
    return out


def host_drift(live: dict, bench: dict, rules: dict) -> list:
    """Where the bench host config differs from live's beyond what the rules allow."""
    bad = []
    ignore, superset = set(rules.get("ignore", ())), set(rules.get("superset", ()))
    for k in sorted(set(live) | set(bench)):
        if k in ignore:
            continue
        if k in superset:
            lv, bv = live.get(k) or {}, bench.get(k) or {}
            for g in sorted(lv):
                missing = [str(x) for x in (lv.get(g) or []) if x not in (bv.get(g) or [])]
                if missing:
                    bad.append(f"{k}/{g}: live grants {len(missing)} principal(s) the bench reader lacks")
            continue
        if live.get(k) != bench.get(k):
            bad.append(f"{k}: differs from live" if k in live and k in bench else f"{k}: only in {'live' if k in live else 'bench'}")
    return bad


def exports(bench_host: str, *, run: Runner = _run, read_bytes: Callable[[str], bytes] = lambda p: Path(p).read_bytes(),
            settings: Optional[dict] = None) -> dict:
    """{name: value} the bench exports, or raises Drift with every reason found."""
    cfg = settings or json.loads(SETTINGS.read_text())
    info = show(cfg["unit"], run)
    env, unknown = live_environment(info, Files(run, cfg.get("twins", {})))
    reasons = []
    classified = set(cfg["carry"]) | set(cfg["bench"]) | set(cfg["off"])
    names = {n for n in set(env) | unknown if n.startswith("PLX_")}
    for n in sorted(names - classified):
        reasons.append(f"{n}: a live setting tools/ask_eval/live_settings.json does not classify (carry, bench or off)")
    for n in sorted(unknown & set(cfg["carry"])):
        reasons.append(f"{n}: carried, but set in a file this user cannot read (and no digest-equal twin)")
    for n in cfg["carry"]:
        if any(w in n for w in SECRET_WORDS):
            reasons.append(f"{n}: looks like a secret and may not be carried")
    args = cmdline_args(info["pid"], read_bytes)
    live_host = args.get("--host-config")
    if not live_host:
        reasons.append("the running API names no --host-config")
    else:
        try:
            reasons += host_drift(json.loads(read_bytes(live_host)), json.loads(read_bytes(bench_host)), cfg.get("host_config", {}))
        except (OSError, ValueError) as e:
            reasons.append(f"host config unreadable: {type(e).__name__}")
    if reasons:
        raise Drift("; ".join(reasons))
    out = {n: env[n] for n in cfg["carry"] if n in env}
    out["ASK_WORKERS"] = args["--ask-workers"]
    return out


def main(argv: list) -> int:
    if len(argv) != 2:
        print("usage: live_env.py BENCH_HOST_JSON", file=sys.stderr)
        return 2
    try:
        vals = exports(argv[1])
    except Drift as e:
        print(f"live_env: the bench cannot match live: {e}", file=sys.stderr)
        return 4
    print("; ".join(f"export {k}={shlex.quote(v)}" for k, v in vals.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
