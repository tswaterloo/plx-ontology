"""The Ask's assistant tools: what the person asks the assistant to keep, their templates
and the documents it makes for them. Each is bound to one reader (``agent_session.
LocalTool``) beside the write tools (``simple_ask.write_tools``):

* ``plx.notes``: the company's data notebook (``operator_api.notebook``): what people and
  earlier sessions learned about the data, read, added to and checked with evidence.
* ``plx.who``: who does what (``operator_api.who_tool``): the company's RACI matrix with
  the people in each role, and the org chart's notes.
* ``plx.remember``: the person's own memory (``operator_api.memory``): keep, correct,
  forget or list items, Autopilot rules included (``operating.learning.autopilot_rules``:
  no draft for a sender, domain or side; who their email drafts copy or never copy). Each
  save answers what was kept and what the Autopilot will now do, so the answer says
  exactly that. Every memory check applies (``Memory.write``: viewing as someone and the
  Ask canary keep nothing, the people exclusion fails closed, pay and finance are never
  kept); a forget or a correction reaches only the person's own items.
* ``plx.template``: the person's templates (``operator_api.templates``): list and read the
  ones they may use, save their own (from a description, or from a document they read: its
  ``source`` handle kept with it) and delete their own. A placeholder names a record field
  (``{{po_number}}``); an unknown one is refused with the fields there are.
* ``plx.read_document``: one document read whole from its original (a SharePoint file the
  reader's host opens, or the person's own file), paged and searchable
  (``operator_api.doc_read_tool``).
* Files are the model's own: it writes them with ``plx.build_file`` or its shell
  (``operator_api.file_build``), with Anthropic's public skills (``plx.skill``); no house
  layout. ``plx.make_document`` is no longer offered (owner 12-14); ``documents`` still reads
  the files it made in earlier answers.

Nothing here sends or writes outside the person's own memory, templates and files.
Evidence: isolated-fixture (``operator_api/tests/test_assistant_tools.py``).
"""
from __future__ import annotations

import json

import os

import re
from typing import Any, Mapping, Optional, Sequence

from operating import learning


REMEMBER = "plx.remember"
TEMPLATE = "plx.template"
DOCUMENT = "plx.make_document"   # earlier answers only (``documents``)
# a prepared document edit keeps its edited copy for the reader (``prepared_area``)
EDITED = "plx.edit_document"
WATCH = "plx.watch_measure"
READ_DOCUMENT = "plx.read_document"
HAND_OFF = "plx.hand_off"
NAMES = (REMEMBER, TEMPLATE, DOCUMENT, WATCH, READ_DOCUMENT, HAND_OFF)
MOST_LISTED = 40

REMEMBER_SPEC = {
    "name": REMEMBER,
    "description": (
        "The person's own memory, which shapes every answer and every draft the Autopilot "
        "prepares for them. action save: keep text as kind instruction | preference | "
        "commitment | fact, in the person's own words; replaces: the id of an item it "
        "corrects. An Autopilot rule needs the exact address or domain, so look it up "
        "(their mail) when they name a person or company: 'Stop drafting replies to "
        "<address or domain>', 'Don't draft anything for suppliers', 'Always cc <address> "
        "on supplier emails', 'Never cc <address>'. action forget: id. action list: their "
        "items with ids. A line starting always / never / from now on / remember may "
        "already be kept for them: list before saving it again. When their words could mean "
        "no drafts at all for someone or only something narrower (a topic, a time), ask "
        "which before saving. The result says what was kept and what the Autopilot will now "
        "do, or why nothing was kept: tell the person exactly that, never more."),
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["action"],
        "properties": {
            "action": {"type": "string", "enum": ["save", "forget", "list"]},
            "kind": {"type": "string",
                     "enum": ["instruction", "preference", "commitment", "fact"]},
            "text": {"type": "string"}, "id": {"type": "integer"},
            "replaces": {"type": "integer"}}},
    "annotations": {"readOnlyHint": False, "destructiveHint": False},
}

TEMPLATE_SPEC = {
    "name": TEMPLATE,
    "description": (
        "Document templates the person has: ones they saved themselves (manual) and ones "
        "learned from documents they sent (.xlsx, .docx, .pptx files they may read). Use one "
        "only when the person asks for a template (theirs, a named one, or 'like we usually "
        "send it'); otherwise make the file as it best fits the request. "
        "action list (optional doc_type, query): their manual and learned templates. "
        "action get: one manual template by numeric id, or one learned template by "
        "template_id. "
        "action clone (template_id, optional name): copies a learned template's real "
        ".xlsx/.docx/.pptx exemplar into the person's own file: store preserving all "
        "formatting, styles, logos, and formulas; returns file_id and citation "
        "'file:<id>'. Inspect with plx.read_document if needed, then call "
        "plx.edit_document with that file: citation to fill cells/fields cleanly (then "
        "attach the edited copy's file_id to an email or SharePoint upload via "
        "plx.prepare_write). "
        "action save: keep a new manual template (name, doc_type, body) from what they "
        "described, or from a document they named (read it first; source: its handle): "
        "write the body with {{field}} placeholders where a record's details go "
        "(po_number, supplier_name, customer_name, required_date, ...; an unknown field "
        "is refused with the list). Templates never hold amounts or prices. id with save: "
        "change one of theirs. action delete: id (manual templates only). "
        "action prefer (kind: the kind of document in their words, file: the document whose "
        "layout to follow from now on, a file:<id> they made or uploaded, a SharePoint file "
        "or a mail attachment; for: me): when they say to use this one from now on; each "
        "turn is told the layouts kept. The company's default is the owner's own confirmed "
        "action on the file in the app, never set by you: if they want one, tell them how. "
        "action unprefer (kind): stop using it. "
        "doc_type: quote | cost_sheet | purchasing_followup | order_confirmation | "
        "supplier_email | customer_email | po_note | form | phrasing | price_list | "
        "proposal | spec_sheet | coa | letter | invoice | other."),
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["action"],
        "properties": {
            "action": {"type": "string", "enum": ["list", "get", "clone", "save", "delete",
                                                  "prefer", "unprefer"]},
            "kind": {"type": "string", "maxLength": 80},
            "file": {"type": "string", "maxLength": 400},
            "for": {"type": "string", "enum": ["me"]},
            "id": {"type": "integer"},
            "template_id": {"type": "string", "maxLength": 120},
            "name": {"type": "string"},
            "doc_type": {"type": "string"},
            "query": {"type": "string", "maxLength": 200},
            "body": {"type": "string"},
            "source": {"type": "string"}}},
    "annotations": {"readOnlyHint": False, "destructiveHint": False},
}

def _words(text: Any) -> str:
    return " ".join(str(text or "").split())


