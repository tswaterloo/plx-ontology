"""
One JSON line per review, appended under a lock, never rewritten:

    {"sha": <40 hex>, "verdict": "PASS"|"FAIL"|"CHANGES_REQUIRED", "reviewer": ..., "at": ...,
     "of": <40 hex>, "basis": "test-only"|"merge-only", "note": ...,
     "human": true, "quote": <the person's own words>, "by": <the person>, "recorder": <user, pid, process>}

The ledger keeps the
quote, who said it, the recording process and the time, and plx-ship logs every human PASS with its
quote so a person can audit it.

One that does needs
its newest line to be a human-recorded PASS.
A line with a "fixes" field (the retired release gate's) is read as
before; the field means nothing now.

``Sha`` carries the PASS of the
reviewed commit ``of`` because every commit between them that is not on origin/main is a merge
that resolved nothing by hand (merge-only) or changes test files only (test-only). ``add``
proves that from git before it writes the line; it never takes the claim on trust.

A commit passes when its newest line is a PASS (a later FAIL withdraws an earlier PASS) and, for
an equivalence line, ``of`` passes too. A commit that changes a security path (``security-paths.json``
beside this file, read from origin/main by the lander) also needs that newest PASS to be
human-recorded (``--human``: a named person approved it).

    python3 -m tools.reviews_ledger add <sha> <verdict> <recorder> [--of <reviewed>] [--note T]
                                       [--human --quote "<the person's words>" --by <person>]
    python3 -m tools.reviews_ledger check <sha> [--base <main sha>] [--risky-only]
                                       exit 0 pass, 1 needs review
    python3 -m tools.reviews_ledger release <held-file> <queue-file>
                                       move every held queue line that now passes to the queue

``--ledger`` (default $REVIEWS_LEDGER or /data/scratch/reviews-ledger.jsonl) and ``--repo`` (the
git repository commits are resolved in; default the current directory) apply to each command.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Optional, Sequence

from tools.import_graph import is_test_path

LEDGER = Path(os.environ.get("REVIEWS_LEDGER", "/data/scratch/reviews-ledger.jsonl"))
SECURITY_PATHS = Path(__file__).with_name("security-paths.json")
VERDICTS = ("PASS", "FAIL", "CHANGES_REQUIRED")
MAIN = "origin/main"


class LedgerError(Exception):
    """A line the ledger refuses to write, or a ledger it cannot read: never a pass."""


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)


def resolve(repo: Path, sha: str) -> str:
    """The full id of commit ``sha`` in ``repo``; an unknown or ambiguous id is refused."""
    if not sha or not all(c in "0123456789abcdefABCDEF" for c in sha) or len(sha) < 7:
        raise LedgerError(f"{sha!r} is not a commit id")
    done = _git(repo, "rev-parse", "--verify", "-q", f"{sha}^{{commit}}")
    if done.returncode != 0:
        raise LedgerError(f"{sha} is not a commit of {repo}")
    return done.stdout.strip()


def read(ledger: Path) -> list[dict]:
    """Every line of the ledger. A line that is not a JSON object with a sha and a verdict makes
    the whole ledger unreadable (a damaged ledger must not decide anything)."""
    if not ledger.exists():
        return []
    out = []
    for n, line in enumerate(ledger.read_text().splitlines(), 1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError as error:
            raise LedgerError(f"{ledger}:{n} is not JSON ({error})") from None
        if not isinstance(entry, dict) or not isinstance(entry.get("sha"), str) or \
                entry.get("verdict") not in VERDICTS:
            raise LedgerError(f"{ledger}:{n} has no sha or no known verdict")
        out.append(entry)
    return out


def verdict(entries: Sequence[dict], sha: str, _seen: frozenset = frozenset()) -> tuple[bool, str]:
    """(passes, why) for the full id ``sha``."""
    mine = [e for e in entries if e["sha"] == sha]
    if not mine:
        return False, f"needs review: no review recorded for {sha[:10]}"
    last = mine[-1]
    if last["verdict"] != "PASS":
        return False, f"needs review: newest review of {sha[:10]} is {last['verdict']} ({last.get('reviewer', '?')})"
    of = last.get("of")
    if not of:
        return True, f"PASS by {last.get('reviewer', '?')} at {last.get('at', '?')}"
    if of in _seen or of == sha:
        return False, f"needs review: equivalence loop at {sha[:10]}"
    ok, why = verdict(entries, of, _seen | {sha})
    if not ok:
        return False, f"needs review: {sha[:10]} is {last.get('basis', '?')} of {of[:10]}, which {why.removeprefix('needs review: ')}"
    return True, f"{last.get('basis', '?')} of {of[:10]} ({why})"


def equivalence(repo: Path, reviewed: str, sha: str) -> str:
    """'merge-only' or 'test-only' when ``sha`` differs from ``reviewed`` only by merges that
    resolved nothing by hand and commits that change test files only (commits already on
    origin/main do not count: their own reviews covered them). Anything else is refused."""
    if _git(repo, "merge-base", "--is-ancestor", reviewed, sha).returncode != 0:
        raise LedgerError(f"{reviewed[:10]} is not an ancestor of {sha[:10]}")
    if _git(repo, "rev-parse", "--verify", "-q", MAIN).returncode != 0:
        raise LedgerError(f"no {MAIN} in {repo} to tell the lane's commits from main's")
    listed = _git(repo, "rev-list", "--parents", sha, f"^{reviewed}", f"^{MAIN}")
    if listed.returncode != 0:
        raise LedgerError(f"git rev-list failed: {listed.stderr.strip()[:200]}")
    tested = False
    for line in listed.stdout.split("\n"):
        if not line.strip():
            continue
        commit, *parents = line.split()
        if len(parents) > 1:   # a merge: only what it changed beyond both sides (a hand resolution)
            changed = _git(repo, "diff-tree", "--cc", "--no-commit-id", "--name-only", commit)
        else:
            changed = _git(repo, "diff-tree", "-r", "--no-commit-id", "--name-only", "--root", commit)
        if changed.returncode != 0:
            raise LedgerError(f"git diff-tree {commit[:10]} failed")
        files = [f for f in changed.stdout.split("\n") if f]
        bad = [f for f in files if not is_test_path(f)]
        if bad:
            raise LedgerError(f"{commit[:10]} changes non-test files ({', '.join(bad[:3])}): "
                              f"{sha[:10]} needs its own review")
        tested = tested or bool(files)
    return "test-only" if tested else "merge-only"


def _locked_append(ledger: Path, line: str) -> None:
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with open(ledger, "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def add(ledger: Path, repo: Path, sha: str, verdict_: str, reviewer: str,
        of: Optional[str] = None, note: str = "", at: Optional[str] = None,
        human: bool = False, quote: str = "", by: str = "") -> dict:
    v = verdict_.strip().upper()
    if v not in VERDICTS:
        raise LedgerError(f"verdict {verdict_!r} is not one of {', '.join(VERDICTS)}")
    if not reviewer.strip():
        raise LedgerError("a review needs its reviewer")
    entry = {"sha": resolve(repo, sha), "verdict": v, "reviewer": reviewer.strip(),
             "at": at or dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
    if of:
        if v != "PASS":
            raise LedgerError("--of records a PASS carried from a reviewed commit")
        entry["of"] = resolve(repo, of)
        ok, why = verdict(read(ledger), entry["of"])
        if not ok:
            raise LedgerError(f"{entry['of'][:10]} has no PASS to carry ({why})")
        entry["basis"] = equivalence(repo, entry["of"], entry["sha"])
    if human:
        if not quote.strip() or not by.strip():
            raise LedgerError("--human needs --quote (the person's own words) and --by (the person)")
        entry.update(human=True, quote=quote.strip(), by=by.strip(), recorder=recorder())
    if note:
        entry["note"] = note
    _locked_append(ledger, json.dumps(entry, sort_keys=True))
    return entry


NEEDS = ("review", "human")


def security_groups(path: Path = SECURITY_PATHS) -> dict[str, tuple[str, list[str]]]:
    """``{group: (needs, [path...])}`` from ``{"groups": {<name>: {"needs": "review"|"human",
    "paths": [...]}}}``: ``review`` asks for any reviewer's PASS, ``human`` for one a person recorded.
    Any other shape is unreadable, so nothing is decided on half a list."""
    try:
        raw = json.loads(path.read_text())["groups"]
        out = {name: (g["needs"], list(g["paths"])) for name, g in raw.items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise LedgerError(f"security path list {path} unreadable ({error})") from None
    for name, (needs, paths) in out.items():
        if needs not in NEEDS or not paths or not all(isinstance(p, str) and p for p in paths):
            raise LedgerError(f"security path list {path}: group {name!r} needs one of {NEEDS} and paths")
    if not out:
        raise LedgerError(f"security path list {path} has no group")
    return out


def security_paths(path: Path = SECURITY_PATHS) -> list[str]:
    return [p for _needs, paths in security_groups(path).values() for p in paths]


def _covers(pattern: str, f: str) -> bool:
    return f == pattern or (pattern.endswith("/") and f.startswith(pattern))


def touched_security(repo: Path, base: str, sha: str, paths: Sequence[str]) -> list[str]:
    """The security paths the branch changes against ``base`` (what the merge brings in). A rename
    is both its old and its new path (--no-renames): moving a file off the list is a change to it."""
    done = _git(repo, "diff", "--no-renames", "--name-only", f"{base}...{sha}")
    if done.returncode != 0:
        raise LedgerError(f"git diff {base[:10]}...{sha[:10]} failed")
    return [f for f in done.stdout.split("\n") if f and any(_covers(p, f) for p in paths)]


def needs_human(hit: Sequence[str], groups: dict[str, tuple[str, list[str]]]) -> list[str]:
    """The groups among those ``hit`` touches whose PASS a person must record."""
    return sorted(name for name, (needs, paths) in groups.items()
                  if needs == "human" and any(_covers(p, f) for p in paths for f in hit))


def check(ledger: Path, repo: Path, sha: str, base: Optional[str] = None,
          risky_only: bool = False) -> tuple[bool, str]:
    """(passes, why). One that does needs a human-recorded PASS."""
    try:
        full = resolve(repo, sha)
        entries = read(ledger)
        if risky_only:
            if base is None:
                raise LedgerError("--risky-only needs --base (what the lane changes is read against it)")
            groups = security_groups()
            hit = touched_security(repo, resolve(repo, base), full, security_paths())
            if not hit:
                return True, f"no risky path changed by {full[:10]}: no review record needed"
            ok, why = verdict(entries, full)
            if not ok:
                return False, f"{why} (risky paths: {', '.join(hit[:6])}; plx_ship.py review <sha> PASS <reviewer>)"
            human = needs_human(hit, groups)
            if human and not [e for e in entries if e["sha"] == full][-1].get("human"):
                return False, (f"needs review: {full[:10]} changes {', '.join(human)} paths ({', '.join(hit[:6])}): "
                               "it needs a person's PASS, recorded by the supervisor with their own words (plx_ship.py review --quote --by)")
            return True, why + (f" (human: {said(entries, full)}, " if human else " (reviewed, ") + "risky paths)"
        ok, why = verdict(entries, full)
        if not ok or base is None:
            return ok, why
        hit = touched_security(repo, resolve(repo, base), full, security_paths())
        if needs_human(hit, security_groups()) and not [e for e in entries if e["sha"] == full][-1].get("human"):
            return False, (f"needs review: {full[:10]} changes security paths ({', '.join(hit)}): "
                           "it needs a human PASS (review_add.sh --human --quote ... --by ...)")
        return True, why + (" (human-recorded, security paths)" if hit else "")
    except LedgerError as error:
        return False, f"needs review: {error}"


def release(ledger: Path, repo: Path, held: Path, queue: Path) -> list[str]:
    """Move every held queue line (``branch|sha|...``) whose commit now passes to the end of the
    queue, under the queue writers' lock (``<queue>.lock``, as landq_add.sh). Returns them."""
    if not held.exists():
        return []
    with open(f"{queue}.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        moved, kept = [], []
        for line in held.read_text().splitlines():
            if not line.strip():
                continue
            fields = line.split("|")
            ok = len(fields) >= 2 and check(ledger, repo, fields[1])[0]
            (moved if ok else kept).append(line)
        if moved:
            with open(queue, "a") as handle:
                handle.write("".join(m + "\n" for m in moved))
            tmp = held.with_name(held.name + ".new")
            tmp.write_text("".join(k + "\n" for k in kept))
            os.replace(tmp, held)
    return moved


def recorder() -> str:
    """Who wrote the line: the user, this process and its parent's command (the audit trail)."""
    import getpass
    try:
        parent = Path(f"/proc/{os.getppid()}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        parent = "?"
    return f"{getpass.getuser()} pid {os.getpid()} parent {os.getppid()}: {parent.strip()[:200]}"


def said(entries: Sequence[dict], sha: str) -> str:
    """'<by>: "<quote>" (recorded by <reviewer> at <at>)' of the newest line of ``sha``."""
    last = [e for e in entries if e["sha"] == sha][-1]
    return (f"{last.get('by', '?')}: \"{last.get('quote', '')}\" "
            f"(recorded by {last.get('reviewer', '?')} at {last.get('at', '?')})")


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m tools.reviews_ledger",
                                 description=__doc__.split("\n\n")[0])
    ap.add_argument("--ledger", type=Path, default=LEDGER)
    ap.add_argument("--repo", type=Path, default=Path("."))
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("sha")
    a.add_argument("verdict")
    a.add_argument("reviewer")
    a.add_argument("--of", help="the reviewed commit whose PASS this commit carries")
    a.add_argument("--note", default="")
    a.add_argument("--at", help="when the review was given (ISO 8601; default now)")
    a.add_argument("--quote", default="", help="with --human: the person's own words approving it")
    a.add_argument("--by", default="", help="with --human: the person who said them")
    a.add_argument("--human", action="store_true", help="a named person gave this verdict "
                   "(needed for a change to a security path)")
    c = sub.add_parser("check")
    c.add_argument("sha")
    c.add_argument("--base", help="origin/main before the merge: also require a human PASS "
                   "when the lane changes a security path")
    c.add_argument("--risky-only", action="store_true", help="plx-ship: no record needed unless "
                   "the lane changes a security path (then a human PASS); needs --base")
    r = sub.add_parser("release")
    r.add_argument("held", type=Path)
    r.add_argument("queue", type=Path)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "add":
            entry = add(args.ledger, args.repo, args.sha, args.verdict, args.reviewer,
                        of=args.of, note=args.note, at=args.at, human=args.human,
                        quote=args.quote, by=args.by)
            print(json.dumps(entry, sort_keys=True))
            return 0
        if args.cmd == "check":
            ok, why = check(args.ledger, args.repo, args.sha, args.base, args.risky_only)
            print(why)
            return 0 if ok else 1
        for line in release(args.ledger, args.repo, args.held, args.queue):
            print(f"released {line.split('|', 2)[0]}@{line.split('|', 2)[1][:10]}")
        return 0
    except LedgerError as error:
        print(f"refused: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
