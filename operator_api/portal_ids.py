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
several: no link, said by ``portal_page``). A record of a kind with no Portal page of its own
(a purchase order's line, a receipt) opens its parent's page when its entry names ``parents``:
the one parent its verified ontology link of that type reaches (``PurchaseOrderLine.line_of``),
whose own page entry says which id opens it; none or several parents give no link. A read that
fails is logged and returns nothing for the batch: the rows then open in the app and say why
(never a guessed page)."""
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


def parent_key(table: str) -> str:
    """The field name the id of a record's parent page (``table``'s) is carried under."""
    return f"parent:{table}"


def parents(page: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The page entry's declared parents (``{"link", "table", "label"}``), in order."""
    got = page.get("parents") if isinstance(page, Mapping) else None
    return [p for p in got if isinstance(p, Mapping) and p.get("link") and p.get("table")] \
        if isinstance(got, list) else []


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
        if isinstance(binding, str) and binding and (page.get("field") or page.get("twin")
                                                     or parents(page)):
            if parents(page):
                # each parent's own entry travels with the page: how its id is read
                page = dict(page, _parent_pages={
                    str(p["table"]): pages.get(str(p["table"])) for p in parents(page)
                    if isinstance(pages.get(str(p["table"])), Mapping)})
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
    parent_ids = _parent_ids(pg, wanted, object_of)
    out: dict[str, dict[str, str]] = {}
    for h, (b, k, page) in wanted.items():
        oid = object_of.get((b, k))
        if not oid:
            continue
        fields = dict(values.get(oid, {}))
        fields.update(parent_ids.get(oid, {}))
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


def _split_object(object_id: str) -> tuple[str, str]:
    """(binding, native key text) of an object id ``<Type>:<binding>:<key json>``."""
    parts = object_id.split(":", 2)
    return (parts[1], parts[2]) if len(parts) == 3 else ("", "")


def _current_values(pg: Any, oids: Sequence[str]) -> dict[str, dict[str, str]]:
    """``{object_id: {property: value}}`` of the current identifiers and values of ``oids``."""
    out: dict[str, dict[str, str]] = {}
    if not oids:
        return out
    got = pg.execute(
        "SELECT object_id, property, normalized FROM ontology.identifiers "
        "WHERE object_id = ANY(%s) AND superseded_at IS NULL "
        "UNION ALL SELECT object_id, property, value::text FROM ontology.object_values "
        "WHERE object_id = ANY(%s) AND superseded_at IS NULL", (list(oids), list(oids))).fetchall()
    for oid, prop, val in got:
        text = str(val or "").strip()
        if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
            try:
                unquoted = json.loads(text)
                if isinstance(unquoted, str):
                    text = unquoted.strip()
            except ValueError:
                pass
        if text:
            out.setdefault(str(oid), {}).setdefault(str(prop), text)
    return out


def _parent_ids(pg: Any, wanted: Mapping[str, tuple[str, str, Mapping[str, Any]]],
                object_of: Mapping[tuple[str, str], str]) -> dict[str, dict[str, str]]:
    """``{object_id: {parent_key(table): id}}``: for each wanted record whose page names
    ``parents``, the id that opens its parent's page, when its verified link of that type
    reaches exactly one object of the parent page's binding (a ``key`` page: that object's
    key; a ``field`` page: its current value). Twins of parents are not followed."""
    asks = [(object_of.get((b, k)), page) for b, k, page in wanted.values() if parents(page)]
    asks = [(o, page) for o, page in asks if o]
    if not asks:
        return {}
    oids = sorted({o for o, _ in asks})
    link_types = sorted({str(p["link"]) for _, page in asks for p in parents(page)})
    reach: dict[tuple[str, str], set[str]] = {}
    for frm, to, lt in pg.execute(
            "SELECT from_object, to_object, link_type FROM ontology.links "
            "WHERE from_object = ANY(%s) AND link_type = ANY(%s) AND tier = 'verified' "
            "AND superseded_at IS NULL", (oids, link_types)).fetchall():
        reach.setdefault((str(frm), str(lt)), set()).add(str(to))
    chosen: dict[str, list[tuple[str, Mapping[str, Any], str]]] = {}
    for o, page in asks:
        for p in parents(page):
            ppage = (page.get("_parent_pages") or {}).get(str(p["table"]))
            tos = reach.get((o, str(p["link"])), set())
            if not isinstance(ppage, Mapping) or len(tos) != 1:
                continue
            to = next(iter(tos))
            if _split_object(to)[0] != ppage.get("binding"):
                continue
            chosen.setdefault(o, []).append((str(p["table"]), ppage, to))
    field_values = _current_values(pg, sorted({to for got in chosen.values()
                                               for _, pp, to in got if pp.get("field")}))
    out: dict[str, dict[str, str]] = {}
    for o, got in chosen.items():
        for table, ppage, to in got:
            value: Optional[str] = None
            if ppage.get("key"):
                try:
                    key = json.loads(_split_object(to)[1])
                except ValueError:
                    key = None
                raw = key.get(ppage["key"]) if isinstance(key, dict) else None
                if isinstance(raw, (int, str)) and not isinstance(raw, bool) and str(raw).strip():
                    value = str(raw).strip()
            elif ppage.get("field"):
                value = field_values.get(to, {}).get(str(ppage["field"]))
            if value:
                out.setdefault(o, {}).setdefault(parent_key(table), value)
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
