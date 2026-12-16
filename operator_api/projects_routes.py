"""Routes for ``/projects``: Mission Control projects and Planner plans as they stand in their
systems (counted from their tasks), a person's own Workbench items, and the Workbench layer on
top (who has the ball, handoffs, comments, linked emails, the Assist job a project was handed).

* ``GET /api/projects``: every project the reader's door returns, with the strip over them.
* ``GET /api/projects/people``: the staff directory the reader's door returns (pass the ball to one).
* ``GET /api/projects/ledger``: every Assist job handed a project the reader can see, with its status.
* ``GET /api/projects/{id}``: one project with all its open tasks and the tasks done this week.
* ``POST /api/projects``: a Workbench item. ``PATCH /api/projects/{id}``: edit it (a system's
  project keeps its title, stage and numbers in its system: 422 ``owned_by_source``).
* ``POST /api/projects/{id}/handoff``: pass the ball to a person; ``/take-up``: they have it.
* ``POST /api/projects/{id}/claim``, ``/comments``, ``/threads`` (link an email).
* ``POST /api/projects/{id}/lease-agent``: hand the project to Assist (428 without ``confirmed``:
  a job runs the model at a cost).
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Literal, Optional

from fastapi import Depends, Path as PathParam, Query
from pydantic import BaseModel, Field

from operating.projects_roadmap import ProjectsRoadmapStore

from . import models as m
from .auth import Reader
from .errors import UserFacing

LOG = logging.getLogger(__name__)
ProjectScope = Literal["company", "cross_team", "team_pool", "personal"]
ProjectScopeFilter = Literal["all", "company", "cross_team", "team_pool", "personal"]
ProjectStage = Literal["scoping", "active", "waiting", "blocked", "ready_to_ship", "done"]
ProjectPriority = Literal["high", "normal", "low"]
ProjectSource = Literal["mc", "planner", "user"]
LeaseStatus = Literal["none", "queued", "running", "stopping", "stopped", "finished", "failed", "missing"]
NegotiationCurrency = Literal["USD", "CAD"]
ProjectPoolStatus = Literal["unclaimed", "claimed"]

_ERR = {401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse},
        422: {"model": m.ErrorResponse}, 428: {"model": m.ErrorResponse}}
_NOT_FOUND = ("not_found", "We couldn't find that project, or you don't have access to it.", 404)
_WHY = {
    "owned_by_source": "That is kept in Mission Control or Planner. Change it there.",
    "unknown_person": "Pick a person from the staff directory.",
    "not_yours": "Only the person it was passed to, or who linked it, can do that.",
    "not_an_email": "Only an email can be linked here.",
}


class ProjectLinkedRecord(BaseModel):
    handle: str = ""
    object_type: str = ""
    object_id: str = ""
    label: str = ""
    system: str = ""
    open_url: str = ""
    external_url: Optional[str] = None
    external_label: Optional[str] = None


class AgentLease(BaseModel):
    status: LeaseStatus = "none"
    job_id: Optional[str] = None
    objective: str = ""
    by: str = ""
    at: Optional[str] = None
    progress: str = ""
    summary: str = Field("", description="The job's plan summary; only for the person whose job it is.")
    note: str = ""
    mine: bool = False
    inspect_url: Optional[str] = Field(None, description="Opens the job in Assist; only for its own person.")


class ProjectHandoffEntry(BaseModel):
    at: str = ""
    actor: str = ""
    from_owner: str = ""
    to_owner: str = ""
    note: str = ""


class ProjectNegotiation(BaseModel):
    counterparty: str = Field(default="", max_length=160)
    last_offer: Optional[float] = Field(default=None, ge=0)
    target_value: Optional[float] = Field(default=None, ge=0)
    currency: Optional[NegotiationCurrency] = None
    expires_at: Optional[str] = Field(default=None, max_length=32)


class ProjectCommentEntry(BaseModel):
    id: str = ""
    at: str = ""
    author: str = ""
    body: str = ""
    mentions: list[str] = Field(default_factory=list)


class ProjectThread(BaseModel):
    handle: str = Field("", description="Shown only to the person who linked it.")
    subject: str = Field("", description="Shown only to the person who linked it.")
    added_by: str = ""
    at: Optional[str] = None
    mine: bool = False
    external_url: Optional[str] = None
    external_label: Optional[str] = None


class ProjectMeasure(BaseModel):
    """Counted from the project's tasks in its system."""
    total: int = Field(0, description="Tasks not cancelled.")
    done: int = 0
    open: int = 0
    cancelled: int = 0
    unknown_state: int = Field(0, description="Tasks whose state the system gave no known value for.")
    progress_pct: Optional[int] = None
    overdue: int = 0
    oldest_overdue_days: Optional[int] = None
    gates_pending: int = 0
    gated_tasks: int = 0
    closed_7d: int = 0
    opened_7d: Optional[int] = Field(None, description="None where the system records no creation time.")
    recurring_series: int = Field(0, description="Repeating schedules, left out of every count above.")


