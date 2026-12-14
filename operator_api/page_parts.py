"""Parts of a record page: page stamps and inbox state, section plans, customer summary,
plan runs (late, landed cost, people), order state, links and their evidence, and the
source payload of a cited row.

Moved from ``operator_api.backend`` by concern (no behaviour change); every name is
re-exported there."""

from __future__ import annotations

import contextvars
import hashlib
import functools
import logging
from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Iterable, Iterator, Mapping, Optional, Sequence

log = logging.getLogger(__name__)

from . import models as m
from .errors import RecordNotFound
from . import presentation
from .page_core import (
    clean_enum,
    clean_number_text,
    clean_person,
    clean_subject,
    clean_text,
    fix_po_prefix,
)
from operating import sales_order_status as so_status
from .serving import (MAX_SOURCES_PER_FACT, citation_handle, object_url, plain,
    record_words, system_of)
from .answers import (CUSTOMER_ORDERS, _CURRENCY, _DECIMAL, _aggregate_read,
    _decimal_money, _grouped, _related, hidden_from_counts, words_of)
from .suggest import (system_word)


def _delta_layers(view: Any) -> Any:
    """The delta layers the reader's host answers with (``delta_layer_stamp``), so a kept
    page is new with each delta cycle; a host that cannot say keys nothing kept."""
    stamp = getattr(view.access, "delta_layer_stamp", None)
    return stamp() if callable(stamp) else None


def overlay_stamp(view: Any) -> Any:
    """The row-delta overlay the reader's host answers with now (inside its ``_request``);
    None without one."""
    stamp = getattr(getattr(view, "access", None), "overlay_stamp", None)
    try:
        return stamp() if callable(stamp) else None
    except Exception:  # noqa: BLE001 - an unreadable stamp keys nothing kept
        return ("unreadable", time.monotonic())


def watcher_stamp(view: Any) -> Optional[tuple]:
    """The AI watcher's state beside the store (a run, a dismissal or its switch is a new
    key; ``operating.ai_watcher.stamp``), or None without a store."""
    from operating import ai_watcher
    path = getattr(getattr(view, "store_status", None), "store_path", None)
    return None if path is None else ai_watcher.stamp(Path(path))


def inbox_stamp(view: Any) -> Optional[tuple]:
    """The gap inbox's content now, but for the readers' "seen" marks (``inbox_content``),
    or None when the workspace names no store. A "seen" mark changes no list, count or
    card but the briefing's, whose key also holds the reader's own last visit
    (``last_visit_of``): one reader's visit never makes every reader's Home read again."""
    from operating.proactive_engine import inbox_path   # tests patch it there
    path = getattr(getattr(view, "store_status", None), "store_path", None)
    if path is None:
        return None
    inbox = inbox_path(path)
    files = inbox_files(inbox)
    size = files[0][1] if files[0] is not None else 0
    # On large production inboxes (>4 MiB, ~146 MB live), hashing synchronously adds >1.2 s
    # to cold trail / label-revision requests; compute in the background and return instantly.
    return inbox_content(inbox, files, wait=size < 4 * 1024 * 1024)


def inbox_state(inbox: Path, wait: bool = True) -> tuple:
    """``inbox_content`` of the inbox file as it is now (``wait`` False: never waits
    for its digest, see there)."""
    return inbox_content(inbox, inbox_files(inbox), wait=wait)


# What a "seen" mark writes (``proactive_engine.record_visit``): left out of the inbox's
# content stamp.
INBOX_VISIT_TABLES = frozenset({"visits"})
_INBOX_CONTENT: dict[tuple, tuple] = {}   # (inbox, file state) -> its content stamp
_INBOX_CONTENT_LOCK = threading.Lock()
# one digest read at a time per inbox (any state): a burst of writes made several file
# states at once, and each was read in full on a thread of its own beside the others
_INBOX_READING: dict[str, threading.Lock] = {}
_INBOX_BACKGROUND: set[str] = set()   # inboxes with a background digest read under way


def _inbox_lock(inbox: Path) -> threading.Lock:
    with _INBOX_CONTENT_LOCK:
        return _INBOX_READING.setdefault(str(inbox), threading.Lock())


def inbox_content(inbox: Path, files: tuple, wait: bool = True) -> tuple:
    """A digest of every table of the inbox but the "seen" marks, read once per file
    state ``files`` (the file's and its write-ahead log's change time and size); the file
    state itself when there is no inbox or it cannot be read (a change is then a new
    key, as any write is). One digest of an inbox is read at a time: callers asking for
    a state wait for the read under way, then find theirs or read it.

    ``wait`` False (a request's inputs stamp): a state not read yet answers
    ``("pending", files)`` at once and is read in the background, one background read
    per inbox at a time, which then reads the newest state if it moved meanwhile (never
    each state of a burst of writes). Every "seen" mark writes the inbox, and reading all
    of it (116 MB, 2.7 s, 2026-11-11) on the request that next looked made every
    reader's next page wait; a pending state equals no digest, so a page kept under the
    digest is served marked stale meanwhile."""
    if files[0] is None:
        return files
    key = (str(inbox), files)
    with _INBOX_CONTENT_LOCK:
        held = _INBOX_CONTENT.get(key)
    if held is not None:
        return held
    if not wait:
        with _INBOX_CONTENT_LOCK:
            start = str(inbox) not in _INBOX_BACKGROUND
            if start:
                _INBOX_BACKGROUND.add(str(inbox))
        if start:
            threading.Thread(target=_inbox_background, args=(inbox, files),
                             name="inbox-digest", daemon=True).start()
        return ("pending",) + files
    with _inbox_lock(inbox):
        with _INBOX_CONTENT_LOCK:
            held = _INBOX_CONTENT.get(key)
        if held is not None:
            return held
        return _inbox_digest(inbox, key, files)


def _inbox_background(inbox: Path, files: tuple) -> None:
    """The background read of ``inbox_content``: ``files``' digest, then the newest
    state's while the inbox moved on during the read; the inbox's background mark is
    cleared under the same lock that checks it, so a state asked meanwhile is read."""
    try:
        while True:
            try:
                inbox_content(inbox, files)
            except Exception:  # noqa: BLE001 - the next request reads it
                pass
            now = inbox_files(inbox)
            with _INBOX_CONTENT_LOCK:
                if now == files or now[0] is None or (str(inbox), now) in _INBOX_CONTENT:
                    _INBOX_BACKGROUND.discard(str(inbox))
                    return
            files = now
    except BaseException:
        with _INBOX_CONTENT_LOCK:
            _INBOX_BACKGROUND.discard(str(inbox))
        raise


def inbox_files(inbox: Path) -> tuple:
    """The inbox file's and its write-ahead log's (change time, size), None for one
    missing."""
    out = []
    for file in (inbox, inbox.with_name(inbox.name + "-wal")):
        try:
            found = os.stat(file)
            out.append((found.st_mtime_ns, found.st_size))
        except OSError:
            out.append(None)
    return tuple(out)


def _inbox_digest(inbox: Path, key: tuple, files: tuple) -> tuple:
    """Each table's rows (but the "seen" marks) as quoted values, sorted and joined
    inside SQLite: one statement a table, so the sort runs off the interpreter lock (a
    row-at-a-time Python sort of 0.5 M rows held it for seconds, and every request of
    the API waited behind it)."""
    try:
        conn = sqlite3.connect(f"file:{inbox}?mode=ro", uri=True, timeout=30)
    except sqlite3.Error:
        return files
    try:
        digest = hashlib.blake2b(digest_size=16)
        conn.execute("BEGIN")   # one snapshot of every table
        tables = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")
            if row[0] not in INBOX_VISIT_TABLES]
        for table in tables:
            name = table.replace('"', '""')
            columns = [row[1] for row in conn.execute(f'PRAGMA table_info("{name}")')]
            digest.update(b"\0table\0" + table.encode())
            if not columns:
                continue
            row = " || char(31) || ".join(
                'quote("' + column.replace('"', '""') + '")' for column in columns)
            joined = conn.execute(
                f'SELECT group_concat(r, char(30)) FROM (SELECT {row} AS r FROM "{name}" '
                "ORDER BY r)").fetchone()[0]
            if joined:
                digest.update(joined.encode("utf-8", "surrogatepass"))
        stamp = ("content", digest.hexdigest())
    except sqlite3.Error:
        return files
    finally:
        conn.close()
    with _INBOX_CONTENT_LOCK:
        if len(_INBOX_CONTENT) >= 64:
            _INBOX_CONTENT.clear()
        _INBOX_CONTENT[key] = stamp
    return stamp


def identity_of(view: Any) -> Optional[tuple]:
    """The reader's identity in the sources (``ObjectWorkspace.identity``: addresses and
    object ids), for the briefing's key: an address confirmed or removed is a new key.
    None when the view names none."""
    get = getattr(view, "identity", None)
    if not callable(get):
        return None
    try:
        found = get()
    except Exception:  # noqa: BLE001 - undecidable: a key of its own, read again
        return ("unreadable", time.monotonic())
    return (tuple(sorted(getattr(found, "addresses", ()))),
            tuple(sorted(getattr(found, "object_ids", ()))), getattr(found, "basis", None))


def last_visit_of(view: Any) -> tuple:
    """("visit", when this reader last marked its briefing seen): the briefing's own key
    part (its "new since your visit" marks and counts read it)."""
    from operating.proactive_engine import inbox_path   # tests patch it there
    from operating.proactive_engine_inbox import last_visit, reader_key as visitor
    path = getattr(getattr(view, "store_status", None), "store_path", None)
    if path is None:
        return ("visit", None)
    return ("visit", last_visit(inbox_path(path), visitor(view.actor)))


def _search_marked(view: Any, oid: str) -> None:
    """KeyError (not found, as any record the reader may not see) when the document's
    search chunks carry a marking the reader does not hold (a pay stub, an offer letter,
    a payroll-labelled file: ``operating.search.document_marks``)."""
    from operating.search import document_marks
    if not document_marks.enabled():
        return
    try:
        grant = getattr(view.access, "grant", None)
        held = frozenset(grant()[1]) if callable(grant) else frozenset()
    except Exception:  # noqa: BLE001 - undecidable: nothing held (fail closed)
        held = frozenset()
    if oid in document_marks.withheld([oid], held):
        raise RecordNotFound()


def merged(page: m.ObjectPage, section: m.ObjectSection) -> m.ObjectPage:
    """``page`` with ``section`` merged as the app merges it (a status, the not-found
    items the trail restates, and the section's own parts)."""
    update: dict[str, Any] = {}
    if section.section == "late":
        if section.status is not None:
            update["status"] = section.status
        update["late_lines"] = section.late_lines
    elif section.section == "people":
        update["people"] = section.people
    elif section.section == "landed_cost":
        update["landed_cost"] = section.landed_cost
    elif section.section == "margin":
        update["profitability"] = section.profitability
        update["profitability_choices"] = section.profitability_choices
    elif section.section == "knows":
        update["knows"] = section.knows
    elif section.section == "documents":
        update["documents"] = section.documents
    elif section.section == "formula":
        update["formula"] = section.formula
    elif section.section == "trail":
        update["trail"] = section.trail
        if section.not_found is not None:
            update["not_found"] = section.not_found
        if section.proposals is not None:
            update["proposals"] = section.proposals
    return page.model_copy(update=update)


IMPACT_MODES = ("what_if", "why")


def impact_change_words(change: Mapping[str, Any]) -> str:
    kind = change.get("kind")
    if kind == "delay":
        return f"delayed {change.get('days')} days"
    if kind == "price_change":
        return f"price changed {change.get('percent')}%"
    return {"out_of_stock": "out of stock", "customer_lost": "customer lost"}.get(
        str(kind), clean_enum(kind) or str(kind))


# The plan (``ontology/plans``) each section runs, if any.
SECTION_PLANS = {"late": "late_po", "people": "people_on_record",
                 "landed_cost": "landed_cost"}
