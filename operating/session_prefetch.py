"""The reads an agent session starts with: the records the question names, found and read
before the session's first turn (``agent_session.HostGate`` prefetch), whatever the
question asks about them.

Nothing here reads what a question asks. The question's identifiers come from the one
identifier grammar (``query_understanding.identifier_leads``) and its names and codes
from the resolver (``plx.find`` mode ``entities``); every record found as the one record
of a mention is then read the same way, by what the record is, never by what was asked:
its card (``plx.object``: every source's values with citations, conflicts, identity
edges and linked counts per link type) and, for a record a declared process runs on
(``ontology/schema/process``), its process (``plx.process``: stages, the next stage,
overdue stages, quantity checks, conflicts). The session sees every candidate and
chooses; an ambiguous mention is left to it. Reads only, as the reader.
"""

from __future__ import annotations

import functools
import json
from pathlib import Path
import re
from typing import Any, Mapping, Optional, Sequence

MAX_MENTIONS = 6     # identifiers of one question looked up first
MAX_ROOTS = 4        # records read in the follow-up round
MAX_PER_ENTITY = 2   # records of one resolved name read (the same thing in two systems)
MAX_BUNDLE_CODES = 2   # distinct entity codes bundled for parallel search / lifecycle pre-fetch
MAX_BUNDLE_READS = 6   # total parallel Turn-0 pre-fetch reads per question
PROCESS_DIR = Path(__file__).resolve().parents[1] / "ontology" / "schema" / "process"
# Own-company aliases must never auto-prefetch intercompany customer accounts (e.g. PETRA-1, LP)
# when an employee asks about our own business ("How is Petra doing financially?").
_OWN_COMPANY_NAMES = frozenset({
    "petra", "plx", "petra soap", "petra hygienic", "petra hygienic systems",
})


@functools.lru_cache(maxsize=1)
def process_root_types() -> frozenset[str]:
    """The object types a declared process runs on (each graph's ``root_type``)."""
    out: set[str] = set()
    for path in PROCESS_DIR.glob("*.json"):
        if path.name.startswith("_"):
            continue
        try:
            root = json.loads(path.read_text(encoding="utf-8")).get("root_type")
        except (OSError, ValueError):
            continue
        if isinstance(root, str) and root:
            out.add(root)
    return frozenset(out)


def mention_key(text: Any) -> str:
    """One mention's form for telling whether it was looked up already: its letters and
    digits, upper case ("PO#90412", "po 90412" and "PO90412" are one)."""
    return re.sub(r"[^0-9A-Z]", "", str(text or "").upper())


def _identifier_leads(question: str) -> list[Any]:
    from . import query_understanding as qu
    try:
        return list(qu.identifier_leads(question))
    except Exception:  # noqa: BLE001 - unread: the resolver still looks
        import logging
        logging.getLogger("operating.session_prefetch").warning(
            "session_prefetch: identifier_leads failed", exc_info=True)
        return []


def _code_key(lead: Any) -> str:
    """One normalized lookup key for an identifier lead: prefer a normalized form without
    spaces that starts with a letter when present, else the first form or text."""
    forms = [str(f).strip() for f in (getattr(lead, "forms", None) or ()) if isinstance(f, str) and f.strip()]
    for form in forms:
        if form[0].isalpha() and " " not in form:
            return form
    return forms[0] if forms else str(getattr(lead, "text", "") or "").strip()


def question_named(question: str) -> tuple[list[Any], list[str]]:
    """The one definition of what a question names: ``(identifier_leads, entity_names)``.
    Uses the identifier grammar (``query_understanding.identifier_leads``) for codes and
    ``entity_resolution.mentions`` for entity names, with no extra regexes."""
    if not isinstance(question, str) or not question.strip():
        return [], []
    leads = _identifier_leads(question)
    names: list[str] = []
    try:
        from . import entity_resolution, name_finder
        for mention in entity_resolution.mentions(question):
            if mention.get("kind") != "name":
                continue
            text = str(mention.get("text") or "").strip()
            if not text or text in names:
                continue
            if " ".join(text.lower().split()) in _OWN_COMPANY_NAMES:
                continue
            try:
                name_finder.words(text)
            except name_finder.NamesInputError:
                continue
            names.append(text)
    except Exception:  # noqa: BLE001 - name extraction failure never blocks pre-reads
        import logging
        logging.getLogger("operating.session_prefetch").warning(
            "session_prefetch: mention extraction failed", exc_info=True)
    return leads, names


def _context_record_args(record: str) -> Optional[dict[str, Any]]:
    """Parse a page's open record id (handle, ``Type:system:number``, or plain code) into
    ``plx.sql`` record-card arguments without regexes."""
    raw = str(record or "").strip()
    if not raw:
        return None
    if "://" in raw:
        return {"record": raw}
    parts = raw.split(":", 2)
    if len(parts) == 3 and parts[0].isidentifier() and parts[2].strip():
        return {"record": parts[2].strip(), "type": parts[0]}
    return {"record": raw}


