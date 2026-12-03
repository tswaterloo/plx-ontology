"""The Ask's reads of where purchase orders and production stand (owner 12-02: PO tracking and
the production view are capabilities of Ask and Assist, not pages of their own):

* ``plx.po_lifecycle``: one PO's lifecycle (any system's number: Portal, FileMaker, BC, Sage)
  or the person's POs by what they wait on, exactly as the PO lifecycle routes compute it
  (``purchasing_routes.lifecycle_report`` / ``my_pos``: the reader's own guarded schema, the
  steps read from their own mail view). Each step says recorded (a system holds it), found
  (its mail states it: the exact words, the message's handle) or missing; the updates the mail
  supports are listed with their key (prepared only on the PO's page, confirmed there).
* ``plx.projects``: the projects as the Projects roadmap reads them
  (``operating.projects_roadmap``, from Mission Control, Planner and the person's own items:
  ``operating.project_sources``): each project's stage, owner and who has the ball, what it
  waits on and what is blocked, progress counted from its tasks, and (given ``project_id``) its
  open tasks; the page is Mission Control, never a Workbench list (owner 12-02).
* ``plx.production``: the production overview the Schedule reads
  (``schedule_routes._load_overview_for_reader``): runs this and next week with readiness
  (bulk, QC, materials), QC holds and what each holds, orders at risk, inbound supply and the
  blockers ranked by impact, one section a call.

Both read as the person asking, through their door (a view-as session reads as the person
viewed), masked as the pages are (``card_text.mask_served_in``). Nothing is cut: a section is
paged by size and ``next_offset`` continues it to the end (the model's context is the only
bound). Each list comes back in ``plx.sql``'s row shape too (``columns``, ``rows`` with
``cells`` and ``cite``), so the answer's figures trace to it and its rows show as the answer's
table and cards. A read that fails says so (``error`` with a plain ``detail``), never an empty
list.
Evidence: isolated-fixture (``operator_api/tests/test_record_state_tools.py``)."""
from __future__ import annotations

from dataclasses import asdict
import json
import logging
from typing import Any, Mapping, Optional, Sequence

LOG = logging.getLogger(__name__)

PO = "plx.po_lifecycle"
PRODUCTION = "plx.production"
PROJECTS = "plx.projects"
NAMES = (PO, PRODUCTION)
# one page's size in characters (the next page is one call away; nothing is dropped)
PAGE_CHARS = 30_000
SECTIONS = ("summary", "runs", "qc_holds", "orders_at_risk", "inbound", "blockers")

PO_SPEC = {
    "name": PO,
    "description": (
        "Where purchase orders stand, as their records and their mail state it: po: a PO "
        "number of any system (Portal, FileMaker, BC or Sage; digits match) gives every PO "
        "carrying it, each step (ordered, sent, acknowledged, the supplier's date and what it "
        "means, shipped with carrier and tracking, delivered, received, invoiced) recorded "
        "(a system holds it), found (the mail says it: quote and the message to open) or "
        "missing, and the record updates the mail supports. Without po: the person's POs "
        "(scope mine: their mail is in the person's mailbox; all: every PO they may see) by "
        "what they wait on: past_eta (the supplier's date passed, nothing delivered or "
        "received), awaiting_ack (nothing from the supplier yet), delivered_no_receipt, "
        "invoice_no_receipt, and updates (mail facts no system holds). Cite each step's "
        "source handle; a PO's page is its open link."),
    "inputSchema": {
        "type": "object", "additionalProperties": False,
        "properties": {
            "po": {"type": "string", "minLength": 1, "maxLength": 60},
            "handle": {"type": "string", "minLength": 1, "maxLength": 512},
            "supplier": {"type": "string", "minLength": 1, "maxLength": 200},
            "system": {"type": "string", "minLength": 1, "maxLength": 60},
            "scope": {"type": "string", "enum": ["mine", "all"]},
            "offset": {"type": "integer", "minimum": 0}}},
    "annotations": {"readOnlyHint": True, "destructiveHint": False},
}

