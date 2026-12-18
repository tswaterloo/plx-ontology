"""Copy the read side of the box's state directory to a Spark, for runs started there by
``deploy/spark/spark_run.sh`` (their ``/data/plx-state`` is this copy).

usage: python3 deploy/spark/spark_state_sync.py --host s7d3d [--jobs 4] [--blobs] [--text-blobs]
       [--only REL]...
       [--state /data/plx-state] [--dest plx-state-copy] [--dry-run]
       python3 deploy/spark/spark_state_sync.py --host sb4ec --via s7d3d [--text-blobs] ...

Every byte this sends from the box leaves AWS ($0.09/GB): a second Spark's copy is made from
the first one's over the Sparks' LAN (``--via``), never sent from the box twice. ``--via
s7d3d --host sb4ec``: this script is put on s7d3d (and checked) and run there over its copy
(``~/plx-state-copy``, just synced from the box) toward sb4ec, with s7d3d's LAN ssh settings
(``RELAY_SSH_CONFIG`` on s7d3d: a ``Host sb4ec`` entry for its LAN address and a key sb4ec
accepts from s7d3d). Without those settings the relay fails (exit 2, the unit fails and
alarms); it never falls back to sending the copy from the box.

What goes: the stores an eval, bench or private API reads (``ALLOW``: the capture stores,
case runtime, projection readings, autopilot/learning/answer bank, small JSON files). What never
goes: sessions and tickets, the held-out set, keys and tunnels, alarms, job queues, other modules'
work, transient delta work files (``DENY``), and the blob folders unless ``--blobs`` (attachment
and file bodies: ~120 GB that does not compress). ``--text-blobs``: only the extracted TEXT of
captured files (``TEXT_BLOB_STORES``' blob kind ``text``, a file a store still holds: ~1 GB for
SharePoint, ~2.7 GB of mail attachments), which every read of a file's text (plx.open, plx.search snippets, a COA's lot
numbers) goes through; without it a Spark run reads "no text was extracted" for files whose
text the box holds (HARD20 h07, 11-21: 19 of 20 random SharePoint PDFs have text on the box,
none on a Spark).

How, per file, all read-only on the box:
* a SQLite store in WAL mode: ``sqlite3_rsync`` (SQLite 3.54) over ssh through this script's
  own zlib pipe (``--transport zlib``, below). It
  reads the store inside one read transaction (a consistent snapshot; writers carry on, a
  checkpoint only waits to truncate the WAL) and sends only the pages that differ, so a re-run
  moves what changed since the last one. The copy is updated in a transaction: a run reading it
  on the Spark sees the old or the new snapshot, never a mix.
* a SQLite store in rollback mode: a local online backup (its read lock blocks writers while it
  copies, so only files up to ``ROLLBACK_MAX`` bytes; bigger ones are reported ``skipped``),
  then rsync.
* any other file: rsync (temp name, then rename).

The zlib pipe (``--zpipe``, what ``sqlite3_rsync --ssh`` runs from the box): OpenSSH's own
compression (``ssh -C``) packed the pages this sends to 0.65 of their size (12-17, ssh -v on
3,000 random source-mirror pages: 12,291,508 -> 7,942,973 bytes; the 12-17 08:52 UTC run sent
24.0 GB of pages and the meter counted 15.1 GB), while one zlib stream over the same pages
packs them to 0.14-0.15 (level 6, flushed after every read so the protocol's round trips never
wait). So the box runs ssh WITHOUT -C and both ends pass the bytes through one zlib stream per
direction: the same pages cross at ~0.15 of their size (~4x fewer bytes leave AWS). The far end
is this pipe's code handed to the Spark's python3 on the ssh command line (nothing to install
there); a far end that cannot run it fails the store (the unit fails and alarms), never a quiet
fall back to plain ssh. Each store's result carries ``wire`` (the compressed bytes this pipe
wrote toward the Spark), and the summary ``wire_bytes`` (``wire`` plus rsync's own compressed
counts). The relay between the Sparks (``--via``) keeps plain ``ssh -C``: that LAN costs nothing.

Prints one JSON line per file and a summary line; exit 1 when any file failed.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

STATE = "/data/plx-state"
DEST = "plx-state-copy"                    # under the Spark login's home
SSH_CONFIG = os.environ.get("PLX_SPARK_SSH_CONFIG", "/data/plx-state/ts-petra/ssh_config")
RSYNC_BIN = os.environ.get("PLX_SQLITE3_RSYNC", "/usr/local/lib/plx-ops/bin/sqlite3_rsync")
REMOTE_RSYNC_BIN = "plx-ai/bin/sqlite3_rsync"   # under the Spark login's home
# the relay (``--via``): where this script is put on the Spark that holds the copy, and the
# ssh settings it uses there to reach the other Spark over the LAN (both under its home)
RELAY_SCRIPT = "plx-ai/bin/spark_state_sync.py"
RELAY_SSH_CONFIG = ".ssh/plx-state-relay.config"
ROLLBACK_MAX = 256 * 1024 * 1024
SEED_MIN = 512 * 1024 * 1024        # a store this big with no copy yet is streamed first

# top-level names under the state directory that are copied (files or whole folders)
ALLOW = (
    "mail-capture", "sharepoint-capture", "sharepoint-list-capture", "teams-capture",
    "meetings-capture", "mc-capture", "bc-capture", "org-capture", "attach-fetch",
    "case-runtime", "case-originals", "projection", "autopilot", "learning", "answer-bank",
    "doc-style", "labour", "reference", "work-graph", "host",
    "session-replay.sqlite", "console-journal.sqlite", "session-state-label.json",
    "reviews.sqlite", "ontology.sqlite.watchlists.sqlite", "team-activity.json",
    "system-activity.json",
)
# never copied, wherever it sits (matched against the path relative to the state directory)
DENY = re.compile(
    r"(^|/)("
    r"app-sessions[^/]*|console-ticket-audit[^/]*|known-readers[^/]*|[^/]*\.env|"
    r"[^/]*(secret|token|credential|passw)[^/]*|[^/]*\.(pem|key)|id_(rsa|ed25519|ecdsa)[^/]*|"
    r"logs|page-cache|notify-wake|mailbox-locks|people_prep_cache\.json|"
    r"work-[0-9T]+|delta-[0-9T]+\.sqlite[^/]*|\.store-facts-[^/]*|\.chunk-runs-[^/]*|"
    r"[^/]*\.st-[0-9a-f]+\.sqlite|"
    r"[^/]*\.new|[^/]*\.tmp|"
    r"[^/]*\.lock|[^/]*-(wal|shm|journal)|\.[^/]*\.vacuum\.tmp|"
    # caches derived from a capture store, one per code version, rebuilt whole when the
    # code changes (12-05: a 630 MB SharePoint lookup, 152,485 of its 153,704 pages new
    # within 2.5 h): a Spark run builds and keeps its own in its copy from the synced store
    # (operating.case_tools_host_index), so the box never sends them across AWS
    r"\.sharepoint-lookup(-[0-9a-f]{16})?\.sqlite|\.identifier-index(-[0-9a-f]{16})?\.json|"
    r"\.file-facts\.json"
    r")(/|$)", re.I)
BLOB_DIRS = re.compile(r"(^|/)(blobs|blobs\.nvme)(/|$)")
SQLITE_MAGIC = b"SQLite format 3\x00"
TRANSPORTS = ("zlib", "ssh")
ZLIB_LEVEL = 6          # measured 12-17: 0.139-0.147 of the pages at 41-73 MB/s (9: 0.135-0.143
                        # at 18-35 MB/s; 1: 0.165-0.174); the link moves ~5 MB/s
PIPE_READ = 1 << 16
STATS_ENV = "PLX_ZPIPE_STATS"   # where the box end of the pipe appends its byte counts


# --- the zlib pipe ---------------------------------------------------------------------------
# ``_pump`` and ``_far_end`` are also the code the Spark end runs (``_far_source``): they use
# only os, sys, subprocess, threading and zlib, and nothing else from this file.

def _pump(src, dst, pack, counts, failed):
    """Copy fd ``src`` to fd ``dst`` until EOF, packing (``pack`` True: one zlib stream, flushed
    after every read so nothing waits in a buffer) or unpacking it. ``counts`` gets [bytes read,
    bytes written]. A stream that ends before its zlib end, or carries bytes after it, sets
    ``failed`` (a cut connection is an error, never a short copy); a reader gone away ends the
    copy (its process reports its own exit)."""
    import os
    import zlib
    z = zlib.compressobj(ZLIB_LEVEL) if pack else zlib.decompressobj()

    def put(data):
        view = memoryview(data)
        while view:
            view = view[os.write(dst, view):]
    try:
        while True:
            data = os.read(src, PIPE_READ)
            if not data:
                break
            counts[0] += len(data)
            if pack:
                out = z.compress(data) + z.flush(zlib.Z_SYNC_FLUSH)
            else:
                if z.eof:
                    failed.set()
                    break
                out = z.decompress(data)
            counts[1] += len(out)
            put(out)
        if pack:
            out = z.flush(zlib.Z_FINISH)
            counts[1] += len(out)
            put(out)
        elif counts[0] and (not z.eof or z.unused_data):
            failed.set()
    except BrokenPipeError:
        pass
    except (OSError, zlib.error):
        failed.set()
    finally:
        try:
            os.close(dst)
        except OSError:
            pass


def _far_end(command):
    """The Spark end: run ``command`` with sh (as ssh would) and unpack stdin into it, pack its
    stdout back; exit with its code, or 255 when a stream broke."""
    import os
    import subprocess
    import sys
    import threading
    proc = subprocess.Popen(["/bin/sh", "-c", command], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE)
    failed = threading.Event()
    down = threading.Thread(target=_pump, args=(0, os.dup(proc.stdin.fileno()), False,
                                                [0, 0], failed), daemon=True)
    up = threading.Thread(target=_pump, args=(proc.stdout.fileno(), os.dup(1), True,
                                              [0, 0], failed))
    proc.stdin.close()
    os.close(1)
    down.start()
    up.start()
    code = proc.wait()
    up.join()
    sys.exit(255 if failed.is_set() else code)


def _far_source() -> str:
    """The far end's program, given to ``python3 -I -c`` on the Spark."""
    import inspect
    return (f"ZLIB_LEVEL = {ZLIB_LEVEL}\nPIPE_READ = {PIPE_READ}\n"
            + inspect.getsource(_pump) + inspect.getsource(_far_end)
            + "import sys\n_far_end(sys.argv[1])\n")


