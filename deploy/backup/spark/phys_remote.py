"""The backup host's side of the physical backup lifecycle (deploy/backup/physical_backup.py).

Run on the backup Spark (sb4ec) as ``python3 -I - <command> ...`` with this file on stdin, so
nothing has to be installed there and the box's release decides what runs. Stdlib only.

  inventory  every base backup (files, log, start WAL segment), each WAL archive directory
             (segments, bytes before each base's start, gaps, timelines, newest file) and the
             disks of this host, as one JSON object
  verify     one base: every file in its tar against the backup manifest's SHA256 (streamed
             from zstd, nothing written), the manifest's own checksum, the start WAL segment
             and every archived segment from it to the newest present and readable (lz4 -t);
             appends ``verified ...`` or ``verify_failed ...`` to the base's log
  prune      deletes what a plan names (bases, WAL before a cutoff); re-checks on this side
             that every kept base is verified and that no cutoff passes a kept base's start
  mark       appends one line (restore_ok / restore_failed) to a base's log

A base is ``<root>/base-<YYYYmmddTHHMMZ>/`` with ``base.tar.zst`` (and ``backup_manifest``
when it was taken to a directory) and its log ``<root>/base-<ts>.log``; ``done`` in the log
means the transfer finished. Exit codes: 0 ok, 1 a check failed (verify) or refused (prune),
2 usage.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import time
from typing import Any, Iterable, Optional

BASE_RE = re.compile(r"^base-\d{8}T\d{4}Z$")
# a WAL segment file in the archive: 24 hex digits (timeline, log, segment), lz4 or plain,
# the receiver's unfinished one ends in .partial
SEG_RE = re.compile(r"^([0-9A-F]{8})([0-9A-F]{8})([0-9A-F]{8})(\.lz4)?(\.partial)?$")
LABEL_RE = re.compile(r"START WAL LOCATION: [0-9A-F]+/[0-9A-F]+ \(file ([0-9A-F]{24})\)")
SEGS_PER_LOG = 0x100   # 16 MB segments: 256 per 4 GB "log" number (pg default wal_segment_size)
CHUNK = 1 << 20
LZ4_DEFAULT = "~/plx-backup/tools/root/usr/bin/lz4"


def now_utc() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def seg_key(name: str) -> str:
    """The part of a segment name pg_archivecleanup compares (log + segment, no timeline)."""
    return name[8:24]


def seg_next(name: str) -> str:
    tli, log, seg = int(name[:8], 16), int(name[8:16], 16), int(name[16:24], 16) + 1
    if seg >= SEGS_PER_LOG:
        log, seg = log + 1, 0
    return f"{tli:08X}{log:08X}{seg:08X}"


def read_log(root: Path, name: str) -> list[str]:
    try:
        return (root / f"{name}.log").read_text(errors="replace").splitlines()
    except OSError:
        return []


def append_log(root: Path, name: str, line: str) -> None:
    with open(root / f"{name}.log", "a") as fh:
        fh.write(line.rstrip("\n") + "\n")


def _zstd_stream(path: Path) -> subprocess.Popen:
    return subprocess.Popen(["zstd", "-q", "-d", "-c", str(path)], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)


def label_start_wal(base_dir: Path) -> Optional[str]:
    """The start WAL segment from the base's backup_label (pg_basebackup sends it first)."""
    tar_path = base_dir / "base.tar.zst"
    if not tar_path.is_file():
        return None
    proc = _zstd_stream(tar_path)
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
            for member in tar:
                if member.name.lstrip("./") == "backup_label":
                    fh = tar.extractfile(member)
                    text = fh.read().decode(errors="replace") if fh else ""
                    m = LABEL_RE.search(text)
                    return m.group(1) if m else None
                return None   # the first member is not backup_label: unknown, not guessed
    except (tarfile.TarError, OSError):
        return None
    finally:
        proc.kill()
        proc.wait()
        for fh in (proc.stdout, proc.stderr):
            if fh:
                fh.close()
    return None


def log_value(lines: Iterable[str], key: str) -> Optional[str]:
    """The last ``<key> <value>`` line's value."""
    found = None
    for line in lines:
        parts = line.split()
        if len(parts) >= 2 and parts[0] == key:
            found = parts[1]
    return found


