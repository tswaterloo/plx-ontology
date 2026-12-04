"""Deterministic link-resolution and Door-v2 column-provenance helpers for curated
business views and communications tables (Wave 32B).

Every helper that attaches a handle (or list of handles) from another record records the
referenced records' ids and link markings on that column (``row.col_reads[col]`` and
``row.col_link_marks[col]``) so Door v2 resolves column-scoped ``needs[col]`` and
``col_objects[col]``: a restricted, excluded, or unreadable target masks ONLY that column
and never leaks into a wider access class or narrows the parent row."""
from __future__ import annotations

import logging
import re
from typing import Any, Callable, Iterable, Mapping, Sequence

_LOG = logging.getLogger(__name__)

_REF_SPLIT = re.compile(r"[\s,;|/()]+")
_LOT_STRIP = re.compile(r"[\s\-/.]+")
_BARE_YEAR = re.compile(r"(?:19|20)\d{2}")
_STRIP_PUNCT = "#:.'\"[]"
_PREFIXES = ("PO#", "PO:", "SO#", "SO:")


def set_col_handle(
    row: Any,
    col: str,
    thing: Any | None,
    link_marks: Iterable[str] = (),
    extra_oids: Iterable[str] = (),
) -> Any | None:
    """Project a single canonical handle into ``row.values[col]`` with full column-scoped
    Door v2 provenance (target members, any intermediate ``extra_oids``, and link markings)."""
    from operating.pg.business_views import _rep_handle

    if thing is None or not thing.rep.handles:
        row.values[col] = None
        return None
    row.values[col] = _rep_handle(thing.rep)
    for rec in thing.members:
        row.read_record(rec.object_id, "*", column=col)
    for oid in extra_oids:
        row.read_record(oid, "*", column=col)
    for lm in set(link_marks) | set(thing.link_marks):
        row.col_link_marks[col].add(lm)
    return thing


def set_col_handles(
    row: Any,
    col: str,
    things: Sequence[Any],
    link_marks: Iterable[str] = (),
    extra_oids: Iterable[str] = (),
) -> list[str]:
    """Project sorted unique canonical handles into ``row.values[col]`` (``text[]``) with
    column-scoped Door v2 provenance for every linked target and intermediate record."""
    from operating.pg.business_views import _rep_handle

    unique: dict[str, Any] = {}
    for t in things:
        if t is not None and t.rep.handles:
            unique[t.rep.object_id] = t
    if not unique:
        row.values[col] = []
        return []
    handles = sorted({_rep_handle(t.rep) for t in unique.values()})
    row.values[col] = handles
    all_marks = set(link_marks)
    for t in unique.values():
        for rec in t.members:
            row.read_record(rec.object_id, "*", column=col)
        all_marks |= set(t.link_marks)
    for oid in extra_oids:
        row.read_record(oid, "*", column=col)
    for lm in all_marks:
        row.col_link_marks[col].add(lm)
    return handles


def single_linked_with_marks(
    ends: Sequence[tuple[str, str]],
    things: Mapping[str, Any],
) -> tuple[Any | None, set[str]]:
    """Pure resolution of ``ends`` -> ``(thing, link_marks)`` when they point to exactly
    one unique canonical ``Thing`` (by ``rep.object_id``); otherwise ``(None, set())``."""
    linked: dict[str, Any] = {}
    marks: set[str] = set()
    for target_oid, lmarks in ends:
        t = things.get(target_oid)
        if t is not None:
            linked[t.rep.object_id] = t
            if lmarks:
                marks.add(lmarks)
    if len(linked) != 1:
        return None, set()
    return next(iter(linked.values())), marks


def resolve_solid_then_lead(
    solid_ends: Sequence[tuple[str, str]],
    lead_ends: Sequence[tuple[str, str]],
    things: Mapping[str, Any],
) -> tuple[Any | None, set[str]]:
    """Resolve solid links first; fall back to lead links only when solid links reach no
    canonical target."""
    thing, marks = single_linked_with_marks(solid_ends, things)
    if thing is not None:
        return thing, marks
    # If solid links pointed to 2+ distinct targets, do not override an explicit conflict with lead
    if any(oid in things for oid, _ in solid_ends):
        return None, set()
    return single_linked_with_marks(lead_ends, things)


