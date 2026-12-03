"""The rounds after a session's answer, one definition for the warm session and the deep one.

Two readers look at the answer the session wrote: the host's own (``simple_ask.repair_for``:
a reference that does not resolve, a figure no result holds, a part not read, a chart not
drawn) and the covering-read check (``simple_ask.Checking.hook``, a model call of its own).
When the host sends sentences back (``Patching``), the check runs BESIDE that turn on the
first answer instead of after it, and what it lists is placed on the patched answer
(``placed_again``) for its own turn. Before 12-03 the check waited for the host's turn: on the
12-02 bench (5 hard asks) the host's turn (1-10 s) and the check (5-9 s) ran one after the
other in 4 of 5, and the check waited on figures the host's patch was already sending back.
A whole rewrite (a part not read, a page not followed, a sentence the host cannot place)
still goes first and alone, and the check then reads the rewritten answer.

Nothing is cut: every sentence either reader lists is sent; the host's turn has no time
limit, as it never had, and the check's turn keeps its existing bound
(``cover_repair_seconds``)."""
from __future__ import annotations

import inspect
import json
import logging
import os
import threading
import time
from typing import Any, Callable, Mapping, Optional, Sequence

from . import answer_cost as cost
from . import ask_refs
from .charts import chart_blocks

LOG = logging.getLogger("operator_api.ask")


class Patching(tuple):
    """A sentence patch as ``(message, join)``, with what a merge needs: the patches, the
    text they were found in (``written``), who listed them (``origin``: ``figure`` for the
    host, ``cover`` for the check) and any line the message carries beside the sentences
    (``extra``: the parts not read) and the figures and references it sends back
    (``figures``, as ``Checking.hook`` names them: the check need not wait on them)."""

    def __new__(cls, message: str, join: Callable[[Any, Any], Any], patches: Sequence[Any],
                written: str, origin: str, extra: str = "",
                figures: Sequence[str] = ()) -> "Patching":
        self = super().__new__(cls, (message, join))
        self.patches, self.written, self.origin, self.extra = list(patches), written, origin, extra
        self.figures = tuple(figures)
        self.again_on: Optional[Callable[[Any], Any]] = None   # the check's: placed again
        return self


def redone(first: Any, again: Any) -> Any:
    """``first`` with the chart blocks of the session's reply to ``chart_redo``
    (``again``): its text and nothing else is added; the calls of both are its calls."""
    from dataclasses import replace
    blocks = chart_blocks(str(again.final_text or ""))
    usage = {**first.usage, **cost.joined(first.usage, again.usage), "chart_redo": len(blocks)}
    return replace(first, events=[*first.events, *again.events], usage=usage,
                   final_text="\n\n".join([str(first.final_text or "").rstrip(), *blocks]))


def replaced(first: Any, again: Any) -> Any:
    """``first`` answered again whole by the session's reply to ``repair_for``'s message
    (``again``; an empty reply keeps the first); the calls of both are its calls."""
    from dataclasses import replace
    text = str(again.final_text or "").strip() or str(first.final_text or "")
    return replace(first, events=[*first.events, *again.events], final_text=text,
                   usage={**first.usage, **cost.joined(first.usage, again.usage), "figure_repair": 1})


def patched_answer(first: Any, again: Any, patched: Sequence[Any], written: str) -> Any:
    """``first`` with only the sentences ``patched`` names swapped for the session's reply
    to each number (``ask_patch.apply``); a number it left unanswered keeps its sentence and
    the turn's usage says how many (``sentence_patch``). The text the patches were found in
    is ``written`` (the session's reply as it was); where the first reply no longer holds
    it, the first text stays and nothing is swapped."""
    from dataclasses import replace
    from . import ask_patch
    done = ask_patch.apply(written, patched, str(again.final_text or ""))
    first_text = str(first.final_text or "")
    text = first_text.replace(written, done.text, 1) if written and written in first_text \
        else first_text
    return replace(first, events=[*first.events, *again.events], final_text=text,
                   usage={**first.usage, **cost.joined(first.usage, again.usage), "sentence_patch": {
                       "sent": len(patched), "replaced": done.replaced, "dropped": done.dropped,
                       "stood": done.stood, "unanswered": len(done.kept),
                       "changes": done.changes}})


COVER_REPAIR_SECONDS_ENV = "PLX_ASK_COVER_REPAIR_SECONDS"
COVER_REPAIR_SECONDS = 45.0