class ProjectBlocker(BaseModel):
    kind: Literal["overdue", "gate"]
    count: int
    oldest_days: Optional[int] = None
    label: str


class ProjectItem(BaseModel):
    id: str
    title: str
    source: ProjectSource = "user"
    scope: ProjectScope = "cross_team"
    stage: ProjectStage = "active"
    priority: ProjectPriority = "normal"
    pool_status: ProjectPoolStatus = "claimed"
    owner: str = ""
    collaborators: list[str] = Field(default_factory=list)
    ball_in_court: str = ""
    ball_mine: bool = False
    passed_to_me: bool = Field(False, description="Passed to this reader and not yet taken up.")
    mine: bool = Field(False, description="On this reader's plate (owner, assignee, ball, or their own item).")
    waiting_on: str = ""
    progress_pct: Optional[int] = Field(None, ge=0, le=100, description="Done over all tasks; None: no measure.")
    measure: Optional[ProjectMeasure] = None
    measure_note: str = ""
    blockers: list[ProjectBlocker] = Field(default_factory=list)
    last_activity: Optional[str] = None
    open_url: Optional[str] = None
    open_label: str = ""
    health: Optional[str] = None
    value_usd: Optional[float] = None
    value_cad: Optional[float] = None
    due_date: Optional[str] = None
    linked_records: list[ProjectLinkedRecord] = Field(default_factory=list)
    threads: list[ProjectThread] = Field(default_factory=list)
    notes: str = ""
    workbench_notes: str = ""
    agent_lease: AgentLease = Field(default_factory=AgentLease)
    handoff_log: list[ProjectHandoffEntry] = Field(default_factory=list)
    negotiation: Optional[ProjectNegotiation] = None
    comments: list[ProjectCommentEntry] = Field(default_factory=list)
    updated_at: str = ""


class ProjectScopeCounts(BaseModel):
    all: int = 0
    company: int = 0
    cross_team: int = 0
    team_pool: int = 0
    personal: int = 0
    unclaimed_pool: int = 0


class ProjectLateIn(BaseModel):
    project: str
    count: int


class ProjectPersonLoad(BaseModel):
    name: str
    open: int = 0
    overdue: int = 0
    closed_7d: int = 0
    late_in: list[ProjectLateIn] = Field(default_factory=list, description="Where their past-due tasks are.")


class RecurringSeries(BaseModel):
    """One repeating schedule (the same title on different dates), not a count of late tasks."""
    title: str
    cadence: str = ""
    occurrences: int = 0
    last_done: Optional[str] = None
    next_due: Optional[str] = None
    behind: int = Field(0, description="Occurrences past due that nobody closed.")
    people: list[str] = Field(default_factory=list)
    open_url: Optional[str] = None


class ProjectRecurringSeries(RecurringSeries):
    project: str
    project_id: str