def autopilot_effect(text: Any) -> list[str]:
    """What the Autopilot does because of one memory item, in plain words (its stated
    rules, ``learning.autopilot_rules`` per sentence); [] when it states none."""
    return [r["text"] for r in learning.stated_rules(text)
            if str(r.get("key", "")).startswith(learning.RULE_PREFIXES)]


HAND_OFF_SPEC = {
    "name": HAND_OFF,
    "description": (
        "Hands an interactive Workbench workflow to the drafting desk ONLY when the person "
        "is acting on a specific open email/Teams thread on the current page (to reply or "
        "forward in-thread), an Autopilot item, a form they attached to fill in, or a "
        "recurring scheduled job. Do NOT call plx.hand_off for general requests to draft "
        "an email, message, follow-up, or status update from company records: read the "
        "records yourself and write the complete, ready-to-send draft directly in your "
        "answer (Subject, recipients, and exact facts/figures from the records read; use "
        "plx.prepare_write only if they asked to queue or send it). Even when you do call "
        "plx.hand_off, still include the concrete draft (Subject, recipients, key facts "
        "and numbers) in your reply as a self-contained fallback — never return only a "
        "placeholder saying the drafting desk will draft it. No arguments."),
    "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
    "annotations": {"readOnlyHint": True, "destructiveHint": False},
}

_HANDOFF_STUB_RX = re.compile(
    r"\b(?:(?:the|a)\s+drafting\s+desk\s+(?:will|is\s+going\s+to|answers?|handles?|"
    r"takes?\s+over|can)\b|"
    r"hand(?:ing|ed)?\s+(?:this|it|your\s+request)\s+(?:over|off)\s+to\s+(?:the|a)\s+"
    r"drafting\s+desk\b|"
    r"routed\s+to\s+(?:the|a)\s+drafting\s+desk\b|"
    r"sent\s+to\s+(?:the|a)\s+drafting\s+desk\b)",
    re.I,
)
_HAS_DRAFT_BODY_RX = re.compile(r"(?im)^(?:\*\*subject:\*\*|subject:|to:|hi\s+\w|dear\s+\w|hello\s+\w)")


def is_handoff_stub(text: str) -> bool:
    """True when ``text`` is an empty drafting-desk placeholder stub (e.g. 'The drafting
    desk will draft it') with no concrete draft content."""
    s = str(text or "").strip()
    if not s or len(s) > 320:
        return False
    if _HAS_DRAFT_BODY_RX.search(s):
        return False
    return bool(_HANDOFF_STUB_RX.search(s))


def handed_off(events: Sequence[Mapping[str, Any]]) -> bool:
    """Whether the session gave the line to the drafting desk (a ``plx.hand_off`` call that
    did not fail; the catalog name or Claude Code's mcp__<server>__plx_hand_off)."""
    return any(e.get("type") == "tool_call" and not e.get("is_error")
               and str(e.get("name") or "").split("__")[-1].replace(".", "_")
               == HAND_OFF.replace(".", "_") for e in events)


# when a monitor runs (``insights_runs``: business time zone)
RUNS = {"hourly": "every hour", "daily": "every morning", "weekly": "Monday mornings"}
WATCH_SPEC = {
    "name": WATCH,
    "description": (
        "Watch a number for the person and tell them on their Home when it crosses a "
        "line. It runs by itself as them, on their own access, at the schedule given "
        "(default daily), and the alert offers the why question so the reason is read when "
        "it fires. The number is a line on one of their pinned charts "
        "(insight: its id, s<n>; a question asked on the page /insights#insight-s<n> is "
        "about that chart): call with insight alone first to see its columns and latest "
        "rows, then with column, op (above/below), value, row (latest: the last row along "
        "the chart's axis, the usual choice for a chart over time, earlier periods never "
        "fire; total: the column's sum; any: some row, never for a chart over time) and "
        "where (column and value: one currency when the rows hold more than one). That "
        "call keeps nothing: it returns the watch read back as a sentence with its number "
        "now and a token; tell them that sentence and, only once they say yes, set it with "
        "the same line, confirmed: true and that token. "
        "Use it when they ask to watch, monitor, track or be alerted on a number; never "
        "for a record (a customer, an order). The result says what was set up and where to "
        "see it, or why nothing was kept: tell them exactly that."),
    "inputSchema": {
        "type": "object", "additionalProperties": False,
        "properties": {
            "schedule": {"type": "string", "enum": ["hourly", "daily", "weekly"]},
            "insight": {"type": "string", "pattern": "^s[0-9]{1,18}$"},
            "column": {"type": "string", "maxLength": 63},
            "op": {"type": "string", "enum": ["above", "below"]},
            "value": {"type": "number"},
            "row": {"type": "string", "enum": ["latest", "total", "any"]},
            "where": {"type": "object", "additionalProperties": False,
                      "required": ["column", "value"],
                      "properties": {"column": {"type": "string", "maxLength": 63},
                                     "value": {"type": "string", "maxLength": 200}}},
            "confirmed": {"type": "boolean"},
            "token": {"type": "string", "maxLength": 200},
        },
    },
}
CHART_ONLY = ("insight", "column", "op", "value", "row", "where", "confirmed", "token")
SHOWN_ROWS = 6     # a pinned chart's last rows shown to choose a line from


WATCH_TOKEN_SECONDS = 1800    # a read-back's token is good this long
_PROCESS_KEY = __import__("secrets").token_bytes(32)


def _watch_mac(key: bytes, owner: str, sid: str, schedule: str, line: Mapping[str, Any],
               until: int) -> str:
    import hashlib
    import hmac
    import json
    said = json.dumps([owner, sid, schedule, dict(line), until], sort_keys=True,
                      separators=(",", ":"))
    return hmac.new(key, b"watch-read-back|" + said.encode(), hashlib.sha256).hexdigest()


def sentence(title: str, line: Mapping[str, Any], runs: str) -> str:
    """A chart's watched line read back in plain words."""
    col = line["column"].replace("_", " ")
    of = f" in {line['where']['value']}" if line.get("where") else ""
    what = {"latest": f"the latest {col}{of}" + (f" (along {line['order'].replace('_', ' ')})"
                                                  if line.get("order") else ""),
            "total": f"the total {col}{of}"}.get(line.get("row") or "any",
                                                  f"any row's {col}{of}")
    value = f"{line['value']:,.2f}".rstrip("0").rstrip(".")
    return (f"On \"{title}\", tell you on Home when {what} goes {line['op']} {value}; "
            f"checked {runs}.")


