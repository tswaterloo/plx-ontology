"""Which documents are evidence about a business record: one definition, read by
``plx.documents`` (so the record page, Ask and the file list all see the same verdict) and by
the nightly record-quality check (``operating.record_quality``).

A document reaches a record by a link. A link whose tier is firm (``TRUSTED``: a key the
systems state, a reviewed or a corroborated link) makes the document the record's evidence.
A ``lead`` link (a number found in the text) needs a SECOND matching fact first:

* **counterparty**: the document is from, to or about the record's counterparty (its mail's
  supplier or customer is the record's, one party across systems: ``biz.party_members``); or
* **date and a number no one else holds** (mail and its attachments: a message's day is
  when it was sent; a file's is only when it was last saved): the document's day falls within the record's
  life (from its first day less ``START_SLACK_DAYS`` to its last, or today while open, plus
  ``END_SLACK_DAYS``: the PO mention resolver's window, ``ontology.po_mention_resolve``) and
  the number it cites is held by this record alone (``operating.record_identity.holders``:
  never two counterparties' records).

A file is also the counterparty's when a folder of its path is named exactly as the
counterparty is (``/Suppliers/Actera Ingredients/...``). A lead without a second fact is ``possible``: shown apart as "possible related
(unconfirmed)", never as the record's history. Two kinds of document are never evidence:

* **system files**: a file of a program kind (code, configuration, log) or one in a folder
  whose files are mostly of those kinds (a code workspace, a sync log folder, app output).
  The kind is the file's format, read from its name's extension (``KIND_OF``); the folder's
  kind is the commonest kind of its own files, measured in the data when asked
  (``folder_kinds``). No folder or file name is listed anywhere;
* **delivery reports and other mail the mail system sends** are never a conversation: a
  message whose sender is in our own domains (``biz.staff``'s) but is no person the store
  binds it to (no ``Email.sent_by_person`` link: Exchange's delivery reports, a system's
  no-reply) is ``system_mail``. It can still be evidence (an order confirmation Sage sent, a
  report that the PO mail bounced), by its link or second fact like any document, and is
  shown as the system's, never as someone's message.

``judge`` decides from facts (pure); ``read`` gathers the facts in one read-only pass over
Postgres. A document whose facts cannot be read is ``possible`` with that said, never
evidence by default.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import json
import logging
import posixpath
from typing import Any, Iterable, Mapping, Optional, Sequence

from ontology.po_mention_resolve import END_SLACK_DAYS, START_SLACK_DAYS

from . import record_identity as ri

LOG = logging.getLogger(__name__)

TRUSTED = frozenset({"verified", "reviewed", "corroborated"})
EVIDENCE, POSSIBLE, LEFT_OUT = "evidence", "possible", "left_out"
TWIN_SUFFIXES = (".same_record_as", ".bc_posted_as")

# A file's kind by its format (the extension's family). Program kinds are never business
# evidence; a folder is a system folder when its commonest kind is one of them.
_PROGRAM = ("js mjs cjs ts tsx jsx py pyc sh bash zsh ps1 psm1 bat cmd vbs css scss less "
            "java kt go rb php cs c h cpp hpp rs swift lua pl map wasm")
_CONFIG = "json yaml yml toml lock ini env cfg conf"
_LOG = "log out trace"
_DOCUMENT = ("pdf doc docx xls xlsx xlsm xlsb csv msg eml ppt pptx odt ods rtf tif tiff "
             "jpg jpeg png heic")
KIND_OF: dict[str, str] = {
    **{e: "program" for e in _PROGRAM.split()}, **{e: "config" for e in _CONFIG.split()},
    **{e: "log" for e in _LOG.split()}, **{e: "document" for e in _DOCUMENT.split()}}
SYSTEM_KINDS = frozenset({"program", "config", "log"})


def file_kind(name: Optional[str]) -> str:
    """The kind of a file by its format: ``program``, ``config``, ``log``, ``document`` or
    ``other``."""
    base = posixpath.basename(str(name or ""))
    ext = base.rsplit(".", 1)[-1].lower() if "." in base.strip(".") else ""
    return KIND_OF.get(ext, "other")


def folder_kind(counts: Mapping[str, int]) -> Optional[str]:
    """The folder's kind: the commonest kind of its own files (None on a tie or none)."""
    ranked = Counter(counts).most_common(2)
    if not ranked or (len(ranked) == 2 and ranked[0][1] == ranked[1][1]):
        return None
    return ranked[0][0]


