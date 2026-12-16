"""The nightly quality watch: census, Ask bank and Needs you, scored, kept and alarmed.

    python3 -m evals.watch.nightly run --state-dir STATE [--people FILE] [--n 15] [--pool 50]
        [--holdout-k 5] [--needs-n 10] [--recall-m 5] [--days 2] [--only census,ask,needs,records,trust]
        [--conc 2]
    python3 -m evals.watch.nightly report --state-dir STATE [--day YYYY-MM-DD]
    python3 -m evals.watch.nightly regrade --state-dir STATE --day YYYY-MM-DD [--out FILE]

``run``:
1. census: every page, endpoint, Home module and Insights tile from the code (``census``);
2. one walk session of the live app (``tools/quality_walk.mjs``; ``sudo -n plx-mint-link
   --walk``: the server refuses it every send, approved write, upload and live Autopilot) opens
   every page and tile and asks tonight's questions: ``n`` from a fixed benchmark of ``pool``
   hard items of the bank's tune split (cross-system, multi-step, follow-ups, mined from real use:
   ``core.hard_pool``), rotating by role so the whole benchmark is asked every few nights, and, with
   ``QBANK_HOLDOUT=1``, the same ``holdout-k`` hard held-out items
   every night, whose answers are graded and then deleted (only the score is kept); each
   item's truth is read again at grading time (``truth_now``), never the bank's frozen figure;
   a held-out item left unanswered (an error, a stream a restart cut) is asked once more, and
   the record and line say how many and what the first errors were (``_reask_unanswered``);
3. Needs you: precision and recall per person in ``--people`` (a JSON list of addresses; the
   host's file, never code), judged by a model (``needs``, ``judge``; Haiku by default);
3b. records: 50 random records of each core type scored by rule on the standby
   (``operating.record_quality``: identity, counterparty, totals, dates, verified links, no
   system files), no model; ``records.<kind>.pct`` is alarmed when it falls;
4. the trust scoreboard (``trust``): a random sample of each kind of information the app shows
   (records by rule; related items, emails, Teams messages, files and calendar items judged by
   Haiku; whether their sources open through the walk), put in one table with the night's Ask,
   Needs-you and number-check results: precision, n, top failure reasons and examples per type,
   ``trust-<day>.md`` beside the history, and an alarm when a type falls below its last-7-night
   mean by more than its noise or below 90%;
5. the night's record goes to ``STATE/quality-watch/history.jsonl``; a score that fell past its
   limit (``core.regressions``) and a part that could not run go to
   ``STATE/quality-watch/status.json``, (no alarm reads it since 12-15). The full report (items, answers, page texts)
   stays in ``STATE/quality-watch/runs/<day>/`` (0700).

Cost per night: the judge's turns as their replies state them, and the Ask's model calls from
the API's model ledger when this user may read it (else ``unknown``, never 0).

Exit 0 when the watch ran (its findings are in the status), 2 when it could not.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import zoneinfo
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from operating import record_quality as rq

from . import census as cz
from . import core
from . import judge as jd
from . import needs as nd
from . import trust as tr

ROOT = Path(__file__).resolve().parents[2]
ET = zoneinfo.ZoneInfo("America/New_York")
HOME = "quality-watch"
MINT = "/usr/local/sbin/plx-mint-link"
LINK = Path.home() / ".config" / "plx" / "ops-walk-access-link"
MINT_LOCK = Path(os.environ.get("PLX_WALK_MINT_LOCK", "/data/scratch/uiwalk-1201/mint2.lock"))
LEDGER = Path(os.environ.get("PLX_WATCH_LEDGER", "/var/lib/plx-workbench/model-calls.jsonl"))
SCHEMA = "plx-quality-watch/v1"


def ask_wait_seconds() -> float:
    """How long the walk waits for one Ask turn: the API's own wait (``serving.ASK_TIMEOUT_SECONDS``,
    the session's runaway ceiling plus its margin) and a minute more, so a slow answer is graded
    and timed (``speed.watch``) and an Ask the API itself ends is seen as the API's error, never
    as the walk giving up first (420 s until 12-14 made a slow held-out answer an unmeasured night)."""
    from operator_api.serving import ASK_TIMEOUT_SECONDS
    return float(ASK_TIMEOUT_SECONDS) + 60.0


def error_kinds(rows: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """What ended each errored Ask, counted by the walker's ``error_kind`` (a code, never the
    question or answer, so the held-out count keeps no item); a row without one is ``unrecorded``."""
    out: dict[str, int] = {}
    for r in rows:
        if r.get("error") and not r.get("aborted"):
            k = str(r.get("error_kind") or "unrecorded")
            out[k] = out.get(k, 0) + 1
    return dict(sorted(out.items()))
STANDBY_DSN = "host=/run/plx-standby2-pg dbname=plx user=plx_eval"
# the metrics whose fall is alarmed, with the least sample a night needs to count
METRICS = [("ask.pct", 12), ("ask.sources_open_pct", 12), ("holdout.pct", 5),
           ("needs.all.precision.pct", 20), ("needs.all.recall.pct", 10),
           ("census.walked_ok_pct", 20), ("records.all.pct", 200),
           *((f"records.{k}.pct", 40) for k in rq.KINDS)]
PARTS = ("census", "ask", "needs", "records", "trust")


def _recovery_conflict(exc: BaseException) -> bool:
    """A read the standby cancelled to replay WAL: the read itself was fine and may be
    repeated. Any other error is not (one definition: ``standby_route.recovery_conflict``)."""
    from operating.standby_route import recovery_conflict
    return recovery_conflict(exc)


def _write(path: Path, value: Any, mode: int = 0o600) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        json.dump(value, f, indent=1, default=str)
    os.replace(tmp, path)


def mint() -> Optional[str]:
    """A fresh walk link in the caller's link file (under the walkers' shared lock: one mint at
    a time); the reason when it could not be minted."""
    MINT_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(MINT_LOCK, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            subprocess.run(["sudo", "-n", MINT, "--walk", "480"], check=True, timeout=120,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as exc:
            return f"mint failed: {type(exc).__name__}"
    return None


def walk(job: Mapping[str, Any], out: Path, conc: int) -> Optional[str]:
    """Run the browser on ``job``; the reason when it did not run."""
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    jf = out / "job.json"
    _write(jf, job)
    (out / "result.json").unlink(missing_ok=True)   # an earlier session's result is never read as this one's
    why = mint()
    if why:
        return why
    env = {k: v for k, v in os.environ.items() if not any(m in k.upper() for m in ("KEY", "SECRET", "TOKEN", "PASSWORD", "CREDENTIAL", "DSN"))}
    done = subprocess.run(["node", str(ROOT / "tools" / "quality_walk.mjs"), "--job", str(jf), "--out", str(out),
                           "--local", "--conc", str(conc), "--link", str(LINK)],
                          env=env, cwd=str(ROOT), stdout=open(out / "walk.log", "w"), stderr=subprocess.STDOUT,
                          timeout=6 * 3600)
    if done.returncode != 0 or not (out / "result.json").exists():
        return f"walk exit {done.returncode} (walk.log)"
    return None


def ledger_cost(since: dt.datetime, until: dt.datetime) -> dict[str, Any]:
    """The API's model calls in the window, per feature (calls, seconds, tokens), from its
    ledger; ``unknown`` when the ledger cannot be read here. Every call in the window counts
    (people's own Asks at night included: said, not separated)."""
    try:
        lines = LEDGER.read_text().splitlines()
    except OSError as exc:
        return {"status": "unknown", "reason": f"ledger not readable: {type(exc).__name__}"}
    out: dict[str, dict[str, Any]] = {}
    for line in lines:
        try:
            r = json.loads(line)
            at = dt.datetime.fromisoformat(str(r["at"]))
        except (ValueError, KeyError):
            continue
        if since <= at <= until:
            f = out.setdefault(str(r.get("feature")), {"calls": 0, "seconds": 0.0, "tokens": 0, "untokened": 0})
            f["calls"] += 1
            f["seconds"] += float(r.get("seconds") or 0)
            if isinstance(r.get("tokens"), int):
                f["tokens"] += r["tokens"]
            else:
                f["untokened"] += 1
    return {"status": "ok", "by_feature": {k: {**v, "seconds": round(v["seconds"], 1)} for k, v in out.items()},
            "note": "every API model call in the window, the watch's and anyone else's"}


def ask_items(n: int, night: int, holdout_k: int, pool: int) -> tuple[list[dict], list[dict]]:
    """Tonight's ``n`` from the fixed benchmark of ``pool`` hard tune items (rotating by role),
    and the ``holdout_k`` fixed regression items from the held-out split's hard items."""
    from evals.qbank import runner
    tune = core.hard_pool(runner.eligible("tune"), pool)
    hold = runner.eligible("holdout") if holdout_k > 0 and os.environ.get("QBANK_HOLDOUT") == "1" else []
    return list(core.rotating_sample(tune, n, night)), list(core.fixed_slice([h for h in hold if core.is_hard(h)], holdout_k))


def truth_now(items: Sequence[Mapping[str, Any]], day: Optional[dt.date] = None) -> list[dict[str, Any]]:
    """Each item with its truth read again at grading time (``bank.resettle``: the family's
    current SQL, today's records; a mined question that no longer names its record is stale),
    never the number frozen when the bank was refreshed. An item whose truth cannot be read
    now is stale with that reason: not scored, and said in the night's ``unscored``."""
    from evals.qbank import bank, db
    day = day or bank.today()
    fams = {f.id: f for f in bank.families()}
    out = []
    for it in items:
        it = json.loads(json.dumps(it, default=str))
        try:
            bank.resettle(it, day, fams)
        except db.TruthError as exc:
            it.update(stale=True, stale_reason=f"truth unreadable at grading: {exc}"[:200])
        out.append(it)
    return out


def grade_asks(items: Sequence[Mapping[str, Any]], walked: Mapping[str, Any]) -> list[dict[str, Any]]:
    by = {a["id"]: a for a in walked.get("asks", ())}
    return [core.grade_ask(i, by.get(i["id"])) for i in items]


def regrade(state: Path, day: str, out: Optional[Path] = None) -> dict[str, Any]:
    """Grade a past night's saved answers again with today's grader and truth, offline: no
    question is asked. The night's items are read from the bank by the ids its walk asked (an
    id no longer in the bank is said, never dropped); returns old vs new per item."""
    from evals.qbank import runner
    folder = state / HOME / "runs" / day
    walked = json.loads((folder / "walk" / "result.json").read_text())
    asked = [a["id"] for a in json.loads((folder / "walk" / "job.json").read_text())["asks"]]
    old = {r["id"]: r for r in json.loads((folder / "ask.json").read_text())["rows"]}
    bank_items = {i["id"]: i for i in runner.eligible("tune")}
    from evals.qbank import bank as qb
    for i in qb.load(qb.ROOT / qb.TUNE):   # a stale item is graded too: the rule says why
        bank_items.setdefault(i["id"], i)
    missing = [i for i in asked if i not in bank_items]
    items = truth_now([bank_items[i] for i in asked if i in bank_items])
    rows = grade_asks(items, walked)
    res = {"day": day, "summary": core.summarize(rows), "missing_from_bank": missing,
           "items": [{"id": r["id"], "old": {"ok": old.get(r["id"], {}).get("ok"), "correct": old.get(r["id"], {}).get("correct"),
                                             "why": old.get(r["id"], {}).get("why")},
                      "new": {"ok": r["ok"], "correct": r["correct"], "scored": r.get("scored", True), "why": r["why"]}}
                     for r in rows]}
    if out:
        _write(out, res)
    return res


RELEASES = Path(os.environ.get("PLX_RELEASES", "/data/plx-releases"))
# the re-ask of unanswered held-out items waits for the API to take a walk (after a release
# switch, the new release to serve): at most this many walks, this far apart (12-15: a cold switch kept the API down 4 min 26 s); said in the record
REASK_WALKS = 4
REASK_GAP_SECONDS = 120.0


def serving_release() -> Optional[str]:
    """The release the API serves (the ``current`` link's target); None when unreadable."""
    try:
        return os.readlink(RELEASES / "current")
    except OSError:
        return None


def _answered(row: Mapping[str, Any]) -> bool:
    """A row with an answer: no error and a non-empty answer object (one definition, used for
    the grade and for the re-ask)."""
    return not row.get("error") and isinstance(row.get("answer"), dict) and bool(row["answer"])


def _reask_unanswered(results: list, asks: Sequence[Mapping[str, Any]], folder: Path, conc: int,
                      before: Optional[str]) -> tuple[list, dict[str, Any]]:
    """``results`` with every attempted ask that has no answer asked once more (owner 12-15: an
    incomplete held-out part retries its unanswered items once, then reports honestly). 12-12 to
    12-15 the held-out part was "incomplete" on deploy restarts (stream_interrupted, a 502, one
    cut mid-answer); a re-ask only on a changed release missed a restart of the same release.
    An aborted row (the walk itself was stopped) is never re-asked. Each item is asked again at
    most once; the walk holding them may be started up to ``REASK_WALKS`` times while the API
    does not take a walk. What happened is returned to be recorded and said in the line (how
    many were re-asked, each first error's kind, whether the serving release changed, the walks
    it took); a re-ask that could not run keeps the first errors, and a re-asked item that fails
    again keeps its second error: the part stays incomplete."""
    unanswered = [r for r in results if not r.get("aborted") and not _answered(r)]
    if not unanswered:
        return results, {}
    after = serving_release()
    note: dict[str, Any] = {"reasked": len(unanswered), "first_error_kinds": error_kinds(unanswered),
                            "release_switched": (before != after) if before and after else None,
                            "walks": 0}
    again = [a for a in asks if a["id"] in {r["id"] for r in unanswered}]
    sub = folder.parent / (folder.name + "-reask")
    try:
        for attempt in range(REASK_WALKS):
            if attempt:
                time.sleep(REASK_GAP_SECONDS)
            note["walks"] = attempt + 1
            if sub.exists():
                shutil.rmtree(sub)
            if walk({"asks": again, "ask_timeout_s": ask_wait_seconds()}, sub, conc) is None:
                redone = {r["id"]: r for r in json.loads((sub / "result.json").read_text())["asks"]}
                if set(redone) - {a["id"] for a in again}:
                    raise ValueError("unexpected holdout result")
                note["reask"] = "ran"
                return [redone.get(r["id"], r) if r in unanswered else r for r in results], note
        note["reask"] = "did not run: the API did not take a walk again"
        return results, note
    finally:
        if sub.exists():
            shutil.rmtree(sub)


def _holdout(held, requested, folder, conc):
    """Return only aggregate coverage and a cohort identity, never individual results."""
    ids = {i["id"] for i in held}
    if len(ids) != len(held):
        raise ValueError("duplicate holdout items")
    asks = [{"id": i["id"], "turns": i.get("turns") or [i["question"]]} for i in held]
    try:
        before = serving_release()
        why = walk({"asks": asks, "ask_timeout_s": ask_wait_seconds()}, folder, conc)
        if why:
            raise ValueError("holdout walk failed")
        results = json.loads((folder / "result.json").read_text())["asks"]
        results, reasked = _reask_unanswered(results, asks, folder, conc, before)
        seen = set()
        valid = []
        aborted = 0
        for row in results:
            if row["id"] not in ids or row["id"] in seen:
                raise ValueError("unexpected holdout result")
            seen.add(row["id"])
            if row.get("aborted"):
                aborted += 1
            elif _answered(row):
                valid.append(row)
        # A failed attempt earns no credit. Never treat a transport failure as
        # an answer, even for a question whose correct outcome is abstention.
        held = truth_now(held)
        s = core.summarize(grade_asks(held, {"asks": valid}))
        n = len(seen) - aborted  # original non-aborted attempt denominator
        complete = s["n"] == len(held) == requested
        # Include the exact questions and truth so refreshed keys cannot silently
        # change the fixed benchmark. No per-item hashes or identifiers are kept.
        cohort = json.dumps([(q, i["grading"]) for q, i in zip(asks, held)], sort_keys=True)
        return dict(requested=requested, sampled=len(held), attempted=len(seen), aborted=aborted,
                    missing=len(held) - len(seen), n=n, answered=s["n"], errors=n - s["n"],
                    error_kinds=error_kinds(results),
                    unanswered=len(held) - n, ok=s["ok"], attempted_pct=core._pct(s["ok"], len(seen)),
                    cohort=hashlib.sha256(cohort.encode()).hexdigest(),
                    question_set=hashlib.sha256(json.dumps(asks, sort_keys=True).encode()).hexdigest(),
                    **({"reask": reasked} if reasked else {}),
                    **{k: s[k] if complete else None for k in ("pct", "correct_pct", "sources_open_pct")})
    finally:
        if folder.exists():
            shutil.rmtree(folder)


@contextlib.contextmanager
def _pg():
    import psycopg
    # the standby as the eval role (read-only, as the question bank reads), never the primary:
    # the box serves people
    conn = psycopg.connect(os.environ.get("PLX_WATCH_DSN") or STANDBY_DSN, autocommit=True,
                           options="-c default_transaction_read_only=on -c statement_timeout=120000")
    try:
        yield conn
    finally:
        conn.close()


def run(state: Path, *, people_file: Optional[Path], n: int, holdout_k: int, pool: int, needs_n: int, recall_m: int,
        days: int, only: set[str], conc: int, now: Optional[dt.datetime] = None) -> dict[str, Any]:
    now = now or dt.datetime.now(dt.timezone.utc)
    day = now.astimezone(ET).date()
    night = core.night_number(day)
    home = state / HOME
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    out = home / "runs" / day.isoformat()
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    spend = jd.Spend()
    parts: dict[str, Any] = {}
    record: dict[str, Any] = {"day": day.isoformat(), "night": night, "at": now.isoformat()}
    started = dt.datetime.now(dt.timezone.utc)

    # 1-2: census and the walk (pages, tiles, tonight's questions) in one session
    census = cz.static(ROOT)
    job: dict[str, Any] = {"pages": [], "dynamic": [], "gets": [], "asks": [], "ask_timeout_s": ask_wait_seconds()}
    if "census" in only:
        job.update(cz.walk_job(census))
    items: list[dict] = []
    held: list[dict] = []
    if "ask" in only:
        try:
            items, held = ask_items(n, night, holdout_k, pool)
        except (SystemExit, OSError, ValueError) as exc:
            parts["ask"] = {"status": "failed", "reason": f"bank unreadable: {exc}"[:200]}
        job["asks"] = [{"id": i["id"], "turns": i.get("turns") or [i["question"]]} for i in items]
    trust_res: Optional[dict[str, Any]] = None
    needs_full: Optional[dict[str, Any]] = None
    if "trust" in only:
        try:
            with _pg() as pg:
                trust_res = tr.run(pg, day.isoformat(), spend)
            _write(out / "trust-sampled.json", {"types": trust_res["types"], "rows": trust_res["rows"], "failed": trust_res["failed"]})
            job["gets"] = list(job["gets"]) + tr.open_paths([r for rs in trust_res["rows"].values() for r in rs if r.get("handle")])
        except Exception as exc:  # noqa: BLE001 - the part's failure is the finding, said in the status
            parts["trust"] = {"status": "failed", "reason": f"{type(exc).__name__}: {exc}"[:300]}
    walked: dict[str, Any] = {}
    if job["pages"] or job["asks"] or job["gets"]:
        why = walk(job, out / "walk", conc)
        if why:
            for p in ("census", "ask"):
                if p in only:
                    parts[p] = {"status": "failed", "reason": why}
        else:
            walked = json.loads((out / "walk" / "result.json").read_text())
    if "ask" in only and holdout_k > 0 and os.environ.get("QBANK_HOLDOUT") == "1":
        if parts.get("ask") or not held:
            parts["holdout"] = {"status": "failed", "reason": "Ask unavailable or no eligible holdout"}
        else:
            try:
                h = _holdout(held, holdout_k, out / "holdout-walk", conc)
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError) as exc:
                parts["holdout"] = {"status": "failed", "reason": f"holdout failed ({type(exc).__name__})"}
            else:
                record["holdout"] = h
                parts["holdout"] = ({"status": "ok"} if h["pct"] is not None else
                                    {"status": "failed", "reason": "incomplete holdout"})
    if walked and "ask" in only and not parts.get("ask"):
        rows = grade_asks(truth_now(items, day), walked)
        summary = core.summarize(rows)
        _write(out / "ask.json", {"summary": summary, "rows": rows})
        record["ask"] = {k: v for k, v in summary.items() if k not in ("by_family",)}
        record["ask"]["sources_n"] = sum(r["sources"]["n"] for r in rows if r.get("sources"))
        record["ask"]["error_kinds"] = error_kinds(walked.get("asks", ()))
        parts["ask"] = {"status": "ok" if summary["answered"] else "failed",
                        "reason": None if summary["answered"] else "no question was answered"}
    if walked and "census" in only and not parts.get("census"):
        merged = cz.merge(census, walked)
        spots = cz.blind_spots(merged)
        _write(out / "census.json", {"features": merged["features"], "blind_spots": spots, "expanded": walked.get("expanded")})
        walkable = [f for f in merged["features"] if f["kind"] in ("page", "insight")]
        ok = sum("walk" in f["coverage"] for f in walkable)
        record["census"] = {"by_kind": spots["by_kind"], "n": len(walkable),
                            "walked_ok_pct": round(100.0 * ok / len(walkable), 1) if walkable else None,
                            "broken": len(spots["broken"]), "leaky_pages": len(spots["leaks"]),
                            "slow_pages": len(spots["slow_pages"]), "no_truth_check": len(spots["no_truth_check"])}
        parts["census"] = {"status": "ok"}

    # 3: Needs you
    if "needs" in only:
        emails = _people(people_file)
        if not emails:
            parts["needs"] = {"status": "not_configured", "reason": f"no people in {people_file}"}
        else:
            try:
                with _pg() as pg:
                    res = nd.run(pg, emails, n=needs_n, m=recall_m, days=days, seed=day.isoformat(), spend=spend)
                _write(out / "needs.json", res)
                needs_full = res
                record["needs"] = nd.public(res)
                bad = [e for e, p in res["people"].items() if p.get("status") != "ok"]
                parts["needs"] = {"status": "ok" if not bad else "partial",
                                  "reason": f"unknown people: {bad}" if bad else None}
            except Exception as exc:  # noqa: BLE001 - the part's failure is the finding, said in the status
                parts["needs"] = {"status": "failed", "reason": f"{type(exc).__name__}: {exc}"[:300]}

    # 4: records: 50 random records of each core type scored by rule (operating.record_quality),
    # on the standby; the status is also the number check's line
    if "records" in only:
        retried = None
        try:
            from operating.standby_route import survive
            cancels: list[str] = []

            def read_records() -> Any:
                # the standby cancelled the read to replay WAL (12-10: the whole part failed
                # on it); Postgres's own hint is to repeat, and the day's seed reads the same
                # records again: repeated under ``standby_route.survive`` (its tries and
                # backoff), the last cancel said in the part's status
                try:
                    return rq.run(os.environ.get("PLX_RECORD_QUALITY_DSN", rq.DEFAULT_DSN),
                                  seed=day.isoformat())
                except Exception as exc:  # noqa: BLE001 - noted, raised: survive decides
                    if _recovery_conflict(exc):
                        cancels.append(f"{type(exc).__name__}: {exc}"[:300])
                    raise
            try:
                res = survive(read_records, what="quality watch: records")
            finally:
                retried = cancels[-1] if cancels else None
            rq.write_status(state, res)
            _write(out / "records.json", res)
            record["records"] = {"all": res["all"], **{k: {"n": v["n"], "pct": v["pct"]}
                                                     for k, v in res["kinds"].items()}}
            parts["records"] = {"status": "ok", **({"retried_after": retried} if retried else {})}
        except Exception as exc:  # noqa: BLE001 - the part's failure is the finding, said
            parts["records"] = {"status": "failed", "reason": f"{type(exc).__name__}: {exc}"[:300],
                                **({"retried_after": retried} if retried else {})}

    if trust_res is not None:
        tr.finish(trust_res, walked or None)
        numbers, why = tr.from_numbers(state / "numbers-check" / "status.json", now)
        if why:
            trust_res["failed"]["insights"] = why
        record["trust"] = tr.assemble(record, trust_res["types"], numbers, needs_full)
        _write(out / "trust.json", {"types": record["trust"], "rows": trust_res["rows"], "failed": trust_res["failed"]})
        parts["trust"] = {"status": "ok" if not trust_res["failed"] else "partial",
                          "reason": "; ".join(f"{k}: {v}" for k, v in trust_res["failed"].items()) or None}

    finished = dt.datetime.now(dt.timezone.utc)
    record["cost"] = {"judge": spend.as_dict(), "api_models": ledger_cost(started, finished),
                      "ask_seconds": round(sum((a.get("seconds") or 0) for a in walked.get("asks", ())), 1),
                      "minutes": round((finished - started).total_seconds() / 60, 1)}
    # Ask speed: tonight's watched questions and real people's asks of the last day
    record["speed"] = {"users_24h": user_ask_seconds(state, finished)}
    if "ask" in record:
        secs = [r["seconds"] for r in json.loads((out / "ask.json").read_text())["rows"]
                if isinstance(r.get("seconds"), (int, float))]
        record["speed"]["watch"] = {"median_s": core.median(secs), "n": len(secs),
                                    **({} if secs else {"why": "no watched question timed"})}
    history = _history(home)
    ran = set(PARTS) & only | ({"holdout"} if held else set())
    regs = core.regressions(history, record, metrics=[m for m in METRICS if m[0].split(".")[0] in ran])
    regs += core.speed_breaches(record)
    if trust_res is not None:
        asked = [k for k in tr.ORDER if not (k in ("ask", "ask_sources") and "ask" not in only) and not (k == "assist" and "needs" not in only)]
        regs = regs + tr.regressions(history, record, asked)
        text = tr.table(day.isoformat(), record["trust"], trust_res["failed"], regs)
        summary_text = tr.summary(record["trust"], trust_res["failed"])
        (home / f"trust-{day.isoformat()}.md").write_text(text + "\n" + summary_text + "\n")
        os.chmod(home / f"trust-{day.isoformat()}.md", 0o600)
        record["trust_summary"] = summary_text
    record["regressions"] = regs
    with (home / "history.jsonl").open("a") as f:
        f.write(json.dumps(record, default=str) + "\n")
    os.chmod(home / "history.jsonl", 0o600)
    status = {"schema": SCHEMA, "checked_at": finished.isoformat(), "day": day.isoformat(), "parts": parts,
              "regressions": regs, "line": line(record), "trust": record.get("trust"),
              "trust_summary": record.get("trust_summary"), "cost": record["cost"], "run_dir": str(out)}
    _write(home / "status.json", status)
    _write(out / "record.json", record)
    return status