PRODUCTION_SPEC = {
    "name": PRODUCTION,
    "description": (
        "The production overview as the person may see it, one section a call: summary "
        "(this and next week's runs by readiness, QC holds, orders at risk and blocker "
        "counts, data notes); runs (fill and bulk runs behind, this week and next, each with "
        "its readiness checks bulk, qc and materials, verdict ready / waiting / blocked / "
        "done / unchecked and why, the batch and order); qc_holds (made batches still On-Hold "
        "with no release: days waiting, the open orders and unmade runs each holds, who tested "
        "and checked it); orders_at_risk (open customer orders late, due soon or undated, "
        "with why); inbound (open POs for materials with their expected dates, receipts of "
        "the last 7 days); blockers (what stops goods being made or shipped, ranked by "
        "impact). next_offset continues a long section. Cite each row's handle."),
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["section"],
        "properties": {
            "section": {"type": "string", "enum": list(SECTIONS)},
            "offset": {"type": "integer", "minimum": 0}}},
    "annotations": {"readOnlyHint": True, "destructiveHint": False},
}

PROJECTS_SPEC = {
    "name": PROJECTS,
    "description": (
        "Projects (Mission Control projects, Planner plans, the person's own items) as the "
        "person may see them, from their tasks: stage, owner, who has the ball "
        "(ball_in_court), what it waits on, blockers (open tasks past due, approvals "
        "pending), progress_pct counted from tasks (null: no tasks, not measured), last "
        "activity and the open link (Mission Control or Planner). q matches words in a "
        "project's title, owner, people, notes and comments; stage filters (scoping, active, waiting, "
        "blocked, ready_to_ship, done). project_id (a row's id) gives "
        "that project's open tasks and the last week's done and recurring ones. next_offset "
        "continues a long list. Cite each row's open_url."),
    "inputSchema": {
        "type": "object", "additionalProperties": False,
        "properties": {
            "q": {"type": "string", "maxLength": 120},
            "stage": {"type": "string", "maxLength": 40},
            "project_id": {"type": "string", "maxLength": 200},
            "offset": {"type": "integer", "minimum": 0}}},
    "annotations": {"readOnlyHint": True, "destructiveHint": False},
}


def tools(backend: Any, reader: Any) -> list[Any]:
    """Both tools bound to ``reader`` (none when the backend reads no database: no door)."""
    from operating.agent_session import LocalTool
    if getattr(backend, "doors", None) is None and not callable(
            getattr(backend, "purchasing_lifecycle_report", None)):
        return []
    return [LocalTool(spec=PO_SPEC, call=lambda a: po_lifecycle(backend, reader, a)),
            LocalTool(spec=PRODUCTION_SPEC, call=lambda a: production(backend, reader, a)),
            LocalTool(spec=PROJECTS_SPEC, call=lambda a: projects(backend, reader, a))]


# --------------------------------------------------------------------------- shared


def _masked(value: Any) -> Any:
    from operating.card_text import mask_served_in
    return mask_served_in(value)


def _ref(handle: str) -> Optional[str]:
    from operating import open_refs
    if len(handle) >= open_refs.MIN_CHARS and handle.split("://", 1)[0] in open_refs.SCHEMES:
        return open_refs.short(handle)
    return None


def _source(c: Any) -> dict[str, Any]:
    out = {"handle": c.handle, "label": c.label, "date": c.date, "quote": c.snippet}
    ref = _ref(str(c.handle or ""))
    if ref:
        out["ref"] = ref
    return {k: v for k, v in out.items() if v not in (None, "")}


def _page(entries: Sequence[Mapping[str, Any]], offset: int) -> tuple[list[Mapping[str, Any]],
                                                                       Optional[int]]:
    """The entries from ``offset`` that fit ``PAGE_CHARS`` (at least one), and where the next
    page starts (None: the end)."""
    out: list[Mapping[str, Any]] = []
    used = 0
    for i in range(offset, len(entries)):
        size = len(json.dumps(entries[i], default=str))
        if out and used + size > PAGE_CHARS:
            return out, i
        out.append(entries[i])
        used += size
    return out, None


