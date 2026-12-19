"""Nightly backup of the Workbench server: a Postgres dump (schema of the big schemas, data of
the small ones), the small state stores, the configuration, with rotation, a disk guard, an
off-site hook and a restore test.

    python3 deploy/backup/plx_backup.py backup        # one backup set, then rotate
    python3 deploy/backup/plx_backup.py restore-test  # restore the newest set holding a whole dump, check counts

A backup set is the files sharing one UTC stamp in ``<dir>/daily/`` (and, once a week, as
hard links in ``<dir>/weekly/``):

- ``plx-<stamp>.dump``: ``pg_dump -Fc`` of the database, taken on an exported snapshot whose
  relations are all locked and checked against it first (``_hold``: a table swapped in after
  the snapshot would dump empty; the attempt is thrown away and tried again, ``_dump``), the
  transient tables (``transient``: unlogged stages, swap-in builds) left out: every
  schema's DDL (and the extensions), but no table data of the schemas named in
  ``PLX_BACKUP_PG_SCHEMA_ONLY`` (default ``search,ontology,raw_store``: ~100 GB, rebuilt from
  the captures by the projection build and the search follower; raw_store, the source
  systems' copies, by ``operating.pg.raw_sources sync`` from the source mirror, itself re-read
  from the Portal reporting API); set it empty for a full dump;
- ``state-<stamp>.tar.gz``: online SQLite backups (``sqlite3`` backup API on a read-only
  connection, consistent while the stores are in use; never a copy of a live WAL file) of
  the small state stores, never the large capture stores;
- ``config-<stamp>.tar.gz``: the configuration (``PLX_BACKUP_CONFIG_PATHS``) with modes,
  owners and times kept, holding only an allowlist (unit files and the Caddyfile whose text
  assigns no secret, ``_is_secret``); every other file is a secret-class file;
- ``secrets-<stamp>.tar.gpg``: those secret files, encrypted (``gpg --symmetric``, AES256)
  with the passphrase in ``PLX_BACKUP_SECRETS_PASSPHRASE_FILE``; without it they are left
  out and only listed (path, mode, size; never content or digest) in the manifest;
- ``manifest-<stamp>.json``: the exact row count of every table whose data is dumped (null:
  schema only), read in the same snapshot as the dump, and the size and sha256 of every
  file of the set. Written last: a set without a manifest is incomplete and is never
  restored or kept.

Rotation keeps the 4 newest daily sets and the 4 newest weekly sets (a weekly set is taken
when the newest weekly set is 7 days old or older, or there is none), then removes the
oldest sets while all of them together exceed ``PLX_BACKUP_MAX_GB`` (default 20; the newest
set is always kept). Disk guard: no set is started when the file system's free space,
less than twice the newest set's size plus ``PLX_BACKUP_MIN_FREE_GB`` (default 10) is free:
the guard follows the set's size (a set is a few MB; the dump of the big schemas is DDL only).
The restore test fails on a newest set older than ``PLX_BACKUP_MAX_AGE_HOURS`` (default 36): a
backup that stopped being taken is a failed backup.

Off-site copies (the owner chooses two destinations in other regions or providers, e.g. Azure
Blob and S3): set ``PLX_BACKUP_OFFSITE_HOOK`` to an executable; it runs once per new set with
the three file paths as arguments. A failing hook makes the run fail (exit 4) but keeps the
local set. Unset: the run reports ``offsite: not_configured``.

Settings (environment): ``PLX_PG_DSN`` (default ``postgresql:///plx``), ``PLX_BACKUP_DIR``
(default ``/data/backups``), ``PLX_STATE_DIR`` (default ``/data/plx-state``),
``PLX_BACKUP_STATE_FILES`` (comma-separated paths relative to the state dir, default
``STATE_FILES``; ``OPTIONAL_STATE_FILES`` are kept when present), ``PLX_BACKUP_EXTRA_FILES``
(comma-separated absolute paths kept when present, default ``EXTRA_FILES``),
``PLX_BACKUP_STATE_MAX_MB`` (a larger state file is refused: it is not a small store;
default ``STATE_MAX_MB``, 2048), ``PLX_BACKUP_LOCK_WAIT`` (pg_dump's lock wait, default ``300s``: a schema
change in progress fails the attempt, never hangs the night), ``PLX_BACKUP_RACE_WAIT_MIN`` (default
45, under the unit's 2 h with a dump of about an hour: how long attempts thrown away by a schema change are tried again, each
``PLX_BACKUP_RACE_POLL_S``, default 60, after the last; every race is in the manifest's
``pg_races``), ``PG_BIN`` (default
``/usr/lib/postgresql/17/bin``).

Exit codes: 0 ok; 1 failure; 3 a listed state store is missing or too large (the set is
still written without it); 4 off-site hook failed; 5 the disk guard refused the run (nothing
written); 6 the Postgres dump failed (the set is written without it). The DSN is never printed and never put
on a command line: pg_dump / pg_restore get it as PG* environment variables.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from typing import Any

import psycopg
from psycopg import sql

# The standalone offsite scripts also run without the release or psycopg.
# Keep their file checks in the stdlib-only module used by both uploaders.
if __name__ == "__main__" and not __package__:
    from offbox_copy import pg_artifacts_valid
else:
    from deploy.backup.offbox_copy import pg_artifacts_valid

STATE_FILES = (
    "console-journal.sqlite",                       # the console's actions journal
    "projection/ontology.sqlite.gap-inbox.sqlite",  # gaps, acks, visits, history
    "projection/CURRENT",                           # the generation served
    "projection/delta/CURRENT.json",                # the delta layers served
    "projection/delta/cycles.jsonl",
    "search/follow.json",
    "truth-check/status.json",
    "truth-check/report.md",
    "console-ticket-audit.jsonl",
    "reviews.sqlite",
    "case-runtime/originals.sqlite",
    "case-runtime/cases.sqlite",
    "case-runtime/cases.sqlite.cursors",
    "case-runtime/kind-confirmations.sqlite",
    "host/host.sqlite",
    "carried-cloud/host.sqlite",
    "session-replay.sqlite",
    "session-state-label.json",
    "host/cycle-children.json",
    "host/sharepoint-census.json",
    "ai-watcher/watcher.sqlite",                    # the AI watcher's items and their states
    "ai-watcher/switch.json",                       # the owner's on/off for the watcher
)
# Kept when present, never a problem when absent (written on first use).
OPTIONAL_STATE_FILES = (
    "actions.sqlite",           # the case console's action records
    "actions/journal.jsonl",    # card actions' journal
    "feedback/feedback.sqlite",  # the readers' feedback (operator_api.feedback)
    "work-log/work-log.sqlite",  # the work log (operator_api.work_log)
    "view-as/audit.jsonl",       # the owner's view-as audit (operator_api.view_as)
    "notebook/notebook.sqlite",  # the data notebook (operator_api.notebook)
    # the record door (operating.record_door.local, security plan v4): the key table holds
    # only WRAPPED data keys (without them every sealed value is lost); the door's state
    # (freezes, grants, signing keys first seen) and its hash-chained audit. Its interim
    # KEKs are under /etc/plx/record-door (CONFIG_PATHS): the encrypted secrets archive
    "record-door/keys.sqlite",
    "record-door/state.sqlite",
    "record-door/audit.jsonl",
)
# The stores of what people and Ask make (OWNER-ASKS 28/29, 12-15: none was backed up): the
# files Ask wrote and the uploads (``operating.instruct_files``), the living docs
# (``operator_api.living_docs``), the Assist documents (``operating.assist_doc_prep``) and the
# shared items with their co-editing updates, comments and versions (``shared-items``). Every
# file under each, SQLite stores by the online backup API; absent until first use. The API
# keeps ``instruct`` and ``ask_docs`` private to its own user (0700/0600): the root pre-step
# ``stage_private_state.sh`` copies them for this run (``PRIVATE_STAGE``); a file that is
# still unreadable is a problem (``state_unreadable``), never a quiet omission.
SQLITE_SIDE_FILES = ("-wal", "-shm", "-journal")
MADE_STORES = ("instruct", "ask_docs", "assist-docs", "shared-items")
PRIVATE_STAGE = "private-state"   # under ROOT_SECRETS_DIR
# Outside the state dir, kept when present: the app's own data dir (feedback.jsonl, the
# known readers, test records; ``operator_api.backend.DEFAULT_DATA_DIR``). A directory
# stands for every file under it; ``~`` is the unit user's home.
EXTRA_FILES = ("${XDG_STATE_HOME:-~/.local/state}/plx-workbench-app",)
CONFIG_PATHS = ("~/.config/plx", "/etc/plx", "/etc/systemd/system/plx-*")
# The allowlist of config files that may stay plain: unit files and the Caddyfile, which
# name env files, never values (still screened for assigned secrets, ``_is_secret``). Every
# other file (JSON, .conf drop-ins, env files, anything unfamiliar) is held back as a
# secret: encrypted with the passphrase, else listed only. The name screen below is a
# second check, never the confidentiality boundary (OPS-003).
PLAIN_SUFFIXES = (".service", ".timer", ".path", "Caddyfile")
# Also on the allowlist, because a restore needs them and the host keeps no secrets
# passphrase: systemd drop-ins (``<unit>.d/*.conf``) and the named reader-policy files.
# Each is still screened for assigned secrets, and a restore-needed file the screen holds
# back (or that cannot be read) fails the backup when nothing encrypts it (exit 7).
DROPIN_DIRS = (".service.d", ".timer.d", ".path.d", ".socket.d", ".mount.d")
POLICY_JSON = ("host.json", "employee_policy.json", "portal_access.json")
POLICY_JSON_SUFFIX = "_audience.json"
# An assigned secret: an env-style name (``PLX_X_API_KEY=``, ``"PLX_PG_DSN":``) or a JSON
# field named as a secret (``"password":``, ``"client_secret":``); a policy's
# ``company_key`` (a scope name) is not one.
_SECRET_LINE = re.compile(
    rb"[A-Z0-9_]*(?:KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|DSN)[A-Z0-9_]*[\"']?\s*[=:]"
    rb"|(?i:[\"']?[a-z0-9_.-]*(?:password|passwd|passphrase|secret|token|api[_-]?key|apikey"
    rb"|dsn|credentials?|private[_-]?key|authorization|bearer)[a-z0-9_.-]*[\"']?\s*[=:])"
    rb"|(?i:bearer\s+[a-z0-9._~+/=-]{8,})|-----BEGIN [A-Z ]*PRIVATE KEY-----")
# A DSN assignment whose value carries no password (``postgresql:///plx``, a host and user
# only) is a locator, not a secret; the unit files name one (OPS-003 re-check).
_DSN_ASSIGN = re.compile(
    rb"(?i:(?:[a-z0-9_]*dsn)[\"']?\s*[=:]\s*[\"']?(postgres(?:ql)?://[^\s\"'@]*(?:@[^\s\"'/]*)?"
    rb"[^\s\"']*|[^\s\"']*))")


def _passwordless_dsn(value: bytes) -> bool:
    """A postgres URL or keyword DSN with no ``user:pass@`` and no ``password=`` anywhere."""
    low = value.lower()
    if b"password" in low or b"passwd" in low or b"%" in low and b"pass" in low:
        return False
    if low.startswith((b"postgres://", b"postgresql://")):
        authority = value.split(b"://", 1)[1].split(b"/", 1)[0].split(b"?", 1)[0]
        return b":" not in authority.rsplit(b"@", 1)[0] if b"@" in authority else True
    return bool(value) and b"://" not in value


def _secret_text(data: bytes) -> bool:
    """Whether the text assigns a secret; a password-free DSN assignment does not count."""
    for line in data.splitlines():
        if not _SECRET_LINE.search(line):
            continue
        rest, hit = line, _DSN_ASSIGN.search(line)
        if hit and _passwordless_dsn(hit.group(1)):
            rest = line[:hit.start()] + line[hit.end():]
            if not _SECRET_LINE.search(rest):
                continue
        return True
    return False


KEEP_DAILY, KEEP_WEEKLY = 4, 4   # daily 7 -> 4 (11-18: /data room; the newest daily also goes to a Spark)
WEEK = dt.timedelta(days=7)
STATE_MAX_MB = 2048   # measured: see backup(); a larger listed store is refused and said
_STAMP = re.compile(r"^manifest-(\d{8}T\d{6}Z)\.json$")
_PART = re.compile(r"^(?:plx|state|config|secrets)-(\d{8}T\d{6}Z)\.(?:dump|tar\.gz|tar\.gpg)$")


def _env(name: str, default: str) -> str:
    return os.environ.get(name) or default


def _env_keep(name: str, default: str) -> str:
    """As ``_env``, but a variable set empty stays empty (an empty list is a setting)."""
    value = os.environ.get(name)
    return default if value is None else value


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _pg_bin(tool: str) -> str:
    return str(Path(_env("PG_BIN", "/usr/lib/postgresql/17/bin")) / tool)


# -- sealing (data class ``backup``, operating/crypto/filestream.py) ------------------------
# ``PLX_BACKUP_ENCRYPT``: ``off`` (the default today) or ``on``; any other value fails the run
# before anything is written. ``on`` seals the dump, the state archive and the config archive
# (same file names; the manifest's ``sealed`` names each sealed file with its plaintext size
# and digest) for the recipient in ``PLX_BACKUP_RECIPIENT`` (a plx-recipient/v1 file: the
# backup class's KMS public key). Sealing needs only the public key (no KMS call, so the
# backup job cannot open old backups); the restore test opens through the recipient's KMS key
# (the server role). The secrets archive stays gpg (its own passphrase and escrow).
ENCRYPT_SWITCH = "PLX_BACKUP_ENCRYPT"
RECIPIENT_FILE = "PLX_BACKUP_RECIPIENT"


def _filestream():
    root = str(Path(__file__).resolve().parents[2])
    if root not in sys.path:   # run as a script from deploy/backup: the release root
        sys.path.insert(0, root)
    from operating.crypto import filestream
    return filestream


def seal_recipient(required: bool = False):
    """The recipient files are sealed for, or None while the switch is off
    (``filestream.switch_recipient``, the one reading of the switch); any refusal is a
    ValueError here (the run fails before anything is written)."""
    fs = _filestream()
    try:
        return fs.switch_recipient(ENCRYPT_SWITCH, RECIPIENT_FILE, required=required)
    except fs.SealedFileError as exc:
        raise ValueError(f"backup sealing: {exc}") from exc


@contextlib.contextmanager
def _target(path: Path, recipient: Any, sealed: dict[str, Any]):
    """A writable file for one part of the set (0600, fsynced): plain, or sealed with the
    file name as its label (a sealed file opens only as the part it was written as)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as out:
        if recipient is None:
            yield out
        else:
            writer = _filestream().SealWriter(out.write, recipient, path.name)
            yield writer
            sealed[path.name] = writer.close().as_manifest()
        out.flush()
        os.fsync(out.fileno())