def cover_repair_seconds(environ: Mapping[str, str] = os.environ) -> float:
    """Hard latency bound for a single ``ask_cover`` repair turn (default 45 s).
    A repair turn that exceeds this keeps the already-complete answer and charts."""
    raw = str(environ.get(COVER_REPAIR_SECONDS_ENV) or "").strip()
    if not raw:
        return COVER_REPAIR_SECONDS
    try:
        val = float(raw)
        return val if val > 0 else COVER_REPAIR_SECONDS
    except ValueError:
        return COVER_REPAIR_SECONDS


class _CancelOr:
    """Cancel view that triggers when either the caller's ``cancel`` or ``local`` is set."""

    def __init__(self, primary: Optional[threading.Event], local: threading.Event) -> None:
        self._primary, self._local = primary, local

    def is_set(self) -> bool:
        return self._local.is_set() or (self._primary is not None and self._primary.is_set())


def _cover_introduces_bad_refs(candidate: str, fallback: str,
                               events: Sequence[Mapping[str, Any]]) -> list[str]:
    """Return newly-introduced unresolved ``{{...}}`` refs if a cover-repair rewrite would
    leak ``[?]`` into the final answer (rejecting broken patches while keeping valid
    pre-cover text)."""
    _, bad_after = ask_refs.print_refs(candidate, events)
    if not bad_after:
        return []
    _, bad_before = ask_refs.print_refs(fallback, events)
    before_set = set(bad_before)
    added = [b for b in bad_after if b not in before_set]
    if added or len(bad_after) > len(bad_before):
        return added or bad_after
    return []


def patched_cover(first: Any, again: Any, patched: Sequence[Any], written: str) -> Any:
    """``first`` with only the sentences ``ask_cover`` flagged swapped in place
    (PLAN-A2: never rewrite the whole answer or regenerate chart blocks)."""
    from dataclasses import replace
    from . import ask_cover, ask_patch
    events = [*first.events, *again.events]
    if again.usage.get("subtype") == "timeout":
        return replace(first, events=events,
                       usage={**first.usage, **cost.joined(first.usage, again.usage),
                              "cover_repair": "timeout"})
    said = str(again.final_text or "").strip()
    if not said or ask_patch._says(said, ask_cover.STANDS):
        return replace(first, events=events,
                       usage={**first.usage, **cost.joined(first.usage, again.usage),
                              "cover_repair": "stands",
                              "cover_patch": {"sent": len(patched), "replaced": 0,
                                              "dropped": 0, "stood": len(patched),
                                              "unanswered": 0, "changes": []}})
    parsed = ask_patch.replies(said)
    rejected_lines = 0
    clean_lines: list[str] = []
    for n, val in sorted(parsed.items()):
        if ask_cover.meta_framing(val):
            continue
        if ask_refs.print_refs(val, events)[1]:
            rejected_lines += 1
            continue
        clean_lines.append(f"{n}. {val}")
    done = ask_patch.apply(written, patched, "\n".join(clean_lines))
    first_text = str(first.final_text or "")
    text = first_text.replace(written, done.text, 1) if written and written in first_text \
        else first_text
    bad_refs = _cover_introduces_bad_refs(text, first_text, events)
    if bad_refs:
        return replace(first, events=events, final_text=first_text,
                       usage={**first.usage, **cost.joined(first.usage, again.usage),
                              "cover_repair": "rejected_bad_refs",
                              "cover_patch": {
                                  "sent": len(patched), "replaced": 0, "dropped": 0,
                                  "stood": len(patched), "unanswered": 0,
                                  "rejected_bad_refs": len(bad_refs), "changes": []}})
    status = ("patched" if (done.replaced or done.dropped)
              else ("rejected_bad_refs" if rejected_lines else "stands"))
    return replace(first, events=events, final_text=text,
                   usage={**first.usage, **cost.joined(first.usage, again.usage),
                          "cover_repair": status,
                          **({"check_repair": 1} if status == "patched" else {}),
                          "cover_patch": {
                              "sent": len(patched), "replaced": done.replaced,
                              "dropped": done.dropped, "stood": done.stood,
                              "unanswered": len(done.kept),
                              **({"rejected_bad_refs": rejected_lines} if rejected_lines else {}),
                              "changes": done.changes}})