class AssistantToolsMixin:
    """Mixed into the backends: needs ``memory`` (``operator_api.memory.Memory`` or None),
    ``template_store`` (``TemplatesMixin``) and ``_prepare_document`` / ``_instruct_guard``
    (``InstructMixin``)."""

    def assistant_tools(self, reader: Any, *, exact_offset: bool = False) -> list[Any]:
        """The reader's assistant tools (``plx.notes``, ``plx.remember``, ``plx.template``,
        ``plx.build_file``, ``plx.skill``, ``plx.read_document``, ``plx.read_web_link``, ...) for the
        Ask; none that cannot be made, and none for a session that is not the person's own
        (viewing as someone, the Ask canary): it keeps nothing and makes nothing in their
        name."""
        from operating.agent_session import LocalTool
        from . import notebook
        session = getattr(reader, "session", None)
        if getattr(session, "view_as", False) or getattr(session, "canary", False):
            return []
        # the company's data notebook (one per company; what the reader may read of it)
        from . import who_tool   # who does what: the RACI matrix and the org chart
        out = [notebook.tool(self, reader), who_tool.tool(self, reader),
               LocalTool(spec=REMEMBER_SPEC, call=lambda a: self._remember_call(reader, a))]
        if callable(getattr(self, "template_store", None)) \
                or callable(getattr(self, "style_store", None)):
            out.append(LocalTool(spec=TEMPLATE_SPEC,
                                 call=lambda a: self._template_call(reader, a)))
        if callable(getattr(self, "_uploads", None)):
            from . import file_build   # any file, written by the model's own program
            out.append(LocalTool(spec=file_build.spec(),
                                 call=lambda a: file_build.call(self, reader, a)))
            # any file the person may read, seen as they see it (``file_build.look``)
            out.append(LocalTool(spec=file_build.LOOK_SPEC,
                                 call=lambda a: file_build.look(self, reader, a)))
            # how to make each kind of file well (``file_build.guide``), read when needed
            out.append(LocalTool(spec=file_build.GUIDE_SPEC, call=file_build.guide))
            # the files the Ask's workspace gives the person (``plx-give``), kept the same
            # way; reached from the workspace only, never listed to the model
            out.append(LocalTool(spec=file_build.GIVE_SPEC,
                                 call=lambda a, seen=(): file_build.give(self, reader, a, seen),
                                 shell_only=True, sees_results=True))
            # a file the person may read, copied into the workspace to read or edit
            # (``plx-file``; ``file_build.fetch``): workspace only, never listed to the model
            out.append(LocalTool(spec=file_build.FETCH_SPEC,
                                 call=lambda a: file_build.fetch(self, reader, a),
                                 shell_only=True))
        if callable(getattr(self, "_pw_doc_bytes", None)):
            from . import doc_read_tool
            out.append(doc_read_tool.tool(self, reader, exact_offset=exact_offset))
        from . import web_read_tool
        out.append(web_read_tool.tool(self, reader))
        if callable(getattr(self, "quote_tool", None)):
            out.append(self.quote_tool(reader))   # a quote made, prepared (``quote_api``)
        if callable(getattr(self, "insight_store", None)):
            out.append(LocalTool(spec=WATCH_SPEC, call=lambda a: self._watch_call(reader, a)))
        if callable(getattr(self, "instruct_ask", None)):
            # the call itself does nothing: the interactive /api/ask route sees it in the
            # answer (``handed_off``) and hands the line to ``instruct_ask``, whereas
            # direct/headless/clarified callers return the model's answer directly — so
            # always ask the model to include concrete draft content rather than a stub.
            out.append(LocalTool(spec=HAND_OFF_SPEC, call=lambda a: {
                "handed_off": True,
                "note": (
                    "Hand-off requested. If an interactive Workbench drafting desk is "
                    "attached, it will take over; otherwise your reply is shown directly "
                    "to the person. Still include the full concrete draft (Subject, "
                    "recipients, and exact facts/figures from the records you read) in "
                    "your answer — never reply with only a placeholder saying a drafting "
                    "desk will draft it."
                ),
            }))
        return out

    # -- plx.watch_measure --------------------------------------------------------------

    def _watch_call(self, reader: Any, args: Mapping[str, Any]) -> Any:
        """Save and schedule a line on one of ``reader``'s pinned charts (``_watch_chart``):
        their own saved insight, run as them, its alert on their Home. A catalogue measure
        is no longer a way in (12-09: the model decides what a term means; the number is a
        chart of a statement the model wrote): any argument the tool does not take is
        refused by name, nothing kept."""
        store = self.insight_store()  # type: ignore[attr-defined]
        if store is None:
            return {"not_kept": "Saved insights are not set up on this server."}
        other = sorted(set(args) - set(WATCH_SPEC["inputSchema"]["properties"]))
        if other:
            return {"not_kept": "plx.watch_measure takes no " + ", ".join(other)
                                + ": watch a line on a pinned chart of the number "
                                  "(insight: s<n>)"}
        schedule = args.get("schedule") or "daily"
        if schedule not in ("hourly", "daily", "weekly"):
            return {"not_kept": "schedule is hourly, daily or weekly"}
        if args.get("insight") is None:
            return {"not_kept": "name a pinned chart (insight: s<n>)"}
        return self._watch_chart(reader, store, args, schedule)

    def _watch_chart(self, reader: Any, store: Any, args: Mapping[str, Any],
                     schedule: str) -> Any:
        """A line on one of ``reader``'s pinned charts (``insights_runs.reading``): its
        columns and latest rows (insight alone), the line read back with its number now
        (kept only with ``confirmed``), or why it cannot be watched. The chart is read now
        through their own door (``insights.read_sql``), as its runs will be."""
        from . import insights as ins
        from . import insights_runs as runs
        from .charts import _period, _text
        from .errors import UserFacing
        spec = store.get(reader.key, str(args.get("insight") or ""))
        if spec is None:
            return {"not_kept": "That is not one of their pinned charts (its id is s<n>, "
                                "in its Insights address /insights#insight-s<n>)."}
        try:
            got = ins.read_sql(self, reader, spec.sql)
        except UserFacing as why:
            return {"not_kept": why.message}
        columns = [str(c) for c in got.get("columns") or ()]
        rows = [r.get("cells", []) for r in got.get("rows") or () if isinstance(r, Mapping)]
        x = str((spec.chart or {}).get("x") or "") or None
        x = x if x in columns else None
        title = spec.title
        if args.get("column") is None:
            return {"chart": title, "columns": columns, "axis": x,
                    "currency_columns": runs.currency_columns(columns),
                    "last_rows": [[(_text(c) or "") if isinstance(c, str) else c
                                   for c in r] for r in rows[-SHOWN_ROWS:]],
                    "row_count": len(rows), "next": "send column, op, value, row and, for "
                    "one currency, where; nothing is kept until they say yes"}
        row = args.get("row") or ("latest" if x else "any")
        line = ins.watch_of({"column": args.get("column"), "op": args.get("op"),
                             "value": args.get("value"), "row": row,
                             "where": args.get("where"), "order": x})
        if not line:
            return {"not_kept": "name the column, above or below, and a number"}
        def timed(cell: Any) -> bool:
            t = (_text(cell) or "").strip()
            return _period(t) is not None or re.match(r"^\d{4}-\d{2}-\d{2}", t) is not None
        at_x = columns.index(x) if x else -1
        if row == "any" and x is not None and rows and all(
                timed(r[at_x] if at_x < len(r) else None) for r in rows):
            return {"not_kept": "This chart runs along time: any row would bring back "
                                "earlier periods. Watch its latest row (or the total)."}
        try:
            now = runs.reading(line, columns, rows)
        except runs.WatchUnread as why:
            return {"not_kept": f"It cannot be watched: {why}."}
        if row == "latest" and len({e["group"] for e in now}) > 1:
            return {"not_kept": "The rows hold more than one currency: name one (where)."}
        said = sentence(title, line, RUNS[schedule])
        state = [{"at": e["at"], "currency": e["group"] or (line.get("where") or {}).get(
                      "value", ""), "value": str(e["value"]),
                  "past_the_line_now": e["past"]} for e in now[:SHOWN_ROWS]]
        bound = (reader.key, spec.id, schedule, line)
        if args.get("confirmed") is not True:
            return {"read_back": said, "now": state, "kept": False,
                    "token": self._watch_token(*bound),
                    "next": "tell them this sentence; once they say yes, call again with "
                            "the same line, confirmed: true and this token"}
        if not self._watch_token_ok(str(args.get("token") or ""), *bound):
            return {"not_kept": "Nothing was set: a monitor is kept only with the token its "
                                "read-back gave, for that same line, within "
                                f"{WATCH_TOKEN_SECONDS // 60} minutes. Read it back again."}
        try:
            kept = store.set_schedule(reader, spec.id, schedule, "crosses", line)
        except UserFacing as why:
            return {"not_kept": why.message}
        if kept is None:
            return {"not_kept": "The monitor could not be scheduled."}
        return {"watching": said, "now": state, "runs": RUNS[schedule],
                "tells_them": "on their Home when it crosses the line"
                              + (f", with the why question to ask: {kept.question}"
                                 if kept.question else ""),
                "open": f"/insights#insight-{kept.id}"}

    def _watch_key(self) -> bytes:
        """The read-back tokens' key: the app's run key (the same for every process of this
        server), else one made for this process."""
        from pathlib import Path
        from .insights_runs import run_key
        data_dir = getattr(self, "data_dir", None)
        if data_dir:
            try:
                return run_key(Path(data_dir))
            except (OSError, ValueError):
                pass
        return _PROCESS_KEY

    def _watch_token(self, owner: str, sid: str, schedule: str, line: Mapping[str, Any],
                     now: Optional[float] = None) -> str:
        """A read-back's token: bound to the person, the chart, the schedule and the exact
        line, good for ``WATCH_TOKEN_SECONDS``."""
        import time
        until = int((time.time() if now is None else now) + WATCH_TOKEN_SECONDS)
        return f"{until}.{_watch_mac(self._watch_key(), owner, sid, schedule, line, until)}"

    def _watch_token_ok(self, token: str, owner: str, sid: str, schedule: str,
                        line: Mapping[str, Any]) -> bool:
        import hmac
        import time
        until, _, mac = token.partition(".")
        if not until.isdigit() or int(until) < time.time() \
                or int(until) > time.time() + WATCH_TOKEN_SECONDS:
            return False
        return hmac.compare_digest(mac, _watch_mac(self._watch_key(), owner, sid, schedule,
                                                   line, int(until)))

    # -- plx.remember -------------------------------------------------------------------

    def _remember_call(self, reader: Any, args: Mapping[str, Any]) -> Any:
        from . import memory as mem
        store = getattr(self, "memory", None)
        if store is None:
            return {"not_kept": "Memory is not set up on this server."}
        action = args.get("action")
        if action == "list":
            items = store.items(reader, limit=MOST_LISTED)
            return {"items": [{"id": i["id"], "kind": i["kind"], "text": i["text"],
                               **({"autopilot": autopilot_effect(i["text"])}
                                  if autopilot_effect(i["text"]) else {})}
                              for i in items]}
        if action == "forget":
            if type(args.get("id")) is not int or not store.forget(reader, args["id"]):
                return {"not_kept": mem.WRITE_REFUSED["not_found"]}
            return {"forgotten": args["id"], "note": "Gone from their memory: answers and "
                    "Autopilot drafts no longer follow it."}
        if action != "save":
            return {"not_kept": "action is save, forget or list."}
        kind = args.get("kind") or "instruction"
        replaces = args.get("replaces") if type(args.get("replaces")) is int else None
        new, why = store.write(reader, kind=kind, text=_words(args.get("text")),
                               replaces=replaces, personal=False)   # model-composed words
        if new is None:
            return {"not_kept": mem.WRITE_REFUSED.get(why or "", "It was not kept.")}
        text = _words(args.get("text"))
        effect = autopilot_effect(text)
        whole_side = any(r.startswith("Autopilot drafts nothing for ")
                         and " from " not in r for r in effect)
        if whole_side:
            effect = effect + ["(no draft at all for anyone on that side: if they meant "
                               "something narrower, correct it with replaces)"]
        return {"kept": new, "kind": kind, "text": text,
                "autopilot": effect or None,
                "note": ("Kept: it applies to their answers from now on, and the Autopilot "
                         "does exactly what 'autopilot' lists.") if effect else
                ("Kept: it applies to their answers and drafts from now on. It names no "
                 "address, domain or side, so the Autopilot cannot apply it as a rule by "
                 "itself (its drafts read it as guidance).")
                if kind in ("instruction", "preference") else "Kept."}

    # -- plx.template -------------------------------------------------------------------

    def _template_call(self, reader: Any, args: Mapping[str, Any]) -> Any:
        from operating import doc_fill as df
        from . import templates as tp
        store_fn = getattr(self, "template_store", None)
        store = store_fn() if callable(store_fn) else None
        roles_fn = getattr(self, "template_roles", None)
        member, shareable = roles_fn(reader) if callable(roles_fn) else (set(), set())
        action = args.get("action")
        if action in ("prefer", "unprefer"):   # the go-to layout (``layout_choices``)
            from . import layout_choices as lc
            try:
                if action == "prefer":
                    return lc.choose(self, reader, kind=args.get("kind"),
                                     ref=args.get("file"), scope=args.get("for") or "me")
                return lc.clear(self, reader, kind=args.get("kind"),
                                scope=args.get("for") or "me")
            except lc.ChoiceRefused as why:
                return {"refused": why.message}
        try:
            if action == "list":
                doc_type = _words(args.get("doc_type")).lower().replace("-", "_").replace(" ", "_")
                query = _words(args.get("query"))
                manual_out: list[dict[str, Any]] = []
                if store is not None:
                    rows = store.list(reader, roles=member)
                    if rows is None:
                        return {"refused": tp.REFUSED["people_exclusion_unavailable"]}
                    tokens = query.lower().split() if query else []
                    for r in rows:
                        if doc_type and str(r.get("doc_type") or "").lower() != doc_type:
                            continue
                        if tokens:
                            hay = f"{r.get('name', '')} {r.get('doc_type', '')}".lower()
                            if not all(tok in hay for tok in tokens):
                                continue
                        manual_out.append({
                            "id": r["id"], "source": "manual", "name": r["name"],
                            **({"format": r["file"]["kind"]} if r.get("file") else {}),
                            "doc_type": r["doc_type"], "mine": r["mine"]})
                learned_out, learned_err, has_style = self._learned_templates_list(
                    reader, doc_type=doc_type or None, query=query or None)
                if store is None and not has_style:
                    return {"refused": tp.REFUSED["unavailable"]}
                if learned_err is not None:
                    if store is None or learned_err == tp.REFUSED["people_exclusion_unavailable"]:
                        return {"refused": learned_err}
                    return {"templates": manual_out[:MOST_LISTED], "learned_refused": learned_err}
                from . import layout_choices as lc
                return {"templates": manual_out[:MOST_LISTED] + (learned_out or [])[:MOST_LISTED],
                        "layouts_kept": lc.chosen(self, reader)}
            if action == "get":
                template_id = _words(args.get("template_id"))
                if template_id:
                    return self._learned_template_get(reader, template_id)
                if store is None:
                    return {"refused": tp.REFUSED["unavailable"]}
                row = store.get(reader, int(args.get("id") or 0), roles=member)
                if row is None:
                    return {"refused": tp.REFUSED["not_found"]}
                if row.get("file"):
                    return {"id": row["id"], "source": "manual", "name": row["name"],
                            "doc_type": row["doc_type"], "format": row["file"]["kind"],
                            "text": row["body"],
                            "next": "A file template: clone it (id) to get a copy to fill "
                                    "with plx.edit_document."}
                return {"id": row["id"], "source": "manual", "name": row["name"],
                        "doc_type": row["doc_type"], "body": row["body"],
                        "placeholders": [p["name"] for p in row["placeholders"]]}
            if action == "clone":
                if type(args.get("id")) is int:
                    if store is None:
                        return {"refused": tp.REFUSED["unavailable"]}
                    row = store.get(reader, args["id"], roles=member)
                    if row is None:
                        return {"refused": tp.REFUSED["not_found"]}
                    return self._file_template_copy(reader, row,
                                                    _words(args.get("name")) or None)
                return self._learned_template_clone(
                    reader, _words(args.get("template_id")),
                    custom_name=_words(args.get("name")) or None)
            if action == "delete":
                if store is None:
                    return {"refused": tp.REFUSED["unavailable"]}
                if not store.delete(reader, int(args.get("id") or 0)):
                    return {"refused": tp.REFUSED["not_found"]}
                return {"deleted": int(args["id"])}
            if action != "save":
                return {"refused": "action is list, get, clone, save, delete, prefer or "
                        "unprefer."}
            if store is None:
                return {"refused": tp.REFUSED["unavailable"]}
            terms = df.load_terms()
            mine = args.get("id") if type(args.get("id")) is int else None
            kept = store.get(reader, mine, roles=member) if mine else None
            if mine and (kept is None or not kept.get("mine")):
                return {"refused": tp.REFUSED["not_found"]}
            if not str(args.get("body") or "").strip() and args.get("source"):
                return self._file_template_save(reader, store, args, shareable, terms)
            row = store.save(reader, name=_words(args.get("name")),
                             doc_type=str(args.get("doc_type") or "other"),
                             body=str(args.get("body") or "").strip(),
                             source_ref=args.get("source") or (kept or {}).get("source_ref")
                             or None, shared_with=(kept or {}).get("shared_with") or (),
                             template_id=mine, shareable=shareable, terms=terms)
        except tp.TemplateRefused as refused:
            out: dict[str, Any] = {"refused": refused.message}
            if refused.code == "placeholder_unknown":
                out["fields"] = [f["name"] for f in tp.known_fields(df.load_terms())]
            return out
        except df.FillRefused:
            return {"refused": "Templates are paused: the list of record fields could not "
                    "be read."}
        return {"saved": row["id"], "name": row["name"], "doc_type": row["doc_type"],
                "placeholders": [p["name"] for p in row["placeholders"]],
                "note": "Saved in their Templates page; they can use it from there or ask "
                        "you to fill it for a record."}

    def _file_template_save(self, reader: Any, store: Any, args: Mapping[str, Any],
                            shareable: Any, terms: Any) -> Any:
        """Save as the person's template a file: the document the person names (a file
        Ask made, ``file:``, or one they may open: ``sharepoint://``, a mail attachment;
        ``doc_layout._opened``, their door) kept whole as a .docx/.xlsx/.pptx template, its
        formatting kept (the same file store as ``clone``). Its words are checked as any
        template's (``TemplateStore._text``): amounts, prices or pay refuse it, said, so
        the person blanks them first (plx.edit_document) and saves that copy."""
        from operating import doc_edit
        from operating import instruct_files as files
        from . import doc_layout
        from . import templates as tp
        from .feedback import _ADDRESS
        handle = str(args.get("source") or "").strip()
        try:
            name, data = doc_layout._opened(self, reader, handle, text=False)
        except doc_layout.Unopened as why:
            return {"refused": f"{handle}: {why}"}
        kind = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if kind not in ("docx", "xlsx", "pptx"):
            return {"refused": "A file template is a .docx, .xlsx or .pptx file; for other "
                    "documents save the template's words as body."}
        try:
            text = doc_edit.text_of(name, data)
        except doc_edit.Refused:
            return {"refused": f"{name} can't be read, so it is not kept as a template."}
        if len(text) > tp.MAX_BODY:
            return {"refused": f"{name} holds {len(text):,} characters; a template holds at "
                    f"most {tp.MAX_BODY:,}, so it is not kept (never cut)."}
        # its words checked as any template's before the file is kept (refusal: said)
        tp.TemplateStore._text(store._guard(reader, write=True), text, tp.MAX_BODY)
        people = sorted({a.lower() for a in _ADDRESS.findall(text)})
        row = self._uploads().prepare(reader.key, name=name, kind=kind, data=data,  # type: ignore[attr-defined]
                                      target=None, people=people)
        saved = store.save(reader, name=_words(args.get("name")) or name.rsplit(".", 1)[0],
                           doc_type=str(args.get("doc_type") or "other"),
                           body=text,
                           source_ref=tp.file_ref(kind, str(row["file_id"])),
                           shareable=shareable, terms=terms)
        return {"saved": saved["id"], "name": saved["name"], "doc_type": saved["doc_type"],
                "format": kind,
                "note": "Kept as their own file template (formatting kept); it is used "
                        "only when they ask for it: clone it with its id."}

    def _file_template_copy(self, reader: Any, row: Mapping[str, Any],
                            custom_name: Optional[str]) -> dict[str, Any]:
        """A copy of a file template the reader may use (``TemplateStore.get`` decided
        that), as a new file of theirs to fill."""
        from operating import instruct_files as files
        kept = row.get("file")
        if not kept:
            return {"refused": "That template is words, not a file: get it and write the "
                    "document from it."}
        data = self._uploads().kept_bytes(kept["file_id"])  # type: ignore[attr-defined]
        if data is None:
            return {"refused": "That template's file is no longer kept; save it again."}
        name = files.file_name(custom_name or row["name"], kept["kind"])
        copy = self._uploads().prepare(reader.key, name=name, kind=kept["kind"],  # type: ignore[attr-defined]
                                       data=data, target=None)
        return {"file_id": copy["file_id"], "citation": f"file:{copy['file_id']}",
                "name": name, "kind": kept["kind"], "size": int(copy["size"]),
                "download_url": f"/api/instruct/files/{copy['file_id']}",
                "next": "Fill it with plx.edit_document on this file: citation; its "
                        "formatting stays."}

    def _style_load_for_reader(self) -> tuple[Any, Optional[list[dict[str, Any]]], Any, Optional[str]]:
        """Return ``(root, templates, guard, error_message)`` for learned doc-style templates.
        Fails closed when the people-exclusion guard is unavailable."""
        from operating import doc_style as ds
        from . import doc_style_api as dsa
        from . import templates as tp
        store_fn = getattr(self, "style_store", None)
        usable_fn = getattr(self, "_style_usable", None)
        if not callable(store_fn) or not callable(usable_fn):
            return None, None, None, None
        root = store_fn()
        if root is None:
            return None, None, None, None
        guard_fn = getattr(self, "_instruct_guard", None)
        guard = guard_fn() if callable(guard_fn) else None
        if guard is None or getattr(guard, "unavailable", False):
            return root, None, None, tp.REFUSED["people_exclusion_unavailable"]
        try:
            templates, _learned = ds.load_kept(root / "templates.json")
        except ds.StyleRefused as refused:
            if refused.code == "no_templates":
                return root, [], guard, None
            return root, None, guard, dsa.STYLE_REFUSED.get(
                refused.code, dsa.STYLE_REFUSED["templates_invalid"])
        return root, templates, guard, None

    @staticmethod
    def _learned_author_ok(template: Mapping[str, Any], guard: Any) -> bool:
        from .feedback import _excluded_address
        author = str(template.get("author") or "").strip().lower()
        return not (author and _excluded_address(guard, author))

    @staticmethod
    def _learned_name(template: Mapping[str, Any], guard: Any) -> str:
        from . import doc_style_api as dsa
        from .feedback import clean
        kind = str(template.get("kind") or "other")
        label = dsa.KIND_WORDS.get(kind, kind.replace("_", " "))
        label = label[:1].upper() + label[1:]
        fmt = str(template.get("format") or "").lower().lstrip(".")
        ext = f".{fmt}" if fmt else ""
        author_local = str(template.get("author") or "").split("@", 1)[0].strip()
        author_clean = clean(author_local, guard, 40) if author_local else ""
        base = f"{label} ({ext})" if ext else label
        return f"{base} — {author_clean}" if author_clean else base

    @staticmethod
    def _learned_fields(template: Mapping[str, Any], guard: Any, limit: int = 25) -> list[str]:
        from .feedback import clean
        seen: set[str] = set()
        out: list[str] = []
        for unit in template.get("units") or ():
            if not isinstance(unit, Mapping) or unit.get("role") == "fixed":
                continue
            raw = str(unit.get("label") or "").strip()
            if not raw:
                continue
            cleaned = clean(raw, guard, 120)
            key = cleaned.lower()
            if cleaned and key not in seen:
                seen.add(key)
                out.append(cleaned)
                if len(out) >= limit:
                    break
        return out

    def _learned_templates_list(self, reader: Any, *, doc_type: Optional[str],
                                query: Optional[str]
                                ) -> tuple[Optional[list[dict[str, Any]]], Optional[str], bool]:
        from operating import doc_style as ds
        from . import doc_style_api as dsa
        from .feedback import clean
        root, templates, guard, err = self._style_load_for_reader()
        if root is None:
            return [], None, False
        if err is not None:
            return None, err, True
        assert templates is not None
        want_kind: Optional[str] = None
        if doc_type:
            want_kind = doc_type
            try:
                mapped = ds.kind_of(doc_type.replace("_", " "), ds.load_kinds())
                if mapped:
                    want_kind = mapped
            except ds.StyleRefused:
                pass
        me = (dsa._own_address(reader) or "").lower()
        tokens = query.lower().split() if query else []
        candidates: list[tuple[tuple[bool, int, str], Mapping[str, Any]]] = []
        for t in templates:
            if not self._learned_author_ok(t, guard):
                continue
            kind = str(t.get("kind") or "").lower()
            if doc_type and kind not in (doc_type, want_kind):
                continue
            if tokens:
                blocks = sorted({str(u.get("block") or "") for u in t.get("units") or ()
                                 if isinstance(u, Mapping) and u.get("block")})
                fields = self._learned_fields(t, guard, limit=30)
                fixed = [clean(str(u.get("text") or ""), guard, 120)
                         for u in (t.get("units") or ())[:40]
                         if isinstance(u, Mapping) and u.get("role") == "fixed"]
                hay = " ".join([
                    str(t.get("id") or ""), kind, dsa.KIND_WORDS.get(kind, kind.replace("_", " ")),
                    str(t.get("format") or ""), self._learned_name(t, guard),
                    *blocks, *fields, *fixed[:12]]).lower()
                if not all(tok in hay for tok in tokens):
                    continue
            mine = bool(me and str(t.get("author") or "").lower() == me)
            fmt_cand = str(t.get("format") or "").lower().lstrip(".")
            dig_cand = str((t.get("exemplar") or {}).get("digest") or "")
            editable_cand = fmt_cand in ("xlsx", "docx", "pptx") and bool(dig_cand) and (
                root / "exemplars" / dig_cand).is_file()
            support = int(t.get("support") or len(t.get("members") or ()))
            sent = str((t.get("exemplar") or {}).get("sent") or "")
            candidates.append(((editable_cand, mine, support, sent), t))
        candidates.sort(key=lambda item: item[0], reverse=True)
        opened: dict[str, bool] = {}
        out: list[dict[str, Any]] = []
        for (_ed, mine, support, sent), t in candidates:
            if not self._style_usable(reader, t, opened):  # type: ignore[attr-defined]
                continue
            fmt = str(t.get("format") or "").lower().lstrip(".")
            digest = str((t.get("exemplar") or {}).get("digest") or "")
            has_exemplar = bool(digest) and (root / "exemplars" / digest).is_file()
            out.append({
                "source": "learned",
                "template_id": str(t["id"]),
                "name": self._learned_name(t, guard),
                "kind": str(t["kind"]),
                "doc_type": str(t["kind"]),
                "format": f".{fmt}" if fmt else "",
                "has_exemplar": has_exemplar,
                "editable": fmt in ("xlsx", "docx", "pptx") and has_exemplar,
                "mine": mine,
                "documents": support,
                "last_sent": sent[:10] if sent else None,
                "fields": self._learned_fields(t, guard, limit=25),
            })
            if len(out) >= MOST_LISTED:
                break
        return out, None, True

    def _learned_find_visible(self, reader: Any, template_id: str
                              ) -> tuple[Any, Optional[Mapping[str, Any]], Any, Optional[str]]:
        from . import templates as tp
        if not template_id:
            return None, None, None, "Name template_id (from plx.template action list)."
        root, templates, guard, err = self._style_load_for_reader()
        if root is None:
            return None, None, None, tp.REFUSED["unavailable"]
        if err is not None:
            return root, None, guard, err
        assert templates is not None
        found = next((t for t in templates if str(t.get("id") or "") == template_id), None)
        if found is None or not self._learned_author_ok(found, guard) \
                or not self._style_usable(reader, found):  # type: ignore[attr-defined]
            return root, None, guard, tp.REFUSED["not_found"]
        return root, found, guard, None

    def _learned_template_get(self, reader: Any, template_id: str) -> dict[str, Any]:
        from .feedback import clean
        root, found, guard, err = self._learned_find_visible(reader, template_id)
        if err is not None or found is None:
            return {"refused": err or "Not found."}
        fmt = str(found.get("format") or "").lower().lstrip(".")
        digest = str((found.get("exemplar") or {}).get("digest") or "")
        has_exemplar = bool(digest) and (root / "exemplars" / digest).is_file()
        editable = fmt in ("xlsx", "docx", "pptx") and has_exemplar
        sent = str((found.get("exemplar") or {}).get("sent") or "")
        sections: list[str] = []
        seen_sec: set[str] = set()
        slots: list[dict[str, Any]] = []
        fixed_sections: list[str] = []
        seen_fixed: set[str] = set()
        for unit in found.get("units") or ():
            if not isinstance(unit, Mapping):
                continue
            block = str(unit.get("block") or "").strip()
            if block and block not in seen_sec:
                seen_sec.add(block)
                sections.append(clean(block, guard, 120))
            if unit.get("role") == "fixed":
                txt = clean(str(unit.get("text") or ""), guard, 200)
                if txt and txt.lower() not in seen_fixed and len(fixed_sections) < 20:
                    seen_fixed.add(txt.lower())
                    fixed_sections.append(txt)
            elif len(slots) < 60:
                entry: dict[str, Any] = {
                    "uid": str(unit.get("uid") or ""),
                    "role": str(unit.get("role") or ""),
                    "label": clean(str(unit.get("label") or ""), guard, 120),
                }
                if block:
                    entry["block"] = clean(block, guard, 120)
                if unit.get("types"):
                    entry["types"] = list(unit["types"])
                if unit.get("shape"):
                    entry["shape"] = clean(str(unit["shape"]), guard, 160)
                slots.append(entry)
        tables: list[dict[str, Any]] = []
        for tbl in (found.get("tables") or ())[:12]:
            if not isinstance(tbl, Mapping):
                continue
            headers = [clean(str(c.get("header") or ""), guard, 80)
                       for c in (tbl.get("columns") or ()) if isinstance(c, Mapping)]
            tables.append({
                "block": clean(str(tbl.get("block") or ""), guard, 120),
                "headers": [h for h in headers if h],
                "tiers": tbl.get("tiers") or {},
            })
        next_hint = (
            "Call plx.template with action 'clone' and this template_id to copy the real "
            f".{fmt} exemplar into your file: store, then inspect with plx.read_document "
            "and fill cells/fields using plx.edit_document while preserving all formatting "
            "and formulas."
        ) if editable else (
            "This template's exemplar cannot be edited in place with plx.edit_document; "
            "choose an editable .xlsx/.docx/.pptx template or write the document yourself "
            "(plx.build_file) following these sections and conventions."
        )
        return {
            "source": "learned",
            "template_id": str(found["id"]),
            "name": self._learned_name(found, guard),
            "kind": str(found["kind"]),
            "doc_type": str(found["kind"]),
            "format": f".{fmt}" if fmt else "",
            "has_exemplar": has_exemplar,
            "editable": editable,
            "documents": int(found.get("support") or len(found.get("members") or ())),
            "last_sent": sent[:10] if sent else None,
            "sheets_or_sections": sections[:30],
            "tables": tables,
            "fields": self._learned_fields(found, guard, limit=40),
            "slots": slots,
            "fixed_sections": fixed_sections,
            "conventions": dict(found.get("conventions") or {}),
            "next": next_hint,
        }

    def _learned_template_clone(self, reader: Any, template_id: str, *,
                                custom_name: Optional[str] = None) -> dict[str, Any]:
        import hashlib
        from operating import doc_edit
        from operating import instruct_files as files
        from . import doc_style_api as dsa
        from .feedback import _ADDRESS
        uploads_fn = getattr(self, "_uploads", None)
        if not callable(uploads_fn):
            return {"refused": "File storage is not configured on this server."}
        root, found, guard, err = self._learned_find_visible(reader, template_id)
        if err is not None or found is None:
            return {"refused": err or "Not found."}
        fmt = str(found.get("format") or "").lower().lstrip(".")
        if fmt not in ("xlsx", "docx", "pptx"):
            return {"refused": (
                f"This learned template's exemplar is a .{fmt or 'unknown'} file, which "
                "cannot be edited in place with plx.edit_document; pick an .xlsx, .docx, "
                "or .pptx template or write the file yourself with plx.build_file.")}
        digest = str((found.get("exemplar") or {}).get("digest") or "")
        if not digest or "/" in digest or "\\" in digest or ".." in digest:
            return {"refused": dsa.STYLE_REFUSED["exemplar_missing"]}
        try:
            data = (root / "exemplars" / digest).read_bytes()
        except OSError:
            return {"refused": dsa.STYLE_REFUSED["exemplar_missing"]}
        if hashlib.sha256(data).hexdigest() != digest:
            return {"refused": dsa.STYLE_REFUSED["exemplar_changed"]}
        kind = str(found.get("kind") or "document")
        kind_label = dsa.KIND_WORDS.get(kind, kind.replace("_", " "))
        out_name = files.file_name(custom_name or f"{kind_label[:1].upper()}{kind_label[1:]} template",
                                   fmt)
        try:
            text = doc_edit.text_of(out_name, data)
        except doc_edit.Refused:
            return {"refused": dsa.STYLE_REFUSED["unreadable"]}
        people = sorted({a.lower() for a in _ADDRESS.findall(text)})
        row = uploads_fn().prepare(
            reader.key, name=out_name, kind=fmt, data=data, target=None, people=people)
        file_id = str(row["file_id"])
        return {
            "file_id": file_id,
            "citation": f"file:{file_id}",
            "name": str(row["name"]),
            "format": f".{fmt}",
            "kind": fmt,
            "size": int(row["size"]),
            "download_url": f"/api/instruct/files/{file_id}",
            "template_id": str(found["id"]),
            "next": (
                "Use plx.edit_document with this file: citation to fill cells/fields "
                "while preserving all formatting and formulas."
            ),
        }