def zpipe(argv: list[str], config: str | None = None, stats: str | None = None) -> int:
    """What ``sqlite3_rsync --ssh`` runs: ``-e none [-p PORT] HOST WORD...``. Runs ssh (no -C)
    to HOST with the far end, and packs/unpacks both directions. An option it does not know
    fails (255) rather than being passed on unread."""
    opts: list[str] = []
    rest = list(argv)
    while rest and rest[0].startswith("-"):
        if rest[0] in ("-e", "-p") and len(rest) > 1:
            opts += rest[:2]
            rest = rest[2:]
        else:
            print(f"spark_state_sync --zpipe: unknown ssh option {rest[0]!r}", file=sys.stderr)
            return 255
    if len(rest) < 2:
        print("spark_state_sync --zpipe: needs HOST and a command", file=sys.stderr)
        return 255
    host, command = rest[0], " ".join(rest[1:])
    far = "python3 -I -c " + shlex.quote(_far_source()) + " " + shlex.quote(command)
    cmd = (ssh_base(config) if config else ssh_base()) + opts + [host, far]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    failed = threading.Event()
    out_counts, in_counts = [0, 0], [0, 0]
    up = threading.Thread(target=_pump, args=(0, os.dup(proc.stdin.fileno()), True,
                                              out_counts, failed), daemon=True)
    down = threading.Thread(target=_pump, args=(proc.stdout.fileno(), os.dup(1), False,
                                                in_counts, failed))
    proc.stdin.close()
    up.start()
    down.start()
    code = proc.wait()
    down.join()
    if stats:
        with open(stats, "a") as f:
            f.write(json.dumps({"raw_out": out_counts[0], "wire_out": out_counts[1],
                                "wire_in": in_counts[0], "raw_in": in_counts[1],
                                "code": code, "failed": failed.is_set()}) + "\n")
    return 255 if failed.is_set() else code