def base_state(lines: list[str]) -> dict[str, Any]:
    """What the log says, the last word winning: done, verified, restore result."""
    out: dict[str, Any] = {"done": "done" in (l.strip() for l in lines), "verified": None,
                           "verify_failed": None, "verify_unsupported": None,
                           "restore_ok": None, "restore_failed": None}
    for line in lines:
        parts = line.split(maxsplit=2)
        if not parts:
            continue
        word = parts[0]
        when = parts[1] if len(parts) > 1 else ""
        if word == "verified":
            out["verified"], out["verify_failed"] = when, None
        elif word == "verify_failed":
            out["verify_failed"] = line.strip()
            out["verified"] = None
        elif word == "verify_unsupported":
            out["verify_unsupported"] = when
        elif word == "restore_ok":
            out["restore_ok"], out["restore_failed"] = when, None
        elif word == "restore_failed":
            out["restore_failed"] = line.strip()
    return out


def wal_listing(wal_dir: Path) -> dict[str, Any]:
    """Segments (sorted by log+segment), sizes, the newest file's mtime, gaps, timelines."""
    segs: list[tuple[str, int, bool]] = []
    other: list[str] = []
    newest = 0.0
    try:
        entries = list(os.scandir(wal_dir))
    except OSError as exc:
        return {"error": f"{type(exc).__name__}: {exc}", "segments": []}
    for e in entries:
        try:
            st = e.stat()
        except OSError:
            continue
        newest = max(newest, st.st_mtime)
        m = SEG_RE.match(e.name)
        if m and e.is_file():
            segs.append((m.group(1) + m.group(2) + m.group(3), st.st_size,
                         bool(m.group(5))))
        else:
            other.append(e.name)
    segs.sort(key=lambda s: (seg_key(s[0]), s[2]))
    return {"segments": segs, "other": sorted(other), "newest_mtime": newest or None}


def gaps(names: list[str]) -> list[str]:
    """``<after>..<before>`` for every break in the run of segment names."""
    out = []
    for a, b in zip(names, names[1:]):
        if a == b:
            continue
        if seg_key(seg_next(a)) != seg_key(b):
            out.append(f"{a}..{b}")
    return out


def disks() -> list[dict[str, Any]]:
    """Every mounted local filesystem (ext4, xfs, btrfs, zfs) with its use."""
    found, seen = [], set()
    try:
        lines = Path("/proc/mounts").read_text().splitlines()
    except OSError:
        return []
    for line in lines:
        parts = line.split()
        if len(parts) < 3 or parts[2] not in ("ext4", "xfs", "btrfs", "zfs"):
            continue
        mount = parts[1].replace("\\040", " ")
        try:
            st = os.statvfs(mount)
        except OSError:
            continue
        key = (st.f_blocks, st.f_bfree, parts[0])
        if key in seen:   # a bind mount of the same filesystem
            continue
        seen.add(key)
        size = st.f_blocks * st.f_frsize
        avail = st.f_bavail * st.f_frsize
        used = size - st.f_bfree * st.f_frsize
        found.append({"mount": mount, "size": size, "used": used, "avail": avail,
                      "used_pct": round(100.0 * used / (used + avail), 1) if used + avail else None})
    return found


def receiver_state(unit: str) -> str:
    try:
        out = subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True,
                             text=True, timeout=20)
        return out.stdout.strip() or f"exit {out.returncode}"
    except (OSError, subprocess.SubprocessError) as exc:
        return f"unreadable: {type(exc).__name__}"


