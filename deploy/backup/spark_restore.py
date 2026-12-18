"""The restore test's throwaway restore on a Spark (11-23: the box never has the ~100 GB the
restored copy needs, so its own restore test was skipped by its disk guard every night and
nothing proved the dump restores).

``restore_on(host, dump, want)``: this box streams the dump over ssh (the same tailnet ssh
config the off-box copy uses) into ``pg_restore`` run on the Spark against that Spark's
throwaway Postgres (``~/plx-tests/pg``, socket only; the test runner's), into a database named
for this run that is ALWAYS dropped. The plaintext dump is never written to the Spark's disk
(only the restored database is, and it is dropped). Row counts of every table the manifest
counted are then read on the Spark and returned for the caller's comparison with the manifest.
Never touches the live database. Any ssh failure raises ``SparkRestoreError`` (the test then
fails: a restore that did not run is never a pass).

``host = "local"`` (12-16, egress): the same restore on this box, into a throwaway cluster of
its own (``PLX_RESTORE_LOCAL_HOME``, default ``/data2/plx-restore``: the 1 TB EBS volume, not
``/data``), never the live cluster: the live cluster would log the restore's ~100 GB as WAL,
and every WAL byte is shipped to the Spark standby off AWS. Streaming the dump to sb4ec sent
8-11 GB a night out of AWS ($0.72-0.99, egress_budget.json); here nothing leaves the box. The
cluster is made fresh for each run (initdb), runs without fsync or full-page writes and with
minimal WAL (a throwaway restore: a crash only fails the test), socket only, at idle IO
priority and nice 15 (the unit sets both too), and its whole directory is removed after the
counts are read, so the disk is held only while the test runs.
"""
from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

SSH_CONFIG = "/data/plx-state/ts-petra/ssh_config"
PG_HOME = "$HOME/plx-tests"               # the Postgres binaries and the disk the restore is checked on
# the restore's OWN cluster (11-23: it shared the test runner's cluster, which sits at its
# connection limit while a test batch runs: "too many clients", psql exit 2, the restore test failed)
RESTORE_HOME = "$HOME/plx-restore"
RESTORE_PORT = 5434
MIN_FREE_GB = 160
_NAME = re.compile(r"^[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*$")
_DB = re.compile(r"^[a-z][a-z0-9_]{0,40}$")

Runner = Callable[..., subprocess.CompletedProcess]


class _Text:
    """A stdin for ``subprocess.run`` holding text (a real file object for a runner that
    wants ``fileno``)."""
    def __new__(cls, text: str):
        import tempfile
        f = tempfile.TemporaryFile()
        f.write(text.encode())
        f.seek(0)
        return f


class SparkRestoreError(RuntimeError):
    pass


LOCAL = "local"   # the host name that restores on this box (module docstring)
LOCAL_HOME = "/data2/plx-restore"
LOCAL_PG_BIN = "/usr/lib/postgresql/17/bin"
# a throwaway cluster on the box: nothing in it must survive a crash, and it must not cost the
# box's disk the IO a durable restore would (the restored copy is read once, then removed)
LOCAL_SETTINGS = ("-c fsync=off -c full_page_writes=off -c synchronous_commit=off "
                  "-c wal_level=minimal -c max_wal_senders=0 -c shared_buffers=256MB "
                  "-c maintenance_work_mem=512MB -c autovacuum=off")


def _local_home() -> str:
    """The local restore's directory: absolute, ending in a ``plx-restore`` folder (it is
    removed whole after each run, so no other path is ever accepted)."""
    home = os.environ.get("PLX_RESTORE_LOCAL_HOME", LOCAL_HOME)
    if not re.fullmatch(r"(/[A-Za-z0-9._-]+)+/plx-restore", home) or "/../" in home + "/":
        raise SparkRestoreError(f"bad PLX_RESTORE_LOCAL_HOME: {home!r}")
    return home


def _where(host: str) -> tuple[str, str, str]:
    """(Postgres binaries, the restore's directory, the folder whose free disk is checked)."""
    if host == LOCAL:
        home = _local_home()
        return os.environ.get("PLX_RESTORE_PG_BIN", LOCAL_PG_BIN), home, os.path.dirname(home)
    return f"{PG_HOME}/pg/bin", RESTORE_HOME, PG_HOME


