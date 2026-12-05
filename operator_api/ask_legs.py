"""The coverage ledger (Ask plan 4.3, A3): before reading, the model lists the question's
parts (legs) with ``plx.legs``: what each part asks, the sources it needs (business views
by name, plx.search's sources by name) and the period. The host ticks each leg from the
reads that actually ran (a ``plx.sql`` result over one of its views, a ``plx.search`` over
one of its sources, an open), never from the answer's words. A leg nothing read sends the
answer back once (with ``ask_refs``' repair): read it or say it was not looked at; a leg
still unread after that is said in one line under the answer. Which sources a part needs
is the model's call; the host only counts reads."""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

from operating import ontology_tools_search

from .ask_refs import _parsed

LOG = logging.getLogger("operator_api.ask")
NAME = "plx.legs"
SEARCH_SOURCES = ("graph_mail", "teams", "sharepoint", "original", "records")
# what an opened item is, by its citation's scheme (operating.citation_schemes): the
# plx.search source it belongs to; any other scheme is no search source
SCHEME_SOURCE = {"graph-mail": "graph_mail", "teams-channel": "teams", "teams-chat": "teams",
                 "sharepoint": "sharepoint", "sharepoint-list": "sharepoint",
                 "original": "original"}


def _opened_sources(value: Any) -> set[str]:
    """The sources of the items an open (or a document read) returned: the scheme of each
    citation or handle it names."""
    out: set[str] = set()
    if isinstance(value, Mapping):
        for k, v in value.items():
            if k in ("citation", "handle", "source_citation") and isinstance(v, str) \
                    and "://" in v:
                got = SCHEME_SOURCE.get(v.split("://", 1)[0])
                if got:
                    out.add(got)
            else:
                out |= _opened_sources(v)
    elif isinstance(value, list):
        for v in value:
            out |= _opened_sources(v)
    return out


def spec(views: Sequence[str]) -> dict[str, Any]:
    """The tool's listing: its sources are the business views and plx.search's sources."""
    return {
        "name": NAME,
        "description": (
            "Optional on Turn 1 of a complex multi-part question (do NOT call on follow-up "
            "turns or simple lookups): declare the question's parts and, for each, the "
            "sources it needs (business view names for plx.sql; graph_mail, teams, "
            "sharepoint, original, records for plx.search) and the period."),
        "inputSchema": {
            "type": "object", "additionalProperties": False, "required": ["legs"],
            "properties": {"legs": {"type": "array", "minItems": 1, "maxItems": 12, "items": {
                "type": "object", "additionalProperties": False,
                "required": ["part", "sources"],
                "properties": {
                    "part": {"type": "string", "maxLength": 200},
                    "sources": {"type": "array", "minItems": 1, "maxItems": 12,
                                "items": {"type": "string",
                                          "enum": sorted({*views, *SEARCH_SOURCES})}},
                    "period": {"type": "string", "maxLength": 80}}}}}},
        "annotations": {"readOnlyHint": True}}


def call(arguments: Mapping[str, Any], views: Sequence[str]) -> dict[str, Any]:
    """The tool's answer: the legs as kept, or why they were refused (an unknown source is
    refused, never dropped)."""
    legs = arguments.get("legs")
    known = {*views, *SEARCH_SOURCES}
    if not isinstance(legs, list) or not legs:
        return {"error": {"code": "invalid_request", "message": "legs: a list of parts"}}
    bad = sorted({s for leg in legs if isinstance(leg, Mapping)
                  for s in leg.get("sources") or () if s not in known})
    if bad:
        return {"error": {"code": "invalid_request",
                          "message": "unknown sources: " + ", ".join(bad),
                          "hint": "sources: " + ", ".join(sorted(known))}}
    return {"legs": len(legs), "note": "Kept. Read each part; the app checks the reads."}


@dataclass
class Leg:
    part: str
    sources: list[str]
    period: str = ""
    reads: int = 0          # successful reads that touched one of its sources
    found: int = 0          # rows or hits those reads returned


@dataclass
class Seen:
    """One source the session actually read (spec 15.3 step 6): how many reads touched it,
    what they found and the windows those reads said they covered."""
    reads: int = 0
    found: int = 0
    windows: list[str] = field(default_factory=list)
    first: int = 0          # the read it was first touched by (rows keep the reads' order)