# A page's sections that run a plan (read in order, in one read) and the rest (each read
# on its own, on the section pool when it serves).
PLAN_SECTIONS = tuple(s for s in m.PAGE_SECTIONS if s in SECTION_PLANS)
POOL_SECTIONS = tuple(s for s in m.PAGE_SECTIONS if s not in SECTION_PLANS)


# The records whose page has a trail section: a purchase order's lateness trail, and the
# materials walk of a customer order or a customer (``trail.for_page``).
TRAIL_TYPES = ("PurchaseOrder", "SalesOrder", "Customer")


def plans_before(section: str) -> tuple[str, ...]:
    """The plans of the page's sections read before ``section`` (``m.PAGE_SECTIONS``
    order) by the page's full read."""
    names = list(m.PAGE_SECTIONS)
    before = names[:names.index(section)] if section in names else []
    return tuple(SECTION_PLANS[n] for n in before if n in SECTION_PLANS)


# What a customer's record is summed and listed from: (link from the record walked in
# reverse, its date property, what the sum is called). Each total is the records' own
# ``subtotal`` (excluding tax) per currency over the last ``CUSTOMER_DAYS``.
CUSTOMER_SUMS = (("SalesInvoice.billed_to", "invoice_date", "Invoiced (excluding tax)"),
                 ("SalesOrder.ordered_by", "order_date", "Ordered (excluding tax)"))
CUSTOMER_DAYS = 365
CUSTOMER_ROWS = 5


def _cited(backend: "WorkspaceBackend", view: Any, citations: Iterable[Any],
           limit: int = 3) -> list[m.Source]:
    """The first ``limit`` cited records the reader may open, as sources."""
    handles = list(dict.fromkeys(c.get("l1_handle") for c in citations or ()
                                 if isinstance(c, Mapping) and isinstance(c.get("l1_handle"),
                                                                          str)))
    decided = view.access.decide(handles) if handles else {}
    return [backend._source(view, h) for h in handles if decided.get(h) is None][:limit]


def page_knows(view: Any, oid: str) -> Optional[m.PersonKnows]:
    """A person's page section from ``plx.aggregate`` mode ``who_knows`` read as this
    reader (``operating.who_knows``: the people exclusion first, counts only); None when
    the reader may not see the person or the mode refused."""
    got = view._call("plx.aggregate", {"mode": "who_knows", "person": oid,
                                       "measure": {"op": "count"}, "object_type": "Person"})
    if not isinstance(got, Mapping) or got.get("error"):
        return None
    found = [p for p in got.get("people") or () if isinstance(p, Mapping)
             and p.get("person") == oid]
    if not found:
        return None
    one = found[0]

    def records(kind: str) -> list[m.KnownRecord]:
        out = []
        for r in one.get(kind) or ():
            rid = str(r.get("object_id") or "")
            # the record's name arrives as source text in its envelope (shown, never run)
            label = r.get("label")
            label = label.get("untrusted_text") if isinstance(label, Mapping) else label
            out.append(m.KnownRecord(object_id=rid, label=clean_text(label),
                                     url=object_url(rid.split(":", 1)[0], rid),
                                     messages=int(r.get("messages") or 0)))
        return out
    waiting = one.get("waiting_on_them")
    return m.PersonKnows(messages=int(one.get("messages") or 0), customers=records("customers"),
                         suppliers=records("suppliers"), items=records("items"),
                         waiting_on_them=waiting if isinstance(waiting, int) else None,
                         complete=bool(got.get("complete")))


# The record types a formula section reads (``business_documents.view_formula_lines``).
FORMULA_TYPES = ("Product", "FgItem")


def _text(value: Any, limit: int) -> str:
    """A sheet's own text (an ``untrusted_text`` envelope's text): shown, never run."""
    if isinstance(value, Mapping):
        value = value.get("untrusted_text")
    return "" if value is None else clean_text(value, max_len=limit)


def _decimal_text(value: Any) -> Optional[str]:
    """A stated number as exact text (never a float's rounding); None for none."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Mapping):
        value = value.get("value")
    return None if value is None else clean_number_text(value, max_decimals=6)


def page_formula(view: Any, oid: str) -> Optional[m.ProductFormula]:
    """A product's page section from ``plx.aggregate`` mode ``business_documents`` view
    ``formula_lines`` read as this reader (the people exclusion first; a sheet, line or
    supplier item the reader may not read is counted, never shown): each sheet with its
    lines in sheet order, a part linked to the one raw material its code names. None when
    the mode refused, the people exclusion is unavailable or no sheet was found."""
    got = view._call("plx.aggregate", {"mode": "business_documents", "view": "formula_lines",
                                       "customer": oid})
    if not isinstance(got, Mapping) or got.get("error") or got.get("withheld"):
        return None
    counts = got.get("counts") if isinstance(got.get("counts"), Mapping) else {}
    withheld = got.get("withheld_counts") if isinstance(got.get("withheld_counts"),
                                                         Mapping) else {}
    sheets: dict[str, m.FormulaSheet] = {}
    for row in got.get("rows") or ():
        if not isinstance(row, Mapping) or row.get("subject") != oid:
            continue
        doc = row.get("document")
        if not isinstance(doc, str) or not doc:
            continue
        if row.get("kind") == "sheet":
            if row.get("basis") not in ("code", "name") or \
                    row.get("status") not in ("complete", "partial"):
                continue   # a sheet the view did not decide is never shown as one
            missing = row.get("missing_lines")
            sheets[doc] = m.FormulaSheet(
                document=m.ObjectRef(object_id=doc, type=doc.split(":", 1)[0],
                                     label=_text(row.get("name"), 160) or record_words(doc),
                                     open_url=object_url(doc.split(":", 1)[0], doc)),
                formula_code=_text(row.get("formula_code"), 40) or None,
                dated=row.get("dated") if isinstance(row.get("dated"), str) else None,
                basis=row["basis"], status=row["status"],
                share_total=_decimal_text(row.get("share_total")),
                missing_lines=len(missing) if isinstance(missing, list) else 0)
        elif row.get("kind") == "component" and doc in sheets:
            item = row.get("item")
            label = _text(row.get("description"), 160) or _text(row.get("part"), 60)
            sheets[doc].components.append(m.FormulaComponent(
                no=_text(row.get("no"), 20) or None, part=_text(row.get("part"), 60),
                description=_text(row.get("description"), 300),
                share_percent=_decimal_text(row.get("share_percent")),
                quantity=_decimal_text(row.get("quantity")),
                unit=_text(row.get("unit"), 20) or None,
                check=_text(row.get("check"), 200) or None,
                item=m.ObjectRef(object_id=item, type=item.split(":", 1)[0], label=label,
                                 open_url=object_url(item.split(":", 1)[0], item))
                if isinstance(item, str) and item else None,
                supplier_items=len(row.get("supplier_items") or ())))
    if not sheets:
        return None
    _price_components(view, list(sheets.values()))
    return m.ProductFormula(
        sheets=list(sheets.values()),
        unresolved_parts=int(counts.get("part_unresolved") or 0),
        withheld=sum(int(n) for n in withheld.values() if isinstance(n, int)),
        other_products=int(counts.get("sheet_other_product") or 0),
        portal_lines_served=not counts.get("portal_formula_lines_not_served"),
        complete=bool(got.get("complete")))


# kg in one unit a PO line states its price per (exact: 1 lb = 0.45359237 kg)
KG_PER_UNIT = {"kg": Decimal(1), "kgs": Decimal(1), "kilogram": Decimal(1),
               "kilograms": Decimal(1), "g": Decimal("0.001"), "gram": Decimal("0.001"),
               "grams": Decimal("0.001"), "lb": Decimal("0.45359237"),
               "lbs": Decimal("0.45359237")}


def _price_components(view: Any, sheets: list[m.FormulaSheet]) -> None:
    """Each resolved line's raw-material last PO price (``plx.aggregate`` business_documents
    view ``item_po_prices`` as this reader: a price the reader may not read is not shown),
    and per sheet the material cost per kg of the product (``m.MaterialCost``)."""
    wanted = list(dict.fromkeys(c.item.object_id for sh in sheets for c in sh.components
                                if c.item is not None))
    if not wanted:
        return
    got = view._call("plx.aggregate", {"mode": "business_documents", "view": "item_po_prices",
                                       "items": [{"item": oid} for oid in wanted]})
    if not isinstance(got, Mapping) or got.get("error") or got.get("withheld"):
        return
    last: dict[str, m.FormulaPrice] = {}
    unsettled: set[str] = set()
    for row in got.get("rows") or ():
        if isinstance(row, Mapping) and row.get("item") in wanted and \
                not row.get("lines_withheld") and row.get("priced_lines") and \
                row.get("last") is None:
            unsettled.add(row["item"])   # two prices on its newest order day
        if not isinstance(row, Mapping) or not isinstance(row.get("last"), Mapping) \
                or row.get("item") not in wanted or row.get("lines_withheld"):
            continue   # a hidden PO line could be the newer price: none shown
        one = row["last"]
        if _decimal_text(one.get("price")) is None:
            continue
        po = one.get("po")
        last[row["item"]] = m.FormulaPrice(
            price=str(one["price"]), currency=one.get("currency"), uom=one.get("uom"),
            dated=one.get("dated"),
            po=m.ObjectRef(object_id=po, type=po.split(":", 1)[0],
                           label=fix_po_prefix("PO", one.get("po_number")) if one.get("po_number")
                           else record_words(po), open_url=object_url(po.split(":", 1)[0], po))
            if isinstance(po, str) and po else None)
    for sh in sheets:
        for c in sh.components:
            if c.item is not None and c.item.object_id in last:
                c.last_price = last[c.item.object_id]
        sh.material_cost = _material_cost(sh, unsettled)


def _material_cost(sheet: m.FormulaSheet, unsettled: set[str] = frozenset()
                   ) -> Optional[m.MaterialCost]:
    """Share x last price per kg over the sheet's lines (``m.MaterialCost``)."""
    if not any(c.last_price for c in sheet.components):
        return None
    total, priced, missing, currencies = Decimal(0), Decimal(0), [], set()
    for c in sheet.components:
        try:
            share = Decimal(c.share_percent) if c.share_percent is not None else None
        except InvalidOperation:
            share = None
        p = c.last_price
        kg = KG_PER_UNIT.get((p.uom or "").strip().lower()) if p else None
        if share is None:
            missing.append(f"{c.part}: no share on the sheet")
        elif p is None and c.item is not None and c.item.object_id in unsettled:
            missing.append(f"{c.part}: two prices on its latest order day")
        elif p is None:
            missing.append(f"{c.part}: no purchase price you can read")
        elif kg is None:
            missing.append(f"{c.part}: priced per {p.uom or 'unstated unit'}, not by weight")
        else:
            currencies.add(p.currency)
            total += share / Decimal(100) * Decimal(p.price) / kg
            priced += share
    if len(currencies) > 1 or None in currencies:
        # never added across currencies (or a price with none stated)
        return m.MaterialCost(per_kg=None, currency=None, priced_share=format(priced, "f"),
                              missing=missing + ["prices in more than one currency, or "
                                                 "none stated: not added"], complete=False)
    complete = not missing and sheet.status == "complete"
    return m.MaterialCost(per_kg=format(total.quantize(Decimal("0.0001")), "f")
                          if priced else None,
                          currency=next(iter(currencies), None),
                          priced_share=format(priced, "f"), missing=missing,
                          complete=complete)


def _refusal(code: Optional[str]) -> str:
    """Why a sum is not shown, as the tool said it: a unit or currency mix, or amounts
    this reader may not read (a marking it does not hold), never one for the other."""
    words = words_of(code)
    if re.search(r"unit|currenc|mix|role|not.numeric", words):
        return f"the amounts could not be summed ({words})"
    if re.search(r"withheld|marking|grant|access|permission|inaccessible", words):
        return "the amounts are not shown to you (they need access you do not hold)"
    return f"the amounts could not be read ({words or 'refused'})"


PAGE_READ_FAILED: "contextvars.ContextVar[str]" = contextvars.ContextVar(
    "page_read_failed", default="")   # why the last door-scoped page read failed, "" if it did not