def covered(first: Any, again: Any) -> Any:
    """``first`` answered again whole by the session's reply to ``ask_cover.message``: the
    reply is the answer, unless it opens with the word ``stands`` (every flag proved wrong;
    anything after it is dropped, never used) or is empty, and then the first stays. Nothing of the reply is put into the first text."""
    from dataclasses import replace
    from . import ask_cover, ask_patch
    events = [*first.events, *again.events]
    if again.usage.get("subtype") == "timeout":
        return replace(first, events=events,
                       usage={**first.usage, **cost.joined(first.usage, again.usage),
                              "cover_repair": "timeout"})
    said = str(again.final_text or "").strip()
    first_text = str(first.final_text or "")
    keep = not said or ask_patch._says(said, ask_cover.STANDS)
    if not keep and _cover_introduces_bad_refs(said, first_text, events):
        return replace(first, events=events, final_text=first_text,
                       usage={**first.usage, **cost.joined(first.usage, again.usage),
                              "cover_repair": "rejected_bad_refs"})
    return replace(first, events=events,
                   final_text=first_text if keep else said,
                   usage={**first.usage, **cost.joined(first.usage, again.usage),
                          "cover_repair": "stands" if keep else "rewritten",
                          **({} if keep else {"check_repair": 1})})


def covered_retry(previous: Any, retry: Any) -> Any:
    """One retry after ``covered`` when the rewritten answer opened with meta-revision
    framing: replaces ``previous``'s text when ``retry`` returned a non-empty reply that is
    not ``stands``; otherwise keeps ``previous`` intact (never splices)."""
    from dataclasses import replace
    from . import ask_cover, ask_patch
    events = [*previous.events, *retry.events]
    said = str(retry.final_text or "").strip()
    prev_text = str(previous.final_text or "")
    keep = not said or ask_patch._says(said, ask_cover.STANDS)
    if not keep and _cover_introduces_bad_refs(said, prev_text, events):
        return replace(previous, events=events, final_text=prev_text,
                       usage={**previous.usage, **cost.joined(previous.usage, retry.usage),
                              "cover_retry": "rejected_bad_refs"})
    return replace(previous, events=events,
                   final_text=prev_text if keep else said,
                   usage={**previous.usage, **cost.joined(previous.usage, retry.usage),
                          "cover_retry": "kept" if keep else "rewritten"})


def rechecked(first: Any, again: Any) -> Any:
    """``first`` answered again whole by the session's reply to the checker's repair
    message (``ask_check.repair_message``); the calls of both are its calls."""
    from dataclasses import replace
    text = str(again.final_text or "").strip() or str(first.final_text or "")
    return replace(first, events=[*first.events, *again.events], final_text=text,
                   usage={**first.usage, **cost.joined(first.usage, again.usage), "check_repair": 1})




class Rewrite(tuple):
    """A whole-answer turn as ``(message, join)``, with why it goes back (``why``: figures,
    pages, parts, charts; check), said in the usage as ``figure_repair_why``."""

    def __new__(cls, message: str, join: Callable[[Any, Any], Any],
                why: Sequence[str] = ()) -> "Rewrite":
        self = super().__new__(cls, (message, join))
        self.why = list(why)
        self.again_on: Optional[Callable[[Any], Any]] = None   # the check's: placed again
        return self


# ---------------------------------------------------------------------------- one round

def placed_again(later: Any, printed: str, cover: Any) -> tuple[str, str, Any, list]:
    """``(written, printed, cover, events)`` of the check's flags (read on ``printed``,
    the first answer as the person read it) for ``later``, the answer after the host's own
    patch: a flagged sentence the patch rewrote is quoted as the patch wrote it, found by
    the patch's own record of each change (``sentence_patch.changes``: was, now)."""
    from dataclasses import replace
    from . import ask_patch
    from .simple_ask import checkable
    written = str(later.final_text or "")
    events = list(later.events)
    now_printed = checkable(ask_refs.print_refs(written, events)[0])
    swaps = []
    for change in ((later.usage or {}).get("sentence_patch") or {}).get("changes") or ():
        was = " ".join(ask_refs.print_refs(str(change.get("was") or ""), events)[0].split())
        now = " ".join(ask_refs.print_refs(str(change.get("now") or ""), events)[0].split())
        if was and now:
            swaps.append((was, now))
    flags = []
    for flag in cover.flags:
        quoted = " ".join(str(flag.get("sentence") or "").split())
        if quoted and ask_patch.find(now_printed, quoted) is None:
            for was, now in swaps:
                if quoted in was or was in quoted:
                    flag = {**flag, "sentence": now}
                    break
        flags.append(flag)
    return written, now_printed, replace(cover, flags=flags), events