@dataclass
class Searched:
    """The searches of one set of sources (``plx.search`` reads them together, so what it
    found belongs to the set, never to each source): the items read (each once, by its
    citation), the most any one read said matched, and whether more matched than were
    read (a page not counted, or more than one page)."""
    sources: list[str]
    reads: int = 0
    items: set[str] = field(default_factory=set)
    matched: Optional[int] = None
    more: bool = False
    windows: list[str] = field(default_factory=list)
    first: int = 0


def _search_more(got: Mapping[str, Any], shown: int) -> tuple[Optional[int], bool]:
    """``(matched, more)`` of one search result: how many items its coverage says matched
    (None when not counted) and whether that is more than it returned (a cursor that
    continues the list counts as more, ``ontology_tools_search.continuations``)."""
    cover = got.get("coverage") if isinstance(got.get("coverage"), Mapping) else {}
    matched = cover.get("matched")
    matched = matched if type(matched) is int else None
    more = bool(ontology_tools_search.continuations(got.get("completeness")))
    if matched is not None and matched > shown:
        more = True
    if cover and matched is None:
        more = True
    return matched, more


NO_WINDOW = "no window recorded by the read"


def window_of(cover: Any, asked: Any) -> str:
    """The date window a search says it covered (its coverage's since/until, else the ones
    asked): "since X", "until Y", "X to Y", or "any date" when it was given none. A read that
    carries no coverage (a SQL, an open) has no window recorded: said so, never guessed."""
    cover = cover if isinstance(cover, Mapping) else {}
    asked = asked if isinstance(asked, Mapping) else {}
    since = cover.get("since") or asked.get("since")
    until = cover.get("until") or asked.get("until")
    if since and until:
        return f"{since} to {until}"
    if since:
        return f"since {since}"
    if until:
        return f"until {until}"
    return "any date"


@dataclass
class Ledger:
    legs: list[Leg] = field(default_factory=list)
    seen: dict[str, Seen] = field(default_factory=dict)
    searched: dict[tuple[str, ...], Searched] = field(default_factory=dict)
    legs_more: set[int] = field(default_factory=set)   # legs a search read only part of

    def payload(self) -> list[dict[str, Any]]:
        """Every leg, read or not, for the answer's "What was read" (A3b-4), then one row
        per source the session read that no declared leg lists (spec 15.3 step 6): built from
        the reads themselves, so an answer with no ``plx.legs`` call still says what it read,
        with the window each read covered."""
        rows = [{"part": leg.part, "sources": list(leg.sources), "period": leg.period,
                 "reads": leg.reads, "found": leg.found, "more": k in self.legs_more}
                for k, leg in enumerate(self.legs)]
        listed = {s for leg in self.legs for s in leg.sources}
        read: list[tuple[int, dict[str, Any]]] = []
        for source, got in self.seen.items():
            if source in listed:
                continue
            read.append((got.first, {"part": f"Read: {source}", "sources": [source],
                                     "period": "; ".join(dict.fromkeys(got.windows)) or NO_WINDOW,
                                     "reads": got.reads, "found": got.found}))
        # a search's sources were read together: one row for them, with the items read
        # (each once) and whether more matched, never the page size credited to each source
        for key, got in self.searched.items():
            if set(key) <= listed:
                continue
            read.append((got.first, {"part": "Read: " + ", ".join(got.sources),
                                     "sources": got.sources,
                                     "period": "; ".join(dict.fromkeys(got.windows)) or NO_WINDOW,
                                     "reads": got.reads, "found": len(got.items),
                                     "matched": got.matched, "more": got.more}))
        return rows + [row for _first, row in sorted(read, key=lambda r: r[0])]

    @property
    def unread(self) -> list[Leg]:
        return [leg for leg in self.legs if leg.reads == 0]


def _is_legs(name: str) -> bool:
    return name == NAME or name.endswith("plx_legs") or name.endswith("plx.legs")