def plx_page_rows(view: Any, reads: Sequence[Mapping[str, Any]], *, ids: bool = False
                  ) -> Optional[tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]]:
    """Run named door-scoped SQL reads via ``plx.page`` on ``view``. Returns ``None`` when
    ``plx.page`` is unavailable or errors (callers cleanly fall back to graph reads)."""
    tools = getattr(view, "tools", None)
    if tools is not None and "plx.page" not in tools:
        return None
    import logging
    names = ",".join(str(r.get("name")) for r in reads)
    why = ""
    try:
        args: dict[str, Any] = {"reads": list(reads)}
        if ids:
            args["ids"] = True
        got = view._call("plx.page", args) or {}
    except Exception as exc:  # noqa: BLE001
        got, why = {}, type(exc).__name__
    if not why and (not isinstance(got, Mapping) or got.get("error")
                    or not isinstance(got.get("reads"), Mapping)):
        err = got.get("error") if isinstance(got, Mapping) else None
        code = err.get("code") if isinstance(err, Mapping) else None
        why = str(code or "no_reads")
    if why:
        # never silent: the caller's fall back to the slower graph read is a degraded page,
        # logged with its reason and kept for this process only (never on disk, where it
        # would stay for hours: ``page_store.complete``)
        from operating.evidence_trail import note_cut
        logging.getLogger(__name__).warning("plx.page reads %s failed: %s", names, why)
        note_cut()
        PAGE_READ_FAILED.set(why)
        return None
    PAGE_READ_FAILED.set("")
    out: dict[str, list[dict[str, Any]]] = {}
    for name, block in got["reads"].items():
        if not isinstance(block, Mapping):
            continue
        cols = block.get("columns") or []
        out[str(name)] = [dict(zip(cols, r)) for r in (block.get("rows") or ())]
    return out, (got.get("ids") if isinstance(got.get("ids"), Mapping) else {})


def plx_page_resolve(view: Any, view_name: str, oid: str) -> Optional[str]:
    """Resolve an ``object_id`` to its canonical business-view ``handle`` via ``plx.page``."""
    tools = getattr(view, "tools", None)
    if tools is not None and "plx.page" not in tools:
        return None
    try:
        got = view._call("plx.page", {"resolve": {"view": view_name, "object_id": oid}}) or {}
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(got, Mapping) or got.get("error"):
        return None
    h = got.get("handle")
    return str(h) if isinstance(h, str) and h else None


def _customer_summary_pg(backend: "WorkspaceBackend", view: Any, oid: str, today: date
                         ) -> Optional[tuple[m.CustomerSummary, dict[str, str], dict[str, str]]]:
    """Fast (~20ms) door-scoped Postgres path for Customer summaries, reconciling
    multi-currency YTD revenue, open orders (without FileMaker PO-only ghosts or BC pilot
    double-counts), and canonical AR truth identically across drawer and full page."""
    handle = plx_page_resolve(view, "customers", oid)
    if not handle:
        return None
    day = today.isoformat()
    key = {"handle": handle, "chain": ""}
    got = plx_page_rows(view, [
        {"name": "customer_accounts", "params": key},
        {"name": "customer_open_orders", "params": {**key, "limit": 25}},
        {"name": "customer_open_totals", "params": key},
        {"name": "customer_order_count", "params": key},
        {"name": "customer_owed", "params": key},
        {"name": "customer_sales_years", "params": {**key, "as_of": day}},
        {"name": "customer_invoices", "params": {**key, "limit": 10}},
    ], ids=True)
    if got is None:
        return None
    rows, ids = got
    accounts = rows.get("customer_accounts") or []
    if not accounts:
        return None
    out = m.CustomerSummary()
    year = today.year
    for r in rows.get("customer_sales_years") or ():
        cur = r.get("currency")
        ytd = r.get("this_year")
        if cur and ytd is not None:
            money = _decimal_money(ytd, cur)
            if money is not None and Decimal(money.amount) != 0:
                out.revenue.append(m.CustomerAmount(
                    label="Invoiced sales", period=f"{year} YTD",
                    money=money, count=0, system="Sage", sources=[]))
    open_totals = rows.get("customer_open_totals") or []
    out.open_orders = sum(int(r.get("orders") or 0) for r in open_totals)
    open_rows = rows.get("customer_open_orders") or []
    of_record_pos = {
        str(o.get("customer_po") or "").strip()
        for o in open_rows
        if o.get("of_record") is True and str(o.get("customer_po") or "").strip()
    }
    orders_map: dict[str, str] = {}
    status_map: dict[str, str] = {}
    open_list: list[m.OrderRow] = []
    for o in open_rows[:CUSTOMER_ROWS]:
        num = str(o.get("order_number") or "").strip()
        if not num:
            continue
        oh = str(o.get("handle") or "")
        rec = ids.get(oh) if isinstance(ids, Mapping) else None
        target_oid = str(rec["object_id"]) if isinstance(rec, Mapping) and rec.get("object_id") else oh or num
        target_type = str(rec["object_type"]) if isinstance(rec, Mapping) and rec.get("object_type") else "SalesOrder"
        cpo = str(o.get("customer_po") or "").strip()
        is_mirror = (
            o.get("of_record") is False
            and str(o.get("source_systems") or "").strip().lower() == "bc"
            and cpo in of_record_pos
        )
        lbl = f"{num} (BC pilot mirror)" if is_mirror else num
        amt = _decimal_money(o.get("value"), o.get("value_currency")) if o.get("value") is not None else None
        ord_day = str(o["order_date"])[:10] if o.get("order_date") is not None else None
        orders_map[target_oid] = num
        status_map[num] = "Open"
        open_list.append(m.OrderRow(
            object_id=target_oid, label=lbl, open_url=object_url(target_type, target_oid),
            date=ord_day, status="Open", amount=amt,
            amount_note=None if amt is not None else "value not recorded",
            sources=[backend._source(view, oh)] if oh else []))
    out.open_list = open_list
    out.recent_orders = []
    # every order of the account, counted over the whole set (``customer_order_count``),
    # never the open ones again; unread, the panel states no total
    counted = (rows.get("customer_order_count") or [{}])[0]
    out.orders_total = int(counted["orders"]) if counted.get("orders") is not None else None
    kind = oid.split(":", 1)[0]
    twins = [obj for direction in ("forward", "reverse") for obj in (view._call(
        "plx.around", {"from": oid, "tier_floor": "verified", "limit": 10, "path": [
            {"link_type": f"{kind}.same_record_as", "direction": direction}]}
    ) or {}).get("objects") or ()]
    seen: set[str] = set()
    for obj in twins:
        if not isinstance(obj, Mapping) or obj.get("object_id") in seen:
            continue
        seen.add(str(obj.get("object_id")))
        if isinstance(obj.get("object_id"), str) and obj["object_id"] != oid:
            otype = str(obj.get("object_type") or "Customer")
            disp = clean_text(presentation.record_label(plain(obj.get("display")), otype, obj["object_id"]))
            sys_word = system_word(obj["object_id"])
            twin_lbl = disp if f"({sys_word})" in disp else f"{disp} ({sys_word})"
            out.also_in.append(m.ObjectRef(
                object_id=obj["object_id"], type=otype, label=twin_lbl,
                open_url=object_url(otype, obj["object_id"])))
    return out, orders_map, status_map


# the newest message the mail view ties to a supplier (``emails.suppliers``), read through the
# reader's own mail door (``plx.sql``): a message this reader may not read is never the answer
_SUPPLIER_LAST_MAIL = ("SELECT received_at, subject, handle FROM emails WHERE suppliers && {have} "
                       "ORDER BY received_at DESC NULLS LAST, handle LIMIT 1")


def supplier_summary(backend: "WorkspaceBackend", view: Any, oid: str
                     ) -> Optional[m.SupplierSummary]:
    """A supplier's purchase orders counted over its whole account (``supplier_po_count``)
    and the newest message the mail view names it in, as the reader reads them; None when
    no business row of suppliers is this record. A part that could not be read is said in
    ``not_established`` (and logged), never shown as 0 or as an older message."""
    import logging
    from operating.pg.sql_views import _literal
    log = logging.getLogger(__name__)
    handle = plx_page_resolve(view, "suppliers", oid)
    if not handle:
        return None
    out = m.SupplierSummary()
    got = plx_page_rows(view, [{"name": "supplier_po_count", "params": {"handle": handle}}])
    row = ((got[0].get("supplier_po_count") or [None])[0]) if got is not None else None
    if row is None:
        log.warning("supplier purchase orders not counted for %s", oid[:80])
        out.not_established.append("Purchase orders: could not be counted")
    else:
        out.orders_total = int(row["placed"]) if row.get("placed") is not None else None
        out.drafts = int(row["drafts"]) if row.get("drafts") is not None else None
        out.pilot = int(row["pilot"]) if row.get("pilot") is not None else None
        out.last_order = str(row["last_order"])[:10] if row.get("last_order") else None
    try:
        res = view._call("plx.sql", {"sql": _SUPPLIER_LAST_MAIL.format(
            have=f"ARRAY[{_literal(handle)}]::text[]")})
    except Exception as exc:  # noqa: BLE001 - said to the reader and logged, never "none"
        res = {"error": {"code": type(exc).__name__}}
    if not isinstance(res, Mapping) or res.get("error") or not isinstance(res.get("rows"), list):
        code = str(((res or {}).get("error") or {}).get("code") or "unreadable") \
            if isinstance(res, Mapping) else "unreadable"
        log.warning("supplier last message not read for %s: %s", oid[:80], code)
        out.not_established.append(f"Last message: could not be read ({code})")
        return out
    for r in res["rows"][:1]:
        cells = r.get("cells") if isinstance(r, Mapping) else r
        if not isinstance(cells, (list, tuple)) or len(cells) < 3:
            continue
        at, subject, mail = (plain(c) for c in cells[:3])
        if isinstance(mail, str) and mail:
            out.last_message = m.LinkedItem(
                kind="email", label=clean_text(subject) or "Email",
                at=at.isoformat() if hasattr(at, "isoformat") else (str(at) if at else None),
                source=backend._source(view, mail))
    return out