def _env_prefix(host: str = "") -> str:
    pg_bin, home, _ = _where(host)
    return (f'export PATH={pg_bin}:$PATH PGHOST={home}/run PGPORT={RESTORE_PORT}; ')


def _start(host: str) -> str:
    """Make the restore's own cluster if it is missing (socket only, few connections) and start
    it; on this box (``local``) always a fresh one with the throwaway settings."""
    _, home, _ = _where(host)
    extra = ""
    fresh = ""
    if host == LOCAL:
        extra = " " + LOCAL_SETTINGS
        fresh = (f"pg_ctl -D {home}/data -m immediate stop >/dev/null 2>&1; rm -rf {home}/data; ")
    return (f"{fresh}mkdir -p {home}/run; [ -f {home}/data/PG_VERSION ] || "
            f"initdb -D {home}/data -A trust >/dev/null; "
            f"pg_ctl -D {home}/data status >/dev/null 2>&1 || "
            f"pg_ctl -D {home}/data -l {home}/pg.log -w -o "
            f"'-p {RESTORE_PORT} -k {home}/run -c listen_addresses= -c max_connections=20{extra}' "
            "start >/dev/null; ")


START = _start("")   # the Spark's (kept for readers of the old name)


# A step's bound (seconds) except the restore and the count: the cluster start, the roles, the
# listing, the cleanup take seconds; past this one is hung.
STEP_SECONDS = 7200


def _ssh(host: str, script: str, *, stdin: Any = None, runner: Runner = subprocess.run,
         timeout: int | None = STEP_SECONDS) -> subprocess.CompletedProcess:
    """``script`` in bash on ``host`` over ssh; ``local``: on this box, at idle IO priority and
    nice 15 (nothing crosses the network). ``timeout`` None: no bound of its own (the unit's
    ``TimeoutStartSec`` bounds the whole test)."""
    if host == LOCAL:
        cmd = ["ionice", "-c", "3", "nice", "-n", "15", "bash", "-c", _env_prefix(host) + script]
    else:
        cfg = os.environ.get("PLX_OFFBOX_SSH_CONFIG", SSH_CONFIG)
        cmd = ["ssh", "-F", cfg, host, "bash -c " + shlex.quote(_env_prefix(host) + script)]
    done = runner(cmd, stdin=stdin if stdin is not None else subprocess.DEVNULL,
                  capture_output=True, text=True, timeout=timeout)
    if done.returncode != 0:
        # the step, the exit code and the FIRST line of pg_restore's own error (an object or
        # an extension name, 100 characters; never data rows: only lines naming ``error:``)
        first = next((ln for ln in (done.stderr or "").splitlines()
                      if "error:" in ln and "COPY" not in ln), "")
        raise SparkRestoreError(f"{script.split()[0]} exited {done.returncode}"
                                + (f": {first[:100]}" if first else ""))
    return done


_EXT = re.compile(r"^\d+; \d+ \d+ EXTENSION - (\S+)|^\d+; \d+ \d+ COMMENT - EXTENSION (\S+)")


def without_unavailable_extensions(toc: str, available: Sequence[str]) -> tuple[str, list[str]]:
    """The dump's table of contents (``pg_restore -l``) minus the EXTENSION entries (and their
    comments) this Spark's Postgres does not carry (pg_repack and the like are boxes' tools, not
    data): the list for ``pg_restore -L`` and the extension names left out."""
    keep, left = [], []
    for line in toc.splitlines():
        m = _EXT.match(line)
        name = (m.group(1) or m.group(2)) if m else None
        if name and name not in available and name != "plpgsql":
            left.append(name)
            continue
        keep.append(line)
    return "\n".join(keep) + "\n", sorted(set(left))


_ROLE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_POLICY_TO = re.compile(r"CREATE POLICY\b.*?\bTO\s+(.+?)(?:\s+USING\b|\s+WITH\s+CHECK\b|;)",
                        re.S | re.I)


def policy_roles(policies_sql: str) -> list[str]:
    """The roles the dump's row-security policies are granted TO (``CREATE POLICY ... TO a,
    b``), PUBLIC left out. Roles are cluster-wide, never in a database dump, so a restore into
    any other cluster must create them first or pg_restore stops at the first policy (12-11:
    the policies on 66 tables name plx_rls_reader and plx_rls_full)."""
    out: set[str] = set()
    for group in _POLICY_TO.findall(policies_sql):
        for name in group.split(","):
            name = name.strip().strip('"')
            if name and name.lower() != "public":
                out.add(name)
    return sorted(out)


