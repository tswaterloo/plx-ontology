"""Assist's workflows routes (PLAN-1124 "Assist = always-on agent" (b); ``operating/assist_workflows.py``).

* ``GET  /api/assist/workflows``: the reader's own workflows (with each run folded from ``assist.job_log``),
  their mined routines (``assist.routines``), and starter templates. Nobody reads another person's workflow.
* ``POST /api/assist/workflows/parse``: preview how plain language parses into a trigger and instruction.
* ``POST /api/assist/workflows``: create a workflow from plain language, a mined routine, a template, or
  explicit trigger + instruction. No per-person cap.
* ``PATCH /api/assist/workflows/{id}``: edit name, instruction or trigger.
* ``POST /api/assist/workflows/{id}/pause`` / ``resume`` / ``stop``: pause, resume (clears failure backoff),
  or permanently stop (also stops any live job of that workflow).
* ``POST /api/assist/workflows/{id}/run``: run on demand now (appends one ``assist.job_log`` job).

The API role appends only what the person does (``created``, ``updated``, ``paused``, ``resumed``, ``stopped``,
``run_now`` on ``assist.workflow_log``; ``requested`` / ``stop`` on ``assist.job_log``). Nothing sends or writes
to a business system from here."""
from __future__ import annotations

import datetime as dt
import logging
import os
from typing import Any, Callable, Mapping, Optional, Sequence

from fastapi import Depends

from . import assist_jobs as aj_api
from . import models as m
from .auth import Reader
from .errors import UserFacing
from .service_login import refuse_walk

LOG = logging.getLogger(__name__)

TRIGGER_TIMER = "plx-assist-workflows.timer"
_TIMER_SEEN: dict[str, Any] = {}
_TIMER_TTL_S = 60.0


def trigger_timer_state(run: Callable[..., Any] | None = None, now: Callable[[], float] | None = None
                        ) -> tuple[str, str]:
    """Whether scheduled and event workflows fire on their own here: the trigger timer's own
    state (``systemctl is-active``), read at most once a minute. ``on`` / ``off``; ``unknown``
    with the reason when it could not be read (never taken for on). Walk 12-02: the timer was
    installed but disabled and the page said nothing, so a routine looked armed and never ran."""
    import subprocess
    import time
    clock = now or time.monotonic
    kept = _TIMER_SEEN.get("v")
    if kept is not None and clock() - kept[0] < _TIMER_TTL_S:
        return kept[1]
    try:
        out = (run or subprocess.run)(["systemctl", "is-active", TRIGGER_TIMER], capture_output=True,
                                      text=True, timeout=5)
        state = str(getattr(out, "stdout", "") or "").strip()
        got = ("on", "") if state == "active" else ("off", f"{TRIGGER_TIMER} is {state or 'not active'}")
    except Exception as exc:  # noqa: BLE001 - said as unknown with the reason, logged
        LOG.warning("assist workflows: trigger timer state unreadable (%s)", type(exc).__name__)
        got = ("unknown", f"the trigger timer's state could not be read ({type(exc).__name__})")
    _TIMER_SEEN["v"] = (clock(), got)
    return got
_ERR = {401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse},
        409: {"model": m.ErrorResponse}, 422: {"model": m.ErrorResponse}}


def _pool(backend: Any) -> Any:
    return getattr(getattr(backend, "memory", None), "pool", None)


def _person_ids(backend: Any, reader: Reader) -> list[str]:
    ids = sorted(set(backend._apa_me(reader)) - {"unknown"})
    if not ids:
        raise UserFacing("not_found", "Assist does not know who you are here.", 404)
    return ids


def _iso(v: Any) -> str:
    return v.isoformat() if isinstance(v, dt.datetime) else str(v or "")