@dataclass
class Root:
    """The record: its object ids (its settled twins too), its business row's kind,
    counterparty parties, life window and numbers."""
    oids: frozenset
    kind: Optional[str] = None
    row: Mapping[str, Any] = field(default_factory=dict)
    parties: frozenset = frozenset()
    counterparty: Optional[str] = None
    start: Optional[date] = None
    end: Optional[date] = None

    def within(self, day: Optional[date]) -> Optional[bool]:
        if day is None or self.start is None or self.end is None:
            return None
        return (self.start - timedelta(days=START_SLACK_DAYS) <= day
                <= self.end + timedelta(days=END_SLACK_DAYS))


@dataclass
class Doc:
    handle: str
    oid: Optional[str] = None
    kind: str = "document"          # email | attachment | file
    day: Optional[date] = None
    parties: frozenset = frozenset()
    message: Optional[str] = None   # an attachment's message object id
    name: Optional[str] = None
    folder: Optional[str] = None    # (drive, folder) said as one string
    system_mail: bool = False       # sent by the mail system or an app (``mail_senders``)
    found: bool = True
    sender: Optional[str] = None    # a mail's (an attachment's message's) sender


@dataclass(frozen=True)
class Link:
    tier: str
    numbers: tuple[str, ...] = ()   # the numbers a mention cites


@dataclass(frozen=True)
class Verdict:
    shown: str          # evidence | possible | left_out
    basis: str          # plain words: why
    tier: Optional[str] = None
    system_mail: bool = False   # never shown as a person's message

    def as_dict(self) -> dict[str, Any]:
        return {"shown": self.shown, "basis": self.basis, "tier": self.tier,
                "system_mail": self.system_mail}


def judge(root: Root, doc: Doc, links: Sequence[Link], *, system: bool,
          several: Mapping[str, Optional[bool]]) -> Verdict:
    """The verdict on one document (module doc). ``links``: its links to the record (an
    attachment's own and its message's); ``system``: a system file; ``several``: per number
    cited, whether more than one record holds it."""
    if not doc.found:
        return Verdict(POSSIBLE, "its facts could not be read, so it is not shown as this "
                       "record's")
    if system:
        return Verdict(LEFT_OUT, "a system file (code, configuration, a log or app output), "
                       "not business evidence")
    got = _verdict(root, doc, links, several)
    return Verdict(got.shown, got.basis, got.tier, doc.system_mail) if doc.system_mail else got


def _verdict(root: Root, doc: Doc, links: Sequence[Link],
             several: Mapping[str, Optional[bool]]) -> Verdict:
    tiers = [ln.tier for ln in links]
    best = next((t for t in ("verified", "reviewed", "corroborated") if t in tiers), None)
    if best is not None:
        return Verdict(EVIDENCE, "linked by the systems' own records", best)
    if not tiers or all(t == "contradicted" for t in tiers):
        return Verdict(POSSIBLE, "no link to this record of its own", None)
    tier = tiers[0]
    if root.parties and doc.parties & root.parties:
        return Verdict(EVIDENCE, "cites this record's number and is from or to its "
                       "counterparty", tier)
    if root.counterparty and doc.folder and _fold(root.counterparty) in {
            _fold(part) for part in doc.folder.split("/")}:
        return Verdict(EVIDENCE, "cites this record's number and is filed under its "
                       "counterparty's name", tier)
    cited = sorted({n for ln in links for n in ln.numbers})
    inside = root.within(doc.day)
    # True: several records hold it; None: none found (unknown); either never confirms
    shared = [n for n in cited if several.get(n) is not False]
    if cited and inside and not shared and doc.kind != "file":
        return Verdict(EVIDENCE, f"cites {', '.join(cited)}, which no other record holds, "
                       "within this record's dates", tier)
    if any(several.get(n) for n in shared):
        why = f"cites {', '.join(shared)}, a number more than one record holds"
    elif shared:
        why = f"cites {', '.join(shared)}, a number no record here is known by"
    elif doc.kind == "file":
        why = ("a file that only cites the number; neither its folder nor its links name "
               "the counterparty")
    elif inside is False:
        why = "dated outside this record's life"
    elif cited:
        why = "only cites the number; no date or counterparty confirms it"
    else:
        why = "only mentions this record; no counterparty, date or number confirms it"
    return Verdict(POSSIBLE, why, tier)


