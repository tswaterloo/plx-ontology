"""An Ask answer as people see it (owner 12-09: "what is all this SQL BS in our app, does
anyone really need that"): no statement text and no machine wording of a statement anywhere
in what the app is sent, and no figure checker's verdicts (owner 12-08: Ask has no checker).

``for_person`` is the one projection, run on an answer as it leaves the server: the live
answer as it is streamed (``app.py``'s ask route, after it is kept) and every kept turn as it
is reopened (``kept_turns``). What is kept is never changed: the stored answer keeps each
statement, its worded conditions and any old check, so reopen re-reads, audits and the
statement page (``/source?handle=sql://...``, shown to Advanced readers only) still have
them.

Per cited result read with a statement:

* ``query`` (the statement) is not sent; the app's "Inspect SQL", statement disclosures and
  editable filter chips all key on it, so none of them shows.
* ``work`` keeps only the views read (the Sources line names them in words); its filters
  (statement fragments), worded conditions, groupings and parts are not sent.
* ``about`` is the session's own description of how the read got its figures
  (``described``, ``plx.sql``'s ``about``) when it gave one; else the views read, in words,
  as before. Nothing is written for it by code.

Each ``sql://`` evidence card's excerpt is that same description, or none (its title already
says what it was computed from). The answer's ``working`` lines (statements quoted with each
figure), ``inspect`` / ``check`` (the old figure checker), ``untraced`` and ``coverage`` are
not sent.

Charts keep their statement (``AskChart.sql``): pinning a chart to Home or Insights saves it,
and the app shows it only behind "How this was worked out" > "Show query". That is the one
place a statement can still be opened from an answer."""
from __future__ import annotations

from typing import Any, Mapping

# the answer's fields that only carried the figure checker's verdicts or statements quoted
# beside figures; sent empty
_CLEARED: dict[str, Any] = {"working": [], "inspect": None, "check": None, "untraced": [],
                            "coverage": []}


def _plain_table(t: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(t)
    work = out.get("work")
    if out.get("query") is None and work is None:
        return out
    out["query"] = None
    if isinstance(work, Mapping):
        out["work"] = {"views": list(work.get("views") or []), "filters": [],
                       "more_filters": 0, "said": [], "grouped": [], "parts": []}
    described = out.get("described")
    if isinstance(described, str) and described.strip():
        out["about"] = described.strip()
    return out


def for_person(answer: Any, *, shared: bool = False) -> Any:
    """``answer`` (an ``AnswerPayload`` or a kept turn's dict) as the app is sent it: a new
    object for a model, the same dict changed in place for a dict. None stays None."""
    if answer is None:
        return None
    is_model = hasattr(answer, "model_dump")
    data = answer.model_dump(mode="json") if is_model else answer
    data.pop("_sql_tables", None)
    cited = [_plain_table(t) if isinstance(t, Mapping) else t for t in data.get("cited") or []]
    said = {str(t.get("result")): t.get("described") for t in cited
            if isinstance(t, Mapping) and t.get("result")}
    evidence = []
    for it in data.get("evidence") or []:
        h = str(it.get("handle") or "") if isinstance(it, Mapping) else ""
        if h.startswith("sql://"):
            words = said.get(h)
            it = {**it, "excerpt": words.strip() if isinstance(words, str) and words.strip()
                  else None}
            if shared:
                from .ask_queries import saved_row
                if saved_row(h):
                    # Keep the authorized source and its number. The saved
                    # snapshot itself only opens for the original reader.
                    it.update(can_open=False, open_url=None, opens_copy=False, copy_label=None,
                              external_url=None, external_label=None,
                              no_link="Only the original reader can open this saved row.")
        evidence.append(it)
    update: dict[str, Any] = {"cited": cited, "evidence": evidence}
    update.update({k: v for k, v in _CLEARED.items() if k in data or is_model})
    if is_model:
        return type(answer).model_validate({**data, **update})
    data.update(update)
    return data
