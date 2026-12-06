"""What the host prints under an Ask's answer from the session's own ledger
(``ask_ledger``), after the answer, with no model call and nothing sent back:

* "Why" and "Options", only when the session recorded a ``decision`` (it alone decides that
  the question asks what to do or choose; the host has no list of such questions): the
  basis facts, and each option with its trade-off and its bound figures, in the session's
  own words. What the answer already states is not printed again, by the same statedness
  test as the coverage check (``ask_ledger.Held``, the answer's own): a basis line the answer
  states, and an option whose name and every figure the answer states (its trade-off is the
  session's wording of it, so a shorter one in the answer still covers it; the ledger names
  each option as the answer will, ``PROMPT_LINE``). The panel names what was left out as
  already said. Without the answer's statedness (``Coverage.held``) everything is printed. Each text goes through the host's one renderer (``ask_refs.render``), so a
  ``{{...}}`` reference prints from the reads with its cite. A figure not bound to the reads
  (a reference that does not resolve, or a number no read holds: the renderer's ``untraced``,
  the test the answer's own figures meet) is never printed as a number: the option (or the
  basis line) is dropped and the panel lists it as an unbound figure.
* "Also found": the facts the ledger lists and the answer does not state
  (``Coverage.unstated``), verbatim from the ledger, in ledger order, at most ``ALSO_FOUND_MOST``
  lines. A fact that repeats something already listed is dropped by the answer's own
  statedness test (``ask_ledger.Held``: the same reference, or every figure, code and word),
  never a new similarity measure. A fact that cannot be rendered is dropped and the panel says
  so. Facts past the cap stay in the panel, and the list counts them.
  Limits (``Coverage.limits_not_stated``) are not "Also found": a gap or a basis is no
  finding, so a limit not stated stays in the panel only.

The result is its own payload field (``AnswerPayload.extras``), never text in the answer, so
what is fed back to a model or kept in memory (the answer's text) never holds it. Everything
it lists and drops is counted for the log line (counts only)."""
from __future__ import annotations

import dataclasses
import datetime as dt
import logging
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

from . import ask_ledger, ask_refs
from .ask_inspect import _count

ALSO_FOUND_MOST = 5   # lines under "Also found"; the rest stay in the panel, counted

LOG = logging.getLogger("operator_api.ask")


@dataclass
class Extras:
    why: list[str] = field(default_factory=list)
    options: list[dict[str, Any]] = field(default_factory=list)
    also_found: list[str] = field(default_factory=list)
    also_found_more: int = 0
    dropped: int = 0        # facts, basis lines and options not printed (said in the panel)
    stated: list[str] = field(default_factory=list)   # basis lines and option names the
    #                                                   answer already states (not repeated)

    def payload(self) -> Optional[dict[str, Any]]:
        if not (self.why or self.options or self.also_found):
            return None
        return {"why": self.why, "options": self.options, "also_found": self.also_found,
                "also_found_more": self.also_found_more}

    def log(self) -> dict[str, int]:
        """Counts only, for the answer's log line."""
        return {"extras_why": len(self.why), "extras_options": len(self.options),
                "extras_also_found": len(self.also_found),
                "extras_more": self.also_found_more, "extras_dropped": self.dropped,
                "extras_stated": len(self.stated)}


class _Printer:
    """One text through the host's renderer: (what it prints, why it is not printable)."""

    def __init__(self, events: Sequence[Mapping[str, Any]], asked: Sequence[str],
                 files: Sequence[str], today: dt.date):
        self.events, self.asked, self.files, self.today = events, asked, files, today

    def __call__(self, text: str) -> tuple[str, Optional[str]]:
        got = ask_refs.render(text, self.events, self.asked, files=self.files, today=self.today)
        shown = " ".join(got.text.split())
        if got.bad or ask_refs.UNRESOLVED in shown:
            return shown, "a reference that does not resolve"
        if got.untraced:
            return shown, "a figure no read holds (" + ", ".join(got.untraced) + ")"
        return shown, None