_ROLE_TEMPLATE_PRIORITY: dict[str, tuple[str, ...]] = {
    "purchasing": (
        "late-pos-weekly", "po-goes-late", "reconcile-supplier-invoices",
        "qa-coa-followup", "daily-morning-brief",
    ),
    "customer_service": (
        "customer-order-status-digest", "uninvoiced-shipments-check",
        "mail-from-sender", "qc-hold-impact", "daily-morning-brief",
    ),
    "finance_ap": (
        "reconcile-supplier-invoices", "ap-ar-overdue-review",
        "late-pos-weekly", "po-goes-late", "daily-morning-brief",
    ),
    "finance": (
        "ap-ar-overdue-review", "uninvoiced-shipments-check",
        "reconcile-supplier-invoices", "daily-morning-brief",
    ),
    "quality": (
        "qc-hold-impact", "qa-coa-followup", "daily-morning-brief",
    ),
    "production": (
        "qc-hold-impact", "late-pos-weekly", "customer-order-status-digest",
        "daily-morning-brief",
    ),
    "engineering": (
        "daily-morning-brief", "teams-from-sender", "mail-from-sender",
    ),
}

_INTERNAL_MC_TEMPLATE_IDS = frozenset({"mc-question-prep"})


def _is_internal_mc_template(tpl: Mapping[str, Any]) -> bool:
    if str(tpl.get("template_id") or "") in _INTERNAL_MC_TEMPLATE_IDS:
        return True
    trig = tpl.get("trigger")
    return isinstance(trig, Mapping) and str(trig.get("event") or "") == "mc_question"


def _is_workflow_admin(backend: Any, reader: Optional[Reader]) -> bool:
    """True only when the effective viewer is the owner, an admin, or an ops reader
    (never while viewing as someone else via View-As)."""
    if reader is None:
        return False
    session = getattr(reader, "session", None)
    if getattr(session, "view_as", False):
        return False
    for attr in ("_apa_sees_opt_ins", "_apa_is_owner", "_is_owner"):
        fn = getattr(backend, attr, None)
        if callable(fn):
            try:
                if fn(reader):
                    return True
            except Exception:  # noqa: BLE001 - undecidable: fail closed
                pass
    try:
        from .feedback import is_admin
        if is_admin(reader):
            return True
    except Exception:  # noqa: BLE001 - undecidable: fail closed
        pass
    named = {
        v.strip().lower()
        for v in (os.environ.get("PLX_TEAM_VIEW_READERS") or "").split(",")
        if v.strip()
    }
    if named and session is not None:
        held = {str(v).lower() for v in getattr(session, "identities", ()) or ()}
        employee = getattr(session, "employee", None)
        if getattr(employee, "object_id", None):
            held.add(str(employee.object_id).lower())
        if held & named:
            return True
    return False


def _templates(backend: Any = None, reader: Optional[Reader] = None) -> list[m.AssistWorkflowTemplate]:
    from operating import assist_workflows as aw
    allow_internal_mc = reader is None or _is_workflow_admin(backend, reader)
    items = [m.AssistWorkflowTemplate(
        template_id=t["template_id"], name=t["name"], description=t["description"],
        trigger_kind=t["trigger_kind"], trigger=dict(t["trigger"]),
        trigger_summary=aw.describe_trigger(t["trigger_kind"], t["trigger"]),
        instruction=t["instruction"],
    ) for t in aw.TEMPLATES if allow_internal_mc or not _is_internal_mc_template(t)]
    if reader is None:
        return items
    try:
        from .home_needs import reader_primary_role
        role = reader_primary_role(backend, reader)
    except Exception:  # noqa: BLE001 - role ordering is best-effort
        role = None
    priority = _ROLE_TEMPLATE_PRIORITY.get(role or "")
    if not priority:
        return items
    rank = {tid: idx for idx, tid in enumerate(priority)}
    return sorted(items, key=lambda t: (rank.get(t.template_id, len(priority)), 0))


def _load_jobs(pg: Any, job_ids: Sequence[str]) -> dict[str, m.AssistJob]:
    from operating import assist_job as aj
    from operating import assist_workflows as aw
    ids = sorted({j for j in job_ids if j})
    if not ids:
        return {}
    try:
        cur = pg.execute(
            f"SELECT seq, job_id, person, at, what, detail FROM {aj.TABLE} WHERE job_id = ANY(%s) ORDER BY seq",
            (ids,),
        )
    except Exception as exc:  # noqa: BLE001 - missing 0082 table surfaced cleanly without 500
        if aw.is_missing_table(exc):
            LOG.info("assist workflows: assist.job_log unavailable (%s)", exc)
            return {}
        raise
    by: dict[str, list[dict[str, Any]]] = {}
    for r in cur.fetchall():
        row = dict(zip(("seq", "job_id", "person", "at", "what", "detail"), r))
        by.setdefault(row["job_id"], []).append(row)
    out: dict[str, m.AssistJob] = {}
    for jid, rows in by.items():
        if any(x["what"] == "requested" for x in rows):
            out[jid] = aj_api.shown(aj.fold(rows))
    return out


