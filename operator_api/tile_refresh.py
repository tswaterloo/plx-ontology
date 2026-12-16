"""A tile kept fresh without asking the Ask model again each time its data moves.

Since 12-09 no runner calls the refresh steps below (``reread``, ``check``) or the freshness
interval (``due``): a tile is asked only when the person asks (owner: "only recompute when
the person asks"; ``tiles.run_due``). The record a run keeps (``record``, ``note``,
``take``), the answer shared by readers alike (``share_key``, ``shareable``) and the cost
line are still used; the steps stay as the one definition should a person-asked refresh use
them.

A tile's answer (``operator_api.tiles``) is the Ask model's words with ``{{sql://...}}``
references the host prints from the statements the session ran (``ask_refs``). When a source
the answer read moves, the tile is brought up to date in three steps, each only when the one
before cannot settle it:

1. **The model's own statements, read again** (``reread``): every ``plx.sql`` statement the
   session ran is read again now as the tile's reader (``insights.read_sql``: their door,
   every row), and the model's own words are printed again from the new rows
   (``simple_ask.replayed``: the one way a live answer is printed). Every result alike
   (same columns, same row count, every row the session saw the same): the answer stands as
   it is, nothing else is asked.
2. **A small model checks the words** (``check``; ``PLX_TILE_CHECK_MODEL``, default
   ``sonnet``): given the question, the answer as pinned, the answer printed again from the
   new rows and every result that changed (old rows and new), it says whether the answer's
   explanation still holds. It holds: the answer printed again is pinned (its figures
   updated, its words kept), said on the tile (``how: "statements"``).
3. **The Ask model asks the question again** (the full run, ``tiles.ask_one``): when the
   check says the picture changed, when it gives no clear answer, when the words cannot be
   printed again (a reference to a row that is gone, a card that no longer binds), when a
   statement cannot be read again, or when the session read something no statement can read
   again (mail search, a document, a web page, the shell, a statement over an earlier result;
   its own tools that read no record, ``BESIDE``, do not count). Each of
   these is logged with its reason (``tile_refresh``), never silent.

The record a tile run keeps for step 1 (``record``) is the model's words as it wrote them,
the day they were printed on and each ``plx.sql`` call with what it returned; it lives on the
pinned answer under ``KEY``, which no reader of the answer is shown (``tiles._face``).

An answer may also be shared (``share_key``): two readers asking the same words, whose
access marks are alike (``door.access_mark`` with the people rule and the door state: who
they are is not in it), with the same memory for the question and the same Ask settings, get
one answer when every statement it read names only curated business views
(``ask_reopen.curated_only``: rows decided by access class alone). An owner-open reader
neither shares nor takes a shared answer (their statements may name the business schemas
themselves, which no one else may read). A shared answer is pinned for a reader only while
every source it read is at the version it was read at, as read for that reader.

The person chooses how fresh their tiles are (``FRESHNESS``), asked once and remembered
(``saved_tiles.TileStore.set_freshness``) as their preference: since 12-09 it triggers no
run.

Evidence: isolated-fixture (``operator_api/tests/test_tile_refresh.py``); the cost before and
after on real tiles is measured by ``scripts/measure_tile_refresh.py`` (dev API).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from collections import OrderedDict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from operating.saved_tiles import FRESHNESS

LOG = logging.getLogger("operator_api.tile_refresh")

VERSION = 1
KEY = "_replay"              # the pinned answer's field holding the record (never shown)
SQL_TOOL = "plx.sql"
# what a plx.sql call may say and still be read again as one statement: its statement (a
# page of a result is read again whole with it, and a description of the views reads no
# rows). A saved catalogue measure is no statement of the model's own (12-09: the model
# decides what a term means, the measures catalogue left the Ask): a call naming one, in a
# record kept before, is never read again by the catalogue's statement (``replayable``)
_STATEMENT_ARGS = frozenset({"sql"})
_MEASURE_ARGS = frozenset({"measure", "by", "days", "compare", "period", "against",
                           "filter", "unusual", "forecast", "parameters", "why"})
_NO_ROWS_ARGS = frozenset({"page", "offset", "describe"})
# the Ask session's own tools that read no record a tile's data version covers: the answer
# shown while it checks (``ask_checking``), the reader's earlier answers (``ask_history``),
# the notebook (``notebook``), who does what (``who_tool``), the reader's memory and a question to the person. A tile run
# measured on the dev API (12-09) called the first three beside nine statements. Any other
# tool (a search, a document, a web page, the shell) is a read no statement makes again.
BESIDE = frozenset({"plx.checking", "plx.history", "plx.notes", "plx.who", "plx.memory",
                    "plx.ask_person"})
# of those, the only one that returns nothing of the reader's own (their earlier answers,
# notes, memory or a reply may hold what their door alone gives): an answer whose session
# called any other is never shared (``shareable``); its own reader's refresh is unaffected
SHARED_BESIDE = frozenset({"plx.checking"})
# what a result keeps for the check and the comparison (``ask_refs.results`` reads these)
_RESULT = ("result", "columns", "rows", "profile", "excluded", "withheld", "partial", "views",
           "measure", "total_rows", "row_count")
MODEL_ENV = "PLX_TILE_CHECK_MODEL"
MODEL = "sonnet"
FEATURE = "tile_check"
CHECK_SECONDS = 300.0        # a check that has not answered in this long is a hung process
# the checking model's window (characters of prompt): changes that do not fit it are not cut,
# the question is asked again in full (said: ``too_big``)
WINDOW_CHARS = 600_000
HOURLY_SECONDS = 3600.0
TZ = ZoneInfo("America/New_York")
WAITING = 64
_held: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
_lock = threading.Lock()


class Unread(RuntimeError):
    """A statement could not be read again (the reason is its code: logged, never shown)."""


# ---------------------------------------------------------------------------- the record

def record(agent_text: str, events: Sequence[Mapping[str, Any]], today: Any) -> dict[str, Any]:
    """What a tile run's words were printed from: the model's words (``agent_text``, every
    block in), the day, every ``plx.sql`` call that returned rows (its arguments, the
    statement that made the result and the result as the session got it) and ``cannot``:
    each read no statement can make again (a tool other than ``plx.sql`` and ``BESIDE``, a
    call over an earlier result, a walk, a record read); ``beside``: the ``BESIDE`` tools
    it called."""
    from operating.ontology_tools_sql import over_text
    from .ask_refs import _event_args, _parsed
    from .simple_ask import _norm_tool_name
    calls: list[dict[str, Any]] = []
    made: dict[str, str] = {}   # each result id the statement that made it
    cannot: set[str] = set()
    beside: set[str] = set()
    for event in events:
        if event.get("type") != "tool_call":
            continue
        name = _norm_tool_name(event.get("name"))
        if name in BESIDE:
            beside.add(name)
            continue
        if name != SQL_TOOL:
            cannot.add(name or "unnamed")
            continue
        if event.get("is_error"):
            continue
        args = dict(_event_args(event))
        if set(args) & _NO_ROWS_ARGS:
            continue   # a page read whole again, a description
        over = args.pop("over", None)
        other = sorted(set(args) - _STATEMENT_ARGS)
        if other:
            cannot.add(f"{SQL_TOOL} {other[0]}")
            continue
        got = _parsed(event.get("result"))
        if not isinstance(got, Mapping) or got.get("error") \
                or not isinstance(got.get("result"), str):
            continue
        statement = args.get("sql")
        if over is not None and isinstance(statement, str):
            # a statement over an earlier result: that result's statement in front of it,
            # as the tool reads it (``over_text``)
            bases = [t for rid, t in made.items() if rid.startswith(str(over))]
            base = bases[0] if len(bases) == 1 else None
            statement = over_text(base, statement) if base else None
            args = {"sql": statement} if statement else args
        if not isinstance(statement, str) or not statement.strip():
            what = "over an unkept result" if over is not None \
                else "no statement: " + ",".join(sorted(args))
            cannot.add(f"{SQL_TOOL} {what}")
            continue
        made[got["result"]] = statement
        calls.append({"statement": statement, "arguments": args,
                      "result": {k: got[k] for k in _RESULT if k in got}})
    return {"v": VERSION, "text": str(agent_text or ""),
            "today": today.isoformat() if hasattr(today, "isoformat") else str(today),
            "calls": calls, "cannot": sorted(cannot), "beside": sorted(beside)}


def note(answer_id: str, kept: Mapping[str, Any]) -> None:
    """Hold a run's record until its tile pins the answer (``take``), as ``ask_rerender``."""
    with _lock:
        _held[str(answer_id)] = dict(kept)
        while len(_held) > WAITING:
            _held.popitem(last=False)
            LOG.warning(json.dumps({"tile_refresh": "record_dropped", "waiting": WAITING}))


