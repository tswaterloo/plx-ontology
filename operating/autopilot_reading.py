"""The reading side of the autopilot: visible items, handles, digests, cards and the store
(``operating.autopilot``, which re-exports them)."""

from __future__ import annotations

from collections import Counter
from datetime import datetime
import os
from pathlib import Path
import logging
import re
import sqlite3
from typing import Any, Callable, Iterable, Mapping, Sequence
from .citation_schemes import HANDLE_PREFIX

from .autopilot_records import _iso
from .autopilot_queue import CARD_PREFIX, POOL_PREFIX, Queue

LOG = logging.getLogger(__name__)


# ----------------------------------------------------------------------------- reading side

def visible(queue: Queue, *, reader: str, may_read: Callable[[str], bool],
            held: Iterable[str], decide: Callable[[Sequence[str]], Mapping[str, Any]],
            grants: Mapping[str, Any] | None = None,
            states: Sequence[str] = ("open",), also: Iterable[str] = (),
            pools: Iterable[str] = ()) -> list[dict[str, Any]]:
    """The items this reader may see (module doc), fail closed; ``also``: the ids of
    items passed to them (not theirs: ``mine`` false, ``handed`` true); ``pools``: the
    pooled owners (``autopilot_queue.POOL_PREFIX``) of the roles they are in, whose items
    they may take (``mine`` false, ``pooled`` the owner); each under the same checks of
    their own."""
    from .proactive_commitments import owner_ids
    mine = owner_ids(reader)
    if not mine:
        return []
    grants = grants or {}
    teams = grants.get("teams") or {}
    held_teams = set()
    for oid in mine:
        held_teams.update((grants.get("managers") or {}).get(oid) or ())
    reports = {o for o, t in teams.items() if t in held_teams}
    pooled = {p for p in pools if str(p).startswith(POOL_PREFIX)}
    owners = mine | reports | pooled
    held = set(held)

    candidates: list[dict[str, Any]] = []
    for item in queue.items(owners, states):
        item["mine"] = item["owner"] in mine
        if item["owner"] in pooled:
            item["pooled"] = item["owner"]
        candidates.append(item)
    seen = {i["item_id"] for i in candidates}
    for item_id in dict.fromkeys(also):
        item = None if item_id in seen else queue.item(str(item_id))
        if item is not None and item["state"] in states:
            item.update(mine=False, handed=True)
            candidates.append(item)
    if not candidates:
        return []
    cited_by_id = {item["item_id"]: item_handles(item) for item in candidates}
    all_cited = sorted({h for hs in cited_by_id.values() for h in hs})
    batch_refused: Mapping[str, Any] | None = None
    if all_cited:
        try:
            got = decide(all_cited)
            if isinstance(got, Mapping):
                batch_refused = got
        except Exception:  # noqa: BLE001 - fall back per item so one bad handle never hides others
            batch_refused = None
    else:
        batch_refused = {}

    def readable(item: Mapping[str, Any]) -> bool:
        cited = cited_by_id[item["item_id"]]
        if batch_refused is not None:
            refused: Any = batch_refused
        else:
            try:
                refused = decide(cited) if cited else {}
            except Exception:  # noqa: BLE001 - an undecidable item is not shown
                return False
        return may_show(item, may_read=may_read, held=held, refused=refused, cited=cited)

    return [item for item in candidates if readable(item)]


def visible_one(queue: Queue, item_id: str, *, reader: str, may_read: Callable[[str], bool],
                held: Iterable[str], decide: Callable[[Sequence[str]], Mapping[str, Any]],
                grants: Mapping[str, Any] | None = None,
                states: Sequence[str] = ("open",), also: Iterable[str] = (),
                pools: Iterable[str] = ()) -> dict[str, Any] | None:
    """Single-item equivalent of ``visible``: reads only ``item_id`` from the queue and checks
    only its own audiences, markings, and cited handles (fail closed)."""
    from .proactive_commitments import owner_ids
    mine = owner_ids(reader)
    if not mine:
        return None
    item = queue.item(str(item_id))
    if item is None or item["state"] not in states:
        return None
    grants = grants or {}
    teams = grants.get("teams") or {}
    held_teams = set()
    for oid in mine:
        held_teams.update((grants.get("managers") or {}).get(oid) or ())
    reports = {o for o, t in teams.items() if t in held_teams}
    pooled = {p for p in pools if str(p).startswith(POOL_PREFIX)}
    owners = mine | reports | pooled
    if item["owner"] in owners:
        item["mine"] = item["owner"] in mine
        if item["owner"] in pooled:
            item["pooled"] = item["owner"]
    elif item["item_id"] in set(also):
        item.update(mine=False, handed=True)
    else:
        return None
    cited = item_handles(item)
    try:
        refused = decide(cited) if cited else {}
    except Exception:  # noqa: BLE001 - an undecidable item is not shown
        return None
    return item if may_show(item, may_read=may_read, held=set(held), refused=refused, cited=cited) else None