def zpipe_wire(stats: str) -> int | None:
    """The compressed bytes the pipe wrote toward the Spark for one store (all its ssh runs:
    sqlite3_rsync retries once with a PATH prefix); None when nothing was recorded."""
    try:
        lines = Path(stats).read_text().splitlines()
    except OSError:
        return None
    total = None
    for line in lines:
        try:
            total = (total or 0) + int(json.loads(line)["wire_out"])
        except (ValueError, KeyError, TypeError):
            return None
    return total


def ssh_base(config: str = SSH_CONFIG) -> list[str]:
    return ["ssh", "-F", config, "-o", "ServerAliveInterval=30", "-o", "BatchMode=yes"]


def kind_of(path: Path) -> str:
    """``wal`` / ``rollback`` for a SQLite file (by its header), ``file`` otherwise."""
    try:
        with open(path, "rb") as f:
            head = f.read(20)
    except OSError:
        return "file"
    if not head.startswith(SQLITE_MAGIC):
        return "file"
    return "wal" if len(head) > 18 and head[18] == 2 else "rollback"


def _walk(state: Path, top: Path, blobs: bool):
    """The files under ``top`` (or ``top`` itself), never descending into a denied or (without
    ``blobs``) blob folder: those hold millions of files."""
    if top.is_file():
        yield top
        return
    for root, dirs, files in os.walk(top):
        base = Path(root)
        dirs[:] = sorted(d for d in dirs if not DENY.search((base / d).relative_to(state).as_posix())
                         and (blobs or not BLOB_DIRS.search((base / d).relative_to(state).as_posix())))
        for f in sorted(files):
            yield base / f


