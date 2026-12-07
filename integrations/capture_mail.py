"""Versioned mail capture (L1): Graph delta paging into Workbench state.

The Workbench may
read every mailbox in its capture scope and keep everything it captures --
message metadata, text bodies, attachment metadata and attachment bytes -- in
its own capture store under the configured Workbench state directory. Nothing
captured goes to Git, logs or source records. Who may *see* a captured
mailbox is decided again on every read, per reader (``LiveSourceAudience``
over the mailbox identity set recorded at capture plus the derived owner ACL):
a mailbox withheld from an actor yields no rows, no counts and no completeness
entry, exactly like a mailbox that was never captured.

Reads (all GET, through ``integrations.graph_read.GraphMailReader`` and so the
one ``live_source_guard`` client):

* ``message_delta`` per configured folder: ``$select`` projection, a
  ``receivedDateTime ge`` window fixed at the start of the first round
  (default 90 days), no page cap. After every page the next cursor is stored,
  so an interrupted run resumes mid-round; the round's ``@odata.deltaLink``
  is stored and the next run reads only the changes since it. A folder is
  ``complete`` only when its latest round reached a deltaLink (and, with
  ``history`` all, its history below).
* Every folder (scope ``folders`` ``"all"``): the mailbox's folder tree is listed when
  a run opens it (``GraphMailReader.list_folders``, ids and item counts, kept for
  ``FOLDER_RELIST_SECONDS``); each folder is its own unit with its own cursors, an
  empty one that holds no captured mail is skipped until a listing counts mail in it,
  and a listing that fails leaves the mailbox incomplete
  (``folder_listing_incomplete``).
* History (scope ``history`` ``"all"``): once a folder's windowed round reached its
  deltaLink, the mail older than the window is read newest first
  (``GraphMailReader.message_pages``: ``receivedDateTime lt`` the window's start,
  ``$orderby receivedDateTime desc``), resuming by its own stored cursor
  (``backfill_next_url``) until it reaches the end (``backfill_status`` complete).
  That older mail has no delta: a later change to it is not followed.
* Graph's own counts (AUD-09, ``MailCapture._coverage``): after a run's rounds each
  listed folder whose capture is done is compared with its listing's
  ``totalItemCount`` (``folder_coverage``); one short by ``COVERAGE_SHORT_SHARE`` and
  ``COVERAGE_SHORT_MIN`` is re-listed whole (``message_pages`` up to the re-list's start,
  its own cursor, ``RELIST_SECONDS``/``RELIST_PAGES`` a run), which stores what the
  store lacks (e.g. old mail moved into a folder after its history was read: no delta
  reports it) and records per folder what explains the rest (an excluded person's mail,
  items Graph counts but never lists, ...). Its delta and history cursors are never
  touched. ``completeness`` and ops_health ``capture_mail_coverage`` report it.
* For a new or changed message version: the message with its text body
  (expected in the same folder), its attachment list (paged through
  ``@odata.nextLink`` up to a hard cap, ``MAX_ATTACHMENTS_LISTED``) and the
  bytes of every file attachment up to Graph's 20 MB limit, pinned by SHA-256
  and stored content-addressed. A listing cut at the cap is recorded on the
  version (``attachments_status: truncated``): later runs list it again even
  when its changeKey is unchanged, and its folder, mailbox and run are not
  complete while any current version holds that state. A listing still cut at
  the hard cap after two re-lists becomes ``truncated_capped``: it is no longer
  re-listed (no recurring repair cost) but still keeps the folder incomplete.
* Attachment bytes are verified against Graph's metadata by size only (Graph
  publishes no hash for mail attachments): the decoded bytes must stay within the
  reported size, and the attachment read must report the same size as the listing
  did. The SHA-256 the bytes are pinned by is a store-integrity check (the stored
  blob must still hash to it), not a comparison with the source. A failed check is
  a recorded outcome, never silent and never a crash: the attachment is kept as
  metadata with ``content_status`` ``mismatch:sha256`` or ``mismatch:size``,
  retried by later runs, and its folder is ``incomplete`` (reason
  ``attachment_bytes_mismatch``) while a current version holds one.
* Attachment text (``text_status``, ``text_sha256``): captured bytes are read once at
  capture through the one text path of captured files (``integrations.captured_text``,
  as for SharePoint files): a scanned PDF's pages are OCR-read locally when this host
  has an engine and the OCR text is pinned by SHA-256, so every reader (mentions, typed
  fields, ``resolve``) cites that one reading. With ``defer_ocr`` (the host's and the
  CLI's :data:`PRODUCTION`) a scan is stored at once with its text layer as
  ``ocr_pending`` and OCR-read beside the capture (``_OcrQueue``), never holding it. Without an engine a scan is
  ``ocr_unavailable``; a later round on a host with one re-reads the stored bytes
  (bounded per round, no source read), as for attachments captured before text was.
  A re-read is a new immutable version of the attachment's text
  (``attachment_text_versions``: ``fill_text`` appends, never rewrites): the earlier
  reading and its citation stay (``resolve(..., text_version=n)``), the newest is the
  current one, and OCR text stays review-grade (``extracted_ocr``). A failure from
  before OCR tool exits were typed by tool is read again once.
* Throttling: each GET has the guard's bounded retry (``BoundedBackoff``,
  ``Retry-After`` up to its cap); a page that still answers 429/50x waits
  ``throttle_waits`` and resumes from the stored cursor; after the last wait
  the folder stops ``incomplete`` with reason ``throttled`` and the next run
  resumes. An expired delta token (HTTP 410) restarts the round.

Versions (R8, ``as_known_at``): one row per captured message version, keyed by
its L1 handle -- the same ``graph-mail://<mailbox>/<message>@<changeKey>``
citation the GET-only reader mints and ``operating/claim_checks.py`` accepts
(field paths ``row.<field>``). ``recorded_at`` is when this store first
captured the version, ``superseded_at`` when a later version or a delta
``@removed`` replaced it; superseded versions are kept. A version listed
again after it stopped being current (a removal, or A -> B -> A changeKeys)
opens a new interval row, so ``as_known_at`` intervals never overlap. A full
(initial) round -- the first one, a restart after HTTP 410 or a window change
-- reconciles at its deltaLink: a current version inside the window that the
round did not list is superseded with reason ``absent_after_resync``. A body
or attachment that failed non-transiently is retried at the end of later
rounds (``degraded_*`` in completeness). Attachments are cited
``graph-mail://...@<changeKey>#attachment=<id>&sha256=<hex>``
(``graph_evidence.mail_attachment_citation``). Captured handles resolve
offline (``resolve``) for a reader who may see the mailbox.

Which mailboxes. ``all_mailboxes`` (ING-06): every
mailbox of the tenant directory -- each member user with a mail address, listed
through the guarded, paged ``/users`` GET at the start of every run -- except the
scope's explicit ``exclude`` list (addresses or object ids, each with its reason;
no mail of an excluded mailbox is requested, also when the listing names it by
another of its addresses). Each mailbox keeps its own per-folder cursor, so a
mailbox new in the directory starts its first round while the others resume from
their delta links.
Named mailboxes (``mailboxes``, ``allowlisted_mailboxes``) stay bound to the one
canonical allowlist, ``operating/case_mail_scope.json``
(``operating.case_mail_scope.MailScope``): a named mailbox outside it, or one still
``pending_confirmation``, is set aside when the scope is read
(``outside_allowlist``, counted) and never requested. The fast-lane subset of a
directory-wide scope is the one exception: those addresses were already covered by the
scope they came from, so the subset extends its in-memory allowlist with just them
rather than narrowing capture. Capturing a mailbox never lets anyone see it: every
reader is re-gated per mailbox when viewing.

Scheduling (``schedule_units``, one rule shared with the SharePoint capture; with
``pages_per_turn`` the run takes the folders in that order in turns of a few pages each,
``MailCapture._turns``, so every folder's newest pages come before any second turn). A run
captures first the folders with a stored frontier (a round cut mid-way), the one started
earliest first, then other incomplete folders in the scope's order, then complete
folders (each reading only its delta) the one brought current longest ago first, then
folders with a terminal reason (``forbidden``, ``not_visible``). A folder the time
budget reaches before reading anything is deferred: its cursors and ``last_run_at`` are
kept, a complete folder stays complete and a terminal reason stays. So a folder larger
than one budget resumes first every run and completes, the others follow in turn, and a
scope larger than one budget completes over several runs instead of re-spending every
budget on the same leading folders.

Completeness per run: ``complete_bound`` / ``bound_total`` over every scope folder
of every target mailbox, plus ``incomplete_reasons``. A mailbox that could not be
opened, or whose folders Graph refuses (HTTP 403, e.g. an Exchange application
access policy: reason ``forbidden``), is bound and incomplete with its reason --
a gap, never dropped -- and the run goes on with the next mailbox. A truncated
directory listing keeps the run incomplete (``directory_truncated:<reason>``).
``MailCaptureStore.mailbox_coverage`` tells a reader which mailbox would hold a
cited message the capture does not hold, and why (``mailbox_not_captured``,
``mailbox_capture_incomplete``).

Storage: ``<state-dir>/mail-capture/`` (SQLite + ``blobs/sha256/``), private
modes; the state directory must lie outside every git work tree (checked
before anything is created). Bodies and attachment bytes are content-addressed
blobs (one copy per sha256, shared across changeKeys); an optional
``max_store_bytes`` bound stops capture with reason ``store_full``. The store is
compact enough to capture every mailbox continuously:

* Bodies and attachment texts are stored zlib-compressed (``<sha256>.z``).
* An attachment original over ``DROP_ORIGINALS_ABOVE`` (256 KiB) is dropped once nothing
  needs its bytes (``MailCaptureStore.settle_original``): its sha256, size, name and MIME
  type stay on its row, and every reading a reader makes of it (each captured name and
  type of those bytes, without and with each pinned OCR text) is made from the bytes and
  kept in its ``.dropped`` form (``integrations.captured_text``), so resolve, the claim
  gate, the mention documents and the typed fields read the same text, pages and status
  as before. Its quickXorHash is kept too. Kept are: small originals, containers (zip,
  ``.msg``, ``.eml``: their members are cited from the bytes), bytes that are their own
  text (compressed), and originals a later reading needs (never read, OCR pending or
  without an engine, an untyped OCR failure) until that reading is stored. The bytes
  are re-read from Graph on demand (``refetch_original``: one GET, checked against the
  pin, never stored).
* The originals kept for a pending reading are bounded (``max_pending_ocr_bytes``,
  default 8 GiB): past it, a new PDF attachment is still downloaded and its text layer
  read at once; only a scan's OCR is put off with its bytes (text status
  ``ocr_deferred``, read by the ``ocr-deferred`` pass), so the bound gates OCR work,
  never a born-digital PDF. PDFs stored before as not downloaded (``content_status``
  ``deferred:ocr_backlog``; their folder ``incomplete`` with reason
  ``attachments_deferred``) are read by a later round once OCR has drained the backlog
  (every spare core, ``ocr_workers_for``; whether a folder still holds one is answered
  from the folders known to, ``has_deferred_attachments``, never a count of the pile),
  or all at once by ``python3 -m integrations.capture_mail deferred-attachments``
  (:func:`deferred_attachments_pass`: parallel downloads and extraction processes,
  under the host's cycle lock and the people exclusion).
* A scope's ``ocr`` ``deferred`` (or ``compact --defer-ocr``) drops the bytes of scans
  waiting for OCR too: their text status becomes ``ocr_deferred`` (a new text version;
  the text layer stays read and indexed) and every answer on one carries the named gap
  ``ocr_deferred`` (``ocr_deferred_gap``; documentFields: ``not_stated_in_read_pages``),
  never an empty or absent reading. ``python3 -m integrations.capture_mail ocr-deferred
  --state-dir D --live-audience F --budget-seconds N`` re-fetches each one
  (``refetch_original``), OCR-reads it, stores the reading and drops the bytes again.
* ``python3 -m integrations.capture_mail compact --state-dir D`` compacts a store
  captured before (``MailCaptureStore.compact``): prune, compress, then ``VACUUM INTO`` a
  new file swapped in atomically when the free disk covers it.

CLI (credentialed live check; prints counts, booleans and completeness only,
never addresses, subjects, bodies, names or ids)::

    python3 -m integrations.graph_read mail-capture --state-dir D \\
        --scope integrations/mail_capture_scope.json \\
        --live-audience examples/mail_capture_audience.live-check.json --runs 2
"""

from __future__ import annotations

import argparse
import collections
from bisect import insort
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor
from concurrent.futures import wait as wait_futures
from contextlib import contextmanager
import contextlib
import contextvars
import fcntl
import itertools
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from integrations import cpu_budget, drain
from ontology.mentions import cited_page, is_paged_file
from ontology.mentions import sender_class as mentions_sender_class
from ontology.types import Actor
from operating.case_mail_scope import MailScope

from . import live_source_grammar as grammar
from . import blob_pack
from .captured_text import (COMPRESSED_SUFFIX, DROPPED_SUFFIX, OCR_DEFERRED, OCR_PENDING,
                            OCR_UNAVAILABLE, TEXT_EXTRACTED,
                            TEXT_OCR, TEXT_UNREAD, UNTYPED_OCR_FAILURES, blob_path,
                            capture_text, captured_text, file_type, image_worth_reading, inflate,
                            member_view,
                            ocr_digest, read_dropped, reading_key, readings_of,
                            split_member, write_dropped)
from .capture_store import (BLOB_FILE_MODE, blob_dir_mode, keep_store_modes,
                            private_mode)  # noqa: F401 (re-exported)
from .capture_store import (SourceKind, register_source_kind, signal_new, sqlite_bytes,
                            checkpoint, wal_journal)
from .graph_evidence import (FILE_ATTACHMENT_TYPE, ITEM_ATTACHMENT_TYPE, MAX_ATTACHMENT_BYTES,
                             is_mail_attachment_citation, mail_attachment_citation)
from .graph_read import (BCC_UNREAD, MAX_ATTACHMENTS_LISTED, MailboxAbsent,
                         withheld_message_key)
from .people_exclusion import (ExclusionUnavailable, PeopleExcluded, PeopleExclusion,
                               is_object_id)
from .live_source_guard import (HOLD_SCOPE, LiveSourceAudience, NotVisible, SourceUnavailable,
                                is_nextlink_refusal, unavailable_detail)
from .plx_hub_guard import GRAPH_BLOCKS, upstream_blocks
from operating import declared_schema as _schemas
from operating.declared_schema import capture_mail as _CAPTURE_MAIL
from operating.declared_schema.capture_mail import (_CARRIED_DDL, _FOLDER_COVERAGE_DDL,
                                                    _FOLDER_LISTING_DDL, _MAILBOX_PURPOSE_DDL,
                                                    _MESSAGE_KEYS_DDL, _MESSAGE_KEYS_INDEX,
                                                    _PRIORITY_DDL, _PURGED_DDL,
                                                    _UNDECIDED_ADDRESSES_DDL,
                                                    _TENANT_WITHHELD_DDL, _UNDECIDED_DDL,
                                                    _WITHHELD_DDL)
from .capture_mail_scope import (
    ALL_FOLDERS, assert_outside_git, CaptureError, CaptureScope, CHECK_STATE, check_state_dir,
    DEFAULT_SCOPE, _normal_time, _now, _stamp)
from .capture_mail_standing import (
    _blocked, _failure, folder_error_reason, folder_standing, hidden_reason, NO_MAILBOX,
    PERSISTENT_STATE_ASK, refused_parts, schedule_units, terminal_reason)
from .capture_mail_extract import (
    EXTRACTION_GAPS, EXTRACTION_RETRIES, _Extractors, _GatedReader, _LockedStore,
    MAILBOX_CONCURRENCY)

if __name__ == "__main__":
    # ``python -m`` runs this file as ``__main__``; the stand-alone commands
    # (``capture_mail_cli``: backlog, compact, ...) import it again as
    # ``integrations.capture_mail``, and two copies register two ``graph_mail`` kinds
    # (``source_kind_conflict``: 2026-11-17, every ``mail_backlog`` run of the host died
    # so from 2:32 PM ET after the CLI split). Run the one registered copy instead.
    from integrations.capture_mail import _entry
    _entry()


STORE_DIR = "mail-capture"
DB_FILE = "capture.db"
LINEAGE = "mail"
# Bodies are kept whole up to what one guarded GET may return (4 MB of JSON).
MAX_BODY_CHARS = 3_500_000
ENVELOPE_CHARS = 20_000  # operating/ontology_tool_contracts.json untrusted_text maxLength
DEFAULT_THROTTLE_WAITS = (30.0, 60.0, 120.0)
_TRANSIENT = frozenset({"http_429", "http_502", "http_503", "http_504", "timeout",
                        "transport_failure", "conn_reset", "remote_closed", "urlerror",
                        "download_incomplete"})
# A source outage, not one mailbox's trouble: Graph answering a mailbox read with a 5xx
# or no answer at all (a 429 is throttling, held and retried, never an outage).
_OUTAGE = frozenset(_TRANSIENT - {"http_429"})
# A run stops reading once that many different mailboxes in a row failed so, nothing
# read in between: the folders keep their cursors and the next run resumes them. Without
# it a Graph outage on every mailbox read (2026-11-12, HTTP 502 after 21 s on each) cost
# about a minute of retries per mailbox listing; 166 of them outlived the run's budget,
# the child was killed and the run wrote and reported nothing.
OUTAGE_MAILBOXES = 5
SOURCE_UNAVAILABLE = "source_unavailable"   # the run's incomplete reason when it stopped so
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _mail_path(parts: Sequence[str]) -> tuple[str, ...]:
    if isinstance(parts, (str, bytes)) or len(parts) != 2 \
            or not all(isinstance(p, str) for p in parts):
        raise ValueError("mail_path_invalid")
    mailbox, message = parts[0].lower(), parts[1]
    if not grammar.TYPES["user_id"].valid(mailbox) or not grammar.TYPES["mail_id"].valid(message):
        raise ValueError("mail_path_invalid")
    return mailbox, message


# The mail source kind in the capture registry (integrations/capture_store.py): ``graph-mail://<mailbox object
# id>/<message id>``, audience unit ``mail:<mailbox>`` (the C0 audience_key).
# Mail keeps its own versioned store (``MailCaptureStore``: changeKey-tailed
# handles, blobs, delta cursors); readers are re-gated per mailbox on the identity
# set and owner ACL recorded at capture, never on this resource name alone.
MAIL_KIND = register_source_kind(SourceKind(
    name="graph_mail", scheme="graph-mail", path_parts=2, canonical_path=_mail_path,
    unit=lambda path: f"mail:{path[0]}", resources=lambda path: (f"mail:{path[0]}",),
    key=lambda path: {"mailbox": path[0], "id": path[1]}))


def store_exists(state_dir: str | Path) -> bool:
    """Whether a mail capture store exists under ``state_dir`` (no file is created)."""
    return (Path(state_dir).expanduser() / STORE_DIR / DB_FILE).is_file()


# ------------------------------------------------------------------ store

STORE_SCHEMA_VERSION = "3"
# Every folder of a mailbox (``folders`` all): ids and Graph's item count of the latest
# listing (``GraphMailReader.list_folders``), re-listed after FOLDER_RELIST_SECONDS.
# The scheduling aggregates of ``MailPriority``, kept up to date incrementally (each run
# adds the versions stored since ``meta`` ``priority_through``): per folder its held
# versions' oldest and newest received time, and per folder and sender (a SHA-256 of the
# lowered address, never the address) how many and whether the sender is automated.
# Dropped whole by an exclusion purge and rebuilt by the next run.
# The one exception to append-only attachment text: an exclusion purge
# (``MailCaptureStore.purge_withheld``) drops the trigger, deletes and re-creates it in one
# transaction.
_TEXT_NO_DELETE = ("CREATE TRIGGER attachment_text_versions_no_delete BEFORE DELETE ON "
                   "attachment_text_versions BEGIN SELECT RAISE(ABORT, "
                   "'attachment_text_versions_immutable'); END")
PURGE_COUNTS = ("mailboxes", "messages", "versions", "attachments", "blobs")
# The ``meta`` key of the exclusion purge's state (``MailCaptureStore.purge_withheld``):
# ``{"v": 1, "digest": <PeopleExclusion.purge_digest>, "through": <version_id>}``.
_PURGE_STATE = "exclusion_purge_state"
# The ``meta`` key prefix of where the backlog's apply walks stopped (``walk_cursor``): a
# run is drained every few minutes once mail is due, so each walk resumes after the last
# row it walked instead of the top, and laps the whole list (CAP-L177, 11-15).
_WALK_CURSOR = "apply_cursor:"
# How often (rows) a walk keeps its position while it runs, so a run killed past its
# drain loses at most this many rows of progress.
WALK_SAVE_EVERY = 500


def _purge_digest(people: Any) -> str | None:
    """A one-way digest of everything that decides an address for the purge
    (``PeopleExclusion.is_excluded``: excluded, cleared or undecided): whether the guard
    loaded and is bound, the excluded ids, their bound addresses, the lists the last
    complete groups listing found an excluded person on or could not confirm, and (no
    complete listing) the listed addresses and the tenant domains a list may be in. The
    purge reads the whole store when it differs from the one it last purged under. Never
    the ids or addresses themselves. Kept here, not on the guard: the guard's module is
    step code (``tools/digest_gate.py``). None (the whole store is read) for a guard
    without these fields or any value it cannot give."""
    try:
        groups = people._groups
        listed, domains = people._listed
        unsure = None if groups is not None else [
            sorted(listed), sorted(set(domains) | set(people._group_domains))]
        groups = dict(groups or {})
        cleared = sorted(getattr(people, "_cleared", ()) or ())
        value = json.dumps(
            ["purge/v1", people._unavailable, bool(people.bound), sorted(people._ids),
             sorted(people._addresses), sorted(a for a, v in groups.items() if v is True),
             sorted(a for a, v in groups.items() if v is None),
             people._groups is None, unsure, *([cleared] if cleared else [])])
    except Exception:  # noqa: BLE001 - unknown: fail closed to the whole-store purge
        return None
    return sha256(value.encode("utf-8")).hexdigest()


def _purge_fields(record: Any) -> Any:
    """What the exclusion purge decides a stored record by: its sender, To/Cc/Bcc and
    internetMessageId (a record that cannot be read: itself, so any change counts)."""
    try:
        value = json.loads(record)
    except (TypeError, ValueError):
        return record
    if not isinstance(value, dict):
        return record
    return [value.get(k) for k in ("from", "to", "cc", "bcc", "internet_message_id")]
# A purge's copies (``MailCaptureStore.copies_of``): the internet message ids of the messages
# in ``temp.copy_pairs``, then every message holding one of them, in any mailbox (a scan of
# the records: run only when a purge names a message).
_COPY_IDS = ("INSERT OR IGNORE INTO temp.copy_ids SELECT DISTINCT json_extract(m.record, "
             "'$.internet_message_id') FROM messages m JOIN temp.copy_pairs p ON "
             "m.mailbox_id=p.b AND m.message_id=p.m WHERE coalesce(json_extract(m.record, "
             "'$.internet_message_id'), '') <> ''")
_COPIES = ("SELECT b, m FROM temp.copy_pairs WHERE EXISTS (SELECT 1 FROM messages WHERE "
           "mailbox_id=b AND message_id=m) UNION SELECT DISTINCT mailbox_id, message_id FROM "
           "messages WHERE json_extract(record, '$.internet_message_id') IN (SELECT i FROM "
           "temp.copy_ids)")
# A mailbox row with the directory listing that named it (``record_directory``), if any.
_MAILBOX_ROWS = ("SELECT m.*, d.department AS department, d.listed_at AS listed_at FROM "
                 "mailboxes m LEFT JOIN mailbox_directory d ON d.mailbox_id=m.mailbox_id "
                 "ORDER BY m.mailbox_id")
# A message row ``{0}`` naming an address the last purge could not decide, in its sender
# or a To/Cc/Bcc recipient (``undecided_addresses``; the purge's own fields, trimmed and
# lowered). The address set is read once per statement (an uncorrelated ``IN``).
_NAMES_UNDECIDED = (
    "(lower(trim(coalesce(json_extract({0}.record, '$.from'), ''))) IN "
    "(SELECT address FROM undecided_addresses)" + "".join(
        " OR EXISTS (SELECT 1 FROM json_each({0}.record, '$.%s') j WHERE "
        "lower(trim(j.value)) IN (SELECT address FROM undecided_addresses))" % field
        for field in ("to", "cc", "bcc")) + ")")


def undecided_free_sql(db: sqlite3.Connection, alias: str = "messages") -> str:
    """SQL true for a row ``alias`` of ``messages`` no reader is withheld for an
    undecided address: none in its sender or recipients names an address the last
    capture purge could not decide (``MailCaptureStore.purge_withheld``: a list whose
    members cannot all be read and confirmed, so an excluded person may be on it). Every
    read of captured messages for a reader, or for anything derived from them, ands it
    in. ``1`` when no address is undecided (none recorded, or a store no purge has
    decided yet); a store that cannot be read fails the read (the error raised)."""
    if not alias.isidentifier():
        raise ValueError("alias")
    try:
        held = db.execute("SELECT 1 FROM undecided_addresses LIMIT 1").fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):
            raise
        return "1"
    if held is None:
        return "1"
    return "NOT " + _NAMES_UNDECIDED.format(alias)


_ENV_GUARD: dict[str, Any] = {}
_DENY: dict[str, Any] = {}


def _env_people() -> PeopleExclusion:
    """The people guard of this process's environment now (``PeopleExclusion.from_env``),
    read again whenever the variables, the named file or the committed config change."""
    from . import people_exclusion as pe

    def stat(path: Any) -> tuple[int, int] | None:
        try:
            found = Path(path).expanduser().stat()
        except (OSError, TypeError, ValueError):
            return None
        return found.st_mtime_ns, found.st_size

    named = os.environ.get(pe.ENV_FILE)
    key = (os.environ.get(pe.ENV_IDS), named, stat(named) if named else None,
           stat(pe.CONFIG))
    if _ENV_GUARD.get("key") != key:
        _ENV_GUARD.update(key=key, guard=PeopleExclusion.from_env(os.environ))
    return _ENV_GUARD["guard"]


def _default_deny() -> Any:
    """The shipped HR / payroll deny list (``mail_directory_scope.DEFAULT_SCOPE``), read
    again when the file changes; None when it is unusable (every mailbox is withheld)."""
    from .mail_directory_scope import DEFAULT_SCOPE, DirectoryScope, DirectoryScopeError
    try:
        found = DEFAULT_SCOPE.stat()
        key = (found.st_mtime_ns, found.st_size)
    except OSError:
        return None
    if _DENY.get("key") != key:
        try:
            deny = DirectoryScope.from_file(DEFAULT_SCOPE).deny
        except (DirectoryScopeError, CaptureError):
            deny = None
        _DENY.update(key=key, deny=deny)
    return _DENY["deny"]


def _usable(guard: Any) -> bool:
    return isinstance(guard, PeopleExclusion) and not guard.unavailable
# Body statuses that a later run retries (a non-transient read failure).
_DEGRADED_BODY = "unavailable:%"
# messages.attachments_status: 'complete' (the listing reached its end, or the
# message has none) or 'truncated' (the listing stopped at a cap: some
# attachments of this version were never listed). A truncated version is
# degraded: a later run lists it again even when its changeKey is unchanged, and
# its folder and mailbox are not complete while it is current.
ATTACHMENTS_TRUNCATED = "truncated"
# A listing still cut at the hard cap (MAX_ATTACHMENTS_LISTED) after
# CAPPED_AFTER_ATTEMPTS re-lists: no longer re-listed (it stops consuming the repair
# budget), but still counted as truncated, so its folder and mailbox stay incomplete.
ATTACHMENTS_TRUNCATED_CAPPED = "truncated_capped"
_TRUNCATED_STATES = (ATTACHMENTS_TRUNCATED, ATTACHMENTS_TRUNCATED_CAPPED)
# The current versions whose attachment listing is cut, as literals so the planner can
# prove ``messages_truncated_lists`` (an index holding only those rows) answers them.
_TRUNCATED_WHERE = ("superseded_at IS NULL AND attachments_status IN "
                    f"('{ATTACHMENTS_TRUNCATED}', '{ATTACHMENTS_TRUNCATED_CAPPED}')")
# Every mail citation a reader is gated on that this host holds no capture of asks its
# mailbox's coverage (``mailbox_coverage``), so this count runs per gated item. Over the
# mailbox's current versions read row by row it took 7-25 s per mailbox on the live store
# (3.3M messages, 2026-11-13) and ran Ask tools out of their time (plx.documents 40 s);
# through this index, which holds no row but a cut listing, it is a probe. Building it is
# one scan of the messages (70 s on that store), once, at the next writable open.
# When the source last listed a stored version, kept apart from ``messages`` so a
# version listed again unchanged writes one 16-byte row instead of rewriting the message
# row and its whole record (measured 2026-12-07: every cycle re-wrote each listed message,
# 1-3 GB/min of WAL). ``messages.last_seen_at`` stays the time it was stored.
_SEEN_DDL = ("CREATE TABLE IF NOT EXISTS message_seen (version_id INTEGER PRIMARY KEY, "
             "seen_at TEXT NOT NULL) WITHOUT ROWID")

def mailbox_seen_to(conn: sqlite3.Connection, mailbox_ids: Sequence[str]) -> str | None:
    """The latest time a capture run listed any stored message of these mailboxes (exact
    ids): the larger of ``messages.last_seen_at`` (when a version was stored) and
    ``message_seen.seen_at`` (each later sighting). None when there is no message. The one
    read of "seen to"; a store from before ``message_seen`` reads by ``last_seen_at`` alone."""
    ids = json.dumps(list(mailbox_ids))
    stored = conn.execute("SELECT max(last_seen_at) FROM messages WHERE mailbox_id IN "
                          "(SELECT value FROM json_each(?))", (ids,)).fetchone()[0]
    try:
        seen = conn.execute(
            "SELECT max(seen_at) FROM message_seen WHERE version_id IN (SELECT version_id "
            "FROM messages WHERE mailbox_id IN (SELECT value FROM json_each(?)))",
            (ids,)).fetchone()[0]
    except sqlite3.OperationalError:
        seen = None
    return max((v for v in (stored, seen) if v), default=None)


_TRUNCATED_INDEX = ("CREATE INDEX IF NOT EXISTS messages_truncated_lists ON messages("
                    f"mailbox_id, folder_id) WHERE {_TRUNCATED_WHERE}")
CAPPED_AFTER_ATTEMPTS = 2
REPAIRS_PER_ROUND = 100
TIME_BUDGET = "time_budget"   # a folder left when the run's time budget was spent
CAPTURE_IN_PROGRESS = "capture_in_progress"   # another capture process holds this mailbox
_ATTACHMENT_COLUMNS = ("(message_handle, attachment_id, l1_handle, mailbox_id, metadata, "
                       "content_sha256, content_status, recorded_at, text_status, "
                       "text_sha256) VALUES (?,?,?,?,?,?,?,?,?,?)")
# Compact storage (module docstring, *Storage*): an attachment original over this many
# bytes is dropped once every reading of it is kept (its ``.dropped`` form), unless a
# later reading still needs it (OCR pending, never read) or it is a container whose
# members are cited. Originals kept for a pending reading are bounded by
# ``MAX_PENDING_OCR_BYTES``: past it, a new scan's OCR is put off with its bytes
# (``ocr_deferred``); its text layer, and any born-digital PDF, is read at once.
# ``deferred:ocr_backlog`` marks PDFs an earlier capture did not download.
DROP_ORIGINALS_ABOVE = 256 * 1024
# 8 GiB (was 1 GiB): at 1 GiB the backlog was full live (2026-11-01: 742 MB pending, 19,804
# PDFs not downloaded, their folders re-read), so OCR gated the capture of attachments.
MAX_PENDING_OCR_BYTES = 8 << 30
ATTACHMENT_DEFERRED = "deferred:ocr_backlog"
# A deferred attachment whose message the people exclusion refused on its backfill read
# (``deferred-attachments``): never requested again; ``purge_withheld`` deletes it.
ATTACHMENT_EXCLUDED = "excluded:people"
# An attachment carrying a mail the people guard cannot clear (DOC-008): never stored.
ATTACHMENT_CARRIED_UNDECIDED = "withheld:carried_mail_undecided"
_COMPRESSED_KINDS = ("body", "text")
# attachments.content_status of bytes that failed verification (module docstring).
MISMATCH_SHA256 = "mismatch:sha256"
MISMATCH_SIZE = "mismatch:size"
_MISMATCH = "mismatch:%"


# One tool call's mailbox visibility (``MailCaptureStore._visible``): None outside a
# scope, so every read decides afresh; a scope decides once per store file, reader,
# audience and exclusion, and forgets when it ends.
_VISIBILITY: contextvars.ContextVar[dict[Any, Any] | None] = contextvars.ContextVar(
    "plx_mail_visibility", default=None)


@contextmanager
def visibility_scope() -> Iterator[None]:
    """One tool call's mailbox visibility, decided once and reused by every mail read
    of the call (a per-handle gate re-read otherwise re-decides every mailbox for each
    message). A revocation or exclusion recorded during the call applies from the next
    call. Nested scopes share the outer one."""
    if _VISIBILITY.get() is not None:
        yield
        return
    token = _VISIBILITY.set({})
    try:
        yield
    finally:
        _VISIBILITY.reset(token)


def call_memo() -> dict[Any, Any] | None:
    """The memo of the tool call in progress (:func:`visibility_scope`), else None: what
    a call decides once over an unchanged store (the guard and the store do not change
    within one call) is kept here, keyed by its own name."""
    return _VISIBILITY.get()


def _address_key_or_none(value: Any) -> str | None:
    """SQL ``plx_address_key``: ``people_directory.address_key`` of a text, else None."""
    from ontology.people_directory import address_key
    return address_key(value) if isinstance(value, str) else None


# A message's sender key, in SQL over its stored record (``{}``: the record): the address
# key of its lowered, trimmed ``from``, '' when it has none, so NULL only ever means "not
# computed yet" (a row stored before the column, or written by another program).
_SENDER_KEY_OF = ("coalesce(plx_address_key(lower(trim(json_extract({}, '$.from')))), '')")
# Current versions by mailbox and sender key; NULL keys included, so the rows not keyed
# yet are found by the same index and read the slow way.
_SENDER_INDEX = ("CREATE INDEX IF NOT EXISTS messages_by_sender ON messages(mailbox_id, "
                 "sender_key) WHERE superseded_at IS NULL")
# Rows filled per transaction by ``fill_sender_keys``: a short write lock each.
SENDER_FILL_BATCH = 20000
# Person decisions a store keeps across calls (``_person_row``), forgotten whole when full.
PERSON_CACHE_SIZE = 4096


def _sender_functions(db: sqlite3.Connection) -> None:
    db.create_function("plx_address_key", 1, _address_key_or_none, deterministic=True)


class MailCaptureStore:
    """The capture store under ``<state_dir>/mail-capture`` (see module docstring).

    ``max_store_bytes`` bounds the store (SQLite file plus blobs): a write that
    would pass it raises ``CaptureError("store_full")`` and the capture stops
    the folder ``incomplete`` with that reason. ``None`` = unbounded."""

    def __init__(self, state_dir: str | Path, *, clock: Callable[[], datetime] = _now,
                 max_store_bytes: int | None = None, people: PeopleExclusion | None = None,
                 deny: Any = None) -> None:
        if max_store_bytes is not None and (isinstance(max_store_bytes, bool)
                                            or not isinstance(max_store_bytes, int)
                                            or max_store_bytes < 1):
            raise CaptureError("max_store_bytes_invalid")
        state = assert_outside_git(state_dir)
        self.root = state / STORE_DIR
        self.blobs = self.root / "blobs" / "sha256"
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.blobs.mkdir(parents=True, exist_ok=True, mode=0o750)
        os.chmod(self.root, private_mode(self.root, 0o700))
        for directory in (self.root / "blobs", self.blobs):  # group-readable (0o750 / 0o2750)
            os.chmod(directory, blob_dir_mode(directory))
        self.path = self.root / DB_FILE
        self._clock = clock
        self.max_store_bytes = max_store_bytes
        # The exclusion every read applies (``withheld_mailboxes``): this people guard,
        # else the process environment's; this deny list, else the shipped one.
        self.people = people
        self.purge_undecided = 0   # addresses the last purge could not decide (kept)
        self._keys_bytes: int | None = None   # message_keys pages (``store_bytes``)
        self.deny = deny
        # One connection, shared by this capture's lanes under ``lock``. Separate capture
        # processes may write disjoint mailboxes to the same store at once, so write
        # transactions start IMMEDIATE: a writer waits on SQLite's one write lock instead
        # of racing a read-snapshot upgrade and failing a capture unit with BUSY_SNAPSHOT.
        keep_store_modes(self.path)   # before SQLite makes -wal/-shm from the store's mode
        self.db = sqlite3.connect(self.path, timeout=30, check_same_thread=False,
                                  isolation_level="IMMEDIATE")
        self.lock = threading.RLock()
        self.db.row_factory = sqlite3.Row
        wal_journal(self.db)
        keep_store_modes(self.path)   # a new store and its WAL, just made under the umask
        # WAL with synchronous NORMAL: a commit is not fsynced (a checkpoint is), so the
        # many small commits of each message cost no disk flush; a power loss can lose
        # the last commits, never consistency, and every cursor is stored after its rows.
        self.db.execute("PRAGMA synchronous = NORMAL")
        self.db.execute("PRAGMA foreign_keys = ON")
        tables = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master "
                                                "WHERE type='table'")}
        if "messages" in tables and "meta" not in tables:
            self.db.close()
            raise CaptureError("store_schema_outdated")
        _schemas.apply(self.db, _CAPTURE_MAIL)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO meta VALUES ('schema_version', ?)",
                            (STORE_SCHEMA_VERSION,))
        version = self.db.execute("SELECT value FROM meta WHERE key='schema_version'"
                                  ).fetchone()[0]
        if version == "2":
            version = self._migrate_from_2()
        columns = {r[1] for r in self.db.execute("PRAGMA table_info(messages)")}
        if "attachment_list_attempts" not in columns:  # an early schema-3 file
            with self.db:
                self.db.execute("ALTER TABLE messages ADD COLUMN attachment_list_attempts "
                                "INTEGER NOT NULL DEFAULT 0")
        columns = {r[1] for r in self.db.execute("PRAGMA table_info(attachments)")}
        if "text_status" not in columns:   # captured before attachment text: read later
            with self.db:
                self.db.execute("ALTER TABLE attachments ADD COLUMN text_status TEXT")
                self.db.execute("ALTER TABLE attachments ADD COLUMN text_sha256 TEXT "
                                "REFERENCES blobs(sha256)")
        _sender_functions(self.db)
        columns = {r[1] for r in self.db.execute("PRAGMA table_info(messages)")}
        if "sender_key" not in columns:
            # The sender lookup (``_first_sender_mailbox``): set by every insert from
            # here on; rows stored before stay NULL, read by a scan until
            # ``fill_sender_keys`` (``sender-index`` command) fills them.
            with self.db:
                self.db.execute("ALTER TABLE messages ADD COLUMN sender_key TEXT")
        columns = {r[1] for r in self.db.execute("PRAGMA table_info(folders)")}
        with self.db:
            # The history older than a round's window, read newest first after the round
            # (``history`` all): its listing cursor, the fixed ``before`` bound the cursor
            # was minted for, and ``complete`` once it reached its end.
            for name in ("backfill_next_url", "backfill_before", "backfill_status"):
                if name not in columns:
                    self.db.execute(f"ALTER TABLE folders ADD COLUMN {name} TEXT")
            self.db.execute(_FOLDER_LISTING_DDL)
            self.db.execute(_MAILBOX_PURPOSE_DDL)
            for statement in _PRIORITY_DDL:
                self.db.execute(statement)
            # Compact storage: the size of a blob's stored form (NULL: its bytes, as
            # before) and when its original was dropped (``settle_original``).
            have = {r[1] for r in self.db.execute("PRAGMA table_info(blobs)")}
            for name, kind in (("stored_bytes", "INTEGER"), ("dropped_at", "TEXT")):
                if name not in have:
                    self.db.execute(f"ALTER TABLE blobs ADD COLUMN {name} {kind}")
            for name, on in (("attachments_by_content", "attachments(content_sha256)"),
                             ("attachments_by_text", "attachments(text_sha256)"),
                             ("messages_by_body", "messages(body_sha256)"),
                             ("messages_by_folder", "messages(mailbox_id, folder_id)"),
                             # The per-folder checks every round ends with, and the
                             # backlog each commit re-measures, read through these, never a
                             # scan of the whole store (measured 2026-11-01 at 636k
                             # messages: 0.2-3.6 s each, about 1-4 s per folder round).
                             ("attachments_by_status", "attachments(content_status, mailbox_id)"),
                             ("attachments_by_text_status", "attachments(text_status)"),
                             ("message_events_by_handle", "message_events(l1_handle, event)"),
                             # Whether a large original is a text (``_referenced_as_text``,
                             # every settle under the store lock): 27 ms as a scan of the
                             # live store's 134k text versions (2026-11-03).
                             ("text_versions_by_text",
                              "attachment_text_versions(text_sha256)")):
                self.db.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {on}")
            # Whether an outside address wrote to a reader's mailbox (a person page,
            # ``_person_row``): one probe per mailbox, never a scan of its mail
            # (measured before it: about 5 s per miss at 1M messages and 166 mailboxes).
            self.db.execute(_SENDER_INDEX)
            self.db.execute(_TRUNCATED_INDEX)
            self.db.execute(_SEEN_DDL)
        if version != STORE_SCHEMA_VERSION:
            self.db.close()
            raise CaptureError("store_schema_outdated")

    # Columns a store of the current schema holds once ``__init__`` brought it up to date.
    _CURRENT_COLUMNS = {"messages": {"attachment_list_attempts"},
                        "attachments": {"text_status", "text_sha256"},
                        "folders": {"backfill_next_url", "backfill_before", "backfill_status"},
                        "blobs": {"stored_bytes", "dropped_at"}}

    @classmethod
    def open_read_only(cls, state_dir: str | Path, *, timeout: float = 5.0
                       ) -> "MailCaptureStore":
        """The store opened only to read it (a host serving captured mail): ``mode=ro``,
        no directory, schema, journal or permission change and no write, so a reader
        kept open never holds a capture's write lock. Its people guard and deny list
        are the process's (the constructor's defaults). A missing store, another schema
        version or a store not yet brought up to date by a writer raises
        ``CaptureError``. The connection may serve another thread: its holder
        serialises use."""
        store = cls.__new__(cls)
        store.root = Path(state_dir).expanduser().resolve() / STORE_DIR
        store.blobs = store.root / "blobs" / "sha256"
        store.path = store.root / DB_FILE
        store._clock, store.max_store_bytes = _now, None
        store.people, store.deny = None, None
        store._keys_bytes = None
        if not store.path.is_file():
            raise CaptureError("store_missing")
        store.db = sqlite3.connect(store.path.as_uri() + "?mode=ro", uri=True,
                                   timeout=timeout, check_same_thread=False)
        store.lock = threading.RLock()
        store._read_only = True
        store.db.row_factory = sqlite3.Row
        _sender_functions(store.db)
        try:
            version = store.db.execute(
                "SELECT value FROM meta WHERE key='schema_version'").fetchone()
            current = version is not None and version[0] == STORE_SCHEMA_VERSION and all(
                wanted <= {r[1] for r in store.db.execute(f"PRAGMA table_info({table})")}
                for table, wanted in cls._CURRENT_COLUMNS.items())
        except sqlite3.Error:
            current = False
        if not current:
            store.db.close()
            raise CaptureError("store_schema_outdated")
        return store

    def _migrate_from_2(self) -> str:
        """Schema 2 had no attachment-list state, and its listings stopped at 50
        items without saying so: a version with 50 or more stored attachment rows
        may have been cut, so it is marked ``truncated`` (re-listed by the next
        run); every other version is ``complete``.

        Known limit: a schema-2 listing could also stop at its 5-page cap with fewer
        than 50 items (pages under 10 items). Schema 2 stored no listing state or
        page count, so such a cut cannot be recognised here; those versions stay
        ``complete`` until a new changeKey makes the capture list them again."""
        columns = {r[1] for r in self.db.execute("PRAGMA table_info(messages)")}
        with self.db:
            if "attachments_status" not in columns:
                self.db.execute("ALTER TABLE messages ADD COLUMN attachments_status TEXT "
                                "NOT NULL DEFAULT 'complete'")
            self.db.execute(
                "UPDATE messages SET attachments_status=? WHERE (SELECT COUNT(*) FROM "
                "attachments a WHERE a.message_handle=messages.l1_handle) >= 50",
                (ATTACHMENTS_TRUNCATED,))
            self.db.execute("UPDATE meta SET value=? WHERE key='schema_version'",
                            (STORE_SCHEMA_VERSION,))
        return STORE_SCHEMA_VERSION

    def __repr__(self) -> str:
        return "MailCaptureStore()"

    def close(self) -> None:
        """Close the connection; a writer first checkpoints its WAL (no wait:
        ``capture_store.checkpoint``)."""
        if not getattr(self, "_read_only", False):
            checkpoint(self.db)
        self.db.close()

    def now(self) -> str:
        return _stamp(self._clock())

    # ---------------------------------------------------------------- size

    def store_bytes(self) -> int:
        """The SQLite file plus every blob as stored (compressed, or its ``.dropped``
        form), less the purge's own ``message_keys`` (an index of the mail, not mail: a
        store near its bound never stops capturing for it)."""
        blobs = self.db.execute("SELECT COALESCE(SUM(COALESCE(stored_bytes, bytes)), 0) "
                                "FROM blobs").fetchone()[0]
        if self._keys_bytes is None:
            self._keys_bytes = self._measure_keys_bytes()
        return max(0, sqlite_bytes(self.db) - self._keys_bytes) + blobs

    def _measure_keys_bytes(self) -> int:
        """The pages ``message_keys`` and its index take (``dbstat``, those two b-trees
        only; measured once per process and after each purge fills it); 0 when unknown."""
        try:
            row = self.db.execute(
                "SELECT COALESCE(SUM(pgsize), 0) FROM dbstat WHERE aggregate=TRUE AND name "
                "IN ('message_keys', 'message_keys_by_key')").fetchone()
        except sqlite3.Error:
            return 0
        return row[0] if row and type(row[0]) is int else 0

    def store_full(self) -> bool:
        return self.max_store_bytes is not None and self.store_bytes() >= self.max_store_bytes

    def _reserve(self, size: int) -> None:
        if self.max_store_bytes is not None and \
                self.store_bytes() + size > self.max_store_bytes:
            raise CaptureError("store_full")

    # ---------------------------------------------------------------- writes

    def record_mailbox(self, identity: Mapping[str, Any]) -> None:
        now = self.now()
        with self.db:
            self.db.execute(
                "INSERT INTO mailboxes VALUES (?,?,?,?,?,?,?) ON CONFLICT(mailbox_id) DO UPDATE "
                "SET upn=excluded.upn, identities=excluded.identities, "
                "resources=excluded.resources, source_acl=excluded.source_acl, "
                "identity_checked_at=excluded.identity_checked_at",
                (identity["object_id"], identity["upn"], json.dumps(identity["identities"]),
                 json.dumps(identity["resources"]), json.dumps(identity["source_acl"]),
                 now, now))

    def folder_state(self, mailbox_id: str, folder_key: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM folders WHERE mailbox_id=? AND folder_key=?",
                              (mailbox_id, folder_key)).fetchone()
        return dict(row) if row else None

    def save_folder(self, mailbox_id: str, folder_key: str, **fields: Any) -> None:
        current = self.folder_state(mailbox_id, folder_key)
        if current is None:
            with self.db:
                self.db.execute("INSERT INTO folders (mailbox_id, folder_key, status) "
                                "VALUES (?,?,?)", (mailbox_id, folder_key, "new"))
        if fields:
            names = sorted(fields)
            with self.db:
                self.db.execute(
                    "UPDATE folders SET " + ", ".join(f"{n}=?" for n in names)
                    + " WHERE mailbox_id=? AND folder_key=?",
                    (*[fields[n] for n in names], mailbox_id, folder_key))

    def current_version(self, mailbox_id: str, message_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM messages WHERE mailbox_id=? AND message_id=? "
                              "AND superseded_at IS NULL", (mailbox_id, message_id)).fetchone()
        return dict(row) if row else None

    def _latest(self, handle: str, *, readable: bool = False) -> sqlite3.Row | None:
        """The highest version row of ``handle``. ``readable``: None when that row names an
        address the last purge could not decide (``undecided_free_sql``): every reader's
        read of a message or attachment goes through here."""
        if not readable:
            return self.db.execute("SELECT * FROM messages WHERE l1_handle=? "
                                   "ORDER BY version_id DESC LIMIT 1", (handle,)).fetchone()
        return self.db.execute(
            "SELECT * FROM messages WHERE version_id = (SELECT MAX(version_id) FROM messages "
            f"WHERE l1_handle=?) AND {undecided_free_sql(self.db)}", (handle,)).fetchone()

    def observe(self, handle: str, folder_id: str) -> str:
        """A version listed again by the source.

        ``seen``: it is the current version (last seen time and folder updated).
        ``reappeared``: it was captured before but is not current (removed, or a
        later changeKey came between, A -> B -> A): a new validity interval row
        is opened from now, copying the captured content (no source read); the
        earlier intervals stay as they were. ``new``: never captured."""
        latest = self._latest(handle)
        if latest is None:
            return "new"
        now = self.now()
        with self.db:
            if latest["superseded_at"] is None:
                if latest["folder_id"] != folder_id:
                    self.db.execute("UPDATE messages SET folder_id=? WHERE version_id=?",
                                    (folder_id, latest["version_id"]))
                self.db.execute(
                    "INSERT INTO message_seen VALUES (?, ?) ON CONFLICT(version_id) DO "
                    "UPDATE SET seen_at=excluded.seen_at WHERE excluded.seen_at > seen_at",
                    (latest["version_id"], now))
                if latest["folder_id"] != folder_id:
                    self._mark_if_deferred(handle, latest["mailbox_id"], folder_id)
                return "seen"
            self._supersede_current(latest["mailbox_id"], latest["message_id"], now)
            self.db.execute(
                "INSERT INTO messages (l1_handle, mailbox_id, message_id, change_key, "
                "folder_id, record, digest, body_status, body_sha256, attachments_status, "
                "recorded_at, superseded_at, removed_reason, last_seen_at, sender_key) "
                f"VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,?,{_SENDER_KEY_OF.format('?')})",
                (handle, latest["mailbox_id"], latest["message_id"], latest["change_key"],
                 folder_id, latest["record"], latest["digest"], latest["body_status"],
                 latest["body_sha256"], latest["attachments_status"], now, now,
                 latest["record"]))
            self.db.execute("INSERT INTO message_events VALUES (?,?,?)",
                            (handle, "reappeared", now))
            self._mark_if_deferred(handle, latest["mailbox_id"], folder_id)
        return "reappeared"

    def _supersede_current(self, mailbox_id: str, message_id: str, now: str,
                           reason: str | None = None) -> int:
        rows = self.db.execute("SELECT version_id, l1_handle FROM messages WHERE "
                               "mailbox_id=? AND message_id=? AND superseded_at IS NULL",
                               (mailbox_id, message_id)).fetchall()
        for row in rows:
            self.db.execute("UPDATE messages SET superseded_at=?, removed_reason=? "
                            "WHERE version_id=?", (now, reason, row["version_id"]))
            self.db.execute("INSERT INTO message_events VALUES (?,?,?)",
                            (row["l1_handle"], "removed" if reason else "superseded", now))
        return len(rows)

    def put_blob(self, content: bytes, expected_sha256: str, *, kind: str = "attachment") -> str:
        """Content-addressed bytes (attachments, bodies, texts); one copy per sha256. A
        body or text is stored zlib-compressed (``<sha256>.z``); an attachment as its
        bytes, also when its original was dropped before (it is settled again)."""
        digest = sha256(content).hexdigest()
        if digest != expected_sha256:
            raise CaptureError("attachment_digest_mismatch")
        known = self.db.execute("SELECT 1 FROM blobs WHERE sha256=?", (digest,)).fetchone()
        if known is None or not self._present(digest):
            stored = (zlib.compress(content, 6) if kind in _COMPRESSED_KINDS else content)
            if known is None:
                self._reserve(len(stored))
            self._write_file(blob_path(self.blobs, digest, COMPRESSED_SUFFIX
                                       if kind in _COMPRESSED_KINDS else ""), stored)
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO blobs (sha256, kind, bytes, stored_at,"
                                " stored_bytes) VALUES (?,?,?,?,?)",
                                (digest, kind, len(content), self.now(), len(stored)))
                self.db.execute("UPDATE blobs SET stored_bytes=?, dropped_at=NULL WHERE "
                                "sha256=?", (len(stored), digest))
        elif kind != "body" and not blob_pack.exists(self.blobs, digest) \
                and not blob_path(self.blobs, digest, COMPRESSED_SUFFIX).exists():
            # held only in the pack, where only bodies go (``integrations.blob_pack``), and
            # now an attachment's bytes or text: a loose file again, as the typed-field
            # steps test an attachment's blobs by path
            self._write_file(blob_path(self.blobs, digest, COMPRESSED_SUFFIX),
                             blob_pack.read(self.blobs, digest, COMPRESSED_SUFFIX))
        return digest

    def _present(self, digest: str) -> bool:
        """Whether the blob's bytes are stored (as they are or compressed)."""
        return (blob_pack.exists(self.blobs, digest)   # as they are, or their .zst
                or blob_pack.exists(self.blobs, digest, COMPRESSED_SUFFIX))

    @staticmethod
    def _write_file(target: Path, data: bytes) -> None:
        target.parent.mkdir(exist_ok=True, mode=0o750)
        os.chmod(target.parent, blob_dir_mode(target.parent))
        # Unique even when two capture lanes of one test process write the same
        # content-addressed blob at once (in deployment they are separate processes).
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{target.name}.",
                                                      suffix=".tmp", dir=target.parent)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
            os.chmod(temporary, BLOB_FILE_MODE)
            os.replace(temporary, target)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    def blob(self, digest: str) -> bytes:
        """A blob's bytes (stored as they are or compressed), re-hashed. An original the
        store dropped raises ``FileNotFoundError`` like a missing file."""
        if not isinstance(digest, str) or _SHA256.fullmatch(digest) is None:
            raise CaptureError("attachment_digest_invalid")
        try:
            content: bytes | None = blob_pack.read(self.blobs, digest)   # or its .zst
        except FileNotFoundError:   # loose or packed (``integrations.blob_pack``)
            content = inflate(blob_pack.read(self.blobs, digest, COMPRESSED_SUFFIX))
        if content is None or sha256(content).hexdigest() != digest:
            raise CaptureError("attachment_digest_mismatch")
        return content

    def body_text(self, row: Mapping[str, Any]) -> str | None:
        digest = row["body_sha256"]
        return None if digest is None else self.blob(digest).decode("utf-8")

    def known_attachment(self, mailbox_id: str, message_id: str, attachment_id: str,
                         metadata: Mapping[str, Any]) -> dict[str, Any] | None:
        """An earlier captured copy of the same attachment (same message, id, size and
        last-modified), so a message whose changeKey moved (read, flagged) does not
        re-download unchanged bytes."""
        rows = self.db.execute(
            "SELECT * FROM attachments WHERE +mailbox_id=? AND attachment_id=? AND "
            "+content_status='captured' AND message_handle IN (SELECT l1_handle FROM messages "
            "WHERE mailbox_id=? AND message_id=?)",
            (mailbox_id, attachment_id, mailbox_id, message_id))
        for row in rows:
            known = json.loads(row["metadata"])
            if (known.get("size") == metadata.get("size")
                    and known.get("last_modified") == metadata.get("last_modified")):
                return {**dict(row), "metadata": known}
        return None

    def captured_attachments(self, mailbox_id: str, message_id: str) -> list[dict[str, Any]]:
        """The captured attachments of every stored version of one message (what
        :meth:`known_attachment` matches against), for a reader thread that may not
        touch this store.

        Read through the message's versions (``messages_by_id``), then each version's
        attachments (their primary key): ``+`` keeps the planner off the status index,
        whose (``captured``, mailbox) range is every captured attachment of the mailbox
        (measured 2026-11-03 on the live store: 70-150 ms per call, once per new message
        under the store lock every lane waits on; through the key under 1 ms)."""
        return [{**dict(row), "metadata": json.loads(row["metadata"])}
                for row in self.db.execute(
                    "SELECT * FROM attachments WHERE +mailbox_id=? AND "
                    "+content_status='captured' AND message_handle IN (SELECT l1_handle FROM "
                    "messages WHERE mailbox_id=? AND message_id=?)",
                    (mailbox_id, mailbox_id, message_id))]

    def folder_listing(self, mailbox_id: str) -> tuple[list[dict[str, Any]], str | None]:
        """(the stored folder listing of a mailbox, when it was listed; None: never)."""
        rows = [dict(r) for r in self.db.execute(
            "SELECT folder_id, total, listed_at FROM mailbox_folders WHERE mailbox_id=? "
            "ORDER BY rowid", (mailbox_id,))]
        return rows, (min(r["listed_at"] for r in rows) if rows else None)

    def save_folder_listing(self, mailbox_id: str, folders: Sequence[Mapping[str, Any]],
                            *, complete: bool = True) -> None:
        """Keep a mailbox's folder listing; one that did not list every folder
        (``complete`` False) is kept marked so (``folder_listing_whole``), never read later
        as the whole mailbox."""
        now = self.now()
        with self.db:
            self.db.execute("DELETE FROM mailbox_folders WHERE mailbox_id=?", (mailbox_id,))
            self.db.executemany("INSERT OR IGNORE INTO mailbox_folders VALUES (?,?,?,?)",
                                [(mailbox_id, f["id"], f.get("total"), now) for f in folders])
            key = _PARTIAL_LISTING + mailbox_id
            if complete:
                self.db.execute("DELETE FROM meta WHERE key=?", (key,))
            else:
                self.db.execute("INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE "
                                "SET value=excluded.value", (key, now))

    def walk_cursor(self, walk: str) -> list[Any] | None:
        """Where the backlog's apply ``walk`` stopped last (:func:`apply_fetched_pass`:
        ``fetched``, ``stored``): the sort key of the last row it walked, None to start at
        the top."""
        try:
            found = self.db.execute("SELECT value FROM meta WHERE key=?",
                                    (_WALK_CURSOR + walk,)).fetchone()
            value = None if found is None else json.loads(found[0])
        except (sqlite3.Error, TypeError, ValueError):
            return None
        return value if isinstance(value, list) else None

    def save_walk_cursor(self, walk: str, position: Sequence[Any] | None) -> None:
        """Keep where the apply ``walk`` is (None: its lap ended, the next starts at the
        top)."""
        with self.lock, self.db:
            if position is None:
                self.db.execute("DELETE FROM meta WHERE key=?", (_WALK_CURSOR + walk,))
            else:
                self.db.execute("INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE "
                                "SET value=excluded.value",
                                (_WALK_CURSOR + walk, json.dumps(list(position))))

    def folder_listing_whole(self, mailbox_id: str) -> bool:
        """Whether the stored folder listing of a mailbox listed every folder."""
        return self.db.execute("SELECT 1 FROM meta WHERE key=?",
                               (_PARTIAL_LISTING + mailbox_id,)).fetchone() is None

    def retire_unlisted_folders(self, mailbox_id: str, listed: Iterable[str]) -> int:
        """The folders of a mailbox that a whole folder listing (``listed``, its folder ids)
        no longer names are gone from the mailbox: Graph's ids are immutable (a renamed or
        moved folder keeps its id), so one missing from a listing of every folder was
        deleted. Each one's messages still current in it are superseded with
        ``FOLDER_NOT_LISTED`` (history kept; a message moved out first was observed in its
        new folder and is not touched), and its folder and coverage rows are dropped: no
        run reads it again, so its last run no longer holds the capture's freshness back
        (``ontology.project.MailCaptures.describe``) and a listing that names it again
        starts it as a new folder (its messages reappear). Rows without a folder id (a
        mailbox or folder never opened) are not the listing's to judge. The number of
        folders retired."""
        # exact ids: Graph's are base64, two folders' ids may differ only in case
        names = {str(f) for f in listed}
        gone = [row for row in self.db.execute(
            "SELECT folder_key, folder_id FROM folders WHERE mailbox_id=? AND folder_id IS "
            "NOT NULL", (mailbox_id,)).fetchall() if row["folder_id"] not in names]
        if not gone:
            return 0
        now = self.now()
        with self.db:
            for row in gone:
                for (message_id,) in self.db.execute(
                        "SELECT DISTINCT message_id FROM messages WHERE mailbox_id=? AND "
                        "folder_id=? AND superseded_at IS NULL",
                        (mailbox_id, row["folder_id"])).fetchall():
                    self._supersede_current(mailbox_id, message_id, now, FOLDER_NOT_LISTED)
                self.db.execute("DELETE FROM folders WHERE mailbox_id=? AND folder_key=?",
                                (mailbox_id, row["folder_key"]))
                if self._has_coverage_table():
                    self.db.execute("DELETE FROM folder_coverage WHERE mailbox_id=? AND "
                                    "folder_id=?", (mailbox_id, row["folder_id"]))
        return len(gone)

    def folder_holds_current(self, mailbox_id: str, folder_id: str) -> bool:
        return self.db.execute("SELECT 1 FROM messages WHERE mailbox_id=? AND folder_id=? "
                               "AND superseded_at IS NULL LIMIT 1",
                               (mailbox_id, folder_id)).fetchone() is not None

    # ------------------------------------------------------------ Graph's own counts

    def folder_captured(self, mailbox_id: str, folder_id: str) -> int:
        """How many current messages the store holds of one folder (what Graph's
        ``totalItemCount`` is compared with). Every version row of the folder is read
        through its index: about 5-9 s for a 140k-message folder on a cold cache (the
        live store, 2026-11-14), so a run counts within :data:`COVERAGE_COUNT_ROWS`."""
        return self.db.execute(
            "SELECT COUNT(*) FROM messages WHERE mailbox_id=? AND folder_id=? AND "
            "superseded_at IS NULL", (mailbox_id, folder_id)).fetchone()[0]

    def folder_versions(self, mailbox_id: str, folder_id: str) -> int:
        """Every version row of a folder, from its index alone (milliseconds): what
        counting its current messages costs."""
        return self.db.execute("SELECT COUNT(*) FROM messages WHERE mailbox_id=? AND "
                               "folder_id=?", (mailbox_id, folder_id)).fetchone()[0]

    def _has_coverage_table(self) -> bool:
        return self._has_table("folder_coverage")

    def coverage_rows(self, mailbox_id: str) -> list[dict[str, Any]]:
        """A mailbox's folders as listed (``mailbox_folders``) with their last comparison
        (``folder_coverage``, None before the first) and their capture state (the
        ``folders`` row of that folder id, None when no round started), in listing
        order."""
        if not self._has_table("mailbox_folders"):
            return []
        coverage = self._has_coverage_table()
        rows = []
        for row in self.db.execute(
                "SELECT folder_id, total, listed_at FROM mailbox_folders WHERE mailbox_id=? "
                "ORDER BY rowid", (mailbox_id,)):
            entry = dict(row)
            found = self.db.execute(
                "SELECT * FROM folder_coverage WHERE mailbox_id=? AND folder_id=?",
                (mailbox_id, row["folder_id"])).fetchone() if coverage else None
            entry["coverage"] = dict(found) if found else None
            state = self.db.execute(
                "SELECT * FROM folders WHERE mailbox_id=? AND (folder_id=? OR folder_key=?) "
                "ORDER BY folder_id IS NULL LIMIT 1",
                (mailbox_id, row["folder_id"], row["folder_id"])).fetchone()
            entry["state"] = dict(state) if state else None
            rows.append(entry)
        return rows

    def save_coverage(self, mailbox_id: str, folder_id: str, **fields: Any) -> None:
        """Keep one folder's comparison or re-list step (``folder_coverage``)."""
        self.db.execute(_FOLDER_COVERAGE_DDL)
        names = sorted(fields)
        with self.db:
            self.db.execute(
                "INSERT INTO folder_coverage (mailbox_id, folder_id, status) VALUES (?,?,?) "
                "ON CONFLICT (mailbox_id, folder_id) DO NOTHING",
                (mailbox_id, folder_id, fields.get("status", "in_progress")))
            if names:
                self.db.execute(
                    "UPDATE folder_coverage SET " + ", ".join(f"{n}=?" for n in names)
                    + " WHERE mailbox_id=? AND folder_id=?",
                    (*[fields[n] for n in names], mailbox_id, folder_id))

    def coverage_of(self, mailbox_ids: Iterable[str]) -> dict[str, Any]:
        """Graph's counts against the store's for these mailboxes (counts only): the
        folders compared and, per mailbox, Graph's total, the current messages held and
        the shortfall of the folders compared, and how many folders stand in each
        ``status``. Nothing for a mailbox not given."""
        boxes = list(dict.fromkeys(mailbox_ids))
        out = {"folders_compared": 0, "graph_total": 0, "captured": 0, "short": 0,
               "statuses": {}}
        if not boxes or not self._has_coverage_table():
            return out
        for box in boxes:
            for row in self.db.execute(
                    "SELECT status, total, captured, short FROM folder_coverage WHERE "
                    "mailbox_id=?", (box,)):
                out["statuses"][row["status"]] = out["statuses"].get(row["status"], 0) + 1
                if row["captured"] is None or row["total"] is None:
                    continue
                out["folders_compared"] += 1
                out["graph_total"] += row["total"]
                out["captured"] += row["captured"]
                out["short"] += row["short"] or 0
        return out

    def mailbox_graph_coverage(self, mailbox_id: str) -> dict[str, Any]:
        """One mailbox against Graph's own folder counts (AUD-09), for a reader the
        caller already let see it: Graph's total, the current messages held and the
        shortfall over the folders compared, folders per ``status``, and each folder not
        ``whole`` with its total, captured, short, last re-list, reason and what the last
        re-list found (counts only; folders named by their capture key)."""
        out = self.coverage_of([mailbox_id])
        folders = []
        if self._has_coverage_table():
            keys = {r["folder_id"]: r["folder_key"] for r in self.db.execute(
                "SELECT folder_key, folder_id FROM folders WHERE mailbox_id=? AND "
                "folder_id IS NOT NULL", (mailbox_id,))}
            for row in self.db.execute(
                    "SELECT * FROM folder_coverage WHERE mailbox_id=? AND status != 'whole' "
                    "ORDER BY short DESC, folder_id", (mailbox_id,)):
                folders.append({"folder": keys.get(row["folder_id"], row["folder_id"]),
                                "status": row["status"], "reason": row["reason"],
                                "total": row["total"], "captured": row["captured"],
                                "short": row["short"], "checked_at": row["checked_at"],
                                "last_relist_at": row["last_relist_at"],
                                "relist": json.loads(row["detail"]) if row["detail"] else None})
        out["folders"] = folders
        return out

    def _stored_record(self, record: Mapping[str, Any]) -> tuple[str, str | None]:
        """The record JSON without the body (kept once, content-addressed) and the
        body's sha256; identical bodies across changeKeys share one blob."""
        body = record.get("body_text")
        body_sha = None
        if isinstance(body, str):
            raw = body.encode("utf-8")
            body_sha = self.put_blob(raw, sha256(raw).hexdigest(), kind="body")
        stored = {key: value for key, value in record.items() if key != "body_text"}
        return json.dumps(stored, sort_keys=True), body_sha

    def add_version(self, record: Mapping[str, Any], *, folder_id: str, body_status: str,
                    attachments: Sequence[Mapping[str, Any]],
                    attachments_status: str = "complete") -> int:
        """Insert a new message version, superseding the current one. Returns the
        number of versions superseded (0 or 1). ``attachments_status`` is
        ``truncated`` when the attachment listing stopped at a cap."""
        stored, body_sha = self._stored_record(record)
        self._reserve(len(stored))
        now = self.now()
        with self.db:
            superseded = self._supersede_current(record["mailbox"], record["id"], now)
            self.db.execute(
                "INSERT INTO messages (l1_handle, mailbox_id, message_id, change_key, "
                "folder_id, record, digest, body_status, body_sha256, attachments_status, "
                "recorded_at, superseded_at, removed_reason, last_seen_at, sender_key) "
                f"VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,?,{_SENDER_KEY_OF.format('?')})",
                (record["citation"], record["mailbox"], record["id"], record["change_key"],
                 folder_id, stored, record["content_sha256"], body_status, body_sha,
                 attachments_status, now, now, stored))
            self.db.execute("INSERT INTO message_events VALUES (?,?,?)",
                            (record["citation"], "recorded", now))
            for item in attachments:
                self.db.execute("INSERT OR REPLACE INTO attachments " + _ATTACHMENT_COLUMNS,
                                (record["citation"], item["id"], item.get("l1_handle"),
                                 record["mailbox"], json.dumps(item["metadata"], sort_keys=True),
                                 item.get("content_sha256"), item["content_status"], now,
                                 item.get("text_status"), item.get("text_sha256")))
        if any(item["content_status"] == ATTACHMENT_DEFERRED for item in attachments):
            self._mark_deferred(record["mailbox"], folder_id)
        else:   # a version re-listed with its earlier rows kept (same handle)
            self._mark_if_deferred(record["citation"], record["mailbox"], folder_id)
        signal_new(self.path)   # the autopilot's fast feed reads it now
        return superseded

    def fill_body(self, handle: str, record: Mapping[str, Any], body_status: str) -> None:
        """A degraded version's body, read later for the same changeKey (same version):
        every interval row of the handle gets the body; an event records the repair."""
        stored, body_sha = self._stored_record(record)
        now = self.now()
        before = self.db.execute("SELECT record FROM messages WHERE l1_handle=? LIMIT 1",
                                 (handle,)).fetchone()
        with self.db:
            if before is None or _purge_fields(before[0]) != _purge_fields(stored):
                # who it names (or its id) changed under a purge that already read it
                self.forget_purge_state()
            self.db.execute("UPDATE messages SET record=?, digest=?, body_status=?, "
                            "body_sha256=? WHERE l1_handle=?",
                            (stored, record["content_sha256"], body_status, body_sha, handle))
            self.db.execute("INSERT INTO message_events VALUES (?,?,?)",
                            (handle, "body_recovered", now))

    def exclude_attachment(self, message_handle: str, attachment_id: str) -> bool:
        """Mark one deferred attachment whose message the people exclusion refused
        (``ATTACHMENT_EXCLUDED``), so no later pass requests it; nothing else of the row
        changes. Whether it was still deferred."""
        with self.db:
            done = self.db.execute(
                "UPDATE attachments SET content_status=? WHERE message_handle=? AND "
                "attachment_id=? AND content_status=?",
                (ATTACHMENT_EXCLUDED, message_handle, attachment_id,
                 ATTACHMENT_DEFERRED)).rowcount
            if done:
                self.db.execute("INSERT INTO message_events VALUES (?,?,?)",
                                (message_handle, "attachment_excluded", self.now()))
        return bool(done)

    def reopen_item_attachments(self, limit: int | None = None) -> int:
        """Attached emails (Graph item attachments) that were left as ``not_file_attachment``
        listed again as deferred, so the attachment fast path (``integrations.attach_fetch``:
        plan, download as ``<subject>.eml``, read, apply through the capture's own write path,
        its carried-mail exclusion included) fetches them. Only rows of a current message
        version. How many were reopened."""
        from .graph_evidence import ITEM_ATTACHMENT_TYPE
        cap = "" if limit is None else f" LIMIT {int(limit)}"
        with self.db:
            rows = self.db.execute(
                "SELECT a.message_handle, a.attachment_id FROM attachments a JOIN messages m ON "
                "m.l1_handle=a.message_handle AND m.superseded_at IS NULL WHERE "
                "a.content_status='not_file_attachment' AND "
                f"json_extract(a.metadata,'$.kind')=?{cap}", (ITEM_ATTACHMENT_TYPE,)).fetchall()
            for row in rows:
                self.db.execute("UPDATE attachments SET content_status=? WHERE "
                                "message_handle=? AND attachment_id=?",
                                (ATTACHMENT_DEFERRED, row["message_handle"],
                                 row["attachment_id"]))
                self.db.execute("INSERT INTO message_events VALUES (?,?,?)",
                                (row["message_handle"], "attachment_reopened", self.now()))
        return len(rows)

    def fill_attachment(self, message_handle: str, entry: Mapping[str, Any]) -> None:
        with self.db:
            self.db.execute("UPDATE attachments SET l1_handle=?, metadata=?, content_sha256=?, "
                            "content_status=?, text_status=?, text_sha256=? WHERE "
                            "message_handle=? AND attachment_id=?",
                            (entry.get("l1_handle"), json.dumps(entry["metadata"],
                                                                sort_keys=True),
                             entry.get("content_sha256"), entry["content_status"],
                             entry.get("text_status"), entry.get("text_sha256"),
                             message_handle, entry["id"]))
            self.db.execute("INSERT INTO message_events VALUES (?,?,?)",
                            (message_handle, "attachment_recovered", self.now()))
        if entry["content_status"] == ATTACHMENT_DEFERRED:
            row = self._latest(message_handle)
            if row is not None:
                self._mark_deferred(row["mailbox_id"], row["folder_id"])

    def add_attachments(self, message_handle: str, entries: Sequence[Mapping[str, Any]],
                        attachments_status: str) -> int:
        """Attachments of a truncated listing read again for the same version: rows
        not stored yet are added (stored rows are kept as they are) and the
        version's listing state is set, on every interval row of the handle.
        Returns the number of rows added."""
        row = self._latest(message_handle)
        if row is None:
            return 0
        now = self.now()
        added = 0
        with self.db:
            for item in entries:
                added += self.db.execute(
                    "INSERT OR IGNORE INTO attachments " + _ATTACHMENT_COLUMNS,
                    (message_handle, item["id"], item.get("l1_handle"), row["mailbox_id"],
                     json.dumps(item["metadata"], sort_keys=True),
                     item.get("content_sha256"), item["content_status"], now,
                     item.get("text_status"), item.get("text_sha256"))).rowcount
            self.db.execute("UPDATE messages SET attachments_status=?, "
                            "attachment_list_attempts=attachment_list_attempts+1 "
                            "WHERE l1_handle=?", (attachments_status, message_handle))
            if attachments_status not in _TRUNCATED_STATES:
                self.db.execute("INSERT INTO message_events VALUES (?,?,?)",
                                (message_handle, "attachment_list_recovered", now))
        if any(item["content_status"] == ATTACHMENT_DEFERRED for item in entries):
            self._mark_deferred(row["mailbox_id"], row["folder_id"])
        return added

    def text_unread(self, mailbox_id: str | None, folder_id: str | None, limit: int
                    ) -> list[dict[str, Any]]:
        return self.text_unread_page(mailbox_id, folder_id, limit)[0]

    def text_unread_page(self, mailbox_id: str | None, folder_id: str | None, limit: int,
                         after: tuple[int, str] | None = None
                         ) -> tuple[list[dict[str, Any]], tuple[int, str] | None]:
        """Captured attachments of current versions in a folder whose text was never
        read (captured before attachment text), and PDFs whose scanned pages were not
        OCR-read (no engine then, or a failure from before the OCR tool exits were typed
        by tool, ``UNTYPED_OCR_FAILURES``): a later round re-reads their stored bytes,
        once, since the new reading is typed by tool and is not among those; and readings
        an extraction process did not finish (:data:`EXTRACTION_GAPS`), again until
        :data:`EXTRACTION_RETRIES` more of them did not either (then a named gap for good,
        its original kept). ``None`` for
        the mailbox or folder: every one (the run's OCR backlog), newest version first,
        ``after`` the cursor of the page before (newest first only); with the page, the
        cursor of the next (``None``: no more)."""
        # One folder: through the folder index (m.mailbox_id, m.folder_id); every one:
        # through the attachments' text status.
        where = " AND ".join(["1=1"] + (["a.mailbox_id=?"] if mailbox_id is not None else [])
                             + (["m.mailbox_id=a.mailbox_id AND m.folder_id=?"]
                                if folder_id is not None else []))
        newest_first = mailbox_id is None or folder_id is None
        order = "m.version_id DESC" if newest_first else "m.version_id"
        if after is not None:
            if not newest_first:
                raise CaptureError("text_unread_cursor_invalid")
            where += " AND (m.version_id < ? OR (m.version_id = ? AND a.attachment_id > ?))"
        unread = ",".join("?" * len(TEXT_UNREAD))
        rows = self.db.execute(
            "SELECT a.*, m.version_id AS _version FROM attachments a JOIN messages m ON "
            "m.l1_handle=a.message_handle "
            f"AND m.superseded_at IS NULL WHERE {where} AND "
            "a.content_status='captured' AND (a.text_status IS NULL OR a.text_status IN "
            f"({unread}) OR (a.text_status IN (?,?) AND NOT EXISTS (SELECT 1 FROM message_events e "
            f"WHERE e.l1_handle=a.l1_handle AND e.event='text_reextracted')) OR "
            "(a.text_status IN (?,?) AND (SELECT COUNT(*) FROM message_events e "
            "WHERE e.l1_handle=a.l1_handle AND e.event='text_reextracted') < ?)) "
            f"ORDER BY {order}, a.attachment_id LIMIT ?",
            (*[v for v in (mailbox_id, folder_id) if v is not None],
             *(() if after is None else (after[0], after[0], after[1])), *TEXT_UNREAD,
             *UNTYPED_OCR_FAILURES, *EXTRACTION_GAPS, EXTRACTION_RETRIES,
             limit)).fetchall()
        cursor = ((rows[-1]["_version"], rows[-1]["attachment_id"])
                  if len(rows) == limit else None)
        return [{k: r[k] for k in r.keys() if k != "_version"} for r in rows
                if r["text_status"] is None or r["text_status"] in EXTRACTION_GAPS
                or is_paged_file({"mime_type": (meta := json.loads(r["metadata"])).get(
                    "content_type"), "name": meta.get("name")})], cursor

    def text_chain(self, l1_handle: str) -> list[dict[str, Any]]:
        """Every reading of one attachment's text, oldest first (``version`` 1, 2, ...):
        what the capture wrote, unfiltered (the capture's own bookkeeping; a reader goes
        through :meth:`text_versions`). An attachment whose text was read when it was
        captured, before any re-extraction, has that one reading as version 1."""
        rows = [dict(r) for r in self.db.execute(
            "SELECT version, text_status, text_sha256, recorded_at FROM "
            "attachment_text_versions WHERE l1_handle=? ORDER BY version", (l1_handle,))]
        if rows:
            return rows
        found = self.db.execute("SELECT text_status, text_sha256, recorded_at FROM "
                                "attachments WHERE l1_handle=?", (l1_handle,)).fetchone()
        if found is None or found["text_status"] is None:
            return []
        return [{"version": 1, **dict(found)}]

    def text_versions(self, l1_handle: Any, actor: Actor, audience: LiveSourceAudience
                      ) -> list[dict[str, Any]]:
        """The readings of an attachment's text a reader may see (:meth:`text_chain`);
        none for an attachment whose mailbox the reader may not see, or never captured
        (indistinguishable)."""
        if not isinstance(l1_handle, str):
            return []
        found = self.db.execute("SELECT message_handle FROM attachments WHERE l1_handle=?",
                                (l1_handle,)).fetchone()
        if found is None or self._message_row(actor, audience,
                                              found["message_handle"]) is None:
            return []
        return self.text_chain(l1_handle)

    def fill_text(self, l1_handle: str, status: str, text_sha256: str | None) -> None:
        """Text of a captured attachment read again from its stored bytes: a new
        immutable version (:meth:`text_chain`; an earlier reading is kept and its
        citation still resolves to it), and the attachment's current pointer moves to
        it. The same reading again (status and text) is no new version. An event
        records the read either way."""
        with self.db:
            chain = self.text_chain(l1_handle)
            now = self.now()
            if chain and (chain[-1]["text_status"], chain[-1]["text_sha256"]) == \
                    (status, text_sha256):   # read again, same reading: no new version
                self.db.execute("INSERT INTO message_events VALUES (?,?,?)",
                                (l1_handle, "text_reextracted", now))
                return
            if chain and not self.db.execute(
                    "SELECT 1 FROM attachment_text_versions WHERE l1_handle=?",
                    (l1_handle,)).fetchone():   # the reading made at capture: version 1
                self.db.execute("INSERT INTO attachment_text_versions VALUES (?,?,?,?,?)",
                                (l1_handle, 1, chain[0]["text_status"],
                                 chain[0]["text_sha256"], chain[0]["recorded_at"]))
            self.db.execute("INSERT INTO attachment_text_versions VALUES (?,?,?,?,?)",
                            (l1_handle, len(chain) + 1, status, text_sha256, now))
            self.db.execute("UPDATE attachments SET text_status=?, text_sha256=? "
                            "WHERE l1_handle=?", (status, text_sha256, l1_handle))
            self.db.execute("INSERT INTO message_events VALUES (?,?,?)",
                            (l1_handle, "text_reextracted", now))

    def put_text(self, text: str | None) -> str | None:
        """The pinned blob of an attachment's captured text (None without text)."""
        if text is None:
            return None
        raw = text.encode("utf-8")
        return self.put_blob(raw, sha256(raw).hexdigest(), kind="text")

    # ---------------------------------------------------------------- compact storage

    @staticmethod
    def _awaits_reading(text_status: Any, metadata: Mapping[str, Any]) -> bool:
        """Whether a later round reads an attachment's text from its stored bytes again
        (:meth:`text_unread`): never read, a scan whose OCR is pending or had no engine,
        or an OCR failure from before failures were typed. Its bytes are kept."""
        if text_status is None or text_status in UNTYPED_OCR_FAILURES \
                or text_status in EXTRACTION_GAPS:
            return True   # an extraction gap keeps its original for good
        return text_status in TEXT_UNREAD and is_paged_file(
            {"mime_type": metadata.get("content_type"), "name": metadata.get("name")})

    def _pending_rows(self, digest: str | None = None) -> list[sqlite3.Row]:
        """Captured attachments of current versions whose bytes a later reading needs
        (:meth:`_awaits_reading`), with their blob's size; of one blob, or of all."""
        unread = (*TEXT_UNREAD, *UNTYPED_OCR_FAILURES, *EXTRACTION_GAPS)
        marks = ",".join("?" * len(unread))
        rows = self.db.execute(
            "SELECT a.content_sha256 AS digest, a.l1_handle, a.metadata, a.text_status, "
            "a.text_sha256, b.bytes FROM "
            "attachments a JOIN blobs b ON b.sha256=a.content_sha256 AND b.dropped_at IS NULL "
            # ``+``: through the text-status index (the few awaiting a reading), never the
            # content-status one (every captured attachment).
            "WHERE +a.content_status='captured' AND (a.text_status IS NULL OR a.text_status IN "
            f"({marks})) AND EXISTS (SELECT 1 FROM messages m WHERE m.l1_handle="
            "a.message_handle AND m.superseded_at IS NULL)"
            + ("" if digest is None else " AND a.content_sha256=?"),
            (*unread, *(() if digest is None else (digest,)))).fetchall()
        return [r for r in rows if self._awaits_reading(r["text_status"],
                                                        json.loads(r["metadata"]))]

    def pending_ocr_bytes(self) -> int:
        """Bytes of the originals kept only because a later reading needs them (the OCR
        backlog), each blob once."""
        return sum({r["digest"]: r["bytes"] for r in self._pending_rows()}.values())

    def _referenced_as_text(self, digest: str) -> bool:
        return self.db.execute(
            "SELECT 1 FROM messages WHERE body_sha256=? UNION ALL SELECT 1 FROM attachments "
            "WHERE text_sha256=? UNION ALL SELECT 1 FROM attachment_text_versions WHERE "
            "text_sha256=? LIMIT 1", (digest, digest, digest)).fetchone() is not None

    def original_dropped(self, digest: Any) -> bool:
        """Whether the store dropped this attachment original (its readings kept)."""
        row = self.db.execute("SELECT dropped_at FROM blobs WHERE sha256=?",
                              (digest,)).fetchone()
        return row is not None and row["dropped_at"] is not None

    def settle_original(self, digest: str, *, content: bytes | None = None,
                        readings: Mapping[str, Any] | None = None,
                        defer_ocr: bool = False) -> str:
        """Drop an attachment original once nothing needs its bytes (module docstring,
        *Storage*): over :data:`DROP_ORIGINALS_ABOVE`, no current attachment awaiting a
        reading of it, not a body or text, not a container, and every reading a reader
        makes of it (each captured name and type of these bytes, without and with each
        pinned OCR text it has) made from the bytes and kept in its ``.dropped`` form.
        ``content``: its bytes when in hand; ``readings``: readings made already (the
        capture's reader thread). The ``.dropped`` form is written before the bytes go,
        so a reader never finds neither. Returns the outcome (``dropped``, ``kept_small``,
        ``kept_pending``, ``kept_text``, ``kept_container``, ``kept_unreadable``,
        ``unreferenced``, ``absent``).

        ``defer_ocr`` (scope ``ocr`` ``deferred``, ``compact --defer-ocr``): a scan whose
        OCR is pending (``TEXT_UNREAD``) is dropped too; its current attachments get a new
        text version ``ocr_deferred`` keeping the text layer (:data:`OCR_DEFERRED`), read
        later by :func:`ocr_deferred_pass`. An original dropped before is settled again
        when its bytes are in hand (``content``, re-fetched and re-hashed): the readings
        of a new text version (its OCR text) are added to its ``.dropped`` form."""
        row = self.db.execute("SELECT bytes, dropped_at FROM blobs WHERE sha256=?",
                              (digest,)).fetchone()
        if row is None or _SHA256.fullmatch(digest) is None:
            return "absent"
        dropped = row["dropped_at"] is not None
        if dropped and (content is None or sha256(content).hexdigest() != digest):
            blob_pack.unlink(self.blobs, digest)   # an interrupted drop (and its .zst)
            return "dropped"
        if not dropped and row["bytes"] <= DROP_ORIGINALS_ABOVE:
            return "kept_small"
        if not dropped and self._referenced_as_text(digest):
            # Bytes that are their own text (a plain-text or CSV file): kept, compressed.
            self._compress(digest)
            return "kept_text"
        captured = self.db.execute(
            "SELECT l1_handle, metadata, text_status, text_sha256 FROM attachments WHERE "
            "content_sha256=? AND content_status='captured'", (digest,)).fetchall()
        if not captured:
            return "unreferenced"
        pending = self._pending_rows(digest)
        if pending and not (defer_ocr and all(r["text_status"] in TEXT_UNREAD
                                              for r in pending)):
            return "kept_pending"
        if content is None:
            try:
                content = self.blob(digest)
            except (CaptureError, OSError):
                return "kept_unreadable"
        from operating.use_case_parts import is_container
        keys: set[tuple[str, str, str | None]] = set()
        for found in captured:
            mime, name = file_type(json.loads(found["metadata"]))
            if is_container(content, name, mime):
                return "kept_container"   # its members are cited from its bytes
            chain = self.text_chain(found["l1_handle"]) if found["l1_handle"] else []
            keys.add((mime, name, None))
            keys.update((mime, name, ocr_digest(v)) for v in
                        [*chain, dict(found)] if ocr_digest(v) is not None)
        kept = read_dropped(self.blobs, digest)
        have = dict(kept["readings"]) if kept is not None else {}
        have.update(readings or {})
        missing = [k for k in sorted(keys, key=lambda k: reading_key(*k))
                   if reading_key(*k) not in have]

        def text(text_digest: str) -> str | None:
            try:
                return self.blob(text_digest).decode("utf-8")
            except (CaptureError, OSError, UnicodeDecodeError):
                return None
        made = readings_of(content, missing, text)
        if made is None:
            return "kept_unreadable"
        have.update(made)
        from .graph_read import quick_xor_hash
        size = write_dropped(self.blobs, digest, len(content), have, quick_xor_hash(content))
        for found in pending:   # its scans' OCR put off: a new text version, layer kept
            self.fill_text(found["l1_handle"], OCR_DEFERRED, found["text_sha256"])
        with self.db:
            self.db.execute("UPDATE blobs SET dropped_at=COALESCE(dropped_at, ?), "
                            "stored_bytes=? WHERE sha256=?", (self.now(), size, digest))
        blob_pack.unlink(self.blobs, digest)   # the bytes file and its .zst
        return "dropped"

    def _compress(self, digest: str) -> bool:
        """Store a blob kept as its bytes zlib-compressed instead (``<sha256>.z``, written
        before the bytes go); False when it is not stored as its bytes or unreadable."""
        raw = blob_path(self.blobs, digest)
        if not raw.exists():
            return False
        try:
            content = self.blob(digest)
        except (CaptureError, OSError):
            return False
        packed = zlib.compress(content, 6)
        self._write_file(blob_path(self.blobs, digest, COMPRESSED_SUFFIX), packed)
        with self.db:
            self.db.execute("UPDATE blobs SET stored_bytes=? WHERE sha256=?",
                            (len(packed), digest))
        raw.unlink()
        return True

    def ocr_deferred_count(self, mailbox_id: str | None = None) -> int:
        """Attachments of current versions whose scanned pages wait for the
        ``ocr-deferred`` pass (``ocr_deferred``)."""
        return len(self.ocr_deferred_rows(mailbox_id, None))

    def ocr_deferred_rows(self, mailbox_id: str | None, limit: int | None
                          ) -> list[dict[str, Any]]:
        """Current attachments whose OCR was put off with their bytes dropped
        (``ocr_deferred``), newest version first: each one's attachment handle, digest,
        metadata and re-fetch ids."""
        rows = self.db.execute(
            "SELECT a.l1_handle, a.content_sha256, a.metadata, a.mailbox_id, a.attachment_id,"
            " m.message_id FROM attachments a JOIN messages m ON m.l1_handle=a.message_handle "
            "AND m.superseded_at IS NULL WHERE a.content_status='captured' AND "
            "a.text_status=?" + ("" if mailbox_id is None else " AND a.mailbox_id=?")
            + " ORDER BY m.version_id DESC, a.attachment_id"
            + ("" if limit is None else " LIMIT ?"),
            (OCR_DEFERRED, *(() if mailbox_id is None else (mailbox_id,)),
             *(() if limit is None else (limit,)))).fetchall()
        return [dict(r) for r in rows]

    def deferred_attachments(self, mailbox_id: str, folder_id: str | None = None) -> int:
        """Attachments of current versions not downloaded while the OCR backlog was full
        (``deferred:ocr_backlog``), retried by later rounds."""
        sql = ("SELECT COUNT(*) FROM attachments a JOIN messages m ON "
               "m.l1_handle=a.message_handle AND m.superseded_at IS NULL WHERE "
               "a.mailbox_id=? AND a.content_status=?")
        params: list[Any] = [mailbox_id, ATTACHMENT_DEFERRED]
        if folder_id is not None:
            sql += " AND m.folder_id=?"
            params.append(folder_id)
        return self.db.execute(sql, params).fetchone()[0]

    # Whether a folder holds a deferred attachment is asked at every folder round's end
    # under the store lock every lane waits on. As a count it read every deferred
    # attachment of the mailbox (the live store's 248k, 2026-11-04: lanes stalled behind
    # it at each folder completion). The folders that may hold one are kept per mailbox
    # (``_deferred_folders``), read once by one grouped query and added to by every write
    # that can put a deferred attachment in a folder (``_mark_deferred``); a folder in it
    # is checked exactly (and dropped once it holds none), one not in it holds none.
    def _deferred_folders_of(self, mailbox_id: str) -> set[str]:
        cache = self.__dict__.setdefault("_deferred_folders", {})
        folders = cache.get(mailbox_id)
        if folders is None:
            folders = cache[mailbox_id] = {r[0] for r in self.db.execute(
                "SELECT DISTINCT m.folder_id FROM attachments a JOIN messages m ON "
                "m.l1_handle=a.message_handle AND m.superseded_at IS NULL WHERE "
                "a.mailbox_id=? AND a.content_status=?", (mailbox_id, ATTACHMENT_DEFERRED))}
        return folders

    def load_deferred_folders(self, mailbox_ids: Iterable[str] | None = None) -> None:
        """The folders holding a deferred attachment, by one grouped query (a run's start,
        before its lanes share the store lock). ``mailbox_ids`` bounds the preload to the
        run's opened mailboxes; none means every mailbox, as a whole-store caller expects."""
        cache: dict[str, set[str]] = {}
        sql = ("SELECT DISTINCT a.mailbox_id, m.folder_id FROM attachments a JOIN messages m "
               "ON m.l1_handle=a.message_handle AND m.superseded_at IS NULL WHERE "
               "a.content_status=?")
        params: list[Any] = [ATTACHMENT_DEFERRED]
        opened = None if mailbox_ids is None else list(dict.fromkeys(mailbox_ids))
        if opened is not None:
            if not opened:
                self.__dict__["_deferred_folders"] = cache
                return
            sql += " AND a.mailbox_id IN (" + ",".join("?" * len(opened)) + ")"
            params.extend(opened)
        for row in self.db.execute(sql, params):
            cache.setdefault(row[0], set()).add(row[1])
        if opened is not None:
            for mailbox_id in opened:
                cache.setdefault(mailbox_id, set())
        else:
            for mailbox_id in self.db.execute("SELECT mailbox_id FROM mailboxes"):
                cache.setdefault(mailbox_id[0], set())
        self.__dict__["_deferred_folders"] = cache

    def _mark_deferred(self, mailbox_id: str, folder_id: str) -> None:
        cache = self.__dict__.get("_deferred_folders")
        if cache is not None and mailbox_id in cache:
            cache[mailbox_id].add(folder_id)

    def _mark_if_deferred(self, handle: str, mailbox_id: str, folder_id: str) -> None:
        """A version now current in ``folder_id`` (moved there, or back): its folder is
        marked when one of its attachments is deferred (the attachments' key)."""
        if self.db.execute("SELECT 1 FROM attachments WHERE message_handle=? AND "
                           "+content_status=? LIMIT 1",
                           (handle, ATTACHMENT_DEFERRED)).fetchone() is not None:
            self._mark_deferred(mailbox_id, folder_id)

    def has_deferred_attachments(self, mailbox_id: str, folder_id: str) -> bool:
        """Whether a current version of this folder has an attachment deferred by a full
        OCR backlog (``deferred:ocr_backlog``): exact, one indexed probe at most, never a
        read of the mailbox's whole deferred pile."""
        folders = self._deferred_folders_of(mailbox_id)
        if folder_id not in folders:
            return False
        found = self.db.execute(
            "SELECT 1 FROM messages m WHERE m.mailbox_id=? AND m.folder_id=? AND "
            "m.superseded_at IS NULL AND EXISTS (SELECT 1 FROM attachments a WHERE "
            "a.message_handle=m.l1_handle AND +a.content_status=?) LIMIT 1",
            (mailbox_id, folder_id, ATTACHMENT_DEFERRED)).fetchone() is not None
        if not found:
            folders.discard(folder_id)
        return found

    def compact(self, *, vacuum: bool = True, defer_ocr: bool = False,
                free_bytes: Callable[[Path], int] = lambda path: shutil.disk_usage(path).free
                ) -> dict[str, Any]:
        """One-time compaction of a store captured before compact storage (CLI
        ``compact``): bodies and texts stored as they are are compressed; every
        attachment original nothing needs is dropped (:meth:`settle_original`); then the
        SQLite file is rewritten (``VACUUM INTO`` a new file in the same directory,
        checked, swapped in atomically) when the free disk covers the new file, else it
        is left as it is (``vacuum`` ``skipped:<why>``). Counts and bytes only. Never run
        it beside a capture (the CLI holds the host's cycle lock)."""
        before = self._disk_bytes()
        result: dict[str, Any] = {"bytes_before": before, "compressed": 0, "outcomes": {}}
        for digest, kind, size in self.db.execute(
                "SELECT sha256, kind, bytes FROM blobs WHERE dropped_at IS NULL AND "
                "(stored_bytes IS NULL OR stored_bytes=bytes)").fetchall():
            raw = blob_path(self.blobs, digest)
            if not raw.exists() or self.db.execute(
                    "SELECT 1 FROM attachments WHERE content_sha256=? LIMIT 1",
                    (digest,)).fetchone() is not None:
                continue   # an attachment's bytes are settled below, never compressed
            if self._referenced_as_text(digest):
                result["compressed"] += self._compress(digest)
        for (digest,) in self.db.execute(
                "SELECT DISTINCT content_sha256 FROM attachments WHERE content_status="
                "'captured' AND content_sha256 IS NOT NULL ORDER BY content_sha256"
                ).fetchall():
            outcome = self.settle_original(digest, defer_ocr=defer_ocr)
            result["outcomes"][outcome] = result["outcomes"].get(outcome, 0) + 1
        result["pending_ocr_bytes"] = self.pending_ocr_bytes()
        result["vacuum"] = self._vacuum(free_bytes) if vacuum else "skipped:not_asked"
        result["bytes_after"] = self._disk_bytes()
        return result

    def _disk_bytes(self) -> int:
        """Bytes on disk of the store: the SQLite file with its WAL, every blob file."""
        total = 0
        for path in (self.path, self.path.with_name(self.path.name + "-wal")):
            total += path.stat().st_size if path.exists() else 0
        for folder in self.blobs.iterdir():
            if folder.is_dir():
                total += sum(f.stat().st_size for f in folder.iterdir() if f.is_file())
        pack = blob_pack.pack_path(self.blobs)   # the packed small blobs
        total += pack.stat().st_size if pack.exists() else 0
        return total

    def _vacuum(self, free_bytes: Callable[[Path], int]) -> str:
        """Rewrite the SQLite file without its free pages: into a new file beside it,
        checked (integrity and every table's row count), then swapped in by an atomic
        rename. Skipped when the free disk does not cover the new file with a margin, or
        when the WAL cannot be emptied first (another connection reading)."""
        page_size = self.db.execute("PRAGMA page_size").fetchone()[0]
        used = (self.db.execute("PRAGMA page_count").fetchone()[0]
                - self.db.execute("PRAGMA freelist_count").fetchone()[0]) * page_size
        if free_bytes(self.root) < used + used // 10 + 64 * 1024 * 1024:
            return "skipped:disk_space"
        busy = self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        if busy:
            return "skipped:wal_busy"
        target = self.path.with_name(f".{self.path.name}.vacuum.tmp")
        target.unlink(missing_ok=True)
        tables = [r[0] for r in self.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        counts = {t: self.db.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                  for t in tables}
        self.db.execute("VACUUM INTO ?", (str(target),))
        check = sqlite3.connect(target)
        try:
            whole = check.execute("PRAGMA integrity_check").fetchone()[0] == "ok" and all(
                check.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] == n
                for t, n in counts.items())
        finally:
            check.close()
        if not whole:
            target.unlink(missing_ok=True)
            return "skipped:copy_check_failed"
        os.chmod(target, private_mode(self.path, 0o600))
        self.db.close()
        wal = self.path.with_name(self.path.name + "-wal")
        if wal.exists() and wal.stat().st_size:
            target.unlink(missing_ok=True)   # written to since the checkpoint: keep the file
            self._reopen()
            return "skipped:wal_busy"
        os.replace(target, self.path)
        for suffix in ("-wal", "-shm"):
            self.path.with_name(self.path.name + suffix).unlink(missing_ok=True)
        self._reopen()
        return "done"

    def _reopen(self) -> None:
        self.db = sqlite3.connect(self.path, timeout=30)
        self.db.row_factory = sqlite3.Row
        wal_journal(self.db)
        # WAL with synchronous NORMAL: a commit is not fsynced (a checkpoint is), so the
        # many small commits of each message cost no disk flush; a power loss can lose
        # the last commits, never consistency, and every cursor is stored after its rows.
        self.db.execute("PRAGMA synchronous = NORMAL")
        self.db.execute("PRAGMA foreign_keys = ON")
        _sender_functions(self.db)

    def degraded(self, mailbox_id: str, folder_id: str, limit: int, *,
                 deferred: bool = True) -> list[dict[str, Any]]:
        """Current versions in a folder whose body or an attachment read failed
        non-transiently, or whose attachment listing was truncated; a later run
        retries them (whatever their changeKey). ``deferred`` False: not the versions
        whose only fault is an attachment deferred by a full OCR backlog (while it is
        full, a retry defers it again)."""
        rows = self.db.execute(
            "SELECT * FROM messages m WHERE mailbox_id=? AND folder_id=? AND "
            "superseded_at IS NULL AND (body_status LIKE ? OR attachments_status=? OR "
            "EXISTS (SELECT 1 FROM attachments a WHERE a.message_handle=m.l1_handle AND "
            "(a.content_status IN ('unavailable', ?) OR a.content_status LIKE ?))) "
            "ORDER BY version_id LIMIT ?",
            (mailbox_id, folder_id, _DEGRADED_BODY, ATTACHMENTS_TRUNCATED,
             ATTACHMENT_DEFERRED if deferred else "unavailable", _MISMATCH,
             limit)).fetchall()
        return [dict(r) for r in rows]

    def mismatched(self, mailbox_id: str, folder_id: str | None = None) -> int:
        """Attachments of current versions (of one folder, or of the mailbox) whose
        bytes failed verification (``mismatch:*``)."""
        sql = ("SELECT COUNT(*) FROM attachments a JOIN messages m ON "
               "m.l1_handle=a.message_handle AND m.superseded_at IS NULL WHERE "
               "a.mailbox_id=? AND a.content_status >= ? AND a.content_status < ?")
        # ``mismatch:*`` as a range of the status index (LIKE would scan).
        params: list[Any] = [mailbox_id, _MISMATCH[:-1], _MISMATCH[:-2] + ";"]
        if folder_id is not None:
            sql += " AND m.folder_id=?"
            params.append(folder_id)
        return self.db.execute(sql, params).fetchone()[0]

    def truncated_lists(self, mailbox_id: str, folder_id: str | None = None) -> int:
        """Current versions (of one folder, or of the mailbox) whose attachment
        listing is truncated (``truncated`` or ``truncated_capped``)."""
        sql = f"SELECT COUNT(*) FROM messages WHERE mailbox_id=? AND {_TRUNCATED_WHERE}"
        params: list[Any] = [mailbox_id]
        if folder_id is not None:
            sql += " AND folder_id=?"
            params.append(folder_id)
        return self.db.execute(sql, params).fetchone()[0]

    def remove(self, mailbox_id: str, message_id: str, folder_id: str, reason: str) -> int:
        """A delta ``@removed`` for this folder: the current version (if it was in
        this folder) is superseded with the removal reason; history is kept."""
        current = self.current_version(mailbox_id, message_id)
        if current is None or current["folder_id"] != folder_id:
            return 0
        with self.db:
            return self._supersede_current(mailbox_id, message_id, self.now(), reason)

    def reconcile_round(self, mailbox_id: str, folder_id: str, round_started_at: str,
                        received_since: str | None) -> int:
        """After a full (initial) round reached its deltaLink: every current version
        of this folder inside the round's window that the round did not list is gone
        from the source (deleted or moved while a token was stale). It is superseded
        with reason ``absent_after_resync``. Messages older than the window, which a
        windowed round never lists, are left alone."""
        rows = self.db.execute(
            "SELECT DISTINCT message_id FROM messages WHERE mailbox_id=? AND folder_id=? AND "
            "superseded_at IS NULL AND last_seen_at < ? AND "
            "COALESCE((SELECT seen_at FROM message_seen WHERE version_id="
            "messages.version_id), '') < ? AND "
            "json_extract(record, '$.received_at') >= ?",
            (mailbox_id, folder_id, round_started_at, round_started_at,
             received_since or "")).fetchall()
        now = self.now()
        with self.db:
            for row in rows:
                self._supersede_current(mailbox_id, row["message_id"], now,
                                        "absent_after_resync")
        return len(rows)

    # ---------------------------------------------------------------- undecided mail

    def hold_undecided(self, mailbox_id: str, folder_id: str, message_ids: Iterable[str]) -> None:
        """Keep the ids of messages the people guard could not decide (nothing else of
        them), for a re-read once it can (``MailCapture._retry_undecided``)."""
        rows = [(mailbox_id, folder_id, m, self.now()) for m in dict.fromkeys(message_ids)]
        if rows:
            with self.lock, self.db:
                # made with the first held message (a store that never held one has none)
                self.db.execute(_UNDECIDED_DDL)
                self.db.executemany(
                    "INSERT INTO people_undecided (mailbox_id, folder_id, message_id, held_at) "
                    "VALUES (?,?,?,?) ON CONFLICT (mailbox_id, message_id) DO UPDATE SET "
                    "folder_id=excluded.folder_id, tried_at=NULL", rows)

    def clear_undecided(self, mailbox_id: str, message_ids: Iterable[str]) -> None:
        ids = [(mailbox_id, m) for m in message_ids]
        if ids and self._has_undecided_table():
            with self.lock, self.db:
                self.db.executemany("DELETE FROM people_undecided WHERE mailbox_id=? AND "
                                    "message_id=?", ids)

    def undecided(self, mailbox_id: str, folder_id: str, limit: int) -> list[str]:
        """Up to ``limit`` held ids of this folder, the least recently tried first."""
        if not self._has_undecided_table():
            return []
        return [r[0] for r in self.db.execute(
            "SELECT message_id FROM people_undecided WHERE mailbox_id=? AND folder_id=? "
            "ORDER BY tried_at IS NOT NULL, tried_at, held_at LIMIT ?",
            (mailbox_id, folder_id, limit))]

    def tried_undecided(self, mailbox_id: str, message_id: str) -> None:
        with self.lock, self.db:
            self.db.execute("UPDATE people_undecided SET tried_at=? WHERE mailbox_id=? AND "
                            "message_id=?", (self.now(), mailbox_id, message_id))

    def remember_withheld(self, keys: Iterable[Any]) -> int:
        """Remember messages an excluded person sent or received (``message_key``s, never
        the message): no mailbox stores a copy of one from now on (``is_withheld``), and the
        next run's ``purge_withheld`` deletes any copy stored before. Returns how many were
        new."""
        rows = [(k, self.now()) for k in dict.fromkeys(keys)
                if isinstance(k, str) and re.fullmatch(r"[0-9a-f]{64}", k)]
        if not rows:
            return 0
        with self.lock, self.db:
            self.db.execute(_WITHHELD_DDL)
            before = self.db.total_changes
            self.db.executemany("INSERT OR IGNORE INTO people_withheld VALUES (?,?)", rows)
            return self.db.total_changes - before

    def message_keys(self, pairs: Iterable[tuple[str, str]]) -> list[str]:
        """The ``people_withheld`` keys of these stored messages (every version's
        internetMessageId, hashed): what a purge of them remembers. Read-only."""
        keys: set[str] = set()
        for box, mid in pairs:
            for (imid,) in self.db.execute(
                    "SELECT DISTINCT json_extract(record, '$.internet_message_id') FROM "
                    "messages WHERE mailbox_id=? AND message_id=?", (box, mid)):
                key = withheld_message_key(imid)
                if key:
                    keys.add(key)
        return sorted(keys)

    def remembered_copies(self, *, indexed: bool = False) -> list[tuple[str, str]]:
        """Every stored message (``(mailbox id, message id)``) whose internetMessageId is
        remembered in ``people_withheld``: the next run's ``purge_withheld`` deletes it.
        ``indexed``: through ``message_keys``, which the caller has just made complete
        (``purge_withheld``); otherwise a read of every record. Read-only."""
        if not self._has_withheld_table() or self.db.execute(
                "SELECT 1 FROM people_withheld LIMIT 1").fetchone() is None:
            return []
        if indexed:
            return sorted({(b, m) for b, m in self.db.execute(
                "SELECT DISTINCT m.mailbox_id, m.message_id FROM people_withheld w JOIN "
                "message_keys k ON k.message_key=w.message_key JOIN messages m ON "
                "m.version_id=k.version_id")})
        self.db.create_function("plx_message_key", 1, withheld_message_key,
                                deterministic=True)
        return sorted({(b, m) for b, m in self.db.execute(
            "SELECT DISTINCT mailbox_id, message_id FROM messages WHERE "
            "plx_message_key(json_extract(record, '$.internet_message_id')) IN "
            "(SELECT message_key FROM people_withheld)")})

    def purged_handles(self) -> list[str]:
        """The L1 handles a capture purge deleted whose derived copies are still to go
        (``purged_handles``). Read-only."""
        if not self.purged_handles_table():
            return []
        return [h for (h,) in self.db.execute(
            "SELECT l1_handle FROM purged_handles ORDER BY l1_handle")]

    def forget_purged(self, handles: Iterable[str]) -> int:
        """Drop these handles from the journal (their derived copies are gone)."""
        rows = [(h,) for h in dict.fromkeys(handles) if isinstance(h, str)]
        if not rows or not self.purged_handles_table():
            return 0
        with self.lock, self.db:
            before = self.db.total_changes
            self.db.executemany("DELETE FROM purged_handles WHERE l1_handle=?", rows)
            return self.db.total_changes - before

    # ------------------------------------------------- carried mail (DOC-008)

    def carried_walk(self, digest: Any, code: str) -> tuple[Any] | None:
        """The kept walk of a container's carried mails (``integrations.carried_mail``,
        ``(walk,)``; ``(None,)``: it carries none) made by ``code``, else None (never
        walked, walked by other code, or unreadable as kept). Read-only."""
        from . import carried_mail
        if not isinstance(digest, str) or not self._has_table("carried_people"):
            return None
        row = self.db.execute("SELECT code, walk FROM carried_people WHERE "
                              "content_sha256=?", (digest,)).fetchone()
        if row is None or row[0] != code:
            return None
        try:
            return (carried_mail.decode(row[1]),)
        except (ValueError, TypeError):
            return None

    def keep_carried(self, rows: Iterable[tuple[str, Any]], code: str) -> int:
        """Keep walks (``(container digest, walk)``) under ``code``; returns how many."""
        from . import carried_mail
        now = self.now()
        values = [(d, code, carried_mail.encode(w), now) for d, w in rows
                  if isinstance(d, str) and _SHA256.fullmatch(d)]
        if not values:
            return 0
        with self.lock, self.db:
            self.db.execute(_CARRIED_DDL)
            self.db.executemany("INSERT INTO carried_people VALUES (?,?,?,?) ON CONFLICT"
                                "(content_sha256) DO UPDATE SET code=excluded.code, "
                                "walk=excluded.walk, walked_at=excluded.walked_at", values)
        return len(values)

    def _has_table(self, name: str) -> bool:
        return self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND "
                               "name=?", (name,)).fetchone() is not None

    def blob_head(self, digest: str, size: int = 4096) -> bytes | None:
        """The first ``size`` bytes of a blob (its bytes form, else the start of its
        compressed form), unverified: enough to tell what it may be. None when gone."""
        try:
            return blob_pack.head(self.blobs, digest, size)   # as they are, or their .zst
        except FileNotFoundError:
            pass
        except OSError:
            return None
        try:
            with blob_pack.open_blob(self.blobs, digest, COMPRESSED_SUFFIX) as handle:
                return zlib.decompressobj().decompress(handle.read(size), size)
        except (OSError, zlib.error):
            return None

    def withhold_attachments(self, handles: Mapping[str, str]) -> dict[str, int]:
        """Withhold stored attachments in place (``{l1 handle: content status}``: the
        DOC-008 verdict, ``excluded:people`` or ``withheld:carried_mail_undecided``): each
        row keeps its message and id but loses its bytes, text, text history and handle,
        as an attachment the capture dropped; the handles are journalled in
        ``purged_handles`` (their derived copies go with ``mail_exclusion_purge``), and
        every blob nothing references any more is deleted with its file."""
        rows = [(h, s) for h, s in handles.items() if isinstance(h, str) and s in (
            ATTACHMENT_EXCLUDED, ATTACHMENT_CARRIED_UNDECIDED)]
        counts = {"attachments": 0, "text_versions": 0, "blobs": 0}
        if not rows:
            return counts
        db = self.db
        with self.lock:
            db.execute("CREATE TEMP TABLE IF NOT EXISTS withhold_attachments (h TEXT "
                       "PRIMARY KEY, s TEXT NOT NULL)")
            db.execute("CREATE TEMP TABLE IF NOT EXISTS purge_blobs (d TEXT PRIMARY KEY)")
            try:
                with db:
                    db.execute("DELETE FROM temp.withhold_attachments")
                    db.execute("DELETE FROM temp.purge_blobs")
                    db.executemany("INSERT OR IGNORE INTO temp.withhold_attachments VALUES "
                                   "(?,?)", rows)
                    db.execute(
                        "INSERT OR IGNORE INTO temp.purge_blobs SELECT d FROM (SELECT "
                        "content_sha256 AS d FROM attachments WHERE l1_handle IN (SELECT h "
                        "FROM temp.withhold_attachments) UNION SELECT text_sha256 FROM "
                        "attachments WHERE l1_handle IN (SELECT h FROM "
                        "temp.withhold_attachments) UNION SELECT text_sha256 FROM "
                        "attachment_text_versions WHERE l1_handle IN (SELECT h FROM "
                        "temp.withhold_attachments)) WHERE d IS NOT NULL")
                    db.execute(_PURGED_DDL)
                    db.execute("INSERT OR IGNORE INTO purged_handles SELECT a.l1_handle, ? "
                               "FROM attachments a WHERE a.l1_handle IN (SELECT h FROM "
                               "temp.withhold_attachments)", (self.now(),))
                    db.execute("DROP TRIGGER attachment_text_versions_no_delete")
                    counts["text_versions"] = db.execute(
                        "DELETE FROM attachment_text_versions WHERE l1_handle IN (SELECT h "
                        "FROM temp.withhold_attachments)").rowcount
                    db.execute(_TEXT_NO_DELETE)
                    db.execute("DELETE FROM message_events WHERE l1_handle IN (SELECT h "
                               "FROM temp.withhold_attachments)")
                    counts["attachments"] = db.execute(
                        "UPDATE attachments SET content_status=(SELECT s FROM "
                        "temp.withhold_attachments WHERE h=attachments.l1_handle), "
                        "content_sha256=NULL, text_status=NULL, text_sha256=NULL, "
                        "l1_handle=NULL WHERE l1_handle IN (SELECT h FROM "
                        "temp.withhold_attachments)").rowcount
                    db.execute(
                        "DELETE FROM temp.purge_blobs WHERE d IN (SELECT body_sha256 FROM "
                        "messages UNION SELECT content_sha256 FROM attachments UNION SELECT "
                        "text_sha256 FROM attachments UNION SELECT text_sha256 FROM "
                        "attachment_text_versions)")
                    gone = [d for (d,) in db.execute("SELECT d FROM temp.purge_blobs")]
                    counts["blobs"] = db.execute(
                        "DELETE FROM blobs WHERE sha256 IN (SELECT d FROM temp.purge_blobs)"
                    ).rowcount
                    if self._has_table("carried_people"):   # who the gone mail named
                        db.execute("DELETE FROM carried_people WHERE content_sha256 IN "
                                   "(SELECT d FROM temp.purge_blobs)")
                for digest in gone:   # after the commit: a file is never missing for a row
                    if _SHA256.fullmatch(digest):
                        for suffix in ("", COMPRESSED_SUFFIX, DROPPED_SUFFIX):
                            blob_pack.unlink(self.blobs, digest, suffix)
            finally:
                db.execute("DROP TABLE IF EXISTS temp.withhold_attachments")
                db.execute("DROP TABLE IF EXISTS temp.purge_blobs")
                if db.in_transaction:
                    db.commit()
        return counts

    def purged_handles_table(self) -> bool:
        return self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND "
                               "name='purged_handles'").fetchone() is not None

    def _has_withheld_table(self) -> bool:
        return self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND "
                               "name='people_withheld'").fetchone() is not None

    def is_withheld(self, internet_message_id: Any) -> bool:
        """Whether a copy of this message was withheld in some mailbox (an excluded person
        sent or received it): it is never stored."""
        key = withheld_message_key(internet_message_id)
        return key is not None and self._has_withheld_table() and self.db.execute(
            "SELECT 1 FROM people_withheld WHERE message_key=?", (key,)).fetchone() is not None

    def _has_undecided_table(self) -> bool:
        return self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND "
                               "name='people_undecided'").fetchone() is not None

    def has_undecided(self, mailbox_id: str, folder_id: str) -> bool:
        if not self._has_undecided_table():
            return False
        return self.db.execute("SELECT 1 FROM people_undecided WHERE mailbox_id=? AND "
                               "folder_id=? LIMIT 1", (mailbox_id, folder_id)
                               ).fetchone() is not None

    # ---------------------------------------------------------------- exclusion

    def record_tenant_listing(self, people: Any) -> int:
        """Replace the recorded tenant listing with the one ``people`` (a bound guard)
        was bound with, so an offline reader decides by it (``people_exclusion.
        with_directory``); the number of rows, 0 when the guard holds no complete listing
        (the earlier one stays, aging out by its read time)."""
        from . import people_exclusion as pe
        found = pe.tenant_listing_rows(people) if isinstance(people, PeopleExclusion) \
            else None
        if found is None or not found[1]:
            return 0
        at, rows = found
        domains = None
        if people.groups_listed:
            domains = json.dumps(sorted(set(self.group_domains()) | people.group_domains()))
        with self.db:
            self.db.execute("DELETE FROM tenant_listing")
            self.db.executemany("INSERT INTO tenant_listing VALUES (?,?,?)", rows)
            self.db.execute("INSERT INTO meta VALUES ('tenant_listing_at', ?) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (at,))
            if domains is not None:
                self.db.execute("INSERT INTO meta VALUES ('group_domains', ?) ON "
                                "CONFLICT(key) DO UPDATE SET value=excluded.value", (domains,))
            # beside it, the tenant's addresses it does not clear (digests only), with the
            # same read time: absent (no complete groups listing), the old record no
            # longer matches the listing's time and decides nothing
            withheld = pe.tenant_withheld_rows(people)
            if withheld is not None:
                self.db.execute(_TENANT_WITHHELD_DDL)
                # the excluded people's alias history (review 11-22): an address once
                # theirs stays theirs; with every address they sent from in their own
                # captured mailbox (its sent items and drafts)
                history, complete = self._alias_history(people)
                self.db.execute("DELETE FROM tenant_withheld WHERE kind <> 'excluded'")
                self.db.executemany("INSERT INTO tenant_withheld VALUES (?, ?) ON CONFLICT"
                                    "(digest) DO UPDATE SET kind = CASE WHEN tenant_withheld."
                                    "kind = 'excluded' THEN 'excluded' ELSE excluded.kind END",
                                    [*withheld[1], *((d, "excluded") for d in history)])
                self.db.execute("INSERT INTO meta VALUES ('tenant_withheld_at', ?) ON "
                                "CONFLICT(key) DO UPDATE SET value=excluded.value",
                                (withheld[0],))
                self.db.execute("INSERT INTO meta VALUES ('tenant_alias_history', ?) ON "
                                "CONFLICT(key) DO UPDATE SET value=excluded.value",
                                ("complete" if complete else "partial",))
        return len(rows)

    def _alias_history(self, people: Any) -> tuple[set[str], bool]:
        """(digests of every address an excluded person sent from in their own captured
        mailbox: its ``sentitems`` and ``drafts`` messages, any version, whether the
        history is complete): complete only when every excluded person's mailbox is
        captured with its sent items folder listed (until then an address no listing
        holds decides nothing offline, ``people_exclusion.mail_capture_tenant_withheld``)."""
        from . import people_exclusion as pe
        ids = sorted(getattr(people, "_ids", ()) or ())
        out: set[str] = set()
        complete = bool(ids)
        for oid in ids:
            listed = self.db.execute(
                "SELECT 1 FROM folders WHERE mailbox_id = ? AND folder_key = 'sentitems' "
                "AND folder_id IS NOT NULL", (oid,)).fetchone()
            complete = complete and listed is not None
            for (sender,) in self.db.execute(
                    "SELECT DISTINCT lower(json_extract(m.record, '$.from')) FROM messages m "
                    "JOIN folders f ON f.mailbox_id = m.mailbox_id AND f.folder_id = "
                    "m.folder_id WHERE m.mailbox_id = ? AND f.folder_key IN ('sentitems', "
                    "'drafts')", (oid,)):
                if isinstance(sender, str) and sender.count("@") == 1:
                    out.add(pe.address_digest(sender))
        return out, complete

    def group_domains(self) -> list[str]:
        """The mail domains complete groups listings held list addresses in (domains only),
        so a run whose listing fails still withholds an address in one (it may be a list)."""
        found = self.db.execute("SELECT value FROM meta WHERE key='group_domains'").fetchone()
        try:
            value = json.loads(found[0]) if found else []
        except (TypeError, ValueError):
            return []
        return [d for d in value if isinstance(d, str)] if isinstance(value, list) else []

    def record_mailbox_kinds(self, kinds: Mapping[str, str], *,
                             listing_complete: bool = False) -> None:
        """The kind (``shared`` or ``personal``, ``mailbox_kind``) of each mailbox a
        directory listing named, replacing what an earlier listing recorded; a mailbox
        recorded ``personal`` once keeps when it first was (``personal_at``, never
        cleared: readers then hold it personal unless allowed by id). Any other value is
        not recorded (unknown: read as personal). ``listing_complete``: the listing named
        every mailbox, so one it no longer names is unknown again (``personal``, its
        ``personal_at`` kept). No kinds: nothing changes (a listing that decided none)."""
        now = self.now()
        rows = [(str(oid).strip().lower(), kind, now) for oid, kind in kinds.items()
                if kind in ("shared", "personal")]
        if not rows:
            return
        with self.lock, self.db:
            self.db.executemany(
                "INSERT INTO mailbox_purpose (mailbox_id, purpose, decided_at, personal_at) "
                "VALUES (?1, ?2, ?3, CASE WHEN ?2 = 'personal' THEN ?3 END) "
                "ON CONFLICT(mailbox_id) DO UPDATE SET purpose=excluded.purpose, "
                "decided_at=excluded.decided_at, personal_at=COALESCE("
                "mailbox_purpose.personal_at, excluded.personal_at)", rows)
            if listing_complete:
                self.db.execute("CREATE TEMP TABLE IF NOT EXISTS listed_kinds "
                                "(mailbox_id TEXT PRIMARY KEY)")
                self.db.execute("DELETE FROM temp.listed_kinds")
                self.db.executemany("INSERT OR IGNORE INTO temp.listed_kinds VALUES (?)",
                                    [(oid,) for oid, _kind, _now in rows])
                self.db.execute(
                    "UPDATE mailbox_purpose SET purpose='personal', decided_at=? WHERE "
                    "purpose <> 'personal' AND mailbox_id NOT IN (SELECT mailbox_id FROM "
                    "temp.listed_kinds)", (now,))

    def record_directory(self, departments: Mapping[str, Any]) -> None:
        """The directory department (any JSON value) of each mailbox a directory-wide
        listing named, recorded before the run so the deny list decides on it at read."""
        now = self.now()
        with self.db:
            self.db.executemany(
                "INSERT INTO mailbox_directory VALUES (?,?,?) ON CONFLICT(mailbox_id) DO "
                "UPDATE SET department=excluded.department, listed_at=excluded.listed_at",
                [(str(oid).lower(), json.dumps(value), now)
                 for oid, value in departments.items()])

    def _withholds(self, people: Any = None, *, undecided: bool = True
                   ) -> Callable[[Mapping[str, Any]], bool] | None:
        """What the exclusion in effect now withholds (decision
        2026-10-21-mail-exclusion-retroactive): ``check(row)`` over a ``_MAILBOX_ROWS``
        row, true for a mailbox whose recorded object ids (its addresses too once the
        guard is bound) name an excluded person, or that a directory-wide listing named
        and the deny list matches (addresses, department). The guard is ``people``, else
        the store's, else the process environment's; the deny list the store's, else the
        shipped one. None: every mailbox is withheld (a configured guard that cannot
        decide). No list configured at all applies no people check here: the store cannot
        know who is excluded, and the case runtime serves no captured mail without a
        usable guard (``operating.ontology_tools_evidence``). A deny list that cannot
        decide withholds every listed mailbox; ``undecided=False`` (the purge) keeps them
        instead, so an unusable list never deletes."""
        guard = people if people is not None else (
            self.people if self.people is not None else _env_people())
        if not _usable(guard):
            if getattr(guard, "unavailable", None) != "excluded_people_oids_absent":
                return None
            guard = None
        deny: list[Any] = []

        def withheld(row: Mapping[str, Any]) -> bool:
            identities = [row["mailbox_id"], row["upn"], *json.loads(row["identities"])]
            if guard is not None:
                try:
                    if guard.excluded(v for v in identities
                                      if guard.bound or is_object_id(v)):
                        return True
                except ExclusionUnavailable:
                    return undecided
            if row["listed_at"] is None:
                return False
            if not deny:
                deny.append(self.deny if self.deny is not None else _default_deny())
            if deny[0] is None:
                return undecided
            department = row["department"]
            return deny[0].denies({
                "userPrincipalName": row["upn"],
                "proxyAddresses": [f"smtp:{v}" for v in identities
                                   if isinstance(v, str) and "@" in v],
                "department": None if department is None else json.loads(department)})
        return withheld

    def withheld_mailboxes(self, people: Any = None) -> list[str] | None:
        """The captured mailboxes the exclusion withholds now (None: every one)."""
        withholds = self._withholds(people)
        if withholds is None:
            return None
        return [row["mailbox_id"] for row in self.db.execute(_MAILBOX_ROWS) if withholds(row)]

    def held(self, mailbox_ids: Sequence[str]) -> dict[str, Any]:
        """What the store holds of these mailboxes, unfiltered (the capture's own check,
        ``mail_directory_scope.run_cli``): mailbox rows, items (message versions plus
        attachments) and the items' handles, to be resolved as a reader."""
        marks = ",".join("?" * len(mailbox_ids))
        if not mailbox_ids:
            return {"mailboxes": 0, "items": 0, "handles": []}
        boxes = self.db.execute(f"SELECT COUNT(*) FROM mailboxes WHERE mailbox_id IN "
                                f"({marks})", list(mailbox_ids)).fetchone()[0]
        versions = self.db.execute(f"SELECT l1_handle FROM messages WHERE mailbox_id IN "
                                   f"({marks})", list(mailbox_ids)).fetchall()
        attachments = self.db.execute(f"SELECT l1_handle FROM attachments WHERE mailbox_id "
                                      f"IN ({marks})", list(mailbox_ids)).fetchall()
        handles = sorted({h for (h,) in [*versions, *attachments] if h})
        return {"mailboxes": boxes, "items": len(versions) + len(attachments),
                "handles": handles}

    def purge_withheld(self, people: PeopleExclusion, *, full: bool = False
                       ) -> dict[str, int]:
        """Delete what the exclusion withholds (a capture run, its guard prepared): each
        withheld mailbox whole, and in every other mailbox each message (every version)
        whose sender or To/Cc/Bcc recipient is an excluded person (the guard bound), with
        every other mailbox's copy of a message whose Bcc names one (only the sender's
        copy carries Bcc), and every copy of a message remembered as withheld, their
        attachments, attachment text readings and events; then every blob nothing
        references any more, with its file. Nothing is deleted on a guard or deny list that
        cannot decide. Returns the ``PURGE_COUNTS``.

        Incremental (``_PURGE_STATE``): the message records are read whole only when the
        exclusion differs from the one the last purge ran under (``purge_digest``), on the
        first purge, on ``full``, and whenever the recorded state cannot be read or does not
        hold (fail closed). Otherwise only the versions stored since the last purge
        (``version_id`` is AUTOINCREMENT: never reused) are read for addresses, every
        address held undecided is decided again (one now excluded: the whole store is
        read), and remembered messages are found through ``message_keys``. Mailboxes are
        always decided whole (one row each)."""
        counts = dict.fromkeys(PURGE_COUNTS, 0)
        withholds = self._withholds(people, undecided=False) if _usable(people) else None
        if withholds is None:
            return counts
        db = self.db
        digest = _purge_digest(people)
        top = self._version_mark()
        since = None if full else self._purge_since(digest, top)
        boxes = [row["mailbox_id"] for row in db.execute(_MAILBOX_ROWS) if withholds(row)]
        addresses: list[str] = []
        undecided = 0
        undecided_found: set[str] = set()
        if people.bound:
            scoped = "" if since is None else f" WHERE messages.version_id > {int(since)}"
            found = [a for (a,) in db.execute(
                "SELECT DISTINCT lower(json_extract(record, '$.from')) FROM messages" + scoped
                + " UNION SELECT DISTINCT lower(j.value) FROM messages, json_each("
                "messages.record, '$.to') j" + scoped + " UNION SELECT DISTINCT lower(j.value) "
                "FROM messages, json_each(messages.record, '$.cc') j" + scoped + " UNION "
                "SELECT DISTINCT lower(j.value) FROM messages, json_each(messages.record, "
                "'$.bcc') j" + scoped)]
            held = set()
            if since is not None and self._has_table("undecided_addresses"):
                # every address held undecided is decided again on each run
                held = {a for (a,) in db.execute("SELECT address FROM undecided_addresses")}
            for address in dict.fromkeys([*found, *sorted(held)]):
                if not isinstance(address, str):
                    continue
                try:
                    if people.is_excluded(address):
                        if address in held:
                            # held undecided until now, so never purged: its mail may be
                            # anywhere in the store
                            return self.purge_withheld(people, full=True)
                        addresses.append(address)
                except ExclusionUnavailable:
                    # A list whose members cannot all be read and confirmed (or, with no
                    # complete groups listing, an address that may be one): undecided, so
                    # nothing is deleted on it. Raised here it failed every capture run
                    # (2026-11-12: one hidden-membership list in the store stopped mail
                    # capture for the day); the capture holds new mail to it by id.
                    undecided += 1
                    undecided_found.add(address.strip(" "))   # as SQL trim()
            self._record_undecided(undecided_found)
        self.purge_undecided = undecided
        # every copy of a message remembered as withheld (stored in a mailbox before the
        # copy that showed the excluded person was read)
        self._key_messages(since, top)
        remembered = self.remembered_copies(indexed=True)
        if boxes or addresses or remembered:
            counts = self._purge(boxes, addresses, remembered, since=since, keyed=True)
        self._save_purge_state(digest, top)
        return counts

    def _version_mark(self) -> int:
        """The highest ``version_id`` ever given (``sqlite_sequence``: AUTOINCREMENT, so a
        purge deleting the newest versions never moves it back), else the highest stored."""
        stored = self.db.execute("SELECT COALESCE(MAX(version_id), 0) FROM messages"
                                 ).fetchone()[0]
        try:
            row = self.db.execute("SELECT seq FROM sqlite_sequence WHERE name='messages'"
                                  ).fetchone()
        except sqlite3.OperationalError:
            row = None
        given = row[0] if row and type(row[0]) is int else 0
        return max(stored, given)

    def _undecided_count(self) -> int:
        if not self._has_table("undecided_addresses"):
            return 0
        return self.db.execute("SELECT COUNT(*) FROM undecided_addresses").fetchone()[0]

    def _purge_since(self, digest: str | None, top: int) -> int | None:
        """The ``version_id`` the last purge read the store through under this same
        exclusion; None (read the whole store) when there is none, it cannot be read, it
        was made under another exclusion or schema, or the key table it relies on is
        missing or ahead of the store."""
        if digest is None or not self._has_table("message_keys"):
            return None
        try:
            row = self.db.execute("SELECT value FROM meta WHERE key=?",
                                  (_PURGE_STATE,)).fetchone()
            state = json.loads(row[0]) if row else None
        except (sqlite3.Error, TypeError, ValueError):
            return None
        if not isinstance(state, dict) or state.get("v") != 1 \
                or state.get("digest") != digest:
            return None
        if state.get("undecided") != self._undecided_count():
            return None   # the held undecided addresses are not the ones it left
        through = state.get("through")
        if type(through) is not int or not 0 <= through <= top:
            return None
        keyed = self.db.execute("SELECT MAX(version_id) FROM message_keys").fetchone()[0]
        if keyed is not None and keyed > through:
            return None
        return through

    def _save_purge_state(self, digest: str | None, top: int) -> None:
        with self.db:
            if digest is None:
                self.db.execute("DELETE FROM meta WHERE key=?", (_PURGE_STATE,))
                return
            self.db.execute(
                "INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET "
                "value=excluded.value",
                (_PURGE_STATE, json.dumps({"v": 1, "digest": digest, "through": top,
                                           "undecided": self._undecided_count()})))

    def forget_purge_state(self) -> None:
        """The next purge reads the whole store (a stored record was rewritten)."""
        self.db.execute("DELETE FROM meta WHERE key=?", (_PURGE_STATE,))

    def _key_messages(self, since: int | None, top: int) -> None:
        """Keep ``message_keys`` for every stored version after ``since`` (None: rebuilt
        for the whole store) through ``top``."""
        db = self.db
        with db:
            db.execute(_MESSAGE_KEYS_DDL)
            db.execute(_MESSAGE_KEYS_INDEX)
            if since is None:
                # a rebuild: no state survives to trust the table half-filled
                db.execute("DELETE FROM meta WHERE key=?", (_PURGE_STATE,))
                db.execute("DELETE FROM message_keys")
            else:
                db.execute("DELETE FROM message_keys WHERE version_id > ?", (since,))
        # one short write transaction per chunk: other writers are never held for the
        # length of a whole-store read (a partial table is never trusted: ``_purge_since``)
        last = since or 0
        while True:
            rows = db.execute(
                "SELECT version_id, json_extract(record, '$.internet_message_id') FROM "
                "messages WHERE version_id > ? AND version_id <= ? ORDER BY version_id "
                "LIMIT 5000", (last, top)).fetchall()
            if not rows:
                break
            last = rows[-1][0]
            with db:
                db.executemany("INSERT OR REPLACE INTO message_keys VALUES (?, ?)",
                               [(v, k) for v, k in ((v, withheld_message_key(i))
                                                    for v, i in rows) if k])
        self._keys_bytes = self._measure_keys_bytes()

    def _record_undecided(self, found: set[str]) -> None:
        """Keep exactly ``found`` (lowered, trimmed) as the addresses every reader withholds
        mail to (``undecided_free_sql``): one still undecided keeps its ``since``, a new
        one starts now, one decided since is forgotten. Only a purge that decided every
        stored address calls it (a guard bound and usable)."""
        now = self.now()
        db = self.db
        if not found and not self._has_table("undecided_addresses"):
            return   # none undecided and none ever recorded: nothing to keep or forget
        with db:
            db.execute(_UNDECIDED_ADDRESSES_DDL)
            db.execute("CREATE TEMP TABLE IF NOT EXISTS undecided_now (a TEXT PRIMARY KEY)")
            try:
                db.execute("DELETE FROM temp.undecided_now")
                db.executemany("INSERT OR IGNORE INTO temp.undecided_now VALUES (?)",
                               [(a,) for a in sorted(found) if a])
                db.execute("DELETE FROM undecided_addresses WHERE address NOT IN "
                           "(SELECT a FROM temp.undecided_now)")
                db.execute("INSERT INTO undecided_addresses SELECT a, ?, ? FROM "
                           "temp.undecided_now WHERE true ON CONFLICT(address) DO UPDATE "
                           "SET checked_at=excluded.checked_at", (now, now))
            finally:
                db.execute("DROP TABLE IF EXISTS temp.undecided_now")

    def undecided_since(self) -> dict[str, Any]:
        """How many addresses every reader withholds mail to as undecided, and the
        oldest ``since`` among them (None: none), counts and times only."""
        try:
            row = self.db.execute("SELECT COUNT(*), MIN(since) FROM "
                                  "undecided_addresses").fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
            return {"addresses": 0, "oldest_since": None}
        return {"addresses": row[0], "oldest_since": row[1]}

    def purge_messages(self, pairs: Iterable[tuple[str, str]]) -> dict[str, int]:
        """Delete these messages (``(mailbox id, message id)``, every version) and every
        other mailbox's copy of them (the same ``internet_message_id``), with their
        attachments, attachment text readings, events and the blobs nothing references any
        more: a message a later check found excluded (``operating.mail_exclusion_purge``: an
        excluded person in Bcc of a copy stored before Bcc was read). Returns the
        ``PURGE_COUNTS``."""
        pairs = sorted({(str(b), str(m)) for b, m in pairs})
        if not pairs:
            return dict.fromkeys(PURGE_COUNTS, 0)
        return self._purge([], [], pairs)

    def copies_of(self, pairs: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
        """Every stored message (``(mailbox id, message id)``) that is one of ``pairs`` or a
        copy of one in any mailbox (the same non-empty ``internet_message_id``): what
        :meth:`purge_messages` deletes. Read-only."""
        db = self.db
        db.execute("CREATE TEMP TABLE IF NOT EXISTS copy_pairs (b TEXT, m TEXT, "
                   "PRIMARY KEY (b, m))")
        db.execute("CREATE TEMP TABLE IF NOT EXISTS copy_ids (i TEXT PRIMARY KEY)")
        try:
            db.execute("DELETE FROM temp.copy_pairs")
            db.execute("DELETE FROM temp.copy_ids")
            db.executemany("INSERT OR IGNORE INTO temp.copy_pairs VALUES (?,?)",
                           sorted({(str(b), str(m)) for b, m in pairs}))
            db.execute(_COPY_IDS)
            found = db.execute(_COPIES).fetchall()
        finally:
            db.execute("DROP TABLE IF EXISTS temp.copy_pairs")
            db.execute("DROP TABLE IF EXISTS temp.copy_ids")
            if db.in_transaction:
                db.commit()
        return sorted({(b, m) for b, m in found})

    def _purge(self, boxes: Sequence[str], addresses: Sequence[str],
               pairs: Sequence[tuple[str, str]], *, since: int | None = None,
               keyed: bool = False) -> dict[str, int]:
        """The one deletion of :meth:`purge_withheld` and :meth:`purge_messages`: the
        mailboxes ``boxes`` whole; every message whose sender or To/Cc/Bcc recipient is
        one of ``addresses``; the messages ``pairs``; and every copy of a message whose
        Bcc names one of ``addresses`` or that ``pairs`` names. The L1 handles deleted are
        journalled in ``purged_handles`` (in the same transaction) for the removal of their
        derived copies.

        ``since``: the messages are matched against ``addresses`` only among the versions
        after it (``purge_withheld``: the exclusion unchanged since the purge that read the
        store through it, so none before it names one). ``keyed``: ``message_keys`` is
        complete, so a message's copies are found through it, not a read of every
        record."""
        counts = dict.fromkeys(PURGE_COUNTS, 0)
        db = self.db
        db.execute("CREATE TEMP TABLE IF NOT EXISTS purge_boxes (id TEXT PRIMARY KEY)")
        db.execute("CREATE TEMP TABLE IF NOT EXISTS purge_addresses (a TEXT PRIMARY KEY)")
        db.execute("CREATE TEMP TABLE IF NOT EXISTS purge_messages (h TEXT PRIMARY KEY)")
        db.execute("CREATE TEMP TABLE IF NOT EXISTS purge_attachments (h TEXT PRIMARY KEY)")
        db.execute("CREATE TEMP TABLE IF NOT EXISTS purge_blobs (d TEXT PRIMARY KEY)")
        try:
            with db:
                for table in ("purge_boxes", "purge_addresses", "purge_messages",
                              "purge_attachments", "purge_blobs"):
                    db.execute(f"DELETE FROM temp.{table}")
                db.executemany("INSERT INTO temp.purge_boxes VALUES (?)", [(b,) for b in boxes])
                db.executemany("INSERT OR IGNORE INTO temp.purge_addresses VALUES (?)",
                               [(a,) for a in addresses])
                named = ("SELECT 1 FROM temp.purge_addresses WHERE a={}")
                listed = (" OR EXISTS (SELECT 1 FROM json_each(messages.record, '$.{}') j "
                          "WHERE EXISTS (" + named.format("lower(j.value)") + "))")
                window = "" if since is None else f"version_id > {int(since)} AND "
                found = db.execute(
                    "SELECT DISTINCT mailbox_id, message_id FROM messages WHERE mailbox_id IN "
                    "(SELECT id FROM temp.purge_boxes)").fetchall()
                if addresses:
                    found += db.execute(
                        "SELECT DISTINCT mailbox_id, message_id FROM messages WHERE "
                        + window + "(EXISTS ("
                        + named.format("lower(json_extract(record, '$.from'))") + ")"
                        + listed.format("to") + listed.format("cc") + ")").fetchall()
                # Bcc is on the sender's copy only: every copy of such a message goes too.
                db.execute("CREATE TEMP TABLE IF NOT EXISTS copy_pairs (b TEXT, m TEXT, "
                           "PRIMARY KEY (b, m))")
                db.execute("CREATE TEMP TABLE IF NOT EXISTS copy_ids (i TEXT PRIMARY KEY)")
                db.execute("DELETE FROM temp.copy_pairs")
                db.execute("DELETE FROM temp.copy_ids")
                db.executemany("INSERT OR IGNORE INTO temp.copy_pairs VALUES (?,?)", pairs)
                if addresses:
                    db.execute("INSERT OR IGNORE INTO temp.copy_pairs SELECT mailbox_id, "
                               "message_id FROM messages WHERE " + window + "json_type("
                               "record, '$.bcc') = 'array' AND (0" + listed.format("bcc")
                               + ")")
                copies: list[tuple[str, str]] = []
                if db.execute("SELECT 1 FROM temp.copy_pairs LIMIT 1").fetchone():
                    db.execute(_COPY_IDS)
                    if keyed:
                        keys = sorted({k for (i,) in db.execute("SELECT i FROM temp.copy_ids")
                                       if (k := withheld_message_key(i))})
                        copies = db.execute(
                            "SELECT b, m FROM temp.copy_pairs WHERE EXISTS (SELECT 1 FROM "
                            "messages WHERE mailbox_id=b AND message_id=m)").fetchall()
                        for chunk in range(0, len(keys), 500):
                            part = keys[chunk:chunk + 500]
                            copies += db.execute(
                                "SELECT DISTINCT m.mailbox_id, m.message_id FROM message_keys "
                                "k JOIN messages m ON m.version_id=k.version_id WHERE "
                                f"k.message_key IN ({','.join('?' * len(part))})",
                                part).fetchall()
                    else:
                        copies = db.execute(_COPIES).fetchall()
                pairs = sorted({*map(tuple, found), *map(tuple, copies)})
                counts["messages"] = len(pairs)
                for mailbox_id, message_id in pairs:
                    db.execute("INSERT OR IGNORE INTO temp.purge_messages SELECT l1_handle "
                               "FROM messages WHERE mailbox_id=? AND message_id=?",
                               (mailbox_id, message_id))
                inside = ("message_handle IN (SELECT h FROM temp.purge_messages) OR "
                          "mailbox_id IN (SELECT id FROM temp.purge_boxes)")
                db.execute("INSERT OR IGNORE INTO temp.purge_attachments SELECT l1_handle "
                           f"FROM attachments WHERE l1_handle IS NOT NULL AND ({inside})")
                db.execute(
                    "INSERT OR IGNORE INTO temp.purge_blobs SELECT d FROM ("
                    "SELECT body_sha256 AS d FROM messages WHERE l1_handle IN (SELECT h FROM "
                    f"temp.purge_messages) UNION SELECT content_sha256 FROM attachments WHERE "
                    f"{inside} UNION SELECT text_sha256 FROM attachments WHERE {inside} UNION "
                    "SELECT text_sha256 FROM attachment_text_versions WHERE l1_handle IN "
                    "(SELECT h FROM temp.purge_attachments)) WHERE d IS NOT NULL")
                # Journalled: the derived copies of what goes here (ontology stores,
                # Postgres, search) are removed by ``operating.mail_exclusion_purge``.
                db.execute(_PURGED_DDL)
                db.execute(
                    "INSERT OR IGNORE INTO purged_handles SELECT h, ? FROM (SELECT h FROM "
                    "temp.purge_messages UNION SELECT h FROM temp.purge_attachments UNION "
                    "SELECT l1_handle FROM messages WHERE mailbox_id IN (SELECT id FROM "
                    "temp.purge_boxes)) WHERE h IS NOT NULL", (self.now(),))
                # The one deletion of attachment text history (an exclusion), the trigger
                # re-created inside the same transaction.
                db.execute("DROP TRIGGER attachment_text_versions_no_delete")
                db.execute("DELETE FROM attachment_text_versions WHERE l1_handle IN "
                           "(SELECT h FROM temp.purge_attachments)")
                db.execute(_TEXT_NO_DELETE)
                counts["attachments"] = db.execute(
                    f"DELETE FROM attachments WHERE {inside}").rowcount
                if self._has_table("message_keys"):
                    db.execute("DELETE FROM message_keys WHERE version_id IN (SELECT "
                               "version_id FROM messages WHERE l1_handle IN (SELECT h FROM "
                               "temp.purge_messages) OR mailbox_id IN (SELECT id FROM "
                               "temp.purge_boxes))")
                db.execute("DELETE FROM message_events WHERE l1_handle IN (SELECT h FROM "
                           "temp.purge_messages) OR l1_handle IN (SELECT h FROM "
                           "temp.purge_attachments)")
                counts["versions"] = db.execute(
                    "DELETE FROM messages WHERE l1_handle IN (SELECT h FROM "
                    "temp.purge_messages) OR mailbox_id IN (SELECT id FROM "
                    "temp.purge_boxes)").rowcount
                # The scheduling aggregates counted the purged mail: rebuilt next run.
                db.execute("DELETE FROM priority_folders")
                db.execute("DELETE FROM priority_senders")
                db.execute("DELETE FROM meta WHERE key='priority_through'")
                db.execute("DELETE FROM meta WHERE key IN (SELECT ? || id FROM "
                           "temp.purge_boxes)", (_PARTIAL_LISTING,))
                for table in ("folders", "mailbox_directory", "mailbox_folders",
                              "mailbox_purpose") + (
                        ("people_undecided",) if self._has_undecided_table() else ()) + (
                        ("folder_coverage",) if self._has_coverage_table() else ()):
                    db.execute(f"DELETE FROM {table} WHERE mailbox_id IN (SELECT id FROM "
                               "temp.purge_boxes)")
                counts["mailboxes"] = db.execute(
                    "DELETE FROM mailboxes WHERE mailbox_id IN (SELECT id FROM "
                    "temp.purge_boxes)").rowcount
                # still referenced: kept (one index probe each, never a read of every row)
                db.execute(
                    "DELETE FROM temp.purge_blobs WHERE EXISTS (SELECT 1 FROM messages WHERE "
                    "body_sha256=d) OR EXISTS (SELECT 1 FROM attachments WHERE "
                    "content_sha256=d) OR EXISTS (SELECT 1 FROM attachments WHERE "
                    "text_sha256=d) OR EXISTS (SELECT 1 FROM attachment_text_versions WHERE "
                    "text_sha256=d)")
                gone = [d for (d,) in db.execute("SELECT d FROM temp.purge_blobs")]
                counts["blobs"] = db.execute(
                    "DELETE FROM blobs WHERE sha256 IN (SELECT d FROM temp.purge_blobs)"
                ).rowcount
                if self._has_table("carried_people"):   # who the gone mail named
                    db.execute("DELETE FROM carried_people WHERE content_sha256 IN "
                               "(SELECT d FROM temp.purge_blobs)")
            for digest in gone:   # after the commit: a file is never missing for a row
                if _SHA256.fullmatch(digest):
                    for suffix in ("", COMPRESSED_SUFFIX, DROPPED_SUFFIX):
                        blob_pack.unlink(self.blobs, digest, suffix)
        finally:
            for table in ("purge_boxes", "purge_addresses", "purge_messages",
                          "purge_attachments", "purge_blobs", "copy_pairs", "copy_ids"):
                db.execute(f"DROP TABLE IF EXISTS temp.{table}")
        return counts

    # ---------------------------------------------------------------- reads (per reader)

    def _visible(self, actor: Actor, audience: LiveSourceAudience) -> dict[str, dict]:
        """Mailboxes this reader may see, decided on the identity set and owner ACL
        recorded at capture with the reader's audience, less every mailbox the exclusion
        in effect now withholds (:meth:`_withholds`; grant holders included). Anything
        else is absent. Inside :func:`visibility_scope` (one tool call) the decision is
        made once per store file, reader, audience and exclusion, and reused."""
        if not isinstance(actor, Actor) or not isinstance(audience, LiveSourceAudience):
            return {}
        if not audience.may_read_any(actor, "mail:"):
            return {}
        memo = _VISIBILITY.get()
        if memo is None:
            return self._decide_visible(actor, audience)
        # The objects themselves are held with the decision, so an id in the key is
        # never reused by another object while the scope lasts.
        key = (str(self.path), actor, id(audience), id(self.people), id(self.deny))
        if key not in memo:
            memo[key] = ((audience, self.people, self.deny),
                         self._decide_visible(actor, audience))
        return {mailbox: dict(row) for mailbox, row in memo[key][1].items()}

    def _decide_visible(self, actor: Actor, audience: LiveSourceAudience
                        ) -> dict[str, dict]:
        withholds = self._withholds()
        if withholds is None:
            return {}
        visible = {}
        for row in self.db.execute(_MAILBOX_ROWS):
            if withholds(row):
                continue
            resources = json.loads(row["resources"])
            acl = json.loads(row["source_acl"])
            if audience.visible_all(actor, resources, acl):
                visible[row["mailbox_id"]] = dict(row)
        return visible

    @staticmethod
    def _as_of(as_known_at: str | None) -> tuple[str, tuple]:
        if as_known_at is None:
            return "superseded_at IS NULL", ()
        moment = _normal_time(as_known_at)
        return ("recorded_at <= ? AND (superseded_at IS NULL OR superseded_at > ?)",
                (moment, moment))

    def messages(self, actor: Actor, audience: LiveSourceAudience, *,
                 as_known_at: str | None = None, include_body: bool = False,
                 internal_domains: Iterable[str] = (), limit: int = 100,
                 offset: int = 0) -> dict[str, Any]:
        """Captured message versions this reader may see (current, or as known at a
        time), newest received first. Every source text field is an untrusted-text
        envelope (tool output)."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise CaptureError("limit_invalid")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise CaptureError("offset_invalid")
        visible = self._visible(actor, audience)
        if not visible:
            return {"items": [], "total": 0, "lineage": LINEAGE}
        clause, params = self._as_of(as_known_at)
        marks = ",".join("?" * len(visible))
        where = f"mailbox_id IN ({marks}) AND {clause} AND {undecided_free_sql(self.db)}"
        total = self.db.execute(f"SELECT COUNT(*) FROM messages WHERE {where}",
                                (*visible, *params)).fetchone()[0]
        rows = self.db.execute(
            f"SELECT * FROM messages WHERE {where} ORDER BY "
            "json_extract(record, '$.received_at') DESC, version_id LIMIT ? OFFSET ?",
            (*visible, *params, limit, offset)).fetchall()
        domains = frozenset(internal_domains)
        return {"items": [self._view(dict(row), include_body, domains) for row in rows],
                "total": total, "lineage": LINEAGE}

    def history(self, actor: Actor, audience: LiveSourceAudience, message_handle: str
                ) -> list[dict[str, Any]]:
        """Every validity interval of every captured version of the message a handle
        names, oldest first (``[]`` when the reader may not see it or it was never
        captured)."""
        row = self._message_row(actor, audience, message_handle)
        if row is None:
            return []
        rows = self.db.execute("SELECT l1_handle, change_key, recorded_at, superseded_at, "
                               "removed_reason, digest FROM messages WHERE mailbox_id=? AND "
                               f"message_id=? AND {undecided_free_sql(self.db)} "
                               "ORDER BY recorded_at, version_id",
                               (row["mailbox_id"], row["message_id"])).fetchall()
        return [dict(r) for r in rows]

    def _message_row(self, actor: Actor, audience: LiveSourceAudience, handle: Any
                     ) -> dict[str, Any] | None:
        if not isinstance(handle, str):
            return None
        row = self._latest(handle, readable=True)
        if row is None or row["mailbox_id"] not in self._visible(actor, audience):
            return None
        return dict(row)

    def _person_row(self, actor: Actor, audience: LiveSourceAudience, handle: str,
                    within: Iterable[str] | None = None, people: Any = None
                    ) -> dict[str, Any] | None:
        """The person a citation names (``ontology.people_directory``: a staff person's
        ``graph-mail://<oid>/person/<oid>``, an outside contact's
        ``graph-mail://people/person/<key>`` or the earlier form naming a mailbox), for a
        reader who may see it, decided again under the exclusion in effect now
        (unusable: nobody). Decided only on the reader's own mailboxes, less every one
        the exclusion withholds: no other mailbox is ever read, and a mailbox a handle
        names is never consulted (anyone can write one), so the answer is the same
        whatever mailbox a handle names. A staff person: the directory, then its own
        mailbox if the reader's, else a reader's mailbox it corresponds in. An outside
        contact: a sender of a current message of a reader's mailbox. ``within``: only
        those of the reader's mailboxes count (the caller's narrower admission: case mail
        scope, employee item ACL). None otherwise; the row never says which mailboxes."""
        import copy
        from ontology import people_directory as pd
        parsed = pd.parse_person_handle(handle)
        if parsed is None:
            return None
        guard = people if people is not None else (
            self.people if self.people is not None else _env_people())
        if guard is None or not _usable(guard):
            return None
        visible = set(self._visible(actor, audience))
        if within is not None:
            visible &= set(within)
        if not visible:
            return None
        # The decision is kept per reader for as long as nothing it was made on
        # changes: the reader's mailboxes now (decided above, every time), the guard and
        # audience objects, and the store's data (``data_version`` moves with another
        # connection's commit, ``total_changes`` with this one's). Within a tool call
        # (``call_memo``) and across calls on this store alike.
        stamp = (self.db.execute("PRAGMA data_version").fetchone()[0],
                 self.db.total_changes)
        key = (str(self.path), actor, id(audience), id(guard), handle,
               frozenset(visible))
        memo = call_memo()
        cache = getattr(self, "_person_cache", None)
        if cache is None or cache[0] != stamp:
            cache = self._person_cache = (stamp, {})
        for held in (memo, cache[1]):
            if held is not None and ("person_row", key) in held:
                found = held[("person_row", key)][1]
                return copy.deepcopy(found)
        found = self._decide_person(handle, parsed, guard, visible, stamp=stamp)
        if len(cache[1]) >= PERSON_CACHE_SIZE:
            cache[1].clear()
        for held in (memo, cache[1]):
            if held is not None:
                # The objects are held with the decision: an id in the key is never
                # reused by another object while it is kept.
                held[("person_row", key)] = ((audience, guard), copy.deepcopy(found))
        return found

    def _staff_directory_in_call(self, guard: Any, stamp: tuple[int, int] | None = None
                                 ) -> tuple[list[Any], dict[str, dict[str, Any]], frozenset[str]]:
        """The mailboxes list and exclusion-filtered staff directory for ``guard`` at ``stamp``,
        reused across person handles within one ``visibility_scope()`` call (``call_memo``)."""
        import copy
        from ontology import people_directory as pd
        memo = call_memo()
        if memo is not None:
            if stamp is None:
                stamp = (self.db.execute("PRAGMA data_version").fetchone()[0],
                         self.db.total_changes)
            key = ("person_staff_dir", str(self.path), stamp, id(guard))
            held = memo.get(key)
            if held is not None:
                return held[1]
        boxes = pd.mailboxes(self.db)
        staff, _stats = pd.people(boxes, {}, copy.copy(guard))
        staff_by_key = {item["key"]: item for item in staff}
        staff_audiences = frozenset(item["audience"] for item in staff)
        packed = (boxes, staff_by_key, staff_audiences)
        if memo is not None:
            memo[key] = (guard, packed)
        return packed

    def _decide_person(self, handle: str, parsed: tuple[Any, str], guard: Any,
                       visible: set[str], *, stamp: tuple[int, int] | None = None
                       ) -> dict[str, Any] | None:
        import copy
        from ontology import people_directory as pd
        named, key = parsed
        boxes, staff_by_key, staff_audiences = self._staff_directory_in_call(
            guard, stamp=stamp)
        # The directory alone (no mail read): which mailboxes the exclusion keeps.
        visible &= set(staff_audiences)
        if not visible:
            return None
        ordered = sorted(visible)
        counts: dict[tuple[str, str], int] = {}
        if pd.object_id(key) is not None:
            if named != key:
                return None
            item = staff_by_key.get(key)
            if item is None:
                return None
            if key not in visible:
                addresses = item["row"].get("addresses") or ()
                there = next((m for m in ordered if self._corresponds(m, addresses, stamp=stamp)), None)
                if there is None:
                    return None
            row = copy.deepcopy(item["row"])
            return {"relation": "graph-mail.person", "l1_handle": handle, "lineage": LINEAGE,
                    "recorded_at": item["recorded_at"], "superseded_at": None,
                    "digest": item["digest"], "row": row}
        else:
            # The first of the reader's mailboxes (in id order) a current message of which
            # is from the address the key names.
            hit = self._first_sender_mailbox(ordered, key)
            if hit is None:
                return None
            counts[(hit[1], hit[0])] = 1
        found, _stats = pd.people(boxes, counts, copy.copy(guard))
        item = next((p for p in found if p["key"] == key), None)
        if item is None or not set(item["mailboxes"]) & visible:
            return None
        row = dict(item["row"])
        return {"relation": "graph-mail.person", "l1_handle": handle, "lineage": LINEAGE,
                "recorded_at": item["recorded_at"], "superseded_at": None,
                "digest": item["digest"], "row": row}

    def _keyed(self) -> bool:
        """Whether this store's messages carry ``sender_key`` and its index (a store a
        writer has not opened since they were added has neither: read by scan)."""
        known = getattr(self, "_sender_keyed", None)
        if known is None:
            columns = {r[1] for r in self.db.execute("PRAGMA table_info(messages)")}
            index = self.db.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND "
                                    "name='messages_by_sender'").fetchone()
            known = self._sender_keyed = "sender_key" in columns and index is not None
        return known

    def _first_sender_mailbox(self, ordered: Sequence[str], key: str
                              ) -> tuple[str, str] | None:
        """(mailbox, lowered address) of the first of ``ordered`` (in id order) a
        current message of which is from the address ``key`` names, else None. Keyed
        rows are probed through ``messages_by_sender``; rows not keyed yet (NULL) are
        read the slow way, so the answer never depends on whether the fill ran."""
        from_of = "lower(trim(json_extract(record, '$.from')))"
        free = undecided_free_sql(self.db)
        if not self._keyed():
            marks = ",".join("?" * len(ordered))
            hit = self.db.execute(
                f"SELECT mailbox_id, {from_of} FROM messages "
                f"WHERE mailbox_id IN ({marks}) AND superseded_at IS NULL AND "
                f"plx_address_key({from_of}) = ? AND {free} "
                "ORDER BY mailbox_id LIMIT 1", (*ordered, key)).fetchone()
            return None if hit is None else (hit[0], hit[1])
        for mailbox in ordered:
            hit = self.db.execute(
                f"SELECT {from_of} FROM messages INDEXED BY messages_by_sender "
                "WHERE mailbox_id = ? AND sender_key = ? AND superseded_at IS NULL "
                f"AND {free} LIMIT 1",
                (mailbox, key)).fetchone()
            if hit is None:
                hit = self.db.execute(
                    f"SELECT {from_of} FROM messages INDEXED BY messages_by_sender "
                    "WHERE mailbox_id = ? AND sender_key IS NULL AND superseded_at IS NULL "
                    f"AND plx_address_key({from_of}) = ? AND {free} LIMIT 1",
                    (mailbox, key)).fetchone()
            if hit is not None:
                return mailbox, hit[0]
        return None

    def fill_sender_keys(self, *, batch: int = SENDER_FILL_BATCH) -> dict[str, int]:
        """Key every message not keyed yet (``sender_key`` NULL: stored before the
        column), ``batch`` rows per transaction; a store already keyed costs one index
        probe. Idempotent; reads change only in speed."""
        filled = 0
        with self.lock:
            top = self.db.execute("SELECT max(version_id) FROM messages").fetchone()[0] or 0
        start = 0
        while start < top:   # by rowid range: each batch a range read, never a rescan
            with self.lock, self.db:
                cursor = self.db.execute(
                    f"UPDATE messages SET sender_key = {_SENDER_KEY_OF.format('record')} "
                    "WHERE version_id > ? AND version_id <= ? AND sender_key IS NULL",
                    (start, start + batch))
            filled += cursor.rowcount
            start += batch
        self._sender_keyed = None
        return {"filled": filled}

    def _corresponds(self, mailbox: str, addresses: Sequence[str], *,
                     stamp: tuple[int, int] | None = None) -> bool:
        """Whether a current message of ``mailbox`` is from, to or cc one of
        ``addresses`` (lower case). Inside ``visibility_scope()`` (``call_memo``), after a
        first probe on ``mailbox`` (so single-handle checks keep ``LIMIT 1``), the mailbox's
        distinct current participant addresses are read once so batch person checks (e.g.
        reopening a staff-table Ask answer with 165 person citations) stay O(1) per handle."""
        if not addresses:
            return False
        memo = call_memo()
        if memo is not None:
            if stamp is None:
                stamp = (self.db.execute("PRAGMA data_version").fetchone()[0],
                         self.db.total_changes)
            addrs_key = ("corresponds_addrs", str(self.path), stamp, mailbox)
            cached = memo.get(addrs_key)
            if cached is not None:
                return any(a in cached for a in addresses)
            hits_key = ("corresponds_hits", str(self.path), stamp, mailbox)
            hits = memo.get(hits_key, 0)
            memo[hits_key] = hits + 1
            if hits >= 1:
                free = undecided_free_sql(self.db, "m")
                found_addrs: set[str] = set()
                for (raw,) in self.db.execute(
                        "SELECT json_extract(m.record, '$.from', '$.to', '$.cc') "
                        "FROM messages m WHERE m.mailbox_id = ? AND m.superseded_at IS NULL "
                        f"AND {free}", (mailbox,)):
                    if not raw:
                        continue
                    try:
                        frm, to_v, cc_v = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(frm, str):
                        s = frm.strip().lower()
                        if s:
                            found_addrs.add(s)
                    for part in (to_v, cc_v):
                        if isinstance(part, list):
                            for item in part:
                                if isinstance(item, str):
                                    s = item.strip().lower()
                                    if s:
                                        found_addrs.add(s)
                        elif isinstance(part, str):
                            s = part.strip().lower()
                            if s:
                                found_addrs.add(s)
                frozen = frozenset(found_addrs)
                memo[addrs_key] = frozen
                return any(a in frozen for a in addresses)
        marks = ",".join("?" * len(addresses))
        found = self.db.execute(
            "SELECT 1 FROM messages m WHERE m.mailbox_id = ? AND m.superseded_at IS NULL AND "
            f"{undecided_free_sql(self.db, 'm')} AND "
            f"(lower(trim(json_extract(m.record, '$.from'))) IN ({marks}) OR EXISTS ("
            "SELECT 1 FROM json_each(m.record, '$.to') j WHERE lower(trim(j.value)) "
            f"IN ({marks})) OR EXISTS (SELECT 1 FROM json_each(m.record, '$.cc') j "
            f"WHERE lower(trim(j.value)) IN ({marks}))) LIMIT 1",
            (mailbox, *addresses, *addresses, *addresses)).fetchone()
        return found is not None

    def _carried_verdict(self, row: Mapping[str, Any], people: Any) -> Any:
        """The people exclusion's verdict now on the mail a stored attachment carries
        (``carried_mail.stored_verdict``: the kept walk, else the bytes; the caller's
        guard, else the store's, else the environment's; anything undecided withheld)."""
        from . import carried_mail
        try:
            guard = people if people is not None else (
                self.people if self.people is not None else _env_people())
            kept = self.carried_walk(row.get("content_sha256"), carried_mail.code())
        except MemoryError:
            raise
        except Exception:  # noqa: BLE001 - no guard or kept walk to read: withheld whole
            return carried_mail.WHOLE
        return carried_mail.stored_verdict(self.blobs, row, guard, self.root.parent, kept)

    def carried_withholds(self, handle: Any, people: Any = None) -> bool:
        """Whether a mail attachment citation (a page of it, or a member of it) is
        withheld from every reader for the mail it carries (DOC-008: the attachment when
        any mail it carries is not cleared, a member when it is such a mail or under one;
        :meth:`_carried_verdict`), so a gate deciding on the rows alone (a search's)
        withholds what :meth:`resolve` withholds. False for any other citation; an
        attachment the store does not hold: True."""
        if not isinstance(handle, str) or "#" not in handle:
            return False
        base = cited_page(handle)[0]
        member = split_member(base)
        attachment = base if member is None else member[0]
        if not is_mail_attachment_citation(attachment):
            return False
        found = self.db.execute("SELECT metadata, content_sha256 FROM attachments WHERE "
                                "l1_handle=?", (attachment,)).fetchone()
        if found is None:
            return True
        row = {**json.loads(found["metadata"]), "content_sha256": found["content_sha256"]}
        if member is None:
            return bool(self._carried_verdict(row, people).withheld)
        return self._member_withheld(row, member[1], people)

    def _member_withheld(self, row: Mapping[str, Any], path: str, people: Any) -> bool:
        """Whether a member of a captured container is withheld from every reader for the
        mail it carries (:meth:`_carried_verdict`)."""
        if not isinstance(row.get("content_sha256"), str):
            return True
        return self._carried_verdict(row, people).withholds(path)

    def resolve(self, handle: Any, actor: Actor, audience: LiveSourceAudience, *,
                text: bool = False, text_version: Any = None,
                page_exists: bool = False, mailboxes: Iterable[str] | None = None,
                people: Any = None, _whole: bool = True) -> dict[str, Any] | None:
        """The captured row an L1 handle names, offline, for a reader who may see its
        mailbox; ``None`` when not visible or never captured (indistinguishable).
        Shape for ``claim_checks`` rows: ``{"relation", "l1_handle", "lineage",
        "recorded_at", "superseded_at", "row": {...}}`` (field paths ``row.<name>``).
        An attachment citation may name one page (``&page=<n>``, the projection's
        citation of a PDF attachment's text, ``ontology.project_graph``); ``text=True``
        adds ``row.content_text``, the attachment's text as every reader cites it
        (``integrations.captured_text``: that page's only, and ``None`` for a page the
        text does not have), so a cited span is checkable. A member of a captured
        zip/.msg/.eml attachment (``&member=<path>&member_sha256=<hex>``) resolves for a
        reader who may see the attachment, as that member.
        DOC-008: an attachment carrying mail the people exclusion does not clear now (an
        excluded person's, one it cannot decide, or any when the list cannot be read)
        resolves for nobody, its pages and text with it, so neither a citation nor a
        search hit (the item gate resolves it) serves it; a member resolves unless it is
        such a mail or under one (``_whole=False``: the container gate of a member,
        internal).
        Machine-only: values are raw (claim_checks compares them); anything shown
        to a model goes through ``messages`` (untrusted-text envelopes).

        An attachment's text can be read again (:meth:`fill_text`): ``text=True`` gives
        the newest reading, with ``row.text_version`` and ``row.text_status``; a citation
        made on an earlier reading passes its ``text_version`` (an int, 1 up) and
        resolves to that reading. A version the attachment does not have, or on a handle
        that is not an attachment's, resolves to None.

        ``page_exists`` (with ``text``, on an attachment's page citation): the same answer
        but whether the cited page exists is told by the reading's page count kept by its
        digest (``page_counts.PAGE_COUNTS``), never by decoding the text again, and
        ``row.content_text`` is None (an item gate's question: is the page there).

        A person citation (``ontology.people_directory``) resolves for a reader of any
        mailbox the person corresponds in; ``mailboxes`` narrows the reader's mailboxes
        to those, ``people`` is the caller's exclusion guard (``_person_row``)."""
        if not isinstance(handle, str):
            return None
        if text_version is not None and not (
                text and type(text_version) is int and text_version >= 1 and
                is_mail_attachment_citation(cited_page(handle)[0])):
            return None
        base, page = cited_page(handle)
        member = split_member(base)
        if member is not None:
            # A member of a captured zip/.msg/.eml attachment
            # (``integrations.captured_text``): visible with its attachment.
            container, path, digest = member
            view = self.resolve(container, actor, audience, people=people, _whole=False)
            if view is None or view["relation"] != "graph-mail.attachment":
                return None
            if self._member_withheld(view["row"], path, people):
                return None   # DOC-008: carried mail the exclusion does not clear
            row = {"container": container, "path": path, "content_sha256": digest}
            if text or page is not None:
                found = member_view(self.blobs, view["row"], path, digest, page)
                if found is None:
                    return None
                row.update(found)
                if not text:
                    row.pop("content_text")
            return {**view, "relation": "graph-mail.containerMember", "l1_handle": handle,
                    "row": row}
        if page is None:
            from ontology.people_directory import parse_person_handle
            if parse_person_handle(base) is not None:
                # A person citation (never a message's: those end ``@<change key>``) is
                # decided on the reader's mailboxes alone; no row is looked up by it.
                return self._person_row(actor, audience, base, mailboxes, people)
        if is_mail_attachment_citation(base):
            found = self.db.execute("SELECT * FROM attachments WHERE l1_handle=?",
                                    (base,)).fetchone()
            if found is None:
                return None
            message = self._message_row(actor, audience, found["message_handle"])
            if message is None:
                return None
            row = {**json.loads(found["metadata"]), "content_sha256": found["content_sha256"]}
            if _whole and self._carried_verdict(row, people).withheld:
                return None   # DOC-008: it carries mail the exclusion does not clear now
            if text:
                chain = self.text_chain(base)
                reading = (chain[-1] if text_version is None else next(
                    (v for v in chain if v["version"] == text_version), None)) \
                    if chain else None
                if text_version is not None and reading is None:
                    return None
                row["text_version"] = None if reading is None else reading["version"]
                row["text_status"] = found["text_status"] if reading is None \
                    else reading["text_status"]
                if page_exists and page is not None:
                    from . import page_counts as ct
                    if not ct.PAGE_COUNTS.has_page(self.blobs, {
                            **row, "text_sha256": found["text_sha256"] if reading is None
                            else reading["text_sha256"]}, page):
                        return None
                    row["content_text"] = None
                    return {"relation": "graph-mail.attachment", "l1_handle": handle,
                            "lineage": LINEAGE, "recorded_at": found["recorded_at"],
                            "superseded_at": message["superseded_at"],
                            "message_handle": found["message_handle"], "row": row}
                read = captured_text(self.blobs, {
                    **row, "text_status": row["text_status"],
                    "text_sha256": found["text_sha256"] if reading is None
                    else reading["text_sha256"]})
                row["content_text"] = (None if read is None else read.text if page is None
                                       else read.page(page))
                if read is not None and read.paged and \
                        any(number is None for number, _ in read.pages):
                    # a paged file read with no page spans (a PDF no reader could count,
                    # read whole, or one with no text): which pages exist is unknown
                    row["pages_known"] = False
                if page is not None and row["content_text"] is None:
                    return None
                if read is not None and read.skipped_by_cap is not None:
                    row["skipped_by_cap"] = read.skipped_by_cap   # the text's pages only
            if row.get("text_status", found["text_status"]) == OCR_DEFERRED:
                row["gaps"] = [ocr_deferred_gap()]
            return {"relation": "graph-mail.attachment", "l1_handle": handle,
                    "lineage": LINEAGE, "recorded_at": found["recorded_at"],
                    "superseded_at": message["superseded_at"],
                    "message_handle": found["message_handle"], "row": row}
        if page is not None:
            return None   # only an attachment's text is cited by page
        lookup_handle = (handle[:-20]
                         if re.fullmatch(r"graph-mail://[^#]+#vevent=[0-9a-f]{12}", handle)
                         else handle)
        message = self._message_row(actor, audience, lookup_handle)
        if message is None:
            return None
        record = json.loads(message["record"])
        row = {key: value for key, value in record.items()
               if key not in ("citation", "source_acl")}
        row["body_text"] = self.body_text(message)
        return {"relation": "graph-mail.message", "l1_handle": handle, "lineage": LINEAGE,
                "recorded_at": message["recorded_at"],
                "superseded_at": message["superseded_at"],
                "removed_reason": message["removed_reason"], "digest": message["digest"],
                **({"message_handle": lookup_handle} if lookup_handle != handle else {}),
                "row": row}

    def index(self, actor: Actor, audience: LiveSourceAudience, *, limit: int = 5000,
              mailbox_allowed: Callable[[Sequence[str]], bool] | None = None
              ) -> dict[str, Any]:
        """Current captured messages this reader may see, newest received first, as
        identifiers only (``mailbox``, ``message_id``, ``conversation_id``,
        ``l1_handle``): the mail index of readers that re-read each message for
        themselves (``operating.case_mail``).

        ``mailbox_allowed(identities)``: a further scope (the case mail scope) over
        the identity set recorded at capture; a mailbox outside it is skipped and
        counted. ``complete`` holds only when every visible in-scope mailbox's
        capture is complete (delta rounds, attachment lists) and the index was not
        cut at ``limit``. A withheld mailbox adds nothing to any count."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100_000:
            raise CaptureError("limit_invalid")
        visible = self._visible(actor, audience)
        inside: list[str] = []
        outside = 0
        for mailbox_id, row in visible.items():
            identities = [*json.loads(row["identities"]), row["upn"], mailbox_id]
            if mailbox_allowed is None or mailbox_allowed(identities):
                inside.append(mailbox_id)
            else:
                outside += 1
        result: dict[str, Any] = {"status": "read", "items": [], "truncated": False,
                                  "complete": False, "mailboxes_in_scope": len(inside),
                                  "mailboxes_outside_scope": outside}
        if not inside:
            return result
        marks = ",".join("?" * len(inside))
        rows = self.db.execute(
            f"SELECT l1_handle, mailbox_id, message_id, record FROM messages WHERE "
            f"mailbox_id IN ({marks}) AND superseded_at IS NULL AND "
            f"{undecided_free_sql(self.db)} ORDER BY "
            "json_extract(record, '$.received_at') DESC, version_id LIMIT ?",
            (*inside, limit + 1)).fetchall()
        for row in rows[:limit]:
            conversation = json.loads(row["record"]).get("conversation_id")
            result["items"].append({
                "mailbox": row["mailbox_id"], "message_id": row["message_id"],
                "l1_handle": row["l1_handle"],
                "conversation_id": conversation if isinstance(conversation, str) else None})
        result["truncated"] = len(rows) > limit
        boxes = {m["mailbox"]: m for m in self.completeness(actor, audience)["mailboxes"]}
        result["complete"] = (not result["truncated"]
                              and all(boxes.get(m, {}).get("complete") for m in inside))
        return result

    def received_at(self, actor: Actor, audience: LiveSourceAudience, moment: datetime
                    ) -> list[str]:
        """Handles of the current captured messages this reader may see that were
        received at exactly ``moment`` (to the second), oldest version first."""
        visible = self._visible(actor, audience)
        if not visible or not isinstance(moment, datetime) or moment.tzinfo is None:
            return []
        second = moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        marks = ",".join("?" * len(visible))
        rows = self.db.execute(
            f"SELECT l1_handle FROM messages WHERE mailbox_id IN ({marks}) AND "
            "superseded_at IS NULL AND substr(json_extract(record, '$.received_at'), 1, 19)"
            f" = ? AND {undecided_free_sql(self.db)} ORDER BY version_id",
            (*visible, second)).fetchall()
        return [row["l1_handle"] for row in rows]

    def attachments(self, message_handle: Any, actor: Actor, audience: LiveSourceAudience
                    ) -> list[dict[str, Any]]:
        """The captured attachments of a message version this reader may see (``[]``
        otherwise): id, name, bytes, ``content_sha256``, ``content_status`` and the
        attachment handle (raw values, machine-only like :meth:`resolve`)."""
        if self._message_row(actor, audience, message_handle) is None:
            return []
        rows = self.db.execute("SELECT * FROM attachments WHERE message_handle=? ORDER BY "
                               "attachment_id", (message_handle,)).fetchall()
        out = []
        for row in rows:
            metadata = json.loads(row["metadata"])
            out.append({"attachment_id": row["attachment_id"], "name": metadata.get("name"),
                        "bytes": metadata.get("bytes"), "content_sha256": row["content_sha256"],
                        "content_status": row["content_status"], "l1_handle": row["l1_handle"]})
        return out

    def audience_check(self, audience: LiveSourceAudience) -> Callable[[Actor, str], bool]:
        """A ``ontology.store.ReadPolicy`` audience check for the ``mail`` prefix:
        ``check(actor, mailbox_id)`` is true only for a captured mailbox this reader
        may see now (identity set and owner ACL recorded at capture, the reader's
        audience), so projected mail objects are re-gated per reader."""
        visible: dict[Any, frozenset[str]] = {}   # one read per reader per check built

        def check(actor: Actor, mailbox_id: str) -> bool:
            if actor not in visible:
                visible[actor] = frozenset(self._visible(actor, audience))
            return mailbox_id in visible[actor]
        return check

    def item_gate(self, audience: LiveSourceAudience, people: Any = None
                  ) -> Callable[[Actor, str], bool]:
        """An ``operating.ontology_tools`` ``item_gate`` for projected mail: a
        ``graph-mail://`` message or attachment handle is readable only when it
        resolves offline for this reader (mailbox audience and owner ACL; the mail an
        attachment carries decided with ``people``, else the store's or environment's
        guard: :meth:`resolve`)."""
        return lambda actor, handle: self.resolve(handle, actor, audience,
                                                  people=people) is not None

    def rows(self, actor: Actor, audience: LiveSourceAudience) -> Callable[[str], Any]:
        """A ``claim_checks`` ``Rows`` callable bound to one reader."""
        return lambda handle: self.resolve(handle, actor, audience, text=True)

    def _pinned_attachment(self, handle: Any, actor: Actor, audience: LiveSourceAudience
                           ) -> dict[str, Any] | None:
        """The resolved attachment a byte-pinned handle names for this reader, else None."""
        resolved = self.resolve(handle, actor, audience)
        if resolved is None or resolved["relation"] != "graph-mail.attachment":
            return None
        digest = resolved["row"].get("content_sha256")
        if not digest or not handle.endswith("sha256=" + digest):
            return None
        return resolved

    def attachment_content(self, handle: Any, actor: Actor, audience: LiveSourceAudience
                           ) -> bytes | None:
        """Captured attachment bytes (re-hashed against the handle), or ``None`` (also
        when the store dropped the original: :meth:`attachment_reading` reads its text,
        :meth:`refetch_original` its bytes from the source)."""
        resolved = self._pinned_attachment(handle, actor, audience)
        if resolved is None:
            return None
        digest = resolved["row"]["content_sha256"]
        if self.original_dropped(digest):
            return None
        return self.blob(digest)

    def attachment_reading(self, handle: Any, actor: Actor, audience: LiveSourceAudience
                           ) -> Any:
        """The reading (``captured_text.CapturedText``) of a byte-pinned attachment every
        reader cites, from its bytes or, when the original was dropped, from the readings
        it left; None when not visible or unreadable."""
        resolved = self._pinned_attachment(handle, actor, audience)
        if resolved is None:
            return None
        found = self.db.execute("SELECT metadata, text_status, text_sha256 FROM attachments "
                                "WHERE l1_handle=?", (cited_page(handle)[0],)).fetchone()
        if found is None:
            return None
        return captured_text(self.blobs, {
            **json.loads(found["metadata"]), "content_sha256": resolved["row"]["content_sha256"],
            "text_status": found["text_status"], "text_sha256": found["text_sha256"]})

    def attachment_hashes(self, handle: Any, actor: Actor, audience: LiveSourceAudience
                          ) -> dict[str, Any] | None:
        """``sha256``, ``bytes`` and ``quick_xor`` (OneDrive's quickXorHash) of a
        byte-pinned attachment's original, from its bytes or the record its dropped
        original left; None when not visible or neither verifies."""
        from .graph_read import quick_xor_hash
        resolved = self._pinned_attachment(handle, actor, audience)
        if resolved is None:
            return None
        digest = resolved["row"]["content_sha256"]
        if self.original_dropped(digest):
            kept = read_dropped(self.blobs, digest)
            return None if kept is None else {"sha256": digest, "bytes": kept["bytes"],
                                              "quick_xor": kept["quick_xor"]}
        try:
            content = self.blob(digest)
        except (CaptureError, OSError):
            return None
        return {"sha256": digest, "bytes": len(content), "quick_xor": quick_xor_hash(content)}

    def original_source(self, handle: Any, actor: Actor, audience: LiveSourceAudience
                        ) -> dict[str, Any] | None:
        """The re-fetch handle of a byte-pinned attachment for this reader: its mailbox,
        message and attachment ids, digest, size and whether the store keeps its bytes."""
        resolved = self._pinned_attachment(handle, actor, audience)
        if resolved is None:
            return None
        found = self.db.execute(
            "SELECT a.mailbox_id, a.attachment_id, m.message_id FROM attachments a JOIN "
            "messages m ON m.l1_handle=a.message_handle WHERE a.l1_handle=? LIMIT 1",
            (cited_page(handle)[0],)).fetchone()
        if found is None:
            return None
        digest = resolved["row"]["content_sha256"]
        row = self.db.execute("SELECT bytes FROM blobs WHERE sha256=?", (digest,)).fetchone()
        return {"mailbox_id": found["mailbox_id"], "message_id": found["message_id"],
                "attachment_id": found["attachment_id"], "content_sha256": digest,
                "bytes": None if row is None else row["bytes"],
                "stored": not self.original_dropped(digest)}

    def refetch_original(self, handle: Any, actor: Actor, audience: LiveSourceAudience,
                         reader: Any, reader_actor: Actor) -> bytes | None:
        """A dropped (or kept) original's bytes for this reader, read again from Graph by
        one GET through ``reader`` (``GraphMailReader.get_attachment``, as
        ``reader_actor``) and returned only when they hash to the handle's pin; never
        stored. None when not visible, gone at the source or changed there."""
        source = self.original_source(handle, actor, audience)
        if source is None:
            return None
        if source["stored"]:
            return self.attachment_content(handle, actor, audience)
        try:
            read = reader.get_attachment(reader_actor, source["mailbox_id"],
                                         source["message_id"], source["attachment_id"],
                                         max_bytes=MAX_ATTACHMENT_BYTES)
        except (NotVisible, SourceUnavailable):
            return None
        content = read.get("content")
        if not isinstance(content, bytes) or \
                sha256(content).hexdigest() != source["content_sha256"]:
            return None
        return content

    def attachment_verified(self, handle: Any, actor: Actor, audience: LiveSourceAudience
                            ) -> bool:
        """Whether a byte-pinned attachment's original verifies: its bytes hash to the
        pin, or the store dropped it and its ``.dropped`` record is whole."""
        resolved = self._pinned_attachment(handle, actor, audience)
        if resolved is None:
            return False
        digest = resolved["row"]["content_sha256"]
        if self.original_dropped(digest):
            return read_dropped(self.blobs, digest) is not None
        try:
            self.blob(digest)
        except (CaptureError, OSError):
            return False
        return True

    def _mailbox_bytes(self, mailbox_id: str) -> int:
        records = self.db.execute("SELECT COALESCE(SUM(length(record)), 0) FROM messages "
                                  "WHERE mailbox_id=?", (mailbox_id,)).fetchone()[0]
        blobs = self.db.execute(
            "SELECT COALESCE(SUM(COALESCE(stored_bytes, bytes)), 0) FROM blobs WHERE sha256 IN ("
            "SELECT body_sha256 FROM messages WHERE mailbox_id=? UNION "
            "SELECT content_sha256 FROM attachments WHERE mailbox_id=?)",
            (mailbox_id, mailbox_id)).fetchone()[0]
        return records + blobs

    def completeness(self, actor: Actor, audience: LiveSourceAudience) -> dict[str, Any]:
        """Per visible mailbox and folder: round status, window, capture times,
        degraded versions and stored bytes; plus the store bound. A withheld mailbox
        has no entry and adds nothing to any count."""
        visible = self._visible(actor, audience)
        free = undecided_free_sql(self.db)
        mailboxes = []
        for mailbox_id in visible:
            folders = []
            for row in self.db.execute("SELECT * FROM folders WHERE mailbox_id=? "
                                       "ORDER BY folder_key", (mailbox_id,)):
                folders.append({
                    "folder": row["folder_key"], "complete": row["status"] == "complete",
                    "status": row["status"], "reason": row["reason"],
                    "window_received_since": row["received_since"],
                    "last_complete_at": row["last_complete_at"],
                    "last_run_at": row["last_run_at"],
                    "rounds_complete": row["rounds_complete"]})
            counts = self.db.execute(
                "SELECT COUNT(*) AS versions, SUM(superseded_at IS NULL) AS current, "
                "SUM(superseded_at IS NULL AND body_status LIKE ?) AS degraded "
                f"FROM messages WHERE mailbox_id=? AND {free}",
                (_DEGRADED_BODY, mailbox_id)).fetchone()
            attachments = self.db.execute(
                "SELECT COUNT(*) FROM attachments a WHERE mailbox_id=? AND "
                "content_status='unavailable' AND EXISTS (SELECT 1 FROM messages m WHERE "
                "m.l1_handle=a.message_handle AND m.superseded_at IS NULL AND "
                f"{undecided_free_sql(self.db, 'm')})",
                (mailbox_id,)).fetchone()[0]
            truncated = self.truncated_lists(mailbox_id)
            if folders and all(f["status"] == NO_MAILBOX for f in folders):
                # No Exchange Online mailbox: nothing exists to hold, so nothing is bound.
                # Every counter a held mailbox reports, zero, so each sum over mailboxes
                # (the run report's summary) reads it like any other.
                mailboxes.append({"mailbox": mailbox_id, "folders": [], "complete": True,
                                  "status": NO_MAILBOX, "versions": 0, "current_messages": 0,
                                  "mismatched_attachments": 0, "degraded_bodies": 0,
                                  "degraded_attachments": 0, "deferred_attachments": 0,
                                  "ocr_deferred_attachments": 0,
                                  "truncated_attachment_lists": 0, "stored_bytes": 0})
                continue
            mailboxes.append({"mailbox": mailbox_id, "folders": folders,
                              "mismatched_attachments": self.mismatched(mailbox_id),
                              "complete": (bool(folders) and all(f["complete"] for f in folders)
                                           and truncated == 0),
                              "versions": counts["versions"],
                              "current_messages": counts["current"] or 0,
                              "degraded_bodies": counts["degraded"] or 0,
                              "degraded_attachments": attachments,
                              "deferred_attachments": self.deferred_attachments(mailbox_id),
                              "ocr_deferred_attachments": self.ocr_deferred_count(mailbox_id),
                              "truncated_attachment_lists": truncated,
                              "stored_bytes": self._mailbox_bytes(mailbox_id),
                              "graph_coverage": self.mailbox_graph_coverage(mailbox_id)})
        bound = [f for m in mailboxes for f in m["folders"]]
        result: dict[str, Any] = {
            "lineage": LINEAGE, "mailboxes": mailboxes,
            "complete": bool(mailboxes) and all(m["complete"] for m in mailboxes),
            "complete_bound": sum(1 for f in bound if f["complete"]),
            "bound_total": len(bound)}
        if mailboxes:
            result["store_bound"] = {"max_bytes": self.max_store_bytes,
                                     "full": self.store_full()}
        return result

    def mailbox_coverage(self, mailbox: str, actor: Actor, audience: LiveSourceAudience
                         ) -> dict[str, Any]:
        """What this capture holds of one mailbox (the object id a ``graph-mail://``
        handle names), for one reader: ``source`` (``mail:<mailbox>``, the source that
        would hold its messages), ``status`` -- ``captured`` (every folder complete),
        ``no_mailbox`` (Graph reports no Exchange Online mailbox: Graph 404
        ``MailboxNotEnabledForRESTAPI``),
        ``incomplete`` (``reasons``: the folders' recorded reasons, e.g. ``forbidden``)
        or ``not_captured`` -- never captured (excluded, not yet reached, not
        openable) or withheld from this reader; the two read the same."""
        key = str(mailbox).lower()
        out: dict[str, Any] = {"source": f"mail:{key}", "status": "not_captured",
                               "reasons": []}
        if key not in self._visible(actor, audience):
            return out
        rows = self.db.execute("SELECT status, reason FROM folders WHERE mailbox_id=?",
                               (key,)).fetchall()
        if rows and all(r["status"] == NO_MAILBOX for r in rows):
            out.update(status=NO_MAILBOX, reasons=[NO_MAILBOX])
            return out
        reasons = sorted({r["reason"] or r["status"] for r in rows if r["status"] != "complete"})
        if self.truncated_lists(key):
            reasons = sorted({*reasons, "attachment_lists_truncated"})
        out.update(status="incomplete" if reasons or not rows else "captured",
                   reasons=reasons)
        return out

    def counts(self, actor: Actor, audience: LiveSourceAudience) -> dict[str, int]:
        visible = list(self._visible(actor, audience))
        if not visible:
            return {"mailboxes": 0, "messages_current": 0, "versions": 0,
                    "attachments_captured": 0}
        marks = ",".join("?" * len(visible))
        row = self.db.execute(
            f"SELECT COUNT(*) AS versions, SUM(superseded_at IS NULL) AS current FROM messages "
            f"WHERE mailbox_id IN ({marks}) AND {undecided_free_sql(self.db)}",
            visible).fetchone()
        attachments = self.db.execute(
            f"SELECT COUNT(*) FROM attachments a WHERE mailbox_id IN ({marks}) "
            "AND content_status='captured' AND NOT EXISTS (SELECT 1 FROM messages m WHERE "
            f"m.l1_handle=a.message_handle AND NOT {undecided_free_sql(self.db, 'm')})",
            visible).fetchone()[0]
        return {"mailboxes": len(visible), "messages_current": row["current"] or 0,
                "versions": row["versions"], "attachments_captured": attachments}

    def owner_marking(self, actor: Actor, audience: LiveSourceAudience) -> dict[str, int]:
        """Current message versions this reader may see, split by whether each one
        carries the access marking of its owning mailbox: the record's ``source_acl``
        is a derived ``mailbox_owner`` ACL naming the row's mailbox, and the mailbox
        row (what ``_visible`` re-gates every reader on) carries the same owner ACL.
        Counts only; a withheld mailbox adds nothing."""
        visible = self._visible(actor, audience)
        marked = unmarked = 0
        if not visible:
            return {"with": 0, "without": 0}

        def owner(acl: Any, mailbox_id: str) -> bool:
            return (isinstance(acl, Mapping) and acl.get("kind") == "mailbox_owner"
                    and acl.get("status") == "derived"
                    and isinstance(acl.get("identities"), list)
                    and mailbox_id in acl["identities"])

        marks = ",".join("?" * len(visible))
        for row in self.db.execute(
                f"SELECT mailbox_id, record FROM messages WHERE superseded_at IS NULL "
                f"AND mailbox_id IN ({marks}) AND {undecided_free_sql(self.db)}",
                list(visible)):
            mailbox_id = row["mailbox_id"]
            record = json.loads(row["record"])
            if (owner(record.get("source_acl"), mailbox_id)
                    and record.get("mailbox") == mailbox_id
                    and owner(json.loads(visible[mailbox_id]["source_acl"]), mailbox_id)):
                marked += 1
            else:
                unmarked += 1
        return {"with": marked, "without": unmarked}

    def _view(self, row: Mapping[str, Any], include_body: bool,
              internal_domains: frozenset[str]) -> dict[str, Any]:
        record = json.loads(row["record"])
        handle = row["l1_handle"]
        sender = record.get("from")
        # Internal only with DMARC pass for the internal domain (the one sender rule).
        sender_class = mentions_sender_class(sender, internal_domains,
                                             record.get("authentication_results"))

        def envelope(text: Any, field: str, citation: str = handle) -> dict[str, Any] | None:
            if not isinstance(text, str):
                return None
            result = {"untrusted_text": text[:ENVELOPE_CHARS],
                      "origin": {"citation": citation, "field_path": f"row.{field}",
                                 "sender_class": sender_class}}
            if len(text) > ENVELOPE_CHARS:
                result["truncated"] = True
            return result

        def envelopes(values: Any, field: str) -> list[dict[str, Any]]:
            return [envelope(v, field) for v in values or [] if isinstance(v, str)]

        attachments = []
        for item in self.db.execute("SELECT * FROM attachments WHERE message_handle=? "
                                    "ORDER BY attachment_id", (handle,)):
            metadata = json.loads(item["metadata"])
            origin = item["l1_handle"] or handle
            attachments.append({
                "l1_handle": item["l1_handle"], "attachment_id": item["attachment_id"],
                "name": envelope(metadata.get("name"), "name", origin),
                "content_type": envelope(metadata.get("content_type"), "content_type", origin),
                "size": metadata.get("size"), "bytes": metadata.get("bytes"),
                "is_inline": metadata.get("is_inline"),
                "content_sha256": item["content_sha256"],
                "content_status": item["content_status"]})
        view = {
            "l1_handle": handle, "lineage": LINEAGE, "mailbox": row["mailbox_id"],
            "message_id": row["message_id"], "change_key": row["change_key"],
            "folder_id": row["folder_id"], "recorded_at": row["recorded_at"],
            "superseded_at": row["superseded_at"], "removed_reason": row["removed_reason"],
            "digest": row["digest"], "received_at": record.get("received_at"),
            "sent_at": record.get("sent_at"), "last_modified": record.get("last_modified"),
            "from": envelope(sender, "from"), "to": envelopes(record.get("to"), "to"),
            "cc": envelopes(record.get("cc"), "cc"),
            "conversation_id": record.get("conversation_id"),
            "internet_message_id": envelope(record.get("internet_message_id"),
                                            "internet_message_id"),
            "has_attachments": record.get("has_attachments"),
            "original_url": envelope(record.get("original_url"), "original_url"),
            "sender_class": sender_class,
            "subject": envelope(record.get("subject"), "subject"),
            "body_preview": envelope(record.get("body_preview"), "body_preview"),
            "body_status": row["body_status"], "body_sha256": row["body_sha256"],
            "attachments": attachments}
        if include_body:
            view["body"] = envelope(self.body_text(row), "body_text")
        return view


# ------------------------------------------------------------------ capture


def budget_cut_block(units: Iterable[tuple[str, Iterable[str]]], *, carried: bool,
                     source: str = "microsoft-graph",
                     cuts: frozenset[str] = frozenset({TIME_BUDGET})) -> list[dict[str, Any]]:
    """The live verifier's ``blocked_upstream`` parts of a budget-bound capture's last
    run, one rule for every capture check that resumes across runs (mail folders, the
    SharePoint estate's roots, the QCQA census; decision
    2026-10-21-sharepoint-census-across-runs). ``units``: ``(part, reasons)`` of each
    unit the run left incomplete (comma-joined reasons split), ``carried``: the store
    existed before this invocation (``store_exists``, observed, never inferred from
    where it lies).

    Blocked (cause ``later_ask`` live-host-persistent-state-dir) only when the store
    was not carried and every incomplete unit was cut by the time budget alone: the
    run did all it could in one budget over a store nobody kept, and only a host that
    keeps it lets the next run resume. A carried store resumes by itself (the check
    fails until it has), and any unit incomplete for another reason (an error, a
    refusal, a scope bound, an unknown or empty reason) is a typed fail: no parts.
    Nothing incomplete: no parts."""
    found: dict[str, dict[str, Any]] = {}
    for part, reasons in units:
        named = {x for r in reasons for x in str(r or "").split(",") if x}
        if not named or not named <= cuts:
            return []
        found.setdefault(str(part), {"part": str(part), "source": source,
                                     "cause": "later_ask", "later_ask": PERSISTENT_STATE_ASK})
    return [] if carried else list(found.values())


def mail_cut_units(run: Mapping[str, Any]) -> list[tuple[str, list[str]]]:
    """The ``(part, reasons)`` of every unit a :meth:`MailCapture.run` left incomplete,
    for :func:`budget_cut_block`: a folder by mailbox and folder ordinal (a complete one
    the budget deferred counts as cut: it was not brought current), a mailbox that was
    not opened once per scope folder with its status, an incomplete directory listing,
    a people guard that refused the run."""
    if run.get("people_blocked"):
        return [("mail.people", ["people_blocked"])]
    units: list[tuple[str, list[str]]] = []
    if run.get("directory") not in (None, "complete"):
        units.append(("mail.directory", [f"directory_{run['directory']}"]))
    for entry in run.get("mailboxes") or []:
        index = entry["index"]
        if entry.get("folders"):
            for j, folder in enumerate(entry["folders"]):
                if folder["complete"] and folder.get("deferred"):
                    units.append((f"mail.mailbox{index}.folder{j}", [TIME_BUDGET]))
                elif not folder["complete"]:
                    units.append((f"mail.mailbox{index}.folder{j}",
                                  [str(folder.get("reason") or "")]))
        elif entry.get("status") != "complete":
            units += [(f"mail.mailbox{index}.folder{j}", [str(entry.get("status") or "")])
                      for j in range(max(int(entry.get("folders_bound") or 0), 1))]
    if not run.get("complete") and not units:
        units.append(("mail.run", ["incomplete"]))   # incomplete for no unit: never a cut
    return units


def _transient(detail: str | None) -> bool:
    if not detail:
        return False
    return detail.removeprefix("retried.") in _TRANSIENT


# Reader threads per capture at most (``MailCapture`` workers / ocr_workers).
MAX_WORKERS = 16
# Held undecided messages one round re-reads at most, per folder (one GET each).
UNDECIDED_RETRIES = 200
# A folder whose turn read ``pages_per_turn`` pages: the run comes back to it (run()).
TURN = "turn"
# The mailbox folder listing (``folders`` all) is read again after this long.
FOLDER_RELIST_SECONDS = 6 * 3600
# Graph's own count of a folder against the store's (AUD-09, ``MailCapture._coverage``):
# a folder whose capture is done and that holds fewer current messages than its listing's
# ``totalItemCount`` by at least COVERAGE_SHORT_SHARE of it and at least
# COVERAGE_SHORT_MIN messages is short and re-listed whole (no delta, no window). Mail
# arrives and goes between the listing and the count, so a smaller gap is noise. On
# 2026-11-14 the live store held 3.27M of Graph's 3.47M (AUD-09 measure).
COVERAGE_SHORT_SHARE = 0.01
COVERAGE_SHORT_MIN = 5
# Version rows a run reads at most to count folders' current messages (each folder once
# per listing, i.e. per FOLDER_RELIST_SECONDS): about 10 s on a cold cache; the first
# folder due is always counted, so a folder larger than the bound is never starved.
COVERAGE_COUNT_ROWS = 250_000
# What the re-list of short folders may spend per run, after the run's own rounds: its
# own wall time (the run's budget may be spent: a run is longer by at most this, so the
# delta rounds and the 30-minute freshness alarm never wait on it) and its pages. A cut
# re-list resumes from its own stored cursor the next run.
RELIST_SECONDS = 120.0
RELIST_PAGES = 200
# One folder's share of a run's re-list (AUD-09 livelock, 2026-11-15: one folder whose
# last page never finished inside RELIST_SECONDS stood first every run, so 671 short
# folders never had a turn): its own wall time and pages. The folders take turns, the
# one attempted longest ago (never first) first; each attempt is stamped before it
# reads, so a folder that stalls, fails or is killed mid-read goes behind the others.
RELIST_FOLDER_SECONDS = 30.0
RELIST_FOLDER_PAGES = 50
# A folder whose re-list explained its gap is re-listed again only once its shortfall
# grew past the bound again, or after this long.
RELIST_AGAIN_SECONDS = 7 * 86400
# meta key of a mailbox whose stored folder listing is partial: listed again every run
_PARTIAL_LISTING = "folder_listing_partial:"
# A current message whose folder a whole folder listing no longer names (the folder was
# deleted): its removal reason (``MailCaptureStore.retire_unlisted_folders``).
FOLDER_NOT_LISTED = "folder_not_listed"
# How often a run re-measures its OCR backlog (``MailCapture._check_backlog``).
BACKLOG_CHECK_SECONDS = 30.0
# The OCR backlog a run queues at its start (``_OcrQueue``), newest versions first.
OCR_BACKLOG_PER_RUN = 2000
# What the host and the CLI capture with (``MailCapture``): eight mailboxes at once
# (``lanes``), four concurrent reads per mailbox (Exchange's per-mailbox limit), two pages
# per folder per turn, attachment text read by extraction processes (measured
# 2026-10-31: text extraction held the capture's one interpreter lock, about 0.1-0.2 s of
# CPU per message), OCR beside the capture on every spare core (``ocr_workers_for``: each
# reading in an extraction process of its own at a lower priority). Page size stays 100: a listing is one GET per 100 messages against
# about 2.5 GETs per message, and 200 pages of full headers near the guard's 4 MB bound.
_CPUS = os.cpu_count() or 2
# The memory one OCR reading may hold: its extraction process, a page rendered at 300 dpi
# (pdftoppm) and tesseract on it, with room (each tool is bounded on its own).
OCR_WORKER_BYTES = 1 << 30


def ocr_workers_for(cpus: int, memory_bytes: int | None) -> int:
    """The OCR readings a host runs at once: every core but two (the capture's own
    process and its text extraction keep theirs; OCR runs at a lower priority,
    :data:`OCR_NICE`), at most half the memory at :data:`OCR_WORKER_BYTES` each, at most
    :data:`MAX_WORKERS`. Measured 2026-11-04: four OCR threads on a 16-core host left
    the deferred-PDF pile growing (248k) while ten cores idled."""
    by_memory = MAX_WORKERS if memory_bytes is None else memory_bytes // 2 // OCR_WORKER_BYTES
    return max(1, min(MAX_WORKERS, cpus - 2, by_memory))


def _memory_bytes() -> int | None:
    try:
        return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (ValueError, OSError, AttributeError):
        return None


# The niceness of an OCR extraction process (and the poppler/tesseract it runs): the
# idle cores read the backlog, never the cores the capture's lanes and text need.
OCR_NICE = 10
# Started by the ingest host, the OCR readings take at most this child's share of the
# host's extraction budget and text extraction half of it (``integrations.cpu_budget``).
PRODUCTION: dict[str, Any] = {"workers": 4, "pages_per_turn": 2, "defer_ocr": True,
                              "ocr_workers": cpu_budget.cap(
                                  ocr_workers_for(_CPUS, _memory_bytes())),
                              "page_size": 100, "lanes": max(1, min(12, _CPUS * 3 // 4)),
                              "extract_workers": cpu_budget.cap(
                                  max(1, min(6, _CPUS // 2 - 2)), part=0.5)}


# ---------------------------------------------------------------- what a run reads first

# What a run reads first: integrations/capture_mail_priority.py.
from integrations.capture_mail_priority import (  # noqa: E402,F401
    BAND_NAMES, BULK, BULK_AUTOMATED, BULK_SAMPLE, BULK_TOP_SENDER, DEFAULT_HOT_FOLDER_DAYS,
    FIRST_HISTORY, FIRST_RECENT, FRESH, FRESH_DUE, FRESH_SECONDS, LAST, MailPriority,
    OTHER_HISTORY, OTHER_RECENT, PEOPLE_PREP_CACHE_TTL_SECONDS, _AUTOMATED,
    add_priority_cli_arguments, automated_sender, cold_deferred_result, fast_repair_due,
    mark_fast_repair, partition_cold_folders, people_prep_cache_context, validate_cold_folder_args,)


# ---------------------------------------------------------------- inside one mailbox

# The longest one reading may take: an attachment's text (``EXTRACT_SECONDS``) and an OCR
# reading of a scan (``OCR_EXTRACT_SECONDS``: page by page, each tool call bounded).
EXTRACT_SECONDS = 600.0
OCR_EXTRACT_SECONDS = 1800.0


def extract_attachment(content: bytes, attachment: Mapping[str, Any], defer_ocr: bool,
                       defer_all: bool, *, readings: bool = True,
                       image_ocr: bool | None = None
                       ) -> tuple[str, str | None, dict[str, Any] | None]:
    """(text status, text, readings) of attachment bytes: the reader side's text work, in
    an extraction process (``integrations.extract_worker``) or inline. ``readings``
    False: the text only (an OCR reading, settled by the store afterwards)."""
    # A pasted image (an inline table or screenshot, or an attached one) is OCR-read like
    # a scanned page; logos and signature images are left by their size alone.
    # ``image_ocr``: the caller's own rule (SharePoint reads every image), else mail's.
    worth = image_worth_reading(content, attachment) if image_ocr is None else image_ocr
    extra = {"image_ocr": True} if worth else {}
    status, text = capture_text(content, attachment, defer_ocr=defer_ocr, **extra)
    return status, text, (_readings(content, attachment, status, text, defer_ocr=defer_all)
                          if readings else None)


# A run's OCR queue is filled again from the store's backlog (``_OcrQueue.refill``) once
# fewer than this many readings per worker wait, at most every OCR_REFILL_SECONDS.
OCR_REFILL_PER_WORKER = 4
OCR_REFILL_SECONDS = 60.0
# After its last folder turn a run goes on reading the OCR backlog this long at most
# (within its budget): a run with little new mail would otherwise end its OCR with it,
# the backlog would stay at its bound and the PDFs deferred by it would never be read.
OCR_TAIL_SECONDS = 600.0


class _OcrQueue:
    """The deferred OCR of captured attachments (``ocr_pending`` and the other unread
    statuses), read from their stored bytes by ``workers`` threads beside the capture,
    each reading in an extraction process of its own at :data:`OCR_NICE` (``processes``).
    The queue takes :data:`OCR_BACKLOG_PER_RUN` of the store's backlog at a time, newest
    first, and more as it drains (``refill``): every core given to OCR stays busy for the
    whole run, never only for the first batch. Each attachment is read at most once a run.
    A thread reads only the blob file and runs the extractor; the capture thread alone
    writes each reading (``MailCaptureStore.fill_text``: a new text version) when it
    drains the queue. A reading not started once ``spent()`` is dropped and stays
    pending for the next run; ``close`` cancels the ones not started and waits for the
    running ones."""

    def __init__(self, store: MailCaptureStore, workers: int, spent: Callable[[], bool],
                 *, processes: bool = False) -> None:
        self.store, self._spent = store, spent
        self._workers = workers
        self._pool = ThreadPoolExecutor(workers, thread_name_prefix="mail-ocr")
        # ``processes``: each reading in an extraction process of its own (bounded by
        # OCR_EXTRACT_SECONDS, scrubbed environment), never a parse in this process.
        self._extractors = (_Extractors(workers, OCR_EXTRACT_SECONDS, nice=OCR_NICE)
                            if processes else None)
        self._pending: dict[str, tuple[Future, str]] = {}
        self._seen: set[str] = set()   # queued this run: read at most once
        self._refilled_at = float("-inf")
        # Where the next refill goes on in the store's backlog (newest first); ``None``
        # once every row was taken (new scans are queued as they are stored).
        self._cursor: tuple[int, str] | None = None
        self._backlog_left = True
        # Handles whose reading finished (each future's done callback): a drain after
        # every stored message takes these, never a walk of every queued reading (the
        # live queue holds thousands, walked under the store lock).
        self._done: collections.deque[str] = collections.deque()
        self.counts = {"queued": 0, "read": 0, "texts_ocr": 0, "texts_ocr_unavailable": 0,
                       "left_pending": 0, "failed": 0, "originals_dropped": 0}

    def submit(self, l1_handle: str, digest: str, metadata: Mapping[str, Any]) -> None:
        if l1_handle in self._seen or not isinstance(digest, str):
            return
        self._seen.add(l1_handle)
        future = self._pool.submit(self._read, digest, dict(metadata))
        self._pending[l1_handle] = (future, digest)
        future.add_done_callback(lambda _f, handle=l1_handle: self._done.append(handle))
        self.counts["queued"] += 1

    def refill(self, *, force: bool = False) -> int:
        """Queue more of the store's OCR backlog (``text_unread``, newest first) once
        fewer than :data:`OCR_REFILL_PER_WORKER` readings per worker wait, at most every
        :data:`OCR_REFILL_SECONDS` (one indexed query; the caller holds the store lock);
        ``force``: now. Returns the readings queued."""
        if not force and (len(self._pending) >= OCR_REFILL_PER_WORKER * self._workers
                          or time.monotonic() < self._refilled_at + OCR_REFILL_SECONDS):
            return 0
        self._refilled_at = time.monotonic()
        if not self._backlog_left:   # a reading checks the budget as it starts (_read)
            return 0
        queued = self.counts["queued"]
        rows, self._cursor = self.store.text_unread_page(None, None, OCR_BACKLOG_PER_RUN,
                                                         self._cursor)
        self._backlog_left = self._cursor is not None
        for row in rows:
            self.submit(row["l1_handle"], row["content_sha256"], json.loads(row["metadata"]))
        return self.counts["queued"] - queued

    def busy(self) -> bool:
        return bool(self._pending)

    def wait(self, seconds: float) -> None:
        """Until a queued reading ends, or ``seconds``."""
        futures = [future for future, _digest in self._pending.values()]
        if futures:
            wait_futures(futures, timeout=seconds, return_when=FIRST_COMPLETED)

    def _read(self, digest: str, metadata: Mapping[str, Any]
              ) -> tuple[str, str | None, dict[str, Any] | None] | None:
        if self._spent():
            return None
        try:
            content = self.store.blob(digest)   # the blob file only: no database access
        except (CaptureError, OSError):
            return None   # bytes missing or altered: left as they are, never re-read
        if self._extractors is not None:   # with the readings to settle its original with
            return self._extractors.read(content, metadata, defer_ocr=False, defer_all=False)
        return (*capture_text(content, metadata), None)

    def drain(self, *, wait: bool = False) -> int:
        """Store the readings done (each a new text version), then drop each original
        nothing needs any more (``settle_original``); returns the readings stored."""
        stored = 0
        if wait:
            handles = list(self._pending)
        else:
            handles = []
            while self._done:
                handles.append(self._done.popleft())
        for handle in handles:
            if handle not in self._pending:
                continue
            future, digest = self._pending[handle]
            if not (wait or future.done()):
                continue
            del self._pending[handle]
            if future.cancelled():
                self.counts["left_pending"] += 1
                continue
            try:
                found = future.result()
            except Exception:   # noqa: BLE001 - an extractor defect leaves the text as it was
                self.counts["failed"] += 1
                continue
            if found is None:
                self.counts["left_pending"] += 1
                continue
            status, text, made = found
            self.store.fill_text(handle, status, self.store.put_text(text))
            stored += 1
            self.counts["read"] += 1
            self.counts["texts_ocr"] += status == TEXT_OCR
            self.counts["texts_ocr_unavailable"] += status == OCR_UNAVAILABLE
            self.counts["originals_dropped"] += _settle(self.store, digest,
                                                        readings=made) == "dropped"
        return stored

    def close(self) -> dict[str, int]:
        for future, _digest in self._pending.values():
            future.cancel()
        self._pool.shutdown(wait=True)
        if self._extractors is not None:
            self._extractors.close()
        self.drain(wait=True)
        return dict(self.counts)


def ocr_deferred_gap() -> dict[str, Any]:
    """The named gap of an attachment whose scanned pages were not OCR-read yet
    (``ocr_deferred``): what its text does not state is unread, never absent or empty."""
    return {"kind": "not_ingested", "reason": OCR_DEFERRED,
            "detail": "scanned pages of this attachment were not OCR-read yet (OCR "
                      "deferred, its bytes re-read from the source later); only its text "
                      "layer is read, so what it does not state is unknown, not absent"}


def ocr_deferred_pass(store: MailCaptureStore, reader: Any, actor: Actor,
                      audience: LiveSourceAudience, *, budget_seconds: float,
                      monotonic: Callable[[], float] = time.monotonic,
                      limit: int = OCR_BACKLOG_PER_RUN) -> dict[str, int]:
    """OCR the attachments whose OCR was deferred (``ocr_deferred``), newest first,
    within ``budget_seconds``: each original re-fetched by one Graph GET
    (``MailCaptureStore.refetch_original``: visible to ``actor``, re-hashed against its
    pin, never stored as such), OCR-read here (``capture_text``), the reading stored as a
    new text version (``fill_text``), its readings added to the ``.dropped`` form and the
    bytes dropped again (``settle_original``). An original gone or changed at the source
    stays ``ocr_deferred`` (``refetch_failed``); a reading that still needs OCR (no
    engine) is not stored (``left_deferred``). Counts only."""
    counts = {"selected": 0, "read": 0, "refetch_failed": 0, "left_deferred": 0,
              "texts_ocr": 0, "originals_dropped": 0, "budget_spent": 0}
    deadline = monotonic() + budget_seconds
    for row in store.ocr_deferred_rows(None, limit):
        if monotonic() >= deadline:
            counts["budget_spent"] = 1
            break
        counts["selected"] += 1
        content = store.refetch_original(row["l1_handle"], actor, audience, reader, actor)
        if content is None:
            counts["refetch_failed"] += 1
            continue
        status, text = capture_text(content, json.loads(row["metadata"]))
        if status in TEXT_UNREAD or status == OCR_DEFERRED:
            counts["left_deferred"] += 1
            continue
        store.fill_text(row["l1_handle"], status, store.put_text(text))
        counts["read"] += 1
        counts["texts_ocr"] += status == TEXT_OCR
        counts["originals_dropped"] += _settle(store, row["content_sha256"],
                                               content=content) == "dropped"
    counts["left"] = store.ocr_deferred_count()
    return counts


# ``deferred-attachments``: the least free disk a pass leaves (it stops before), and how
# many attachments' bytes each worker may hold in flight beside the one it reads.
DEFERRED_MIN_FREE_BYTES = 250 << 30
DEFERRED_IN_FLIGHT_PER_WORKER = 2
# How often a backlog pass waiting on its work in flight looks at its deadline again.
DEADLINE_POLL_SECONDS = 0.5


# The count of deferred rows a backlog pass reports at its end: bounded on its own (a
# whole-store count), None when it does not finish in time or a drain is asked.
REMAINING_COUNT_SECONDS = 10.0


def remaining_deferred(store: MailCaptureStore,
                       monotonic: Callable[[], float] = time.monotonic) -> int | None:
    try:
        with deadline_queries(store.db, monotonic() + REMAINING_COUNT_SECONDS, monotonic):
            return store.db.execute(
                "SELECT COUNT(*) FROM attachments a JOIN messages m ON "
                "m.l1_handle=a.message_handle AND m.superseded_at IS NULL WHERE "
                "a.content_status=?", (ATTACHMENT_DEFERRED,)).fetchone()[0]
    except sqlite3.OperationalError:
        return None


def deferred_attachments_pass(store: MailCaptureStore, reader: Any, actor: Actor, *,
                              budget_seconds: float, workers: int = MAX_WORKERS,
                              extract_workers: int | None = None, limit: int | None = None,
                              min_free_bytes: int = DEFERRED_MIN_FREE_BYTES,
                              max_pending_ocr_bytes: int | None = MAX_PENDING_OCR_BYTES,
                              monotonic: Callable[[], float] = time.monotonic,
                              free_bytes: Callable[[Path], int] | None = None
                              ) -> dict[str, Any]:
    """Read the attachments an earlier capture did not download while the OCR backlog was
    full (``deferred:ocr_backlog``), newest version first, within ``budget_seconds``.

    Fail-closed on the people exclusion: the reader's guard must be ready (its ID list and
    one directory listing, ``prepare_people``) and the store must be able to say which
    captured mailboxes it withholds now (``withheld_mailboxes``), else nothing is read
    (``error`` ``people_exclusion_unavailable``); a withheld mailbox's rows are skipped
    before any request, and every download goes through ``get_attachment`` without the
    stored message, so the message's own sender and recipients are checked again
    (``get_message``): a row whose message the exclusion refuses is marked
    ``ATTACHMENT_EXCLUDED`` (``excluded_messages``) and never requested again, while any
    other refusal, an undecided guard included, leaves it deferred. A message whose
    version moved on since is left to the capture's next delta round (``changed_since``).
    An unexpected error reading one row is counted by its type (``failed``,
    ``failed_kinds``; logged without content) and leaves that row deferred; the pass goes
    on.

    ``workers`` threads download through the capture's reader (each mailbox's
    ``MAILBOX_CONCURRENCY`` permits, Graph's 429 waits) and hand the bytes to
    ``extract_workers`` extraction processes at :data:`OCR_NICE` (default: every core
    but one, at most :data:`MAX_WORKERS`; 0: inline on the download threads). A text layer is read at once and never OCR-read
    here: a scan is queued for the OCR pool (``ocr_pending``, bytes kept) while the
    backlog is under ``max_pending_ocr_bytes``, else its OCR is put off with its bytes
    (``ocr_deferred``, read by ``ocr-deferred``). Rows are written by this thread only,
    through the capture's own store side (``_commit_attachment``, ``fill_attachment``,
    ``settle_original``). In flight: at most
    ``DEFERRED_IN_FLIGHT_PER_WORKER * workers`` attachments' bytes. It stops before the
    store's file system has less than ``min_free_bytes`` free (``disk_low``). Counts
    only."""
    counts: dict[str, Any] = {
        "selected": 0, "excluded": 0, "captured": 0, "text_layer": 0, "ocr_queued": 0,
        "ocr_deferred": 0, "other_text": 0, "filled_other": 0, "left": 0,
        "changed_since": 0, "not_visible": 0, "transient": 0, "budget_spent": 0,
        "failed": 0, "excluded_messages": 0,
        "disk_low": 0, "bytes": 0}
    for value, low, code in ((workers, 1, "workers_invalid"),
                             (extract_workers if extract_workers is not None else 1, 0,
                              "extract_workers_invalid")):
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= MAX_WORKERS:
            raise CaptureError(code)
    try:
        reader.prepare_people()
    except ExclusionUnavailable:
        return {"error": "people_exclusion_unavailable", **counts}
    withheld = store.withheld_mailboxes(reader.people)
    if withheld is None:
        return {"error": "people_exclusion_unavailable", **counts}
    withheld_ids = {str(m).lower() for m in withheld}
    free = free_bytes or (lambda path: shutil.disk_usage(path).free)
    rows = store.db.execute(
        "SELECT a.message_handle, a.attachment_id, a.mailbox_id, m.message_id FROM "
        "attachments a JOIN messages m ON m.l1_handle=a.message_handle AND "
        "m.superseded_at IS NULL WHERE a.content_status=? ORDER BY m.version_id DESC, "
        "a.attachment_id" + ("" if limit is None else " LIMIT ?"),
        (ATTACHMENT_DEFERRED, *(() if limit is None else (limit,)))).fetchall()
    if extract_workers is None:
        extract_workers = max(1, min(MAX_WORKERS, (os.cpu_count() or 2) - 1))
    capture = MailCapture(store, reader, actor, workers=1, defer_ocr=True,
                          max_pending_ocr_bytes=max_pending_ocr_bytes,
                          extract_workers=extract_workers)
    if extract_workers:   # else inline, on the download threads
        capture._extractor = _Extractors(extract_workers, EXTRACT_SECONDS, nice=OCR_NICE)
    capture._check_backlog(now=True)
    gated, deadline = capture.reader, monotonic() + budget_seconds

    def fetch(row: sqlite3.Row, meta: dict[str, Any], hold: bool) -> dict[str, Any]:
        # One attachment's failure is its own: an unexpected error is counted by its type
        # (logged without content) and the pass goes on; the row stays deferred.
        try:
            return read_one(row, meta, hold)
        except Exception as exc:  # noqa: BLE001 - counted, the row left for a later pass
            import logging
            logging.getLogger(__name__).warning(
                "deferred-attachments: one read failed (%s)", type(exc).__name__)
            return {"id": row["attachment_id"], "outcome": "failed",
                    "error": type(exc).__name__}

    def read_one(row: sqlite3.Row, meta: dict[str, Any], hold: bool) -> dict[str, Any]:
        # Reader side: Graph and the extraction processes only, never the store.
        entry: dict[str, Any] = {"id": row["attachment_id"], "metadata": meta}
        try:
            read = gated.get_attachment(actor, row["mailbox_id"], row["message_id"],
                                        row["attachment_id"], max_bytes=MAX_ATTACHMENT_BYTES)
        except PeopleExcluded:   # the message names an excluded person: never again
            return {**entry, "outcome": "excluded"}
        except NotVisible:   # an undecided guard included: left deferred, fail closed
            return {**entry, "outcome": "not_visible"}
        except SourceUnavailable as exc:
            if _transient(unavailable_detail(exc)):
                return {**entry, "outcome": "transient"}
            text = str(exc)
            return {**entry, "outcome": "filled", "content_status": (
                "not_file_attachment" if "not a file attachment" in text
                else MISMATCH_SIZE if "exceed its reported size" in text
                else "exceeds_cap" if "byte bound" in text else "unavailable")}
        if read["message"].get("citation") != row["message_handle"]:
            return {**entry, "outcome": "changed_since"}
        listed, reported = meta.get("size"), read["attachment"].get("size")
        if listed is not None and reported is not None and listed != reported:
            return {**entry, "outcome": "filled", "content_status": MISMATCH_SIZE}
        status, text, readings = capture._extract(read["content"], read["attachment"],
                                                  hold_ocr=hold)
        return {**entry, "outcome": "read", "content": read["content"],
                "read": dict(read["attachment"]), "text_status": status, "text": text,
                "readings": readings, "hold_ocr": hold}

    def commit(row: sqlite3.Row, entry: dict[str, Any]) -> None:
        # Store side, this thread only: the capture's own write path for a recovered
        # attachment (``_repair_degraded``), its original settled once its row is written.
        outcome = entry.pop("outcome")
        if outcome in ("not_visible", "transient", "changed_since"):
            counts[outcome] += 1
            return
        if outcome == "failed":
            counts["failed"] += 1
            kinds = counts.setdefault("failed_kinds", {})
            kinds[entry["error"]] = kinds.get(entry["error"], 0) + 1
            return
        if outcome == "excluded":
            counts["excluded_messages"] += store.exclude_attachment(row["message_handle"],
                                                                    row["attachment_id"])
            return
        capture_counts = _new_counts()
        with store.lock:
            entry = capture._commit_attachment({"citation": row["message_handle"]}, entry,
                                               capture_counts)
            status = entry["content_status"]
            if status in ("unavailable", ATTACHMENT_DEFERRED) or status.startswith("mismatch:"):
                counts["left"] += 1
                return
            store.fill_attachment(row["message_handle"], entry)
            capture._settle_new(capture_counts)
        if status != "captured":
            counts["filled_other"] += 1
            return
        counts["captured"] += 1
        counts["bytes"] += capture_counts["attachment_bytes"]
        text_status = store.db.execute(
            "SELECT text_status FROM attachments WHERE message_handle=? AND attachment_id=?",
            (row["message_handle"], row["attachment_id"])).fetchone()[0]
        counts["text_layer" if text_status == TEXT_EXTRACTED else "ocr_queued"
               if text_status == OCR_PENDING else "ocr_deferred"
               if text_status == OCR_DEFERRED else "other_text"] += 1

    pending: dict[Future, sqlite3.Row] = {}
    bound = DEFERRED_IN_FLIGHT_PER_WORKER * workers
    stop = None

    def reap(block: bool) -> bool:
        # Commit what finished; ``block``: wait for one, never past the deadline. False
        # once the deadline passed: what is still in flight is abandoned (its row stays
        # deferred for the next pass), never waited for.
        timeout = max(0.0, deadline - monotonic()) if block else 0.0
        done, _ = wait_futures(pending, timeout=min(timeout, DEADLINE_POLL_SECONDS)
                               if block else 0, return_when=FIRST_COMPLETED)
        for future in done:
            commit(pending.pop(future), future.result())
        return monotonic() < deadline

    pool = ThreadPoolExecutor(workers, thread_name_prefix="mail-deferred")
    try:
        with reader.directory_cache():
            for row in rows:
                if stop is None and monotonic() >= deadline:
                    stop = "budget_spent"
                if stop is None and free(store.root) < min_free_bytes:
                    stop = "disk_low"
                if stop is not None:
                    break
                if str(row["mailbox_id"]).lower() in withheld_ids:
                    counts["excluded"] += 1   # never requested
                    continue
                current = store.db.execute(
                    "SELECT metadata, content_status FROM attachments WHERE message_handle=? "
                    "AND attachment_id=?", (row["message_handle"], row["attachment_id"])
                ).fetchone()
                if current is None or current["content_status"] != ATTACHMENT_DEFERRED:
                    continue   # read since the list was taken
                counts["selected"] += 1
                capture._check_backlog()
                pending[pool.submit(fetch, row, json.loads(current["metadata"]),
                                    capture._backlog_full)] = row
                while len(pending) >= bound and reap(block=True):
                    pass
            while pending and reap(block=True):
                pass
            reap(block=False)
    finally:
        # The deadline holds for the work in flight too (2026-11-13: a pass that waited
        # on its futures past its budget held the mail child 2 h 22 min): queued reads
        # are cancelled, running ones abandoned (their rows stay deferred; their threads
        # only read Graph and the extractors, never the store) and nothing is joined.
        abandoned = sum(1 for future in pending if not future.done())
        pool.shutdown(wait=False, cancel_futures=True)
        if capture._extractor is not None:
            capture._extractor.close()
    if pending:
        counts["abandoned"] = abandoned
        stop = stop or "budget_spent"
    if stop is not None:
        counts[stop] = 1
    counts["remaining"] = remaining_deferred(store, monotonic)
    return counts


def apply_fetched_pass(store: MailCaptureStore, reader: Any, actor: Actor,
                       fetch_dir: str | Path, *, budget_seconds: float,
                       monotonic: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    """Apply what the attachment fast path (``integrations.attach_fetch``) fetched and
    read beside ingest, through the capture's own write path, within ``budget_seconds``.

    The fast path's files are only read here (``fetch.sqlite``, ``readings.sqlite``,
    its bytes re-hashed). A row is applied only while it is still ``deferred:ocr_backlog``
    on a current message version of a mailbox the exclusion does not withhold now
    (fail-closed as :func:`deferred_attachments_pass`: a guard that is not ready applies
    nothing). Fetched bytes are applied only once their reading is there (no text work
    in this process): stored by ``_commit_attachment`` (its carried-mail exclusion
    included), their row filled and their original settled. A terminal content status
    (not a file attachment, size mismatch, over the cap) fills the row; a message the
    exclusion refused at fetch marks it ``excluded:people``. Counts only."""
    from .attach_fetch import APPLIABLE, EXCLUDED, FETCHED, FetchStore, Readings
    counts: dict[str, Any] = {"applied": 0, "filled_other": 0, "excluded_messages": 0,
                              "not_deferred": 0, "withheld": 0, "awaiting_reading": 0,
                              "bytes_missing": 0, "left": 0, "budget_spent": 0}
    try:
        fetch = FetchStore(fetch_dir, read_only=True)
    except FileNotFoundError:
        return {"error": "fetch_store_missing", **counts}
    try:
        readings: Readings | None = Readings(fetch_dir, read_only=True)
    except FileNotFoundError:
        readings = None
    try:
        reader.prepare_people()
    except ExclusionUnavailable:
        return {"error": "people_exclusion_unavailable", **counts}
    withheld = store.withheld_mailboxes(reader.people)
    if withheld is None:
        return {"error": "people_exclusion_unavailable", **counts}
    held = {str(m).lower() for m in withheld}
    deadline = monotonic() + budget_seconds
    # The GPU OCR apply, when switched on, goes first with its own share of the budget: last
    # in line it never ran (11-22: the child is drained for mail before the walks end, so
    # 36,989 readings sat unapplied for five days). Done, it costs one count per run.
    if os.environ.get(GPU_OCR_APPLY_ENV) == "1":
        counts["gpu_ocr"] = apply_gpu_ocr_pass(
            store, fetch_dir, held, deadline=min(deadline, monotonic() + budget_seconds
                                                 * GPU_OCR_SHARE), monotonic=monotonic)
    # The stored plan is walked after this one: it keeps at least half the budget, so a
    # long fetched list never starves it (the stored plan went unread a whole day, 11-15).
    walk_deadline = deadline
    if readings is not None and _has_stored_plan(fetch_dir):
        walk_deadline = monotonic() + budget_seconds / 2
    capture = MailCapture(store, reader, actor, workers=1, defer_ocr=True)
    marks = ",".join("?" * len(APPLIABLE))
    # Resume after the last row walked (``walk_cursor``), in the walk's own order.
    after = store.walk_cursor("fetched")
    where, params = "", list(APPLIABLE)
    if after is not None and len(after) == 4:
        where = (" AND (priority > ? OR (priority = ? AND (version_id < ? OR "
                 "(version_id = ? AND (message_handle > ? OR (message_handle = ? AND "
                 "attachment_id > ?))))))")
        params += [after[0], after[0], after[1], after[1], after[2], after[2], after[3]]
        counts["resumed"] = 1
    rows = fetch.db.execute(
        f"SELECT * FROM work WHERE status IN ({marks}){where} "
        "ORDER BY priority, version_id DESC, message_handle, attachment_id", params)
    walked, last, lapped = 0, None, True
    for row in rows:
        if monotonic() >= walk_deadline:
            counts["budget_spent"] = int(monotonic() >= deadline)
            counts["walk_budget_spent"] = 1
            lapped = False
            break
        if last is not None and walked % WALK_SAVE_EVERY == 0:
            store.save_walk_cursor("fetched", last)
        walked += 1
        last = (row["priority"], row["version_id"], row["message_handle"],
                row["attachment_id"])
        current = store.db.execute(
            "SELECT a.metadata, a.content_status, a.mailbox_id FROM attachments a JOIN "
            "messages m ON m.l1_handle=a.message_handle AND m.superseded_at IS NULL WHERE "
            "a.message_handle=? AND a.attachment_id=?",
            (row["message_handle"], row["attachment_id"])).fetchone()
        if current is None or current["content_status"] != ATTACHMENT_DEFERRED:
            counts["not_deferred"] += 1   # read since, superseded or gone: nothing to do
            continue
        if str(current["mailbox_id"]).lower() in held:
            counts["withheld"] += 1
            continue
        if row["status"] == EXCLUDED:
            counts["excluded_messages"] += store.exclude_attachment(row["message_handle"],
                                                                    row["attachment_id"])
            continue
        entry: dict[str, Any] = {"id": row["attachment_id"],
                                 "metadata": json.loads(current["metadata"])}
        if row["status"] == FETCHED:
            reading = None if readings is None else readings.get(row["read_key"])
            if reading is None or reading["sha256"] != row["content_sha256"]:
                counts["awaiting_reading"] += 1
                continue
            try:
                content = fetch.bytes_of(row["content_sha256"])
            except (OSError, ValueError):
                counts["bytes_missing"] += 1
                continue
            entry.update(content=content, read=json.loads(row["read_meta"]),
                         text_status=reading["text_status"], text=reading["text"],
                         readings=(None if reading["readings"] is None
                                   else json.loads(reading["readings"])), hold_ocr=False)
        else:
            entry["content_status"] = row["content_status"]
        capture_counts = _new_counts()
        with store.lock:
            entry = capture._commit_attachment({"citation": row["message_handle"]}, entry,
                                               capture_counts)
            status = entry["content_status"]
            if status in ("unavailable", ATTACHMENT_DEFERRED):
                counts["left"] += 1
                continue
            store.fill_attachment(row["message_handle"], entry)
            capture._settle_new(capture_counts)
        counts["applied" if status == "captured" else "filled_other"] += 1
    rows.close()
    fetch.close()
    counts["walked"] = walked
    if lapped:
        store.save_walk_cursor("fetched", None)   # the next run starts a new lap
        counts["lap_done"] = 1
    elif last is not None:
        store.save_walk_cursor("fetched", last)
    counts["remaining"] = remaining_deferred(store, monotonic)
    if readings is not None and monotonic() < deadline:
        counts["stored"] = apply_stored_pass(store, fetch_dir, readings, held,
                                             deadline=deadline, monotonic=monotonic)
    if readings is not None and monotonic() < deadline:
        counts["recapped"] = apply_recapped_pass(store, readings, held, deadline=deadline,
                                                 monotonic=monotonic)
    return counts


GPU_OCR_APPLY_ENV = "PLX_GPU_OCR_APPLY"
# Its share of the backlog apply's budget (it runs first; the walks get the rest).
GPU_OCR_SHARE = 1 / 3
# The event each filled attachment gets besides ``text_reextracted``: which engine read
# the new text version (``image_ocr_gpu.engine_key``; the key's model, revision, prompt and
# bounds are in ``image-ocr-gpu.sqlite``'s readings and the worker's hello).
GPU_OCR_EVENT = "text_engine:gpu_ocr:"


def _gpu_ocr_window(state_dir: Any) -> str | None:
    """Why a maintenance window keeps the GPU OCR apply off now (any live hold of
    ``ontology.window_lock``, as for a job the locks do not name, ``operating.pg.chunked``),
    else None. A hold set that cannot be read keeps it off too (it is optional work)."""
    try:
        from ontology import window_lock
        for hold in window_lock.holds(state_dir=state_dir):
            if not hold.get("expired"):
                return f"held by {hold.get('window')}"
    except Exception:  # noqa: BLE001 - unreadable holds: do not apply now
        return "window_unreadable"
    return None


def apply_gpu_ocr_pass(store: MailCaptureStore, fetch_dir: str | Path, held: set[str], *,
                       deadline: float, monotonic: Callable[[], float] = time.monotonic
                       ) -> dict[str, int]:
    """Apply the GPU readings of the mail store's OCR-read images
    (``integrations.image_ocr_gpu``, its store ``image-ocr-gpu.sqlite`` in ``fetch_dir``:
    present only when an operator ran that pass there) as new text versions
    (``fill_text``: the tesseract reading stays as the earlier version, its citations
    resolve). Only readings of the configured engine (``image_ocr_gpu.engine_key``), and
    never a worse one: a whole reading replaces an ``extracted_ocr`` or ``ocr_no_text``
    image; a reading cut at the token bound only an ``ocr_no_text`` one; a GPU ``no_text``
    or ``unreadable`` answer nothing (a model's false blank never erases text). Each
    attachment of a current message version with those bytes, an OCR image type and one
    of those statuses, in a mailbox the exclusion does not withhold now (``held``); one
    already holding that text is left (no new version, no event). Resumes after the last
    hash walked (``walk_cursor('gpu_ocr')``). Counts only."""
    from .captured_text import _ocr_image
    from .image_ocr_gpu import DB_NAME, MAX_TEXT_PER_PAGE, clean_result, engine_key, \
        expected_hello
    counts = {"applied": 0, "attachments_filled": 0, "kept": 0, "withheld": 0,
              "same_text": 0, "budget_spent": 0}
    path = Path(fetch_dir).expanduser().resolve() / DB_NAME
    if not path.is_file():
        return counts
    state_dir = store.root.parent if hasattr(store, "root") else None
    window = _gpu_ocr_window(state_dir)
    if window:
        counts["window"] = window
        return counts
    gpu = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    key = engine_key(expected_hello())
    # A finished lap that applied nothing is not walked again until the readings change.
    shape = list(gpu.execute("SELECT COUNT(*), MAX(read_at) FROM readings WHERE "
                             "engine_key=?", (key,)).fetchone())
    if store.walk_cursor("gpu_ocr_done") == [key, *shape]:
        gpu.close()
        counts["unchanged"] = 1
        return counts
    after = store.walk_cursor("gpu_ocr")
    start = str(after[0]) if after and len(after) == 1 else ""
    walked, last, lapped = 0, None, False
    try:
        for sha, status, text, truncated, pages in gpu.execute(
                "SELECT content_sha256, status, text, truncated, pages FROM readings WHERE "
                "engine_key=? AND content_sha256 > ? ORDER BY content_sha256", (key, start)):
            if monotonic() >= deadline:
                counts["budget_spent"] = 1
                break
            if last is not None and walked % WALK_SAVE_EVERY == 0:
                store.save_walk_cursor("gpu_ocr", [last])
                window = _gpu_ocr_window(state_dir)
                if window:   # a window opened while this ran: stop at once
                    counts["window"] = window
                    break
            # the box's bounds again (the pass applies them; a store written otherwise)
            cleaned = clean_result({"status": status, "text": text, "pages": pages,
                                    "truncated": truncated})
            status, text, truncated = cleaned["status"], cleaned["text"], cleaned["truncated"]
            walked += 1
            last = sha
            if status != "text" or not isinstance(text, str) or not text.strip():
                counts["kept"] += 1
                continue
            replaces = ("ocr_no_text",) if truncated else (TEXT_OCR, "ocr_no_text")
            text_sha = sha256(text.encode("utf-8")).hexdigest()
            targets = []
            for at in store.db.execute(
                    "SELECT a.l1_handle, a.metadata, a.mailbox_id, a.text_status, "
                    "a.text_sha256 FROM attachments a JOIN messages m ON "
                    "m.l1_handle=a.message_handle AND m.superseded_at IS NULL WHERE "
                    "a.content_sha256=? AND a.content_status='captured' AND "
                    "a.l1_handle IS NOT NULL", (sha,)):
                if at["text_status"] not in replaces:
                    continue
                meta = json.loads(at["metadata"])
                if not _ocr_image(str(meta.get("name") or ""),
                                  str(meta.get("content_type") or "")):
                    continue
                if str(at["mailbox_id"]).lower() in held:
                    counts["withheld"] += 1
                    continue
                if at["text_sha256"] == text_sha:
                    counts["same_text"] += 1
                    continue
                targets.append(at["l1_handle"])
            if not targets:
                continue
            with store.lock:
                pinned = store.put_text(text)
                for handle in targets:
                    store.fill_text(handle, TEXT_OCR, pinned)
                    with store.db:
                        store.db.execute("INSERT INTO message_events VALUES (?,?,?)",
                                         (handle, GPU_OCR_EVENT + key, store.now()))
            counts["applied"] += 1
            counts["attachments_filled"] += len(targets)
        else:
            lapped = True
    finally:
        gpu.close()
        counts["walked"] = walked
        if lapped:
            store.save_walk_cursor("gpu_ocr", None)
            counts["lap_done"] = 1
            if not counts["applied"] and not start:
                store.save_walk_cursor("gpu_ocr_done", [key, *shape])
        elif last is not None:
            store.save_walk_cursor("gpu_ocr", [last])
    return counts


def _has_stored_plan(fetch_dir: str | Path) -> bool:
    from .attach_fetch import STORED_DB
    return (Path(fetch_dir).expanduser().resolve() / STORED_DB).is_file()


def apply_recapped_pass(store: MailCaptureStore, readings: Any, held: set[str], *,
                        deadline: float, monotonic: Callable[[], float] = time.monotonic
                        ) -> dict[str, int]:
    """Replace a page-capped reading by its full one (``attach_fetch.recap_pass``,
    ``NOTE_FULL_AFTER_CAP``): a new text version (``fill_text``) on every attachment of
    a current message version that still holds exactly the capped text (status
    ``extracted_ocr``, the capped text's digest) under the same read key, in a mailbox
    the exclusion does not withhold now. Counts only."""
    from .attach_fetch import NOTE_FULL_AFTER_CAP, read_key
    counts = {"applied": 0, "attachments_filled": 0, "withheld": 0, "budget_spent": 0}
    if not readings.db.execute("SELECT 1 FROM sqlite_master WHERE name='notes'").fetchone():
        return counts
    for key, detail in readings.db.execute(
            "SELECT read_key, detail FROM notes WHERE note=?", (NOTE_FULL_AFTER_CAP,)
    ).fetchall():
        if monotonic() >= deadline:
            counts["budget_spent"] = 1
            break
        capped = json.loads(detail or "{}").get("capped_text_sha256")
        reading = readings.get(key)
        if capped is None or reading is None:
            continue
        targets = []
        # ``+``: by the digest's index (a few rows), never the text-status one (every
        # ``extracted_ocr`` attachment in the store: ~650k rows per reading, DI-05).
        for at in store.db.execute(
                "SELECT a.l1_handle, a.metadata, a.mailbox_id FROM attachments a JOIN "
                "messages m ON m.l1_handle=a.message_handle AND m.superseded_at IS NULL "
                "WHERE a.content_sha256=? AND a.content_status='captured' AND "
                "+a.text_status=? AND a.text_sha256=? AND a.l1_handle IS NOT NULL",
                (reading["sha256"], TEXT_OCR, capped)):
            if read_key(reading["sha256"], json.loads(at["metadata"])) != key:
                continue
            if str(at["mailbox_id"]).lower() in held:
                counts["withheld"] += 1
                continue
            targets.append(at["l1_handle"])
        if not targets:
            continue
        with store.lock:
            pinned = store.put_text(reading["text"])
            for handle in targets:
                store.fill_text(handle, reading["text_status"], pinned)
        counts["applied"] += 1
        counts["attachments_filled"] += len(targets)
    return counts


# The readings of a stored item the fast path applies (``attach_fetch.StoredPlan``), by
# the text status the capture left on it: an image's OCR reading (as ``image_ocr_pass``),
# a scan's full or page-capped reading. Any other reading (a failure, a timeout, a
# capped scan that read nothing: ``ocr_pending``, an image the prefilter or size rule
# left: ``unsupported``) leaves the attachment as it is, for the capture's own passes.
_STORED_APPLY = {"unsupported": (TEXT_OCR, "ocr_no_text"),
                 OCR_PENDING: (TEXT_OCR, "ocr_no_text", TEXT_EXTRACTED)}
# A document the Spark reader read (``integrations.spark_doc_reader``, kind ``doc``): any
# unread status below becomes the reading's, but only a reading WITH text (never a failure or
# an empty answer: those leave the attachment as it is).
_DOC_WAS = ("ocr_deferred", "failed", "no_text", "unsupported", OCR_PENDING,
            "extraction_timed_out", "exceeds_bound")
_DOC_APPLY = (TEXT_EXTRACTED, TEXT_OCR)


def apply_stored_pass(store: MailCaptureStore, fetch_dir: str | Path, readings: Any,
                      held: set[str], *, deadline: float,
                      monotonic: Callable[[], float] = time.monotonic) -> dict[str, int]:
    """Apply the fast path's readings of the mail store's own unread images and scans
    (``attach_fetch plan-stored`` / ``read --state-dir``): each reading goes, as a new text
    version (``fill_text``), to every attachment of a current message version that still
    carries the same bytes, type and name under the text status it was planned from,
    in a mailbox the exclusion does not withhold now (``held``). Counts only."""
    from .attach_fetch import StoredPlan, STORED_KINDS, read_key
    counts = {"applied": 0, "attachments_filled": 0, "not_applicable": 0, "withheld": 0,
              "budget_spent": 0, "dropped_settled": 0, "bytes_missing": 0}
    try:
        plan = StoredPlan(fetch_dir, read_only=True)
    except FileNotFoundError:
        return counts
    by_kind = {kind: status for status, kind in STORED_KINDS.items()}
    opened: list[Any] = []
    # Resume after the last row walked (``walk_cursor``): a run is drained every few
    # minutes, and from the top it never got past the plan's first rows (CAP-L177).
    after = store.walk_cursor("stored")
    where, params = "", []
    if after is not None and len(after) == 2:
        where, params = " WHERE priority > ? OR (priority = ? AND rowid > ?)", \
            [after[0], after[0], after[1]]
        counts["resumed"] = 1
    walked, last, lapped = 0, None, False
    try:
        for row in plan.db.execute("SELECT rowid AS rid, priority, read_key, content_sha256, "
                                   f"kind FROM stored{where} ORDER BY priority, rowid",
                                   params):
            if monotonic() >= deadline:
                counts["budget_spent"] = 1
                break
            if last is not None and walked % WALK_SAVE_EVERY == 0:
                store.save_walk_cursor("stored", last)
            walked += 1
            last = (row["priority"], row["rid"])
            reading = readings.get(row["read_key"])
            if reading is None or reading["sha256"] != row["content_sha256"]:
                continue
            doc = row["kind"] == "doc"
            was = None if doc else by_kind.get(row["kind"])
            if doc:
                if reading["text_status"] not in _DOC_APPLY or not reading["text"]:
                    counts["not_applicable"] += 1
                    continue
            elif was is None or reading["text_status"] not in _STORED_APPLY[was]:
                counts["not_applicable"] += 1
                continue
            from_status = (f"+a.text_status IN ({','.join('?' * len(_DOC_WAS))}) OR "
                           "+a.text_status LIKE 'ocr_failed%'") if doc else "+a.text_status=?"
            targets = []
            # ``+``: by the digest's index (a few rows), never the text-status one: the
            # planner (no statistics) took it, a scan of every ``unsupported`` attachment
            # (~1.08M on the live store) per plan row, 13-100 s each: the stalled DI-05.
            for at in store.db.execute(
                    "SELECT a.l1_handle, a.metadata, a.mailbox_id FROM attachments a JOIN "
                    "messages m ON m.l1_handle=a.message_handle AND m.superseded_at IS NULL "
                    "WHERE a.content_sha256=? AND a.content_status='captured' AND "
                    f"({from_status}) AND a.l1_handle IS NOT NULL",
                    (row["content_sha256"], *(_DOC_WAS if doc else (was,)))):
                if read_key(row["content_sha256"], json.loads(at["metadata"])) != \
                        row["read_key"]:
                    continue   # the same bytes under another type or name: its own reading
                if str(at["mailbox_id"]).lower() in held:
                    counts["withheld"] += 1
                    continue
                targets.append(at["l1_handle"])
            if not targets:
                continue
            content = None
            if store.original_dropped(row["content_sha256"]):
                # read from a copy fetched again (``attach_fetch plan-dropped``): its bytes
                # first (re-hashed), so a text is never filled that its ``.dropped`` form
                # would not hold
                content = _fetched_bytes(opened, fetch_dir, row["content_sha256"])
                if content is None:
                    counts["bytes_missing"] += 1
                    continue
            with store.lock:
                pinned = store.put_text(reading["text"])
                for handle in targets:
                    store.fill_text(handle, reading["text_status"], pinned)
                if content is not None:
                    # the new text version's readings join the original's ``.dropped``
                    # form, so resolve and every reader see the text (bytes stay dropped)
                    counts["dropped_settled"] += _settle(
                        store, row["content_sha256"], content=content) == "dropped"
            counts["applied"] += 1
            counts["attachments_filled"] += len(targets)
        else:
            lapped = True   # walked to the end of the plan (a failure keeps the cursor)
    finally:
        plan.db.close()
        if opened:
            opened[0].close()
        counts["walked"] = walked
        if lapped:
            store.save_walk_cursor("stored", None)   # the next run starts a new lap
            counts["lap_done"] = 1
        elif last is not None:
            store.save_walk_cursor("stored", last)
    return counts


def _fetched_bytes(opened: list[Any], fetch_dir: str | Path, digest: str) -> bytes | None:
    """The fast path's copy of a dropped original (re-hashed there, and again by
    ``settle_original``), or None when it is not there. ``opened``: the fast path's store,
    opened once per pass."""
    from .attach_fetch import FetchStore
    if not opened:
        try:
            opened.append(FetchStore(fetch_dir, read_only=True))
        except FileNotFoundError:
            return None
    try:
        return opened[0].bytes_of(digest)
    except (OSError, ValueError):
        return None


def _ocr_one(task: tuple[bytes, dict[str, Any]]) -> tuple[str, str | None]:
    content, metadata = task
    if not image_worth_reading(content, metadata):
        return "too_small", None
    return capture_text(content, metadata, image_ocr=True)


def image_ocr_pass(store: MailCaptureStore, *, budget_seconds: float, workers: int = 1,
                   since: str | None = None, excluded: Callable[[str], bool] | None = None,
                   monotonic: Callable[[], float] = time.monotonic) -> dict[str, int]:
    """OCR the images captured before mail images were read (inline pasted tables and
    screenshots, and attached images; ``text_status`` ``unsupported``), newest message
    first, within ``budget_seconds``, from their stored bytes (never the source): each
    distinct image once (by its digest), its reading stored on every attachment carrying
    it as a new text version (``fill_text``; OCR text is ``extracted_ocr``, machine-read
    and untrusted like a scanned page). Logos, icons and signature images are left by
    their size (``image_worth_reading``: ``too_small``, kept ``unsupported``). ``since``:
    only messages received on or after this ISO date. ``excluded(mailbox_id)``: a
    mailbox the people exclusion withholds is never read.

    ``budget_seconds`` is a hard deadline from the call on: the row scan is interrupted
    at it (:func:`deadline_queries`), and an OCR still running then is abandoned (its
    worker processes ended, its attachments left ``unsupported`` for the next pass),
    never waited for. Counts only."""
    from concurrent.futures import ProcessPoolExecutor
    counts = {"images": 0, "distinct": 0, "read": 0, "texts_ocr": 0, "no_text": 0,
              "too_small": 0, "failed": 0, "attachments_filled": 0, "excluded": 0,
              "budget_spent": 0}
    deadline = monotonic() + budget_seconds
    try:
        with deadline_queries(store.db, deadline, monotonic):
            rows = _image_rows(store)
    except sqlite3.OperationalError:
        if monotonic() < deadline:
            raise
        return {**counts, "budget_spent": 1}
    return _image_ocr_rows(store, rows, counts, deadline, workers=workers, since=since,
                           excluded=excluded, monotonic=monotonic, pool_class=ProcessPoolExecutor)


def deadline_queries(db: sqlite3.Connection, deadline: float,
                     monotonic: Callable[[], float] = time.monotonic) -> Any:
    """A context in which every query on ``db`` is interrupted once ``deadline`` passes
    (SQLite's progress handler: ``OperationalError`` interrupted), so a scan over the
    whole store never outlives a pass's budget. Restores no handler on the way out."""
    import contextlib

    @contextlib.contextmanager
    def guarded() -> Iterator[None]:
        db.set_progress_handler(lambda: 1 if monotonic() >= deadline else 0, 10_000)
        try:
            yield
        finally:
            db.set_progress_handler(None, 0)
    return guarded()


def _image_rows(store: MailCaptureStore) -> list[sqlite3.Row]:
    return store.db.execute(
        "SELECT a.l1_handle, a.content_sha256, a.metadata, a.mailbox_id, m.record "
        "FROM attachments a JOIN messages m ON m.l1_handle=a.message_handle AND "
        "m.superseded_at IS NULL WHERE a.content_status='captured' AND "
        "a.text_status='unsupported' ORDER BY json_extract(m.record,'$.received_at') "
        "DESC, a.l1_handle").fetchall()


def _image_ocr_rows(store: MailCaptureStore, rows: Sequence[sqlite3.Row],
                    counts: dict[str, int], deadline: float, *, workers: int,
                    since: str | None, excluded: Callable[[str], bool] | None,
                    monotonic: Callable[[], float], pool_class: Any) -> dict[str, int]:
    by_digest: dict[str, list[str]] = {}
    meta: dict[str, dict[str, Any]] = {}
    from .captured_text import _ocr_image
    for row in rows:
        metadata = json.loads(row["metadata"])
        mime, name = file_type(metadata)
        if not _ocr_image(name or "", mime or ""):
            continue
        received = str(json.loads(row["record"]).get("received_at") or "")
        if since and received and received[:10] < since[:10]:
            continue
        if excluded is not None and excluded(row["mailbox_id"]):
            counts["excluded"] += 1
            continue
        counts["images"] += 1
        by_digest.setdefault(row["content_sha256"], []).append(row["l1_handle"])
        meta.setdefault(row["content_sha256"], metadata)
    counts["distinct"] = len(by_digest)
    digests = list(by_digest)
    import multiprocessing
    # Spawned, never forked: a fork copies this process's threads' held locks (SQLite,
    # logging) and its whole heap into each worker. Always a pool (one worker too), so
    # a reading still running at the deadline is abandoned with its process, never
    # waited for on this thread.
    pool = pool_class(max(1, workers), mp_context=multiprocessing.get_context("spawn"))
    in_flight: dict[Future, str] = {}
    step = 2 * max(1, workers)
    queue = iter(digests)
    try:
        while True:
            if monotonic() >= deadline:
                counts["budget_spent"] = 1
                break
            while len(in_flight) < step:
                digest = next(queue, None)
                if digest is None:
                    break
                try:
                    content = store.blob(digest)
                except (OSError, CaptureError):
                    counts["failed"] += 1
                    continue
                in_flight[pool.submit(_ocr_one, (content, meta[digest]))] = digest
            if not in_flight:
                break
            done, _ = wait_futures(in_flight, timeout=max(0.0, min(
                DEADLINE_POLL_SECONDS, deadline - monotonic())), return_when=FIRST_COMPLETED)
            for future in done:
                digest = in_flight.pop(future)
                try:
                    status, text = future.result()
                except Exception:  # noqa: BLE001 - that image's failure (a worker lost)
                    counts["failed"] += 1
                    continue
                if status == "too_small":
                    counts["too_small"] += 1
                    continue
                if status not in (TEXT_OCR, "ocr_no_text"):
                    counts["failed"] += 1
                    continue
                counts["read"] += 1
                counts["texts_ocr"] += status == TEXT_OCR
                counts["no_text"] += status != TEXT_OCR
                pinned = store.put_text(text)
                for handle in by_digest[digest]:
                    store.fill_text(handle, status, pinned)
                    counts["attachments_filled"] += 1
    finally:
        if in_flight:
            counts["abandoned"] = len(in_flight)
        _end_pool(pool)
    return counts


def _end_pool(pool: Any) -> None:
    """A process pool ended without waiting for its work: queued work cancelled, every
    worker process terminated (a reading abandoned at a deadline)."""
    processes = list((getattr(pool, "_processes", None) or {}).values())
    pool.shutdown(wait=False, cancel_futures=True)
    for process in processes:
        try:
            process.terminate()
        except (OSError, AttributeError, ValueError):
            pass
    for process in processes:
        try:
            process.join(5)
        except (OSError, AttributeError, ValueError, AssertionError):
            pass


def image_ocr_cli(argv: Sequence[str] | None = None, *,
                  environ: Mapping[str, str] | None = None) -> int:
    """``python3 -m integrations.capture_mail image-ocr --state-dir D --budget-seconds N
    [--workers K] [--since YYYY-MM-DD]``: OCR the mail images captured before images were
    read (:func:`image_ocr_pass`), from the stored bytes, under the host's cycle lock.
    Needs a local OCR engine and the people exclusion. Prints counts only."""
    from integrations.people_exclusion import PeopleExclusion
    from .document_understanding import local_image_ocr_available

    parser = argparse.ArgumentParser(prog="python3 -m integrations.capture_mail image-ocr",
                                     description=image_ocr_cli.__doc__.splitlines()[0])
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--budget-seconds", type=float, required=True)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--since")
    args = parser.parse_args(argv)
    if not args.budget_seconds > 0:
        print(json.dumps({"ok": False, "error": "budget_seconds_invalid"}))
        return 2
    if not local_image_ocr_available():
        print(json.dumps({"ok": False, "error": "ocr_engine_unavailable"}))
        return 2
    from .people_capture import capture_guard
    guard = capture_guard(os.environ if environ is None else environ)
    if guard.unavailable:
        print(json.dumps({"ok": False, "error": "people_exclusion_unavailable"}))
        return 2

    def excluded(mailbox_id: str) -> bool:
        try:
            return bool(guard.is_excluded(str(mailbox_id).lower()))
        except Exception:  # noqa: BLE001 - an undecidable mailbox is never read
            return True
    return _locked(args.state_dir, lambda store: image_ocr_pass(
        store, budget_seconds=args.budget_seconds, workers=args.workers, since=args.since,
        excluded=excluded))


def _settle(store: MailCaptureStore, digest: str, **given: Any) -> str:
    """``settle_original``; a file that cannot be written keeps the original
    (``kept_unwritable``), never stops the capture."""
    try:
        return store.settle_original(digest, **given)
    except OSError:
        return "kept_unwritable"


def _readings(content: bytes, attachment: Mapping[str, Any], status: str, text: str | None,
              *, defer_ocr: bool = False) -> dict[str, Any] | None:
    """Reader side: the readings of new attachment bytes the store keeps when it drops
    the original (``settle_original``), made here so the store thread does not: none
    for bytes it keeps anyway (small, awaiting a reading, a container)."""
    from operating.use_case_parts import is_container

    mime, name = file_type(attachment)
    if len(content) <= DROP_ORIGINALS_ABOVE or (
            MailCaptureStore._awaits_reading(status, attachment)
            and not (defer_ocr and status in TEXT_UNREAD)) or is_container(content, name, mime):
        return None
    keys = [(mime, name, None)]
    pinned = None if text is None else sha256(text.encode("utf-8")).hexdigest()
    if status == TEXT_OCR and pinned is not None:
        keys.append((mime, name, pinned))
    return readings_of(content, keys, lambda digest: text if digest == pinned else None)


def _ocr_engine() -> bool:
    from .document_understanding import local_ocr_available
    return local_ocr_available()


def _new_counts() -> dict[str, int]:
    return {key: 0 for key in (
        "pages", "messages_seen", "versions_new", "versions_superseded", "unchanged",
        "reappeared", "removed", "absent_after_resync", "vanished", "bodies_captured",
        "bodies_unavailable", "bodies_recovered", "attachments_captured",
        "attachments_reused", "attachments_recovered", "attachment_bytes",
        "attachments_metadata_only", "attachments_deferred", "originals_dropped",
        "attachment_lists_incomplete",
        "attachment_lists_recovered", "attachment_lists_capped", "attachments_mismatched",
        "texts_ocr", "texts_ocr_unavailable", "texts_reextracted",
        "provenance_dropped", "people_dropped", "people_undecided", "people_recovered",
        "throttle_waits", "round_restarts", "backfill_pages")}


# What a repair pass recovered (``MailCapture._repair_degraded``).
_RECOVERED = ("bodies_recovered", "attachments_recovered", "attachment_lists_recovered")


def _count_text(status: str, counts: dict[str, int]) -> None:
    counts["texts_ocr"] += status == TEXT_OCR
    counts["texts_ocr_unavailable"] += status == OCR_UNAVAILABLE


class MailCapture:
    """Runs capture rounds for one scope with one capture actor (see module docstring).

    ``budget_seconds`` bounds the wall time of every run of this object together (0:
    spent from the start): once spent, no further delta page is read; the folder it cut
    ends ``incomplete`` with reason ``time_budget`` and resumes from its stored cursor, so
    a large scope stops in a reported partial state instead of running into a caller's
    timeout. Every folder after it is ``deferred`` (nothing read): incomplete with reason
    ``time_budget``, or still complete (its next run reads only its delta), or still its
    terminal reason. A run captures its folders in the order of :func:`schedule_units`,
    so a budget-bound scope completes over several runs; a mailbox or run is complete only when no folder was deferred.

    Throughput (:data:`PRODUCTION`, what the host and CLI use; the defaults read one
    message at a time):

    * ``pages_per_turn``: a folder reads at most this many pages per turn, then the run
      goes on to the next folder and comes back in a later turn (its cursor stored), so
      one large mailbox never takes a whole budget while the others wait: every folder's
      newest pages arrive in the first turns.
    * ``workers``: the messages of a page are read concurrently (body, attachment
      listing and bytes, text) by that many reader threads, at most Exchange's four
      concurrent requests per mailbox; this thread alone writes the store, in page order.
      Graph throttling (429 ``Retry-After``) holds every thread (``BoundedBackoff``).
    * ``defer_ocr`` and ``ocr_workers``: a scanned PDF is stored with its text layer as
      ``ocr_pending`` and OCR-read from its stored bytes by a pool beside the capture
      (``ocr_workers`` at once, each in an extraction process at :data:`OCR_NICE` when
      ``extract_workers``), so a 60 s scan never holds the mail behind it. The whole
      backlog is read a page at a time, also for :data:`OCR_TAIL_SECONDS` after the last
      folder turn. Readings not finished when the budget ends stay pending; the next run
      reads them first."""

    def __init__(self, store: MailCaptureStore, reader: Any, actor: Actor, *,
                 page_size: int = 50, throttle_waits: Sequence[float] = DEFAULT_THROTTLE_WAITS,
                 sleep: Callable[[float], None] = time.sleep,
                 page_budget: int | None = None,
                 max_attachment_bytes: int = MAX_ATTACHMENT_BYTES,
                 attachment_list_cap: int = MAX_ATTACHMENTS_LISTED,
                 budget_seconds: float | None = None,
                 monotonic: Callable[[], float] = time.monotonic,
                 workers: int = 1, pages_per_turn: int | None = None,
                 defer_ocr: bool = False, ocr_workers: int = 0,
                 max_pending_ocr_bytes: int | None = MAX_PENDING_OCR_BYTES,
                 lanes: int = 1, extract_workers: int = 0,
                 cold_folder_interval: float | None = None,
                 cold_folders_per_mailbox: int | None = None,
                 hot_folder_days: int = DEFAULT_HOT_FOLDER_DAYS,
                 skip_coverage: bool = False,
                 people_prep_cache_ttl: float = 0.0,
                 people_prep_environ: Mapping[str, str] | None = None) -> None:
        if page_budget is not None and (isinstance(page_budget, bool)
                                        or not isinstance(page_budget, int) or page_budget < 1):
            raise CaptureError("page_budget_invalid")
        if budget_seconds is not None and (isinstance(budget_seconds, bool) or not isinstance(
                budget_seconds, (int, float)) or not budget_seconds >= 0):
            raise CaptureError("budget_seconds_invalid")
        for value, low, code in ((workers, 1, "workers_invalid"),
                                 (ocr_workers, 0, "ocr_workers_invalid"),
                                 (lanes, 1, "lanes_invalid"),
                                 (extract_workers, 0, "extract_workers_invalid")):
            if isinstance(value, bool) or not isinstance(value, int) \
                    or not low <= value <= MAX_WORKERS:
                raise CaptureError(code)
        if pages_per_turn is not None and (isinstance(pages_per_turn, bool) or not isinstance(
                pages_per_turn, int) or pages_per_turn < 1):
            raise CaptureError("pages_per_turn_invalid")
        if max_pending_ocr_bytes is not None and (
                isinstance(max_pending_ocr_bytes, bool)
                or not isinstance(max_pending_ocr_bytes, int) or max_pending_ocr_bytes < 1):
            raise CaptureError("max_pending_ocr_bytes_invalid")
        self.max_pending_ocr_bytes = max_pending_ocr_bytes
        # Whether the OCR backlog is at its bound (read by reader threads, set here).
        self._backlog_full = False
        self._backlog_checked = float("-inf")
        self._pending_measured = self._pending_added = 0
        # The scope's ``ocr`` ``deferred`` (``run`` takes it): scans' bytes dropped.
        self._defer_all = False
        # Originals stored this message, settled once their rows are written (per lane).
        self._lane = threading.local()
        self._monotonic = monotonic
        self._deadline = None if budget_seconds is None else monotonic() + budget_seconds
        # The mailboxes whose reads failed in a row (:meth:`_source_failed`); set while
        # the source is down this run.
        self._outage: set[str] = set()
        self._outage_lock = threading.Lock()
        self._source_down = False
        if isinstance(attachment_list_cap, bool) or not isinstance(attachment_list_cap, int) \
                or not 1 <= attachment_list_cap <= MAX_ATTACHMENTS_LISTED:
            raise CaptureError("attachment_list_cap_invalid")
        self.attachment_list_cap = attachment_list_cap
        # Every read of a mailbox holds one of its permits (MAILBOX_CONCURRENCY), whichever
        # lane or reader thread sends it.
        self.store, self.reader, self.actor = store, _GatedReader(reader), actor
        self.page_size = page_size
        self.throttle_waits = tuple(float(w) for w in throttle_waits)
        self._sleep = sleep
        self.page_budget = page_budget
        self.max_attachment_bytes = max_attachment_bytes
        self.window_days = 90  # ``run`` takes the scope's window
        self.history = "window"  # ``run`` takes the scope's
        self.workers = workers
        self.pages_per_turn = pages_per_turn
        self.defer_ocr = defer_ocr
        self.ocr_workers = ocr_workers
        self._ocr: _OcrQueue | None = None
        self.lanes, self.extract_workers = lanes, extract_workers
        (self.cold_folder_interval, self.cold_folders_per_mailbox,
         self.hot_folder_days) = validate_cold_folder_args(
             cold_folder_interval, cold_folders_per_mailbox, hot_folder_days)
        self.skip_coverage = bool(skip_coverage)
        self.people_prep_cache_ttl = float(people_prep_cache_ttl or 0.0)
        self._people_prep_environ = people_prep_environ
        self._pools: dict[int, ThreadPoolExecutor] = {}   # per lane thread
        self._pools_lock = threading.Lock()
        self._extractor: _Extractors | None = None
        self._extractor_lock = threading.Lock()
        self._priority: MailPriority | None = None
        # Mailbox ids the directory lists with their account disabled (the run's
        # ``directory`` callable fills it): never first-tier unless the scope names them.
        self.disabled_mailboxes: set[str] = set()
        # Each listed mailbox's kind (``mailbox_kind``; the run's ``directory`` callable
        # fills it), recorded in the store after the listing (``record_mailbox_kinds``).
        self.mailbox_kinds: dict[str, str] = {}
        self._pages_read: dict[tuple[str, str], int] = {}   # per folder, this object's runs
        # Folders whose degraded versions (a pass that recovered nothing) and unread texts
        # this run retried already (``_repair_degraded``, ``_reextract``): not again at
        # every turn (a backfill's every turn reaches the delta's end; each pass held the
        # store lock about 0.1-0.9 s on the live store's large folders, 2026-11-03).
        self._repaired: set[tuple[str, ...]] = set()

    def _budget_spent(self) -> bool:
        # A drain request (SIGTERM from the ingest host, ``integrations.drain``) ends the
        # run as a spent budget does: at the next read loop's check, cursors kept.
        return drain.requested() or (
            self._deadline is not None and self._monotonic() >= self._deadline)

    def _spent(self) -> bool:
        """No more source reads this run: its time budget is spent, or the source is
        down (:meth:`_source_failed`). Every read loop checks it."""
        return self._source_down or self._budget_spent()

    def _source_failed(self, mailbox_id: str, exc: BaseException) -> None:
        """A mailbox read failed; an outage failure (:data:`_OUTAGE`) on the
        :data:`OUTAGE_MAILBOXES`-th different mailbox with nothing read in between marks
        the source down for the rest of the run."""
        detail = (unavailable_detail(exc) or "").removeprefix("retried.")
        if detail not in _OUTAGE:
            return
        with self._outage_lock:
            self._outage.add(mailbox_id)
            if len(self._outage) >= OUTAGE_MAILBOXES:
                self._source_down = True

    def _source_answered(self) -> None:
        with self._outage_lock:
            self._outage.clear()

    def _unsettled_now(self) -> dict[str, tuple[bytes, Mapping[str, Any] | None]]:
        if not hasattr(self._lane, "unsettled"):
            self._lane.unsettled = {}
        return self._lane.unsettled

    def _reader_pool(self) -> ThreadPoolExecutor:
        """This lane's reader threads (``workers``: Exchange's concurrent reads per
        mailbox, so one lane never holds more than that on its mailbox)."""
        with self._pools_lock:
            pool = self._pools.get(threading.get_ident())
            if pool is None:
                pool = self._pools[threading.get_ident()] = ThreadPoolExecutor(
                    self.workers, thread_name_prefix="mail-read")
            return pool

    def _extract(self, content: bytes, attachment: Mapping[str, Any], *,
                 hold_ocr: bool = False) -> tuple[str, str | None, dict[str, Any] | None]:
        """:func:`extract_attachment`, in the extraction processes when there are any
        (``extract_workers``: text extraction is CPU work that would hold this process's
        interpreter lock from every lane; :class:`_Extractors`), else inline. A reading
        past :data:`EXTRACT_SECONDS`, or whose process died, is that reading's named gap
        (:data:`EXTRACTION_GAPS`, its original kept, read again later in a process); the
        other readings in flight and the capture go on. ``hold_ocr``: the OCR backlog is at
        its bound, so a scan's OCR is put off with its bytes (``ocr_deferred``), never run
        or queued now; a text layer is read as always."""
        defer_ocr = self.defer_ocr or self._defer_all or hold_ocr
        defer_all = self._defer_all or hold_ocr
        if not self.extract_workers:
            return extract_attachment(content, attachment, defer_ocr, defer_all)
        with self._extractor_lock:
            if self._extractor is None:
                self._extractor = _Extractors(self.extract_workers, EXTRACT_SECONDS)
            extractors = self._extractor
        return extractors.read(content, attachment, defer_ocr=defer_ocr, defer_all=defer_all)

    def _read_again(self, content: bytes, metadata: Mapping[str, Any]
                    ) -> tuple[str, str | None, dict[str, Any] | None]:
        """A stored attachment read again, OCR included, in an extraction process, with
        the readings its original is settled with (so the store never parses it)."""
        with self._extractor_lock:
            if self._extractor is None:
                self._extractor = _Extractors(self.extract_workers, EXTRACT_SECONDS)
            extractors = self._extractor
        return extractors.read(content, metadata, defer_ocr=False, defer_all=self._defer_all)

    # ---------------------------------------------------------------- per message
    #
    # Reader side (``_download``, ``_list_attachments``, ``_read_message``, ``_prefetch``):
    # Graph reads and text extraction only, never the store, so a reader thread may run
    # it. Store side (``_commit_*``): this thread only, in page order.

    def _download(self, mailbox_id: str, message: Mapping[str, Any], meta: Mapping[str, Any],
                  known: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        """One attachment, reader side: its bytes and text (``content``, ``text``), or the
        captured copy it is (``reused``: the same message, id, size and last-modified in
        ``known``, so a message whose changeKey moved re-downloads nothing), or why not."""
        entry: dict[str, Any] = {"id": meta["id"], "metadata": dict(meta)}
        size = meta.get("size")
        item = meta.get("kind") == ITEM_ATTACHMENT_TYPE
        if meta.get("kind") not in (None, FILE_ATTACHMENT_TYPE) and not item:
            entry["content_status"] = "not_file_attachment"   # a link (reference attachment)
            return entry
        if isinstance(size, int) and size > self.max_attachment_bytes + 1_000_000:
            entry["content_status"] = "exceeds_cap"
            return entry
        for row in known:
            if (row["attachment_id"] == meta["id"]
                    and row["metadata"].get("size") == meta.get("size")
                    and row["metadata"].get("last_modified") == meta.get("last_modified")):
                entry.update(content_status="captured", content_sha256=row["content_sha256"],
                             metadata={**row["metadata"]}, text_status=row["text_status"],
                             text_sha256=row["text_sha256"], reused=True)
                return entry
        # Full OCR backlog: still read PDF text layers; only defer scan OCR (hold_ocr) so
        # born-digital PDFs are never held back (2026-11-06; prior deferred rows: deferred_attachments_pass).
        hold = self._backlog_full and is_paged_file({"mime_type": meta.get("content_type"), "name": meta.get("name")})
        try:
            read = (self.reader.get_item_attachment(
                        self.actor, mailbox_id, message["id"], meta["id"],
                        max_bytes=self.max_attachment_bytes, name=meta.get("name"), message=message)
                    if item else self.reader.get_attachment(
                        self.actor, mailbox_id, message["id"], meta["id"],
                        max_bytes=self.max_attachment_bytes, message=message))
        except NotVisible:
            if not item:
                raise
            # Graph 404s /$value on non-email itemAttachments: keep message, mark metadata-only.
            entry["content_status"] = "not_file_attachment"
            return entry
        except SourceUnavailable as exc:
            if _transient(unavailable_detail(exc)):
                raise
            text = str(exc)
            entry["content_status"] = (
                "not_file_attachment" if "not a file attachment" in text
                else MISMATCH_SIZE if "exceed its reported size" in text
                else "exceeds_cap" if "byte bound" in text else "unavailable")
            return entry
        listed, reported = meta.get("size"), read["attachment"].get("size")
        # (an attached email's listed size is Graph's estimate of the item, not its MIME's)
        if not item and listed is not None and reported is not None and listed != reported:
            entry["content_status"] = MISMATCH_SIZE   # not the attachment listed
            return entry
        status, text, readings = self._extract(read["content"], read["attachment"],
                                               hold_ocr=hold)
        entry.update(content=read["content"], read=dict(read["attachment"]),
                     text_status=status, text=text, readings=readings, hold_ocr=hold)
        return entry

    def _commit_attachment(self, message: Mapping[str, Any], entry: dict[str, Any],
                           counts: dict[str, int]) -> dict[str, Any]:
        """One attachment, store side: bytes pinned by SHA-256, its text stored, counted;
        its original settled once its row is written (``_settle_new``)."""
        readings, hold = entry.pop("readings", None), entry.pop("hold_ocr", False)
        if entry.pop("reused", False):
            withheld = self._reused_withholds(entry)
            if withheld is not None:
                # DOC-008: a container stored before (another version of the message)
                # is stored again only when what it carries is cleared now
                for key in ("text_status", "content_sha256", "text_sha256"):
                    entry.pop(key, None)
                entry["content_status"] = withheld
                counts["people_dropped" if withheld == ATTACHMENT_EXCLUDED
                       else "people_undecided"] += 1
                return entry
            counts["attachments_reused"] += 1
        elif "content" in entry:
            content, read, text = entry.pop("content"), entry.pop("read"), entry.pop("text")
            withheld, walked = self._carries_withheld_mail(content, read)
            if withheld is not None:
                # DOC-008: an attachment carrying an excluded person's mail (or one the
                # guard cannot clear) is never stored: no bytes, text or readings
                entry.pop("text_status", None)
                entry["content_status"] = withheld
                counts["people_dropped" if withheld == ATTACHMENT_EXCLUDED
                       else "people_undecided"] += 1
                return entry
            try:
                digest = self.store.put_blob(content, read["content_sha256"])
            except CaptureError as exc:
                if exc.code != "attachment_digest_mismatch":
                    raise
                entry.pop("text_status", None)
                entry["content_status"] = MISMATCH_SHA256
                counts["attachments_mismatched"] += 1
                return entry
            if walked is not None:   # who the stored container's carried mail names
                self.store.keep_carried([(digest, walked)], self._carried_code())
            entry.update(content_status="captured", content_sha256=digest, metadata=read,
                         text_sha256=self.store.put_text(text))
            self._unsettled_now()[digest] = (content, readings, hold)
            counts["attachments_captured"] += 1
            counts["attachment_bytes"] += len(content)
            _count_text(entry["text_status"], counts)
        else:
            counts["attachments_mismatched"] += entry["content_status"] == MISMATCH_SIZE
            counts["attachments_deferred"] += entry["content_status"] == ATTACHMENT_DEFERRED
            return entry
        entry["l1_handle"] = mail_attachment_citation(message["citation"], entry["id"],
                                                      entry["content_sha256"])
        return entry

    def _carries_withheld_mail(self, content: bytes, read: Mapping[str, Any]
                               ) -> tuple[str | None, Any]:
        """(the content status an attachment is withheld under for the mail it carries
        (``integrations.carried_mail``, with the reader's people guard): excluded, or not
        cleared; None when it carries none or only cleared mail, the walk of what it
        carries: None when it is no container)."""
        from . import carried_mail
        walked = carried_mail.walk(content, str(read.get("name") or ""),
                                   read.get("content_type"))
        return self._carried_status(walked), walked

    def _carried_status(self, walked: Any) -> str | None:
        from . import carried_mail
        found = carried_mail.decided(walked, getattr(self.reader, "people", None))
        if found.state == carried_mail.CLEAR:
            return None
        return (ATTACHMENT_EXCLUDED if found.state == carried_mail.EXCLUDED
                else ATTACHMENT_CARRIED_UNDECIDED)

    def _carried_code(self) -> str:
        found = getattr(self, "_carried_code_value", None)
        if found is None:
            from . import carried_mail
            found = self._carried_code_value = carried_mail.code()
        return found

    def _reused_withholds(self, entry: Mapping[str, Any]) -> str | None:
        """:meth:`_carries_withheld_mail` of an attachment stored before, by its kept
        walk, else its stored bytes (walked once and kept); bytes the store no longer
        holds were no container (a container's original is never dropped) unless its
        name or type says it is a mail."""
        from . import carried_mail
        digest, meta = entry.get("content_sha256"), entry.get("metadata") or {}
        name, hint = str(meta.get("name") or ""), meta.get("content_type")
        if not isinstance(digest, str):
            return None
        code = self._carried_code()
        kept = self.store.carried_walk(digest, code)
        if kept is not None:
            return self._carried_status(kept[0])
        head = self.store.blob_head(digest)
        if head is None:
            return (ATTACHMENT_CARRIED_UNDECIDED if carried_mail.may_carry(b"", name, hint)
                    else None)
        if not carried_mail.may_carry(head, name, hint):
            return None
        try:
            content = self.store.blob(digest)
        except (OSError, CaptureError):
            return ATTACHMENT_CARRIED_UNDECIDED
        walked = carried_mail.walk(content, name, hint)
        status = self._carried_status(walked)
        if status is None:
            self.store.keep_carried([(digest, walked)], code)
        return status

    def _fetch_attachment(self, mailbox_id: str, message: Mapping[str, Any],
                          meta: Mapping[str, Any], counts: dict[str, int],
                          known: Sequence[Mapping[str, Any]] | None = None) -> dict[str, Any]:
        """One attachment entry, read and stored on this thread: bytes captured and
        pinned, or why not (``known``: the message's captured attachments, read here
        when not given)."""
        if known is None:
            known = self.store.captured_attachments(mailbox_id, message["id"])
        return self._commit_attachment(message, self._download(mailbox_id, message, meta,
                                                               known), counts)

    def _list_attachments(self, mailbox_id: str, message: Mapping[str, Any],
                          known: Sequence[Mapping[str, Any]], skip: Iterable[str] = ()
                          ) -> tuple[list[dict[str, Any]], str]:
        """Reader side: (each listed attachment ``_download``-ed, listing state:
        ``truncated`` when the listing stopped at a cap). ``skip``: attachment ids
        already stored for this version (not read again)."""
        listing = self.reader.list_attachments(self.actor, mailbox_id, message["id"],
                                               max_items=self.attachment_list_cap)
        status = ("complete" if listing["completeness"].get("complete", False)
                  else ATTACHMENTS_TRUNCATED)
        skipped = frozenset(skip)
        return [self._download(mailbox_id, message, meta, known)
                for meta in listing["items"] if meta["id"] not in skipped], status

    def _commit_attachments(self, message: Mapping[str, Any], entries: Sequence[dict[str, Any]],
                            status: str, counts: dict[str, int]
                            ) -> tuple[list[dict[str, Any]], str]:
        counts["attachment_lists_incomplete"] += status == ATTACHMENTS_TRUNCATED
        captured = []
        for entry in entries:
            entry = self._commit_attachment(message, entry, counts)
            if entry["content_status"] != "captured":
                counts["attachments_metadata_only"] += 1
            captured.append(entry)
        return captured, status

    def _attachments(self, mailbox_id: str, message: Mapping[str, Any],
                     counts: dict[str, int], *, skip: Iterable[str] = ()
                     ) -> tuple[list[dict[str, Any]], str]:
        """(attachment entries, listing state), read and stored on this thread:
        ``truncated`` when the listing stopped at a cap, so the version is retried later.
        ``skip``: attachment ids already stored for this version (not read again)."""
        known = self.store.captured_attachments(mailbox_id, message["id"])
        return self._commit_attachments(
            message, *self._list_attachments(mailbox_id, message, known, skip), counts)

    def _read_message(self, mailbox_id: str, folder_id: str, message_id: str
                      ) -> tuple[dict[str, Any] | None, str]:
        """(record with body, body status); (None, 'vanished') when it is gone."""
        try:
            full = self.reader.get_message(self.actor, mailbox_id, message_id,
                                           include_body=True, max_body_chars=MAX_BODY_CHARS,
                                           expected_folder_id=folder_id)
        except PeopleExcluded as exc:
            # the full read shows an excluded person (a Bcc the listing did not carry):
            # never stored, and every mailbox's copy is kept out (``remember_withheld``)
            return None, "excluded:" + (getattr(exc, "message_key", None) or "")
        except NotVisible:
            return None, "vanished"
        except SourceUnavailable as exc:
            detail = unavailable_detail(exc)
            if _transient(detail):
                raise
            return None, f"unavailable:{detail}"
        return full, "truncated" if full.get("body_truncated") else "captured"

    def _prefetch(self, mailbox_id: str, folder_id: str, item: Mapping[str, Any],
                  known: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        """Reader side of one listed message new to the store: its body, then its
        attachments (``known``: the captured attachments of this message)."""
        full, body_status = self._read_message(mailbox_id, folder_id, item["id"])
        if body_status == "vanished":
            return {"vanished": True}
        if body_status.startswith("excluded:"):
            return {"excluded": True, "message_key": body_status[len("excluded:"):] or None}
        if full is not None:
            full = {k: v for k, v in full.items() if k != BCC_UNREAD}
        elif item.get(BCC_UNREAD):
            # the listing never carried its Bcc and the full read failed: undecided, held
            # by id and read again (``_retry_undecided``), never stored from the listing
            return {"undecided": True, "mailbox_id": mailbox_id, "message_id": item["id"]}
        record = full if full is not None else {k: v for k, v in item.items()
                                                if k != BCC_UNREAD}
        fetched: dict[str, Any] = {"full": full, "record": record, "body_status": body_status}
        if record.get("has_attachments"):
            try:
                fetched["attachments"] = self._list_attachments(mailbox_id, record, known)
            except NotVisible:
                fetched["attachments_vanished"] = True
        return fetched

    def _commit_message(self, folder_id: str, fetched: Mapping[str, Any],
                        counts: dict[str, int]) -> None:
        # One message's rows, blobs and settled originals as one step of the one writer:
        # no other lane's settle runs between its bytes and the rows that need them.
        with self.store.lock:
            self._commit_message_locked(folder_id, fetched, counts)

    def _commit_message_locked(self, folder_id: str, fetched: Mapping[str, Any],
                               counts: dict[str, int]) -> None:
        if fetched.get("vanished"):
            counts["vanished"] += 1  # moved or deleted since the page; delta reports it
            return
        if fetched.get("excluded"):
            counts["people_dropped"] += 1   # never recorded, stored or indexed
            self.store.remember_withheld([fetched.get("message_key")])
            return
        if fetched.get("undecided"):
            counts["people_undecided"] += 1
            self.store.hold_undecided(fetched["mailbox_id"], folder_id,
                                      [fetched["message_id"]])
            return
        record = fetched["record"]
        if self.store.is_withheld(record.get("internet_message_id")):
            # another mailbox's copy showed an excluded person (only the sender's copy
            # carries Bcc): no copy is stored anywhere
            counts["people_dropped"] += 1
            return
        counts["bodies_unavailable" if fetched["full"] is None else "bodies_captured"] += 1
        if self._observed(self.store.observe(record["citation"], folder_id), counts):
            return
        if fetched.get("attachments_vanished"):
            counts["vanished"] += 1  # gone between the message and its attachments
            return
        attachments, listed = (self._commit_attachments(record, *fetched["attachments"], counts)
                               if "attachments" in fetched else ([], "complete"))
        superseded = self.store.add_version(record, folder_id=folder_id,
                                            body_status=fetched["body_status"],
                                            attachments=attachments, attachments_status=listed)
        counts["versions_new"] += 1
        counts["versions_superseded"] += superseded
        self._settle_new(counts)
        self._queue_ocr_of(record["citation"])

    def _settle_new(self, counts: dict[str, int]) -> None:
        """Settle the originals stored since the last call, their rows now written
        (``MailCaptureStore.settle_original``), then re-measure the OCR backlog."""
        unsettled = self._unsettled_now()
        self._lane.unsettled = {}
        for digest, (content, readings, hold) in unsettled.items():
            outcome = _settle(self.store, digest, content=content, readings=readings,
                              defer_ocr=self._defer_all or hold)
            counts["originals_dropped"] += outcome == "dropped"
            if outcome == "kept_pending":   # the backlog grew by these bytes
                self._pending_added += len(content)
        if unsettled:
            self._check_backlog()

    def _check_backlog(self, *, now: bool = False) -> None:
        """Whether the OCR backlog is at its bound: measured (``pending_ocr_bytes``) at
        most every :data:`BACKLOG_CHECK_SECONDS` unless ``now``, plus the originals kept
        for a reading since (it was measured after every stored message, under the store
        lock every lane waits on)."""
        if self.max_pending_ocr_bytes is None:
            return
        # The wall clock, not the budget's (injected) one: this is no budget.
        if now or time.monotonic() >= self._backlog_checked + BACKLOG_CHECK_SECONDS:
            self._backlog_checked = time.monotonic()
            self._pending_measured = self.store.pending_ocr_bytes()
            self._pending_added = 0
        self._backlog_full = (self._pending_measured + self._pending_added
                              >= self.max_pending_ocr_bytes)

    def _observed(self, outcome: str, counts: dict[str, int]) -> bool:
        if outcome == "new":
            return False
        counts["reappeared" if outcome == "reappeared" else "unchanged"] += 1
        return True

    def _capture_message(self, mailbox_id: str, folder_id: str, item: Mapping[str, Any],
                         counts: dict[str, int]) -> None:
        counts["messages_seen"] += 1
        if self._observed(self.store.observe(item["citation"], folder_id), counts):
            return
        known = self.store.captured_attachments(mailbox_id, item["id"])
        self._commit_message(folder_id, self._prefetch(mailbox_id, folder_id, item, known),
                             counts)

    def _capture_page(self, mailbox_id: str, folder_id: str, items: Sequence[Mapping[str, Any]],
                      counts: dict[str, int], *, may_cut: bool) -> bool:
        """Capture one page's messages in page order; False when the time budget cut it
        after a message (``may_cut``: the page has a stored cursor to resume from). With
        ``workers`` > 1 the messages new to the store are read ahead by the reader pool
        (at most two per worker in flight) and stored here in page order; a read that
        raises cancels the reads not started and waits for the running ones, so no
        request outlives the page."""
        if self.workers == 1:
            for n, item in enumerate(items):
                if n and may_cut and self._spent():
                    return False
                self._capture_message(mailbox_id, folder_id, item, counts)
                self._drain_ocr()
            return True
        pool = self._reader_pool()
        ahead: list[tuple[str, Future | None]] = []
        position = 0

        def submit(item: Mapping[str, Any]) -> tuple[str, Future | None]:
            outcome = self.store.observe(item["citation"], folder_id)
            if outcome != "new":
                return outcome, None
            known = self.store.captured_attachments(mailbox_id, item["id"])
            # The lane's context (its ``HOLD_SCOPE``) goes with each read.
            return outcome, pool.submit(contextvars.copy_context().run, self._prefetch,
                                        mailbox_id, folder_id, item, known)
        try:
            for n in range(len(items)):
                spent = self._spent()
                if n and may_cut and spent:
                    return False
                while position <= n or (position < len(items) and not spent
                                        and len(ahead) < 2 * self.workers):
                    ahead.append(submit(items[position]))
                    position += 1
                outcome, future = ahead.pop(0)
                counts["messages_seen"] += 1
                if future is None:
                    self._observed(outcome, counts)
                else:
                    self._commit_message(folder_id, future.result(), counts)
                self._drain_ocr()
            return True
        finally:
            running = [f for _o, f in ahead if f is not None and not f.cancel()]
            if running:
                wait_futures(running)

    # ---------------------------------------------------------------- OCR beside the capture

    def _queue_ocr_of(self, message_handle: str) -> None:
        """Queue the deferred OCR of a just-stored version's scanned attachments."""
        if self._ocr is None:
            return
        # ``+``: through the message's attachments (primary key), never the text-status
        # index (every attachment awaiting OCR in the store, ~12k on the live store).
        for row in self.store.db.execute(
                "SELECT l1_handle, content_sha256, metadata FROM attachments WHERE "
                "message_handle=? AND +text_status=? AND l1_handle IS NOT NULL",
                (message_handle, OCR_PENDING)).fetchall():
            self._ocr.submit(row["l1_handle"], row["content_sha256"],
                             json.loads(row["metadata"]))

    def _ocr_tail(self) -> None:
        """The OCR backlog read on after the last folder turn: until it is empty, the
        budget is spent or :data:`OCR_TAIL_SECONDS` passed."""
        if self._ocr is None:
            return
        end = time.monotonic() + OCR_TAIL_SECONDS
        while not self._budget_spent() and time.monotonic() < end:
            self._drain_ocr()
            if not self._ocr.busy():
                with self.store.lock:
                    self._ocr.refill(force=True)
                if not self._ocr.busy():
                    return
            self._ocr.wait(1.0)

    def _drain_ocr(self) -> None:
        if self._ocr is not None:
            with self.store.lock:
                if self._ocr.drain():
                    self._check_backlog()
                self._ocr.refill()

    def _repair_degraded(self, mailbox_id: str, folder_id: str,
                         counts: dict[str, int]) -> None:
        """Retry bodies and attachments a non-transient failure left out, for current
        versions of this folder (bounded per round). A read that now returns another
        changeKey is left to the next delta round, which reports the change.

        While the OCR backlog is at its bound an attachment an earlier capture deferred
        is not retried here: every round of a history backfill ends here, and the live
        store's 118k deferred PDFs made each round re-read the same 100 versions'
        attachments under the store lock (2026-11-03). That pile is read in parallel by
        ``deferred-attachments`` (:func:`deferred_attachments_pass`)."""
        self._check_backlog()
        retry_deferred = not self._backlog_full
        for row in self.store.degraded(mailbox_id, folder_id, REPAIRS_PER_ROUND,
                                       deferred=retry_deferred):
            if self._spent():
                break   # the rest is retried in a later round
            handle = row["l1_handle"]
            message = json.loads(row["record"])
            if row["body_status"].startswith("unavailable:"):
                full, status = self._read_message(mailbox_id, folder_id, row["message_id"])
                if full is None or full["citation"] != handle:
                    continue
                self.store.fill_body(handle, full, status)
                counts["bodies_recovered"] += 1
                message = full
            message = {**message, "citation": handle}
            if row["attachments_status"] == ATTACHMENTS_TRUNCATED:
                stored = [r["attachment_id"] for r in self.store.db.execute(
                    "SELECT attachment_id FROM attachments WHERE message_handle=?", (handle,))]
                try:
                    entries, listed = self._attachments(mailbox_id, message, counts,
                                                        skip=stored)
                except NotVisible:
                    continue
                attempts = row["attachment_list_attempts"] + 1
                if (listed == ATTACHMENTS_TRUNCATED and attempts >= CAPPED_AFTER_ATTEMPTS
                        and self.attachment_list_cap >= MAX_ATTACHMENTS_LISTED):
                    # Still cut at the hard cap: stop re-listing, stay incomplete.
                    listed = ATTACHMENTS_TRUNCATED_CAPPED
                    counts["attachment_lists_capped"] += 1
                self.store.add_attachments(handle, entries, listed)
                self._settle_new(counts)
                counts["attachment_lists_recovered"] += listed not in _TRUNCATED_STATES
            known = None
            for item in self.store.db.execute(
                    "SELECT * FROM attachments WHERE message_handle=? AND "
                    "(content_status IN ('unavailable', ?) OR content_status LIKE ?)",
                    (handle, ATTACHMENT_DEFERRED if retry_deferred else "unavailable",
                     _MISMATCH)).fetchall():
                meta = json.loads(item["metadata"])
                if known is None:
                    known = self.store.captured_attachments(mailbox_id, message["id"])
                try:
                    entry = self._fetch_attachment(mailbox_id, message, meta, counts, known)
                except NotVisible:
                    break
                if entry["content_status"] not in ("unavailable", ATTACHMENT_DEFERRED) \
                        and not entry["content_status"].startswith("mismatch:"):
                    self.store.fill_attachment(handle, entry)
                    counts["attachments_recovered"] += entry["content_status"] == "captured"
                self._settle_new(counts)

    def _reextract(self, mailbox_id: str, folder_id: str, counts: dict[str, int]) -> None:
        """Read the text of captured attachments of this folder never read, or whose
        scanned pages were never OCR-read (bounded per round; no source read). Only on
        a host with a local OCR engine (without one the bytes read as they did)."""
        from .document_understanding import local_ocr_available

        if not local_ocr_available():
            return
        if self._ocr is not None:   # read beside the capture, never on this thread
            for row in self.store.text_unread(mailbox_id, folder_id, REPAIRS_PER_ROUND):
                self._ocr.submit(row["l1_handle"], row["content_sha256"],
                                 json.loads(row["metadata"]))
            return
        for row in self.store.text_unread(mailbox_id, folder_id, REPAIRS_PER_ROUND):
            if self._spent():
                break   # the rest is read in a later round
            try:
                content = self.store.blob(row["content_sha256"])
            except (CaptureError, OSError):
                continue   # bytes missing or altered: left as they are, never re-read
            metadata = json.loads(row["metadata"])
            made = None
            if self.extract_workers:   # never a parse in this process (a gap may hang)
                status, text, made = self._read_again(content, metadata)
            else:
                status, text = capture_text(content, metadata)
            self.store.fill_text(row["l1_handle"], status, self.store.put_text(text))
            counts["texts_reextracted"] += 1
            _count_text(status, counts)
            counts["originals_dropped"] += _settle(self.store, row["content_sha256"],
                                                   content=content, readings=made) == "dropped"

    # ---------------------------------------------------------------- per folder

    def _window(self) -> str:
        return (self.store._clock() - timedelta(days=self.window_days)).astimezone(
            timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def capture_folder(self, mailbox_id: str, folder_key: str, *, turn: int | None = None
                       ) -> dict[str, Any]:
        """One folder's delta round (then, with ``history`` all, its older mail);
        ``cursor`` names what the next run resumes from (``next_url`` mid-round,
        ``delta_url`` after a round, ``None``: starts over). ``turn``: at most that many
        pages this call, then reason ``turn`` with the cursor stored (``run`` comes back)."""
        try:
            result = self._capture_folder(mailbox_id, folder_key, turn)
        except Exception as exc:   # noqa: BLE001 - typed below, never the message
            result = self._folder_failed(mailbox_id, folder_key, exc)
        state = self.store.folder_state(mailbox_id, folder_key) or {}
        result["cursor"] = ("next_url" if state.get("next_url")
                            else "delta_url" if state.get("delta_url") else None)
        return result

    def _folder_failed(self, mailbox_id: str, folder_key: str,
                       exc: Exception) -> dict[str, Any]:
        """A folder whose round raised something the round does not itself type (a
        store or parse error, a bad page): recorded ``incomplete`` with the typed reason
        ``folder_error:<cause>`` (:func:`folder_error_reason`: a fixed code or the
        exception class, never its message, which may carry mail content), the stored
        cursor kept so the next run resumes from it, and the run goes on to the next
        folder: one bad folder never stalls the stream."""
        reason = folder_error_reason(exc)
        try:
            self.store.save_folder(mailbox_id, folder_key, status="incomplete",
                                   reason=reason, last_run_at=self.store.now())
        except Exception:   # noqa: BLE001 - the store itself failing: reported, not raised
            pass
        return {"folder": folder_key if folder_key in grammar.WELL_KNOWN_MAIL_FOLDERS
                else "configured_id", "counts": _new_counts(), "round": None,
                "status": "incomplete", "complete": False, "reason": reason}

    def _hold_undecided(self, mailbox_id: str, folder_id: str, page: Mapping[str, Any],
                        counts: dict[str, int]) -> None:
        """A page's messages the people guard could not decide are held by id (re-read by
        ``_retry_undecided``); a message the page lists decided is no longer held."""
        self.store.remember_withheld(page.get("people_withheld_keys") or ())
        held = list(page.get("people_undecided") or ())
        counts["people_undecided"] += len(held)
        self.store.hold_undecided(mailbox_id, folder_id, held)
        self.store.clear_undecided(mailbox_id, [item["id"] for item in page["items"]])

    def _retry_undecided(self, mailbox_id: str, folder_id: str,
                         counts: dict[str, int]) -> None:
        """Re-read up to ``UNDECIDED_RETRIES`` held messages of this folder (one GET each,
        no folder re-read; the least recently tried first): decided and cleared, it is
        captured; excluded, or gone from this folder, it is dropped for good; still
        undecided, it stays held. A source failure ends the pass. Run whether or not the
        guard has a groups listing: a message held because its listing carried no Bcc and
        its full read failed is decided by the next full read that succeeds."""
        for message_id in self.store.undecided(mailbox_id, folder_id, UNDECIDED_RETRIES):
            try:
                record = self.reader.get_message(self.actor, mailbox_id, message_id,
                                                 expected_folder_id=folder_id)
            except ExclusionUnavailable:
                self.store.tried_undecided(mailbox_id, message_id)
                continue
            except PeopleExcluded as exc:
                counts["people_dropped"] += 1   # never recorded, stored or indexed
                self.store.remember_withheld([getattr(exc, "message_key", None)])
                self.store.clear_undecided(mailbox_id, [message_id])
                continue
            except NotVisible:
                # gone, or moved (the other folder's round lists it again)
                self.store.clear_undecided(mailbox_id, [message_id])
                continue
            except SourceUnavailable:
                return   # tried again by a later round
            self._capture_page(mailbox_id, folder_id, [record], counts, may_cut=False)
            self.store.clear_undecided(mailbox_id, [message_id])
            counts["people_recovered"] += 1

    def _capture_folder(self, mailbox_id: str, folder_key: str,
                        turn: int | None = None) -> dict[str, Any]:
        counts = _new_counts()
        store = self.store
        state = store.folder_state(mailbox_id, folder_key)
        restart = (state is None or state["status"] == "new"
                   or state["window_days"] != self.window_days
                   or not (state["next_url"] or state["delta_url"]))
        result = {"folder": folder_key if folder_key in grammar.WELL_KNOWN_MAIL_FOLDERS
                  else "configured_id", "counts": counts}
        if self._spent():
            # Deferred, nothing read: the stored cursors are kept and last_run_at is not
            # touched, so the next run schedules this folder before the ones that spent
            # this run's budget. A complete folder stays complete (its next run reads only
            # its delta) and a terminal reason stays; any other folder is cut.
            result.update(round=None, deferred=True)
            if state is not None and state["status"] == "complete":
                return {**result, "status": "complete", "complete": True, "reason": None}
            if state is not None and terminal_reason(state["reason"]):
                return {**result, "status": "incomplete", "complete": False,
                        "reason": state["reason"]}
            store.save_folder(mailbox_id, folder_key, status="incomplete", reason=TIME_BUDGET)
            return {**result, "status": "incomplete", "complete": False, "reason": TIME_BUDGET}

        def start_round() -> tuple[str | None, str, str]:
            folder_id = self.reader.resolve_folder(self.actor, mailbox_id, folder_key)
            since = self._window()
            store.save_folder(mailbox_id, folder_key, folder_id=folder_id,
                              window_days=self.window_days, received_since=since,
                              next_url=None, delta_url=None, round_kind="initial",
                              round_started_at=store.now(), status="in_progress", reason=None)
            return None, folder_id, "initial"

        try:
            if restart:
                cursor, folder_id, kind = start_round()
            else:
                folder_id = state["folder_id"]
                if state["next_url"]:
                    cursor, kind = state["next_url"], state["round_kind"] or "initial"
                else:
                    cursor, kind = state["delta_url"], "incremental"
                    store.save_folder(mailbox_id, folder_key, round_kind=kind,
                                      round_started_at=store.now(), status="in_progress",
                                      reason=None)
                result["resumed_from"] = "next_url" if state["next_url"] else "delta_url"
        except (NotVisible, SourceUnavailable) as exc:
            reason = _failure(exc) if isinstance(exc, SourceUnavailable) else hidden_reason(exc)
            store.save_folder(mailbox_id, folder_key, status="incomplete",
                              reason=reason, last_run_at=store.now())
            result["blocked"] = _blocked("folder", exc)
            return {**result, "status": "incomplete", "complete": False,
                    "reason": reason, "round": None}
        result["round"] = kind
        throttles = 0
        gone_restarts = 0
        pages_this_turn = 0
        unit = (mailbox_id, folder_key)
        while True:
            since = store.folder_state(mailbox_id, folder_key)["received_since"]
            try:
                for page in self.reader.message_delta(
                        self.actor, mailbox_id, folder_id, cursor=cursor,
                        received_since=since, page_size=self.page_size):
                    counts["pages"] += 1
                    pages_this_turn += 1
                    self._pages_read[unit] = self._pages_read.get(unit, 0) + 1
                    counts["provenance_dropped"] += page["provenance_dropped"]
                    # Sent by an excluded person: dropped by the reader before any
                    # body read, never stored or indexed; only the count is kept.
                    counts["people_dropped"] += page.get("people_dropped", 0)
                    self._hold_undecided(mailbox_id, folder_id, page, counts)
                    # Spent within a page (each message may read a body and attachments):
                    # cut there, the stored cursor still this page's, so the next run
                    # resumes from it (in progress, what this run stored of it counts
                    # unchanged). A round's first page has no stored cursor to resume
                    # from: it is read whole, so the cut keeps its next_url (decision
                    # 2026-10-19-sharepoint-listing-resume: a cut resumes).
                    if not self._capture_page(mailbox_id, folder_id, page["items"], counts,
                                              may_cut=cursor is not None):
                        store.save_folder(mailbox_id, folder_key, status="incomplete",
                                          reason=TIME_BUDGET, last_run_at=store.now())
                        return {**result, "status": "incomplete", "complete": False,
                                "reason": TIME_BUDGET}
                    for gone in page["removed"]:
                        counts["removed"] += store.remove(mailbox_id, gone["id"], folder_id,
                                                          gone["reason"])
                    store.clear_undecided(mailbox_id, [g["id"] for g in page["removed"]])
                    if page["delta_url"] is not None:
                        done = store.folder_state(mailbox_id, folder_key)
                        if done["round_kind"] == "initial":
                            # A full round lists everything in the window: what it did
                            # not list is gone (deleted/moved while a token was stale).
                            counts["absent_after_resync"] += store.reconcile_round(
                                mailbox_id, folder_id, done["round_started_at"],
                                done["received_since"])
                        if (mailbox_id, folder_id) not in self._repaired and (
                                not self.skip_coverage or fast_repair_due(store, mailbox_id, folder_id)):
                            recovered = sum(counts[k] for k in _RECOVERED)
                            self._repair_degraded(mailbox_id, folder_id, counts)
                            if sum(counts[k] for k in _RECOVERED) == recovered:
                                self._repaired.add((mailbox_id, folder_id))
                                if self.skip_coverage:
                                    mark_fast_repair(store, mailbox_id, folder_id)
                        if not self.skip_coverage and (mailbox_id, folder_id, "text") not in self._repaired:
                            self._repaired.add((mailbox_id, folder_id, "text"))
                            self._reextract(mailbox_id, folder_id, counts)
                        self._retry_undecided(mailbox_id, folder_id, counts)
                        if self.history == "all" and done["backfill_status"] != "complete":
                            # The round is current: its deltaLink is kept, then the mail
                            # older than its window is read, newest first (_backfill).
                            store.save_folder(mailbox_id, folder_key, next_url=None,
                                              delta_url=page["delta_url"],
                                              last_complete_at=store.now(),
                                              rounds_complete=done["rounds_complete"] + 1)
                            stopped = self._backfill(mailbox_id, folder_key, folder_id,
                                                     counts, result, pages_this_turn, turn)
                            if stopped is not None:
                                return stopped
                            done = store.folder_state(mailbox_id, folder_key)
                            done["rounds_complete"] -= 1   # counted above
                        if store.truncated_lists(mailbox_id, folder_id):
                            # The round reached its deltaLink, but a current version's
                            # attachment list was cut: not complete until a later run
                            # lists it whole (the deltaLink is kept for that run).
                            store.save_folder(mailbox_id, folder_key, next_url=None,
                                              delta_url=page["delta_url"], status="incomplete",
                                              reason="attachment_lists_truncated",
                                              last_run_at=store.now(),
                                              rounds_complete=done["rounds_complete"] + 1)
                            return {**result, "status": "incomplete", "complete": False,
                                    "reason": "attachment_lists_truncated"}
                        if store.has_deferred_attachments(mailbox_id, folder_id):
                            # PDFs not read while the OCR backlog was at its bound: read
                            # by a later round; the folder is not complete until then.
                            store.save_folder(mailbox_id, folder_key, next_url=None,
                                              delta_url=page["delta_url"], status="incomplete",
                                              reason="attachments_deferred",
                                              last_run_at=store.now(),
                                              rounds_complete=done["rounds_complete"] + 1)
                            return {**result, "status": "incomplete", "complete": False,
                                    "reason": "attachments_deferred"}
                        if store.mismatched(mailbox_id, folder_id):
                            # Bytes that failed verification are kept as metadata only and
                            # retried; the folder is not complete while one is current.
                            store.save_folder(mailbox_id, folder_key, next_url=None,
                                              delta_url=page["delta_url"], status="incomplete",
                                              reason="attachment_bytes_mismatch",
                                              last_run_at=store.now(),
                                              rounds_complete=done["rounds_complete"] + 1)
                            return {**result, "status": "incomplete", "complete": False,
                                    "reason": "attachment_bytes_mismatch"}
                        if store.has_undecided(mailbox_id, folder_id):
                            # Messages the people guard could not decide are held by id
                            # and re-read by a later round once it can: not complete
                            # until then (the deltaLink is kept).
                            store.save_folder(mailbox_id, folder_key, next_url=None,
                                              delta_url=page["delta_url"], status="incomplete",
                                              reason="people_undecided",
                                              last_run_at=store.now(),
                                              rounds_complete=done["rounds_complete"] + 1)
                            return {**result, "status": "incomplete", "complete": False,
                                    "reason": "people_undecided"}
                        store.save_folder(mailbox_id, folder_key, next_url=None,
                                          delta_url=page["delta_url"], status="complete",
                                          reason=None, last_complete_at=store.now(),
                                          last_run_at=store.now(),
                                          rounds_complete=done["rounds_complete"] + 1)
                        return {**result, "status": "complete", "complete": True,
                                "reason": None}
                    cursor = page["next_url"]
                    store.save_folder(mailbox_id, folder_key, next_url=cursor)
                    if self.page_budget is not None and \
                            self._pages_read[unit] >= self.page_budget:
                        store.save_folder(mailbox_id, folder_key, status="incomplete",
                                          reason="page_budget", last_run_at=store.now())
                        return {**result, "status": "incomplete", "complete": False,
                                "reason": "page_budget"}
                    if self._spent():
                        store.save_folder(mailbox_id, folder_key, status="incomplete",
                                          reason=TIME_BUDGET, last_run_at=store.now())
                        return {**result, "status": "incomplete", "complete": False,
                                "reason": TIME_BUDGET}
                    if turn is not None and pages_this_turn >= turn:
                        # This folder's turn is over: the run reads the other folders'
                        # pages, then comes back to this cursor (run()).
                        store.save_folder(mailbox_id, folder_key, status="incomplete",
                                          reason=TURN, last_run_at=store.now())
                        return {**result, "status": "incomplete", "complete": False,
                                "reason": TURN}
                raise SourceUnavailable("graph listing invalid: delta stream ended "
                                        "without a deltaLink")
            except CaptureError as exc:
                if exc.code != "store_full":
                    raise
                reason = "store_full"
            except NotVisible as exc:
                reason = hidden_reason(exc)
            except SourceUnavailable as exc:
                detail = unavailable_detail(exc) or "unclassified"
                if _transient(detail) and throttles < len(self.throttle_waits):
                    self._sleep(self.throttle_waits[throttles])
                    throttles += 1
                    counts["throttle_waits"] += 1
                    cursor = (store.folder_state(mailbox_id, folder_key)["next_url"]
                              or cursor)
                    continue
                restarted = False
                if detail == "http_410" and gone_restarts == 0:
                    # Expired delta/skip token (syncStateNotFound): a fresh round. The
                    # restart is a source read too: its refusal ends the folder typed
                    # (below), it does not escape the round.
                    gone_restarts += 1
                    counts["round_restarts"] += 1
                    try:
                        cursor, folder_id, kind = start_round()
                        restarted = True
                    except (NotVisible, SourceUnavailable) as again:
                        exc = again
                        detail = (unavailable_detail(again) or "unclassified"
                                  if isinstance(again, SourceUnavailable)
                                  else hidden_reason(again))
                if restarted:
                    result["round"] = kind
                    continue
                if not isinstance(exc, SourceUnavailable):
                    reason = hidden_reason(exc)
                else:
                    if is_nextlink_refusal(exc):
                        # A refused continuation is never followed or resumed: drop both
                        # cursors, so the next run starts the folder on a fresh round.
                        store.save_folder(mailbox_id, folder_key, next_url=None,
                                          delta_url=None)
                    reason = "throttled" if _transient(detail) else _failure(exc)
                    result["blocked"] = _blocked("folder", exc)
                    self._source_failed(mailbox_id, exc)
            store.save_folder(mailbox_id, folder_key, status="incomplete", reason=reason,
                              last_run_at=store.now())
            return {**result, "status": "incomplete", "complete": False, "reason": reason}

    def _backfill(self, mailbox_id: str, folder_key: str, folder_id: str,
                  counts: dict[str, int], result: Mapping[str, Any], pages_used: int,
                  turn: int | None) -> dict[str, Any] | None:
        """Read a folder's mail older than its round's window (``history`` all), newest
        first, from its stored listing cursor (``GraphMailReader.message_pages``; the
        ``before`` bound fixed when it started, so the stored cursor stays valid). None
        once it reached its end (``backfill_status`` complete: the folder may complete);
        otherwise the folder's incomplete result: its turn or the page budget is spent
        (``turn``, ``page_budget``), the time budget (``time_budget``), or a typed
        failure (the cursor kept; a refused one dropped so the history starts over). The
        older mail has no delta: a later change to it is not followed."""
        store = self.store
        state = store.folder_state(mailbox_id, folder_key)
        before = state["backfill_before"] or state["received_since"]
        if before is None:
            store.save_folder(mailbox_id, folder_key, backfill_status="complete")
            return None
        store.save_folder(mailbox_id, folder_key, backfill_before=before)
        cursor = state["backfill_next_url"]
        unit = (mailbox_id, folder_key)

        def stop(reason: str) -> dict[str, Any]:
            store.save_folder(mailbox_id, folder_key, status="incomplete", reason=reason,
                              last_run_at=store.now())
            return {**result, "status": "incomplete", "complete": False, "reason": reason}

        def exhausted() -> str | None:
            if self._spent():
                return TIME_BUDGET
            if self.page_budget is not None and \
                    self._pages_read.get(unit, 0) >= self.page_budget:
                return "page_budget"
            # A turn spent by the round's own delta page still reads one history page:
            # else a folder whose turn is one page re-reads its delta every turn and its
            # history never moves (pages_per_turn 1).
            if turn is not None and pages_used >= turn and counts["backfill_pages"] > read:
                return TURN
            return None
        read = counts["backfill_pages"]
        if exhausted() is not None:
            return stop(exhausted())
        try:
            for page in self.reader.message_pages(self.actor, mailbox_id, folder_id,
                                                  before=before, cursor=cursor,
                                                  page_size=min(self.page_size, 100)):
                counts["pages"] += 1
                counts["backfill_pages"] += 1
                pages_used += 1
                self._pages_read[unit] = self._pages_read.get(unit, 0) + 1
                counts["provenance_dropped"] += page["provenance_dropped"]
                counts["people_dropped"] += page.get("people_dropped", 0)
                self._hold_undecided(mailbox_id, folder_id, page, counts)
                if not self._capture_page(mailbox_id, folder_id, page["items"], counts,
                                          may_cut=cursor is not None):
                    return stop(TIME_BUDGET)
                cursor = page["next_url"]
                if cursor is None:
                    store.save_folder(mailbox_id, folder_key, backfill_next_url=None,
                                      backfill_status="complete")
                    return None
                store.save_folder(mailbox_id, folder_key, backfill_next_url=cursor)
                if exhausted() is not None:
                    return stop(exhausted())
        except CaptureError as exc:
            if exc.code != "store_full":
                raise
            return stop("store_full")
        except NotVisible as exc:
            return stop(hidden_reason(exc))
        except SourceUnavailable as exc:
            detail = unavailable_detail(exc) or "unclassified"
            self._source_failed(mailbox_id, exc)
            if is_nextlink_refusal(exc) or (cursor is not None and detail == "http_410"):
                # a refused or expired (CAPTURE-007) continuation is dropped: the next
                # run lists the history again from its start, under the same bound
                store.save_folder(mailbox_id, folder_key, backfill_next_url=None)
            return stop("throttled" if _transient(detail) else _failure(exc))
        raise SourceUnavailable("graph listing invalid: history listing ended without an end")

    # ---------------------------------------------------------------- Graph's own counts

    def _coverage(self, mailbox_ids: Sequence[str]) -> dict[str, Any]:
        """After a run's rounds (AUD-09): compare each listed folder of these mailboxes
        (the run's opened ones only: an excluded or withheld mailbox is never among them)
        with Graph's ``totalItemCount`` (:meth:`_count_coverage`), then re-list the short
        ones whole (:meth:`_relist_short`). Never touches a folder's delta or history
        cursors, its status or its rounds. Counts only. A failure here is recorded on
        the summary and never fails the run."""
        summary: dict[str, Any] = {"folders_counted": 0, "rows_read": 0,
                                   "relisted_folders": 0, "relist_pages": 0,
                                   "relists_finished": 0, "recovered": 0}
        try:
            self._count_coverage(mailbox_ids, summary)
            if not self._source_down:
                self._relist_short(mailbox_ids, summary)
            summary.update(self.store.coverage_of(mailbox_ids))
        except Exception as exc:   # noqa: BLE001 - typed, never the message
            summary["error"] = folder_error_reason(exc)
        return summary

    @staticmethod
    def _short_bound(total: int) -> int:
        """The shortfall that makes a folder short: COVERAGE_SHORT_SHARE of Graph's
        count, at least COVERAGE_SHORT_MIN messages."""
        return max(COVERAGE_SHORT_MIN, -(-total * int(COVERAGE_SHORT_SHARE * 10_000) // 10_000))

    def _not_judged(self, state: Mapping[str, Any] | None) -> tuple[str, str] | None:
        """(status, reason) of a folder whose count is not compared yet: its capture is
        still reading it (``in_progress``) or holds only part of it by design or by a
        refusal (``not_judged``). None: its capture is done; compare it."""
        if state is None:
            return "in_progress", "not_started"
        if state["status"] != "complete" and terminal_reason(state["reason"]):
            return "not_judged", str(state["reason"])
        if state["next_url"] or not state["delta_url"]:
            return "in_progress", "round_in_progress"
        if self.history != "all":
            return "not_judged", "window_only"   # its older mail is out of scope
        if state["backfill_status"] != "complete":
            return "in_progress", "history_in_progress"
        return None

    def _count_coverage(self, mailbox_ids: Sequence[str], summary: dict[str, Any]) -> None:
        """Compare every folder due (its listing newer than its last comparison; never
        compared first, then the one compared longest ago), counting at most
        COVERAGE_COUNT_ROWS version rows (the first folder due always). A folder being
        re-listed is compared when its re-list ends."""
        store = self.store
        due = []
        for box in mailbox_ids:
            for row in store.coverage_rows(box):
                cov = row["coverage"]
                if cov is not None and (cov["status"] == "relisting" or (
                        cov["checked_at"] or "") >= (row["listed_at"] or "")):
                    continue
                due.append((box, row))
        due.sort(key=lambda e: (e[1]["coverage"] is not None,
                                (e[1]["coverage"] or {}).get("checked_at") or ""))
        for box, row in due:
            fid, total, cov = row["folder_id"], row["total"], row["coverage"]
            fields: dict[str, Any] = {"total": total, "listed_at": row["listed_at"]}
            if total == 0 and row["state"] is None:
                # empty and never read (a folder holding nothing is never a unit)
                store.save_coverage(box, fid, **fields, captured=0, short=0,
                                    checked_at=store.now(), status="whole", reason=None,
                                    short_since=None)
                continue
            judged = (("not_judged", "graph_count_absent") if total is None
                      else self._not_judged(row["state"]))
            if judged is not None:
                store.save_coverage(box, fid, **fields, captured=None, short=None,
                                    checked_at=store.now(), status=judged[0],
                                    reason=judged[1], short_since=None)
                continue
            cost = store.folder_versions(box, fid)
            if summary["folders_counted"] and summary["rows_read"] + cost > COVERAGE_COUNT_ROWS:
                continue   # a smaller folder may still fit; this one is due next run
            captured = store.folder_captured(box, fid)
            summary["folders_counted"] += 1
            summary["rows_read"] += cost
            short = max(0, total - captured)
            bound = self._short_bound(total)
            fields.update(captured=captured, short=short, checked_at=store.now())
            if short < bound:
                store.save_coverage(box, fid, **fields, status="whole", short_since=None,
                                    reason=None if cov is None or cov["status"] != "whole"
                                    else cov["reason"])
                continue
            detail = json.loads(cov["detail"]) if cov is not None and cov["detail"] else {}
            settled = (cov is not None and cov["status"] in ("explained", "unexplained")
                       and cov["last_relist_at"] is not None
                       and short < int(detail.get("short_after_relist", 0)) + bound
                       and cov["last_relist_at"] >= _stamp(
                           store._clock() - timedelta(seconds=RELIST_AGAIN_SECONDS)))
            if settled:   # the gap its last re-list explained has not grown: kept
                store.save_coverage(box, fid, **fields)
            else:
                since = (cov["short_since"] if cov is not None and cov["short_since"]
                         and cov["status"] == "short" else store.now())
                store.save_coverage(box, fid, **fields, status="short",
                                    reason="awaiting_relist", short_since=since)

    def _relist_short(self, mailbox_ids: Sequence[str], summary: dict[str, Any]) -> None:
        """Re-list short folders whole, newest first, through the one GET-only reader
        (``message_pages`` with ``before`` the re-list's start: every message Graph lists
        in the folder, no window, no delta), capturing what the store lacks as any round
        does. The folders take turns (:meth:`_relist_order`): the one attempted longest
        ago first, never attempted before any, then the largest shortfall. Bounded by
        RELIST_SECONDS (its own deadline, whatever the run's budget left) and
        RELIST_PAGES, and each folder by RELIST_FOLDER_SECONDS and RELIST_FOLDER_PAGES;
        a cut re-list resumes from its own cursor. A folder that fails or stalls is
        recorded (``reason``) and the next folder takes its turn: one folder never holds
        up the others."""
        store = self.store
        queue = []
        for box in mailbox_ids:
            for row in store.coverage_rows(box):
                cov = row["coverage"]
                if cov is not None and cov["status"] in ("relisting", "short"):
                    queue.append((self._relist_order(cov), box, row))
        if not queue:
            return
        queue.sort(key=lambda e: e[0])
        kept = self._deadline
        phase_end = self._monotonic() + RELIST_SECONDS
        if kept is not None:
            phase_end = min(phase_end, kept)
        try:
            for _order, box, row in queue:
                left = min(RELIST_PAGES - summary["relist_pages"], RELIST_FOLDER_PAGES)
                self._deadline = phase_end
                if left <= 0 or self._spent():
                    return
                self._deadline = min(phase_end, self._monotonic() + RELIST_FOLDER_SECONDS)
                summary["relisted_folders"] += 1
                self._relist_attempted(box, row)
                token = HOLD_SCOPE.set(box)   # a Retry-After holds this mailbox
                try:
                    pages, outcome = self._relist(box, row, left)
                except Exception as exc:   # noqa: BLE001 - recorded; the next folder goes on
                    pages, outcome = 0, "failed"
                    summary["relist_failed"] = summary.get("relist_failed", 0) + 1
                    store.save_coverage(box, row["folder_id"],
                                        reason=folder_error_reason(exc))
                finally:
                    HOLD_SCOPE.reset(token)
                summary["relist_pages"] += pages
                if isinstance(outcome, int):
                    summary["relists_finished"] += 1
                    summary["recovered"] += outcome
                elif outcome == "stalled":
                    summary["relist_stalled"] = summary.get("relist_stalled", 0) + 1
                elif outcome == "stop":
                    return
        finally:
            self._deadline = kept

    @staticmethod
    def _relist_order(cov: Mapping[str, Any]) -> tuple[str, int]:
        """A short folder's place in the re-list's turns: when its re-list was last
        attempted (``attempted_at`` in ``relist_counts``; a re-list from before the
        stamp: when it started; never: first), then its shortfall, largest first."""
        try:
            counts = json.loads(cov["relist_counts"] or "{}")
        except ValueError:
            counts = {}
        attempted = counts.get("attempted_at") if isinstance(counts, dict) else None
        if not isinstance(attempted, str):
            attempted = (cov["relist_started_at"] or ""
                         if cov["status"] == "relisting" else "")
        return attempted, -(cov["short"] or 0)

    def _relist_attempted(self, box: str, row: dict[str, Any]) -> None:
        """Stamp a folder's re-list attempt before it reads (its turn goes behind the
        others' even when this attempt never returns); ``row`` carries the stamp on."""
        cov = dict(row["coverage"])
        try:
            counts = json.loads(cov["relist_counts"] or "{}")
        except ValueError:
            counts = {}
        if not isinstance(counts, dict):
            counts = {}
        counts["attempted_at"] = self.store.now()
        cov["relist_counts"] = json.dumps(counts, sort_keys=True)
        self.store.save_coverage(box, row["folder_id"], relist_counts=cov["relist_counts"])
        row["coverage"] = cov

    def _relist(self, box: str, row: Mapping[str, Any], limit: int) -> tuple[int, Any]:
        """One folder's re-list for at most ``limit`` pages: (pages read, the messages
        it recovered once it reached the end, else ``cut``, ``stalled`` (cut before it
        saved a page: recorded), ``failed`` or ``stop``: the phase ends). What each page held is tallied as the page is stored (listed,
        dropped for an excluded person or provenance, undecided, gone since listed), so
        a resumed re-list never counts a page twice."""
        store = self.store
        fid, cov = row["folder_id"], row["coverage"]
        if cov["status"] == "relisting":
            cursor, before = cov["relist_next_url"], cov["relist_before"]
            tally = json.loads(cov["relist_counts"] or "{}")
        else:
            cursor = None
            before = store._clock().astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            tally = {"total": cov["total"], "captured_before": cov["captured"] or 0}
            attempted = self._relist_order(cov)[0]
            if attempted:
                tally["attempted_at"] = attempted
            store.save_coverage(box, fid, status="relisting", reason=None,
                                relist_next_url=None, relist_before=before,
                                relist_started_at=store.now(),
                                relist_counts=json.dumps(tally, sort_keys=True))
        for key in ("listed", "people_excluded", "provenance_dropped", "people_undecided",
                    "gone_since_listed"):
            tally.setdefault(key, 0)
        counts = _new_counts()
        pages = 0
        try:
            for page in self.reader.message_pages(self.actor, box, fid, before=before,
                                                  cursor=cursor,
                                                  page_size=min(self.page_size, 100)):
                pages += 1
                self._source_answered()
                held = (counts["people_dropped"], counts["people_undecided"], counts["vanished"])
                counts["people_dropped"] += page.get("people_dropped", 0)
                self._hold_undecided(box, fid, page, counts)
                if not self._capture_page(box, fid, page["items"], counts,
                                          may_cut=cursor is not None):
                    # this page is listed again from its cursor; a turn that saved no
                    # page is recorded (its turn already went behind the others')
                    if pages == 1:
                        store.save_coverage(box, fid, reason="relist_stalled")
                        return pages, "stalled"
                    return pages, "cut"
                tally["listed"] += (len(page["items"]) + page["provenance_dropped"]
                                    + page.get("people_dropped", 0)
                                    + len(page.get("people_undecided") or ()))
                tally["provenance_dropped"] += page["provenance_dropped"]
                tally["people_excluded"] += counts["people_dropped"] - held[0]
                tally["people_undecided"] += counts["people_undecided"] - held[1]
                tally["gone_since_listed"] += counts["vanished"] - held[2]
                cursor = page["next_url"]
                if cursor is None:
                    return pages, self._relist_done(box, fid, tally)
                store.save_coverage(box, fid, relist_next_url=cursor, reason=None,
                                    relist_counts=json.dumps(tally, sort_keys=True))
                if pages >= limit or self._spent():
                    return pages, "cut"
        except CaptureError as exc:
            if exc.code != "store_full":
                raise
            return pages, "stop"
        except NotVisible as exc:
            store.save_coverage(box, fid, status="not_judged", reason=hidden_reason(exc),
                                relist_next_url=None, relist_counts=None, short_since=None)
            return pages, "failed"
        except SourceUnavailable as exc:
            detail = unavailable_detail(exc) or "unclassified"
            self._source_failed(box, exc)
            if is_nextlink_refusal(exc) or detail == "http_410":
                # a refused or expired cursor is dropped: the re-list starts over
                store.save_coverage(box, fid, status="short", reason="relist_restarted",
                                    relist_next_url=None, relist_counts=json.dumps(
                                        {"attempted_at": tally.get("attempted_at")}))
            return pages, "stop" if _transient(detail) else "failed"
        raise SourceUnavailable("graph listing invalid: re-list ended without an end")

    def _relist_done(self, box: str, fid: str, tally: Mapping[str, Any]) -> int:
        """A re-list reached the end: the folder counted again and its gap recorded with
        what explains it (``detail``): messages the re-list stored (``recovered``), an
        excluded person's mail (never stored), mail dropped on provenance, mail the people
        guard could not decide yet, mail gone between the page and its read, and items
        Graph counts but its message listing never returns (``not_listed_by_graph``:
        non-mail items, items with no received time, items gone since the count). Status
        ``whole`` once under the bound, ``explained`` when those causes cover the gap,
        else ``unexplained``. The messages recovered."""
        store = self.store
        total = int(tally.get("total") or 0)
        captured = store.folder_captured(box, fid)
        short = max(0, total - captured)
        recovered = max(0, captured - int(tally.get("captured_before") or 0))
        causes = {"people_excluded": tally["people_excluded"],
                  "provenance_dropped": tally["provenance_dropped"],
                  "people_undecided": tally["people_undecided"],
                  "gone_since_listed": tally["gone_since_listed"],
                  "not_listed_by_graph": max(0, total - tally["listed"])}
        unexplained = max(0, short - sum(causes.values()))
        bound = self._short_bound(total)
        if short < bound:
            status, reason = "whole", "recovered" if recovered else None
        elif unexplained >= bound:
            status, reason = "unexplained", "unexplained"
        else:
            status = "explained"
            reason = max((k for k in causes if causes[k]), key=lambda k: causes[k])
        detail = {"listed": tally["listed"], "recovered": recovered, **causes,
                  "unexplained": unexplained, "short_after_relist": short}
        now = store.now()
        store.save_coverage(box, fid, captured=captured, short=short, checked_at=now,
                            status=status, reason=reason,
                            detail=json.dumps(detail, sort_keys=True),
                            relist_next_url=None, relist_counts=None, last_relist_at=now,
                            short_since=None)
        return recovered

    # ---------------------------------------------------------------- per run

    def _turns(self, ordered: Sequence[tuple[str, str]]) -> dict[tuple[str, str], Any]:
        """Capture ``ordered`` folders in turns: each reads at most ``pages_per_turn``
        pages, then the next folder takes its turn; the folders with more to read come
        back until none has or the time budget is spent (a folder cut by it then ends
        ``time_budget``). One result per folder: its last turn's, with the counts of
        every turn. Without ``pages_per_turn``, one call each.

        Order: by band (:class:`MailPriority`, when the run has one; a folder's band is
        taken again after each turn, so its older history waits for the next band),
        then by mailbox rank, then in turn: a folder that comes back goes after the
        others of its band and mailbox. ``lanes`` threads take turns at once, each on a
        different mailbox (never two lanes on one mailbox, so a mailbox never has more
        than ``workers`` reads in flight), every store call through the one store lock;
        with one lane the turns run on this thread."""
        done: dict[tuple[str, str], Any] = {}
        sequence = itertools.count()
        queue: list[tuple[int, int, int, tuple[str, str]]] = []
        busy: set[str] = set()
        ready = threading.Condition()

        def key(unit: tuple[str, str]) -> tuple[int, int]:
            if self._priority is None:
                return 0, 0
            with self.store.lock:
                return self._priority.key(unit)

        for unit in ordered:
            queue.append((*key(unit), next(sequence), unit))
        queue.sort()

        def take() -> tuple[str, str] | None:
            with ready:
                while True:
                    for index, entry in enumerate(queue):
                        if entry[3][0] not in busy:
                            del queue[index]
                            busy.add(entry[3][0])
                            return entry[3]
                    if not busy:
                        return None
                    ready.wait()

        def lane() -> None:
            while (unit := take()) is not None:
                again = False
                try:
                    token = HOLD_SCOPE.set(unit[0])   # a Retry-After holds this mailbox
                    try:
                        result = self.capture_folder(*unit, turn=self.pages_per_turn)
                    finally:
                        HOLD_SCOPE.reset(token)
                    before = done.get(unit)
                    if before is not None:
                        for name, value in before["counts"].items():
                            result["counts"][name] += value
                        result.pop("deferred", None)   # it was read in an earlier turn
                        # How the run started it (its first turn), never how a turn resumed.
                        result["resumed_from"] = before.get("resumed_from")
                        if before.get("round") is not None:
                            result["round"] = before["round"]
                    done[unit] = result
                    if result.get("complete") or result.get("reason") == TURN:
                        self._source_answered()   # the source read for this folder
                    if result.get("reason") == TURN:
                        if self._spent():
                            self.store.save_folder(*unit, status="incomplete",
                                                   reason=TIME_BUDGET,
                                                   last_run_at=self.store.now())
                            result["reason"] = TIME_BUDGET
                        else:
                            again = True
                    entry = (*key(unit), next(sequence), unit) if again else None
                finally:
                    with ready:
                        busy.discard(unit[0])
                        if again:
                            insort(queue, entry)
                        ready.notify_all()

        if self.lanes == 1:
            lane()
            return done
        with ThreadPoolExecutor(self.lanes, thread_name_prefix="mail-lane") as lanes:
            for future in [lanes.submit(contextvars.copy_context().run, lane)
                           for _ in range(self.lanes)]:
                future.result()
        return done

    def _every_folder(self, mailbox_id: str) -> tuple[tuple[str, ...], bool]:
        """(the folder keys of every folder of a mailbox, the listing whole): the stored
        listing while younger than FOLDER_RELIST_SECONDS, else a new one
        (``GraphMailReader.list_folders``). A folder already captured under a well-known
        name keeps that key. An empty folder that holds no captured current message is
        left out until a listing counts mail in it. A listing that fails keeps the stored
        one (else inbox and sent items) and the mailbox is not complete. A stored listing
        that was partial is listed again at once and, until a whole one is, the mailbox
        stays not complete."""
        stored, listed_at = self.store.folder_listing(mailbox_id)
        whole = self.store.folder_listing_whole(mailbox_id)
        fresh = whole and listed_at is not None and (
            self.store._clock() - datetime.fromisoformat(listed_at.replace("Z", "+00:00"))
        ).total_seconds() < FOLDER_RELIST_SECONDS
        if not fresh and self._spent():
            # Budget spent or source down: no request; the stored listing stands and the
            # mailbox is not complete (listed again by the next run).
            whole = False
        elif not fresh:
            try:
                listing = self.reader.list_folders(self.actor, mailbox_id)
                whole = listing["complete"]
                stored = [{"folder_id": f["id"], "total": f["total"]}
                          for f in listing["folders"]]
                if stored or whole:
                    self.store.save_folder_listing(
                        mailbox_id, [{"id": f["folder_id"], "total": f["total"]}
                                     for f in stored], complete=whole)
                if whole and stored:
                    # A folder the whole listing no longer names was deleted: retired
                    # (its current messages removed), never read again. A listing of
                    # no folder at all retires nothing (fail closed).
                    self.store.retire_unlisted_folders(
                        mailbox_id, [f["folder_id"] for f in stored])
            except MailboxAbsent:
                raise   # no Exchange Online mailbox: the run records it, nothing to read
            except NotVisible:
                whole = False
            except SourceUnavailable as exc:
                whole = False
                self._source_failed(mailbox_id, exc)
            else:
                self._source_answered()
        if not stored:
            return ("inbox", "sentitems"), False
        named = {row["folder_id"]: row["folder_key"] for row in self.store.db.execute(
            "SELECT folder_key, folder_id FROM folders WHERE mailbox_id=? AND folder_id "
            "IS NOT NULL", (mailbox_id,)) if row["folder_key"] in grammar.WELL_KNOWN_MAIL_FOLDERS}
        keys = [named.get(f["folder_id"], f["folder_id"]) for f in stored
                if f["total"] != 0 or self.store.folder_holds_current(mailbox_id, f["folder_id"])
                or self.store.folder_state(mailbox_id, named.get(f["folder_id"],
                                                                 f["folder_id"])) is not None]
        # A mailbox with no mail in any folder: its inbox still stands for it.
        return tuple(dict.fromkeys(keys)) or ("inbox",), whole

    def _close_pools(self) -> dict[str, int]:
        """Stop the reader pool and the OCR queue (its readings not started stay pending
        for the next run); the OCR counts."""
        with self._pools_lock:
            pools, self._pools = list(self._pools.values()), {}
        for pool in pools:
            pool.shutdown(wait=True)
        with self._extractor_lock:
            extractor, self._extractor = self._extractor, None
        ocr, self._ocr = self._ocr, None
        counts = ocr.close() if ocr is not None else {}
        if extractor is not None:
            extractor.close()
        return counts

    def _people_blocked(self, scope: CaptureScope,
                        exc: BaseException | None = None) -> dict[str, Any]:
        """The run the people guard refused: nothing opened, listed or read; a typed
        block (codes only) that the live check reports as blocked, never a pass. When
        the guard's directory listing itself failed upstream (a refused token, a 403),
        each named mailbox carries that failure instead, under the same rule as a
        mailbox lookup that failed so: the cause is the source's, not the guard's."""
        cause = exc.__cause__ if exc is not None else None
        if isinstance(cause, SourceUnavailable):
            entries = [{"index": index, "folders": [], "status": _failure(cause),
                        "complete": False, "blocked": _blocked("mailbox", cause)}
                       for index in range(len(scope.mailboxes))]
            return {"mailboxes": entries, "directory": None, "mailboxes_listed": 0,
                    "mailboxes_excluded": 0, "people_excluded": 0, "people_blocked": None,
                    "purged": dict.fromkeys(PURGE_COUNTS, 0), "complete": False, "complete_bound": 0,
                    "bound_total": sum(len(f) for _a, f in scope.mailboxes),
                    "incomplete_reasons": [_failure(cause)]}
        people = getattr(self.reader, "people", None)
        part = (people.block_part("mail.people_exclusion") if people is not None
                else PeopleExclusion(unavailable="excluded_people_oids_absent")
                .block_part("mail.people_exclusion"))
        bound_total = sum(len(folders) for _address, folders in scope.mailboxes)
        return {"mailboxes": [], "directory": None, "mailboxes_listed": 0,
                "mailboxes_excluded": 0, "people_excluded": 0, "people_blocked": part,
                "purged": dict.fromkeys(PURGE_COUNTS, 0), "complete": False, "complete_bound": 0, "bound_total": bound_total,
                "incomplete_reasons": [f"people_exclusion:{part['error_code']}"]}

    def run(self, scope: CaptureScope, *,
            directory: Callable[[], tuple[list[str], str, int]] | None = None
            ) -> dict[str, Any]:
        """One capture run over the scope; per-mailbox and per-folder outcomes. With
        ``all_mailboxes`` the run is complete only when the directory listing was.
        ``directory`` lists the tenant's mailboxes (``directory_mailboxes(api,
        scope.directory_allows)``: the listed ids, the listing status and how many
        listed mailboxes the exclusion list dropped); each is checked against the
        exclusion list again once opened, on every identity the directory resolved."""
        self.window_days = scope.window_days
        self.history = scope.history
        self._pages_read = {}
        with self._outage_lock:
            self._outage.clear()
            self._source_down = False
        named = len(scope.mailboxes)
        # The people guard first: without its ID list (or the directory listing that
        # finds the excluded people's addresses) no mailbox is opened, listed or read.
        try:
            # a new run reads the groups listing again (once; reused by every mailbox open)
            people = getattr(self.reader, "people", None)
            forget = getattr(people, "forget_groups", None)
            if callable(forget):
                forget()
                # domains a list was addressed in by an earlier run: withheld in this run
                # too should its listing fail
                people.remember_group_domains(self.store.group_domains())
            prepare = getattr(self.reader, "prepare_people", None)
            if prepare is not None:
                with people_prep_cache_context(
                    self.reader, getattr(self.store, "root", None),
                    ttl_seconds=self.people_prep_cache_ttl,
                    environ=self._people_prep_environ,
                ):
                    prepare()
        except ExclusionUnavailable as exc:
            return self._people_blocked(scope, exc)
        # A later exclusion: what the store holds of it is purged before anything is read;
        # reads hid it already.
        purged = dict.fromkeys(PURGE_COUNTS, 0)
        self.store.purge_undecided = 0
        people = getattr(self.reader, "people", None)
        if _usable(people):
            if self.store.people is None:
                self.store.people = people
            purged = self.store.purge_withheld(people)
            # The listing the guard was just bound with, for offline readers.
            self.store.record_tenant_listing(people)
        targets: list[tuple[str, tuple[str, ...]]] = list(scope.mailboxes)
        directory_status = None
        excluded = 0
        shared = 0
        if scope.all_mailboxes:
            self.mailbox_kinds.clear()
            listed, directory_status, excluded = (directory() if directory
                                                  else ([], "no_directory", 0))
            kinds = {oid: kind for oid, kind in self.mailbox_kinds.items() if oid in
                     {str(i).lower() for i in listed}}
            self.store.record_mailbox_kinds(kinds,
                                            listing_complete=directory_status == "complete")
            shared = sum(1 for kind in kinds.values() if kind == "shared")
            addresses = {address for address, _ in targets}
            targets += [(user, scope.all_mailbox_folders) for user in listed
                        if user not in addresses]
        mailboxes = []
        people_excluded = 0
        opened: dict[str, tuple[str, ...]] = {}   # mailbox id -> its scope folders
        lock_dir = self.store.root / "mailbox-locks"
        lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.reader.directory_cache(), contextlib.ExitStack() as mailbox_locks:
            for index, (address, folders) in enumerate(targets):
                entry: dict[str, Any] = {"index": index, "folders": [],
                                         "folders_bound": len(folders)}
                if self._spent():
                    # The budget is spent: no mailbox is opened (its lookup is a
                    # request); each one left stays bound, cut, for the next run. A
                    # listed one the scope would exclude once opened counts here too:
                    # never fewer bound than there are (gap-86a8a6debd2e).
                    entry.update(status=TIME_BUDGET, complete=False)
                    mailboxes.append(entry)
                    continue
                try:
                    identity = self.reader.open_mailbox(self.actor, address)
                except ExclusionUnavailable as exc:
                    return self._people_blocked(scope, exc)
                except PeopleExcluded:
                    # An excluded person's mailbox: refused before its lookup. A listed
                    # one is out of scope; a named one is a scope error, never read.
                    people_excluded += 1
                    if index < named:
                        entry.update(status="people_excluded", complete=False)
                        mailboxes.append(entry)
                    continue
                except NotVisible as exc:
                    # no_mailbox at the user lookup too: counted done, as when listed.
                    entry.update(status=hidden_reason(exc),
                                 complete=hidden_reason(exc) == NO_MAILBOX)
                    mailboxes.append(entry)
                    continue
                except SourceUnavailable as exc:
                    entry.update(status=_failure(exc), complete=False,
                                 blocked=_blocked("mailbox", exc))
                    mailboxes.append(entry)
                    continue
                identities = [*identity["identities"], identity["upn"]]
                if index >= named and scope.excludes(identities):
                    excluded += 1          # out of scope: not bound, never read
                    continue
                if index < named and not scope.allowlist.allows(identities):
                    entry.update(status="outside_allowlist", complete=False)
                    mailboxes.append(entry)
                    continue
                if identity["object_id"] in opened:
                    continue               # named and listed: captured once per run
                # A mailbox is one logical capture lane across every process of this
                # store. SQLite serializes the small write transactions of disjoint
                # mailboxes, but two readers of one mailbox would race its delta cursor,
                # folder retirement and resync reconcile. Take the lane before any write
                # for the mailbox; overlap is skipped, never raced.
                lock_path = lock_dir / (sha256(identity["object_id"].encode("utf-8")).hexdigest()
                                        + ".lock")
                handle = open(lock_path, "a+b")
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    handle.close()
                    entry.update(status=CAPTURE_IN_PROGRESS, complete=False)
                    mailboxes.append(entry)
                    continue
                mailbox_locks.enter_context(handle)
                opened[identity["object_id"]] = folders
                self.store.record_mailbox(identity)
                entry["mailbox_id"] = identity["object_id"]
                mailboxes.append(entry)
            # A mailbox whose scope is every folder: its folders as listed (cached).
            unlisted: set[str] = set()
            absent: set[str] = set()
            for mailbox_id, folders in list(opened.items()):
                if folders == (ALL_FOLDERS,):
                    try:
                        opened[mailbox_id], whole = self._every_folder(mailbox_id)
                    except MailboxAbsent:
                        absent.add(mailbox_id)   # bound, terminal: nothing to read via Graph
                        del opened[mailbox_id]
                        continue
                    if not whole:
                        unlisted.add(mailbox_id)
            # Every folder of every opened mailbox, captured in the scheduler's order
            # (schedule_units) and reported in the scope's.
            units = [(mailbox_id, folder) for mailbox_id, folders in opened.items()
                     for folder in folders]
            self._defer_all = scope.ocr == "deferred"
            self._check_backlog(now=True)
            # Before the lanes share the store lock: which folders hold a deferred
            # attachment (``has_deferred_attachments`` at each folder round's end).
            self.store.load_deferred_folders(list(opened))
            self._repaired = set()
            if self.ocr_workers and self._ocr is None and _ocr_engine():
                self._ocr = _OcrQueue(self.store, self.ocr_workers, self._budget_spent,
                                      processes=self.extract_workers > 0)
                self._ocr.refill(force=True)
            self._priority = (MailPriority(self.store, scope, opened,
                                           disabled=self.disabled_mailboxes)
                              if scope.prioritized else None)
            deferred_cold: list[tuple[str, str]] = []
            if self.cold_folder_interval is not None:
                units, deferred_cold = partition_cold_folders(
                    self.store, units, cold_interval_seconds=self.cold_folder_interval,
                    hot_days=self.hot_folder_days,
                    cold_per_mailbox=self.cold_folders_per_mailbox)
            real = self.store
            if self.lanes > 1:
                self.store = _LockedStore(real)   # one writer for every lane
            try:
                done = self._turns(schedule_units(
                    units, lambda unit: folder_standing(real.folder_state(*unit))))
                for unit in deferred_cold:
                    done[unit] = cold_deferred_result(unit[1], _new_counts)
                # Graph's own folder counts against the store's; short folders re-listed
                # (bounded, after the rounds; AUD-09). Skipped on fast skip-read-back passes.
                coverage = ({"folders_counted": 0, "rows_read": 0, "relisted_folders": 0,
                             "relist_pages": 0, "relists_finished": 0, "recovered": 0,
                             "skipped": True}
                            if self.skip_coverage else self._coverage(list(opened)))
                self._ocr_tail()
            finally:
                self.store = real
                ocr = self._close_pools()
        for entry in mailboxes:
            if entry.get("mailbox_id") in absent:
                # Nothing to hold: done for its scope, recorded so every reader of the
                # store (coverage, completeness) says no_mailbox, never a read gap.
                self.store.save_folder(entry["mailbox_id"], "inbox", status=NO_MAILBOX,
                                       reason=NO_MAILBOX, last_run_at=self.store.now())
                entry.update(status=NO_MAILBOX, complete=True)
            elif entry.get("mailbox_id") in opened:
                entry["folders"] = [done[(entry["mailbox_id"], folder)]
                                    for folder in opened[entry["mailbox_id"]]]
                # Complete only when every folder is, and was brought current this run.
                entry["complete"] = all(f["complete"] and not f.get("deferred")
                                        for f in entry["folders"]) \
                    and entry["mailbox_id"] not in unlisted
                entry["status"] = "complete" if entry["complete"] else "incomplete"
                if entry["mailbox_id"] in unlisted:
                    entry["folder_listing"] = "incomplete"
        bound = [(f["complete"], f["reason"]) for m in mailboxes for f in m["folders"]]
        bound += [(m["status"] == NO_MAILBOX, m["status"]) for m in mailboxes
                  if not m["folders"] for _folder in targets[m["index"]][1]]
        return {"mailboxes": mailboxes, "directory": directory_status,
                "mailboxes_listed": len(targets) - named, "mailboxes_excluded": excluded,
                "mailboxes_shared": shared,
                "people_excluded": people_excluded, "people_blocked": None, "purged": purged,
                # stored addresses the purge could not decide: kept, every reader
                # withholds mail naming one (``undecided_free_sql``)
                "purge_undecided": self.store.purge_undecided,
                "mailboxes_absent": len(absent),
                "complete": (bool(mailboxes) and all(m["complete"] for m in mailboxes)
                             and directory_status in (None, "complete")),
                "complete_bound": sum(1 for done, _r in bound if done),
                "bound_total": len(bound),
                "incomplete_reasons": sorted({r for done, r in bound if not done and r}
                                             | ({f"directory_{directory_status}"}
                                                if directory_status not in (None, "complete")
                                                else set())
                                             | ({"folder_listing_incomplete"} if unlisted
                                                else set())
                                             | ({SOURCE_UNAVAILABLE} if self._source_down
                                                else set())),
                "source_down": self._source_down,
                "graph_coverage": coverage,
                "ocr": ocr}


# What ``mailbox_kind`` reads beyond the listing's own fields (asked only when a caller
# records kinds; a listing refused them is read again without them, no kind decided).
_KIND_FIELDS = ("assignedLicenses,givenName,surname,jobTitle,employeeId,employeeHireDate,"
                "department")
_PERSON_FIELDS = ("givenName", "surname", "jobTitle", "employeeId", "employeeHireDate",
                  "department")


def directory_names(users: Iterable[Mapping[str, Any]]) -> frozenset[str]:
    """Every given-name and surname token (lower-cased letters, two or more) of the
    directory's users: what a person's mail address is made of."""
    out = set()
    for user in users:
        for field in ("givenName", "surname"):
            value = user.get(field) if isinstance(user, Mapping) else None
            if isinstance(value, str):
                out.update(t for t in re.split(r"[^a-z]+", value.lower()) if len(t) >= 2)
    return frozenset(out)


def mailbox_kind(user: Mapping[str, Any], names: Iterable[str] = ()) -> str:
    """``shared`` or ``personal`` for a directory user object, from what ``User.Read.All``
    returns (no Exchange recipient type and no ``mailboxSettings`` read: the app holds no
    MailboxSettings.Read). A shared mailbox's user object has sign-in disabled
    (``accountEnabled`` false), no license (``assignedLicenses`` an empty list), none of a
    person's attributes (``givenName``, ``surname``, ``jobTitle``, ``employeeId``,
    ``employeeHireDate``, ``department`` all present and empty) and an address not made of
    a person's name: no token of its local part is a given name or surname of any
    directory user (``names``: ``directory_names``; first.last, name.x), and no such name
    of five or more letters runs inside it (jsmith). A departed employee's disabled,
    unlicensed account keeps a name, title, id or address of one, so it stays personal.
    Anything else, a missing or malformed field included, is ``personal`` (fail closed: a
    personal mailbox is private). A mailbox once recorded personal stays so for readers
    unless allowed by id (``operating.staff_scope.SHARED_ALLOW_ENV``)."""
    def blank(field: str) -> bool:
        value = user.get(field, ...)
        return value is None or (isinstance(value, str) and not value.strip())

    licenses = user.get("assignedLicenses")
    if user.get("accountEnabled") is not False or not isinstance(licenses, list) or licenses \
            or not all(blank(f) for f in _PERSON_FIELDS):
        return "personal"
    mail = user.get("mail")
    if not isinstance(mail, str) or mail.count("@") != 1:
        return "personal"
    local = mail.split("@", 1)[0].strip().lower()
    held = {str(n).strip().lower() for n in names if isinstance(n, str) and n.strip()}
    tokens = [t for t in re.split(r"[^a-z]+", local) if t]
    letters = "".join(tokens)
    if not tokens or any(t in held for t in tokens) \
            or any(len(n) >= 5 and n in letters for n in held):
        return "personal"
    return "shared"


def directory_members(api: Any, allowed: Callable[[Sequence[str]], bool] | None = None,
                      *, disabled: set[str] | None = None,
                      kinds: dict[str, str] | None = None
                      ) -> tuple[list[tuple[str, str]], str, int]:
    """The one directory reader: ``(object id, mail)`` of every member user with a mail
    address, kept only when ``allowed([id, mail])``; guests are skipped. Also returns the
    status (``complete`` or ``truncated:<reason>``) and how many ``allowed`` refused.
    ``disabled``: filled with the listed ids whose account is disabled
    (``accountEnabled`` false; a scheduling hint, never a filter). ``kinds``: filled with
    each kept id's ``mailbox_kind`` (``shared`` or ``personal``)."""
    base = "id,mail,userType,accountEnabled"
    users = completeness = None
    if kinds is not None:
        try:
            users, completeness = api.get_pages(grammar.url("graph.users", {
                "$select": f"{base},{_KIND_FIELDS}", "$top": "999"}),
                max_pages=50, max_items=5000)
        except Exception:  # noqa: BLE001 - kinds fail open for the capture: listed without
            kinds = None   # them (no kind decided, none recorded; readers keep the last)
    if users is None:
        users, completeness = api.get_pages(grammar.url("graph.users", {
            "$select": base, "$top": "999"}), max_pages=50, max_items=5000)
    members = {str(u["id"]).lower(): u["mail"].lower() for u in users
               if grammar.TYPES["user_id"].valid(str(u.get("id") or ""))
               and isinstance(u.get("mail"), str) and u["mail"]
               and u.get("userType") != "Guest"}
    if disabled is not None:
        disabled.update(str(u["id"]).lower() for u in users
                        if u.get("accountEnabled") is False and str(u.get("id") or "").lower()
                        in members)
    found = [(i, mail) for i, mail in sorted(members.items())
             if allowed is None or allowed([i, mail])]
    if kinds is not None:
        kept = {i for i, _mail in found}
        names = directory_names(users)
        kinds.update((str(u["id"]).lower(), mailbox_kind(u, names)) for u in users
                     if str(u.get("id") or "").lower() in kept)
    status = ("complete" if completeness["complete"]
              else f"truncated:{completeness['truncation_reason']}")
    return found, status, len(members) - len(found)


def directory_mailboxes(api: Any, allowed: Callable[[Sequence[str]], bool] | None = None,
                        *, disabled: set[str] | None = None,
                        kinds: dict[str, str] | None = None) -> tuple[list[str], str, int]:
    """Every member user of the tenant directory with a mail address (object ids),
    via the guarded, paged ``/users`` GET (``@odata.nextLink`` within the guard's
    caps), kept only when ``allowed([id, mail])`` (``CaptureScope.directory_allows``:
    not excluded); guests have no mailbox here and are skipped. Returns the ids, the
    status ``complete`` or ``truncated:<reason>`` (a run with a truncated listing is
    never complete) and the number of member mailboxes ``allowed`` refused. ``kinds``:
    as ``directory_members``."""
    found, status, refused = directory_members(api, allowed, disabled=disabled, kinds=kinds)
    return [i for i, _mail in found], status, refused


def capture_into(state_dir: str | Path, scope: CaptureScope, reader: Any, actor: Actor, *,
                 allow_address: Callable[[str], bool] | None = None,
                 page_budget: int | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """One capture run into ``<state_dir>/mail-capture`` for a consumer CLI
    (``operating.case_mail``), counts only.

    ``allow_address``: a further allowlist (the case mail scope): configured
    mailboxes outside it are not captured and ``all_mailboxes`` is ignored.
    ``page_budget`` bounds delta pages per folder for a bounded live check; a
    folder stopped by it is ``incomplete`` (reason ``page_budget``) and resumes on
    the next run."""
    kept = [(address, folders) for address, folders in scope.mailboxes
            if allow_address is None or allow_address(address)]
    summary: dict[str, Any] = {"mailboxes_in_scope": len(kept),
                               "mailboxes_outside_scope": len(scope.mailboxes) - len(kept)
                               + len(scope.outside_allowlist),
                               "complete": False, "folders": 0, "folders_complete": 0,
                               "reasons": [], "counts": {k: 0 for k in _FOLDER_COUNTS},
                               "blocked_upstream": []}
    every = scope.all_mailboxes and allow_address is None
    if not kept and not every:
        summary["reasons"] = ["no_mailbox_in_scope"]
        return summary
    narrowed = CaptureScope([{"address": a, "folders": ALL_FOLDERS if f == (ALL_FOLDERS,)
                              else list(f)} for a, f in kept],
                            window_days=scope.window_days,
                            internal_domains=scope.internal_domains, all_mailboxes=every,
                            all_mailbox_folders=scope.all_mailbox_folders,
                            allowlist=scope.allowlist, exclude=scope.excluded,
                            history=scope.history, ocr=scope.ocr)
    store = MailCaptureStore(state_dir)
    try:
        api = getattr(reader, "_api", None)
        run = MailCapture(store, reader, actor, page_budget=page_budget, sleep=sleep).run(
            narrowed, directory=(lambda: directory_mailboxes(api, scope.directory_allows))
            if every else None)
    finally:
        store.close()
    folders = [f for m in run["mailboxes"] for f in m["folders"]]
    reasons = {m["status"] for m in run["mailboxes"] if not m.get("folders")
               and m["status"] != "complete"}
    reasons |= {f["reason"] for f in folders if f["reason"]}
    summary.update(complete=run["complete"], folders=len(folders),
                   folders_complete=sum(1 for f in folders if f["complete"]),
                   reasons=sorted(reasons), complete_bound=run["complete_bound"],
                   bound_total=run["bound_total"], blocked_upstream=refused_parts(run))
    for folder in folders:
        for key in _FOLDER_COUNTS:
            summary["counts"][key] += folder["counts"][key]
    return summary


# ------------------------------------------------------------------ CLI (counts only)

CAPTURE_PRINCIPAL = "svc:mail-capture"


def _runs_summary(last: Mapping[str, Any], folders: list[Mapping[str, Any]],
                  store: "MailCaptureStore", resumes: int, *,
                  skip_store_bytes: bool = False) -> dict[str, Any]:
    """``run_cli``'s summary from the last run alone (``--runs-only``): its mailboxes and
    folders, the store bound; the store-wide counts are not read (None)."""
    mailboxes = last["mailboxes"]
    store_bytes = None if skip_store_bytes else store.store_bytes()
    store_full = ("store_full" in (last.get("incomplete_reasons") or ())
                  if skip_store_bytes else store.store_full())
    return {"mailboxes": len(mailboxes),
            "mailboxes_complete": sum(1 for m in mailboxes if m.get("complete")),
            "folders": len(folders),
            "folders_complete": sum(1 for f in folders if f.get("complete")),
            "messages_current": None, "versions": None, "attachments_captured": None,
            "delta_resumes": resumes, "degraded_bodies": None, "degraded_attachments": None,
            "truncated_attachment_lists": None, "mismatched_attachments": None,
            "complete_bound": last["complete_bound"], "bound_total": last["bound_total"],
            "purge_undecided": last.get("purge_undecided", 0),
            "store_bytes": store_bytes, "store_full": store_full,
            "runs_only": True}


def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--state-dir", default=None,
                        help="Workbench state directory (outside every git work tree); "
                             "default the host's, kept across runs (check_state_dir: "
                             "$PLX_WORKBENCH_STATE_DIR/mail-capture-check)")
    parser.add_argument("--budget-seconds", type=float, default=None,
                        help="wall time of all runs together; a folder cut by it resumes "
                             "from its stored cursor on the next invocation")
    parser.add_argument("--scope", default=str(DEFAULT_SCOPE),
                        help="plx-mail-capture-scope/v1 file")
    parser.add_argument("--only-mailboxes", default=None,
                        help="comma-separated mailboxes of the scope to capture, with its "
                             "window, folders, history and OCR policy unchanged")
    parser.add_argument("--skip-mailboxes", default=None,
                        help="comma-separated mailboxes left to another capture lane")
    parser.add_argument("--live-audience", required=True,
                        help="plx-live-source-audience/v1 file granting the capture principal")
    parser.add_argument("--principal", default=CAPTURE_PRINCIPAL)
    parser.add_argument("--withheld-principal", default="staff:mail-capture-withheld",
                        help="a principal the audience does not grant; the store is read "
                             "as it to prove a withheld mailbox leaks nothing")
    parser.add_argument("--runs", type=int, default=2,
                        help="capture runs; run 2+ resumes from the stored deltaLink")
    parser.add_argument("--page-size", type=int, default=PRODUCTION["page_size"])
    parser.add_argument("--workers", type=int, default=PRODUCTION["workers"],
                        help="concurrent message reads per page (Exchange allows 4 per "
                             "mailbox)")
    parser.add_argument("--pages-per-turn", type=int, default=PRODUCTION["pages_per_turn"],
                        help="pages a folder reads before the next folder takes its turn")
    parser.add_argument("--ocr-workers", type=int, default=PRODUCTION["ocr_workers"],
                        help="threads OCR-reading scanned attachments beside the capture "
                             "(0: OCR inline)")
    parser.add_argument("--lanes", type=int, default=PRODUCTION["lanes"],
                        help="mailboxes captured at once (one writer to the store)")
    parser.add_argument("--extract-workers", type=int, default=PRODUCTION["extract_workers"],
                        help="processes reading attachment text (0: inline)")
    parser.add_argument("--runs-only", action="store_true",
                        help="report the runs and the resolve/leak checks only, not the "
                             "store-wide counts (the host's continuous ingest)")
    parser.add_argument("--max-store-bytes", type=int, default=None,
                        help="bound on the capture store (SQLite + blobs); a folder that "
                             "would pass it stops incomplete with reason store_full")
    add_priority_cli_arguments(parser)


def add_backlog_arguments(parser: argparse.ArgumentParser) -> None:
    from . import capture_mail_cli
    capture_mail_cli.add_backlog_arguments(parser)


_FOLDER_COUNTS = ("pages", "messages_seen", "versions_new", "versions_superseded",
                  "unchanged", "reappeared", "removed", "absent_after_resync", "vanished",
                  "bodies_captured", "bodies_unavailable", "bodies_recovered",
                  "attachments_captured", "attachments_reused", "attachments_recovered",
                  "attachments_metadata_only",
                  "attachment_bytes", "attachment_lists_incomplete",
                  "attachment_lists_recovered", "attachment_lists_capped",
                  "attachments_mismatched", "texts_ocr", "texts_ocr_unavailable",
                  "texts_reextracted", "provenance_dropped", "people_dropped",
                  "people_undecided", "people_recovered", "throttle_waits", "round_restarts")


def _report_run(number: int, run: Mapping[str, Any]) -> dict[str, Any]:
    mailboxes = []
    for entry in run["mailboxes"]:
        folders = [{"folder": f["folder"], "status": f["status"], "complete": f["complete"],
                    "reason": f["reason"], "round": f.get("round"),
                    "resumed_from": f.get("resumed_from"), "cursor": f.get("cursor"),
                    "counts": {k: f["counts"][k] for k in _FOLDER_COUNTS}}
                   for f in entry["folders"]]
        mailboxes.append({"index": entry["index"], "status": entry["status"],
                          "complete": entry["complete"], "folders": folders})
    return {"run": number, "complete": run["complete"], "directory": run["directory"],
            "complete_bound": run["complete_bound"], "bound_total": run["bound_total"],
            "incomplete_reasons": run["incomplete_reasons"],
            "people_excluded": run.get("people_excluded", 0),
            "mailboxes_absent": run.get("mailboxes_absent", 0),
            "mailboxes_shared": run.get("mailboxes_shared", 0),
            "purged": dict(run.get("purged") or dict.fromkeys(PURGE_COUNTS, 0)),
            "purge_undecided": run.get("purge_undecided", 0),
            "mailboxes": mailboxes}


def after_capture(store: MailCaptureStore, reader: Any, actor: Actor,
                  args: argparse.Namespace, *,
                  monotonic: Callable[[], float] = time.monotonic,
                  budget_seconds: float | None = None) -> dict[str, Any] | None:
    """The mail store's backlog passes (the ``backlog`` command, :func:`backlog_cli`; the
    ingest host's ``mail_backlog`` source), never inside a mail capture: each its own
    seconds, all within ``budget_seconds`` together (a hard deadline: a pass starts with
    what is left of it, and none starts once it is spent). ``--apply-fetched-seconds``
    applies what the attachment fast path read (:func:`apply_fetched_pass`),
    ``--deferred-attachments-seconds`` reads the attachments the OCR backlog deferred
    (:func:`deferred_attachments_pass`, the people exclusion fail-closed there,
    ``--deferred-min-free-gb`` its disk floor) and ``--image-ocr-seconds`` OCRs the images
    stored unread (:func:`image_ocr_pass`; a mailbox the exclusion withholds now is never
    read, and an exclusion that cannot say which reads none). ``monotonic``: the passes'
    clock (the command's reads infinitely late once a drain is asked, so every pass stops
    at its next check). None when no pass is set; a budget that is not positive is refused
    before any read (:func:`check_after`). Counts only."""
    deferred = getattr(args, "deferred_attachments_seconds", None)
    images = getattr(args, "image_ocr_seconds", None)
    applying = getattr(args, "apply_fetched_seconds", None)
    if deferred is None and images is None and applying is None:
        return None
    if budget_seconds is None:
        budget_seconds = sum(v for v in (deferred, images, applying) if v is not None)
    deadline = monotonic() + budget_seconds
    out: dict[str, Any] = {}

    def within(seconds: float) -> float | None:
        left = deadline - monotonic()
        return None if left <= 0 else min(seconds, left)

    if applying is not None:   # first: what the fast path already read is the cheapest
        seconds = within(applying)
        out["apply_fetched"] = {"budget_spent": 1} if seconds is None else _after_pass(
            lambda: apply_fetched_pass(store, reader, actor, args.apply_fetched_dir,
                                       budget_seconds=seconds, monotonic=monotonic))
    if deferred is not None:
        extract = getattr(args, "deferred_extract_workers", None)
        seconds = within(deferred)
        out["deferred_attachments"] = {"budget_spent": 1} if seconds is None else \
            _after_pass(lambda: deferred_attachments_pass(
                store, reader, actor, budget_seconds=seconds, workers=args.deferred_workers,
                extract_workers=extract, monotonic=monotonic,
                min_free_bytes=int(args.deferred_min_free_gb * (1 << 30))))
    if images is not None:
        seconds = within(images)
        out["image_ocr"] = {"budget_spent": 1} if seconds is None else _after_pass(
            lambda: _image_pass(store, reader, seconds, args.image_ocr_workers, monotonic))
    return out


def _after_pass(run: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """One backlog pass; an unexpected failure is that pass's (its type, logged without
    content), never the capture's: what the capture stored stands and its report holds."""
    try:
        return run()
    except Exception as exc:  # noqa: BLE001 - the capture before it is complete either way
        import logging
        logging.getLogger(__name__).warning("after-capture pass failed (%s)",
                                            type(exc).__name__)
        return {"error": "pass_failed", "failed_kind": type(exc).__name__}


def _image_pass(store: MailCaptureStore, reader: Any, budget: float,
                workers: int, monotonic: Callable[[], float] = time.monotonic
                ) -> dict[str, Any]:
    from .document_understanding import local_image_ocr_available
    withheld = None
    try:
        reader.prepare_people()
        withheld = store.withheld_mailboxes(reader.people)
    except ExclusionUnavailable:
        pass
    if withheld is None:
        return {"error": "people_exclusion_unavailable"}
    if not local_image_ocr_available():
        return {"error": "ocr_engine_unavailable"}
    held = {str(m).lower() for m in withheld}
    return image_ocr_pass(store, budget_seconds=budget, workers=workers,
                          excluded=lambda mailbox_id: str(mailbox_id).lower() in held,
                          monotonic=monotonic)


# The offline read-back's bound under the host (``run_cli`` ``--runs-only``).
READ_BACK_SECONDS = 60.0


class _ReadBackCut(Exception):
    """The read-back passed its bound."""


def _drained_report(runs: list[dict[str, Any]], last_run: Mapping[str, Any],
                    transport: Any, store: MailCaptureStore, carried: bool,
                    refused: list[Any], *, skip_store_bytes: bool = False) -> dict[str, Any]:
    """A drained capture's report: its runs as far as they went (each folder cut at its
    next check, ``time_budget``, its cursor stored), no read-back and never ``ok``."""
    last = runs[-1]
    folders = [f for m in last["mailboxes"] for f in m["folders"]]
    resumes = sum(1 for r in runs[1:] for m in r["mailboxes"] for f in m["folders"]
                  if f["resumed_from"] == "delta_url" and f["complete"])
    return {"check": "graph.mail_capture", "drained": True, "ok": False,
            "evidence_label": "injected-transport" if transport.sender_injected
            else "live-read", "read_only_guard": "GET-only; token POST only",
            "runs": runs,
            "blocked_upstream": refused[-1] if all(refused) else budget_cut_block(
                mail_cut_units(last_run), carried=carried),
            "summary": _runs_summary(last, folders, store, resumes,
                                     skip_store_bytes=skip_store_bytes),
            "requests_sent": transport.requests_sent,
            "operations_read": sorted(transport.operations_read)}


def check_after(args: argparse.Namespace) -> None:
    from . import capture_mail_cli
    capture_mail_cli.check_after(args)


def run_cli(args: argparse.Namespace, *, environ: Mapping[str, str] | None = None,
            sender: Any = None, sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """Capture ``--runs`` times, then read the store back as the capture actor and
    as a withheld actor. Prints counts, booleans and enums only."""
    from .graph_read import GraphMailReader, build_graph
    from .live_source_guard import BoundedBackoff

    if isinstance(args.runs, bool) or not 1 <= args.runs <= 5:
        raise ValueError("runs must be 1..5")
    scope = CaptureScope.from_file(args.scope)
    if getattr(args, "only_mailboxes", None) and getattr(args, "skip_mailboxes", None):
        raise ValueError("only_mailboxes and skip_mailboxes are alternatives")
    if getattr(args, "skip_mailboxes", None):
        scope = scope.without_mailboxes([a.strip() for a in args.skip_mailboxes.split(",")
                                         if a.strip()])
    if getattr(args, "only_mailboxes", None):
        scope = scope.mailbox_subset([a.strip() for a in args.only_mailboxes.split(",")
                                      if a.strip()])
    audience = LiveSourceAudience.from_file(args.live_audience)
    env = os.environ if environ is None else environ
    state_base = None
    if args.state_dir is None:
        state_dir, base, state_base = check_state_dir(env, CHECK_STATE,
                                                      injected=sender is not None)
        assert_outside_git(state_dir)
        # The directories it makes below the host's state base: 0700.
        for n in range(1, len(state_dir.relative_to(base).parts) + 1):
            base.joinpath(*state_dir.relative_to(base).parts[:n]).mkdir(
                mode=0o700, parents=True, exist_ok=True)
    else:
        state_dir = Path(args.state_dir).expanduser()
    carried = store_exists(state_dir)
    store = MailCaptureStore(state_dir, max_store_bytes=args.max_store_bytes)
    try:
        api, transport = build_graph(environ, sender=sender,
                                     retry=BoundedBackoff(sleep=sleep, budget_seconds=60),
                                     capture=True)
        reader = GraphMailReader(api, audience)
        store.people = reader.people   # every read below applies this run's exclusion
        actor = Actor(audience.tenant, frozenset({args.principal}), "restricted")
        withheld = Actor(audience.tenant, frozenset({args.withheld_principal}), "restricted")
        ocr_workers = getattr(args, "ocr_workers", 0)
        skip_read_back = bool(getattr(args, "skip_read_back", False))
        use_prep_cache = skip_read_back or bool(getattr(args, "runs_only", False))
        capture = MailCapture(
            store, reader, actor, page_size=args.page_size, sleep=sleep,
            budget_seconds=getattr(args, "budget_seconds", None),
            workers=getattr(args, "workers", 1),
            pages_per_turn=getattr(args, "pages_per_turn", None),
            defer_ocr=bool(ocr_workers), ocr_workers=0 if skip_read_back else ocr_workers,
            lanes=getattr(args, "lanes", 1),
            extract_workers=getattr(args, "extract_workers", 0),
            cold_folder_interval=getattr(args, "cold_folder_interval_seconds", None),
            cold_folders_per_mailbox=getattr(args, "cold_folders_per_mailbox", None),
            hot_folder_days=getattr(args, "hot_folder_days", DEFAULT_HOT_FOLDER_DAYS),
            skip_coverage=skip_read_back,
            people_prep_cache_ttl=PEOPLE_PREP_CACHE_TTL_SECONDS if use_prep_cache else 0.0,
            people_prep_environ=env)
        runs, refused = [], []
        for number in range(1, args.runs + 1):
            run = capture.run(scope, directory=lambda: directory_mailboxes(
                api, scope.directory_allows, disabled=capture.disabled_mailboxes,
                kinds=capture.mailbox_kinds))
            runs.append(_report_run(number, run))
            runs[-1]["ocr"] = {k: v for k, v in (run.get("ocr") or {}).items()
                               if isinstance(v, int)}
            refused.append(refused_parts(run))
            last_run = run
            if drain.requested():   # the host asked this child to stop: no further run
                break
        if drain.requested():
            return _drained_report(runs, last_run, transport, store, carried, refused)
        if skip_read_back:
            report = _drained_report(runs, last_run, transport, store, carried, refused,
                                     skip_store_bytes=True)
            report.update(drained=False, read_back="skipped",
                          ok=not report["blocked_upstream"] and all(r["complete"] for r in runs))
            return report
        # Offline resolution of what was captured (no source read). Under the host
        # (``--runs-only``) it is held to READ_BACK_SECONDS: 2026-11-14 2:02 AM ET a mail
        # child whose capture had ended inside its 900 s budget sat 51 min in this
        # read-back (the newest 1000 messages, sorted over the whole 24.7 GB store) and
        # mail went 39 min stale. Cut, the report is the runs alone (``read_back`` cut).
        bound = READ_BACK_SECONDS if getattr(args, "runs_only", False) else None
        deadline = None if bound is None else time.monotonic() + bound

        def within(items: Iterable[Any]) -> Iterator[Any]:
            for item in items:
                if deadline is not None and time.monotonic() >= deadline:
                    raise _ReadBackCut()
                yield item
        try:
            with (deadline_queries(store.db, deadline) if deadline is not None
                  else contextlib.nullcontext()):
                view = store.messages(actor, audience, limit=1000)
                resolved = sum(1 for item in within(view["items"])
                               if store.resolve(item["l1_handle"], actor, audience)
                               is not None)
                attachment_handles = [a["l1_handle"] for item in view["items"]
                                      for a in item["attachments"] if a["l1_handle"]]
                verified = sum(1 for h in within(attachment_handles)
                               if store.attachment_verified(h, actor, audience))
                hidden_view = store.messages(withheld, audience, limit=1000)
                hidden_counts = store.counts(withheld, audience)
                hidden_completeness = store.completeness(withheld, audience)
                hidden_resolved = sum(1 for item in within(view["items"])
                                      if store.resolve(item["l1_handle"], withheld, audience)
                                      is not None)
        except (sqlite3.OperationalError, _ReadBackCut):
            if deadline is None or time.monotonic() < deadline:
                raise
            report = _drained_report(runs, last_run, transport, store, carried, refused)
            report.update(drained=False, read_back="cut")
            return report
        last = runs[-1]
        if getattr(args, "runs_only", False):
            # The host's continuous ingest reads only the runs (ingest_forever
            # summarize_mail): the store-wide counts and per-mailbox byte sums read the
            # whole store after the capture, unbudgeted, and ran it past its timeout
            # (11-13: a 24.7 GB store, every run child_timeout). The resolve and leak
            # checks above still run.
            counts = completeness = None
            folders = [f for m in last["mailboxes"] for f in m["folders"]]
        else:
            counts = store.counts(actor, audience)
            completeness = store.completeness(actor, audience)
            folders = [f for m in completeness["mailboxes"] for f in m["folders"]]
        resumes = sum(1 for r in runs[1:] for m in r["mailboxes"] for f in m["folders"]
                      if f["resumed_from"] == "delta_url" and f["complete"])
        report = {
            "check": "graph.mail_capture",
            "mailboxes_outside_allowlist": len(scope.outside_allowlist),
            "evidence_label": "injected-transport" if transport.sender_injected
            else "live-read",
            "read_only_guard": "GET-only; token POST only",
            "storage": {"outside_git_tree": True,
                        "under_state_dir": Path(store.root).parent == state_dir.resolve(),
                        # Kept across invocations in the host's state directory (no
                        # --state-dir), and carried: the store existed before this one.
                        # Only workbench_state_dir is kept between the verifier's daily
                        # runs (check_state_dir).
                        "host_state": args.state_dir is None, "carried": carried,
                        "state_base": state_base},
            "runs": runs,
            # Every run refused outright (HTTP 403 or 401 on every bound mailbox): the
            # host's grant or credential is missing, so the check is blocked upstream,
            # never a pass or a fail. Else a last run the budget alone cut over a store
            # that was not carried (budget_cut_block): later_ask
            # live-host-persistent-state-dir, never an untyped fail.
            "blocked_upstream": refused[-1] if all(refused) else budget_cut_block(
                mail_cut_units(last_run), carried=carried),
            "summary": _runs_summary(last, folders, store, resumes) if completeness is None else
            {"mailboxes": len(completeness["mailboxes"]),
                        "mailboxes_complete": sum(1 for m in completeness["mailboxes"]
                                                  if m["complete"]),
                        "folders": len(folders),
                        "folders_complete": sum(1 for f in folders if f["complete"]),
                        "messages_current": counts["messages_current"],
                        "versions": counts["versions"],
                        "attachments_captured": counts["attachments_captured"],
                        "delta_resumes": resumes,
                        "degraded_bodies": sum(m["degraded_bodies"]
                                               for m in completeness["mailboxes"]),
                        "degraded_attachments": sum(m["degraded_attachments"]
                                                    for m in completeness["mailboxes"]),
                        "truncated_attachment_lists": sum(
                            m["truncated_attachment_lists"] for m in completeness["mailboxes"]),
                        "mismatched_attachments": sum(
                            m["mismatched_attachments"] for m in completeness["mailboxes"]),
                        "complete_bound": last["complete_bound"],
                        "bound_total": last["bound_total"],
                        # stored addresses the last purge could not decide (kept, withheld
                        # from every reader)
                        "purge_undecided": last.get("purge_undecided", 0),
                        "store_bytes": store.store_bytes(),
                        "store_full": store.store_full()},
            "resolve_check": {"handles_checked": len(view["items"]),
                              "resolved_offline": resolved,
                              "attachments_checked": len(attachment_handles),
                              "attachment_bytes_verified": verified},
            "leak_check": {"withheld_actor_mailboxes": len(hidden_completeness["mailboxes"]),
                           "withheld_actor_rows": len(hidden_view["items"]),
                           "withheld_actor_counts": hidden_view["total"]
                           + sum(hidden_counts.values()),
                           "withheld_actor_resolved": hidden_resolved},
            # The ontology relations (source family graph_mail) this run holds records of:
            # a passing check names them, so the source registry counts them evaluated.
            "relations": {name: n for name, n in (
                ("messages", counts["messages_current"]),
                ("attachments", counts["attachments_captured"])) if n} if counts else {},
            "requests_sent": transport.requests_sent,
            # The Graph reads it made (grammar operations): the endpoints a pass evaluates.
            "operations_read": sorted(transport.operations_read),
        }
        report["ok"] = bool(
            last["complete"] and report["summary"]["folders"]
            and report["summary"]["folders_complete"] == report["summary"]["folders"]
            and resolved == len(view["items"]) and verified == len(attachment_handles)
            and report["leak_check"]["withheld_actor_rows"] == 0
            and report["leak_check"]["withheld_actor_counts"] == 0
            and report["leak_check"]["withheld_actor_mailboxes"] == 0
            and hidden_resolved == 0)
        sound = (resolved == len(view["items"]) and verified == len(attachment_handles)
                 and not any(report["leak_check"].values()))
        if not sound and not all(refused):   # blocked only while the cut is the whole failure
            report["blocked_upstream"] = []
        return report
    finally:
        store.close()


# The stand-alone commands live in capture_mail_cli (same names here, bound on first call).
def _cli(name: str) -> Callable[..., Any]:
    def call(*args: Any, **kwargs: Any) -> Any:
        from . import capture_mail_cli
        return getattr(capture_mail_cli, name)(*args, **kwargs)
    call.__name__ = call.__qualname__ = name
    return call


compact_cli = _cli("compact_cli")
sender_index_cli = _cli("sender_index_cli")
_locked = _cli("_locked")
ocr_deferred_cli = _cli("ocr_deferred_cli")
deferred_attachments_cli = _cli("deferred_attachments_cli")
backlog_cli = _cli("backlog_cli")


def code_of(message: str) -> str:
    """A refusal's message as a code token (its leading words)."""
    return re.sub(r"[^a-z0-9_]+", "_", message.lower()).strip("_")[:60] or "invalid"


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["backlog"]:
        return backlog_cli(argv[1:])
    if argv[:1] == ["compact"]:
        return compact_cli(argv[1:])
    if argv[:1] == ["sender-index"]:
        return sender_index_cli(argv[1:])
    if argv[:1] == ["ocr-deferred"]:
        return ocr_deferred_cli(argv[1:])
    if argv[:1] == ["image-ocr"]:
        return image_ocr_cli(argv[1:])
    if argv[:1] == ["deferred-attachments"]:
        return deferred_attachments_cli(argv[1:])
    print("usage: python3 -m integrations.capture_mail compact --state-dir D [--no-vacuum] "
          "[--defer-ocr]\n       python3 -m integrations.capture_mail ocr-deferred "
          "--state-dir D --live-audience F --budget-seconds N"
          "\n       python3 -m integrations.capture_mail deferred-attachments "
          "--state-dir D --live-audience F --budget-seconds N [--workers K]"
          "\n       python3 -m integrations.capture_mail sender-index --state-dir D"
          "\n       python3 -m integrations.capture_mail backlog --state-dir D "
          "--live-audience F --budget-seconds N [--apply-fetched-seconds S ...]"
          "\n(capture runs: python3 -m integrations.graph_read mail-capture ...)")
    return 2


__all__ = ["CAPTURE_PRINCIPAL", "PERSISTENT_STATE_ASK", "CaptureError", "CaptureScope", "MAIL_KIND",
           "MailCapture", "MailCaptureStore", "add_cli_arguments", "assert_outside_git",
           "budget_cut_block", "add_backlog_arguments", "after_capture", "apply_fetched_pass",
           "backlog_cli", "capture_into", "check_after", "check_state_dir", "compact_cli",
           "deferred_attachments_cli", "deferred_attachments_pass", "ocr_deferred_cli",
           "ocr_deferred_gap", "ocr_deferred_pass", "directory_mailboxes", "folder_standing",
           "mail_cut_units", "run_cli", "schedule_units", "store_exists", "terminal_reason"]


def _entry() -> None:
    """The ``python -m integrations.capture_mail`` process: run ``main`` and end it."""
    import faulthandler
    import signal as _signal
    # As graph_read's: a timed-out child's stacks to stderr before the host kills it.
    if hasattr(_signal, "SIGUSR1"):
        faulthandler.register(_signal.SIGUSR1, all_threads=True)
    code = main()
    # The backlog passes abandon reads still in flight at their deadline (threads that
    # touch only Graph and the extractors): end without joining them, the store closed
    # and the report printed, after the exit handlers (temporary folders, child
    # processes: integrations.child_process) have run.
    import atexit
    atexit._run_exitfuncs()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)