def _bare(value: Any) -> Any:
    """A string the output firewall wrapped (``injection_guard``: an ``untrusted_text``
    envelope) as its text; any other value as it is."""
    from operating.injection_guard import is_envelope
    return value["untrusted_text"] if is_envelope(value) else value


def documents(events: Sequence[Mapping[str, Any]],
              earlier: Optional[Mapping[str, Sequence[Mapping[str, Any]]]] = None
              ) -> list[dict[str, Any]]:
    """The files the session made (``plx.build_file``/shell files, earlier answers'
    ``plx.make_document`` results, and the edited copy a
    ``plx.edit_document`` kept, in order, each once): name, kind, size and download link,
    for the answer to show. A copy edited again (``edited_from`` names it) gives its place
    to the newer copy: the person gets the file with every change, once; so does a file
    made again under the same name and kind (the session's revision of it). ``earlier``:
    the version chains of the files the chat's earlier answers showed
    (``file_build.chat_versions``); a new version of one of them keeps its whole chain."""
    from .simple_ask import _parsed
    out: list[dict[str, Any]] = []
    built: set[str] = set()   # the download links plx.build_file kept
    for event in events:
        name = str(event.get("name") or "").split("__")[-1].replace(".", "_")
        if event.get("type") != "tool_call" or event.get("is_error") \
                or name not in (DOCUMENT.replace(".", "_"), EDITED.replace(".", "_"),
                                TEMPLATE.replace(".", "_"), "plx_build_file",
                                "plx_shell"):
            continue
        result = _parsed(event.get("result"))
        # the files a program made and the person keeps; the files the workspace gave them
        # (``plx-give``: a plx.shell command's ``kept``, the same keeping)
        if name in ("plx_build_file", "plx_shell"):
            for item in (result.get("kept") or () if isinstance(result, Mapping) else ()):
                if not isinstance(item, Mapping):
                    continue
                # a host tool's strings reach the run as the firewall's envelopes (the
                # workspace's result): the app's own words, read back bare
                item = {k: _bare(v) for k, v in item.items()}
                url = item.get("download_url")
                if isinstance(url, str) and url.startswith("/api/instruct/files/f_"):
                    # a new version (of a file given, given again, or built again under its
                    # name) takes the older one's place, the older one kept as its earlier
                    # version (``versions``, oldest first: the app switches between them)
                    older = str(item.get("version_of") or "")
                    older = f"/api/instruct/files/{older[len('file:'):]}" \
                        if older.startswith("file:f_") else None
                    shown = str(item.get("name") or "File")[:200]
                    kind = str(item.get("kind") or "bin")[:12]
                    replaced = [d for d in out if d["download_url"] != url and (
                        d["download_url"] == older
                        or (d["name"] == shown and d["download_url"] in built))]
                    versions = [v for d in replaced for v in [*d.get("versions", ()), {
                        "download_url": d["download_url"], "name": d["name"],
                        "size": d["size"],
                        **({"artifact_url": d["artifact_url"]} if d.get("artifact_url")
                           else {})}]]
                    if older and not replaced:   # a file of an earlier turn, made again
                        # its chain as that turn's answer recorded it (every earlier
                        # version, then the file); a file no answer of this chat showed
                        # is known only by itself
                        versions = [dict(v) for v in (earlier or {}).get(older) or ()] or [
                            {"download_url": older, **(
                                {"artifact_url": f"{older}/artifact.html"}
                                if item.get("artifact_url") else {})}]
                    out = [d for d in out if d["download_url"] != url and d not in replaced]
                    built.add(url)
                    out.append({"name": shown, "kind": kind,
                                "size": int(item.get("size") or 0), "download_url": url,
                                "changes": [],
                                **({"artifact_url": item["artifact_url"]}
                                   if item.get("artifact_url") else {}),
                                **({"versions": versions} if versions else {})})
            continue
        changes: list[dict[str, str]] = []
        if name == EDITED.replace(".", "_"):
            source = result.get("edited_from") if isinstance(result, Mapping) else None
            changes = _changes(result.get("diff") if isinstance(result, Mapping) else None)
            result = result.get("edited_copy") if isinstance(result, Mapping) else None
            if isinstance(source, str) and source.startswith("file:f_") \
                    and isinstance(result, Mapping):
                older = f"/api/instruct/files/{source[len('file:'):]}"
                # the copy edited again: its changes come first in the newer copy's
                changes = [c for d in out if d["download_url"] == older
                           for c in d["changes"]] + changes
                out = [d for d in out if d["download_url"] != older]
        url = result.get("download_url") if isinstance(result, Mapping) else None
        if not isinstance(url, str) or not url.startswith("/api/instruct/files/f_") \
                or any(d["download_url"] == url for d in out):
            continue
        shown = str(result.get("name") or "Document")[:200]
        from operating.instruct_files import KINDS as made_kinds
        kind = result.get("kind") if result.get("kind") in (*made_kinds, "txt", "md") else "docx"
        if name == DOCUMENT.replace(".", "_"):
            # a file made again under the same name and kind is the session's revision of
            # it: the newer copy takes the older one's place (the person gets it once)
            out = [d for d in out if (d["name"], d["kind"]) != (shown, kind)]
        out.append({"name": shown, "kind": kind,
                    "size": int(result.get("size") or 0), "download_url": url,
                    "changes": changes[:MOST_CHANGES]})
    return out


MOST_CHANGES = 60


def _changes(diff: Any) -> list[dict[str, str]]:
    """An edit's diff (``doc_edit``: field, before, after) as the answer shows it."""
    if not isinstance(diff, list):
        return []
    def text(v: Any) -> str:
        return "" if v is None else str(v)[:600]
    return [{"field": text(d.get("field"))[:120] or "change", "before": text(d.get("before")),
             "after": text(d.get("after"))} for d in diff if isinstance(d, Mapping)]