@contextlib.contextmanager
def plain_reader(path: Path, recipient: Any, info: dict[str, Any]):
    """The plaintext of a set file as a readable OS pipe (for pg_restore's stdin, tarfile,
    ssh): opened chunk by chunk, each authenticated, in a thread. ``recipient`` None: the
    file itself. After the block, ``info`` holds the opened ``StreamInfo`` (``info['error']``
    the failure: a file that did not open whole is never a pass)."""
    if recipient is None:
        with path.open("rb") as handle:
            yield handle
        return
    fs = _filestream()
    rfd, wfd = os.pipe()

    def pump() -> None:
        try:
            with path.open("rb") as src, os.fdopen(wfd, "wb") as sink:
                info["stream"] = fs.open_stream(src, sink.write, recipient, path.name)
        except BrokenPipeError:
            info.setdefault("error", "reader_stopped")
        except Exception as exc:   # noqa: BLE001 - surfaced to the caller as info['error']
            info["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    worker = threading.Thread(target=pump, daemon=True)
    worker.start()
    reader = os.fdopen(rfd, "rb")
    try:
        yield reader
    finally:
        reader.close()
        worker.join()


def _is_sqlite(path: Path) -> bool:
    with path.open("rb") as handle:
        return handle.read(16) == b"SQLite format 3\x00"


# Transient tables: a job's own working tables, made and dropped (or swapped in) by the job,
# never backed up: neither dumped (``--exclude-table``, by exact name) nor locked (``_hold``)
# nor counted (``table_counts``, so the restore test's counted set is the dumped set). One
# rule, read from the catalog under the dump's snapshot (``_catalog``), never a list of names:
#   * an UNLOGGED table (``relpersistence = 'u'``): Postgres itself keeps no promise for its
#     rows (empty after any crash), so nothing may depend on them; every job's stage is one
#     (12-19: plx-history-pull's DROP of biz.page_items_stage_history queued behind our hold
#     and pg_dump's LOCK TABLE behind the DROP: two nights without a dump);
#   * a table built beside the one it replaces (``operating/pg/raw_sources.py``
#     ``NEXT_SUFFIX``, logged; a test keeps the two equal; 12-14: pg_dump waited 300 s on one);
# unless a kept object needs its definition (a view's or policy's rule, a constraint, a
# trigger, a default, an inheritance or partition link, a function body): it is then kept,
# so a restore never misses a definition a kept one names. A sequence owned by a transient
# table goes with it. No migration may make an unlogged table (a test checks): a restore
# leaves the unlogged ones out, and every job makes its own stage.
TRANSIENT_TABLE_SUFFIXES = ("__next",)
# The relations whose definitions a dump reads after its snapshot (tables, views,
# materialized views): ``_hold`` locks and checks them all; only tables are counted.
TABLE_KINDS = ("r", "p")
HELD_KINDS = ("r", "p", "v", "m")
_LISTED_KINDS = ("r", "p", "v", "m", "S")


def transient(name: str, persistence: str = "p", needed: bool = False) -> bool:
    """The one rule (above) for a table: ``persistence`` its ``relpersistence``; ``needed``
    whether a kept object needs its definition."""
    return not needed and (persistence == "u" or name.endswith(TRANSIENT_TABLE_SUFFIXES))


# Every relation outside the system schemas, under the snapshot: oid, schema, name, file
# node, kind, persistence, whether an object outside it needs its definition (a dependency
# of a rule, policy, constraint, trigger, default, extended statistic, or any other object
# than a relation or type; an inheritance or partition link either way), the owning table
# of a sequence.
_CATALOG_SQL = """
WITH rel AS (
  SELECT c.oid, n.nspname, c.relname, c.relfilenode, c.relkind, c.relpersistence
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE c.relkind = ANY(%(kinds)s) AND n.nspname NOT IN ('pg_catalog', 'information_schema')
    AND n.nspname NOT LIKE 'pg_toast%%' AND n.nspname NOT LIKE 'pg_temp%%'),
needs AS (
  SELECT d.refobjid AS needed, CASE d.classid
      WHEN 'pg_rewrite'::regclass THEN (SELECT ev_class FROM pg_rewrite WHERE oid = d.objid)
      WHEN 'pg_policy'::regclass THEN (SELECT polrelid FROM pg_policy WHERE oid = d.objid)
      WHEN 'pg_constraint'::regclass THEN (SELECT conrelid FROM pg_constraint WHERE oid = d.objid)
      WHEN 'pg_trigger'::regclass THEN (SELECT tgrelid FROM pg_trigger WHERE oid = d.objid)
      WHEN 'pg_attrdef'::regclass THEN (SELECT adrelid FROM pg_attrdef WHERE oid = d.objid)
      WHEN 'pg_statistic_ext'::regclass
        THEN (SELECT stxrelid FROM pg_statistic_ext WHERE oid = d.objid)
      ELSE 0 END AS needer
  FROM pg_depend d
  WHERE d.refclassid = 'pg_class'::regclass AND d.refobjid IN (SELECT oid FROM rel)
    AND d.classid NOT IN ('pg_class'::regclass, 'pg_type'::regclass)
  UNION ALL SELECT inhparent, inhrelid FROM pg_inherits
  UNION ALL SELECT inhrelid, inhparent FROM pg_inherits)
SELECT r.oid, r.nspname, r.relname, r.relfilenode, r.relkind, r.relpersistence,
  EXISTS (SELECT 1 FROM needs x WHERE x.needed = r.oid AND x.needer IS DISTINCT FROM r.oid),
  CASE WHEN r.relkind = 'S' THEN (SELECT min(d.refobjid) FROM pg_depend d
      WHERE d.classid = 'pg_class'::regclass AND d.objid = r.oid
        AND d.refclassid = 'pg_class'::regclass AND d.deptype IN ('a', 'i')) END
FROM rel r ORDER BY 2, 3"""


def _catalog(conn: psycopg.Connection
             ) -> tuple[list[tuple[int, str, str, int, str]], list[tuple[str, str]]]:
    """The kept relations ``(oid, schema, name, filenode, kind)`` and the transient ones
    ``(schema, name)`` (tables and their sequences), as the transaction's snapshot sees them
    (``filenode``: the snapshot's ``relfilenode``, 0 for a relation without storage)."""
    rows = conn.execute(_CATALOG_SQL, {"kinds": list(_LISTED_KINDS)}).fetchall()
    gone = {int(oid) for oid, _s, name, _f, kind, persistence, needed, _o in rows
            if kind in TABLE_KINDS and transient(name, persistence, needed)}
    kept, left_out = [], []
    for oid, schema, name, node, kind, _p, _n, owner in rows:
        if int(oid) in gone or (owner is not None and int(owner) in gone):
            left_out.append((schema, name))
        else:
            kept.append((int(oid), schema, name, int(node), kind))
    return kept, left_out


def _pattern(schema: str, name: str) -> str:
    """A pg_dump pattern naming exactly ``schema.name`` (inside double quotes every pattern
    character is literal; a double quote is doubled)."""
    return ".".join('"' + part.replace('"', '""') + '"' for part in (schema, name))


def _exclude_transient(left_out: list[tuple[str, str]]) -> list[str]:
    """pg_dump's arguments leaving out the transient relations, by exact name: pg_dump reads
    the catalog under the same snapshot, so it lists exactly these."""
    return [f"--exclude-table={_pattern(schema, name)}" for schema, name in left_out]


def _relations(conn: psycopg.Connection, kinds: tuple[str, ...]
               ) -> list[tuple[int, str, str, int]]:
    """``(oid, schema, name, filenode)`` of every kept relation of ``kinds`` (``_catalog``)."""
    return [(oid, schema, name, node) for oid, schema, name, node, kind in _catalog(conn)[0]
            if kind in kinds]


def table_counts(conn: psycopg.Connection, *,
                 skip_schemas: list[str] | tuple[str, ...] = ()) -> dict[str, int | None]:
    """Exact row count of every ordinary table outside the system schemas, without the
    transient tables (``transient``); None for a table of ``skip_schemas`` (its data is not
    dumped: not counted)."""
    return {f"{schema}.{name}": None if schema in skip_schemas else conn.execute(
        sql.SQL("SELECT count(*) FROM {}.{}").format(sql.Identifier(schema),
                                                     sql.Identifier(name))).fetchone()[0]
        for _oid, schema, name, _node in _relations(conn, TABLE_KINDS)}


# libpq connection keywords -> the environment variables libpq reads (the DSN is handed to
# pg_dump / pg_restore through the environment, never on the command line, where any
# local user could read it from the process list).
_LIBPQ_ENV = {
    "host": "PGHOST", "hostaddr": "PGHOSTADDR", "port": "PGPORT", "dbname": "PGDATABASE",
    "user": "PGUSER", "password": "PGPASSWORD", "passfile": "PGPASSFILE",
    "service": "PGSERVICE", "options": "PGOPTIONS", "application_name": "PGAPPNAME",
    "sslmode": "PGSSLMODE", "sslrootcert": "PGSSLROOTCERT", "sslcert": "PGSSLCERT",
    "sslkey": "PGSSLKEY", "sslcrl": "PGSSLCRL", "requiressl": "PGREQUIRESSL",
    "connect_timeout": "PGCONNECT_TIMEOUT", "target_session_attrs": "PGTARGETSESSIONATTRS",
    "channel_binding": "PGCHANNELBINDING", "gssencmode": "PGGSSENCMODE",
    "krbsrvname": "PGKRBSRVNAME", "sslsni": "PGSSLSNI", "load_balance_hosts": "PGLOADBALANCEHOSTS",
}


def _pg_env(dsn: str) -> dict[str, str]:
    """The process environment for a libpq tool connecting to ``dsn``: the inherited
    environment without any PG* variable, plus the DSN's keywords as PG* variables. An
    unknown keyword is refused rather than dropped."""
    parts = psycopg.conninfo.conninfo_to_dict(dsn)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    for name, value in parts.items():
        if name not in _LIBPQ_ENV:
            raise ValueError(f"dsn_keyword_unsupported:{name}")
        env[_LIBPQ_ENV[name]] = str(value)
    return env


# The dump's own sessions (the snapshot holder and pg_dump) must outlive a slow, niced run:
# no idle-in-transaction kill while pg_dump works on the exported snapshot, no statement cap.
# Set for these sessions only, never on the server.
DUMP_SESSION_OPTIONS = "-c idle_in_transaction_session_timeout=0 -c statement_timeout=0"


def _dump_env(dsn: str) -> dict[str, str]:
    env = _pg_env(dsn)
    env["PGOPTIONS"] = (env.get("PGOPTIONS", "") + " " + DUMP_SESSION_OPTIONS).strip()
    return env


def _schema_only() -> list[str]:
    return [x.strip() for x in _env_keep("PLX_BACKUP_PG_SCHEMA_ONLY", "search,ontology,raw_store")
            .split(",") if x.strip()]


class DumpRace(RuntimeError):
    """A schema change met the dump between its snapshot and its locks: a relation it
    lists was dropped or swapped, or its lock was not free within the lock wait. The
    attempt is thrown away whole and tried again (``_dump``); never a dump of a table
    whose rows its snapshot cannot see (a swapped-in table would dump empty)."""


LOCK_BATCH = 500


def _hold(conn: psycopg.Connection, lock_wait: str) -> int:
    """Lock every relation the dump reads (ACCESS SHARE, ``HELD_KINDS``), in the snapshot's
    transaction, then check each name still names the relation the snapshot lists. Held
    until the dump ends, so no DDL lands on them after this; one that landed between the
    snapshot and here is found (a changed or missing oid, or a new file node: a TRUNCATE or
    rewrite) and raises ``DumpRace``. The
    number of relations held."""
    listed = _relations(conn, HELD_KINDS)
    conn.execute(sql.SQL("SET LOCAL lock_timeout = {}").format(sql.Literal(lock_wait)))
    try:
        for at in range(0, len(listed), LOCK_BATCH):
            conn.execute(sql.SQL("LOCK TABLE {} IN ACCESS SHARE MODE").format(sql.SQL(", ").join(
                sql.Identifier(schema, name)
                for _oid, schema, name, _node in listed[at:at + LOCK_BATCH])))
    except psycopg.errors.LockNotAvailable as exc:
        raise DumpRace(f"lock_not_free_within:{lock_wait}") from exc
    except psycopg.errors.UndefinedTable as exc:
        raise DumpRace("relation_dropped_after_snapshot") from exc
    except psycopg.errors.DeadlockDetected as exc:   # a DDL job waiting on a held one
        raise DumpRace("deadlock_with_ddl") from exc
    conn.execute("SET LOCAL lock_timeout = 0")
    # to_regclass and pg_relation_filenode read the catalog as it is now (not the snapshot):
    # a swap shows as a new oid; a TRUNCATE (or any rewrite: VACUUM FULL, CLUSTER, ALTER
    # TABLE ... TYPE), not MVCC-safe, keeps the oid but shows a new file node, and the
    # snapshot would read that table empty
    moved, first_moved, rewritten, first_rewritten = conn.execute(
        "SELECT count(*) FILTER (WHERE m), min(s.q) FILTER (WHERE m), "
        "count(*) FILTER (WHERE NOT m AND r), min(s.q) FILTER (WHERE NOT m AND r) "
        "FROM unnest(%s::oid[], %s::text[], %s::oid[]) AS s(oid, q, node), "
        "LATERAL (SELECT to_regclass(s.q) IS DISTINCT FROM s.oid AS m, "
        "coalesce(pg_relation_filenode(s.oid), 0) IS DISTINCT FROM s.node AS r) x",
        ([oid for oid, _s, _n, _f in listed],
         [sql.Identifier(schema, name).as_string(conn) for _o, schema, name, _f in listed],
         [node for _o, _s, _n, node in listed])
    ).fetchone()
    if moved:
        raise DumpRace(f"relation_swapped_after_snapshot:{moved} (first {first_moved})")
    if rewritten:
        raise DumpRace(f"relation_rewritten_after_snapshot:{rewritten} "
                       f"(first {first_rewritten})")
    return len(listed)


def _dump_once(dsn: str, target: Path, recipient: Any, sealed: dict[str, Any],
               skip: list[str]) -> dict[str, int | None]:
    """One attempt: the snapshot, its relations held (``_hold``), the counts, pg_dump."""
    lock_wait = _env("PLX_BACKUP_LOCK_WAIT", "300s")
    with psycopg.connect(dsn, application_name="plx-backup", autocommit=True) as conn:
        conn.execute("SET idle_in_transaction_session_timeout = 0")
        conn.execute("SET statement_timeout = 0")
        conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        try:
            snapshot = conn.execute("SELECT pg_export_snapshot()").fetchone()[0]
            _hold(conn, lock_wait)
            counts = table_counts(conn, skip_schemas=skip)
            argv = [_pg_bin("pg_dump"), "-Fc", "--snapshot", snapshot,
                    f"--lock-wait-timeout={lock_wait}", *_exclude_transient(_catalog(conn)[1]),
                    *(f"--exclude-table-data={schema}.*" for schema in skip)]
            _run_pg_dump(argv, dsn, target, recipient, sealed)
        finally:
            if not conn.closed and not conn.broken:
                conn.execute("ROLLBACK")
    return counts


def _run_pg_dump(argv: list[str], dsn: str, target: Path, recipient: Any,
                 sealed: dict[str, Any]) -> None:
    """pg_dump to ``target`` (sealed for ``recipient``), its stderr passed through. Exit 0
    or: ``DumpRace`` when it failed in its own LOCK TABLE (pg_dump says the query; a DDL
    request queued between our locks and its own), else ``CalledProcessError``."""
    tail: list[str] = []

    def relay(stream: Any) -> None:
        for raw in iter(stream.readline, b""):
            line = raw.decode("utf-8", "replace")
            sys.stderr.write(line)
            tail.append(line)
            del tail[:-40]
        sys.stderr.flush()

    proc = subprocess.Popen([*argv, *(["-f", str(target)] if recipient is None else [])],
                            stdin=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            stdout=subprocess.PIPE if recipient is not None else None,
                            env=_dump_env(dsn))
    relayer = threading.Thread(target=relay, args=(proc.stderr,), daemon=True)
    relayer.start()
    try:
        if recipient is None:
            code = proc.wait()
        else:
            with _target(target, recipient, sealed) as out:
                for block in iter(lambda: proc.stdout.read(1 << 20), b""):
                    out.write(block)
                code = proc.wait()
                if code != 0:   # a failed dump is never sealed as a whole one
                    raise subprocess.CalledProcessError(code, [argv[0]])
        if code != 0:
            raise subprocess.CalledProcessError(code, [argv[0]])
    except subprocess.CalledProcessError as exc:
        relayer.join()
        if any("Query was: LOCK TABLE" in line for line in tail):
            raise DumpRace(f"pg_dump_lock_not_free_within:{argv_lock_wait(argv)}") from exc
        raise
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        relayer.join()
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()


def argv_lock_wait(argv: list[str]) -> str:
    return next((a.split("=", 1)[1] for a in argv if a.startswith("--lock-wait-timeout=")), "?")


def _dump(dsn: str, target: Path, recipient: Any = None,
          sealed: dict[str, Any] | None = None,
          races: list[dict[str, str]] | None = None,
          sleep: Any = time.sleep) -> dict[str, int | None]:
    """pg_dump -Fc on a snapshot exported by a REPEATABLE READ transaction that also counts
    every table whose data is dumped, so the counts describe exactly the dumped data. Every
    relation the dump reads is locked and checked against the snapshot first (``_hold``).
    The tables of the ``_schema_only`` schemas are dumped without data (count: None); the
    transient tables (``transient``) not at all. With a ``recipient`` the
    dump streams from pg_dump's stdout into the sealed file: no plaintext copy on any disk.

    A schema change met (``DumpRace``) throws the attempt away and tries again after
    ``PLX_BACKUP_RACE_POLL_S`` (default 60) while ``PLX_BACKUP_RACE_WAIT_MIN`` (default 45)
    lasts from the first try: the DDL jobs yield to a running backup
    (``ontology.window_lock.wait_while_running``), so the next attempt finds them stopped.
    Every race goes into ``races`` (the manifest's ``pg_races``) and to stderr; past the
    wait the last one is raised (the run fails, exit 6)."""
    skip = _schema_only()
    sealed = sealed if sealed is not None else {}
    races = races if races is not None else []
    poll = float(_env("PLX_BACKUP_RACE_POLL_S", "60"))
    deadline = time.monotonic() + float(_env("PLX_BACKUP_RACE_WAIT_MIN", "45")) * 60
    while True:
        try:
            return _dump_once(dsn, target, recipient, sealed, skip)
        except DumpRace as race:
            target.unlink(missing_ok=True)
            sealed.pop(target.name, None)
            races.append({"at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                          "why": str(race)})
            last = time.monotonic() + poll > deadline
            print(json.dumps({"backup_pg_race": str(race), "attempt": len(races),
                              "next": "fail" if last else f"retry in {poll:g} s"}),
                  file=sys.stderr, flush=True)
            if last:
                raise DumpRace(f"{race} ({len(races)} attempts)") from race
            sleep(poll)


def _copy_one(source: Path, out: Path) -> str:
    """A consistent copy of ``source`` at ``out``: an SQLite store by the online backup API on
    a read-only connection (never the live file or its WAL), any other file as it is."""
    out.parent.mkdir(parents=True, exist_ok=True)
    if _is_sqlite(source):
        src = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=60)
        dst = sqlite3.connect(out)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        return "sqlite"
    shutil.copy2(source, out)
    return "file"


def _extra_files(extra: list[str] | tuple[str, ...]) -> list[Path]:
    """The ``extra`` paths as files: ``~`` and ``$VARS`` expanded (``${XDG_STATE_HOME:-~/..}``
    falls back when unset), a directory as every regular file under it (SQLite ``-wal`` and
    ``-shm`` files left out: the online backup of the database holds their pages), only
    absolute paths."""
    out: list[Path] = []
    for raw in extra:
        text = raw
        if text.startswith("${XDG_STATE_HOME:-") and "}" in text:
            fallback, _, rest = text[len("${XDG_STATE_HOME:-"):].partition("}")
            text = (os.environ.get("XDG_STATE_HOME") or fallback) + rest
        path = Path(os.path.expanduser(os.path.expandvars(text)))
        if not path.is_absolute():
            continue
        if path.is_dir():
            out += sorted(p for p in path.rglob("*") if p.is_file() and not p.is_symlink()
                          and not p.name.endswith(("-wal", "-shm", "-journal")))
        else:
            out.append(path)
    return out


def _private_stage(directory: Path | None = None) -> Path | None:
    """The copy of the private stores the root pre-step made for this run
    (``stage_private_state.sh``): None unless it is this user's and fresh."""
    d = (directory or Path(os.environ.get("PLX_BACKUP_ROOT_SECRETS_DIR", ROOT_SECRETS_DIR))) \
        / PRIVATE_STAGE
    try:
        st = d.lstat()
    except OSError:
        return None
    if not d.is_dir() or d.is_symlink() or st.st_uid != os.getuid() \
            or time.time() - st.st_mtime > ROOT_SECRETS_MAX_AGE:
        return None
    return d


def _store_files(state_dir: Path, stores: list[str] | tuple[str, ...],
                 stage: Path | None) -> tuple[list[tuple[str, Path]], dict[str, Any], list[str]]:
    """Every file of each made store (``MADE_STORES``) as (state-relative name, source): from
    the root pre-step's copy when it holds the store, else the live store (SQLite ``-wal``,
    ``-shm`` and ``-journal`` files, lock files and a writer's ``.tmp`` files left out: the
    online backup holds their pages). Also where each store was read, and the problems: a store
    that exists but cannot be listed, or a file that cannot be read."""
    found: list[tuple[str, Path]] = []
    counts: dict[str, Any] = {}
    problems: list[str] = []
    for store in stores:
        if Path(store).is_absolute() or ".." in Path(store).parts:
            problems.append(f"state_path_invalid:{store}")
            continue
        staged = stage / store if stage is not None else None
        root = staged if staged is not None and staged.is_dir() else state_dir / store
        if not root.exists():
            continue    # not used yet on this host
        try:
            paths = sorted(p for p in root.rglob("*") if p.is_file() and not p.is_symlink()
                           and not p.name.endswith((*SQLITE_SIDE_FILES, ".lock", ".tmp")))
            # a sub-directory rglob could not enter is skipped by rglob without a word
            for sub in [root, *(p for p in root.rglob("*") if p.is_dir())]:
                os.listdir(sub)
        except OSError as exc:
            problems.append(f"state_unreadable:{store}:{type(exc).__name__}")
            continue
        for path in paths:
            rel = f"{store}/{path.relative_to(root)}"
            if not os.access(path, os.R_OK):
                problems.append(f"state_unreadable:{rel}")
                continue
            found.append((rel, path))
        counts[store] = {"read_from": "stage" if root == staged else "live"}
    return found, counts, problems


def _state_tar(state_dir: Path, files: list[str], target: Path, max_bytes: int, *,
               optional: list[str] | tuple[str, ...] = (),
               extra: list[str] | tuple[str, ...] = (), recipient: Any = None,
               sealed: dict[str, Any] | None = None,
               stores: list[str] | tuple[str, ...] = (),
               made: dict[str, Any] | None = None) -> tuple[dict[str, Any], list[str]]:
    """The listed state files (relative to ``state_dir``; ``optional`` ones only when
    present), every file of the made ``stores`` (``_store_files``; their counts into
    ``made``) and the ``extra`` absolute paths when present (archived as ``extra/<path>``).
    The consistent copies are staged under ``PLX_BACKUP_PLAIN_STAGE`` (default: beside the
    set; with sealing on, point it at the data volume or a tmpfs so no plaintext copy touches
    the backup disk) and the archive streams into the (sealed) target."""
    included: dict[str, Any] = {}
    store_files, store_counts, problems = _store_files(state_dir, stores, _private_stage())
    if made is not None:
        made.update(store_counts)
    wanted = [(rel, state_dir / rel, False) for rel in files] + \
        [(rel, state_dir / rel, True) for rel in optional if rel not in files] + \
        [(rel, path, False) for rel, path in store_files] + \
        [("extra/" + str(path).lstrip("/"), path, True) for path in _extra_files(extra)]
    stage = Path(_env("PLX_BACKUP_PLAIN_STAGE", str(target.parent)))
    with tempfile.TemporaryDirectory(prefix="plx-state-", dir=stage) as tmp:
        staged = Path(tmp)
        for rel, source, may_lack in wanted:
            if Path(rel).is_absolute() or ".." in Path(rel).parts:
                problems.append(f"state_path_invalid:{rel}")
                continue
            if not source.is_file():
                if not may_lack:
                    problems.append(f"state_missing:{rel}")
                continue
            size = source.stat().st_size
            if size > max_bytes:
                problems.append(f"state_too_large:{rel}:{size}")
                continue
            out = staged / rel
            kind = _copy_one(source, out)
            included[rel] = {"kind": kind, "source_bytes": size,
                             "backup_bytes": out.stat().st_size, "sha256": _sha256(out)}
        # each store's count is what the archive holds (the restore test checks it)
        for store, info in store_counts.items():
            info["files"] = sum(1 for rel in included if rel.startswith(store + "/"))
        with _target(target, recipient, sealed if sealed is not None else {}) as out:
            with tarfile.open(fileobj=out, mode="w|gz") as tar:
                for rel in sorted(included):
                    tar.add(staged / rel, arcname=rel)
    return included, problems


def _restore_needed(path: Path) -> bool:
    """A file on the plain allowlist (units, Caddyfile, drop-ins, named policy files): a
    restore needs it, so leaving it out is a failure, not a quiet omission."""
    name = path.name
    if name.endswith(PLAIN_SUFFIXES):
        return True
    if name.endswith(".conf") and path.parent.name.endswith(DROPIN_DIRS):
        return True
    return name in POLICY_JSON or name.endswith(POLICY_JSON_SUFFIX)


def _is_secret(path: Path) -> bool:
    """A config file that may hold a secret: any file off the allowlist (``_restore_needed``),
    or one whose text assigns a key, secret, token, password, credential or DSN, or that
    cannot be read to tell (fail closed)."""
    if not _restore_needed(path):
        return True
    try:
        return _secret_text(path.read_bytes())
    except OSError:
        return True


def _config_files(patterns: list[str]) -> list[Path]:
    """Every regular file (and directory, for its mode) under the configured paths."""
    import glob

    found: list[Path] = []
    for pattern in patterns:
        for top in sorted(glob.glob(os.path.expanduser(pattern))):
            top_path = Path(top)
            if top_path.is_symlink() or not top_path.exists():
                continue
            found.append(top_path)
            if top_path.is_dir():
                for dirpath, dirnames, filenames in os.walk(top_path):
                    dirnames.sort()
                    for name in sorted(dirnames + filenames):
                        found.append(Path(dirpath) / name)
    return found


ROOT_SECRETS_DIR = "/run/plx-backup"
ROOT_SECRETS_MAX_AGE = 2 * 3600


def _root_staged(directory: Path | None = None) -> tuple[Path | None, set[str]]:
    """The archive the root pre-step (``root_secrets.sh``) staged: (archive, listed paths), or
    (None, empty) unless both files exist, belong to this user and are fresh."""
    d = directory or Path(os.environ.get("PLX_BACKUP_ROOT_SECRETS_DIR", ROOT_SECRETS_DIR))
    arc, lst = d / "root-secrets.tar.gpg", d / "root-secrets.list"
    try:
        for f in (arc, lst):
            st = f.stat()
            if st.st_uid != os.getuid() or time.time() - st.st_mtime > ROOT_SECRETS_MAX_AGE:
                return None, set()
        return arc, {x.strip() for x in lst.read_text().splitlines() if x.strip()}
    except OSError:
        return None, set()


def _config_tar(patterns: list[str], target: Path, secrets_target: Path,
                passphrase_file: str | None, recipient: Any = None,
                sealed: dict[str, Any] | None = None) -> dict[str, Any]:
    """The configuration as a tar (absolute paths without the leading slash; mode, owner and
    times kept) without secret-bearing files; those go encrypted into ``secrets_target``
    when a passphrase file is set, else are only listed (path, mode, size)."""
    plain: list[Path] = []
    secret: list[Path] = []
    unreadable: list[str] = []
    for path in _config_files(patterns):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            continue
        if path.is_file():
            if not os.access(path, os.R_OK):
                unreadable.append(str(path))
                continue
            (secret if _is_secret(path) else plain).append(path)
        else:
            plain.append(path)
            if not os.access(path, os.R_OK | os.X_OK):
                # its files cannot even be listed (11-18: /etc/plx/bak, 0700 root): missing
                # unless the root step carried the whole directory (a trailing slash)
                unreadable.append(str(path).rstrip("/") + "/")

    def add(tar: tarfile.TarFile, path: Path) -> None:
        tar.add(path, arcname=str(path).lstrip("/"), recursive=False)

    with _target(target, recipient, sealed if sealed is not None else {}) as out:
        with tarfile.open(fileobj=out, mode="w|gz") as tar:
            for path in plain:
                add(tar, path)
    listed = [{"path": str(p), "mode": oct(p.stat().st_mode & 0o7777),
               "bytes": p.stat().st_size} for p in secret]
    out: dict[str, Any] = {"plain_files": sum(1 for p in plain if p.is_file()),
                           "secret_files": listed, "unreadable": unreadable,
                           "secrets": "omitted"}
    # restore-needed files that did not reach the plain archive; encrypted ones are kept
    staged, staged_paths = _root_staged() if passphrase_file else (None, set())
    unreadable_left = [u for u in unreadable if u not in staged_paths]
    # a restore-needed file the run could not read and the root step did not stage is always
    # missing (exit 7), passphrase or not; readable secret files are covered by a passphrase
    covered = [] if (secret and passphrase_file) else [str(p) for p in secret if _restore_needed(p)]
    out["restore_files_missing"] = sorted(covered + unreadable_left)
    if unreadable_left:   # the run's log names each one, beside the manifest's list
        print("plx_backup: cannot read and not staged by the root step: "
              + ", ".join(sorted(unreadable_left)), file=sys.stderr)
    if staged is not None:   # files only: a directory is carried as the files under it
        out["root_staged"] = sorted(p for p in staged_paths & set(unreadable)
                                    if not p.endswith("/"))
    else:
        out["root_staged"] = []
    if passphrase_file and (secret or staged is not None):
        with tempfile.TemporaryDirectory(prefix="plx-secrets-", dir=target.parent) as tmp:
            inner = Path(tmp) / "secrets.tar"
            with tarfile.open(inner, "w") as tar:
                for path in secret:
                    add(tar, path)
                if staged is not None:
                    tar.add(staged, arcname="root-secrets.tar.gpg", recursive=False)
            subprocess.run(["gpg", "--batch", "--yes", "--quiet", "--symmetric",
                            "--cipher-algo", "AES256", "--pinentry-mode", "loopback",
                            "--passphrase-file", passphrase_file, "-o", str(secrets_target),
                            str(inner)], check=True, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        out["secrets"] = "encrypted"
    return out


def _sets(directory: Path) -> list[str]:
    """Stamps of the complete sets in ``directory``, oldest first."""
    if not directory.is_dir():
        return []
    return sorted(m.group(1) for m in map(_STAMP.match, os.listdir(directory)) if m)


def _set_files(directory: Path, stamp: str) -> list[Path]:
    """Every file a set may hold, the manifest last (a set has those that exist)."""
    return [directory / f"plx-{stamp}.dump", directory / f"state-{stamp}.tar.gz",
            directory / f"config-{stamp}.tar.gz", directory / f"secrets-{stamp}.tar.gpg",
            directory / f"manifest-{stamp}.json"]


def _config_problem(manifest: dict[str, Any]) -> str | None:
    """Older sets lack this field. Report omissions without exposing file names."""
    config = manifest.get("config", {})
    if not isinstance(config, dict) or not isinstance(config.get("restore_files_missing", []), list):
        return "restore_config_invalid"
    return "restore_files_missing" if config.get("restore_files_missing") else None


def _healthy(directory: Path, stamp: str, *, allow_partial_config: bool = False) -> bool:
    """The manifest reports a whole dump, state and required configuration."""
    path = directory / f"manifest-{stamp}.json"
    try:
        if path.is_symlink() or not path.is_file():
            return False
        manifest = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    return (pg_artifacts_valid(manifest, stamp, directory,
                               dump_and_state_only=allow_partial_config)
            and not manifest.get("pg_problem") and not manifest.get("state_problems")
            and (allow_partial_config or not _config_problem(manifest)))


def _protected_sets(*directories: Path) -> set[str]:
    """Protect the last intact dump and state as before, plus the newest whole set
    if a newer backup lacked required configuration."""
    candidates = sorted(((s, d) for d in directories for s in _sets(d)), reverse=True)
    protected = set()
    for allow_partial in (False, True):
        for stamp, directory in candidates:
            if _healthy(directory, stamp, allow_partial_config=allow_partial):
                protected.add(stamp)
                break
    return protected


def _stamp_time(stamp: str) -> dt.datetime:
    return dt.datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc)


def rotate(root: Path, stamp: str, *, keep_daily: int = KEEP_DAILY,
           keep_weekly: int = KEEP_WEEKLY) -> dict[str, Any]:
    daily, weekly = root / "daily", root / "weekly"
    weekly.mkdir(parents=True, exist_ok=True)
    promoted = False
    weeklies = _sets(weekly)
    if not weeklies or _stamp_time(stamp) - _stamp_time(weeklies[-1]) >= WEEK:
        for path in _set_files(daily, stamp):
            if path.exists():
                os.link(path, weekly / path.name)
        promoted = True
    removed = []
    for directory, keep in ((daily, keep_daily), (weekly, keep_weekly)):
        stamps = _sets(directory)
        protected = _protected_sets(directory)
        for old in stamps[:max(0, len(stamps) - keep)]:
            if old in protected:
                continue
            for path in _set_files(directory, old):
                path.unlink(missing_ok=True)
            removed.append(f"{directory.name}/{old}")
        # Leftovers of an interrupted run (no manifest) older than the newest set.
        complete = set(_sets(directory))
        for name in os.listdir(directory):
            match = _PART.match(name)
            if match and match.group(1) not in complete and match.group(1) < stamp:
                (directory / name).unlink(missing_ok=True)
                removed.append(f"{directory.name}/{name}")
    removed += _cap(root, stamp, int(float(_env("PLX_BACKUP_MAX_GB", "20")) * 1e9))
    return {"weekly_promoted": promoted, "removed": removed}


def _sets_bytes(root: Path) -> int:
    """Bytes of every backup file under ``root`` (a hard-linked weekly copy counted once)."""
    seen: set[tuple[int, int]] = set()
    total = 0
    for directory in (root / "daily", root / "weekly"):
        if directory.is_dir():
            for entry in os.scandir(directory):
                st = entry.stat(follow_symlinks=False)
                if entry.is_file(follow_symlinks=False) and (st.st_dev, st.st_ino) not in seen:
                    seen.add((st.st_dev, st.st_ino))
                    total += st.st_size
    return total


def _cap(root: Path, keep: str, cap: int) -> list[str]:
    """Remove the oldest sets (from daily and weekly alike) while all exceed ``cap`` bytes;
    preserve the newest set and the same recovery points as count-based rotation."""
    removed: list[str] = []
    dirs = (root / "daily", root / "weekly")
    kept = {keep} | _protected_sets(*dirs)
    while _sets_bytes(root) > cap:
        older = sorted({s for d in dirs for s in _sets(d) if s not in kept})
        if not older:
            break
        for directory in dirs:
            if older[0] in _sets(directory):
                for path in _set_files(directory, older[0]):
                    path.unlink(missing_ok=True)
                removed.append(f"{directory.name}/{older[0]}:over_cap")
    return removed


def _listed(name: str, default: tuple[str, ...]) -> list[str]:
    return [f.strip() for f in _env_keep(name, ",".join(default)).split(",") if f.strip()]


def disk_guard(root: Path) -> dict[str, Any] | None:
    """None when a set may be written; else why not: the file system holding ``root`` has
    less than twice the newest set's size (1 GB when there is none) plus
    ``PLX_BACKUP_MIN_FREE_GB`` (default 10) free."""
    floor = int(float(_env("PLX_BACKUP_MIN_FREE_GB", "10")) * 1e9)
    newest = _sets(root / "daily")
    need = (sum(p.stat().st_size for p in _set_files(root / "daily", newest[-1]) if p.exists())
            if newest else 1_000_000_000)
    free = shutil.disk_usage(root).free
    if free < 2 * need + floor:
        return {"error": "disk_guard", "free_bytes": free, "estimate_bytes": need,
                "min_free_bytes": 2 * need + floor}
    return None


def restored_bytes_estimate(dsn: str | None = None) -> int | None:
    """On-disk bytes a throwaway restore writes: the live tables (with their indexes) of every
    schema the dump carries data for. None when the live database cannot be read."""
    try:
        with psycopg.connect(dsn or _env("PLX_PG_DSN", "postgresql:///plx")) as conn:
            row = conn.execute(
                "SELECT coalesce(sum(pg_total_relation_size(c.oid)), 0) FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('r', 'm') "
                "AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast') "
                "AND n.nspname NOT LIKE 'pg\\_temp%%' AND NOT (n.nspname = ANY(%s))",
                (_schema_only(),)).fetchone()
        return int(row[0])
    except Exception:
        return None


def restore_disk_guard(dump: Path, pg_dir: Path | str | None = None,
                       live_bytes: int | None = None) -> dict[str, Any] | None:
    """None when the throwaway restore may run; else why not. The restored database is far
    larger than its compressed dump (it once took /data from 51 to 13 GB; 11-20 a 4 GB dump
    restored ~87 GB and took /data from 81 to 48 GB before it was stopped), so the volume
    holding the Postgres data needs the larger of the dump's size and ``live_bytes`` (what
    the restore writes, ``restored_bytes_estimate``) plus ``PLX_RESTORE_MIN_FREE_GB``
    (default 40) free."""
    floor = int(float(_env("PLX_RESTORE_MIN_FREE_GB", "40")) * 1e9)
    where = Path(pg_dir or _env("PLX_RESTORE_DISK_PATH", "/data"))
    if not where.exists():
        where = dump.parent
    free = shutil.disk_usage(where).free
    need = max(dump.stat().st_size, live_bytes or 0) + floor
    if free < need:
        return {"error": "disk_guard", "free_bytes": free, "min_free_bytes": need}
    return None


def backup(now: dt.datetime | None = None) -> tuple[int, dict[str, Any]]:
    dsn = _env("PLX_PG_DSN", "postgresql:///plx")
    root = Path(_env("PLX_BACKUP_DIR", "/data/backups"))
    state_dir = Path(_env("PLX_STATE_DIR", "/data/plx-state"))
    files = _listed("PLX_BACKUP_STATE_FILES", STATE_FILES)
    optional = [] if "PLX_BACKUP_STATE_FILES" in os.environ else list(OPTIONAL_STATE_FILES)
    extra = _listed("PLX_BACKUP_EXTRA_FILES", EXTRA_FILES)
    stores = _listed("PLX_BACKUP_MADE_STORES", MADE_STORES)
    config_paths = _listed("PLX_BACKUP_CONFIG_PATHS", CONFIG_PATHS)
    passphrase = os.environ.get("PLX_BACKUP_SECRETS_PASSPHRASE_FILE") or None
    # the largest listed store, measured 12-10: ai-watcher/watcher.sqlite 602 MB (509 MB on
    # 12-09, +93 MB in a day while Teams chat capture caught up; 11-16..12-08 the store grew
    # by ~3-30k rows a day at ~1 KB a row, ~5-30 MB). 512 refused it and the whole night
    # failed. 2048 = 602 + ~15 days at the worst day seen (15 x 93 = 1395), months at the
    # usual rate; a store past it is still refused and said (state_too_large), never cut.
    max_bytes = int(_env("PLX_BACKUP_STATE_MAX_MB", str(STATE_MAX_MB))) * 1024 * 1024
    recipient = seal_recipient()   # a bad switch or recipient fails before anything is written
    sealed: dict[str, Any] = {}
    stamp = (now or dt.datetime.now(dt.timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    daily = root / "daily"
    daily.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    refused = disk_guard(root)
    if refused is not None:
        return 5, refused
    dump, state, config, secrets, manifest = _set_files(daily, stamp)
    if manifest.exists():
        raise RuntimeError(f"backup_set_exists:{stamp}")
    pg_problem = None
    races: list[dict[str, str]] = []
    made: dict[str, Any] = {}
    try:
        try:
            counts: dict[str, int | None] = _dump(dsn, dump, recipient, sealed, races)
        except (psycopg.Error, subprocess.CalledProcessError, DumpRace) as exc:
            # the state stores and the config matter most (the actions journal): the set
            # is written without the dump, and the run fails (exit 6)
            dump.unlink(missing_ok=True)
            counts = {}
            pg_problem = (type(exc).__name__ if isinstance(exc, psycopg.Error) else
                          f"ddl_race: {exc}" if isinstance(exc, DumpRace) else
                          f"{Path(str(exc.cmd[0])).name} exited {exc.returncode}")
        included, problems = _state_tar(state_dir, files, state, max_bytes,
                                        optional=optional, extra=extra,
                                        recipient=recipient, sealed=sealed,
                                        stores=stores, made=made)
        configured = _config_tar(config_paths, config, secrets, passphrase,
                                 recipient=recipient, sealed=sealed)
    except BaseException:
        for path in (dump, state, config, secrets):
            path.unlink(missing_ok=True)
        raise
    parts = [p for p in (dump, state, config, secrets) if p.exists()]
    body = {"format": "plx-backup/v2", "stamp": stamp, "table_counts": counts,
            "pg_schema_only": _schema_only(), "pg_problem": pg_problem, "pg_races": races,
            "state_files": included, "state_problems": problems, "made_stores": made,
            "config": configured,
            "sealed": {name: info for name, info in sealed.items()
                       if (daily / name).exists()},
            "files": {p.name: {"bytes": p.stat().st_size, "sha256": _sha256(p)}
                      for p in parts}}
    tmp = manifest.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(body, indent=2, sort_keys=True))
    os.replace(tmp, manifest)
    for path in (*parts, manifest):
        os.chmod(path, 0o600)
    out: dict[str, Any] = {"stamp": stamp, "tables": len(counts),
                           "rows": sum(v for v in counts.values() if v is not None),
                           "pg_problem": pg_problem, "pg_races": races,
                           "state_files": len(included), "state_problems": problems,
                           "made_stores": {k: v["files"] for k, v in made.items()},
                           "config_files": configured["plain_files"],
                           "config_secrets": configured["secrets"],
                           "config_secret_files": len(configured["secret_files"]),
                           "root_staged": configured["root_staged"],
                           "sealed": sorted(body["sealed"]),
                           "bytes": {p.name: p.stat().st_size for p in parts}}
    out.update(rotate(root, stamp))
    out["total_bytes"] = _sets_bytes(root)
    out["restore_files_missing"] = configured["restore_files_missing"]
    code = 6 if pg_problem else 3 if problems else 7 if out["restore_files_missing"] else 0
    hook = os.environ.get("PLX_BACKUP_OFFSITE_HOOK")
    if hook:
        result = subprocess.run([hook, *map(str, parts), str(manifest)],
                                stdin=subprocess.DEVNULL)
        out["offsite"] = "ok" if result.returncode == 0 else f"failed:{result.returncode}"
        if result.returncode != 0:
            code = 4
    else:
        out["offsite"] = "not_configured"
    return code, out


def _check_root_secrets(daily: Path, stamp: str, manifest: dict[str, Any]) -> list[str]:
    """Decrypt ``secrets-<stamp>.tar.gpg`` and the root archive nested in it with the
    passphrase, and check that every file the manifest lists as root-staged is present and
    non-empty. Empty when the set staged none."""
    staged = (manifest.get("config") or {}).get("root_staged") or manifest.get("root_staged") or []
    if not staged:
        return []
    passphrase = os.environ.get("PLX_BACKUP_SECRETS_PASSPHRASE_FILE")
    secrets = daily / f"secrets-{stamp}.tar.gpg"
    if not passphrase or not Path(passphrase).is_file():
        return ["root_secrets_no_passphrase"]

    def decrypt(src: Path | None, data: bytes | None) -> bytes:
        cmd = ["gpg", "--batch", "--quiet", "--decrypt", "--pinentry-mode", "loopback",
               "--passphrase-file", passphrase] + ([str(src)] if src else [])
        return subprocess.run(cmd, input=data, check=True, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL).stdout

    try:
        outer = decrypt(secrets, None)
        with tarfile.open(fileobj=io.BytesIO(outer)) as tar:
            member = tar.extractfile("root-secrets.tar.gpg")
            nested = member.read() if member else b""
        inner = decrypt(None, nested)
        with tarfile.open(fileobj=io.BytesIO(inner)) as tar:
            have = {m.name: m.size for m in tar.getmembers() if m.isfile()}
    except (subprocess.CalledProcessError, tarfile.TarError, OSError, KeyError):
        return ["root_secrets_unreadable"]
    return [f"root_secrets_missing:{path}" for path in staged
            if have.get(str(path).lstrip("/"), 0) <= 0]


RESTORE_DB_PREFIX = "plx_restore_test_"


def drop_stale_restores(admin: Any, proc: Path = Path("/proc")) -> list[str]:
    """Drop every throwaway restore database whose run is gone (named by its process id;
    a run killed outright, SIGKILL or a lost machine, never reached its DROP and left the
    whole restored copy, ~40 GB, on the disk): the databases dropped."""
    dropped = []
    for (name,) in admin.execute("SELECT datname FROM pg_database WHERE datname LIKE %s",
                                 (RESTORE_DB_PREFIX + "%",)).fetchall():
        pid = name[len(RESTORE_DB_PREFIX):]
        if not pid.isdigit() or int(pid) == os.getpid():
            continue
        try:
            running = b"plx_backup" in (proc / pid / "cmdline").read_bytes()
        except OSError:
            running = False
        if not running:
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)")
                          .format(sql.Identifier(name)))
            dropped.append(name)
    return dropped


def _policy_roles(dump: Path, toc: str, reader: Any) -> list[str]:
    """The roles the dump's row-security policies name (``spark_restore.policy_roles``),
    read from just the POLICY entries of ``toc`` (pg_restore -L): created on the restore
    cluster first, as any restore into another cluster must."""
    try:
        from deploy.backup import spark_restore as sr
    except ImportError:
        import spark_restore as sr
    entries = [line for line in toc.splitlines() if " POLICY " in line and not line.startswith(";")]
    if not entries:
        return []
    with tempfile.NamedTemporaryFile("w", suffix=".list", delete=False) as fh:
        fh.write("\n".join(entries) + "\n")
        listing = fh.name
    try:
        with reader(dump) as plain:
            text = subprocess.run([_pg_bin("pg_restore"), "-f", "-", "-L", listing],
                                  check=True, stdin=plain, capture_output=True, text=True).stdout
    finally:
        os.unlink(listing)
    return sr.policy_roles(text)


def restore_test(now: dt.datetime | None = None) -> tuple[int, dict[str, Any]]:
    """Restore the newest daily set that holds a whole dump: its dump into a throwaway database (every
    table the manifest names exists, with the counted row count where its data was dumped),
    every file digest, every state file's digest and each SQLite store's
    ``PRAGMA integrity_check`` on the restored copy, and the config archive readable; the
    throwaway database is always dropped."""
    root = Path(_env("PLX_BACKUP_DIR", "/data/backups"))
    daily = root / "daily"
    stamps = _sets(daily)
    if not stamps:
        return 1, {"error": "no_complete_backup_set"}
    # 12-14: three failed attempts (pg_dump DDL race) left dump-less sets newer than the good
    # one, and the test restored the newest of them (tables 0) instead of the good set. A set
    # without a whole dump is skipped and listed with its reasons. The age bound below then
    # applies to the set actually tested, so a run of failed nights fails the test
    # (set_too_old). With no restorable set at all, the newest is tested and fails, saying why.
    skipped: list[dict[str, Any]] = []
    stamp = stamps[-1]
    for candidate in reversed(stamps):
        why = _not_restorable(daily, candidate)
        if not why:
            stamp = candidate
            break
        skipped.append({"stamp": candidate, "why": why})
    else:
        skipped = []
    out = _restore_set(daily, stamp, now)
    out[1]["skipped_newer"] = skipped
    return out


def _not_restorable(daily: Path, stamp: str) -> list[str]:
    """Why ``stamp`` holds no whole dump to restore (empty: it does). Read from the manifest
    and the files; the restore itself still checks every digest and count."""
    path = daily / f"manifest-{stamp}.json"
    try:
        manifest = json.loads(path.read_text()) \
            if not path.is_symlink() and path.is_file() else None
    except (ValueError, OSError):
        manifest = None
    if not pg_artifacts_valid(manifest, stamp, require_complete=False):
        return ["invalid_backup_manifest"]
    why = []
    dump = f"plx-{stamp}.dump"
    if manifest.get("pg_problem") or dump not in manifest["files"] \
            or not (daily / dump).is_file() or (daily / dump).is_symlink():
        why.append("no_dump" + (f": {manifest['pg_problem']}" if manifest.get("pg_problem")
                                else ""))
    if not pg_artifacts_valid(manifest, stamp):
        why.append("missing_backup_components")
    return why + [str(p) for p in manifest.get("state_problems") or ()] if why else []


def _restore_set(daily: Path, stamp: str,
                 now: dt.datetime | None) -> tuple[int, dict[str, Any]]:
    dump, state, config, _secrets, manifest_path = _set_files(daily, stamp)
    try:
        manifest = (json.loads(manifest_path.read_text())
                    if not manifest_path.is_symlink() and manifest_path.is_file() else None)
    except (ValueError, OSError):
        manifest = None
    if not pg_artifacts_valid(manifest, stamp, require_complete=False):
        return 1, {"stamp": stamp, "problems": ["invalid_backup_manifest"]}
    problems: list[str] = []
    if not pg_artifacts_valid(manifest, stamp):
        problems.append("missing_backup_components")
    if any((daily / name).is_symlink() for name in manifest["files"]):
        return 1, {"stamp": stamp, "problems": ["invalid_backup_member"]}
    age = (now or dt.datetime.now(dt.timezone.utc)) - _stamp_time(stamp)
    max_age = float(_env("PLX_BACKUP_MAX_AGE_HOURS", "36"))
    if age > dt.timedelta(hours=max_age):
        problems.append(f"set_too_old:{int(age.total_seconds() // 3600)}h")
    for name, info in sorted(manifest["files"].items()):
        path = daily / name
        if not path.is_file() or path.stat().st_size != info["bytes"] or _sha256(path) != info["sha256"]:
            problems.append(f"digest_mismatch:{name}")
    if manifest.get("pg_problem") or dump.name not in manifest["files"]:
        problems.append("no_dump")
    # what the backup itself could not take (a state file missing, too large): the set
    # restores, but it is not whole
    problems += [str(p) for p in manifest.get("state_problems") or ()]
    sealed = manifest.get("sealed") or {}
    try:
        recipient = seal_recipient(required=bool(sealed)) if sealed else None
    except ValueError as exc:
        return 1, {"stamp": stamp, "error": "sealed_set_without_recipient",
                   "detail": str(exc), "problems": ["sealed_no_recipient"]}
    fs = _filestream()
    for name in sorted(manifest["files"]):
        path = daily / name
        if name.startswith("secrets-") or not path.is_file():
            continue
        if fs.is_sealed(path) != (name in sealed):
            problems.append(f"sealed_state_mismatch:{name}")   # the manifest and the file disagree
    opened: dict[str, dict[str, Any]] = {}

    def reader(path: Path):
        info = opened.setdefault(path.name, {})
        return plain_reader(path, recipient if path.name in sealed else None, info)
    restored: dict[str, int | None] = {}
    base = _env("PLX_RESTORE_ADMIN_DSN", "postgresql:///postgres")
    if dump.name in manifest["files"] and dump.is_file():
        with psycopg.connect(base, autocommit=True) as admin:
            drop_stale_restores(admin)   # before the disk guard: a leftover holds its space
    remote = _env("PLX_RESTORE_REMOTE_HOST", "")
    skipped = None
    if remote:
        # the live cluster's disk is not the restore's: the Spark, or ("local") the box's own
        # throwaway cluster on /data2, holds the copy; restore_on checks that disk itself
        pass
    else:
        skipped = restore_disk_guard(dump) if dump.is_file() else None
        if dump.is_file() and skipped is None:   # the live read only when the dump alone fits
            skipped = restore_disk_guard(dump, live_bytes=restored_bytes_estimate())
    if remote and dump.name in manifest["files"] and dump.is_file():
        try:
            from deploy.backup import spark_restore as sr
        except ImportError:
            import spark_restore as sr   # run as a script from deploy/backup
        try:
            with reader(dump) as plain:
                toc = subprocess.run([_pg_bin("pg_restore"), "-l"], check=True, stdin=plain,
                                     capture_output=True, text=True).stdout
            opened.pop(dump.name, None)   # the listing read only the head: not the whole check
            roles = _policy_roles(dump, toc, reader)
            opened.pop(dump.name, None)
            restored = sr.restore_on(remote, dump, manifest["table_counts"],
                                     f"{RESTORE_DB_PREFIX}{os.getpid()}", toc=toc,
                                     opener=lambda: reader(dump), roles=roles)
        except (sr.SparkRestoreError, OSError, subprocess.SubprocessError) as exc:
            # the whole first line of the cause (12-11: cut at 80, it hid which role was missing)
            problems.append(f"restore_failed:{type(exc).__name__}:{str(exc)[:300]}")
        else:
            for table, n in sorted(manifest["table_counts"].items()):
                if n is not None and restored.get(table) != n:
                    problems.append(f"row_count:{table}:{n}!={restored.get(table)}")
    elif skipped:
        # an alarm, not a pass: the throwaway restore is skipped, never run into a full disk
        problems.append("restore_skipped:disk_guard:"
                        f"free={skipped['free_bytes'] // 10**9}GB<{skipped['min_free_bytes'] // 10**9}GB")
    elif dump.name in manifest["files"] and dump.is_file():
        db = f"{RESTORE_DB_PREFIX}{os.getpid()}"
        with psycopg.connect(base, autocommit=True) as admin:
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db)))
            try:
                target = psycopg.conninfo.make_conninfo(base, dbname=db)
                # -d names only the throwaway database (no secret); the rest is in the env.
                try:
                    with reader(dump) as plain:
                        subprocess.run([_pg_bin("pg_restore"), "--exit-on-error", "--no-owner", "--no-tablespaces",
                                        "-d", db], check=True, stdin=plain, env=_pg_env(target))
                except subprocess.CalledProcessError as exc:
                    problems.append(f"restore_failed:pg_restore exited {exc.returncode}")
                with psycopg.connect(target) as conn:
                    restored = table_counts(conn)
            finally:
                admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)")
                              .format(sql.Identifier(db)))
        want = manifest["table_counts"]
        for table in sorted(set(want) | set(restored)):
            if table not in restored or table not in want or (
                    want[table] is not None and want[table] != restored[table]):
                problems.append(f"row_count:{table}:{want.get(table)}!={restored.get(table)}")
    with tempfile.TemporaryDirectory(prefix="plx-restore-") as tmp:
        try:
            with reader(state) as plain, tarfile.open(fileobj=plain, mode="r|gz") as tar:
                tar.extractall(tmp, filter="data")
        except (tarfile.TarError, OSError) as exc:
            problems.append(f"state_unreadable:{type(exc).__name__}")
        for rel, info in manifest["state_files"].items():
            path = Path(tmp) / rel
            if not path.is_file() or _sha256(path) != info["sha256"]:
                problems.append(f"state_digest:{rel}")
                continue
            if info["kind"] == "sqlite":
                conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
                try:
                    if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                        problems.append(f"state_corrupt:{rel}")
                finally:
                    conn.close()
        # each made store comes back whole: as many files as the backup read, every one
        # under the store's own name (a set from before 12-15 carries no made_stores)
        for store, info in sorted((manifest.get("made_stores") or {}).items()):
            back = Path(tmp) / store
            # (the integrity check above may have opened a WAL store: its -wal/-shm are not
            # restored files)
            got = sum(1 for p in back.rglob("*") if p.is_file()
                      and not p.name.endswith(SQLITE_SIDE_FILES)) if back.is_dir() else 0
            if got != info.get("files"):
                problems.append(f"made_store_count:{store}:{info.get('files')}!={got}")
    if reason := _config_problem(manifest):
        problems.append(reason)
    if isinstance(manifest.get("config", {}), dict):
        problems += _check_root_secrets(daily, stamp, manifest)
    config_files = 0
    if config.name in manifest["files"]:
        try:
            with reader(config) as plain, tarfile.open(fileobj=plain, mode="r|gz") as tar:
                config_files = sum(1 for m in tar if m.isfile())
        except (tarfile.TarError, OSError):
            problems.append("config_unreadable")
    # every sealed file that was read opened whole, as the part it claims to be, with the
    # plaintext the backup wrote (a cut or changed file never passes as a restore)
    for name, info in sorted(opened.items()):
        if name not in sealed:
            continue
        got = info.get("stream")
        if info.get("error") or got is None:
            problems.append(f"sealed_open_failed:{name}:{info.get('error') or 'not_whole'}")
        elif (got.plain_sha256, got.plain_bytes) != (sealed[name].get("plain_sha256"),
                                                     sealed[name].get("plain_bytes")):
            problems.append(f"sealed_plain_digest:{name}")
    return (1 if problems else 0), {"stamp": stamp, "tables": len(restored),
                                    "restored_tables": sorted(restored),
                                    "sealed": sorted(sealed),
                                    "rows": sum(v or 0 for v in restored.values()),
                                    "state_files": len(manifest["state_files"]),
                                    "made_stores": {k: v.get("files") for k, v in
                                                    (manifest.get("made_stores") or {}).items()},
                                    "config_files": config_files,
                                    "age_hours": int(age.total_seconds() // 3600),
                                    "problems": problems}


def _terminated(signum: int, frame: Any) -> None:
    raise SystemExit(128 + signum)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="plx_backup")
    parser.add_argument("command", choices=("backup", "restore-test"))
    args = parser.parse_args(argv)
    # A stop (systemd's SIGTERM: a timeout, a window, the memory ladder) unwinds like an
    # error: backup() removes the set's partial files, and the run exits 143, never 0.
    signal.signal(signal.SIGTERM, _terminated)
    try:
        code, out = backup() if args.command == "backup" else restore_test()
    except subprocess.CalledProcessError as exc:
        # The command line carries the DSN: name only the tool.
        code, out = 1, {"error": "CalledProcessError",
                        "detail": f"{Path(str(exc.cmd[0])).name} exited {exc.returncode}"}
    except (psycopg.Error, OSError, RuntimeError, ValueError, KeyError) as exc:
        code, out = 1, {"error": type(exc).__name__,
                        "detail": (str(exc).splitlines() or [""])[0]}
    if args.command == "restore-test":
        record_restore_test(code, out)
    print(json.dumps(out, indent=2, sort_keys=True))
    return code