# ---- reading the facts ------------------------------------------------------------------------

def _fold(text: str) -> str:
    return " ".join(str(text).lower().split())


def _day(raw: Any) -> Optional[date]:
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc).date() if raw.tzinfo else raw.date()
    if isinstance(raw, date):
        return raw
    try:
        return date.fromisoformat(str(raw)[:10]) if raw not in (None, "") else None
    except ValueError:
        return None


def _numbers(reason: Any) -> tuple[str, ...]:
    """The numbers an identifier-mention link cites (its reason's ``normalized``)."""
    try:
        items = json.loads(reason) if isinstance(reason, str) else reason
    except ValueError:
        return ()
    out = []
    for item in items if isinstance(items, list) else ():
        if isinstance(item, Mapping) and item.get("feature") == "identifier_mention" \
                and isinstance(item.get("normalized"), str):
            out.append(item["normalized"])
    return tuple(dict.fromkeys(out))


ROOT_SQL = ("SELECT handle, object_ids FROM biz.lineage WHERE object_ids @> "
            "ARRAY[%(oid)s]::text[] AND view = %(view)s ORDER BY handle LIMIT 1")
TWINS_SQL = ("SELECT from_object, to_object FROM ontology.link_rows WHERE superseded_at IS NULL "
             "AND tier = ANY(%(firm)s) AND (from_object = %(oid)s OR to_object = %(oid)s) "
             "AND (link_type LIKE '%%.same_record_as' OR link_type LIKE '%%.bc_posted_as')")
DOCS_SQL = (
    "SELECT 'email', e.handle, e.object_ids[1], coalesce(e.sent_at, e.received_at), "
    "e.suppliers || e.customers, NULL::text, e.sender, NULL::text, NULL::text "
    "FROM biz.emails e WHERE e.handle = ANY(%(h)s) "
    "UNION ALL SELECT 'attachment', a.handle, a.object_ids[1], coalesce(m.sent_at, "
    "m.received_at), coalesce(m.suppliers, '{}') || coalesce(m.customers, '{}') || "
    "coalesce(a.suppliers, '{}') || coalesce(a.customers, '{}'), m.object_ids[1], m.sender, "
    "a.name, NULL::text FROM biz.attachments a LEFT JOIN biz.emails m "
    "ON m.handle = split_part(a.handle, '#attachment=', 1) WHERE a.handle = ANY(%(h)s) "
    "UNION ALL SELECT 'file', s.handle, s.object_ids[1], s.modified_at, s.suppliers || "
    "s.customers, NULL::text, NULL::text, s.name, "
    "split_part(s.handle, '/', 3) || ':' || s.path FROM biz.sharepoint_files s "
    "WHERE s.handle = ANY(%(h)s)")
LINKS_SQL = ("SELECT from_object, tier, reason FROM ontology.links WHERE from_object = ANY(%(d)s) "
             "AND to_object = ANY(%(r)s) AND superseded_at IS NULL")
# one party's handles in every system (the views' own crosswalk of a customer or supplier)
PARTIES_SQL = ("SELECT handle, party_handles FROM biz.suppliers WHERE handle = ANY(%(h)s) "
               "UNION ALL SELECT handle, party_handles FROM biz.customers "
               "WHERE handle = ANY(%(h)s)")
DOMAINS_SQL = ("SELECT DISTINCT lower(split_part(email, '@', 2)) FROM biz.staff "
               "WHERE email LIKE '%%@%%'")