def _going(session: Any, ran: Any, cancel: Optional[threading.Event], errored: bool) -> bool:
    return (bool(getattr(session, "alive", False)) and not errored
            and (ran.usage or {}).get("subtype") != "timeout"
            and not (cancel is not None and cancel.is_set()))


def _rewrite(ran: Any, session: Any, again: Any, cancel: Optional[threading.Event]) -> Any:
    """The host's whole-answer turn (``replaced``) or chart turn (``redone``); a rewrite
    that opens as a revision is asked once more for a standalone answer."""
    from . import ask_cover
    message, join = again if isinstance(again, tuple) else (again, redone)
    started = time.monotonic()
    try:
        ran = join(ran, session.turn(message, lambda line: None, cancel))
        if (join is replaced and session.alive and ran.usage.get("subtype") != "timeout"
                and not (cancel is not None and cancel.is_set())
                and ask_cover.meta_framing(str(ran.final_text or ""))):
            ran = covered_retry(ran, session.turn(ask_cover.STANDALONE_RETRY,
                                                  lambda line: None, cancel))
    except Exception as err:  # noqa: BLE001 - never discard an already-written answer
        if (cancel is not None and cancel.is_set()) or not str(ran.final_text or "").strip():
            raise
        LOG.warning(json.dumps({"ask_redo_failed": type(err).__name__}))
        try:
            ran.usage["figure_repair_error"] = type(err).__name__
        except (AttributeError, TypeError):
            pass
    try:
        ran.usage["rewrite_seconds"] = round(time.monotonic() - started, 1)
        ran.usage["figure_repair_why"] = list(getattr(again, "why", None) or ["unsaid"])
    except (AttributeError, TypeError):
        pass
    return ran


def _patched(ran: Any, session: Any, patch: Patching, cancel: Optional[threading.Event]) -> Any:
    """The host's sentence turn: no time limit, as that turn never had one; a failure
    keeps the answer as written, said in the log."""
    started = time.monotonic()
    message, join = patch
    try:
        ran = join(ran, session.turn(message, lambda line: None, cancel))
    except Exception as err:  # noqa: BLE001 - never discard an already-written answer
        if (cancel is not None and cancel.is_set()) or not str(ran.final_text or "").strip():
            raise
        LOG.warning(json.dumps({"ask_redo_failed": type(err).__name__,
                                "round": patch.origin}))
        try:
            ran.usage["figure_repair_error"] = type(err).__name__
        except (AttributeError, TypeError):
            pass
    try:
        ran.usage["patch_seconds"] = round(time.monotonic() - started, 1)
    except (AttributeError, TypeError):
        pass
    return ran


def _checked(ran: Any, session: Any, found: tuple, cancel: Optional[threading.Event]) -> Any:
    """The check's own turn, bounded by ``cover_repair_seconds`` (a turn past it keeps the
    complete answer, said as ``cover_repair: timeout``); a whole rewrite that opens as a
    revision is asked once more for a standalone answer."""
    from . import ask_cover
    message, join = found
    started = time.monotonic()
    limit = cover_repair_seconds()
    local = threading.Event()
    either = _CancelOr(cancel, local)

    def stop() -> None:
        local.set()
        proc = (getattr(session, "state", None) or {}).get("process")
        if proc is not None and hasattr(proc, "close"):
            proc.close()

    timer = threading.Timer(limit, stop) if limit > 0 else None
    if timer is not None:
        timer.daemon = True
        timer.start()
    repaired = None
    try:
        repaired = session.turn(message, lambda line: None, either)
    except Exception as err:  # noqa: BLE001 - repair failure keeps the answer
        if cancel is not None and cancel.is_set():
            raise
        status = "timeout" if local.is_set() else "error"
        if status == "error":
            LOG.warning(json.dumps({"ask_cover_repair_failed": type(err).__name__}))
        try:
            ran.usage["cover_repair"] = status
            ran.usage["cover_repair_seconds"] = round(time.monotonic() - started, 1)
        except (AttributeError, TypeError):
            pass
    finally:
        if timer is not None:
            timer.cancel()
    if repaired is None:
        return ran
    ran = join(ran, repaired)
    try:
        ran.usage["cover_repair_seconds"] = round(time.monotonic() - started, 1)
    except (AttributeError, TypeError):
        pass
    if (join is covered and session.alive and ran.usage.get("cover_repair") == "rewritten"
            and ran.usage.get("subtype") != "timeout"
            and not (cancel is not None and cancel.is_set())
            and ask_cover.meta_framing(str(ran.final_text or ""))):
        try:
            ran = covered_retry(ran, session.turn(ask_cover.STANDALONE_RETRY,
                                                  lambda line: None, cancel))
        except Exception as err:  # noqa: BLE001 - keep the already-written answer
            if cancel is not None and cancel.is_set():
                raise
            LOG.warning(json.dumps({"ask_cover_retry_failed": type(err).__name__}))
    return ran


