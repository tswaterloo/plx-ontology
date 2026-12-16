"""What a message is about (its work type), in the company's workflow vocabulary.

ONE definition (owner 11-21: understanding text is the model's job, never keyword rules): a
message's work type is a model's reading of the message's own reading (``assist.readings``, C4:
the summary of the WHOLE text, the act it asks for and which side it came from) into exactly one
id of ``operating/workflows.json``'s ``workflows``, whose ``means`` are the model's whole
vocabulary. It is read once per reading and stored in ``assist.work_types`` (migration 0104),
keyed like the reading (source, message_key); every handle of the message (each mailbox's copy)
finds it through ``assist.reading_by_handle``.

A message with no work type (no reading yet, a screened or failed reading without a summary, or a
reading the model has not labelled yet) is ``unread``: callers get ``workflows.json``'s ``unread``
name (``unclassified``), never a guess, and :func:`status` counts every such lookup so a run's
summary states how much it could not name.

``read(pg, call)`` labels every reading with a summary that has no work type of this version, in
batches of ``BATCH`` per model call, ``PARALLEL`` calls at once; nothing is skipped or capped. An
answer that is not one of the vocabulary's ids, a number the model did not answer and a failed
call are counted and not stored (the next run asks again).

Evidence: pilot 12-03 on 100 real sent messages (60 mail, 40 Teams, last 60 days): the model and
the old keyword families agreed on 32; of the 68 disagreements a reading by hand found the model
right on 61, the keywords right on 0, 7 ambiguous; Haiku cost $0.005 for the 100. Live-unverified
until the first full ``read`` run lands its counts.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
from contextlib import contextmanager
import json
import logging
import os
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence

log = logging.getLogger(__name__)

TABLE = "assist.work_types"
VER = 1
BATCH = 100           # readings per model call (a summary is one sentence)
PARALLEL = 8          # model calls at once (each waits on the network, not the CPU)
SECONDS = 300.0       # one model call's hung-process bound
FEATURE = "assist_work_types"
MODEL_ENV = "PLX_WORK_TYPES_MODEL"

# a model call: the numbered readings in, ``{n: work type id}`` out (None: the call failed)
Call = Callable[[Sequence[Mapping[str, Any]]], Optional[Mapping[int, str]]]


def vocabulary() -> dict[str, str]:
    """id -> what it means, the model's whole vocabulary (``workflows.json``)."""
    from operating import workflows as wf
    return {w["id"]: w["means"] for w in wf.load()["workflows"]}


def unread() -> str:
    from operating import workflows as wf
    return wf.load()["unread"]


def system_prompt() -> str:
    return ("You label what each business message is about, for a contract manufacturer of personal "
            "care products. Each numbered line is one message: who it came from (us or outside), the "
            "channel, a one-sentence summary of the whole message and the act it asks for. Pick exactly "
            "one work type id from this list for each message:\n"
            + "\n".join(f"- {k}: {v}" for k, v in vocabulary().items())
            + "\nReply with JSON only: a list of {\"n\": <number>, \"type\": <id>}, one per message.")


def batch_lines(batch: Sequence[Mapping[str, Any]]) -> str:
    return "\n".join(
        f"{n}. from={r.get('from_side') or 'unknown'} channel={r.get('source')} "
        f"summary={json.dumps(str(r.get('summary') or ''))} act={json.dumps(str(r.get('act') or ''))}"
        for n, r in enumerate(batch, 1))


def parse(text: str, size: int) -> dict[int, str]:
    """``{n: id}`` from the model's JSON list; anything unparseable is no answer (the caller counts
    what is missing). Ids are returned as the model wrote them: the caller checks the vocabulary."""
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end <= start:
        return {}
    try:
        rows = json.loads(text[start:end + 1])
    except ValueError:
        return {}
    out: dict[int, str] = {}
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, Mapping):
            continue
        try:
            n = int(row.get("n"))
        except (TypeError, ValueError):
            continue
        if 1 <= n <= size and n not in out:
            out[n] = str(row.get("type") or "").strip()
    return out