def restore_on(host: str, dump: Path, want: Mapping[str, Any], db: str, *, toc: str = "",
               runner: Runner = subprocess.run,
               opener: Callable[[], Any] | None = None,
               roles: Sequence[str] = ()) -> dict[str, int]:
    """Restore ``dump`` into throwaway database ``db`` on ``host`` and return its row counts
    for the tables in ``want`` whose manifest count is not None. ``opener`` gives the dump's
    plaintext as a context-managed readable file (a sealed set: opened on this box, chunk by
    chunk; the Spark only ever receives the stream, never a file); default the file itself."""
    if not _DB.match(db) or not re.match(r"^[A-Za-z0-9._-]+$", host):
        raise SparkRestoreError("bad name")
    tables = sorted(t for t, n in want.items() if n is not None)
    if not all(_NAME.match(t) for t in tables):
        raise SparkRestoreError("unexpected table name in the manifest")
    _, home, disk = _where(host)
    if host == LOCAL:
        _ssh(host, f"mkdir -p {home}", runner=runner)
    free = _ssh(host, f"df -BG --output=avail {disk} | tail -1", runner=runner).stdout
    if int(re.sub(r"\D", "", free) or 0) < MIN_FREE_GB:
        raise SparkRestoreError(f"disk_guard:{free.strip()}<{MIN_FREE_GB}G")
    if any(not _ROLE.match(r) for r in roles):
        raise SparkRestoreError("unexpected role name in the dump's policies")
    listing_at = f"{home}/{db}.list" if host == LOCAL else f"$HOME/{db}.list"
    try:   # from the start on, the finally below stops the cluster (and locally removes it)
        _ssh(host, f"{_start(host)}dropdb --if-exists --force {db}; createdb {db}",
             runner=runner)
        for role in roles:   # NOLOGIN: only so the policies that name them restore
            _ssh(host, "psql -X -q -d postgres -c " + shlex.quote(
                f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') "
                f"THEN CREATE ROLE {role} NOLOGIN; END IF; END $$"), runner=runner)
        use = ""
        if toc:
            have = _ssh(host, "psql -X -At -d postgres -c 'SELECT name FROM "
                        "pg_available_extensions'", runner=runner).stdout.split()
            listing, _left = without_unavailable_extensions(toc, have)
            _ssh(host, f"cat > {listing_at}", stdin=_Text(listing), runner=runner)
            use = f"-L {listing_at} "
        # The restore and the count have no bound of their own: they take as long as the
        # dump's size and the host's IO allow (12-16: 51 min; 12-17, the box's disks at 90%
        # all morning, a 2 h step bound killed it while it built its last indexes, with
        # 1 h 58 min of the unit's 4 h left). The unit's TimeoutStartSec bounds the test.
        with (opener() if opener else open(dump, "rb")) as f:
            _ssh(host, f"pg_restore --exit-on-error --no-owner --no-privileges --no-tablespaces {use}-d {db}",
                 stdin=f, runner=runner, timeout=None)
        sql = " UNION ALL ".join(
            f"SELECT '{t}', count(*) FROM {t.split('.')[0]}.{t.split('.')[1]}" for t in tables)
        out = _ssh(host, f"psql -X -At -F '|' -d {db} -c {shlex.quote(sql)}", runner=runner,
                   timeout=None)
        counts = {}
        for line in out.stdout.splitlines():
            name, _, n = line.partition("|")
            counts[name] = int(n)
        return counts
    finally:
        try:
            _ssh(host, f"dropdb --if-exists --force {db}; rm -f {listing_at}; "
                       f"pg_ctl -D {home}/data -m fast stop >/dev/null 2>&1; "
                       # on this box the throwaway cluster goes whole: its disk is held only
                       # while a test runs
                       + (f"rm -rf {home}/data; " if host == LOCAL else "") + "true",
                 runner=runner, timeout=600)
        except Exception as exc:  # noqa: BLE001 - the next run drops a stale one first
            # said, never silent: a local leftover holds its disk until the next run
            print(f"spark_restore: cleanup on {host} failed: {type(exc).__name__}: "
                  f"{str(exc)[:200]}", file=sys.stderr)