def shown(wf: Mapping[str, Any], jobs: Mapping[str, m.AssistJob],
          now: dt.datetime | None = None) -> m.AssistWorkflow:
    from operating import assist_workflows as aw
    now_utc = now or dt.datetime.now(dt.timezone.utc)
    nxt = (aw.next_due(wf["trigger_kind"], wf["trigger"], now_utc)
           if wf["status"] == "active" and wf["trigger_kind"] == "schedule" else None)
    runs = [m.AssistWorkflowRun(
        job_id=r["job_id"], triggered_at=_iso(r["at"]), kind=r["kind"],
        trigger_note=r.get("trigger_note", ""), job=jobs.get(r["job_id"]),
    ) for r in wf.get("runs") or ()]
    return m.AssistWorkflow(
        workflow_id=wf["workflow_id"], name=wf["name"], instruction=wf["instruction"],
        trigger_kind=wf["trigger_kind"], trigger=dict(wf["trigger"]),
        trigger_summary=wf["trigger_summary"], source_kind=wf["source_kind"],
        source_ref=wf["source_ref"], status=wf["status"],
        autonomy_mode=wf.get("autonomy_mode") or "confirm",
        pause_reason=wf["pause_reason"],
        created_at=_iso(wf["created_at"]), updated_at=_iso(wf["updated_at"]),
        next_run_at=_iso(nxt) if nxt else None,
        last_fired_at=_iso(wf["last_fired_at"]) if wf.get("last_fired_at") else None,
        consecutive_failures=int(wf.get("consecutive_failures") or 0),
        backoff_until=_iso(wf["backoff_until"]) if wf.get("backoff_until") else None,
        last_error=str(wf.get("last_error") or ""),
        runs=runs,
    )


def _mine(backend: Any, reader: Reader, workflow_id: str) -> tuple[dict[str, Any], list[str]]:
    from operating import assist_workflows as aw
    pool = _pool(backend)
    if pool is None:
        raise UserFacing("action_refused", "Workflows are not available here.", 409)
    ids = _person_ids(backend, reader)
    try:
        with pool.connection() as pg:
            rows = aw.rows_of(pg, workflow_id)
    except Exception as exc:  # noqa: BLE001 - missing migration surfaced cleanly
        if aw.is_missing_table(exc):
            raise UserFacing("action_refused", "Workflows are not ready on this server yet (migration 0083 pending).", 409) from None
        raise
    if not rows or rows[0]["person"] not in ids:
        raise UserFacing("not_found", "That workflow is not on your list.", 404)
    wf = aw.fold(rows)
    if wf.get("deleted"):
        raise UserFacing("not_found", "That workflow is not on your list.", 404)
    return wf, ids


def _one_shown(pool: Any, workflow_id: str) -> m.AssistWorkflow:
    from operating import assist_workflows as aw
    with pool.connection() as pg:
        wf = aw.fold(aw.rows_of(pg, workflow_id))
        jobs = _load_jobs(pg, [r["job_id"] for r in wf["runs"]])
    return shown(wf, jobs)


