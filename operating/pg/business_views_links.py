"""Deterministic link-resolution and Door-v2 column-provenance helpers for curated
business views and communications tables (Wave 32B).

Every helper that attaches a handle (or list of handles) from another record records the
referenced records' ids and link markings on that column (``row.col_reads[col]`` and
``row.col_link_marks[col]``) so Door v2 resolves column-scoped ``needs[col]`` and
``col_objects[col]``: a restricted, excluded, or unreadable target masks ONLY that column
and never leaks into a wider access class or narrows the parent row."""
from __future__ import annotations

import logging
import math
import re
from typing import Any, Callable, Iterable, Mapping, NamedTuple, Sequence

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


# a purchase order number's own prefix, only where a digit follows: "PO5597", "PO#5597",
# "P.O. 5597", "PO No. 5597" and "PO-5597" quote the number 5597 ("POLY12" keeps its letters)
_PO_PREFIX = re.compile(r"^P\.?O\.?(?:\s*(?:NO\.?|#|:|-))*\s*(?=\d)")


def po_number_core(val: str | None) -> str:
    """The number a purchase order reference quotes, the way a supplier writes it back: trimmed,
    uppercase, its ``PO`` prefix (``PO``, ``P.O.``, ``PO#``, ``PO No.``) and spaces and ``#``
    dropped, so ``PO#5597``, ``PO 5597`` and ``5597`` are one key and ``PO10000022-USD`` is
    ``10000022-USD``. "" when no digit is left (a word is no number)."""
    key = _PO_PREFIX.sub("", norm_upper(val))
    key = key.replace(" ", "").replace("#", "")
    return key if any(ch.isdigit() for ch in key) else ""


# a reference naming several numbers: "5597 & 5598", "5597 + 5598", "5597 AND 5598" (the
# other separators, comma, slash, space, are ``extract_ref_tokens``')
_PO_LIST = re.compile(r"\s*(?:&|\+|\bAND\b)\s*")
# a number with a line, release or revision mark: "5597-1", "5597.2", "5597-A", "5597A"
_PO_MARKED = re.compile(r"(\d{3,})(?:[-.][0-9A-Z]{1,2}|[A-Z])")


def po_number_keys(val: str | None) -> tuple[list[str], list[str]]:
    """The keys a purchase order reference is matched by (``PoNumbers``), strongest first:
    (exact keys: the whole reference trimmed and uppercase, then each number it lists, as
    ``extract_ref_tokens`` splits them; cores: ``po_number_core`` of the whole, then of each
    listed number, each also without a line or revision mark (5597-1, 5597.2, 5597A: 5597)
    and without zero padding (05597: 5597)). Both lists empty for a blank reference."""
    text = norm_upper(val)
    if not text:
        return [], []
    tokens = [t for part in _PO_LIST.split(text) if part for t in extract_ref_tokens(part)]
    exact = list(dict.fromkeys([text, *tokens]))
    cores = [po_number_core(text)]
    for tok in exact:
        core = po_number_core(tok)
        if not core:
            continue
        cores.append(core)
        marked = _PO_MARKED.fullmatch(core)
        if marked:
            cores.append(marked.group(1))
        bare = core.lstrip("0")
        if bare != core and len(bare) >= 3 and bare.isdigit():
            cores.append(bare)
    return exact, [c for c in dict.fromkeys(cores) if c]


PO_NUMBER_PROPS = ("po_number", "sage_po_number", "fm_po_number")
# how a document's ``po_handle`` was reached (``po_match``): by a source link, by a number one
# order holds, by a number core of its own supplier's order; else why none was
PO_MATCH_SOURCE, PO_MATCH_NUMBER, PO_MATCH_CORE = "source link", "number", "number core"
PO_UNMATCHED = ("several orders", "another supplier", "dated before order", "supplier unknown")
PO_NO_ORDER, PO_NOT_A_NUMBER = "no such order", "not a number"
PO_MATCH_DOC = (
    "how po_handle was reached: 'source link' (the source links the document to its order), "
    "'number' (the whole stated number, or one number it lists, is held by exactly one order, "
    "not another supplier's), 'number core' (the number without the order's PO prefix, a "
    "line or revision mark or zero padding, or a number several orders hold, settled by the "
    "one order of the document's own supplier, never dated after the document); when "
    "po_handle is NULL, why: 'several orders' (the number names more than one order), "
    "'another supplier' (the order is another supplier's: never linked), 'dated before "
    "order', 'supplier unknown' (a core needs the document's and the order's supplier), 'no "
    "such order' (no order holds the number: often a payee that issues no POs), 'not a "
    "number'; NULL when no PO number is stated")