# capture stores whose blob folder is plain files (blobs/sha256/<2>/<sha>) with a ``blobs``
# table naming each one's kind and whether it was dropped
# (a mail attachment's text is a loose ``<sha>.z``, a SharePoint file's a plain ``<sha>``)
TEXT_BLOB_STORES = ("sharepoint-capture", "mail-capture")
TEXT_BLOB_SUFFIXES = ("", ".z", ".zst")


def text_blob_rels(state: Path, store: str) -> list[str]:
    """The relative paths of a store's text blobs that exist on disk (none for a store with no
    ``blobs`` table or folder: nothing to copy, never an error)."""
    db = state / store / "capture.db"
    if not db.is_file():
        return []
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
        try:
            shas = [r[0] for r in con.execute(
                "SELECT sha256 FROM blobs WHERE kind = 'text' AND dropped_at IS NULL")]
        finally:
            con.close()
    except sqlite3.Error:
        return []
    out = []
    for sha in shas:
        if re.fullmatch(r"[0-9a-f]{64}", sha or ""):
            for suffix in TEXT_BLOB_SUFFIXES:
                rel = f"{store}/blobs/sha256/{sha[:2]}/{sha}{suffix}"
                if (state / rel).is_file():
                    out.append(rel)
                    break
    return out


def plan(state: Path, *, blobs: bool = False, only: tuple[str, ...] = (),
         text_blobs: bool = False) -> list[dict]:
    """Every file to copy: ``{"rel", "size", "kind"}``, biggest first. Only ``ALLOW`` names
    (narrowed by ``only``), never a ``DENY`` path, blob folders only with ``blobs``."""
    out = []
    roots = [n for n in ALLOW if not only or any(n == o or o.startswith(n + "/") for o in only)]
    for name in roots:
        top = state / name
        for p in _walk(state, top, blobs):
            rel = p.relative_to(state).as_posix()
            if only and not any(rel == o or rel.startswith(o.rstrip("/") + "/") for o in only):
                continue
            if DENY.search(rel) or (not blobs and BLOB_DIRS.search(rel)) or p.is_symlink():
                continue
            try:
                size = p.stat().st_size
            except OSError:
                continue
            out.append({"rel": rel, "size": size, "kind": kind_of(p)})
    if text_blobs and not blobs:   # ``blobs`` already holds every blob
        for store in TEXT_BLOB_STORES:
            if only and not any(store == o or o.startswith(store + "/") for o in only):
                continue
            for rel in text_blob_rels(state, store):
                try:
                    out.append({"rel": rel, "size": (state / rel).stat().st_size, "kind": "file"})
                except OSError:
                    continue
    out.sort(key=lambda r: -r["size"])
    return out


