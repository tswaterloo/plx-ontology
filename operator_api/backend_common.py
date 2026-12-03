"""Settings and small helpers shared by the workspace backend's modules."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .serving import READ_TIMEOUT_SECONDS


HOME_EXAMPLES = ("Which purchase orders are late?", "Why is our latest PO late?",
                 "What did we last tell our biggest customer?",
                 "Landed cost of a purchase order")


# A change of what Today is read from reads the known readers' Today again at most this
# often (a migration moves the Postgres load state every few minutes).
REWARM_FLOOR_SECONDS = 120


# A page in one of these statuses could not be read: never kept as last good (API-012).
UNSERVABLE_STATUSES = frozenset({"unavailable", "error", "failed", "unread", "unreadable"})
_TRANSIENT_STALE_REASONS = ("timed out", "still being read", "temporarily busy", "not connected")


def is_unservable_page(value: Any) -> bool:
    """True when ``value`` represents a transient read failure (including an Assist store
    timeout returned as ``status='stale'`` with no ``stale_since``) that must never overwrite
    or be stored as a reader's last-good kept page."""
    status = getattr(value, "status", None)
    if not isinstance(status, str):
        return False
    if status in UNSERVABLE_STATUSES:
        return True
    if status == "stale" and getattr(value, "stale_since", None) is None:
        reason = str(getattr(value, "reason", "") or "").lower()
        return any(tok in reason for tok in _TRANSIENT_STALE_REASONS)
    return False


# The screens whose people and items follow the owner's workload grants
# (``workload-grants.json``): the grants are part of the access state their kept copies are
# checked against (``_access_later``), never an input only.
GRANT_SCREENS = frozenset({"my_work", "autopilot", "workload"})


# The screens the warm-up process reads ahead through ``_serving`` after Today's inner
# reads (a reader's first visit after a restart then opens from the copy it kept on disk),
# each its own job on the ``SCREENS_AHEAD_WORKERS`` workers, most visited first (the live
# API's requests per screen over ten days: Home 535, the late list 499, the briefing and
# its items 499, the sidebar on every page, Autopilot 155, suggestions 129, approvals 115,
# replies 89, Meetings 61, the answer bank 54, action items 24, Team and
# workload 20 each; My work is no screen of the app any more), under the keys the app asks
# for. An entry: a method name, or a tuple
# of it, its positional arguments and, last, a dict of its keyword arguments.
DIRECTORY_WARM_SECONDS = 900   # a directory read-ahead identity's life


DIRECTORY_WARM_MOST = 60       # employees read ahead beyond the recent sessions


# Comma-separated Entra object ids kept perpetually warm (doors, page cache, hot cache)
# regardless of 4h cookie expiry; falls back to PLX_FULL_READERS + PLX_FULL_MAIL_READERS
# unless explicitly set to "off"/"none".
PILOT_READERS_ENV = "PLX_WARM_PILOT_READERS"


KEPT_LATE_PAGE = 100           # the late list's first page as the app's shell asks it


CAPTURE_ALARM_SECONDS = 30   # the stale-capture alarm read at most this often a process


# The served data's freshness with no record's own sources (Home, the sidebar's Home read, the
# late list, Trust) is the same for every reader: read at most this often a process. It was
# most of a kept Home's CPU (each visit parsed the capture ledger's failures again), and every
# page's sidebar asks Home.
FRESHNESS_SECONDS = 10


SERVED_STORE_SECONDS = 5     # Postgres's store meta read at most this often a process


PG_META_KEYS = ("built_at", "freshness", "content_digest")


SCREENS_AHEAD_WORKERS = 1   # the API's own; the warm-up process runs WARM_READ_WORKERS


SCREENS_AHEAD = ("_home_served", "home_needs", ("late_list", {"offset": 0, "limit": 100}),
                 ("briefing", {"since_visit": False}), "_briefing_pages_ahead", "_home_pages_ahead", "_sidebar_served", "_late_trails_ahead",
                 "my_work", "autopilot_area", "autopilot_prepared_list", "assist_drafts",
                 "suggestions", "approvals_queue", "reply_triage", "upcoming_meetings",
                 ("answer_bank", None), "_insights_ahead", ("my_action_items", None),
                 ("weekly_review", None), "workload", "team_view")
# the screens read ahead told whether the reader is a directory employee with no session
# (``later``): what only a signed-in reader is read ahead for
AHEAD_LATER = frozenset({"_home_pages_ahead", "_insights_ahead"})
# a screen read ahead that answered "still reading" is read again this often, for at most
# this long (``WorkspaceBackend._screens_ahead``)
SCREENS_AGAIN_SECONDS = 10.0
SCREENS_AGAIN_MOST = 600.0


STYLE_ANSWER_MARGIN = 15.0   # seconds a document gather leaves for making the draft


# The main screens whose kept copy's access check the access worker runs once before it
# serves (``_prewarm_kept_checks``), by the keys ``_serving`` keeps them under.
ACCESS_TOUCH_SECONDS = 60   # a reader's request scope opened ahead after an inputs change


# an agent reply's shaping (its gated facts and trail) is waited for this long; past it the
# reply is shaped once more without reading a trail (``_agent_ask``)
SHAPE_SECONDS = READ_TIMEOUT_SECONDS


MEMORY_DECIDE_SECONDS = 3.0   # one ask of the read policy for memory (background, or the tool)


SHAPE_WAIT_FACTOR = 3   # past that, the bare shaping or the slow one waited for this many times as long


PREWARM_SCREENS = (("home_needs",), ("home",), ("home", "alerts"), ("late", 0, 100), ("briefing", False),
                   ("sidebar",),
                   ("autopilot",), ("autopilot_drafts",), ("assist_drafts", False), ("assist_drafts", False, "mine"),
                   ("suggestions",), ("approvals",), ("replies",),
                   ("meetings",), ("my_work",), ("workload",), ("team",))


def _people_exclusion() -> Any:
    from .feedback import exclusion
    return exclusion()


def _iso(at: float) -> str:
    """A kept page's read time as the pages state it (UTC, to the second)."""
    return datetime.fromtimestamp(at, timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z")


def _clean_text(text: str, guard: Any) -> str:
    """``text`` without excluded people's addresses and ids (``feedback.clean``); with the
    exclusion undecidable, every address and id goes."""
    from .feedback import clean
    return clean(text, guard, len(text) + 1) or ""


# ---- the backend ---------------------------------------------------------------------

STOP_JOIN_SECONDS = 20   # every worker thread joined within this, together, at a stop