def _package_touched(name: str, args: Mapping[str, Any], got: Mapping[str, Any]) -> tuple[set[str], int]:
    """The views and search sources a package or state tool genuinely read (mirroring each
    tool's actual SQL queries and filter guards), plus the count of primary items returned."""
    norm = name.split("__")[-1].replace(".", "_")
    if norm == "plx_purchase_order_package":
        pos = got.get("purchase_orders")
        has_pos = isinstance(pos, list) and len(pos) > 0
        if not has_pos or got.get("po_count") == 0:
            return {"purchase_orders"}, 0
        touched = {
            "purchase_orders", "record_links", "purchase_order_lines",
            "receipts", "receipt_lines", "supplier_invoices",
            "freight_bills", "po_events", "emails", "teams_messages",
            "attachments", "graph_mail", "teams",
        }
        found = sum(len(got.get(k) or ()) for k in (
            "purchase_orders", "lines", "receipts", "receipt_lines",
            "supplier_invoices", "po_events", "emails", "teams_messages",
            "attachments",
        ) if isinstance(got.get(k), list))
        fc = got.get("freight_and_customs")
        if isinstance(fc, Mapping):
            found += sum(len(fc.get(k) or ()) for k in (
                "freight_bills", "carrier_broker_ap_invoices", "linked_chain_records",
            ) if isinstance(fc.get(k), list))
        return touched, found
    if norm == "plx_party_relationship_brief":
        has_parties = bool(args.get("party") or args.get("parties"))
        overdue_customers = bool(args.get("overdue_customers", False))
        overdue_suppliers = bool(args.get("overdue_suppliers", False))
        raw_role = str(args.get("role") or "").strip().lower() or None
        want_customers = (
            overdue_customers
            or (raw_role in (None, "both", "customer") and not overdue_suppliers)
            or raw_role == "customer"
        )
        want_suppliers = (
            overdue_suppliers
            or (raw_role in (None, "both", "supplier") and not overdue_customers)
            or raw_role == "supplier"
        )
        include_contact = bool(args.get("include_contact", True))
        customers_list = got.get("customers") if isinstance(got.get("customers"), list) else []
        suppliers_list = got.get("suppliers") if isinstance(got.get("suppliers"), list) else []
        touched: set[str] = set()
        if want_customers:
            if overdue_customers and not has_parties:
                touched.add("customer_balances")
            else:
                touched.add("customers")
            if customers_list:
                touched |= {"customers", "customer_balances", "sales_orders", "shipments"}
        if want_suppliers:
            if overdue_suppliers and not has_parties:
                touched.add("supplier_balances")
            else:
                touched.add("suppliers")
            if suppliers_list:
                touched |= {"suppliers", "supplier_balances", "purchase_orders"}
        if include_contact and (customers_list or suppliers_list):
            touched |= {"emails", "teams_messages", "graph_mail", "teams"}
        found = len(customers_list) + len(suppliers_list)
        return touched, found
    if norm == "plx_shipment_cost_package":
        po = bool(args.get("po"))
        order = bool(args.get("order"))
        shipment = bool(args.get("shipment"))
        party = bool(args.get("party"))
        carrier = bool(args.get("carrier"))
        shipper = bool(args.get("shipper"))
        customer = bool(args.get("customer"))
        person = bool(args.get("person"))
        keywords = bool(args.get("keywords"))
        since = bool(args.get("since"))
        until = bool(args.get("until"))
        cust_filter = customer or party
        shipper_filter = shipper or party
        include_docs = bool(args.get("include_documents", True))
        touched = set()
        if any((shipment, order, po, cust_filter, carrier, since)):
            touched.add("shipments")
        if any((po, shipment, carrier, party, shipper, customer, since, until)):
            touched.add("freight_bills")
        if any((carrier, shipper_filter, po, order)):
            touched.add("supplier_invoices")
        if shipper_filter or po:
            touched.add("purchase_order_lines")
        if include_docs and any((po, order, shipment, party, carrier, shipper, customer, person, keywords)):
            touched |= {"attachments", "emails", "graph_mail"}
        found = sum(len(got.get(k) or ()) for k in (
            "shipments", "freight_bills", "freight_ap_invoices",
            "related_purchase_orders", "carrier_emails", "shipping_documents",
        ) if isinstance(got.get(k), list))
        return touched, found
    if norm == "plx_pricing_catalog_brief":
        has_queries = bool(args.get("query") or args.get("queries"))
        has_cust = bool(args.get("customer") or args.get("reference_customer"))
        touched = set()
        if has_queries:
            touched |= {"products", "stock"}
        if has_cust:
            touched |= {"sales_invoice_lines", "quotes", "customers", "sharepoint_files", "sharepoint", "attachments"}
        found = sum(len(got.get(k) or ()) for k in ("products", "quotes") if isinstance(got.get(k), list))
        for key in ("customer_pricing", "reference_pricing"):
            sec = got.get(key)
            if isinstance(sec, Mapping) and isinstance(sec.get("items"), list):
                found += len(sec["items"])
        pfiles = got.get("price_files")
        if isinstance(pfiles, Mapping):
            found += sum(len(pfiles.get(k) or ()) for k in (
                "sharepoint_files", "email_attachments",
            ) if isinstance(pfiles.get(k), list))
        return touched, found
    if norm == "plx_po_lifecycle":
        return {"purchase_orders", "emails", "graph_mail"}, len(got.get("pos") or ())
    if norm == "plx_production":
        return {"batches", "assembly_orders", "sales_orders"}, len(got.get("runs") or got.get("items") or ())
    if norm == "plx_projects":
        return {"records"}, len(got.get("projects") or got.get("tasks") or ())
    return set(), 0