RESTORE_RECORD = "restore-test.json"


def record_restore_test(code: int, out: dict[str, Any],
                        now: dt.datetime | None = None) -> None:
    """``<PLX_BACKUP_DIR>/restore-test.json``: when the last restore test ran and whether it
    passed (counts only), so the alarms know its age from the backups themselves, not from
    systemd (a reboot or a paused timer loses that)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    root = Path(_env("PLX_BACKUP_DIR", "/data/backups"))
    problems = out.get("problems")
    record = {"schema": "plx-restore-test/v1",
              "at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "ok": code == 0,
              "stamp": out.get("stamp"), "tables": out.get("tables"),
              # the names (never contents): convert.finish needs its table and the key table
              "restored_tables": out.get("restored_tables") or [],
              "problems": len(problems) if isinstance(problems, (list, dict)) else 0,
              # newer sets the test passed over (no whole dump): stamps only
              "skipped_newer": [s.get("stamp") for s in out.get("skipped_newer") or ()
                                if isinstance(s, dict)],
              "error": out.get("error")}
    try:
        tmp = root / (RESTORE_RECORD + ".tmp")
        tmp.write_text(json.dumps(record, indent=1, sort_keys=True))
        os.replace(tmp, root / RESTORE_RECORD)
    except OSError:
        pass   # the unit's own result still says it


if __name__ == "__main__":
    sys.exit(main())
