"""One disk budget with one floor (speed specs P3; master plan P3): every job that writes to
``/data`` asks here before it starts, for its peak (table + temp + WAL), and is granted or
refused with the numbers; no job keeps a floor of its own.

The state is a file, not Postgres (it must answer when Postgres is what is out of disk, and on
the Sparks): ``<PLX_STATE_DIR>/disk-budget.json`` (``/data/plx-state``), read and written under
``flock``. It holds the live reservations (job, GB, until); an expired one is dropped on every
call. Granted when ``free - FLOOR_GB - sum(live reservations) >= gb``.

``FLOOR_GB`` is the standby / WAL line: below it the standby's WAL and the served database are
at risk. ``PLX_DISK_FLOOR_GB_DATA`` (``operating.disk_floor``) may set it for one host.

CLI: ``python3 -m operating.disk_budget status | reserve JOB GB [TTL] | release JOB | check GB
| floor`` (``check`` exits 0 when GB could be granted now, 75 when not, and reserves nothing;
``floor`` prints the floor in whole GB and reads no state: the shell guards' line).
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import math
import os
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping

FLOOR_GB = 60.0          # the standby / WAL line; the only floor
DEFAULT_TTL_S = 3600
STATE_NAME = "disk-budget.json"
PATH = "/data"


class Refused(RuntimeError):
    """The one refusal type (view_state classifies it ``disk``)."""

    def __init__(self, job: str, need_gb: float, available_gb: float):
        self.job, self.need_gb, self.available_gb = job, need_gb, available_gb
        super().__init__(f"disk budget refused {job}: needs {need_gb:.1f} GB, "
                         f"{available_gb:.1f} GB available above the {floor_gb():.0f} GB floor")


@dataclass(frozen=True)
class Granted:
    job: str
    gb: float
    until: float


def floor_gb(environ: Mapping[str, str] = os.environ) -> float:
    raw = (environ.get("PLX_DISK_FLOOR_GB_DATA") or "").strip()
    try:
        value = float(raw) if raw else FLOOR_GB
    except ValueError:
        raise RuntimeError(f"PLX_DISK_FLOOR_GB_DATA must be a number of GB, not {raw!r}")
    if not math.isfinite(value) or value < 0:
        raise RuntimeError("PLX_DISK_FLOOR_GB_DATA must be finite and non-negative")
    return value


def _state_file(environ: Mapping[str, str] = os.environ) -> Path:
    return Path(environ.get("PLX_STATE_DIR") or "/data/plx-state") / STATE_NAME


def free_gb(path: str = PATH) -> float:
    return shutil.disk_usage(path).free / 1024 ** 3


@contextlib.contextmanager
def _locked(environ: Mapping[str, str] = os.environ) -> Iterator[dict[str, Any]]:
    """The reservations, under an exclusive flock of the state file, written back on exit;
    expired ones dropped."""
    f = _state_file(environ)
    f.parent.mkdir(parents=True, exist_ok=True)
    with open(f, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            fh.seek(0)
            raw = fh.read()
            state = json.loads(raw) if raw.strip() else {"reservations": {}}
            if not isinstance(state, dict) or not isinstance(state.get("reservations"), dict):
                raise ValueError("invalid disk reservation ledger")
            now = time.time()
            for job, held in list(state["reservations"].items()):
                if not isinstance(held, dict) or not math.isfinite(float(held.get("until", "nan"))):
                    raise ValueError("invalid disk reservation expiry")
                if float(held["until"]) <= now:
                    del state["reservations"][job]
                elif not math.isfinite(float(held.get("gb", "nan"))) or float(held["gb"]) < 0:
                    raise ValueError("invalid disk reservation size")
            yield state
            encoded = json.dumps(state, sort_keys=True, allow_nan=False)
            if encoded == raw:
                return
            fh.seek(0)
            fh.truncate()
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _available(state: Mapping[str, Any], free: float, floor: float, but: str | None = None) -> float:
    if not math.isfinite(free) or free < 0:
        raise ValueError("invalid free space measurement")
    held = sum(float(r["gb"]) for j, r in state["reservations"].items() if j != but)
    return free - floor - held


def reserve(job: str, gb: float, ttl_s: int = DEFAULT_TTL_S, path: str = PATH,
            environ: Mapping[str, str] = os.environ) -> Granted:
    """Reserve ``gb`` for ``job`` (its own earlier reservation is replaced) or raise
    ``Refused`` with the need and what is available."""
    if not math.isfinite(gb) or gb < 0 or not math.isfinite(ttl_s) or ttl_s <= 0:
        raise ValueError("a reservation is a positive size for a positive time")
    floor = floor_gb(environ)
    with _locked(environ) as state:
        available = _available(state, free_gb(path), floor, but=job)
        if available < gb:
            raise Refused(job, gb, available)
        until = time.time() + ttl_s
        state["reservations"][job] = {"gb": gb, "until": until}
    return Granted(job, gb, until)


def release(job: str, environ: Mapping[str, str] = os.environ) -> bool:
    with _locked(environ) as state:
        return state["reservations"].pop(job, None) is not None


def _read(environ: Mapping[str, str] = os.environ) -> dict[str, Any]:
    """The live reservations, read under a shared flock and never written back (12-16): the
    floor check is a unit's start condition, and a unit whose state dir is read-only
    (``plx-learning``: ``ReadOnlyPaths=/data/plx-state``) must still be able to ask. No ledger
    yet is no reservation; an unreadable or invalid one raises (the check then fails: said in
    the journal, never a silent pass)."""
    f = _state_file(environ)
    try:
        fh = open(f, "r", encoding="utf-8")
    except FileNotFoundError:
        return {"reservations": {}}
    with fh:
        fcntl.flock(fh, fcntl.LOCK_SH)
        try:
            raw = fh.read()
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
    state = json.loads(raw) if raw.strip() else {"reservations": {}}
    if not isinstance(state, dict) or not isinstance(state.get("reservations"), dict):
        raise ValueError("invalid disk reservation ledger")
    now = time.time()
    live = {}
    for job, held in state["reservations"].items():
        if not isinstance(held, dict) or not math.isfinite(float(held.get("until", "nan"))):
            raise ValueError("invalid disk reservation expiry")
        if float(held["until"]) <= now:
            continue
        if not math.isfinite(float(held.get("gb", "nan"))) or float(held["gb"]) < 0:
            raise ValueError("invalid disk reservation size")
        live[job] = held
    return {"reservations": live}


def status(path: str = PATH, environ: Mapping[str, str] = os.environ) -> dict[str, Any]:
    floor = floor_gb(environ)
    free = free_gb(path)
    state = _read(environ)
    res = {j: dict(r) for j, r in state["reservations"].items()}
    available = _available(state, free, floor)
    return {"path": path, "free_gb": round(free, 2), "floor_gb": floor,
            "reservations": res, "available_gb": round(available, 2)}


def check(gb: float, path: str = PATH, environ: Mapping[str, str] = os.environ) -> bool:
    # Admission uses the same unrounded balance as reserve. Status is for display.
    if not math.isfinite(gb) or gb < 0:
        raise ValueError("invalid disk request")
    floor = floor_gb(environ)
    return _available(_read(environ), free_gb(path), floor) >= gb


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="disk_budget")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("floor")
    r = sub.add_parser("reserve")
    r.add_argument("job")
    r.add_argument("gb", type=float)
    r.add_argument("ttl", type=int, nargs="?", default=DEFAULT_TTL_S)
    rel = sub.add_parser("release")
    rel.add_argument("job")
    c = sub.add_parser("check")
    c.add_argument("gb", type=float)
    args = ap.parse_args(argv)
    if args.cmd == "floor":
        # Whole-GiB shell lines must never round below a fractional reserve.
        print(math.ceil(floor_gb()))
        return 0
    if args.cmd == "status":
        print(json.dumps(status()))
        return 0
    if args.cmd == "reserve":
        try:
            got = reserve(args.job, args.gb, args.ttl)
        except Refused as exc:
            print(json.dumps({"refused": str(exc)}))
            return 75
        print(json.dumps({"granted": got.job, "gb": got.gb, "until": got.until}))
        return 0
    if args.cmd == "release":
        print(json.dumps({"released": release(args.job)}))
        return 0
    ok = check(args.gb)
    print(json.dumps({"check_gb": args.gb, "fits": ok, **status()}))
    return 0 if ok else 75


if __name__ == "__main__":
    sys.exit(main())