def take(answer_id: Any) -> Optional[dict[str, Any]]:
    with _lock:
        return _held.pop(str(answer_id or ""), None)


def replayable(kept: Any) -> str:
    """Why ``kept`` cannot be read again by its statements ('' when it can)."""
    if not isinstance(kept, Mapping) or kept.get("v") != VERSION:
        return "no_record"
    if [c for c in kept.get("cannot") or () if c not in BESIDE]:
        return "reads_not_statements"
    if not kept.get("calls"):
        return "no_statements"
    if any(set(c.get("arguments") or ()) & _MEASURE_ARGS for c in kept["calls"]):
        # kept before the catalogue left the Ask: its statement is the catalogue's fixed
        # definition, never read again; the question is asked again in full (said)
        return "catalogue_measure"
    return ""


# ---------------------------------------------------------------------------- step 1

def _total(result: Mapping[str, Any]) -> int:
    for key in ("total_rows", "row_count"):
        n = result.get(key)
        if isinstance(n, int) and not isinstance(n, bool):
            return n
    return len(result.get("rows") or ())


def _row_no(row: Any) -> Optional[int]:
    m = re.search(r"#row=([0-9]+)$", str(row.get("cite") or "")) if isinstance(row, Mapping) \
        else None
    return int(m.group(1)) if m else None