def sql_reads(question: str, *, context_record: Optional[str] = None
              ) -> list[tuple[str, dict[str, Any]]]:
    """The deterministic ``plx.sql`` pre-reads for what ``question`` names (shared with
    ``first_reads`` through ``question_named``): ``{"record": ...}`` for codes and open
    record context, ``{"names": ...}`` for entity names. Deduplicated in order."""
    out: list[tuple[str, dict[str, Any]]] = []
    seen: set[str] = set()

    def add(args: Mapping[str, Any]) -> None:
        key = json.dumps(args, sort_keys=True)
        if key not in seen:
            seen.add(key)
            out.append(("plx.sql", dict(args)))

    if context_record:
        args = _context_record_args(context_record)
        if args:
            add(args)

    leads, names = question_named(question)
    for lead in leads:
        key = _code_key(lead)
        if key:
            add({"record": key})
    for name in names:
        add({"names": name})
    return out


def _is_plain_code(value: str) -> bool:
    """True when ``value`` is a short human-readable identifier (not a handle, JSON key,
    or raw UUID) suitable for Turn-0 ``plx.search`` / ``plx.po_lifecycle`` pre-fetch."""
    text = str(value or "").strip()
    if not text or len(text) > 40 or "://" in text or "{" in text or "}" in text:
        return False
    if not any(ch.isdigit() for ch in text):
        return False
    hex_only = text.replace("-", "")
    if len(hex_only) >= 24 and all(ch in "0123456789abcdefABCDEF" for ch in hex_only):
        return False
    return True


def _is_po_lead(lead: Any) -> bool:
    types = getattr(lead, "types", None) or ()
    return "PurchaseOrder" in types or getattr(lead, "prefer", None) == "PurchaseOrder"


def _search_key(lead: Any) -> str:
    """The query string to pass to ``plx.search`` for ``lead``: exact normalized code
    when the identifier matched an exact shape/label, else the verbatim form in the
    question (e.g. ``1000012345`` for ``Lot 1000012345`` instead of synthetic ``LOT-...``)."""
    if getattr(lead, "exact", False):
        return _code_key(lead)
    raw = str(getattr(lead, "text", "") or "").upper()
    forms = [str(f).strip() for f in (getattr(lead, "forms", None) or ()) if isinstance(f, str) and f.strip()]
    verbatim = [f for f in forms if f.upper() in raw and _is_plain_code(f)]
    if verbatim:
        return max(verbatim, key=len)
    return _code_key(lead)


def entity_bundle(question: str, *, context_record: Optional[str] = None,
                  allow_records: bool = True, allow_search: bool = True,
                  allow_po_lifecycle: bool = False) -> list[tuple[str, dict[str, Any]]]:
    """Turn-0 parallel pre-fetch bundle for an entity-named Ask (shared through
    ``question_named``): combines the deterministic ``plx.sql`` card/name reads with
    parallel ``plx.po_lifecycle`` (for PurchaseOrder codes when available) and
    ``plx.search`` (for named codes or a single unambiguous entity name). Returns ``[]``
    immediately (0 calls) when the question names no entity or open record."""
    out: list[tuple[str, dict[str, Any]]] = []
    seen: set[str] = set()

    def add(tool: str, args: Mapping[str, Any]) -> None:
        if len(out) >= MAX_BUNDLE_READS:
            return
        key = json.dumps([tool, dict(args)], sort_keys=True)
        if key not in seen:
            seen.add(key)
            out.append((tool, dict(args)))

    ctx_args = _context_record_args(context_record) if context_record else None
    leads, names = question_named(question)
    if not ctx_args and not leads and not names:
        return []

    if allow_records:
        if ctx_args:
            add("plx.sql", ctx_args)
        for lead in leads:
            key = _code_key(lead)
            if key:
                add("plx.sql", {"record": key})
        for name in names:
            add("plx.sql", {"names": name})

    po_codes: list[str] = []
    search_codes: list[str] = []
    if ctx_args and _is_plain_code(str(ctx_args.get("record") or "")):
        code = str(ctx_args["record"]).strip()
        if ctx_args.get("type") == "PurchaseOrder":
            po_codes.append(code)
        search_codes.append(code)
    for lead in leads:
        code = _code_key(lead)
        if code and _is_plain_code(code) and _is_po_lead(lead) and code not in po_codes:
            po_codes.append(code)
        skey = _search_key(lead)
        if skey and _is_plain_code(skey) and skey not in search_codes:
            search_codes.append(skey)

    if allow_po_lifecycle:
        for code in po_codes[:MAX_BUNDLE_CODES]:
            add("plx.po_lifecycle", {"po": code})
    if allow_search:
        for skey in search_codes[:MAX_BUNDLE_CODES]:
            add("plx.search", {"query": skey})
        if not search_codes and not ctx_args and len(names) == 1 and 1 <= len(names[0].split()) <= 3:
            add("plx.search", {"query": names[0]})
    return out