def _takes(check: Callable[..., Any], name: str) -> bool:
    try:
        return name in inspect.signature(check).parameters
    except (TypeError, ValueError):
        return False


def _check(check: Callable[..., Any], ran: Any, host: Any, **told: Any) -> Any:
    """``check(ran, host)``, told what it takes of ``told`` (``Checking.hook``'s ``known``:
    the figures the host's own patch sends back; ``fresh``: check again, the first check's
    decision no longer holds); a check that fails keeps the answer, logged."""
    try:
        return check(ran, host, **{k: v for k, v in told.items() if v and _takes(check, k)})
    except Exception as err:  # noqa: BLE001 - checker failure keeps the answer
        LOG.warning(json.dumps({"ask_check_failed": type(err).__name__}))
        return None


def _left(redo: Callable[[Any], Any], ran: Any, known: Sequence[str]) -> list[str]:
    """The figures of ``known`` the host still finds on ``ran`` after its patch (a number
    the session left unanswered, a turn that failed or timed out): the host reads the
    patched answer again, as it read the first one."""
    again = redo(ran)
    if isinstance(again, Patching):
        return [f for f in known if f in set(again.figures)]
    if isinstance(again, Rewrite) and "figures" in again.why:
        return list(known)   # the host cannot place them now: none counts as fixed
    return []


def after(ran: Any, session: Any, *, redo: Optional[Callable[[Any], Any]] = None,
          check: Optional[Callable[..., Any]] = None, host: Any = None,
          cancel: Optional[threading.Event] = None, errored: bool = False) -> Any:
    """``ran`` (the session's answer) after its rounds on ``session``. The host's reading
    (``redo``) first: a whole rewrite goes alone and the check then reads what it wrote; a
    sentence patch runs BESIDE the check (``check(ran, host)``, a call of its own on the
    first answer, told the figures the patch sends back), and what the check lists is then
    placed on the patched answer (``again_on``) and sent as the check's own turn. When the
    patch leaves one of those figures standing, the beside check's decision rested on a
    fix that did not happen: the patched answer is checked again, before it is shown
    (``fresh``). A check that fails keeps the answer, said in the log
    (``ask_check_failed``)."""
    again = redo(ran) if redo is not None and _going(session, ran, cancel, errored) else None
    if again and not isinstance(again, Patching):
        ran = _rewrite(ran, session, again, cancel)
        again = None
    checking = check is not None and _going(session, ran, cancel, errored)
    if isinstance(again, Patching):
        got: dict[str, Any] = {}
        beside = None
        if checking:
            # the figures the host's patch sends back are not the check's to wait on
            beside = threading.Thread(
                target=lambda: got.update(found=_check(check, ran, host, known=again.figures)),
                name="ask-check-beside", daemon=True)
            beside.start()
        first = ran
        ran = _patched(ran, session, again, cancel)
        if beside is not None:
            # joined on a Stop too: its one call is bounded as it always was (``ask_cover``)
            beside.join()
        if cancel is not None and cancel.is_set():
            return ran
        found = got.get("found")
        # a check that cannot be asked again (no ``fresh``) keeps its first word
        left = _left(redo, ran, again.figures) \
            if checking and again.figures and _takes(check, "fresh") else []
        if left:
            LOG.info(json.dumps({"ask_round": "checked_again", "figures_left": len(left)}))
            found = _check(check, ran, host, fresh=True) \
                if session.alive and not errored else None
        else:
            moved = getattr(found, "again_on", None)
            if found and callable(moved) \
                    and str(ran.final_text or "") != str(first.final_text or ""):
                found = moved(ran)
    else:
        found = _check(check, ran, host) if checking else None
    if found and bool(getattr(session, "alive", False)) and not errored \
            and not (cancel is not None and cancel.is_set()):
        ran = _checked(ran, session, found, cancel)
    return ran