def install(app: Any, backend: Any, reader: Callable[..., Reader]) -> None:

    @app.get("/api/assist/workflows", response_model=m.AssistWorkflows, tags=["actions"],
             responses={401: {"model": m.ErrorResponse}})
    def workflows_list(who: Reader = Depends(reader)) -> m.AssistWorkflows:
        """Your workflows (with their runs), your mined routines, and starter templates."""
        from operating import assist_workflows as aw
        templates = _templates(backend, who)
        pool = _pool(backend)
        if pool is None:
            return m.AssistWorkflows(templates=templates, status="not_run",
                                     reason="the Assist store is not connected here")
        ids = _person_ids(backend, who)
        try:
            with pool.connection() as pg:
                wfs = aw.workflows_of(pg, ids)
                jobs = _load_jobs(pg, [r["job_id"] for w in wfs for r in w["runs"]])
                raw_routines = aw.routines_of(pg, ids)
        except Exception as exc:  # noqa: BLE001 - missing 0083 migration returns not_run instead of 500
            if aw.is_missing_table(exc):
                LOG.info("assist workflows: table missing (%s)", exc)
                return m.AssistWorkflows(templates=templates, status="not_run",
                                         reason="Workflows are not ready on this server yet (migration 0083 pending).")
            raise
        routines = []
        for r in raw_routines:
            built = aw.from_routine(r)
            routines.append(m.AssistMinedRoutine(
                routine_id=r["routine_id"], kind=r["kind"], description=r.get("description") or "",
                trigger=dict(r.get("trigger") or {}), mined=dict(r.get("mined") or {}),
                validated=dict(r.get("validated") or {}), status=r.get("status") or "candidate",
                suggested_name=built["name"],
                suggested_trigger_kind=built["trigger_kind"],
                suggested_trigger=dict(built["trigger"]),
                suggested_trigger_summary=aw.describe_trigger(built["trigger_kind"], built["trigger"]),
            ))
        triggers, why = trigger_timer_state()
        return m.AssistWorkflows(
            workflows=[shown(w, jobs) for w in wfs], routines=routines, templates=templates,
            triggers=triggers, triggers_reason=why)

    @app.post("/api/assist/workflows/parse", response_model=m.AssistWorkflowParsed, tags=["actions"],
              responses=_ERR)
    def workflow_parse(body: m.AssistWorkflowParseRequest, who: Reader = Depends(reader)) -> m.AssistWorkflowParsed:
        """Preview how plain language turns into a workflow trigger and instruction."""
        from operating import assist_workflows as aw
        _ = who
        try:
            got = aw.parse_plain_language(body.text)
        except ValueError as exc:
            raise UserFacing("invalid_request", str(exc), 422) from None
        return m.AssistWorkflowParsed(**got)

    @app.post("/api/assist/workflows", response_model=m.AssistWorkflow, tags=["actions"], responses=_ERR)
    def workflow_create(body: m.AssistWorkflowCreate, who: Reader = Depends(reader)) -> m.AssistWorkflow:
        """Create a workflow from plain language, a mined routine, a template, or explicit fields."""
        from operating import assist_workflows as aw
        if body.autonomy_mode == "auto":
            refuse_walk(who)   # a walk never arms work that would run by itself
        pool = _pool(backend)
        if pool is None:
            raise UserFacing("action_refused", "Workflows are not available here.", 409)
        ids = _person_ids(backend, who)
        person = ids[0]
        source_kind, source_ref = "plain_language", ""
        name = body.name or ""
        instruction = body.instruction or ""
        trigger_kind = body.trigger_kind or ""
        trigger: dict[str, Any] = dict(body.trigger or {})

        if body.template_id:
            tpl = aw.template_by_id(body.template_id)
            if tpl is None:
                raise UserFacing("not_found", "That workflow template does not exist.", 404)
            source_kind, source_ref = "template", tpl["template_id"]
            name = name or tpl["name"]
            instruction = instruction or tpl["instruction"]
            trigger_kind = trigger_kind or tpl["trigger_kind"]
            merged = dict(tpl["trigger"])
            merged.update(trigger)
            trigger = merged
        elif body.routine_id:
            with pool.connection() as pg:
                mine = aw.routines_of(pg, ids)
            found = next((r for r in mine if r["routine_id"] == body.routine_id), None)
            if found is None:
                raise UserFacing("not_found", "That routine is not on your list.", 404)
            built = aw.from_routine(found)
            source_kind, source_ref = "routine", found["routine_id"]
            name = name or built["name"]
            instruction = instruction or built["instruction"]
            trigger_kind = trigger_kind or built["trigger_kind"]
            merged = dict(built["trigger"])
            merged.update(trigger)
            trigger = merged
        elif body.plain_text:
            try:
                parsed = aw.parse_plain_language(body.plain_text)
            except ValueError as exc:
                raise UserFacing("invalid_request", str(exc), 422) from None
            name = name or parsed["name"]
            instruction = instruction or parsed["instruction"]
            if not trigger_kind:
                trigger_kind = parsed["trigger_kind"]
                merged = dict(parsed["trigger"])
                merged.update(trigger)
                trigger = merged
        else:
            trigger_kind = trigger_kind or "manual"

        autonomy_mode = body.autonomy_mode or "confirm"

        try:
            with pool.connection() as pg:
                wid = aw.create(
                    pg, person, name=name, instruction=instruction,
                    trigger_kind=trigger_kind, trigger=trigger,
                    source_kind=source_kind, source_ref=source_ref,
                    autonomy_mode=autonomy_mode,
                )
                pg.commit()
        except ValueError as exc:
            raise UserFacing("invalid_request", str(exc), 422) from None
        except Exception as exc:  # noqa: BLE001 - missing migration surfaced cleanly
            if aw.is_missing_table(exc):
                raise UserFacing("action_refused", "Workflows are not ready on this server yet (migration 0083 pending).", 409) from None
            raise
        return _one_shown(pool, wid)

    @app.post("/api/assist/workflows/dry-run", response_model=m.AssistWorkflowDryRunResult, tags=["actions"],
              responses=_ERR)
    def workflow_dry_run_preview(
        body: m.AssistWorkflowDryRunRequest, who: Reader = Depends(reader),
    ) -> m.AssistWorkflowDryRunResult:
        """Read-only test of an unsaved workflow switch blueprint."""
        from operating import assist_workflows as aw
        ids = _person_ids(backend, who)
        pool = _pool(backend)
        try:
            if pool is not None:
                with pool.connection() as pg:
                    got = aw.dry_run_workflow(
                        pg, ids[0],
                        name=body.name or "",
                        instruction=body.instruction,
                        trigger_kind=body.trigger_kind,
                        trigger=body.trigger,
                        autonomy_mode=body.autonomy_mode,
                    )
            else:
                got = aw.dry_run_workflow(
                    None, ids[0],
                    name=body.name or "",
                    instruction=body.instruction,
                    trigger_kind=body.trigger_kind,
                    trigger=body.trigger,
                    autonomy_mode=body.autonomy_mode,
                )
        except ValueError as exc:
            raise UserFacing("invalid_request", str(exc), 422) from None
        return m.AssistWorkflowDryRunResult(**got)

    @app.post("/api/assist/workflows/{workflow_id}/dry-run", response_model=m.AssistWorkflowDryRunResult,
              tags=["actions"], responses=_ERR)
    def workflow_dry_run_existing(
        workflow_id: str, who: Reader = Depends(reader),
    ) -> m.AssistWorkflowDryRunResult:
        """Read-only test of an existing saved workflow switch."""
        from operating import assist_workflows as aw
        wf, _ids = _mine(backend, who, workflow_id)
        try:
            with _pool(backend).connection() as pg:
                got = aw.dry_run_workflow(
                    pg, wf["person"],
                    name=wf["name"],
                    instruction=wf["instruction"],
                    trigger_kind=wf["trigger_kind"],
                    trigger=wf["trigger"],
                    autonomy_mode=wf.get("autonomy_mode") or "confirm",
                )
        except ValueError as exc:
            raise UserFacing("invalid_request", str(exc), 422) from None
        return m.AssistWorkflowDryRunResult(**got)

    @app.patch("/api/assist/workflows/{workflow_id}", response_model=m.AssistWorkflow, tags=["actions"],
               responses=_ERR)
    def workflow_update(workflow_id: str, body: m.AssistWorkflowUpdate, who: Reader = Depends(reader)) -> m.AssistWorkflow:
        """Edit a workflow's name, instruction, trigger, or autonomy mode."""
        from operating import assist_workflows as aw
        if body.autonomy_mode == "auto":
            refuse_walk(who)   # a walk never arms work that would run by itself
        wf, _ids = _mine(backend, who, workflow_id)
        if wf["status"] == "stopped":
            raise UserFacing("action_refused", "A stopped workflow cannot be edited.", 409)
        try:
            with _pool(backend).connection() as pg:
                aw.update_workflow(
                    pg, wf,
                    name=body.name,
                    instruction=body.instruction,
                    trigger_kind=body.trigger_kind,
                    trigger=body.trigger,
                    autonomy_mode=body.autonomy_mode,
                )
                pg.commit()
        except ValueError as exc:
            msg = str(exc)
            status = 409 if "stopped" in msg.lower() else 422
            code = "action_refused" if status == 409 else "invalid_request"
            raise UserFacing(code, msg, status) from None
        return _one_shown(_pool(backend), workflow_id)

    @app.post("/api/assist/workflows/{workflow_id}/pause", response_model=m.AssistWorkflow, tags=["actions"],
              responses=_ERR)
    def workflow_pause(workflow_id: str, who: Reader = Depends(reader)) -> m.AssistWorkflow:
        """Pause a workflow: it stops firing on schedule or events until you resume it."""
        from operating import assist_workflows as aw
        wf, _ids = _mine(backend, who, workflow_id)
        if wf["status"] == "stopped":
            raise UserFacing("action_refused", "This workflow is already stopped.", 409)
        if wf["status"] != "paused":
            with _pool(backend).connection() as pg:
                aw.append(pg, workflow_id, wf["person"], "paused", {"by": "person", "reason": "paused_by_person"})
                pg.commit()
        return _one_shown(_pool(backend), workflow_id)

    @app.post("/api/assist/workflows/{workflow_id}/resume", response_model=m.AssistWorkflow, tags=["actions"],
              responses=_ERR)
    def workflow_resume(workflow_id: str, who: Reader = Depends(reader)) -> m.AssistWorkflow:
        """Resume a paused workflow (clears any failure pause/backoff and starts watching from now)."""
        from operating import assist_workflows as aw
        wf, _ids = _mine(backend, who, workflow_id)
        if wf["status"] == "stopped":
            raise UserFacing("action_refused", "A stopped workflow cannot be resumed. Create a new one instead.", 409)
        if wf["status"] != "active":
            with _pool(backend).connection() as pg:
                aw.append(pg, workflow_id, wf["person"], "resumed", {"by": "person"})
                pg.commit()
        return _one_shown(_pool(backend), workflow_id)

    @app.post("/api/assist/workflows/{workflow_id}/stop", response_model=m.AssistWorkflow, tags=["actions"],
              responses=_ERR)
    def workflow_stop(workflow_id: str, who: Reader = Depends(reader)) -> m.AssistWorkflow:
        """Stop a workflow permanently and stop any run currently in progress."""
        from operating import assist_workflows as aw
        wf, _ids = _mine(backend, who, workflow_id)
        with _pool(backend).connection() as pg:
            aw.stop_workflow(pg, wf)
            pg.commit()
        return _one_shown(_pool(backend), workflow_id)

    @app.delete("/api/assist/workflows/{workflow_id}", response_model=m.AssistWorkflow, tags=["actions"],
                responses=_ERR)
    def workflow_delete(workflow_id: str, who: Reader = Depends(reader)) -> m.AssistWorkflow:
        """Delete a workflow from your list and stop any run currently in progress."""
        from operating import assist_workflows as aw
        wf, _ids = _mine(backend, who, workflow_id)
        with _pool(backend).connection() as pg:
            aw.delete_workflow(pg, wf)
            pg.commit()
        return _one_shown(_pool(backend), workflow_id)

    @app.post("/api/assist/workflows/{workflow_id}/run", response_model=m.AssistWorkflowRunResult, tags=["actions"],
              responses=_ERR)
    def workflow_run_now(workflow_id: str, who: Reader = Depends(reader)) -> m.AssistWorkflowRunResult:
        """Run a workflow on demand right now: creates an Assist job whose pieces you review and confirm."""
        from operating import assist_job as aj
        from operating import assist_workflows as aw
        wf, _ids = _mine(backend, who, workflow_id)
        if wf["status"] == "stopped":
            raise UserFacing("action_refused", "A stopped workflow cannot be run.", 409)
        with _pool(backend).connection() as pg:
            jid = aw.trigger_run_now(pg, wf)
            pg.commit()
            job = aj_api.shown(aj.fold(aj.rows_of(pg, jid)))
        return m.AssistWorkflowRunResult(workflow=_one_shown(_pool(backend), workflow_id), job=job)