def _run(cmd: list[str], *, timeout: float, keep: str = "",
         env: dict | None = None) -> tuple[int, str]:
    """(exit code, the last 400 characters of stderr else stdout); ``keep="stdout"``: stdout
    whole, then stderr (rsync --stats prints its byte counts on stdout)."""
    try:
        got = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    if keep == "stdout":
        return got.returncode, (got.stdout or "") + (got.stderr or "")
    return got.returncode, (got.stderr or got.stdout or "").strip()[-400:]


def seed_stream(state: Path, rel: str, host: str, dest: str) -> dict:
    """A cold copy of a big store: its main file as it is now, zstd over one ssh stream (the
    page-by-page sync is bound by the link's round trips, ~3 MB/s a store; this moves the
    compressed bytes at the link's rate). The copy may be torn (no lock is taken: writers never
    wait); the ``sqlite3_rsync`` pass after it compares every page and makes it an exact
    snapshot."""
    remote = shlex.quote(f"{dest}/{rel}")
    cmd = (f"set -o pipefail; zstd -q -T4 -3 -c < {shlex.quote(str(state / rel))} | "
           + shlex.join(ssh_base() + [host])
           + " " + shlex.quote(f"umask 077; zstd -q -d -c > {remote}.seed && mv -f {remote}.seed {remote}"
                               f" && rm -f {remote}-journal {remote}-wal {remote}-shm"))
    try:
        got = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=8 * 3600)
    except subprocess.TimeoutExpired:
        return {"state": "failed", "error": "seed timeout"}
    if got.returncode != 0 and not (state / rel).exists():
        return {"state": "skipped", "why": "gone_since_listed"}
    return {"state": "ok" if got.returncode == 0 else "failed",
            **({} if got.returncode == 0 else {"error": (got.stderr or "")[-400:]})}


def remote_sizes(host: str, dest: str, rels: list[str]) -> dict[str, int]:
    """The size of each copy on the Spark now (absent: not in the result)."""
    if not rels:
        return {}
    script = "cd " + shlex.quote(dest) + " && for f in " + shlex.join(rels) + \
        "; do [ -f \"$f\" ] && printf '%s\\t%s\\n' \"$(stat -c %s \"$f\")\" \"$f\"; done; true"
    got = subprocess.run(ssh_base() + [host, script], capture_output=True, text=True, timeout=300)
    out = {}
    for line in got.stdout.splitlines():
        size, _, rel = line.partition("\t")
        if size.isdigit():
            out[rel] = int(size)
    return out


def sync_wal(state: Path, rel: str, host: str, dest: str, wrapper: str,
             stats: str | None = None) -> dict:
    """``stats``: a fresh file the zlib pipe appends its counts to (``--transport zlib``)."""
    env = None if stats is None else {**os.environ, STATS_ENV: stats}
    code, msg = _run([RSYNC_BIN, str(state / rel), f"{host}:{dest}/{rel}", "--exe", REMOTE_RSYNC_BIN,
                      "--ssh", wrapper, "--wal-only", "-v"], timeout=6 * 3600, env=env)
    wire = zpipe_wire(stats) if stats is not None else None
    if code != 0 and not (state / rel).exists():
        # a transient store removed between the listing and its copy is skipped; a store still
        # present that cannot be synced still fails
        return {"state": "skipped", "why": "gone_since_listed"}
    sent = re.search(r"sent ([\d,]+) bytes, received ([\d,]+) bytes", msg)
    return {"state": "ok" if code == 0 else "failed", "code": code,
            "sent": int(sent.group(1).replace(",", "")) if sent else None,
            **({} if stats is None else {"wire": wire}),
            **({} if code == 0 else {"error": msg})}


