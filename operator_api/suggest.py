"""Search suggestions of the app API: the phrases looked up, same-record collapsing, party
and record codes, ranked suggestions and object resolution.

Moved from ``operator_api.backend`` by concern (no behaviour change); every name is
re-exported there."""

from __future__ import annotations

import re
import threading
import time
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from operating.po_pilot import is_bc_pilot_object

from . import models as m
from .errors import RecordAmbiguous, RecordNotFound
from .serving import (object_url, plain)
from .answers import (normalize, words_of)


SUGGEST_FUZZY = 0.6     # word similarity a near spelling needs ("diversifed": 0.73)
SUGGEST_ROWS = 24       # rows read per phrase
SUGGEST_WORDS = 4       # the longest trailing phrase looked up
# How a suggestion's entity type ranks within one kind of match: the parties and orders a
# person names first, places and people last.
SUGGEST_TYPE_RANK = {"customer": 0, "supplier": 1, "purchase_order": 2, "sales_order": 2,
                     "sales_invoice": 2, "shipment": 2, "receipt": 2,
                     "batch": 3, "assembly_order": 3,
                     "item": 4, "manufacturer": 4, "customer_po": 4,
                     "lot": 5, "person": 6, "customer_location": 7,
                     "supplier_invoice": 3, "credit_note": 3, "purchase_invoice": 3,
                     "packing_slip": 4, "certificate_of_analysis": 4}
_TEST_SUGGEST_RE = re.compile(r"(?:INVOICETEST|[-_\s]UAT\b|\bUAT[-_\s]|TEST#)", re.I)
SYSTEM_WORDS = {"portal": "Portal", "bc": "BC", "gen": "Sage"}
NUMBERED_DOCUMENTS = frozenset({"sales_invoice", "shipment", "receipt", "supplier_invoice",
                                "credit_note", "purchase_invoice",
                                "packing_slip", "certificate_of_analysis"})
# Entity types whose primary identifier IS a document/order number: a secondary alias match
# (e.g. a cross-referenced PO number on another PO) must never be promoted to match="exact".
PRIMARY_NUMBERED_KINDS = NUMBERED_DOCUMENTS | frozenset({
    "purchase_order", "sales_order", "assembly_order", "batch", "lot", "customer_po",
})
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_TRAILING_INT_RE = re.compile(r"(\d+)$")
_ISO_DATE_PREFIX_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
_QUERY_TYPE_PREFIX_RE = re.compile(  # guard-ok: strips document-type label prefixes from search queries before primary identifier comparison
    r"^(?:purchase\s+order|sales\s+order|assembly\s+order|customer\s+po|"
    r"sales\s+invoice|supplier\s+invoice|purchase\s+invoice|credit\s+note|"
    r"packing\s+slip|invoice|shipment|receipt|order|batch|lot)\s*[:#\-\s]+",
    re.I,
)


def _compact_id(text: str) -> str:
    return _NON_ALNUM_RE.sub("", text.lower())