def claude_call(model: str, *, run: Optional[Callable[..., Any]] = None) -> Call:
    """One ``claude -p`` turn per batch (no tools, no settings) on the Workbench's own model
    config (``chat_ask_model``; nothing is called when it fails ``credential_path_safe``), the
    prompt masked, every call in the model ledger."""
    from operating import chat_ask_model as cam
    runner = run or subprocess.run

    def call(batch: Sequence[Mapping[str, Any]]) -> Optional[Mapping[int, str]]:
        from operating import humanize, model_ledger
        from operating.agent_environment import agent_environment
        from operating.card_text import mask_model
        exe = os.environ.get(cam.BINARY_ENV) or cam.BINARY
        home = os.environ.get(cam.HOME_ENV) or cam.CLAUDE_HOME
        if not cam.credential_path_safe(exe, home):
            log.error("work types: the model's config is not safe; nothing called")
            return None
        prompt = mask_model(batch_lines(batch))
        argv = [exe, "-p", "--setting-sources", "", "--tools", "", "--no-session-persistence",
                "--max-turns", "1", "--output-format", "json", "--system-prompt", system_prompt(),
                "--exclude-dynamic-system-prompt-sections", "--model", model]
        started = time.monotonic()
        try:
            env = dict(agent_environment(os.environ))
            env["HOME"] = home
            env["CLAUDE_CONFIG_DIR"] = os.path.join(home, ".claude")
            from operating.card_text import run_model   # the one masked model entry
            done = run_model(argv, runner=runner, input=prompt, capture_output=True, text=True, timeout=SECONDS,
                          env=env, cwd=humanize.neutral_dir(), start_new_session=True)
            reply = json.loads(done.stdout or "{}")
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            model_ledger.record(FEATURE, prompt=prompt, ok=False,
                                seconds=time.monotonic() - started, reason=type(exc).__name__)
            # the file or folder an OSError names (never the prompt): 12-09 a run of
            # FileNotFoundError said only its class and 300 readings went unlabelled
            log.error("work types: model call failed (%s: %s)", type(exc).__name__,
                      getattr(exc, "filename", None) or "-")
            return None
        good = isinstance(reply, dict) and not reply.get("is_error") \
            and isinstance(reply.get("result"), str)
        turns, tokens = model_ledger.usage_of(reply)
        model_ledger.record(FEATURE, prompt=prompt, ok=good, turns=turns, tokens=tokens,
                            seconds=time.monotonic() - started)
        if not good:
            log.error("work types: the model's reply was an error or empty")
            return None
        return parse(reply["result"], len(batch))
    return call


def _pending_sql() -> str:
    """Readings with a summary and no work type of ``VER``; the sealed summary and act opened
    through ``app_seal.relation`` (the model reads the words, nothing else does)."""
    from operating.crypto import app_seal
    summary = app_seal.opened_sql("r.summary", "assist.readings", "summary", "r", alias="summary")
    act = app_seal.opened_sql("r.act", "assist.readings", "act", "r", alias="act")
    has_summary = app_seal.opened_sql("r.summary", "assist.readings", "summary", "r")
    return f"""
SELECT r.source, r.message_key, r.from_side, {summary}, {act} FROM assist.readings r
WHERE r.status = 'ok' AND {has_summary} <> '' AND NOT EXISTS (
  SELECT 1 FROM {TABLE} w WHERE w.source = r.source AND w.message_key = r.message_key AND w.ver = %(ver)s)
ORDER BY r.said_at DESC NULLS LAST, r.source, r.message_key"""

