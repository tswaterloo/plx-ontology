"""Generic evidence tools ``plx.identity``, ``plx.documents`` and ``plx.read``.

07-ONTOLOGY-DESIGN C.8; the frozen I/O contracts in
``operating/ontology_tool_contracts.json`` (every output is validated with
``ontology/json_contract.py`` and bounded by ``limits.max_result_bytes`` before it
leaves). The three tools reuse L8's reader and policy (``ontology_tools``) and
L9's from-T visibility SQL (``ontology_tools_traverse``): one permission rule for
every generic tool. Nothing here names an object type, identifier kind, link type or
case: anchors, identity keys, display properties and document types come from the
compiled schema and the store rows.

``plx.identity`` (R3: why and why not). For each root object the reader may see:

* ``edges``: every identity link the reader may see that touches it. An identity link
  is a stored link of an identity type (``ot.identity_link_type``, the rule every tool
  shares: ``<T>.same_record_as``, its text-match and reviewed links included). A
  ``same_record`` stored key between two types (``ItemLedgerEntry.posted_by_receipt``)
  and a person's review of another link type (an accepted reference, an allocation)
  are never an identity (ER-06).
  Each edge carries the projector's ``reason`` features (the compared keys with their
  cited values) and ``why_not`` features. A link touching a ``gold_native_staging``
  version is capped at ``lead`` (never authority). A link between two *anchor* records
  (orders, POs, AOs, invoices: schema ``anchor``) below ``verified``/``reviewed`` gets
  the why-not ``anchor_never_auto_merged``: such records are joined only by an exact
  stored key or a person's review, never by inference. Records are never merged; an
  edge is a link between two separate objects.
* ``near_misses`` (``include_near_misses``): visible records that carry the same
  normalized identifier as the root (the kind itself, its alias kinds and the kinds it
  is an alias of, each normalized by its own normalizer from the raw text) but that no
  identity link joins to it. ``failed`` lists why they are not the same record:
  ``identity_link`` (always; ``agrees`` null: no link this reader can see, a hidden one is
  neither said nor denied; cites both identifier fields), ``object_type``,
  ``identifier_kind`` (another kind's reading), ``primary_key`` (an alias such as a
  renumbered or legacy number matched: a renumbering suspicion), ``key_unique`` (the
  type's identity key is not unique), ``declared_identity_key`` (the kind is no
  identity key of the type), ``anchor_never_auto_merged``, ``lineage_authority`` and
  ``identity_scope`` (a kind unique only within a scope, as a customer PO per customer:
  false for two scope values of one system, null when either record names no scope or
  the scopes are two systems' columns; ``ot.identity_scopes``).
* Two visible records of one type sharing a key with no identity link stay two
  records: a gap ``ambiguous_identity`` names the root and the count of such
  records the reader can see; a pair the ``identity_scope`` feature keeps apart (false:
  two customers of one system) is never counted there (identity review never spans two
  customers), while a pair it cannot decide (null) still is. No winner is ever chosen; no model takes part.

``plx.documents``: the documents the reader may see (objects in mail, SharePoint or
original audience units of the projection store, re-gated per item through their L1
handle, plus the operator originals of the case runtime's ``OriginalStore`` and the
captured case originals (``operating.captured_originals``: each behind its source item's
gate; ones the SharePoint family already lists left out) that the reader may read now), around an object (documents linked to it, and documents linked to
those, e.g. a message's attachments) and/or matching a query (typed identifiers of the
query resolved to objects, then their documents; the remaining words matched against
the documents' own text values). A query that is one unlabelled token (no label or
self-delimiting shape the grammar finds, e.g. a bare number) is tried as every kind whose
grammar reads it, and as the stored same-number twins of each reading (the kind's
``same_number`` rule: a bare number matches any series), in the store and in the
originals; every kind with a record or original the reader may see is reported in one
gap (``identifier_reading``, or ``ambiguous_identifier`` when two or more readings hold
records: each reading's documents this reader may see in the requested sources are
listed and none is chosen). A labelled query
reads as today, and a bare token no visible record holds adds no reading gap. Each
document lists its identifier mentions (stored
``mention`` links, ``ontology/mentions.py``) with the exact span, the object, the tier
(``lead``) and ``external_assertion``. Originals outside the projection are scanned
with the same deterministic extractor (``ontology.mentions.extract``) and matched to
the object's visible identifiers by exact normalized key; their author is unknown, so
every such mention is an external assertion. An original read on its first pages only
(the page cap) that names none of them is a ``skipped_by_cap`` gap naming it and the
pages not read, so no match there is never absence. ``searched`` states what was searched
(R13); a source family the reader's policy does not cover in full is reported as
``withheld`` (``objects``/``properties`` null: nothing is counted) with an
``inaccessible`` gap, so a reader without the mailbox or site audience sees that the
search was partial, never the content. A document whose own ACL excludes the reader is
neither listed nor counted, with one exception: captured case originals whose file name
holds the query's words (never their text) that this reader may not open are counted per
gate kind
(``original_not_openable``: no known source ACL, or the source gate refused), never
named or quoted, and never when the people exclusion withholds them or cannot decide
(a Teams chat attachment: its sender and the chat's members must clear). A
search ``as_known_at`` a time before a store source's first captured version states
``before_first_capture`` for that source instead of a bare ``no_match``.

``plx.read``: one citation as the reader may see it now (``CitationReader``):
``api://`` rows through the audience-checked source mirror; ``original://`` originals
(file or page, OCR labelled) through the ``OriginalStore`` (audience, live source gate,
byte re-hash; an extraction read on its first pages only carries a ``skipped_by_cap`` gap,
and a page past them answers ``unresolvable`` with that gap); ``graph-mail://`` from the
versioned mail capture when the host has one, else through the GET-only live reader;
``sharepoint://`` and ``bc://`` through the GET-only live readers. ``status``:
``resolved``, ``changed_since`` (``current_citation`` names the newer version; the cited
version is returned where the source keeps it: the source mirror's capture, the mail
capture; a live SharePoint, BC or Graph mail reader holds only the current version, so
that one is returned, every value's origin is ``current_citation``, the digest is that
version's and a ``cited_version_not_retained`` gap says so), ``withheld`` (the reader
holds no grant for the citation's source scope: the relation, the mail or BC family, the
SharePoint drive; decided from configuration alone, before any read) or
``unresolvable`` (anything else: absent, not visible at item level, malformed, source
down; deliberately indistinguishable). ``digest`` is the digest the case store records
for the citation whose values are returned (``operating/cases._digest`` of
``CaseRuntime.resolve_citation``), so a finding citing it can be checked against it; a
mail-capture read has no live view, so its digest is ``cases._digest`` of the captured
version (relation, handle, recorded time, row). A ``bc://`` capture handle
(``…@<generation>-<capture-id>``) is read through the runtime's one citation resolver
(``CaseRuntime.resolve_citation``: the host's BC capture store, read-only, under the live
audience for the employee-gated reader), exactly the revision it names, as captured
(never a live read); a revision a later capture superseded answers ``changed_since`` with
its own values and ``current_citation``; the digest is the one a case records. A
``teams-chat://`` or ``teams-channel://`` message (its captured ``row.body_text``
included) and an ``mc://`` record are read the same way from the host's capture, gated by
the conversation's captured membership and the people exclusion as the chat is. ``page``
reads one page of an original, or of a SharePoint PDF from the host's capture, and the read
cites that page (``citation`` is the ``#page=<n>`` handle, evidence the answer gate takes);
a read of an original's whole text lists in ``pages`` the page citations of the pages the
returned text covers (``covered_pages``; a ``text_offset`` window its own) (a reader without
a capture answers ``unresolvable`` with a ``page_not_captured`` gap, never the whole
file as if it were the page); a ``graph-mail://`` attachment's page (``&page=<n>``, or
``page`` given to the reader) is read from the mail capture's text alone, that page's text
as content (past the page cap ``skipped_by_cap``, a file of which no text was read
``page_text_not_read``, past its last page ``page_not_found``; a page of a mailbox the
capture does not serve this reader, whether it holds it or not, ``withheld``
``mailbox_not_granted`` with nothing of the attachment read). A ``graph-mail://``
message the mail capture does not hold (and no live reader) answers ``unresolvable``
with a gap naming the mailbox that would hold it (``mail:<mailbox>``) and what the
capture holds of it for this reader (``mailbox_not_captured``,
``mailbox_capture_incomplete`` with its reasons such as ``forbidden``, or
``not_in_captured_folders``; ING-06).

Source text is data (``operating/injection_guard.py`` rule 2): every
string read from a source leaves inside an ``untrusted_text`` envelope with its origin
citation and field path; every field of a document citation (mail, SharePoint,
original) is enveloped, because an author wrote all of it. Typed row values of
``api://``/``bc://`` rows are plain only when they are numbers, booleans or nulls
(numbers as Decimal text). Nothing in a read is interpreted.

Evidence label of everything here: ``isolated-fixture`` / ``injected-transport`` in
tests; the live path is the host's reviewed GET-only readers (live-unverified).
"""

from __future__ import annotations

from collections import Counter, OrderedDict
import bisect
import contextlib
import contextvars
import datetime as dt
import functools
from decimal import Decimal, InvalidOperation
import hashlib
import itertools
import json
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from typing import Any, Callable, Collection, Iterable, Iterator, Mapping, MutableMapping, Sequence

from ontology import identifiers
from ontology.json_contract import validate
from ontology.text_index import chunk_text, query_terms
from operating.crypto.comms import body_col as _body
from ontology.types import Actor
from operating import ontology_tools as ot
from operating import ontology_tools_identity
from operating.call_phases import document_phase
from operating import ontology_tools_policy
from operating import ontology_tools_results
from operating import ontology_tools_traverse as tt
from operating.capability_guards import read_field, value_state
from operating.captured_originals import (MAX_LISTING_CHECKS, WITHHELD_GATE_DENIED,
                                          WITHHELD_UNKNOWN_ACL, holds_words, vocabulary)
from operating.excluded_people import people_excluded, strings

from operating.ontology_tools import OntologyTools
from operating.ontology_tools_identity import LIVE_LOOKUP_HINT, ToolError, _error, _gap
from operating.ontology_tools_policy import _IDENTITY_TIERS, _parse_time, note_opened
from operating.ontology_tools_results import _completeness
from operating.playbook_originals import extraction_skipped

TOOL_NAMES = ("plx.identity", "plx.documents", "plx.read")



# plx.read arguments only the case host serves (operating/case_tools_host.PagedRead).
PAGING_ARGUMENTS = ("text_offset", "column_offset", "line", "find")
TIER_ORDER = tt.TIER_ORDER
_TIER_RANK = {tier: index for index, tier in enumerate(TIER_ORDER)}
NEVER_AUTHORITY = tt.NEVER_AUTHORITY
# Audience-key prefixes (store_ddl docstring) of document records and their source family.
DOCUMENT_FAMILIES = {"mail": "graph_mail", "sharepoint": "sharepoint", "original": "original",
                     "teams": "teams"}
# Document family -> search.chunks kinds for hybrid retrieval, so source-scoped searches
# (e.g. sources=['sharepoint']) retrieve 100% in-scope candidates instead of filling top-K
# with emails/attachments and discarding them.
_HYBRID_KINDS: dict[str, tuple[str, ...]] = {
    "mail": ("mail", "attachment", "sheet_row", "map_stage"),
    "sharepoint": ("sharepoint", "sheet_row", "map_stage", "list_item"),
    "teams": ("teams",),
    "original": ("original",),
}


def _hybrid_kinds(families: Sequence[str] | None) -> tuple[str, ...] | None:
    if not families:
        return None
    kinds: list[str] = []
    for family in families:
        for kind in _HYBRID_KINDS.get(family, ()):
            if kind not in kinds:
                kinds.append(kind)
    return tuple(kinds) or None
# Searched when a call names no sources: Teams messages only when asked for (``sources``).
DEFAULT_DOCUMENT_SOURCES = ("graph_mail", "sharepoint", "original")
_FAMILY_OF_SOURCE = {source: prefix for prefix, source in DOCUMENT_FAMILIES.items()}
# The document families the projection holds (an original is in the originals store): their
# value-cell spans narrow a word search (``_text_hits``), read when a host opens the store.
STORE_DOCUMENT_FAMILIES = tuple(f for f in DOCUMENT_FAMILIES if f != "original")
MAX_EDGES = 100
MAX_NEAR_MISSES = 20
MAX_GAPS = 20
# the statement limit of a page's document-evidence read (``_judge_evidence``): a lock wait,
# never a cut of what is judged
EVIDENCE_MS = 10000
MAX_MENTIONS = 50
# A listed document shows this many of its mentions (``summarise_mentions``); the rest are
# counted in its ``mention_summary`` and paged with ``mention_offset`` (a page whose
# mentions filled 12.7k of a 14.3k-character entry crowded out the documents' text).
MENTIONS_SHOWN = 5
MAX_SUMMARY_IDENTIFIERS = 20
MAX_READINGS = 8           # identifier kinds named in a bare query's reading gap
LINK_SCAN_CAP = 5000       # visible links read per root (identity, documents)
# Candidate documents one documents call reads whole (kept, memory: a common word's match is
# the corpus, 28.3M text chunks / 22 GB of text and 3.3M mails measured 12-04, each candidate
# read into the process before the page is cut; past it the answer says scan_cap)
DOC_SCAN_CAP = 10000
# The sources whose item checks a capture host reads ahead (mail and SharePoint files).
READ_AHEAD_FAMILIES = frozenset({"mail", "sharepoint"})
# A text search lists the matching chunks of its sources' chunk runs (``_matched_chunks``)
# only when they hold at most this share of all chunks: else most matches are theirs.
CHUNK_NARROW_SHARE = 0.5
# A word scan reads its index match's rowids this many at a time (``StoreReader.word_rows``).
CHUNK_BATCH = 4 * (DOC_SCAN_CAP + 1)
TWIN_ROOTS = 50            # identifier records whose firm twins a documents call reads
FIRM_TIERS = ("verified", "reviewed", "corroborated")   # a link that firmly joins records
CANDIDATE_CAP = 200        # identifier rows read per key (near misses)
CAPPED_LISTED = 5          # capped files with no match one documents answer names one by one
DEFAULT_LIMIT = 10
# plx.documents ``participant``: the mail whose sender, To or CC is an address, a domain
# or one of a record's addresses (its properties named like ``email``, ``rep_email``,
# ``email_2``, on it and its firm twins).
PARTICIPANT_PROPERTIES = ("sender", "to_addresses", "cc_addresses")
PARTICIPANT_SCAN_CAP = 20_000   # matching value rows read per call
MAX_PARTICIPANTS = 16           # addresses and domains one call searches
_EMAIL_PROPERTY = re.compile(r"^(?:[a-z0-9]+_)?email(?:_[0-9]+)?$")
# What carries a matched attachment into a participant's mail (``_carrying_messages``):
# an attachment is attached to its message, an archive member is in its attachment.
CARRIED_TYPES = frozenset({"Attachment", "ContainerMember"})
CARRIED_LINKS = ("AND l.link_type IN ('Attachment.attached_to', "
                 "'ContainerMember.in_attachment')")
# A party record's contacts, whose addresses a participant search of the party reads too:
# the BC contacts linked to a customer or vendor (its contactsInformation), then the
# people of those company contacts.
PARTY_CONTACT_LINKS = ("Contact.bc_customer", "Contact.bc_vendor")
CONTACT_PEOPLE_LINK = "Contact.of_company"
_ADDRESS = re.compile(r"[a-z0-9._%+'-]+@([a-z0-9-]+(?:\.[a-z0-9-]+)+)")
_DOMAIN = re.compile(r"^@?([a-z0-9-]+(?:\.[a-z0-9-]+)+)$")
# Mailbox providers shared by many unrelated people: a record's address there is
# matched exactly, never widened to its domain.
SHARED_MAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "msn.com",
    "yahoo.com", "yahoo.ca", "icloud.com", "me.com", "aol.com", "proton.me",
    "protonmail.com", "gmx.com", "mail.com", "qq.com", "163.com", "126.com"})
DEFAULT_READ_CHARS = 20_000
MENTION_SNIPPET_CHARS = 600
_SCHEME_FAMILY = {"graph-mail": "mail", "sharepoint": "sharepoint", "original": "original",
                  "api": "api", "bc": "bc"}
# Why a matching captured original is not openable (``original_not_openable`` gaps).
_WITHHELD_KIND_TEXT = {
    WITHHELD_UNKNOWN_ACL: "no captured source tells who may read them: the Teams chat or "
                          "SharePoint item they came from is not in the capture, or they "
                          "name no source item",
    WITHHELD_GATE_DENIED: "the gate of the SharePoint item or Teams chat they came from "
                          "does not admit this reader now"}
# The L1 handle scheme of each document family the projection holds versions of.
_SCHEME_OF_FAMILY = {"mail": "graph-mail", "sharepoint": "sharepoint"}
_KIND_OF_SCHEME = {"graph-mail": "email", "sharepoint": "sharepoint_file",
                   "original": "original", "teams-chat": "teams_message",
                   "teams-channel": "teams_message"}
# Identifier mentions (plus one per text) of original texts one process keeps.
TEXT_MENTIONS_BOUND = 100_000   # about 1 KB each
_DECIMAL = re.compile(r"^-?[0-9]+(?:\.[0-9]+)?$")
_DIGEST = re.compile(r"^(?:sha256:)?[0-9a-f]{64}$")
_HANDLE = ot._HANDLE
_FIELD = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_LINEAGE = re.compile(r"^(?:fm_bronze|sage_bronze|silver_view|gold_etl_from_fm|"
                      r"gold_etl_from_sage|gold_native_staging|mail|sharepoint|original|"
                      r"workbench|mission_control|brain|bc_[a-z0-9][a-z0-9_]{0,47})$")