def same(old: Mapping[str, Any], new: Mapping[str, Any]) -> bool:
    """Whether a result read again is the one the session read: the same columns, as many
    rows, and every row the session saw the same, cell for cell."""
    if json.dumps(old.get("columns"), default=str) != json.dumps(new.get("columns"), default=str):
        return False
    if _total(old) != _total(new):
        return False
    now = {_row_no(r): r.get("cells") for r in new.get("rows") or () if isinstance(r, Mapping)}
    for row in old.get("rows") or ():
        n = _row_no(row)
        if n is None or json.dumps(now.get(n), default=str) != json.dumps(row.get("cells"),
                                                                          default=str):
            return False
    return True


def _as_result(rid: str, got: Mapping[str, Any], old: Mapping[str, Any]) -> dict[str, Any]:
    """The statement's new result under the id the model's words name, each row cited as
    that result's row; the measure it was made for kept (``ask_refs`` reads it)."""
    new_id = str(got.get("result") or "")
    rows = []
    for n, row in enumerate(got.get("rows") or ()):
        if not isinstance(row, Mapping):
            continue
        cite = str(row.get("cite") or "")
        cite = rid + cite[len(new_id):] if new_id and cite.startswith(new_id) \
            else f"{rid}#row={n}"
        rows.append({**row, "cite": cite})
    out = {**{k: v for k, v in got.items() if k in _RESULT}, "result": rid, "rows": rows,
           "total_rows": len(rows), "row_count": len(rows)}
    if "measure" in old:
        out["measure"] = old["measure"]
    return out