def resolve_two_hop_po(
    rl_oids: Sequence[str],
    rl_to_pol: Mapping[str, Sequence[tuple[str, str]]],
    pol_to_po: Mapping[str, Sequence[tuple[str, str]]],
    po_by_id: Mapping[str, Any],
    pol_recs: Mapping[str, Any],
) -> tuple[Any | None, set[str], list[Any]]:
    """Traverse ``ReceiptLine -> PurchaseOrderLine -> PurchaseOrder`` returning
    ``(po_thing, link_marks, intermediate_pol_recs)`` when it reaches exactly one PO."""
    found: dict[str, Any] = {}
    marks: set[str] = set()
    used_pols: dict[str, Any] = {}
    for rl_oid in rl_oids:
        for pol_oid, m1 in rl_to_pol.get(rl_oid, ()):
            for po_oid, m2 in pol_to_po.get(pol_oid, ()):
                po_t = po_by_id.get(po_oid)
                if po_t is not None:
                    found[po_t.rep.object_id] = po_t
                    if m1:
                        marks.add(m1)
                    if m2:
                        marks.add(m2)
                    pol_rec = pol_recs.get(pol_oid)
                    if pol_rec is not None:
                        used_pols[pol_oid] = pol_rec
    if len(found) != 1:
        return None, set(), []
    return next(iter(found.values())), marks, list(used_pols.values())


def norm_upper(val: str | None) -> str:
    """Trim and uppercase a reference code/number."""
    return " ".join((val or "").split()).upper()


def norm_lot(val: str | None) -> str:
    """Compact uppercase lot key (strips spaces, dashes, slashes, dots) for secondary
    normalized matching after exact trimmed match."""
    return _LOT_STRIP.sub("", (val or "").strip().upper())


def extract_ref_tokens(raw: str | None) -> list[str]:
    """Extract deterministic uppercase candidate reference tokens from free-form PO/SO
    reference fields (splitting delimiters and stripping trailing hyphen/slash suffixes)."""
    s = (raw or "").strip()
    if not s:
        return []
    out: list[str] = [s.upper()]
    for part in _REF_SPLIT.split(s):
        t = part.strip(_STRIP_PUNCT)
        if not t:
            continue
        u = t.upper()
        out.append(u)
        trimmed = u.strip("-")
        if trimmed and trimmed != u:
            out.append(trimmed)
        if "-" in trimmed:
            head = trimmed.split("-", 1)[0]
            if len(head) >= 5:
                out.append(head)
        for pfx in _PREFIXES:
            if u.startswith(pfx):
                rest = u[len(pfx):].strip("-" + _STRIP_PUNCT)
                if rest:
                    out.append(rest)
                    joined = pfx[:2] + rest
                    out.append(joined)
                    if "-" in rest:
                        rhead = rest.split("-", 1)[0]
                        if len(rhead) >= 4:
                            out.append(rhead)
                            out.append(pfx[:2] + rhead)
    return list(dict.fromkeys(out))


def build_unique_index(
    things: Iterable[Any],
    props: Sequence[str],
    *,
    normalize: Callable[[str], str] = norm_upper,
    min_len: int = 1,
    require_digit: bool = False,
) -> dict[str, Any]:
    """Map each normalized property value to its unique ``Thing`` (by ``rep.object_id``).
    Values shared by two distinct ``Thing``s are excluded so lookups stay deterministic.
    When ``require_digit`` is true, keys lacking a digit (e.g. ``N/A``, ``NONE``, ``STOCK``)
    and bare 4-digit calendar years (``19xx``/``20xx``) are rejected."""
    from operating.pg.business_views import _text

    raw: dict[str, Any] = {}
    for thing in things:
        rep_id = thing.rep.object_id
        for rec in thing.members:
            for prop in props:
                for cell in rec.cells.get(prop, ()):
                    txt = _text(cell.value)
                    if not txt:
                        continue
                    key = normalize(txt)
                    if len(key) < min_len:
                        continue
                    if require_digit and (not any(ch.isdigit() for ch in key)
                                          or _BARE_YEAR.fullmatch(key)):
                        continue
                    prev = raw.get(key)
                    if prev is None and key not in raw:
                        raw[key] = thing
                    elif prev is not None and prev.rep.object_id != rep_id:
                        raw[key] = None
    return {k: v for k, v in raw.items() if v is not None}