def customer_summary(backend: "WorkspaceBackend", view: Any, oid: str
                     ) -> tuple[m.CustomerSummary, dict[str, str], dict[str, str]]:
    """A customer's revenue, open and recent orders, contacts and copies in other systems,
    from what its own record links to as this reader reads it (``plx.around`` then
    ``plx.aggregate``: exact Decimal sums per currency, each with the records summed).
    Never a figure read from prose and never another record's links: a copy in another
    system is listed to open, not added in. Also returns the orders' displays by object
    id and their statuses by number (the timeline names them)."""
    today = backend.today() if backend.today is not None else date.today()
    PAGE_READ_FAILED.set("")
    fast = _customer_summary_pg(backend, view, oid, today)
    if fast is not None:
        return fast
    since = (today - timedelta(days=CUSTOMER_DAYS)).isoformat()
    period = f"last 12 months (since {since})"
    out = m.CustomerSummary()
    for link, when, label in CUSTOMER_SUMS:
        handle, shown = _related(view, oid, link, filters=[
            {"property": when, "op": "gte", "value": since}], pages=1)
        if handle is None or not shown:
            continue
        groups, refused = _aggregate_read(view, handle, {"property": "subtotal", "op": "sum"})
        if groups is None:
            out.not_established.append(f"{label}, {period}: {_refusal(refused)}")
            continue
        of_orders = link.startswith("SalesOrder.")
        for group in groups:
            money = _decimal_money(group.get("value"), group.get("currency"))
            cites = group.get("inputs_citations") or ()
            if money is None:
                continue
            if of_orders and Decimal(money.amount) == 0:
                # order headers that hold 0 (an unpriced Portal copy, an invoiced Sage
                # order): no sale of nothing, the orders' value is just not on them
                out.not_established.append(
                    f"{label}, {period}: not recorded (the orders' own totals read 0; "
                    "each order below shows its value where its invoices or lines price it)")
                continue
            system = system_of(next((c.get("l1_handle") for c in cites
                                     if isinstance(c, Mapping)), "") or "")
            out.revenue.append(m.CustomerAmount(
                label=label, period=period, money=money, count=int(group.get("inputs") or 0),
                system=system, sources=_cited(backend, view, cites)))
            if of_orders:
                _, zeroed = _related(view, oid, link, pages=1, filters=[
                    {"property": when, "op": "gte", "value": since},
                    {"property": "subtotal", "op": "eq", "value": "0"}])
                if zeroed:
                    n = len(zeroed)
                    out.not_established.append(
                        f"{label}, {period}: {'at least ' if n >= 50 else ''}"
                        f"{n} order{'' if n == 1 else 's'} {'holds' if n == 1 else 'hold'} "
                        f"a total of 0 and {'adds' if n == 1 else 'add'} nothing to it")
    handle, orders = _related(view, oid, CUSTOMER_ORDERS)
    status: dict[str, str] = {}
    if handle is not None and orders:
        # the set's own size (a count over the whole set), never the rows one read
        # returned; unknown, it is said as "at least"
        counted = _grouped(view, handle, {"op": "count"})
        total = next((int(g["value"]) for g in counted or ()
                      if str(g.get("value") or "").isdigit()), None)
        if total is not None:
            out.orders_total = total
        else:
            out.orders_at_least = len(orders)
        by_number = {label: obj for obj, label in orders.items()}

        def rows_of(filters: Sequence[Mapping[str, Any]]) -> list[m.OrderRow]:
            """The orders matching ``filters``, each with its date, status and total
            (two small reads over the narrowed set: a result is bounded in size)."""
            narrowed, _ = _related(view, oid, CUSTOMER_ORDERS, filters=filters, pages=1)
            if narrowed is None:
                return []
            states = _grouped(view, narrowed, {"op": "count"}, ["status", "order_number"])
            for g in states or ():
                key = g.get("key") or {}
                status[str(plain(key.get("order_number")))] = \
                    words_of(plain(key.get("status"))).capitalize()
            found = []
            groups, _ = _aggregate_read(view, narrowed, {"property": "subtotal", "op": "sum"},
                                        ["order_date", "order_number"])
            hidden = groups is None
            if hidden:   # amounts this reader may not read: the orders, unpriced
                groups = [{**g, "value": None, "inputs_citations": ()} for g in _grouped(
                    view, narrowed, {"op": "count"}, ["order_date", "order_number"]) or ()]
            for group in groups:
                key = {k: plain(v) for k, v in (group.get("key") or {}).items()}
                number = key.get("order_number")
                if not isinstance(number, str) or not number:
                    continue
                target = by_number.get(number)
                amount = _decimal_money(group.get("value"), group.get("currency"))
                if amount is not None and Decimal(amount.amount) == 0:
                    amount = None   # a header of 0 is no order value (``_order_worth``)
                found.append(m.OrderRow(
                    object_id=target or number, label=number,
                    open_url=object_url("SalesOrder", target or number),
                    date=key.get("order_date") if isinstance(key.get("order_date"), str)
                    else None,
                    status=status.get(number) or None,
                    amount=amount,
                    amount_note="not shown to you" if hidden else None,
                    sources=_cited(backend, view, group.get("inputs_citations") or (), 1)
                    if amount is not None else []))
            return sorted(found, key=lambda r: (r.date or "", r.label), reverse=True)

        for days in (90, CUSTOMER_DAYS, None):   # the latest orders, in a bounded read
            window = [] if days is None else [{"property": "order_date", "op": "gte",
                                               "value": (today - timedelta(days=days))
                                               .isoformat()}]
            recent = rows_of(window)
            if len(recent) >= CUSTOMER_ROWS or days is None:
                break
        out.recent_orders = _order_worth(backend, view, recent[:CUSTOMER_ROWS])
        counts = [g for g in _grouped(view, handle, {"op": "count"}, ["status"]) or ()
                  if plain((g.get("key") or {}).get("status"))]
        if counts:
            states = {plain((g.get("key") or {}).get("status")): int(g.get("value") or 0)
                      for g in counts}
            # the one sales-order status definition (``operating.sales_order_status``):
            # "partially shipped" is open, a Portal DRAFT is no open order; a word the
            # Portal's status does not define is neither, and said
            classed = {k: so_status.word_class(k, "status") for k in states if k}
            open_states = sorted(str(k) for k, c in classed.items() if c == so_status.OPEN)
            unread = sum(states[k] for k, c in classed.items() if c == so_status.UNKNOWN)
            out.open_orders = sum(states[k] for k in open_states)
            if unread:
                out.not_established.append(
                    f"Open orders: {unread} order{'' if unread == 1 else 's'} "
                    f"{'holds' if unread == 1 else 'hold'} a status "
                    "not read as open or closed, and "
                    f"{'is' if unread == 1 else 'are'} not counted")
            if open_states:
                out.open_list = _order_worth(backend, view, rows_of(
                    [{"property": "status", "op": "in",
                      "value": open_states}]))
        else:
            out.not_established.append(
                "Open orders: not counted, the account's order read did not finish; "
                "read again in a moment" if PAGE_READ_FAILED.get()
                else "Open orders: no order status is recorded")
    elif not out.revenue:
        out.not_established.append("Orders: none linked to this customer record")
    kind = oid.split(":", 1)[0]
    twins = [obj for direction in ("forward", "reverse") for obj in view._call(
        "plx.around", {"from": oid, "tier_floor": "verified", "limit": 10, "path": [
            {"link_type": f"{kind}.same_record_as", "direction": direction}]}
    ).get("objects") or ()]
    seen: set[str] = set()
    for obj in twins:
        if not isinstance(obj, Mapping) or obj.get("object_id") in seen:
            continue
        seen.add(str(obj.get("object_id")))
        if isinstance(obj, Mapping) and isinstance(obj.get("object_id"), str) \
                and obj["object_id"] != oid:
            otype = str(obj.get("object_type") or "Customer")
            disp = clean_text(presentation.record_label(plain(obj.get("display")), otype, obj["object_id"]))
            sys_word = system_word(obj["object_id"])
            twin_lbl = disp if f"({sys_word})" in disp else f"{disp} ({sys_word})"
            out.also_in.append(m.ObjectRef(
                object_id=obj["object_id"], type=otype,
                label=twin_lbl,
                open_url=object_url(otype, obj["object_id"])))
    out.contacts = _contacts(view, [oid, *(r.object_id for r in out.also_in)])
    if not out.contacts:
        out.not_established.append(
            "Contacts: no mail from this customer's people is linked to this record"
            + (" or its copies" if out.also_in else ""))
    return out, orders, {n: st for n, st in status.items() if st}


# The customer's people: who wrote the mail its record is linked to (the sender's address
# names the customer), at corroborated or better, never a lead
CONTACT_PATH = ({"link_type": "Email.sent_by_customer", "direction": "reverse"},
                {"link_type": "Email.sent_by_person", "direction": "forward"})
# How an order's value is said when it is not the order's own total (``operating.order_value``)
WORTH_NOTES = {"invoices": "from its invoices, before tax", "order_lines": "from its lines"}


def _contacts(view: Any, roots: Sequence[str]) -> list[m.Person]:
    """The people who wrote from the customer's mail, read as this reader along its own
    record's links and its confirmed copies' (``also_in``), never a look-alike's."""
    people: dict[str, m.Person] = {}
    for root in dict.fromkeys(roots):
        got = view._call("plx.around", {"from": root, "tier_floor": "corroborated",
                                        "path": list(CONTACT_PATH)})
        for obj in (got or {}).get("objects") or ():
            name = clean_person(plain(obj.get("display"))) if isinstance(obj, Mapping) else None
            if not name or obj.get("object_id") in people:
                continue
            people[str(obj.get("object_id"))] = m.Person(
                name=name, role="wrote from the customer's mail")
    return list(people.values())


def _order_worth(backend: "WorkspaceBackend", view: Any, rows: Sequence[m.OrderRow]
                 ) -> list[m.OrderRow]:
    """``rows`` with each one whose own total is 0 or none valued as ``plx.object`` values
    it (``operating.order_value``: from its invoices or lines, citing them), or said to be
    not recorded; never 0 shown as what an order is worth."""
    out = []
    for row in rows:
        if row.amount is not None or row.amount_note or not row.object_id.startswith(
                "SalesOrder:"):
            out.append(row)
            continue
        card = view._call("plx.object", {"object_id": row.object_id,
                                         "properties": ["total_amount"]}) or {}
        worth, note, cites = None, "value not recorded", []
        for got in card.get("derived") or ():
            if not isinstance(got, Mapping) or got.get("property") != "order_value":
                continue
            money = _decimal_money(got.get("value"), got.get("currency"))
            inputs = [c for c in got.get("inputs") or () if isinstance(c, Mapping)]
            if money is not None and Decimal(money.amount) != 0 and inputs \
                    and got.get("derived_from") in WORTH_NOTES:
                worth, note = money, WORTH_NOTES[got["derived_from"]]
                cites = _cited(backend, view, inputs, 1)
                break
        out.append(row.model_copy(update={"amount": worth, "amount_note": note,
                                          "sources": cites}))
    return out


_DEV_SCRIPT_RE = re.compile(
    r"(?:^|/)(?:(?:verify|probe|backfill|produce|smoke|debug|check)[-_][^\s/]*\.(?:m?js|cjs|ts|tsx|py|sh|md|sql)$"
    r"|pr-\d+[^\s/]*\.md$"
    r"|[^\s/]+\.(?:mjs|cjs|tsx|jsx|py|sh)$)",
    re.I,
)


def is_dev_script_doc(handle: Optional[str], title: Optional[str]) -> bool:
    """True for internal engineering/QA scripts (e.g. ``verify-po100109-bc.mjs``,
    ``pr-195-body.md``, ``repo://...``) that should never appear in business Documents or
    Linked Activity on customer/PO record pages."""
    if isinstance(handle, str) and handle.startswith("repo://"):
        return True
    name = str(title or "").strip()
    if name and _DEV_SCRIPT_RE.search(name):
        return True
    if isinstance(handle, str) and _DEV_SCRIPT_RE.search(handle):
        return True
    return False


def _status_cards(view: Any, oids: Sequence[str]) -> list[Any]:
    """Each of ``oids``' card with its status (``plx.object``) as this reader reads it, in
    ``oids``' order: side by side on the Ask pool's idle workers when the page's read is
    spread (``PAGE_SPREAD``, each read as this reader), else one after another. Read one
    after another, a cold customer's 50 timeline rows waited ~5.7 s on these reads alone
    (live 12-10). A spread cut short raises: never a timeline labelled in part."""
    from .backend_pages import PAGE_SPREAD

    def card(call: Any, oid: str) -> Any:
        return call("plx.object", {"object_id": oid, "properties": ["status"]})

    spread = PAGE_SPREAD.get()
    if spread is None or len(oids) < 2:
        return [card(view._call, oid) for oid in oids]
    tasks = [functools.partial(card, oid=oid) for oid in oids]
    got = spread(view._call, tasks, lambda: False)
    if len(got) != len(tasks):
        raise TimeoutError("timeline_labels_cut")
    return list(got)