_UPSERT = f"""
INSERT INTO {TABLE} (source, message_key, work_type, model, ver, read_at)
SELECT x.source, x.message_key, x.work_type, %(model)s, %(ver)s, now()
FROM jsonb_to_recordset(%(v)s::jsonb) AS x(source text, message_key text, work_type text)
ON CONFLICT (source, message_key) DO UPDATE SET work_type = EXCLUDED.work_type,
  model = EXCLUDED.model, ver = EXCLUDED.ver, read_at = EXCLUDED.read_at"""


def label_batch(call: Call, batch: Sequence[Mapping[str, Any]], known: frozenset[str]
                ) -> tuple[list[dict[str, str]], dict[str, int]]:
    """(rows to store, counts) for one batch; an answer outside ``known`` is never stored."""
    counts = {"labelled": 0, "unknown_type": 0, "unanswered": 0, "failed": 0}
    got = call(batch)
    if got is None:
        counts["failed"] = len(batch)
        return [], counts
    rows = []
    for n, r in enumerate(batch, 1):
        wt = got.get(n)
        if wt is None:
            counts["unanswered"] += 1
        elif wt not in known:
            counts["unknown_type"] += 1
        else:
            counts["labelled"] += 1
            rows.append({"source": r["source"], "message_key": r["message_key"], "work_type": wt})
    return rows, counts


def read(pg: Any, call: Call, model: str, *, parallel: int = PARALLEL,
         seconds: Optional[float] = None, clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    """Label every reading with a summary that has no work type of ``VER`` (newest first), storing
    each batch as it comes back so a stopped run keeps what it did. ``seconds``: this RUN's time
    (the unit's pacing, as the readings run): no batch starts after it, and what is left is
    counted in ``left`` and read by the next run; nothing is ever dropped."""
    known = frozenset(vocabulary())
    cur = pg.execute(_pending_sql(), {"ver": VER})
    cols = [d.name for d in cur.description]
    todo = [dict(zip(cols, r)) for r in cur.fetchall()]
    batches = [todo[i:i + BATCH] for i in range(0, len(todo), BATCH)]
    totals = {"pending": len(todo), "labelled": 0, "unknown_type": 0, "unanswered": 0, "failed": 0,
              "left": 0}
    started = clock()

    def one(b: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, str]], dict[str, int]]:
        if seconds is not None and clock() - started >= seconds:
            return [], {"left": len(b)}
        return label_batch(call, b, known)

    with cf.ThreadPoolExecutor(max_workers=max(1, parallel)) as pool:
        for rows, counts in pool.map(one, batches):
            if rows:
                pg.execute(_UPSERT, {"v": json.dumps(rows), "model": model, "ver": VER})
            for k, v in counts.items():
                totals[k] += v
    totals["status"] = "ok" if not (totals["failed"] or totals["unknown_type"] or totals["unanswered"]) \
        else "partial"
    return totals


# ----------------------------------------------------------------------------- lookups
_LOOKUP = f"""
SELECT h.message_handle, w.work_type FROM assist.reading_by_handle h
JOIN {TABLE} w ON w.source = h.source AND w.message_key = h.message_key"""

CACHE_TTL_SECONDS = 300.0   # refresh loaded labels every 5 minutes so newly labelled readings appear
ERROR_RETRY_SECONDS = 30.0  # short retry interval after a failed store read (never cached empty forever)

_state: dict[str, Any] = {
    "labels": None, "error": None, "hits": 0, "misses": 0, "loaded_at": None, "pinned": False,
}
_state_lock = threading.Lock()


def unversioned(handle: str) -> str:
    """A message handle without its capture version (``teams-chat://.../<id>@<digest>-<n>``): every
    capture of one message is the same message, so its work type is looked up this way."""
    h = str(handle or "")
    return h.rsplit("@", 1)[0] if "@" in h.split("://", 1)[-1] else h


def labels_of(pg: Any) -> dict[str, str]:
    """Every message handle (without its version) with a work type -> that work type."""
    return {unversioned(h): str(w) for h, w in pg.execute(_LOOKUP).fetchall()}