class ProjectOverdueAges(BaseModel):
    under_7d: int = 0
    d7_30: int = 0
    over_30d: int = 0


class ProjectRoadmapSummary(BaseModel):
    projects: int = 0
    active_projects: int = 0
    blocked: int = 0
    passed_to_me: int = 0
    with_agent_job: int = 0
    tasks_open: int = 0
    tasks_closed_7d: int = 0
    tasks_opened_7d: Optional[int] = None
    tasks_opened_7d_note: str = ""
    overdue_by_age: ProjectOverdueAges = Field(default_factory=ProjectOverdueAges)
    gates_pending: int = 0
    people: list[ProjectPersonLoad] = Field(default_factory=list)
    recurring: list[ProjectRecurringSeries] = Field(default_factory=list)


class ProjectSourcePart(BaseModel):
    source: Literal["mc", "planner"]
    status: Literal["ok", "failed", "off"]
    note: str = ""
    projects: int = 0
    tasks: int = 0
    unplaced_tasks: int = 0


class ProjectRoadmapResponse(BaseModel):
    items: list[ProjectItem] = Field(default_factory=list)
    counts: ProjectScopeCounts = Field(default_factory=ProjectScopeCounts)
    source_counts: dict[str, int] = Field(default_factory=dict)
    summary: ProjectRoadmapSummary = Field(default_factory=ProjectRoadmapSummary)
    parts: list[ProjectSourcePart] = Field(default_factory=list)
    as_of: str = ""


class ProjectTask(BaseModel):
    id: str
    title: str
    state: str
    open: bool
    assignee: Optional[str] = None
    due: Optional[str] = None
    overdue: bool = False
    completed_at: Optional[str] = None
    gates_pending: int = 0
    bucket: Optional[str] = None
    open_url: Optional[str] = None


class ProjectDetail(BaseModel):
    project: ProjectItem
    open_tasks: list[ProjectTask] = Field(default_factory=list)
    done_7d: list[ProjectTask] = Field(default_factory=list)
    recurring: list[RecurringSeries] = Field(default_factory=list)


class ProjectPerson(BaseModel):
    name: str
    email: str
    raci: Optional[str] = Field(None, description="Where the company's RACI matrix has them "
                                "doing (R) and deciding (A), by area, to pick who should own "
                                "shared work (operating.org_raci); none when it names them "
                                "nowhere.")


class ProjectPeople(BaseModel):
    people: list[ProjectPerson] = Field(default_factory=list)


class ProjectLedgerRow(BaseModel):
    project_id: str
    project_title: str
    source: ProjectSource
    status: LeaseStatus
    by: str = ""
    at: Optional[str] = None
    objective: str = ""
    progress: str = ""
    note: str = ""
    mine: bool = False
    inspect_url: Optional[str] = None


class ProjectLedger(BaseModel):
    jobs: list[ProjectLedgerRow] = Field(default_factory=list)


class ProjectCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=220)
    scope: ProjectScope = "cross_team"
    stage: ProjectStage = "active"
    priority: ProjectPriority = "normal"
    owner: Optional[str] = Field(default=None, max_length=120)
    collaborators: list[str] = Field(default_factory=list)
    waiting_on: str = Field(default="", max_length=180)
    value_usd: Optional[float] = Field(default=None, ge=0)
    value_cad: Optional[float] = Field(default=None, ge=0)
    due_date: Optional[str] = Field(default=None, max_length=32)
    linked_records: list[ProjectLinkedRecord] = Field(default_factory=list)
    notes: str = Field(default="", max_length=1200)
    negotiation: Optional[ProjectNegotiation] = None