def ledger(events: Sequence[Mapping[str, Any]]) -> Ledger:
    """The last legs the session declared, each ticked by every read of the session that
    touched one of its sources (a read made before the legs were declared counts too: what
    ran is what was read)."""
    out = Ledger()
    for event in events:
        if event.get("type") == "tool_call" and _is_legs(str(event.get("name") or "")) \
                and not event.get("is_error"):
            args = event.get("arguments") or event.get("input") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {}
            got = _parsed(event.get("result"))
            if isinstance(got, Mapping) and got.get("error"):
                continue
            legs = args.get("legs") if isinstance(args, Mapping) else None
            if isinstance(legs, list):
                out = Ledger([Leg(str(leg.get("part") or ""), list(leg.get("sources") or []),
                                  str(leg.get("period") or ""))
                              for leg in legs if isinstance(leg, Mapping)])
    for n_event, event in enumerate(events):
        if event.get("type") != "tool_call" or event.get("is_error"):
            continue
        name = str(event.get("name") or "")
        got = _parsed(event.get("result"))
        if not isinstance(got, Mapping) or got.get("error"):
            continue
        args = event.get("arguments") or event.get("input") or {}
        touched: set[str] = set()
        found = 0
        window = NO_WINDOW
        touched_search = False
        if name.endswith("plx.sql") or name.endswith("plx_sql"):
            touched = set(got.get("views") or ())
            prof = got.get("profile") if isinstance(got.get("profile"), Mapping) else {}
            found = prof.get("rows") if isinstance(prof.get("rows"), int) else len(
                got.get("rows") or ())
        elif name.endswith("plx.search") or name.endswith("plx_search"):
            # what the search says it searched (its coverage), never what it was asked
            said = (got.get("coverage") or {}).get("sources") \
                or (got.get("searched") or {}).get("sources")
            if not said:
                LOG.warning("ask_legs_no_coverage")
            touched = set(said or ())
            docs = list(got.get("documents") or got.get("hits") or ())
            found = len(docs)
            window = window_of(got.get("coverage") or got.get("searched"), args)
            matched, more = _search_more(got, found)
            if touched:
                key = tuple(sorted(touched))
                one = out.searched.setdefault(key, Searched(
                    [s for s in dict.fromkeys((*SEARCH_SOURCES, *key)) if s in touched],
                    first=n_event))
                one.reads += 1
                for n, d in enumerate(docs):
                    cite = d.get("citation") or d.get("ref") if isinstance(d, Mapping) else None
                    one.items.add(str(cite) if cite else f"{one.reads}:{n}")
                if matched is not None:
                    one.matched = max(one.matched or 0, matched)
                one.more = one.more or more
                one.windows.append(window)
            for k, leg in enumerate(out.legs):
                if more and touched & set(leg.sources):
                    out.legs_more.add(k)
            touched_search = True
        elif any(name.endswith(t) for t in ("plx.open", "plx_open", "plx.read_document",
                                             "plx_read_document")):
            touched = _opened_sources(got)
            found = 1 if touched else 0
        elif name.endswith("plx.insight") or name.endswith("plx_insight"):
            touched = set(got.get("views") or ())
        else:
            pkg_touched, pkg_found = _package_touched(name, args if isinstance(args, Mapping) else {}, got)
            if pkg_touched:
                touched = pkg_touched
                found = pkg_found
        for source in sorted(touched) if not touched_search else ():
            seen = out.seen.setdefault(source, Seen(first=n_event))
            seen.reads += 1
            seen.found += int(found or 0)
            seen.windows.append(window)
        for leg in out.legs:
            if touched & set(leg.sources):
                leg.reads += 1
                leg.found += int(found or 0)
    return out