class PoMatch(NamedTuple):
    """What ``PoNumbers.resolve`` found: the order (or None), how or why not (``po_match``),
    the records and link markings the match rested on beyond the order (a party or supplier
    link: ``po_handle``'s), every order it weighed, and the records and link markings every
    verdict on a weighed order rested on, a refusal's too (``po_match``'s: an outcome is read
    from them)."""
    thing: Any | None
    outcome: str | None
    reads: tuple[str, ...] = ()
    marks: frozenset[str] = frozenset()
    weighed: tuple[Any, ...] = ()
    grounds: tuple[str, ...] = ()
    ground_marks: frozenset[str] = frozenset()


def _po_index(things: Iterable[Any], props: Sequence[str], normalize: Callable[[str], str],
              min_len: int) -> dict[str, dict[str, Any]]:
    """Normalised number -> {order rep id: order} of every order holding it (``require_digit``
    and bare-year rules of ``build_unique_index``; a number two orders hold keeps both)."""
    from operating.pg.business_views import _text

    out: dict[str, dict[str, Any]] = {}
    for thing in things:
        for rec in thing.members:
            for prop in props:
                for cell in rec.cells.get(prop, ()):
                    txt = _text(cell.value)
                    key = normalize(txt) if txt else ""
                    if (len(key) < min_len or not any(ch.isdigit() for ch in key)
                            or _BARE_YEAR.fullmatch(key)):
                        continue
                    out.setdefault(key, {})[thing.rep.object_id] = thing
    return out


# an order -> (same | other | unknown, the records and link markings that verdict rests on)
Business = Callable[[Any], tuple[str, Sequence[str], frozenset[str]]]