def _decision(decision: ask_ledger.Decision, printer: _Printer,
              held: Optional[ask_ledger.Held], out: Extras, notes: list[str]) -> None:
    def said(text: str, shown: str) -> bool:
        return held is not None and held.states(text, ask_ledger._norm(shown))

    for line in decision.basis:
        shown, bad = printer(line)
        if not bad and said(line, shown):
            out.stated.append(shown)
            continue
        if bad:
            out.dropped += 1
            notes.append(f"Why line not shown, unbound figure ({bad}): {shown}")
        else:
            out.why.append(shown)
    for opt in decision.options:
        parts = [printer(opt.option), printer(opt.tradeoff) if opt.tradeoff else ("", None),
                 *(printer(f) for f in opt.figures)]
        bad = next((why for _, why in parts if why), None)
        if not bad and said(opt.option, parts[0][0]) and all(
                said(f, t) for f, (t, _) in zip(opt.figures, parts[2:])):
            out.stated.append(parts[0][0])
            continue
        if bad:
            out.dropped += 1
            notes.append(f"Option not shown, unbound figure ({bad}): {parts[0][0]}")
            continue
        out.options.append({"option": parts[0][0], "tradeoff": parts[1][0],
                            "figures": [t for t, _ in parts[2:]]})


def _also_found(coverage: ask_ledger.Coverage, printer: _Printer,
                events: Sequence[Mapping[str, Any]], out: Extras, notes: list[str]
                ) -> set[int]:
    """Fill ``out.also_found`` from the facts not stated; the indexes of ``coverage.not_stated``
    that no longer need the panel (listed, or a repeat of one listed)."""
    done: set[int] = set()
    kept: list[ask_ledger.Held] = []
    for n, (fact, shown) in enumerate(coverage.unstated):
        own = ask_ledger._refs(fact, events)     # once per fact, not once per fact kept
        if any(h.states(fact, shown, own) for h in kept):
            done.add(n)         # a paraphrase of a fact already listed
            continue
        text, bad = printer(fact)
        if bad:
            out.dropped += 1
            notes.append(f"Fact not listed under Also found ({bad}): {text}")
            done.add(n)         # said here, once, instead of as found but not stated
            continue
        kept.append(ask_ledger.Held(ask_ledger._norm(text), own, events))
        if len(out.also_found) < ALSO_FOUND_MOST:
            out.also_found.append(text)
            done.add(n)
        else:
            out.also_found_more += 1
    return done


def build(ledger: ask_ledger.Ledger, coverage: ask_ledger.Coverage, *,
          events: Sequence[Mapping[str, Any]], asked: Sequence[str] = (),
          files: Sequence[str] = (), today: Optional[dt.date] = None
          ) -> tuple[Extras, ask_ledger.Coverage]:
    """(the sections to print, ``coverage`` for the panel: not listing again the facts now
    printed or repeated (its line still counts them as not stated), and with a note for each thing dropped). A ledger not recorded gives nothing.
    A failure is logged and said in the panel, never raised into the answer."""
    out = Extras()
    if ledger.status != ask_ledger.RECORDED or coverage.status != ask_ledger.RECORDED:
        return out, coverage
    notes: list[str] = []
    try:
        printer = _Printer(events, asked, files, today or dt.datetime.now(ask_refs.TZ).date())
        if ledger.decision is not None:
            _decision(ledger.decision, printer, coverage.held, out, notes)
        elif ledger.decision_unread:
            notes.append("A decision the answer recorded could not be read, so no Why or "
                         "Options is shown.")
        done = _also_found(coverage, printer, events, out, notes)
    except Exception:  # noqa: BLE001 - the answer goes out as written; the panel says so
        LOG.exception("ask: the extra sections did not build")
        return Extras(), dataclasses.replace(
            coverage, notes=[*coverage.notes, "The Why, Options and Also found sections could "
                             "not be built."])
    if out.stated:
        notes.append("Why and Options leave out what the answer already states: "
                     + "; ".join(out.stated) + ".")
    if out.also_found:
        notes.append(f"Also found lists {_count(len(out.also_found), 'fact')} found but not "
                     "stated in the answer.")
    return out, dataclasses.replace(coverage, printed=frozenset(done),
                                           notes=[*coverage.notes, *notes])