def inventory(root: Path, wal_dirs: list[str], receiver: str) -> dict[str, Any]:
    bases = []
    for d in sorted(root.glob("base-*")):
        if not d.is_dir() or not BASE_RE.match(d.name):
            continue
        lines = read_log(root, d.name)
        files = {}
        for f in d.iterdir():
            try:
                files[f.name] = f.stat().st_size
            except OSError:
                continue
        try:
            mtime = max([d.stat().st_mtime] + [(d / f).stat().st_mtime for f in files])
        except OSError:
            mtime = None
        start = log_value(lines, "start_wal")
        state = base_state(lines)
        if start is None and state["done"] and "base.tar.zst" in files:
            start = label_start_wal(d)
            if start:
                append_log(root, d.name, f"start_wal {start} (backup_label, read {now_utc()})")
        bases.append({"name": d.name, "files": files, "bytes": sum(files.values()),
                      "mtime": mtime, "start_wal": start, **state})
    # logs without a directory are left over from a removed base: listed, never guessed at
    orphans = sorted(p.name for p in root.glob("base-*.log")
                     if not (root / p.name[:-4]).is_dir())
    wal: dict[str, Any] = {}
    starts = sorted({b["start_wal"] for b in bases if b["start_wal"]}, key=seg_key)
    for rel in wal_dirs:
        path = Path(os.path.expanduser(rel)) if rel.startswith("~") else Path.home() / rel
        listing = wal_listing(path)
        segs = listing.pop("segments")
        names = [s[0] for s in segs if not s[2]]
        before = {}
        for start in starts:
            k = seg_key(start)
            sel = [s for s in segs if seg_key(s[0]) < k]
            before[start] = {"count": len(sel), "bytes": sum(s[1] for s in sel)}
        wal[rel] = {**listing, "count": len(segs), "bytes": sum(s[1] for s in segs),
                    "first": segs[0][0] if segs else None,
                    "last": segs[-1][0] if segs else None,
                    "partials": [s[0] for s in segs if s[2]],
                    "timelines": sorted({s[0][:8] for s in segs}),
                    "gaps": gaps(names), "before": before}
    return {"at": now_utc(), "root": str(root), "bases": bases, "orphan_logs": orphans,
            "wal": wal, "disks": disks(), "receiver": receiver_state(receiver) if receiver else None}


# ---- verify -----------------------------------------------------------------------------

def _manifest_ok(raw: bytes) -> tuple[bool, str]:
    """The manifest's own checksum: sha256 of every byte before its last line."""
    i = raw.rfind(b'"Manifest-Checksum"')
    if i < 0:
        return False, "manifest has no Manifest-Checksum"
    m = re.match(rb'"Manifest-Checksum"\s*:\s*"([0-9a-f]{64})"', raw[i:])
    if not m:
        return False, "manifest checksum unreadable"
    got = hashlib.sha256(raw[:raw.rfind(b"\n", 0, i) + 1]).hexdigest()
    return (got == m.group(1).decode()), ("" if got == m.group(1).decode()
                                          else "manifest checksum differs")


def scan_tar(stream, prefix: str = "") -> dict[str, Any]:
    """Hash every regular file of one tar stream. ``prefix`` is the path the tar's root has in
    the backup manifest ("" for base.tar, ``pg_tblspc/<oid>/`` for a tablespace's tar)."""
    seen: dict[str, tuple[int, str]] = {}
    manifest_raw = None
    label = None
    first = None
    with tarfile.open(fileobj=stream, mode="r|") as tar:
        for member in tar:
            name = member.name[2:] if member.name.startswith("./") else member.name
            if first is None:
                first = name
            if not member.isfile():
                continue
            fh = tar.extractfile(member)
            h = hashlib.sha256()
            n = 0
            keep = not prefix and name in ("backup_manifest", "backup_label")
            kept = bytearray()
            while fh is not None:
                chunk = fh.read(CHUNK)
                if not chunk:
                    break
                n += len(chunk)
                h.update(chunk)
                if keep:
                    kept += chunk
            if keep and name == "backup_manifest":
                manifest_raw = bytes(kept)
                continue
            if keep and name == "backup_label":
                label = bytes(kept).decode(errors="replace")
            seen[prefix + name] = (n, h.hexdigest())
    return {"seen": seen, "manifest": manifest_raw, "label": label, "first": first}