class PoNumbers:
    """The one rule every purchase-order-number match uses (``supplier_invoices``,
    ``freight_bills``). The keys of a reference (``po_number_keys``) are tried in four tiers,
    strongest first: the whole reference exactly, each number it lists exactly, the whole
    reference's core, each listed number's core (also without a line or revision mark or zero
    padding). A tier settles when exactly one order passes; two or more is 'several orders',
    never a pick. An order passes on a number it alone holds exactly unless it is another
    supplier's; on a core, or a number several orders hold, only when it is the document's
    own supplier's (``business`` says 'same': the caller's same-business rule) and not dated
    after the document. No ``business`` (a document with no supplier): only exact numbers one
    order holds. An unmatched reference says why (``PO_UNMATCHED``, ``PO_NO_ORDER``,
    ``PO_NOT_A_NUMBER``)."""

    def __init__(self, po_things: Sequence[Any], props: Sequence[str] = PO_NUMBER_PROPS) -> None:
        from operating.pg.business_views import to_date

        self.exact = _po_index(po_things, props, norm_upper, 4)
        self.core = _po_index(po_things, props, po_number_core, 3)
        self.day: dict[str, Any] = {}
        for t in po_things:
            days = [d for r in t.members for c in r.cells.get("order_date", ())
                    if (d := to_date(c.value)) is not None]
            self.day[t.rep.object_id] = min(days) if days else None

    def resolve(self, text: str | None, business: Business | None = None,
                day: Any = None) -> PoMatch:
        exact, cores = po_number_keys(text)
        if not exact:
            return PoMatch(None, None)
        failed: set[str] = set()
        weighed: dict[str, Any] = {}
        grounds: dict[str, None] = {}
        ground_marks: set[str] = set()

        def done(po: Any, outcome: str, reads: Sequence[str] = (),
                 marks: frozenset[str] = frozenset()) -> PoMatch:
            return PoMatch(po, outcome, tuple(reads), marks, tuple(weighed.values()),
                           tuple(grounds), frozenset(ground_marks))
        for keys, index, weak_tier in ((exact[:1], self.exact, False),
                                       (exact[1:], self.exact, False),
                                       (cores[:1], self.core, True),
                                       (cores[1:], self.core, True)):
            passing: dict[str, tuple[Any, bool, Sequence[str], frozenset[str]]] = {}
            for key in keys:
                held = index.get(key) or {}
                weak = weak_tier or len(held) > 1
                for rep, po in held.items():
                    weighed[rep] = po
                    verdict, reads, marks = (business(po) if business is not None
                                             else ("unknown", (), frozenset()))
                    grounds.update(dict.fromkeys(reads))
                    ground_marks.update(marks)
                    if verdict == "other":
                        failed.add("several orders" if len(held) > 1 else "another supplier")
                        continue
                    if weak and verdict != "same":
                        failed.add("several orders" if len(held) > 1 else "supplier unknown")
                        continue
                    ordered = self.day.get(rep)
                    if weak and ordered is not None and day is not None and day < ordered:
                        failed.add("dated before order")
                        continue
                    if rep not in passing or passing[rep][1] and not weak:
                        # what said it is not another's
                        passing[rep] = (po, weak, tuple(reads), marks)
            if len(passing) == 1:
                po, weak, reads, marks = next(iter(passing.values()))
                return done(po, PO_MATCH_CORE if weak else PO_MATCH_NUMBER, reads, marks)
            if passing:
                return done(None, "several orders")
        return done(None, next((r for r in PO_UNMATCHED if r in failed),
                               PO_NO_ORDER if any(ch.isdigit() for ch in exact[0])
                               else PO_NOT_A_NUMBER))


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

    Read on the reader's live Postgres session (``PgCompatConnection._pg``, under its lock),
    never its private held handle: the idle reaper (``pool.reap_idle``, 15 s) closes that
    handle while a view's whole-type reads run on stream connections, and a read on it then
    failed and was dropped as ``{}`` (12-15: every certificate lost its mail-party customer
    and supplier on the builds whose worker reused a warm reader, ~7.5k rows flipping back and
    forth between runs). A failed read raises (the view keeps its old table, recorded);
    ``biz.emails`` not built yet is said on the log and gives ``{}``. A reader without a
    Postgres session (SQLite fixtures) has no ``biz.emails``: ``{}``."""
    if not mail_handles:
        return {}
    from operating.pg import business_views as bv

    conn = getattr(rd, "conn", None)
    lock = getattr(conn, "_lock", None)
    if lock is None or not hasattr(type(conn), "_pg"):
        return {}
    table = f"{bv.SCHEMA}.emails"
    with lock:
        reg = conn._pg.execute("SELECT to_regclass(%s)", (table,)).fetchone()
    if not reg or reg[0] is None:
        _LOG.warning("coa_mail_parties: %s is not built yet: no certificate gets its parent "
                     "email's customer or supplier in this build", table)
        return {}
    out: dict[str, tuple[str, list[str], list[str], list[str]]] = {}
    handles = sorted(mail_handles)
    for lo in range(0, len(handles), 5000):
        batch = handles[lo:lo + 5000]
        with lock:
            rows = conn._pg.execute(
                f"SELECT handle, object_ids[1], coalesce(suppliers, '{{}}'), "
                f"coalesce(customers, '{{}}'), coalesce(rec_marks, '{{}}') "
                f"FROM {table} "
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


# --------------------------------------------------------------------------- C6 link declarations

LINK_KIND = "link"
# Every scalar ``<name>_handle`` column of a view is a link to a row of ONE view, named by the
# column (each column's own doc says "join <view> on handle"): {link column: target view}. A
# handle column absent here is refused by the view-contract test. A list column (``order_handles``,
# ``customers``) is a set of links and is not measured here.
LINK_TARGETS: dict[str, str] = {
    "customer_handle": "customers", "supplier_handle": "suppliers",
    "product_handle": "products", "material_handle": "products",
    "component_handle": "products", "finished_product_handle": "products",
    "batch_handle": "batches", "assembly_order_handle": "assembly_orders",
    "order_handle": "sales_orders", "covered_by_handle": "sales_orders",
    "po_handle": "purchase_orders", "invoice_handle": "sales_invoices",
    "shipment_handle": "shipments", "receipt_handle": "receipts",
    "receipt_line_handle": "receipt_lines", "lot_handle": "lots",
    "formulation_handle": "formulations", "formula_handle": "formulations",
    "previous_handle": "formulations",
}
LINK_DROP = 0.05   # a share falling by more than this against the previous reading alarms
_TEXT_TYPES = ("text", "character varying")


# the same column name targeting another view in one view: {(view, column): target}; also a
# column a live table still holds from before its view's rebuild (stock_history's old
# ``order_handle``: a batch or an assembly order, now ``batch_handle`` + ``assembly_order_handle``)
LINK_OVERRIDES: dict[tuple[str, str], str] = {("stock_history", "order_handle"): "batches"}


def _target(view: str | None, column: str) -> str | None:
    return LINK_OVERRIDES.get((view, column)) or LINK_TARGETS.get(column)


def links_of(columns: Iterable[tuple[str, str]], view: str | None = None) -> dict[str, str]:
    """{link column: target view} of ``view`` with ``columns`` (name, type or registry kind)."""
    return {n: _target(view, n) for n, t in columns if t in _TEXT_TYPES and _target(view, n)}


def undeclared_links(columns: Iterable[tuple[str, str]], view: str | None = None) -> list[str]:
    """The scalar handle columns of a view that name no declared target."""
    return [n for n, t in columns if t in _TEXT_TYPES and n.endswith("_handle")
            and n != "handle" and not _target(view, n)]


def link_column(column: str, target: str) -> str:
    """The name a link's reading has in ``column_health`` (no column is named so)."""
    return f"(link) {column} -> {target}"