def sync_rollback(state: Path, rel: str, host: str, dest: str, size: int, tmpdir: str) -> dict:
    if size > ROLLBACK_MAX:
        return {"state": "skipped", "why": "rollback_store_too_big_to_lock"}
    local = Path(tmpdir) / rel.replace("/", "__")
    try:
        src = sqlite3.connect(f"file:{state / rel}?mode=ro", uri=True, timeout=10)
        dst = sqlite3.connect(local)
        try:
            src.backup(dst)
        finally:
            dst.close(); src.close()
    except sqlite3.Error as exc:
        local.unlink(missing_ok=True)
        if not (state / rel).exists():
            # a work file removed between the listing and its copy (a projection's staged
            # store): nothing to copy, said; any other error fails the sync
            return {"state": "skipped", "why": "gone_since_listed"}
        return {"state": "failed", "error": f"backup: {exc}"}
    try:
        return sync_file_from(local, rel, host, dest)
    finally:
        local.unlink(missing_ok=True)


def _rsync_sent(text: str) -> int | None:
    """``Total bytes sent`` of ``rsync --stats`` (what crossed the wire, compressed)."""
    m = re.search(r"Total bytes sent: ([\d,]+)", text)
    return int(m.group(1).replace(",", "")) if m else None


def sync_file_from(local: Path, rel: str, host: str, dest: str) -> dict:
    code, msg = _run(["rsync", "-t", "--compress", "--stats", "-e", shlex.join(ssh_base()),
                      str(local), f"{host}:{dest}/{rel}"], timeout=6 * 3600, keep="stdout")
    return {"state": "ok" if code == 0 else "failed", "sent": _rsync_sent(msg),
            **({} if code == 0 else {"error": msg[-400:]})}