WORK_LOG = Path("work-log") / "work-log.sqlite"


def user_ask_seconds(state: Path, now: dt.datetime, hours: int = 24) -> dict[str, Any]:
    """The median seconds of real people's asks in the last ``hours`` (the work log's ``ask``
    events, ``detail.latency_ms``; the Ask canary's are never logged there and a service
    session's (the quality walk) carries ``detail.service``: left out), with its sample;
    ``median_s`` None with why when it cannot be read or none asked."""
    import sqlite3
    since = (now - dt.timedelta(hours=hours)).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        con = sqlite3.connect(f"file:{state / WORK_LOG}?mode=ro", uri=True, timeout=30)
        try:
            rows = con.execute("SELECT detail FROM event WHERE kind = 'ask' AND at >= ?", (since,)).fetchall()
        finally:
            con.close()
    except sqlite3.Error as exc:
        return {"median_s": None, "n": 0, "why": f"work log unreadable: {type(exc).__name__}"}
    secs, service = [], 0
    for (detail,) in rows:
        try:
            got = json.loads(detail or "{}")
        except ValueError:
            continue
        if not isinstance(got, dict):
            continue
        if got.get("service"):   # a service session's (the quality walk): nobody's own ask
            service += 1
            continue
        ms = got.get("latency_ms")
        if isinstance(ms, (int, float)) and not isinstance(ms, bool):
            secs.append(ms / 1000.0)
    got = {"median_s": core.median(secs), "n": len(secs), "asks": len(rows), "service": service}
    if not secs:
        got["why"] = f"no timed ask in the last {hours} h"
    return got