def reread(backend: Any, reader: Any, kept: Mapping[str, Any]
           ) -> tuple[list[dict[str, Any]], list[int]]:
    """Every statement of ``kept`` read again as ``reader`` (their door, every row): the
    session's events as they would be now, and the calls whose result changed. Raises
    ``Unread`` when one cannot be read (the question is asked again in full)."""
    from . import insights
    from .errors import UserFacing
    events: list[dict[str, Any]] = []
    changed: list[int] = []
    for n, call in enumerate(kept["calls"]):
        old = call["result"]
        try:
            got = insights.read_sql(backend, reader, call["statement"], ahead=True)
        except UserFacing as refused:
            raise Unread(refused.code) from None
        except Exception as error:  # noqa: BLE001 - said by its code; asked in full
            raise Unread(type(error).__name__) from None
        new = _as_result(str(old["result"]), got, old)
        events.append({"type": "tool_call", "name": SQL_TOOL,
                       "arguments": dict(call.get("arguments") or {}), "result": new})
        if not same(old, new):
            changed.append(n)
    return events, changed


# ---------------------------------------------------------------------------- step 2

CHECK_SYSTEM = (
    "You check whether a saved answer still holds. A person keeps a question as a tile on "
    "their dashboard. Its answer was written from database queries. The data has changed "
    "since, so the same queries were run again and the answer's figures were printed again "
    "from the new rows, with the answer's words kept as they were. You get the question, the "
    "answer as it was, the answer with its figures printed again, and for each query whose "
    "rows changed, its statement with the rows before and the rows now.\n"
    "Decide whether the reprinted answer is still a true and fair answer to the question: "
    "does every sentence still hold with the new rows (what it says is largest, late, up or "
    "down, who to chase first, what is left out, any figure written in words)? If any part "
    "no longer holds, or the new rows would change what a careful analyst writes, it does "
    "not hold.\n"
    'Reply with one JSON object only: {"holds": true or false, "why": "<one short '
    'sentence>"}.')


def prompt_of(question: str, before: str, after: str, kept: Mapping[str, Any],
              events: Sequence[Mapping[str, Any]], changed: Sequence[int]) -> str:
    """The check's input: everything that changed, whole (never a sample of the rows)."""
    parts = [f"Question: {question}", "", "The answer as it was:", before, "",
             "The answer with its figures printed from the new rows:", after, ""]
    for n in changed:
        old, new = kept["calls"][n]["result"], events[n]["result"]
        parts += [f"Query {old.get('result')}:", kept["calls"][n]["statement"],
                  "Columns: " + json.dumps(old.get("columns"), default=str),
                  f"Rows before ({_total(old)} in all; the rows the answer saw):"]
        parts += [json.dumps(r.get("cells"), default=str) for r in old.get("rows") or ()
                  if isinstance(r, Mapping)]
        if json.dumps(new.get("columns"), default=str) != json.dumps(old.get("columns"),
                                                                     default=str):
            parts.append("Columns now: " + json.dumps(new.get("columns"), default=str))
        parts.append(f"Rows now ({_total(new)} in all):")
        parts += [json.dumps(r.get("cells"), default=str) for r in new.get("rows") or ()
                  if isinstance(r, Mapping)]
        parts.append("")
    return "\n".join(parts)


def model_name(environ: Mapping[str, str] = os.environ) -> str:
    raw = environ.get(MODEL_ENV, "").strip().lower()
    if raw and re.fullmatch(r"[a-z][a-z0-9.\-]{1,63}", raw):
        return raw
    if raw:
        LOG.warning("tiles: %s=%r is not a model name; using %s", MODEL_ENV, raw, MODEL)
    return MODEL


def _verdict(reply: Optional[str]) -> tuple[Optional[bool], str]:
    """``(holds, why)`` from the check's reply; ``(None, why not)`` for anything else."""
    if reply is None:
        return None, "no_reply"
    text = reply.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.S)
    try:
        got = json.loads(fenced.group(1) if fenced else text)
    except ValueError:
        return None, "unparsable"
    if not isinstance(got, Mapping) or not isinstance(got.get("holds"), bool):
        return None, "unparsable"
    return got["holds"], str(got.get("why") or "").strip()