def label_timeline(view: Any, page: m.ObjectPage, labels: Mapping[str, str],
                   status: Mapping[str, str], events: Sequence[Mapping[str, Any]]) -> None:
    """Each timeline row names the record it is about (an order's number) and, when
    known, that record's status: "Required" alone says nothing."""
    about_of = []
    for row, event in zip(page.timeline, events):
        objects = [o.get("object_id") for o in event.get("objects") or () if isinstance(o, Mapping)]
        others = [o for o in objects if o != page.object_id]
        about_of.append(next((o for o in others if isinstance(o, str)), None))
        # an event the record takes no part in (a linked customer's order) is shown beside
        # it, never as its own last change
        row.own = not objects or page.object_id in objects
    labels, read_status = dict(labels), {}
    unread = list(dict.fromkeys(o for o in about_of if o and not labels.get(o)))
    for oid, card in zip(unread, _status_cards(view, unread)):
        card = card or {}
        labels[oid] = plain((card.get("object") or {}).get("display"))
        read_status[oid] = next((plain(v.get("value")) for v in card.get("values") or ()
                                 if isinstance(v, Mapping) and v.get("property") == "status"),
                                None)
    # Identify a SalesInvoice's own order number so unrelated customer orders never leak into Activity
    page_type = getattr(page, "type", "") or ""
    inv_own_order: Optional[str] = None
    if page_type == "SalesInvoice":
        for f in getattr(page, "facts", None) or ():
            m_ord = re.match(r"^Order number:\s*(.+)$", (f.text or "").strip(), re.I)
            if m_ord:
                inv_own_order = m_ord.group(1).strip().lower()
                break
    kept_rows: list[m.TimelineEvent] = []
    for row, about in zip(page.timeline, about_of):
        src_handle = row.source.handle if row.source is not None else None
        if is_dev_script_doc(src_handle, row.title):
            continue
        if about is not None:
            about_type = about.split(":", 1)[0]
            name = clean_text(labels.get(about))
            if is_dev_script_doc(src_handle, name):
                continue
            # Never leak unrelated customer sales orders into a single SalesInvoice's Activity
            if page_type == "SalesInvoice" and about_type == "SalesOrder" and inv_own_order and name:
                if inv_own_order not in name.lower():
                    continue
            if name and name != about:
                kind = words_of(re.sub(r"(?<=[a-z])(?=[A-Z])", " ", about_type)).lower()
                base_title = clean_text(row.title)
                # Email/Teams events: use "Email <subject> received" (matching the UI's
                # message-title convention) instead of "Received: email <subject>" so
                # pluralizers never mangle subjects ("peses", "dropses").
                if about_type == "Email" and base_title.lower() in ("received", "sent"):
                    row.title = f"Email {name} {base_title.lower()}"
                elif about_type in ("TeamsChatMessage", "TeamsChannelMessage") and base_title.lower() in ("received", "sent", "posted"):
                    row.title = f"Teams message {name} {base_title.lower()}"
                elif page_type == "AssemblyOrder" and about_type == "Batch":
                    # Never emit "Manufactured:" / "Realized:" from an upstream bulk Batch
                    # on an AssemblyOrder (which would falsely mark the AO as realized).
                    row.title = f"Bulk batch {name} {base_title.lower()}"
                else:
                    row.title = f"{base_title}: {kind} {name}" if name.lower() not in base_title.lower() else base_title
                state = status.get(name) or words_of(read_status.get(about)).capitalize()
                if state:
                    row.summary = f"Status: {clean_enum(state, 'status') or state}"
        kept_rows.append(row)
    # Collapse repeated timeline rows with identical visible (at, system, title, summary)
    # so bulk line/sync timestamps (e.g. "5 Mar 2024" repeated 9 times) appear once.
    deduped: list[m.TimelineEvent] = []
    seen_rows: dict[tuple[Optional[str], str, str, Optional[str]], int] = {}
    for row in kept_rows:
        key = (row.at, row.system, row.title, row.summary)
        prev_idx = seen_rows.get(key)
        if prev_idx is None:
            seen_rows[key] = len(deduped)
            deduped.append(row)
        elif row.own and not deduped[prev_idx].own:
            deduped[prev_idx] = row
    page.timeline = deduped


def page_handles(value: Any) -> set[str]:
    """Every source handle a page payload shows."""
    found: set[str] = set()

    def walk(item: Any) -> None:
        if isinstance(item, m.Source):
            found.add(item.handle)
        elif isinstance(item, (list, tuple)):
            for child in item:
                walk(child)
        elif hasattr(item, "model_fields"):
            for name in type(item).model_fields:
                walk(getattr(item, name))
    walk(value)
    return found


def shown_handles(value: Any) -> set[str]:
    """Every source handle a served screen shows: each ``Source``'s, and every string that
    is a citation handle anywhere in it (an item's ``citations``, a handle in its prepared
    work or its event, a meeting item's dict), so a kept screen is served only while each
    still opens for the reader."""
    from operating.citation_schemes import HANDLE_PREFIX
    cited = re.compile(HANDLE_PREFIX)
    found: set[str] = set()

    def walk(item: Any) -> None:
        if isinstance(item, str):
            if cited.match(item):
                found.add(item)
        elif isinstance(item, m.Source):
            found.add(item.handle)
        elif isinstance(item, Mapping):
            for child in item.values():
                walk(child)
        elif isinstance(item, (list, tuple, set, frozenset)):
            for child in item:
                walk(child)
        elif hasattr(type(item), "model_fields"):
            for name in type(item).model_fields:
                walk(getattr(item, name))
    walk(value)
    return found


# What names a record on a served screen: a field or key of these names (or ending in
# them) holds its id; a link to its page is ``object_url``'s; an id is ``Type:key``.
_ID_NAMES = ("object_id", "record_id")
_ID_LISTS = ("object_ids", "record_ids")
_OBJECT_ID = re.compile(r"[A-Z][A-Za-z0-9_]*:\S+")
_OBJECT_LINK = re.compile(r"/object/([^/?#]+)/([^/?#]+)/?(?:[?#].*)?", re.S)


def shown_objects(value: Any) -> Optional[frozenset[str]]:
    """Every record a served screen shows, by its id: each ``object_id``/``record_id``
    (or ``*_object_id``, ``object_ids`` ...) field or key, each link to a record's page
    (``object_url``) and every string anywhere in it that is an id (``Type:key``); a
    string that only looks like one is named too (deciding it finds no record: never
    served). None when a record it shows cannot be named: an id field that is neither
    text nor empty, a list of ids that is not a list of text, a record link that does not
    parse. A page kept by other code is served only when every one of these still opens
    for the reader (``WorkspaceBackend._held_good``), so None is never served."""
    from urllib.parse import unquote
    found: set[str] = set()

    class _Unnamed(Exception):
        pass

    def named(field: Any, item: Any) -> None:
        if not isinstance(field, str):
            return
        if field.endswith(_ID_NAMES):
            if item is None:
                return
            if not isinstance(item, str) or not item.strip():
                raise _Unnamed
            found.add(item)
        elif field.endswith(_ID_LISTS):
            if item is None:
                return
            if not isinstance(item, (list, tuple, set, frozenset)) or not all(
                    isinstance(i, str) and i.strip() for i in item):
                raise _Unnamed
            found.update(item)

    def walk(item: Any) -> None:
        if isinstance(item, str):
            if item.startswith("/object/"):
                link = _OBJECT_LINK.fullmatch(item)
                oid = unquote(link.group(2)) if link else ""
                if not oid.strip():
                    raise _Unnamed
                found.add(oid)
            elif _OBJECT_ID.fullmatch(item):
                found.add(item)
        elif isinstance(item, Mapping):
            for field, child in item.items():
                named(field, child)
                walk(child)
        elif isinstance(item, (list, tuple, set, frozenset)):
            for child in item:
                walk(child)
        elif hasattr(type(item), "model_fields"):
            for field in type(item).model_fields:
                child = getattr(item, field)
                named(field, child)
                walk(child)
        elif not (item is None or isinstance(item, (bool, int, float, Decimal, date))):
            raise _Unnamed   # a value of a kind no screen carries: its records unknown
    try:
        walk(value)
    except _Unnamed:
        return None
    return frozenset(found)

PAGE_PLANS = ("late_po", "landed_cost", "people_on_record")
_PLANS_RUN: "contextvars.ContextVar[Optional[dict]]" = contextvars.ContextVar(
    "plx_page_plans", default=None)


@contextmanager
def plans_once() -> Iterator[None]:
    """One page read (``object_page``, ``object_section``, ``page_sections``): each plan
    over a record runs once in it, in the page's order, and every section after it reuses
    that run (``plan_runs``), as one ``plan_runs`` over the page's plans would; a read
    inside another is part of it. Never kept past the read."""
    if _PLANS_RUN.get() is not None:
        yield
        return
    token = _PLANS_RUN.set({})
    try:
        yield
    finally:
        _PLANS_RUN.reset(token)