def line(rec: Mapping[str, Any]) -> str:
    bits = []
    a = rec.get("ask")
    if a:
        bits.append(f"Ask {a['ok']}/{a['n']} right with sources ({a['pct']}%), sources open {a['sources_open_pct']}%")
        if a.get("unscored"):
            bits.append(f"Ask {a['unscored']} not scored: " + ", ".join(f"{k} {v}" for k, v in (a.get("unscored_why") or {}).items()))
        if a.get("error_kinds"):
            bits.append("Ask errors: " + ", ".join(f"{k} {v}" for k, v in a["error_kinds"].items()))
    h = rec.get("holdout")
    if h and h.get("pct") is None and "requested" in h:
        kinds = ", ".join(f"{k} {v}" for k, v in (h.get("error_kinds") or {}).items())
        bits.append(f"held-out incomplete ({h['answered']} of {h['requested']} answered, "
                    f"{h['attempted']} attempted, {h['errors']} errors{': ' + kinds if kinds else ''})")
    elif h:
        bits.append(f"held-out {h['ok']}/{h['n']}")
        if any(r.get("metric") == "holdout.pct" and r.get("unmeasured")
               for r in rec.get("regressions", ())):
            bits.append("no comparable holdout baseline")
    sw = (h or {}).get("reask") or (h or {}).get("after_switch")   # after_switch: records before 12-16
    if sw:
        switched = "the release switched during the walk; " if sw.get("release_switched") else ""
        bits.append(f"held-out: {switched}{sw['reasked']} unanswered re-asked once "
                    f"({sw.get('reask')}; first errors: "
                    + (", ".join(f"{k} {v}" for k, v in sw["first_error_kinds"].items()) or "no answer") + ")")
    nd_ = (rec.get("needs") or {}).get("all")
    if nd_:
        bits.append(f"Needs you precision {nd_['precision']['pct']}% of {nd_['precision']['n']}, "
                    f"recall {nd_['recall']['pct']}% of {nd_['recall']['n']}")
    c = rec.get("census")
    if c:
        bits.append(f"{c['walked_ok_pct']}% of {c['n']} pages and tiles open cleanly, {c['broken']} broken, "
                    f"{c['leaky_pages']} pages show raw values")
    r = (rec.get("records") or {}).get("all")
    if r:
        bits.append(f"records {r['pass']}/{r['n']} pass every rule ({r['pct']}%)")
    t = {k: v for k, v in (rec.get("trust") or {}).items() if v.get("pct") is not None}
    if t:
        worst = sorted(t.items(), key=lambda kv: kv[1]["pct"])[:3]
        bits.append("trust, lowest: " + ", ".join(f"{tr.NAMES[k].split(' (')[0]} {v['pct']:g}% of {v['n']}" for k, v in worst))
    sp = rec.get("speed") or {}
    said = [f"{name} median {g['median_s']:.0f} s of {g['n']}" for name, g in
            (("Ask", sp.get("watch") or {}), ("people's asks 24 h", sp.get("users_24h") or {}))
            if g.get("median_s") is not None]
    if said:
        bits.append(", ".join(said))
    j = ((rec.get("cost") or {}).get("judge") or {})
    if j.get("turns"):
        bits.append(f"judge ${j['usd']:.2f} for {j['turns']} turns")
    return "; ".join(bits)