def sync_files(state: Path, rels: list[str], host: str, dest: str) -> dict:
    """The plain files in one rsync (relative paths kept). A file removed between ``plan`` and
    rsync (exit 24 vanished, or exit 23 with listed paths now absent) is pruned and retried once
    so a live rotation does not fail the sync; any remaining error still fails."""
    if not rels:
        return {"state": "ok", "files": 0, "sent": 0}

    def run_batch(batch: list[str]) -> tuple[int, str]:
        with tempfile.NamedTemporaryFile("w", suffix=".list", delete=False) as f:
            f.write("\n".join(batch) + "\n")
            lst = f.name
        try:
            return _run(["rsync", "-t", "--compress", "--stats", "--files-from", lst, "-e",
                         shlex.join(ssh_base()), f"{state}/", f"{host}:{dest}/"], timeout=6 * 3600,
                        keep="stdout")
        finally:
            os.unlink(lst)

    current = list(rels)
    code, msg = run_batch(current)
    sent = _rsync_sent(msg)
    vanished = 0
    if code == 24:
        return {"state": "ok", "files": len(current), "sent": sent, "vanished_warning": True}
    if code == 23:
        still = [r for r in current if (state / r).exists()]
        vanished = len(current) - len(still)
        if vanished > 0:
            if not still:
                return {"state": "ok", "files": 0, "vanished": vanished}
            current = still
            code, msg = run_batch(current)
            again = _rsync_sent(msg)
            sent = None if sent is None and again is None else (sent or 0) + (again or 0)
            if code == 24:
                return {"state": "ok", "files": len(current), "sent": sent, "vanished": vanished,
                        "vanished_warning": True}
    return {"state": "ok" if code == 0 else "failed", "files": len(current), "sent": sent,
            **({"vanished": vanished} if vanished else {}),
            **({} if code == 0 else {"error": msg[-400:]})}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["--zpipe"]:
        return zpipe(argv[1:], stats=os.environ.get(STATS_ENV) or None)
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--host", required=True, choices=("s7d3d", "sb4ec"))
    ap.add_argument("--state", default=STATE)
    ap.add_argument("--dest", default=DEST)
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--blobs", action="store_true")
    ap.add_argument("--text-blobs", action="store_true",
                    help="only the extracted text of captured files, not the file bodies")
    ap.add_argument("--only", action="append", default=[])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--transport", choices=TRANSPORTS, default="zlib",
                    help="zlib: sqlite3_rsync through this script's zlib pipe (ssh without -C; "
                         "~0.15 of the pages cross); ssh: plain ssh -C (~0.65; the --via relay's "
                         "LAN, which costs nothing)")
    ap.add_argument("--via", choices=("s7d3d", "sb4ec"), default=None,
                    help="make --host's copy from this Spark's copy over the Sparks' LAN "
                         "(the box sends commands only)")
    a = ap.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9._-]+", a.dest):
        ap.error("--dest is a folder name under the Spark login's home")
    if a.via:
        if a.via == a.host:
            ap.error("--via is the other Spark")
        if a.dry_run:
            ap.error("--via runs on the other Spark: no --dry-run")
        return relay(a)
    state = Path(a.state)
    items = plan(state, blobs=a.blobs, only=tuple(a.only), text_blobs=a.text_blobs)
    if a.dry_run:
        for r in items:
            print(json.dumps(r))
        print(json.dumps({"summary": True, "files": len(items),
                          "bytes": sum(r["size"] for r in items)}))
        return 0
    if not os.access(RSYNC_BIN, os.X_OK):
        print(f"spark_state_sync: no sqlite3_rsync at {RSYNC_BIN} (deploy/spark/build_sqlite3_rsync.sh)",
              file=sys.stderr)
        return 2
    dirs = sorted({str(Path(a.dest, r["rel"]).parent) for r in items})
    code, msg = _run(ssh_base() + [a.host, "umask 077; mkdir -p -- " + shlex.join(dirs)], timeout=120)
    if code:
        print(f"spark_state_sync: cannot reach {a.host}: {msg}", file=sys.stderr)
        return 2
    wrapper_dir = tempfile.mkdtemp(prefix="plx-spark-sync-")  # tmp-lint: standalone sync script, removed in its own finally
    wrapper = os.path.join(wrapper_dir, "ssh")
    with open(wrapper, "w") as f:   # sqlite3_rsync runs --ssh as one program name
        if a.transport == "zlib":
            f.write("#!/bin/sh\nexec " + shlex.join([sys.executable, "-I", os.path.abspath(__file__),
                                                     "--zpipe"]) + ' "$@"\n')
        else:
            f.write("#!/bin/sh\nexec " + shlex.join(ssh_base() + ["-C"]) + ' "$@"\n')
    os.chmod(wrapper, 0o700)
    started = time.time()
    failed = 0

    have = remote_sizes(a.host, a.dest, [r["rel"] for r in items if r["kind"] == "wal"
                                         and r["size"] >= SEED_MIN])

    def one(r: dict) -> dict:
        t = time.time()
        seeded = None
        if r["kind"] == "wal" and r["size"] >= SEED_MIN and have.get(r["rel"], 0) < r["size"] // 2:
            seeded = seed_stream(state, r["rel"], a.host, a.dest)
            seeded["s"] = round(time.time() - t, 1)
        if seeded and seeded["state"] != "ok":
            res = seeded
        elif r["kind"] == "wal":
            stats = None
            if a.transport == "zlib":
                fd, stats = tempfile.mkstemp(prefix="zpipe-", dir=wrapper_dir)
                os.close(fd)
            res = sync_wal(state, r["rel"], a.host, a.dest, wrapper, stats)
            if seeded:
                res["seed"] = seeded
        else:
            res = sync_rollback(state, r["rel"], a.host, a.dest, r["size"], wrapper_dir)
        return {**r, **res, "s": round(time.time() - t, 1)}

    results: list[dict] = []
    try:
        stores = [r for r in items if r["kind"] != "file"]
        with ThreadPoolExecutor(max(1, a.jobs)) as pool:
            files_job = pool.submit(sync_files, state, [r["rel"] for r in items if r["kind"] == "file"],
                                    a.host, a.dest)
            for res in pool.map(one, stores):
                if res["state"] == "failed":
                    failed += 1
                    print(f"spark_state_sync[{a.host}] failed: {json.dumps(res)}",
                          file=sys.stderr, flush=True)
                print(json.dumps(res), flush=True)
                results.append(res)
            fr = files_job.result()
            results.append({"rel": "<files>", **fr})
            if fr["state"] == "failed":
                failed += 1
                print(f"spark_state_sync[{a.host}] failed: {json.dumps({'rel': '<files>', **fr})}",
                      file=sys.stderr, flush=True)
            print(json.dumps({"rel": "<files>", **fr}), flush=True)
    finally:
        for p in Path(wrapper_dir).iterdir():
            p.unlink(missing_ok=True)
        os.rmdir(wrapper_dir)
    summary = {"summary": True, "host": a.host, "files": len(items), "failed": failed,
               "bytes": sum(r["size"] for r in items), "s": round(time.time() - started, 1),
               **sent_summary(results)}
    print(json.dumps(summary), flush=True)
    # the journal keeps what was sent and by which stores (the unit drops stdout)
    print(f"spark_state_sync[{a.host}] {json.dumps(summary)}", file=sys.stderr, flush=True)
    return 1 if failed else 0