def audiences_readable(
    audiences: Iterable[Any],
    may_read: Callable[[str], bool],
    *,
    mail_handle_groups: Optional[Sequence[Sequence[str]]] = None,
) -> bool:
    """True when a reader satisfies an item's audience list (fail closed).

    Non-mail audiences (Teams chats, Mission Control scopes, record audiences) are
    always conjunctive: every one must be readable. ``mail:*`` audiences are disjunctive
    (``any``) ONLY when ``mail_handle_groups`` is present and non-empty (meaning
    ``citations_readable`` enforces every individual email reading group across
    co-recipient copies); without ``mail_handle_groups`` (e.g. multi-email queue items),
    every ``mail:*`` audience must be readable (fail closed)."""
    has_groups = bool(mail_handle_groups and any(g for g in mail_handle_groups))
    if not has_groups:
        return all(may_read(a) for a in audiences)
    mail_auds: list[str] = []
    other_auds: list[str] = []
    for a in audiences:
        if isinstance(a, str) and a.startswith("mail:"):
            mail_auds.append(a)
        else:
            other_auds.append(a)
    if other_auds and not all(may_read(a) for a in other_auds):
        return False
    if mail_auds and not any(may_read(a) for a in mail_auds):
        return False
    return True


def citations_readable(
    cited: Sequence[str],
    refused: Any,
    *,
    mail_handle_groups: Optional[Sequence[Sequence[str]]] = None,
) -> bool:
    """True when every cited source is readable by this reader (fail closed).

    When ``mail_handle_groups`` is provided (one handle list per email reading, holding
    each participating mailbox's Graph copy of that same message), a reader satisfies an
    email reading if at least one of its mailbox copies is allowed (``refused[h] is None``).
    Every reading group must have at least one allowed handle, and every cited handle
    outside those email groups (Teams chats, ERP/BC/Portal records, legacy items) must
    individually be allowed."""
    if not cited:
        return True
    if not isinstance(refused, Mapping):
        return False
    groups = [
        [str(h) for h in g if h]
        for g in (mail_handle_groups or ())
        if isinstance(g, (list, tuple)) and any(g)
    ]
    if not groups:
        return all(h in refused and refused[h] is None for h in cited)
    for grp in groups:
        if not any(h in refused and refused[h] is None for h in grp):
            return False
    grouped = {h for grp in groups for h in grp}
    return all(h in refused and refused[h] is None for h in cited if h not in grouped)


def may_show(item: Mapping[str, Any], *, may_read: Callable[[str], bool], held: Iterable[str],
             refused: Any, cited: Sequence[str]) -> bool:
    """The door for one item (a queue item or an Assist matter): audiences readable,
    every marking held, and every cited source decided readable (``refused`` maps each
    handle to None); anything else, or anything undecidable, is not shown (fail closed)."""
    try:
        if not audiences_readable(
            item["audiences"],
            may_read,
            mail_handle_groups=item.get("mail_handle_groups"),
        ):
            return False
        if not set(item["markings"]) <= set(held):
            return False
        return citations_readable(
            cited,
            refused,
            mail_handle_groups=item.get("mail_handle_groups"),
        )
    except Exception:  # noqa: BLE001 - an undecidable item is not shown, said in the log
        LOG.warning("an item's door could not be decided: not shown", exc_info=True)
        return False


_CITED = re.compile(HANDLE_PREFIX)


def item_handles(item: Mapping[str, Any]) -> list[str]:
    """Every citation of an item: its ``citations`` and any handle its prepared work or
    event names (an item stored before the list was whole kept only its first 40)."""
    out = list(item.get("citations") or ())

    def walk(value: Any) -> None:
        if isinstance(value, str):
            if _CITED.match(value):
                out.append(value)
        elif isinstance(value, Mapping):
            for v in value.values():
                walk(v)
        elif isinstance(value, (list, tuple)):
            for v in value:
                walk(v)
    walk(item.get("body") or {})
    return list(dict.fromkeys(out))