def build_supplier_name_index(things: Iterable[Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build exact-trimmed-lower and ``normalize_name`` unique indexes over supplier things."""
    from ontology.identity_scoring import normalize_name

    exact = build_unique_index(things, ("name",), normalize=lambda s: " ".join(s.split()).lower(), min_len=2)
    norm = build_unique_index(things, ("name",), normalize=normalize_name, min_len=3)
    return exact, norm


def coa_mail_parties(
    rd: Any,
    mail_handles: set[str],
) -> dict[str, tuple[str, list[str], list[str], list[str]]]:
    """Read ``handle -> (email_object_id, suppliers[], customers[], rec_marks[])`` from
    ``biz.emails`` for the given parent email handles (explicitly non-excluded emails only).
    Returns ``{}`` gracefully when ``biz.emails`` is not present yet."""
    if not mail_handles:
        return {}
    from operating.pg import business_views as bv

    pg = getattr(getattr(rd, "conn", None), "_conn", None)
    if pg is None:
        return {}
    try:
        reg = pg.execute("SELECT to_regclass(%s)", (f"{bv.SCHEMA}.emails",)).fetchone()
    except Exception as exc:
        _LOG.debug("coa_mail_parties: skipping biz.emails lookup (%s)", exc)
        return {}
    if not reg or reg[0] is None:
        return {}
    out: dict[str, tuple[str, list[str], list[str], list[str]]] = {}
    handles = sorted(mail_handles)
    for lo in range(0, len(handles), 5000):
        batch = handles[lo:lo + 5000]
        rows = pg.execute(
            f"SELECT handle, object_ids[1], coalesce(suppliers, '{{}}'), "
            f"coalesce(customers, '{{}}'), coalesce(rec_marks, '{{}}') "
            f"FROM {bv.SCHEMA}.emails "
            "WHERE handle = ANY(%s) AND excluded IS FALSE "
            "AND (cardinality(suppliers) > 0 OR cardinality(customers) > 0)",
            (batch,),
        ).fetchall()
        for h, oid, sups, custs, rmarks in rows:
            if h and oid:
                out[h] = (oid, list(sups or ()), list(custs or ()), list(rmarks or ()))
    return out


# --------------------------------------------------------------------------- Pillar 3 comms helpers

_REC_PARTY_SOURCES: tuple[tuple[str, str, str], ...] = (
    ("sales_orders", "customer", "customer_handle"),
    ("sales_invoices", "customer", "customer_handle"),
    ("shipments", "customer", "customer_handle"),
    ("quotes", "customer", "customer_handle"),
    ("receivable_documents", "customer", "customer_handle"),
    ("purchase_orders", "supplier", "supplier_handle"),
    ("receipts", "supplier", "supplier_handle"),
    ("supplier_invoices", "supplier", "supplier_handle"),
)


def apply_attachments_compose(derived: dict[str, str], joins: list[str], schema: str) -> None:
    """Attach parent ``emails`` party/record inheritance directly during ``business_comms._compose``
    so full builds write enriched attachment rows in one pass (zero dead tuples / WAL spike)."""
    joins.append(
        "LEFT JOIN LATERAL ("
        f"SELECT pm.customers, pm.suppliers, pm.records FROM {schema}.emails pm "
        "WHERE strpos(s.handle, '#attachment=') > 0 "
        "AND pm.handle = split_part(s.handle, '#attachment=', 1) "
        "AND pm.excluded IS FALSE LIMIT 1) pm ON true"
    )
    for col in ("customers", "suppliers", "records"):
        derived[col] = (
            f"CASE WHEN coalesce(cardinality(pm.{col}), 0) = 0 THEN s.\"{col}\" "
            f"ELSE ARRAY(SELECT DISTINCT x FROM unnest(coalesce(s.\"{col}\", '{{}}') || pm.{col}) x "
            "WHERE x IS NOT NULL ORDER BY x) END"
        )


def enrich_attachments_from_emails(
    write: Any,
    table: str,
    where: str | None = None,
) -> int:
    """Inherit ``customers[]``, ``suppliers[]``, and union ``records[]`` on ``attachments``
    from each attachment's parent ``emails`` row (matched on exact ``#attachment=`` prefix
    with ``e.excluded IS FALSE`` and no-op ``<@`` skip)."""
    from operating.pg import business_views as bv

    emails_tbl = f"{bv.SCHEMA}.emails"
    if write.execute("SELECT to_regclass(%s)", (emails_tbl,)).fetchone()[0] is None:
        return 0
    scope = f" AND ({where})" if where else ""
    cur = write.execute(
        f"UPDATE {table} t SET "
        "customers = ARRAY(SELECT DISTINCT x FROM unnest(coalesce(t.customers, '{}') || coalesce(e.customers, '{}')) x "
        "WHERE x IS NOT NULL ORDER BY x), "
        "suppliers = ARRAY(SELECT DISTINCT x FROM unnest(coalesce(t.suppliers, '{}') || coalesce(e.suppliers, '{}')) x "
        "WHERE x IS NOT NULL ORDER BY x), "
        "records = ARRAY(SELECT DISTINCT x FROM unnest(coalesce(t.records, '{}') || coalesce(e.records, '{}')) x "
        "WHERE x IS NOT NULL ORDER BY x) "
        f"FROM {emails_tbl} e "
        "WHERE strpos(t.handle, '#attachment=') > 0 "
        "AND e.handle = split_part(t.handle, '#attachment=', 1) "
        "AND e.excluded IS FALSE "
        "AND (cardinality(e.customers) > 0 OR cardinality(e.suppliers) > 0 "
        "OR cardinality(e.records) > 0) "
        "AND NOT (coalesce(e.customers, '{}') <@ coalesce(t.customers, '{}') "
        "AND coalesce(e.suppliers, '{}') <@ coalesce(t.suppliers, '{}') "
        "AND coalesce(e.records, '{}') <@ coalesce(t.records, '{}'))" + scope
    )
    return int(cur.rowcount or 0)


def enrich_sharepoint_files_parties(
    write: Any,
    table: str,
    where: str | None = None,
) -> int:
    """Derive ``customers[]`` and ``suppliers[]`` on ``sharepoint_files`` from each file's
    already-linked ``records[]`` handles. Fail-closed on Door v2 ACL & column classes: only
    unblocked, unmarked, business-family-only rows whose party column has no ``col_classes``
    mark or need contribute parties."""
    from operating import staff_scope
    from operating.pg import business_views as bv

    scope = f" AND ({where})" if where else ""
    write.execute("DROP TABLE IF EXISTS pg_temp.cm_sp_recs, pg_temp.cm_rec_parties")
    write.execute("CREATE TEMP TABLE cm_sp_recs (rec_handle text PRIMARY KEY)")
    need_cur = write.execute(
        f"INSERT INTO cm_sp_recs (rec_handle) "
        f"SELECT DISTINCT rec_h FROM {table} t, LATERAL unnest(t.records) AS rec_h "
        f"WHERE cardinality(t.records) > 0{scope} ON CONFLICT DO NOTHING"
    )
    if not need_cur.rowcount:
        write.execute("DROP TABLE IF EXISTS pg_temp.cm_sp_recs")
        return 0
    write.execute("ANALYZE cm_sp_recs")

    ac_tbl = f"{bv.SCHEMA}.access_classes"
    cc_tbl = f"{bv.SCHEMA}.col_classes"
    if (write.execute("SELECT to_regclass(%s)", (ac_tbl,)).fetchone()[0] is None
            or write.execute("SELECT to_regclass(%s)", (cc_tbl,)).fetchone()[0] is None):
        write.execute("DROP TABLE IF EXISTS pg_temp.cm_sp_recs")
        return 0

    write.execute(
        "CREATE TEMP TABLE cm_rec_parties (rec_handle text NOT NULL, kind text NOT NULL, "
        "party_handle text NOT NULL)"
    )
    families = list(staff_scope.BUSINESS_FAMILIES)
    loaded = 0
    for view_name, kind, party_col in _REC_PARTY_SOURCES:
        fq = f"{bv.SCHEMA}.{view_name}"
        if write.execute("SELECT to_regclass(%s)", (fq,)).fetchone()[0] is None:
            continue
        cols = {
            r[0] for r in write.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = %s AND table_name = %s "
                "AND column_name = ANY(%s)",
                (bv.SCHEMA, view_name, [party_col, "access_class", "col_class"]),
            )
        }
        if not {party_col, "access_class", "col_class"}.issubset(cols):
            continue
        cur = write.execute(
            f"INSERT INTO cm_rec_parties (rec_handle, kind, party_handle) "
            f"SELECT DISTINCT v.handle, %s, v.{party_col} "
            f"FROM cm_sp_recs s JOIN {fq} v ON v.handle = s.rec_handle "
            f"JOIN {ac_tbl} a ON a.id = v.access_class "
            f"JOIN {cc_tbl} cc ON cc.id = v.col_class "
            f"WHERE v.handle IS NOT NULL AND v.{party_col} IS NOT NULL "
            "AND NOT a.blocked "
            "AND cardinality(a.doc_marks) = 0 "
            "AND NOT EXISTS (SELECT 1 FROM unnest(a.rec_marks) m WHERE m <> '[]') "
            "AND cardinality(a.audience_keys) > 0 "
            "AND NOT EXISTS (SELECT 1 FROM unnest(a.audience_keys) k "
            "WHERE split_part(k, ':', 1) <> ALL(%s)) "
            "AND NOT (cc.marks ? %s) AND NOT (cc.needs ? %s)",
            (kind, families, party_col, party_col),
        )
        loaded += int(cur.rowcount or 0)
    if not loaded:
        write.execute("DROP TABLE IF EXISTS pg_temp.cm_sp_recs, pg_temp.cm_rec_parties")
        return 0
    write.execute("CREATE INDEX ON cm_rec_parties (rec_handle)")
    write.execute("ANALYZE cm_rec_parties")
    cur = write.execute(
        "WITH derived AS ("
        f"SELECT t.ctid AS rid, "
        "coalesce(array_agg(DISTINCT p.party_handle) FILTER (WHERE p.kind = 'customer'), '{}') AS custs, "
        "coalesce(array_agg(DISTINCT p.party_handle) FILTER (WHERE p.kind = 'supplier'), '{}') AS sups "
        f"FROM {table} t, LATERAL unnest(t.records) AS rec_h "
        "JOIN cm_rec_parties p ON p.rec_handle = rec_h "
        f"WHERE cardinality(t.records) > 0{scope} "
        "GROUP BY t.ctid) "
        f"UPDATE {table} t SET "
        "customers = ARRAY(SELECT DISTINCT x FROM unnest(coalesce(t.customers, '{}') || d.custs) x "
        "WHERE x IS NOT NULL ORDER BY x), "
        "suppliers = ARRAY(SELECT DISTINCT x FROM unnest(coalesce(t.suppliers, '{}') || d.sups) x "
        "WHERE x IS NOT NULL ORDER BY x) "
        "FROM derived d WHERE t.ctid = d.rid "
        "AND (cardinality(d.custs) > 0 OR cardinality(d.sups) > 0) "
        "AND NOT (d.custs <@ coalesce(t.customers, '{}') AND d.sups <@ coalesce(t.suppliers, '{}'))"
    )
    updated = int(cur.rowcount or 0)
    write.execute("DROP TABLE IF EXISTS pg_temp.cm_sp_recs, pg_temp.cm_rec_parties")
    return updated