class ProjectUpdateRequest(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=220)
    scope: Optional[ProjectScope] = None
    pool_status: Optional[ProjectPoolStatus] = None
    stage: Optional[ProjectStage] = None
    priority: Optional[ProjectPriority] = None
    owner: Optional[str] = Field(default=None, max_length=120)
    collaborators: Optional[list[str]] = None
    waiting_on: Optional[str] = Field(default=None, max_length=180)
    value_usd: Optional[float] = Field(default=None, ge=0)
    value_cad: Optional[float] = Field(default=None, ge=0)
    due_date: Optional[str] = Field(default=None, max_length=32)
    linked_records: Optional[list[ProjectLinkedRecord]] = None
    notes: Optional[str] = Field(default=None, max_length=1200)
    negotiation: Optional[ProjectNegotiation] = None


class ProjectClaimRequest(BaseModel):
    unclaim: bool = False
    note: str = Field(default="", max_length=400)


class ProjectCommentRequest(BaseModel):
    body: str = Field(..., min_length=1, max_length=800)
    mentions: list[str] = Field(default_factory=list)


class ProjectHandoffRequest(BaseModel):
    to_email: str = Field(..., min_length=3, max_length=200)
    note: str = Field(default="", max_length=400)


class ProjectThreadRequest(BaseModel):
    handle: str = Field(..., min_length=1, max_length=400)
    subject: str = Field(default="", max_length=240)
    unlink: bool = False


class ProjectLeaseRequest(BaseModel):
    objective: str = Field(default="", max_length=400)
    confirmed: bool = Field(False, description="The person confirmed: an Assist job runs the model at a cost.")


def _store_for(backend: Any) -> ProjectsRoadmapStore:
    existing = getattr(backend, "projects_store", None)
    if isinstance(existing, ProjectsRoadmapStore):
        return existing
    store = ProjectsRoadmapStore.for_state_dir(getattr(backend, "state_dir", None))
    try:
        setattr(backend, "projects_store", store)
    except Exception as exc:  # noqa: BLE001 - frozen/slotted test doubles keep the local store, said
        LOG.info("projects: store not kept on the backend (%s); this install's own store serves", type(exc).__name__)
    return store


def _enrich_project_links(backend: Any, who: Any, items: list[dict[str, Any]]) -> None:
    """Attach reader-scoped external source jump links (BC, Portal, Outlook, Teams, SharePoint,
    Mission Control, Planner) to linked records and linked email threads in one batch."""
    from .ask_evidence import fill_portal_ids, link_reader_for
    from .portal_ids import finder as portal_ids_finder
    from .source_links import resolve_external_links_batch

    asked: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        for rec in item.get("linked_records") or ():
            if not isinstance(rec, dict):
                continue
            handle = str(rec.get("handle") or "").strip()
            if handle and handle not in seen:
                seen.add(handle)
                lbl = str(rec.get("label") or "").strip()
                num = str(rec.get("number") or "").strip() or (lbl if lbl and " " not in lbl else None)
                asked.append({
                    "handle": handle,
                    "record_type": str(rec.get("object_type") or "").strip() or None,
                    "number": num,
                    "_fields": {},
                })
        for th in item.get("threads") or ():
            if not isinstance(th, dict):
                continue
            handle = str(th.get("handle") or "").strip()
            if handle and handle not in seen:
                seen.add(handle)
                asked.append({"handle": handle, "record_type": None, "number": None, "_fields": {}})
    if not asked:
        return
    try:
        fill_portal_ids(asked, portal_ids_finder(backend))
        links = resolve_external_links_batch(
            [
                {
                    "handle": a["handle"],
                    "fields": a["_fields"],
                    "record_type": a["record_type"],
                    "number": a["number"],
                }
                for a in asked
            ],
            state_dir=getattr(backend, "state_dir", None),
            reader=link_reader_for(backend, who) if who is not None else None,
        )
    except Exception:  # noqa: BLE001 - fail closed: project items still serve without external links
        LOG.warning("projects: external source link enrichment failed", exc_info=True)
        return
    if not links:
        return
    for item in items:
        if not isinstance(item, dict):
            continue
        for rec in item.get("linked_records") or ():
            if isinstance(rec, dict):
                ext = links.get(str(rec.get("handle") or "").strip())
                if ext and ext[0]:
                    rec["external_url"], rec["external_label"] = ext[0], ext[1]
        for th in item.get("threads") or ():
            if isinstance(th, dict):
                ext = links.get(str(th.get("handle") or "").strip())
                if ext and ext[0]:
                    th["external_url"], th["external_label"] = ext[0], ext[1]