class LinkFloor(NamedTuple):
    """The least share of a link the business needs (contract C6): of the view's rows the
    ``basis`` admits (a predicate over the view's own columns, alias ``v``; None: every row),
    at least ``share`` hold the link. ``why`` says what needs it and what stays unlinked."""
    share: float
    basis: str | None
    why: str


FLOOR_MARGIN = 0.05


def floor_below(expected: float, basis: str | None, why: str) -> LinkFloor:
    """The margin rule, the one way a floor is set: ``FLOOR_MARGIN`` (5 points) below the
    link's expected reading under its current rule, rounded down to a whole point, so a
    rebuild's ordinary movement never alarms and a broken join always does."""
    return LinkFloor(math.floor(round((expected - FLOOR_MARGIN) * 100, 6)) / 100, basis, why)


# {(view, link column): its floor}, each from the link's expected reading under its current
# rule (2026-12-07: read-only live counts, with this rule's change applied) by ``floor_below``
LINK_FLOORS: dict[tuple[str, str], LinkFloor] = {
    ("supplier_invoices", "po_handle"): floor_below(
        0.916, "v.po_number IS NOT NULL AND v.payee_class = 'trade'",
        "a trade supplier's document stating a PO number bills that order (three-way match, "
        "spend by PO; 6,318 of 6,897); a non-trade payee's PO field holds other references "
        "(no such order)"),
    ("purchase_orders", "supplier_handle"): floor_below(
        0.996, None, "every order is someone's: open orders, late orders and spend by "
        "supplier (11,744 of 11,786); a Sage order none of whose PO invoices names a vendor "
        "stays unlinked"),
    ("purchase_order_lines", "po_handle"): floor_below(
        1.0, None, "a line is its order's by construction (27,907 of 27,907)"),
    ("receipts", "po_handle"): floor_below(
        0.782, None, "a receipt is received against an order: 8,146 of 10,414 (Sage 6,521 of "
        "6,525, BC 114 of 138); a FileMaker receiving header names a PO item on 1,511 of its "
        "3,751 headers, the rest name none"),
    ("receipts", "supplier_handle"): floor_below(
        0.782, None, "receipts by supplier (8,145 of 10,414); a FileMaker header that names "
        "no PO item states no supplier either"),
    ("receipt_lines", "po_handle"): floor_below(
        0.733, None, "what was received against which order (22,574 of 30,782); a FileMaker "
        "line naming no PO item (most packaging lines) reaches none"),
    ("receipt_lines", "receipt_handle"): floor_below(
        0.469, None, "a line's receipt (14,452 of 30,782); FileMaker states its receipt key on "
        "few lines and most of its lines were received under no header"),
}