_TIME = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}(?:T[0-9]{2}:[0-9]{2}(?::[0-9]{2}"
                   r"(?:\.[0-9]{1,6})?)?(?:Z|[+-][0-9]{2}:[0-9]{2}))?$")


def _scheme(handle: Any) -> str:
    return handle.split("://", 1)[0] if isinstance(handle, str) and "://" in handle else ""


def _audience_first(alias: str, gated: str) -> str:
    """SQL: ``gated`` (terms that call the item gate) only for a row whose object
    ``alias`` is in the call's audiences (``:aud``): a CASE is evaluated in order, so a
    row outside them is dropped before the gate (a per-item permission read) is asked
    about it, whatever order the planner gives the terms of an AND."""
    return (f"(CASE WHEN {alias}.audience_key IN (SELECT value FROM json_each(:aud)) "
            f"THEN ({gated}) ELSE 0 END)")


def _family(audience_key: Any) -> str:
    return str(audience_key or "").split(":", 1)[0]


def _document_kind(handle: str) -> str | None:
    scheme = _scheme(handle)
    if scheme == "graph-mail" and "#attachment=" in handle:
        return "attachment"
    return _KIND_OF_SCHEME.get(scheme)


def _envelope(text: Any, citation: str, field_path: str | None = None,
              limit: int = 20_000, *, cut: bool = False) -> dict[str, Any] | None:
    """Source text as an ``untrusted_text`` envelope (``injection_guard`` rule 2)."""
    out = ot._envelope(text, citation, field_path, limit)
    if out is not None and cut:
        out["truncated"] = True
    return out


def _with_normalized(mention: dict[str, Any], kind: str, normalized: str, handle: str,
                     path: str | None = None) -> dict[str, Any]:
    """A mention with its ``normalized`` value typed (``ontology_tools.identifier_out``): a
    value that is no identifier of its kind is null with an ``identifier_invalid``
    ``normalized_gap`` quoting it, never bare."""
    value, gap = ot.identifier_out(kind, normalized, f"mention.{kind}", handle, path, 20_000)
    mention["normalized"] = value
    if gap is not None:
        mention["normalized_gap"] = gap
    return mention


def _json_list(text: Any) -> list:
    return tt._json_list(text)


# The people exclusion's rule (its own module: ``employee_permissions`` applies it too).
_strings = strings


# --------------------------------------------------------------------------- citation reader

class CitationReader:
    """Source access ``plx.read`` and ``plx.documents`` need from a case runtime.

    Every method decides for the session ``actor`` now; nothing is cached here.
    ``read(handle, actor)`` returns a plain dict: ``status`` (``resolved``,
    ``changed_since``, ``withheld``, ``unresolvable``), ``reason``, ``lineage``,
    ``digest``, ``fields`` (raw row values by field path) with ``values_citation`` (the
    citation they were read at; default the handle), ``content`` (source text) with
    ``content_citation``/``content_field``, ``content_pin`` (a live mail body: the
    body-pinned citation of exactly that content), ``document`` (every field is source
    text), ``current_citation``, ``text_source`` and ``gaps``."""

    def read(self, handle: str, actor: Actor, *, page: int | None = None) -> dict[str, Any]:
        raise NotImplementedError

    def originals(self, actor: Actor, limit: int | None) -> list[dict[str, Any]]:
        """Newest-first operator originals ``actor`` may read now: at most ``limit``, every
        one when None."""
        return []

    def original_text(self, handle: str, actor: Actor) -> dict[str, Any] | None:
        return None

    def original_search_text(self, handle: str, actor: Actor) -> dict[str, Any] | None:
        """``original_text`` for matching a search against (the same gate, the same
        stored text), allowed to skip the re-hash of the stored bytes: then its
        ``bytes_checked`` is False and the caller reads ``original_text`` before it lists
        or quotes the original (``EvidenceTools._original_documents_in``). By default
        ``original_text`` itself."""
        return self.original_text(handle, actor)

    def derived_dir(self) -> Path | None:
        """A directory where reader-independent derivations of texts this reader opened
        may be kept between processes (``operating.mentions_disk``); None: none."""
        return None

    def captured_originals(self, actor: Actor, words: Sequence[str], limit: int
                           ) -> dict[str, Any]:
        """The capture store's case originals ``actor`` may read now
        (``operating.captured_originals.CapturedOriginals.search``): ``found`` (those
        holding ``words`` in the file name or stored text first, ``match`` naming which),
        ``cut``, ``withheld`` (gate kind -> count of matching originals this reader may not
        open, never their names; None: not counted) and ``refused`` (the store refused
        this reader or could not be read: nothing searched)."""
        return {"found": [], "cut": False, "withheld": None, "refused": False}

    def field_text(self, handle: str, field_path: str, actor: Actor) -> str | None:
        return None

    def tenant_domains(self) -> frozenset[str] | None:
        """Our own mail domains (lower-case), or None when unknown. ``plx.documents``
        widens a record's addresses to their domains only when these are known, so a
        colleague's address on a record never turns into all of our own mail."""
        return None

    def batch(self) -> contextlib.AbstractContextManager[Any]:
        """A block of reads that may share per-call gate state (``RuntimeCitations``);
        the decisions inside it are those made outside it."""
        return contextlib.nullcontext()

    def state_dirs(self) -> tuple[str, ...]:
        """The state directories whose money profiles mark this reader's raw rows
        (``ontology.raw_markings``): its case runtime's (``runtime.state_dir``). A wrapper
        of another reader returns that reader's, so no read path marks with the committed
        profile alone while its state keeps a newer one."""
        from ontology import raw_markings
        return raw_markings.state_dirs_of(getattr(self, "runtime", None))


class RuntimeCitations(CitationReader):
    """``CitationReader`` over a ``CaseRuntime`` (``operating/case_runtime.py``) and,
    when present, the versioned mail capture under ``mail_capture_dir``
    (``integrations/capture_mail.MailCaptureStore``, read offline for readers its
    recorded mailbox identities and the live audience admit, narrowed to the case mail
    scope). ``store_lineage(handle)`` (optional) names the projection's lineage for a
    handle (used for ``bc://`` records; else the company book of
    ``integrations/bc_company_books.json``)."""

    def __init__(self, runtime: Any, *, mail_capture_dir: str | Path | None = None,
                 store_lineage: Callable[[str], str | None] | None = None,
                 bc_books: Mapping[str, str] | None = None) -> None:
        self.runtime = runtime
        self.mail_capture_dir = None if mail_capture_dir is None else Path(mail_capture_dir)
        self.store_lineage = store_lineage
        self._bc_books = None if bc_books is None else {str(k).lower(): v
                                                         for k, v in bc_books.items()}

    def batch(self) -> contextlib.AbstractContextManager[Any]:
        """The runtime's case-tool-call block of its captures (``CaseCaptures.call``):
        the SharePoint gates of captured originals checked inside it are one gate per
        reader, its capture store opened once, instead of a gate and a store per
        original. Each original is still decided by the same gate on its own version,
        within the tool call's one live re-read bound (shared either way)."""
        call = getattr(getattr(self.runtime, "captures", None), "call", None)
        return call() if callable(call) else contextlib.nullcontext()

    def tenant_domains(self) -> frozenset[str] | None:
        """The case mail scope's internal domains and every domain of a captured
        mailbox's addresses, less shared mail
        providers' (``ontology.mentions.own_mail_domains``: a mailbox with a gmail.com
        alias never makes every gmail.com sender ours); None when none is known."""
        domains = {d.lower() for d in getattr(getattr(self.runtime, "mail_scope", None),
                                              "internal_domains", ()) if isinstance(d, str)}
        if self.mail_capture_dir is not None:
            from integrations.capture_mail import store_exists
            from integrations.people_exclusion import is_object_id
            try:
                if store_exists(self.mail_capture_dir):
                    with self._mail_store() as store:
                        for identities, _ in self._mailbox_identities(store, is_object_id,
                                                                      None):
                            domains |= {i.rsplit("@", 1)[1] for i in identities
                                        if i.count("@") == 1}
            except (OSError, sqlite3.Error, ValueError):
                pass   # unreadable: the domains stay those of the mail scope
        from ontology.mentions import own_mail_domains
        return own_mail_domains(domains) or None

    # ---- helpers -----------------------------------------------------------

    def _people(self) -> Any:
        return getattr(self.runtime, "people_exclusion", None)

    def _mail_store(self) -> Any:
        """A context of the mail capture store: the runtime's kept read-only one
        (``CaseRuntime.mail_reader``), else the store opened and closed for this use."""
        from integrations.capture_mail import MailCaptureStore
        reader = getattr(self.runtime, "mail_reader", None)
        if callable(reader):
            return reader(self.mail_capture_dir)
        return contextlib.closing(MailCaptureStore(self.mail_capture_dir))

    def _gated(self, actor: Actor) -> Actor | None:
        try:
            return self.runtime.employee_gate(actor)
        except Exception:  # noqa: BLE001 - a refused employee gate reads nothing
            return None

    @staticmethod
    def _out(status: str, reason: str, **extra: Any) -> dict[str, Any]:
        return {"status": status, "reason": reason, **extra}

    def _case_digest(self, handle: str, actor: Actor) -> str | None:
        """The digest the case store records for this citation (cases._digest of the
        runtime's content-stable view)."""
        from .cases import _digest
        try:
            return _digest(self.runtime.resolve_citation(handle, actor))
        except Exception:  # noqa: BLE001 - no stable view: no digest
            return None

    # ---- read --------------------------------------------------------------

    def read(self, handle: str, actor: Actor, *, page: int | None = None,
             content: bool = True) -> dict[str, Any]:
        """``content=False``: the status and citation only (an item gate's question): a
        captured attachment cited whole is not decoded, its status never depends on its
        text."""
        scheme = _scheme(handle)
        if scheme == "api":
            return self._read_api(handle, actor)
        if scheme == "original":
            return self._read_original(handle, actor, page)
        if scheme == "graph-mail":
            return self._read_mail(handle, actor, page, content=content)
        if scheme == "sharepoint" and page is not None:
            # A page is read from captured text only (a host holding the capture).
            return self._out("unresolvable", "page_not_captured", gaps=[_gap(
                "not_ingested", "page_not_captured", handle,
                "a page of a SharePoint file is read from the Workbench's capture; this "
                "host holds no captured text of that page for this reader")])
        if scheme in ("sharepoint", "bc", "sharepoint-list"):
            return self._read_live(handle, actor, scheme)
        if scheme in ("mc", "teams-chat", "teams-channel") + MEETING_SCHEMES:
            # A Mission Control record, a Teams message (its captured text included) or a
            # calendar event, Planner task or meeting transcript: read from the host's
            # capture only, through the runtime's per-reader resolve (``_read_capture``),
            # which gates a message by its conversation's captured membership, a meetings
            # record by its calendar, plan or participants, and both by the people
            # exclusion, as the SQL views over the same captures are gated.
            return self._read_capture(handle, actor)
        return self._out("unresolvable", "citation_scheme_not_supported")

    def _read_api(self, handle: str, actor: Actor) -> dict[str, Any]:
        from .employee_permissions import EmployeeAccessRefused
        try:
            result = self.runtime.mirror.resolve_citation(handle, actor)
        except EmployeeAccessRefused:
            return self._out("withheld", "employee_gate")
        if not result.get("ok"):
            if result.get("error") == "not_visible":
                # The relation named in the handle is outside the reader's audience:
                # a configuration fact about a handle the caller already holds.
                return self._out("withheld", "relation_not_granted")
            return self._out("unresolvable", str(result.get("error") or "unresolvable"))
        view: dict[str, Any] = {"citation": handle, "relation": result["relation"],
                                "key": result["key"],
                                "capture_id": result["capture"]["capture_id"]}
        fields: dict[str, Any] = {}
        if "row" in result:
            view["row"] = result["row"]
            for name, value in result["row"].items():
                fields[f"row.{name}"] = value
        else:
            view["rows"] = result["rows"]
            for index, row in enumerate(result["rows"]):
                for name, value in row.items():
                    fields[f"rows.{index}.{name}"] = value
        from .cases import _digest
        out = self._out("resolved", "ok", lineage=result.get("lineage"),
                        digest=_digest(view), fields=fields, document=False)
        gaps = []
        if result.get("changed_since"):
            if result.get("current_citation"):
                out.update(status="changed_since", current_citation=result["current_citation"])
            else:
                gaps.append(_gap("stale", "superseded_without_current", handle,
                                 "a later capture replaced this row and no current row "
                                 "is held; the cited content is shown"))
        if result.get("missing_from_source_since"):
            gaps.append(_gap("absent_in_source", "missing_from_source", handle,
                             "the source no longer returns this row (key scan); not "
                             "proof it was deleted"))
        if result.get("deleted_in_source"):
            gaps.append(_gap("absent_in_source", "deleted_in_source", handle,
                             "the source marks this row deleted (its own soft-delete "
                             f"column) since {str(result['deleted_in_source'])[:40]}; the "  # guard-ok: fixed-format value (digest/id prefix), not content
                             "cited content is shown, it is not live"))
        if "rows" in result:
            gaps.append(_gap("unknown", "key_not_unique", handle,
                             "the cited key names several rows; each is shown"))
        out["gaps"] = gaps
        return out

    def _read_original(self, handle: str, actor: Actor, page: int | None) -> dict[str, Any]:
        target = handle
        if page is not None:
            if "page=" in handle:
                return self._out("unresolvable", "page_already_in_citation")
            target = f"{handle}&page={page}" if "#" in handle else f"{handle}#page={page}"
        from .employee_permissions import EmployeeAccessRefused
        try:
            view = self.runtime.read_original(target, actor)
        except EmployeeAccessRefused:
            return self._out("withheld", "employee_gate")
        if not view.get("ok"):
            # An original outside the reader's audience reads exactly like a missing one.
            return self._skipped_page(target, actor) or self._out(
                "unresolvable", "original_not_resolvable")
        digest = self._case_digest(target, actor)
        fields = {"row.filename": view.get("filename"), "row.sha256": view.get("sha256"),
                  "row.media_type": view.get("media_type"), "row.bytes": view.get("bytes")}
        extraction = view.get("extraction") or {}
        fields["row.page_count"] = extraction.get("page_count")
        out = self._out("resolved", "ok", lineage="original", digest=digest, fields=fields,
                        document=True, content_citation=target, gaps=[],
                        text_status=_extraction_status(extraction))
        if "page" in view:
            out["content"] = view.get("text") or ""
            out["text_source"] = view.get("text_source")
        else:
            try:
                whole = self.runtime.originals.text_document(target, actor)
            except Exception:  # noqa: BLE001 - text unavailable: fields only
                whole = None
            if whole is not None:
                out["content"] = whole["text"]
                # The page spans of that text: plx.read names the pages it returns.
                out["content_pages"] = list(whole.get("pages") or [])
                if whole.get("ocr_pages"):
                    out["text_source"] = "ocr"
            skipped = extraction_skipped(extraction)
            if skipped is not None and "content" in out:
                out["gaps"].append(skipped_gap(target, skipped))
        if out.get("text_source") == "ocr":
            out["gaps"].append(_gap("unknown", "ocr_text_unconfirmed", target,
                                    "machine-read OCR text: what the scan appears to say, "
                                    "for a person to confirm, never a verified value"))
        if digest is None:
            return self._out("unresolvable", "original_not_resolvable")
        return out

    def _skipped_page(self, target: str, actor: Actor) -> dict[str, Any] | None:
        """The answer for a page citation past the page cap of an original this reader
        may read (its file citation resolves): the ``skipped_by_cap`` gap, never a silent
        unresolvable; else None."""
        from ontology.mentions import cited_page
        base, page = cited_page(target)
        if page is None:
            return None
        try:
            view = self.runtime.read_original(base, actor)
        except Exception:  # noqa: BLE001 - the file is not readable either: nothing to say
            return None
        extraction = (view.get("extraction") or {}) if view.get("ok") else {}
        skipped = extraction_skipped(extraction) if extraction else None
        if skipped is None or page <= (extraction.get("page_count") or 0) or (
                "first_page" in skipped
                and not skipped["first_page"] <= page <= skipped["last_page"]):
            return None
        return self._out("unresolvable", "skipped_by_cap",
                         gaps=[skipped_gap(target, skipped)])

    def _live(self) -> Any:
        return getattr(self.runtime, "live", None)

    def _read_mail(self, handle: str, actor: Actor, page: int | None = None, *,
                   content: bool = True) -> dict[str, Any]:
        from ontology.mentions import cited_page, page_citation
        if page is not None:
            # One page of an attachment: the citation of that page (``&page=<n>``).
            if cited_page(handle)[1] is not None:
                return self._out("unresolvable", "page_already_in_citation")
            handle = page_citation(handle, page)
        live = self._live()
        audience = getattr(live, "audience", None)
        if audience is None:
            return self._out("unresolvable", "source_not_configured",
                             gaps=[_gap("not_ingested", "source_not_configured",
                                        "graph_mail", "this host has no mail audience")])
        gated = self._gated(actor)
        if gated is None or not audience.may_read_any(gated, "mail:"):
            return self._out("withheld", "mail_not_granted")
        refusal = self._exclusion_refusal()
        if refusal and self.mail_capture_dir is not None:
            from integrations.capture_mail import store_exists
            if store_exists(self.mail_capture_dir):
                # No usable people guard: the capture serves nothing, and says why.
                return self._out("withheld", refusal, gaps=[_gap(
                    "inaccessible", refusal, "graph_mail",
                    "the people exclusion cannot decide on this host, so no captured "
                    "message is served")])
        captured = self._read_mail_capture(handle, gated, audience, content=content)
        if captured is not None:
            return captured
        from ontology.people_directory import parse_person_handle
        if parse_person_handle(handle) is not None:
            # a person is read from the capture alone (no live mail item names one)
            return self._out("withheld", "person_not_visible")
        if cited_page(handle)[1] is not None:
            if not self._mailbox_served(handle, gated, audience):
                # Decided on the mailbox alone: nothing of the attachment or page is read.
                return self._out("withheld", "mailbox_not_granted", gaps=[_gap(
                    "inaccessible", "mailbox_not_granted", "graph_mail",
                    "the Workbench's mail capture serves this reader no mailbox this "
                    "citation names (not granted to this reader, or not held for it)")])
            # A page is read from captured text only, never the whole file as the page.
            return self._out("unresolvable", "page_not_captured", gaps=[_gap(
                "not_ingested", "page_not_captured", handle,
                "a page of a mail attachment is read from the Workbench's mail capture; "
                "this host holds no captured text of that page for this reader")])
        if getattr(live, "mail", None) is None:
            return self._out("unresolvable", "not_captured",
                             gaps=[self._mail_capture_gap(handle, gated, audience)])
        return self._read_live(handle, actor, "graph-mail")

    def _mailbox_admits(self, gated: Actor, mailbox: str, row: Mapping[str, Any]) -> bool:
        """The case mail scope and the employee's item ACL over a captured mailbox row
        (identities and owner ACL recorded at capture): the same decision the live
        path makes (CaseRuntime._employee_acl_denial)."""
        scope = getattr(self.runtime, "mail_scope", None)
        if scope is not None and not scope.allows(
                [*json.loads(row["identities"]), row["upn"], mailbox]):
            return False
        return not self.runtime._employee_acl_denial(
            gated, "graph-mail", {"source_acl": json.loads(row["source_acl"])})

    def _owner(self, gated: Any) -> bool:
        """Whether ``gated`` is THE owner (``EmployeeEntitlement.owner``): the one reader the
        people exclusion withholds nothing from (The two people's
        data is the owner's alone). Anything undecidable, and a guard that cannot decide at
        all (``_exclusion_refusal``): not the owner, so the record stays withheld."""
        from .employee_permissions import reader_owner
        if self._exclusion_refusal():
            return False
        return reader_owner(getattr(self.runtime, "employee_gate", None), gated)

    def _visible_mailbox(self, store: Any, mailbox: str, gated: Actor, audience: Any
                         ) -> dict[str, Any] | None:
        """The captured row of ``mailbox`` when the capture serves it to this reader (the
        audience over the identities and owner ACL recorded at capture, the people
        exclusion over the owner's identities, then ``_mailbox_admits``), else None: one
        it does not hold reads the same."""
        row = store._visible(gated, audience).get(mailbox)
        if row is None or (people_excluded(self._people(), [
                mailbox, row["upn"], *json.loads(row["identities"])])
                and not self._owner(gated)):
            return None
        return row if self._mailbox_admits(gated, mailbox, row) else None

    def visible_mailboxes(self, store: Any, gated: Actor, audience: Any) -> frozenset[str]:
        """Every mailbox ``_visible_mailbox`` serves this reader, decided with one read
        of the capture's visible rows: the mailboxes whose messages the mail item gate
        can admit at all (a message still passes its own checks). Nothing when the people
        exclusion cannot decide (no captured message is served then)."""
        if self._exclusion_refusal():
            return frozenset()
        guard = self._people()
        owner = self._owner(gated)
        from integrations.capture_mail import call_memo
        memo = call_memo()
        store_people = getattr(store, "people", None)
        store_deny = getattr(store, "deny", None)
        key = ("visible_mailboxes", str(getattr(store, "path", id(store))), gated,
               id(self.runtime), id(audience), id(guard), id(store_people), id(store_deny), owner)
        if memo is not None and key in memo:
            return memo[key][1]
        out = frozenset(
            mailbox for mailbox, row in store._visible(gated, audience).items()
            if (owner or not people_excluded(guard, [mailbox, row["upn"],
                                                     *json.loads(row["identities"])]))
            and self._mailbox_admits(gated, mailbox, row))
        if memo is not None:
            memo[key] = ((self.runtime, audience, guard, store_people, store_deny), out)
        return out

    def _exclusion_refusal(self) -> str | None:
        """The people guard's unavailability code (``CaseRuntime.exclusion_refusal``)."""
        from integrations.people_exclusion import PeopleExclusion
        refusal = getattr(self.runtime, "exclusion_refusal", None)
        if callable(refusal):
            return refusal()
        guard = self._people()
        return (guard.unavailable if isinstance(guard, PeopleExclusion)
                else "excluded_people_oids_absent")

    def people_directory(self, store: Any, memo: dict | None = None) -> Any:
        """The people directory every mail decision of this reader uses
        (``operating.people_graph.PeopleDirectory`` over ``store``, the people guard, the
        case mail scope's internal domains and the bound address guard), built once per
        tool call (``memo``: ``capture_mail.call_memo``); None when it cannot be built
        (every message is then withheld)."""
        from integrations.capture_mail import call_memo
        from .people_graph import PeopleDirectory
        if memo is None:
            memo = call_memo()
        key = ("people_directory", str(getattr(store, "path", id(store))), id(self._people()))
        if memo is not None and key in memo:
            return memo[key]
        try:
            directory = PeopleDirectory.from_store(self.runtime, store)
        except Exception:  # noqa: BLE001 - no directory: every participant undecided
            directory = None
        if memo is not None:
            memo[key] = directory
        return directory

    def _mailbox_identities(self, store: Any, is_object_id: Callable[[str], bool],
                            memo: dict | None) -> list[tuple[set[str], set[str]]]:
        """(identities, owner object ids) of every captured mailbox, read once per call
        when ``memo`` is given."""
        key = ("mailbox_identities", str(getattr(store, "path", id(store))))
        if memo is not None and key in memo:
            return memo[key]
        out = []
        for mailbox, text in store.db.execute("SELECT mailbox_id, identities FROM mailboxes"):
            identities = {str(i).strip().lower() for i in [mailbox, *json.loads(text)]
                          if isinstance(i, str) and i.strip()}
            out.append((identities, {i for i in identities if is_object_id(i)}))
        if memo is not None:
            memo[key] = out
        return out

    def _mailbox_served(self, handle: str, gated: Actor, audience: Any) -> bool:
        """Whether this host's mail capture serves this reader the mailbox ``handle``
        names (True when the host holds no mail capture: nothing is withheld by it)."""
        from integrations.capture_mail import store_exists
        from integrations.live_source_guard import parse_handle
        if self.mail_capture_dir is None or not store_exists(self.mail_capture_dir):
            return True
        try:
            (mailbox, _message), _version, _extra = parse_handle(handle, "graph-mail", 2)
        except ValueError:
            return False
        with self._mail_store() as store:
            return self._visible_mailbox(store, mailbox.lower(), gated, audience) is not None

    def _mail_capture_gap(self, handle: str, gated: Actor, audience: Any) -> dict[str, Any]:
        """ING-06: a cited message this host holds no capture of names the source that
        would hold it (``mail:<mailbox>``) and what the capture holds of that mailbox
        for this reader; a mailbox withheld from the reader reads as not captured."""
        from integrations.capture_mail import store_exists
        from integrations.live_source_guard import parse_handle
        if self.mail_capture_dir is None or not store_exists(self.mail_capture_dir):
            return _gap("not_ingested", "source_not_configured", "graph_mail",
                        "no live mail reader and no mail capture on this host")
        try:
            (mailbox, _message), _version, _extra = parse_handle(handle, "graph-mail", 2)
        except ValueError:
            return _gap("unknown", "citation_handle_invalid", "graph_mail")
        with self._mail_store() as store:
            coverage = (store.mailbox_coverage(mailbox, gated, audience)
                        if self._visible_mailbox(store, mailbox.lower(), gated, audience)
                        else {"source": f"mail:{mailbox.lower()}", "status": "not_captured",
                              "reasons": []})
        searched = {"sources": ["graph_mail"], "scopes": [coverage["source"]]}
        if coverage["status"] == "not_captured":
            return _gap("not_ingested", "mailbox_not_captured", coverage["source"],
                        "this mailbox would hold the message; this reader holds no capture "
                        "of it (excluded from the capture scope, not reached yet, not "
                        "openable, or not granted to this reader)", searched)
        if coverage["status"] == "no_mailbox":
            return _gap("inaccessible", "no_mailbox", coverage["source"],
                        "Graph reports no Exchange Online mailbox for this person (404 "
                        "MailboxNotEnabledForRESTAPI: unlicensed, inactive, deleted or "
                        "hosted on-premises), so the capture holds none of their mail; "
                        "it is checked again every run", searched)
        if coverage["status"] == "incomplete":
            return _gap("not_ingested", "mailbox_capture_incomplete", coverage["source"],
                        "this mailbox would hold the message; its capture is incomplete ("
                        + ", ".join(coverage["reasons"] or ["no folder captured"]) + ")",
                        searched)
        return _gap("not_ingested", "not_in_captured_folders", coverage["source"],
                    "this mailbox is captured complete for its scope folders and window; the "
                    "message is outside them or gone from the source", searched)

    def mail_capture(self, handle: str, gated: Actor, audience: Any, *, text: bool = False,
                     page_exists: bool = False
                     ) -> tuple[dict[str, Any], str | None] | None:
        """``(captured, current)`` for a ``graph-mail://`` version the mail capture holds
        for the employee-gated reader (the mailbox identities recorded at capture, the
        live audience, the case mail scope and the employee's item ACL decide), else
        None. ``captured``: the row as the case store digests it; ``current``: the
        capture's current version of a superseded message (else None). ``text``: an
        attachment's row carries its text (``content_text``; a cited page's only, and
        None when the attachment has no such page: ``MailCaptureStore.resolve``). A
        version of an excluded person's mailbox is None for every reader, whenever it was
        captured (``people_excluded``); who sent, received or was copied on a message
        decides nothing.
        ``page_exists``: a cited page is told present by its reading's kept page count,
        its text not decoded (``MailCaptureStore.resolve``)."""
        if self.mail_capture_dir is None:
            return None
        from integrations.capture_mail import store_exists
        if not store_exists(self.mail_capture_dir):
            return None
        from ontology.people_directory import parse_person_handle
        with self._mail_store() as store:
            if parse_person_handle(handle) is not None:
                # A person: seen by a reader of any mailbox it corresponds in that this
                # reader is served (``visible_mailboxes``: exclusion, scope, item ACL).
                resolved = store.resolve(handle, gated, audience,
                                         mailboxes=self.visible_mailboxes(store, gated,
                                                                          audience),
                                         people=self._people())
                if resolved is None or resolved["relation"] != "graph-mail.person":
                    return None
                return ({"citation": handle, "relation": resolved["relation"],
                         "recorded_at": resolved["recorded_at"], "row": resolved["row"],
                         "superseded_at": None}, None)
            # the runtime's guard decides the mail an attachment carries (DOC-008)
            resolved = store.resolve(handle, gated, audience, text=text,
                                     people=self._people(),
                                     **({"page_exists": True} if page_exists else {}))
            if resolved is None:
                return None
            found = store.db.execute("SELECT mailbox_id, message_id, record FROM messages "
                                     "WHERE l1_handle=? LIMIT 1",
                                     (resolved.get("message_handle") or handle,)).fetchone()
            if found is None:
                return None
            mailbox, message_id, record = found[0], found[1], json.loads(found[2])
            # The mailbox identities recorded at capture, as the reader may see them.
            if self._visible_mailbox(store, mailbox, gated, audience) is None:
                return None
            current = None
            if resolved.get("superseded_at") and resolved["relation"] == "graph-mail.message":
                latest = store.current_version(mailbox, message_id)
                current = latest.get("l1_handle") if latest else None
        return ({"citation": handle, "relation": resolved["relation"],
                 "recorded_at": resolved["recorded_at"], "row": resolved["row"],
                 "superseded_at": resolved.get("superseded_at")}, current)

    def _read_mail_capture(self, handle: str, gated: Actor, audience: Any, *,
                           content: bool = True) -> dict[str, Any] | None:
        """A captured message or attachment; a cited page of an attachment (or of a
        container member) with that page's captured text as its content, digested as the
        case store digests the page citation (``CaseRuntime.mail_capture``)."""
        from ontology.mentions import cited_page
        base, page = cited_page(handle)
        found = self.mail_capture(handle, gated, audience)
        if found is None:
            return None if page is None else self._mail_page_unread(base, page, gated,
                                                                    audience)
        resolved, current = found
        from .cases import _digest
        record = dict(resolved["row"])
        body = record.pop("body_text", None)
        fields = {f"row.{name}": value for name, value in record.items()}
        digest = _digest({key: resolved[key]
                          for key in ("citation", "relation", "recorded_at", "row")})
        out = self._out("resolved", "ok", lineage="mail", digest=digest, fields=fields,
                        document=True, content_citation=handle, content_field="row.body_text",
                        gaps=[])
        if isinstance(body, str):
            out["content"] = body
        if content and page is None and resolved["relation"] == "graph-mail.message":
            # what travels with the message is part of what it says: its attachments,
            # each read by its own citation (plx.read), the same reader gate deciding
            listed = self._mail_attachments(handle)
            if listed:
                out["attachments"] = listed
        if content and page is None and resolved["relation"] in _MAIL_FILES:
            # An attachment (or a member of one) read whole: its text, as a page read
            # gives one page of it; its text status says why there is none.
            whole = self.mail_capture(handle, gated, audience, text=True)
            row = {} if whole is None else whole[0]["row"]
            text = row.get("content_text")
            out.update(content_field="row.content_text",
                       text_status=str(row.get("text_status") or "text_not_read"))
            if isinstance(text, str):
                out["content"] = text
                skipped = extraction_skipped(row)
                if skipped is not None:
                    out["gaps"].append(skipped_gap(handle, skipped))
        if page is not None and not content:
            # An item gate's question (is the page there, may it be read): the page's
            # existence from its reading's kept page count, the text not decoded; a page
            # not there is answered by the full read below, as before.
            if self.mail_capture(handle, gated, audience, text=True,
                                 page_exists=True) is not None:
                out.update(content_field="row.content_text")
                page = None
        if page is not None:
            paged = self.mail_capture(handle, gated, audience, text=True)
            text = None if paged is None else paged[0]["row"].get("content_text")
            if not isinstance(text, str):
                return self._mail_page_unread(base, page, gated, audience) or self._out(
                    "unresolvable", "page_not_found")
            out.update(content=text, content_field="row.content_text")
        if current and current != handle:
            out.update(status="changed_since", current_citation=current)
        elif resolved.get("superseded_at"):
            out["gaps"].append(_gap("stale", "superseded_in_capture", handle,
                                    "the capture no longer holds this version as current"))
        return out

    def _mail_attachments(self, message_handle: str) -> list[dict[str, Any]]:
        """The attachments of a captured message (every one: files first, inline images
        last): each one's citation, name, type and whether its text
        was read. Only for a message this reader was just allowed to read; reading an
        attachment is a plx.read of its citation, gated again."""
        limit = (getattr(self, "limits", None) or {}).get("max_untrusted_text_chars", 20000)
        try:
            with self._mail_store() as store:
                rows = store.db.execute(
                    "SELECT l1_handle, metadata, text_status FROM attachments "
                    "WHERE message_handle=? AND l1_handle IS NOT NULL",
                    (message_handle,)).fetchall()
        except Exception:  # noqa: BLE001 - the message reads without its list
            return []
        out = []
        for row in rows:
            try:
                meta = json.loads(row["metadata"]) if row["metadata"] else {}
            except ValueError:
                meta = {}
            name = meta.get("name") if isinstance(meta.get("name"), str) else ""
            out.append(((bool(meta.get("is_inline")), name), {
                "citation": row["l1_handle"],
                "name": {"untrusted_text": name[:limit],
                         "origin": {"citation": row["l1_handle"], "field_path": "row.name"}},
                "content_type": str(meta.get("content_type") or ""),
                "text_read": row["text_status"] in _TEXT_READ}))
        out.sort(key=lambda item: item[0])
        return [entry for _key, entry in out]

    def _mail_page_unread(self, base: str, page: int, gated: Actor, audience: Any
                          ) -> dict[str, Any] | None:
        """The answer for page ``page`` of a captured attachment (or member) ``base``
        this reader may read whose captured text holds no such page: ``skipped_by_cap``
        past the page cap, ``page_text_not_read`` when no text of it was read (a scan
        the capture could not OCR) and ``page_spans_unknown`` when its text was read
        without page breaks, all typed unknowns, never a page that does not exist; else
        ``page_not_found``. None when ``base`` is not readable."""
        from ontology.mentions import page_citation
        whole = self.mail_capture(base, gated, audience, text=True)
        if whole is None:
            return None
        if whole[0]["relation"] == "graph-mail.message":
            return self._out("unresolvable", "page_not_found")   # a message has no pages
        row, cited = whole[0]["row"], page_citation(base, page)
        skipped = extraction_skipped(row)
        if skipped is not None and ("first_page" not in skipped
                                    or skipped["first_page"] <= page <= skipped["last_page"]):
            return self._out("unresolvable", "skipped_by_cap",
                             gaps=[skipped_gap(cited, skipped)])
        if row.get("pages_known") is False:
            # its text was read whole with no page breaks (a PDF whose pages could not be
            # counted): which pages exist is unknown, never "not found" (11-25 the cap
            # removal made such a file's text unpaged, and its page citations read as
            # page_not_found: the gate denied a page of a file the reader may read)
            return self._out("unresolvable", "page_spans_unknown", gaps=[_gap(
                "not_ingested", "page_spans_unknown", cited,
                "this attachment's text was read without its page breaks (its page count "
                "could not be read): whether this page exists, and what it says, is "
                "unknown")])
        if not isinstance(row.get("content_text"), str):
            return self._out("unresolvable", "page_text_not_read", gaps=[_gap(
                "not_ingested", "page_text_not_read", cited,
                "no text of this attachment was read (a scan the capture could not OCR "
                "or a file it does not read as text): what the page says, and whether "
                "it exists, is unknown")])
        return self._out("unresolvable", "page_not_found")

    def missing_page(self, handle: str, gated: Actor, audience: Any) -> bool:
        """Whether ``handle`` cites a page of a captured attachment (or member) this
        reader may read that its captured text shows does not exist (``plx.read``:
        ``page_not_found``); False for a page it holds, for a page whose existence the
        capture cannot tell (past the page cap, no text read) and for anything else."""
        from ontology.mentions import cited_page
        base, page = cited_page(handle)
        if page is None or self.mail_capture(handle, gated, audience, text=True) is not None:
            return False
        unread = self._mail_page_unread(base, page, gated, audience)
        return unread is not None and unread["reason"] == "page_not_found"

    def _read_live(self, handle: str, actor: Actor, scheme: str) -> dict[str, Any]:
        from integrations.capture_store import is_capture_handle
        from integrations.live_source_guard import parse_handle
        live = self._live()
        audience = getattr(live, "audience", None)
        if live is None or audience is None:
            return self._out("unresolvable", "source_not_configured",
                             gaps=[_gap("not_ingested", "source_not_configured",
                                        scheme, "this host has no reader for this source")])
        gated = self._gated(actor)
        prefix = {"graph-mail": "mail:", "bc": "bc:", "sharepoint-list": "sharepoint:list:"
                  }.get(scheme)
        if scheme == "sharepoint":
            try:
                (drive, _item), _version, _extra = parse_handle(handle, "sharepoint", 2)
            except ValueError:
                return self._out("unresolvable", "citation_handle_invalid")
            prefix = f"sharepoint:{drive}:"
        if gated is None or not audience.may_read_any(gated, prefix):
            return self._out("withheld", "source_scope_not_granted")
        if scheme == "sharepoint-list" or scheme == "bc" and is_capture_handle(handle):
            return self._read_capture(handle, actor)
        result = self.runtime.read_live(handle, actor)
        if not result.get("ok"):
            if result.get("error") == "source_not_configured":
                return self._out("unresolvable", "source_not_configured",
                                 gaps=[_gap("not_ingested", "source_not_configured", scheme,
                                            "this host has no reader for this source")])
            return self._out("unresolvable", "live_citation_unresolvable")
        gaps: list[dict[str, Any]] = []
        read_handle = handle
        if result.get("changed_since"):
            # The GET-only live readers return only the source's current version; the
            # cited one cannot be read back. The current version is returned under its
            # own citation (values' origin and digest), never labelled with the old one.
            current = result.get("current_citation")
            if not isinstance(current, str) or not current:
                return self._out("unresolvable", "live_citation_changed")
            result = self.runtime.read_live(current, actor)
            if not result.get("ok") or result.get("changed_since"):
                return self._out("unresolvable", "live_citation_changed")
            read_handle = current
            gaps.append(_gap("stale", "cited_version_not_retained", handle,
                             "the source keeps only its current version; the values shown "
                             "were read now at current_citation, not at the cited version"))
        record = dict(result.get("record") or {})
        record.pop("source_acl_status", None)
        fields = {f"row.{name}": value for name, value in record.items()
                  if _FIELD.match(str(name))}
        digest = self._current_digest(read_handle, actor)
        if digest is None:
            return self._out("unresolvable", "live_citation_unresolvable")
        out = self._out("resolved", "ok", fields=fields, document=scheme != "bc",
                        digest=digest, values_citation=read_handle,
                        content_citation=read_handle, gaps=gaps)
        if read_handle != handle:
            out.update(status="changed_since", current_citation=read_handle)
        if scheme == "graph-mail":
            out["lineage"] = "mail"
            out["content_field"] = "row.body_text"
            if "#attachment=" not in read_handle:
                snapshot = self._live_body(read_handle, actor)
                if snapshot is not None:
                    # One read: the body shown and its pin are of the same snapshot.
                    out["content"], out["content_pin"] = snapshot
            else:
                out["text_status"] = LIVE_METADATA_ONLY
        elif scheme == "sharepoint":
            # A live read is the file's metadata: its bytes are read from the capture.
            out.update(lineage="sharepoint", text_status=LIVE_METADATA_ONLY)
        else:
            out["lineage"] = self._bc_lineage(read_handle)
            if out["lineage"] is None:
                return self._out("unresolvable", "bc_company_unknown",
                                 gaps=[_gap("unknown", "bc_company_unknown", handle,
                                            "the record's BC company maps to no book")])
        return out

    def _read_capture(self, handle: str, actor: Actor) -> dict[str, Any]:
        """A BC, SharePoint list item, Mission Control or Teams message capture handle
        through ``CaseRuntime
        .resolve_citation`` (one read: the values shown and the digest are of the same view;
        a list item also passes its own captured permissions there). A list item's column
        values are its ``row.fields.<column>`` fields."""
        from .case_runtime import LiveSourceNotConfigured
        from .cases import _digest
        try:
            view = self.runtime.resolve_citation(handle, actor)
        except LiveSourceNotConfigured:
            return self._out("unresolvable", "source_not_configured",
                             gaps=[_gap("not_ingested", "source_not_configured", _scheme(handle),
                                        "this host has no reader for this source")])
        except Exception:  # noqa: BLE001 - hidden, absent and uncaptured read alike
            return self._out("unresolvable", "capture_citation_unresolvable")
        fields = {f"row.{name}": value for name, value in view["row"].items()
                  if _FIELD.match(str(name))}
        columns = fields.pop("row.fields", None) if handle.startswith("sharepoint-list://") \
            else None
        if isinstance(columns, Mapping):
            fields.update({f"row.fields.{name}": value for name, value in columns.items()
                           if _FIELD.match(str(name))})
        out = self._out("resolved", "ok", lineage=view["lineage"], digest=_digest(view),
                        fields=fields, document=False, content_citation=handle, gaps=[])
        if view["changed_since"]:
            if view.get("current_citation"):
                out.update(status="changed_since", current_citation=view["current_citation"])
            else:
                out["gaps"].append(_gap("stale", "superseded_without_current", handle,
                                        "a later capture replaced this revision and no "
                                        "current one is held; the cited revision is shown"))
        return out

    def _current_digest(self, handle: str, actor: Actor) -> str | None:
        """The case-store digest of a live citation that is still current. A version
        that changed between the record read and this one has no digest (its view is
        a changed-since marker, not the values just read)."""
        from .cases import _digest
        try:
            view = self.runtime.resolve_citation(handle, actor)
        except Exception:  # noqa: BLE001 - no stable view: no digest
            return None
        return _digest(view) if view.get("status") == "current" else None

    def _live_body(self, handle: str, actor: Actor) -> tuple[str, str] | None:
        """The message body and its body-pinned citation, from one read."""
        from integrations.live_source_guard import parse_handle
        try:
            (mailbox, message), _version, _extra = parse_handle(handle, "graph-mail", 2)
            message_read = self.runtime.mail_message(actor, mailbox, message)
        except Exception:  # noqa: BLE001 - body unavailable: metadata only
            return None
        if message_read.get("metadata_citation") != handle.split("#", 1)[0]:
            return None  # another version than the one cited: never shown as it
        body, pinned = message_read.get("body_text"), message_read.get("citation")
        if not isinstance(body, str) or not isinstance(pinned, str):
            return None
        return body, pinned

    def _bc_lineage(self, handle: str) -> str | None:
        if self.store_lineage is not None:
            found = self.store_lineage(handle)
            if found:
                return found
        from integrations.live_source_guard import parse_handle
        try:
            (environment, company, _set, _record), _etag, _extra = parse_handle(handle,
                                                                                "bc", 4)
        except ValueError:
            return None
        company = company.lower()
        books = self._bc_books
        if books is None:
            try:
                from integrations.bc_read import load_company_books
                books = {str(k).lower(): v for k, v in
                         load_company_books().get(environment.lower(), {}).items()}
            except Exception:  # noqa: BLE001 - no books: no lineage
                books = {}
        book = books.get(company)
        return f"bc_{book}" if isinstance(book, str) and book else None

    # ---- originals (plx.documents) --------------------------------------------

    def originals(self, actor: Actor, limit: int | None) -> list[dict[str, Any]]:
        try:
            return list(self.runtime.originals.list_visible(actor, limit=limit))
        except Exception:  # noqa: BLE001 - the store refused this reader: nothing listed
            return []

    def original_text(self, handle: str, actor: Actor) -> dict[str, Any] | None:
        try:
            return self.runtime.originals.text_document(handle, actor)
        except Exception:  # noqa: BLE001 - unreadable for this reader now
            return None

    def original_search_text(self, handle: str, actor: Actor) -> dict[str, Any] | None:
        try:
            return self.runtime.originals.text_document(handle, actor, rehash=False)
        except Exception:  # noqa: BLE001 - unreadable for this reader now
            return None

    def derived_dir(self) -> Path | None:
        state = getattr(self.runtime, "state_dir", None)
        return None if state is None else Path(state)

    def captured_originals(self, actor: Actor, words: Sequence[str], limit: int
                           ) -> dict[str, Any]:
        captured = getattr(self.runtime, "captured_originals", None)
        if captured is None:
            return super().captured_originals(actor, words, limit)
        try:
            found = captured.search(actor, limit, words=list(words))
        except Exception:  # noqa: BLE001 - the store refused this reader: nothing listed
            return {"found": [], "cut": False, "withheld": None, "refused": True}
        return {**found, "refused": False}

    def field_text(self, handle: str, field_path: str, actor: Actor) -> str | None:
        """One text field of a captured mail record (``row.<field>``) for the reader."""
        if _scheme(handle) != "graph-mail" or not field_path.startswith("row."):
            return None
        read = self.read(handle, actor)
        if read.get("status") not in ("resolved", "changed_since"):
            return None
        if field_path == read.get("content_field"):
            return read.get("content") if isinstance(read.get("content"), str) else None
        value = (read.get("fields") or {}).get(field_path)
        return value if isinstance(value, str) else None


# --------------------------------------------------------------------------- tools

class EvidenceTools:
    """``plx.identity``, ``plx.documents`` and ``plx.read`` over one projection store.

    ``base``: the host's L8 ``OntologyTools`` (store, policy, item gate, schema,
    grammar, contracts, clock); ``traverse``: its L9 ``TraverseTools`` (built when not
    given), whose from-T visibility rules this module applies; ``reader``: a
    ``CitationReader`` for ``plx.read`` and operator originals (without one,
    ``plx.read`` answers ``unresolvable`` with a ``source_not_configured`` gap)."""

    def __init__(self, base: OntologyTools, *, traverse: tt.TraverseTools | None = None,
                 reader: CitationReader | None = None) -> None:
        self.base = base
        self.traverse = traverse if traverse is not None else tt.TraverseTools(base)
        self.reader = reader
        self.store = base.store
        self.contracts = base.contracts
        self.limits = self.contracts["limits"]

    @property
    def schema(self):  # noqa: ANN201 - L8 SchemaView or None
        return self.base.schema

    # ------------------------------------------------------------------ entry

    def call(self, name: str, arguments: Any, actor: Actor) -> dict[str, Any]:
        """Run one tool for ``actor``; the result always satisfies the contract."""
        if name not in TOOL_NAMES:
            raise KeyError(name)
        contract = self.contracts["tools"][name]
        if not isinstance(arguments, dict):
            return self._checked(name, _error("invalid_input", "arguments must be an object"))
        problems = validate(arguments, contract["input"], root=self.contracts, limit=3)
        if problems:
            return self._checked(name, _error("invalid_input", "; ".join(problems)))
        if name == "plx.read" and set(arguments) & set(PAGING_ARGUMENTS):
            # Paging is the case host's (operating/case_tools_host.PagedRead): never
            # silently ignored here.
            return self._checked(name, _error(
                "paging_not_served", "text_offset, column_offset, line and find are served by "
                "the case host's plx.read", "read without them, or through the case host"))
        try:
            if name == "plx.read":
                result = self._read(arguments, actor)
            else:
                handler = {"plx.identity": self._identity,
                           "plx.documents": self._documents}[name]
                result = handler(arguments, actor)
        except ToolError as exc:
            result = _error(exc.code, exc.message, exc.hint)
            try:
                result["meta"] = self.base._meta(self.base._store_meta(), self.base.clock(), ())
            except ToolError:
                pass
        except sqlite3.Error as exc:
            result = _error("store_unavailable",
                            f"the projection store could not be read ({type(exc).__name__})",
                            "rebuild or reopen the projection store")
        return self._checked(name, result)

    def _checked(self, name: str, result: dict[str, Any]) -> dict[str, Any]:
        problems = validate(result, self.contracts["tools"][name]["output"],
                            root=self.contracts, limit=5)
        if problems:
            return _error("contract_violation", ("output failed the contract: "
                                                 + "; ".join(problems)))
        if ot._envelope_bytes(result) > self.limits["max_result_bytes"]:
            return _error("result_too_large", "the answer does not fit one response",
                          "narrow the request (fewer objects, a smaller limit or max_chars)")
        return result

    def _with_gate(self, actor: Actor, body: Callable[[str], Any]) -> Any:
        """Run ``body(gate)`` holding the store lock with this call's SQL item gate."""
        gate = "plx_ev_gate_" + secrets.token_hex(8)
        with self.store.lock:
            self.store.conn.create_function(gate, 1, self.traverse._gate_function(actor),
                                            deterministic=True)
            try:
                return body(gate)
            finally:
                self.store.conn.create_function(gate, 1, None)

    def _visible_or_raise(self, scope: Any, object_id: str, actor: Actor) -> None:
        if not self.traverse._visible_ids(scope, [object_id]):
            if self.base.sets.live_id(object_id, actor):
                raise ToolError("not_in_projection",
                                "the object came from a live lookup, not the projection store",
                                LIVE_LOOKUP_HINT)
            raise ToolError("object_not_found", "no such object is visible to this reader",
                            "resolve the identifier with plx.find first")

    def _type_spec(self, object_type: str) -> Mapping[str, Any]:
        return ((self.schema.object_types.get(object_type) if self.schema else None) or {})

    def _identity_link_types(self) -> list[str]:
        return sorted(self.schema.identity_link_types()) if self.schema else []

    def _visible_links(self, scope: Any, object_ids: Sequence[str], extra: str = "",
                       params: Mapping[str, Any] | None = None,
                       cap: int = LINK_SCAN_CAP, *,
                       from_only: bool = False, to_only: bool = False) -> list[sqlite3.Row]:
        """Links touching ``object_ids`` the reader may see at T (live, markings held,
        every evidence handle passes the item gate, both ends visible)."""
        gate = scope.gate
        if from_only and not to_only:
            end_pred = "l.from_object IN (SELECT value FROM json_each(:ids))"
        elif to_only and not from_only:
            end_pred = "l.to_object IN (SELECT value FROM json_each(:ids))"
        else:
            end_pred = ("(l.from_object IN (SELECT value FROM json_each(:ids)) "
                        "OR l.to_object IN (SELECT value FROM json_each(:ids)))")
        # the links first, by id, then their ends and gates (``TraverseTools._link_pages``:
        # joined in one statement, a large reach was hash-joined to every object and spilled)
        rows = self.traverse._link_pages(
            scope,
            f"""{end_pred}
                AND {tt._live('l')} AND l.markings IN (SELECT value FROM json_each(:marks))
                {extra}""",
            # the links by id first, materialized (joined to their ends in one plan the planner
            # re-read and gated each link once per end: 4x on a batch's documents)
            f"""WITH page_links AS MATERIALIZED (
                    SELECT l.* FROM links l WHERE l.link_id IN (SELECT value FROM json_each(:link_ids))
                    AND l.link_type IN (SELECT value FROM json_each(:link_types))
                    AND {tt._live('l')} AND l.markings IN (SELECT value FROM json_each(:marks))
                    AND NOT EXISTS (SELECT 1 FROM json_each(l.evidence_handles) h WHERE NOT {gate}(h.value))
                    {extra})
                SELECT l.*, fo.object_type AS from_type, xo.object_type AS to_type,
                       fo.audience_key AS from_audience, xo.audience_key AS to_audience
                FROM page_links l JOIN objects fo ON fo.object_id = l.from_object
                JOIN objects xo ON xo.object_id = l.to_object
                WHERE fo.object_id IN (SELECT value FROM json_each(:from_ids))
                AND xo.object_id IN (SELECT value FROM json_each(:to_ids))
                AND {tt._visible_object('fo', gate)} AND {tt._visible_object('xo', gate)}
                ORDER BY l.link_id""",
            {"ids": json.dumps(sorted(set(object_ids))), **dict(params or {})},
            cap, pages=None) or []
        ends = {r["from_object"] for r in rows} | {r["to_object"] for r in rows}
        strict = self.traverse._visible_ids(scope, ends)
        return [r for r in rows if r["from_object"] in strict and r["to_object"] in strict]

    def _lineages(self, scope: Any, ids: Iterable[str]) -> dict[str, str]:
        return {oid: row["lineage"] for oid, row in
                self.traverse._versions_at(scope, sorted(set(ids))).items()}

    def _effective_tier(self, row: Mapping[str, Any], lineages: Mapping[str, str]) -> str:
        return tt._effective_tier({"tier": row["tier"],
                                   "from_lineage": lineages.get(row["from_object"]),
                                   "to_lineage": lineages.get(row["to_object"])})

    # ------------------------------------------------------------------ plx.identity

    def _identity(self, arguments: Mapping[str, Any], actor: Actor) -> dict[str, Any]:
        return self._with_gate(actor, lambda gate: self._identity_in(arguments, actor, gate))

    def _identity_in(self, arguments: Mapping[str, Any], actor: Actor, gate: str
                     ) -> dict[str, Any]:
        scope = self.traverse._scope(actor, arguments, gate)
        roots = list(dict.fromkeys(arguments["object_ids"]))
        visible = self.traverse._visible_ids(scope, roots)
        gaps: list[dict[str, Any]] = []
        if not visible:
            if len(roots) == 1:
                self._visible_or_raise(scope, roots[0], actor)
            raise ToolError("object_not_found", "none of these objects is visible to this reader",
                            "resolve the identifiers with plx.find first")
        for root in roots:
            if root not in visible:
                # Absent, outside the audience, marked or not yet captured: one answer.
                gaps.append(_gap("unknown", "object_not_found", root,
                                 "not visible to this reader; nothing is said about it"))
        roots = [r for r in roots if r in visible]
        itypes = self._identity_link_types()
        rows = self._visible_links(
            scope, roots, "AND l.link_type IN (SELECT value FROM json_each(:itypes))",
            {"itypes": json.dumps(itypes)})
        truncated = len(rows) > LINK_SCAN_CAP
        rows = rows[:LINK_SCAN_CAP]  # guard-ok: declared scan bound; the cut is counted and stated in completeness as scan_cap
        lineages = self._lineages(scope, [r["from_object"] for r in rows]
                                  + [r["to_object"] for r in rows] + roots)
        l8_scope = self.traverse._l8_scope(scope)
        edges: list[dict[str, Any]] = []
        joined: set[tuple[str, str]] = set()
        sources: set[str | None] = set()
        for row in rows:
            tier = self._effective_tier(row, lineages)
            edge = tt._edge(row, tier)
            if edge is None:
                gaps.append(_gap("unknown", "malformed_link", row["link_id"],
                                 "a stored link could not be shown in the contract shape"))
                continue
            from_anchor = bool(self._type_spec(row["from_type"]).get("anchor"))
            to_anchor = bool(self._type_spec(row["to_type"]).get("anchor"))
            if from_anchor and to_anchor and tier not in _IDENTITY_TIERS:
                edge["why_not"] = (edge["why_not"] + [
                    {"feature": "anchor_never_auto_merged", "agrees": False}])
            edge = self.base._trim_citations(l8_scope, edge, {edge["from"], edge["to"]})
            edges.append(edge)
            joined.add((row["from_object"], row["to_object"]))
            joined.add((row["to_object"], row["from_object"]))
            sources |= {ot._source_of(h) for h in _json_list(row["evidence_handles"])
                        if isinstance(h, str)}
        edges.sort(key=lambda e: (_TIER_RANK[e["tier"]], e["link_id"]))
        if len(edges) > MAX_EDGES:
            edges, truncated = edges[:MAX_EDGES], True  # guard-ok: declared scan bound; the cut is counted and stated in completeness as scan_cap
        # an identity link still live whose end its source no longer holds at T (a
        # soft-deleted Portal card beside its BC customer): labelled, as plx.object labels
        # the record, so the edge is never read as a live copy
        from operating.ontology_tools_identity import removal_gap
        ends = sorted({e for e in (end for edge in edges for end in (edge["from"], edge["to"]))})
        removed = self.store.removals(ends, scope.t) if ends else {}
        gaps.extend(removal_gap(basis, since, oid) for oid, (basis, since)
                    in sorted(removed.items())[:5])  # guard-ok: declared scan bound; the cut is counted and stated in completeness as scan_cap
        if len(removed) > 5:
            gaps.append(_gap("absent_in_source", "missing_from_source",
                             f"{len(removed)} records at an end of these links",
                             f"{len(removed) - 5} more records at an end of these links are no "
                             "longer held by their sources at T (deleted or missing)"))

        near, near_gaps, near_cut = self._near_misses(scope, roots, joined, lineages)
        gaps.extend(near_gaps)
        if near_cut:
            truncated = True
        if not arguments.get("include_near_misses"):
            near = []
        for row in self.traverse._versions_at(scope, roots).values():
            sources.add(ot._source_of(row["l1_handle"], row["lineage"]))
        meta, fresh_gaps = self.traverse._meta(scope, sources)
        gaps.extend(fresh_gaps)
        result: dict[str, Any] = {
            "edges": edges, "near_misses": near[:MAX_NEAR_MISSES],  # guard-ok: declared scan bound; the cut is counted and stated in completeness as scan_cap
            "gaps": gaps if len(gaps) <= MAX_GAPS else gaps[:MAX_GAPS - 1] + [
                _gap("unknown", "further_gaps_not_listed", "gaps",
                     f"{len(gaps) - MAX_GAPS + 1} further gap(s) arose on this page; "
                     f"the first {MAX_GAPS - 1} are listed")],
            "completeness": _completeness(len(edges), None if truncated else len(edges),
                                          truncated, "result_cap" if truncated else None,
                                          None),
            "meta": meta}
        return self._fit(result, "edges")

    def _root_identifiers(self, scope: Any, roots: Sequence[str]) -> list[sqlite3.Row]:
        return self.store.conn.execute(
            f"""SELECT i.*, o.object_type, v.digest FROM identifiers i
                JOIN objects o ON o.object_id = i.object_id
                JOIN object_versions v ON v.object_id = i.object_id
                     AND v.l1_handle = i.l1_handle
                WHERE i.object_id IN (SELECT value FROM json_each(:ids)) AND {tt._live('i')}
                AND i.markings IN (SELECT value FROM json_each(:marks))
                AND {scope.gate}(i.l1_handle)
                ORDER BY i.object_id, i.identifier_kind, i.normalized, i.l1_handle,
                         i.field_path""",
            scope.params(ids=json.dumps(sorted(roots)))).fetchall()

    def _search_keys(self, kind: str, normalized: str, raw: str) -> list[tuple[str, str]]:
        """(kind, normalized) pairs one identifier is searched under: its own kind, its
        alias kinds and the kinds it is an alias of, each normalized by its own
        normalizer from the raw text (as ``ontology/mentions.py`` and plx.find do)."""
        if self.base.grammar is None:
            return [(kind, normalized)]
        return identifiers.search_keys(kind, normalized, raw, self.base.grammar)

    def _identity_key(self, object_type: str, kind: str) -> Mapping[str, Any] | None:
        for key in self._type_spec(object_type).get("identity_keys", ()) or ():
            if key.get("identifier_kind") == kind:
                return key
        return None

    def _near_misses(self, scope: Any, roots: Sequence[str], joined: set[tuple[str, str]],
                     lineages: MutableMapping[str, str]
                     ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
        """Records sharing a key with a root that no identity link joins to it, with
        the features that keep them apart. Computed for every call (the ambiguity gap
        needs it); shown when the caller asks.

        Records of one type sharing a copy identity (a kind whose grammar declares
        ``copies``: one message in several mailboxes, one file stored twice) whose content
        fields this reader may read agree (the carrier's ``copy_content`` as stored
        properties; a digest is content itself) are one copy group: a ``copies`` gap, not
        ``ambiguous_identity``. A field unread or different keeps the pair ambiguous (a
        forged Message-ID is no copy). Each copy stays its own record; none is chosen."""
        gate = scope.gate
        found: dict[tuple[str, str], dict[str, Any]] = {}
        cut = False
        for ident in self._root_identifiers(scope, roots):
            root = ident["object_id"]
            for kind, value in self._search_keys(ident["identifier_kind"], ident["normalized"],
                                                 ident["raw"]):
                rows = self.store.conn.execute(
                    f"""SELECT i.*, o.object_type, v.digest FROM identifiers i
                        JOIN objects o ON o.object_id = i.object_id
                        JOIN object_versions v ON v.object_id = i.object_id
                             AND v.l1_handle = i.l1_handle
                        WHERE i.identifier_kind = :kind AND i.normalized = :value
                        AND i.object_id <> :root AND {tt._live('i')}
                        AND i.markings IN (SELECT value FROM json_each(:marks))
                        AND {gate}(i.l1_handle) AND {tt._visible_object('o', gate)}
                        ORDER BY i.object_id, i.l1_handle, i.field_path LIMIT :cap""",
                    scope.params(kind=kind, value=value, root=root,
                                 cap=CANDIDATE_CAP + 1)).fetchall()
                if len(rows) > CANDIDATE_CAP:
                    rows, cut = rows[:CANDIDATE_CAP], True  # guard-ok: declared scan bound; the cut is counted and stated in completeness as scan_cap
                for row in rows:
                    other = row["object_id"]
                    if (root, other) in joined:
                        continue  # an identity link joins them: an edge, not a near miss
                    entry = found.setdefault((root, other), {"root_ident": ident, "rows": []})
                    entry["rows"].append(row)
        candidates = sorted({other for _, other in found})
        strict = self.traverse._visible_ids(scope, candidates)
        idents = {(r["object_id"], r["l1_handle"], r["field_path"]): r
                  for entry in found.values() for r in (entry["root_ident"], *entry["rows"])}
        scopes = ontology_tools_identity.identity_scopes(
            self.store, self.base.grammar, self.base._binding_relations, scope.held,
            [(r["object_id"], r["l1_handle"], r["field_path"], r["identifier_kind"], r["raw"])
             for r in idents.values()])
        lineages.update(self._lineages(scope, [c for c in candidates if c not in lineages]))
        refs = {ref["object_id"]: ref for ref in self.traverse._object_refs(
            scope, sorted(strict))}
        out: list[dict[str, Any]] = []
        same_type: dict[str, set[str]] = {}
        copy_kinds = {kind for kind in identifiers.kinds()
                      if identifiers.kind_spec(kind).get("copies")}
        copy_pairs: dict[tuple[str, str], str] = {}
        for (root, other), entry in sorted(found.items()):
            if other not in strict or other not in refs:
                continue
            ident, rows = entry["root_ident"], entry["rows"]
            root_type = ident["object_type"]
            row = sorted(rows, key=lambda r: (r["identifier_kind"] != ident["identifier_kind"],
                                              r["role"] != "primary", r["l1_handle"]))[0]
            citations = [c for c in (_cite(ident), _cite(row)) if c is not None]
            # Only the links this reader may see were looked for: a link hidden from it is
            # not said to be absent (and not revealed), so the feature is unknown.
            failed: list[dict[str, Any]] = [{"feature": "identity_link", "agrees": None}]
            if citations:
                failed[0]["citations"] = citations
            key = self._identity_key(root_type, ident["identifier_kind"])
            # A key unique only within its binding (an FM id, per FM table) names no
            # record of another binding.
            scoped = (key is not None and key.get("scope") == "within_binding"
                      and root.split(":", 2)[1] != other.split(":", 2)[1])
            apart = _scope_apart(scopes, ident, row)
            if row["object_type"] != root_type:
                failed.append({"feature": "object_type", "agrees": False})
            elif (row["identifier_kind"] == ident["identifier_kind"] and not scoped
                  and (apart is None or apart["agrees"] is not False)):
                # Same type, same key kind and value, no link: an ambiguous identity,
                # unless the kind names copies (checked below on their content).
                same_type.setdefault(root, set()).add(other)
                if ident["identifier_kind"] in copy_kinds:
                    copy_pairs.setdefault((root, other), ident["identifier_kind"])
            if row["identifier_kind"] != ident["identifier_kind"]:
                failed.append({"feature": "identifier_kind", "agrees": False})
            if "alias" in (row["role"], ident["role"]):
                failed.append({"feature": "primary_key", "agrees": False})
            if scoped:
                failed.append({"feature": "key_scope_within_binding", "agrees": False})
            if apart is not None:
                failed.append(apart)
            if key is None:
                failed.append({"feature": "declared_identity_key", "agrees": False})
            elif not key.get("unique"):
                failed.append({"feature": "key_unique", "agrees": False})
            if (row["object_type"] == root_type
                    and self._type_spec(root_type).get("anchor")):
                failed.append({"feature": "anchor_never_auto_merged", "agrees": False})
            if {lineages.get(root), lineages.get(other)} & NEVER_AUTHORITY:
                failed.append({"feature": "lineage_authority", "agrees": False})
            out.append({"object": refs[other], "failed": failed[:16], "_root": root})  # guard-ok: declared scan bound; the cut is counted and stated in completeness as scan_cap
        content: dict[str, dict[str, Any]] = {}
        if copy_pairs:
            for value in self.store.readable_values(
                    self.traverse._l8_scope(scope),
                    sorted({oid for pair in copy_pairs for oid in pair})):
                if self.base._item_allowed(scope.actor, value["l1_handle"]):
                    content.setdefault(value["object_id"], {}).setdefault(
                        value["property"], value["value"])
        copies: dict[str, set[str]] = {}
        for (root, other), kind in copy_pairs.items():
            fields = {name for carrier in identifiers.carriers(kind)
                      for name in carrier.get("copy_content") or ()}
            names = [prop["name"] for prop in self._type_spec(
                root.split(":", 1)[0]).get("properties", ())
                if any(source.get("path") in fields for source in prop.get("sources", ()))]
            if fields and not names:
                continue   # nothing to compare the sender-written key with
            mine, theirs = content.get(root, {}), content.get(other, {})
            if all(mine.get(name) is not None and mine.get(name) == theirs.get(name)
                   for name in names):
                copies.setdefault(root, set()).add(other)
                same_type[root].discard(other)
        gaps = []
        for root in sorted(copies):
            gaps.append(_gap("unknown", "copies", root,
                             f"{len(copies[root]) + 1} records of this type visible to this "
                             "reader are copies of one message or file (one copy group: the "
                             "same copy identity and content); each stays its own record "
                             "with its own citation and permission, none is chosen, and "
                             "evidence they carry counts once"))
        for root in sorted(r for r in same_type if same_type[r]):
            count = len(same_type[root])
            gaps.append(_gap("unknown", "ambiguous_identity", root,
                             f"{count + 1} records of this type visible to this reader share "
                             "one identifier (same kind and value) and no identity link "
                             "visible to this reader joins them; they stay "
                             "separate records and none is chosen"))
        out.sort(key=lambda n: (n["_root"], len(n["failed"]), n["object"]["object_id"]))
        if len(out) > MAX_NEAR_MISSES:
            cut = True
        return [{k: v for k, v in n.items() if k != "_root"} for n in out], gaps, cut

    def _fit(self, result: dict[str, Any], list_key: str,
             cursor_after: Callable[[int], str] | None = None) -> dict[str, Any]:
        """Shrink the main list until the answer fits one response (marked truncated).
        A paged list (``cursor_after``) keeps at least one item and its next cursor
        resumes right after the items actually returned, so nothing shrunk away is
        skipped. Kept documents still too large for one response keep fewer of their
        mentions (``MENTION_TRIM`` each, then none: ``kept_mentions``), said by one
        ``mentions_trimmed`` gap: the page is never refused for its mentions (their
        summary stays, and ``mention_offset`` pages them). What does not fit even so is
        refused by ``_checked``."""
        limit = self.limits["max_result_bytes"]
        if ot._envelope_bytes(result) <= limit:
            return result
        items = list(result[list_key])
        floor = 1 if cursor_after is not None else 0
        while len(items) > floor and ot._envelope_bytes(result) > limit:
            items = items[:max(len(items) // 2, floor)]
            result[list_key] = items
            previous = result["completeness"]
            result["completeness"] = _completeness(
                len(items), previous.get("total"), True, "result_size",
                cursor_after(len(items)) if cursor_after is not None
                else previous.get("next_cursor"))
        for keep in self.MENTION_TRIM:
            if ot._envelope_bytes(result) <= limit:
                break
            cut = [i for i, item in enumerate(items)
                   if isinstance(item, dict) and len(item.get("mentions") or []) > keep]
            if not cut:
                continue
            items = [kept_mentions(item, keep) if i in cut else item
                     for i, item in enumerate(items)]
            gaps = [g for g in result.get("gaps") or [] if g.get("reason") != "mentions_trimmed"]
            note = _gap("unknown", "mentions_trimmed", "plx.documents",
                        f"the listed documents' mentions were cut to {keep} each to fit one "
                        "response; each document's mention_summary counts them all and "
                        "its next_mention_offset, given as mention_offset, shows the rest")
            result = dict(result, **{list_key: items}, gaps=gaps[:MAX_GAPS - 1] + [note])
        return result

    MENTION_TRIM = (5, 0)

    # ------------------------------------------------------------------ plx.documents

    def _documents(self, arguments: Mapping[str, Any], actor: Actor) -> dict[str, Any]:
        from operating.search import plug
        with plug.call_state() as search_state:
            query = arguments.get("query")
            if isinstance(query, str) and plug.enabled() and "as_known_at" not in arguments:
                # Hybrid retrieval runs before the store lock (``_with_gate``) is taken;
                # its objects are gated under it with every other id. Pass source-scoped
                # kinds so e.g. sources=['sharepoint'] retrieves only in-scope candidates.
                sources = list(arguments.get("sources") or DEFAULT_DOCUMENT_SOURCES)
                if arguments.get("participant") is not None:
                    sources = ["graph_mail"]
                families = sorted(_FAMILY_OF_SOURCE[s] for s in sources if s in _FAMILY_OF_SOURCE)
                store_families = [f for f in families if f != "original"]
                # operator originals alone read no ranking (``_query_documents`` returns
                # first): one started anyway ranked every kind for nothing, beside the
                # mail and Teams leg's own ranking (a full reader's every plx.search)
                if store_families:
                    plug.prefetch(self.traverse.policy, actor, self.base._item_allowed, query,
                                  kinds=_hybrid_kinds(store_families))
            return self._documents_paged(arguments, actor, search_state)

    def _documents_paged(self, arguments: Mapping[str, Any], actor: Actor,
                         search_state: Mapping[str, Any]) -> dict[str, Any]:
        from operating.search import plug
        fingerprint = ot._fingerprint(arguments, actor)
        offset, pinned, cursor_mode = 0, None, None
        if arguments.get("cursor"):
            offset, at = ot._read_cursor(arguments["cursor"], fingerprint)
            cursor_mode = ot._cursor_mode(arguments["cursor"])
            pinned = (at, False)
        sources = list(arguments.get("sources") or DEFAULT_DOCUMENT_SOURCES)
        participant = arguments.get("participant")
        tenant: frozenset[str] | None = None
        if participant is not None:
            # Mail alone has senders and recipients.
            if "graph_mail" not in sources:
                raise ToolError("invalid_input", "participant searches mail: sources must "
                                "include graph_mail")
            sources = ["graph_mail"]
            # Our own domains: an object's addresses are widened to their domains
            # outside ours, and mail only addressed to an outside participant counts
            # when one of us sent it (``_participant_documents``).
            if self.reader is not None:
                tenant = self.reader.tenant_domains()
        since = _parse_time(arguments["since"]) if arguments.get("since") else None
        until = (_parse_time(arguments["until"], end_of_day=True)
                 if arguments.get("until") else None)
        if (arguments.get("since") and since is None) or (arguments.get("until")
                                                          and until is None):
            raise ToolError("invalid_input", "since/until is not a valid date or timestamp")
        doc_cache = ontology_tools_policy.snapshot_doc_pages()
        cached_state = None
        if arguments.get("cursor") and doc_cache is not None and pinned is not None:
            want_mode = cursor_mode or "index"
            if (want_mode == "index") == (not plug.enabled()):
                ckey = (id(self), fingerprint, pinned[0], want_mode, tuple(sources))
                cached_state = doc_cache.get(ckey)
        if cached_state is not None:
            documents, gaps, scope_info = (
                cached_state[0], list(cached_state[1]), dict(cached_state[2])
            )
            mode = cursor_mode or "index"
        else:
            with document_phase("store"):
                state = self._with_gate(actor, lambda gate: self._documents_in(
                    arguments, actor, gate, sources, since, until, pinned, tenant))
            documents, gaps, scope_info = state
            mode = search_state["mode"]
            # A page continues only the ranking it was cut from: a change of search mode or
            # order mid-pagination is an error, never an empty "complete" page.
            if arguments.get("cursor"):
                plug.check_cursor_mode(cursor_mode, mode)
            fallback = plug.fallback_gap(f"query:{' '.join(str(arguments.get('query')).split())}")
            if fallback is not None:
                gaps.insert(0, fallback)
            if "original" in sources:
                with document_phase("originals"):
                    originals, original_gaps = self._original_documents(
                        arguments, actor, scope_info, since, until)
                seen = {d["citation"] for d in documents}
                documents.extend(d for d in originals if d["citation"] not in seen)
                gaps.extend(original_gaps)
                if any(g["reason"] == "scan_cap" for g in original_gaps):
                    # an originals scan stopped at its cap: the list is cut on its last page
                    # too, as a stored-document scan cut is (``completeness`` below)
                    scope_info["scan_cut"] = True
            with document_phase("markings"):
                documents = self._search_marked(documents, actor)
            if scope_info["bare"] is not None and scope_info["bare"]["readings"]:
                gaps.insert(0, _reading_gap(arguments["query"], scope_info["bare"]["readings"],
                                             sources))
            if participant is not None:
                # "The last email with them": the date alone orders, newest first.
                documents.sort(key=lambda doc: _document_order(dict(doc, _prior=0.0)))
            else:
                rule = _prioritize(documents, arguments.get("query"))
                if rule is None and documents:
                    gaps.append(_gap("unknown", "ranking_weights_unreadable", "plx.documents",
                                     "the search weights could not be read; the documents are "
                                     "in date order, newest first, without the authority order"))
                documents.sort(key=_document_order)
            if doc_cache is not None and len(documents) > arguments.get("limit", DEFAULT_LIMIT):
                ckey = (id(self), fingerprint, scope_info["at"], mode, tuple(sources))
                doc_cache[ckey] = (documents, list(gaps), dict(scope_info))
        limit = arguments.get("limit", DEFAULT_LIMIT)
        total = len(documents)
        page = [dict(d) for d in documents[offset:offset + limit]]
        more = offset + limit < total
        cursor = (ot._write_cursor(offset + limit, scope_info["at"], fingerprint, mode)
                  if more else None)
        if arguments.get("object_id") and page:
            self._judge_evidence(str(arguments["object_id"]), page)
        stored = [doc for doc in page if "_object" in doc]
        if stored and not ontology_tools_policy.page_mentions_skipped():
            # Bounded: mention spans (some re-read through the citation reader) are
            # resolved for the returned page only, at the same time as the listing.
            with document_phase("mentions"):
                gaps.extend(self._with_gate(actor, lambda gate: self._page_mentions(
                    arguments, actor, gate, stored,
                    (scope_info["at"], scope_info["explicit_at"]))))
        for doc in page:
            for key in ("_order", "_rank", "_object", "_signals", "_prior", "_words",
                        "_ranked_only"):
                doc.pop(key, None)
        page = [summarise_mentions(doc, arguments.get("mention_offset", 0)) for doc in page]
        searched: dict[str, Any] = {"sources": sources[:8], "scopes": scope_info["scopes"][:16]}  # guard-ok: declared scan bound; the cut is counted and stated in completeness as scan_cap
        if arguments.get("since"):
            searched["since"] = arguments["since"]
        if arguments.get("until"):
            searched["until"] = arguments["until"]
        if arguments.get("query"):
            searched["queries"] = [arguments["query"]]
        if participant is not None:
            searched["participants"] = scope_info["participants"]
        early = self._before_first_capture(sources, scope_info) \
            if scope_info["explicit_at"] else []
        gaps.extend(early)
        searched_store = [s for s in sources if s != "original"]
        if not page and offset == 0 and not (
                searched_store and len(early) == len(searched_store)):
            gaps.append(_gap("unknown", "no_match",
                             (f"query:{' '.join(arguments['query'].split())}"
                              if arguments.get("query") else
                              str(arguments.get("object_id") or f"participant:{participant}")),
                             "no visible document matched; documents never prove absence",
                             {k: v for k, v in searched.items() if k != "participants"}))
        partial = scope_info["withheld"] or any(
            g["state"] in ("inaccessible", "not_ingested") for g in gaps)
        completeness = _completeness(len(page), total, more, "page" if more else None, cursor)
        if scope_info["scan_cut"] and not more:
            # A candidate scan stopped at its cap: rows past it were never read, so the
            # list is cut even on its last page (the ``scan_cap`` gap says so too).
            completeness.update(complete=False, truncated=True, reason="scan_cap")
        elif partial and not more:
            completeness.update(complete=False, reason="partial_scope")
        result: dict[str, Any] = {"documents": page, "searched": searched,
                                  "gaps": gaps if len(gaps) <= MAX_GAPS else gaps[:MAX_GAPS - 1] + [
                                      _gap("unknown", "further_gaps_not_listed", "plx.documents",
                                           f"{len(gaps) - MAX_GAPS + 1} further gap(s) arose on this "
                                           f"page; the first {MAX_GAPS - 1} are listed")],
                                  "completeness": completeness,
                                  "meta": scope_info["meta"]}
        if scope_info["withheld"]:
            result["withheld"] = {"properties": None, "objects": None, "reason": "audience"}
        return self._fit(result, "documents", lambda returned: ot._write_cursor(
            offset + returned, scope_info["at"], fingerprint, mode))

    def _judge_evidence(self, root: str, page: Sequence[dict[str, Any]]) -> None:
        """Each listed document's ``evidence`` about ``root`` (``operating.record_evidence``:
        the record's evidence, a possible one, or left out, and why), read on the Postgres
        store in one read-only transaction. A store with no Postgres judges nothing (no
        ``evidence``: a caller shows such a document as unconfirmed); a read that fails says
        so on every document, logged, never as evidence."""
        from operating import record_evidence
        from operating.page_reads import pool_for
        conn = self.store.conn
        dsn = getattr(conn, "dsn", None)
        if getattr(conn, "postgres", False) is not True or not isinstance(dsn, str):
            return
        try:
            # the page pool's own connection: never the store's live one, whose lock every
            # other read of the host waits on
            with pool_for(dsn).connection() as pg:
                with pg.transaction():
                    pg.execute("SET TRANSACTION READ ONLY")
                    pg.execute(f"SET LOCAL statement_timeout = {EVIDENCE_MS}")
                    verdicts = record_evidence.assess(pg, root, page)
        except Exception as exc:  # noqa: BLE001 - said on every document, logged
            import logging
            logging.getLogger(__name__).warning("document evidence for %s not judged: %s",
                                                root, type(exc).__name__)
            verdicts = {}
            why = f"its link to this record could not be checked ({type(exc).__name__})"
            for doc in page:
                doc["evidence"] = {"shown": record_evidence.POSSIBLE, "basis": why,
                                   "tier": None, "system_mail": False}
        for doc in page:
            got = verdicts.get(doc.get("citation"))
            if got is not None:
                doc["evidence"] = got.as_dict()

    def _before_first_capture(self, sources: Sequence[str], info: Mapping[str, Any]
                              ) -> list[dict[str, Any]]:
        """A ``before_first_capture`` gap per searched store source whose first captured
        version was recorded after ``as_known_at``: nothing of it was known that early, so
        a search at that time finds nothing in it (never proof of absence). The first
        capture is a store fact (one scan per store state, the same for every reader)."""
        out = []
        for source in sources:
            family = _FAMILY_OF_SOURCE.get(source)
            scheme = _SCHEME_OF_FAMILY.get(family or "")
            if scheme is None:
                continue

            def read(scheme: str = scheme) -> str | None:
                row = self.store.conn.execute(
                    "SELECT MIN(plx_l9_time(recorded_at)) FROM object_versions "
                    "WHERE l1_handle >= ? AND l1_handle < ?",
                    (f"{scheme}://", f"{scheme}:/0")).fetchone()
                return row[0] if row else None

            with self.store.lock:
                first = self.traverse._store_cached(("first_capture", scheme), read)
            moment = _parse_time(first) if isinstance(first, str) else None
            if moment is None or moment <= info["at"]:
                continue
            out.append(_gap("not_ingested", "before_first_capture", f"source:{source}",
                            f"as_known_at is earlier than this source's first capture "
                            f"({moment.date().isoformat()}); nothing captured from it is "
                            "that old, so it was not known then", {"sources": [source]}))
        return out

    def _documents_in(self, arguments: Mapping[str, Any], actor: Actor, gate: str,
                      sources: Sequence[str], since: dt.datetime | None,
                      until: dt.datetime | None, pinned: Any,
                      tenant: frozenset[str] | None = None
                      ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
        scope = self.traverse._scope(actor, arguments, gate, pinned)
        families = sorted(_FAMILY_OF_SOURCE[s] for s in sources)
        store_families = [f for f in families if f != "original"]
        gaps: list[dict[str, Any]] = []
        withheld = False
        policy = self.traverse.policy
        for family in families:
            if family == "original":
                continue  # operator originals are gated per item, never per family
            if not policy.covers_family(actor, family):
                withheld = True
                lacking = policy.ungranted_units(actor, family)
                gaps.append(_gap("inaccessible", "audience_not_granted",
                                 f"source:{DOCUMENT_FAMILIES[family]}",
                                 "this reader's grants do not cover every unit of this "
                                 "source; units outside them were not searched"
                                 if lacking is None else
                                 f"{lacking} captured unit(s) of this source (a mailbox, a "
                                 "library or a folder) are outside this reader's grants; "
                                 "they were not searched",
                                 {"sources": [DOCUMENT_FAMILIES[family]]}))
        gaps.extend(self._binding_gaps(sources))
        root = arguments.get("object_id")
        candidate: set[str] | None = None
        snippets: dict[str, dict[str, Any]] = {}
        scan_cut = False
        root_keys: list[tuple[str, str]] = []
        if root is not None:
            self._visible_or_raise(scope, root, actor)
            candidate, cut = self._linked_documents(scope, [root], store_families)
            scan_cut |= cut
            root_keys = [(r["identifier_kind"], r["normalized"])
                         for r in self._root_identifiers(scope, [root])]
        query_keys: list[tuple[str, str]] = []
        bare: dict[str, Any] | None = None
        ranks: dict[str, int] = {}
        named: set[str] = set()
        worded: dict[str, float] = {}
        ranked_only: set[str] = set()
        if arguments.get("query"):
            with document_phase("query"):
                by_query, query_keys, bare, cut, relaxed = self._query_documents(
                    scope, arguments["query"], store_families, snippets, ranks, named, worded,
                    ranked_only)
            scan_cut |= cut
            if relaxed:
                gaps.append(_gap(
                    "unknown", "partial_word_match",
                    f"query:{' '.join(arguments['query'].split())}",
                    "no visible document holds every word of the query; the documents "
                    "listed hold every word but one of these, which they were not "
                    f"required to hold: {', '.join(relaxed)}. Read them before relying "
                    "on any of them"))
            candidate = by_query if candidate is None else candidate & by_query
        roles: dict[str, tuple[str, str]] = {}
        participants: list[str] = []
        if arguments.get("participant") is not None:
            if candidate:
                # an attachment the query matched speaks for the message it travels
                # with: that message is the participant's mail the query names
                candidate = candidate | self._carrying_messages(scope, candidate, snippets)
            # a query's candidates narrow the participant's mail first: only the mail
            # both hold is matched, dated and capped (never all of a busy vendor's mail,
            # whose newest cap would cut an older message the query names)
            by_participant, roles, participants, cut = self._participant_documents(
                scope, arguments["participant"], actor, tenant, since, until, gaps,
                within=candidate)
            scan_cut |= cut
            candidate = (by_participant if candidate is None
                         else candidate & by_participant)
        ids = sorted(candidate or ())
        with document_phase("hydrate"):
            visible = self.traverse._visible_ids(scope, ids)
            versions = self.traverse._versions_at(scope, sorted(visible))
            displays = self.traverse._displays(scope, sorted(versions))
            dates = self._document_dates(scope, sorted(versions))
        documents: list[dict[str, Any]] = []
        undated = 0
        for oid in sorted(versions):
            version = versions[oid]
            handle = version["l1_handle"]
            kind = _document_kind(handle)
            if kind is None or _FAMILY_OF_SOURCE.get(ot._source_of(handle) or "") not in families:
                continue
            date = dates.get(oid)
            moment = _parse_time(date) if date else None
            if since or until:
                if moment is None:
                    undated += 1
                    continue
                if (since and moment < since) or (until and moment > until):
                    continue
            # Mentions are added for the returned page only (_page_mentions).
            doc: dict[str, Any] = {"citation": handle, "kind": kind,
                                   "title": displays.get(oid), "date": date,
                                   "snippet": snippets.get(oid), "mentions": [],
                                   "_order": (moment, handle), "_object": oid}
            if oid in ranks:
                doc["_rank"] = ranks[oid]
            if oid in named:
                doc["_signals"] = ["names_record"]
            if worded.get(oid):
                doc["_words"] = worded[oid]
            if oid in ranked_only:
                doc["_ranked_only"] = True
            if oid in roles:
                doc["direction"], doc["matched_by"] = roles[oid]
            markings = sorted(set(_json_list(version["markings"])))
            if markings:
                doc["markings"] = markings
            documents.append(doc)
        self._mail_signals(scope, documents)
        if undated:
            gaps.append(_gap("unknown", "undated_excluded", "documents",
                             f"{undated} matching document(s) carry no date and were left "
                             "out of the since/until window"))
        if scan_cut:
            gaps.append(_gap("unknown", "scan_cap", "documents",
                             "the candidate scan reached its cap; narrow the query"))
        meta, fresh_gaps = self.traverse._meta(scope, sources)
        gaps.extend(fresh_gaps)
        scopes = [f"projection:{DOCUMENT_FAMILIES[f]}" for f in families if f != "original"]
        if "original" in families:
            scopes.append("originals_store")
        info = {"at": scope.at, "explicit_at": scope.explicit_at, "withheld": withheld,
                "meta": meta, "scopes": scopes, "root_keys": root_keys,
                "query_keys": query_keys, "bare": bare, "scan_cut": scan_cut,
                "participants": participants}
        return documents, gaps, info

    def _carrying_messages(self, scope: Any, ids: set[str],
                           snippets: dict[str, dict[str, Any]]) -> set[str]:
        """The messages ``ids``' attachments (and the attachments their archive members
        are in) travel with, over the visible ``attached_to`` and ``in_attachment``
        links, each given its attachment's snippet when it has none (cited to the
        attachment, where the words were found)."""
        out: set[str] = set()
        frontier = {oid for oid in ids if oid.split(":", 1)[0] in CARRIED_TYPES}
        seen, source = set(frontier), {oid: oid for oid in frontier}
        for _ in range(2):   # a member, then its attachment
            if not frontier:
                break
            reached: set[str] = set()
            for row in self._visible_links(scope, sorted(frontier), CARRIED_LINKS):
                near, far = row["from_object"], row["to_object"]
                if near not in frontier:
                    continue
                source.setdefault(far, source[near])
                if far.split(":", 1)[0] in CARRIED_TYPES:
                    if far not in seen:
                        seen.add(far)
                        reached.add(far)
                    continue
                out.add(far)
                if far not in snippets and source[far] in snippets:
                    snippets[far] = snippets[source[far]]
            frontier = reached
        return out

    def _participant_documents(self, scope: Any, participant: str, actor: Actor,
                               tenant: frozenset[str] | None, since: dt.datetime | None,
                               until: dt.datetime | None, gaps: list[dict[str, Any]],
                               within: set[str] | None = None
                               ) -> tuple[set[str], dict[str, tuple[str, str]], list[str],
                                          bool]:
        """The mail whose sender, To or CC is ``participant`` (an address, a domain, or
        an object id: the addresses this reader may see on that record, its firm twins
        and its contacts (``_party_contacts``), and, when our own domains are known
        (``tenant``), their domains outside ours and the shared providers'), as (ids,
        id -> (direction, matched_by), what was searched, cut). ``direction`` is
        ``from_them`` when a participant sent it, else ``to_them``: a message an outside
        participant (one not at our own domains) only received is listed only when one
        of us sent it (``_sent_by_us``; our domains unknown: never, and a
        ``recipient_matches_unchecked`` gap says so), so a third party's mass mailing
        that lists them is not mail with them. Every value read is gated as any other
        (``_visible_value``); the newest ``DOC_SCAN_CAP`` within since/until are kept
        (an older cut is said). ``within``: only these messages are read (the query's
        candidates when the call has one)."""
        text = participant.strip().lower()
        addresses: set[str] = set()
        domains: set[str] = set()
        cut = False
        if ontology_tools_policy._OBJECT_ID.match(participant.strip()):
            root = participant.strip()
            self._visible_or_raise(scope, root, actor)
            twins, cut = self._firm_twins(scope, [root])
            contacts, more = self._party_contacts(scope, [root, *twins])
            cut |= more
            addresses = self._record_addresses(scope, [root, *twins, *contacts])
            if tenant is not None:
                domains = {a.rsplit("@", 1)[1] for a in addresses} - SHARED_MAIL_DOMAINS
                domains = {d for d in domains if not any(_within(d, t) for t in tenant)}
            if not addresses:
                gaps.append(_gap("unknown", "participant_has_no_address", root,
                                 "no e-mail address on this record, its firm twins or its "
                                 "contacts is "
                                 "visible to this reader; pass an address or a domain"))
                return set(), {}, [], cut
        elif _ADDRESS.fullmatch(text):
            addresses = {text}
        elif _DOMAIN.fullmatch(text):
            domains = {_DOMAIN.fullmatch(text)[1]}
        else:
            raise ToolError("invalid_input", "participant must be an e-mail address, a "
                            "domain (@example.com) or an object_id")
        if not ontology_tools_policy._OBJECT_ID.match(participant.strip()) and len(text) > 254:
            raise ToolError("invalid_input", "participant is longer than an e-mail address "
                            "may be (254 characters)")
        # An address longer than any valid one (254 characters) is never searched.
        addresses = {a for a in addresses if len(a) <= 254}
        domains = {d for d in domains if len(d) <= 254}
        needles = sorted(addresses) + sorted(domains - addresses)
        if len(needles) > MAX_PARTICIPANTS:
            gaps.append(_gap("unknown", "participants_cut", participant,
                             f"{len(needles)} addresses and domains; the first "
                             f"{MAX_PARTICIPANTS} were searched"))
            needles = needles[:MAX_PARTICIPANTS]  # guard-ok: stated plainly in the participants_cut gap how many of the addresses were searched
        wanted = set(needles)
        rows, more = self._participant_rows(scope, needles, within)
        cut |= more
        roles: dict[str, tuple[str, str]] = {}
        # Messages an outside participant only received: mail with them only when one of
        # us sent it (a third party's mailing listing them among its recipients is no
        # mail with them), checked on the sender below.
        received_only: set[str] = set()
        received_ours: set[str] = set()
        for row in rows:
            match, internal = None, False
            for found in _ADDRESS.finditer(str(row["value"]).lower()):
                hit = None
                if found[0] in wanted and found[0] in addresses:
                    hit = "address"
                elif any(_within(found[1], d) for d in domains & wanted):
                    hit = "domain"
                if hit is None:
                    continue
                internal |= tenant is not None and any(_within(found[1], t) for t in tenant)
                match = "address" if "address" in (match, hit) else hit
            if match is None:
                continue
            direction = "from_them" if row["property"] == "sender" else "to_them"
            if direction == "to_them":
                (received_ours if internal else received_only).add(row["object_id"])
            old = roles.get(row["object_id"])
            if old is not None:
                direction = "from_them" if "from_them" in (old[0], direction) else direction
                match = "address" if "address" in (old[1], match) else match
            roles[row["object_id"]] = (direction, match)
        unchecked = sorted(oid for oid in received_only - received_ours
                           if roles[oid][0] == "to_them")
        if unchecked:
            ours = self._sent_by_us(scope, unchecked, tenant)
            dropped = [oid for oid in unchecked if oid not in ours]
            for oid in dropped:
                del roles[oid]
            if dropped and tenant is None:
                gaps.append(_gap("unknown", "recipient_matches_unchecked",
                                 f"participant:{participant}",
                                 f"{len(dropped)} message(s) only addressed to the "
                                 "participant were left out: our own mail domains are not "
                                 "known here, so whether one of us sent them is unknown"))
        dates = self._document_dates(scope, sorted(roles))
        dated = []
        for oid in roles:
            moment = _parse_time(dates[oid]) if dates.get(oid) else None
            if moment is not None and ((since and moment < since)
                                       or (until and moment > until)):
                continue
            dated.append((moment, oid))
        if len(dated) > DOC_SCAN_CAP:
            # The newest are kept: the last message with them is never what is cut.
            dated.sort(key=lambda item: (item[0] is None, -(item[0].timestamp()
                                                            if item[0] else 0), item[1]))
            dated, cut = dated[:DOC_SCAN_CAP], True  # guard-ok: declared scan bound; the cut is counted and stated in completeness as scan_cap
        kept = {oid for _, oid in dated}
        return kept, {oid: roles[oid] for oid in kept}, needles, cut

    def _sent_by_us(self, scope: Any, ids: Sequence[str],
                    tenant: frozenset[str] | None) -> set[str]:
        """The messages of ``ids`` whose sender this reader may see and is one of us
        (``ontology.mentions.sent_from_own_domain``: at one of our own domains
        ``tenant``, or our help desk's host under our name); none when our domains are
        unknown. A sender the reader may not see (an excluded person's, a withheld
        value) is never ours here."""
        from ontology.mentions import sent_from_own_domain
        if not tenant or not ids:
            return set()
        verdicts: dict[str, set[bool]] = {}
        for row in self.store.conn.execute(
                f"""SELECT v.object_id, v.value FROM object_values v
                    WHERE v.object_id IN (SELECT value FROM json_each(:ids))
                    AND v.property = 'sender' AND v.value IS NOT NULL
                    AND {tt._visible_value('v', scope.gate)}""",
                scope.params(ids=json.dumps(sorted(ids)))):
            senders = [found[1] for found in _ADDRESS.finditer(str(row["value"]).lower())]
            verdicts.setdefault(row["object_id"], set()).add(
                len(senders) == 1 and sent_from_own_domain(senders[0], tenant))
        # Every sender value read must be ours: one that is not, or none, is not ours.
        return {oid for oid, seen in verdicts.items() if seen == {True}}

    def _party_contacts(self, scope: Any, ids: Sequence[str]) -> tuple[list[str], bool]:
        """The contacts of the party records ``ids`` this reader may see: those a visible
        ``PARTY_CONTACT_LINKS`` link joins to one of them, then the people a visible
        ``CONTACT_PEOPLE_LINK`` names under those, and whether a read was cut
        (``LINK_SCAN_CAP``)."""
        if not ids:
            return [], False
        roots = set(ids)
        types = json.dumps(list(PARTY_CONTACT_LINKS))
        rows = self._visible_links(scope, sorted(roots),
                                   "AND l.link_type IN (SELECT value FROM json_each(:lt))",
                                   {"lt": types})
        cut = len(rows) > LINK_SCAN_CAP
        firms = sorted({r["from_object"] for r in rows[:LINK_SCAN_CAP]  # guard-ok: declared scan bound; the cut is counted and stated in completeness as scan_cap
                        if r["to_object"] in roots} - roots)
        if not firms:
            return [], cut
        rows = self._visible_links(scope, firms, "AND l.link_type = :lt",
                                   {"lt": CONTACT_PEOPLE_LINK})
        cut |= len(rows) > LINK_SCAN_CAP
        named = set(firms)
        people = {r["from_object"] for r in rows[:LINK_SCAN_CAP] if r["to_object"] in named}  # guard-ok: declared scan bound; the cut is counted and stated in completeness as scan_cap
        return firms + sorted(people - set(firms) - roots), cut

    def _record_addresses(self, scope: Any, ids: Sequence[str]) -> set[str]:
        """The e-mail addresses in the visible text values of ``ids`` whose property is
        an e-mail field (``_EMAIL_PROPERTY``), lower-case; a field may hold several."""
        rows = self.store.conn.execute(
            f"""SELECT v.property, v.value FROM object_values v
                WHERE v.object_id IN (SELECT value FROM json_each(:ids))
                AND v.value_type = 'text' AND v.value IS NOT NULL
                AND {tt._visible_value('v', scope.gate)}""",
            scope.params(ids=json.dumps(sorted(ids)))).fetchall()
        return {found[0] for row in rows if _EMAIL_PROPERTY.match(row["property"])
                for found in _ADDRESS.finditer(row["value"].lower())}

    def _participant_rows(self, scope: Any, needles: Sequence[str],
                          within: set[str] | None = None
                          ) -> tuple[list[sqlite3.Row], bool]:
        """Visible sender/To/CC value rows of mail holding one of ``needles`` (a
        substring prefilter; the caller matches whole addresses and domains), read as
        ``_text_hits`` reads values: narrowed by the value word index where the store
        has it, else scanned; ``within``: of those messages only. At most
        ``PARTICIPANT_SCAN_CAP`` rows (more: cut)."""
        keys = [key for key in scope.audience_keys if _family(key) == "mail"]
        if not keys or not needles or (within is not None and not within):
            return [], False
        params = scope.params(aud=json.dumps(keys), props=json.dumps(PARTICIPANT_PROPERTIES),
                              needles=json.dumps(list(needles)),
                              cap=PARTICIPANT_SCAN_CAP + 1)
        visible = _audience_first("o", f"{tt._visible_object('o', scope.gate)} "
                                       f"AND {tt._visible_value('v', scope.gate)}")
        held = ("v.property IN (SELECT value FROM json_each(:props)) AND v.value IS NOT NULL "
                "AND EXISTS (SELECT 1 FROM json_each(:needles) n "
                "WHERE instr(lower(v.value), n.value) > 0)")
        if within is not None:
            params["within"] = json.dumps(sorted(within))
            held += " AND v.object_id IN (SELECT value FROM json_each(:within))"
        rows = None
        spans = self._cell_spans(["mail"])
        if spans == []:
            return [], False
        groups = [" AND ".join(f'"{w}"' for w in re.findall(r"[a-z0-9]+", needle))
                  for needle in needles]
        if spans is not None and all(groups):
            params["words"] = " OR ".join(f"({g})" for g in groups)
            narrowed = " OR ".join(f"f.rowid BETWEEN :lo{i} AND :hi{i}"
                                   for i in range(len(spans)))
            for i, (low, high) in enumerate(spans):
                params[f"lo{i}"], params[f"hi{i}"] = low, high
            try:
                rows = self.store.word_conn.execute(
                    f"""SELECT v.object_id, v.property, v.value
                        FROM {self.store.value_word_join}
                        JOIN objects o ON o.object_id = v.object_id
                        WHERE value_text MATCH :words AND ({narrowed}) AND {held}
                        AND {visible} LIMIT :cap""", params).fetchall()
            except sqlite3.OperationalError:
                rows = None   # a store without the value word index: the scan below
        if rows is None:
            rows = self.store.conn.execute(
                f"""SELECT v.object_id, v.property, v.value FROM object_values v
                    JOIN objects o ON o.object_id = v.object_id
                    WHERE {held} AND {visible} LIMIT :cap""", params).fetchall()
        return rows[:PARTICIPANT_SCAN_CAP], len(rows) > PARTICIPANT_SCAN_CAP  # guard-ok: declared scan bound; the cut is counted and stated in completeness as scan_cap

    def _mail_signals(self, scope: Any, documents: list[dict[str, Any]]) -> None:
        """Each listed message's mail signals (``authority.mail_signals``) in its
        ``_signals``, from the visible sender and conversation values of the listed
        messages alone (one read; the same gate as every value here)."""
        from operating.search import authority as au
        try:
            rule = au.load()
        except Exception:  # noqa: BLE001 - no rule: no mail signal (_prioritize says so)
            return
        mail = {doc["_object"]: doc for doc in documents
                if doc.get("kind") == "email" and "_object" in doc}
        if not mail:
            return
        senders: dict[str, Any] = {oid: None for oid in mail}
        conversations: dict[str, Any] = {}
        for row in self.store.conn.execute(
                f"""SELECT v.object_id, v.property, v.value FROM object_values v
                    WHERE v.object_id IN (SELECT value FROM json_each(:ids))
                    AND v.property IN ('sender', 'conversation_id') AND v.value IS NOT NULL
                    AND {tt._visible_value('v', scope.gate)}
                    ORDER BY v.object_id, v.property, v.l1_handle, v.field_path""",
                scope.params(ids=json.dumps(sorted(mail)))):
            target = senders if row["property"] == "sender" else conversations
            if target.get(row["object_id"]) is None:
                target[row["object_id"]] = row["value"]
        for oid, names in au.mail_signals(rule, senders, conversations).items():
            mail[oid]["_signals"] = [*mail[oid].get("_signals", ()), *names]

    def _page_mentions(self, arguments: Mapping[str, Any], actor: Actor, gate: str,
                       page: Sequence[dict[str, Any]], pinned: tuple[dt.datetime, bool]
                       ) -> list[dict[str, Any]]:
        """Fill ``mentions`` (and a missing snippet) of the page's store documents."""
        scope = self.traverse._scope(actor, arguments, gate, pinned)
        gaps: list[dict[str, Any]] = []
        # the page's mention links (its documents' own) and their ends' lineages in one read
        # each; past the scan cap together (or one document past it) read alone as before
        ids = [doc["_object"] for doc in page]
        whole = LINK_SCAN_CAP * len(ids)
        m_extra = "AND l.binding_kind = 'mention'"
        m_params: dict[str, Any] | None = None
        if len(ids) > 1 and self.schema is not None and getattr(self.store.conn, "postgres", False):
            doc_otypes = {oid.split(":", 1)[0] for oid in ids if ":" in oid}
            if doc_otypes and all(ot in self.schema.object_types for ot in doc_otypes):
                mention_lts = sorted(
                    lt for lt, spec in self.schema.link_types.items()
                    if spec.get("from") in doc_otypes
                    and any(isinstance(b, Mapping) and b.get("kind") == "mention"
                            for b in (spec.get("bindings") or ()))
                )
                if mention_lts:
                    m_extra = ("AND l.binding_kind = 'mention' "
                               "AND l.link_type IN (SELECT value FROM json_each(:mention_lts))")
                    m_params = {"mention_lts": json.dumps(mention_lts)}
        links = self._visible_links(
            scope, ids, m_extra, params=m_params, cap=whole, from_only=True
        ) if len(ids) > 1 else None
        links = None if links is not None and len(links) > whole else links
        by_doc: dict[str, list] = {}
        for row in links or ():   # (only the page's documents' own links were read)
            by_doc.setdefault(row["from_object"], []).append(row)
        lineages = None if links is None else self._lineages(
            scope, [r["to_object"] for r in links] + ids)
        alone = {d for d, rows in by_doc.items() if len(rows) > LINK_SCAN_CAP}
        for doc in page:
            mentions, mention_gaps = self._mentions(
                scope, doc["_object"], actor,
                None if links is None or doc["_object"] in alone
                else by_doc.get(doc["_object"], []), lineages)
            gaps.extend(mention_gaps)
            doc["mentions"] = list(mentions)
            if doc["snippet"] is None:
                doc["snippet"] = self._mention_snippet(scope, doc["_object"], mentions)
        return gaps

    def _binding_gaps(self, sources: Sequence[str]) -> list[dict[str, Any]]:
        """A document type whose binding is only partly served (e.g. no capture feeds
        it yet) is named, so 'nothing found' never reads as 'nothing exists'."""
        out = []
        if not self.schema:
            return out
        for tid, spec in sorted(self.schema.object_types.items()):
            if "Document" not in spec.get("interfaces", ()):
                continue
            state = (spec.get("availability") or {}).get("state")
            bound = {b.get("source") for b in spec.get("bindings", ())}
            if state in ("partial", "not_served") and bound & set(sources):
                out.append(_gap("not_ingested", "binding_partial", tid,
                                (spec.get("availability") or {}).get("reason")))
        return out

    def _held(self, actor: Actor) -> frozenset[str]:
        try:
            return frozenset(self.base.policy.held_markings(actor))
        except Exception:  # noqa: BLE001 - undecidable: nothing held (fail closed)
            return frozenset()

    def _document_withheld(self, handle: str, held: frozenset[str]) -> bool:
        """Whether the document cited at ``handle`` (or an object the store holds at it)
        is marked in search beyond ``held`` (``document_marks.handle_withheld``)."""
        from operating.search import document_marks
        if not document_marks.enabled() or document_marks.holds_every(held):
            return False
        try:
            with self.store.lock:
                ids = [row[0] for row in self.store.conn.execute(
                    "SELECT DISTINCT object_id FROM object_versions WHERE l1_handle = ?",
                    (handle,))]
        except sqlite3.Error:
            ids = []
        return document_marks.handle_withheld(handle, held, ids)

    def _search_marked(self, documents: list[dict[str, Any]], actor: Actor
                       ) -> list[dict[str, Any]]:
        """``documents`` less those whose search chunks carry a marking the reader does not
        hold (a pay stub, an offer letter, a payroll-labelled file:
        ``operating.search.document_marks``), as search itself withholds them."""
        from operating.search import document_marks
        ids = [doc.get("_object") or doc.get("object_id") for doc in documents]
        if not any(ids):
            return documents
        hidden = document_marks.withheld([i for i in ids if i], self._held(actor))
        return [doc for doc, oid in zip(documents, ids) if oid not in hidden]

    def _linked_documents(self, scope: Any, ids: Sequence[str], families: Sequence[str]
                          ) -> tuple[set[str], bool]:
        """Document objects linked to ``ids``, and documents linked to those (a
        message's attachments), as the reader may see them. No family: none (a link's end
        is kept only when its family is one of ``families``; nothing is read)."""
        out: set[str] = set()
        cut = False
        if not families:
            return out, cut
        doc_types: set[str] | None = None
        if self.schema is not None and getattr(self.store.conn, "postgres", False):
            fam_set = set(families)
            doc_types = {
                ot for ot, keys in self.traverse._audiences().items()
                if any(_family(k) in fam_set for k in keys)
            }
        frontier = list(ids)
        for _hop in range(2):
            # Hop 2 walks from already-found documents to related documents (e.g. an
            # email's attachments or a file's container members); mention links point from
            # documents to business records (orders, batches, POs), and person links point
            # to Person objects, never to documents — skipping them avoids scanning tens of
            # thousands of spreadsheet mentions on every record open.
            hop_extra = (
                "AND l.binding_kind <> 'mention' "
                "AND l.link_type NOT IN ('Email.addressed_to_person', 'Email.sent_by_person')"
                if _hop == 1 else ""
            )
            hop_params: dict[str, Any] = {}
            hop_from_only = False
            hop_to_only = False
            if doc_types is not None and self.schema is not None:
                frontier_types = {oid.split(":", 1)[0] for oid in frontier if ":" in oid}
                if frontier_types and all(ft in self.schema.object_types for ft in frontier_types):
                    skip_lts = (
                        {"Email.addressed_to_person", "Email.sent_by_person"}
                        if _hop == 1 else set()
                    )
                    allowed_specs = [
                        (lt, spec) for lt, spec in self.schema.link_types.items()
                        if lt not in skip_lts and (
                            (spec.get("from") in frontier_types and spec.get("to") in doc_types)
                            or (spec.get("to") in frontier_types and spec.get("from") in doc_types)
                        )
                    ]
                    if not allowed_specs:
                        break
                    allowed_lts = sorted(lt for lt, _ in allowed_specs)
                    any_from = any(spec.get("from") in frontier_types for _, spec in allowed_specs)
                    any_to = any(spec.get("to") in frontier_types for _, spec in allowed_specs)
                    hop_from_only = any_from and not any_to
                    hop_to_only = any_to and not any_from
                    hop_extra = f"{hop_extra} AND l.link_type IN (SELECT value FROM json_each(:doc_link_types))"
                    hop_params["doc_link_types"] = json.dumps(allowed_lts)
            rows = self._visible_links(
                scope, frontier, extra=hop_extra, params=hop_params or None,
                from_only=hop_from_only, to_only=hop_to_only,
            )
            if len(rows) > LINK_SCAN_CAP:
                rows, cut = rows[:LINK_SCAN_CAP], True  # guard-ok: declared scan bound; the cut is counted and stated in completeness as scan_cap
            found = set()
            for row in rows:
                for oid, audience in ((row["from_object"], row["from_audience"]),
                                      (row["to_object"], row["to_audience"])):
                    if oid not in frontier and _family(audience) in families:
                        found.add(oid)
            new = found - out
            out |= found
            if not new:
                break
            frontier = sorted(new)
        if len(out) > DOC_SCAN_CAP:
            out, cut = set(sorted(out)[:DOC_SCAN_CAP]), True  # guard-ok: declared scan bound; the cut is counted and stated in completeness as scan_cap
        return out, cut

    def _query_documents(self, scope: Any, query: str, families: Sequence[str],
                         snippets: dict[str, dict[str, Any]],
                         ranks: dict[str, int] | None = None,
                         named: set[str] | None = None,
                         worded: dict[str, float] | None = None,
                         ranked_only: set[str] | None = None
                         ) -> tuple[set[str], list[tuple[str, str]], dict[str, Any] | None,
                                    bool, list[str]]:
        """(document ids, keys searched, the bare-token readings or None, scan capped).
        A bare token (``_bare``) is also searched as the same-number twins of each of
        its readings; the readings are the (kind, stored value) of every identifier row
        found, so a kind counts only where a record the reader may see holds it.
        With ``PLX_SEARCH=hybrid`` a prose query also takes hybrid search's objects
        (``operating/search``: meaning, OR-matched words, typos), their relevance order
        in ``ranks``; they pass the same visibility and item gate as every other id
        here (``_documents_in``) and get no snippet from search (search text is
        normalised, not a quote: ``_page_mentions`` reads one from the source).
        ``named`` gets the documents found through an identifier the query names (the
        document holds it, or is linked to a record that does): the ``names_record``
        prior (``operating.search.authority``); ``worded`` the share of the query's
        words each document's values hold (the ``word_share`` weight orders by it);
        ``ranked_only`` the documents hybrid search alone found (no word or identifier
        of the query is in them: their rank orders them, never a document boost)."""
        keys = [k for k in ot._query_keys(self.base.grammar, query, None)
                if not k.secondary and k.kind]
        out: set[str] = set()
        cut = False
        pairs = [(k.kind, k.normalized) for k in keys]
        bare: dict[str, Any] | None = None
        token = self._bare(query) if pairs else None
        if token is not None:
            for key in ot._query_keys(self.base.grammar, token, None):
                if (key.kind, key.normalized) not in pairs and key.kind:
                    pairs.append((key.kind, key.normalized))
            bare = {"keys": list(pairs), "readings": {}}
            twins, twin_cut = self._twin_pairs(scope, pairs)
            pairs.extend(twins)
            cut |= twin_cut
        elif pairs:
            # A labelled mention ("PO 106093") also names the same number as another
            # system stores it (BC's bare ``106093`` for the Portal's ``PO106093``), as
            # plx.find reads it (``_lead_matches``): the mention's same-number twins.
            twins, twin_cut = self._twin_pairs(scope, self._mention_pairs(query))
            pairs.extend(pair for pair in twins if pair not in pairs)
            cut |= twin_cut
        if pairs:
            rows = self.store.conn.execute(
                # The pairs drive the identifier index (kind, normalized): a correlated
                # EXISTS over them scans every identifier row and gates it first.
                f"""SELECT DISTINCT i.object_id, o.audience_key, i.identifier_kind,
                    i.normalized FROM json_each(:pairs) p
                    JOIN identifiers i ON i.identifier_kind = json_extract(p.value, '$[0]')
                    AND i.normalized = json_extract(p.value, '$[1]')
                    JOIN objects o ON o.object_id = i.object_id
                    WHERE {tt._live('i')} AND i.markings IN (SELECT value FROM json_each(:marks))
                    AND {scope.gate}(i.l1_handle) AND {tt._visible_object('o', scope.gate)}
                    ORDER BY i.object_id LIMIT :cap""",
                scope.params(pairs=json.dumps(pairs), cap=DOC_SCAN_CAP + 1)).fetchall()
            if len(rows) > DOC_SCAN_CAP:
                rows, cut = rows[:DOC_SCAN_CAP], True  # guard-ok: declared scan bound; the cut is counted and stated in completeness as scan_cap
            objects = list(dict.fromkeys(r["object_id"] for r in rows)) if families else []
            firm, firm_cut = self._firm_twins(scope, objects) if objects else ([], False)
            objects += [oid for oid in firm if oid not in objects]
            cut |= firm_cut
            direct = {r["object_id"] for r in rows if _family(r["audience_key"]) in families}
            out |= direct
            if bare is not None:
                for r in rows:
                    bare["readings"].setdefault(r["identifier_kind"], set()).add(r["normalized"])
            linked, more = self._linked_documents(scope, objects, families) if objects \
                else (set(), False)
            out |= linked
            cut |= more
            if named is not None:
                named |= direct | linked
        if not families:
            # no stored family searched (operator originals alone, which read only the
            # keys and readings above): no document of a family could be found below,
            # and its link and word scans cost up to minutes over a common identifier
            return out, pairs, bare, cut, []
        words = _content_words(ot._text_tokens(query, keys, limit=None))
        tokens = words or ([query.strip()] if not pairs else [])
        # Words, never identifiers: a query naming an identifier (a label or a
        # self-delimiting shape) is answered by it, not by the words of a text.
        prose = bool(words) and not self._names_identifier(query)
        relaxed: list[str] = []
        if tokens:
            # Every token's objects, intersected: the rarest token's read through the
            # word index, each next one's only among the objects still in (the
            # intersection is the same; a common word, "task" or "log" over a big
            # library, is never read across the store: 30-45 s of 2-5,000-row index
            # reads live, past the call's limit). None left: no other token is read.
            value_deadline = time.monotonic() + TEXT_SCAN_SECONDS
            matched: set[str] | None = None
            for token in self._rarest_first(tokens):
                hits, token_cut = self._text_hits(scope, token, families, snippets,
                                                  within=matched, deadline=value_deadline)
                cut |= token_cut
                matched = hits if matched is None else matched & hits
                if worded is not None and words:
                    for oid in hits:
                        worded[oid] = worded.get(oid, 0.0) + 1 / len(tokens)
                if not matched:
                    break
            out |= matched or set()
            text_hits: set[str] = set()
            if prose:
                init_deadline = time.monotonic() + TEXT_SCAN_SECONDS
                text_hits, text_cut = self._document_text_hits(
                    scope, words, families, snippets, deadline=init_deadline)
                out |= text_hits
                cut |= text_cut
            hybrid = self._hybrid_documents(scope, query, families) if prose else []
            for rank, object_id in enumerate(hybrid, start=1):
                if ranked_only is not None and object_id not in out:
                    ranked_only.add(object_id)
                out.add(object_id)
                if ranks is not None:
                    ranks.setdefault(object_id, rank)
            # Hybrid hits never stand in for these leads: a document holding all but
            # one word (a use case's own map) is listed beside what meaning found.
            # Bounded to RELAX_MAX_PASSES rarest words and RELAX_TOTAL_SECONDS total
            # (RELAX_PASS_SECONDS per pass) so long prose queries never trigger N
            # sequential multi-minute PG scans, falling back cleanly to hybrid results.
            if (not matched and not text_hits and prose
                    and len(words) >= RELAX_MIN_WORDS):
                drop_order = self._rarest_first(words, table="chunk_text")[:RELAX_MAX_PASSES]
                relax_deadline = time.monotonic() + RELAX_TOTAL_SECONDS
                for word in drop_order:
                    now = time.monotonic()
                    if now >= relax_deadline:
                        cut = True
                        break
                    index = words.index(word)
                    pass_deadline = min(relax_deadline, now + RELAX_PASS_SECONDS)
                    hits, more = self._document_text_hits(
                        scope, words[:index] + words[index + 1:], families, snippets,
                        deadline=pass_deadline)
                    cut |= more
                    if hits:
                        out |= hits
                        relaxed.append(word)
        if pairs:
            # The documents whose text holds the identifier as written, word by word
            # ("PO#5040" holds PO and 5040), so a document naming it is never missed for
            # want of a record to link it to: an identifier no visible record holds (a PO
            # not projected yet, a number a chat names), and one a record does hold whose
            # number a document carries only in its text (a forwarded mail attached to the
            # message the identifier found, a zip member: 12-11, these were never listed
            # once the identifier matched anything). Bounded so hyphenated/multi-token
            # codes never trigger unbounded multi-minute scans.
            literal = self._literal_words(query)
            if literal:
                lit_deadline = time.monotonic() + TEXT_SCAN_SECONDS
                hits, more = self._document_text_hits(
                    scope, literal, families, snippets, deadline=lit_deadline)
                out |= hits
                cut |= more
        if not prose and out and ranks is not None:
            # A query naming an identifier is answered by it, never by search's other
            # hits; with hybrid search on, its order ranks the documents already found.
            hybrid = [oid for oid in self._hybrid_documents(scope, query, families) if oid in out]
            for rank, object_id in enumerate(hybrid, start=1):
                ranks.setdefault(object_id, rank)
        return out, pairs, bare, cut, relaxed

    def _literal_words(self, query: str) -> list[str]:
        """The words of the identifiers the grammar finds in ``query`` as written (the
        bare token when it finds none), each once."""
        try:
            mentions = self.base.grammar.find_identifiers(query)
        except Exception:  # noqa: BLE001 - a text the grammar refuses names nothing
            mentions = []
        texts = [m.text for m in mentions if isinstance(getattr(m, "text", None), str)] \
            or [t for t in (self._bare(query),) if t]
        words = [w for text in texts for w in re.findall(r"[^\W_]+", text)]
        return list(dict.fromkeys(words))

    def _mention_pairs(self, query: str) -> list[tuple[str, str]]:
        """(kind, normalized) of each identifier mention the grammar finds in ``query``."""
        try:
            mentions = self.base.grammar.find_identifiers(query)
        except Exception:  # noqa: BLE001 - a text the grammar refuses names nothing
            return []
        out: list[tuple[str, str]] = []
        for mention in mentions:
            pair = (getattr(mention, "kind", ""), getattr(mention, "normalized", None))
            if pair[0] and isinstance(pair[1], str) and pair[1] and pair not in out:
                out.append(pair)
        return out

    def _firm_twins(self, scope: Any, ids: Sequence[str]) -> tuple[list[str], bool]:
        """The records firmly the same as ``ids`` (a visible ``<T>.same_record_as`` link
        at a firm tier, ``FIRM_TIERS``, after the lineage rule: the same PO in BC and
        the Portal), as this reader may see them, and whether the read was cut: past
        ``TWIN_ROOTS`` records none is expanded and the answer says the scan was cut."""
        if not ids:
            return [], False
        if len(ids) > TWIN_ROOTS:
            return [], True
        rows = self._visible_links(scope, ids, "AND l.link_type LIKE '%.same_record_as'")
        cut = len(rows) > LINK_SCAN_CAP
        rows = rows[:LINK_SCAN_CAP]  # guard-ok: declared scan bound; the cut is counted and stated in completeness as scan_cap
        lineages = self._lineages(scope, {r["from_object"] for r in rows}
                                  | {r["to_object"] for r in rows})
        out: list[str] = []
        for row in rows:
            if self._effective_tier(row, lineages) not in FIRM_TIERS:
                continue
            for oid in (row["from_object"], row["to_object"]):
                if oid not in ids and oid not in out:
                    out.append(oid)
        return out, cut

    def _hybrid_documents(self, scope: Any, query: str,
                          families: Sequence[str] | None = None) -> list[str]:
        """Object ids hybrid search ranks for ``query``, best first (``PLX_SEARCH=hybrid``
        and a read about now; else none). The caller gates every one."""
        from operating.search import plug
        if not plug.enabled() or not plug.is_now(scope.at, self.base.clock()):
            return []
        kinds = _hybrid_kinds(families)
        hits = plug.ranked(self.traverse.policy, scope.actor, self.base._item_allowed,
                           query, kinds=kinds).hits
        return [h["object_id"] for h in hits]

    def _document_text_hits(self, scope: Any, tokens: Sequence[str], families: Sequence[str],
                            snippets: dict[str, dict[str, Any]], *,
                            deadline: float | None = None) -> tuple[set[str], bool]:
        """Documents whose captured text (the word index ``plx.find`` searches,
        ``ontology/text_index.py``: a file's, a message body's or an attachment page's)
        holds every word of ``tokens``, and whether the scan was cut. The same rows a
        value match reads: the object readable at T, the field's version live at T and
        its markings held, the item gate on that version (all in SQL, before the cap).
        A query the index cannot read is a cut scan (nothing is claimed absent). The
        snippet quotes the matched text, cited to the field (and page) it was read from."""
        if deadline is not None and time.monotonic() >= deadline:
            return set(), True
        keys = [key for key in scope.audience_keys if _family(key) in families]
        if not keys:
            return set(), False   # no audience of these families: no chunk could be kept
        terms = query_terms(tokens)
        if not terms:
            # A word the index splits or drops: the text pass cannot run (the value pass
            # still did); nothing is claimed about the text.
            return set(), False
        # A word matches its prefix (expire: expired); a term with a digit only itself.
        words = " AND ".join('"' + term.replace('"', '""') + '"'
                             + ("" if any(c.isdigit() for c in term) else "*")
                             for term in terms)
        readable = _audience_first("o", (
            f"{tt._live('v')} AND fd.markings IN (SELECT value FROM json_each(:marks)) "
            f"AND {scope.gate}(v.l1_handle) AND {tt._visible_object('o', scope.gate)}"))
        params = scope.params(words=words, aud=json.dumps(keys))
        # The index's match is read once, in chunk id order (``_matched_chunks``: less the
        # chunks of other sources' runs when they are known); the scan reads those ids a
        # slice at a time, never the match again (``_capped_scan``).
        ahead = """SELECT fd.version_handle FROM text_chunks t
            JOIN text_fields fd ON fd.field_id = t.field_id
            JOIN objects o ON o.object_id = fd.object_id
            WHERE t.chunk_id IN (SELECT value FROM json_each(:ids))
            AND o.audience_key IN (SELECT value FROM json_each(:aud))
            ORDER BY t.chunk_id"""
        scan = f"""SELECT fd.object_id, fd.version_handle, fd.citation, fd.field_path,
                    {_body('t.body', 't.chunk_id')},
                    o.audience_key
                    FROM text_chunks t
                    JOIN text_fields fd ON fd.field_id = t.field_id
                    JOIN objects o ON o.object_id = fd.object_id
                    JOIN object_versions v ON v.l1_handle = fd.version_handle
                    AND v.object_id = fd.object_id
                    WHERE t.chunk_id IN (SELECT value FROM json_each(:ids)) AND {readable}
                    ORDER BY t.chunk_id LIMIT :cap"""
        timed_out = False
        try:
            # The families' audiences only: another family's chunk never takes a slot of
            # the cap nor pays for the item gate.
            with self._matched_chunks(words, families, deadline=deadline) as matched:
                rows = self._capped_scan(scope, matched, scan, ahead, params,
                                         conn=self.store.chunk_conn, deadline=deadline)
                if deadline is not None and time.monotonic() >= deadline and len(rows) <= DOC_SCAN_CAP:
                    timed_out = True
        except sqlite3.OperationalError:
            return set(), True   # an index this store lacks, or a query it cannot read / timed out
        cut = timed_out or len(rows) > DOC_SCAN_CAP
        out: set[str] = set()
        # a payroll or HR-confidential document's text is never read for a reader without
        # finance and pii (``operating.search.document_marks.readable_text``)
        for row in ontology_tools_policy._readable_text(self.store, scope, rows[:DOC_SCAN_CAP]):  # guard-ok: declared scan bound; the cut is counted and stated in completeness as scan_cap
            if _family(row["audience_key"]) not in families:
                continue
            out.add(row["object_id"])
            if row["object_id"] not in snippets:
                snippets[row["object_id"]] = _window(
                    chunk_text(row["body"]), tokens[0], row["citation"],
                    row["field_path"])
        return out, cut

    def _matched_chunks(self, words: str, families: Sequence[str], *,
                        deadline: float | None = None
                        ) -> contextlib.AbstractContextManager[Iterator[int]]:
        """The ids, ascending, of the chunks matching ``words`` (``StoreReader.word_rows``): those
        in the chunk runs of ``families`` when they are known (``_chunk_runs``), else every
        match (the scan's audience term drops another source's chunk unread anyway). On
        Postgres the runs also bound the index's reads (each a key range of its own)."""
        runs = self._chunk_runs(families)
        keep = None
        spans = None
        if runs is not None:
            lows, highs = runs
            if not lows:
                return contextlib.nullcontext(iter(()))   # these families hold no chunk
            if self._pg_chunks():
                spans = list(zip(lows, highs))

            def keep(chunk: int) -> bool:
                at = bisect.bisect_right(lows, chunk) - 1
                return at >= 0 and chunk <= highs[at]
        if deadline is not None:
            try:
                return self.store.word_rows("chunk_text", words, spans, keep=keep,
                                            deadline=deadline)
            except TypeError:
                pass
        return self.store.word_rows("chunk_text", words, spans, keep=keep)

    def _capped_scan(self, scope: Any, matched: Iterator[int], scan: str, ahead: str,
                     params: Mapping[str, Any], *, conn: Any = None,
                     deadline: float | None = None) -> list[Any]:
        """The rows of ``scan`` (its candidates the ids ``:ids``, in their ascending order,
        ``LIMIT :cap``) over the word index's matches ``matched``, up to
        ``DOC_SCAN_CAP + 1`` rows: the rows one scan joining the index's match would
        return under ``ORDER BY rowid LIMIT`` the same cap, in the same order, with the
        match read once. A slice holds only as many ids as rows are still wanted, so no
        candidate past the cap is read or gated; its candidates are read ahead first
        (``_read_ahead``, ``ahead`` over the same ``:ids``)."""
        rows: list[Any] = []
        while len(rows) <= DOC_SCAN_CAP:
            if deadline is not None and time.monotonic() >= deadline:
                break
            want = DOC_SCAN_CAP + 1 - len(rows)
            ids = list(itertools.islice(matched, want))
            if not ids:
                break
            sliced = {**params, "ids": json.dumps(ids), "cap": want}
            self._read_ahead(scope, ahead, sliced, conn=conn)
            rows += (conn or self.store.word_conn).execute(scan, sliced).fetchall()
        return rows

    def _pg_chunks(self) -> bool:
        """Whether the document word index is read on Postgres (its chunk ids are
        Postgres's: ``TraverseTools.chunk_span``)."""
        loaded = getattr(self.store, "chunk_words_loaded", None)
        return getattr(self.store, "family_chunk_span", None) is not None \
            and loaded is not None and bool(loaded())

    def _chunk_runs(self, families: Sequence[str]) -> tuple[list[int], list[int]] | None:
        """(run starts, run ends) of ``families``' chunks, ascending; None when they are
        not known (the search reads every match). On Postgres the families' runs
        (``TraverseTools.chunk_span``: kept per data version, folded per delta layer; a
        chunk with no field or object never passes the scan's audience term, so none is
        added for it). On SQLite the store file's runs (and those of chunks of no known
        family: ``ontology.chunk_families.runs_for``, read in the background for a big
        file), only when ``families`` hold at most ``CHUNK_NARROW_SHARE`` of all chunks.
        Never the SQLite read over Postgres's tables: one statement grouping every chunk
        (26M, past 2 minutes live, again after every layer) on the request path."""
        if self._pg_chunks():
            from operating.pg.ontology_reader import merge_runs
            try:
                with self.store.lock:
                    spans = [self.traverse.chunk_span(f) for f in sorted(set(families))]
            except sqlite3.Error:
                return None
            if any(runs is None for runs in spans):
                return None
            joined = merge_runs(run for runs in spans for run in runs)
            return [lo for lo, _hi in joined], [hi for _lo, hi in joined]
        try:
            conn = self.store.chunk_conn
        except Exception:  # noqa: BLE001 - no index to read: the word read raises it itself
            return None
        if getattr(conn, "postgres", False) or getattr(conn, "_pg", None) is not None:
            return None   # Postgres's tables with no word index read there: not known
        from ontology.chunk_families import ANY_FAMILY, runs_for
        try:
            rows = runs_for(conn)
        except sqlite3.Error:
            return None
        if not rows:
            return None
        total = sum(hi - lo + 1 for lo, hi, _family_name in rows)
        mine = [(lo, hi) for lo, hi, family in rows
                if family in families or family == ANY_FAMILY]
        if not total or sum(hi - lo + 1 for lo, hi in mine) > CHUNK_NARROW_SHARE * total:
            return None
        return [lo for lo, _hi in mine], [hi for _lo, hi in mine]

    def _read_ahead(self, scope: Any, sql: str, params: Mapping[str, Any], *,
                    conn: Any = None) -> None:
        """Before a slice of a word scan whose rows each ask the item gate
        (``_capped_scan``): the version handles of the slice's candidate rows (``sql``:
        the scan's own candidates, ``:ids``, in its order, with no permission term),
        handed to the gate to read ahead in batches
        (``OntologyTools.prefetch_items``). Decides nothing: the scan then gates every
        row itself, exactly as before; a handle not read ahead is read when gated. Only
        for a gate that reads ahead; an unreadable read-ahead is skipped."""
        searched = {_family(key) for key in json.loads(params.get("aud") or "[]")}
        if getattr(self.base.item_gate, "prefetch", None) is None \
                or not searched & READ_AHEAD_FAMILIES:
            return   # no gate reading ahead, or no source whose files it reads ahead
        try:
            handles = [row[0] for row in (conn or self.store.word_conn).execute(sql, params)]
        except sqlite3.Error:
            return
        self.base.prefetch_items(scope.actor, handles)

    def _names_identifier(self, query: str) -> bool:
        """Whether the grammar finds an identifier mention in ``query`` (a grammar that
        refuses the text reads it as one)."""
        try:
            return bool(self.base.grammar.find_identifiers(query))
        except Exception:  # noqa: BLE001 - a grammar refusing the text reads it as labelled
            return True

    def _bare(self, query: str) -> str | None:
        """The query's one unlabelled token (trailing sentence punctuation aside, as the
        mention scanner strips it from values), or None: a query with whitespace, or in
        which the grammar finds an identifier mention (a label or a self-delimiting
        shape), is no bare token."""
        token = query.strip().rstrip(".,;:?!")
        if not token or any(char.isspace() for char in token):
            return None
        try:
            return None if self.base.grammar.find_identifiers(query) else token
        except Exception:  # noqa: BLE001 - a grammar refusing the text reads it as labelled
            return None

    def _twin_pairs(self, scope: Any, pairs: Sequence[tuple[str, str]]
                    ) -> tuple[list[tuple[str, str]], bool]:
        """Stored values the reader may see that hold the same number as a reading, and
        whether a range was cut by its cap. The lookup is plx.find's (``_lead_matches``):
        ``same_number_prefixes`` bound the index range ``StoreReader.identifiers_by_prefix``
        reads, ``ontology.resolve.SameNumberIndex`` decides which rows are twins; the rows
        then pass these from-T visibility and the item gate, as every row here does.
        A range holding more than ``LEAD_SCAN_CAP`` rows is cut: the rows past the cap
        are never read, so whether one is a twin is unknown and the cut is reported."""
        from ontology.resolve import SameNumberIndex

        prefixes_of = getattr(self.base.grammar, "same_number_prefixes", None)
        out: list[tuple[str, str]] = []
        cut = False
        if prefixes_of is None:
            return out, cut
        l8 = self.traverse._l8_scope(scope)
        for kind, value in pairs:
            try:
                prefixes = prefixes_of(kind, value)
            except Exception:  # noqa: BLE001 - a kind without the rule has no twin
                prefixes = ()
            index, rows = SameNumberIndex(kind), {}
            try:
                for prefix in prefixes:
                    found = self.store.identifiers_by_prefix(l8, (kind,), prefix)
                    cut = cut or len(found) > ot.LEAD_SCAN_CAP
                    for row in found[:ot.LEAD_SCAN_CAP]:
                        ref = (row["object_id"], row["l1_handle"], row["field_path"])
                        rows[ref] = row
                        index.add(ref, row["normalized"], row["property"])
                twins = [rows[ref] for ref in index.twins(value)]
            except Exception:  # noqa: BLE001 - a value the rule cannot read has no twin
                twins = []
            visible = self.traverse._visible_ids(scope, [row["object_id"] for row in twins])
            for row in twins:
                pair = (kind, row["normalized"])
                if (row["object_id"] in visible and pair not in out and pair not in pairs
                        and self.base._item_allowed(scope.actor, row["l1_handle"])):
                    out.append(pair)
        return out, cut

    @staticmethod
    def _same(same: Callable[[str, Any, Any], bool], kind: str, first: Any, second: Any
              ) -> bool:
        try:
            return bool(same(kind, first, second))
        except Exception:  # noqa: BLE001 - a value the rule cannot read is no twin
            return False

    def _cell_spans(self, families: Sequence[str]) -> list[tuple[int, int]] | None:
        """The value-cell rowid runs of ``families`` (``TraverseTools.cell_span``; a family
        with no cell has none), joined and ascending (at most ``CELL_RUNS``: each run a
        word-index read), or None when they cannot be read (search unnarrowed)."""
        from operating.pg.ontology_reader import merge_runs
        try:
            with self.store.lock:
                spans = [self.traverse.cell_span(f) for f in sorted(set(families))]
        except sqlite3.Error:
            return None
        return list(merge_runs(run for runs in spans if runs is not None for run in runs))

    def _rarest_first(self, tokens: Sequence[str], *, table: str = "value_text") -> list[str]:
        """``tokens`` in the order of the matches the store's word index is estimated to
        hold for each (fewest first; ``word_estimate``, or on SQLite ``chunk_text`` a fast
        presence probe so absent words sort first), as given where it cannot say."""
        if len(tokens) < 2:
            return list(tokens)
        estimate = getattr(self.store, "word_estimate", None)
        if estimate is None:
            if table != "chunk_text":
                return list(tokens)
            sized = []
            for at, token in enumerate(tokens):
                terms = query_terms([token])
                guess: float = 1.0
                if terms:
                    term = terms[0]
                    expr = '"' + term.replace('"', '""') + '"' + (
                        "" if any(c.isdigit() for c in term) else "*")
                    try:
                        hit = self.store.chunk_conn.execute(
                            "SELECT 1 FROM chunk_text WHERE chunk_text MATCH :w LIMIT 1",
                            {"w": expr}).fetchone()
                        guess = 0.0 if hit is None else 1.0
                    except Exception:  # noqa: BLE001 - no FTS5 table: order as given
                        guess = 1.0
                sized.append((guess, at, token))
            return [token for _guess, _at, token in sorted(sized)]
        sized = []
        for at, token in enumerate(tokens):
            terms = query_terms([token])
            guess = None
            if terms:
                term = terms[0]
                try:
                    guess = estimate(table, '"' + term.replace('"', '""') + '"'
                                     + ("" if any(c.isdigit() for c in term) else "*"))
                except Exception:  # noqa: BLE001 - no estimate: the order as given
                    guess = None
            sized.append((float("inf") if guess is None else guess, at, token))
        return [token for _guess, _at, token in sorted(sized)]

    @staticmethod
    def _value_word_expr(token: str) -> str | None:
        """FTS5 word-index narrowing expression for ``token`` (a superset of
        ``v.value LIKE '%<token>%'`` so recall is 100% preserved while avoiding a
        full-table scan of ``object_values``):
        - Single indexed word: ``"term"*`` (or ``"term"`` when it holds a digit).
        - Multi-part punctuated/hyphenated token (e.g. ``BC-26335D``, ``PO-00215``):
          any value containing ``A-B-C`` must contain every interior sub-token as a
          complete indexed word and the final sub-token as a prefix (``"c"*``), even
          when embedded inside a longer leading/trailing word (e.g. ``XBC-26335DY``).
          Never falls through to a multi-minute unindexed ``LIKE '%...%'`` scan."""
        terms = query_terms([token])
        if terms:
            term = terms[0]
            return '"' + term.replace('"', '""') + '"' + ("" if any(c.isdigit() for c in term) else "*")
        parts = [p for p in re.findall(r"[^\W_]+", token) if p]
        if len(parts) < 2:
            return None
        sub = query_terms(parts)
        if not sub or len(sub) < 2:
            return None
        # Interior parts (bounded on both sides by separators) must match whole words;
        # trailing part (bounded on the left by a separator) must match as a prefix.
        clauses = ['"' + t.replace('"', '""') + '"' for t in sub[1:-1]]
        clauses.append('"' + sub[-1].replace('"', '""') + '"*')
        return " AND ".join(clauses)

    def _text_hits(self, scope: Any, token: str, families: Sequence[str],
                   snippets: dict[str, dict[str, Any]], *,
                   within: Collection[str] | None = None,
                   deadline: float | None = None) -> tuple[set[str], bool]:
        """Objects of ``families`` holding a text or identifier value that contains
        ``token``, read as every value row is (live at T, held, gated). The rows are
        read in the families' audiences only, so another family's row never takes a
        slot of the cap nor pays for the item gate. A token whose FTS5 narrowing
        expression exists (single word or hyphenated/punctuated code) is looked up in
        the value word index (``value_text``) and then held to the substring match, so
        the index only narrows; any other token (or a store without the index) is the
        substring scan alone. Returns the objects and whether the scan reached its
        cap (``DOC_SCAN_CAP`` rows: the rows past it were never read, said as
        ``scan_cap``)."""
        if deadline is not None and time.monotonic() >= deadline:
            return set(), True
        keys = [key for key in scope.audience_keys if _family(key) in families]
        if not keys:
            return set(), False   # no audience of these families: no row could be kept
        pattern = "%" + token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        params = scope.params(pattern=pattern, cap=DOC_SCAN_CAP + 1, aud=json.dumps(keys))
        visible = _audience_first("o", f"{tt._visible_object('o', scope.gate)} "
                                       f"AND {tt._visible_value('v', scope.gate)}")
        word_expr = self._value_word_expr(token)
        rows = None
        timed_out = False
        if within is not None:
            # only the objects another token found (``_query_documents``): their values
            # read by object, held to the substring match alone (as a store without the
            # word index reads every value), never the index's matches across the store
            if not within:
                return set(), False
            params["within"] = json.dumps(sorted(within))
            rows = self.store.conn.execute(
                f"""SELECT v.object_id, v.value, v.l1_handle, v.field_path, o.audience_key
                    FROM object_values v JOIN objects o ON o.object_id = v.object_id
                    WHERE v.object_id IN (SELECT value FROM json_each(:within))
                    AND v.value_type IN ('text', 'identifier') AND v.value LIKE :pattern
                    ESCAPE '\\' AND {visible}
                    ORDER BY v.object_id, v.property LIMIT :cap""", params).fetchall()
            word_expr = None
        if word_expr:
            params["words"] = word_expr
            # A common word matches cells of every source; each match costs a value,
            # version and object read (cold: a disk read each) before its audience drops
            # it. The families' cell spans drop those first, on the index's rowid alone.
            spans = self._cell_spans(families)
            if spans == []:
                return set(), False   # these families hold no value cell: nothing can match
            narrowed = "" if spans is None else " AND (" + " OR ".join(
                f"f.rowid BETWEEN :lo{i} AND :hi{i}" for i in range(len(spans))) + ")"
            for i, (low, high) in enumerate(spans or ()):
                params[f"lo{i}"], params[f"hi{i}"] = low, high
            # The index's match is read once, in rowid order (``StoreReader.word_rows``); the scan
            # reads those rows a slice at a time (``_capped_scan``), never the match again.
            numbered, by_number = self.store.numbered_values
            ahead = f"""SELECT v.l1_handle FROM {numbered}
                JOIN objects o ON o.object_id = v.object_id
                WHERE {by_number}
                AND v.value_type IN ('text', 'identifier') AND v.value LIKE :pattern
                ESCAPE '\\' AND o.audience_key IN (SELECT value FROM json_each(:aud))
                ORDER BY v.row_no"""
            scan = f"""SELECT v.object_id, v.value, v.l1_handle, v.field_path, o.audience_key
                FROM {numbered} JOIN objects o ON o.object_id = v.object_id
                WHERE {by_number}
                AND v.value_type IN ('text', 'identifier') AND v.value LIKE :pattern
                ESCAPE '\\' AND {visible}
                ORDER BY v.row_no LIMIT :cap"""
            try:
                try:
                    ctx = self.store.word_rows("value_text", params["words"], spans, deadline=deadline)
                except TypeError:
                    ctx = self.store.word_rows("value_text", params["words"], spans)
                with ctx as matched:
                    rows = self._capped_scan(scope, matched, scan, ahead, params, deadline=deadline)
                if deadline is not None and time.monotonic() >= deadline and len(rows) <= DOC_SCAN_CAP:
                    timed_out = True
            except sqlite3.OperationalError:
                rows = None   # a store without the value word index: the scan below
        if rows is None:
            if deadline is not None and time.monotonic() >= deadline:
                return set(), True
            rows = self.store.conn.execute(
                f"""SELECT v.object_id, v.value, v.l1_handle, v.field_path, o.audience_key
                    FROM object_values v JOIN objects o ON o.object_id = v.object_id
                    WHERE v.value_type IN ('text', 'identifier') AND v.value LIKE :pattern
                    ESCAPE '\\' AND {visible}
                    ORDER BY v.object_id, v.property LIMIT :cap""", params).fetchall()
        cut = timed_out or len(rows) > DOC_SCAN_CAP
        out = set()
        for row in rows[:DOC_SCAN_CAP]:  # guard-ok: declared scan bound; the cut is counted and stated in completeness as scan_cap
            if _family(row["audience_key"]) not in families:
                continue
            out.add(row["object_id"])
            if row["object_id"] not in snippets:
                snippets[row["object_id"]] = _window(row["value"], token, row["l1_handle"],
                                                     row["field_path"])
        return out, cut

    def _document_dates(self, scope: Any, ids: Sequence[str]) -> dict[str, str]:
        """The document's date: its first visible timestamp/date value in the type's
        declared property order."""
        if not ids:
            return {}
        rows = self.store.conn.execute(
            f"""SELECT v.object_id, v.property, v.value, o.object_type FROM object_values v
                JOIN objects o ON o.object_id = v.object_id
                WHERE v.object_id IN (SELECT value FROM json_each(:ids))
                AND v.value_type IN ('timestamp', 'date') AND v.value IS NOT NULL
                AND {tt._visible_value('v', scope.gate)}""",
            scope.params(ids=json.dumps(sorted(ids)))).fetchall()
        best: dict[str, tuple[int, str, str]] = {}
        for row in rows:
            if not _TIME.match(row["value"] or ""):
                continue
            order = [p.get("name") for p in self._type_spec(row["object_type"]).get(
                "properties", ())]
            rank = order.index(row["property"]) if row["property"] in order else len(order)
            current = best.get(row["object_id"])
            if current is None or (rank, row["property"]) < current[:2]:  # guard-ok: tuple comparison, not content
                best[row["object_id"]] = (rank, row["property"], row["value"])
        return {oid: value for oid, (_, _, value) in best.items()}

    def _mentions(self, scope: Any, doc: str, actor: Actor,
                  rows: Sequence[Mapping[str, Any]] | None = None,
                  lineages: Mapping[str, str] | None = None
                  ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """The document's stored mention links the reader may see, in the contract's
        mention shape, each span re-read from the cited text. ``rows``, ``lineages``: the
        page's reads (``_page_mentions``); None: read here."""
        if rows is None:
            rows = [r for r in self._visible_links(scope, [doc], "AND l.binding_kind = 'mention'")
                    if r["from_object"] == doc]
            lineages = None
        if lineages is None:
            lineages = self._lineages(scope, [r["to_object"] for r in rows] + [doc])
        texts: dict[tuple[str, str], str | None] = {}
        out: list[dict[str, Any]] = []
        gaps: list[dict[str, Any]] = []
        seen: set[tuple] = set()
        unreadable = 0
        for row in rows:
            feature = next((f for f in _json_list(row["reason"]) if isinstance(f, dict)
                            and f.get("feature") == "identifier_mention"), None)
            if feature is None:
                continue
            cites = [c for c in feature.get("citations", ()) if isinstance(c, dict)]
            span = feature.get("span")
            if not cites or not (isinstance(span, list) and len(span) == 2
                                 and all(isinstance(x, int) for x in span)):
                continue
            handle, path = cites[0].get("l1_handle"), cites[0].get("field_path")
            if not isinstance(handle, str) or not isinstance(path, str):
                continue
            if (handle, path) not in texts:
                texts[(handle, path)] = self._field_text(scope, doc, handle, path, actor)
            text = texts[(handle, path)]
            start, end = span
            if text is None or not 0 <= start < end <= len(text):
                unreadable += 1
                continue
            key = (row["to_object"], handle, path, start, end)
            if key in seen:
                continue
            seen.add(key)
            external = any(isinstance(f, dict) and f.get("feature") == "external_assertion"
                           for f in _json_list(row["why_not"]))
            normalized = str(feature.get("normalized") or text[start:end])
            kind = str(feature.get("identifier_kind") or "")
            if not re.match(r"^[a-z][a-z0-9_]{0,63}$", kind) or not normalized:
                continue
            mention = {"identifier_kind": kind, "span": _envelope(text[start:end], handle, path),
                       "object_id": row["to_object"],
                       "tier": self._effective_tier(row, lineages),
                       "external_assertion": external,
                       "_order": (start, row["to_object"])}
            out.append(_with_normalized(mention, kind, normalized, handle, path))
        out.sort(key=lambda m: m.pop("_order"))
        if unreadable:
            gaps.append(_gap("unknown", "mention_span_unreadable", doc,
                             f"{unreadable} mention(s) could not be re-read from the cited "
                             "text for this reader and are not shown"))
        return out, gaps

    def _field_text(self, scope: Any, doc: str, handle: str, path: str,
                    actor: Actor) -> str | None:
        row = self.store.conn.execute(
            f"""SELECT v.value FROM object_values v WHERE v.object_id = :doc
                AND v.l1_handle = :handle AND v.field_path = :path
                AND v.value_type IN ('text', 'identifier')
                AND {tt._visible_value('v', scope.gate)} LIMIT 1""",
            scope.params(doc=doc, handle=handle, path=path)).fetchone()
        if row is not None and isinstance(row["value"], str):
            return row["value"]
        if self.reader is None or scope.explicit_at:
            return None
        return self.reader.field_text(handle, path, actor)

    def _mention_snippet(self, scope: Any, doc: str, mentions: Sequence[Mapping[str, Any]]
                         ) -> dict[str, Any] | None:
        if not mentions:
            return None
        span = mentions[0]["span"]
        origin = span["origin"]
        return _envelope(span["untrusted_text"], origin["citation"], origin.get("field_path"))

    def _original_documents(self, arguments: Mapping[str, Any], actor: Actor,
                            info: Mapping[str, Any], since: dt.datetime | None,
                            until: dt.datetime | None
                            ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Operator originals (``OriginalStore``) and captured case originals the reader may
        read now, matched by exact identifier keys in their extracted text, or by the
        query's words in their file name or extracted text (a captured original's stored
        reading, never its bytes; text only of originals the reader may open). Captured
        originals whose file name matches and that the reader may not open are one
        ``original_not_openable`` gap per gate kind: a count, never a name."""
        gaps: list[dict[str, Any]] = []
        if self.reader is None:
            gaps.append(_gap("not_ingested", "source_not_configured", "source:original",
                             "this host passed no originals reader", {"sources": ["original"]}))
            return [], gaps
        if info["explicit_at"]:
            gaps.append(_gap("unknown", "originals_not_versioned", "source:original",
                             "operator originals are read as they are now, not as known at "
                             "an earlier time; they were not searched",
                             {"sources": ["original"]}))
            return [], gaps
        if since or until:
            gaps.append(_gap("unknown", "undated_excluded", "source:original",
                             "operator originals carry no document date; they were left "
                             "out of the since/until window", {"sources": ["original"]}))
            return [], gaps
        with self.reader.batch():
            return self._original_documents_in(arguments, actor, info, gaps)

    def _original_documents_in(self, arguments: Mapping[str, Any], actor: Actor,
                               info: Mapping[str, Any], gaps: list[dict[str, Any]]
                               ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        # every readable operator original; their
        # texts are read below until ORIGINAL_SCAN_SECONDS, a gap when that ends the scan
        with document_phase("original_list"):
            listed = self.reader.originals(actor, None)
        query = arguments.get("query")
        root = arguments.get("object_id")
        capped: list[dict[str, Any]] = []
        wanted: set[tuple[str, str]] = set()
        for kind, value in list(info["root_keys"]) + list(info["query_keys"]):
            wanted.add((kind, value))
        tokens = ([t.casefold() for t in ot._text_tokens(query, [])] if query else [])
        words = _content_words(tokens) if tokens else []
        # The capture store's case originals, each behind its source item's gate, those
        # holding the query's words in their name or stored extracted text first.
        # bounded only by the store's per-item source-gate bound (MAX_LISTING_CHECKS: each
        # a permission decision), never by a count of its own
        with document_phase("captured_list"):
            captured = self.reader.captured_originals(actor, words, MAX_LISTING_CHECKS)
        if captured.get("cut"):
            gaps.append(_gap("unknown", "scan_cap", "source:original",
                             "only the first captured case originals (file names matching "
                             "the query first) were gated and scanned",
                             {"sources": ["original"]}))
        if captured.get("refused"):
            gaps.append(_gap("inaccessible", "originals_store_refused", "source:original",
                             "the captured originals store refused this reader or could not "
                             "be read; none of its originals were searched",
                             {"sources": ["original"]}))
        for kind, count in sorted((captured.get("withheld") or {}).items()):
            if count:
                gaps.append(_gap(
                    "inaccessible", "original_not_openable", f"source:original:{kind}",
                    f"{count}{'+' if captured.get('cut') else ''} captured original(s) "
                    "match this query by file name but this reader cannot open them ("
                    + _WITHHELD_KIND_TEXT.get(kind, kind) + "); their names and text are "
                    "withheld", {"sources": ["original"]}))
        listed = list(listed) + list(captured.get("found") or [])
        bare = info["bare"]
        query_wanted = set(info["query_keys"])
        out = []
        from operating import mentions_disk
        disk = mentions_disk.for_dir(self.reader.derived_dir())
        original_deadline = time.monotonic() + ORIGINAL_SCAN_SECONDS
        for scanned, summary in enumerate(listed):
            if time.monotonic() >= original_deadline:
                gaps.append(_gap("unknown", "scan_cap", "source:original",
                                 f"the originals search did not finish: {len(listed) - scanned}"
                                 f" of {len(listed)} readable originals past its time were "
                                 "not read", {"sources": ["original"]}))
                break
            citation = summary.get("citation")
            if not isinstance(citation, str) or not _HANDLE.match(citation):
                continue
            filename = str(summary.get("filename") or "")
            name_hit = bool(tokens) and all(t in filename.casefold() for t in tokens)
            # A captured original's search already matched its stored text; an operator
            # original's text is read here (its store keeps no separate reading).
            captured_match = summary.get("match", False)
            needs_text = bool(wanted) or (bool(query) and not name_hit and (
                captured_match is False or captured_match == "text"))
            # Matched first on the text read without the bytes' re-hash; an original that
            # would be listed or named in a gap is read again with it, and decided again
            # on that text (``CitationReader.original_search_text``): none is served from
            # a text whose bytes were not re-hashed.
            text_view = self.reader.original_search_text(citation, actor) \
                if needs_text else None
            asked = (query, tokens, words, name_hit, wanted, query_wanted, bare, root)
            scan = self._original_scan(citation, filename, text_view, captured_match,
                                       asked, disk)
            if text_view is not None and text_view.get("bytes_checked") is False \
                    and (scan["listed"] or scan["capped"] is not None):
                # None (bytes gone or changed): decided with no text, as before
                text_view = self.reader.original_text(citation, actor)
                scan = self._original_scan(citation, filename, text_view, captured_match,
                                           asked, disk)
            mentions, text_hit = scan["mentions"], scan["text_hit"]
            for kind, value in scan["readings"]:
                bare["readings"].setdefault(kind, set()).add(value)
            if scan["capped"] is not None:
                capped.append(scan["capped"])
            if not scan["listed"]:
                continue
            snippet = mentions[0]["span"] if mentions else None
            if snippet is None and text_hit and not name_hit and text_view is not None:
                snippet = _text_snippet(citation, text_view, words, filename)
            title = _envelope(filename, citation) if filename else None
            out.append({"citation": citation, "kind": "original", "title": title,
                        "date": None, "snippet": snippet,
                        "mentions": mentions, "_order": (None, citation)})
        return out, gaps + capped_gaps(capped, "source:original", "original(s)")

    def _original_scan(self, citation: str, filename: str, text_view: Any,
                       captured_match: Any, asked: tuple, disk: Any) -> dict[str, Any]:
        """One original's text matched against a documents search
        (``_original_documents_in``; ``asked``: its query, tokens, content words, file-name
        hit, wanted and query keys, bare reading and root): the identifier ``mentions`` of
        the wanted keys, ``text_hit`` (the query's words), the bare-number ``readings`` it
        would add, ``capped`` (the gap of pages its extraction skipped, when nothing
        matched) and ``listed``. Changes nothing."""
        query, tokens, words, name_hit, wanted, query_wanted, bare, root = asked
        text_hit = captured_match == "text" if captured_match is not False else (
            text_view is not None and holds_words(
                words, filename, vocabulary(str(text_view.get("text") or ""))))
        mentions: list[dict[str, Any]] = []
        readings: list[tuple[str, str]] = []
        if text_view is not None and wanted:
            text = text_view.get("text") or ""
            pages = text_view.get("pages") or []
            for found in _text_mentions(text, disk):
                pair = (found["identifier_kind"], found["normalized"])
                if found["normalized"] is None:
                    continue
                read = bare is not None and (
                    self._key_matches(pair, found, query_wanted)
                    or self._twin_of(pair, bare["keys"]))
                if not (read or self._key_matches(pair, found, wanted)):
                    continue
                if read:
                    readings.append(pair)
                page_handle = _page_citation(citation, pages, found["start"])
                mention: dict[str, Any] = _with_normalized({
                    "identifier_kind": found["identifier_kind"],
                    "span": _envelope(text[found["start"]:found["end"]], page_handle),
                    "tier": "lead", "external_assertion": True},
                    found["identifier_kind"], str(found["normalized"]), page_handle)
                if root is not None:
                    mention["object_id"] = root
                mentions.append(mention)
        capped = None
        if wanted and not mentions and text_view is not None:
            # No match on the pages read is never absence from the pages not read.
            skipped = extraction_skipped(
                (text_view.get("view") or {}).get("extraction") or {})
            if skipped is not None:
                capped = skipped_gap(citation, skipped)
        by_root = root is None or bool(mentions)
        by_query = True
        if query:
            by_query = bool(mentions) if not tokens else (
                bool(mentions) or name_hit or text_hit)
        return {"mentions": mentions, "text_hit": text_hit, "readings": readings,
                "capped": capped, "listed": by_root and by_query}

    def _twin_of(self, pair: tuple[str, str], readings: Sequence[tuple[str, str]]) -> bool:
        same = getattr(self.base.grammar, "same_number", None)
        return same is not None and any(
            kind == pair[0] and self._same(same, kind, value, pair[1])
            for kind, value in readings)

    def _key_matches(self, pair: tuple[str, str], found: Mapping[str, Any],
                     wanted: set[tuple[str, str]]) -> bool:
        if pair in wanted:
            return True
        return any(key in wanted for key in self._search_keys(
            pair[0], pair[1], str(found.get("text") or "")))

    # ------------------------------------------------------------------ plx.read

    def read_unbounded(self, arguments: Mapping[str, Any], actor: Actor) -> dict[str, Any]:
        """``plx.read`` of already validated ``arguments`` (no paging arguments) before
        the output contract check and the size bound, for a host that pages the result
        itself (``operating/case_tools_host.PagedRead``). Raises ``ToolError`` and
        ``sqlite3.Error`` like the tool body."""
        return self._read(arguments, actor)


    def _marked(self, handle: str, read: Mapping[str, Any], actor: Actor
                ) -> dict[str, Any]:
        """``marked_read`` for the session reader's markings now, with the money profile
        of its reader's state (``CitationReader.state_dirs``, through any wrapper)."""
        state_dirs = reader_state_dirs(self.reader)
        return marked_read(handle, read, self.base.policy.held_markings(actor), state_dirs)

    def _read(self, arguments: Mapping[str, Any], actor: Actor) -> dict[str, Any]:
        handle = arguments["citation"]
        note_opened([handle])   # a stored plan run depends on every citation it read (``snapshot_reads``)
        scheme = _scheme(handle)
        page = arguments.get("page")
        if page is not None and scheme not in ("original", "sharepoint"):
            raise ToolError("page_not_applicable",
                            "page applies to original:// and sharepoint:// citations only",
                            "omit page, or read an original:// or sharepoint:// citation")
        max_chars = arguments.get("max_chars", DEFAULT_READ_CHARS)
        source = ot._source_of(handle)
        meta = self.base._meta(self.base._store_meta(), self.base.clock(),
                               {source} if source else ())
        base: dict[str, Any] = {"citation": handle, "gaps": [], "meta": meta}
        if self.reader is None:
            return dict(base, status="unresolvable",
                        gaps=[_gap("not_ingested", "source_not_configured", handle,
                                   "this host passed no citation reader")],
                        completeness={"complete": False, "truncated": False, "returned": 0,
                                      "reason": "source_not_configured"})
        held = self._held(actor)
        if self._document_withheld(handle, held):
            # a document whose search chunks carry a marking the reader lacks (a pay stub):
            # withheld as any other citation the reader may not read
            return dict(base, status="withheld", gaps=[],
                        completeness={"complete": False, "truncated": False, "returned": 0,
                                      "reason": "withheld"})
        read = self.reader.read(handle, actor, page=page)
        status = read.get("status")
        gaps = list(read.get("gaps") or [])
        if status in ("resolved", "changed_since") and _scheme(handle) in RAW_ROW_SCHEMES:
            read = self._marked(handle, read, actor)
            status = read.get("status")
        if status not in ("resolved", "changed_since"):
            status = "withheld" if status == "withheld" else "unresolvable"
            return dict(base, status=status, gaps=gaps[:MAX_GAPS],  # guard-ok: a resolution failure carries a handful of gaps, never near the cap
                        completeness={"complete": False, "truncated": False, "returned": 0,
                                      "reason": status})
        lineage = read.get("lineage")
        digest = read.get("digest")
        if not (isinstance(lineage, str) and _LINEAGE.match(lineage)) \
                or not (isinstance(digest, str) and _DIGEST.match(digest)):
            gaps.append(_gap("unknown", "lineage_or_digest_unknown", handle,
                             "the record resolved but its lineage or digest is not known; "
                             "it is not shown"))
            return dict(base, status="unresolvable", gaps=gaps[:MAX_GAPS],  # guard-ok: a resolution failure carries a handful of gaps, never near the cap
                        completeness={"complete": False, "truncated": False, "returned": 0,
                                      "reason": "lineage_unknown"})
        document = bool(read.get("document"))
        limit = self.limits["max_untrusted_text_chars"]
        fields: dict[str, Any] = {}
        wanted = arguments.get("field_path")
        # The citation the values were read at (a live changed_since: the current one).
        origin = read.get("values_citation") or handle
        for path, value in (read.get("fields") or {}).items():
            if wanted is not None and path != wanted and not path.startswith(wanted + "."):
                continue
            fields[path] = field_value(value, origin, path, document, limit)
        withheld = [path for path in read.get("withheld_fields") or ()
                    if wanted is None or path == wanted or wanted.startswith(path + ".")
                    or path.startswith(wanted + ".")]
        if withheld:
            # A marked value (or one repeating it) is withheld, never absent: whether the
            # record holds a value there is not said.
            gaps.append(_gap("inaccessible", "marking_withheld",
                             ", ".join(withheld),
                             "these fields carry a marking this reader does not hold (or "
                             "repeat the figure of one that does): they are not shown, and "
                             "whether they hold a value is not said"))
        if wanted is not None and wanted not in fields and wanted != read.get("content_field") \
                and not withheld:
            # The one field reader: absent only when the field was read and is empty or
            # missing; a column the reader does not mirror, or JSON text that does not
            # parse, is unknown (a trimmed field is never reported absent).
            got, value = wanted_field(read.get("fields") or {}, wanted)
            if got is True:
                fields[wanted] = field_value(value, origin, wanted, document, limit)
            elif value_state(got, value)["state"] == "absent":
                gaps.append(_gap("absent_in_source", "no_value", wanted,
                                 "the cited record has no such field"))
            else:
                gaps.append(_gap("unknown", got, wanted,
                                 "this reader cannot read that field of the cited record; "
                                 "absence from the source is not established"))
        result = dict(base, status=status, digest=digest, lineage=lineage)
        if read.get("current_citation") and status == "changed_since":
            result["current_citation"] = read["current_citation"]
        if read.get("stale"):
            result["stale"] = True
            if "captured_at" in read:
                result["captured_at"] = read["captured_at"]
            if isinstance(read.get("freshness_note"), str) and read["freshness_note"]:
                result["freshness_note"] = read["freshness_note"][:800]
        truncated = False
        content = read.get("content")
        if isinstance(content, str) and (wanted is None or wanted == read.get("content_field")):
            cut = len(content) > max_chars
            truncated = cut
            result["content"] = _envelope(content[:max_chars],
                                          read.get("content_citation") or handle,
                                          read.get("content_field"), limit, cut=cut)
        unread = text_not_extracted(read, handle, wanted)
        if unread is not None:
            # A file whose text was not extracted: never served as an empty text, and
            # never a complete read (what it says is unread, not absent).
            result.pop("content", None)
            gaps.insert(0, unread)
        if len(fields) > 400:
            fields, truncated = dict(list(fields.items())[:400]), True  # guard-ok: the truncated flag reaches completeness as max_chars
        if fields or "content" not in result:
            result["fields"] = fields
        if read.get("attachments") and wanted is None and page is None:
            listed = [a for a in read["attachments"] if not (
                isinstance(a, Mapping) and isinstance(a.get("citation"), str)
                and self._document_withheld(a["citation"], held))]
            if listed:
                result["attachments"] = listed
        result["gaps"] = gaps if len(gaps) <= MAX_GAPS else gaps[:MAX_GAPS - 1] + [
            _gap("unknown", "further_gaps_not_listed", handle,
                 f"{len(gaps) - MAX_GAPS + 1} further gap(s) arose on this read; "
                 f"the first {MAX_GAPS - 1} are listed")]
        result["completeness"] = _completeness(len(fields) + ("content" in result), None,
                                               truncated, "max_chars" if truncated else None,
                                               None)
        if unread is not None and not truncated:
            result["completeness"].update(complete=False, reason=TEXT_NOT_EXTRACTED)
        if page is not None and status == "resolved":
            # A page read cites that page: the citation it returns is the page's
            # (``#page=<n>``, the one the answer gate checks the page text of).
            from ontology.mentions import cited_page
            cited = read.get("content_citation")
            if isinstance(cited, str) and cited_page(cited)[1] == page:
                result["citation"] = cited
        if ot._envelope_bytes(result) > self.limits["max_result_bytes"] and "content" in result:
            text = result["content"]["untrusted_text"]
            while text and ot._envelope_bytes(result) > self.limits["max_result_bytes"]:
                text = text[:len(text) // 2]
                result["content"] = dict(result["content"], untrusted_text=text,
                                         truncated=True)
            result["completeness"] = _completeness(result["completeness"]["returned"], None,
                                                   True, "result_size", None)
        spans = read.get("content_pages") if "content" in result else None
        if spans:
            result = with_pages(result, covered_pages(
                read.get("content_citation") or handle, spans, 0,
                len(result["content"]["untrusted_text"])), self.limits["max_result_bytes"])
        return result


# --------------------------------------------------------------------------- pure helpers

TEXT_NOT_EXTRACTED = "text_not_extracted"
# The citations plx.read serves as raw source rows, whose value markings apply to the read
# (``EvidenceTools._marked``): Portal mirror rows and BC records (live or captured).
RAW_ROW_SCHEMES = ("api", "bc")
# The meetings capture's schemes (``integrations.capture_meetings.KINDS``).
MEETING_SCHEMES = ("calendar-event", "planner-task", "meeting-transcript")
# A live read of a file: its metadata, read now; its text is read from a capture only.
LIVE_METADATA_ONLY = "live_metadata_only"
# The mail capture relations of a file (whose text is extracted), not of a message body.
_MAIL_FILES = ("graph-mail.attachment", "graph-mail.containerMember")
# Text statuses of an attachment whose text a plx.read gives (integrations.capture_mail).
_TEXT_READ = frozenset({"extracted", "extracted_ocr"})


def _extraction_status(extraction: Mapping[str, Any]) -> str:
    """An original's extraction status as a reason: ``status`` with its first warning
    (``unsupported:unsupported_mime_type:image/heic``), ``unknown`` when unrecorded."""
    status = str(extraction.get("status") or "unknown")
    warnings = [str(w) for w in extraction.get("warnings") or () if w]
    return f"{status}:{warnings[0]}" if status != "extracted" and warnings else status


# The envelope of a live BC record (``integrations.bc_read.BusinessCentralReader._record``):
# the BC columns are its ``fields``; the others say where and which version it was read.
# ``content_sha256`` digests every column, so it is left out once one is withheld.
LIVE_BC_ENVELOPE = frozenset({"source", "environment", "company_id", "entity_set", "id",
                              "etag", "last_modified", "source_acl", "citation"})


def reader_state_dirs(reader: Any) -> tuple[str, ...]:
    """A reader's ``CitationReader.state_dirs``; for a reader that does not say, its
    ``runtime``'s state directory (``raw_markings.state_dirs_of``); none for no reader."""
    from ontology import raw_markings
    if reader is None:
        return ()
    said = getattr(reader, "state_dirs", None)
    if callable(said):
        return tuple(said())
    return raw_markings.state_dirs_of(getattr(reader, "runtime", None))


def marked_read(handle: str, read: Mapping[str, Any], held: Iterable[str],
                state_dirs: Iterable[Any] = ()) -> dict[str, Any]:
    """A reader's read (``CitationReader.read``) of a raw source row (a Portal mirror row,
    a live or captured BC record: ``RAW_ROW_SCHEMES``) as a reader holding ``held`` may
    open it, by the value markings ``plx.object`` applies to what is projected from it
    (``ontology.raw_markings``). Lacking a row marking (a bank account without finance):
    withheld, no field shown. Lacking a column's (a PO total without purchasing_prices):
    that column is left out, and so is every column repeating its figure (a twin); each
    is named in ``withheld_fields`` (with those an earlier pass withheld). A live BC
    record's columns are those of its ``row.fields``. A row citation whose relation the
    handle does not name is withheld (fail closed). Any other read, or one that did not
    resolve, is returned as it is."""
    from ontology import raw_markings
    if read.get("status") not in ("resolved", "changed_since") \
            or _scheme(handle) not in RAW_ROW_SCHEMES:
        return dict(read)
    withheld_read = {"status": "withheld", "gaps": []}
    found = raw_markings.handle_relation(handle)
    if found is None:
        return withheld_read
    source, relation = found
    held = frozenset(held)
    if not raw_markings.relation_markings(source, relation, None, state_dirs).row <= held:
        return withheld_read
    values = dict(read.get("fields") or {})
    hidden = set(read.get("withheld_fields") or ())
    live = source == raw_markings.BC and isinstance(values.get("row.fields"), Mapping) \
        and "row.entity_set" in values
    if live:
        columns = dict(values["row.fields"])
        withheld = raw_markings.withheld_columns(source, relation, columns, held, None,
                                                 state_dirs)
        if withheld is None:
            return withheld_read
        if withheld:
            values["row.fields"] = {k: v for k, v in columns.items() if k not in withheld}
            values.pop("row.content_sha256", None)
            hidden |= {f"row.fields.{column}" for column in withheld}
        unknown = [path for path in values if str(path).split(".")[0] != "row"
                   or str(path).split(".")[1] not in LIVE_BC_ENVELOPE | {"fields",
                                                                         "content_sha256"}]
        for path in unknown:   # an envelope field no reader named: never shown
            values.pop(path)
            hidden.add(str(path))
        return {**read, "fields": values, "withheld_fields": sorted(hidden)}
    rows: dict[str, dict[str, Any]] = {}
    for path, value in values.items():
        parts = str(path).split(".")
        cut = 3 if parts[0] == "rows" else 2
        if len(parts) < cut:
            return withheld_read   # a field of no column: never shown
        prefix, column = ".".join(parts[:cut - 1]), parts[cut - 1]
        row = rows.setdefault(prefix, {})
        row[column] = value if len(parts) == cut else [row.get(column), value]
    for prefix, row in rows.items():
        withheld = raw_markings.withheld_columns(source, relation, row, held, None,
                                                 state_dirs)
        if withheld is None:
            return withheld_read
        hidden |= {f"{prefix}.{column}" for column in withheld}

    def column_of(path: str) -> str:
        return ".".join(path.split(".")[:3 if path.startswith("rows.") else 2])  # guard-ok: field-path prefix shape, not content

    return {**read, "fields": {path: value for path, value in values.items()
                               if column_of(str(path)) not in hidden},
            "withheld_fields": sorted(hidden)}


def text_not_extracted(read: Mapping[str, Any], handle: str, wanted: str | None
                       ) -> dict[str, Any] | None:
    """The ``text_not_extracted`` gap of a reader's file read (``read``: it states the
    file's ``text_status``) that holds no text (none, or only white space) where its text
    was asked for (no ``field_path``, or the content field), else None. The reason is the
    reader's status: ``unsupported`` (a type no extractor reads), ``ocr_pending``,
    ``exceeds_bound``, ``failed`` and so on. A reader that states no ``text_status`` (a
    record, a message body) is never a file whose text was not extracted."""
    status = read.get("text_status")
    content = read.get("content")
    if not read.get("document") or not isinstance(status, str) or (
            wanted is not None and wanted != read.get("content_field")) or (
            isinstance(content, str) and content.strip()):
        return None
    if status.startswith("extracted"):   # read, yet nothing of it (or of this page) is text
        status = "no_text"
    return _gap("not_ingested", TEXT_NOT_EXTRACTED, handle,
                f"no text was extracted from this file ({status}): what it says is "
                "unread, not absent; its fields are its metadata only")


def skipped_gap(subject: str, skipped: Mapping[str, Any]) -> dict[str, Any]:
    """The typed partial-text gap of a reading capped by pages (``skipped_by_cap``:
    ``first_page``, ``last_page``, ``limit``)."""
    first, last = skipped.get("first_page"), skipped.get("last_page")
    pages = f"pages {first}-{last}" if first is not None else "pages past the page cap"
    read = f"pages 1-{first - 1}" if isinstance(first, int) else "its first pages"
    return _gap("not_ingested", "skipped_by_cap", subject,
                f"{pages} of this file are past the extraction's page cap and were not "
                f"read: its text is {read} only, never the whole file, and nothing on "
                "the pages not read is searched or shown")


def capped_gaps(capped: Sequence[dict[str, Any]], scope: str, what: str
                ) -> list[dict[str, Any]]:
    """The ``skipped_by_cap`` gaps of a search's files read on their first pages only that
    did not match: the first ``CAPPED_LISTED`` by name, the rest counted in one gap."""
    out = list(capped[:CAPPED_LISTED])  # guard-ok: the rest are counted in one further gap, stated plainly
    if len(capped) > CAPPED_LISTED:
        out.append(_gap("not_ingested", "skipped_by_cap", scope,
                        f"{len(capped) - CAPPED_LISTED} further {what} you may see were "
                        "read on their first pages only (the page cap): identifiers on "
                        "their pages not read were not searched"))
    return out


@functools.lru_cache(maxsize=1)
def compact_date_columns() -> frozenset[tuple[str, str]]:
    """(relation, column) of every Portal mirror column the ontology schema reads with its
    ``yyyymmdd_date`` parser (Sage's compact dates, ``ontology/project.py``), as a
    property or an event time; none when the schema does not load (values shown as held)."""
    try:
        from ontology.schema import load_schema
        schema = load_schema()
    except Exception:  # noqa: BLE001 - no schema: every value is shown as the source holds it
        return frozenset()
    sources = [source for spec in schema.object_types.values()
               for prop in spec.get("properties") or () for source in prop.get("sources") or ()]
    sources += [event["time"] for event in schema.event_types.values()
                if isinstance(event.get("time"), Mapping)]
    out = set()
    for source in sources:
        if source.get("parser") != "yyyymmdd_date" or not source.get("path"):
            continue
        _type, binding = schema.bindings.get(source.get("binding"), (None, {}))
        if binding.get("source") == "portal_api" and binding.get("relation"):
            out.add((binding["relation"], source["path"]))
    return frozenset(out)


_COMPACT_DATE = re.compile(r"(\d{4})(\d{2})(\d{2})")


def compact_date(value: Any, handle: str, path: str) -> str | None:
    """The ISO date (``2018-07-10``) a Portal mirror row's compact date (``20180710``) is,
    when the schema reads its column as one (``compact_date_columns``), else None (a zero
    date, Sage's empty one, and anything not a calendar day stay as held)."""
    if not (isinstance(handle, str) and handle.startswith("api://")) \
            or isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    relation = handle[len("api://"):].split("/", 1)[0]
    parts = path.split(".")
    column = (parts[1] if len(parts) == 2 and parts[0] == "row" else
              parts[2] if len(parts) == 3 and parts[0] == "rows" else None)
    if column is None or (relation, column) not in compact_date_columns():
        return None
    match = _COMPACT_DATE.fullmatch(str(value).strip())
    if match is None:
        return None
    try:
        return dt.date(int(match[1]), int(match[2]), int(match[3])).isoformat()
    except ValueError:
        return None


def field_value(value: Any, handle: str, path: str, document: bool, limit: int) -> Any:
    """A row value in the plx.read ``fields`` shape. Numbers, booleans and nulls of a
    structured row stay typed (numbers as Decimal text); every string, every nested
    value and every field of a document citation is an untrusted_text envelope. A column
    the schema reads as a compact date (Sage's ``20180710``) is shown as its ISO date, as
    the projection reads it (``compact_date``): a claim of that date holds on the cell
    (``claim_checks``), and a reply never states the compact form."""
    field_path = path if ot._FIELD_PATH.match(path) else None
    if value is None or isinstance(value, bool) and not document:
        return value
    iso = compact_date(value, handle, path)
    if iso is not None:
        return _envelope(iso, handle, field_path, limit)
    if document:
        text = value if isinstance(value, str) else json.dumps(value, sort_keys=True,
                                                               default=str)
        return _envelope(text, handle, field_path, limit)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        try:
            text = format(Decimal(repr(value)).normalize(), "f")
        except InvalidOperation:
            return _envelope(repr(value), handle, field_path, limit)
        return text if _DECIMAL.match(text) else _envelope(repr(value), handle,
                                                           field_path, limit)
    if isinstance(value, str):
        return _envelope(value, handle, field_path, limit)
    return _envelope(json.dumps(value, sort_keys=True, default=str), handle, field_path,
                     limit)


def wanted_field(fields: Mapping[str, Any], path: str) -> tuple[bool | str, Any]:
    """``capability_guards.read_field`` of ``path`` (``row.col`` or ``row.col.key``, also
    ``key.`` and ``rows.N.``) over the row the reader returned, whose columns are the
    ``fields`` under the same prefix."""
    parts = path.split(".")
    prefix = ".".join(parts[:2 if parts[0] == "rows" else 1]) + "."  # guard-ok: field-path prefix shape, not content
    row = {name[len(prefix):]: value for name, value in fields.items()
           if name.startswith(prefix) and "." not in name[len(prefix):]}
    column, *keys = path[len(prefix):].split(".")
    got, value = read_field(row, f"{column}.{keys[0]}" if keys else column)
    for key in keys[1:]:
        if got is not True:
            break
        if not isinstance(value, Mapping):
            return "json_not_object", None
        if key not in value:
            return False, None
        value = value[key]
    return got, value


def _reading_gap(query: str, readings: Mapping[str, set[str]], sources: Sequence[str]
                 ) -> dict[str, Any]:
    """The kinds a bare query was read as, each with how many distinct stored values the
    reader may see hold it (the values themselves are in the documents' typed mentions;
    a free-format kind's value is source text, never put in a gap bare). Two or more
    readings are ``ambiguous_identifier``: none is chosen. A reading counts where a record
    the reader may see holds it, so its documents may be hidden from the reader or lie
    outside the requested sources: the gap says only what was listed."""
    kinds = sorted(readings)
    named = ", ".join(f"{kind} ({len(readings[kind])} value"
                      f"{'' if len(readings[kind]) == 1 else 's'})"
                      for kind in kinds[:MAX_READINGS])  # guard-ok: stated plainly how many more kinds follow
    if len(kinds) > MAX_READINGS:
        named += f" and {len(kinds) - MAX_READINGS} more kind(s)"
    count = sum(len(values) for values in readings.values())
    subject = f"query:{' '.join(query.split())}"
    if count == 1:
        return _gap("unknown", "identifier_reading", subject,
                    f"the unlabelled query was read as {named}, the only identifier "
                    "reading that a record or original visible to this reader holds; a "
                    "label names the kind")
    return _gap("unknown", "ambiguous_identifier", subject,
                f"the unlabelled query reads as {count} identifiers visible to this reader: "
                f"{named}; listed are each reading's documents this reader may see in the "
                f"requested sources ({', '.join(sources)}), and none is chosen; "
                "a label names the kind")


def _scope_apart(scopes: Mapping[tuple[str, str, str], tuple[Any, str, Any]],
                 root: Mapping[str, Any], other: Mapping[str, Any]) -> dict[str, Any] | None:
    """The ``identity_scope`` feature keeping two records that share a value of a kind
    unique only within a scope apart (``ot.identity_scopes``: a customer PO per customer),
    or None when neither kind is scoped or both name one identity. ``agrees`` false: two
    scope values of one scope space (two customers of one system); null: either names no
    identity (no scope value, field or a withheld one) or the scopes are two systems'
    columns, never compared. Only a pair kept apart (false) is never an
    ``ambiguous_identity``: identity review never spans two customers; a pair whose
    customers are unknown or not comparable stays a question for a person."""
    mine = scopes.get((root["object_id"], root["l1_handle"], root["field_path"]))
    theirs = scopes.get((other["object_id"], other["l1_handle"], other["field_path"]))
    if mine is None and theirs is None:
        return None
    left, right = (mine or (None,))[0], (theirs or (None,))[0]
    if left is not None and left == right:
        return None
    same_space = left is not None and right is not None and left[0] == right[0]
    return {"feature": ontology_tools_policy.SCOPE_FEATURE, "agrees": False if same_space else None}


def _cite(row: Mapping[str, Any]) -> dict[str, Any] | None:
    if not (_HANDLE.match(row["l1_handle"] or "") and ot._FIELD_PATH.match(row["field_path"] or "")
            and _DIGEST.match(row["digest"] or "") and _LINEAGE.match(row["lineage"] or "")):
        return None
    return {"l1_handle": row["l1_handle"], "field_path": row["field_path"],
            "digest": row["digest"], "lineage": row["lineage"]}


# Words a document search never requires a document to hold: question and function words
# a natural-language query carries ("which rules does the proposal put to Vince").
STOP_WORDS = frozenset({
    "about", "after", "and", "any", "are", "before", "but", "can", "could", "did", "does",
    "for", "from", "get", "had", "has", "have", "her", "his", "how", "into", "its", "our",
    "put", "say", "says", "she", "should", "than", "that", "the", "their", "them", "then",
    "there", "these", "they", "this", "those", "was", "were", "what", "when", "where",
    "which", "who", "whom", "whose", "why", "will", "with", "would", "you", "your"})
# A query of at least this many words that no document holds whole is searched again with
# at most RELAX_MAX_PASSES rarest words left out in turn (``partial_word_match``), bounded
# by RELAX_TOTAL_SECONDS / RELAX_PASS_SECONDS so long prose queries never stall on PG.
RELAX_MIN_WORDS = 3
RELAX_MAX_PASSES = 3
# Raised to fit, all
# together, inside plx.documents' own 40 s listed limit for the agents that keep one
# (``call_limits.LIMITS``; the Ask's plx.search reads it in process, unlimited) and the 75 s
# documents leg of plx.search: 12-04 2.5 / 3.5 / 6 / 8 s.
# Each a hang guard: it only stops a stuck read, and a gap names the source it stopped.
RELAX_PASS_SECONDS = 5.0
RELAX_TOTAL_SECONDS = 7.0
TEXT_SCAN_SECONDS = 15.0
ORIGINAL_SCAN_SECONDS = 15.0


# The whole mention list of each document a ``plx.documents`` call summarised, by citation,
# while a host that adds mentions of its own holds it (``full_mentions_kept``).
_FULL_MENTIONS: contextvars.ContextVar[dict[str, list[dict[str, Any]]] | None] = \
    contextvars.ContextVar("plx_full_mentions", default=None)


@contextlib.contextmanager
def full_mentions_kept() -> Iterable[dict[str, list[dict[str, Any]]]]:
    """Within it, ``summarise_mentions`` keeps each document's whole mention list (by
    citation) so a host adding the mentions of its own captures merges them with all of
    them (``case_tools_host._with_mentions``), never only the ones shown."""
    kept: dict[str, list[dict[str, Any]]] = {}
    token = _FULL_MENTIONS.set(kept)
    try:
        yield kept
    finally:
        _FULL_MENTIONS.reset(token)


def held_mentions() -> Mapping[str, list[dict[str, Any]]]:
    """The whole mention lists ``full_mentions_kept`` holds now, by citation (none
    outside it)."""
    return _FULL_MENTIONS.get() or {}


def _mention_key(mention: Mapping[str, Any]) -> tuple[Any, ...]:
    span = mention.get("span") if isinstance(mention.get("span"), Mapping) else {}
    origin = span.get("origin") if isinstance(span.get("origin"), Mapping) else {}
    return (mention.get("identifier_kind"), mention.get("normalized"),
            mention.get("object_id"), origin.get("citation"), origin.get("field_path"),
            span.get("untrusted_text"))


def summarise_mentions(document: Mapping[str, Any], offset: int = 0) -> dict[str, Any]:
    """``document`` with its mentions summarised: duplicates dropped (the same identifier,
    object, cited field and span), ordered one per identifier first, ``MENTIONS_SHOWN``
    of them shown from ``offset``, and, when more exist or a later window is asked for, a
    ``mention_summary``: the ``total``, the ``offset`` shown from, the count per
    identifier kind, the identifiers by count (at most ``MAX_SUMMARY_IDENTIFIERS``, of
    ``identifiers_total``) and ``next_mention_offset`` (the same call with it as
    ``mention_offset`` shows the next ones; None after the last). Counts are of this
    reader's mentions only (the list given is already permission-trimmed)."""
    unique: dict[tuple[Any, ...], dict[str, Any]] = {}
    for mention in document.get("mentions") or ():
        if isinstance(mention, Mapping):
            unique.setdefault(_mention_key(mention), dict(mention))
    whole = list(unique.values())
    kept = _FULL_MENTIONS.get()
    if kept is not None and isinstance(document.get("citation"), str):
        kept[document["citation"]] = whole
    first, rest, named = [], [], set()
    for mention in whole:
        pair = (mention.get("identifier_kind"), mention.get("normalized"))
        (rest if pair in named else first).append(mention)
        named.add(pair)
    ordered = first + rest
    out = {key: value for key, value in document.items() if key != "mention_summary"}
    if len(ordered) <= MENTIONS_SHOWN and not offset:
        return dict(out, mentions=ordered)
    window = ordered[offset:offset + MENTIONS_SHOWN]
    return dict(out, mentions=window,
                mention_summary=_mention_summary(ordered, offset, len(window)))


def _mention_summary(ordered: Sequence[Mapping[str, Any]], offset: int, shown: int
                     ) -> dict[str, Any]:
    """The ``mention_summary`` of a document's whole mention list (``summarise_mentions``)
    whose ``shown`` mentions from ``offset`` are listed."""
    pairs = [(m.get("identifier_kind"), m.get("normalized")) for m in ordered]
    counts = Counter(pairs)
    place = {pair: at for at, pair in reversed(list(enumerate(pairs)))}
    top = sorted(counts, key=lambda pair: (-counts[pair], place[pair]))
    kinds = Counter(str(kind) for kind, _ in pairs)
    after = offset + shown
    return {"total": len(ordered), "offset": offset,
            "by_kind": dict(sorted(kinds.items())[:MAX_SUMMARY_IDENTIFIERS]),  # guard-ok: paged with mention_offset; identifiers_total counts them all
            "identifiers": [{"identifier_kind": kind, "normalized": normalized,
                             "count": counts[(kind, normalized)]}
                            for kind, normalized in top[:MAX_SUMMARY_IDENTIFIERS]],  # guard-ok: paged with mention_offset; identifiers_total counts them all
            "identifiers_total": len(counts),
            "next_mention_offset": after if after < len(ordered) else None}


def kept_mentions(document: Mapping[str, Any], keep: int) -> dict[str, Any]:
    """``document`` showing only its first ``keep`` mentions (a page over the response
    bound); a summarised one's next offset moved back to the first one no longer shown, so
    paging skips none."""
    shown = list(document.get("mentions") or ())
    if keep >= len(shown):
        return dict(document)
    summary = document.get("mention_summary")
    if not isinstance(summary, Mapping):
        # Few mentions, all shown: cut as they are (the page's mentions_trimmed gap says
        # so); a summary would grow the answer it is trimming.
        return dict(document, mentions=shown[:keep])
    return dict(document, mentions=shown[:keep],
                mention_summary=dict(summary, next_mention_offset=summary["offset"] + keep))


def _text_mentions(text: Any, disk: Any = None) -> Sequence[Mapping[str, Any]]:
    """``ontology.mentions.extract(text)``, remembered by the text's SHA-256 and the
    identifier grammar it ran with. A pure function of the text: a documents search
    reads the same originals' texts on every call, and the extraction was most of its
    cost. Nothing about a reader is in the key or the result (each call still opens
    the text through its own gate first). An extraction that raises is not remembered
    and raises to the caller as before. Least recently used out first past
    ``TEXT_MENTIONS_BOUND`` mentions. ``disk`` (``operating.mentions_disk.MentionsDisk``):
    also kept between processes, since every Ask session's hosts start cold."""
    global _MENTIONS_HELD
    from ontology.mentions import extract
    if not isinstance(text, str) or not text:
        return extract(text)
    digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
    key = (id(identifiers.schema()), len(text), digest)
    with _MENTIONS_LOCK:
        found = _MENTIONS.get(key)
        if found is not None:
            _MENTIONS.move_to_end(key)
            return found
    found = disk.get(digest) if disk is not None else None
    if found is None:
        found = tuple(extract(text))
        if disk is not None:
            disk.put(digest, found)
    with _MENTIONS_LOCK:
        if key not in _MENTIONS:
            _MENTIONS[key] = found
            _MENTIONS_HELD += 1 + len(found)
        while _MENTIONS_HELD > TEXT_MENTIONS_BOUND and len(_MENTIONS) > 1:
            _MENTIONS_HELD -= 1 + len(_MENTIONS.popitem(last=False)[1])
    return found


_MENTIONS: OrderedDict[tuple, tuple] = OrderedDict()
_MENTIONS_LOCK = threading.Lock()
_MENTIONS_HELD = 0


def _content_words(tokens: Sequence[str]) -> list[str]:
    """The query words a document must hold: ``tokens`` without ``STOP_WORDS`` (all of them
    when every word is one), each once."""
    kept = [t for t in tokens if t.casefold() not in STOP_WORDS]
    return list(dict.fromkeys(kept or tokens))


def _window(text: Any, token: str, handle: str, field_path: str) -> dict[str, Any] | None:
    if not isinstance(text, str):
        return None
    at = text.casefold().find(token.casefold())
    start = max(0, at - MENTION_SNIPPET_CHARS // 2) if at >= 0 else 0
    piece = text[start:start + MENTION_SNIPPET_CHARS]
    return _envelope(piece, handle, field_path, cut=len(piece) < len(text))


def _text_snippet(citation: str, text_view: Mapping[str, Any], words: Sequence[str],
                  filename: str) -> dict[str, Any] | None:
    """The window of an original's extracted text around its first query word the file
    name does not hold, cited to the page holding it."""
    text = str(text_view.get("text") or "")
    folded, name = text.casefold(), filename.casefold()
    for word in words:
        if word in name:
            continue
        found = re.search(r"(?<![^\W_])" + re.escape(word), folded)
        if found is None:
            continue
        start = max(0, found.start() - MENTION_SNIPPET_CHARS // 2)
        piece = text[start:start + MENTION_SNIPPET_CHARS]
        handle = _page_citation(citation, text_view.get("pages") or [], found.start())
        return _envelope(piece, handle, cut=len(piece) < len(text))
    return None


def covered_pages(citation: str, pages: Sequence[Any], start: int, end: int
                  ) -> list[dict[str, Any]]:
    """The pages of an extraction's text (``pages``: ``page``, ``start``, ``end`` offsets
    into it) that the returned slice ``[start, end)`` of it overlaps, each with its page
    citation (``#page=<n>``, ``&page=<n>`` after an extraction pin): ``page``,
    ``page_citation``, and the page's own ``offset`` and ``chars`` in the whole text. A
    page with no text, or a span that is not a well-formed one, is never listed (no
    citation of a page whose text was not returned)."""
    out: list[dict[str, Any]] = []
    sep = "&" if "#" in citation else "#"
    for page in pages:
        if not isinstance(page, Mapping):
            continue
        number, first, last = page.get("page"), page.get("start"), page.get("end")
        if not all(isinstance(v, int) and not isinstance(v, bool)
                   for v in (number, first, last)) or number < 1 or not 0 <= first < last:
            continue
        if first < end and start < last:
            out.append({"page": number, "page_citation": f"{citation}{sep}page={number}",
                        "offset": first, "chars": last - first})
    return out


def with_pages(result: dict[str, Any], pages: list[dict[str, Any]], max_bytes: int,
               *, cut_text: bool = True) -> dict[str, Any]:
    """``result`` with ``pages`` (``covered_pages``) added, as many as fit ``max_bytes``
    after the text, which keeps its place. When not all fit, the first that do are listed
    and a ``page_citations_cut`` gap names the first page left out, never a silent cut:
    with a full gap list it is merged into the last gap (that gap is kept); when even
    the gap with no page listed does not fit, the text is cut to make room for it
    (``cut_text``; else that answer is returned too large, for the caller to shrink)."""
    if not pages:
        return result
    whole = dict(result, pages=pages)
    if ot._envelope_bytes(whole) <= max_bytes:
        return whole

    def fitted(count: int) -> dict[str, Any]:
        first = pages[count]
        detail = (f"the page citations from page {first['page']} on did not fit this "
                  "answer; read the original with page, or with text_offset past the "
                  "pages listed")
        gaps = list(result.get("gaps") or [])
        if len(gaps) < MAX_GAPS:
            gaps.append(_gap("unknown", "page_citations_cut",
                             first["page_citation"], detail))
        else:
            # A full list: the last gap stays, and says the cut too.
            kept = dict(gaps[MAX_GAPS - 1])
            also = f"; also, {detail}"
            kept["detail"] = str(kept.get("detail") or "") + also
            gaps = gaps[:MAX_GAPS - 1] + [kept]
        out = dict(result, gaps=gaps)
        if count:
            out["pages"] = pages[:count]
        return out

    bare = fitted(0)
    if ot._envelope_bytes(bare) > max_bytes and not cut_text:
        return bare
    if ot._envelope_bytes(bare) > max_bytes:
        # No room even for the gap: cut the text (said truncated) until the gap fits.
        content = result.get("content")
        text = content.get("untrusted_text") if isinstance(content, dict) else None
        while isinstance(text, str) and text and ot._envelope_bytes(bare) > max_bytes:
            text = text[:max(0, len(text) - 512)]
            bare = dict(bare, content=dict(content, untrusted_text=text, truncated=True))
        if "content" in bare:
            bare["completeness"] = _completeness(
                bare["completeness"]["returned"], None, True, "result_size", None)
        return bare
    low, high = 0, len(pages) - 1          # the largest count that fits with its gap
    while low < high:
        mid = (low + high + 1) // 2
        if ot._envelope_bytes(fitted(mid)) <= max_bytes:
            low = mid
        else:
            high = mid - 1
    return fitted(low)


def _page_citation(citation: str, pages: Sequence[Mapping[str, Any]], offset: int) -> str:
    """The page citation of the page holding ``offset`` in an extraction's text."""
    for page in pages:
        if isinstance(page, Mapping) and page.get("start", 0) <= offset < page.get("end", 0):
            sep = "&" if "#" in citation else "#"
            return f"{citation}{sep}page={page.get('page')}"
    return citation


def _prioritize(documents: Sequence[dict[str, Any]], query: Any) -> Any:
    """Each document's authority prior (``_prior``, ``operating.search.authority``):
    a use-case catalog document, a captured original and a title naming an identifier
    the query names up, automated or unreplied mail (``_signals``, ``_mail_signals``)
    down, plus ``relevance`` / its hybrid rank (PLX_SEARCH=hybrid). The rule, or None
    when the weights cannot be read (every prior 0: the date order, said by a gap)."""
    from operating.search import authority as au
    try:
        rule = au.load()
    except Exception:  # noqa: BLE001 - unreadable weights: date order, stated by the caller
        for doc in documents:
            doc["_prior"] = 0.0
        return None
    catalog = au.catalog_keys()
    wanted = au.query_identifiers(query)
    for doc in documents:
        signals = list(doc.get("_signals") or ())
        key = au.document_key(doc.get("citation"))
        # A document hybrid search alone found is ordered by its rank: another use
        # case's map that only reads alike is never lifted above the matches.
        boost = not doc.get("_ranked_only")
        if boost and key is not None and key in catalog:
            signals.append("use_case_document")
        if boost and doc.get("kind") == "original":
            signals.append("captured_original")
        title = doc.get("title")
        if au.names_identifier(title.get("untrusted_text") if isinstance(title, Mapping)
                               else title, wanted):
            signals.append("identifier_in_title")
        rank = doc.get("_rank")
        relevance = rule.relevance / rank if isinstance(rank, int) and rank > 0 else 0.0
        doc["_prior"] = (rule.prior(signals) + relevance
                         + rule.word_share * min(float(doc.get("_words") or 0.0), 1.0))
    return rule


def _within(domain: str, parent: str) -> bool:
    """Whether ``domain`` is ``parent`` or one of its subdomains."""
    return domain == parent or domain.endswith("." + parent)


def _document_order(doc: Mapping[str, Any]) -> tuple:
    """The authority prior first (``_prior``, ``_prioritize``: it carries hybrid search's
    relevance order when PLX_SEARCH=hybrid ranked the document), then the newest first,
    then the citation; documents of equal prior keep the date order."""
    moment, handle = doc.get("_order") or (None, doc["citation"])
    stamp = -moment.timestamp() if moment is not None else float("inf")
    return (-doc.get("_prior", 0.0), stamp, handle)


# --------------------------------------------------------------------------- host wiring

def tool_specs(contracts: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """MCP tool listings (name, description, inputSchema) for these tools."""
    contracts = contracts or ot.load_contracts()
    return [{"name": name, "description": contracts["tools"][name]["description"],
             "inputSchema": ontology_tools_results._inline_defs(contracts["tools"][name]["input"], contracts),
             "annotations": {"readOnlyHint": True}}
            for name in TOOL_NAMES]


def register(tool_table: MutableMapping[str, dict[str, Any]], tools: EvidenceTools) -> None:
    """Add the three tools to a case host's tool table (as L8's ``register``)."""
    for spec in tool_specs(tools.contracts):
        name = spec["name"]
        if name in tool_table:
            raise ValueError(f"tool already registered: {name}")
        tool_table[name] = dict(spec, handler=(lambda arguments, actor, _n=name:
                                               tools.call(_n, arguments, actor)))


__all__ = ["CitationReader", "EvidenceTools", "PAGING_ARGUMENTS", "RuntimeCitations",
           "TOOL_NAMES", "field_value", "register", "tool_specs", "wanted_field"]