def install(app: Any, backend: Any, reader: Callable[..., Reader]) -> None:
    """Mount the ``/projects`` routes on ``app``."""

    store = _store_for(backend)

    def _s() -> ProjectsRoadmapStore:
        override = getattr(backend, "projects_store", None)
        return override if isinstance(override, ProjectsRoadmapStore) else store

    def _run(fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except KeyError:
            raise UserFacing(*_NOT_FOUND) from None
        except ValueError as exc:
            code = str(exc)
            raise UserFacing("invalid_request", _WHY.get(code, f"Invalid project request: {code}"), 422) from None

    def _item(who: Reader, raw: dict[str, Any]) -> ProjectItem:
        _enrich_project_links(backend, who, [raw])
        return ProjectItem(**raw)

    @app.get("/api/projects", response_model=ProjectRoadmapResponse, tags=["projects"],
             responses={401: {"model": m.ErrorResponse}})
    def projects_list(
        scope: ProjectScopeFilter = Query("all"),
        stage: Optional[ProjectStage] = Query(None),
        source: Optional[ProjectSource] = Query(None),
        q: Optional[str] = Query(None, max_length=200),
        who: Reader = Depends(reader),
    ) -> ProjectRoadmapResponse:
        """Every project the reader's door returns: MC projects, Planner plans, Workbench items."""
        listed = _s().list_projects(backend, who, scope=scope, stage=stage, source=source, q=q)
        _enrich_project_links(backend, who, list(listed.get("items") or ()))
        return ProjectRoadmapResponse(**listed)

    @app.get("/api/projects/people", response_model=ProjectPeople, tags=["projects"],
             responses={401: {"model": m.ErrorResponse}})
    def projects_people(who: Reader = Depends(reader)) -> ProjectPeople:
        """The staff directory, to pass a project to one person, each with where the
        company's RACI matrix has them doing and deciding (``who_tool.person_summary``)."""
        from . import who_tool
        people = _s().people(backend, who)
        held = who_tool.person_summary(backend, [p.get("person_id") for p in people])
        return ProjectPeople(people=[ProjectPerson(name=p["name"], email=p["email"],
                                                   raci=held.get(p.get("person_id") or ""))
                                     for p in people])

    @app.get("/api/projects/ledger", response_model=ProjectLedger, tags=["projects"],
             responses={401: {"model": m.ErrorResponse}})
    def projects_ledger(who: Reader = Depends(reader)) -> ProjectLedger:
        """Agent work: every Assist job handed a project you can see, with its real status."""
        return ProjectLedger(jobs=[ProjectLedgerRow(**r) for r in _s().ledger(backend, who)])

    @app.get("/api/projects/{project_id}", response_model=ProjectDetail, tags=["projects"], responses=_ERR)
    def projects_detail(project_id: str = PathParam(..., min_length=1, max_length=120),
                        who: Reader = Depends(reader)) -> ProjectDetail:
        """One project with every open task (overdue first) and the tasks done in the last 7 days."""
        detail = _run(lambda: _s().detail(backend, who, project_id))
        if isinstance(detail.get("project"), dict):
            _enrich_project_links(backend, who, [detail["project"]])
        return ProjectDetail(**detail)

    @app.post("/api/projects", response_model=ProjectItem, tags=["projects"], responses=_ERR)
    def projects_create(body: ProjectCreateRequest, who: Reader = Depends(reader)) -> ProjectItem:
        """A Workbench item of your own (it has no progress measure: nothing counts its work)."""
        return _item(who, _run(lambda: _s().create_project(backend, who, body.model_dump())))

    @app.patch("/api/projects/{project_id}", response_model=ProjectItem, tags=["projects"], responses=_ERR)
    def projects_update(body: ProjectUpdateRequest, project_id: str = PathParam(..., min_length=1, max_length=120),
                        who: Reader = Depends(reader)) -> ProjectItem:
        """Edit a Workbench item, or the Workbench notes on a system's project."""
        patch = body.model_dump(exclude_unset=True)
        return _item(who, _run(lambda: _s().update_project(backend, who, project_id, patch)))

    @app.post("/api/projects/{project_id}/handoff", response_model=ProjectItem, tags=["projects"], responses=_ERR)
    def projects_handoff(body: ProjectHandoffRequest, project_id: str = PathParam(..., min_length=1, max_length=120),
                         who: Reader = Depends(reader)) -> ProjectItem:
        """Pass the ball to one person; it is on their plate and in their Needs-you until they take it up."""
        return _item(who, _run(lambda: _s().handoff_project(backend, who, project_id, to_email=body.to_email,
                                                            note=body.note)))

    @app.post("/api/projects/{project_id}/take-up", response_model=ProjectItem, tags=["projects"], responses=_ERR)
    def projects_take_up(project_id: str = PathParam(..., min_length=1, max_length=120),
                         who: Reader = Depends(reader)) -> ProjectItem:
        """Say you have the ball someone passed you."""
        return _item(who, _run(lambda: _s().take_up(backend, who, project_id)))

    @app.post("/api/projects/{project_id}/claim", response_model=ProjectItem, tags=["projects"], responses=_ERR)
    def projects_claim(body: ProjectClaimRequest, project_id: str = PathParam(..., min_length=1, max_length=120),
                       who: Reader = Depends(reader)) -> ProjectItem:
        """Take the ball yourself, or release it to the shared pool."""
        return _item(who, _run(lambda: _s().claim_project(backend, who, project_id, unclaim=body.unclaim,
                                                          note=body.note)))

    @app.post("/api/projects/{project_id}/comments", response_model=ProjectItem, tags=["projects"], responses=_ERR)
    def projects_comment(body: ProjectCommentRequest, project_id: str = PathParam(..., min_length=1, max_length=120),
                         who: Reader = Depends(reader)) -> ProjectItem:
        """Post a comment on a project."""
        return _item(who, _run(lambda: _s().add_comment(backend, who, project_id, body=body.body,
                                                        mentions=body.mentions)))

    @app.post("/api/projects/{project_id}/threads", response_model=ProjectItem, tags=["projects"], responses=_ERR)
    def projects_thread(body: ProjectThreadRequest, project_id: str = PathParam(..., min_length=1, max_length=120),
                        who: Reader = Depends(reader)) -> ProjectItem:
        """Link an email you opened to a project (or unlink one you linked)."""
        return _item(who, _run(lambda: _s().link_thread(backend, who, project_id, handle=body.handle,
                                                        subject=body.subject, unlink=body.unlink)))

    @app.post("/api/projects/{project_id}/lease-agent", response_model=ProjectItem, tags=["projects"], responses=_ERR)
    def projects_lease_agent(body: ProjectLeaseRequest, project_id: str = PathParam(..., min_length=1, max_length=120),
                             who: Reader = Depends(reader)) -> ProjectItem:
        """Hand the project to Assist as one job planned from its own context; its status is read
        back from the job log on every list."""
        if not body.confirmed:
            raise UserFacing("confirm_required", "Handing a project to Assist runs the model at a cost. "
                             "Confirm to start it.", 428)
        from .assist_jobs import request_job
        return _item(who, _run(lambda: _s().lease_to_agent(
            backend, who, project_id, objective=body.objective,
            request_job=lambda text, options: request_job(backend, who, text, options))))
