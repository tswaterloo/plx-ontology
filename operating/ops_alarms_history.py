"""The alarm episodes of the last ``KEEP_HOURS`` (12-15): every incident that closed, by key,
with when it opened and closed and its level. The alarm state keeps only the newest 20
recovered incidents, too few to tell a recurring alarm from a new one; the release gate
(``operating.release_gate``) reads this history from the status to judge whether an alarm
that opened after a deploy is the release's doing or one that was already coming and going.

Kept in the alarm state and the status under ``KEY``: ``{"since": <first pass that kept
history>, "episodes": {key: [{"opened_at", "closed_at", "level"}, ...]}}``. ``since`` says how
far back the history reaches, so a reader never takes a short history for a quiet one.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Mapping, Optional

KEY = "history"
KEEP_HOURS = 48


def _parse(value: Any) -> Optional[datetime]:
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else None


def update(prior: Any, held: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    """``prior`` (the history before this pass) with this pass's closed incidents
    (``held["recovered"]``, those with a ``closed_at``) added once each, older ones pruned."""
    prior = prior if isinstance(prior, Mapping) else {}
    since = prior.get("since") if _parse(prior.get("since")) else now.isoformat()
    episodes: dict[str, list[dict[str, Any]]] = {
        k: [dict(e) for e in v if isinstance(e, Mapping)]
        for k, v in (prior.get("episodes") or {}).items() if isinstance(v, list)}
    for inc in held.get("recovered") or ():
        key, opened, closed = inc.get("key"), inc.get("opened_at"), inc.get("closed_at")
        if not isinstance(key, str) or _parse(opened) is None or _parse(closed) is None:
            continue
        mine = episodes.setdefault(key, [])
        if not any(e.get("opened_at") == opened for e in mine):
            mine.append({"opened_at": opened, "closed_at": closed, "level": inc.get("level")})
    cut = now - timedelta(hours=KEEP_HOURS)
    kept = {}
    for key, rows in episodes.items():
        rows = sorted((e for e in rows if (_parse(e.get("closed_at")) or now) >= cut),
                      key=lambda e: str(e.get("opened_at")))
        if rows:
            kept[key] = rows
    return {"since": since, "episodes": kept}