NO_LEGS = ("Call plx.legs to record the question's parts (what each asks, its sources, its "
           "period), read any part you have not read, then write the complete standalone answer "
           "without mentioning plx.legs, parts-splitting, or reading mechanics.")


def repair_part(book: Ledger, events: Sequence[Mapping[str, Any]] = ()) -> Optional[str]:
    """The repair message's lines for the legs nothing read (None: every leg read); a
    session that read something and declared no legs is asked to declare them."""
    if not book.legs and any(e.get("type") == "tool_call" and not e.get("is_error")
                             and not e.get("prefetched")
                             and not _is_legs(str(e.get("name") or "")) for e in events):
        return NO_LEGS
    if not book.unread:
        return None
    return ("You listed these parts but made no read for them: " + "; ".join(
        f"{leg.part} ({', '.join(leg.sources)})" for leg in book.unread)
        + ". Read each one, or say in the answer that you did not look at it.")


def _calls(events: Sequence[Mapping[str, Any]]) -> list[tuple[str, Mapping[str, Any], Any]]:
    out = []
    for event in events:
        if event.get("type") != "tool_call" or event.get("is_error"):
            continue
        args = event.get("arguments") or event.get("input") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {}
        out.append((str(event.get("name") or ""), args if isinstance(args, Mapping) else {},
                    _parsed(event.get("result"))))
    return out


def unfollowed(events: Sequence[Mapping[str, Any]]) -> list[str]:
    """The reads that said they go on and whose continuation no later call took (owner
    11-24: the model stopped at the first page of a search and then said the rest was not
    covered). Two kinds, both from the read's own result and the calls that came after:

    * a ``plx.search`` over a period (the call carried ``since``) whose result continues
      (a cursor): followed when a later search sent that cursor;
    * a ``plx.my_open_work`` whose result has ``next_offset``: followed when a later call
      sent that offset.

    Each is returned as a plain line for the repair message. Never a judgement of what
    matters: only that a page the host knows exists was not read."""
    calls = _calls(events)
    out: list[str] = []
    for n, (name, args, got) in enumerate(calls):
        later = calls[n + 1:]
        if not isinstance(got, Mapping) or got.get("error"):
            continue
        if name.endswith(("plx.search", "plx_search")) and args.get("since"):
            # the lists the result says go on (``continuations``: one definition with the
            # host's own read of a period search, ``search_whole``)
            cursors = ontology_tools_search.continuations(got.get("completeness"))
            for cursor in cursors:
                if not any(a.get("cursor") == cursor for m, a, _ in later
                           if m.endswith(("plx.search", "plx_search"))):
                    out.append(f"a search since {args['since']} has more results (cursor "
                               f"{cursor})")
        elif name.endswith(("plx.my_open_work", "plx_my_open_work")):
            more = got.get("next_offset")
            if type(more) is int and not any(
                    a.get("offset") == more for m, a, _ in later
                    if m.endswith(("plx.my_open_work", "plx_my_open_work"))):
                out.append(f"your open-work list goes on from item {more}")
    return out


def more_part(events: Sequence[Mapping[str, Any]]) -> Optional[str]:
    """The repair message's lines for pages not read (None: none left)."""
    left = unfollowed(events)
    if not left:
        return None
    return ("You stopped before the end of what you started to read: " + "; ".join(left)
            + ". Read each to its last page for the period asked, then write the answer again "
              "from all of it as a standalone reply, as if answering for the first time: never "
              "frame it as an update, revision, or diff, and never narrate search passes, "
              "cursors, or filtering steps. Say that something was not read only if it truly "
              "could not be read (a source down, or no access), in plain words.")
