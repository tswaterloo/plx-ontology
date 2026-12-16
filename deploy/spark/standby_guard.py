#!/usr/bin/env python3
"""Whether a Spark run may read the hot standby this Spark is set to (its own, or its
neighbour's over the LAN): never the box. Spark runs never read the box's Postgres: every
byte back from it is AWS egress ($0.09/GB; 12-04/05 the relay to the box cost ~$50-140/day).

    standby_guard.py [--max-lag 600] [--standby DIR]   -> prints PGHOST=<dir> when usable

Exit 0: the standby is usable (in recovery and its last replayed commit within ``--max-lag``
seconds: the box commits every minute, capture never stops); 3: not usable, the reason on
stderr; the run then fails, it never falls back to the box. Only the standby is read
(as plx_eval, read-only by being a standby); nothing is written anywhere.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

HOME = Path.home()
PG17 = HOME / "plx-ai/pg17/usr/lib/postgresql/17/bin/psql"
LIBS = HOME / "plx-ai/pg17/usr/lib/aarch64-linux-gnu"


CONFIG = HOME / "plx-ai/standby.json"
MARKER = "STANDBY_SETTINGS_ERROR"   # spark_run.sh's box side raises an ops alarm on a line starting so


class StandbySettingsError(ValueError):
    """The Spark's standby.json is unreadable, incomplete or names something unknown; the text
    names the file and why."""


def host_standby(config: Path | None = None) -> tuple[str, str]:
    """(socket folder, slot name) of the hot standby THIS Spark's runs read, from
    ``~/plx-ai/standby.json`` ({"socket": "peer-standby-run", "slot": "plx_s7d3d"}: a
    relative socket is under ~/plx-ai; sb4ec's is a LAN forward to s7d3d's standby). No
    file: the Spark's own (``standby-run``, slot ``plx_s7d3d``). A file that cannot be read,
    or that names anything else, is an error: the run fails, said."""
    config = config or CONFIG
    if not config.exists():
        return str(HOME / "plx-ai/standby-run"), "plx_s7d3d"
    try:
        cfg = json.loads(config.read_text())
    except (OSError, ValueError) as exc:
        raise StandbySettingsError(f"{config}: cannot be read as JSON ({exc})") from exc
    if not isinstance(cfg, dict):
        raise StandbySettingsError(f"{config}: must be a JSON object with socket and slot")
    if set(cfg) - {"socket", "slot"}:
        raise StandbySettingsError(f"{config}: unknown setting(s) {sorted(set(cfg) - {'socket', 'slot'})}; "
                                   "only socket and slot are settings")
    socket, slot = cfg.get("socket"), cfg.get("slot")
    if not isinstance(socket, str) or not socket or not isinstance(slot, str) \
            or not slot or not slot.replace("_", "").isalnum():
        raise StandbySettingsError(f"{config}: socket and slot must both be given (slot letters, digits, _)")
    return str(HOME / "plx-ai" / socket), slot


class StandbyUnreadable(RuntimeError):
    """psql could not read the standby; the text is psql's own last error line (e.g. ``FATAL:
    too many connections for role "plx_eval"``, ``No such file or directory``), never the
    command line, so the refusal says why."""


def ask(psql: str, host: str, user: str, sql: str) -> list[str]:
    # the pg17 psql needs its own libpq (PQchangePassword is PG17's): the system libpq5 is 16
    env = dict(os.environ, LD_LIBRARY_PATH=str(LIBS), PGCONNECT_TIMEOUT="5")
    out = subprocess.run([psql, "-X", "-At", "-F", "|", "-h", host, "-U", user, "-d", "plx",
                          "-c", sql], capture_output=True, text=True, timeout=20, env=env)
    if out.returncode != 0:
        lines = [x.strip() for x in (out.stderr or "").splitlines() if x.strip()]
        raise StandbyUnreadable(f"psql exit {out.returncode}: "
                                + (lines[-1][:300] if lines else "no message"))
    return out.stdout.strip().split("|")


def lsn(text: str) -> int:
    hi, lo = text.split("/")
    return (int(hi, 16) << 32) + int(lo, 16)


def choose(standby: list[str], max_lag: float) -> tuple[bool, str]:
    """(use the standby, why) from the standby's (in recovery, replay lsn, seconds since its
    last replayed commit). A standby that is not in recovery, or that has replayed no commit
    in ``max_lag`` seconds (cut off from its WAL), is not used."""
    recovery, replay, age = standby
    if recovery != "t":
        return False, "the standby is not in recovery (promoted or not a standby)"
    lag = float(age) if age else float("inf")
    if lag > max_lag:
        return False, f"standby's last replayed commit {lag:.0f} s old (at {replay}), over {max_lag:.0f} s"
    return True, f"standby {lag:.0f} s behind (at {replay})"


def pick(max_lag: float = 600, standby: str | None = None, user: str = "plx_eval",
         psql: str = str(PG17)) -> tuple[bool, str]:
    """(read the standby, why): ``choose`` over the standby (this Spark's setting,
    ``host_standby``, unless given). Anything unreadable: not usable, said."""
    try:
        if standby is None:
            standby = host_standby()[0]
        s = ask(psql, standby, user, "SELECT pg_is_in_recovery(), pg_last_wal_replay_lsn(), "
                "extract(epoch FROM clock_timestamp() - pg_last_xact_replay_timestamp())")
        return choose(s, max_lag)
    except StandbySettingsError as exc:
        return False, f"{MARKER} {exc}"
    except Exception as exc:  # noqa: BLE001 - an unreadable standby is not used
        return False, f"could not read the standby ({type(exc).__name__}: {str(exc)[:320]})"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--max-lag", type=float, default=600)
    ap.add_argument("--standby", default=None, help="default: this Spark's (standby.json)")
    ap.add_argument("--user", default="plx_eval")
    ap.add_argument("--psql", default=str(PG17))
    a = ap.parse_args(argv)
    use, why = pick(a.max_lag, a.standby, a.user, a.psql)
    if use:
        print(f"PGHOST={a.standby or host_standby()[0]}")
    print(("standby: " if use else "no usable standby: ") + why, file=sys.stderr)
    return 0 if use else 3


if __name__ == "__main__":
    sys.exit(main())
