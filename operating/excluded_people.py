"""The people exclusion's rule for a captured record (``integrations.people_exclusion``),
in a module of its own so a reader that applies it (``employee_permissions``,
``ontology_tools_evidence``) imports no tool layer: an integrations module may then import
the permission reader without the import graph reaching back into integrations."""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

# Two of people_graph's resolution states and the Entra object-id shape. They live here, and
# people_graph imports them, so this gate (reached from employee_permissions, which integrations
# import) never imports people_graph and closes no integrations -> operating import cycle.
PERSON, EXTERNAL = "person", "external"
_GUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def strings(value: Any) -> list[str]:
    """Every string inside a captured value (a sender, a membership), shape-agnostic."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        return [s for v in value.values() for s in strings(v)]
    if isinstance(value, (list, tuple)):
        return [s for v in value for s in strings(v)]
    return []


def people_excluded(guard: Any, identities: Iterable[Any]) -> bool:
    """Whether a captured record naming ``identities`` is withheld from every reader now
    by the people exclusion (``integrations.people_exclusion``). A capture keeps what it
    read before a person was excluded, so the guard is re-checked whenever a mail or
    Teams capture is served. An object id is decided always; an address only by a bound
    guard (offline nothing else says whose it is). A missing or unavailable guard
    withholds every record (fail closed)."""
    from integrations.people_exclusion import PeopleExclusion, is_object_id
    if not isinstance(guard, PeopleExclusion) or guard.unavailable:
        return True
    values = {v.strip().lower() for v in strings(list(identities)) if v.strip()}
    # An address is decided by a bound guard or one the attached directory maps.
    return guard.excluded(v for v in values if guard.bound or is_object_id(v)
                          or guard.decides(v))


__all__ = ["guard_clear", "people_excluded", "strings", "tuning_barred"]


def tuning_barred(clear: Any, *named: Any) -> bool:
    """THE bar of tuning, eval sets and learned style or memory (The excluded people's data is kept and shown to the owner, but their emails never feed
    a tuning run, an eval set or what is learned of anyone's style). An item (a message, a
    chat, a meeting: every string inside ``named``, any shape: its sender, recipients,
    members, the mailbox it was read from) is barred unless ``clear`` (identity -> bool:
    ``guard_clear``, or a host's own decider such as ``Exclusion.identity_clear``) clears
    every object id and mail address it names; display names and other words name no one.
    No decider, a raising one, or an item naming no identity at all is barred (fail
    closed)."""
    if not callable(clear):
        return True
    values = [v.strip().lower() for v in strings(list(named)) if v.strip()]
    identities = [v for v in dict.fromkeys(values) if _GUID.match(v) or "@" in v]
    if not identities:
        return True
    try:
        return not all(clear(v) is True for v in identities)
    except Exception:  # noqa: BLE001 - undecidable: barred
        return True


def guard_clear(guard: Any, own_domains: Iterable[str] = ()) -> Any:
    """``tuning_barred``'s decider over a people guard (``PeopleExclusion``, bound or with
    the capture's directory attached): an object id or address the guard decides is clear
    unless it excludes it; an address it cannot decide is clear only outside ``own_domains``
    (an excluded person is one of us); a malformed one never. None for an unusable guard
    (every item barred), and for a capture's guard (``people_capture.IncludingExclusion``,
    which excludes nobody so that capture keeps everything, owner 2026-12-13): it cannot
    tell who is excluded, so it never lifts the bar."""
    from integrations.people_capture import IncludingExclusion
    from integrations.people_exclusion import PeopleExclusion, is_object_id
    if not isinstance(guard, PeopleExclusion) or isinstance(guard, IncludingExclusion) \
            or guard.unavailable:
        return None
    ours = frozenset(d.strip().lower() for d in own_domains if isinstance(d, str))

    def clear(value: str) -> bool:
        if is_object_id(value):
            return not guard.is_excluded(value)
        if value.count("@") != 1 or not value.rsplit("@", 1)[1]:
            return False
        if guard.decides(value):
            return not guard.is_excluded(value)
        domain = value.rsplit("@", 1)[1]
        return not any(domain == d or domain.endswith("." + d) for d in ours)
    return clear
