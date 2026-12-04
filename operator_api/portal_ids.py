"""The ids a cited Portal row opens the live Portal by, read from the ontology.

The live Portal and the copy the Workbench reads are two databases (``ontology/source_links.json``
``systems.portal._pages``): a gold row's own id is the copy's, so a page is opened by an id
FileMaker issued, which both hold. ``source_links.portal_page`` names, per table, where that id
is: the handle's key, a property of the row (``field``, e.g. ``fm_generated_po_id`` of a Portal
purchase order), or the FileMaker row that is the same record (``twin``: the one current row of
that binding holding the same code, e.g. the FileMaker batch of a batch record, the rule the
Portal's own batch page uses). The evidence row read in a session rarely carries those, so they
are read here, by the record's handle, for every cited Portal row at once.

A twin is taken only when exactly one current row of the twin binding holds the code (none or
several: no link, said by ``portal_page``). A read that fails is logged and returns nothing for
the batch: the rows then open in the app and say why (never a guessed page)."""
from __future__ import annotations

import json
import logging
from typing import Any, Mapping, Optional, Sequence
from urllib.parse import unquote

LOG = logging.getLogger(__name__)


UNREAD = "portal_ids_unread"   # a row whose ids could not be read now (said, never guessed)


def twin_key(binding: str) -> str:
    """The field name a twin's FileMaker id is carried under (``portal_page`` reads it)."""
    return f"twin:{binding}"


def _row(handle: str) -> tuple[Optional[str], Optional[str]]:
    """(table, native key text) of ``api://<schema>.<table>/<key json>@<version>``."""
    if not handle.startswith("api://"):
        return None, None
    rest = handle[len("api://"):].split("#", 1)[0]
    relation, _, key_part = rest.partition("/")
    table = unquote(relation).split(".")[-1].strip().lower() or None
    key_text = unquote(key_part.rsplit("@", 1)[0]) if key_part else ""
    try:
        key = json.loads(key_text)
    except ValueError:
        return table, None
    if not isinstance(key, dict) or not key:
        return table, None
    return table, json.dumps(key, separators=(",", ":"))


def needs(handles: Sequence[str], pages: Mapping[str, Any]
          ) -> dict[str, tuple[str, str, Mapping[str, Any]]]:
    """``{handle: (binding, native_key, page)}`` for each handle whose page reads a row field
    or a twin (a page keyed by the handle's own key needs no read)."""
    out: dict[str, tuple[str, str, Mapping[str, Any]]] = {}
    for h in handles:
        table, nkey = _row(str(h or ""))
        page = pages.get(table or "") if table else None
        if not isinstance(page, Mapping) or nkey is None or page.get("key"):
            continue
        binding = page.get("binding")
        if isinstance(binding, str) and binding and (page.get("field") or page.get("twin")):
            out[h] = (binding, nkey, page)
    return out


def _twin_id(object_id: str) -> Optional[str]:
    """The FileMaker id of a twin object ``<Type>:<binding>:{"id": N}``."""
    parts = object_id.split(":", 2)
    if len(parts) != 3:
        return None
    try:
        key = json.loads(parts[2])
    except ValueError:
        return None
    raw = key.get("id") if isinstance(key, dict) and len(key) == 1 else None
    if isinstance(raw, bool) or not isinstance(raw, (int, str)) or not str(raw).strip():
        return None
    return str(raw).strip()