def verify_tar(stream, separate_manifest: Optional[bytes],
               extra: Optional[list[tuple[str, Any]]] = None) -> dict[str, Any]:
    """Hash every regular file of base.tar (a stream) and of each tablespace's tar
    (``extra``: (prefix, stream) pairs) and compare with the backup manifest."""
    scanned = scan_tar(stream)
    seen = scanned["seen"]
    for prefix, st in extra or []:
        seen.update(scan_tar(st, prefix)["seen"])
    manifest_raw = separate_manifest if separate_manifest is not None else scanned["manifest"]
    label = scanned["label"]
    first = scanned["first"]
    problems: list[str] = []
    if manifest_raw is None:
        return {"ok": False, "problems": ["no backup_manifest (in the tar or beside it)"]}
    ok, why = _manifest_ok(manifest_raw)
    if not ok:
        problems.append(why)
    try:
        manifest = json.loads(manifest_raw)
    except ValueError:
        return {"ok": False, "problems": problems + ["backup_manifest is not JSON"]}
    want = {f["Path"]: f for f in manifest.get("Files") or []}
    algos = {f.get("Checksum-Algorithm") for f in want.values()}
    if algos - {"SHA256"}:
        problems.append(f"manifest checksums are {sorted(a or 'none' for a in algos)}, not SHA256")
    missing = sorted(set(want) - set(seen))
    extra = sorted(set(seen) - set(want))
    wrong = sorted(p for p in set(want) & set(seen)
                   if seen[p][0] != want[p].get("Size")
                   or (want[p].get("Checksum-Algorithm") == "SHA256"
                       and seen[p][1] != want[p].get("Checksum")))
    if missing:
        problems.append(f"{len(missing)} manifest files missing from the tar: {missing[:5]}")
    if extra:
        problems.append(f"{len(extra)} files in the tar not in the manifest: {extra[:5]}")
    if wrong:
        problems.append(f"{len(wrong)} files differ from the manifest: {wrong[:5]}")
    start = None
    if label:
        m = LABEL_RE.search(label)
        start = m.group(1) if m else None
    if start is None:
        problems.append("backup_label missing or without START WAL LOCATION")
    ranges = manifest.get("WAL-Ranges") or []
    return {"ok": not problems, "problems": problems, "files": len(seen),
            "bytes": sum(v[0] for v in seen.values()), "start_wal": start,
            "timelines": sorted({r.get("Timeline") for r in ranges}), "first_member": first}


def wal_chain(wal_dirs: list[str], start: str, lz4: str, test: bool) -> dict[str, Any]:
    """Every segment from ``start`` to the newest finished one, in one run, each readable."""
    have: dict[str, Path] = {}
    for rel in wal_dirs:
        path = Path(os.path.expanduser(rel)) if rel.startswith("~") else Path.home() / rel
        listing = wal_listing(path)
        for name, _size, partial in listing["segments"]:
            if partial or seg_key(name) < seg_key(start):
                continue
            for suffix in (".lz4", ""):
                if (path / (name + suffix)).is_file():
                    have.setdefault(name, path / (name + suffix))
                    break
    names = sorted(have, key=seg_key)
    problems = []
    if not names or seg_key(names[0]) != seg_key(start):
        problems.append(f"start segment {start} not in the archive")
    tl = {n[:8] for n in names}
    if len(tl) > 1:
        problems.append(f"more than one timeline in the archive after the base: {sorted(tl)}")
    holes = gaps(names)
    if holes:
        problems.append(f"gaps in the archive: {holes[:5]}")
    unreadable = []
    if test and not problems:
        exe = os.path.expanduser(lz4)
        for n in names:
            p = have[n]
            if p.suffix != ".lz4":
                continue
            r = subprocess.run([exe, "-q", "-t", str(p)], capture_output=True)
            if r.returncode != 0:
                unreadable.append(n)
        if unreadable:
            problems.append(f"{len(unreadable)} segments do not decompress: {unreadable[:5]}")
    return {"ok": not problems, "problems": problems, "segments": len(names),
            "last": names[-1] if names else None}