def check(question: str, before: str, after: str, kept: Mapping[str, Any],
          events: Sequence[Mapping[str, Any]], changed: Sequence[int], *,
          call: Any = None) -> tuple[Optional[bool], str, Optional[Decimal]]:
    """Step 2: ``(holds, why, the call's stated cost)``. ``holds`` None: the check gave no
    clear answer (no reply, not the JSON asked for, too big for its window); asked in full."""
    from operating import assist_readings
    prompt = prompt_of(question, before, after, kept, events, changed)
    if len(prompt) > WINDOW_CHARS:
        return None, "too_big", None
    spent: list[Decimal] = []

    def cost(reply: Mapping[str, Any]) -> None:
        try:
            spent.append(Decimal(str(reply["total_cost_usd"])))
        except (KeyError, InvalidOperation):
            LOG.warning(json.dumps({"tile_refresh": "check_cost_unstated"}))
    reply = assist_readings.claude_call(model_name(), CHECK_SYSTEM, prompt, feature=FEATURE,
                                        seconds=CHECK_SECONDS, call=call, on_reply=cost)
    holds, why = _verdict(reply)
    return holds, why, (spent[0] if spent else None)


# ---------------------------------------------------------------------------- freshness

def due(choice: Optional[str], last: float, now: float, default_hold: float) -> bool:
    """Whether a tile last answered or checked at ``last`` may be brought up to date at
    ``now`` under the person's ``choice`` (None: not chosen, ``default_hold`` seconds)."""
    if choice == "live":
        return True
    if choice == "hourly":
        return now - last >= HOURLY_SECONDS
    if choice == "morning":
        return datetime.fromtimestamp(now, TZ).date() > datetime.fromtimestamp(last, TZ).date()
    return now - last >= default_hold


# ---------------------------------------------------------------------------- sharing

def share_key(backend: Any, reader: Any, question: str) -> Optional[str]:
    """The key two readers' answers to ``question`` are alike under (module docstring), or
    None when any part cannot be read, or the reader is owner-open (never shared)."""
    from . import ask_answer_cache as cache_mod, door_value, models as m, tile_presentation
    from .feedback import owner_open
    from .tiles import run_settings
    session = getattr(reader, "session", None)
    if session is None or owner_open(session) or getattr(session, "view_as", False) \
            or getattr(session, "canary", False):
        return None
    doors = getattr(backend, "doors", None)
    try:
        access = doors.access_mark(reader) if doors is not None else None
        if not access:
            return None
        rule = door_value._rule_stamp()
        state = cache_mod._db_door_state(backend)
        code = cache_mod.code_prompt_digest(getattr(backend, "agent_ask", None))
        turn = backend._memory_turn(reader, m.AskRequest(question=question), "tile", []) \
            if hasattr(backend, "_memory_turn") else None
        memory = str(turn[0] or "") if turn else ""
    except Exception as error:  # noqa: BLE001 - not shared; logged
        LOG.warning(json.dumps({"tile_refresh": "share_key_unread",
                                "why": type(error).__name__}))
        return None
    if not access or rule is None or state is None or code is None:
        return None
    body = [question.strip(), access, rule, list(state), code,
            hashlib.sha256(memory.encode("utf-8")).hexdigest(), run_settings(),
            tile_presentation.LOOK]
    return hashlib.sha256(json.dumps(body, default=str).encode("utf-8")).hexdigest()


def shareable(backend: Any, reader: Any, answer: Mapping[str, Any]) -> bool:
    """Whether ``answer`` (pinned for ``reader``) may serve another reader under the same
    ``share_key``: its every read a statement that names only curated business views, and
    no tool beside them returned anything of the reader's own (``SHARED_BESIDE``)."""
    from .ask_reopen import curated_only
    kept = answer.get(KEY)
    if replayable(kept):
        return False
    if [b for b in kept.get("beside") or () if b not in SHARED_BESIDE]:
        return False   # the reader's own earlier answers, notes or memory: theirs alone
    return curated_only(backend, reader, [c["statement"] for c in kept["calls"]])


def cost_line(outcome: str, why: str, spent: Optional[Decimal], seconds: float,
              **more: Any) -> None:
    """One line per tile brought up to date: how, why, what it cost (the run's own stated
    figure; None when it stated none) and how long it took; never the question or a value."""
    LOG.info(json.dumps({"tile_refresh": outcome, "why": why,
                         "cost_usd": str(spent) if spent is not None else None,
                         "seconds": round(seconds, 2), **more}))