def read(pg: Any, wanted: Mapping[str, tuple[str, str, Mapping[str, Any]]]
         ) -> dict[str, dict[str, str]]:
    """``{handle: fields}`` for ``wanted`` (``needs``) on the connection ``pg``: the page's
    ``field`` as the row's current value, and its twin's FileMaker id under ``twin_key``."""
    if not wanted:
        return {}
    pairs = sorted({(b, k) for b, k, _ in wanted.values()})
    rows = pg.execute(
        "SELECT o.object_id, o.binding_id, o.native_key FROM ontology.objects o "
        "JOIN unnest(%s::text[], %s::text[]) AS w(binding, nkey) "
        "ON o.binding_id = w.binding AND o.native_key = w.nkey",
        ([b for b, _ in pairs], [k for _, k in pairs])).fetchall()
    object_of = {(str(b), str(k)): str(oid) for oid, b, k in rows}
    props: dict[str, set[str]] = {}
    for b, k, page in wanted.values():
        oid = object_of.get((b, k))
        if not oid:
            continue
        twin = page.get("twin") if isinstance(page.get("twin"), Mapping) else {}
        for name in (page.get("field"), twin.get("own")):
            if isinstance(name, str) and name:
                props.setdefault(oid, set()).add(name)
    values: dict[str, dict[str, str]] = {}
    if props:
        oids = sorted(props)
        got = pg.execute(
            "SELECT object_id, property, normalized FROM ontology.identifiers "
            "WHERE object_id = ANY(%s) AND superseded_at IS NULL "
            "UNION ALL SELECT object_id, property, value::text FROM ontology.object_values "
            "WHERE object_id = ANY(%s) AND superseded_at IS NULL", (oids, oids)).fetchall()
        for oid, prop, val in got:
            text = str(val or "").strip()
            if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
                try:
                    unquoted = json.loads(text)
                    if isinstance(unquoted, str):
                        text = unquoted.strip()
                except ValueError:
                    pass
            if text and prop in props.get(str(oid), ()):
                values.setdefault(str(oid), {}).setdefault(str(prop), text)
    # twins: the one current row of the twin binding holding the same code
    asks: dict[tuple[str, str], set[str]] = {}
    for b, k, page in wanted.values():
        twin = page.get("twin") if isinstance(page.get("twin"), Mapping) else {}
        oid = object_of.get((b, k))
        code = values.get(oid or "", {}).get(str(twin.get("own") or ""))
        if code and twin.get("binding") and twin.get("theirs"):
            raw = code.strip()
            asks.setdefault((str(twin["binding"]), str(twin["theirs"])), set()).update((raw, raw.upper()))
    twins: dict[tuple[str, str, str], list[str]] = {}
    for (tb, kind), codes in asks.items():
        for oid, code in pg.execute(
                "SELECT DISTINCT object_id, normalized FROM ontology.identifiers "
                "WHERE identifier_kind = %s AND normalized = ANY(%s) "
                "AND superseded_at IS NULL AND split_part(object_id, ':', 2) = %s",
                (kind, sorted(codes), tb)).fetchall():
            twins.setdefault((tb, kind, str(code).strip().upper()), []).append(str(oid))
    out: dict[str, dict[str, str]] = {}
    for h, (b, k, page) in wanted.items():
        oid = object_of.get((b, k))
        if not oid:
            continue
        fields = dict(values.get(oid, {}))
        twin = page.get("twin") if isinstance(page.get("twin"), Mapping) else {}
        code = fields.get(str(twin.get("own") or ""))
        if code and twin.get("binding"):
            found = twins.get((str(twin["binding"]), str(twin.get("theirs")), code.strip().upper()), [])
            ids = {i for i in (_twin_id(o) for o in found) if i}
            if len(ids) == 1:
                fields[twin_key(str(twin["binding"]))] = ids.pop()
        if fields:
            out[h] = fields
    return out


def finder(backend: Any) -> Optional[Any]:
    """``ids(handles) -> {handle: fields}`` on the backend's database (None from a call: the
    read failed, logged; the caller marks those rows ``UNREAD``); None without a database."""
    from . import assist_routes
    pool = assist_routes._pool(backend)
    if pool is None:
        return None

    def ids(handles: Sequence[str]) -> Optional[dict[str, dict[str, str]]]:
        from operating import alert_playbooks as ap
        pages = (((ap.load_links().get("systems") or {}).get("portal") or {}).get("pages")
                 or {})
        wanted = needs(handles, pages)
        if not wanted:
            return {}
        try:
            with pool.connection() as pg:
                got = read(pg, wanted)
                pg.rollback()
            return got
        except Exception:  # noqa: BLE001 - logged; None: the caller says the ids were unread
            LOG.warning("portal ids not read for %d rows", len(wanted), exc_info=True)
            return None

    return ids