def verify(root: Path, name: str, wal_dirs: list[str], lz4: str) -> dict[str, Any]:
    if not BASE_RE.match(name):
        return {"ok": False, "problems": ["bad base name"]}
    d = root / name
    tar_path = d / "base.tar.zst"
    if not tar_path.is_file():
        result = {"ok": False, "problems": ["no base.tar.zst (a sealed or partial base)"]}
    else:
        side = (d / "backup_manifest").read_bytes() if (d / "backup_manifest").is_file() else None
        # one tar per tablespace beside base.tar.zst: <oid>.tar.zst, rooted at that tablespace
        extras = [(f"pg_tblspc/{t.name[:-len('.tar.zst')]}/", t) for t in sorted(d.glob("*.tar.zst"))
                  if t.name != "base.tar.zst" and re.fullmatch(r"[0-9]{1,10}\.tar\.zst", t.name)]
        procs = [_zstd_stream(tar_path)] + [_zstd_stream(t) for _, t in extras]
        proc = procs[0]
        t0 = time.time()
        try:
            result = verify_tar(proc.stdout, side,
                                [(pre, pr.stdout) for (pre, _), pr in zip(extras, procs[1:])])
        except (tarfile.TarError, OSError, EOFError) as exc:
            result = {"ok": False, "problems": [f"tar unreadable: {type(exc).__name__}: {exc}"]}
        finally:
            errs = []
            rcs = []
            for pr in procs:
                if pr.stdout:
                    pr.stdout.close()
                errs.append(pr.stderr.read().decode(errors="replace").strip() if pr.stderr else "")
                if pr.stderr:
                    pr.stderr.close()
                rcs.append(pr.wait())
        bad = [(i, rc) for i, rc in enumerate(rcs) if rc != 0]
        if bad:
            result["ok"] = False
            result.setdefault("problems", []).append(
                f"zstd exit {bad[0][1]} (tar {bad[0][0]}): {errs[bad[0][0]][:200]}")
        result["seconds"] = round(time.time() - t0)
        if result.get("start_wal"):
            chain = wal_chain(wal_dirs, result["start_wal"], lz4, test=True)
            result["wal"] = chain
            if not chain["ok"]:
                result["ok"] = False
                result["problems"] = result.get("problems", []) + chain["problems"]
    if result["ok"]:
        if log_value(read_log(root, name), "start_wal") is None:
            append_log(root, name, f"start_wal {result['start_wal']} (backup_label)")
        append_log(root, name, f"verified {now_utc()} files={result['files']} "
                               f"bytes={result['bytes']} wal_to={result['wal']['last']}")
    elif result.get("problems") and all("not SHA256" in p for p in result["problems"]):
        # an older base (CRC32C manifest): this check cannot judge it; not a failure
        result["unsupported"] = True
        append_log(root, name, f"verify_unsupported {now_utc()} {result['problems'][0]}"[:500])
    else:
        why = "; ".join(result.get("problems") or ["unknown"])[:400].replace("\n", " ")
        append_log(root, name, f"verify_failed {now_utc()} {why}")
    return result


# ---- prune ------------------------------------------------------------------------------

def _size(path: Path) -> int:
    if path.is_file() or path.is_symlink():
        return path.lstat().st_size
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total