def sent_summary(results: list[dict]) -> dict:
    """What a run sent (its tools' own counts, before ssh compression): the total, the
    biggest stores, and how many results had no count (``sent_unknown``: a seed stream, a
    failed copy), said, never counted as zero silently."""
    known = [r for r in results if isinstance(r.get("sent"), int)]
    top = sorted(known, key=lambda r: -r["sent"])[:8]
    # what left for the Spark after compression: the zlib pipe's own count for a store,
    # rsync's (already compressed) count for files; a store synced over plain ssh -C has no
    # count of its own (``wire_unknown``)
    wired = [r.get("wire") if "wire" in r or r.get("kind") == "wal" else r.get("sent")
             for r in results]
    return {"sent_bytes": sum(r["sent"] for r in known),
            "sent_top": [[r.get("rel"), r["sent"]] for r in top],
            "sent_unknown": len(results) - len(known),
            "wire_bytes": sum(w for w in wired if isinstance(w, int)),
            "wire_unknown": sum(1 for w in wired if not isinstance(w, int))}


def relay_command(a: argparse.Namespace) -> str:
    """The command run on ``a.via``: this script over its copy toward ``a.host``, with its LAN
    ssh settings and its own sqlite3_rsync."""
    args = ["--host", a.host, "--state", f"$HOME/{a.dest}", "--dest", a.dest,
            "--jobs", str(a.jobs), "--transport", "ssh"]
    args += ["--blobs"] if a.blobs else []
    args += ["--text-blobs"] if a.text_blobs else []
    for o in a.only:
        args += ["--only", o]
    quoted = " ".join('"$HOME/' + x[6:] + '"' if x.startswith("$HOME/") else shlex.quote(x)
                      for x in args)
    return ("set -e; test -r \"$HOME/" + RELAY_SSH_CONFIG + "\" || { echo 'no LAN relay settings "
            "(~/" + RELAY_SSH_CONFIG + "): the copy is never sent from the box twice' >&2; "
            "exit 2; }; PLX_SPARK_SSH_CONFIG=\"$HOME/" + RELAY_SSH_CONFIG + "\" "
            "PLX_SQLITE3_RSYNC=\"$HOME/" + REMOTE_RSYNC_BIN + "\" exec python3 -I "
            "\"$HOME/" + RELAY_SCRIPT + "\" " + quoted)


def relay(a: argparse.Namespace) -> int:
    """``--via``: put this script on ``a.via`` (checked by its sha256), then run it there
    toward ``a.host`` over the LAN; its lines are printed as they come. The box sends the
    script and commands, never the copy."""
    body = Path(__file__).read_bytes()
    digest = __import__("hashlib").sha256(body).hexdigest()
    put = (f'mkdir -p "$(dirname "$HOME/{RELAY_SCRIPT}")" && cat > "$HOME/{RELAY_SCRIPT}.tmp" '
           f'&& mv "$HOME/{RELAY_SCRIPT}.tmp" "$HOME/{RELAY_SCRIPT}" && sha256sum "$HOME/{RELAY_SCRIPT}"')
    try:
        got = subprocess.run(ssh_base() + [a.via, put], input=body, capture_output=True,
                             timeout=300)
    except subprocess.TimeoutExpired:
        got = None
    if got is None or got.returncode != 0 or digest not in got.stdout.decode(errors="replace"):
        err = "timeout" if got is None else got.stderr.decode(errors="replace")[-300:]
        print(f"spark_state_sync: relay script not put on {a.via}: {err}", file=sys.stderr)
        return 2
    try:
        run = subprocess.run(ssh_base() + [a.via, relay_command(a)], timeout=8 * 3600)
    except subprocess.TimeoutExpired:
        print(f"spark_state_sync: relay {a.via} -> {a.host} timed out", file=sys.stderr)
        return 1
    return run.returncode


if __name__ == "__main__":
    sys.exit(main())