def first_reads(question: str, looked: Optional[Mapping[str, Any]] = None
                ) -> list[tuple[str, dict[str, Any]]]:
    """The records ``question`` names, looked up as the reader: each identifier the
    grammar reads (typed when its label says the type) and the question's names and
    codes resolved; [] for an empty question.

    ``looked``: what the Ask already looked up as this reader for this question before
    the session (``objective_runner.find_roots``): ``mentions`` (each identifier it
    looked up, whatever it found) and ``entities`` (True: the resolver ran on the
    question). Those lookups are not made again: measured on the 2026-11-07 graded runs,
    44 of 114 sessions repeated them first (12-14 s median each) and 3 of the 89 repeats
    found a record the Ask had not. An identifier only this grammar reads is still
    looked up."""
    if not isinstance(question, str) or not question.strip():
        return []
    done = {mention_key(m) for m in (looked or {}).get("mentions") or ()
            if isinstance(m, str)} - {""}
    out: list[tuple[str, dict[str, Any]]] = []
    leads, _names = question_named(question)
    seen: set[str] = set()
    for lead in leads:
        key = (lead.forms[0] if lead.forms else lead.text).upper()
        if key in seen:
            continue
        seen.add(key)
        if len(seen) > MAX_MENTIONS:
            break
        if {mention_key(form) for form in (lead.text, *(lead.forms or ()))} & done:
            continue   # the Ask looked it up already
        find: dict[str, Any] = {"query": lead.text[:200], "limit": 10}
        if lead.types and len(lead.types) == 1:
            find["object_type"] = lead.types[0]
        out.append(("plx.find", find))
    if not (looked or {}).get("entities"):
        out.append(("plx.find", {"mode": "entities", "text": question[:2000]}))
    return out


def _roots(result: Any) -> list[tuple[str, str]]:
    """(object_id, object_type) of the records a find result found as the one record of
    its mention: a find with one candidate, or each name the resolver matched."""
    if not isinstance(result, Mapping):
        return []
    out: list[tuple[str, str]] = []
    candidates = [c.get("object") for c in result.get("candidates") or ()
                  if isinstance(c, Mapping) and isinstance(c.get("object"), Mapping)]
    if result.get("status") == "found" and len(candidates) == 1:
        out.append((candidates[0].get("object_id"), candidates[0].get("object_type")))
    for entity in result.get("entities") or ():
        if not isinstance(entity, Mapping) or entity.get("status") != "match":
            continue
        records = [r.get("object") for r in entity.get("records") or ()
                   if isinstance(r, Mapping) and r.get("status") == "match"
                   and isinstance(r.get("object"), Mapping)]
        out += [(r.get("object_id"), r.get("object_type") or entity.get("object_type"))
                for r in records[:MAX_PER_ENTITY]]
    return [(oid, kind) for oid, kind in out if isinstance(oid, str) and oid]


def follow_reads(done: Sequence[tuple[str, Mapping[str, Any], Any]]
                 ) -> list[tuple[str, dict[str, Any]]]:
    """Given the first reads (each read's name, arguments and result), each record found
    read the same way (module doc), at most ``MAX_ROOTS``; [] when none was found."""
    roots: dict[str, str] = {}
    for name, _arguments, result in done:
        if name == "plx.find":
            for oid, kind in _roots(result):
                roots.setdefault(oid, kind or "")
    out: list[tuple[str, dict[str, Any]]] = []
    processes = process_root_types()
    for oid, kind in list(roots.items())[:MAX_ROOTS]:
        out.append(("plx.object", {"object_id": oid}))
        if kind in processes:
            out.append(("plx.process", {"from": oid}))
    return out


def root_reads(roots: Sequence[Mapping[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """The first reads of a question whose records the Ask already found (the lookup it
    made while the front door read the question, ``operator_api.preread``): each record
    and its copies in other systems read the way ``follow_reads`` reads a found record,
    at most ``MAX_ROOTS``, with no lookup made again; [] when none was found. ``roots``:
    mappings with ``object_id``, optionally ``object_type`` and ``same_as`` (ids)."""
    found: dict[str, str] = {}
    for root in roots:
        if not isinstance(root, Mapping):
            continue
        ids = [root.get("object_id"), *(root.get("same_as") or ())]
        for n, oid in enumerate(ids):
            if isinstance(oid, str) and oid:
                kind = root.get("object_type") if n == 0 else None
                found.setdefault(oid, str(kind or oid.split(":", 1)[0]))
    out: list[tuple[str, dict[str, Any]]] = []
    processes = process_root_types()
    for oid, kind in list(found.items())[:MAX_ROOTS]:
        out.append(("plx.object", {"object_id": oid}))
        if kind in processes:
            out.append(("plx.process", {"from": oid}))
    return out
