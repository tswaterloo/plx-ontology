"""Does a prepared item still stand on what it read? (walk 12-01: a 6-day-old Assist piece still
proposed asking QC to release two batches QC had released days after it was prepared.)

An item names the records it rests on by their versioned handles (``scheme://source-row@<capture>-<n>``:
what a read returned, what a plan named, what a change cites). A record changes only by a new captured
version (``ontology.object_versions``: a new row only when the captured content changed), so the check is
the same for every kind of item: for each record it cites, the version in force when the item was prepared
against the version in force now, compared on the values the ontology reads from them
(``ontology.object_values``). The systems' own write stamps (``ontology_tools_changes.STAMPS``, the one
definition ``plx.changes`` uses) never count as a change by themselves.

The answer is per item: ``holds`` (every cited record is as it was), ``changed`` (each record that moved,
with its changed properties; a value is shown only when it carries no marking, else only that it
changed) or ``unchecked`` (the check could not run: said, never taken for ``holds``). Messages and files
(mail, Teams, SharePoint) are not versioned records and are not judged here."""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

LOG = logging.getLogger(__name__)

# a captured record version: the source row, then ``@`` the capture's 16-hex stamp and its sequence
VERSIONED = re.compile(r"[a-z][a-z0-9+.-]*://[^\s\"'<>]+?@[0-9a-f]{16}-\d+(?![\d])")
_SPLIT = re.compile(r"^(.+)@[0-9a-f]{16}-\d+$")


def cited_records(values: Iterable[Any]) -> list[str]:
    """The versioned record handles anywhere in ``values`` (a piece's plan records, reads, tool calls,
    proposals, to-dos), in first-seen order."""
    seen: dict[str, None] = {}
    for value in values:
        text = value if isinstance(value, str) else json.dumps(value, default=str)
        for handle in VERSIONED.findall(text):
            seen.setdefault(handle, None)
    return list(seen)


def _when(value: Any) -> dt.datetime | None:
    if isinstance(value, dt.datetime):
        return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)
    if isinstance(value, str) and value:
        try:
            got = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return got if got.tzinfo else got.replace(tzinfo=dt.timezone.utc)
    return None


def _in_force(versions: Sequence[tuple[str, dt.datetime | None, dt.datetime | None]],
              at: dt.datetime) -> str | None:
    """The handle of the version recorded at or before ``at`` and not superseded by then."""
    for handle, start, end in versions:
        if start is not None and start <= at and (end is None or end > at):
            return handle
    return None


def _marks(text: Any) -> frozenset[str]:
    try:
        got = json.loads(text) if isinstance(text, str) and text else []
    except ValueError:
        return frozenset({"unreadable"})    # never held: the value is never shown
    return frozenset(str(m) for m in got) if isinstance(got, list) else frozenset({"unreadable"})


def _held(held: Optional[Callable[[], Optional[frozenset[str]]]]) -> frozenset[str]:
    if held is None:
        return frozenset()
    try:
        return frozenset(held() or ())
    except Exception as exc:  # noqa: BLE001 - undecidable: nothing held, marked values not shown
        LOG.warning("premise check: the reader's markings could not be read: %s: %s", type(exc).__name__, exc)
        return frozenset()


