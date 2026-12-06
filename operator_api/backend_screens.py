"""The workspace backend's screens, briefing, record pages and feedback."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
import datetime as dt
from datetime import date
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from operating.file_modes import keep_shared

from . import errors, models as m
from .errors import RecordNotFound, source_refused
from .autopilot_api import AutopilotMixin
from .autopilot_area import AutopilotAreaMixin
from types import SimpleNamespace

from .briefs import BriefsMixin
from .team_view import TeamViewMixin
from .auth import Reader
from .test_records import hidden_words
from .serving import (
    _iso_now, access_label, HOST_READ_SCHEMES, LATE_LIST_LIMIT, object_url, READ_TIMEOUT_SECONDS,
    SAME_NAME_ROWS, WARM_LATE_PAGES
)

# the slow sections of a late purchase order's page read ahead after its trail, in page order
LATE_SECTIONS_AHEAD = ("late", "people", "landed_cost")
WARM_OPEN_PAGES = 12   # open orders beyond the late ones whose slow sections are read ahead
from .answers import (LATE_RULE, aged_to_today, attention_items, late_rule_behind, normalize,
                      without_tests)
from .suggest import projection_suggest, sublabel_tell
from .briefing_view import alert_playbook_of
from .page_parts import source_payload, source_records, source_view

from .backend_common import HOME_EXAMPLES, STYLE_ANSWER_MARGIN


SIDEBAR_SUPPLIERS = 8   # the sidebar names the suppliers with the most late POs, then "N more"



def _dating_or_none(future: Any) -> Any:
    """The late list's coverage (``page_sql.po_dating``), or None when it could not be read:
    the list itself stands (it is read on its own), the page then says no coverage and the
    nightly numbers check reports the coverage unreadable; the failure is logged."""
    if future is None:
        return None
    from . import page_sql
    try:
        return future.result()
    except page_sql.PageDoorUnavailable as exc:
        logging.getLogger(__name__).warning("late list coverage not read: %s", exc)
        return None


_PERSON_ID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def people_named(conn: Any, schema: str, fields: Mapping[str, Any]) -> dict[str, Any]:
    """A record's fields with every directory person id named: a value (or a JSON list's
    item) that is the id of a person in the staff directory (``staff.person_id``, the Entra
    object id Planner and SharePoint write in ``created_by``, ``completed_by``,
    ``assignees``) becomes that person's name, read through the reader's own view of the
    directory. An id the directory does not hold, or the reader may not see, stays as it is
    (the page shows no bare id). One read for the whole record; a failed read is logged and
    leaves the ids."""
    out = dict(fields)
    lists: dict[str, list[Any]] = {}
    ids: set[str] = set()
    for key, value in out.items():
        if isinstance(value, str) and _PERSON_ID.match(value.strip()):
            ids.add(value.strip().lower())
        elif isinstance(value, str) and value.lstrip().startswith("["):
            try:
                items = json.loads(value)
            except ValueError:
                continue
            if isinstance(items, list) and items and all(
                    isinstance(x, str) and _PERSON_ID.match(x.strip()) for x in items):
                lists[key] = items
                ids.update(x.strip().lower() for x in items)
    if not ids:
        return out
    from contextlib import nullcontext
    tx_fn = getattr(conn, "transaction", None)
    try:
        with (tx_fn() if callable(tx_fn) else nullcontext()):
            got = conn.execute(
                f"SELECT lower(person_id), name FROM {schema}.staff "
                "WHERE lower(person_id) = ANY(%(ids)s) AND name IS NOT NULL",
                {"ids": sorted(ids)}).fetchall()
    except Exception as exc:  # noqa: BLE001 - said; the ids stay and the page hides them
        logging.getLogger(__name__).warning(
            "record source: person names not read (%s: %s)", type(exc).__name__, exc)
        return out
    names = {str(pid): str(name) for pid, name in got if name and str(name).strip()}
    for key, value in list(out.items()):
        if isinstance(value, str) and value.strip().lower() in names:
            out[key] = names[value.strip().lower()]
    for key, items in lists.items():
        out[key] = json.dumps([names.get(x.strip().lower(), x) for x in items])
    return out


def calendar_when(start: Any, end: Any, all_day: Any) -> dict[str, Any]:
    """When an event is, as its page says it: a timed event's start and end instants; an
    all-day event's days (``start_date``, ``end_date``: the last day it covers, inclusive,
    ``all_day``), never instants, which a reader's zone would shift into the evening before
    (12-05 walk: "31 Oct 8:00 PM -> 1 Nov 8:00 PM ET" for an all-day 1 Nov). Graph keeps an
    all-day event at midnight to midnight of its days in UTC (the capture's zone), so its days
    are the UTC dates of its start and of the moment before its end."""
    def iso(v: Any) -> Any:
        return v.isoformat() if hasattr(v, "isoformat") else v
    if all_day is True and isinstance(start, dt.datetime):
        first = start.astimezone(dt.timezone.utc).date()
        last = first
        if isinstance(end, dt.datetime):
            last = max(first, (end.astimezone(dt.timezone.utc) - dt.timedelta(microseconds=1)).date())
        return {"all_day": True, "start_date": first.isoformat(), "end_date": last.isoformat()}
    return {"start_at": iso(start), "end_at": iso(end)}

class _Unread(errors.UserFacing):
    """A list read that could not be read (``DocList.error``): answered as is, never kept
    as a last good page (a ``UserFacing`` refusal ``_serving`` passes through)."""

    def __init__(self, page: m.DocList) -> None:
        super().__init__("list_unread", getattr(page, "error", None) or "", 200)
        self.page = page


def weekly_key(week: Optional[date], today: Optional[date] = None) -> str:
    """The Monday of the week a weekly review is of, as its kept copy is keyed: the page asks
    for last week's Monday by date and the warm-up for "last week" (no date), one review. A day
    inside a week is that week's. (Keyed apart they were never one copy: every visit read the
    review cold, 46 s p50 over 6 h.)"""
    from datetime import timedelta
    from operating import briefs as br
    today = today or date.today()
    return (br.week_of(week) if week else br.week_of(today) - timedelta(days=7)).isoformat()


class ScreensMixin:
    """Screens, briefing, record pages and feedback."""

    def my_work(self, reader: Reader) -> m.MyWork:
        return self._serving(reader, ("my_work",), lambda: AutopilotMixin.my_work(
            self, reader), self._screen_inputs(files=(self._grants_file,), autopilot=True))

    def autopilot_area(self, reader: Reader) -> m.AutopilotArea:
        return self._serving(reader, ("autopilot",), lambda: AutopilotAreaMixin.autopilot_area(
            self, reader), self._screen_inputs(files=(self._grants_file,), autopilot=True))

    def autopilot_prepared_list(self, reader: Reader) -> m.AutopilotDrafts:
        """Home's prepared-for-you list, kept per reader like the autopilot area (its
        queue's and write state's files and settings are its inputs: a decision, a hand-off
        or a "never" is read now) and read ahead (``SCREENS_AHEAD``): read cold it held
        Home's first load 32 s after a restart (11-22, warm 2.5 s)."""
        return self._serving(reader, ("autopilot_drafts",), lambda: AutopilotAreaMixin.
                             autopilot_prepared_list(self, reader),
                             self._screen_inputs(files=(self._grants_file,), autopilot=True))

    def _assist_heartbeat_stamp(self) -> Any:
        from . import assist_routes
        pool = assist_routes._pool(self)
        if pool is None:
            return "not_connected"
        try:
            with pool.connection() as pg:
                row = pg.execute("SELECT last_cycle_at FROM assist.matters_heartbeat").fetchone()
            return row[0].isoformat() if row and row[0] is not None else "never"
        except Exception as exc:  # noqa: BLE001 - the read itself says failed
            return f"unknown:{type(exc).__name__}"

    def assist_drafts(self, reader: Reader, *, all_ages: bool = False,
                      scope: Optional[str] = None) -> m.AutopilotDrafts:
        """Assist's unified drafts & matters queue (``GET /api/autopilot/drafts``), kept per
        reader as a main screen: served immediately from the last-good cache and refreshed in
        the background when the Assist cycle, autopilot queue/decisions, or in-process matter
        writes move."""
        from . import assist_routes
        scope_key = "all" if str(scope or "").strip().lower() == "all" else "mine"

        def stamp() -> Any:
            return (self._assist_heartbeat_stamp(), getattr(self, "_assist_drafts_ver", 0))

        return self._serving(
            reader,
            ("assist_drafts", bool(all_ages), scope_key),
            lambda: assist_routes.matters_list(self, reader, all_ages=all_ages, scope=scope),
            self._screen_inputs(files=(self._grants_file,), extra=stamp, autopilot=True),
        )

    def workload(self, reader: Reader) -> m.Workload:
        return self._serving(reader, ("workload",), lambda: BriefsMixin.workload(
            self, reader), self._screen_inputs(files=(self._grants_file,)))

    def approvals_queue(self, reader: Reader) -> m.ApprovalsQueue:
        return self._serving(reader, ("approvals",), lambda: BriefsMixin.approvals_queue(
            self, reader), self._screen_inputs(), reading=lambda: m.ApprovalsQueue(
                as_of=_iso_now(), total=0, sent=0, writes=0, reading=True))

    def reply_triage(self, reader: Reader) -> m.ReplyTriage:
        return self._serving(reader, ("replies",), lambda: BriefsMixin.reply_triage(
            self, reader), self._screen_inputs(), reading=lambda: m.ReplyTriage(
                as_of=_iso_now(), total=0, sent=0, writes=0, reading=True))

    def team_view(self, reader: Reader) -> m.TeamView:
        # Team dashboard pairs /api/team with /api/insights/planner_open: start warming
        # planner_open at urgent priority right away so it does not cold-miss with 425.
        if callable(getattr(self, "_insight_keeper", None)):
            try:
                from .insights import BUILTIN_REF
                keeper = self._insight_keeper()
                try:
                    keeper.ahead(reader, [BUILTIN_REF + "planner_open"], urgent=True)
                except TypeError:
                    keeper.ahead(reader, [BUILTIN_REF + "planner_open"])
            except Exception as exc:  # noqa: BLE001 - warming is best-effort, logged
                import logging
                logging.getLogger("operator_api.warm").debug("planner_open warm skipped: %s", type(exc).__name__)
        # who it names is part of the access state (``_screen_access``), the activity
        # snapshot and the gap inbox's open rows its inputs
        return self._serving(reader, ("team",), lambda: TeamViewMixin.team_view(
            self, reader), self._screen_inputs(files=(self._team_file,)))

    def team_person(self, reader: Reader, key: str) -> m.TeamPersonDetail:
        """A person's drill-down, kept per reader and person as the Team list is (it was read
        again on every click: 0.5-1.4 s alone, 20-35 s when thirty were asked at once, each
        one a whole-inbox read on the old engine). The Team screen's access state decides
        it (``_screen_access``: the name ``team``), the activity snapshot and the gap
        inbox's open rows are its inputs. A key the reader may not open is a 404, never kept."""
        def read() -> m.TeamPersonDetail:
            got = TeamViewMixin.team_person(self, reader, key)
            if got.items_unread:
                raise _Unread(got)     # a panel without its open items is answered, never kept
            return got
        try:
            return self._serving(reader, ("team", "person", key), read,
                                 self._screen_inputs(files=(self._team_file,)))
        except _Unread as unread:
            return unread.page

    def answer_bank(self, reader: Reader, question: Optional[str] = None) -> m.DocList:
        """The Templates page's answer bank (``BriefsMixin.answer_bank``: a whole-company
        document read) served as the other screens are: per reader and question, kept and
        re-checked, ``reading`` while a first read goes on. A list that could not be read
        is answered as before and never kept; one whose documents are still being read
        for the company is answered ``reading`` (the app asks again), never kept.

        While that company read goes on (the read this same reader and question last got
        "still reading" from, ``Memo.running``) and no page is kept for them, the app's poll
        is answered ``reading`` from that status alone: no read job, nothing of the
        reader's data. The first poll after it ends reads (and gates) as before."""
        from operating.business_documents import MEMO
        from .record_documents import STILL_READING
        asked = (question or "").strip()[:700] or None
        key = (reader.key, reader.mode, ("answer_bank", asked))
        polls = self.__dict__.setdefault("_answer_bank_reading", {})
        with self._lock:
            token = polls.get(key)
        if token is not None and self._held_good(key) is None and MEMO.running(token):
            return m.DocList(view="answer_bank", title="Answers any customer may get",
                             complete=False, reading=True)
        if token is not None:
            with self._lock:
                polls.pop(key, None)

        def read() -> m.DocList:
            got = BriefsMixin.answer_bank(self, reader, asked)
            if got.error == STILL_READING:
                if got._reading_token:
                    with self._lock:
                        while len(polls) >= 256:
                            polls.pop(next(iter(polls)))
                        polls[key] = got._reading_token
                return got.model_copy(update={"reading": True})
            if got.error is not None:
                raise _Unread(got)
            return got

        try:
            return self._serving(reader, ("answer_bank", asked), read, self._screen_inputs(),
                                 reading=lambda: m.DocList(
                                     view="answer_bank", title="Answers any customer may get",
                                     complete=False, reading=True))
        except _Unread as unread:
            return unread.page

    def upcoming_meetings(self, reader: Reader) -> m.UpcomingMeetings:
        from .briefs import _follow_up_stamp
        return self._serving(reader, ("meetings",), lambda: BriefsMixin.upcoming_meetings(
            self, reader), self._screen_inputs(extra=lambda: _follow_up_stamp(self.state_dir)),
            reading=lambda: m.UpcomingMeetings(meetings=[], reading=True))

    def my_action_items(self, reader: Reader, person: Optional[str]) -> m.MyActionItems:
        from .briefs import _follow_up_stamp
        return self._serving(reader, ("action_items", person),
                             lambda: BriefsMixin.my_action_items(self, reader, person),
                             self._screen_inputs(
                                 extra=lambda: _follow_up_stamp(self.state_dir)))

    def weekly_review(self, reader: Reader, week: Optional[date], *,
                      ahead: bool = False) -> m.Brief:
        from .briefs import LATE_ROWS, WEEKLY_FILE, late_from_home
        from . import weekly_cache
        got = self._serving(reader, ("weekly", weekly_key(week)),
                            lambda: BriefsMixin.weekly_review(self, reader, week, ahead=ahead),
                            self._screen_inputs(files=(
                                self.data_dir / WEEKLY_FILE if self.data_dir else None,)),
                            reading=lambda: BriefsMixin.weekly_reading(self, reader, week))
        if not getattr(got, "reading", False):
            weekly_cache.clear_began(self, reader.key, week)
            if callable(getattr(self, "late_list", None)):
                # Always reconcile the "Late purchase orders (open now)" section against the
                # reader's live late list even when `_serving` returned a cached weekly review
                # from an earlier day so `days late` matches Home, /late, /records, and /po/*.
                return late_from_home(got, lambda: self.late_list(reader, limit=LATE_ROWS))
        return got

    def _warm_home_list_tiles(self, reader: Reader) -> None:
        """Home pairs /api/home/needs with /api/insights/receivables_to_chase and
        /api/insights/customers_waiting: warm them at urgent priority right away so Home
        does not cold-miss with 425 console errors."""
        if not callable(getattr(self, "_insight_keeper", None)):
            return
        try:
            from .insights import BUILTIN_REF
            keeper = self._insight_keeper()
            refs = [BUILTIN_REF + "receivables_to_chase", BUILTIN_REF + "customers_waiting"]
            try:
                keeper.ahead(reader, refs, urgent=True)
            except TypeError:
                keeper.ahead(reader, refs)
        except Exception as exc:  # noqa: BLE001 - warming is best-effort, logged
            import logging
            logging.getLogger("operator_api.warm").debug("home list tiles warm skipped: %s", type(exc).__name__)

    def home_needs(self, reader: Reader, feedback_store: Any = None) -> m.HomeNeeds:
        """Home's unified Needs-you payload (``operator_api.home_needs``), kept per reader as a
        main screen: served immediately from the last-good cache and refreshed in the background
        when the hour, alerts, Assist cycle, autopilot state, feedback store, or gap list moves."""
        self._warm_home_list_tiles(reader)
        from operating import gap_list
        from . import home_needs
        feedback_store = feedback_store or getattr(self, "feedback_store", None)

        item_state_path = home_needs.item_state_store(self).path
        item_state_wal = Path(str(item_state_path) + "-wal") if item_state_path is not None else None
        files = tuple(
            p for p in (
                getattr(feedback_store, "directory", None),
                gap_list.path(),
                item_state_path,
                item_state_wal,
            )
            if p
        )
        def _read_home_needs() -> m.HomeNeeds:
            got = home_needs.build(self, reader, feedback_store)
            # Never persist a transient Open-work disconnect as a reader's "last good page"
            # when Postgres is configured on this backend.
            if getattr(self, "pg_dsn", None) and got.total == 0:
                work_part = next((p for p in (got.parts or ()) if p.source == "work"), None)
                if work_part is not None and work_part.status == "failed":
                    raise _Unread(got)
            return got

        try:
            return self._serving(
                reader,
                ("home_needs",),
                _read_home_needs,
                self._screen_inputs(
                    files=files,
                    extra=self._assist_heartbeat_stamp,
                    autopilot=True,
                    alerts=True,
                ),
                reading=home_needs.reading,
            )
        except _Unread as unread:
            return unread.page

    def home(self, reader: Reader) -> m.Home:
        from . import page_sql
        # read ahead for the reader on every Home visit off the request thread so /api/home
        # never stalls synchronously on warm-up or Ask session prep
        self._dispatch_sidebar_warm(reader)
        self._warm_home_list_tiles(reader)
        if page_sql.alerts_on():
            return self._home_alerts(reader)
        if page_sql.on("purchase_order"):
            return self._home_door(reader)
        return self._home_served(reader)

    def _home_door(self, reader: Reader) -> m.Home:
        """Home's late purchase orders through the read door (``page_sql``, switch
        ``PLX_PAGES_DOOR``): the count and the longest late of them, read as the reader
        in one transaction. At-risk items wait for the alerts table (none listed here).
        A failed read says unavailable, never "no late POs"."""
        from . import page_sql
        with self._lock:
            recent = list(self._recent.get(reader.key, []))
        try:
            total, late, as_of = page_sql.late_pos(self, reader, limit=LATE_LIST_LIMIT)
            attention = m.NeedsAttention(status="read", late_pos=late, late_total=total,
                                         as_of=as_of)
        except page_sql.PageDoorUnavailable:
            attention = m.NeedsAttention(status="unavailable")
        return m.Home(greeting_name=reader.display_name.split(" ")[0],
                      examples=list(HOME_EXAMPLES), needs_attention=attention,
                      recent_questions=recent, freshness=self.freshness())

    def _home_alerts(self, reader: Reader) -> m.Home:
        """Home from the SQL alerts (``page_sql``, switch ``PLX_ALERTS_SQL``): the po_late
        alerts as the late POs (count and the longest late), the other on-by-default
        My work types as at risk, all read as the reader through the door. A failed read
        says unavailable, never "nothing needs attention".
        Kept per reader as a screen is (``_serving``, as the sidebar: served at once after
        a restart while the reader's access and the screen's inputs are the same, read again
        behind it): the door's Home read took 2.3 s on every visit, Home's and Ask's."""
        from . import page_sql
        from .errors import UserFacing
        with self._lock:
            recent = list(self._recent.get(reader.key, []))
        try:
            got = self._serving(reader, ("home", "alerts"),
                                lambda: self._home_alerts_read(reader),
                                self._screen_inputs(alerts=True),
                                reading=lambda: self._home_reading(reader))
        except (page_sql.PageDoorUnavailable, UserFacing, TimeoutError):
            # unreadable, or the late POs' check not current (``alerts_stale``), and nothing
            # kept: never "none late" from old or missing numbers
            got = m.Home(greeting_name=reader.display_name.split(" ")[0],
                         examples=list(HOME_EXAMPLES),
                         needs_attention=m.NeedsAttention(status="unavailable"),
                         recent_questions=recent, freshness=self.freshness())
        # a kept page that is being served stale keeps the data stamp it was read with:
        # never old numbers under a fresh "as of"
        return got.model_copy(update={"recent_questions": recent,
                                      "freshness": got.freshness if got.stale_since
                                      else self.freshness()})

    def _home_alerts_read(self, reader: Reader) -> m.Home:
        """``_home_alerts``' read through the door (raises when unreadable: never kept)."""
        from . import page_sql
        total, late, as_of, risk, stale, risk_total, stale_total = page_sql.alert_home(
            self, reader, limit=LATE_LIST_LIMIT)
        # a home type whose check is not current: left out, said (refreshing, since)
        attention = m.NeedsAttention(status="read", late_pos=late, at_risk=risk,
                                     late_total=total, stale_total=stale_total, as_of=as_of, refreshing=bool(stale),
                                     at_risk_total=risk_total, checked_on=page_sql._oldest(stale))
        return m.Home(greeting_name=reader.display_name.split(" ")[0],
                      examples=list(HOME_EXAMPLES), needs_attention=attention,
                      recent_questions=[], freshness=self.freshness())

    def _home_served(self, reader: Reader) -> m.Home:
        """Home through ``_serving`` with no read ahead started (the warm-up's own read)."""
        from . import page_sql
        if page_sql.alerts_on():
            return self._home_alerts(reader)   # the screen ``home`` serves under the alerts
        return self._serving(reader, ("home",), lambda: self._home(reader),
                             reading=lambda: self._home_reading(reader))

    def _home_reading(self, reader: Reader) -> m.Home:
        """Home while its first read goes on: the reader's own name, the examples and
        the questions they asked; no list, no count and no source (``reading``)."""
        with self._lock:
            recent = list(self._recent.get(reader.key, []))
        return m.Home(greeting_name=reader.display_name.split(" ")[0],
                      examples=list(HOME_EXAMPLES),
                      needs_attention=m.NeedsAttention(status="unavailable"),
                      recent_questions=recent, freshness=m.Freshness(), reading=True)

    def _home(self, reader: Reader) -> m.Home:
        inbox, labels, suppliers = without_tests(*self.reads.run(
            reader, self._attention_cached, timeout=READ_TIMEOUT_SECONDS),
            named=self.test_named())
        inbox = aged_to_today(inbox, self.today() if self.today else None)
        late, risk = attention_items(inbox, labels, suppliers=suppliers)
        status = inbox.get("status")
        with self._lock:
            recent = list(self._recent.get(reader.key, []))
        # Home's late line rests on the late-PO rule alone: re-running when that rule's
        # findings are of older data or code, as of that rule's own last run (another
        # rule re-running, or one no longer run, never holds it: 11-17 Home said
        # "Rechecking" for days, dated by a removed rule's last run)
        late_behind, _unknown = late_rule_behind(inbox)
        ran = (inbox.get("detector_run_at") or {}).get(LATE_RULE) \
            if isinstance(inbox.get("detector_run_at"), Mapping) else None
        checked = ran if isinstance(ran, str) else inbox.get("checked_on")
        return m.Home(
            greeting_name=reader.display_name.split(" ")[0],
            examples=list(HOME_EXAMPLES),
            needs_attention=m.NeedsAttention(
                status="read" if status == "read" else "not_configured"
                if status in ("not_configured", "not_scheduled") else "unavailable",
                late_pos=late, at_risk=risk, hidden=None,   # the inbox counts no hidden gap
                late_total=max(len(late), int(inbox.get("late_total") or 0))
                if status == "read" else None,
                test_records_hidden=hidden_words(int(inbox.get("tests_hidden") or 0)),
                as_of=inbox.get("run_at") if isinstance(inbox.get("run_at"), str) else None,
                refreshing=late_behind,
                checked_on=checked if late_behind and isinstance(checked, str) else None),
            recent_questions=recent, freshness=self.freshness(inbox))

    def data_health(self, reader: Reader, check: Optional[str] = None) -> m.DataHealth:
        """Admin, Data health (``operator_api.data_health``). No ``check``: every check's
        open count, read with no per-finding decision (the page's first read, well under a
        second). ``check``: that check's findings this reader may see and the count hidden
        from them (the trimmed read, kept per reader and check as Home and the late list are)."""
        from . import data_health

        def read() -> m.DataHealth:
            job = data_health.summary if check is None else (lambda v: data_health.page(v, check))
            return self.reads.run(reader, job, timeout=READ_TIMEOUT_SECONDS)
        # kept per reader (``_serving``): the last good page is served at once, marked stale,
        # while the business views refresh holds the read up (live 11-21: 60 s then 503)
        return self._serving(reader, ("data_health", check or "counts"), read,
                             self._screen_inputs(alerts=True),
                             reading=lambda: m.DataHealth(status="unread"))

    def data_health_all(self, reader: Reader) -> m.DataHealth:
        """Every on check's findings (the spreadsheet): skips checks with 0 open findings
        and reads all remaining checks in one cached single-pass trimmed read."""
        from . import data_health
        first = self.data_health(reader)
        if first.status != "read":
            return first
        needed = [c.type for c in first.checks if c.on and c.open != 0]
        if not needed:
            checks = [
                c if not c.on else c.model_copy(update={"read": True, "count": 0, "hidden": 0,
                                                        "items": [], "more": 0})
                for c in first.checks
            ]
            return first.model_copy(update={"checks": checks})
        if len(needed) == 1:
            got = self.data_health(reader, needed[0])
            if got.status != "read":
                return got
            by_type = {c.type: c for c in got.checks}
        else:
            def read_all() -> m.DataHealth:
                return self.reads.run(reader, lambda v: data_health.page(v, checks=needed),
                                      timeout=READ_TIMEOUT_SECONDS)
            got = self._serving(reader, ("data_health", "all"), read_all,
                                self._screen_inputs(alerts=True),
                                reading=lambda: m.DataHealth(status="unread"))
            if got.status != "read":
                return got
            by_type = {c.type: c for c in got.checks}
        checks = []
        for c in first.checks:
            if not c.on:
                checks.append(c)
            elif c.open == 0:
                checks.append(c.model_copy(update={"read": True, "count": 0, "hidden": 0,
                                                   "items": [], "more": 0}))
            elif c.type in by_type:
                checks.append(by_type[c.type])
        return first.model_copy(update={"checks": checks})

    def late_list(self, reader: Reader, *, offset: int = 0, limit: int = 25,
                  stale: bool = False) -> m.LateList:
        from concurrent.futures import ThreadPoolExecutor
        import contextvars
        from . import page_sql
        explicit_door = page_sql.alerts_on() or page_sql.on("purchase_order")
        implicit_pg_door = (
            not explicit_door
            and not os.environ.get(page_sql.SWITCH, "").strip()
            and getattr(self, "doors", None) is not None
            and bool(getattr(self, "pg_dsn", None))
        )
        if explicit_door or implicit_pg_door:
            # the read door (``page_sql``): count and page in one transaction (the po_late
            # alerts under PLX_ALERTS_SQL); a failed read is an error, never an empty list
            pos = page_sql.alert_late_pos if page_sql.alerts_on() else page_sql.late_pos
            # Canonicalize small first-page reads (e.g. Home's limit=8) onto the shared (0, 25)
            # cached screen so Home, LateView, and warm-up hit one cache entry instead of cold-querying.
            cache_limit = 25 if offset == 0 and limit <= 25 else limit

            def read_door() -> m.LateList:
                try:
                    if stale:
                        total, items, as_of = pos(self, reader, offset=offset, limit=cache_limit, stale=True)
                        other = dating = None
                    else:
                        # Prime shared po_closing params once before parallel page + stale-count queries.
                        from . import po_closing
                        try:
                            po_closing.params(self, reader)
                        except page_sql.PageDoorUnavailable:
                            pass
                        # Run main page query and stale-group count in parallel instead of sequentially.
                        with ThreadPoolExecutor(max_workers=3) as pool:
                            f_main = pool.submit(contextvars.copy_context().run, pos, self, reader, offset=offset, limit=cache_limit)
                            f_other = pool.submit(contextvars.copy_context().run, pos, self, reader, offset=0, limit=1, stale=True)
                            # what the count can judge, on the first page (Home reads it)
                            f_dating = pool.submit(contextvars.copy_context().run, page_sql.po_dating,
                                                   self, reader) if offset == 0 else None
                            total, items, as_of = f_main.result()
                            other = f_other.result()[0]
                            dating = _dating_or_none(f_dating)
                except page_sql.PageDoorUnavailable:
                    if implicit_pg_door:
                        return m.LateList(total=0, offset=offset, next_offset=offset) if stale else self._late_list(
                            reader, offset=offset, limit=cache_limit)
                    from .briefs import alerts_not_read
                    raise alerts_not_read() from None
                after = offset + len(items)
                return m.LateList(total=total, offset=offset, items=items, more=after < total,
                                  next_offset=after, as_of=self.freshness().as_of or as_of,
                                  stale_total=other, dating=dating)
            # View-As sessions and door-backed readers are strictly scoped inside Postgres via
            # `read_door()` (re-checking door stamp & people exclusion per query): bypass
            # `_serving`'s redundant `_access_later` workspace round-trip on `self.reads`
            # (which stalled cold `/api/late` for 7-9s while SQL itself runs in <25ms).
            has_ready_door = (
                getattr(self, "doors", None) is not None
                and self.doors.get(reader) is not None
            )
            if getattr(getattr(reader, "session", None), "view_as", False) or has_ready_door:
                got = read_door()
            else:
                # kept per reader as Home and the sidebar are (``_serving``): served at once after
                # a restart or a visit while the reader's access and the alert rules are the same,
                # read again behind it (the door's read took 1.8-4.6 s on every visit)
                got = self._serving(reader, ("late", offset, cache_limit) + (("stale",) if stale else ()), read_door,
                                    self._screen_inputs(alerts=page_sql.alerts_on()),
                                    reading=lambda: m.LateList(total=0, offset=offset,
                                                               next_offset=offset, reading=True))
            if cache_limit != limit and not got.reading:
                sliced = list(got.items[:limit])
                after = offset + len(sliced)
                return got.model_copy(update={"items": sliced, "more": after < got.total, "next_offset": after})
            return got
        if stale:   # the old engine has no 'no sign of life' read: none, said as an empty group
            return m.LateList(total=0, offset=offset, next_offset=offset)
        return self._serving(reader, ("late", offset, limit), lambda: self._late_list(
            reader, offset=offset, limit=limit), reading=lambda: m.LateList(
                total=0, offset=offset, next_offset=offset, reading=True))

    def sidebar(self, reader: Reader) -> m.Sidebar:
        """The sidebar's numbers on every page (``m.Sidebar``): the late POs' count and the
        suppliers with the most of them, kept per reader as a screen is (``_serving``:
        a kept page served at once after a restart while the reader's access is the same),
        never Home's lists. With the read door (``page_sql``) one grouped read; with the
        old engine they come from Home's own kept page (only its longest late: ``partial``).
        Not read: no count (null), never 0. Reads ahead for the reader off the request path
        so /api/sidebar never blocks synchronously on warm-up or Ask session prep."""
        self._dispatch_sidebar_warm(reader)
        return self._sidebar_served(reader)

    def _dispatch_sidebar_warm(self, reader: Reader) -> None:
        """Run sidebar's warm + simple_ask.ready off the request path, deduplicated and
        rate-limited per reader so repeated page loads never stall /api/sidebar."""
        key = getattr(reader, "key", None) or id(reader)
        now = time.monotonic()
        lock = getattr(self, "_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._lock = lock
        with lock:
            inflight = self.__dict__.setdefault("_sidebar_warm_inflight", set())
            recent = self.__dict__.setdefault("_sidebar_warm_recent", {})
            if key in inflight or now - recent.get(key, -30.0) < 15.0:
                return
            inflight.add(key)
            recent[key] = now

        def _bg() -> None:
            try:
                from . import simple_ask
                try:
                    self.warm(reader)
                except Exception:  # noqa: BLE001 - best-effort warm-up
                    pass
                try:
                    held_fn = getattr(self, "_held_good", None)
                    has_drafts = (
                        callable(held_fn)
                        and (
                            held_fn((reader.key, reader.mode, ("assist_drafts", False, "mine")))
                            or held_fn((reader.key, reader.mode, ("assist_drafts", False)))
                        )
                    )
                    if not has_drafts and callable(getattr(self, "assist_drafts", None)):
                        self.assist_drafts(reader)
                except Exception:  # noqa: BLE001 - best-effort warm-up so sidebar badge is ready
                    pass
                try:
                    held_fn = getattr(self, "_held_good", None)
                    has_suggestions = (
                        callable(held_fn)
                        and bool(held_fn((reader.key, reader.mode, ("suggestions",))))
                    )
                    if not has_suggestions and callable(getattr(self, "suggestions", None)):
                        self.suggestions(reader)
                except Exception:  # noqa: BLE001 - best-effort warm-up so sidebar badge is ready
                    pass
                try:
                    simple_ask.ready(self, reader)
                except Exception:  # noqa: BLE001 - best-effort warm-up
                    pass
            finally:
                with lock:
                    inflight.discard(key)

        threading.Thread(target=_bg, name="sidebar-warm", daemon=True).start()

    def _sidebar_served(self, reader: Reader) -> m.Sidebar:
        """``sidebar`` with no read ahead started (the warm-up's own read)."""
        from . import page_sql
        with self._lock:
            recent = list(self._recent.get(reader.key, []))
        if not (page_sql.alerts_on() or page_sql.on("purchase_order")):
            home = self._home_served(reader)
            na = home.needs_attention
            if na.status != "read" or home.reading:
                return m.Sidebar(recent_questions=recent, freshness=home.freshness,
                                 reading=home.reading, stale_since=home.stale_since)
            counts: dict[str, int] = {}
            for po in na.late_pos:
                if po.supplier:
                    counts[po.supplier] = counts.get(po.supplier, 0) + 1
            ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
            total = na.late_total if na.late_total is not None else len(na.late_pos)
            return m.Sidebar(
                late_total=total, late_suppliers=[
                    m.SupplierLate(supplier=k, late=v) for k, v in ranked[:SIDEBAR_SUPPLIERS]],
                supplier_total=len(ranked), partial=total > len(na.late_pos),
                recent_questions=recent, freshness=home.freshness,
                stale_since=home.stale_since)
        try:
            got = self._serving(reader, ("sidebar",), lambda: self._sidebar_door(reader),
                                self._screen_inputs(alerts=True),
                                reading=lambda: m.Sidebar(reading=True))
        except (page_sql.PageDoorUnavailable, errors.UserFacing, TimeoutError):
            # not read now and nothing kept: no count, never "none late"
            got = m.Sidebar()
        # a kept page that is being served stale keeps the data stamp it was read with:
        # never old numbers under a fresh "as of"
        home_decisions, assist_ready = self._cached_sidebar_counts(reader)
        return got.model_copy(update={"recent_questions": recent,
                                      "freshness": got.freshness if got.stale_since
                                      else self.freshness(),
                                      "home_decisions": home_decisions,
                                      "assist_ready": assist_ready})

    def _cached_sidebar_counts(self, reader: Reader) -> tuple[Optional[int], Optional[int]]:
        """Non-blocking badge counts read strictly from already-warm in-memory caches (<1ms)."""
        home_decisions: Optional[int] = None
        assist_ready: Optional[int] = None
        held_fn = getattr(self, "_held_good", None)
        if callable(held_fn):
            try:
                held_needs = held_fn((reader.key, reader.mode, ("home_needs",)))
                if held_needs and hasattr(held_needs[1], "items"):
                    # one rule with the app (app/src/app/_core/data.ts isDecision): a reply or a
                    # task someone waits on you for; pricing alerts and quality holds are their own
                    # Home sections (12-01 walk: Home 77, sidebar 8)
                    home_decisions = sum(
                        1 for it in held_needs[1].items
                        if it.kind in ("reply", "task")
                    )
            except Exception:  # noqa: BLE001
                pass
            try:
                from .assist_jobs import is_test_artifact_job
                jobs_cnt: Optional[int] = None
                jobs_fn = getattr(self, "assist_jobs", None)
                if callable(jobs_fn):
                    jobs_res = jobs_fn(reader)
                    raw_jobs = (
                        jobs_res.get("jobs")
                        if isinstance(jobs_res, Mapping)
                        else getattr(jobs_res, "jobs", None)
                    )
                    if raw_jobs is not None:
                        jobs_cnt = 0
                        for j in raw_jobs:
                            if isinstance(j, Mapping) and is_test_artifact_job(j):
                                continue
                            if not isinstance(j, Mapping) and is_test_artifact_job({
                                "text": getattr(j, "text", ""),
                                "pieces": [],
                            }):
                                continue
                            pieces = j.get("pieces") if isinstance(j, Mapping) else getattr(j, "pieces", ())
                            if any(
                                (p.get("status") if isinstance(p, Mapping) else getattr(p, "status", None)) == "prepared"
                                and not (p.get("decision") if isinstance(p, Mapping) else getattr(p, "decision", None))
                                for p in (pieces or ())
                            ):
                                jobs_cnt += 1
                # one rule with the app's Assist badge (shell.tsx / assist/page.tsx): jobs with
                # a prepared, undecided piece, replies and your-call items waiting in the inbox,
                # plus ready-to-send proactive suggestions when warm. Without the inbox warm
                # the count is not known here (None): the app counts it the same way.
                held_drafts = (held_fn((reader.key, reader.mode, ("assist_drafts", False, "mine")))
                               or held_fn((reader.key, reader.mode, ("assist_drafts", False))))
                draft_items = (getattr(held_drafts[1], "items", None)
                               if held_drafts else None)
                if jobs_cnt is not None and draft_items is not None:
                    ready_sugs = 0
                    held_sugs = held_fn((reader.key, reader.mode, ("suggestions",)))
                    sug_items = (getattr(held_sugs[1], "items", None)
                                 if held_sugs else None)
                    for s in (sug_items or ()):
                        ack = s.get("acknowledged") if isinstance(s, Mapping) else getattr(s, "acknowledged", False)
                        if ack:
                            continue
                        draft = s.get("draft") if isinstance(s, Mapping) else getattr(s, "draft", None)
                        if not draft:
                            continue
                        aud = draft.get("audience") if isinstance(draft, Mapping) else getattr(draft, "audience", None)
                        if aud == "internal":
                            ready_sugs += 1
                            continue
                        to = draft.get("to") if isinstance(draft, Mapping) else getattr(draft, "to", None)
                        if isinstance(to, str) and "@" in to:
                            ready_sugs += 1
                        elif isinstance(to, (list, tuple)) and any(isinstance(x, str) and "@" in x for x in to):
                            ready_sugs += 1
                        elif isinstance(to, Mapping):
                            addr = str(to.get("address") or "").strip()
                            if "@" in addr:
                                ready_sugs += 1
                        elif to is not None:
                            addr = str(getattr(to, "address", None) or "").strip()
                            if "@" in addr:
                                ready_sugs += 1
                    assist_ready = jobs_cnt + sum(
                        1 for it in draft_items
                        if (it.get("kind") if isinstance(it, Mapping) else getattr(it, "kind", None))
                        in ("reply", "your_call")) + ready_sugs
            except Exception:  # noqa: BLE001
                pass
        return home_decisions, assist_ready

    def _late_trails_ahead(self, reader: Reader) -> int:
        """Read ahead (the warm-up) the evidence trail of the longest late purchase orders
        Home lists first through the read door (``WARM_LATE_PAGES``): Home's detail pane
        opens the first of them and reads its trail from the old engine (15-50 s cold);
        kept per reader, it opens at once after a restart. Without the door the late
        orders' whole pages are read ahead instead (``warm``). How many were read."""
        from . import page_sql
        if not (page_sql.alerts_on() or page_sql.on("purchase_order")):
            return 0
        pos = page_sql.alert_late_pos if page_sql.alerts_on() else page_sql.late_pos
        _total, late, _as_of = pos(self, reader, offset=0, limit=WARM_LATE_PAGES)
        # then the other open orders (late first, then newest): the sections only, so the
        # first open of any recent order is kept too
        try:
            more = [p for p in page_sql.open_po_ids(self, reader, WARM_LATE_PAGES + WARM_OPEN_PAGES)
                    if p not in {po.object_id for po in late}][:WARM_OPEN_PAGES]
        except Exception:  # noqa: BLE001 - the late ones are read; these when opened
            more = []
        read = 0
        for po in [*late, *(SimpleNamespace(object_id=o, open_url="", more=True) for o in more)]:
            otype = po.object_id.split(":", 1)[0]
            if otype != "PurchaseOrder":
                continue   # not a record the old engine has a trail for (a bare handle)
            try:
                if not getattr(po, "more", False):   # the lateness trail: late orders only
                    self.object_section(reader, otype, po.object_id, "trail")
                read += 1
            except Exception:  # noqa: BLE001 - read when opened
                continue
            # the page's slow sections too, in the page's order (each plan once: a later
            # section rests on the plans before it): a late order's first open took 9.6 s, 8.4 s
            # and 5.3 s for late, people and landed cost cold (11-23 walk), under 150 ms kept
            for section in LATE_SECTIONS_AHEAD:
                try:
                    self.object_section(reader, otype, po.object_id, section)
                except Exception:  # noqa: BLE001 - read when opened
                    break
            # (the order's page itself is one door read on open: ``served.biz_page``)
        return read

    def _sidebar_door(self, reader: Reader) -> m.Sidebar:
        """The sidebar's late POs through the read door (one transaction)."""
        from . import page_sql
        total, top, suppliers = page_sql.late_suppliers(self, reader, limit=SIDEBAR_SUPPLIERS)
        return m.Sidebar(late_total=total, supplier_total=suppliers, late_suppliers=[
            m.SupplierLate(supplier=name, late=n) for name, n in top])

    def _late_list(self, reader: Reader, *, offset: int = 0, limit: int = 25) -> m.LateList:
        """Every late purchase order the reader may see, a page at a time, in Home's order
        (longest late first): Home and the late-list answer show the first
        ``LATE_LIST_LIMIT``; "show all" pages through the rest."""
        def job(view: Any) -> tuple[list[m.LatePo], int, Optional[str]]:
            held = self._late_held(view)
            inbox, ordered, labels, suppliers = held
            if not isinstance(inbox, Mapping) or inbox.get("status") != "read":
                # no late-order findings read for this reader: never "No late POs" (the UX
                # walk of 11-13 showed that while the alert run had not run on the server)
                from .briefs import alerts_not_read
                raise alerts_not_read()
            window = ordered[offset:offset + limit]
            with view._request():
                handles = sorted({h for g in window for h in g.get("citations") or ()
                                  if isinstance(h, str)})
                decided = view.access.decide(handles) if handles else {}
            shown = [g for g in window
                     if all(decided.get(h) is None for h in g.get("citations") or ()
                            if isinstance(h, str))]
            items, _ = attention_items({"gaps": shown}, labels, limit=limit,
                                       suppliers=suppliers)
            run_at = inbox.get("run_at") if isinstance(inbox.get("run_at"), str) else None
            consumed = offset + len(window)
            return items, len(ordered), run_at, consumed, consumed < len(ordered)

        items, total, run_at, after, more = self.reads.run(reader, job,
                                                           timeout=READ_TIMEOUT_SECONDS)
        # the data cut-off every screen states (``freshness``), not the inbox run's time
        return m.LateList(total=total, offset=offset, items=items, more=more,
                          next_offset=after,
                          as_of=self.freshness().as_of or run_at)

    # ---- briefing ------------------------------------------------------------------------

    def briefing(self, reader: Reader, *, since_visit: bool = False) -> m.Briefing:
        """Your briefing (``ObjectWorkspace.briefing``): the events routed to this reader
        that its grant shows, ranked; the top ``bf.TOP_ITEMS`` one by one, each with its
        record's label, its sources (decided for the reader), a suggested next action and,
        for the first ``BRIEFING_TRAILS``, how we know (the PO lateness trail or the why
        trail) read as the reader, all trails within ``BRIEFING_TRAIL_SECONDS`` (each trail
        gets what is left and stops itself at it); every other item counted in its type's
        group; each check's state; the daily digest text as a preview (never sent)."""
        from . import page_sql
        if page_sql.alerts_on():
            from operating import briefing as bf
            # kept per reader as every screen is: the door's briefing read took 4-5 s on
            # every visit; the visit mark (``/api/briefing/seen``) makes the kept one stale
            return self._serving(reader, ("briefing", since_visit),
                                 lambda: page_sql.alert_briefing(
                                     self, reader, since_visit=since_visit, top=bf.TOP_ITEMS),
                                 self._screen_inputs(alerts=True),
                                 reading=lambda: m.Briefing(
                                     status="unavailable", count=0, new_since_visit=0,
                                     since_visit=since_visit, other_teams=0, rank_basis="",
                                     routing_basis="", complete=False, digest_preview="",
                                     reading=True))
        from .page_core import ENRICH_PRIORITY
        # the old engine's briefing is a long read (90-110 s cold, 11-18): it runs on all
        # but one read worker, after the short page reads queued (``serving._LongSlots``)
        return self._serving(reader, ("briefing", since_visit), lambda: self.reads.run(
            reader, lambda view: self._briefing_cached(
                view, reader, since_visit=since_visit), timeout=READ_TIMEOUT_SECONDS,
            priority=ENRICH_PRIORITY, long=True),
            reading=lambda: m.Briefing(
                status="unavailable", count=0, new_since_visit=0, since_visit=since_visit,
                other_teams=0, rank_basis="", routing_basis="", complete=False,
                digest_preview="", reading=True))

    def _briefing_pages_ahead(self, reader: Reader) -> int:
        """Read ahead (the warm-up) the first page of each group Home lists past its top
        items (``/api/briefing?pages=true``: ``home_group_pages``), kept per reader: Home's
        one request then finds them and is not held by their cold reads. How many were read."""
        from .briefing_view import HOME_GROUP_PAGE_ROWS, home_group_pages
        got = self.briefing(reader, since_visit=False)
        if getattr(got, "status", None) != "read":
            return 0
        read = 0
        for kind in home_group_pages(got):
            try:
                self.briefing_items(reader, kind, offset=0, limit=HOME_GROUP_PAGE_ROWS,
                                    since_visit=False)
                read += 1
            except Exception:  # noqa: BLE001 - read when Home opens it
                continue
        return read

    def _home_pages_ahead(self, reader: Reader, later: bool = False) -> int:
        """Read ahead (the warm-up) the quick page of each record Home opens first
        (``home_first_records``: the first item of each kind it lists), kept per reader on
        disk where the API's record request finds it: Home's detail pane opened its first
        row (a batch on quality hold) cold after every delta cycle, 1.5 s "reading" then a
        second request (11-22 walk: Home 4.4 s, 6.5-14 s at 11:20 AM). Not for a directory
        employee with no session (``later``). How many were read."""
        from .backend import object_page
        from .briefing_view import home_first_records
        if later:
            return 0
        got = self.briefing(reader, since_visit=False)
        if getattr(got, "status", None) != "read":
            return 0
        read = 0
        for otype, oid in home_first_records(got):
            try:
                self.reads.run(reader, lambda view, t=otype, o=oid: object_page(
                    self, view, t, o, quick=True), timeout=READ_TIMEOUT_SECONDS)
                read += 1
            except Exception:  # noqa: BLE001 - read when Home opens it
                continue
        return read

    def briefing_items(self, reader: Reader, event_type: str, *, offset: int = 0,
                       limit: int = 25, since_visit: bool = False) -> m.BriefingItems:
        """One event type's items of this reader's briefing, a page at a time (a group's
        "+N more": its items past the top ones), each with its record's label; no trail
        (the item's page has it)."""
        from . import page_sql
        if page_sql.alerts_on():
            from operating.pg.alerts import RULES as PG_ALERT_RULES
            if event_type in PG_ALERT_RULES:
                return self._serving(reader, ("briefing_items", event_type, offset, limit),
                                     lambda: page_sql.alert_briefing_items(
                                         self, reader, event_type, offset=offset, limit=limit),
                                     self._screen_inputs(alerts=True))
            return self._serving(reader, ("briefing_items", event_type, offset, limit),
                                 lambda: self._gap_inbox_briefing_items(
                                     reader, event_type, offset=offset, limit=limit),
                                 self._screen_inputs(alerts=True))
        return self.reads.run(reader, lambda view: self._briefing_items_cached(
            view, event_type, offset=offset, limit=limit, since_visit=since_visit),
            timeout=READ_TIMEOUT_SECONDS)

    def _gap_inbox_briefing_items(
        self, reader: Reader, event_type: str, *, offset: int = 0, limit: int = 25,
    ) -> m.BriefingItems:
        """Serve open items for promoted alert types that run in the proactive gap inbox
        rather than ``biz.alerts`` (e.g. ``overdue_receivable``, ``production_late``,
        ``stock_out_risk``, ``shipped_not_invoiced``, ``duplicate_supplier_payment``,
        ``mc_task_stuck``, ``mc_approval_pending``), enforcing the reader's routing,
        enabled alert set, and permission-trimmed ``gap_inbox`` door."""
        from operating import alert_kinds, briefing as bf
        from . import page_sql
        from .briefs import alerts_not_read
        from .page_core import clean_alert_label, clean_enum, clean_text
        from .serving import object_url, open_url, record_words, system_of

        spec = bf.EVENT_TYPES.get(event_type)
        if not spec or alert_kinds.entry(event_type) is None:
            return m.BriefingItems(event_type=event_type, total=0, offset=offset)
        try:
            scope = page_sql.reader_scope(self, reader)
        except page_sql.PageDoorUnavailable:
            raise alerts_not_read() from None
        if not alert_kinds.shown(event_type, scope.enabled) or not page_sql.routed(event_type, scope.routing):
            return m.BriefingItems(event_type=event_type, total=0, offset=offset)
        kinds = list(spec.get("kinds") or ())
        if not kinds:
            return m.BriefingItems(event_type=event_type, total=0, offset=offset)
        read_limit = max(200, offset + limit)
        found = self.reads.run(
            reader,
            lambda view: view.gap_inbox(kinds=kinds, limit=read_limit),
            timeout=READ_TIMEOUT_SECONDS,
        )
        if not isinstance(found, Mapping) or found.get("status") != "read":
            return m.BriefingItems(event_type=event_type, total=0, offset=offset)
        raw_gaps = [g for g in (found.get("gaps") or ()) if isinstance(g, Mapping)]
        total = len(raw_gaps)
        page_gaps = raw_gaps[offset:offset + limit]
        label = clean_alert_label(event_type, spec.get("label"))
        action_text = clean_text(bf.NEXT_ACTIONS.get(event_type) or "Review this alert.")
        is_home = alert_kinds.home(event_type)
        items: list[m.BriefingItem] = []
        for idx, g in enumerate(page_gaps):
            oid = str(g.get("object_id") or "")
            otype = str(g.get("object_type") or (oid.split(":", 1)[0] if ":" in oid else "Object"))
            summary = clean_text(str(g.get("summary") or ""))
            subj = clean_enum(otype, "object_type") or otype
            if oid and ":" in oid:
                tail = oid.rsplit(":", 1)[-1]
                if tail and len(tail) <= 32:
                    subj = f"{subj} {tail}"
            cites = [str(c) for c in (g.get("citations") or ()) if isinstance(c, str) and c]
            first_seen = g.get("first_seen") if isinstance(g.get("first_seen"), str) else None
            is_new = bool(scope.visit and first_seen and first_seen > scope.visit)
            items.append(m.BriefingItem(
                rank=offset + idx + 1,
                id=str(g.get("id") or f"{event_type}:{offset + idx}"),
                event_type=event_type,
                label=label,
                home=is_home,
                object_id=oid,
                object_type=otype,
                subject_label=subj,
                summary=summary,
                open_url=object_url(otype, oid) if oid else "",
                sources=[
                    m.Source(
                        system=system_of(h),
                        handle=h,
                        label=record_words(h),
                        open_url=open_url(h),
                    )
                    for h in cites[:4]
                ],
                next_action=m.NextAction(text=action_text, rule=event_type),
                first_seen=first_seen,
                new_since_visit=is_new,
                new_this_generation=False,
            ))
        return m.BriefingItems(
            event_type=event_type,
            total=total,
            offset=offset,
            items=items,
            more=offset + len(items) < total,
        )

    def briefing_unjudged(self, reader: Reader, check: str, reason: Optional[str], *,
                          offset: int = 0, limit: int = 50) -> m.BriefingUnjudged:
        """The records one check could not judge that this reader may read (the count its
        briefing's data notes give), each with its label as this reader reads it."""
        return self.reads.run(reader, lambda view: self._briefing_unjudged(
            view, check, reason, offset=offset, limit=limit), timeout=READ_TIMEOUT_SECONDS)

    def suggestions(self, reader: Reader) -> m.Suggestions:
        """What needs this reader's attention and what to do about it
        (``operating.proactive_suggestions``): its briefing's findings merged per record,
        ranked by the briefing's impact order, each with "ETA confirmed?", the chain of
        reasoning with its sources, a suggested next step and a draft message worded from
        cited values only (never sent), confidence and what is missing. Purchase order
        trails are read as the reader within ``SUGGESTION_TRAIL_SECONDS``; a card whose
        trail did not fit says so (low confidence), never guesses."""
        from operating import proactive_suggestions as ps

        from . import page_sql
        from .page_core import ENRICH_PRIORITY

        def read() -> m.Suggestions:
            # PLX_ALERTS_SQL: made from the SQL alerts Home lists, read first (their own
            # door, one transaction), never from the old engine's inbox
            alerts = page_sql.alert_suggestion_items(self, reader, ps.KIND_OF_TYPE) \
                if page_sql.alerts_on() else None
            return self.reads.run(
                reader, lambda view: self._suggestions_cached(view, alerts, reader=reader),
                timeout=READ_TIMEOUT_SECONDS, priority=ENRICH_PRIORITY,
                long=True)

        return self._serving(reader, ("suggestions",), read, reading=lambda: m.Suggestions(
            status="unavailable", total=0, note="", reading=True))

    def alert_playbook_dict(self, reader: Reader, alert_id: str) -> Optional[dict[str, Any]]:
        """One alert's playbook (``operating.alert_playbooks``) built from the alert as this
        reader's inbox shows it, every value read by this reader's own tool calls."""
        env = self._actions_env()
        return self.reads.run(reader, lambda view: alert_playbook_of(view, alert_id, env),
                              timeout=READ_TIMEOUT_SECONDS)

    def finding_card(self, reader: Reader, ref: str) -> Optional[dict[str, Any]]:
        """A data-health finding as a card for the action desk (assign only), built from
        the finding as this reader's trimmed read shows it: ``ref`` is ``<check>:<id>``; the
        check only narrows the read, the finding must be in it. None: not theirs to see."""
        from . import data_health
        check, _, gap_id = ref.partition(":")
        known = {str(t["type"]): t for t in data_health.registered() if t.get("default") == "on"}
        if check not in known or not gap_id:
            return None

        def read(view: Any) -> Optional[dict[str, Any]]:
            # O(1) single-gap permission-checked read instead of scanning READ_LIMIT rows
            if hasattr(view, "data_health_gap_one"):
                return view.data_health_gap_one(check, gap_id)
            found = view.gap_inbox(kinds=[check], limit=data_health.READ_LIMIT)
            if found.get("status") != "read":
                return None
            return next((g for g in found.get("gaps") or () if g.get("id") == gap_id), None)

        # Short O(1) lookup: prefer the fast check/access worker so it never queues behind
        # multi-second page scans on self.reads.
        worker = None
        for name in ("check_worker", "access_worker"):
            cand = getattr(self, name, None)
            if cand is not None and not cand.stopped.is_set():
                worker = cand
                break
        if worker is None:
            gap = self.reads.run(reader, read, timeout=READ_TIMEOUT_SECONDS)
        else:
            gap = worker.run(reader, read, timeout=READ_TIMEOUT_SECONDS, priority=-1)
        if gap is None:
            return None
        words = str(gap.get("summary") or known[check].get("label") or "Finding")
        return {"id": f"dh:{ref}", "headline": words[:300], "subject": {"label": words[:200]},
                "action": {"text": ""}, "draft": {"channel": None, "facts": []},
                "teams_draft": None}

    def briefing_seen(self, reader: Reader) -> m.BriefingSeen:
        try:
            at = self._seen_direct(reader)
        except (FileNotFoundError, ValueError):
            return m.BriefingSeen(ok=False)
        if at is not None:
            from . import page_sql
            page_sql.forget_scope(self, reader)   # "new since your visit" counts from this one
            self.warm_briefing(reader)   # the next visit's briefing is ready
            return m.BriefingSeen(ok=True, at=at)
        try:
            # a write a reader waits on: on the check worker (short jobs only: the door's
            # reads on the access workers held it 1 s on Home), else the access workers,
            # else the read workers, where it waited behind 2-minute reads
            worker = None
            for name in ("check_worker", "access_worker"):
                worker = getattr(self, name, None)
                if worker is not None and not worker.stopped.is_set():
                    break
                worker = None
            if worker is None:
                worker = self.reads
            at = worker.run(reader, lambda view: view.briefing_seen(),
                            timeout=READ_TIMEOUT_SECONDS, priority=-1)
        except (FileNotFoundError, ValueError):
            return m.BriefingSeen(ok=False)
        from . import page_sql
        page_sql.forget_scope(self, reader)   # "new since your visit" counts from this one
        self.warm_briefing(reader)   # the next visit's briefing is ready
        return m.BriefingSeen(ok=True, at=at)

    def _seen_direct(self, reader: Reader) -> Optional[str]:
        """The reader's "seen" mark written straight to the served store's inbox (one row
        under the reader's own key: ``ObjectWorkspace.briefing_seen`` writes the same row
        through a view), so it never waits for a view to be made for a reader's first visit
        (7-9 s on a loaded check worker, ahead of that reader's access checks); None when
        this API names no store (the view's path then)."""
        path = getattr(self, "store_path", None)
        if path is None:
            return None
        from operating import proactive_engine as pe
        from operating import proactive_engine_inbox
        return proactive_engine_inbox.record_visit(pe.inbox_path(Path(path)),
                                                   pe.reader_key(reader.session.actor))

    def watcher_item_state(self, reader: Reader, item_id: str,
                           request: m.WatcherItemStateRequest) -> m.WatcherItemState:
        """Dismiss or snooze one AI watcher item of the reader's briefing
        (``ObjectWorkspace.watcher_item_state``); an item they may not see is not found."""
        try:
            done = self.reads.run(reader, lambda view: view.watcher_item_state(
                item_id, request.state, until=request.until, reason=request.reason),
                timeout=READ_TIMEOUT_SECONDS)
        except (KeyError, FileNotFoundError):
            raise errors.UserFacing("item_not_found", "That item isn't in your briefing.",
                                    404) from None
        except ValueError:
            raise errors.UserFacing("snooze_invalid", "Snooze until a day after today, "
                                    "within a year.", 400) from None
        return m.WatcherItemState(**done)

    def same_name(self, reader: Reader, page: m.ObjectPage) -> list[m.ObjectRef]:
        """The other records of the page's type and name this reader may see, as its
        search shows them (``suggest``: its scope, copies of one record collapsed), so the
        page can say "N customers share this name". None listed unless the search also
        shows the page's own record (a copy of it is never called another customer), nor
        any copy of it (``also_in``)."""
        name = (page.label or "").strip()
        if not name:
            return []
        members: dict[str, list[str]] = {}
        try:
            try:
                found = self._pg_suggest(reader, name[:100], SAME_NAME_ROWS,
                                         members=members, exact_only=True)
            except TypeError:
                found = self._pg_suggest(reader, name[:100], SAME_NAME_ROWS, members=members)
            if found is None:
                found = self.reads.run(reader, lambda view: projection_suggest(
                    view, name[:100], SAME_NAME_ROWS), timeout=READ_TIMEOUT_SECONDS)
        except Exception:  # noqa: BLE001 - not established: the page says nothing of it
            return []
        own = {page.object_id, *(r.object_id for r in (page.customer.also_in
                                                         if page.customer else ()))}
        same = [s for s in found if s.type == page.type
                and normalize(s.label) == normalize(name)]
        if not any(own & set(members.get(s.object_id, [s.object_id])) for s in same):
            return []
        return [m.ObjectRef(object_id=s.object_id, type=s.type,
                            label=(f"{s.label} ({tell})" if (tell := sublabel_tell(s))
                                   else s.label)[:200],
                            open_url=s.open_url)
                for s in same if not own & set(members.get(s.object_id, [s.object_id]))]

    def object_section(self, reader: Reader, object_type: str, object_id: str,
                       section: str) -> m.ObjectSection:
        """One section of the record's page (``object_section``), read on the section
        pool (``_run_section``); labelled and journalled as the page is."""
        if section not in m.PAGE_SECTIONS:
            raise ValueError("unknown_section")
        out = self._serving(reader, ("section", object_type, object_id, section),
                            lambda: self._run_section(reader, object_type, object_id,
                                                      section))
        return self._labelled(reader, out, "/api/object-section")

    def _labelled(self, reader: Reader, payload: Any, path: str) -> Any:
        """``payload`` (a copy) with the full-read label when the reader's session holds the
        grant, journalled; else unchanged."""
        label = access_label(reader.session)
        if not label or getattr(reader.session, "warm_ahead", False):
            return payload
        self.journal_full_read(reader, path)
        return payload.model_copy(update={"access_label": label})

    def source(self, reader: Reader, handle: str, text_offset: int,
               advanced: bool = False, by_line: bool = False) -> m.SourceView:
        """``_source``; one opened under a full-read grant is journalled. A query result an
        answer cites (``sql://``) opens as how it was worked out (``ask_queries``); a row
        an answer read without its record's handle (``record://<view>/<number>``) opens as
        the record that number names (``ask_evidence.row_record``), as the reader may open
        that record; anything else of those is not found."""
        if isinstance(handle, str) and handle.startswith("sql://"):
            from . import ask_queries
            return self._labelled(reader, ask_queries.open_source(
                self, reader, handle, text_offset, advanced=advanced, by_line=by_line),
                "/api/source")
        if isinstance(handle, str) and handle.startswith("record://"):
            return self.source(reader, self._row_record(handle), text_offset)
        sv = self._source_view(reader, handle, text_offset)
        h = sv.handle or handle
        if (
            h.startswith(("graph-mail://", "teams-chat://", "teams-channel://"))
            or not (sv.external_url and sv.external_url.startswith(("https://", "http://")))
        ):
            from .card_evidence import link_reader
            from .source_links import (_mail_mailbox, copy_note, describe_source_link,
                                       mailbox_copies, resolve_external_link)

            # Mail links through the reader's own copy only; Teams links for conversation members
            # only; any source without a verified external original URL plainly says it opens a copy.
            who = link_reader(self, reader)
            state = getattr(self, "state_dir", None)
            fields = sv.fields
            if h.startswith("api://"):
                # a Portal row opens the live Portal by the id both databases hold
                from .ask_evidence import fill_portal_ids
                from .portal_ids import finder as portal_ids_finder
                row = [{"handle": h, "_fields": dict(sv.fields or {})}]
                fill_portal_ids(row, portal_ids_finder(self))
                fields = row[0]["_fields"]
            ext_url, ext_label = resolve_external_link(h, fields=fields, state_dir=state, reader=who)
            copy_info = (
                mailbox_copies([h], state_dir=state).get(h)
                if not ext_url and h.startswith("graph-mail://") and _mail_mailbox(h) not in who.mailboxes
                else None
            )
            honest = describe_source_link(
                h, sv.system,
                external_url=ext_url, external_label=ext_label,
                reader=who, fields=fields, copy=copy_info,
                no_link_override=copy_note(*copy_info) if copy_info else sv.copy_note,
            )
            update: dict[str, Any] = {
                "external_url": honest["external_url"],
                "external_label": honest["external_label"],
                "opens_copy": honest["opens_copy"],
                "copy_label": honest["copy_label"],
            }
            if honest["opens_copy"] and honest["no_link"]:
                update["copy_note"] = honest["no_link"]
            sv = sv.model_copy(update=update)
        if text_offset == 0 and h.startswith(("api://", "bc://", "graph-mail://")):
            # its chain of custody, from what is on record (the reader opened it: their door)
            from . import ask_custody
            sv = sv.model_copy(update={"custody": ask_custody.trail(self, h, sv.system, sv.fields)})
        sv = self._with_summary(reader, sv, text_offset)
        return self._labelled(reader, sv, "/api/source")

    def _with_summary(self, reader: Reader, sv: m.SourceView, text_offset: int) -> m.SourceView:
        """``sv`` leading with its record as the governed view holds it (``record_summary``);
        a read that fails is logged and said on the page, never shown as no summary."""
        h = sv.handle or ""
        if text_offset != 0 or not h.startswith(("api://", "bc://")):
            return sv
        from . import record_summary
        try:
            got = record_summary.summary(self, reader, h)
        except Exception:  # noqa: BLE001 - logged; the page says the summary is unread
            logging.getLogger(__name__).warning("record summary not read for %s", h[:80],
                                                exc_info=True)
            return sv.model_copy(update={"summary_note": (
                "This record's details from the business records could not be read just now.")})
        if got is None:
            return sv
        # the record named as a person knows it, never its system or table ("Sage")
        title = " ".join(x for x in (got.kind, got.number) if x)
        title += f" · {got.party}" if got.party else ""
        return sv.model_copy(update={"summary": got, "title": title, "label": got.kind})

    def mail_conversation(self, reader: Reader, handle: str) -> Optional[str]:
        """The conversation id of a cited mail this reader may open (``view.source``, the
        same gates as the source page); None when it is not a mail, not theirs, or the
        read names none. What a card reply's follow-through loop is matched on."""
        if not isinstance(handle, str) or not handle.startswith("graph-mail://"):
            return None
        from .work_log import conversation_in
        try:
            got = self.reads.run(reader, lambda view: view.source(handle, text_offset=0),
                                 timeout=READ_TIMEOUT_SECONDS)
        except Exception:  # noqa: BLE001 - unknown: the loop falls back to the recipients
            return None
        return conversation_in(got)

    def _row_record(self, handle: str) -> str:
        """The record handle a ``record://<view>/<number>`` row names, or ``RecordNotFound``."""
        from . import ask_evidence
        found = ask_evidence.row_record(ask_evidence.row_finder(self), handle)
        if not found:
            raise RecordNotFound("citation_unresolvable_for_actor")
        return found

    def source_records(self, reader: Reader, handle: str) -> m.SourceRecords:
        """The records citing a source for this reader (``page_parts.source_records``),
        read as the reader with the record pages' grant and gates; journalled under a
        full-read grant. A source refused to the reader is not found. A query result's
        records are on its own page (``SourceView.query``): here, none once it opens."""
        if isinstance(handle, str) and handle.startswith("sql://"):
            from . import ask_queries
            ask_queries.kept_for(self, reader, handle)   # not theirs: not found, as the page
            return m.SourceRecords(handle=handle, records=[], truncated=False, served=False)
        if isinstance(handle, str) and handle.startswith("record://"):
            handle = self._row_record(handle)
        from operating.pg.mail_calendar import is_mail_vevent_handle
        if isinstance(handle, str) and (
            handle.startswith("calendar-event://") or is_mail_vevent_handle(handle)
        ):
            pg_cal = self._pg_calendar_source(reader, handle, 0)
            if pg_cal is not None:
                return self._labelled(
                    reader,
                    m.SourceRecords(handle=handle, records=[], truncated=False, served=True),
                    "/api/source/records",
                )
        if isinstance(handle, str) and handle.startswith(("planner-task://", "sharepoint-list://")):
            pg_rec = self._pg_record_source(reader, handle, 0)
            if pg_rec is not None:
                return self._labelled(
                    reader,
                    m.SourceRecords(handle=handle, records=[], truncated=False, served=True),
                    "/api/source/records",
                )
        return self._labelled(reader, self.reads.run(
            reader, lambda view: source_records(view, handle),
            timeout=READ_TIMEOUT_SECONDS), "/api/source/records")

    def _pg_calendar_source(self, reader: Reader, handle: str, text_offset: int) -> Optional[m.SourceView]:
        """Read a ``calendar-event://`` or multi-VEVENT ``graph-mail://...#vevent=<12hex>``
        source strictly through this reader's own Postgres ``biz_person.meetings`` door
        (enforcing all reader audience, marks, and excluded-people rules)."""
        from operating.pg.mail_calendar import is_mail_vevent_handle
        doors = getattr(self, "doors", None)
        is_vevent = is_mail_vevent_handle(handle)
        if doors is None or not isinstance(handle, str) or not (
                handle.startswith("calendar-event://") or is_vevent):
            return None
        held = doors.get(reader)
        if held is None and callable(getattr(doors, "decide_now", None)):
            held = doors.decide_now(reader)
        if held is None or len(held) < 3 or not held[2]:
            return None
        _door, dsn, comms = held[0], held[1], held[2]
        from operating.ontology_tools_sql import scoped_read
        from operating.page_reads import pool_for
        from operating.pg import business_views as bv, sql_views
        person_schema = sql_views.person_schema(bv.SCHEMA)
        base = handle.split("@", 1)[0]
        base_at = base + "@"
        base_hi = base + "A"

        def _read_row(conn: Any) -> Optional[dict[str, Any]]:
            if is_vevent:
                # Multi-VEVENT handles share one email prefix: require exact handle match only
                row = conn.execute(
                    f"SELECT subject, start_at, end_at, organizer, attendees, location, "
                    f"is_online, handle, is_all_day FROM {person_schema}.meetings "
                    "WHERE handle = %(h)s LIMIT 1",
                    {"h": handle},
                ).fetchone()
            else:
                row = conn.execute(
                    f"SELECT subject, start_at, end_at, organizer, attendees, location, "
                    f"is_online, handle, is_all_day FROM {person_schema}.meetings "
                    "WHERE handle = %(h)s OR (handle >= %(b_at)s AND handle < %(b_hi)s) "
                    "ORDER BY (handle = %(h)s) DESC, start_at DESC NULLS LAST LIMIT 1",
                    {"h": handle, "b_at": base_at, "b_hi": base_hi},
                ).fetchone()
            if row is None:
                return None
            return {
                "subject": row[0],
                **calendar_when(row[1], row[2], row[8]),
                "organizer": row[3],
                "attendees": list(row[4] or ()),
                "location": row[5],
                "online_meeting": bool(row[6]),
                "handle": row[7],
            }

        try:
            with pool_for(dsn).connection() as pg:
                found = scoped_read(
                    pg, None, _read_row, 3.0, person=True, as_role=False, extra=comms, lock_ms=200
                )
        except Exception:  # noqa: BLE001 - fail closed: fall back to original 404
            return None
        if found is None:
            return None
        payload: dict[str, Any] = {
            "citation": found.get("handle") or handle,
            "source": "calendar-event",
            "title": found.get("subject") or "Calendar event",
            "row": {
                k: v for k, v in found.items()
                if k != "handle" and v not in (None, "", [])
            },
        }
        return source_payload(handle, payload, text_offset)

    @staticmethod
    def _teams_handle_variants(handle: str) -> tuple[str, str, str]:
        """Parse a ``teams-chat://`` or ``teams-channel://`` handle into
        ``(canonical_handle, canonical_base, raw_base)`` without mis-splitting on an
        unencoded ``@thread.v2`` / ``@unq.gbl.spaces`` inside the chat or channel id."""
        from urllib.parse import quote, unquote
        scheme, sep, rest = handle.partition("://")
        if not sep or "/" not in rest:
            base = handle.rsplit("@", 1)[0]
            return handle, base, base
        head, _, tail = rest.rpartition("/")
        msg_id, at, suffix = tail.partition("@")
        norm_segments: list[str] = []
        for seg in head.split("/"):
            decoded = seg
            for _ in range(2):
                nxt = unquote(decoded)
                if nxt == decoded:
                    break
                decoded = nxt
            norm_segments.append(quote(decoded, safe=""))
        canon_head = "/".join(norm_segments)
        raw_base = f"{scheme}://{head}/{msg_id}"
        canon_base = f"{scheme}://{canon_head}/{msg_id}"
        canon_handle = f"{canon_base}@{suffix}" if at else canon_base
        return canon_handle, canon_base, raw_base

    def _pg_teams_source(self, reader: Reader, handle: str, text_offset: int) -> Optional[m.SourceView]:
        """Read a ``teams-chat://`` or ``teams-channel://`` source strictly through this
        reader's own Postgres ``biz_person.teams_messages`` door (enforcing reader Teams
        membership/window, markings, and excluded-people rules). Matches exact versioned
        handles, superseded capture suffixes, versionless handles, and unencoded or
        double-encoded chat/channel ids in <5ms via the btree handle index."""
        doors = getattr(self, "doors", None)
        if doors is None or not isinstance(handle, str) or not handle.startswith(
                ("teams-chat://", "teams-channel://")):
            return None
        held = doors.get(reader)
        if held is None and callable(getattr(doors, "decide_now", None)):
            held = doors.decide_now(reader)
        if held is None or len(held) < 3 or not held[2]:
            return None
        _door, dsn, comms = held[0], held[1], held[2]
        from operating import message_turn
        from operating.ontology_tools_sql import scoped_read
        from operating.page_reads import pool_for
        from operating.pg import business_views as bv, sql_views
        person_schema = sql_views.person_schema(bv.SCHEMA)
        canon_handle, canon_base, raw_base = self._teams_handle_variants(handle)
        params: dict[str, str] = {
            "h": handle,
            "ch": canon_handle,
            "cb": canon_base,
            "cb_at": canon_base + "@",
            "cb_hi": canon_base + "A",
        }
        where = (
            "handle = %(h)s OR handle = %(ch)s OR handle = %(cb)s "
            "OR (handle >= %(cb_at)s AND handle < %(cb_hi)s)"
        )
        if raw_base != canon_base:
            params["rb"] = raw_base
            params["rb_at"] = raw_base + "@"
            params["rb_hi"] = raw_base + "A"
            where += " OR handle = %(rb)s OR (handle >= %(rb_at)s AND handle < %(rb_hi)s)"

        def _read_row(conn: Any) -> Optional[dict[str, Any]]:
            row = conn.execute(
                f"SELECT subject, chat_topic, author, sender, created_at, said, members, "
                f"chat_type, handle FROM {person_schema}.teams_messages "
                f"WHERE {where} "
                "ORDER BY (handle = %(h)s OR handle = %(ch)s) DESC, created_at DESC NULLS LAST LIMIT 1",
                params,
            ).fetchone()
            if row is None:
                return None
            sender_name = row[2]
            if not sender_name and row[3]:
                try:
                    parsed = json.loads(row[3]) if isinstance(row[3], str) else row[3]
                    if isinstance(parsed, Mapping):
                        sender_name = parsed.get("display_name") or parsed.get("displayName") or parsed.get("name")
                except Exception:  # noqa: BLE001
                    sender_name = str(row[3])
            # the sender's whole turn (``message_turn``: their messages just before and after, nobody
            # else between), read through the same door; only the first page carries it
            turn: list = []
            if text_offset == 0:
                try:
                    turn = message_turn.turns(conn, f"{person_schema}.teams_messages", [row[8]],
                                              text=True).get(row[8]) or []
                except Exception as exc:  # noqa: BLE001 - the message alone is shown, said in the log
                    logging.getLogger(__name__).warning(
                        "teams source: the sender's turn could not be read (%s: %s); the message is shown alone",
                        type(exc).__name__, exc)
            return {
                "subject": row[0],
                "chat_topic": row[1],
                "sender": sender_name,
                "created_at": row[4].isoformat() if hasattr(row[4], "isoformat") else row[4],
                "said": row[5],
                "members": list(row[6] or ()),
                "chat_type": row[7],
                "handle": row[8],
                "turn": turn if len(turn) > 1 else [],
            }

        try:
            with pool_for(dsn).connection() as pg:
                found = scoped_read(
                    pg, None, _read_row, 3.0, person=True, as_role=False, extra=comms, lock_ms=200
                )
        except Exception:  # noqa: BLE001 - fail closed
            return None
        if found is None:
            return None
        raw_text = found.get("said")
        turn = found.get("turn") or []
        if turn:
            raw_text = "\n\n".join(str(t.get("said") or "").strip() for t in turn if str(t.get("said") or "").strip())
        text_body: Optional[str] = None
        if isinstance(raw_text, str) and raw_text.strip():
            text_body = raw_text[text_offset:] if text_offset > 0 else raw_text
        title = found.get("subject") or found.get("chat_topic")
        if not title:
            sender = found.get("sender")
            title = f"Teams message from {sender}" if sender else "Teams message"
        row_fields: dict[str, Any] = {}
        for k in ("sender", "chat_topic", "created_at", "chat_type"):
            v = found.get(k)
            if v not in (None, "", []):
                row_fields[k] = v
        if found.get("members"):
            row_fields["members"] = ", ".join(str(x) for x in found["members"][:12])
        payload: dict[str, Any] = {
            "citation": found.get("handle") or handle,
            "source": "teams-chat" if handle.startswith("teams-chat://") else "teams-channel",
            "title": title,
            "captured_at": found.get("created_at"),
            "text": text_body,
            "row": row_fields or None,
        }
        view = source_payload(handle, payload, text_offset)
        if turn:
            view = view.model_copy(update={"turn": [m.SourceTurnMessage(
                handle=str(t["handle"]), at=t["created_at"].isoformat() if hasattr(t["created_at"], "isoformat")
                else str(t["created_at"] or ""), text=str(t.get("said") or "")) for t in turn]})
        return view

    @staticmethod
    def _reconcile_party_source_fields(
        fields: Mapping[str, Any],
        *,
        auth_code: Any = None,
        auth_codes: Any = None,
        auth_currency: Any = None,
    ) -> dict[str, Any]:
        """Reconcile raw single-system Customer/Supplier source fields (e.g. Portal default
        ``currency='CAD'`` / ``code='DIST-SOAPB11'``) with the door-scoped authoritative
        ``biz_page.customers`` / ``biz_page.suppliers`` row (e.g. Sage ``currency='USD'`` /
        ``code='SOAPB11'``) so the quick preview drawer and full record page always agree."""
        out = dict(fields)
        if isinstance(auth_currency, str) and auth_currency.strip():
            out["currency"] = auth_currency.strip()
        if isinstance(auth_code, str) and auth_code.strip():
            out["code"] = auth_code.strip()
            if "erp_code" in out and not out.get("erp_code"):
                out["erp_code"] = auth_code.strip()
        if isinstance(auth_codes, str) and auth_codes.strip():
            out["codes"] = auth_codes.strip()
        return out

    def _pg_record_source(self, reader: Reader, handle: str, text_offset: int) -> Optional[m.SourceView]:
        """Fast door-scoped read of an ``api://``, ``bc://``, ``planner-task://``, or
        ``sharepoint-list://`` record through ``biz_page.records`` (<5ms via btree handle index,
        enforcing reader door access_class, col_class, and excluded people) without blocking on
        read workers."""
        doors = getattr(self, "doors", None)
        if doors is None or text_offset > 0 or not isinstance(handle, str) or not handle.startswith(
                ("api://", "bc://", "planner-task://", "sharepoint-list://")):
            return None
        held = doors.get(reader)
        if held is None and callable(getattr(doors, "record_door_now", None)):
            held = doors.record_door_now(reader)
        if held is None and callable(getattr(doors, "decide_now", None)):
            held = doors.decide_now(reader)
        if held is None:
            return None
        door, dsn = held[0], held[1]
        from contextlib import nullcontext
        from urllib.parse import quote, unquote
        from operating import call_limits
        from operating.ontology_tools_sql import Busy, Door, ToolError, scoped_read
        from operating.page_reads import pool_for
        from operating.pg import business_views as bv, sql_views
        from . import standby_reads
        page_schema = sql_views.page_schema(bv.SCHEMA)
        base = handle.split("@", 1)[0]
        base_at = base + "@"
        base_hi = base + "A"
        params: dict[str, str] = {"h": handle, "b": base, "b_at": base_at, "b_hi": base_hi}
        where = (
            "handle = %(h)s OR handle = %(b)s "
            "OR (handle >= %(b_at)s AND handle < %(b_hi)s)"
        )
        if handle.startswith("sharepoint-list://"):
            rest = base[len("sharepoint-list://"):]
            segs = rest.split("/")
            if len(segs) == 3:
                decoded = [unquote(s) for s in segs]
                canon_base = "sharepoint-list://" + "/".join(
                    quote(p.lower() if i < 2 else p, safe="") for i, p in enumerate(decoded)
                )
                if canon_base != base:
                    params["cb"] = canon_base
                    params["cb_at"] = canon_base + "@"
                    params["cb_hi"] = canon_base + "A"
                    where += " OR handle = %(cb)s OR (handle >= %(cb_at)s AND handle < %(cb_hi)s)"

        def _read_rec(conn: Any) -> Optional[dict[str, Any]]:
            row = conn.execute(
                f"SELECT type, label, fields, changed_at, handle FROM {page_schema}.records "
                f"WHERE {where} "
                "ORDER BY (handle = %(h)s) DESC, changed_at DESC NULLS LAST LIMIT 1",
                params,
            ).fetchone()
            if row is None or not isinstance(row[2], Mapping) or not row[2]:
                return None
            rec_type = str(row[0] or "")
            fields = dict(row[2])
            rec_handle = row[4]
            if rec_type in ("Customer", "Supplier") and isinstance(rec_handle, str) and rec_handle:
                table, code_col = (
                    ("customers", "customer_code") if rec_type == "Customer"
                    else ("suppliers", "supplier_code")
                )
                tx_fn = getattr(conn, "transaction", None)
                try:
                    with (tx_fn() if callable(tx_fn) else nullcontext()):
                        acct = conn.execute(
                            f"SELECT {code_col}, codes, currency FROM {page_schema}.{table} "
                            "WHERE handle = %(rh)s OR %(rh)s = ANY(party_handles) LIMIT 1",
                            {"rh": rec_handle},
                        ).fetchone()
                except Exception:  # noqa: BLE001 - best-effort reconciliation; never fails read
                    acct = None
                if acct is not None:
                    fields = self._reconcile_party_source_fields(
                        fields,
                        auth_code=acct[0],
                        auth_codes=acct[1],
                        auth_currency=acct[2],
                    )
            fields = people_named(conn, page_schema, fields)
            from operating.pg.generic_records import fallback_record_label
            return {
                "type": row[0],
                "label": row[1] or fallback_record_label(rec_type, row[1], fields),
                "fields": fields,
                "changed_at": row[3].isoformat() if hasattr(row[3], "isoformat") else row[3],
                "handle": row[4],
            }

        decided = getattr(door, "decided", None)
        stamp = decided.get("stamp") if isinstance(decided, dict) else None
        target = standby_reads.read_dsn(dsn, min_door_stamp=stamp if isinstance(stamp, int) else None) or dsn

        def _run_rec(conn_dsn: str) -> Optional[dict[str, Any]]:
            # Fresh Door over the held grant + ``as_role=True`` (``plx_page_reader`` holds
            # SELECT on ``biz_page.*``; ``plx_api`` does not).
            with pool_for(conn_dsn).connection() as pg:
                return scoped_read(
                    pg, Door(door.grant), _read_rec, 5.0, person=True, as_role=True, lock_ms=500
                )

        found: Optional[dict[str, Any]] = None
        try:
            if target != dsn:
                try:
                    found = _run_rec(target)
                except Exception as exc:  # noqa: BLE001 - fall back to primary
                    if isinstance(exc, ToolError) and not isinstance(exc, Busy) \
                            and exc.code not in ("unavailable", "not_ready", "timeout"):
                        raise
                    standby_reads.mark_failed(target)
                    found = None
                    for attempt in range(2):
                        try:
                            found = _run_rec(dsn)
                            break
                        except Busy:
                            if attempt == 1 or call_limits.cancelled():
                                raise
                            time.sleep(0.15)
            else:
                for attempt in range(2):
                    try:
                        found = _run_rec(dsn)
                        break
                    except Busy:
                        if attempt == 1 or call_limits.cancelled():
                            raise
                        time.sleep(0.15)
        except Exception as exc:  # noqa: BLE001 - fall back to normal source_view read
            logging.getLogger(__name__).debug(
                "pg record source fell back (%s)", type(exc).__name__
            )
            return None
        if found is None:
            return None
        payload: dict[str, Any] = {
            "citation": found.get("handle") or handle,
            "title": found.get("label") or found.get("type"),
            "captured_at": found.get("changed_at"),
            "row": found.get("fields"),
        }
        return source_payload(handle, payload, text_offset)

    def _source_view(self, reader: Reader, handle: str, text_offset: int) -> m.SourceView:
        """A cited source as this reader may open it. Structured records (``api://``, ``bc://``)
        and Teams/Calendar items can be served in <5ms directly through the reader's Postgres
        door (enforcing all reader permissions and people exclusion) before falling back to
        the capture store or agent host."""
        from operating.pg.mail_calendar import is_mail_vevent_handle
        if isinstance(handle, str) and (
            handle.startswith("calendar-event://") or is_mail_vevent_handle(handle)
        ):
            pg_cal = self._pg_calendar_source(reader, handle, text_offset)
            if pg_cal is not None:
                return pg_cal
        if isinstance(handle, str) and handle.startswith(("teams-chat://", "teams-channel://")):
            pg_teams = self._pg_teams_source(reader, handle, text_offset)
            if pg_teams is not None:
                return pg_teams
        if (
            isinstance(handle, str)
            and handle.startswith(("api://", "bc://", "planner-task://", "sharepoint-list://"))
            and text_offset == 0
        ):
            pg_rec = self._pg_record_source(reader, handle, text_offset)
            if pg_rec is not None:
                return pg_rec
        try:
            return self.reads.run(reader, lambda view: source_view(view, handle, text_offset),
                                  timeout=READ_TIMEOUT_SECONDS)
        except (LookupError, ValueError) as error:
            if isinstance(handle, str) and (handle.startswith("calendar-event://")
                                            or is_mail_vevent_handle(handle)):
                pg_cal = self._pg_calendar_source(reader, handle, text_offset)
                if pg_cal is not None:
                    return pg_cal
            if isinstance(handle, str) and handle.startswith(("teams-chat://", "teams-channel://")):
                canon_handle, _, _ = self._teams_handle_variants(handle)
                if canon_handle != handle:
                    try:
                        return self.reads.run(
                            reader, lambda view: source_view(view, canon_handle, text_offset),
                            timeout=READ_TIMEOUT_SECONDS,
                        )
                    except (LookupError, ValueError):
                        pass
                pg_teams = self._pg_teams_source(reader, handle, text_offset)
                if pg_teams is not None:
                    return pg_teams
            # only a refusal goes on to the host: a bug's KeyError stays the server's
            if not (source_refused(error) and isinstance(handle, str)
                    and handle.startswith(HOST_READ_SCHEMES)
                    and self.agent_ask is not None
                    and self.agent_ask.serves(reader.session)):
                raise
        with self._original_reads(reader):
            # RecordNotFound: the host does not serve it to this reader (refused, unknown
            # or unreadable alike); any other failure of the host is the server's (a 500)
            got = self.agent_ask.read_source(reader.session, handle, text_offset)
        return source_payload(handle, got, text_offset)

    def form_sources(self, reader: Reader, fields: list[Any], *, message: Optional[str],
                     words: str, named: bool
                     ) -> tuple[list[Any], list[str], Optional[m.ObjectRef]]:
        """A form's facts from its thread (its earlier versions there field by field), the
        records its identifiers name and the reader's own earlier copies of it
        (``operating.doc_gather.form_facts``), read through this reader's own tools; a
        copy or version is used only when their own read of it resolves
        (``doc_fill_copies.opened``, ``doc_gather.thread_facts``). Stops in time to answer, labelled partial."""
        from operating import doc_fill as df
        from operating import doc_fill_copies as dc
        from operating import doc_gather
        from operating.typed_graph.runtime import GraphRepository
        terms = df.load_terms()
        index = {} if self.state_dir is None else dc.load(
            Path(self.state_dir) / "doc-fill" / "copies.json")
        rows = dc.earlier(index, reader.email or "", fields)
        deadline = time.monotonic() + max(5.0, READ_TIMEOUT_SECONDS - STYLE_ANSWER_MARGIN)

        class _ViewReads:
            def __init__(self, view: Any) -> None:
                self.view = view

            def call(self, name: str, arguments: dict[str, Any], _actor: Any) -> Any:
                return self.view._call(name, arguments)

        def read(view: Any) -> tuple[list[Any], list[str], Optional[m.ObjectRef]]:
            with view._request():
                copies: list[Any] = []
                blob = None
                unread: list[str] = []
                if self.state_dir is not None and (rows or message):
                    from integrations.capture_mail import MailCaptureStore
                    from integrations.capture_mail_scope import CaptureError
                    try:
                        blob = MailCaptureStore.open_read_only(self.state_dir).blob
                    except CaptureError:
                        unread = ["the mail store is not readable: no earlier copy or "
                                  "version of the form read"]
                if rows and blob is not None:
                    target = doc_gather.sender_party(view._call, message, reader.email or "")
                    copies = dc.copy_facts(dc.opened(view._call, rows, blob), terms, target)
                repo = GraphRepository(_ViewReads(view), None, max_pages=4)
                facts, notes, records = doc_gather.form_facts(
                    view._call, fields, terms, message=message, words=words, repo=repo,
                    copies=copies, deadline=deadline, find_records=not named, blob=blob,
                    own=reader.email or "")
                notes += unread
            ref = None
            if records:
                kind = records[0].split(":", 1)[0]
                ref = m.ObjectRef(object_id=records[0], type=kind, label=records[0][:200],
                                  open_url=object_url(kind, records[0]))
            return facts, notes, ref
        return self.reads.run(reader, read, timeout=READ_TIMEOUT_SECONDS)

    def style_store(self) -> Optional[Path]:
        """The learned templates (``operating.doc_style_mine``) under the state directory."""
        return None if self.state_dir is None else Path(self.state_dir) / "doc-style"

    def style_facts(self, reader: Reader, words: str
                    ) -> tuple[list[Any], list[str], Optional[m.ObjectRef]]:
        """Facts for a document about ``words`` gathered across what this reader may read
        (``operating.doc_gather.gather``) through their own tools."""
        from operating import doc_fill as df
        from operating import doc_gather
        from operating.typed_graph.runtime import GraphRepository

        class _ViewReads:
            def __init__(self, view: Any) -> None:
                self.view = view

            def call(self, name: str, arguments: dict[str, Any], _actor: Any) -> Any:
                return self.view._call(name, arguments)

        # the gather stops in time to answer within the read's own limit: a partial
        # result, labelled, rather than none
        deadline = time.monotonic() + max(5.0, READ_TIMEOUT_SECONDS - STYLE_ANSWER_MARGIN)

        def read(view: Any) -> tuple[list[Any], list[str], Optional[m.ObjectRef]]:
            with view._request():
                repo = GraphRepository(_ViewReads(view), None, max_pages=4)
                facts, notes = doc_gather.gather(view._call, words, df.load_terms(),
                                                 repo=repo, deadline=deadline)
            first = next((f.citation.record for f in facts
                          if not f.key.startswith(("Text.", "Quoted."))), None)
            ref = None
            if first:
                kind = first.split(":", 1)[0]
                ref = m.ObjectRef(object_id=first, type=kind, label=words[:200],
                                  open_url=object_url(kind, first))
            return facts, notes, ref
        return self.reads.run(reader, read, timeout=READ_TIMEOUT_SECONDS)

    # ---- feedback -------------------------------------------------------------------------

    def answer_context(self, reader: Reader, answer_id: str) -> dict[str, Any]:
        """What was kept of an answer given to this reader (its question, words, facts with
        their citations, subjects); another reader's answer reads as none."""
        with self._lock:
            asked = self._answers.get(answer_id)
        if asked is None or asked["reader"] != reader.key:
            raise RecordNotFound("answer_not_found")
        return dict(asked)

    def feedback_grant(self, reader: Reader, handles: Sequence[str]
                       ) -> tuple[frozenset[str], dict[str, Any]]:
        """(the markings this reader holds, each handle's withheld marker or None), from
        the read policy every answer is decided by (``access.grant`` and ``access.decide``);
        a reader whose access holds no grant holds no marking. Raises when undecidable."""
        def job(view: Any) -> tuple[frozenset[str], dict[str, Any]]:
            with view._request():
                grant = getattr(view.access, "grant", None)
                held = frozenset(grant()[1]) if callable(grant) else frozenset()
                decided = view.access.decide(list(handles)) if handles else {}
                return held, dict(decided)
        # an access decision: ahead of the queued page reads (``serving.access_run``); a
        # work-log thread asks one per kept Ask turn
        from .serving import access_run
        return access_run(self, reader, job, timeout=READ_TIMEOUT_SECONDS)

    def served_version(self) -> Optional[str]:
        """The served data's version: a short digest of the served store file's identity."""
        if not self.store_path:
            return None
        from operating.ontology_host import _file_identity
        return hashlib.sha256(repr(_file_identity(self.store_path)).encode()
                              ).hexdigest()[:12]

    def feedback(self, reader: Reader, request: m.FeedbackRequest) -> m.FeedbackResponse:
        with self._lock:
            asked = self._answers.get(request.answer_id)
        if asked is None or asked["reader"] != reader.key:
            raise RecordNotFound("answer_not_found")   # another reader's answer reads as none
        entry = {"at": _iso_now(), "actor": reader.key, "answer_id": request.answer_id,
                 "rating": request.rating, "note": request.note,
                 "question": asked["question"]}
        stored: list[str] = []
        feedback_id = secrets.token_hex(8)
        if self.pg_dsn:
            try:
                import psycopg
                with psycopg.connect(self.pg_dsn, connect_timeout=2, autocommit=True) as conn:
                    row = conn.execute(
                        "INSERT INTO search.feedback (at, actor, question, answer_id, rating, "
                        "note) VALUES (now(), %s, %s, %s, %s, %s) RETURNING id",
                        (entry["actor"], entry["question"], entry["answer_id"],
                         entry["rating"], entry["note"])).fetchone()
                    feedback_id = f"pg-{row[0]}"
                    stored.append("search.feedback")
            except Exception:  # noqa: BLE001 - the log below still keeps it
                pass
        if self.data_dir is not None:
            self.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = self.data_dir / "feedback.jsonl"
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            keep_shared(path, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(json.dumps({**entry, "feedback_id": feedback_id},
                                        ensure_ascii=False) + "\n")
            stored.append("feedback_log")
        if not stored:
            raise RuntimeError("feedback_not_stored")
        return m.FeedbackResponse(ok=True, feedback_id=feedback_id, stored_in=stored)