def _table(columns: Sequence[str], entries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """``plx.sql``'s row shape over ``entries`` (each cell its column's value, ``cite`` its
    handle)."""
    def cell(v: Any) -> Any:
        if isinstance(v, (list, tuple)):
            return ", ".join(str(x) for x in v)
        return v
    return {"columns": list(columns),
            "rows": [{"cells": [cell(e.get(c)) for c in columns],
                      "cite": str(e.get("handle") or "")} for e in entries]}


def _failed(code: str, detail: str) -> dict[str, Any]:
    return {"ok": False, "error": code, "detail": detail}


# --------------------------------------------------------------------------- plx.po_lifecycle

PO_COLUMNS = ("po_number", "supplier", "status", "stage", "supplier_date", "waiting_on",
              "order_date", "mine")


def _po_entry(view: Any, groups: Sequence[str]) -> dict[str, Any]:
    return {
        "po_number": view.po_number, "supplier_po_number": view.supplier_po_number,
        "supplier": view.supplier, "status": view.status, "stage": view.stage,
        "order_date": view.order_date, "supplier_date": view.eta_date, "mine": view.mine,
        "waiting_on": list(groups), "handle": view.po_handle, "open_url": view.open_url,
        "steps": [{"step": s.step, "state": s.state, "date": s.date, "detail": s.detail,
                   "confidence": s.confidence, "sources": [_source(c) for c in s.citations]}
                  for s in view.steps],
        "updates": [{"key": u.key, "kind": u.kind, "title": u.title, "reason": u.reason,
                     "system": u.system, "change": u.change, "flag": u.flag,
                     "prepare_on": view.open_url,
                     "sources": [_source(c) for c in u.citations]} for u in view.updates]}


def po_lifecycle(backend: Any, reader: Any, args: Mapping[str, Any]) -> dict[str, Any]:
    from . import purchasing_routes as pr
    from .errors import UserFacing
    po = str((args or {}).get("po") or "").strip() or None
    handle = str((args or {}).get("handle") or "").strip() or None
    supplier = str((args or {}).get("supplier") or "").strip() or None
    system = str((args or {}).get("system") or "").strip() or None
    scope = str((args or {}).get("scope") or "mine")
    if scope not in ("mine", "all"):
        return _failed("bad_scope", "scope is mine or all")
    offset = (args or {}).get("offset") if type((args or {}).get("offset")) is int else 0
    try:
        report = pr.lifecycle_report(backend, reader, po, handle=handle, supplier=supplier,
                                     system=system)
    except UserFacing as exc:
        return _failed(exc.code, str(exc.message))
    except Exception as exc:  # noqa: BLE001 - said to the model, logged with its trace
        LOG.warning("plx.po_lifecycle unread (%s)", type(exc).__name__, exc_info=True)
        return _failed("po_lifecycle_unreadable", "The purchase orders could not be read now.")
    ids = pr._reader_ids(reader)
    if po is not None or handle is not None:
        entries = []
        for item in report.items:
            view = pr._lifecycle_po(item, bool(ids & {m.lower() for m in item.mailboxes}))
            entries.append(_po_entry(view, pr.lifecycle_groups(item, report.as_of)))
        head: dict[str, Any] = {"po": po or (entries[0]["po_number"] if entries else handle),
                                "found": len(entries)}
        if not entries:
            head["note"] = ("No purchase order you may see carries this number (Portal, "
                            "FileMaker, BC and Sage numbers were all read).")
    else:
        mine = pr.my_pos(report, reader, scope)
        groups_of: dict[str, list[str]] = {}
        for g, views in mine.groups.items():
            for v in views:
                groups_of.setdefault(v.po_handle, []).append(g)
        entries = []
        for item in report.items:
            is_mine = bool(ids & {m.lower() for m in item.mailboxes})
            gs = groups_of.get(item.po_handle, [])
            if (scope == "mine" and not is_mine) or not (gs or item.updates):
                continue
            entries.append(_po_entry(pr._lifecycle_po(item, is_mine), gs))
        head = {"scope": scope, "pos_read": mine.evaluated, "counts": dict(mine.counts),
                "with_updates": sum(1 for e in entries if e["updates"]),
                "listed": len(entries)}
    shown, nxt = _page(entries, offset)
    out = {"ok": True, "as_of": report.as_of.isoformat(), "events_status": report.events_status,
           **head, "offset": offset, "next_offset": nxt, "pos": shown,
           **_table(PO_COLUMNS, shown), "row_count": len(entries)}
    return _masked(out)


# --------------------------------------------------------------------------- plx.production

RUN_COLUMNS = ("code", "kind", "product", "scheduled_date", "week", "verdict", "bulk", "qc",
               "materials", "batch_code", "order_ref", "status")
HOLD_COLUMNS = ("batch_code", "product", "made_date", "days_waiting", "blocked_orders",
                "waiting_runs", "tested_by", "checked_by", "stale")
ORDER_COLUMNS = ("order_number", "customer", "risk", "required_date", "days", "value",
                 "currency", "why", "stale")
INBOUND_COLUMNS = ("po_number", "supplier", "order_date", "expected_date", "expected_basis",
                   "late", "value", "currency", "purchaser")
BLOCKER_COLUMNS = ("category", "severity", "title", "why", "owner_name", "age_days",
                   "due_date", "impact", "stale")


def _run_entry(r: Mapping[str, Any]) -> dict[str, Any]:
    checks = {c["key"]: f"{c['state']}: {c['label']}" for c in r.get("checks") or ()}
    return {**{k: v for k, v in r.items() if k != "checks"}, **checks,
            "verdict": f"{r.get('verdict')}: {r.get('verdict_label')}"}


def production(backend: Any, reader: Any, args: Mapping[str, Any]) -> dict[str, Any]:
    from . import schedule_routes as sr
    from .errors import UserFacing
    section = str((args or {}).get("section") or "")
    if section not in SECTIONS:
        return _failed("bad_section", "section is one of " + ", ".join(SECTIONS))
    offset = (args or {}).get("offset") if type((args or {}).get("offset")) is int else 0
    try:
        ov = sr._load_overview_for_reader(backend, reader)
    except UserFacing as exc:
        return _failed(exc.code, str(exc.message))
    except Exception as exc:  # noqa: BLE001 - said to the model, logged with its trace
        LOG.warning("plx.production unread (%s)", type(exc).__name__, exc_info=True)
        return _failed("production_unreadable", "The production overview could not be read now.")
    orders = sr._orders_for_page(ov)
    if section == "summary":
        out: dict[str, Any] = {
            "ok": True, "as_of": ov.as_of.isoformat(), "section": section,
            "runs": asdict(ov.run_summary) if ov.run_summary else None,
            "qc_holds": {"total": len(ov.qc_holds),
                         "active": sum(1 for h in ov.qc_holds if not h.stale),
                         "holding_orders_or_runs": sum(
                             1 for h in ov.qc_holds if not h.stale and (h.blocked_orders or
                                                                        h.waiting_runs))},
            "orders_at_risk": {r: sum(1 for o in orders if o.risk == r)
                               for r in ("late", "due_soon", "undated")},
            "inbound": ({k: v for k, v in asdict(ov.inbound).items()
                         if k not in ("pos", "receipts")} if ov.inbound else None),
            "blockers": asdict(ov.blocker_summary), "data_notes": list(ov.data_notes)}
        return _masked(out)
    if section == "runs":
        entries, columns = [_run_entry(asdict(r)) for r in ov.runs], RUN_COLUMNS
        extra = {"summary": asdict(ov.run_summary) if ov.run_summary else None}
    elif section == "qc_holds":
        entries, columns, extra = [asdict(h) for h in ov.qc_holds], HOLD_COLUMNS, {}
    elif section == "orders_at_risk":
        entries, columns = [asdict(o) for o in orders], ORDER_COLUMNS
        extra = {"note": "late and due-soon orders (stale ones flagged), and undated orders "
                         "still active"}
    elif section == "inbound":
        inbound = asdict(ov.inbound) if ov.inbound else {"pos": [], "receipts": []}
        entries, columns = list(inbound.get("pos") or ()), INBOUND_COLUMNS
        extra = {"counts": {k: v for k, v in inbound.items() if k not in ("pos", "receipts")},
                 "receipts_7d": inbound.get("receipts") or []}
    else:
        entries = [asdict(b) for b in (*ov.blockers, *ov.stale_blockers)]
        columns, extra = BLOCKER_COLUMNS, {"summary": asdict(ov.blocker_summary)}
    shown, nxt = _page(entries, offset)
    for e in shown:
        h = str(e.get("handle") or "")
        if h and _ref(h):
            e["ref"] = _ref(h)
    return _masked({"ok": True, "as_of": ov.as_of.isoformat(), "section": section, **extra,
                    "offset": offset, "next_offset": nxt, "items": shown,
                    **_table(columns, shown), "row_count": len(entries)})


# --------------------------------------------------------------------------- plx.projects

PROJECT_COLUMNS = ("title", "source", "stage", "owner", "ball_in_court", "waiting_on",
                   "progress_pct", "blocked", "last_activity")


def _project_entry(i: Mapping[str, Any]) -> dict[str, Any]:
    blockers = [b.get("label") if isinstance(b, Mapping) else b for b in i.get("blockers") or ()]
    return {"id": i.get("id"), "title": i.get("title"), "source": i.get("source"),
            "stage": i.get("stage"), "owner": i.get("owner"),
            "collaborators": i.get("collaborators") or [],
            "ball_in_court": i.get("ball_in_court"), "waiting_on": i.get("waiting_on"),
            "blockers": blockers, "blocked": len(blockers), "progress_pct": i.get("progress_pct"),
            "measure": i.get("measure"), "measure_note": i.get("measure_note"),
            "health": i.get("health"), "last_activity": i.get("last_activity"),
            "notes": i.get("notes"), "open_url": i.get("open_url"),
            "open_label": i.get("open_label"), "handle": i.get("open_url") or ""}


def projects(backend: Any, reader: Any, args: Mapping[str, Any]) -> dict[str, Any]:
    from .errors import UserFacing
    from .projects_routes import _store_for
    a = args or {}
    offset = a.get("offset") if type(a.get("offset")) is int else 0
    try:
        store = _store_for(backend)
        if isinstance(a.get("project_id"), str) and a["project_id"].strip():
            got = store.detail(backend, reader, a["project_id"].strip())
            return _masked({"ok": True, "project": _project_entry(got["project"]),
                            "open_tasks": got["open_tasks"], "done_7d": got["done_7d"],
                            "recurring": got["recurring"]})
        listed = store.list_projects(backend, reader, scope="all", stage=None, source=None,
                                     q=str(a.get("q") or "") or None)
    except KeyError:
        return _failed("project_not_found", "No project you may see has that id.")
    except UserFacing as exc:
        return _failed(exc.code, str(exc.message))
    except Exception as exc:  # noqa: BLE001 - said to the model, logged with its trace
        LOG.warning("plx.projects unread (%s)", type(exc).__name__, exc_info=True)
        return _failed("projects_unreadable", "The projects could not be read now.")
    entries = [_project_entry(i) for i in listed["items"]]
    stage = str(a.get("stage") or "").strip().lower()
    if stage:
        entries = [e for e in entries if str(e.get("stage") or "").lower() == stage]
    shown, nxt = _page(entries, offset)
    unread = [p.get("note") or p.get("source") for p in listed.get("parts") or ()
              if p.get("status") not in ("ok", "off")]
    return _masked({"ok": True, "as_of": listed.get("as_of"),
                    **({"unread": unread, "note": "A source could not be read: say so; an empty "
                        "list below is not proof of no projects."} if unread else {}),
                    "counts": listed.get("counts"),
                    "source_counts": listed.get("source_counts"),
                    "parts": listed.get("parts"), "offset": offset, "next_offset": nxt,
                    "items": shown, **_table(PROJECT_COLUMNS, shown), "row_count": len(entries)})


CARD_SECTIONS = ("runs", "qc_holds", "orders_at_risk", "inbound")


def state_cards(events: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The cards the answer's Cards view shows (``models.AnswerStateCard``), from the calls
    its session made: each PO number a ``plx.po_lifecycle`` call found, each production
    section a ``plx.production`` call read, once each, in the order read. Only what the
    session itself read (a failed call shows none); each card reads again as the person."""
    from .ask_refs import _parsed
    out: list[dict[str, Any]] = []
    for e in events:
        # the catalog name, or Claude Code's mcp__<server>__plx_po_lifecycle spelling
        spelled = str(e.get("name") or "").split("__")[-1].replace(".", "_")
        name = next((n for n in NAMES if n.replace(".", "_") == spelled), "")
        if e.get("type") != "tool_call" or e.get("is_error") or not name:
            continue
        got = _parsed(e.get("result"))
        if not isinstance(got, Mapping) or not got.get("ok"):
            continue
        args = e.get("arguments") if isinstance(e.get("arguments"), Mapping) else {}
        if name == PO and isinstance(args.get("po"), str) and got.get("found"):
            pos = got.get("pos")
            if isinstance(pos, list) and any(isinstance(p, Mapping) and p.get("handle") for p in pos):
                from operating.purchasing_loop import _system_of_handle
                for p in pos:
                    if not isinstance(p, Mapping):
                        continue
                    h = str(p.get("handle") or "").strip() or None
                    sup = str(p.get("supplier") or "").strip() or None
                    sys_toks = sorted(_system_of_handle(h or ""))
                    card: dict[str, Any] = {"kind": "po_lifecycle",
                                            "ref": str(p.get("po_number") or args["po"]).strip()}
                    if h:
                        card["handle"] = h
                    if sup:
                        card["supplier"] = sup
                    if sys_toks:
                        card["system"] = ",".join(sys_toks)
                    if card not in out:
                        out.append(card)
                continue
            card = {"kind": "po_lifecycle", "ref": args["po"].strip()}
        elif name == PRODUCTION and got.get("section") in CARD_SECTIONS:
            card = {"kind": "production", "section": got["section"]}
        else:
            continue
        if card not in out:
            out.append(card)
    return out


__all__: Sequence[str] = ("NAMES", "PO", "PRODUCTION", "PROJECTS", "tools", "po_lifecycle", "production",
                          "projects",
                          "state_cards")