SENT_BY_SQL = ("SELECT DISTINCT from_object FROM ontology.link_rows WHERE from_object = "
               "ANY(%(m)s) AND link_type = 'Email.sent_by_person' AND superseded_at IS NULL "
               "AND tier <> 'contradicted'")
# the kinds of the files directly in each folder (``s.path`` = folder || '/' || name)
FOLDER_SQL = (
    "SELECT d.key, s.name FROM unnest(%(keys)s::text[], %(drives)s::text[], %(pats)s::text[], "
    "%(dirs)s::text[]) d(key, drive, pat, dir) JOIN biz.sharepoint_files s ON s.path LIKE "
    "d.pat ESCAPE '\\' AND split_part(s.handle, '/', 3) = d.drive AND "
    "s.path = d.dir || '/' || s.name")


def _like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%"


def read_root(pg: Any, oid: str, today: date) -> Root:
    """The record ``oid``: its business row (``biz.lineage``), its members and settled
    twins, its counterparty's parties and its life."""
    oids = {oid}
    for a, b in pg.execute(TWINS_SQL, {"oid": oid, "firm": sorted(TRUSTED)}).fetchall():
        oids |= {a, b}
    kind = ri.kind_of(oid)
    got = pg.execute(ROOT_SQL, {"oid": oid, "view": ri.KINDS[kind].view}).fetchone() \
        if kind is not None else None
    if got is None:
        return Root(frozenset(oids))
    handle, members = got
    oids |= set(members or ())
    spec = ri.KINDS[kind]
    cur = pg.execute(f"SELECT * FROM biz.{spec.view} WHERE handle = %(h)s", {"h": handle})
    values = cur.fetchone()
    row = dict(zip([c.name for c in cur.description], values)) if values else {}
    parties: set[str] = set()
    cp_handle = row.get(spec.counterparty_handle) if spec.counterparty_handle else None
    if cp_handle:
        parties = {cp_handle} | {h for _h, hs in pg.execute(
            PARTIES_SQL, {"h": [cp_handle]}).fetchall() for h in hs or ()}
    days = [d for d in (_day(row.get(c)) for c in spec.dates) if d is not None]
    still_open = spec.status and str(row.get(spec.status) or "").lower() in spec.open_status
    end = max(days + ([today] if still_open else [])) if days else None
    return Root(frozenset(oids), kind, row, frozenset(parties),
                str(row.get(spec.counterparty) or "") or None if spec.counterparty else None,
                min(days) if days else None, end)


def read_docs(pg: Any, handles: Sequence[str]) -> dict[str, Doc]:
    out: dict[str, Doc] = {}
    rows = pg.execute(DOCS_SQL, {"h": list(handles)}).fetchall()
    for kind, handle, oid, at, cps, message, sender, name, place in rows:
        parties = set(cps or ())
        folder = place.rsplit("/", 1)[0] if place and "/" in place else None
        out[handle] = Doc(handle, oid, kind, _day(at), frozenset(parties), message, name,
                          folder, sender=sender)
    for h in handles:
        out.setdefault(h, Doc(h, found=False))
    return out


def mail_senders(pg: Any, docs: Iterable[Doc]) -> None:
    """Mark each mail (and each attachment, by its message) the mail system or an app sent:
    a sender in our own domains whom no ``Email.sent_by_person`` link binds to a person."""
    mail = [d for d in docs if d.kind in ("email", "attachment") and d.sender]
    if not mail:
        return
    ours = {r[0] for r in pg.execute(DOMAINS_SQL).fetchall() if r[0]}
    inside = [d for d in mail if str(d.sender).lower().rsplit("@", 1)[-1] in ours]
    msgs = sorted({m for d in inside for m in [d.oid if d.kind == "email" else d.message] if m})
    people = {r[0] for r in pg.execute(SENT_BY_SQL, {"m": msgs}).fetchall()} if msgs else set()
    for d in inside:
        message = d.oid if d.kind == "email" else d.message
        d.system_mail = message is not None and message not in people