def _load(*, clock: Callable[[], float] = time.monotonic) -> dict[str, str]:
    """This process's labels, cached from the store (``operating.pg.config``) with normal TTL
    refresh (``CACHE_TTL_SECONDS``) and short retry on failure (``ERROR_RETRY_SECONDS``). A store
    that cannot be read is logged and stated in :func:`status`; every lookup is then unread until
    the next retry succeeds."""
    with _state_lock:
        if _state.get("pinned") and _state["labels"] is not None:
            return _state["labels"]
        now = clock()
        loaded_at = _state.get("loaded_at")
        if _state["labels"] is not None and loaded_at is not None:
            ttl = ERROR_RETRY_SECONDS if _state["error"] is not None else CACHE_TTL_SECONDS
            if now - loaded_at < ttl:
                return _state["labels"]
        try:
            import psycopg
            from operating.crypto import comms
            from operating.pg import config
            with psycopg.connect(config.dsn(), autocommit=True) as pg:
                comms.attach(pg)
                _state["labels"] = labels_of(pg)
                _state["error"] = None
                _state["loaded_at"] = clock()
        except Exception as exc:  # noqa: BLE001 - stated in status(), never a silent guess
            log.error("work types: the labels could not be read (%s: %s); every message is %s",
                      type(exc).__name__, exc, "unread")
            _state["error"] = f"{type(exc).__name__}: {exc}"
            _state["labels"] = {}
            _state["loaded_at"] = clock()
        return _state["labels"]


@contextmanager
def use(labels: Mapping[str, str]) -> Iterator[None]:
    """Look up ``labels`` (handle -> work type) instead of the store, for a run that read them
    itself or a test; the previous state comes back after."""
    with _state_lock:
        saved = dict(_state)
        _state.update(labels={unversioned(h): w for h, w in labels.items()}, error=None,
                      hits=0, misses=0, loaded_at=None, pinned=True)
    try:
        yield
    finally:
        with _state_lock:
            _state.clear()
            _state.update(saved)


def of_handle(handle: str) -> Optional[str]:
    """The message's work type, or None (unread) when it has none."""
    got = _load().get(unversioned(handle)) if handle else None
    with _state_lock:
        _state["hits" if got else "misses"] += 1
    return got


def status() -> dict[str, Any]:
    """How the lookups went in this process: labels known, hits, misses (unread) and the
    store's error if it could not be read."""
    with _state_lock:
        return {"labels": len(_state["labels"] or {}), "hits": _state["hits"],
                "misses": _state["misses"], "error": _state["error"]}


def main(argv: Optional[Sequence[str]] = None) -> int:
    """``python3 -m operating.work_types read``: label every reading that has no work type yet
    (reads ``assist.readings``, writes ``assist.work_types`` only)."""
    p = argparse.ArgumentParser(prog="python3 -m operating.work_types")
    p.add_argument("command", choices=("read",))
    p.add_argument("--parallel", type=int, default=PARALLEL)
    p.add_argument("--seconds", type=float, default=None,
                   help="this run's time: no batch starts after it; the rest is counted (left) "
                        "and read by the next run")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    model = str(os.environ.get(MODEL_ENV) or "haiku").strip()
    if model.lower() in ("off", "none", "0"):
        print(json.dumps({"status": "off", "reason": f"{MODEL_ENV} is {model}"}))
        return 0
    import psycopg
    from operating.crypto import comms
    from operating.pg import config
    with psycopg.connect(config.dsn(), autocommit=True) as pg:
        comms.attach(pg)
        out = read(pg, claude_call(model), model, parallel=a.parallel, seconds=a.seconds)
    print(json.dumps(out, sort_keys=True))
    # a run that labelled nothing while some batch failed is a failure the unit's alarm reports
    return 0 if out["status"] == "ok" or out["labelled"] else 1


if __name__ == "__main__":
    sys.exit(main())
