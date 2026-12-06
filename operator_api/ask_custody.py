"""A source's chain of custody, in a few plain lines from what is on record (no guessing).

The sources list under an answer says where a number came from; this says it was not altered
on the way. For a record or a message the reader has opened (``backend.source``: their door
already passed), it reads:

* when its own system created it and last changed it: the record's own stamps, as the
  ontology declares them (``ontology_tools_changes.CREATED``,
  ``active_population.EDIT_TIME_PROPS``); a mail's send and receive times and the mailbox it
  was received in (the mail capture's own fields);
* when Workbench first copied it (``ontology.objects.first_recorded_at``) and whether it has
  changed since: the versions recorded for it (``ontology.object_versions``), each a changed
  copy of the source row.

A line whose fact is not on record is left out, never guessed. A history that cannot be read
is said in one line and logged. The app adds when the answer read it (the step and time) and,
for a calculated figure, what it was worked out from."""
from __future__ import annotations

import datetime as dt
import logging
from typing import Any, Mapping, Optional

LOG = logging.getLogger("operator_api.ask_custody")

SYSTEM_WORDS = {"BC": "Business Central", "Sage": "Sage 300", "Portal": "Portal",
                "FileMaker": "FileMaker", "MC": "Mission Control"}
# the mail capture's own fields (integrations/capture_mail): never a guess at what a field is
MAIL_SENT, MAIL_RECEIVED, MAIL_FROM, MAIL_BOX = ("row.sent_at", "row.received_at", "row.from",
                                                 "row.mailbox_upn")


def _when(raw: Any, time_too: bool) -> Optional[str]:
    """``raw`` (an ISO date or time; a naive time is UTC as the systems write it) in business
    time: "30 Sep 2026", or "30 Sep 2026, 1:06 PM ET"."""
    from zoneinfo import ZoneInfo
    from operating.time_window import BUSINESS_TZ
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        at = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if len(s) <= 10:
        return f"{at.day} {at:%b %Y}"       # a day: that calendar day
    if at.tzinfo is None:
        at = at.replace(tzinfo=dt.timezone.utc)
    local = at.astimezone(ZoneInfo(BUSINESS_TZ))
    if not time_too:
        return f"{local.day} {local:%b %Y}"
    hour = local.hour % 12 or 12
    return f"{local.day} {local:%b %Y}, {hour}:{local:%M} {'AM' if local.hour < 12 else 'PM'} ET"


def _first(fields: Mapping[str, Any], names: tuple[str, ...]) -> Optional[str]:
    return next((str(fields[n]) for n in names if str(fields.get(n) or "").strip()), None)


def copies(backend: Any, handle: str) -> Optional[dict[str, Any]]:
    """When Workbench first recorded the record ``handle`` is a version of, and how many
    versions it has recorded since: ``{"first", "versions", "last"}``; None when the store
    holds no record for it. Raises when the store cannot be read."""
    pg = getattr(backend, "pg", None)
    if not callable(pg):
        raise RuntimeError("no record store")
    with pg().connection() as conn:
        rows = conn.execute(
            "SELECT o.first_recorded_at, "
            "(SELECT count(*) FROM ontology.object_versions x WHERE x.object_id = o.object_id), "
            "(SELECT max(x.recorded_at) FROM ontology.object_versions x "
            " WHERE x.object_id = o.object_id) "
            "FROM ontology.objects o WHERE o.object_id IN "
            "(SELECT v.object_id FROM ontology.object_versions v WHERE v.l1_handle = %s)",
            (handle,)).fetchall()
    if not rows:
        return None
    return {"first": min(str(r[0]) for r in rows), "versions": max(int(r[1] or 0) for r in rows),
            "last": max(str(r[2] or r[0]) for r in rows)}


def trail(backend: Any, handle: str, system: str, fields: Optional[Mapping[str, Any]]
          ) -> list[str]:
    """The plain custody lines of the source ``handle`` (module docstring), oldest first."""
    from operating.active_population import EDIT_TIME_PROPS
    from operating.ontology_tools_changes import CREATED
    f = dict(fields or {})
    where = SYSTEM_WORDS.get(system, system)
    out: list[str] = []
    if handle.startswith("graph-mail://"):
        sent = _when(f.get(MAIL_SENT), True)
        who = str(f.get(MAIL_FROM) or "").strip()
        if sent:
            out.append(f"Sent {sent}" + (f" by {who}" if who else ""))
        got = _when(f.get(MAIL_RECEIVED), True)
        box = str(f.get(MAIL_BOX) or "").strip()
        if got:
            out.append(f"Received {got}" + (f" in {box}'s mailbox" if box else ""))
    else:
        made = _when(_first(f, CREATED), False)
        if made:
            out.append(f"Created in {where} on {made}")
        changed = _when(_first(f, EDIT_TIME_PROPS), False)
        if changed:
            out.append(f"Last changed in {where} on {changed}")
    try:
        got_copies = copies(backend, handle)
    except Exception as error:  # noqa: BLE001 - said on the page, logged
        LOG.warning("ask custody: copies not read (%s)", type(error).__name__)
        out.append("Its copy history in Workbench could not be read just now.")
        return out
    if got_copies:
        first = _when(got_copies["first"], True)
        n = got_copies["versions"] - 1
        since = "unchanged since" if n <= 0 else (
            f"changed {n} {'time' if n == 1 else 'times'} since, last on "
            f"{_when(got_copies['last'], True)}")
        if first:
            out.append(f"Copied into Workbench on {first}; {since}")
    return out