def _entries(ran: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    answer = (ran.get("investigation") or {}).get("answer")
    return [e for e in answer if isinstance(e, Mapping)] if isinstance(answer, list) else []


def money_of(entry: Mapping[str, Any]) -> Optional[m.Money]:
    """A computed entry's amount as the plan computed it: its ``value`` (a decimal string,
    full precision) in its ``currency`` or ``unit`` when that is a currency code; a
    per-unit amount (``USD/ea``), a quantity or text is no money (None)."""
    value = entry.get("value")
    currency = entry.get("currency") if isinstance(entry.get("currency"), str) \
        else entry.get("unit")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or not _DECIMAL.match(value.strip()) \
            or not isinstance(currency, str) or not _CURRENCY.match(currency):
        return None
    if entry.get("unit") not in (None, currency):
        return None   # a currency beside another unit: a rate, never a total
    return m.Money(amount=value.strip(), currency=currency)


def entry_sources(backend: "WorkspaceBackend", view: Any, entry: Mapping[str, Any],
                  by_name: Mapping[str, Mapping[str, Any]], depth: int = 0) -> list[m.Source]:
    """The cited records a computed entry rests on: its own citation, else its inputs'
    (each re-decided for this reader; one they may not open is left out)."""
    handles: list[str] = []
    own = citation_handle(entry.get("citation"))
    if isinstance(own, str):
        handles.append(own)
    elif depth < 3:
        for name in entry.get("inputs") or ():
            inner = by_name.get(name)
            if inner is not None:
                handles += [s.handle for s in entry_sources(backend, view, inner, by_name,
                                                            depth + 1)]
    handles = list(dict.fromkeys(handles))[:MAX_SOURCES_PER_FACT]
    decided = view.access.decide(handles) if handles else {}
    return [backend._source(view, h) for h in handles if decided.get(h) is None]


def landed_cost_of(backend: "WorkspaceBackend", view: Any,
                   ran: Mapping[str, Any]) -> m.LandedCost:
    """The landed-cost plan's own computed entries (``operating.landed_cost`` through
    ``plx.investigate``): ``landed_cost`` the total, ``landed_cost_line_<n>`` the lines,
    never a figure read out of prose. No computed total: not established."""
    entries = _entries(ran)
    by_name = {str(e.get("name")): e for e in entries}
    computed = {n: e for n, e in by_name.items() if e.get("kind") == "computed"}
    total_entry = computed.get("landed_cost")
    total = money_of(total_entry) if total_entry is not None else None
    lines = []
    for name in sorted((n for n in computed if re.fullmatch(r"landed_cost_line_\d+", n)),
                       key=lambda n: int(n.rsplit("_", 1)[1])):
        amount = money_of(computed[name])
        if amount is not None:
            lines.append(m.LandedCostLine(
                label=f"Line {name.rsplit('_', 1)[1]}", amount=amount,
                sources=entry_sources(backend, view, computed[name], by_name)))
    verdict = ran.get("verdict") or {}
    answerability = ((ran.get("investigation") or {}).get("answerability") or {}).get("state")
    status = ("computed" if total is not None and answerability == "answerable"
              else "partial" if total is not None or lines else "not_established")
    return m.LandedCost(status=status, total=total, lines=lines,
                        missing=[str(f.get("missing"))
                                 for f in verdict.get("follow_ups") or ()
                                 if f.get("missing")])


def people_of(backend: "WorkspaceBackend", view: Any, ran: Mapping[str, Any]
              ) -> Optional[list[m.Person]]:
    """The people plan's people (``operating.people_graph``: excluded people never reach
    the answer), each named by the label its cited entry holds and the roles the engine
    recorded; one whose citation the reader may not open is left out. None when the plan
    gave no person entries."""
    from operating.people_graph import ROLE_WEIGHTS

    people = []
    for entry in _entries(ran):
        value = entry.get("value")
        steps = entry.get("steps") or []
        roles_step = next((s for s in steps if isinstance(s, str)
                           and s.startswith("roles: ")), None)
        if entry.get("kind") != "computed" or not isinstance(value, Mapping) \
                or roles_step is None:
            continue
        handle = (value.get("origin") or {}).get("citation")
        if not isinstance(handle, str) or view.access.decide([handle]).get(handle) is not None:
            continue
        roles = [part.split(" ", 1)[0] for part in roles_step[len("roles: "):].split(", ")]
        roles = [r for r in roles if r in ROLE_WEIGHTS]
        name = clean_person(plain(value))
        if name and roles:
            people.append(m.Person(name=name, role=", ".join(r.replace("_", " ") for r in roles),
                                   sources=[backend._source(view, handle)]))
    return people or None


def page_hidden(backend: "WorkspaceBackend", view: Any, oid: str) -> Optional[m.Hidden]:
    """the ``hidden_counts`` of the search chunks about this record the reader may
    not see; None (the section is omitted) without Postgres or chunks."""
    pg_fn = getattr(backend, "pg_read", None)
    pool = pg_fn() if callable(pg_fn) else backend.pg()
    if pool is None:
        return None
    from operating.pg.permissions import hidden_counts, reader_scope
    try:
        with pool.connection() as conn:
            if conn.execute("SELECT NOT EXISTS (SELECT 1 FROM search.chunks)").fetchone()[0]:
                return None
            gated, policy = view.access.reader_policy()
            scope = reader_scope(conn, policy, gated)
            return hidden_from_counts(hidden_counts(conn, scope, object_ids=[oid]))
    except Exception:  # noqa: BLE001 - no count rather than a wrong one
        return None


def late_of(backend: "WorkspaceBackend", view: Any, ran: Mapping[str, Any]
            ) -> tuple[Optional[m.ObjectStatus], list[m.LateLine]]:
    """The late-PO plan's status (None when it established none) and its cited lines
    the reader may open."""
    late = ran.get("verdict")
    if not isinstance(late, Mapping) or late.get("state") in (None, "not_established"):
        return None, []
    cited = [(str(f.get("text") or ""), f["citation"])
             for f in late.get("facts") or ()
             if isinstance(f, Mapping) and isinstance(f.get("citation"), str)
             and f.get("openable")]
    lines = [m.LateLine(line=clean_text(text), sources=[backend._source(view, h)])
             for text, h in cited]
    return m.ObjectStatus(state=str(late.get("state")), text=clean_text(late.get("text")),
                          sources=[backend._source(view, h) for _, h in cited]), lines


# What a missing stage is called, and words a message about it uses (a reminder about a
# "Billing Invoice" is about the vendor invoice). Matched on the trail's step titles.
STAGE_WORDS = (("vendor invoice", r"\binvoice|\bbilling\b"),
               ("vendor payment", r"\bpayment|\bremittance|\bpaid\b"),
               ("receipt", r"\breceipt|\breceived\b|\bpick ?up\b|\bdelivered\b"),
               ("supplier confirmation", r"\bconfirm"),
               ("vendor credit", r"\bcredit (?:memo|note)\b"))


def reconciled_not_found(items: Sequence[m.NotFound], trail: Optional[m.EvidenceTrail]
                         ) -> list[m.NotFound]:
    """Not-found items said against what the trail shows: a stage no system of record
    holds, while messages on the trail talk about it (a vendor invoice the reminders
    mention), reads "not on record; N messages below mention it (not confirmed)", never
    a bare "not found" beside those messages."""
    steps = [step for t in (trail.trails if trail is not None else ()) for step in t.steps] + \
        list(trail.steps if trail is not None else ())
    out = []
    for item in items:
        what = item.what.lower()
        rule = next((words for stage, words in STAGE_WORDS if what.startswith(stage)), None)
        mentions = [step for step in steps if rule and step.kind not in ("verdict", "due_date")
                    and re.search(rule, step.title, re.I)] if rule else []
        if mentions:
            owner = (item.where_it_would_live or "").split(". ", 1)[0].strip().rstrip(".")
            many = len(mentions) != 1
            said = (f"Not on record in the systems searched; {len(mentions)} "
                    f"message{'s' if many else ''} in Evidence mention{'' if many else 's'} "
                    "it (not confirmed as this order's)")
            item = item.model_copy(update={
                "where_it_would_live": f"{owner}. {said}" if owner.lower().startswith("ask")
                else said})
        out.append(item)
    return out


MAX_ORDER_COPIES = 6


def _card_has_link(card: Mapping[str, Any] | None, link_type: str, direction: str) -> bool:
    """Whether ``card["linked_counts"]`` allows at least one link of ``(link_type, direction)``
    to exist. Returns True when ``linked_counts`` is absent or malformed (fail safe: probe)."""
    if not isinstance(card, Mapping):
        return True
    counts = card.get("linked_counts")
    if not isinstance(counts, list):
        return True
    for item in counts:
        if not isinstance(item, Mapping):
            continue
        if item.get("link_type") == link_type and item.get("direction") == direction:
            return bool(item.get("count") or item.get("tiers"))
    return False


def order_state(backend: Any, view: Any, oid: str, *,
                page: Mapping[str, Any] | None = None) -> Optional[m.Fact]:
    """The customer order's one state across its records (``sales_order_status``): this
    record and its settled identity copies in every system (the Sage order a FileMaker
    order is entered as, a BC posted copy), each by its own status word or code, and a
    settled shipment or invoice linked to any of them; read as the reader, so a copy it may
    not open says nothing. The same definition the late-order rule uses, so the record's
    pages and the briefing never disagree. None when nothing could be read."""
    from operating import sales_order_status as so

    root_card = page.get("card") if isinstance(page, Mapping) else None
    if not isinstance(root_card, Mapping) or root_card.get("error"):
        root_card = None
    members = [oid]
    try:
        for link in so.twin_links():
            for direction in ("forward", "reverse"):
                if root_card is not None and not _card_has_link(root_card, link, direction):
                    continue
                got = view._call("plx.around", {
                    "from": oid, "tier_floor": "verified", "limit": MAX_ORDER_COPIES,
                    "path": [{"link_type": link, "direction": direction}]}) or {}
                members += [o["object_id"] for o in got.get("objects") or ()
                            if isinstance(o, Mapping) and isinstance(o.get("object_id"), str)
                            and o["object_id"] not in members]
        states, handles, closing = [], [], []
        for member in members[:MAX_ORDER_COPIES]:
            own: list[str] = []
            if member == oid and root_card is not None:
                card = root_card
            else:
                card = view._call("plx.object", {"object_id": member,
                                                 "properties": list(so.READ_PROPS)}) or {}
            props: dict[str, list] = {}
            for value in card.get("values") or ():
                if isinstance(value, Mapping) and value.get("property") in so.READ_PROPS:
                    props.setdefault(value["property"], []).append(plain(value.get("value")))
                    handle = citation_handle(value.get("citation"))
                    if isinstance(handle, str):
                        own.append(handle)
            handles += own
            fulfilled = False
            for link in so.FULFILLED_LINKS:
                if not _card_has_link(card, link, "reverse"):
                    continue
                got = view._call("plx.around", {
                    "from": member, "tier_floor": "verified", "limit": 1,
                    "path": [{"link_type": link, "direction": "reverse"}]}) or {}
                if got.get("objects"):
                    fulfilled = True
                    break
            states.append(so.record_status(props, binding=member.split(":")[1]
                                           if member.count(":") >= 2 else None,
                                           fulfilled=fulfilled))
            if states[-1].cls == so.CLOSED:
                closing += own   # the record that closes the order is what is cited
    except Exception:  # noqa: BLE001 - a read that fails states nothing, the page stands
        return None
    if not handles:
        return None
    order = so.order_status(states)
    copies = len(states)
    words = {so.CLOSED: "Closed (shipped, invoiced, completed or cancelled" + (
                 ")" if copies == 1 else f" in at least one of its {copies} records)"),
             so.OPEN: "Open" + ("" if copies == 1 else
                                f" (each of its {copies} records that states a status says so)"),
             so.DRAFT: "Draft, not yet placed",
             so.UNKNOWN: "Not known (a record's status is missing or not one the rules "
                         "read)"}[order.cls]
    return m.Fact(text=f"Order state: {words}",
                  sources=[backend._source(view, h) for h in dict.fromkeys(
                      closing if order.cls == so.CLOSED and closing else handles)],
                  check="read_from_record")


def page_import_days(backend: Any, oid: str, kind: str,
                     values: Sequence[Mapping[str, Any]]) -> set[str]:
    """The page's date properties (``active_population.PAGE_DATE_PROPS``) whose value is a
    bulk import day of this record's source (many of its records share that load day):
    marked on the page and never said as the record's business date."""
    from operating import active_population as active
    from operating.po_status import binding_of

    store = getattr(backend, "store_path", None)
    wanted = [v for v in values if str(v.get("property")) in active.PAGE_DATE_PROPS]
    if store is None or not wanted or kind not in ("PurchaseOrder", "SalesOrder"):
        return set()
    try:
        days = active.store_import_days(store, kind)
    except Exception:  # noqa: BLE001 - an unreadable store marks nothing, the page stands
        return set()
    binding = binding_of(oid) or ""
    return {str(v.get("property")) for v in wanted
            if active.day_of(plain(v.get("value"))) in days.get(
                (binding, str(v.get("property"))), frozenset())}


# How a derived order value (``operating.order_value``) is said: never as the order's own
# total.
DERIVED_WORDS = {"invoices": "(from its invoices, before tax; the order header holds 0)",
                 "order_lines": "(from its lines; the order header holds no total)"}


# plx.object's gaps on a sales order whose header total was checked against its lines
# (``operating.order_value.CHECK_REASONS``): they disagree (no value), or they agree once
# lines the Portal import repeated are counted once (the header's total stands), or the
# header's total is what is still to ship (Sage, partly shipped: the lines' value stands)
ORDER_CHECK_REASONS = ("order_total_disagrees_with_lines", "order_lines_repeated",
                       "order_total_is_value_still_to_ship")
# How a value derived from its lines is said when the header's total is what is still to ship
OUTSTANDING_WORDS = "(from its lines; the order total holds only what is still to ship)"


def sales_order_view(label: str, values: Sequence[Mapping[str, Any]],
                     related: Sequence[m.ObjectRef], facts: list[m.Fact],
                     currency: Optional[str], derived: Optional[m.Money] = None,
                     derived_from: Optional[str] = None, *, disputed: bool = False,
                     outstanding: bool = False
                     ) -> tuple[str, list[m.Fact], list[m.NotFound]]:
    """What a customer order's page says about itself, from the same records the briefing
    cites: a plain summary (the customer, the order date, the total when it is a real
    figure) instead of the bare kind, with the customer named, and what the records do
    not hold said plainly (``not_found``). A header total of zero is not shown as a fact:
    an invoiced order's header often reads 0.00, and its invoiced figures are in the
    margin section (cost lines, profit, when this reader may read them). ``derived``: the
    order's value derived where its header states none (``operating.order_value``, from
    ``derived_from``: its invoices or lines), said as such in the summary. ``disputed``:
    the header's total disagrees with its own lines, so the summary states no total (the
    fact saying why, with both figures, is the caller's). ``outstanding``: the header's
    total is what is still to ship (Sage, partly shipped), never stated as the order's
    total."""
    by_name = {str(v.get("property") or ""): plain(v.get("value")) for v in values}
    customer = next((r for r in related if r.type == "Customer"), None)
    name = customer.label if customer else (
        by_name.get("customer_name") or by_name.get("bill_to_name") or None)
    total_names = [n for n in by_name if re.fullmatch(r"(?:total|total_amount|subtotal)", n)]
    shown, zero = None, set()
    for n in total_names:
        try:
            amount = Decimal(str(by_name[n]).replace(",", ""))
        except (InvalidOperation, TypeError, ValueError):
            continue
        if amount == 0:
            zero.add(presentation.field_label(n))
        elif shown is None and not outstanding:
            shown = _decimal_money(str(amount), currency)
    facts = [f for f in facts if not (f.text.split(":", 1)[0] in zero and re.fullmatch(
        r"[^:]+:\s*0+(?:\.0+)?(?:\s*[A-Z]{3})?", f.text))]
    ordered = by_name.get("order_date")
    parts = [f"Customer order {label}" + (f" for {name}" if name else "")]
    if isinstance(ordered, str) and re.match(r"\d{4}-\d{2}-\d{2}", ordered) \
            and not any("import date" in f.text for f in facts
                        if f.text.startswith(presentation.field_label("order_date"))):
        parts.append(f"ordered {ordered[:10]}")  # guard-ok: an ISO timestamp's first ten characters are its date, not a cut
    if disputed:
        parts.append("its total and its lines disagree")
    elif shown is not None:
        parts.append(f"total {shown.amount} {shown.currency}")
    elif derived is not None:
        parts.append(f"value {derived.amount} {derived.currency} "
                     + (OUTSTANDING_WORDS if outstanding else
                        DERIVED_WORDS.get(derived_from or "", "(derived)")))
    summary = "; ".join(parts) + "."
    absent = []
    if not name:
        absent.append(m.NotFound(
            what="The customer of this order",
            where_it_would_live="No customer is linked to this order in the records you can "
                                "open."))
    if shown is None and derived is None and not disputed and not outstanding:
        absent.append(m.NotFound(
            what="The order total",
            where_it_would_live="The order header holds no amount; see the margin section "
                                "for invoiced revenue, cost lines and profit when you may "
                                "read them."))
    return summary, facts, absent


# The records at a link's other end the page shows as the order's or customer's shipments
# and invoices (``LinkGroup.role``), by type: any link kind that reaches one of them, now or
# once a new link kind is declared, lands there with no page code of its own.
FULFILMENT_TYPES = frozenset({"Shipment", "ShipRelease", "DeliveryReceipt", "SalesInvoice",
                              "SalesCreditMemo", "Payment"})
# Records shown per link group, and evidence sources per record.
LINK_RECORDS = 8
LINK_EVIDENCE = 3
# Words for navigation names that do not read as words on their own.
_LINK_WORDS = {"same_record_as": "Same record in another system",
               "erp_order": "ERP order", "fm_orders": "FileMaker orders",
               "bc_invoices": "BC invoices"}


@functools.lru_cache(maxsize=1)
def _schema_links() -> dict[str, tuple[str, str, str, str]]:
    """link type -> (from type, name, to type, reverse name) as the schema declares it;
    empty when the schema cannot be read (each group then reads its link type's words)."""
    try:
        from ontology.schema import load_schema
        links = load_schema().link_types
    except Exception:   # a schema that cannot be read names no link; never fails a page
        return {}
    return {str(k): (str(v.get("from") or ""), str(v.get("name") or ""),
                     str(v.get("to") or ""), str(v.get("reverse_name") or ""))
            for k, v in links.items() if isinstance(v, Mapping)}


@functools.lru_cache(maxsize=1)
def _bc_entity_types() -> dict[str, str]:
    """generated BC type id -> its Business Central entity type (``RelBcItemCategories`` ->
    ``itemCategory``), from the schema's binding relation and the pinned BC metadata; empty
    (logged) when either cannot be read."""
    import json
    try:
        from ontology.schema import META_DIR, load_schema
        sets = json.loads((Path(META_DIR) / "bc_metadata.json").read_text(encoding="utf-8"))["entity_sets"]
        out: dict[str, str] = {}
        for tid, spec in load_schema().object_types.items():
            for b in spec.get("bindings") or ():
                if b.get("source") == "bc" and str(b.get("id", "")).startswith("gen.bc."):
                    et = (sets.get(b.get("relation")) or {}).get("entity_type")
                    if et:
                        out[tid] = str(et)
        return out
    except Exception as exc:  # noqa: BLE001 - said; such types keep no business name
        log.warning("BC entity types not read: %s", type(exc).__name__)
        return {}


def bc_type_label(kind: str) -> str | None:
    """A generated Business Central type's name in words: its BC entity type
    (``RelBcItemCategories`` -> "Item category", ``RelBcUnitsOfMeasure`` -> "Unit of
    measure"), never its table code ("Rel bc item categories"); None for any other type."""
    et = _bc_entity_types().get(kind)
    if not et:
        return None
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", et).lower()
    return words[:1].upper() + words[1:]


def raw_type_label(kind: str) -> str | None:
    """A raw Portal, FileMaker or Sage type's declared business name (``RelSageArIbh`` ->
    ``AR invoice entry``), or a generated BC type's entity name (``bc_type_label``), else
    None: the page never shows a table code as a heading."""
    from ontology.raw_business import label_of
    try:
        label = label_of(kind) or bc_type_label(kind)
    except Exception:  # noqa: BLE001 - an unreadable declaration names nothing
        return None
    # "Portal silver supplier": the data layer's name is no business word
    label = re.sub(r"\s+", " ", re.sub(r"\bsilver\b", "", label or "", flags=re.I)).strip()
    # Fix naive ".rstrip('s')" singularization artifacts from raw business table names
    label = re.sub(r"\bentrie\b", "entry", label, flags=re.I)
    label = re.sub(r"\bbatche\b", "batch", label, flags=re.I)
    label = re.sub(r"\bdeliverie\b", "delivery", label, flags=re.I)
    return label if label else None


def link_words(name: str) -> str:
    """'sales_invoices' -> 'Sales invoices'; a known name its own words."""
    if name in _LINK_WORDS:
        return _LINK_WORDS[name]
    text = re.sub(r"\s+", " ", re.sub(r"[_.]+", " ", name)).strip()
    return (text[:1].upper() + text[1:]) if text else "Linked"


def _display_names(view: Any, objects: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """object id -> its ``name`` for the records whose type's display reads a code first and
    falls back to the name (``Product``: ``code`` then ``name``), read as this reader
    (``plx.object`` with ``properties: ["name"]``: the name alone), one after another in the
    request's own thread so its deadline, cancel flag and pinned grant hold (the group shows at
    most ``LINK_RECORDS``), so a linked item reads "R-0676 · Glycerin", never the bare code. A
    record whose name this reader may not read keeps its code; a read that fails is logged and
    keeps it."""
    displays = _schema_displays()
    out: dict[str, str] = {}
    for o in list(objects)[:LINK_RECORDS]:
        oid = o.get("object_id")
        if not isinstance(oid, str) or "name" not in (
                displays.get(str(o.get("object_type") or "")) or ())[1:]:
            continue
        try:
            got = view._call("plx.object", {"object_id": oid, "properties": ["name"]})
        except Exception as exc:  # noqa: BLE001 - said; the link keeps its code
            log.info("link name of %s not read: %s", oid, type(exc).__name__)
            continue
        for value in (got or {}).get("values") or () if isinstance(got, Mapping) else ():
            if isinstance(value, Mapping) and value.get("property") == "name":
                from operating.pg.business_views import name_and_hint
                text = name_and_hint(clean_text(plain(value.get("value"))))[0]
                if text:
                    out[oid] = text
                break
    return out


# A record's own name, for a type that declares no display (generated BC tables): the first of
# these properties its type has.
_NAME_PROPERTIES = ("display_name", "name", "description", "code")


@functools.lru_cache(maxsize=1)
def _schema_name_properties() -> dict[str, str]:
    """type -> the property naming its records, for the types that declare no display."""
    from ontology.schema import load_schema
    out: dict[str, str] = {}
    for t, spec in load_schema().object_types.items():
        if spec.get("display"):
            continue
        have = {str(p.get("name")) for p in spec.get("properties") or () if isinstance(p, Mapping)}
        pick = next((p for p in _NAME_PROPERTIES if p in have), None)
        if pick:
            out[t] = pick
    return out


def _own_names(view: Any, items: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """object id -> its own name, for the listed records with no display whose type declares
    none ("Rel bc item categories" said nothing; its record is "Raw Material"), read as this
    reader (``plx.object`` with that one property) in the request's own thread. A name the
    reader may not read is not shown; a read that fails is logged and the record keeps its
    kind as its label."""
    props = _schema_name_properties()
    out: dict[str, str] = {}
    for o in items:
        oid, kind = o.get("object_id"), str(o.get("object_type") or "")
        if not isinstance(oid, str) or plain(o.get("display")) or kind not in props:
            continue
        prop = props[kind]
        try:
            got = view._call("plx.object", {"object_id": oid, "properties": [prop]})
        except Exception as exc:  # noqa: BLE001 - said; the record keeps its kind as its label
            log.info("own name of %s not read: %s", oid, type(exc).__name__)
            continue
        for value in (got or {}).get("values") or () if isinstance(got, Mapping) else ():
            if isinstance(value, Mapping) and value.get("property") == prop:
                text = clean_text(plain(value.get("value")))
                if text:
                    out[oid] = text
                break
    return out


@functools.lru_cache(maxsize=1)
def _schema_displays() -> dict[str, tuple[str, ...]]:
    from ontology.schema import load_schema
    return {t: tuple(spec.get("display") or ()) for t, spec in load_schema().object_types.items()}


def link_groups(backend: "WorkspaceBackend", view: Any, oid: str, around: Mapping[str, Any],
                *, own: Iterable[str] = ()) -> list[m.LinkGroup]:
    """The records one hop from ``oid``, one group per link kind the workspace walked (one
    ``plx.around`` hop per link type the record's card lists, read as this reader), named
    by the schema's navigation name. A hop is read with its leads (``with_leads``): the
    records reached only through lead or disputed links (``possibly_related``) follow the
    solid ones, each marked ``possible`` and never in the group's ``count``. Each record
    carries the link's tier and its evidence: the cited rows, mail and documents the link
    was read from that this reader may open, mail and documents first and the page's own
    rows (``own``) left out; a citation the reader may not open is never shown. Generic by
    link kind: a link kind declared later shows with no code of its own."""
    from operating.ontology_tools_traverse import with_leads

    schema = _schema_links()
    own = set(own)
    found: list[tuple[Mapping[str, Any], Mapping[str, Any], list[tuple[Mapping[str, Any], bool, list[str]]], int]] = []
    wanted: list[str] = []
    for hop in around.get("hops") or ():
        result = hop.get("result") if isinstance(hop, Mapping) else None
        if not isinstance(result, Mapping) or result.get("error"):
            continue
        solid_ids = {o.get("object_id") for o in result.get("objects") or ()
                     if isinstance(o, Mapping)}
        apart = result.get("possibly_related")
        leads = apart.get("count") if isinstance(apart, Mapping) else None
        read = with_leads(result)
        seen: set[str] = set()
        objects = []
        for o in read.get("objects") or ():
            if isinstance(o, Mapping) and isinstance(o.get("object_id"), str) \
                    and o["object_id"] != oid and o["object_id"] not in seen:
                seen.add(o["object_id"])
                objects.append(o)
        if not objects:
            continue
        by_other: dict[str, list[str]] = {}
        for edge in read.get("edges") or ():
            if not isinstance(edge, Mapping):
                continue
            other = edge.get("to") if edge.get("from") == oid else edge.get("from")
            for reason in edge.get("reason") or ():
                for c in (reason.get("citations") or ()) if isinstance(reason, Mapping) else ():
                    h = c.get("l1_handle") if isinstance(c, Mapping) else None
                    if isinstance(other, str) and isinstance(h, str) and h not in own:
                        by_other.setdefault(other, []).append(h)
        # the solid records first, then the possible ones, as many as the group shows
        solid = [o for o in objects if o["object_id"] in solid_ids]
        possible = [o for o in objects if o["object_id"] not in solid_ids]
        shown = []
        for o in (solid + possible)[:LINK_RECORDS]:
            handles = list(dict.fromkeys(by_other.get(o["object_id"], ())))
            # mail and documents first: what a person wrote is the evidence a reader wants
            handles.sort(key=lambda h: system_of(h) not in ("Email", "Teams", "File"))
            shown.append((o, o["object_id"] not in solid_ids, handles))
            wanted.extend(handles)
        n_leads = leads if isinstance(leads, int) and not isinstance(leads, bool) \
            and leads >= len(possible) else len(possible)
        found.append((hop, read, shown, n_leads))
    wanted = list(dict.fromkeys(wanted))
    decided = view.access.decide(wanted) if wanted else {}
    out: list[m.LinkGroup] = []
    for hop, read, shown, n_leads in found:
        tiers_of = {}
        for edge in read.get("edges") or ():
            if isinstance(edge, Mapping):
                for end in ("from", "to"):
                    if isinstance(edge.get(end), str) and edge.get(end) != oid:
                        tiers_of[edge[end]] = edge.get("tier")
        link_type = str(hop.get("link_type") or "")
        direction = "reverse" if hop.get("direction") == "reverse" else "forward"
        declared = schema.get(link_type)
        if declared:
            name = declared[1] if direction == "forward" else declared[3]
        else:
            name = link_type.split(".", 1)[-1]
        other_type = str(shown[0][0].get("object_type") or "") or (
            (declared[2] if direction == "forward" else declared[0]) if declared else "Object")
        records = []
        named = _display_names(view, [o for o, _lead, _h in shown])
        for o, is_lead, handles in shown:
            kind_of = str(o.get("object_type") or other_type or "Object")
            evidence = []
            for h in handles:
                if decided.get(h) is not None:
                    continue   # a citation this reader may not open is never shown
                evidence.append(backend._source(view, h, openable=view._can_open(h)))
                if len(evidence) >= LINK_EVIDENCE:
                    break
            tier = tiers_of.get(o["object_id"])
            label = clean_text(presentation.record_label(plain(o.get("display")), kind_of,
                                                         o["object_id"]))
            known_as = named.get(o["object_id"])
            if known_as and known_as.lower() != (label or "").lower():
                label = f"{label} · {known_as}" if label else known_as
            records.append(m.LinkRef(
                object_id=o["object_id"], type=kind_of,
                label=label,
                open_url=object_url(kind_of, o["object_id"]),
                tier=tier if isinstance(tier, str) else ("lead" if is_lead else None),
                possible=is_lead, evidence=evidence,
                content=o["content"] if isinstance(o.get("content"), str) else None))
        solid_shown = sum(1 for r in records if not r.possible)
        listed = hop.get("listed_count")
        total = (read.get("completeness") or {}).get("total") \
            if isinstance(read.get("completeness"), Mapping) else None
        count = next((n for n in (total, listed) if isinstance(n, int)
                      and not isinstance(n, bool) and n >= solid_shown), None)
        if count is None and solid_shown == 0:
            count = 0
        role = ("same_record" if name == "same_record_as" or link_type.endswith(
                    ".same_record_as")
                else "customer" if other_type == "Customer" and direction == "forward"
                else "fulfilment" if other_type in FULFILMENT_TYPES else "related")
        out.append(m.LinkGroup(link_type=link_type, direction=direction, name=name,
                               words=link_words(name), type=other_type,
                               type_label=raw_type_label(other_type), role=role,
                               count=count, possible=n_leads, records=records))
    return out


def walk_whole(page: Mapping[str, Any]) -> bool:
    """Whether the record's link walk read everything there is for this reader to read:
    no link type left unwalked (the hop cap), no hop that errored or came back cut, and
    nothing on the card or a hop withheld by permission. Only a whole walk may say a link
    reaches nothing."""
    from operating.ontology_tools_traverse import PERMISSION_LOSSES

    around = page.get("around")
    if not isinstance(around, Mapping) or around.get("truncated"):
        return False
    card = page.get("card") if isinstance(page.get("card"), Mapping) else {}
    gaps = list(card.get("gaps") or ())
    for hop in around.get("hops") or ():
        result = hop.get("result") if isinstance(hop, Mapping) else None
        if not isinstance(result, Mapping) or result.get("error"):
            return False
        done = result.get("completeness")
        if isinstance(done, Mapping) and (done.get("truncated") or done.get("complete") is False):
            return False
        gaps.extend(result.get("gaps") or ())
    return not any(not isinstance(g, Mapping) or g.get("reason") in PERMISSION_LOSSES
                   for g in gaps)


def fulfilment_absence(page: Mapping[str, Any], links: Sequence[m.LinkGroup]
                       ) -> Optional[m.NotFound]:
    """What a customer order's page says when it shows no confirmed shipment or invoice:
    that none is linked only when the walk was whole (``walk_whole``) and no possible one
    was reached; possibly related ones when only lead links reach them; else that none was
    found in what the reader can see, never that there is none."""
    groups = [g for g in links if g.role == "fulfilment"]
    if any(not r.possible for g in groups for r in g.records):
        return None
    what = "Shipments and invoices of this order"
    if groups:
        n = sum(g.possible or len(g.records) for g in groups)
        return m.NotFound(what=what, where_it_would_live=(
            f"None confirmed; {n} possibly related (suggested links, not confirmed) "
            "shown under Shipments and invoices."))
    if walk_whole(page):
        return m.NotFound(what=what, where_it_would_live=(
            "No shipment or invoice is linked to this order in the records you can open."))
    return m.NotFound(what=what, where_it_would_live=(
        "None found in what you can see: part of this order's links could not be read for "
        "you, so this is not absence."))


# A receipt event of an order (its goods received or posted).
RECEIPT_EVENTS = frozenset({"Receipt.posted", "Receipt.received", "Receipt.fm_received",
                            "Receipt.sage_received"})


def record_fields(row: Mapping[str, Any], limit: int = 60) -> dict[str, str]:
    """A record's fields as the source page shows them. A nested object's fields are
    shown under their dotted path (``custom_fields.fmPoNumber``), never dropped: a Portal
    purchase order carries the FileMaker PO number it was migrated from there, and
    without it the page of the record an answer about that number cites shows only the
    Portal's own number, as if the citation opened another order. Lists stay out."""
    out: dict[str, str] = {}

    def add(prefix: str, value: Any, depth: int) -> None:
        if len(out) >= limit:
            return
        if isinstance(value, Mapping) and "untrusted_text" not in value:
            if depth >= 2:
                return
            for key, item in value.items():
                add(f"{prefix}.{key}", item, depth + 1)
        elif not isinstance(value, list):
            out[prefix] = plain(value) or ""
    for key, value in row.items():
        add(str(key), value, 0)
    return out


def source_view(view: Any, handle: str, text_offset: int) -> m.SourceView:
    got = view.source(handle, text_offset=text_offset)   # KeyError: not this reader's
    return source_payload(handle, got, text_offset)


def _same_name(a: Any, b: Any) -> bool:
    return bool(a) and " ".join(str(a).split()).casefold() == " ".join(str(b).split()).casefold()


def source_records(view: Any, handle: str) -> m.SourceRecords:
    """The records citing ``handle`` as this reader may read them (``ObjectWorkspace.
    cited_by``: the source decided first, each record read through the tools).

    A system's own table that holds a row of the document the source was read into (a raw
    Portal, FileMaker or Sage table declared in ``ontology.raw_business``, whose record
    carries the document's own number as its name) is no record of anything new to a
    business reader: it is marked ``system_link`` (listed under "More system links"). One
    rule from the declarations and the names, never a list of table names. Identical rows
    (type, name and link) are one with ``repeats``."""
    got = view.cited_by(handle)   # KeyError: not this reader's source
    items = [i for i in got.get("records") or () if isinstance(i, Mapping)]
    own_names = _own_names(view, items)
    own = [plain(i.get("display")) for i in items if i.get("how") != "linked"]
    out: list[m.SourceRecord] = []
    seen: dict[tuple[str, str, str], int] = {}
    for item in items:
        kind = str(item.get("object_type") or "Record")
        link = item.get("link_type")
        raw = raw_type_label(kind)
        # a record with no name of its own is named by its business kind, never its table code
        label = presentation.record_label(
            plain(item.get("display")) or own_names.get(item["object_id"]) or raw, kind,
            item["object_id"])
        linked = item.get("how") == "linked"
        # a system table's link kind reads as its code ("Rel sage ar pjd sales invoice"): its
        # business type says what it is
        words = (presentation.plain_words(str(link).replace("_", " "))
                 if link and not raw else None)
        key = (kind, label, words or "")
        if key in seen:
            out[seen[key]].repeats += 1
            continue
        seen[key] = len(out)
        out.append(m.SourceRecord(
            record=m.ObjectRef(object_id=item["object_id"], type=kind, label=label,
                               open_url=object_url(kind, item["object_id"])),
            how="linked" if linked else "from", link=words,
            type_label=raw,
            system_link=bool(linked and raw and any(_same_name(plain(item.get("display")), o) for o in own))))
    return m.SourceRecords(handle=handle, records=out, truncated=bool(got.get("truncated")),
                           served=got.get("status") == "read")


def _file_slice(handle: str, got: Mapping[str, Any], offset: int) -> tuple[str, int | None] | None:
    """A gated capture's content envelope, separate from its short metadata fields."""
    if not (handle.startswith("sharepoint://") or
            (handle.startswith("graph-mail://") and "#attachment=" in handle)):
        return None
    content = got.get("content")
    if (got.get("status") != "resolved" or not isinstance(content, Mapping)
            or "withheld" in content):
        return None
    origin, text = content.get("origin"), content.get("untrusted_text")
    if (not isinstance(origin, Mapping) or origin.get("citation") != handle
            or origin.get("field_path") != "row.content_text" or not isinstance(text, str)):
        return None
    end = offset + len(text)
    window = got.get("text_window")
    if isinstance(window, Mapping):
        # PagedRead marks even the last nonzero window truncated. Only the
        # window can say whether there is more. Offsets count characters.
        following = window.get("next_offset")
        if (window.get("offset") != offset or window.get("chars") != len(text)
                or "next_offset" not in window):
            return None
        if following is not None and (type(following) is not int or following != end or not text):
            return None
        return text, following
    if offset or window is not None:
        return None
    # The initial plx.read includes metadata and has no text_window. Byte
    # fitting can shorten its content further than the character bound.
    return text, end if text and content.get("truncated") is True else None


def source_payload(handle: str, got: Mapping[str, Any], text_offset: int) -> m.SourceView:
    """A read source (``view.source`` or the reader's host's ``plx.read``) as the
    contract's source view."""
    page = got.get("page") or {}
    following = page.get("next_text_offset") if isinstance(page, Mapping) else \
        got.get("next_text_offset")
    text = None
    for key in ("text", "body", "content"):
        value = got.get(key)
        if value is None:
            continue
        captured = _file_slice(handle, got, text_offset) if key == "content" else None
        if captured is not None:
            text, following = captured
        else:
            text = value if isinstance(value, str) else plain(value)
        break
    if (handle.startswith("original://") and isinstance(got.get("text"), str)
            and isinstance(page, Mapping) and "next_text_offset" not in page):
        cursor = got.get("next_text_offset")
        if type(cursor) is int and cursor > text_offset and cursor == text_offset + len(got["text"]):
            following = cursor
    row = got.get("row") or got.get("fields") or got.get("values")
    fields = record_fields(row) if isinstance(row, Mapping) else None
    title = clean_subject(plain(got.get("title")), max_len=200) if got.get("title") else None
    if title is None:
        # a message or file titled by its own subject or name (an email's subject line)
        for key in ("subject", "row.subject", "title", "row.title", "name", "row.name"):
            for source in (got, fields or {}):
                value = source.get(key) if isinstance(source, Mapping) else None
                if title is None and value not in (None, "") and not isinstance(value, list):
                    title = clean_subject(plain(value), max_len=200) or None
    if handle.startswith("original://") and isinstance(text, str):
        # A captured original's page reads as its text, titled by its file name; the
        # receipt's fields (hash, byte count) are no reading matter.
        name = (fields or {}).get("row.filename") or (fields or {}).get("filename")
        number = page if isinstance(page, int) and not isinstance(page, bool) else None
        title = title or (f"{name}, page {number}" if name and number else name)
        fields = None
    return m.SourceView(handle=handle, system=system_of(handle), label=record_words(handle),
                        kind="text" if text is not None and not fields else "record",
                        title=title,
                        text=text[:200_000] if isinstance(text, str) else None,  # guard-ok: one page's payload bound; the server pages the text and next_offset carries the rest
                        fields=fields or None,
                        as_of=got.get("captured_at") if isinstance(got.get("captured_at"),
                                                                  str) else None,
                        text_offset=text_offset,
                        next_offset=following if isinstance(following, int) else None,
                        changed_since=got.get("status") == "changed_since")