def check(pg: Any, items: Mapping[Any, tuple[Sequence[str], Any]],
          held: Optional[Callable[[], Optional[frozenset[str]]]] = None) -> dict[Any, dict[str, Any]]:
    """``items``: key -> (the versioned handles it cites, when it was prepared). Returns key ->
    ``{"status": "holds" | "changed" | "unchecked", "changed": [...], "checked_at": iso, "reason"?}``.
    An item that cites no versioned record holds (nothing here can have moved under it). ``held``: the
    reader's markings, asked only when a marked value changed (None, or no answer: such values are not
    shown, only that the property changed)."""
    from operating.ontology_tools_changes import STAMPS
    now = dt.datetime.now(dt.timezone.utc)
    out: dict[Any, dict[str, Any]] = {}
    bases: dict[str, None] = {}
    for key, (handles, _since) in items.items():
        for handle in handles:
            m = _SPLIT.match(handle)
            if m:
                bases.setdefault(m.group(1), None)
    if not bases:
        return {key: {"status": "holds", "changed": [], "checked_at": now.isoformat()} for key in items}
    try:
        lo = [b + "@" for b in bases]
        hi = [b + "A" for b in bases]     # '@' + 1: every version of the row, by the index (C collation)
        rows = pg.execute(
            "SELECT b.base, v.object_id, v.l1_handle, v.recorded_at, v.superseded_at "
            "FROM unnest(%s::text[], %s::text[], %s::text[]) AS b(base, lo, hi) "
            "JOIN ontology.object_versions v ON v.l1_handle >= b.lo AND v.l1_handle < b.hi",
            (list(bases), lo, hi)).fetchall()
        chains: dict[str, dict[str, list[tuple[str, dt.datetime | None, dt.datetime | None]]]] = {}
        for base, oid, handle, recorded, superseded in rows:
            chains.setdefault(base, {}).setdefault(oid, []).append((handle, _when(recorded), _when(superseded)))
        oids = sorted({oid for per in chains.values() for oid in per})
        values: dict[str, dict[str, dict[str, list[tuple[str, bool]]]]] = {}
        labels: dict[str, tuple[str, str]] = {}
        if oids:
            for oid, prop, value, marks, handle in pg.execute(
                    "SELECT object_id, property, value, markings, l1_handle FROM ontology.object_values "
                    "WHERE object_id = ANY(%s)", (oids,)).fetchall():
                values.setdefault(oid, {}).setdefault(handle, {}).setdefault(prop, []).append(
                    (value, _marks(marks)))
            for oid, rtype, label in pg.execute(
                    "SELECT record_id, type, label FROM biz.records WHERE record_id = ANY(%s)", (oids,)).fetchall():
                labels[oid] = (rtype, label or "")
    except Exception as exc:  # noqa: BLE001 - said on every item, never taken for "holds"
        LOG.warning("premise check could not run: %s: %s", type(exc).__name__, exc)
        return {key: {"status": "unchecked", "changed": [], "checked_at": now.isoformat(),
                      "reason": "The records it rests on could not be re-read just now."} for key in items}

    grant: list[frozenset[str]] = []      # the reader's markings, asked once, when first needed
    for key, (handles, since_raw) in items.items():
        since = _when(since_raw)
        mine = {m.group(1) for h in handles if (m := _SPLIT.match(h))}
        if since is None:
            out[key] = {"status": "unchecked", "changed": [], "checked_at": now.isoformat(),
                        "reason": "When it was prepared is not known."}
            continue
        changed: list[dict[str, Any]] = []
        for base in sorted(mine):
            for oid, versions in sorted((chains.get(base) or {}).items()):
                was, is_now = _in_force(versions, since), _in_force(versions, now)
                if was is None or is_now is None or was == is_now:
                    continue        # not captured then (nothing to compare), or the same version
                before = (values.get(oid) or {}).get(was) or {}
                after = (values.get(oid) or {}).get(is_now) or {}
                fields = []
                for prop in sorted(set(before) | set(after)):
                    if prop in STAMPS:
                        continue
                    b = sorted(before.get(prop) or [], key=lambda x: str(x[0]))
                    a = sorted(after.get(prop) or [], key=lambda x: str(x[0]))
                    if [v for v, _ in b] == [v for v, _ in a]:
                        continue
                    marks = frozenset().union(*(m for _, m in b + a))
                    if marks and not grant:
                        grant.append(_held(held))
                    shown = not marks or marks <= grant[0]
                    fields.append({"name": prop,
                                   "before": ", ".join(str(v) for v, _ in b if v not in (None, "")) if shown else None,
                                   "after": ", ".join(str(v) for v, _ in a if v not in (None, "")) if shown else None,
                                   "shown": shown})
                if not fields:
                    continue        # a new capture with no value the ontology reads changed
                start = next((s for h, s, _e in versions if h == is_now), None)
                rtype, label = labels.get(oid, ("", ""))
                changed.append({"record_id": oid, "type": rtype, "label": label,
                                "changed_at": start.isoformat() if start else None, "fields": fields})
        out[key] = {"status": "changed" if changed else "holds", "changed": changed,
                    "checked_at": now.isoformat()}
    return out