def system_files(pg: Any, docs: Iterable[Doc]) -> set[str]:
    """The handles of the docs that are system files (module doc)."""
    files = [d for d in docs if d.kind in ("file", "attachment")]
    out = {d.handle for d in files if file_kind(d.name) in SYSTEM_KINDS}
    folders = sorted({d.folder for d in files if d.kind == "file" and d.folder
                      and d.handle not in out})
    if folders:
        keys, drives, pats, dirs = [], [], [], []
        for key in folders:
            drive, _, path = key.partition(":")
            keys.append(key), drives.append(drive), pats.append(_like(path)), dirs.append(path)
        counts: dict[str, Counter] = {k: Counter() for k in keys}
        for key, name in pg.execute(FOLDER_SQL, {"keys": keys, "drives": drives, "pats": pats,
                                                 "dirs": dirs}).fetchall():
            counts[key][file_kind(name)] += 1
        system = {k for k, c in counts.items() if folder_kind(c) in SYSTEM_KINDS}
        out |= {d.handle for d in files if d.folder in system}
    return out


ROW_ROOT_SQL = "SELECT view, object_ids FROM biz.lineage WHERE handle = %(h)s ORDER BY view"


def root_of_row(pg: Any, handle: str) -> Optional[str]:
    """The record a business row (its view handle) was read into: of a core view, its own
    type's member (the row's PO, not a line); of another view, its first record. None: no
    row by that handle."""
    rows = pg.execute(ROW_ROOT_SQL, {"h": handle}).fetchall()
    for view, members in rows:
        spec = next((s for s in ri.KINDS.values() if s.view == view), None)
        if spec is not None:
            own = next((o for o in members or () if o.split(":", 1)[0] in spec.types), None)
            if own is not None:
                return own
    return next((m for _v, members in rows for m in members or ()), None)


def assess(pg: Any, root_oid: str, docs: Sequence[Mapping[str, Any]], *,
           today: Optional[date] = None) -> dict[str, Verdict]:
    """``{citation: Verdict}`` for the documents ``plx.documents`` listed around
    ``root_oid`` (each with its ``citation`` and, when known, ``_object``)."""
    today = today or datetime.now(timezone.utc).date()
    handles = [str(d["citation"]) for d in docs if isinstance(d.get("citation"), str)]
    if not handles:
        return {}
    root = read_root(pg, root_oid, today)
    facts = read_docs(pg, handles)
    for d in docs:   # the tool's own object id where the handle's row was not found
        fact = facts.get(str(d.get("citation")))
        if fact is not None and fact.oid is None and isinstance(d.get("_object"), str):
            fact.oid = d["_object"]
    mail_senders(pg, facts.values())
    system = system_files(pg, facts.values())
    ids = sorted({x for f in facts.values() for x in (f.oid, f.message) if x})
    links: dict[str, list[Link]] = {}
    if ids:
        for frm, tier, reason in pg.execute(LINKS_SQL, {"d": ids, "r": sorted(root.oids)}
                                            ).fetchall():
            links.setdefault(frm, []).append(Link(tier, _numbers(reason)))
    several: dict[str, Optional[bool]] = {}
    if root.kind is not None:
        for n in sorted({n for ls in links.values() for ln in ls for n in ln.numbers}):
            # no holder found (a number spelled unlike any view's) is unknown: never "held
            # by this record alone", so the date rule cannot pass on it
            held = ri.holders(pg, root.kind, n)
            several[n] = None if not held else ri.shared(held)
    out = {}
    for h, fact in facts.items():
        mine = [*links.get(fact.oid or "", ()), *links.get(fact.message or "", ())]
        out[h] = judge(root, fact, mine, system=h in system, several=several)
    # a message reached through its attachment (no link of its own) is as its attachment is:
    # the mail that carried this record's evidence
    carried = {facts[h].message: (h, v) for h, v in out.items()
               if facts[h].kind == "attachment" and v.shown == EVIDENCE and facts[h].message}
    for h, fact in facts.items():
        got = carried.get(fact.oid) if fact.kind == "email" else None
        if got is not None and out[h].shown == POSSIBLE and out[h].tier is None:
            out[h] = Verdict(EVIDENCE, "carries an attachment that is this record's evidence",
                             got[1].tier, fact.system_mail)
    return out
