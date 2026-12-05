"""Which POSTs only read and which writes leave which screens current (moved out of app.py)."""
from __future__ import annotations

from typing import Optional


# POST routes that change nothing the reader's screens show until they finish on their own
# terms (the Ask counts its answer as a write itself; warming, parsing, dry-runs, previews,
# filtered reads and exports are read-only)
READ_POSTS = frozenset({
    "/api/ask", "/api/ask/files", "/api/ask/warm", "/api/ask/optionality/resolve", "/api/mcp",
    "/api/assist/workflows/parse", "/api/assist/workflows/dry-run",
    "/api/statement/read", "/api/charts/file", "/api/export/xlsx",
    "/api/actions/preview", "/api/watch/rules/compile", "/api/templates/propose",
})


def _is_read_post(path: str) -> bool:
    """True for POST endpoints that perform no persistent state mutation visible on screens."""
    if path in READ_POSTS:
        return True
    if path.startswith("/api/view-as/"):
        return True
    if path.startswith("/api/assist/workflows/") and path.endswith("/dry-run"):
        return True
    if path.startswith("/api/insights/") and path.endswith("/filtered"):
        return True
    return False


# Writes that change only some of the reader's screens (the first part of a screen's name,
# ``WorkspaceBackend._serving``); every other write leaves none of them current. Home marks
# the briefing seen on each visit: its "new since your visit" marks and counts move; My work,
# Autopilot, the suggestion cards (made from the open alerts, never from the visit) and the
# rest stay current.
WRITE_SCREENS: dict[str, frozenset[str]] = {
    "/api/briefing/seen": frozenset({"briefing", "briefing_items", "home"}),
    "/api/home/item-state": frozenset({"home_needs", "home", "briefing", "briefing_items", "assist_drafts"}),
}
_ASSIST_WORKFLOW_SCREENS = frozenset({"assist_drafts", "autopilot", "autopilot_drafts", "home_needs"})
# Mapping from WorkspaceBackend screen name -> _HotReadCache path prefixes invalidated on write.
_SCREEN_HOT_PATHS: dict[str, tuple[str, ...]] = {
    "home": ("/api/home", "/api/home/bundle"),
    "home_needs": ("/api/home/needs", "/api/home/bundle"),
    "briefing": ("/api/briefing",),
    "briefing_items": ("/api/briefing/items",),
    "sidebar": ("/api/sidebar",),
    "late": ("/api/late",),
    "assist_drafts": ("/api/autopilot/drafts", "/api/assist/workflows", "/api/assist/jobs"),
    "autopilot": ("/api/autopilot", "/api/assist/workflows"),
    "autopilot_drafts": ("/api/autopilot/drafts",),
    "meetings": ("/api/brief/meetings",),
    "team": ("/api/team",),
    "workload": ("/api/workload",),
    "suggestions": ("/api/suggestions",),
    "approvals": ("/api/approvals",),
    "replies": ("/api/replies",),
}


def _write_screens_for(path: str) -> Optional[frozenset[str]]:
    """Return the subset of screen names affected by a write to ``path``, or None for all."""
    exact = WRITE_SCREENS.get(path)
    if exact is not None:
        return exact
    if path.startswith((CHAT_WRITES, ASK_RUN_WRITES)):
        return frozenset()
    if path == "/api/insights" or path.startswith("/api/insights/"):
        return frozenset()
    if path == "/api/saved" or path.startswith("/api/saved/"):
        return frozenset({"sidebar"})
    if path == "/api/home/layout":
        return frozenset({"home"})
    if path == "/api/ask/drafts" or path.startswith("/api/ask/drafts/"):
        return frozenset()
    if path == "/api/artifacts" or path.startswith("/api/artifacts/"):
        return frozenset()
    if path == "/api/templates" or path.startswith("/api/templates/"):
        return frozenset()
    if path == "/api/assist/workflows" or path.startswith("/api/assist/workflows/"):
        return _ASSIST_WORKFLOW_SCREENS
    return None


def _hot_paths_for_screens(screens: frozenset[str]) -> tuple[str, ...]:
    out: list[str] = []
    for name in screens:
        out.extend(_SCREEN_HOT_PATHS.get(name, ()))
    return tuple(dict.fromkeys(out))
# Renaming, pinning or deleting an Ask conversation changes none of the reader's screens.
CHAT_WRITES = "/api/ask/chats/"
# Explicitly stopping an Ask run changes none of the reader's screens.
ASK_RUN_WRITES = "/api/ask/runs/"