def _people(path: Optional[Path]) -> list[str]:
    if not path:
        return []
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    people = data.get("people") if isinstance(data, dict) else data
    return [str(p).strip().lower() for p in people or () if isinstance(p, str) and "@" in p]


def _history(home: Path) -> list[dict[str, Any]]:
    try:
        return [json.loads(x) for x in (home / "history.jsonl").read_text().splitlines() if x.strip()]
    except (OSError, ValueError):
        return []


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="evals.watch.nightly")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--state-dir", type=Path, required=True)
    r.add_argument("--people", type=Path)
    r.add_argument("--n", type=int, default=15)
    r.add_argument("--pool", type=int, default=50)
    r.add_argument("--holdout-k", type=int, default=5)
    r.add_argument("--needs-n", type=int, default=10)
    r.add_argument("--recall-m", type=int, default=5)
    r.add_argument("--days", type=int, default=2)
    r.add_argument("--only", default=",".join(PARTS))
    r.add_argument("--conc", type=int, default=2)
    rp = sub.add_parser("report")
    rp.add_argument("--state-dir", type=Path, required=True)
    rg = sub.add_parser("regrade")
    rg.add_argument("--state-dir", type=Path, required=True)
    rg.add_argument("--day", required=True)
    rg.add_argument("--out", type=Path)
    a = ap.parse_args(argv)
    if not a.state_dir.is_dir():
        print(f"state dir unreadable: {a.state_dir}", file=sys.stderr)
        return 2
    if a.cmd == "regrade":
        print(json.dumps(regrade(a.state_dir, a.day, a.out), default=str))
        return 0
    if a.cmd == "report":
        h = _history(a.state_dir / HOME)
        for rec in h[-14:]:
            entries = rec.get("regressions") or []
            drops = [r for r in entries if not r.get("unmeasured")]
            gaps = [r for r in entries if r.get("unmeasured")]
            print(rec["day"], line(rec),
                  *(["REGRESSED:", json.dumps(drops)] if drops else []),
                  *(["UNMEASURED:", json.dumps(gaps)] if gaps else []))
        return 0
    if a.conc > 2:
        print("--conc above 2 is refused: each Ask holds the primary's connections", file=sys.stderr)
        return 2
    only = {x for x in a.only.split(",") if x}
    unknown = only - set(PARTS)
    if unknown:
        print(f"unknown parts: {sorted(unknown)}", file=sys.stderr)
        return 2
    status = run(a.state_dir, people_file=a.people, n=a.n, holdout_k=a.holdout_k, pool=a.pool, needs_n=a.needs_n,
                 recall_m=a.recall_m, days=a.days, only=only, conc=a.conc)
    print(json.dumps({k: status[k] for k in ("day", "parts", "regressions", "line")}, default=str))
    # 12-16 (owner: a job that ran correctly is not a failed unit): the watch ran and wrote its
    # status, so it exits 0; a part that failed and a score that fell are its findings, carried by
    # the status record (no alarm reads it since 12-15). It exits non-zero only when it could not run (bad arguments, an unreadable state
    # directory, an exception before the status was written).
    return 0


if __name__ == "__main__":
    from scripts.eval_guard import enforce
    enforce(allow_state_subdirs=(HOME, "record-quality"))
    sys.exit(main())