def primary_id_matches(kind: str, name: str, query: str) -> bool:
    """True when ``name``'s own primary identifier matches ``query`` (ignoring punctuation/case).

    For numbered documents and orders (``PRIMARY_NUMBERED_KINDS``), an alias hit on a
    cross-referenced number (e.g. PO-4673 referencing PO4648 in its aliases) must NOT be
    treated as ``match="exact"``. Non-numbered entities (customers, suppliers, items, etc.)
    legitimately match exact by their own party/SKU code alias."""
    if kind not in PRIMARY_NUMBERED_KINDS:
        return True
    raw_q = (query or "").strip()
    q_c = _compact_id(raw_q)
    if not q_c:
        return False
    stripped_q = _QUERY_TYPE_PREFIX_RE.sub("", raw_q, count=1).strip()
    stripped_c = _compact_id(stripped_q)
    q_candidates = (q_c, stripped_c) if (stripped_c and stripped_c != q_c) else (q_c,)

    raw_name = (name or "").strip()
    if not raw_name:
        return False
    n_c = _compact_id(raw_name)
    # Strip trailing parenthetical/subtitle if present, then check full base and trailing token
    # (e.g. "SO 1234 · Acme" -> "so1234", "BC doc S-SHPT102001" -> "sshpt102001").
    base = re.split(r"\s+[·(]", raw_name, maxsplit=1)[0].strip()
    base_c = _compact_id(base)
    tokens = base.split()
    last_c = _compact_id(tokens[-1]) if tokens else ""
    name_candidates = tuple(c for c in (n_c, base_c, last_c) if c)

    if any(qc in name_candidates for qc in q_candidates):
        return True
    # Allow PO prefix & zero-padding equivalence ("PO-004837" <-> "PO4837" <-> "4837") on
    # purchase orders, never matching a different PO number ("PO-4673" != "PO4648").
    if kind == "purchase_order":
        def _po_bare(s: str) -> str:
            t = s[2:] if s.startswith("po") and len(s) > 2 and s[2].isdigit() else s
            return (t.lstrip("0") or "0") if t.isdigit() else t

        q_bares = {_po_bare(qc) for qc in q_candidates} - {""}
        for cand in name_candidates:
            if _po_bare(cand) in q_bares:
                return True
    return False


def _trailing_int(text: str) -> int:
    m_int = _TRAILING_INT_RE.search((text or "").strip())
    return int(m_int.group(1)) if m_int else -1


def _order_date_ord(val: Any) -> int:
    m_d = _ISO_DATE_PREFIX_RE.match(str(val or "").strip())
    if not m_d:
        return 0
    return int(m_d.group(1)) * 10000 + int(m_d.group(2)) * 100 + int(m_d.group(3))
# A copy of a record to open first: the Portal's own app record, then Business Central.
OPEN_FIRST = ("portal.app_", "bc.")


def suggest_phrases(q: str) -> list[tuple[int, str]]:
    """(words, folded phrase) for each trailing phrase of ``q``, longest first: the last
    ``SUGGEST_WORDS`` words typed, then without the first, down to the last word alone;
    phrases under two characters are not looked up."""
    from operating.chunking.entities import fold
    words = fold(q).split()[-SUGGEST_WORDS:]
    out = []
    for start in range(len(words)):
        phrase = " ".join(words[start:])
        if len(phrase) >= 2:
            out.append((len(words) - start, phrase))
    return out


SAME_RECORD_ASKS = 12   # records a suggestion list asks about, at most
SAME_RECORD_SECONDS = 0.15  # past this, copies without a shared code stay apart (memo fills in background)
ITEM_CHECK_SECONDS = 0.25   # past this, an item-gated name (mail, chat, file) is not suggested (fail-closed)
SAME_RECORD_KEEP_SECONDS = 600   # a record's copies, as one reader walked them, kept this long