def prune(root: Path, plan: dict[str, Any], wal_dirs: list[str]) -> dict[str, Any]:
    """Apply a plan from the box; refuse it whole when this side disagrees."""
    keep = list(plan.get("keep") or [])
    states = {}
    for name in keep:
        if not BASE_RE.match(name) or not (root / name).is_dir():
            return {"ok": False, "refused": f"kept base {name!r} is not here"}
        lines = read_log(root, name)
        st = base_state(lines)
        if not (st["done"] and (st["verified"] or st["restore_ok"])):
            return {"ok": False, "refused": f"kept base {name} is not verified here"}
        states[name] = log_value(lines, "start_wal")
    if plan.get("wal") and not keep:
        return {"ok": False, "refused": "a WAL cut with no verified base kept"}
    starts = [s for s in states.values() if s]
    done = []
    gone = set()
    for act in plan.get("bases") or []:
        name = act.get("name", "")
        if not BASE_RE.match(name) or name in keep:
            return {"ok": False, "refused": f"base {name!r} may not be removed", "done": done}
        gone.add(name)
    # never a plan that removes a finished base and leaves no verified one behind
    left_ok = []
    finished_gone = []
    for d in root.glob("base-*"):
        if not d.is_dir() or not BASE_RE.match(d.name):
            continue
        st = base_state(read_log(root, d.name))
        if d.name in gone:
            if st["done"]:
                finished_gone.append(d.name)
        elif st["done"] and (st["verified"] or st["restore_ok"]) and not (
                st["verify_failed"] or st["restore_failed"]):
            left_ok.append(d.name)
    if finished_gone and not left_ok:
        return {"ok": False, "refused": f"removing {sorted(finished_gone)} would leave no "
                                        "verified base", "done": done}
    for act in plan.get("wal") or []:
        cut = act.get("before", "")
        if not re.fullmatch(r"[0-9A-F]{24}", cut) or act.get("dir") not in wal_dirs:
            return {"ok": False, "refused": f"bad WAL cut {act!r}", "done": done}
        if len(starts) != len(keep) or any(seg_key(cut) > seg_key(s) for s in starts):
            return {"ok": False, "refused": f"WAL cut {cut} passes a kept base's start",
                    "done": done}
    for act in plan.get("bases") or []:
        name = act["name"]
        d, log = root / name, root / f"{name}.log"
        size = (_size(d) if d.exists() else 0) + (_size(log) if log.exists() else 0)
        # the log first: a crash mid-way leaves a directory with no log, which reads as an
        # unfinished base (removed later), never as a half-deleted base that looks verified
        if log.exists():
            log.unlink()
        if d.exists():
            shutil.rmtree(d)
        done.append({"path": str(d), "bytes": size, "why": act.get("why", "")})
    for act in plan.get("wal") or []:
        rel, cut = act["dir"], act["before"]
        path = Path(os.path.expanduser(rel)) if rel.startswith("~") else Path.home() / rel
        n = size = 0
        first = last = None
        for e in sorted(os.scandir(path), key=lambda e: e.name):
            m = SEG_RE.match(e.name)
            if not m or not e.is_file():
                continue   # .history and anything unknown stay
            name = m.group(1) + m.group(2) + m.group(3)
            if seg_key(name) >= seg_key(cut):
                continue
            size += e.stat().st_size
            os.unlink(e.path)
            n += 1
            first = first or name
            last = name
        done.append({"path": str(path), "files": n, "bytes": size, "from": first, "to": last,
                     "why": act.get("why", "")})
    return {"ok": True, "done": done}


def discard(root: Path, name: str) -> dict[str, Any]:
    """Remove what a base that was never finished left (a failed transfer's empty or partial
    files). A base with a ``done`` line is never touched here: only the policy removes those."""
    if not BASE_RE.match(name):
        return {"ok": False, "refused": "bad base name"}
    d, log = root / name, root / f"{name}.log"
    if log.exists() and base_state(read_log(root, name))["done"]:
        return {"ok": False, "refused": f"{name} is finished"}
    size = _size(d) if d.exists() else 0
    if d.exists():
        shutil.rmtree(d)
    if log.exists():
        log.unlink()
    return {"ok": True, "removed": name, "bytes": size}


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="phys_remote")
    ap.add_argument("command", choices=("inventory", "verify", "prune", "mark", "discard"))
    ap.add_argument("--root", default="~/plx-backup")
    ap.add_argument("--wal", action="append", default=[])
    ap.add_argument("--receiver", default="")
    ap.add_argument("--base", default="")
    ap.add_argument("--line", default="")
    ap.add_argument("--plan", default="", help="base64 JSON")
    ap.add_argument("--lz4", default=LZ4_DEFAULT)
    a = ap.parse_args(argv)
    root = Path(os.path.expanduser(a.root))
    if a.command == "inventory":
        out = inventory(root, a.wal, a.receiver)
    elif a.command == "verify":
        out = verify(root, a.base, a.wal, a.lz4)
    elif a.command == "prune":
        try:
            plan = json.loads(base64.b64decode(a.plan))
        except ValueError:
            print(json.dumps({"ok": False, "refused": "plan unreadable"}))
            return 2
        out = prune(root, plan, a.wal)
    elif a.command == "discard":
        out = discard(root, a.base)
    else:
        if not BASE_RE.match(a.base) or not (root / a.base).is_dir() or \
                not re.fullmatch(r"(restore_ok|restore_failed) [ -~]{1,400}", a.line):
            print(json.dumps({"ok": False, "refused": "bad mark"}))
            return 2
        append_log(root, a.base, a.line)
        out = {"ok": True}
    print(json.dumps(out))
    return 0 if out.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