def _q(n: str) -> str:
    return '"' + n.replace('"', '""') + '"'


def _floored(view: str, links: Mapping[str, str]) -> list[tuple[str, LinkFloor]]:
    """The links of ``view`` with a floor whose basis is not every row, in ``links`` order."""
    return [(c, f) for c in links if (f := LINK_FLOORS.get((view, c))) and f.basis]


def link_sql(schema: str, view: str, links: Mapping[str, str]) -> str:
    """ONE statement over a built view table: its rows, then per link the rows holding one and
    the links resolving to a row of the target view (by ``handle``); then per link with a
    floor over a basis (``LINK_FLOORS``) the basis rows and those holding the link."""
    parts = ["count(*)"]
    for col, target in links.items():
        parts.append(f"count(v.{_q(col)})")
        parts.append(f"count(v.{_q(col)}) FILTER (WHERE EXISTS (SELECT 1 FROM "
                     f"{schema}.{_q(target)} t WHERE t.handle = v.{_q(col)}))")
    for col, floor in _floored(view, links):
        parts.append(f"count(*) FILTER (WHERE {floor.basis})")
        parts.append(f"count(v.{_q(col)}) FILTER (WHERE {floor.basis})")
    return f"SELECT {', '.join(parts)} FROM {schema}.{_q(view)} v"


def link_basis(view: str, links: Mapping[str, str], got: Sequence[Any], column: str
               ) -> dict[str, Any] | None:
    """The floor reading of ``column`` from ``link_sql``'s row ``got``: its basis rows, those
    holding the link, the share and the floor; None for a link with no floor."""
    floor = LINK_FLOORS.get((view, column))
    if floor is None:
        return None
    if floor.basis is None:
        rows, linked = got[0], got[1 + 2 * list(links).index(column)]
    else:
        at = 1 + 2 * len(links) + 2 * [c for c, _f in _floored(view, links)].index(column)
        rows, linked = got[at], got[at + 1]
    return {"basis": floor.basis or "every row", "rows": rows, "linked": linked,
            "share": (linked / rows) if rows else None, "floor": floor.share}


def link_reading(rows: int, linked: int, matched: int, previous: Mapping[str, Any] | None,
                 floor: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """A link as ``column_health`` stores it: ``fill`` the non-null share (links / rows),
    ``top_share`` the match share (matched / links), ``distinct_n`` the links; ``top_values``
    the counts, the ``previous`` reading's two shares (the persistence of the drop alarm:
    no new table, a column the row already has) and the ``floor`` reading (``link_basis``)."""
    return {"fill": (linked / rows) if rows else None, "distinct_n": linked,
            "top_share": (matched / linked) if linked else None,
            "top_values": {"rows": rows, "linked": linked, "matched": matched,
                           "previous": dict(previous) if previous else None,
                           "floor": dict(floor) if floor else None}}


def link_drops(top_values: Mapping[str, Any] | None, fill: float | None,
               match: float | None) -> list[str]:
    """Which shares (``non_null``, ``match``) fell by more than ``LINK_DROP`` against the
    previous reading held in ``top_values``, and ``floor`` when the reading is under its
    declared floor (``LINK_FLOORS``; a basis with no rows is no reading)."""
    prev = (top_values or {}).get("previous") or {}
    out = []
    for name, now in (("non_null", fill), ("match", match)):
        before = prev.get(name)
        if before is not None and now is not None and before - now > LINK_DROP:
            out.append(name)
    floor = (top_values or {}).get("floor") or {}
    if floor.get("share") is not None and floor["share"] < floor["floor"]:
        out.append("floor")
    return out