class SameRecordMemo:
    """Each record's verified same-record copies as one reader walked them (``plx.around``),
    kept ``SAME_RECORD_KEEP_SECONDS`` per reader: typing a name asks about the same records
    keystroke after keystroke, and each walk is two store reads. A kept answer only ever
    joins two suggestions the reader was already shown, so it reveals nothing; a link made
    since shows its copies apart until it expires."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.lock = threading.Lock()
        self.clock = clock
        self.kept: dict[tuple[str, str], tuple[float, frozenset[str]]] = {}

    def get(self, reader: str, oid: str) -> Optional[frozenset[str]]:
        with self.lock:
            hit = self.kept.get((reader, oid))
        if hit is None or self.clock() - hit[0] > SAME_RECORD_KEEP_SECONDS:
            return None
        return hit[1]

    def put(self, reader: str, oid: str, others: Iterable[str]) -> None:
        now = self.clock()
        with self.lock:
            if len(self.kept) > 20000:
                self.kept = {k: v for k, v in self.kept.items()
                             if now - v[0] <= SAME_RECORD_KEEP_SECONDS}
            self.kept[(reader, oid)] = (now, frozenset(others))

    def pairs(self, reader: str, object_ids: Sequence[str]) -> set[frozenset[str]]:
        """The pairs among ``object_ids`` the kept walks join (an id not kept joins none)."""
        ids = list(dict.fromkeys(object_ids))[:SAME_RECORD_ASKS]
        wanted, out = set(ids), set()
        for oid in ids:
            for other in self.get(reader, oid) or ():
                if other in wanted and other != oid:
                    out.add(frozenset((oid, other)))
        return out

    def missing(self, reader: str, object_ids: Sequence[str]) -> list[str]:
        ids = list(dict.fromkeys(object_ids))[:SAME_RECORD_ASKS]
        return [oid for oid in ids if self.get(reader, oid) is None]


def same_records(view: Any, object_ids: Sequence[str], *,
                 memo: Optional[SameRecordMemo] = None, reader: str = ""
                 ) -> set[frozenset[str]]:
    """Pairs of ``object_ids`` this reader reads as one record in two systems: a verified
    ``<Type>.same_record_as`` link, walked as the reader (``plx.around``: its grants and
    the link's markings). Only ids the reader was already shown are asked about; with
    ``memo`` each record's walk is kept for ``reader`` as it is read, and a kept one is
    not walked again."""
    memo = memo if memo is not None else SameRecordMemo()
    ids = list(dict.fromkeys(object_ids))[:SAME_RECORD_ASKS]
    with view._request():
        for oid in memo.missing(reader, ids):
            kind = oid.split(":", 1)[0]
            others: set[str] = set()
            for direction in ("forward", "reverse"):
                got = view._call("plx.around", {
                    "from": oid, "tier_floor": "verified", "limit": 20,
                    "path": [{"link_type": f"{kind}.same_record_as",
                              "direction": direction}]})
                for obj in got.get("objects") or ():
                    other = obj.get("object_id") if isinstance(obj, Mapping) else None
                    if isinstance(other, str) and other != oid:
                        others.add(other)
            memo.put(reader, oid, others)
    return memo.pairs(reader, ids)


# The identifier labels an order's entity carries for its party's code ("Supplier V08380":
# the vendor's number on the order, ``operating.chunking.headers``): the party's code,
# never the order's own (two orders of one supplier are never one record by it).
PARTY_LABELS = ("Supplier", "Customer")
ORDER_TYPES = frozenset({"purchase_order", "sales_order", "customer_po"})


def party_codes(alias: Iterable[Any]) -> set[str]:
    """The party codes among an order entity's aliases (``PARTY_LABELS``)."""
    names = {str(a) for a in alias or () if isinstance(a, str)}
    return {name.split(" ", 1)[1] for name in names if " " in name
            and name.split(" ", 1)[0] in PARTY_LABELS and name.split(" ", 1)[1] in names}


def record_codes(alias: Iterable[Any]) -> set[str]:
    """The identifiers among an entity's aliases: an alias that is also given labelled
    ("DIVE11" beside "Customer DIVE11"), as the entity index writes every identifier."""
    names = [str(a) for a in alias or () if isinstance(a, str)]
    held = set(names)
    return {name.split(" ", 1)[1] for name in names
            if " " in name and name.split(" ", 1)[1] in held
            and re.fullmatch(r"[A-Z][A-Za-z]*", name.split(" ", 1)[0])}


def system_word(object_id: str) -> str:
    binding = object_id.split(":", 2)[1] if object_id.count(":") >= 2 else ""
    family = binding.split(".", 1)[0]
    return SYSTEM_WORDS.get(family, family.capitalize() or "Record")


def _native_ref(object_id: str) -> Optional[str]:
    """Extract a short human-readable reference from an object_id's native key JSON when
    several orders share the exact same display name (e.g. ``{"orduniq":"3764418"}`` -> ``#3764418``)."""
    import json as _json
    if object_id.count(":") < 2:
        return None
    raw = object_id.split(":", 2)[2]
    if not raw.startswith("{"):
        return None
    try:
        data = _json.loads(raw)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(data, dict):
        return None
    for k in ("po_number", "number", "order_number", "orduniq", "invuniq", "id"):
        v = data.get(k)
        if v not in (None, "") and len(str(v)) <= 16:
            return f"#{v}"
    return None


def suggestions(rows: Sequence[tuple], limit: int, *,
                same_record: Callable[[Sequence[str]], set[frozenset[str]]],
                members: Optional[dict[str, list[str]]] = None,
                parties: Optional[Mapping[str, str]] = None,
                order_meta: Optional[Mapping[str, Mapping[str, str]]] = None
                ) -> list[m.Suggestion]:
    """The ranked, collapsed suggestions of ``rows`` ((words of the phrase matched,
    object_id, entity type, name, aliases, exact, code, prefix, word, similarity), every
    one already within the reader's scope). Ranked: any match of the words as typed before
    a near spelling, then by the phrase's length (a whole name before one of its words),
    the match (an exact name or code, a name starting with the phrase, a word starting
    with it), the entity type
    (``SUGGEST_TYPE_RANK``), then similarity and a shorter name. Rows of one type and one
    name are one suggestion when they share a record code or the projection records them
    as the same record (``same_record``); others of that name stay apart, each told by
    its code and system. The suggestion opens the Portal's own copy first
    (``OPEN_FIRST``). ``members``, when given, gets each suggestion's copies by its id.
    An order's party code (``party_codes``) is no code of its own: it never joins copies,
    and the order says its party by name (``parties``: code -> name, as the reader may
    read the party), the code beside it ("New Directions Aromatics (V08380)")."""
    from operating.chunking.headers import undoubled
    meta_map = order_meta or {}

    def _order_rank_tiebreak(oid: str, kind: str) -> tuple[int, int, int]:
        if kind not in ("purchase_order", "sales_order"):
            return (1, 1, 0)
        info = meta_map.get(oid) or {}
        st = str(info.get("status") or "").strip().lower()
        st_pri = 0 if st == "open" else (2 if st in ("closed", "cancelled", "canceled") else 1)
        binding = oid.split(":", 2)[1] if oid.count(":") >= 2 else ""
        sys_pri = 0 if binding.startswith("bc.") else (1 if binding.startswith("portal.") else 2)
        date_desc = -_order_date_ord(info.get("order_date"))
        return (st_pri, sys_pri, date_desc)

    best: dict[str, tuple] = {}
    for words, oid, kind, name, alias, exact, code, prefix, word, sim in rows:
        match = 0 if exact or code else 1 if prefix else 2 if word else 3
        kind_s = str(kind)
        type_rank = SUGGEST_TYPE_RANK.get(kind_s, 7)
        # Keep Customer/Supplier word-matches on par with prefix matches of Product SKUs
        # so searching a customer name (e.g. "Three Ships") surfaces the Customer ahead of
        # 6 duplicate SKU variants even if the customer record starts with a prefix/code.
        effective_match = 1 if (match == 2 and kind_s in ("customer", "supplier")) else match
        st_pri, sys_pri, date_desc = _order_rank_tiebreak(str(oid), kind_s)
        is_test_rec = bool(_TEST_SUGGEST_RE.search(str(name or "")))
        name_s = str(name or "")
        # Prefix/word searches on orders (e.g. "OR1000") surface newest/highest-numbered open
        # orders first rather than ancient closed orders from years ago.
        order_num_desc = (
            -_trailing_int(name_s)
            if (match >= 1 and kind_s in ("purchase_order", "sales_order"))
            else 0
        )
        rank = (is_test_rec, match == 3, -words, effective_match, type_rank, match,
                # a document's BC copy after the system of record's (parties' copies keep
                # their order: they are one record, ``OPEN_FIRST``)
                kind_s in NUMBERED_DOCUMENTS and is_bc_pilot_object(str(oid)),
                st_pri, sys_pri, date_desc, order_num_desc,
                -float(sim or 0), len(name_s), name_s)
        if oid not in best or rank < best[oid][0]:
            best[oid] = (rank, oid, str(kind or "object"), str(name or oid), alias,
                         "exact" if match == 0 else "prefix" if match < 3 else "fuzzy",
                         float(sim or 0))
    ordered = sorted(best.values())
    # copies of one record: same type and name, a shared code or a recorded same record
    groups: dict[tuple[str, str], list[tuple]] = {}
    for item in ordered:
        groups.setdefault((item[2], normalize(item[3])), []).append(item)
    # Count how many distinct items share each (type, normalized_name) so duplicate order rows
    # get disambiguated with their native order reference and capped to avoid 8 identical lines.
    name_counts = {k: len(v) for k, v in groups.items()}
    asked = [item[1] for g in groups.values() if len(g) > 1 for item in g]
    try:
        pairs = same_record(asked) if asked else set()
    except (TimeoutError, LookupError):   # busy: copies without a shared code stay apart
        pairs = set()
    out: list[m.Suggestion] = []
    shown_per_order_label: dict[tuple[str, str], int] = {}
    for item in ordered:
        gkey = (item[2], normalize(item[3]))
        group = groups[gkey]
        if item not in group:
            continue   # already shown as a copy of an earlier one
        order = item[2] in ORDER_TYPES

        def own(alias: Any) -> set[str]:
            return record_codes(alias) - (party_codes(alias) if order else set())
        cluster = [item]
        codes = own(item[4])
        changed = True
        while changed:   # every row reachable by a shared code or a same-record link
            changed = False
            for other in group:
                if other in cluster:
                    continue
                if codes & own(other[4]) or any(
                        frozenset((other[1], c[1])) in pairs for c in cluster):
                    cluster.append(other)
                    codes |= own(other[4])
                    changed = True
        for member in cluster:
            group.remove(member)
        # Never fill the suggestion list with 8 identical ambiguous customer_po rows (e.g. "Customer PO VINCE")
        if item[2] == "customer_po" and name_counts.get(gkey, 1) > 2:
            seen_cnt = shown_per_order_label.get(gkey, 0)
            if seen_cnt >= 2:
                continue
            shown_per_order_label[gkey] = seen_cnt + 1
        lead = min(cluster, key=lambda c: (next((n for n, p in enumerate(OPEN_FIRST)
                                                 if c[1].split(":", 2)[1].startswith(p)),
                                                len(OPEN_FIRST))
                                           if c[1].count(":") >= 2 else len(OPEN_FIRST),
                                           c[1]))
        object_type = lead[1].split(":", 1)[0] or "Object"
        systems = list(dict.fromkeys(system_word(c[1]) for c in cluster))
        om = meta_map.get(lead[1]) or {}
        om_status = str(om.get("status") or "").strip()
        om_party = str(om.get("party") or "").strip()
        is_dup_order = order and name_counts.get(gkey, 1) > 1
        detail = [words_of(lead[2]).capitalize()]
        if is_dup_order:
            # Lead with System · Status · Counterparty so duplicate POs (e.g. PO100090) are
            # unmistakably told apart ("BC · Open · Ningbo Passen..." vs "Portal · Closed · Multi-Mold...")
            detail.append(" and ".join(systems))
            if om_status:
                detail.append(om_status.capitalize())
            if om_party:
                detail.append(om_party)
        party = sorted({code for c in cluster for code in party_codes(c[4])}) if order else []
        if party and not (is_dup_order and om_party):
            detail.append(", ".join(f"{parties[code]} ({code})" if (parties or {}).get(code)
                                    else code for code in party[:2]))
        if codes:
            detail.append(", ".join(sorted(codes)[:2]))
        elif is_dup_order and not om_status and not om_party:
            ref = _native_ref(lead[1])
            if ref:
                detail.append(f"Order {ref}")
        if not is_dup_order:
            if om_status:
                detail.append(om_status.capitalize())
            detail.append(" and ".join(systems))
        base_label = undoubled(lead[3])
        if is_dup_order and not codes and not om_status and not om_party:
            ref = _native_ref(lead[1])
            if ref and ref not in base_label:
                base_label = f"{base_label} ({ref})"
        out.append(m.Suggestion(object_id=lead[1], type=object_type,
                                label=base_label[:200],
                                sublabel=" · ".join(detail)[:200], match=item[5],
                                score=round(max(item[6], 1.0 if item[5] == "exact" else 0.0),
                                            3),
                                open_url=object_url(object_type, lead[1]),
                                same_as=[c[1] for c in cluster if c[1] != lead[1]]))
        if members is not None:
            members[lead[1]] = [c[1] for c in cluster]
        if len(out) >= limit:
            break
    return out


def projection_suggest(view: Any, q: str, limit: int) -> list[m.Suggestion]:
    """``plx.find`` for the reader (its grants, its ranking); typo tolerance by retrying
    shorter prefixes of the last word and dropping one word at a time."""
    from difflib import SequenceMatcher

    needle = q.strip()
    tries = [needle]
    words = needle.split()
    if words and len(words[-1]) > 3:
        tries += [" ".join(words[:-1] + [words[-1][:n]]) for n in
                  range(len(words[-1]) - 1, 2, -1)]
    if len(words) > 1:
        tries += [" ".join(words[:i] + words[i + 1:]) for i in range(len(words))]
    out: dict[str, m.Suggestion] = {}
    with view._request():
        for attempt in tries[:6]:
            if len(out) >= limit:
                break
            result = view._call("plx.find", {"query": attempt[:200], "limit": limit})
            for cand in result.get("candidates") or ():
                obj = cand.get("object") or {}
                oid, kind = obj.get("object_id"), str(obj.get("object_type") or "Object")
                if not isinstance(oid, str) or oid in out:
                    continue
                label = plain(obj.get("display")) or oid
                ratio = SequenceMatcher(None, normalize(needle), normalize(label)).ratio()
                match = ("exact" if normalize(label) == normalize(needle) else
                         "prefix" if attempt == needle else "fuzzy")
                out[oid] = m.Suggestion(object_id=oid, type=kind, label=label[:200],
                                        sublabel=kind, match=match,
                                        score=round(max(ratio, 0.5 if match != "fuzzy"
                                                        else ratio), 3),
                                        open_url=object_url(kind, oid))
    ranked = sorted(out.values(), key=lambda s: ({"exact": 0, "prefix": 1, "fuzzy": 2}[s.match],
                                                -s.score, s.label))
    # Disambiguate duplicate-label records (e.g. multiple CustomerPurchaseOrder rows named "VINCE")
    label_counts: dict[tuple[str, str], int] = {}
    for s in ranked:
        k = (s.type, normalize(s.label))
        label_counts[k] = label_counts.get(k, 0) + 1
    cleaned: list[m.Suggestion] = []
    seen_cpo: dict[tuple[str, str], int] = {}
    for s in ranked:
        k = (s.type, normalize(s.label))
        if s.type == "CustomerPurchaseOrder" and label_counts.get(k, 1) > 2:
            cnt = seen_cpo.get(k, 0)
            if cnt >= 2:
                continue
            seen_cpo[k] = cnt + 1
        if label_counts.get(k, 1) > 1:
            ref = _native_ref(s.object_id)
            if ref and ref not in s.label:
                s = s.model_copy(update={
                    "label": f"{s.label} ({ref})"[:200],
                    "sublabel": f"{s.sublabel} · {ref}"[:200] if s.sublabel else ref,
                })
        cleaned.append(s)
        if len(cleaned) >= limit:
            break
    return cleaned


def sublabel_tell(s: m.Suggestion) -> Optional[str]:
    """What tells a record of a shared name apart (its code and system, "C01000 · BC"),
    without the type word the page already says ("Customer · C01000 · BC"); None when the
    sublabel says nothing else."""
    parts = [p.strip() for p in (s.sublabel or "").split("·") if p.strip()]
    kind = re.sub(r"(?<!^)(?=[A-Z])", " ", s.type).lower()
    parts = [p for p in parts if p.lower() not in {kind, s.type.lower()}]
    return " · ".join(parts) or None


_TYPE_PREFIX_RE: dict[str, re.Pattern[str]] = {
    "salesorder": re.compile(r"^(?:SO|Sales\s*Order)\s*[:#\-\s]\s*(.+)$", re.IGNORECASE),
    "purchaseorder": re.compile(r"^(?:PO|Purchase\s*Order)\s*[:#\-\s]\s*(.+)$", re.IGNORECASE),
    "salesinvoice": re.compile(r"^(?:INV|Invoice|Sales\s*Invoice)\s*[:#\-\s]\s*(.+)$", re.IGNORECASE),  # guard-ok: strips redundant type prefix for known object_type URL resolution
    "supplierinvoice": re.compile(r"^(?:INV|Invoice|Supplier\s*Invoice)\s*[:#\-\s]\s*(.+)$", re.IGNORECASE),  # guard-ok: strips redundant type prefix for known object_type URL resolution
    "batch": re.compile(r"^(?:Batch|Lot)\s*[:#\-\s]\s*(.+)$", re.IGNORECASE),
}


def _resolution_candidates(object_type: str, object_id: str) -> list[str]:
    """Ordered business-reference candidates for ``object_id``: exact text first, then with
    any redundant type prefix stripped (e.g. ``SO OR1000154542`` -> ``OR1000154542``)."""
    raw = object_id.strip()
    cands = [raw] if raw else [object_id]
    pat = _TYPE_PREFIX_RE.get(object_type.replace("_", "").lower())
    if pat is not None:
        m_pre = pat.match(raw)
        if m_pre:
            stripped = m_pre.group(1).strip()
            if stripped and stripped not in cands:
                cands.append(stripped)
    return cands


def _prefer_priced_sales_order(view: Any, candidate: str) -> Optional[str]:
    """When a bare SalesOrder business reference (such as a customer PO like ``PO0025776``)
    matches an empty unknown-status Portal stub while a priced system-of-record SalesOrder
    exists for that same order_number or customer_po, resolve directly to the priced order."""
    if not candidate or len(candidate) > 60 or "," in candidate:
        return None
    from .page_parts import plx_page_rows
    got = plx_page_rows(view, [{
        "name": "sales_orders_by_numbers",
        "params": {"numbers": candidate},
    }], ids=True)
    if got is None:
        return None
    rows = got[0].get("sales_orders_by_numbers") or []
    ids_map = got[1]
    if not rows:
        return None
    low = candidate.strip().lower()
    exact = [r for r in rows if str(r.get("order_number") or "").strip().lower() == low]
    # If an exact order_number has a real value or is of_record, pick it
    exact_real = [r for r in exact if r.get("of_record") or r.get("value") is not None]
    if len(exact_real) == 1:
        oid = (ids_map.get(str(exact_real[0].get("handle") or "")) or {}).get("object_id")
        if isinstance(oid, str):
            return oid
    # If exact match is absent or an empty unknown-status stub, prefer a unique of_record
    # order matching customer_po (e.g. PO0025776 -> OR1000154431)
    if not exact_real:
        by_po = [r for r in rows if str(r.get("customer_po") or "").strip().lower() == low
                 and (r.get("of_record") or r.get("value") is not None)]
        of_rec = [r for r in by_po if r.get("of_record")] or by_po
        if len(of_rec) == 1:
            oid = (ids_map.get(str(of_rec[0].get("handle") or "")) or {}).get("object_id")
            if isinstance(oid, str):
                return oid
    return None


def _po_number_variants(candidate: str) -> list[str]:
    """Canonical uppercase PO number lookup variants (e.g. ``5482`` -> ``5482, PO5482, PO-5482``)."""
    raw = candidate.strip().upper()
    if not raw or len(raw) > 60 or "," in raw:
        return []
    bare = re.sub(r"^(?:PURCHASE\s*ORDER|PO)\s*[:#\-\s]*", "", raw, flags=re.IGNORECASE).strip()
    variants: list[str] = [raw]
    if bare:
        for alt in (bare, f"PO{bare}", f"PO-{bare}"):
            if alt not in variants:
                variants.append(alt)
    return variants


def _prefer_purchase_order(view: Any, candidate: str) -> Optional[str]:
    """Resolve a PurchaseOrder business reference (including bare FileMaker/Portal PO numbers
    such as ``5482`` / ``PO5482``) via the guarded ``purchase_orders`` view before falling back
    to identifier lookups that can collide with internal ``fm_generated_po_id`` row keys."""
    variants = _po_number_variants(candidate)
    if not variants:
        return None
    from .page_parts import plx_page_rows
    got = plx_page_rows(view, [{
        "name": "purchase_orders_by_numbers",
        "params": {"numbers": ",".join(variants)},
    }], ids=True)
    if got is None:
        return None
    rows = got[0].get("purchase_orders_by_numbers") or []
    ids_map = got[1]
    if not rows:
        return None
    non_pilot = [r for r in rows if not r.get("pilot")] or rows
    raw = variants[0]
    var_set = set(variants)

    def _oid_of(matches: list[dict[str, Any]]) -> Optional[str]:
        oids = []
        for r in matches:
            oid = (ids_map.get(str(r.get("handle") or "")) or {}).get("object_id")
            if isinstance(oid, str) and oid not in oids:
                oids.append(oid)
        return oids[0] if len(oids) == 1 else None

    exact_po = [r for r in non_pilot if str(r.get("po_number") or "").strip().upper() == raw]
    if exact_po:
        oid = _oid_of(exact_po)
        if oid:
            return oid
    by_po = [r for r in non_pilot if str(r.get("po_number") or "").strip().upper() in var_set]
    if by_po:
        oid = _oid_of(by_po)
        if oid:
            return oid
    by_supplier_po = [
        r for r in non_pilot
        if str(r.get("supplier_po_number") or "").strip().upper() in var_set
    ]
    if by_supplier_po:
        oid = _oid_of(by_supplier_po)
        if oid:
            return oid
    return None


def resolve_object(view: Any, object_type: str, object_id: str) -> str:
    """The object id a page asks for: given whole (``<Type>:...``), else the one record of
    that type a business reference finds for the reader; several or none: not found."""
    if ":" in object_id and (object_id.split(":", 1)[0].lower()
                             == object_type.replace("_", "").lower()
                             or re.fullmatch(r"[A-Z][A-Za-z0-9]{1,63}:[a-z][\w.]*:\{.*\}",
                                             object_id)):
        # a whole object id names its own type ("item" links once opened Product ids).
        # Sage ontology keys store trailing fixed-width padding as literal "%20" in object_id,
        # which HTTP path decoding turns into spaces; match the stored "%20" form when needed.
        if " " in object_id:
            pct = object_id.replace(" ", "%20")
            vis = getattr(getattr(view, "access", None), "visible_objects", None)
            if callable(vis):
                found = vis((object_id, pct))
                if object_id not in found and pct in found:
                    return pct
        return object_id
    # a bare business code (``/customer/AQUIS12``): the identifier table first; one record
    # of the type the reader may read is the page; several (a number two suppliers' orders
    # share) are never merged: the page lists them to choose from (``RecordAmbiguous``); a
    # code it cannot decide (or none of whose records the reader reads) is the find's
    lookup = getattr(getattr(view, "access", None), "identifier_records", None)
    wanted = object_type.replace("_", "").lower()   # "assembly_order" is AssemblyOrder
    for candidate in _resolution_candidates(object_type, object_id):
        if wanted == "salesorder":
            priced = _prefer_priced_sales_order(view, candidate)
            if priced:
                return priced
        if wanted == "purchaseorder":
            po_oid = _prefer_purchase_order(view, candidate)
            if po_oid:
                return po_oid
        named = lookup(candidate, object_type) if callable(lookup) else None
        if named:
            if len(named) != 1:
                raise RecordAmbiguous(named)
            return next(iter(named))
        result = view._call("plx.find", {"query": candidate[:200], "object_type": object_type,
                                         "limit": 3})
        if (result.get("error") or {}).get("code") == "invalid_input":
            result = view._call("plx.find", {"query": candidate[:200], "limit": 3})
        found = [c["object"]["object_id"] for c in result.get("candidates") or ()
                 if isinstance((c.get("object") or {}).get("object_id"), str)
                 and str(c["object"].get("object_type", "")).lower() == wanted]
        if len(found) == 1:
            return found[0]
    raise RecordNotFound()   # never merged: two matches are no page