def digest(items: Sequence[Mapping[str, Any]], now: datetime) -> dict[str, Any]:
    """A person's daily digest: counts per autopilot, items due today, nudges for items
    past due (oldest first)."""
    stamp = _iso(now)
    by = Counter(i["autopilot"] for i in items)
    late = sorted((i for i in items if i["due_at"] < stamp), key=lambda i: i["due_at"])
    today = [i for i in items if i["due_at"][:10] == stamp[:10]]
    from . import autopilot_work as aw
    from . import mc_digest as md
    return {"open": len(items), "by_autopilot": dict(sorted(by.items())),
            "due_today": len(today), "brief": aw.brief(items, now),
            "mc_approvals": md.digest(items, now),
            "nudges": [{"item_id": i["item_id"], "title": i["title"], "due_at": i["due_at"],
                        "text": f"Waiting since {i['created_at'][:16].replace('T', ' ')} UTC: "
                                f"{i['title']}"} for i in late[:20]]}


def card_of(item: Mapping[str, Any]) -> dict[str, Any] | None:
    """The item's drafted message as a card ``card_actions.ActionDesk`` accepts (sent only
    through its preview and the owner's confirm); None without an email draft."""
    work = (item.get("body") or {}).get("prepared") or {}
    draft = work.get("draft") or {}
    to = [t.get("address") for t in draft.get("to") or () if t.get("address")]
    cites = [c for c in item.get("citations") or () if isinstance(c, str)]
    if draft.get("channel") not in ("email", "mail") or not to or not cites:
        return None
    return {"id": CARD_PREFIX + item["item_id"], "headline": str(item.get("title"))[:300],
            "subject": {"label": str(draft.get("subject") or item.get("title"))[:200]},
            "action": {"text": ""},
            "draft": {"channel": "email", "to": {"address": to[0], "source": cites[0]},
                      # a reply's other recipients, as the person answers (``reply_all``):
                      # each is checked again like any recipient when the card is previewed
                      "also_to": to[1:], "cc": [t.get("address") for t in draft.get("cc") or ()
                                                if isinstance(t, Mapping) and t.get("address")],
                      "subject": draft.get("subject"), "body": draft.get("body"), "facts": []},
            "teams_draft": None, "playbook": True}


def write_spec(item: Mapping[str, Any]) -> dict[str, Any] | None:
    """The item's dry-run write intent spec for ``WriteDesk.prepare`` (by the autopilot)."""
    work = (item.get("body") or {}).get("prepared") or {}
    spec = work.get("write")
    if not isinstance(spec, Mapping) or not item.get("citations"):
        return None
    return {**spec, "citations": list(item["citations"])[:20]}


def _plain(summary: dict[str, Any]) -> dict[str, Any]:
    return {k: dict(v) if isinstance(v, Counter) else v for k, v in summary.items()}


# ----------------------------------------------------------------------------- store

# Which store a replay or score reads (``_store``): the SQLite generation file alone, or the
# Postgres ontology the API reads in mode 1 (current to the last delta layer applied).
STORE_SOURCES = ("sqlite", "postgres")


def _store(path: str, source: str | None = None) -> Any:
    """The store at ``path`` (``proactive_engine._Store``, its reads through
    ``proactive_engine._connect``). ``source``: ``"postgres"`` turns on the API's mode 1
    (``PLX_ONTOLOGY_PG=1``) in this process, so every read runs on Postgres through the
    compat layer (``operating.pg.sqlite_compat``) when Postgres holds the generation at
    ``path``; ``"sqlite"`` turns it off, so only the file is read; None: as the environment
    says. The store opened must be the one asked for: Postgres not serving that
    generation (not loaded, a load in progress, unreachable) is ``store_source_mismatch``,
    never a quiet read of the older SQLite file."""
    from ontology import store as ostore
    from . import proactive_engine as pe
    from .pg import ontology_reader
    if source is not None and source not in STORE_SOURCES:
        raise ValueError(f"unknown store source {source!r}")
    if source == "postgres" and not ontology_reader.enabled():
        os.environ[ontology_reader.ENV] = "1"
    elif source == "sqlite":
        if ontology_reader.pg_only():
            raise ostore.StoreError("store_source_mismatch", "postgres_only")
        os.environ.pop(ontology_reader.ENV, None)
    st = pe._Store(Path(path), threads=4)
    if source is not None and store_source(st)["store"] != source:
        st.close()
        raise ostore.StoreError("store_source_mismatch", f"{source}_not_served")
    return st


def store_source(st: Any) -> dict[str, Any]:
    """Which store ``st`` reads and what it held when opened (a SQLite generation's content
    digest; Postgres: its generation's digest and data version), for a result's
    provenance."""
    return {"store": "sqlite" if isinstance(st.conn, sqlite3.Connection) else "postgres",
            "stamp": st.digest}
