"""Versioned SharePoint capture (L1): drive items of a bounded scope into Workbench state.

The Workbench keeps
what it reads from SharePoint in its own credentialed capture store, so a
``sharepoint://`` citation resolves offline to exactly the version it cited, a
changed file keeps its history and the projection (``ontology.project
.SharePointCaptures``) can serve ``SharePointFile`` objects with their mention links.
Nothing captured goes to Git, logs or source records. Who may *see* a captured
file is decided again on every read, per reader: the reader's
``LiveSourceAudience`` over the item's path keys (``sharepoint:<drive>:<path>``)
and the item permissions recorded at capture. A file withheld from a reader yields
no row and no count; nothing says it exists.

Scope (``plx-sharepoint-capture-scope/v1``, data, never a grant): targets naming a
drive by id or a site by name (its default library, resolved at run time on the
configured ``SHAREPOINT_SITE_ID`` host), the folders to walk, and the walk bounds
(``max_depth``, ``max_folders``) plus ``max_content_bytes``: 20 MB unless the scope
declares more, at most the guard's one-download bound (``live_source_guard
.MAX_CONTENT_BYTES``, 100 MB; a larger declaration is refused). The capture principal
still needs the live-source audience for every folder and item it reads.

Discovery (``discover``, :class:`DiscoveryRule`; ``integrations/sharepoint_estate_scope.json``).
Instead of (or beside) named targets, a scope may capture the estate: every site the
application may read (``graph_read.SharePointSites``: ``/sites/getAllSites`` paged,
then each site's ``/drives`` paged) on the configured host and on its tenant's OneDrive
host (``<tenant>-my.sharepoint.com``, personal sites; :func:`estate_hosts`, the two
download hosts the guard admits), each document library walked from ``/`` like a named
drive (same store, change feed, item permissions and per-reader gates: a personal
drive's file too is re-gated per reader on its path keys and the item permissions read
with it). On the OneDrive host a drive Graph types ``business`` (a user's OneDrive for
Business) is walked as well as a ``documentLibrary``; on the configured host only a
``documentLibrary`` is. A site on any other host is left out and counted
(``sites_other_host``; ``sites_personal`` counts the OneDrive-host sites and
``libraries_personal_planned`` the libraries planned on them). A personal site whose
libraries SharePoint refuses as locked (HTTP 423, a OneDrive held for a removed user,
readable by nobody) is counted (``sites_locked``), never planned and not a gap; a
locked site on the configured host is a gap like any listing failure. The ``exclude`` list (data) names
sites and libraries left out; a library an explicit target already names is left to
that target. A site listing that
fails or is cut, a site whose libraries cannot be listed and a dropped id are gaps of
the run (``discovery.gaps``, each an incomplete bound); a library the capture actor
may not read is planned and its root ends incomplete with the walk's reason. A
library-wide root takes over a narrower root of the same drive captured before:
items it lists move to it and, once its walk listed everything, the narrower root's
walk state is retired (:meth:`SharePointCaptureStore.retire_nested_roots`).

Library classes (``library_security_classes``, :class:`LibraryClass`). The Portal reads
its files with an app-only token, so a restricted library's own read list restricts
nothing for the Workbench either: the employee gate decides on each file's security
class (``operating.doc_metadata_taxonomy.file_security_class``). A scope records the
class of a library beside its targets (by drive id, or by library name on a site or
on every site), and the class is kept per drive (``drive_classes``) and served with
every captured version (``row.library_security_class``). Before a library is walked
its display name is known (discovery lists it; a named target reads it GET-only,
``SharePointReader.library``): a library whose name says it is restricted
(``taxonomy.known_library_class``: Finance, Business Central, Staff Scratch) and
that the scope does not classify is refused, never walked (``restricted_library_
unclassified``, an incomplete bound), and what was captured of it before is served
to no employee (class UNRESOLVED). A named target whose name cannot be read and that
the scope does not classify by drive id is refused for the run.

Columns (``list_item_columns``). A scope may read the Portal-taxonomy columns
(``"portal_taxonomy"``: exactly ``taxonomy.COLUMNS``, the one column list, never repeated
per scope; a list naming a column outside it is refused) for every new version through the
file's own listItem (``SharePointReader.list_item_fields``, GET only), kept on the version
as ``list_item_fields`` (``sharepoint-listitem-fields/v1``, bound to the version's eTag,
with the ``field_names`` requested). A read that fails is counted
(``list_items_unavailable``); the version is then classified by its library alone. A
version's resolved row carries ``portal_metadata`` (``taxonomy.stated_metadata``: what the
Portal states, cited to the listItem; absent and empty columns typed gaps). Nothing is
ever written to SharePoint. Every read (or failed read) stamps the version with the
reader's column-set version (``list_item_columns_version``: ``column_set_version``, the
reader version and the columns it requests). A current version stamped with another one
(read before a reader change, or before any stamp) is re-read once, even when its
listItem is unchanged: after each walk or follow of its root, as long as the run's time
budget lasts (``list_items_reread``), as a new interval of the same version (the earlier
one keeps what was read then; event ``columns_reread``). This holds for every column, not
one in particular.

Reads (all GET, through ``integrations.graph_read.SharePointReader`` and so the one
``live_source_guard`` client): each folder is listed by item id after its canonical
path passed the audience; item permissions are read for every listed item
(``read_permissions``) and kept on the version; a new or changed version's bytes are
downloaded once (bounded, checked against the item size and the source ``sha256Hash``
or ``quickXorHash`` Graph publishes, pinned by SHA-256, content-addressed blobs) and its
text is extracted by the deterministic ``integrations.document_understanding`` path (no
model) for the mention extractor. Bytes over that extractor's 20 MB bound (a scope that
declares a larger cap) are pinned but never handed to it whole (``text_status``
``exceeds_bound``): a container among them (a zip, ``.msg``, ``.eml``) is opened as a
container wherever it is read (``integrations.captured_text.container_members``), each
member within its own bound.

Text (``text_status``; the one text path of captured files,
``integrations.captured_text``). A PDF's text is kept page by page (pages joined by
``ontology.mentions.PAGE_BREAK``), so a mention cites its page
(``sharepoint://...@<eTag>#page=<n>`` resolves to that page's text). A PDF page
without a text layer (a scan) is OCR-read locally (poppler + tesseract, or the
macOS helper; never a network service): ``extracted_ocr``. OCR text is untrusted
source text; only the deterministic identifier grammar turns it into values, and
readers label it unconfirmed. Without a local OCR engine such a file is
``ocr_unavailable`` (counted, and a gap wherever it is served), never silently
textless; a later walk on a host with OCR re-reads its captured bytes (no source
read), as it does for a scanned PDF captured before OCR existed (``no_text``).

Versions (R8). Keyed by ``(driveId, itemId)``; one row per validity interval of a
version, cited ``sharepoint://<drive>/<item>@<eTag>`` (``graph_read.drive_citation``;
``#sha256=<hex>`` names the pinned bytes and resolves to the same row). A new eTag
supersedes the current version (both kept). A version listed at another path with
the same eTag (a move) opens a new interval at the new path, so it is re-gated on
the keys of where it is now. A walk of a root that listed everything (no cap, no
withheld or dropped child, no folder error) reconciles at its end: a current version
under that root the walk did not see is gone from its folder. Each is read once
more by item id (GET, bounded): still under the root (moved during the walk into a
folder the walk had listed already) is captured where it is now, a move, never
removed (re-gated on the keys and item permissions of where it is now at once: a run
whose budget runs out before that capture leaves the root ``incomplete``,
``time_budget``); elsewhere in the drive is ``moved_out_of_scope``, and its
history is re-gated on the keys and item permissions of where it is now; not
readable (deleted, moved where the capture may not look, or the source failing) is
``absent_after_resync`` and its history is hidden from every reader, so no stale
name or path is served from either. Folders of a scope never nest: a nested root
would split one item's attribution between two walks.

Incremental (``full_walk_hours``). A
full walk records the folders it listed (by item id) and, before it starts, the drive's
change-feed cursor (``SharePointReader.drive_delta``, ``token=latest``; read once per
drive and run, and taken by the walk itself when that read failed). Each root keeps its
own feed position (``root_cursors``: the cursor and when it was read): a walk that ends
sets it to the cursor read before its first run, a follow that applied every entry to
the run's new cursor, and a deferred root or a cut follow keeps it. A later run of a
root whose last full walk was complete (or lacked only file bytes) and ended less than
``full_walk_hours`` ago follows the feed: per drive and run one read, from the oldest
position of its following roots, applied to each root whose walked folder is an entry's
parent. An entry whose eTag is the version captured there (not re-shared) is applied
already and read no further, so a root ahead of the oldest reads nothing twice and a cut
follow resumes cheaply, its root still complete. A new or changed file is read again by
item id (``get_item``: canonical path, audience, item permissions) and captured like a
listed one. A captured file the feed lists as deleted is gone from where it was
(``absent_after_resync``, as a walk's reconcile says) and the rest of the feed applies. A
change to the folders themselves is settled by the follow too (Folder changes). A change
the feed cannot settle (a changed file the capture actor may not read or that left the
root, or a folder change that could not be settled) turns that root's run into a full
walk, which reconciles; that walk is the root's own, never a turn in the refreshes' one
shared share, even when its refresh is due too (Scheduling). A
feed that fails (HTTP 410 for a stale position, or unreadable) makes every root that
followed it walk (``feed_unavailable``; one deferred is made due, ``expire_walk``);
the round is then ``full`` with the reason recorded, never silently skipped. A legacy
drive cursor seeds the position of every walked root of its drive (read time unknown:
the oldest). The full walk every ``full_walk_hours`` also re-reads every item's
permissions (the feed reports sharing changes only where Graph honours ``Prefer:
deltashowsharingchanges``).

Folder changes (``integrations.capture_sharepoint_follow``): a new, moved, renamed,
re-shared or deleted folder and a file moved out of the walked folders are settled by
walking only the folders they touched; the root stays complete and follows on.

Walks at once (``_ConcurrentWalks``, ``walk_width``): with a budget, the walks the
scheduler ranks run on up to ``MOST_WALKS`` walker threads at once, each a sibling capture
with its own store connection and slice (its share of the budget left over the walks not
started, divided by how many run at once). How many run at once is never more than half the shared read width,
which halves on every 429/503 and grows back while Graph answers, so a throttled app walks
one root at a time. A walk keeps its position at a folder's end every
``WALK_CHECKPOINT_SECONDS``, so a run killed mid-walk resumes there.

Reading ahead (``integrations.read_width``): a listing reads several children's
permissions and new files' bytes at once on reader threads, as many as Graph's own
throttling allows, still recording and counting them one by one in listing order; a child
read ahead of a cut is neither recorded nor counted.

Permission re-reads (``permission_reread_hours``). The eTag
shortcut skips ``get_item``, which is also the item's permission re-read, so a
permission-only change the feed lists without the sharing annotation would stay stale.
Each root therefore keeps a permission position too (``root_permissions``): a feed
cursor and when it was read, such that every item permission change the feed listed
before it has been re-read. A walk that ends listing everything sets it to its feed
position; a follow that re-read every entry and applied all of them moves it to the
run's new cursor; a follow that used the shortcut leaves it. While it is younger than
``permission_reread_hours`` the shortcut applies. Once it is older, the drive's feed is
read from it (or from an older position) and the root re-reads every file entry by item
id, the eTag-equal ones too (``permissions_reread``), after the changed ones. A re-read
the time budget cuts resumes: its later runs pass over an entry whose permissions were
read at or after its first run's feed read, and when it ends the permission position is
that first run's cursor (a change after it is replayed by the next re-read). So a grant
revoked without the annotation is stale at most that bound plus the runs the re-read
takes (k + 1 for k budgets of entries, like a cut walk). A root with a feed
position but no permission position (a store from before it) walks
(``permissions_unknown``). A change Graph never lists in the feed waits for the full
walk.

Resumable walks (``walk_positions``). A full walk the run's time budget cuts keeps its
position: the folders it has left by item id (breadth first, the cut one first with its
listing's resume point, the page and position of the first child not read, or with the
ids of the children it already holds, so they are not read again; a folder renamed or
moved within the root meanwhile is listed where it is now, one moved out of the root is
left to the reconcile), the gaps it met so far, when its first run started and the
drive's change-feed cursor read before it. The root's next run resumes there
(``full_walk_reason`` ``resumed``), so a root larger than one budget completes over
several runs; until then it is reported partial (reason ``time_budget``, ``cursor``
``walk_position``, ``walk_position`` counts). Every child is captured as soon as its
permissions are read (never without them). A folder of more children than one listing
holds (``LIST_MAX_ITEMS``) is listed on from that resume point, never cut. The walk that
ends is complete only if no run of it met a gap, and only then reconciles, against its
first run's start (what any of its runs saw is not gone). Its feed position is then the cursor read before its
first run, so its next follow carries what changed meanwhile in the folders it walked
in earlier runs, and its next full walk is due ``full_walk_hours`` after it ended.

Refresh walks. The full walk a complete root (or one lacking only bytes) is due again
after ``full_walk_hours`` (``walk_due``) is a refresh: the root keeps its state while it
runs. Until the refresh starts the root keeps following its drive's change feed (decision
2026-12-15-sharepoint-follow-until-refresh: from 12-01 to 12-15 224 of 225 complete
libraries waited for refreshes that never started, following no feed, and captured
nothing new). A refresh is sliced like any walk (Scheduling). A refresh the time budget
alone cuts keeps its position like any cut walk (``refresh`` in it), the root stays
complete (``deferred``; ``estate.roots_refresh_cut``) and stands with the open walks, by
when it became due, ahead of the roots no walk has reached. While it is open its walked
folders are being rebuilt, so the feed is applied only under the folders the refresh
listed again (a new or changed file there is captured each run; anything that needs a
walk, a file under a folder not listed yet, a deletion, is left to the refresh), and the
root's state and feed position stay as they are: a permission revoked or a file deleted
since its last full walk is applied when the refresh ends, and what changed meanwhile is
replayed from the feed position read before the refresh (the eTag-equal entries read no
further). A refresh that meets any other gap, ends, or was
due for another reason (a stale or unknown feed or permission position) records its
outcome like any walk. So complete never reads as fresh: every root carries the age of its last full walk that
listed everything (:meth:`SharePointCaptureStore.full_walk_age`: ``last_full_walk_at``,
``age_hours``, ``refresh_open``), on each root of ``completeness`` and on every answer
that cites a version of it (``resolve`` ``root_full_walk``); the CLI counts the planned
roots by age band (``estate.full_walk_age``: ``fresh`` under ``full_walk_hours``,
``due`` under ``STALE_HOURS``, ``stale``, ``never``) and gives the oldest age in hours.

Scheduling. A run first applies
the change feed to every root that follows it (``capture_mail.schedule_units`` order, the
one rule shared with the mail capture: the oldest feed position first), a root whose
refresh is due among them: a follow reads only what changed, so no walk holds back
another library's new changes. Each follow gets a fair slice of ``FOLLOW_PASS_SHARE`` of
the budget (all of it when no root walks): a follow its slice cuts keeps its root
complete and its feed position, and every entry it applied passes by its eTag next run,
so a long backlog catches up across runs without holding back the follows after it or
the walks. A root marked ``FOLLOW_OPEN`` at a run's start was killed in its follow and
follows again (a follow moves no position and forgets no folder until it ends). Then every root that walks gets a fair share of the
budget left, except that the refreshes share one share between them (the open one first; so at most one library at a time has an open refresh, and the others follow their
feeds until their turn; once no walk is cut, what is left starts the refreshes still
waiting), in this order (:meth:`SharePointCapture._walk_rank`): open walks (a cut
refresh or a cut first walk) the one due longest ago first, walks not started yet (a
first walk, a walk a change the feed cannot settle forces, a due root that could not
follow its feed this run: no position, its feed refused or unread, permissions unknown),
refreshes not started yet (the root walked longest ago first; each of their roots
followed its feed this run), then roots with a terminal reason (``not_visible``,
``source_error:http_403``). The first pass spends at most ``FIRST_WALK_PASS_SHARE`` of
the budget left when it begins (only the open walk due longest ago resumes with at least
``ROOT_SLICE_MIN_SECONDS``, so a root larger than one budget completes within bounded
runs): each walk's slice is its share of the budget left above that reserve, with no
floor (a 20 s floor gave each first large root of a 224-root estate three times its
share and left 78 roots after them unreached, live 2026-10-18T09:46Z at dabe69ce3), so
what a small root leaves goes to the walks after it and the first pass reaches every
root. A walk its slice cuts keeps its position like any cut walk. A slice cuts its walk
only once that slice moved it on (read a child or ended a folder), so a slice shorter
than one listing does not cut the walk where the last one did, every pass and every run;
it cuts inside a listing (the resumed walk lists the folder again and skips the children
it holds), never only between folders (one listing's files ran 224 s past its slice
live, b38701bd1 at 2026-10-18T10:41Z). Once every walk had its slice, the budget left
goes to the walks slices cut, the one with the
fewest folders left first (the nearest its end as far as the walk knows), round after
round, each at least
``ROOT_SLICE_MIN_SECONDS`` (at most ``ROOT_PASSES_MAX`` rounds), each resuming from its
stored position (one root result: the counts of every slice, ``walk_slices``). No walk
is exempt from its share: a refresh is sliced too (until 12-15 it ran on the run's whole
budget, and new daily refreshes waited behind never-finished first walks, so neither
finished), so no single long walk, refresh or first walk, holds the queue. A root that
followed its feed and whose walk the budget did not reach is ``deferred`` with
``walk_deferred`` (why it was due); a root that followed and then walked has one result,
``followed``, with the counts of both. A
root the time budget reaches before
reading anything is deferred (``deferred``): nothing of it is read or written, so a
complete root stays complete with its walked folders and feed position; a terminal
reason stays, and any other root is cut (``time_budget``). A target and a run are
complete only when no root was deferred; the estate report types every root the
budget cut by root class (``estate.roots_budget_cut_by``: ``unreached``, ``start_cut``,
``walk_cut``, ``finish_cut``; :func:`budget_cut_causes`). A transient download failure (``URLError``, a
timeout, a body cut short) is retried once while the budget lasts
(``SharePointReader.get_content`` ``may_retry``); a second failure leaves the file
``unavailable:<detail>``, counted (``contents_unavailable``) and retried by a later run.

Named items first (``named_items``; ``--named-originals``: every item a case original
under ``<state-dir>/case-originals`` names, ``integrations.case_original_receipts
.sharepoint_items``). A cold walk of the estate takes days, and a captured original is
served only through its item's current captured version
(``operating.captured_originals``), so a run first captures the named items, before any
root, within ``NAMED_PASS_SHARE`` of the budget left (:meth:`SharePointCapture
._named_pass`). Only an item of a drive the run planned is read (the scope, discovery's
site and library exclusions, library classes and the people exclusion already decided
which drives those are: an excluded person's OneDrive is never planned, so none of its
items is read); any other is ``out_of_scope``, with no GET. A planned one is read by id
(``get_item``: metadata and item permissions, as the change feed reads a changed file;
children never), and only when its path lies under one of its drive's planned roots is
it recorded, by the walk's own per-file step (:meth:`_capture_file`: the same version
row, item permissions, bytes, text and listItem columns); else ``outside_root``, nothing
written. An item held as current and seen within ``permission_reread_hours`` is not
read again, so the pass is idempotent and a cut pass resumes with the items not held
first. No root status, walk position, walked folder or feed position is touched: the
walk that later lists such an item finds its version captured (``unchanged``). Every
named item ends in one typed outcome (``named_items.outcomes``: ``captured``,
``unchanged``, ``held_fresh``, ``out_of_scope``, ``outside_root``, ``not_visible``,
``not_found``, ``not_file``, ``source_error:<detail>``, ``time_budget``,
``store_full``, ``invalid``, ``not_recorded``, ``over_bound``); the failures by item stay
on the capture (``named_failures``), never printed.

Complete means every listed item reached a terminal outcome. A file whose bytes are
captured is one; so is a file over ``max_content_bytes`` (``exceeds_cap``): its
metadata, size, item permissions and version are captured, its content is skipped on
purpose and recorded as such (counted apart as ``content_exceeds_cap``, labelled
wherever it is served), so it does not leave the root incomplete. A metadata-only capture
(``read_content=False``; ``operating.file_clearance_check``, which reads only metadata,
permissions and eTags) sends no content GET and records each new file's content
``skipped_metadata_only`` (counted ``contents_skipped``): never captured bytes. Its root
ends ``incomplete`` with reason ``content_not_read`` (``completeness``: not
``complete``, ``metadata_complete`` only; ``content_skipped`` per root), is never stamped
walked nor pruned, and a later content capture of the same store reads the skipped bytes
(``degraded``). Incomplete, never
absent: a listing cut at a cap, a child withheld from the capture actor, a folder or
depth bound, a source error, and every current file whose bytes could not be read
(``unavailable:<detail>``, retried by later runs) keep the root ``incomplete`` with the
reason. Such a file is still a captured version (its metadata), never dropped. A root
whose only gap is such bytes (``content_incomplete``, listed to the end) is an incomplete
source: the estate report names it apart from walk gaps (``estate.roots_incomplete_source``,
``estate.contents_unavailable`` by detail; every root reason in ``estate.root_gaps``).

Storage: ``<state-dir>/sharepoint-capture/`` (SQLite + ``blobs/sha256/``), private
modes; the state directory must lie outside every git work tree. The store is bounded by
its disk: a blob that would take the blobs' file system below its floor
(``integrations.disk_line``, the one floor table) ends its root ``store_full``;
``--max-store-bytes`` sets an explicit bound instead (tests, a scratch copy). Originals
already read are dropped (each run's first step settles any the capture could not drop
when it read them). Each root keeps the bytes of its last complete capture
only: once a full walk captured everything, the bytes and text of every version under
it superseded before that walk started are dropped (``pruned``; a version superseded
during it keeps its bytes until the next complete walk,
:meth:`SharePointCaptureStore.prune_superseded`, ``contents_pruned``); the version's
metadata, permissions, digest and interval stay. Compact storage (live 2026-10-27: the
store held 4 GB, mostly originals kept after their text was read), as the mail store's
(``integrations.capture_mail``, Storage): texts are kept zlib-compressed; an original over
``DROP_ORIGINALS_ABOVE`` (256 KiB) is dropped once its text is kept and every reading a
reader makes of it is kept in its ``.dropped`` form with its quickXorHash
(:meth:`SharePointCaptureStore.settle_original`), so resolve, the typed fields and the
mention documents read the same text; its version keeps its SHA-256 pin, item id and
eTag, the refetch handle (:meth:`SharePointCaptureStore.refetch_original`: one guarded
GET, returned only when it hashes to the pin, never stored). Kept: small originals,
containers, bytes that are their own text, and originals a pending OCR still needs.
``python3 -m integrations.capture_sharepoint compact --state-dir D [--defer-ocr]``
compacts a store captured before (holding the host's cycle lock); ``--defer-ocr`` drops
pending scans too (``ocr_deferred``: the text layer is the reading, a named gap), and a
later walk on a host with OCR re-fetches each one, OCR-reads it and drops it again.
Without ``--state-dir``
the CLI keeps its store in the host's state directory (:func:`default_state_dir`:
``$PLX_WORKBENCH_STATE_DIR/sharepoint-capture-check`` when set, else under
``$XDG_STATE_HOME`` or ``$HOME/.local/state``; ``storage.state_base`` says which; the
pattern of ``capture_teams`` and ``eval.heldout``), so the estate check's resumable walks
carry on into its next daily run (``storage.host_state``, ``storage.carried``) where that
directory persists.

Scope not finished (``incomplete_scope``, the CLI over a scope of fixed targets). A root
the last run left incomplete is listed by target id and root ordinal with its typed
reasons, never counted complete (``ok`` stays false). ``resumable``: the time budget cut
it, so the next run carries on from its stored walk position. A fresh ``--state-dir``
(the verifier's ``{tmp}``) is gone when the check ends, so a root larger than one budget
can never finish there: ``--state-name NAME`` keeps the store as
``<host state base>/sharepoint-capture-check-NAME/live`` (``state_base``
``workbench_state_dir`` is kept between the verifier's daily runs), and the cut root
resumes in the next daily run. Kept is observed, never inferred from the base: an
entry is ``persisted`` only when this invocation found the store a previous one left
(``storage.carried``). Where it did not, a run cut by the time budget alone names
``later_ask`` live-host-persistent-state-dir and ``blocked_upstream`` carries one part
per cut root (or discovery gap), the verifier's blocked with the progress shown; a cut
over a carried store, or any other reason, stays a typed fail (one rule for every
capture: ``capture_mail.budget_cut_block``). The count of roots never hides:
``summary.roots_complete`` stays below ``summary.roots``.

Estate progress (``estate.progress``, the CLI over an estate scope). Before its runs and
after them it reads the store: ``roots_complete`` (``summary.roots_complete``) must not
fall (``roots_complete_not_falling``), and ``roots_unvisited``, the roots the last run
planned that no walk has reached (none ended, none holds a position), must fall until
none is left (``roots_unvisited_falling``).

CLI (credentialed live check; prints counts, booleans and enums only, never names,
paths, ids or content)::

    python3 -m integrations.graph_read sharepoint-capture --state-dir D \\
        --scope integrations/sharepoint_capture_scope.json \\
        --live-audience examples/sharepoint_capture_audience.live-check.json --runs 2

With ``--registry ontology/source_registry.json`` an estate run also names every site the
registry's ``sharepoint`` ``site`` entries name, by outcome, with the typed reason of each
one not captured (``registry_sites``; names already committed there), so the source
registry can credit them (:func:`registry_site_outcomes`).
``registry_sites.readback`` adds, per site, counts and a reason code only
(:func:`registry_site_readback`): libraries planned, items listed, items read, items
withheld and, when none was read, ``no_access``, ``empty_site``, ``not_in_scope``,
``not_walked`` or ``source_error``; a site walked whole that holds no file is
``unexercised`` (:func:`credit_readback`), never ``captured``.

Live-unverified until live check ``capture.sharepoint`` passes; the estate
(``--scope integrations/sharepoint_estate_scope.json``) until
live check ``capture.sharepoint_estate`` passes.
"""

from __future__ import annotations

import argparse
from collections import Counter, deque
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import itertools
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import threading
import time
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from integrations import cpu_budget
from ontology.mentions import cited_page, is_paged_file
from ontology.types import Actor

from operating import doc_metadata_taxonomy as taxonomy

from . import live_source_grammar as grammar
from . import people_exclusion
from .read_width import MOST as MOST_READS, START as START_READS, ReadWidth
from .capture_sharepoint_walks import MOST_WALKS, ConcurrentWalks as _ConcurrentWalks
from .capture_mail import (DROP_ORIGINALS_ABOVE, MailCaptureStore,
                           budget_cut_block, keep_store_modes, private_mode)
from .capture_mail_scope import CaptureError, assert_outside_git, check_state_dir
from .capture_mail_standing import (COMPLETE, FRONTIER, PENDING, PERSISTENT_STATE_ASK, TERMINAL,
                                    schedule_units, terminal_reason)
from .captured_text import (COMPRESSED_SUFFIX, DROPPED_SUFFIX, OCR_DEFERRED,  # noqa: F401
                            OCR_FAILED, OCR_NO_TEXT, OCR_UNAVAILABLE, TEXT_BINARY, TEXT_EXTRACTED,
                            TEXT_OCR, TEXT_READ, TEXT_UNREAD, UNTYPED_OCR_FAILURES, blob_path,
                            capture_text, captured_text, file_type, inflate, member_view,
                            ocr_digest, read_blob, read_dropped, reading_key, readings_of,
                            split_member, write_dropped)

def _fsync_dir(path: Path) -> None:
    """A directory's entries (a rename, an unlink) made durable."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


# a kept original is stored compressed only when that saves at least this share of it
# (storage plumbing, not meaning: JPEG, PDF and Office files rarely shrink by 10%)
ORIGINALS_MIN_SAVING = 0.10
from .text_formats import terminal_class
from .capture_store import (BLOB_FILE_MODE, SourceKind, blob_dir_mode,
                            register_source_kind, sqlite_bytes, checkpoint, wal_journal)
from .live_source_guard import MAX_CONTENT_BYTES as MAX_DOWNLOAD_BYTES
from .live_source_guard import (LiveSourceAudience, NotVisible, SourceNotFound,
                                SourceUnavailable, parse_handle, q, tenant_download_hosts,
                                unavailable_detail)
from operating import declared_schema as _schemas
from operating.declared_schema import capture_sharepoint as _CAPTURE_SHAREPOINT
from .capture_sharepoint_scope import (
    CaptureScope, CaptureTarget, _in_root, MAX_CONTENT_BYTES, MAX_DECLARED_CONTENT_BYTES,
    PERMISSION_REREAD_HOURS, _under)
from .capture_sharepoint_report import (
    blocked_scope, BUDGET_CUT_CAUSES, CAPTURE_PRINCIPAL, CHECK_STATE, credit_readback,
    folder_only_audience, NO_ACCESS_GAPS, registry_site_names, _report_run, _root_reasons, _spread,
    STATE_NAME, state_name_dir)


STORE_DIR = "sharepoint-capture"
DB_FILE = "capture.db"
LINEAGE = "sharepoint"
SCHEME = "sharepoint"
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SCOPE = REPO_ROOT / "integrations" / "sharepoint_capture_scope.json"
# The store's bound by default: the disk it lives on, down to the shared disk floor
# (``integrations.disk_line``; ``SharePointCaptureStore.room``). 12-18: a fixed 50 GB bound
# (MAX_STORE_BYTES) stopped every library's capture at 18:08 UTC ("CaptureError", 0 of 232
# current) while 26 GB of it were originals already read. ``--max-store-bytes`` still sets
# an explicit bound for one run (tests, a scratch copy); none is the default.
MAX_STORE_BYTES = None
STALE_HOURS = 7 * 24   # a root's last full walk older than this reads ``stale`` (CLI)
LIST_PAGE_SIZE = 200
LIST_MAX_PAGES = 50
LIST_MAX_ITEMS = 5000
# SharePointReader bound per listing: every item a listing may hold, so each listed item's
# permissions are read (a lower bound left items of a large folder without them and the
# root incomplete, ``acl_read_bound``); the run's time budget bounds the walk instead,
# asked before every item's permission read (``SharePointReader.list_folder`` ``stop``).
MAX_ACL_READS = LIST_MAX_ITEMS
# The CLI's offline read-back bound (``SharePointCaptureStore.index``): an index cut there
# is ``resolve_check.index_truncated`` and the check is never ok over it.
INDEX_LIMIT = 100_000
REPAIRS_PER_ROOT = 100
# The text re-read of originals already held (or of a type classified by its name alone)
# reads no source: it is bounded per root and call by the work only (a read and a stored
# text), not by the 100 downloads REPAIRS_PER_ROOT allows. At 100 a root a round the
# 2026-11-10 generation had reached 38 of 2,225 .xml files in four days.
REREAD_STORED_PER_ROOT = 1000
REREAD_NAMED_PER_ROOT = 5000
# A text re-read whose refetch fails for that file alone is tried again after
# REREAD_BACKOFF_HOURS * 2**(tries - 1) and, after REREAD_MAX_ATTEMPTS tries, recorded as
# a named gap (``SharePointCaptureStore.reread_gaps``), never retried forever.
REREAD_BACKOFF_HOURS = 6
REREAD_MAX_ATTEMPTS = 5
# A 5xx (or a cut-off download) on one file's refetch is that file's own failure when
# other downloads of the run succeed; REREAD_OUTAGE_STREAK such failures in a row with no
# download succeeding between them say the source as a whole is out
# (:meth:`SharePointCapture._reread_stale`).
REREAD_OUTAGE_STREAK = 3
# Worker threads that extract the text (OCR included) of a walk's new files while the walk
# reads the next ones (:class:`_Extraction`); 1: inline. Every source read stays on the
# walking thread, one request at a time, through the one guarded client.
# Started by the ingest host: at most this child's share of the host's extraction
# budget (``integrations.cpu_budget``).
EXTRACT_WORKERS = cpu_budget.cap(max(1, min(4, (os.cpu_count() or 1) - 1)))
# OCR never runs past the run's time budget (live 2026-10-27: a run whose walk was cut
# while three scans were being OCR-read waited for them, past the host's grace, was
# killed, and reported nothing). A file's OCR starts only while at least this much of the
# budget is left (the OCR's own whole-document deadline and a margin); later in the run
# its text layer is recorded at once (``ocr_pending``, bytes pinned) and its scanned pages
# are OCR-read from the captured bytes by a later walk of its root (:meth:`_reextract`).
OCR_RESERVE_SECONDS = 330.0
# The most of the budget left a walk spends first on those pending OCR reads.
REEXTRACT_SHARE = 0.25
# The longest Retry-After a run without a time budget waits once (:meth:`_throttled`);
# a budgeted run waits only what ends before its root's slice and its deadline.
RETRY_AFTER_MAX_SECONDS = 120
# The estate discovery's listings (the site listing, each site's library listing) wait out
# the source's own Retry-After on a 429 or 503 (:meth:`_listing`): at most this many waits
# a run, each at most this long and ending before the run's deadline. The transport's own
# backoff is capped at seconds, and a site listing it gives up on plans no root at all
# (11-19: Graph throttled ``getAllSites``; four runs in a row planned 0 of 230 roots).
DISCOVERY_WAITS = 3
DISCOVERY_RETRY_AFTER_MAX_SECONDS = 300
# The wait for a 429 or 503 that names no usable Retry-After (Graph's guidance: back off).
DISCOVERY_DEFAULT_WAIT_SECONDS = 60
FIRST_PASS_SHARE = 0.5   # the most of the budget left a run's retry-first pass spends
# Named items (module docstring, Named items first): the most of the budget left the pass
# spends, the most items one run names, and the outcomes it types per item.
NAMED_PASS_SHARE = 0.5
# The most of the run's budget its first step spends settling read originals the store still
# holds (``SharePointCaptureStore.settle_backlog``); the rest resumes next run (``left``).
SETTLE_PASS_SHARE = 0.1
MAX_NAMED_ITEMS = 20_000
NAMED_OUTCOMES = ("captured", "unchanged", "held_fresh", "out_of_scope", "outside_root",
                  "invalid", "not_visible", "not_found", "not_file", "time_budget",
                  "store_full")
# The most of the walk budget (what is left when the first walk starts) the first pass
# over every root spends (module docstring, Scheduling): the rest resumes the walks its
# slices cut.
FIRST_WALK_PASS_SHARE = 0.5
# The most of a run's budget (what is left when the follows begin) the change-feed follows
# spend, each following root a fair slice of it (what one leaves goes to those after it): a
# library with a long feed backlog catches up across runs, never holding back the follows
# after it or the walks.
FOLLOW_PASS_SHARE = 0.5
# The reason a root carries while its follow runs: a root still marked so at the next run
# was killed in its follow, and follows again (``_full_walk_due``).
FOLLOW_OPEN = "follow_open"
# A follow's folder changes, settled as a walk of the run (capture_sharepoint_follow).
FOLDER_CHANGE = "folder_change"
# A resumed walk's least slice on the run's later passes (every root visited by then).
ROOT_SLICE_MIN_SECONDS = 20.0
# The run's passes over the roots its slices cut (the first pass over every root aside).
ROOT_PASSES_MAX = 16
# A walk keeps its position at the end of the first folder after this many seconds since
# the last (``_walk``), so a killed run loses at most about this much of a walk.
WALK_CHECKPOINT_SECONDS = 120.0
# The listItem reader's version: raise it when the way a column is read or kept changes,
# so every version read before is re-read once (``column_set_version``).
LIST_ITEM_READER_VERSION = 1
TIME_BUDGET = "time_budget"      # a root left when the run's time budget was spent
EXPIRED_WALK = "0001-01-01T00:00:00.000000Z"   # a last full walk that is due again at once
# A root whose walk listed everything but some current files' bytes the source did not
# serve (``unavailable:<detail>``, retried every run): an incomplete source, not a walk gap.
CONTENT_INCOMPLETE = "content_incomplete"
INCOMPLETE_SOURCE = frozenset({CONTENT_INCOMPLETE})
CAPTURED = "captured"
EXCEEDS_CAP = "exceeds_cap"
# Typed status for non-text binary files (video, installers, design/database/archive binaries):
# stored without downloading bytes; never an over-cap cut (ASK-GENIE §20 #7).
NOT_TEXT = "not_text"
# File extensions that carry no extractable text (derived from text_formats.BINARY_SUFFIXES
# plus non-text video, disk-image, installer and raw-photo formats; never PDF, Office, zip,
# text or OCR-readable scan images).
NOT_TEXT_SUFFIXES = frozenset(
    (".mkv", ".wmv", ".webm", ".m4v", ".flv", ".dmg", ".pkg", ".apk", ".ipa", ".img",
     ".vhd", ".vmdk", ".tar", ".bz2", ".xz", ".raw", ".cr2", ".nef", ".dng", ".eps",
     ".indd"))


class _DiskRefused(RuntimeError):
    pass


class _DiskHeadroom:
    """Layer-safe disk floor guard for streaming SharePoint downloads (no upward import into
    ``operating``). Checks free space every ``BLOCK`` bytes against the configured floor."""

    BLOCK = 64 * 1024 * 1024
    GB = 1024 ** 3

    def __init__(self, path: str | Path, floor_gb: float | None = None) -> None:
        p = Path(path)
        while not p.exists() and p != p.parent:
            p = p.parent
        self.path = str(p)
        if floor_gb is None:
            from .disk_line import disk_floor_bytes
            self.floor_bytes = disk_floor_bytes(self.path)
        else:
            self.floor_bytes = int(max(0.0, floor_gb) * self.GB)
        self._until = 0

    def room(self, written: int) -> None:
        if written < self._until:
            return
        import shutil
        free = shutil.disk_usage(self.path).free
        if free - self.floor_bytes < self.BLOCK:
            raise _DiskRefused(f"disk below floor on {self.path}")
        self._until = written + self.BLOCK // 2

    def release(self) -> None:
        pass


def is_non_text_file(record: Mapping[str, Any]) -> bool:
    """Whether ``record`` is a known non-text binary kind (video, executable, PSD/AI/PBIX,
    installer, disk image, font, database) that holds no searchable text by nature."""
    from .text_formats import BINARY_SUFFIXES, _suffix
    name = record.get("name") or record.get("path") or ""
    if not isinstance(name, str) or not name:
        return False
    suf = _suffix(name)
    return bool(suf) and (suf in BINARY_SUFFIXES or suf in NOT_TEXT_SUFFIXES)


# Extractable business-document extensions allowed a higher byte cap (up to
# MAX_DOWNLOAD_BYTES = 100 MB) when a production base cap (>= 10 MB, e.g. 20 MB in scope
# JSON) is configured, while binary media (.mp4, .mov, .psd, .bmp, etc.) stays at the base
# cap. Explicit small test caps (< 10 MB) are respected verbatim.
EXTRACTABLE_DOC_SUFFIXES = frozenset((".pdf", ".xlsx", ".xls", ".docx", ".pptx"))
EXTRACTABLE_DOC_MAX_CONTENT_BYTES = MAX_DOWNLOAD_BYTES
_DOCUMENT_CAP_THRESHOLD = 10_000_000


def is_extractable_document(record: Mapping[str, Any]) -> bool:
    """Whether ``record`` is an extractable business document (PDF/Office) eligible for
    the selective higher document byte cap."""
    from .text_formats import _suffix
    name = record.get("name") or record.get("path") or ""
    return isinstance(name, str) and bool(name) and _suffix(name) in EXTRACTABLE_DOC_SUFFIXES


# Repair priority tiers for degraded current versions:
#   0: transient failures (http_429, http_5xx, http_408, unclassified, item_changed,
#      timeout, throttle_hold, urlerror, connection_reset) and metadata-only skips
#   1: other unavailable statuses (e.g. http_403, not_visible)
#   2: persistent content_mismatch (never allowed to head-of-line starve tier 0/1)
#   3: exceeds_cap (when uncapped or eligible for selective document cap recovery)
_TRANSIENT_DEGRADED = frozenset({
    "skipped_metadata_only",
    "unavailable:http_429", "unavailable:retried.http_429",
    "unavailable:http_408", "unavailable:retried.http_408",
    "unavailable:unclassified", "unavailable:retried.unclassified",
    "unavailable:item_changed", "unavailable:retried.item_changed",
    "unavailable:timeout", "unavailable:retried.timeout",
    "unavailable:throttle_hold", "unavailable:retried.throttle_hold",
    "unavailable:urlerror", "unavailable:retried.urlerror",
    "unavailable:connection_reset", "unavailable:retried.connection_reset",
})

_DEGRADED_TIER_SQL = (
    "CASE "
    "WHEN content_status = 'skipped_metadata_only' "
    "  OR content_status IN ('unavailable:http_429', 'unavailable:retried.http_429', "
    "     'unavailable:http_408', 'unavailable:retried.http_408', "
    "     'unavailable:unclassified', 'unavailable:retried.unclassified', "
    "     'unavailable:item_changed', 'unavailable:retried.item_changed', "
    "     'unavailable:timeout', 'unavailable:retried.timeout', "
    "     'unavailable:throttle_hold', 'unavailable:retried.throttle_hold', "
    "     'unavailable:urlerror', 'unavailable:retried.urlerror', "
    "     'unavailable:connection_reset', 'unavailable:retried.connection_reset') "
    "  OR content_status LIKE 'unavailable:http_5%' "
    "  OR content_status LIKE 'unavailable:retried.http_5%' THEN 0 "
    "WHEN content_status LIKE 'unavailable:%content_mismatch%' THEN 2 "
    "WHEN content_status = 'exceeds_cap' THEN 3 "
    "ELSE 1 END"
)


def _degraded_tier(status: str | None) -> int:
    s = status or ""
    if s in _TRANSIENT_DEGRADED or s.startswith(("unavailable:http_5", "unavailable:retried.http_5")):
        return 0
    if s.startswith("unavailable:") and "content_mismatch" in s:
        return 2
    if s == EXCEEDS_CAP:
        return 3
    return 1
# A file a metadata-only capture (``SharePointCapture(read_content=False)``) recorded
# without reading its bytes: terminal for that capture, a gap a content capture fills.
CONTENT_SKIPPED = "skipped_metadata_only"
# A root a metadata-only capture listed to the end whose current files' content it skipped:
# never content-complete (``completeness``), never pruned or stamped walked.
CONTENT_NOT_READ = "content_not_read"
PRUNED = "pruned"   # bytes and text of a version superseded before its root's last full walk
# Removal reasons of a version gone from the scope (reconcile_root).
ABSENT = "absent_after_resync"
MOVED_OUT = "moved_out_of_scope"
_UNAVAILABLE = "unavailable:"
# A site's library listing answered HTTP 423 Locked (``unavailable_detail``).
LOCKED_DETAILS = frozenset({"http_423", "retried.http_423"})
# Transient folder-listing failures during a resumable walk: pause at the current folder
# (keeping it at queue[0] without poisoning walk_positions.reasons) instead of dropping
# the folder subtree and discarding a multi-day walk at completion.
TRANSIENT_WALK_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
TRANSIENT_WALK_DETAILS = frozenset({
    "http_408", "http_429", "http_500", "http_502", "http_503", "http_504",
    "timeout", "throttle_hold", "urlerror", "connection_reset",
})


def _is_transient_walk_error(exc: BaseException) -> bool:
    """Whether ``exc`` is a transient throttle/timeout/5xx failure during a folder walk."""
    if getattr(exc, "throttle_hold", False):
        return True
    if getattr(exc, "http_status", None) in TRANSIENT_WALK_STATUSES:
        return True
    detail = unavailable_detail(exc) if isinstance(exc, SourceUnavailable) else None
    if not detail:
        return False
    return any(part in TRANSIENT_WALK_DETAILS for part in detail.split("."))
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
# Fields of a listed drive-item record kept on a version (graph_read.SharePointReader
# ._record); the source ACL and resource keys are kept beside it, never in it.
RECORD_FIELDS = ("drive_id", "id", "etag", "ctag", "path", "name", "size", "mime_type",
                 "source_hashes", "created_at", "last_modified", "last_modified_by",
                 "original_url")


def _drive_path(parts: Sequence[str]) -> tuple[str, ...]:
    if isinstance(parts, (str, bytes)) or len(parts) != 2 \
            or not all(isinstance(p, str) for p in parts):
        raise ValueError("drive_path_invalid")
    if not grammar.TYPES["drive_id"].valid(parts[0]) or not grammar.TYPES["item_id"].valid(
            parts[1]):
        raise ValueError("drive_path_invalid")
    return parts[0], parts[1]


# The SharePoint source kind in the capture registry (integrations/capture_store.py):
# ``sharepoint://<drive id>/<item id>``, audience unit ``sharepoint:<drive>`` (the C0
# audience_key). Like mail it keeps its own versioned store; readers are re-gated per
# item on the path keys and item permissions recorded at capture, never on the drive
# resource alone.
SHAREPOINT_KIND = register_source_kind(SourceKind(
    name="sharepoint", scheme=SCHEME, path_parts=2, canonical_path=_drive_path,
    unit=lambda path: f"sharepoint:{path[0]}", resources=lambda path: (f"sharepoint:{path[0]}:/",),
    key=lambda path: {"drive_id": path[0], "id": path[1]}))


# The drive types an estate discovery walks on the OneDrive host (Graph: a user's OneDrive
# for Business drive is "business"; a library added to it is "documentLibrary").
PERSONAL_DRIVE_TYPES = ("business", "documentLibrary")


# The hosts whose sites an estate discovery walks: the configured SharePoint host and its
# tenant's OneDrive (``-my``) host, the two download hosts the guard admits; the guard's one
# derivation (``GuardedTransport.download_hosts`` uses it too), never a second copy.
estate_hosts = tenant_download_hosts


def _depth_below(path: str, root: str) -> int:
    """How many folders ``path`` lies below ``root`` (the root itself: 0), as a walk
    counts a folder's depth."""
    parts = [p for p in path.split("/") if p]
    return len(parts) - len([p for p in root.split("/") if p])


def store_exists(state_dir: str | Path) -> bool:
    """Whether a SharePoint capture store exists under ``state_dir`` (nothing is created)."""
    return (Path(state_dir).expanduser() / STORE_DIR / DB_FILE).is_file()


def version_handle(drive_id: str, item_id: str, etag: str) -> str:
    """``sharepoint://<drive>/<item>@<eTag>`` (``graph_read.drive_citation`` spelling)."""
    return f"{SCHEME}://{q(drive_id)}/{q(item_id)}@{q(etag)}"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(moment: datetime) -> str:
    """Fixed-width UTC text, so recorded/superseded times compare as strings."""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _keys(drive_id: str, path: str, is_folder: bool) -> list[str]:
    """Every audience key an item answers to (``SharePointReader.resources``)."""
    keys = [f"sharepoint:{drive_id}:{path}"]
    if is_folder and path != "/":
        keys.append(f"sharepoint:{drive_id}:{path.rstrip('/')}/")
    return keys


def _page_number(value: Any) -> int | None:
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,3}", value):
        return int(value)
    return None


# ------------------------------------------------------------------ scope


# ------------------------------------------------------------------ store

STORE_SCHEMA_VERSION = "1"
_CONTENT_COLUMNS = ("content_status", "content_sha256", "text_status", "text_sha256")


def _parsed_acl(text: str, held: dict[str, Any] | None) -> Any:
    """``json.loads(text)``, kept in ``held`` (when given) by its text: the decision
    reads it only, so one parse serves every item recording the same permissions."""
    if held is None:
        return json.loads(text)
    found = held.get(text)
    if found is None:
        found = held[text] = json.loads(text)
    return found


class SharePointCaptureStore:
    """The capture store under ``<state_dir>/sharepoint-capture`` (module docstring).

    The store's disk bounds it (``disk_line.room_bytes`` of the blobs' file system, its
    floor kept); ``max_store_bytes`` (SQLite file plus blobs) bounds it instead when given.
    A blob past the bound raises ``CaptureError("store_full")`` and the root stops
    ``incomplete``. Each root keeps the
    bytes of its last complete capture only (:meth:`prune_superseded`).

    ``people``: the people guard a member citation's carried mail is decided with
    (DOC-008); None: the process environment's, read again when it changes."""

    people: Any = None

    def __init__(self, state_dir: str | Path, *, clock: Callable[[], datetime] = _now,
                 max_store_bytes: int | None = MAX_STORE_BYTES) -> None:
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
        keep_store_modes(self.path)   # before SQLite makes -wal/-shm from the store's mode
        self.db = sqlite3.connect(self.path, timeout=30)
        self.db.row_factory = sqlite3.Row
        wal_journal(self.db)
        keep_store_modes(self.path)   # a new store and its WAL, just made under the umask
        _schemas.apply(self.db, _CAPTURE_SHAREPOINT)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO meta VALUES ('schema_version', ?)",
                            (STORE_SCHEMA_VERSION,))
        version = self.db.execute("SELECT value FROM meta WHERE key='schema_version'"
                                  ).fetchone()[0]
        if version != STORE_SCHEMA_VERSION:
            self.db.close()
            raise CaptureError("store_schema_outdated")
        # Compact storage (module docstring, Storage): additive columns, so a reader of
        # schema version 1 reads either layout.
        have = {r[1] for r in self.db.execute("PRAGMA table_info(blobs)")}
        with self.db:
            for column in ("dropped_at TEXT", "stored_bytes INTEGER", "kept_plain_at TEXT",
                           "kept_reason TEXT"):
                if column.split()[0] not in have:
                    self.db.execute(f"ALTER TABLE blobs ADD COLUMN {column}")
            # settling an original reads its versions by content (settle_original,
            # settle_backlog): by index, not a scan of every version
            self.db.execute("CREATE INDEX IF NOT EXISTS items_by_content ON "
                            "items(content_sha256)")
            self.db.execute("CREATE INDEX IF NOT EXISTS items_by_text ON items(text_sha256)")

    def _reopen(self) -> None:
        self.db = sqlite3.connect(self.path, timeout=30)
        self.db.row_factory = sqlite3.Row
        wal_journal(self.db)

    @classmethod
    def open_read_only(cls, state_dir: str | Path, *, timeout: float = 5.0,
                       any_thread: bool = False) -> "SharePointCaptureStore":
        """The store opened only to read it (a host serving captured files): nothing is
        created or written; a missing store or another schema version raises. ``timeout``:
        seconds a read waits for a writer's lock (SQLite's busy timeout). ``any_thread``:
        the connection may be used from another thread than the one opening it (one
        thread at a time: the caller hands it over)."""
        store = cls.__new__(cls)
        store.root = Path(state_dir).expanduser().resolve() / STORE_DIR
        store.blobs = store.root / "blobs" / "sha256"
        store.path = store.root / DB_FILE
        store._clock, store.max_store_bytes = _now, None
        if not store.path.is_file():
            raise CaptureError("store_missing")
        store.db = sqlite3.connect(store.path.as_uri() + "?mode=ro", uri=True, timeout=timeout,
                                   check_same_thread=not any_thread)
        store._read_only = True
        store.db.row_factory = sqlite3.Row
        try:
            version = store.db.execute(
                "SELECT value FROM meta WHERE key='schema_version'").fetchone()
        except sqlite3.Error:
            version = None
        if version is None or version[0] != STORE_SCHEMA_VERSION:
            store.db.close()
            raise CaptureError("store_schema_outdated")
        return store

    def __repr__(self) -> str:
        return "SharePointCaptureStore()"

    def close(self) -> None:
        """Close the connection; a writer first checkpoints its WAL (no wait:
        ``capture_store.checkpoint``)."""
        if not getattr(self, "_read_only", False):
            checkpoint(self.db)
        self.db.close()

    def now(self) -> str:
        return _stamp(self._clock())

    # ---------------------------------------------------------------- blobs

    def store_bytes(self) -> int:
        blobs = self.db.execute("SELECT COALESCE(SUM(COALESCE(stored_bytes, bytes)), 0) "
                                "FROM blobs").fetchone()[0]
        return sqlite_bytes(self.db) + blobs

    def store_full(self) -> bool:
        if self.max_store_bytes is not None:
            return self.store_bytes() >= self.max_store_bytes
        from .disk_line import room_bytes
        return room_bytes(self.blobs) <= 0

    def _room_for(self, size: int) -> None:
        """``size`` more bytes fit: under an explicit ``max_store_bytes``, else above the
        shared disk floor of the store's disk (``disk_line.room_bytes``). Refused
        ``store_full`` either way (the root stops ``incomplete``, as before), never written."""
        if self.max_store_bytes is not None:
            if self.store_bytes() + size > self.max_store_bytes:
                raise CaptureError("store_full")
            return
        from .disk_line import room_bytes
        if room_bytes(self.blobs) < size:
            raise CaptureError("store_full")

    def put_blob(self, content: bytes, *, kind: str) -> str:
        """Content-addressed bytes (file content and extracted text); one copy per sha256."""
        digest = sha256(content).hexdigest()
        known = self.db.execute("SELECT 1 FROM blobs WHERE sha256=?", (digest,)).fetchone()
        folder = self.blobs / digest[:2]
        target = folder / digest
        if kind == "text" and known is not None and \
                blob_path(self.blobs, digest, COMPRESSED_SUFFIX).exists():
            return digest   # held compressed
        if known is None or not target.exists():
            if known is None:
                self._room_for(len(content))
            folder.mkdir(exist_ok=True, mode=0o750)
            os.chmod(folder, blob_dir_mode(folder))
            temporary = folder / f".{digest}.{os.getpid()}.tmp"
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, BLOB_FILE_MODE)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(content)
            os.chmod(temporary, BLOB_FILE_MODE)
            os.replace(temporary, target)
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO blobs (sha256, kind, bytes, stored_at) "
                                "VALUES (?,?,?,?)", (digest, kind, len(content), self.now()))
                # Bytes held again (a dropped original captured anew): settled again later.
                self.db.execute("UPDATE blobs SET dropped_at=NULL, stored_bytes=NULL, "
                                "kept_reason=NULL WHERE sha256=?", (digest,))
        return digest

    def put_blob_file(self, src_path: str | Path, digest: str, size: int, *, kind: str) -> str:
        """Move an already-streamed, already-hashed file at ``src_path`` into content-addressed
        blob storage without reading its bytes into memory."""
        src = Path(src_path)
        known = self.db.execute("SELECT 1 FROM blobs WHERE sha256=?", (digest,)).fetchone()
        folder = self.blobs / digest[:2]
        target = folder / digest
        if kind == "text" and known is not None and \
                blob_path(self.blobs, digest, COMPRESSED_SUFFIX).exists():
            src.unlink(missing_ok=True)
            return digest
        if known is None or not target.exists():
            try:
                if known is None:
                    self._room_for(size)
                folder.mkdir(exist_ok=True, mode=0o750)
                os.chmod(folder, blob_dir_mode(folder))
                os.chmod(src, BLOB_FILE_MODE)
                os.replace(src, target)
            except BaseException:
                src.unlink(missing_ok=True)
                raise
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO blobs (sha256, kind, bytes, stored_at) "
                                "VALUES (?,?,?,?)", (digest, kind, size, self.now()))
                self.db.execute("UPDATE blobs SET dropped_at=NULL, stored_bytes=NULL, "
                                "kept_reason=NULL WHERE sha256=?", (digest,))
        else:
            src.unlink(missing_ok=True)
        return digest

    def blob(self, digest: Any) -> bytes:
        """A blob's bytes (held as they are, or compressed), re-hashed. An original the
        store dropped raises ``original_dropped`` (its readings are kept:
        :meth:`original_reading`; its bytes are re-read from the source:
        :meth:`refetch_original`); missing raises ``FileNotFoundError``."""
        if not isinstance(digest, str) or _SHA256.fullmatch(digest) is None:
            raise CaptureError("blob_digest_invalid")
        raw = blob_path(self.blobs, digest)
        packed = blob_path(self.blobs, digest, COMPRESSED_SUFFIX)
        # the bytes file first, then the compressed one: a compression finishing between
        # two checks removes the bytes only after the compressed form is in place
        try:
            content = raw.read_bytes()
        except FileNotFoundError:
            try:
                content = inflate(packed.read_bytes())
            except FileNotFoundError:
                if self.original_dropped(digest):
                    raise CaptureError("original_dropped") from None
                raise
        if content is None or sha256(content).hexdigest() != digest:
            raise CaptureError("blob_digest_mismatch")
        return content

    def original_dropped(self, digest: Any) -> bool:
        """Whether the store dropped this original (no bytes held, a whole ``.dropped``
        form with its readings and quickXorHash kept)."""
        return isinstance(digest, str) and _SHA256.fullmatch(digest) is not None \
            and not blob_path(self.blobs, digest).exists() \
            and not blob_path(self.blobs, digest, COMPRESSED_SUFFIX).exists() \
            and read_dropped(self.blobs, digest) is not None

    # ---------------------------------------------------------------- roots

    def root_state(self, drive_id: str, root_path: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM roots WHERE drive_id=? AND root_path=?",
                              (drive_id, root_path)).fetchone()
        return dict(row) if row else None

    def save_root(self, drive_id: str, root_path: str, **fields: Any) -> None:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO roots (drive_id, root_path, status) "
                            "VALUES (?,?,?)", (drive_id, root_path, "new"))
            if fields:
                names = sorted(fields)
                self.db.execute(
                    "UPDATE roots SET " + ", ".join(f"{n}=?" for n in names)
                    + " WHERE drive_id=? AND root_path=?",
                    (*[fields[n] for n in names], drive_id, root_path))

    def retire_unplanned_roots(self, planned: Iterable[tuple[str, str]]) -> int:
        """Roots a whole estate plan (``planned``: every (drive id, root) of a run whose
        targets all resolved and whose discovery was complete) no longer names and that
        hold no current file: nothing of them is served, no run walks them again, so their
        last walk no longer holds the capture's freshness back
        (``ontology.project.SharePointCaptures.describe``). Their root, position and walk
        rows are dropped; a plan that names one again starts it as a new root. A root
        that still holds a current file is kept as it is: its files are served as last
        captured, and its age stays in the freshness. The number retired."""
        keep = {(str(d), str(r)) for d, r in planned}
        gone = [(row["drive_id"], row["root_path"]) for row in self.db.execute(
            "SELECT drive_id, root_path FROM roots").fetchall()
            if (row["drive_id"], row["root_path"]) not in keep and self.db.execute(
                "SELECT 1 FROM items WHERE drive_id=? AND root_path=? AND superseded_at "
                "IS NULL LIMIT 1", (row["drive_id"], row["root_path"])).fetchone() is None]
        if not gone:
            return 0
        held = {row[0] for row in self.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        tables = [t for t in ("roots", "root_cursors", "root_permissions", "root_walks",
                              "walk_positions", "walked_folders") if t in held]
        with self.db:
            for root in gone:
                for table in tables:
                    self.db.execute(f"DELETE FROM {table} WHERE drive_id=? AND "
                                    "root_path=?", root)
        return len(gone)

    # ---------------------------------------------------------------- incremental state

    def position(self, drive_id: str, root_path: str) -> dict[str, Any] | None:
        """The root's change-feed position (``delta_url``, ``read_at``: None is unknown,
        the earliest), or None when it has none."""
        row = self.db.execute("SELECT delta_url, read_at FROM root_cursors WHERE "
                              "drive_id=? AND root_path=?", (drive_id, root_path)).fetchone()
        return None if row is None or row[0] is None else {"delta_url": row[0],
                                                           "read_at": row[1]}

    def save_position(self, drive_id: str, root_path: str, delta_url: str | None,
                      read_at: str | None) -> None:
        """Store a root's change-feed position; ``None`` leaves it none (it walks)."""
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO root_cursors VALUES (?,?,?,?)",
                            (drive_id, root_path, delta_url, read_at))

    def permission_position(self, drive_id: str, root_path: str) -> dict[str, Any] | None:
        """The root's permission position (module docstring, Permission re-reads) with
        its open re-read (``reread_url``, ``reread_at``; None: none), or None when it has
        none."""
        row = self.db.execute("SELECT delta_url, read_at, reread_url, reread_at FROM "
                              "root_permissions WHERE drive_id=? AND root_path=?",
                              (drive_id, root_path)).fetchone()
        return None if row is None or row[0] is None else dict(row)

    _PERMISSION_ROWS = (
        "SELECT i.drive_id, i.item_id, i.version_id, i.l1_handle, i.resources, i.source_acl, "
        "i.removed_reason, i.superseded_at, c.security_class FROM items i "
        "LEFT JOIN drive_classes c ON c.drive_id = i.drive_id ")
    # Past this many items asked, one scan of every item is cheaper than a lookup each.
    PERMISSION_LOOKUPS_MAX = 2000

    def item_permissions(self, *, timeout: float | None = None) -> dict[tuple[str, str], str]:
        """Per captured drive item (drive id, item id), the digest of what decides who may
        read any of its versions (:meth:`_row_visible`): every version's handle, path keys,
        item permissions, removal and supersession, and its library's class. A permission
        re-read that changes nothing for an item leaves its digest; one that changes it (a
        grant, a revocation, a move, a new version, a removal, a reclassification) moves
        it. Read in one transaction (``timeout``: the busy timeout for it, seconds). A store
        that records no permission positions (no ``root_permissions``, a store from before
        permission re-reads) raises ``CaptureError("permissions_unrecorded")``: its item
        permissions are of no known re-read."""
        self.begin_permission_read(timeout=timeout)
        try:
            return self.pinned_item_permissions(None)
        finally:
            self.end_permission_read()

    def begin_permission_read(self, *, timeout: float | None = None) -> None:
        """Begin the read transaction :meth:`pinned_item_permissions` reads in: every read
        until :meth:`end_permission_read` sees the store as it was now, whatever a writer
        commits meanwhile (``timeout``: the busy timeout, seconds). A store that records no
        permission positions raises ``CaptureError("permissions_unrecorded")`` (the
        transaction ended)."""
        if timeout is not None:
            self.db.execute(f"PRAGMA busy_timeout = {max(0, int(timeout * 1000))}")
        self.db.execute("BEGIN")
        try:
            # The first read fixes the snapshot.
            if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND "
                               "name='root_permissions'").fetchone() is None:
                raise CaptureError("permissions_unrecorded")
        except BaseException:
            self.db.rollback()
            raise

    def end_permission_read(self) -> None:
        self.db.rollback()

    def pinned_item_permissions(self, items: Iterable[tuple[str, str]] | None
                                ) -> dict[tuple[str, str], str]:
        """:meth:`item_permissions` within the read :meth:`begin_permission_read` began,
        of the drive items ``items`` only (None: every item); an item not captured has no
        entry."""
        wanted = None if items is None else set(items)
        cursor = self.db.cursor()
        cursor.row_factory = None   # plain tuples: one row per captured version
        if wanted is None or len(wanted) > self.PERMISSION_LOOKUPS_MAX:
            rows: Iterable[tuple[Any, ...]] = cursor.execute(
                self._PERMISSION_ROWS + "ORDER BY i.drive_id, i.item_id, i.version_id")
        else:
            rows = (row for key in sorted(wanted) for row in cursor.execute(
                self._PERMISSION_ROWS + "WHERE i.drive_id = ? AND i.item_id = ? "
                "ORDER BY i.version_id", key).fetchall())
        digests: dict[tuple[str, str], Any] = {}
        for drive_id, item_id, *version in rows:
            if wanted is not None and (drive_id, item_id) not in wanted:
                continue
            digest = digests.get((drive_id, item_id))
            if digest is None:
                digest = digests[(drive_id, item_id)] = sha256()
            digest.update(repr(version).encode())   # str, int and None: unambiguous
        return {key: digest.hexdigest() for key, digest in digests.items()}

    @staticmethod
    def item_of(handle: Any) -> tuple[str, str] | None:
        """The drive item (drive id, item id) whose permissions gate a handle as
        :meth:`resolve` reads it (a container member's: its container's), or None when the
        handle names no drive item."""
        if not isinstance(handle, str):
            return None
        member = split_member(cited_page(handle)[0])
        if member is not None:
            return SharePointCaptureStore.item_of(member[0])
        try:
            (drive_id, item_id), _, _ = parse_handle(handle, SCHEME, 2)
        except ValueError:
            return None
        return drive_id, item_id

    def save_permission_position(self, drive_id: str, root_path: str,
                                 delta_url: str | None, read_at: str | None) -> None:
        """Store a root's permission position; an open re-read ends with it."""
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO root_permissions VALUES (?,?,?,?,NULL,NULL)",
                            (drive_id, root_path, delta_url, read_at))

    def open_reread(self, drive_id: str, root_path: str, delta_url: str, read_at: str
                    ) -> None:
        """Record the first run of a re-read the time budget cut (kept until it ends)."""
        with self.db:
            self.db.execute("UPDATE root_permissions SET reread_url=?, reread_at=? WHERE "
                            "drive_id=? AND root_path=? AND reread_at IS NULL",
                            (delta_url, read_at, drive_id, root_path))

    def seed_positions(self, drive_id: str, roots: Sequence[str]) -> None:
        """A legacy drive cursor becomes the position of each of ``roots`` that was walked
        and has none stored (read time unknown: the earliest), then goes."""
        row = self.db.execute("SELECT delta_url FROM drive_cursors WHERE drive_id=?",
                              (drive_id,)).fetchone()
        if row is None:
            return
        with self.db:
            for root in roots:
                if self.walked_at(drive_id, root) is not None:
                    self.db.execute("INSERT OR IGNORE INTO root_cursors VALUES (?,?,?,NULL)",
                                    (drive_id, root, row[0]))
            self.db.execute("DELETE FROM drive_cursors WHERE drive_id=?", (drive_id,))

    def expire_walk(self, drive_id: str, root_path: str) -> None:
        """Make a complete root's next run a full walk (``walk_due``) with no position:
        its feed position is gone (HTTP 410) or its feed unreadable."""
        self.save_walked(drive_id, root_path, EXPIRED_WALK)
        self.save_position(drive_id, root_path, None, None)
        self.save_permission_position(drive_id, root_path, None, None)

    def save_drive_class(self, drive_id: str, security_class: str | None) -> None:
        """Record (or, with None, forget) the class of a drive's library."""
        with self.db:
            if security_class is None:
                self.db.execute("DELETE FROM drive_classes WHERE drive_id=?", (drive_id,))
            else:
                self.db.execute("INSERT INTO drive_classes VALUES (?,?,?) ON CONFLICT "
                                "(drive_id) DO UPDATE SET security_class=excluded."
                                "security_class, decided_at=excluded.decided_at",
                                (drive_id, security_class, self.now()))

    def note_planned_libraries(self, libraries: Sequence[Mapping[str, Any]]) -> None:
        """Record each library estate discovery planned (``drive_id``, ``site_id``,
        ``site_name``, ``host``, ``personal``, ``library_name``) with the time: what a run
        whose listing fails carries (:meth:`SharePointCapture._carry`)."""
        if not libraries:
            return
        now = self.now()
        with self.db:
            self.db.executemany(
                "INSERT INTO planned_libraries VALUES (?,?,?,?,?,?,?) ON CONFLICT (drive_id) "
                "DO UPDATE SET site_id=excluded.site_id, site_name=excluded.site_name, "
                "host=excluded.host, personal=excluded.personal, "
                "library_name=excluded.library_name, planned_at=excluded.planned_at",
                [(lib["drive_id"], lib["site_id"], lib["site_name"], lib["host"],
                  1 if lib["personal"] else 0, lib["library_name"], now)
                 for lib in libraries])

    def prune_planned_libraries(self, listed_sites: set[str], settled: set[str],
                                planned: set[str]) -> int:
        """Forget the planned libraries a complete discovery shows are gone: those of a site
        the whole site listing no longer names (deleted upstream, or no longer visible to
        the app), and those of a site whose libraries this run listed whole
        (``settled``) that it did not plan (``planned`` drive ids: removed, renamed to an
        excluded name, or no longer a document library). Only called after a complete
        site listing, so a failed or cut one never forgets what it could not see. Returns
        the rows removed."""
        removed = 0
        with self.db:
            for row in self.db.execute("SELECT drive_id, site_id FROM planned_libraries"
                                       ).fetchall():
                if row["site_id"] not in listed_sites or (
                        row["site_id"] in settled and row["drive_id"] not in planned):
                    removed += self.db.execute(
                        "DELETE FROM planned_libraries WHERE drive_id = ?",
                        (row["drive_id"],)).rowcount
        return removed

    def planned_libraries(self) -> list[dict[str, Any]]:
        """Every library some discovery planned (:meth:`note_planned_libraries`), by drive
        id; none in a store opened read-only from before they were kept."""
        try:
            return [dict(row) for row in self.db.execute(
                "SELECT * FROM planned_libraries ORDER BY drive_id")]
        except sqlite3.OperationalError:
            return []

    def drive_class(self, drive_id: str) -> str | None:
        try:
            found = self.db.execute("SELECT security_class FROM drive_classes WHERE "
                                    "drive_id=?", (drive_id,)).fetchone()
        except sqlite3.OperationalError:
            return None   # a store captured before drive classes existed (read-only)
        return None if found is None else found[0]

    def walked_folders(self, drive_id: str, root_path: str) -> dict[str, dict[str, Any]]:
        return {row["folder_id"]: dict(row) for row in self.db.execute(
            "SELECT * FROM walked_folders WHERE drive_id=? AND root_path=?",
            (drive_id, root_path))}

    def forget_folders(self, drive_id: str, root_path: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM walked_folders WHERE drive_id=? AND root_path=?",
                            (drive_id, root_path))

    def _folders_under(self, drive_id: str, root_path: str, paths: Sequence[str]
                       ) -> list[str]:
        """The root's walked folders at or under any of ``paths`` (as the walk compares
        paths, :func:`_in_root`), by item id."""
        return [r[0] for r in self.db.execute(
            "SELECT folder_id, path FROM walked_folders WHERE drive_id=? AND root_path=?",
            (drive_id, root_path)) if any(_in_root(r[1], path) for path in paths)]

    def note_folder(self, drive_id: str, folder_id: str, root_path: str, path: str,
                    name: str | None, parent_id: str | None, depth: int) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO walked_folders VALUES (?,?,?,?,?,?,?)",
                            (drive_id, folder_id, root_path, path, name, parent_id, depth))

    def walked_at(self, drive_id: str, root_path: str) -> str | None:
        row = self.db.execute("SELECT walked_at FROM root_walks WHERE drive_id=? AND "
                              "root_path=?", (drive_id, root_path)).fetchone()
        return row[0] if row else None

    def save_walked(self, drive_id: str, root_path: str, walked_at: str) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO root_walks VALUES (?,?,?)",
                            (drive_id, root_path, walked_at))

    def full_walk_age(self, drive_id: str, root_path: str) -> dict[str, Any]:
        """How old the root's captured state is: when its last full walk that listed
        everything ended (``last_full_walk_at``, None: never), its age in whole hours
        (``age_hours``) and whether a refresh of it is open (``refresh_open``: a cut walk
        holds a position while the root still serves that older walk's state)."""
        walked = self.walked_at(drive_id, root_path)
        age = None if walked is None else int((self._clock() - datetime.strptime(
            walked, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
        ).total_seconds() // 3600)
        # whether a position is stored, never the position itself: a cut walk's stored
        # position runs to megabytes of JSON (39 roots held 4.3 MB live), and every
        # resolved document asks this (a PO page with documents: 1.5 s of decoding)
        open_ = self.db.execute("SELECT 1 FROM walk_positions WHERE drive_id=? AND "
                                "root_path=?", (drive_id, root_path)).fetchone()
        return {"last_full_walk_at": walked, "age_hours": age,
                "refresh_open": open_ is not None}

    def walk_position(self, drive_id: str, root_path: str) -> dict[str, Any] | None:
        """The stored position of a root's cut full walk (``walk_positions``), or None."""
        row = self.db.execute("SELECT * FROM walk_positions WHERE drive_id=? AND "
                              "root_path=?", (drive_id, root_path)).fetchone()
        if row is None:
            return None
        return {"started_at": row["started_at"], "delta_url": row["delta_url"],
                **json.loads(row["position"])}

    def save_walk_position(self, drive_id: str, root_path: str, started_at: str,
                           delta_url: str | None, position: Mapping[str, Any] | None) -> None:
        """Store a cut walk's position; ``None`` forgets it (the walk ended)."""
        with self.db:
            if position is None:
                self.db.execute("DELETE FROM walk_positions WHERE drive_id=? AND "
                                "root_path=?", (drive_id, root_path))
            else:
                self.db.execute("INSERT OR REPLACE INTO walk_positions VALUES (?,?,?,?,?,?)",
                                (drive_id, root_path, started_at, delta_url,
                                 _canonical(dict(position)), self.now()))

    # ---------------------------------------------------------------- versions

    def _latest(self, handle: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM items WHERE l1_handle=? "
                               "ORDER BY version_id DESC LIMIT 1", (handle,)).fetchone()

    def current(self, drive_id: str, item_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM items WHERE drive_id=? AND item_id=? AND "
                              "superseded_at IS NULL", (drive_id, item_id)).fetchone()
        return dict(row) if row else None

    def _supersede_current(self, drive_id: str, item_id: str, now: str,
                           reason: str | None = None, event: str | None = None) -> int:
        rows = self.db.execute("SELECT version_id, l1_handle FROM items WHERE drive_id=? AND "
                               "item_id=? AND superseded_at IS NULL",
                               (drive_id, item_id)).fetchall()
        for row in rows:
            self.db.execute("UPDATE items SET superseded_at=?, removed_reason=? "
                            "WHERE version_id=?", (now, reason, row["version_id"]))
            self.db.execute("INSERT INTO item_events VALUES (?,?,?)",
                            (row["l1_handle"], event or ("removed" if reason else "superseded"),
                             now))
        return len(rows)

    @staticmethod
    def _digest(record: Mapping[str, Any], content_sha256: str | None) -> str:
        return sha256(_canonical({"record": record, "content_sha256": content_sha256})
                      .encode("utf-8")).hexdigest()

    def _insert(self, handle: str, record: Mapping[str, Any], root_path: str,
                resources: Sequence[str], acl: Mapping[str, Any],
                content: Mapping[str, Any], now: str) -> None:
        self.db.execute(
            "INSERT INTO items (l1_handle, drive_id, item_id, etag, root_path, path, record, "
            "resources, source_acl, digest, content_status, content_sha256, text_status, "
            "text_sha256, recorded_at, superseded_at, removed_reason, last_seen_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,?)",
            (handle, record["drive_id"], record["id"], record["etag"], root_path,
             record["path"], _canonical(record), _canonical(list(resources)),
             _canonical(dict(acl)), self._digest(record, content.get("content_sha256")),
             content["content_status"], content.get("content_sha256"),
             content["text_status"], content.get("text_sha256"), now, now))

    def observe(self, record: Mapping[str, Any], root_path: str, resources: Sequence[str],
                acl: Mapping[str, Any]) -> str:
        """A version listed again by the source.

        ``seen``: the current version at the same path (last seen time and the item
        permissions read now are updated; permissions change without a new eTag).
        ``moved``: the current version, listed at another path with the same eTag: a new
        interval at the new path (re-gated on its new keys). ``reappeared``: captured
        before but not current (removed, or A -> B -> A eTags): a new interval. Both copy
        the captured content (no source read). ``new``: never captured, or back after
        its bytes were pruned (:meth:`prune_superseded`; its bytes are read again)."""
        handle = version_handle(record["drive_id"], record["id"], record["etag"])
        latest = self._latest(handle)
        if self._needs_bytes(latest):
            return "new"
        now = self.now()
        with self.db:
            if latest["superseded_at"] is None and latest["path"] == record["path"]:
                # A root that now holds the item (a wider root replacing a nested one)
                # takes it over, so its reconcile and byte retries cover it.
                self.db.execute("UPDATE items SET last_seen_at=?, source_acl=?, resources=?, "
                                "root_path=? WHERE version_id=?",
                                (now, _canonical(dict(acl)), _canonical(list(resources)),
                                 root_path, latest["version_id"]))
                return "seen"
            outcome = "moved" if latest["superseded_at"] is None else "reappeared"
            self._supersede_current(record["drive_id"], record["id"], now,
                                    event="moved" if outcome == "moved" else None)
            stored = {**json.loads(latest["record"]), "path": record["path"],
                      "name": record.get("name")}
            self._insert(handle, stored, root_path, resources, acl,
                         {c: latest[c] for c in _CONTENT_COLUMNS}, now)
            self.db.execute("INSERT INTO item_events VALUES (?,?,?)", (handle, outcome, now))
        return outcome

    @staticmethod
    def _needs_bytes(latest: Mapping[str, Any] | None) -> bool:
        """Never captured, or back after its bytes were pruned: read from the source."""
        return latest is None or (latest["superseded_at"] is not None
                                  and latest["content_status"] == PRUNED)

    def version_new(self, drive_id: str, item_id: str, etag: str) -> bool:
        """Whether :meth:`observe` would call this version ``new`` (its bytes read)."""
        return self._needs_bytes(self._latest(version_handle(drive_id, item_id, etag)))

    def add_version(self, record: Mapping[str, Any], root_path: str, resources: Sequence[str],
                    acl: Mapping[str, Any], content: Mapping[str, Any]) -> int:
        """Insert a new version, superseding the current one (returns 0 or 1)."""
        handle = version_handle(record["drive_id"], record["id"], record["etag"])
        now = self.now()
        with self.db:
            superseded = self._supersede_current(record["drive_id"], record["id"], now)
            self._insert(handle, record, root_path, resources, acl, content, now)
            self.db.execute("INSERT INTO item_events VALUES (?,?,?)", (handle, "recorded", now))
        return superseded

    def fill_content(self, handle: str, content: Mapping[str, Any]) -> None:
        """Bytes of a degraded version read later for the same eTag: every interval row
        of the handle gets them; an event records the repair."""
        row = self._latest(handle)
        if row is None:
            return
        record = json.loads(row["record"])
        with self.db:
            self.db.execute(
                "UPDATE items SET content_status=?, content_sha256=?, text_status=?, "
                "text_sha256=?, digest=? WHERE l1_handle=?",
                (content["content_status"], content.get("content_sha256"),
                 content["text_status"], content.get("text_sha256"),
                 self._digest(record, content.get("content_sha256")), handle))
            self.db.execute("INSERT INTO item_events VALUES (?,?,?)",
                            (handle, "content_recovered", self.now()))

    def fill_text(self, handle: str, status: str, text_sha256: str | None) -> None:
        """Text of a captured version extracted again from its captured bytes (OCR now
        available): every interval row of the handle gets it; an event records it."""
        with self.db:
            self.db.execute("UPDATE items SET text_status=?, text_sha256=? WHERE l1_handle=?",
                            (status, text_sha256, handle))
            self.db.execute("INSERT INTO item_events VALUES (?,?,?)",
                            (handle, "text_reextracted", self.now()))

    def text_unread(self, drive_id: str, root_path: str, limit: int) -> list[dict[str, Any]]:
        """Current versions under a root whose bytes are captured but whose scanned pages
        or image were never OCR-read (no engine then, OCR put off, or captured before OCR
        existed): the versions whose bytes are kept for it (:meth:`_awaits_reading`).
        Chosen in SQL, so a window of files no OCR reads never hides the rest."""
        from .captured_text import OCR_READ_SUFFIXES
        names = " OR ".join("lower(json_extract(record, '$.name')) LIKE ?"
                            for _ in ("pdf", *OCR_READ_SUFFIXES))
        rows = self.db.execute(
            "SELECT * FROM items WHERE drive_id=? AND root_path=? AND superseded_at IS NULL "
            f"AND content_status=? AND text_status IN ({','.join('?' * len(TEXT_UNREAD))}) "
            f"AND (lower(json_extract(record, '$.mime_type')) LIKE 'application/pdf%' "
            f"OR {names}) ORDER BY version_id LIMIT ?",
            (drive_id, root_path, CAPTURED, *TEXT_UNREAD,
             *(f"%{suffix}" for suffix in (".pdf", *OCR_READ_SUFFIXES)), limit)).fetchall()
        return [dict(r) for r in rows
                if self._awaits_reading(r["text_status"], json.loads(r["record"]))]

    def columns_stale(self, drive_id: str, root_path: str, version: str
                      ) -> list[dict[str, Any]]:
        """Current versions under a root whose columns were read by another column-set
        version than ``version`` (or carry none)."""
        rows = self.db.execute(
            "SELECT * FROM items WHERE drive_id=? AND root_path=? AND superseded_at IS NULL "
            "AND json_extract(record, '$.list_item_columns_version') IS NOT ? "
            "ORDER BY version_id", (drive_id, root_path, version)).fetchall()
        return [dict(r) for r in rows]

    def reread_columns(self, row: Mapping[str, Any], record: Mapping[str, Any]) -> None:
        """A current version's columns read again (``record``, the same eTag): a new
        interval of the version from now holding them, the earlier one keeping what was
        read then; content, permissions and place carried over; event ``columns_reread``."""
        if record.get("etag") != row["etag"] or record.get("id") != row["item_id"]:
            raise CaptureError("columns_reread_other_version")
        now = self.now()
        with self.db:
            self.db.execute("UPDATE items SET superseded_at=? WHERE version_id=? AND "
                            "superseded_at IS NULL", (now, row["version_id"]))
            self._insert(row["l1_handle"], record, row["root_path"],
                         json.loads(row["resources"]), json.loads(row["source_acl"]),
                         {c: row[c] for c in _CONTENT_COLUMNS}, now)
            # A listItem read is no listing: the version was last seen when it was.
            self.db.execute("UPDATE items SET last_seen_at=? WHERE l1_handle=? AND "
                            "superseded_at IS NULL", (row["last_seen_at"], row["l1_handle"]))
            self.db.execute("INSERT INTO item_events VALUES (?,?,?)",
                            (row["l1_handle"], "columns_reread", now))

    def repair_cursor(self, drive_id: str, root_path: str) -> tuple[int, int]:
        """Per-(drive, root) ``(tier, version_id)`` cursor for degraded byte repair so
        persistently failing versions (e.g. ``content_mismatch``) rotate across runs
        instead of starving later versions."""
        key = f"repair_cursor:{drive_id}:{root_path}"
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        if row is None:
            return (0, 0)
        try:
            got = json.loads(row[0])
            if isinstance(got, list) and len(got) == 2 and all(isinstance(x, int) for x in got):
                return (got[0], got[1])
        except ValueError:
            pass
        return (0, 0)

    def save_repair_cursor(self, drive_id: str, root_path: str, tier: int, version_id: int) -> None:
        key = f"repair_cursor:{drive_id}:{root_path}"
        with self.db:
            if tier <= 0 and version_id <= 0:
                self.db.execute("DELETE FROM meta WHERE key=?", (key,))
            else:
                self.db.execute(
                    "INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, json.dumps([int(tier), int(version_id)])))

    def degraded(self, drive_id: str, root_path: str, limit: int, *,
                 after: int | tuple[int, int] = 0, include_exceeds_cap: bool = False,
                 include_exceeds_cap_suffixes: Sequence[str] = (),
                 max_exceeds_cap_bytes: int | None = None,
                 max_tier: int | None = None) -> list[dict[str, Any]]:
        """Current versions under a root whose bytes failed to read, a metadata-only
        capture skipped, or (when ``include_exceeds_cap`` is true or
        ``include_exceeds_cap_suffixes`` matches, bounded by ``max_exceeds_cap_bytes``
        when given) previously hit ``exceeds_cap``.

        Ordered by repair priority tier first (transient ``http_429``/``http_5xx``/
        ``unclassified``/``item_changed`` and metadata-only skips first, other
        ``unavailable:*`` second, ``content_mismatch`` third, ``exceeds_cap`` last),
        then ``version_id``. Keyset pagination accepts ``after=(tier, version_id)``
        (recommended) or ``after=0``; a legacy positive integer ``after`` paginates
        strictly by ``version_id`` for backwards compatibility."""
        params: list[Any] = [drive_id, root_path]
        if include_exceeds_cap:
            status_sql = "(content_status LIKE ? OR content_status IN (?,?))"
            params.extend([_UNAVAILABLE + "%", CONTENT_SKIPPED, EXCEEDS_CAP])
        elif include_exceeds_cap_suffixes:
            suf_clauses = " OR ".join("lower(path) LIKE ?" for _ in include_exceeds_cap_suffixes)
            size_sql = ""
            if max_exceeds_cap_bytes is not None:
                size_sql = (" AND (json_extract(record, '$.size') IS NULL "
                            "OR CAST(json_extract(record, '$.size') AS INTEGER) <= ?)")
            status_sql = (f"(content_status LIKE ? OR content_status=? "
                          f"OR (content_status=? AND ({suf_clauses}){size_sql}))")
            params.extend([_UNAVAILABLE + "%", CONTENT_SKIPPED, EXCEEDS_CAP])
            params.extend(f"%{s.lower()}" for s in include_exceeds_cap_suffixes)
            if max_exceeds_cap_bytes is not None:
                params.append(int(max_exceeds_cap_bytes))
        else:
            status_sql = "(content_status LIKE ? OR content_status=?)"
            params.extend([_UNAVAILABLE + "%", CONTENT_SKIPPED])

        extra_sql = ""
        if max_tier is not None:
            extra_sql += f" AND ({_DEGRADED_TIER_SQL}) <= ?"
            params.append(int(max_tier))

        if isinstance(after, tuple):
            after_tier, after_vid = int(after[0]), int(after[1])
            sql = (
                f"SELECT * FROM items WHERE drive_id=? AND root_path=? AND superseded_at IS NULL "
                f"AND {status_sql}{extra_sql} "
                f"AND (({_DEGRADED_TIER_SQL}) > ? OR (({_DEGRADED_TIER_SQL}) = ? AND version_id > ?)) "
                f"ORDER BY ({_DEGRADED_TIER_SQL}), version_id LIMIT ?"
            )
            params.extend([after_tier, after_tier, after_vid, limit])
        elif after == 0:
            sql = (
                f"SELECT * FROM items WHERE drive_id=? AND root_path=? AND superseded_at IS NULL "
                f"AND {status_sql}{extra_sql} "
                f"ORDER BY ({_DEGRADED_TIER_SQL}), version_id LIMIT ?"
            )
            params.append(limit)
        else:
            sql = (
                f"SELECT * FROM items WHERE drive_id=? AND root_path=? AND superseded_at IS NULL "
                f"AND {status_sql}{extra_sql} AND version_id > ? "
                f"ORDER BY version_id LIMIT ?"
            )
            params.extend([int(after), limit])
        rows = self.db.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def content_skipped(self, drive_id: str, root_path: str) -> int:
        """Current versions under a root whose content a metadata-only capture skipped."""
        return self.db.execute(
            "SELECT COUNT(*) FROM items WHERE drive_id=? AND root_path=? AND "
            "superseded_at IS NULL AND content_status=?",
            (drive_id, root_path, CONTENT_SKIPPED)).fetchone()[0]

    def content_incomplete(self, drive_id: str, root_path: str, *,
                           read_content: bool = True) -> int:
        """Current versions under a root without a terminal content outcome: neither
        captured, typed non-text, nor recorded over an explicit content cap."""
        return self.db.execute(
            "SELECT COUNT(*) FROM items WHERE drive_id=? AND root_path=? AND "
            "superseded_at IS NULL AND content_status NOT IN (?,?,?,?)",
            (drive_id, root_path, CAPTURED, NOT_TEXT, EXCEEDS_CAP,
             EXCEEDS_CAP if read_content else CONTENT_SKIPPED)).fetchone()[0]

    def reconcile_root(self, drive_id: str, root_path: str, started_at: str, *,
                       where_now: Callable[[str], Mapping[str, Any] | None] | None = None,
                       under: Sequence[str] | None = None,
                       folders: tuple[Sequence[str], Sequence[tuple]] | None = None
                       ) -> tuple[dict[str, int], list[Mapping[str, Any]]]:
        """After a walk that listed everything under a root: every current version of the
        drive under the root's path that the walk did not see is gone from where it was
        (whichever root it was attributed to: roots of one scope never nest, and a
        narrower root a wider one replaced leaves its items here). ``where_now(item_id)``
        (a GET by item id, at most ``REPAIRS_PER_ROOT`` per call) tells where it is now,
        as its drive-item record: a file still under the root (moved during the walk into
        a folder the walk had listed already) is left current, re-gated on the keys and
        item permissions of where it is now (the caller may capture it there only in a
        later run), and returned, for the caller to capture where it is now; elsewhere ->
        ``moved_out_of_scope``, re-gated there; ``None`` or not asked ->
        ``absent_after_resync``, hidden from every reader (:meth:`_row_visible`). Paths
        compare as the walk does (:func:`_in_root`). Returns the versions superseded per
        reason and the records of the files still under the root. ``under``: only what
        lay at or under these paths of the root (a follow that walked the folders a folder
        change touched, module docstring, Folder changes), the rest of the root unread.
        ``folders``: (paths, rows): in the same transaction, the root's walked folders at
        or under those paths are forgotten and these ``walked_folders`` rows recorded, so
        a process killed before it leaves every walked folder where it was."""
        rows = [row for row in self.db.execute(
            "SELECT DISTINCT item_id, path FROM items WHERE drive_id=? AND "
            "superseded_at IS NULL AND last_seen_at < ?",
            (drive_id, started_at)).fetchall() if _in_root(row["path"], root_path)
            and (under is None or any(_in_root(row["path"], path) for path in under))]
        located = {}
        if where_now is not None:
            for row in rows[:REPAIRS_PER_ROOT]:   # source reads outside the transaction
                located[row["item_id"]] = where_now(row["item_id"])
        within = {item_id: place for item_id, place in located.items() if place is not None
                  and place.get("kind") == "file" and _in_root(place["path"], root_path)}
        now = self.now()
        gone = {ABSENT: 0, MOVED_OUT: 0}
        forget = ([] if folders is None
                  else self._folders_under(drive_id, root_path, folders[0]))
        with self.db:
            if folders is not None:
                self.db.executemany(
                    "DELETE FROM walked_folders WHERE drive_id=? AND folder_id=?",
                    [(drive_id, folder_id) for folder_id in forget])
                self.db.executemany(
                    "INSERT OR REPLACE INTO walked_folders VALUES (?,?,?,?,?,?,?)",
                    list(folders[1]))
            for row in rows:
                place = located.get(row["item_id"])
                if place is None:
                    gone[ABSENT] += self._supersede_current(drive_id, row["item_id"], now,
                                                            ABSENT)
                    continue
                if row["item_id"] in within:
                    self.db.execute(
                        "UPDATE items SET resources=?, source_acl=? WHERE drive_id=? AND "
                        "item_id=? AND superseded_at IS NULL",
                        (_canonical(_keys(drive_id, place["path"], False)),
                         _canonical(dict(place.get("source_acl") or {})), drive_id,
                         row["item_id"]))
                    continue
                gone[MOVED_OUT] += self._supersede_current(drive_id, row["item_id"], now,
                                                           MOVED_OUT, event=MOVED_OUT)
                self.db.execute(
                    "UPDATE items SET resources=?, source_acl=? WHERE version_id = (SELECT "
                    "MAX(version_id) FROM items WHERE drive_id=? AND item_id=?)",
                    (_canonical(_keys(drive_id, place["path"], place.get("kind") == "folder")),
                     _canonical(dict(place.get("source_acl") or {})), drive_id,
                     row["item_id"]))
        return gone, list(within.values())

    def remove_deleted(self, drive_id: str, item_id: str) -> int:
        """A file the drive's change feed lists as deleted: its current version is gone
        from where it was (``absent_after_resync``, hidden from every reader), as a full
        walk's reconcile records a file it no longer lists. Returns the versions
        superseded (0: none was current)."""
        with self.db:
            return self._supersede_current(drive_id, item_id, self.now(), ABSENT)

    def retire_nested_roots(self, drive_id: str, root_path: str) -> int:
        """Forget the walk state of the drive's other roots under ``root_path`` once a
        full walk of it listed everything (a library-wide root replacing folder roots):
        their items were taken over or reconciled by that walk."""
        nested = [r[0] for r in self.db.execute(
            "SELECT root_path FROM roots WHERE drive_id=? AND root_path<>?",
            (drive_id, root_path)) if _under(r[0], root_path)]
        with self.db:
            for path in nested:
                for table in ("roots", "walked_folders", "root_walks", "walk_positions",
                              "root_cursors", "root_permissions"):
                    self.db.execute(f"DELETE FROM {table} WHERE drive_id=? AND root_path=?",
                                    (drive_id, path))
        return len(nested)

    def prune_superseded(self, drive_id: str, root_path: str, before: str) -> int:
        """Keep only the root's last complete capture: called once a full walk that
        started at ``before`` captured everything under the root, every version under it
        superseded before that walk started (so in no capture since the one before) loses
        its bytes and text (``content_status`` and ``text_status`` ``pruned``; a
        ``content_pruned`` event). A version superseded during the walk keeps its bytes
        until the next complete walk, so what a reader cited of the previous capture still
        reads. Its
        metadata, item permissions, digest and validity interval stay, so its citation still resolves
        (without bytes; a ``#sha256=`` citation of it no longer does). A version whose
        handle is current (moved, same eTag) keeps its bytes; one that comes back later
        is read again (:meth:`observe`); a blob no row names any more is deleted.
        Returns the versions pruned."""
        rows = [row for row in self.db.execute(
            "SELECT version_id, l1_handle, path, content_sha256, text_sha256 FROM items "
            "WHERE drive_id=? AND superseded_at IS NOT NULL AND superseded_at < ? AND "
            "(content_sha256 IS NOT NULL OR text_sha256 IS NOT NULL) AND l1_handle NOT IN "
            "(SELECT l1_handle FROM items WHERE superseded_at IS NULL)",
            (drive_id, before)).fetchall() if _in_root(row["path"], root_path)]
        digests = {d for row in rows for d in (row["content_sha256"], row["text_sha256"])
                   if d}
        now, gone = self.now(), set()
        with self.db:
            for row in rows:
                self.db.execute("UPDATE items SET content_status=?, content_sha256=NULL, "
                                "text_status=?, text_sha256=NULL WHERE version_id=?",
                                (PRUNED, PRUNED, row["version_id"]))
                self.db.execute("INSERT INTO item_events VALUES (?,?,?)",
                                (row["l1_handle"], "content_pruned", now))
            for digest in sorted(digests):
                if self.db.execute("SELECT 1 FROM items WHERE content_sha256=? OR "
                                   "text_sha256=? LIMIT 1", (digest, digest)).fetchone():
                    continue
                self.db.execute("DELETE FROM blobs WHERE sha256=?", (digest,))
                gone.add(digest)
        for digest in gone:
            for suffix in ("", COMPRESSED_SUFFIX, DROPPED_SUFFIX):
                blob_path(self.blobs, digest, suffix).unlink(missing_ok=True)
        return len(rows)

    # ---------------------------------------------------------------- compact storage

    @staticmethod
    def _awaits_reading(text_status: Any, record: Mapping[str, Any]) -> bool:
        """Whether a later walk reads a version's text from its held bytes again
        (:meth:`text_unread`, :meth:`SharePointCapture._reextract`): a scan whose OCR is
        pending or had no engine, or an untyped OCR failure. Its bytes are kept."""
        if text_status is None or text_status in UNTYPED_OCR_FAILURES:
            return True
        from .captured_text import OCR_READ_SUFFIXES
        name = str(record.get("name") or "").lower()
        return text_status in TEXT_UNREAD and (is_paged_file(record)
                                               or name.endswith(OCR_READ_SUFFIXES))

    def _pending_rows(self, digest: str) -> list[sqlite3.Row]:
        """Current versions holding ``digest`` whose bytes a later reading needs."""
        rows = self.db.execute(
            "SELECT l1_handle, record, text_status, text_sha256 FROM items WHERE "
            "content_sha256=? AND content_status=? AND superseded_at IS NULL",
            (digest, CAPTURED)).fetchall()
        return [r for r in rows if self._awaits_reading(r["text_status"],
                                                        json.loads(r["record"]))]

    def _compress(self, digest: str, min_saving: float = 0.0) -> bool:
        """:meth:`_compressed` as a yes or no."""
        return self._compressed(digest, min_saving) == "compressed"

    def _compressed(self, digest: str, min_saving: float = 0.0) -> str:
        """A blob held as its bytes stored zlib-compressed instead (``<sha256>.z``,
        written durably and read back before the bytes go); kept as its bytes when
        compressing would save less than ``min_saving`` of its size (a JPEG, most PDFs
        and Office files are compressed already). Returns
        ``compressed``, ``absent``, ``unreadable``, ``plain`` (saves too little; recorded) or
        ``unverified`` (the compressed copy did not read back as the bytes: removed)."""
        import zlib

        raw = blob_path(self.blobs, digest)
        if not raw.exists():
            return "absent"
        try:
            content = self.blob(digest)
        except (CaptureError, OSError):
            return "unreadable"
        packed = zlib.compress(content, 6)
        if min_saving > 0 and len(packed) > len(content) * (1.0 - min_saving):
            with self.db:   # decided: a later run does not compress it again
                self.db.execute("UPDATE blobs SET kept_plain_at=? WHERE sha256=?",
                                (self.now(), digest))
            return "plain"
        target = blob_path(self.blobs, digest, COMPRESSED_SUFFIX)
        temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, BLOB_FILE_MODE)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(packed)
            handle.flush()
            os.fsync(handle.fileno())   # the bytes on disk before the name points at them
        os.chmod(temporary, BLOB_FILE_MODE)
        os.replace(temporary, target)
        _fsync_dir(target.parent)        # the rename itself survives a crash
        # The compressed form read back and re-hashed before the bytes file goes: a copy
        # that does not read back as exactly these bytes is removed and the bytes kept.
        try:
            back = inflate(target.read_bytes())
        except (OSError, ValueError):
            back = None
        if back is None or sha256(back).hexdigest() != digest:
            target.unlink(missing_ok=True)
            _fsync_dir(target.parent)
            return "unverified"
        with self.db:
            self.db.execute("UPDATE blobs SET stored_bytes=? WHERE sha256=?",
                            (len(packed), digest))
        raw.unlink()
        _fsync_dir(raw.parent)
        return "compressed"

    # what keeps an original for good (its bytes are its text, or a container whose members
    # are cited from them): recorded (``blobs.kept_reason``) so the backlog never reads it
    # again; cleared when the bytes are stored anew
    KEPT_FOR_GOOD = ("kept_text", "kept_container")

    def settle_original(self, digest: str, *, content: bytes | None = None,
                        defer_ocr: bool = False) -> str:
        """:meth:`_settle_original`, an outcome that keeps the bytes for good recorded."""
        outcome = self._settle_original(digest, content=content, defer_ocr=defer_ocr)
        if outcome in self.KEPT_FOR_GOOD:
            with self.db:
                self.db.execute("UPDATE blobs SET kept_reason=? WHERE sha256=?",
                                (outcome, digest))
        return outcome

    def settle_backlog(self, stop: Callable[[], bool]) -> dict[str, int]:
        """Every original over ``DROP_ORIGINALS_ABOVE`` still held and not kept for good,
        largest first, settled (:meth:`settle_original`: dropped once nothing needs its
        bytes) until ``stop()``; ``left``: those not reached. 12-18: 3,000+ originals read
        long ago (a reading another extraction still held at capture, an OCR that ended
        later, captures before compact storage) were never settled again and held 26 GB of
        a full store."""
        rows = [r[0] for r in self.db.execute(
            "SELECT sha256 FROM blobs WHERE kind='content' AND dropped_at IS NULL AND "
            "kept_reason IS NULL AND bytes > ? ORDER BY bytes DESC", (DROP_ORIGINALS_ABOVE,))]
        counts: dict[str, int] = {}
        for number, digest in enumerate(rows):
            if stop():
                counts["left"] = len(rows) - number
                break
            outcome = self.settle_original(digest)
            counts[outcome] = counts.get(outcome, 0) + 1
        return counts

    def _settle_original(self, digest: str, *, content: bytes | None = None,
                         defer_ocr: bool = False) -> str:
        """Drop a captured original once nothing needs its bytes, as the mail capture
        does (``MailCaptureStore.settle_original``): over ``DROP_ORIGINALS_ABOVE``
        (256 KiB), not a text, not a container (its members are cited from its bytes),
        no current version awaiting a reading of it, and every reading a reader makes of
        it (each captured name and type of these bytes, without and with each pinned OCR
        text) made from the bytes and kept in its ``.dropped`` form with its quickXorHash
        (written before the bytes go). Its versions keep their ``content_sha256`` pin,
        their item ids and eTags: the verified refetch handle
        (:meth:`refetch_original`). ``defer_ocr`` (``compact --defer-ocr``): a scan whose
        OCR is pending is dropped too and its current versions read ``ocr_deferred``
        (text layer kept; a later walk re-fetches and OCR-reads it). Returns the outcome
        (``dropped``, ``kept_small``, ``kept_pending``, ``kept_text``,
        ``kept_container``, ``kept_unreadable``, ``unreferenced``, ``absent``)."""
        row = self.db.execute("SELECT bytes FROM blobs WHERE sha256=?", (digest,)).fetchone()
        if row is None or _SHA256.fullmatch(digest) is None:
            return "absent"
        dropped = self.original_dropped(digest)
        if dropped and (content is None or sha256(content).hexdigest() != digest):
            return "dropped"
        if row["bytes"] <= DROP_ORIGINALS_ABOVE:
            return "kept_small"
        if self.db.execute("SELECT 1 FROM items WHERE text_sha256=? LIMIT 1",
                           (digest,)).fetchone() is not None:
            self._compress(digest)   # bytes that are their own text: kept, compressed
            return "kept_text"
        captured = self.db.execute(
            "SELECT l1_handle, record, text_status, text_sha256 FROM items WHERE "
            "content_sha256=? AND content_status=?", (digest, CAPTURED)).fetchall()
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
            mime, name = file_type(json.loads(found["record"]))
            if is_container(content, name, mime):
                return "kept_container"
            keys.add((mime, name, None))
            if ocr_digest(dict(found)) is not None:
                keys.add((mime, name, ocr_digest(dict(found))))
        kept = read_dropped(self.blobs, digest)
        have = dict(kept["readings"]) if kept is not None else {}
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
        for found in pending:   # OCR put off: the text layer stays the reading
            self.fill_text(found["l1_handle"], OCR_DEFERRED, found["text_sha256"])
        with self.db:
            self.db.execute("UPDATE blobs SET dropped_at=COALESCE(dropped_at, ?), "
                            "stored_bytes=? WHERE sha256=?", (self.now(), size, digest))
        blob_path(self.blobs, digest).unlink(missing_ok=True)
        return "dropped"

    def reader_stale_rows(self, drive_id: str, root_path: str, limit: int, *,
                          needs: str | None = None) -> list[dict[str, Any]]:
        """Current versions under a root whose text an earlier reader could not read
        (``failed``/``unsupported``, an image whose OCR exited ``recognize_exit``) and the
        current one reads or classifies (``captured_text.REREAD_GENERATION``): each is
        offered until it is read or given up once per generation (an ``item_events`` row
        ``text_reread:<generation>``), not while its backoff runs
        (``text_reread_attempts.next_at``). Never tried first, then those with a try
        counted (fewest first), then those only the source failed (no try counted), each
        the least recently tried first, then the oldest version: a file that keeps
        failing never stands before the others.

        ``needs`` splits the work by what it costs, each part chosen in SQL so one never
        hides another behind its limit: ``name`` (a type that holds no text: classified
        by its name, no bytes read), ``stored`` (the original is held) and ``refetch``
        (the original was dropped: one guarded GET each); None: all of them."""
        from .captured_text import IMAGE_OCR_SUFFIXES, REREAD_GENERATION, REREAD_SUFFIXES
        from .text_formats import NAME_ONLY_SUFFIXES
        named = NAME_ONLY_SUFFIXES
        low = "lower(json_extract(i.record, '$.name'))"

        def like(suffixes: tuple[str, ...]) -> tuple[str, list[str]]:
            parts = ["instr(substr(" + low + ", 2), '.') = 0" if suffix == ""
                     else low + " LIKE ?" for suffix in suffixes]
            return "(" + " OR ".join(parts) + ")", [f"%{x}" for x in suffixes if x]

        names, name_args = like(REREAD_SUFFIXES)
        by_name, by_name_args = like(named)
        images, image_args = like(IMAGE_OCR_SUFFIXES)
        dropped = ("i.content_sha256 IN (SELECT sha256 FROM blobs WHERE dropped_at IS NOT "
                   "NULL)")
        kind, kind_args = "", []
        if needs == "name":
            kind, kind_args = f" AND {by_name}", by_name_args
        elif needs == "stored":
            kind, kind_args = f" AND NOT {by_name} AND NOT {dropped}", by_name_args
        elif needs == "refetch":
            kind, kind_args = f" AND NOT {by_name} AND {dropped}", by_name_args
        return [dict(r) for r in self.db.execute(
            "SELECT i.* FROM items i LEFT JOIN text_reread_attempts a "
            "ON a.l1_handle = i.l1_handle AND a.generation = ? "
            "WHERE i.drive_id=? AND i.root_path=? AND i.superseded_at IS NULL "
            "AND i.content_status=? AND (i.text_status IN ('failed', 'unsupported') "
            f"OR (i.text_status = 'ocr_failed:recognize_exit' AND {images})) "
            f"AND {names}{kind} AND i.l1_handle NOT IN (SELECT l1_handle FROM item_events "
            "WHERE event = ?) AND (a.next_at IS NULL OR a.next_at <= ?) "
            "ORDER BY a.l1_handle IS NOT NULL, COALESCE(a.attempts, 0) = 0, "
            "a.attempts, a.last_at, "
            "i.version_id LIMIT ?",
            (str(REREAD_GENERATION), drive_id, root_path, CAPTURED, *image_args,
             *name_args, *kind_args,
             f"text_reread:{REREAD_GENERATION}", self.now(), limit)).fetchall()]

    def mark_reread(self, handle: str) -> None:
        """Record that the current reader generation tried a version's text again."""
        from .captured_text import REREAD_GENERATION
        with self.db:
            self.db.execute("INSERT INTO item_events VALUES (?,?,?)",
                            (handle, f"text_reread:{REREAD_GENERATION}", self.now()))

    def note_reread_failure(self, handle: str, error: str, *, counted: bool,
                            at: str | None = None) -> bool:
        """Record a failed refetch of ``handle``'s original for a text re-read: ``error``
        a fixed-vocabulary token, never a message or URL. ``counted`` (a failure of this
        file alone): one more try, the next one after the backoff, and past
        ``REREAD_MAX_ATTEMPTS`` the version is given up (marked tried, kept as a named
        gap; returns True). Not ``counted`` (the source as a whole failed): no try is
        recorded, only the time, so it goes behind the others next run. ``at``: when the
        refetch failed (default now)."""
        from .captured_text import REREAD_GENERATION
        generation, now = str(REREAD_GENERATION), at or self.now()
        row = self.db.execute("SELECT attempts FROM text_reread_attempts WHERE "
                              "l1_handle=? AND generation=?", (handle, generation)).fetchone()
        attempts = (0 if row is None else row["attempts"]) + (1 if counted else 0)
        gave_up = counted and attempts >= REREAD_MAX_ATTEMPTS
        next_at = (_stamp(self._clock() + timedelta(
            hours=REREAD_BACKOFF_HOURS * 2 ** (attempts - 1)))
            if counted and not gave_up else None)
        with self.db:
            self.db.execute(
                "INSERT INTO text_reread_attempts VALUES (?,?,?,?,?,?,?) ON CONFLICT "
                "(l1_handle, generation) DO UPDATE SET attempts=excluded.attempts, "
                "last_error=excluded.last_error, last_at=excluded.last_at, "
                "next_at=COALESCE(excluded.next_at, text_reread_attempts.next_at), "
                "gave_up_at=excluded.gave_up_at",
                (handle, generation, attempts, error, now, next_at,
                 now if gave_up else None))
        if gave_up:
            self.mark_reread(handle)
        return gave_up

    def note_download_ok(self) -> None:
        """Record that a download from the source succeeded now (``meta``
        ``download_ok_at``): the evidence that a file failing again since is failing on
        its own (``failed_since_download``)."""
        with self.db:
            self.db.execute("INSERT INTO meta VALUES ('download_ok_at', ?) ON CONFLICT "
                            "(key) DO UPDATE SET value=excluded.value", (self.now(),))

    def failed_since_download(self, handle: str) -> bool:
        """Whether ``handle``'s re-read refetch failed before (this generation) and the
        source has served a download since (``note_download_ok``, at or after it)."""
        from .captured_text import REREAD_GENERATION
        return self.db.execute(
            "SELECT 1 FROM text_reread_attempts a JOIN meta m ON m.key='download_ok_at' "
            "WHERE a.l1_handle=? AND a.generation=? AND m.value >= a.last_at",
            (handle, str(REREAD_GENERATION))).fetchone() is not None

    def reread_gaps(self, drive_id: str, root_path: str) -> list[dict[str, Any]]:
        """The current versions under a root whose text re-read this generation gave up
        after ``REREAD_MAX_ATTEMPTS`` failed refetches: handle, tries, last error token and
        time. Their earlier text status stands; nothing is read for them."""
        from .captured_text import REREAD_GENERATION
        return [dict(r) for r in self.db.execute(
            "SELECT a.l1_handle, a.attempts, a.last_error, a.last_at, a.gave_up_at "
            "FROM text_reread_attempts a JOIN items i ON i.l1_handle = a.l1_handle "
            "WHERE a.generation=? AND a.gave_up_at IS NOT NULL AND i.drive_id=? AND "
            "i.root_path=? AND i.superseded_at IS NULL ORDER BY i.version_id",
            (str(REREAD_GENERATION), drive_id, root_path)).fetchall()]

    def ocr_deferred_rows(self, drive_id: str, root_path: str, limit: int
                          ) -> list[dict[str, Any]]:
        """Current versions under a root whose OCR was put off with their bytes
        dropped (``ocr_deferred``), oldest first."""
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM items WHERE drive_id=? AND root_path=? AND superseded_at IS NULL "
            "AND content_status=? AND text_status=? ORDER BY version_id LIMIT ?",
            (drive_id, root_path, CAPTURED, OCR_DEFERRED, limit)).fetchall()]

    def compact(self, *, vacuum: bool = True, defer_ocr: bool = False,
                free_bytes: Callable[[Path], int] = lambda path: shutil.disk_usage(path).free
                ) -> dict[str, Any]:
        """One-time compaction of a store captured before compact storage (CLI
        ``compact``), as ``MailCaptureStore.compact``: every text stored as it is is
        compressed; every original nothing needs is dropped (:meth:`settle_original`);
        then the SQLite file is rewritten (``VACUUM INTO``, checked, swapped in
        atomically) when the free disk covers it. Counts and bytes only. Never beside a
        capture (the CLI holds the host's cycle lock)."""
        result: dict[str, Any] = {"bytes_before": self._disk_bytes(), "compressed": 0,
                                  "outcomes": {}}
        for (digest,) in self.db.execute(
                "SELECT sha256 FROM blobs WHERE kind='text' AND dropped_at IS NULL "
                "ORDER BY sha256").fetchall():
            if self.db.execute("SELECT 1 FROM items WHERE content_sha256=? LIMIT 1",
                               (digest,)).fetchone() is None:
                result["compressed"] += self._compress(digest)
        for (digest,) in self.db.execute(
                "SELECT DISTINCT content_sha256 FROM items WHERE content_status=? AND "
                "content_sha256 IS NOT NULL ORDER BY content_sha256", (CAPTURED,)).fetchall():
            outcome = self.settle_original(digest, defer_ocr=defer_ocr)
            result["outcomes"][outcome] = result["outcomes"].get(outcome, 0) + 1
        result["ocr_deferred"] = self.db.execute(
            "SELECT COUNT(*) FROM items WHERE superseded_at IS NULL AND text_status=?",
            (OCR_DEFERRED,)).fetchone()[0]
        result["vacuum"] = self._vacuum(free_bytes) if vacuum else "skipped:not_asked"
        result["bytes_after"] = self._disk_bytes()
        return result

    def compress_originals(self, *, min_saving: float = ORIGINALS_MIN_SAVING,
                           max_seconds: float | None = None,
                           monotonic: Callable[[], float] = time.monotonic
                           ) -> dict[str, Any]:
        """Originals the store keeps as their bytes (small ones, containers, ones it could
        not read: :meth:`settle_original` keeps them) stored zlib-compressed instead, as
        the texts are (storage-arch-1215: 321,607 originals, 39.6 GB, held as they are;
        a 300-file sample compressed 1.56x, its non-PDF/Office/image files 2.24x). Every
        reader reads them unchanged: :meth:`blob` (and the offload reader of
        ``operator_api.prepared_area``) open the ``.z`` form and re-hash it. A version
        whose bytes a reading still needs (:meth:`_pending_rows`) keeps its bytes file, as
        does one that would save less than ``min_saving``. Bounded by ``max_seconds``
        (the caller holds the capture's cycle lock); a later run goes on where this one
        stopped (a compressed original is no longer held as its bytes). Counts and bytes
        only."""
        started = monotonic()
        out: dict[str, Any] = {"compressed": 0, "kept_saving_small": 0, "kept_pending": 0,
                               "kept_absent": 0, "bytes_before": 0, "bytes_after": 0,
                               "stopped_at_time": False}
        for (digest,) in self.db.execute(
                "SELECT sha256 FROM blobs WHERE kind <> 'text' AND dropped_at IS NULL "
                "AND stored_bytes IS NULL AND kept_plain_at IS NULL ORDER BY sha256"
        ).fetchall():
            if max_seconds is not None and monotonic() - started > max_seconds:
                out["stopped_at_time"] = True
                break
            raw = blob_path(self.blobs, digest)
            if not raw.exists():
                out["kept_absent"] += 1
                continue
            if self._pending_rows(digest):
                out["kept_pending"] += 1
                continue
            size = raw.stat().st_size
            outcome = self._compressed(digest, min_saving)
            if outcome == "compressed":
                out["compressed"] += 1
                out["bytes_before"] += size
                out["bytes_after"] += blob_path(self.blobs, digest,
                                                COMPRESSED_SUFFIX).stat().st_size
            elif outcome == "plain":
                out["kept_saving_small"] += 1
            else:   # unreadable, unverified, gone meanwhile: kept, tried again next run
                out[f"kept_{outcome}"] = out.get(f"kept_{outcome}", 0) + 1
        return out

    # The mail store's own measure and rewrite (same attributes: ``db``, ``path``,
    # ``root``, ``blobs``, ``_reopen``), one copy of each.
    _disk_bytes = MailCaptureStore._disk_bytes
    _vacuum = MailCaptureStore._vacuum

    # ---------------------------------------------------------------- reads (per reader)

    def _row_visible(self, row: Mapping[str, Any], actor: Any, audience: Any,
                     latest: Mapping[str, Any] | None = None,
                     acls: dict[str, Any] | None = None) -> bool:
        """The reader may see this version (its path keys and item permissions) and the
        item as it was last captured: a revoked permission or a move into a folder the
        reader may not see hides the item's history too, and an item gone from the scope
        to where the capture could not see it (``absent_after_resync``) is hidden from
        every reader. ``acls``: the item permissions already parsed in this listing, by
        their recorded text (a library's files share a few: each is parsed once)."""
        if not isinstance(actor, Actor) or not isinstance(audience, LiveSourceAudience):
            return False
        if not audience.visible_all(actor, json.loads(row["resources"]),
                                    _parsed_acl(row["source_acl"], acls)):
            return False
        if latest is None or latest["version_id"] < row["version_id"]:
            latest = self._item_latest(row)
        if latest["removed_reason"] == ABSENT:
            return False
        return latest["version_id"] == row["version_id"] or audience.visible_all(
            actor, json.loads(latest["resources"]), _parsed_acl(latest["source_acl"], acls))

    def _item_latest(self, row: Mapping[str, Any]) -> sqlite3.Row:
        """The latest captured version of ``row``'s item (by version id)."""
        return self.db.execute("SELECT version_id, resources, source_acl, removed_reason "
                               "FROM items WHERE drive_id=? AND item_id=? "
                               "ORDER BY version_id DESC LIMIT 1",
                               (row["drive_id"], row["item_id"])).fetchone()

    def _drives(self, actor: Any, audience: Any) -> list[str]:
        """Captured drives where this reader holds any grant (items are checked one by one)."""
        if not isinstance(actor, Actor) or not isinstance(audience, LiveSourceAudience):
            return []
        return [r[0] for r in self.db.execute("SELECT DISTINCT drive_id FROM items "
                                              "ORDER BY drive_id")
                if audience.may_read_any(actor, f"sharepoint:{r[0]}:")]

    def _visible_rows(self, actor: Any, audience: Any, where: str = "superseded_at IS NULL",
                      params: Sequence[Any] = ()) -> Iterator[sqlite3.Row]:
        drives = self._drives(actor, audience)
        if not drives:
            return
        marks = ",".join("?" * len(drives))
        rows = self.db.execute(f"SELECT * FROM items WHERE drive_id IN ({marks}) AND "
                               f"{where} ORDER BY drive_id, item_id, version_id",
                               (*drives, *params))
        first = rows.fetchone()
        if first is None:
            return
        # Every item's latest version (``_item_latest``) in one read, made while the
        # listing's statement is open: the same read transaction, so the same snapshot.
        latest = {(r["drive_id"], r["item_id"]): r for r in self.db.execute(
            f"SELECT drive_id, item_id, MAX(version_id) AS version_id, resources, "
            f"source_acl, removed_reason FROM items WHERE drive_id IN ({marks}) "
            f"GROUP BY drive_id, item_id", tuple(drives))}
        acls: dict[str, Any] = {}
        for row in itertools.chain((first,), rows):
            if self._row_visible(row, actor, audience,
                                 latest.get((row["drive_id"], row["item_id"])), acls):
                yield row

    def resolve(self, handle: Any, actor: Actor, audience: LiveSourceAudience, *,
                text: bool = True, ahead: "ReadAhead | None" = None,
                people: Any = None) -> dict[str, Any] | None:
        """The captured version a handle names, offline, for a reader who may see the
        item (path keys and item permissions recorded at capture); ``None`` when not
        visible or never captured (indistinguishable). ``#sha256=<hex>`` must name the
        version's pinned bytes; ``page=<n>`` (a paged file) narrows ``content_text`` to
        that page. Shape for ``claim_checks`` rows (field paths ``row.<name>``;
        ``row.content_text`` is the extracted text the mention extractor read), plus the
        last capture that saw the version (``last_seen_at``), the item permissions
        recorded then (``source_acl``) and those of the item's latest captured version
        (``item_source_acl``: a permission revoked since applies to every older
        version too, as :meth:`_row_visible` applies it). ``text=False`` (a visibility
        decision) reads no text blob: ``content_text`` is None and a page is not checked
        against the text. A member of a captured zip/.msg/.eml file
        (``&member=<path>&member_sha256=<hex>``, ``integrations.captured_text``) resolves
        for a reader who may see its container, as that member (``text``: its text, or a
        page's). A file carrying someone's mail (a saved .msg or .eml) resolves as any other:
        whose mail it carries decides nothing (DOC-008's withholding retired 2026-12-08).
        Machine-only: values are raw."""
        if isinstance(handle, str):
            base, page = cited_page(handle)
            member = split_member(base)
            if member is not None:
                return self._resolve_member(handle, member, page, actor, audience, text,
                                            people)
        try:
            (drive_id, item_id), etag, extra = parse_handle(handle, SCHEME, 2)
        except ValueError:
            return None
        if set(extra) - {"sha256", "page"}:
            return None
        # ``ahead``: the same rows, read for many handles at once (``ReadAhead``).
        version = version_handle(drive_id, item_id, etag)
        row = ahead.latest(version) if ahead is not None else self._latest(version)
        item_latest = (ahead.item_latest(row) if ahead is not None and row is not None
                       else None)
        if row is None or not self._row_visible(row, actor, audience, item_latest):
            return None
        if "sha256" in extra and extra["sha256"] != row["content_sha256"]:
            return None
        record = json.loads(row["record"])
        found = None if not text else captured_text(self.blobs, {
            **record, **{key: row[key] for key in _CONTENT_COLUMNS}})
        content_text = None if found is None else found.text
        page = None
        if "page" in extra:
            page = _page_number(extra["page"])
            if page is None or not is_paged_file(record):
                return None
            if text:
                content_text = None if found is None else found.page(page)
                if content_text is None:
                    return None
        # The class the scope gave the library now (a reclassification applies to
        # every captured version).
        security_class = (ahead.drive_class(row["drive_id"]) if ahead is not None
                          else self.drive_class(row["drive_id"]))
        library_class = ({} if security_class is None
                         else {"library_security_class": security_class})
        out = {"relation": "sharepoint.driveItems", "l1_handle": row["l1_handle"],
               "lineage": LINEAGE, "recorded_at": row["recorded_at"],
               "superseded_at": row["superseded_at"], "removed_reason": row["removed_reason"],
               "last_seen_at": row["last_seen_at"], "digest": row["digest"],
               "source_acl": json.loads(row["source_acl"]),
               "item_source_acl": json.loads((item_latest or self._item_latest(row))
                                             ["source_acl"]),
               # How old the captured state of the version's root is (module docstring,
               # Refresh walks): stale completeness never reads as fresh.
               "root_full_walk": (ahead.full_walk_age(row["drive_id"], row["root_path"])
                                  if ahead is not None
                                  else self.full_walk_age(row["drive_id"], row["root_path"])),
               "row": {**record, **library_class,
                       "portal_metadata": taxonomy.stated_metadata(record),
                       "content_status": row["content_status"],
                       "content_sha256": row["content_sha256"],
                       "text_status": row["text_status"], "content_text": content_text}}
        if found is not None and found.skipped_by_cap is not None:
            out["row"]["skipped_by_cap"] = found.skipped_by_cap   # the text's pages only
        if page is not None:
            out["page"] = page
        return out

    def _resolve_member(self, handle: str, member: tuple[str, str, str | None],
                        page: int | None, actor: Actor, audience: LiveSourceAudience,
                        text: bool, people: Any = None) -> dict[str, Any] | None:
        """:meth:`resolve` of a container member: the container's gate (its pinned bytes),
        then the member (``text=False``: no text read)."""
        container, path, digest = member
        view = self.resolve(container, actor, audience, text=False)
        if view is None or view.get("page") is not None or "#sha256=" not in container:
            return None
        row = {"container": container, "path": path, "content_sha256": digest,
               "content_text": None}
        if text:
            found = member_view(self.blobs, view["row"], path, digest, page)
            if found is None:
                return None
            row.update(found)
        out = {**view, "relation": "sharepoint.containerMembers", "l1_handle": handle,
               "row": row}
        if page is not None:
            out["page"] = page
        return out

    def content(self, handle: Any, actor: Actor, audience: LiveSourceAudience) -> bytes | None:
        """Captured bytes of a visible version (re-hashed), or ``None`` (none captured,
        or an original the store dropped: :meth:`original_reading`,
        :meth:`refetch_original`)."""
        resolved = self.resolve(handle, actor, audience, text=False)
        if resolved is None or resolved["row"]["content_sha256"] is None \
                or self.original_dropped(resolved["row"]["content_sha256"]):
            return None
        return self.blob(resolved["row"]["content_sha256"])

    def original_verified(self, handle: Any, actor: Actor, audience: LiveSourceAudience
                          ) -> bool:
        """Whether a visible version's original verifies: its held bytes hash to the pin
        (``blob_digest_mismatch`` raises), or the store dropped it and its ``.dropped``
        record is whole."""
        resolved = self.resolve(handle, actor, audience, text=False)
        if resolved is None or resolved["row"]["content_sha256"] is None:
            return False
        digest = resolved["row"]["content_sha256"]
        if self.original_dropped(digest):
            return True   # original_dropped reads the .dropped record whole
        self.blob(digest)
        return True

    def original_reading(self, handle: Any, actor: Actor, audience: LiveSourceAudience
                         ) -> Any:
        """The reading kept of a visible version's dropped original
        (``captured_text.CapturedText``: the reading its bytes gave), or None (not
        visible, not dropped, or no such reading kept)."""
        resolved = self.resolve(handle, actor, audience, text=False)
        return None if resolved is None else self.kept_reading(resolved["l1_handle"])

    def kept_reading(self, l1_handle: str) -> Any:
        """:meth:`original_reading` for a version a gate already let its reader see."""
        row = self._latest(l1_handle)
        if row is None or not self.original_dropped(row["content_sha256"]):
            return None
        return captured_text(self.blobs, {**json.loads(row["record"]),
                                          **{key: row[key] for key in _CONTENT_COLUMNS}})

    def refetch_original(self, handle: Any, actor: Actor, audience: LiveSourceAudience,
                         reader: Any, reader_actor: Actor) -> bytes | None:
        """A visible version's original bytes: held ones, or for a dropped one one
        guarded GET through ``reader`` (``SharePointReader.get_content`` of its item, as
        ``reader_actor``) returned only when they hash to the version's pin; never stored.
        None when not visible, gone or changed at the source."""
        resolved = self.resolve(handle, actor, audience, text=False)
        if resolved is None or resolved["row"]["content_sha256"] is None:
            return None
        digest = resolved["row"]["content_sha256"]
        if not self.original_dropped(digest):
            return self.blob(digest)
        try:
            read = reader.get_content(reader_actor, resolved["row"]["id"],
                                      max_bytes=MAX_DECLARED_CONTENT_BYTES)
        except (NotVisible, SourceNotFound, SourceUnavailable):
            return None
        content = read.get("content")
        if not isinstance(content, bytes) or sha256(content).hexdigest() != digest:
            return None
        return content

    def history(self, actor: Actor, audience: LiveSourceAudience, handle: Any
                ) -> list[dict[str, Any]]:
        """Every validity interval of every captured version of the item a handle names
        that this reader may see, oldest first (``[]`` when not visible)."""
        found = self.resolve(handle, actor, audience)
        if found is None:
            return []
        row = self._latest(found["l1_handle"])
        out = []
        for version in self.db.execute(
                "SELECT * FROM items WHERE drive_id=? AND item_id=? ORDER BY recorded_at, "
                "version_id", (row["drive_id"], row["item_id"])):
            if self._row_visible(version, actor, audience):
                out.append({key: version[key] for key in (
                    "l1_handle", "etag", "path", "recorded_at", "superseded_at",
                    "removed_reason", "digest", "content_status", "content_sha256")})
        return out

    def index(self, actor: Actor, audience: LiveSourceAudience, *, limit: int | None = 5000
              ) -> dict[str, Any]:
        """Current captured versions this reader may see, as identifiers only
        (``visible_current``; at most ``limit``, every one when None); ``state`` names
        that list: the same state, the same list."""
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int)
                                  or not 1 <= limit <= 100_000):
            raise CaptureError("limit_invalid")
        state, rows = self.visible_current(actor, audience)
        kept = rows if limit is None else rows[:limit]
        items = [{"drive_id": r[0], "item_id": r[1], "l1_handle": r[2],
                  "content_sha256": r[3], "recorded_at": r[4]} for r in kept]
        return {"items": items, "truncated": len(rows) > len(kept), "lineage": LINEAGE,
                "state": state}

    # The columns a version's visibility is decided on (``_row_visible``), and those
    # ``index`` lists: the visible-rows snapshot (``visible_current``) reads these alone.
    _VISIBILITY_ROWS = ("SELECT version_id, drive_id, item_id, l1_handle, content_sha256, "
                        "recorded_at, superseded_at, removed_reason, resources, source_acl "
                        "FROM items WHERE drive_id IN ({})")

    def content_stamp(self) -> tuple[Any, Any]:
        """The store's version and content state: the last version id and the last item
        event. Every write that adds a version (a new eTag, a move, a column re-read),
        supersedes or removes one, or changes a version's captured bytes or text adds a
        version or records an event (``item_events``), in the same transaction; a listing
        that only sees a version again (``last_seen_at``, its root) or re-reads its
        permissions (``resources``, ``source_acl``) changes neither. Read in one
        statement (one snapshot)."""
        row = self.db.execute("SELECT (SELECT MAX(version_id) FROM items), "
                              "(SELECT MAX(rowid) FROM item_events)").fetchone()
        return (row[0], row[1])

    def visible_current(self, actor: Any, audience: Any) -> tuple[Any, list[tuple]]:
        """(state, rows): this reader's current captured versions it may see now
        (``_visible_rows``: the version's path keys and item permissions, and its item's
        latest version's), as (drive_id, item_id, l1_handle, content_sha256, recorded_at)
        in drive, item and version order. Kept per reader and audience on this store
        object: each call reads the visibility columns of every version again
        (``_VISIBILITY_ROWS``: no record, so far less than a listing's ``SELECT *``) and
        decides again only a version whose own inputs, or its item's latest version's,
        changed since (a new version, a supersession or removal, a permission re-read):
        the same decision ``_row_visible`` makes, made once per state of its inputs.
        ``state`` changes exactly when the list does (a new list is a new state)."""
        drives = self._drives(actor, audience)
        if not drives:
            return ("none",), []
        memo_all = self.__dict__.setdefault("_visibility_memo", {})
        key = (actor, id(audience))
        held = memo_all.get(key)
        if held is None or held["audience"] is not audience or held["drives"] != drives:
            held = memo_all[key] = {"audience": audience, "drives": drives, "rows": {},
                                    "acls": {}, "list": None, "state": 0}
            while len(memo_all) > 8:   # a few readers per store object
                memo_all.pop(next(iter(memo_all)))
        # Read before the rows: a write between the two leaves the list kept under an
        # older stamp, so the next call reads again.
        stamp = self.visibility_stamp()
        if stamp is not None and held["list"] is not None and held.get("stamp") == stamp:
            return (id(held), held["state"]), held["list"]   # no visibility input changed
        decided: dict[int, tuple] = held["rows"]
        acls: dict[str, Any] = held["acls"]
        # Item permissions are few texts shared by many versions: each kept once.
        texts: dict[str, str] = held.setdefault("texts", {})
        rows = self.db.execute(self._VISIBILITY_ROWS.format(",".join("?" * len(drives))),
                               tuple(drives)).fetchall()
        # Read in table order (one pass over the file, no sort in SQL): each item's
        # latest version is its highest version id, and the list is put in drive, item and
        # version order here.
        latest: dict[tuple[str, str], sqlite3.Row] = {}
        for row in rows:
            held_row = latest.get((row[1], row[2]))
            if held_row is None or held_row[0] < row[0]:
                latest[(row[1], row[2])] = row
        out: list[tuple] = []
        seen: dict[int, tuple] = {}
        for row in rows:
            top = latest[(row[1], row[2])]
            inputs = (row[8], texts.setdefault(row[9], row[9]), top[0], top[7], top[8],
                      texts.setdefault(top[9], top[9]))
            kept = decided.get(row[0])
            if kept is not None and kept[0] == inputs:
                visible = kept[1]
            else:
                visible = self._row_visible(row, actor, audience, top, acls)
            seen[row[0]] = (inputs, visible)
            if visible and row[6] is None:
                out.append((row[1], row[2], row[0], row[3], row[4], row[5]))
        out.sort()
        out = [(drive, item, handle, digest, at) for drive, item, _v, handle, digest, at in out]
        held["rows"] = seen
        held["stamp"] = stamp
        if held["list"] != out:
            held["list"], held["state"] = out, held["state"] + 1
        return (id(held), held["state"]), held["list"]

    _VISIBILITY_TRIGGERS = ("items_visibility_insert", "items_visibility_delete",
                            "items_visibility_update")

    def visibility_stamp(self) -> str | None:
        """The store's visibility stamp (``_DDL``: every insert or delete of a version, and
        every update changing a column ``visible_current`` decides or lists on, bumps it
        in its own transaction), or None when this store cannot vouch for it: a store
        whose writer has not added the three triggers yet, or with no stamp row. Read in
        one statement (one snapshot)."""
        try:
            row = self.db.execute(
                "SELECT (SELECT COUNT(*) FROM sqlite_master WHERE type = 'trigger' AND "
                "tbl_name = 'items' AND name IN (?, ?, ?)), "
                "(SELECT value FROM meta WHERE key = 'visibility_stamp')",
                self._VISIBILITY_TRIGGERS).fetchone()
        except sqlite3.Error:
            return None
        if row is None or row[0] != len(self._VISIBILITY_TRIGGERS) or row[1] is None:
            return None
        return str(row[1])

    def audience_check(self, audience: LiveSourceAudience) -> Callable[[Actor, str], bool]:
        """A ``ReadPolicy`` audience check for the ``sharepoint`` prefix: a captured drive
        where this reader holds any grant; each item is re-gated by :meth:`item_gate`."""
        drives: dict[Any, frozenset[str]] = {}   # one read per reader per check built

        def check(actor: Actor, drive_id: str) -> bool:
            if actor not in drives:
                drives[actor] = frozenset(self._drives(actor, audience))
            return drive_id in drives[actor]
        return check

    def item_gate(self, audience: LiveSourceAudience) -> Callable[[Actor, str], bool]:
        """An ``operating.ontology_tools`` ``item_gate``: a ``sharepoint://`` handle is
        readable only when it resolves offline for this reader."""
        return lambda actor, handle: self.resolve(handle, actor, audience,
                                                  text=False) is not None

    def rows(self, actor: Actor, audience: LiveSourceAudience) -> Callable[[str], Any]:
        """A ``claim_checks`` ``Rows`` callable bound to one reader."""
        return lambda handle: self.resolve(handle, actor, audience)

    def completeness(self, actor: Actor, audience: LiveSourceAudience) -> dict[str, Any]:
        """Per captured root this reader may see (its folder keys): walk status, capture
        times and the reader's visible files whose bytes are not captured: over the
        content cap (a terminal outcome, counted apart) or unreadable (incomplete). A
        root with a current file withheld from this reader is not complete for it
        (nothing is counted about that file). A root the reader may not see has no
        entry."""
        roots = []
        if isinstance(actor, Actor) and isinstance(audience, LiveSourceAudience):
            for root in self.db.execute("SELECT * FROM roots ORDER BY drive_id, root_path"):
                if not audience.allows_all(actor, _keys(root["drive_id"], root["root_path"],
                                                        True)):
                    continue
                current = self.db.execute(
                    "SELECT * FROM items WHERE drive_id=? AND root_path=? AND "
                    "superseded_at IS NULL", (root["drive_id"], root["root_path"])).fetchall()
                visible = [r for r in current if self._row_visible(r, actor, audience)]
                exceeds = sum(1 for r in visible if r["content_status"] == EXCEEDS_CAP)
                not_text = sum(1 for r in visible if r["content_status"] == NOT_TEXT)
                unavailable = sum(1 for r in visible
                                  if r["content_status"].startswith(_UNAVAILABLE))
                skipped = sum(1 for r in visible if r["content_status"] == CONTENT_SKIPPED)
                withheld = len(visible) < len(current)
                roots.append({
                    "drive_id": root["drive_id"], "root": root["root_path"],
                    "status": root["status"], "reason": root["reason"],
                    "last_run_at": root["last_run_at"],
                    "last_complete_at": root["last_complete_at"],
                    "rounds_complete": root["rounds_complete"],
                    **self.full_walk_age(root["drive_id"], root["root_path"]),
                    "current_files": len(visible), "content_exceeds_cap": exceeds,
                    "content_not_text": not_text,
                    "content_unavailable": unavailable, "content_skipped": skipped,
                    "withheld_for_reader": withheld,
                    # Listed to the end, unread bytes only from a metadata-only capture.
                    "metadata_complete": ((root["status"] == "complete"
                                           or root["reason"] == CONTENT_NOT_READ)
                                          and not unavailable and not withheld),
                    "complete": (root["status"] == "complete" and not unavailable
                                 and not skipped and not withheld)})
        result: dict[str, Any] = {"lineage": LINEAGE, "roots": roots,
                                  "complete": bool(roots) and all(r["complete"] for r in roots)}
        if roots:
            from .disk_line import room_bytes
            result["store_bound"] = {"max_bytes": self.max_store_bytes,
                                     "bound": ("max_store_bytes" if self.max_store_bytes
                                               is not None else "disk_floor"),
                                     "room_bytes": (None if self.max_store_bytes is not None
                                                    else max(0, room_bytes(self.blobs))),
                                     "full": self.store_full()}
        return result

    def counts(self, actor: Actor, audience: LiveSourceAudience) -> dict[str, int]:
        versions = list(self._visible_rows(actor, audience, "1=1"))
        current = [r for r in versions if r["superseded_at"] is None]
        return {"drives": len({r["drive_id"] for r in current}),
                "files_current": len(current), "versions": len(versions),
                "contents_captured": sum(1 for r in current
                                         if r["content_status"] == CAPTURED),
                "contents_skipped": sum(1 for r in current
                                        if r["content_status"] == CONTENT_SKIPPED),
                "texts_extracted": sum(1 for r in current if r["text_status"] in TEXT_READ),
                "texts_ocr": sum(1 for r in current if r["text_status"] == TEXT_OCR),
                "texts_ocr_unavailable": sum(1 for r in current
                                             if r["text_status"] == OCR_UNAVAILABLE)}


# ------------------------------------------------------------------ capture

def column_set_version(columns: Sequence[str]) -> str:
    """The listItem reader's column-set version for ``columns``: the reader version and
    a digest of the sorted column names. Another value forces one re-read."""
    digest = sha256(_canonical(sorted(columns)).encode("utf-8")).hexdigest()[:16]
    return f"{LIST_ITEM_READER_VERSION}:{digest}"


def _new_counts() -> dict[str, int]:
    return {key: 0 for key in FOLDER_COUNTS}


class _OneDriveOwners:
    """The people guard over one discovery's personal sites: made ready once (its ID
    list, one directory listing) on the first personal site, so a discovery without one
    reads nothing more."""

    def __init__(self, estate: Any) -> None:
        self._estate, self._ready = estate, None

    def unavailable(self, site: Mapping[str, Any]) -> str | None:
        """None to read the site, ``excluded`` for an excluded owner's OneDrive, else
        the typed gap that withholds it (``people_exclusion:<code>``)."""
        guard = people_exclusion.from_api(self._estate)
        if self._ready is None:
            try:
                prepare = getattr(self._estate, "prepare_people", None)
                if prepare is None:
                    raise people_exclusion.ExclusionUnavailable("excluded_people_oids_absent")
                prepare()
                self._ready = ""
            except people_exclusion.ExclusionUnavailable as exc:
                self._ready = "people_exclusion:" + str(exc.args[0] if exc.args else
                                                        "excluded_people_unresolved")
        if self._ready:
            return self._ready
        if not site.get("personal"):
            return "people_exclusion:onedrive_owner_unresolved"
        try:
            guard.refuse_onedrive_path(site["personal"])
        except people_exclusion.PeopleExcluded:
            return "excluded"
        except people_exclusion.ExclusionUnavailable:
            return "people_exclusion:excluded_people_unresolved"
        return None


DISCOVERY_COUNTS = ("sites_seen", "sites_other_host", "sites_personal", "sites_locked",
                    "sites_excluded", "sites_people_excluded", "sites_people_withheld",
                    "sites_listed",
                    "libraries_seen", "libraries_not_document_library", "libraries_excluded",
                    "libraries_covered_by_target", "libraries_planned",
                    "libraries_personal_planned", "libraries_restricted_unclassified",
                    "libraries_carried", "libraries_carry_refused", "libraries_forgotten")
FOLDER_COUNTS = ("folders_listed", "files_seen", "versions_new", "versions_superseded",
                 "unchanged", "moved", "reappeared", "absent_after_resync",
                 "moved_out_of_scope", "contents_captured", "content_bytes",
                 "contents_exceeds_cap", "contents_not_text", "contents_unavailable",
                 "contents_recovered",
                 "texts_extracted", "texts_ocr", "texts_ocr_unavailable", "texts_reextracted",
                 "withheld", "provenance_dropped", "acl_reads", "feed_changes",
                 "permissions_reread", "list_items_read", "list_items_unavailable",
                 "contents_pruned", "list_items_reread", "contents_skipped",
                 "originals_dropped", "ocr_deferred_refetch_failed", "texts_reread",
                 "texts_reread_refetch_failed", "texts_reread_gaps",
                 "texts_reread_auth_refused")


def _count_text(status: str, counts: dict[str, int]) -> None:
    if status in TEXT_READ:
        counts["texts_extracted"] += 1
    if status == TEXT_OCR:
        counts["texts_ocr"] += 1
    elif status == OCR_UNAVAILABLE:
        counts["texts_ocr_unavailable"] += 1


# ``unavailable_detail`` tokens of a read that got no answer from the source at all.
_CONNECTION_DETAILS = frozenset({"timeout", "urlerror", "conn_reset", "conn_refused",
                                 "conn_aborted", "remote_closed", "tls_error", "dns_error",
                                 "transport_failure", "download_incomplete"})


# ``unavailable_detail`` tokens of a refused credential: the run's token, never one file.
_AUTH_DETAILS = frozenset({"http_401", "token_refused", "token_invalid",
                           "credentials_invalid", "missing_env"})


def _refetch_failure(exc: BaseException) -> str:
    """How a failed download counts: ``auth`` (a 401 or a refused/invalid token or
    credential: the source as a whole refuses the run), ``outage`` (throttled: 429 or a
    Retry-After; no connection, no status: the source as a whole is unhealthy),
    ``server`` (a 5xx or a download cut off: this file's own failure, or an outage, as
    the run's other downloads tell; :meth:`SharePointCapture._reread_stale`) or ``file``
    (any other refusal of this one file)."""
    from .live_source_guard import RETRIED_PREFIX, is_transport_failure
    status = getattr(exc, "http_status", getattr(exc, "status", None))
    detail = (unavailable_detail(exc) or "").removeprefix(RETRIED_PREFIX)
    if not isinstance(status, int) or isinstance(status, bool):
        found = re.fullmatch(r"http_(\d{3})", detail)   # the status named in the message
        status = int(found.group(1)) if found else None
    wait = getattr(exc, "retry_after_seconds", None)
    if status == 401 or detail in _AUTH_DETAILS:
        return "auth"
    if status == 429 or (isinstance(wait, (int, float)) and not isinstance(wait, bool)):
        return "outage"
    if (status is not None and 500 <= status <= 599) or detail == "download_incomplete":
        return "server"
    if is_transport_failure(exc) or detail in _CONNECTION_DETAILS:
        return "outage"
    return "file"


# Each streamed download's own temporary file (reader threads stream at once).
_STREAMS = itertools.count()


class _Fetched:
    """One file's bytes as :meth:`SharePointCapture._download` read them: the reader's
    answer, or the refusal it raised, and the temporary file streamed to (removed by
    :meth:`discard` when the bytes are not taken)."""

    __slots__ = ("read", "error", "tmp")

    def __init__(self, read: Mapping[str, Any] | None, error: BaseException | None,
                 tmp: Path | None) -> None:
        self.read, self.error, self.tmp = read, error, tmp

    def discard(self) -> None:
        if self.tmp is not None:
            self.tmp.unlink(missing_ok=True)


class _Extraction:
    """The text extraction of one walk's new files on ``workers`` threads while the walk
    reads the next files (OCR is local CPU work, no source read). At most ``workers``
    files wait; each one's ``finish`` (its text blob and its version row) runs on the
    walking thread, in the order the files were read, when the oldest is harvested or the
    walk drains them (before it saves its position or ends), so no version is recorded,
    and no walk position holds an item, before its text is. ``workers`` 1: inline."""

    def __init__(self, workers: int,
                 read: Callable[..., tuple[str, str | None]] | None = None) -> None:
        self.workers = workers
        # ``read``: the capture's reading (:meth:`SharePointCapture._read_text`: a killable
        # extraction process under a per-document deadline), else ``capture_text`` here.
        self.read = read or (lambda content, record, *, defer_ocr: capture_text(
            content, record, defer_ocr=defer_ocr, image_ocr=True))
        self.pool = (ThreadPoolExecutor(workers, thread_name_prefix="capture-text")
                     if workers > 1 else None)
        self.pending: deque[tuple[str, str | None, Future, Callable[[tuple], None]]] = deque()
        self._digests: Counter[str] = Counter()

    def holds(self, item_id: str) -> bool:
        return any(waiting == item_id for waiting, _digest, _future, _finish in self.pending)

    def holds_digest(self, digest: str | None) -> bool:
        return bool(digest and self._digests.get(digest, 0) > 0)

    def submit(self, item_id: str, content: bytes | Path, record: Mapping[str, Any],
               finish: Callable[[tuple], None], *, defer_ocr: bool = False,
               digest: str | None = None) -> None:
        if self.pool is None:
            finish(self.read(content, record, defer_ocr=defer_ocr))
            return
        if digest:
            # Count before harvesting so an older duplicate file's finish() does not
            # drop a shared blob path that this submission is about to read.
            self._digests[digest] += 1
        try:
            while len(self.pending) >= self.workers:
                self._harvest()
            future = self.pool.submit(self.read, content, record, defer_ocr=defer_ocr)
        except BaseException:
            if digest:
                self._digests[digest] -= 1
                if self._digests[digest] <= 0:
                    del self._digests[digest]
            raise
        self.pending.append((item_id, digest, future, finish))

    def _harvest(self) -> None:
        _item, digest, future, finish = self.pending.popleft()
        if digest:
            self._digests[digest] -= 1
            if self._digests[digest] <= 0:
                del self._digests[digest]
        finish(future.result())

    def drain(self) -> None:
        while self.pending:
            self._harvest()

    def close(self) -> None:
        """Ends the pool; work not harvested (the walk failed) is dropped unrecorded."""
        for _item, _digest, future, _finish in self.pending:
            future.cancel()
        self.pending.clear()
        self._digests.clear()
        if self.pool is not None:
            self.pool.shutdown(wait=True)


class SharePointCapture:
    """Runs capture walks for one scope with one capture actor (module docstring).

    ``readers(drive_id)`` returns the ``SharePointReader`` of a drive (built with
    ``read_permissions=True``); ``site_drive(name)`` resolves a site's default library
    (``graph_read.resolve_site_drive``); ``estate`` (``graph_read.SharePointSites``)
    enumerates sites and libraries for a scope's ``discover`` rule. ``budget_seconds``
    bounds the wall time of every run of this object together (0: spent from the start):
    once spent, no further folder, item permission, file, change or change feed is read,
    and the root it cut ends ``incomplete`` with reason ``time_budget``, never reconciled,
    so a slow scope stops in a reported partial state instead of running into a caller's
    timeout. It is asked before every item's permission read too, so one large folder
    cannot outrun it; a walk it cuts resumes from its stored position (module docstring,
    Resumable walks). Every root after it is deferred (:meth:`_deferred`); each walk but a
    refresh is held to its fair slice of it (:meth:`_sliced_walk`; module docstring,
    Scheduling). ``read_content`` False: a metadata-only capture (metadata, item
    permissions and eTags as ever, no content GET); each new file's content is recorded
    ``skipped_metadata_only`` (``contents_skipped``), a terminal outcome for it, and it
    retries no bytes and prunes none."""

    def __init__(self, store: SharePointCaptureStore, readers: Callable[[str], Any],
                 actor: Actor, *, site_drive: Callable[[str], str] | None = None,
                 estate: Any = None, max_content_bytes: int | None = MAX_CONTENT_BYTES,
                 budget_seconds: float | None = None,
                 monotonic: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 extract_workers: int = EXTRACT_WORKERS,
                 read_content: bool = True, extraction_processes: bool = False,
                 reads: ReadWidth | None = None, walk_width: int = 1) -> None:
        if not isinstance(read_content, bool):
            raise CaptureError("read_content_invalid")
        if isinstance(walk_width, bool) or not isinstance(walk_width, int) \
                or not 1 <= walk_width <= MOST_WALKS:
            raise CaptureError("walk_width_invalid")
        # Roots walked at once (``_ConcurrentWalks``); 1: one after another.
        self.walk_width = walk_width
        self._walk_pools: list[_ConcurrentWalks] = []
        # INT-010: each file's text read in a killable extraction process (mail's
        # ``_Extractors``: scrubbed environment, kernel boundary, per-document deadline),
        # so a file that wedges a parser is its own named gap, never a stuck walk.
        self.extraction_processes = bool(extraction_processes)
        self._extractors: Any = None
        self._extractors_lock = threading.Lock()
        self.read_content = read_content
        if max_content_bytes is not None and (
                isinstance(max_content_bytes, bool) or not isinstance(max_content_bytes, int)
                or max_content_bytes < 1):
            raise CaptureError("max_content_bytes_invalid")
        if budget_seconds is not None and (isinstance(budget_seconds, bool) or not isinstance(
                budget_seconds, (int, float)) or not budget_seconds >= 0):
            raise CaptureError("budget_seconds_invalid")
        self.store, self.readers, self.actor = store, readers, actor
        self.site_drive, self.estate = site_drive, estate
        # How many of a walk's listed children are read at once (module docstring,
        # Reading ahead); None: one at a time.
        self.reads = reads or ReadWidth.inline()
        self.max_content_bytes = max_content_bytes
        self.list_item_columns: tuple[str, ...] = ()
        self.permission_reread_hours = PERMISSION_REREAD_HOURS
        self.planned: list[tuple[str, str]] = []   # the last run's (drive id, root)
        # A caller's priority (:meth:`_retry_first`): degraded versions whose record it
        # selects get their bytes retried before any root is walked; their counts.
        self.retry_first: Callable[[Mapping[str, Any]], bool] | None = None
        self.first_counts = _new_counts()
        # The handles that first pass tried this run: each is retried at most once a run,
        # so a root's own :meth:`_repair` skips them.
        self.first_tried: set[str] = set()
        # The items whose bytes a read failed this run (walk, named pass or retry): a
        # sliced walk's next slice starts with a repair (:meth:`_repair`), which never reads
        # them again this run (each failed read is retried at most once a run, by a later
        # run once the run's own try failed)
        self.failed_reads: set[str] = set()
        # (drive id, root) -> versions its repairs read again this run (REPAIRS_PER_ROOT)
        self.repaired: dict[tuple[str, str], int] = {}
        # A caller's named items, (drive id, item id), each run captures first
        # (:meth:`_named_pass`); the last run's item failures (drive id, item id, outcome),
        # kept on the capture, never in the run's result (which callers print).
        self.named_items: Sequence[tuple[str, str]] = ()
        self.named_failures: list[tuple[str, str, str]] = []
        self._monotonic, self._sleep = monotonic, sleep
        self._deadline = None if budget_seconds is None else monotonic() + budget_seconds
        # The clock as the latest budget check read it (:meth:`_ocr_now` reads no clock of
        # its own: the walk checks the budget before every file).
        self._checked_at: float | None = None
        self._slice: float | None = None   # the walking root's own deadline (:meth:`run`)
        # The walking slice has read a child or ended a folder: until it has, only the run's
        # deadline stops the walk, so every slice moves it on (:meth:`_sliced_walk`).
        self._slice_moved = True
        self._slice_length = 0.0   # the walking slice's own length (bounds a wait in it)
        self.extract_workers = max(1, extract_workers)
        self._extraction = _Extraction(1, self._read_text)   # the walking root's
        # The source's own Retry-After waits honoured (:meth:`_throttled`): count, seconds.
        self.retry_after_waits, self.retry_after_seconds = 0, 0.0
        self._waits_lock = threading.Lock()
        self.throttle_hold = False   # Graph held the app past a read's wait (``_note_hold``)
        self._discovery_waits = 0   # this run's discovery listing waits (:meth:`_listing`)
        # Drives whose source failed as a whole on a re-read refetch this run; whether a
        # refetch was refused for the run's credentials (no refetch follows this run);
        # downloads that succeeded this run, and 5xx refetch failures in a row since the
        # last one (:meth:`_reread_stale`).
        self._reread_down: set[str] = set()
        self._reread_auth = False
        self._downloads_ok = 0
        self._reread_streak = 0
        self._reread_failed: set[str] = set()   # versions whose refetch failed this run

    def _spent(self) -> bool:
        now = self._checked_at = self._monotonic()
        return (self._slice is not None and self._slice_moved and now >= self._slice
                ) or self._run_spent(now)

    def _ocr_now(self) -> bool:
        """Whether an OCR read may start: no budget, or ``OCR_RESERVE_SECONDS`` of it left
        (so the read, bounded by its own deadline, ends before the run's)."""
        if self._deadline is None:
            return True
        now = self._checked_at if self._checked_at is not None else self._monotonic()
        return self._deadline - now >= OCR_RESERVE_SECONDS

    def _run_spent(self, now: float | None = None) -> bool:
        """The run's own budget spent (a root's slice aside)."""
        if now is None and self._deadline is not None:
            now = self._checked_at = self._monotonic()
        from . import drain   # a drain request (the ingest host's SIGTERM) spends it
        return (drain.requested() or self.throttle_hold
                or (self._deadline is not None and now >= self._deadline))

    def _note_hold(self, exc: BaseException) -> None:
        """Graph is holding this app for longer than a read may wait (``graph_throttle``,
        the shared 429/503 hold): the run ends like a spent budget (every position kept,
        the rest read next run) instead of sending refused reads item after item."""
        if getattr(exc, "throttle_hold", False):
            self.throttle_hold = True

    def _throttled(self, call: Callable[[], Any]) -> Any:
        """``call()``; when the source refused it with 429 or 503 and its own Retry-After
        (beyond the client's capped backoff), waited once and called again, but only when
        that wait ends before the walking root's slice (before it can cut the walk: the
        slice's own length from now; :meth:`_wait_left`) and the run's deadline (a run without a budget: at most ``RETRY_AFTER_MAX_SECONDS``). Any other failure, a
        second refusal or a wait the budget cannot hold is raised as it came, so the item
        stays for the resumed walk or the next run."""
        try:
            return call()
        except SourceUnavailable as exc:
            self._note_hold(exc)
            status = getattr(exc, "http_status", None)
            wait = getattr(exc, "retry_after_seconds", None)
            if status in (429, 503) and (isinstance(wait, bool)
                                         or not isinstance(wait, (int, float))):
                wait = DISCOVERY_DEFAULT_WAIT_SECONDS
            if (self.throttle_hold or status not in (429, 503)
                    or isinstance(wait, bool) or not isinstance(wait, (int, float))
                    or not 0 <= wait <= self._wait_left()):
                raise
        self._sleep(wait)
        with self._waits_lock:   # reader threads wait too
            self.retry_after_waits += 1
            self.retry_after_seconds += wait
        return call()

    def _listing(self, call: Callable[[], Any]) -> Any:
        """A discovery listing ``call()``. Refused with 429 or 503, it waits the source's
        own Retry-After (:data:`DISCOVERY_DEFAULT_WAIT_SECONDS` when it names none) and
        calls again, at most :data:`DISCOVERY_WAITS` times a run, each wait at most
        :data:`DISCOVERY_RETRY_AFTER_MAX_SECONDS` and ending before the run's deadline.
        Any other failure, a wait the bounds cannot hold or a drain request during the
        wait raises the refusal as it came: the caller records its gap, as before."""
        while True:
            try:
                return call()
            except SourceUnavailable as exc:
                wait = getattr(exc, "retry_after_seconds", None)
                if isinstance(wait, bool) or not isinstance(wait, (int, float)):
                    wait = DISCOVERY_DEFAULT_WAIT_SECONDS
                left = (float("inf") if self._deadline is None
                        else self._deadline - self._monotonic())
                if (self._discovery_waits >= DISCOVERY_WAITS
                        or getattr(exc, "http_status", None) not in (429, 503)
                        or not 0 <= wait <= min(DISCOVERY_RETRY_AFTER_MAX_SECONDS, left)
                        or not self._drainable_wait(wait)):
                    self._note_hold(exc)   # a hold this wait cannot outlast ends the run
                    raise
            self._discovery_waits += 1
            self.retry_after_waits += 1
            self.retry_after_seconds += wait

    def _drainable_wait(self, seconds: float) -> bool:
        """Sleep ``seconds`` in steps of at most one second; False (the wait given up) as
        soon as a drain is requested (``integrations.drain``: the host's SIGTERM)."""
        from . import drain
        left = float(seconds)
        while True:
            if drain.requested():
                return False
            if left <= 0:
                return True
            step = min(1.0, left)
            self._sleep(step)
            left -= step

    def _wait_left(self) -> float:
        """Seconds a wait may take: until the nearer of the slice and the deadline. A
        slice that has not moved its walk yet (:meth:`_sliced_walk`) cannot cut it, but a
        wait in it is still held to the slice's own length from now, so one throttled
        root never waits past its share."""
        now = self._monotonic()
        slice_end = (None if self._slice is None else self._slice if self._slice_moved
                     else max(self._slice, now + self._slice_length))
        ends = [end for end in (slice_end, self._deadline) if end is not None]
        if not ends:
            return RETRY_AFTER_MAX_SECONDS
        return min(ends) - now

    def _share_until(self, share: float | None) -> float | None:
        """Deadline for an opening maintenance pass (``_repair``, ``_reextract``,
        ``_reread_stale``): ``share`` of the nearer of this root's slice and the run's
        deadline, so opening retries never consume a sliced walk's entire slice."""
        if share is None:
            return None
        ends = [end for end in (self._slice, self._deadline) if end is not None]
        if not ends:
            return None
        now = self._monotonic()
        return now + share * max(0.0, min(ends) - now)

    def _sliced_walk(self, roots_left: int | None, reader: Any, drive_id: str, root: str,
                     *, reserve: float = 0.0, least: float = 0.0, until: float | None = None,
                     **walk: Any) -> dict[str, Any]:
        """:meth:`_walk` within the root's fair share of the budget left: the budget left
        above ``reserve`` (all of it once only the reserve is left) over ``roots_left``,
        the roots of the pass not reached yet, at least ``least`` (never past the run's
        deadline; module docstring, Scheduling); ``until``: the slice ends then instead.
        ``roots_left`` None or a run without a budget: the
        run's deadline alone. ``slice_cut``: the slice, not the run's budget, cut the walk
        and its position is kept, so a later pass may resume it."""
        if roots_left is not None and self._deadline is not None:
            now = self._monotonic()
            if until is not None:
                self._slice_length = max(0.0, until - now)
            else:
                left = max(0.0, self._deadline - now)
                share = (left - reserve if left > reserve else left) / max(1, roots_left)
                self._slice_length = max(least, share)
            self._slice = now + self._slice_length
            # The slice cuts its walk only once this slice moved it on (a child read or a
            # folder ended): a slice shorter than one listing and its first child would
            # otherwise cut the walk where the last one did, every pass and every run.
            # It cuts inside a listing (the resumed walk re-lists the folder and skips
            # the children it holds): one listing's files took 224 s live, at b38701bd1
            # 2026-10-18T10:41Z, when the slice cut only between folders.
            self._slice_moved = False
        try:
            result = self._walk(reader, drive_id, root, **walk)
        finally:
            self._slice, self._slice_moved, self._slice_length = None, True, 0.0
        result["slice_cut"] = (roots_left is not None and result.get("position") is not None
                               and not result.get("throttled_cut") and not self._run_spent())
        return result

    # ---------------------------------------------------------------- per file

    def _content(self, reader: Any, record: Mapping[str, Any], counts: dict[str, int]
                 ) -> tuple[dict[str, Any], Mapping[str, Any]]:
        """(content columns, the record the bytes belong to)."""
        columns, source, content = self._bytes(reader, record, counts)
        if content is not None:
            self._text(columns, self._read_text(content, source,
                                                defer_ocr=not self._ocr_now()), counts)
        return columns, source

    def _read_text(self, content: bytes | Path, record: Mapping[str, Any], *, defer_ocr: bool
                   ) -> tuple[str, str | None]:
        """(text status, text) of a file's bytes or stored path: ``capture_text`` /
        ``capture_text_file`` here, or with ``extraction_processes`` in an extraction process."""
        if isinstance(content, Path):
            content = content.read_bytes()
        if not self.extraction_processes:
            return capture_text(content, record, defer_ocr=defer_ocr, image_ocr=True)
        from .capture_mail import EXTRACT_SECONDS, OCR_EXTRACT_SECONDS
        from .capture_mail_extract import _Extractors

        with self._extractors_lock:
            if self._extractors is None:
                self._extractors = _Extractors(self.extract_workers, OCR_EXTRACT_SECONDS)
            extractors = self._extractors
        plain = {k: v for k, v in record.items()
                 if isinstance(v, (str, int, float, bool)) or v is None}
        status, text, _made = extractors.read(
            content, plain, defer_ocr=defer_ocr, defer_all=False, readings=False,
            image_ocr=True, seconds=EXTRACT_SECONDS if defer_ocr else OCR_EXTRACT_SECONDS)
        return status, text

    def close_extractors(self) -> None:
        """End the extraction processes (a run's end; the next reading starts them)."""
        with self._extractors_lock:
            extractors, self._extractors = self._extractors, None
        if extractors is not None:
            extractors.close()

    def _text(self, columns: dict[str, Any], extracted: tuple[str, str | None],
              counts: dict[str, int]) -> None:
        status, text = extracted
        columns["text_status"] = status
        if text is not None:
            columns["text_sha256"] = self.store.put_blob(text.encode("utf-8"), kind="text")
        _count_text(status, counts)

    def _effective_max_bytes(self, record: Mapping[str, Any]) -> int | None:
        """Effective download byte cap for ``record``: ``None`` when uncapped; for
        extractable business documents (PDF/Office) under a production base cap (>= 10 MB),
        raised selectively up to ``EXTRACTABLE_DOC_MAX_CONTENT_BYTES`` (100 MB) while
        binary media (.mp4, .mov, .psd, .bmp, etc.) stays at ``self.max_content_bytes``."""
        cap = self.max_content_bytes
        if cap is None:
            return None
        if _DOCUMENT_CAP_THRESHOLD <= cap < EXTRACTABLE_DOC_MAX_CONTENT_BYTES \
                and is_extractable_document(record):
            return EXTRACTABLE_DOC_MAX_CONTENT_BYTES
        return cap

    def _without_download(self, record: Mapping[str, Any]
                          ) -> tuple[dict[str, Any], str] | None:
        """(content columns, the count it adds) of a file whose bytes are not read at
        all: a metadata-only capture, a file over the cap, a non-text kind; else None.
        Decided from the record alone, so a reader thread decides it the same way."""
        if not self.read_content:
            return {"content_status": CONTENT_SKIPPED, "text_status": "not_read"}, \
                "contents_skipped"
        effective_cap = self._effective_max_bytes(record)
        size = record.get("size")
        if effective_cap is not None and isinstance(size, int) \
                and size > effective_cap:
            return {"content_status": EXCEEDS_CAP, "text_status": "not_read"}, \
                "contents_exceeds_cap"
        if self.max_content_bytes is None and is_non_text_file(record):
            return {"content_status": NOT_TEXT, "text_status": TEXT_BINARY}, \
                "contents_not_text"
        return None

    def _download(self, reader: Any, record: Mapping[str, Any], *, listed: bool = False,
                  held: tuple | None = None) -> "_Fetched":
        """One file's bytes read from the source (streamed to a temporary file of its
        own when the reader streams), or the read's refusal, kept for :meth:`_bytes`.
        Safe on a reader thread (``held``: the listing's item, ``list_folder``'s
        ``prepare``): it touches no count and no store row."""
        import inspect
        sig = inspect.signature(reader.get_content)
        stream_to_disk = "dest_path" in sig.parameters
        tmp_path: Path | None = None
        headroom: _DiskHeadroom | None = None
        extra: dict[str, Any] = {} if held is None else {"held": held}
        if stream_to_disk:
            self.store.blobs.mkdir(parents=True, exist_ok=True, mode=0o750)
            os.chmod(self.store.blobs, blob_dir_mode(self.store.blobs))
            tmp_path = self.store.blobs / (f".stream.{os.getpid()}.{threading.get_ident()}."
                                           f"{next(_STREAMS)}.tmp")
            headroom = _DiskHeadroom(self.store.blobs)
            extra.update(dest_path=tmp_path, headroom=headroom)
        try:
            read = self._throttled(lambda: reader.get_content(
                self.actor, record["id"], max_bytes=self._effective_max_bytes(record),
                may_retry=lambda: not self._run_spent(), from_listing=listed, **extra))
        except (NotVisible, SourceUnavailable) as exc:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            return _Fetched(None, exc, None)
        except BaseException:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            raise
        finally:
            if headroom is not None:
                headroom.release()
        return _Fetched(read, None, tmp_path)

    def _read_ahead_bytes(self, reader: Any, drive_id: str, raw: Mapping[str, Any]
                          ) -> Callable[[Mapping[str, Any], tuple], _Fetched | None] | None:
        """The bytes a walk's listing reads ahead on a reader thread with the child's
        permissions (``list_folder``'s ``prepare``, asked on this thread): only a file
        whose listed version :meth:`SharePointCaptureStore.observe` will call ``new``
        (a version already captured reads no bytes), only when :meth:`_bytes` would read
        them, and not once the walk is cut (:meth:`_cut_now`)."""
        etag = raw.get("eTag")
        if (not isinstance(raw.get("file"), Mapping) or not isinstance(etag, str)
                or not self.store.version_new(drive_id, str(raw.get("id")), etag)):
            return None

        def work(record: Mapping[str, Any], held: tuple) -> _Fetched | None:
            if self._without_download(record) is not None or self._cut_now():
                return None
            return self._download(reader, record, listed=True, held=held)
        return work

    def _cut_now(self) -> bool:
        """:meth:`_spent` as a reader thread may ask it (it moves no state)."""
        now = self._monotonic()
        return (self._slice is not None and self._slice_moved and now >= self._slice
                ) or self._run_spent(now)

    def _bytes(self, reader: Any, record: Mapping[str, Any], counts: dict[str, int],
               listed: bool = False, fetched: "_Fetched | None" = None
               ) -> tuple[dict[str, Any], Mapping[str, Any], bytes | Path | None]:
        """(content columns but the text's, the record the bytes belong to, the bytes or
        streamed file path captured or None). When ``max_content_bytes`` is None (default),
        non-text binary kinds get typed status ``not_text`` without downloading, and all
        text-bearing files stream to disk under ``operating.disk_guard.Headroom`` with no
        size cap. ``fetched``: the bytes a reader thread read ahead for this record
        (:meth:`_download`), else they are read here."""
        skip = self._without_download(record)
        if skip is not None:
            if fetched is not None:
                fetched.discard()
            counts[skip[1]] += 1
            return skip[0], record, None
        if fetched is None:
            fetched = self._download(reader, record, listed=listed)
        read, tmp_path = fetched.read, fetched.tmp
        if isinstance(fetched.error, NotVisible):
            counts["contents_unavailable"] += 1
            return {"content_status": _UNAVAILABLE + "not_visible",
                    "text_status": "not_read"}, record, None
        if fetched.error is not None:
            exc = fetched.error
            self._note_hold(exc)
            counts["contents_unavailable"] += 1
            self.failed_reads.add(str(record.get("id")))
            return {"content_status": _UNAVAILABLE + (unavailable_detail(exc) or "unclassified"),
                    "text_status": "not_read"}, record, None
        if read.get("content_status") != "read":
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            counts["contents_exceeds_cap"] += 1
            return ({"content_status": EXCEEDS_CAP, "text_status": "not_read"},
                    read["record"], None)
        if tmp_path is not None and read.get("content_path") is not None:
            digest = str(read["content_sha256"])
            written = int(read.get("content_bytes") or 0)
            self._downloaded()
            self.store.put_blob_file(read["content_path"], digest, written, kind="content")
            counts["contents_captured"] += 1
            counts["content_bytes"] += written
            stored = blob_path(self.store.blobs, digest)
            return ({"content_status": CAPTURED, "content_sha256": digest}, read["record"],
                    stored if stored.exists() else None)
        content = read.get("content")
        if not isinstance(content, bytes):
            counts["contents_exceeds_cap"] += 1
            return ({"content_status": EXCEEDS_CAP, "text_status": "not_read"},
                    read["record"], None)
        self._downloaded()
        digest = self.store.put_blob(content, kind="content")
        counts["contents_captured"] += 1
        counts["content_bytes"] += len(content)
        return {"content_status": CAPTURED, "content_sha256": digest}, read["record"], content

    @staticmethod
    def _kept(record: Mapping[str, Any]) -> dict[str, Any]:
        return {key: record.get(key) for key in RECORD_FIELDS}

    def _capture_file(self, reader: Any, drive_id: str, root: str, listed: Mapping[str, Any],
                      counts: dict[str, int], fetched: _Fetched | None = None) -> None:
        """One listed file recorded; ``fetched``: its bytes a reader thread read ahead
        (``list_folder``'s ``prepare``; given back when the version needs none)."""
        counts["files_seen"] += 1
        record = self._kept(listed)
        extraction = self._extraction
        if extraction.holds(record["id"]):
            extraction.drain()   # an earlier version of it waits: recorded first
        keys = _keys(drive_id, record["path"], False)
        outcome = self.store.observe(record, root, keys, listed.get("source_acl") or {})
        if outcome != "new":
            if fetched is not None:
                fetched.discard()
            counts["unchanged" if outcome == "seen" else outcome] += 1
            return
        columns, source, content = self._bytes(reader, record, counts, listed=True,
                                               fetched=fetched)
        if source is not listed and source.get("etag") != record["etag"]:
            # The file changed between the listing and the content read: the bytes belong
            # to the newer version, which is the one recorded.
            record = self._kept(source)
            keys = _keys(drive_id, record["path"], False)
            listed = source
            if self.store.observe(record, root, keys, source.get("source_acl") or {}) != "new":
                return
        if self.list_item_columns:
            record = self._with_columns(reader, record, counts)
        acl = listed.get("source_acl") or {}

        def finish(extracted: tuple[str, str | None] | None = None) -> None:
            if extracted is not None:
                self._text(columns, extracted, counts)
            counts["versions_superseded"] += self.store.add_version(record, root, keys, acl,
                                                                    columns)
            counts["versions_new"] += 1
            if content is not None and columns.get("content_sha256") \
                    and not extraction.holds_digest(columns["content_sha256"]):
                # Compact storage: an original over 256 KiB goes once its text is kept
                # and no other queued extraction still needs the shared blob path.
                outcome = self.store.settle_original(
                    columns["content_sha256"],
                    content=content if isinstance(content, bytes) else None)
                counts["originals_dropped"] += outcome == "dropped"

        if content is None:
            finish()
        else:
            extraction.submit(record["id"], content, source, finish,
                              defer_ocr=not self._ocr_now(),
                              digest=columns.get("content_sha256"))

    def _with_columns(self, reader: Any, record: dict[str, Any], counts: dict[str, int]
                      ) -> dict[str, Any]:
        """The record stamped with the reader's column-set version, and with its listItem
        column snapshot when one of this version reads (else the snapshot it held)."""
        record = {**record, "list_item_columns_version":
                  column_set_version(self.list_item_columns)}
        try:
            read = reader.list_item_fields(self.actor, record["id"],
                                           field_names=self.list_item_columns)
        except (NotVisible, SourceNotFound, SourceUnavailable, ValueError):
            read = None
        if read is None or read["snapshot"].get("drive_etag") != record["etag"]:
            counts["list_items_unavailable"] += 1
            return record
        counts["list_items_read"] += 1
        return {**record, "list_item_fields": {**read["snapshot"],
                                               "field_names": list(self.list_item_columns)}}

    def _reextract(self, drive_id: str, root: str, counts: dict[str, int], *,
                   share: float | None = None, reader: Any = None) -> None:
        """OCR the captured bytes of current scanned PDFs whose pages were never read
        (bounded per walk; no source read), on the extraction workers. Only on a host with
        a local OCR engine, and each read only while :meth:`_ocr_now` (it ends before the
        run's budget); ``share``: none starts once that share of the budget left at the
        call is spent (a walk's first step, so its listing still advances)."""
        from .document_understanding import local_ocr_available

        if not local_ocr_available() or not self._ocr_now():
            return
        until = self._share_until(share)

        def finish(extracted: tuple[str, str | None], handle: str, original: str,
                   content: bytes) -> None:
            status, text = extracted
            digest = None if text is None else self.store.put_blob(text.encode("utf-8"),
                                                                    kind="text")
            self.store.fill_text(handle, status, digest)
            counts["texts_reextracted"] += 1
            _count_text(status, counts)
            self.store.settle_original(original, content=content)

        # Scans whose OCR was put off with their bytes dropped (``ocr_deferred``): each
        # original re-read by one guarded GET and checked against its pin, never stored.
        deferred = [] if reader is None else self.store.ocr_deferred_rows(
            drive_id, root, REPAIRS_PER_ROOT)
        extraction = _Extraction(self.extract_workers, self._read_text)
        try:
            for row in [*self.store.text_unread(drive_id, root, REPAIRS_PER_ROOT),
                        *deferred]:
                now = self._checked_at = self._monotonic()
                if not self._ocr_now() or (until is not None and now >= until):
                    break
                try:
                    if row["text_status"] == OCR_DEFERRED:
                        content = self._refetch(reader, row)
                        if content is None:
                            counts["ocr_deferred_refetch_failed"] += 1
                            continue
                    else:
                        content = self.store.blob(row["content_sha256"])
                except (CaptureError, OSError):
                    continue   # bytes missing or altered: left as they are, never re-read
                extraction.submit(row["item_id"], content, json.loads(row["record"]),
                                  lambda found, handle=row["l1_handle"],
                                  pin=row["content_sha256"], bytes_=content:
                                  finish(found, handle, pin, bytes_))
            extraction.drain()
        finally:
            extraction.close()

    def _reread_stale(self, drive_id: str, root: str, counts: dict[str, int], *,
                      share: float | None = None, reader: Any = None) -> None:
        """Read again, once per reader generation, the current versions whose text an
        earlier reader could not read and the current one reads (a workbook over the old
        all-or-nothing bound, a legacy ``.xls``/``.doc``; ``reader_stale_rows``): from
        the stored bytes, or a dropped original by one guarded GET checked against its
        pin and never stored. Each read gets a new text (``fill_text``) and is marked tried
        whatever the outcome, so a file the new reader cannot read either is never
        offered again (no loop); bounded per root and by the run's budget (``share``:
        that share of what is left at the call, as :meth:`_reextract`).

        A refetch that fails: a file gone or withheld, or bytes other than its pin (it
        changed; the walk captures the new version), is marked tried. A failure of that
        file alone (a 403/423 on the download, no download URL, bytes that differ from
        the item's size or hash) records a try and the pass moves on to the next file; it
        is tried again after a backoff and given up as a named gap after
        ``REREAD_MAX_ATTEMPTS`` (``note_reread_failure``, ``texts_reread_gaps``). A 5xx
        (or a cut-off download) is held while the pass moves on: it is such a failure of
        that file when a later download of the run succeeds, or at the pass's end when
        an earlier one did or the source served a download since that file last failed;
        when ``REREAD_OUTAGE_STREAK`` fail in a row with no download
        succeeding between them the source is out. A failure of the source as a whole
        (throttling, no connection, that streak) stops the drive's refetches for the rest
        of the run, recording no try, so the next healthy run reads every file again. A
        refused credential (a 401, a token refusal) stops every refetch of the run and
        is counted as such (``texts_reread_auth_refused``), recording no try."""
        until = self._share_until(share)

        def finish(extracted: tuple[str, str | None], handle: str, original: str,
                   content: bytes) -> None:
            status, text = extracted
            digest = None if text is None else self.store.put_blob(text.encode("utf-8"),
                                                                    kind="text")
            self.store.fill_text(handle, status, digest)
            self.store.mark_reread(handle)
            counts["texts_reread"] += 1
            _count_text(status, counts)
            self.store.settle_original(original, content=content)

        held: list[tuple[str, str, str]] = []   # 5xx failures not yet told file from source

        def settle(counted: bool | None) -> None:
            """``None``: the pass ended with them unresolved: each its own failure when a
            download of the run succeeded, or the source served one since its last
            failure (``failed_since_download``); else the source's."""
            for handle, error, at in held:
                own = counted if counted is not None else bool(
                    self._downloads_ok or self.store.failed_since_download(handle))
                if self.store.note_reread_failure(handle, error, counted=own, at=at):
                    counts["texts_reread_gaps"] += 1
            held.clear()

        extraction = _Extraction(self.extract_workers, self._read_text)
        try:
            def offered() -> Iterator[Mapping[str, Any]]:
                # by cost: a name alone, then held bytes, then (a download each) dropped
                # originals, each part within its own limit
                for needs, limit in (("name", REREAD_NAMED_PER_ROOT),
                                     ("stored", REREAD_STORED_PER_ROOT),
                                     ("refetch", REPAIRS_PER_ROOT)):
                    for found in self.store.reader_stale_rows(drive_id, root, limit,
                                                              needs=needs):
                        yield {**found, "_needs": needs}

            for row in offered():
                if self._spent() or (until is not None and self._checked_at >= until):
                    break
                if row["_needs"] == "name":
                    # a type that holds no text: classified by its name, nothing read
                    self.store.fill_text(row["l1_handle"], terminal_class(
                        json.loads(row["record"]).get("name") or "", b"") or TEXT_BINARY, None)
                    self.store.mark_reread(row["l1_handle"])
                    counts["texts_reread"] += 1
                    continue
                try:
                    content: bytes | None = self.store.blob(row["content_sha256"])
                except (CaptureError, OSError):
                    if reader is None or drive_id in self._reread_down or self._reread_auth \
                            or row["l1_handle"] in self._reread_failed:
                        continue   # offered again when a walk has a reader, the source up
                    content, failure, error = self._refetch_outcome(reader, row)
                    if content is not None:
                        settle(True)   # the source serves downloads: theirs were their own
                    else:
                        counts["texts_reread_refetch_failed"] += 1
                        self._reread_failed.add(row["l1_handle"])   # once a run
                        if failure == "final":   # gone, withheld, altered
                            self.store.mark_reread(row["l1_handle"])
                            continue
                        if failure == "server":
                            # held until the run tells: a download succeeding later (or
                            # one before, at the pass's end) makes it this file's own
                            # failure; REREAD_OUTAGE_STREAK in a row with none between,
                            # the source's
                            held.append((row["l1_handle"], error, self.store.now()))
                            self._reread_streak += 1
                            if self._reread_streak < REREAD_OUTAGE_STREAK:
                                continue
                            failure = "outage"
                        elif failure in ("outage", "auth"):
                            held.append((row["l1_handle"], error, self.store.now()))
                        if failure in ("outage", "auth"):
                            # The source as a whole: no original of this drive (refused
                            # credentials: of the run) is fetched again this run; none is
                            # counted a try.
                            settle(False)
                            if failure == "auth":
                                self._reread_auth = True
                                counts["texts_reread_auth_refused"] += 1
                            self._reread_down.add(drive_id)
                            continue
                        # this file alone
                        if self.store.note_reread_failure(row["l1_handle"], error,
                                                          counted=True):
                            counts["texts_reread_gaps"] += 1
                        continue
                extraction.submit(row["item_id"], content, json.loads(row["record"]),
                                  lambda found, handle=row["l1_handle"],
                                  pin=row["content_sha256"], bytes_=content:
                                  finish(found, handle, pin, bytes_))
            extraction.drain()
            settle(None)
        finally:
            extraction.close()

    def _downloaded(self) -> None:
        """A download of the run succeeded: the source serves downloads (recorded once a
        run in the store, the evidence a later quiet run weighs a held 5xx against)."""
        if not self._downloads_ok:
            self.store.note_download_ok()
        self._downloads_ok += 1
        self._reread_streak = 0

    def _refetch_outcome(self, reader: Any, row: Mapping[str, Any]
                         ) -> tuple[bytes | None, str | None, str | None]:
        """(the dropped original of ``row`` read again by one guarded GET when it hashes
        to the version's pin, how a failure counts, its fixed-vocabulary token). How:
        ``final`` (not found, not visible, bytes other than the pin), ``auth``, ``outage``
        or ``server`` (:func:`_refetch_failure`) or ``file`` (any other failure, this file
        alone: an ACL that could not be read, a refused download, no download URL, a size
        or hash mismatch)."""
        try:
            cap = self._effective_max_bytes(json.loads(row["record"])) if row.get("record") \
                else self.max_content_bytes
            read = self._throttled(lambda: reader.get_content(
                self.actor, row["item_id"], max_bytes=cap,
                may_retry=lambda: not self._run_spent()))
        except SourceNotFound:
            return None, "final", "not_found"
        except NotVisible as exc:
            if getattr(exc, "undecided", None) == "acl_unreadable":
                return None, "file", "acl_unreadable"
            return None, "final", "not_visible"
        except SourceUnavailable as exc:
            self._note_hold(exc)
            return None, _refetch_failure(exc), unavailable_detail(exc) or "unclassified"
        content = read.get("content")
        if isinstance(content, bytes):
            self._downloaded()
        if not isinstance(content, bytes) or sha256(content).hexdigest() != \
                row["content_sha256"]:
            return None, "final", "pin_mismatch"
        return content, None, None

    def _refetch(self, reader: Any, row: Mapping[str, Any]) -> bytes | None:
        """A dropped original of ``row`` read again (one guarded GET) when it still hashes
        to the version's pin, else None."""
        try:
            cap = self._effective_max_bytes(json.loads(row["record"])) if row.get("record") \
                else self.max_content_bytes
            read = self._throttled(lambda: reader.get_content(
                self.actor, row["item_id"], max_bytes=cap,
                may_retry=lambda: not self._run_spent()))
        except (NotVisible, SourceNotFound, SourceUnavailable):
            return None
        content = read.get("content")
        if isinstance(content, bytes):
            self._downloaded()
        if not isinstance(content, bytes) or sha256(content).hexdigest() != \
                row["content_sha256"]:
            return None
        return content

    def _reread_columns(self, reader: Any, drive_id: str, root: str,
                        counts: dict[str, int]) -> None:
        """Read again, once, the columns of the current versions under the root stamped
        with another column-set version (module docstring, Columns), while the run's time
        budget lasts; what is left waits for the next run."""
        if not self.list_item_columns:
            return
        version = column_set_version(self.list_item_columns)
        for row in self.store.columns_stale(drive_id, root, version):
            if self._spent():
                return
            record = self._with_columns(reader, json.loads(row["record"]), counts)
            self.store.reread_columns(row, record)
            counts["list_items_reread"] += 1

    def _where_now(self, reader: Any) -> Callable[[str], Any]:
        """Where an item that left its walked folder is now, read by item id as the
        capture actor (GET metadata and permissions only): its drive-item record (path,
        item permissions), or None when it cannot be read (deleted, not visible, source
        failing)."""
        def where(item_id: str) -> Mapping[str, Any] | None:
            try:
                record = reader.get_item(self.actor, item_id)
            except (NotVisible, SourceNotFound, SourceUnavailable, ValueError):
                return None
            if not isinstance(record, Mapping) or not isinstance(record.get("path"), str):
                return None
            return record
        return where

    def _repair(self, reader: Any, drive_id: str, root: str, counts: dict[str, int], *,
                share: float | None = None) -> None:
        """Retry the bytes of current versions whose read failed (bounded per walk), each
        at most once a run (``first_tried``: the first pass's, :meth:`_retry_first`, and
        this one's), with ``share`` (a slice's opening repair) none whose read already failed
        this run (``failed_reads``: a sliced walk's earlier slice), at most ``REPAIRS_PER_ROOT`` a root a run however
        often its walk is sliced, and none the first pass selects (``retry_first``: its
        own, within its share, so the walk advances). ``share``: none starts once that share of the budget left at the
        call is spent (a walk's first step, as :meth:`_reextract`): a walk that spends
        the budget never reaches its end-of-walk repair, and a file listed unchanged is
        never read again, so without it a failed read stayed failed until the file changed."""
        until = self._share_until(share)
        left = REPAIRS_PER_ROOT - self.repaired.get((drive_id, root), 0)
        if left <= 0:
            return   # this run's repairs of the root are spent (a sliced walk repairs twice)
        # A slice's opening repair (``share``) never re-reads what this run's earlier slice
        # just failed on, so the walk advances; the end-of-walk repair retries it once.
        failed = self.failed_reads if share is not None else frozenset()
        fetch = left + len(self.first_tried) + len(failed)
        include_all_cap = self.max_content_bytes is None
        cap_suffixes: tuple[str, ...] = (
            tuple(sorted(EXTRACTABLE_DOC_SUFFIXES))
            if (self.max_content_bytes is not None
                and _DOCUMENT_CAP_THRESHOLD <= self.max_content_bytes < EXTRACTABLE_DOC_MAX_CONTENT_BYTES)
            else ()
        )
        max_cap_bytes = EXTRACTABLE_DOC_MAX_CONTENT_BYTES if cap_suffixes else None
        cursor = self.store.repair_cursor(drive_id, root)
        # Always check higher-priority tiers (e.g. newly arrived http_429 / http_5xx /
        # unclassified / item_changed) ahead of a cursor paused inside content_mismatch,
        # then resume from the saved per-root (tier, version_id) cursor, wrapping around
        # to (0, 0) once the tail is exhausted so persistent content_mismatch files rotate.
        ordered_candidates: list[tuple[bool, dict[str, Any]]] = []
        seen_handles: set[str] = set()
        if cursor[0] > 0:
            for r in self.store.degraded(
                drive_id, root, fetch, after=(0, 0), max_tier=cursor[0] - 1,
                include_exceeds_cap=include_all_cap,
                include_exceeds_cap_suffixes=cap_suffixes,
                max_exceeds_cap_bytes=max_cap_bytes,
            ):
                h = r["l1_handle"]
                if h not in seen_handles and h not in self.first_tried and r["item_id"] not in failed:
                    seen_handles.add(h)
                    ordered_candidates.append((False, r))
        tail = self.store.degraded(
            drive_id, root, fetch, after=cursor,
            include_exceeds_cap=include_all_cap,
            include_exceeds_cap_suffixes=cap_suffixes,
            max_exceeds_cap_bytes=max_cap_bytes,
        )
        tail_exhausted = len(tail) < fetch
        for r in tail:
            h = r["l1_handle"]
            if h not in seen_handles and h not in self.first_tried and r["item_id"] not in failed:
                seen_handles.add(h)
                ordered_candidates.append((True, r))
        wrapped = False
        if cursor != (0, 0) and len(ordered_candidates) < left:
            wrapped = True
            for r in self.store.degraded(
                drive_id, root, fetch, after=(0, 0),
                include_exceeds_cap=include_all_cap,
                include_exceeds_cap_suffixes=cap_suffixes,
                max_exceeds_cap_bytes=max_cap_bytes,
            ):
                h = r["l1_handle"]
                if h not in seen_handles and h not in self.first_tried and r["item_id"] not in failed:
                    seen_handles.add(h)
                    ordered_candidates.append((True, r))

        next_cursor: tuple[int, int] | None = None
        attempted_tail = 0
        budget_cut = False
        try:
            for from_cursor, row in ordered_candidates:
                if attempted_tail >= left:
                    break
                record = json.loads(row["record"])
                if self.retry_first is not None and self.retry_first(record):
                    continue   # the first pass's (within its share), never a walk's budget
                if row["content_status"] == EXCEEDS_CAP:
                    cap = self._effective_max_bytes(record)
                    size = record.get("size")
                    if cap is not None and isinstance(size, int) and size > cap:
                        if from_cursor:
                            next_cursor = (_degraded_tier(row["content_status"]), row["version_id"])
                        continue
                if self._spent() or (until is not None and self._checked_at >= until):
                    budget_cut = True
                    return   # the rest waits for a later run
                self.first_tried.add(row["l1_handle"])
                self.repaired[(drive_id, root)] = self.repaired.get((drive_id, root), 0) + 1
                attempted_tail += 1
                if from_cursor:
                    next_cursor = (_degraded_tier(row["content_status"]), row["version_id"])
                self._retry_bytes(reader, row, record, counts)
        finally:
            if next_cursor is not None:
                if not budget_cut and tail_exhausted and not wrapped and attempted_tail < left:
                    self.store.save_repair_cursor(drive_id, root, 0, 0)
                else:
                    self.store.save_repair_cursor(drive_id, root, next_cursor[0], next_cursor[1])
            elif cursor != (0, 0) and not budget_cut and tail_exhausted:
                self.store.save_repair_cursor(drive_id, root, 0, 0)

    def _retry_bytes(self, reader: Any, row: Mapping[str, Any], record: Mapping[str, Any],
                     counts: dict[str, int]) -> None:
        """One degraded version's bytes read again. A read that answers another eTag is
        left to the next walk, which lists the change. A metadata-only capture reads none."""
        if not self.read_content:
            return
        scratch = _new_counts()
        columns, source = self._content(reader, record, scratch)
        if columns["content_status"].startswith(_UNAVAILABLE):
            return
        if source.get("etag") != row["etag"]:
            return
        self.store.fill_content(row["l1_handle"], columns)
        counts["contents_recovered"] += 1
        for key in ("contents_captured", "content_bytes", "texts_extracted", "texts_ocr",
                    "texts_ocr_unavailable", "contents_exceeds_cap", "contents_not_text"):
            counts[key] += scratch[key]

    def _named_pass(self, plans: Sequence[tuple]) -> dict[str, Any] | None:
        """Capture every named item (``named_items``) before any root is walked (module
        docstring, Named items first): only an item of a drive this run planned (the
        scope, discovery's exclusions and the people exclusion decided that), read by id
        (``get_item``: metadata and item permissions; children never), and only when
        the drive's planned roots hold its path; then recorded by :meth:`_capture_file`,
        exactly as a listed child. An item held as current and seen within
        ``permission_reread_hours`` is not read again (resumable, idempotent). No root
        status, walk position or feed position is touched. At most ``NAMED_PASS_SHARE``
        of the budget left. Every item ends in one typed outcome (``outcomes``); the
        failures are kept by item in ``named_failures``. None without named items."""
        self.named_failures = []
        if not self.named_items:
            return None
        outcomes = {key: 0 for key in NAMED_OUTCOMES}
        counts = _new_counts()
        drives: dict[str, tuple[Any, list[str]]] = {}
        for _entry, reader, drive_id, root, _target in plans:
            drives.setdefault(drive_id, (reader, []))[1].append(root)
        seen: set[tuple[str, str]] = set()
        wanted: list[tuple[str, str]] = []
        for number, pair in enumerate(self.named_items):
            if number >= MAX_NAMED_ITEMS:
                outcomes["over_bound"] = len(self.named_items) - MAX_NAMED_ITEMS
                break
            if not (isinstance(pair, (tuple, list)) and len(pair) == 2
                    and all(isinstance(p, str) and p for p in pair)):
                outcomes["invalid"] += 1
                continue
            pair = (pair[0], pair[1])
            if pair not in seen:
                seen.add(pair)
                wanted.append(pair)

        def fail(drive_id: str, item_id: str, outcome: str) -> None:
            outcomes[outcome] = outcomes.get(outcome, 0) + 1
            self.named_failures.append((drive_id, item_id, outcome))

        due: list[tuple[str, str, str]] = []   # (last seen or "", drive id, item id)
        fresh = timedelta(hours=self.permission_reread_hours)
        for drive_id, item_id in wanted:
            if drive_id not in drives:
                fail(drive_id, item_id, "out_of_scope")   # never read
                continue
            held = self.store.current(drive_id, item_id)
            if held is not None and held["removed_reason"] is None:
                if self._age(held["last_seen_at"]) < fresh:
                    outcomes["held_fresh"] += 1
                    continue
                due.append((held["last_seen_at"], drive_id, item_id))
            else:
                due.append(("", drive_id, item_id))
        due.sort()   # never held first, then the least recently seen
        recorded: list[tuple[str, str, int]] = []   # (drive, item, observe counts before)

        def observed() -> int:
            return counts["unchanged"] + counts["moved"] + counts["reappeared"]

        if self._deadline is not None:
            now = self._monotonic()
            self._slice = now + max(0.0, self._deadline - now) * NAMED_PASS_SHARE
        self._extraction = _Extraction(self.extract_workers, self._read_text)
        left = 0
        try:
            for left, (_seen, drive_id, item_id) in enumerate(due):
                if self._spent():
                    for _s, drive, item in due[left:]:
                        fail(drive, item, TIME_BUDGET)
                    break
                reader, roots = drives[drive_id]
                try:
                    record = self._throttled(lambda: reader.get_item(self.actor, item_id))
                except NotVisible:
                    fail(drive_id, item_id, "not_visible")
                    continue
                except SourceNotFound:
                    fail(drive_id, item_id, "not_found")
                    continue
                except SourceUnavailable as exc:
                    self._note_hold(exc)
                    fail(drive_id, item_id,
                         "source_error:" + (unavailable_detail(exc) or "unclassified"))
                    continue
                except ValueError:
                    fail(drive_id, item_id, "invalid")
                    continue
                if not isinstance(record, Mapping) or record.get("kind") != "file":
                    fail(drive_id, item_id, "not_file")
                    continue
                path = record.get("path")
                root = next((r for r in roots if isinstance(path, str) and _in_root(path, r)),
                            None)
                if root is None:
                    fail(drive_id, item_id, "outside_root")   # nothing of it is written
                    continue
                before = observed()
                self._capture_file(reader, drive_id, root, record, counts)
                recorded.append((drive_id, item_id, observed() - before))
            else:
                left = len(due)
            self._extraction.drain()
        except CaptureError as exc:
            if exc.code != "store_full":
                raise
            done = {(d, i) for d, i, _o in recorded}
            for _s, drive, item in due[left:]:
                if (drive, item) not in done:
                    fail(drive, item, "store_full")
        finally:
            self._extraction.close()
            self._extraction = _Extraction(1, self._read_text)
            self._slice = None
        for drive_id, item_id, seen_again in recorded:
            if seen_again:
                outcomes["unchanged"] += 1
            elif self.store.current(drive_id, item_id) is not None:
                outcomes["captured"] += 1
            else:
                fail(drive_id, item_id, "not_recorded")
        return {"named": len(self.named_items), "outcomes": outcomes, "counts": counts}

    def _retry_first(self, plans: Sequence[tuple]) -> None:
        """Before any walk, in the run's root order, retry the bytes of every degraded
        current version ``retry_first`` selects (a caller's priority: the container check
        spends it on containers whose bytes a cut earlier run could not read before
        resuming any walk), however many unselected ones precede them. Each is tried at
        most once a run (``first_tried``; the root's own :meth:`_repair` skips it) and the
        pass spends at most half the budget left (``FIRST_PASS_SHARE``), so the walks
        always advance. Counted in ``first_counts``."""
        self.first_tried = set()
        if self._deadline is not None:
            now = self._monotonic()
            self._slice = now + max(0.0, self._deadline - now) * FIRST_PASS_SHARE
        try:
            for _entry, reader, drive_id, root, _target in plans:
                after: tuple[int, int] = (0, 0)
                while True:
                    page = self.store.degraded(drive_id, root, REPAIRS_PER_ROOT, after=after)
                    if not page:
                        break
                    after = (_degraded_tier(page[-1]["content_status"]), page[-1]["version_id"])
                    for row in page:
                        if row["l1_handle"] in self.first_tried:
                            continue
                        record = json.loads(row["record"])
                        if not self.retry_first(record):
                            continue
                        if self._spent():
                            return
                        self.first_tried.add(row["l1_handle"])
                        self._retry_bytes(reader, row, record, self.first_counts)
        finally:
            self._slice = None

    # ---------------------------------------------------------------- per root

    def _walk(self, reader: Any, drive_id: str, root: str, *, max_depth: int,
              max_folders: int | None, why: str = "first_walk", cursor: str | None = None,
              cursor_read_at: str | None = None) -> dict[str, Any]:
        """List every folder under ``root`` (breadth first, bounded) and capture its
        files; every listed folder is recorded by item id for the change feed. A walk the
        time budget cuts keeps its position and the root's next run resumes it (``why``
        ``resumed``; module docstring, Resumable walks); ``cursor`` is the drive's
        change-feed cursor read before a new walk (None: the walk takes one as it starts),
        ``cursor_read_at`` when it was read. A walk of a root whose last full walk was
        complete that is only due again (``walk_due``) is a refresh: the root keeps its
        state while the refresh runs (module docstring, Refresh walks).
        Every folder below the root is listed by its item id, so one renamed or moved
        since it was queued is listed where it is now (outside the root: left). Returns
        the walk state :meth:`_finish` completes (``why``: the reason it is a full walk)."""
        store = self.store
        counts = _new_counts()
        position = store.walk_position(drive_id, root)
        if position is None:
            refresh = why == "walk_due"
            started, reasons, listed = store.now(), set(), 0
            queue: list[dict[str, Any]] = [{"id": None, "path": root, "depth": 0,
                                            "parent": None, "listed": False, "held": []}]
            store.forget_folders(drive_id, root)
            if cursor is None and not self._spent():
                cursor_read_at = store.now()
                cursor = self._fresh_cursor(reader, drive_id)
        else:
            started, cursor, why = position["started_at"], position["delta_url"], "resumed"
            cursor_read_at = position.get("cursor_read_at") or started
            reasons, listed = set(position["reasons"]), position["folders_listed"]
            queue, refresh = position["queue"], bool(position.get("refresh"))
        if refresh:
            store.save_root(drive_id, root, round_started_at=started)
        else:
            store.save_root(drive_id, root, status="in_progress", reason=None,
                            round_started_at=started)
        cut, throttled_cut, continued = False, False, None
        kept_at, checkpointed = self._monotonic(), False   # the last checkpoint (below)
        if not self._spent():
            # Bytes an earlier read failed, then scanned pages a cut run left unread
            # (``ocr_pending``), each within a share.
            self._repair(reader, drive_id, root, counts, share=REEXTRACT_SHARE)
            self._reextract(drive_id, root, counts, share=REEXTRACT_SHARE, reader=reader)
            self._reread_stale(drive_id, root, counts, share=REEXTRACT_SHARE, reader=reader)
        self._extraction = _Extraction(self.extract_workers, self._read_text)
        try:
            while queue:
                folder = queue[0]
                if self._spent():
                    cut = True
                    break
                if (max_folders is not None and not folder["listed"]
                        and listed >= max_folders):
                    reasons.add("folder_bound")
                    break
                held: set[str] = set(folder["held"])
                subfolders: list[tuple[str, str]] = []

                def each(item: dict[str, Any], held: set[str] = held,
                         subfolders: list[tuple[str, str]] = subfolders, *,
                         prepared: _Fetched | None = None) -> bool | None:
                    # Each child as soon as its permissions are read (never without them);
                    # a folder that left the root since it was queued holds none of it.
                    if not _in_root(item["path"], root):
                        if prepared is not None:
                            prepared.discard()
                        return None
                    if item.get("kind") == "folder":
                        subfolders.append((item["id"], item["path"]))
                    elif item.get("kind") == "file":
                        # Unread: the resumed listing starts at it. A file whose bytes
                        # were read ahead already is recorded: nothing more is read.
                        if self._spent() and prepared is None:
                            return False
                        self._capture_file(reader, drive_id, root, item, counts,
                                           fetched=prepared)
                    elif prepared is not None:
                        prepared.discard()
                    held.add(item["id"])
                    self._slice_moved = True
                    return None

                try:
                    # A folder whose listing stopped at its caps or a budget cut resumes
                    # at the start of its stored next page (``list_folder`` ``start``);
                    # the children it holds are skipped, so a child deleted before the
                    # resume point between runs shifts no unread child past it.
                    listing = self._throttled(lambda: reader.list_folder(
                        self.actor, folder["path"], page_size=LIST_PAGE_SIZE,
                        max_pages=LIST_MAX_PAGES, max_items=LIST_MAX_ITEMS, stop=self._spent,
                        skip=frozenset(held), each=each, folder_id=folder.get("id"),
                        start=folder.get("next"), reads=self.reads,
                        prepare=lambda raw: self._read_ahead_bytes(reader, drive_id, raw)))
                except NotVisible:
                    reasons.add("not_visible")
                    queue.pop(0)
                    continue
                except SourceUnavailable as exc:
                    self._note_hold(exc)
                    if _is_transient_walk_error(exc) and (
                            self._deadline is not None or self.throttle_hold):
                        # Transient throttle/5xx/timeout during a budgeted or held walk:
                        # preserve children already captured in this listing, keep the
                        # folder at queue[0], and pause without poisoning walk_positions.reasons.
                        if len(held) > len(folder["held"]):
                            folder["held"] = sorted(held)
                        cut = True
                        throttled_cut = True
                        break
                    reasons.add("source_error:" + (unavailable_detail(exc) or "unclassified"))
                    queue.pop(0)
                    continue
                if not _in_root(listing["path"], root):
                    queue.pop(0)   # moved out of the root since it was queued
                    continue
                if folder is not continued:   # its listing continued is the same folder
                    counts["folders_listed"] += 1
                if not folder["listed"]:
                    folder["listed"] = True
                    listed += 1
                store.note_folder(drive_id, listing["folder_id"], root, listing["path"],
                                  listing["path"].rsplit("/", 1)[-1] or None,
                                  folder["parent"], folder["depth"])
                done = listing["completeness"]
                resume = done.get("next")
                # The budget spent inside the listing (its permission reads or a file):
                # the folder stays first in the position with the children it holds.
                stopped = bool(done.get("budget_cut"))
                if not (resume or done.get("budget_cut") or done.get("complete", False)):
                    reasons.add("listing_truncated")
                if done.get("withheld_count", 0) - done.get("provenance_dropped", 0) > 0:
                    reasons.add("withheld_from_capture")
                if done.get("provenance_dropped", 0):
                    reasons.add("provenance_dropped")
                if done.get("acl_reads_capped"):
                    reasons.add("acl_read_bound")
                counts["withheld"] += done.get("withheld_count", 0)
                counts["provenance_dropped"] += done.get("provenance_dropped", 0)
                counts["acl_reads"] += done.get("acl_reads", 0)
                for folder_id, path in subfolders:
                    if folder["depth"] + 1 <= max_depth:
                        queue.append({"id": folder_id, "path": path,
                                      "depth": folder["depth"] + 1,
                                      "parent": listing["folder_id"], "listed": False,
                                      "held": []})
                    else:
                        reasons.add("depth_bound")
                if resume:
                    # Everything before the resume point is handled: the folder (by its
                    # id) continues there, this run or the next.
                    folder.update(id=listing["folder_id"], held=sorted(held),
                                  next={"url": resume["url"], "offset": 0})
                elif stopped:
                    folder["held"] = sorted(held)
                if stopped:
                    cut = True
                    break
                if resume:
                    continued = folder
                    continue
                queue.pop(0)
                self._slice_moved = True
                if self._monotonic() - kept_at >= WALK_CHECKPOINT_SECONDS:
                    # The walk's position as a cut would keep it, at a folder's end, so
                    # a run killed mid-walk (a drain past its bound, an OOM, a reboot)
                    # resumes here, not where this run started it (12-16: the ingest
                    # restarted 7 times in a day).
                    self._extraction.drain()   # every file read recorded before it
                    store.save_walk_position(drive_id, root, started, cursor, {
                        "queue": queue, "reasons": sorted(reasons),
                        "folders_listed": listed, "cursor_read_at": cursor_read_at,
                        "refresh": refresh})
                    kept_at, checkpointed = self._monotonic(), True
            # Every file read is recorded before the walk's position or end is.
            self._extraction.drain()
        except CaptureError as exc:
            if exc.code != "store_full":
                raise
            reasons.add("store_full")
            cut = False   # ends the walk, as a full store did before any cut
        finally:
            self._extraction.close()
            self._extraction = _Extraction(1, self._read_text)
        walk = {"reader": reader, "drive_id": drive_id, "root": root, "started": started,
                "reasons": reasons | ({TIME_BUDGET} if cut else set()), "counts": counts,
                "round": "full", "why": why, "position": None, "refresh": refresh,
                "throttled_cut": throttled_cut}
        if cut and (position is not None or listed or refresh
                    or bool(queue and queue[0].get("held"))):
            # Partial: the next run resumes here; its gaps so far stay with it, so the
            # walk that ends is complete (and reconciles) only if no run of it had one.
            # A refresh keeps its position even before it listed anything: its walked
            # folders are forgotten, so its root may not follow the feed meanwhile.
            store.save_walk_position(drive_id, root, started, cursor, {
                "queue": queue, "reasons": sorted(reasons), "folders_listed": listed,
                "cursor_read_at": cursor_read_at, "refresh": refresh})
            walk["position"] = {"folders_listed": listed, "folders_left": len(queue),
                                "items_held": len(queue[0]["held"])}
        elif not cut:
            if position is not None or checkpointed:
                store.save_walk_position(drive_id, root, started, None, None)
            walk["walk_cursor"] = cursor   # the run stores it (see :meth:`run`)
            walk["cursor_read_at"] = cursor_read_at or started
        return walk

    def _follow(self, reader: Any, drive_id: str, root: str, changes: Sequence[Mapping],
                **kwargs: Any) -> dict[str, Any] | None:
        """:func:`capture_sharepoint_follow.follow` (module docstring, Incremental)."""
        from .capture_sharepoint_follow import follow
        return follow(self, reader, drive_id, root, changes, **kwargs)

    def _full_walk_due(self, drive_id: str, root: str, hours: int) -> str | None:
        """Why this root's run must be a full walk, or ``None`` when its drive's change
        feed may carry it (its last full walk complete, or lacking only bytes, and
        younger than ``hours``)."""
        walked = self.store.walked_at(drive_id, root)
        if walked is None:
            return "first_walk"
        state = self.store.root_state(drive_id, root) or {}
        if (state.get("status") == "in_progress" and state.get("reason") == FOLLOW_OPEN
                and self.store.walk_position(drive_id, root) is None):
            # A follow the process was killed in (12-10, 12-14: child_timeout and a
            # SIGKILL): a follow moves no feed position and forgets no walked folder until
            # it ends, so the root follows again from where it was (the entries it applied
            # pass by their eTags) instead of walking whole. A walk marks no FOLLOW_OPEN.
            state = {**state, "status": "complete", "reason": None}
        if state.get("status") != "complete" and state.get("reason") != CONTENT_INCOMPLETE:
            return "incomplete_before"
        if self._age(walked) >= timedelta(hours=hours):
            return "walk_due"
        if self._permissions_unknown(drive_id, root):
            return "permissions_unknown"   # nothing says which entries were re-read
        return None

    def _permissions_unknown(self, drive_id: str, root: str) -> bool:
        """The root has a feed position but no permission position (a store from before
        it): nothing says which feed entries had their permissions re-read."""
        return (self.store.position(drive_id, root) is not None
                and self.store.permission_position(drive_id, root) is None)

    def _age(self, stamp: str) -> timedelta:
        return self.store._clock() - datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S.%fZ"
                                                       ).replace(tzinfo=timezone.utc)

    def _reread_due(self, drive_id: str, root: str) -> bool:
        """The root's permission position is older than ``permission_reread_hours``
        (read time unknown: the oldest), so its next follow re-reads every entry."""
        held = self.store.permission_position(drive_id, root)
        return (held is None or held["read_at"] is None
                or self._age(held["read_at"]) >= timedelta(hours=self.permission_reread_hours))

    def _feed(self, reader: Any, drive_id: str, cursor: str | None
              ) -> tuple[list[dict[str, Any]], str]:
        """(the drive's change entries since ``cursor``, last state per item; the new
        cursor). ``cursor`` None reads only a fresh cursor (``token=latest``)."""
        latest: dict[str, dict[str, Any]] = {}
        delta_url = None
        for page in reader.drive_delta(self.actor, cursor=cursor):
            for item in page["items"]:
                latest.pop(item["id"], None)
                latest[item["id"]] = item
            delta_url = page["delta_url"]
        return list(latest.values()), delta_url

    def _follows(self, drive_id: str, root: str, hours: int) -> dict[str, Any] | None:
        """The root's feed position when its next run may follow the change feed: its
        last full walk complete (or lacking only bytes), no walk of it open, and no full
        walk due but the refresh (``walk_due``): a root waiting for its refresh follows
        its feed until the refresh starts (decision
        2026-12-15-sharepoint-follow-until-refresh), so no other walk can hold its new
        changes back."""
        if self.store.walk_position(drive_id, root) is not None:
            return None
        why = self._full_walk_due(drive_id, root, hours)
        if why == "walk_due" and not self._permissions_unknown(drive_id, root):
            why = None
        return None if why is not None else self.store.position(drive_id, root)

    def _feeds(self, plans: Sequence[tuple], hours: int) -> dict[str, dict[str, Any]]:
        """Per drive of the run, one feed read before any walk, from the oldest position
        of its roots that follow it (module docstring, Incremental): the change entries
        (``None`` when none follows), the new cursor and when it was read (each root that
        applies every entry moves to it; a new walk starts from it), why the feed could
        not carry a root, ``expire``: the following roots whose position the feed
        refused (HTTP 410 or unreadable), and ``reread``: the following roots whose
        permission position is due, read from it (module docstring, Permission
        re-reads)."""
        feeds: dict[str, dict[str, Any]] = {}
        for _entry, reader, drive_id, _root, _target in plans:
            if drive_id in feeds:
                continue
            roots = [p[3] for p in plans if p[2] == drive_id]
            self.store.seed_positions(drive_id, roots)
            following = {r: f for r in roots if (f := self._follows(drive_id, r, hours))}
            refreshing = {r: f for r in roots if self._refresh_open(drive_id, r)
                          and (f := self.store.position(drive_id, r))}
            reread = [r for r in following if self._reread_due(drive_id, r)]
            feed: dict[str, Any] = {"changes": None, "cursor": None, "read_at": None,
                                    "why": None, "expire": [], "reread": reread}
            feeds[drive_id] = feed
            if self._spent():
                feed["why"] = TIME_BUDGET   # every root of the drive is deferred
                continue
            feed["read_at"] = self.store.now()
            try:
                if following or refreshing:
                    starts = [*following.values(), *refreshing.values(), *(
                        self.store.permission_position(drive_id, r) for r in reread)]
                    oldest = min(starts, key=lambda f: f["read_at"] or "")
                    feed["changes"], feed["cursor"] = self._feed(reader, drive_id,
                                                                 oldest["delta_url"])
                else:
                    feed["cursor"] = self._feed(reader, drive_id, None)[1]
            except (NotVisible, SourceNotFound, SourceUnavailable):
                feed.update(changes=None, why="feed_unavailable", read_at=self.store.now(),
                            cursor=self._fresh_cursor(reader, drive_id),
                            expire=sorted(following))
        return feeds

    def _refresh_open(self, drive_id: str, root: str) -> bool:
        """A refresh of the root is cut and open (its walk position says ``refresh``)."""
        position = self.store.walk_position(drive_id, root)
        return position is not None and bool(position.get("refresh"))

    def _fresh_cursor(self, reader: Any, drive_id: str) -> str | None:
        """The drive's current change-feed cursor (``token=latest``), or None."""
        try:
            return self._feed(reader, drive_id, None)[1]
        except (NotVisible, SourceNotFound, SourceUnavailable):
            return None

    def _finish(self, walk: Mapping[str, Any]) -> dict[str, Any]:
        """Reconcile a walk that listed everything, retry unreadable bytes and record the
        root's state. Runs after every root of the run was walked, so a file moved from
        one walked root to another is seen at its new path before anything is called
        absent."""
        store = self.store
        drive_id, root, reasons = walk["drive_id"], walk["root"], set(walk["reasons"])
        counts = walk["counts"]
        if walk.get("during_refresh"):
            # Its refresh is open: the root keeps its state until the refresh ends.
            state = store.root_state(drive_id, root) or {}
            return {"status": state.get("status"), "complete": state.get("status") == "complete",
                    "reason": state.get("reason"), "round": "incremental",
                    "full_walk_reason": None, "walk_position": None, "counts": counts,
                    "during_refresh": True}
        try:
            if not reasons and walk["round"] == "full":
                # Everything under the root was listed: what the walk did not see is gone
                # from where it was; a file moved into a folder it had listed is captured
                # where it is now.
                gone, within = store.reconcile_root(drive_id, root, walk["started"],
                                                    where_now=self._where_now(walk["reader"]))
                for reason, number in gone.items():
                    counts[reason] += number
                for record in within:
                    if self._spent():
                        # Left for a later run (re-gated where it is now, its path not
                        # yet): the root is not complete until a walk captures it there.
                        reasons.add(TIME_BUDGET)
                        break
                    self._capture_file(walk["reader"], drive_id, root, record, counts)
            if not self._spent():   # byte retries and OCR re-reads wait for a later run
                self._repair(walk["reader"], drive_id, root, counts)
                self._reextract(drive_id, root, counts, reader=walk["reader"])
                self._reread_stale(drive_id, root, counts, reader=walk["reader"])
                self._reread_columns(walk["reader"], drive_id, root, counts)
        except CaptureError as exc:
            if exc.code != "store_full":
                raise
            reasons.add("store_full")
        state = store.root_state(drive_id, root) or {}
        if walk.get("refresh") and set(walk["reasons"]) == reasons == {TIME_BUDGET}:
            # A refresh the time budget alone cut (module docstring, Refresh walks): the
            # root keeps the state of its last full walk; the cut is reported apart.
            store.save_root(drive_id, root, last_run_at=store.now())
            return {"status": state["status"], "complete": state["status"] == "complete",
                    "reason": state["reason"], "round": walk["round"],
                    "full_walk_reason": walk["why"], "walk_position": walk.get("position"),
                    "counts": counts, "deferred": True, "refresh_cut": True}
        if not reasons and store.content_incomplete(drive_id, root,
                                                    read_content=self.read_content):
            # The walk listed everything, but some current files' bytes could not be
            # read (a file over the cap is a terminal outcome): incomplete, never absent.
            reasons.add(CONTENT_INCOMPLETE)
        if not reasons and store.content_skipped(drive_id, root):
            # A metadata-only capture listed everything but read no bytes: the root is
            # metadata-complete only, never content-complete (and never stamped walked).
            reasons.add(CONTENT_NOT_READ)
        walked = not (reasons - {CONTENT_INCOMPLETE})
        if walked and walk["round"] == "full":
            # Due again full_walk_hours after it ended, however many runs it took.
            store.save_walked(drive_id, root, store.now())
            store.retire_nested_roots(drive_id, root)
        if not reasons and walk["round"] == "full" and self.read_content:
            # The root's last complete capture is this walk's (every current file's bytes
            # read): older versions' bytes go. An incomplete capture prunes nothing.
            counts["contents_pruned"] += store.prune_superseded(drive_id, root,
                                                                walk["started"])
        reason = ",".join(sorted(reasons)) or None
        now = store.now()
        store.save_root(drive_id, root, status="incomplete" if reasons else "complete",
                        reason=reason, last_run_at=now,
                        rounds_complete=state.get("rounds_complete", 0) + walked,
                        **({} if reasons else {"last_complete_at": now}))
        return {"status": "incomplete" if reasons else "complete", "complete": not reasons,
                "reason": reason, "round": walk["round"], "full_walk_reason": walk["why"],
                "walk_position": walk.get("position"), "counts": counts}

    def _standing(self, drive_id: str, root: str) -> tuple[int, str]:
        """The root's :func:`capture_mail.schedule_units` standing: a cut walk (a cut
        refresh of a complete root too) by when it started, a complete root by when its
        feed position was read (unknown: oldest)."""
        walk = self.store.walk_position(drive_id, root)
        if walk is not None:
            # Before never visited roots: a refresh's deletions and permission changes
            # apply before new roots grow the estate (module docstring, Refresh walks).
            return FRONTIER, walk["started_at"]
        state = self.store.root_state(drive_id, root)
        if state is None:
            return PENDING, ""
        if state["status"] == "complete":
            position = self.store.position(drive_id, root)
            return COMPLETE, (position or {}).get("read_at") or ""
        if terminal_reason(state["reason"]):
            return TERMINAL, ""
        return PENDING, ""

    def _walk_rank(self, drive_id: str, root: str, why: str, hours: int
                   ) -> tuple[int, str]:
        """Where a root that walks this run stands among the walks (module docstring,
        Scheduling): ``0`` an open walk (a cut refresh or a cut first walk), the one due
        longest ago first (a refresh: when its last full walk became due again; any other
        walk: when it started); ``1`` a walk not started yet (a first walk, a walk a
        change the feed cannot settle forces); ``2`` a refresh not started yet, the root
        walked longest ago first; ``3`` a root with a terminal reason. Ties keep the
        schedule's order."""
        position = self.store.walk_position(drive_id, root)
        walked = self.store.walked_at(drive_id, root)
        if position is not None:
            if position.get("refresh") and walked is not None:
                due = datetime.strptime(walked, "%Y-%m-%dT%H:%M:%S.%fZ") + timedelta(
                    hours=hours)
                return 0, due.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            return 0, position["started_at"]
        if why == "walk_due":
            return 2, walked or ""
        if terminal_reason((self.store.root_state(drive_id, root) or {}).get("reason")):
            return 3, ""
        return 1, ""

    def _deferred(self, drive_id: str, root: str, hours: int) -> dict[str, Any]:
        """A root the time budget reached before reading anything (``deferred``): nothing
        is read, and its state, walked folders, walk position and feed position stay as
        they are (a root never seen before gets its row, cut, so the store counts it), so
        it is scheduled before the roots that spent this run. It stays complete when it
        was (its next run follows its drive's change feed, or walks when due), keeps a
        terminal reason, and is otherwise cut (``time_budget``)."""
        state = self.store.root_state(drive_id, root)
        if state is None:
            self.store.save_root(drive_id, root, status="incomplete", reason=TIME_BUDGET)
            state = {}
        position = self.store.walk_position(drive_id, root)
        refresh = position is not None and bool(position.get("refresh"))
        if (position is None or refresh) and state.get("status") == "complete":
            complete, reason = True, None
        elif position is None and terminal_reason(state.get("reason")):
            complete, reason = False, state["reason"]
        elif refresh:   # a cut refresh keeps the root's state (content_incomplete)
            complete, reason = False, state.get("reason")
        else:
            complete, reason = False, TIME_BUDGET
        follows = self._follows(drive_id, root, hours) is not None
        return {"status": "complete" if complete else "incomplete", "complete": complete,
                "reason": reason, "round": None, "full_walk_reason": None, "deferred": True,
                "walk_position": None if position is None else {
                    "folders_listed": position["folders_listed"],
                    "folders_left": len(position["queue"]),
                    "items_held": len(position["queue"][0]["held"])},
                "counts": _new_counts(),
                "cursor": ("walk_position" if position is not None
                           else "drive_delta" if follows else None)}

    def capture_root(self, reader: Any, drive_id: str, root: str, *, max_depth: int,
                     max_folders: int | None) -> dict[str, Any]:
        """One root walked and finished on its own (``run`` walks all roots first)."""
        return self._finish(self._walk(reader, drive_id, root, max_depth=max_depth,
                                       max_folders=max_folders))

    # ---------------------------------------------------------------- per run

    def run(self, scope: CaptureScope) -> dict[str, Any]:
        """:meth:`_run`, its extraction processes ended after it."""
        self._sweep_streams()
        try:
            return self._run(scope)
        finally:
            for pool in list(self._walk_pools):   # concurrent walkers a failure left
                pool.close()
            self.close_extractors()
            self.reads.close()   # its reader threads end with the run

    def _settle_backlog(self) -> dict[str, int]:
        """The run's first step: originals already read are dropped (``settle_backlog``),
        for at most ``SETTLE_PASS_SHARE`` of the budget left (the run's own deadline and a
        drain end it too); what it did not reach is counted (``left``), never skipped in
        silence."""
        start = self._monotonic()
        until = (None if self._deadline is None
                 else start + SETTLE_PASS_SHARE * max(0.0, self._deadline - start))
        return self.store.settle_backlog(
            lambda: self._run_spent() or (until is not None and self._monotonic() >= until))

    def _walker(self) -> "SharePointCapture":
        """A sibling of this capture for one concurrent walk (``_ConcurrentWalks``): its
        own connection to the store and its own slice, extraction and counts; the same
        readers, actor, read pool, run deadline and settings, and this run's once-a-run
        sets (failed reads, first tried, repairs, refetch failures), shared."""
        store = SharePointCaptureStore(self.store.root.parent, clock=self.store._clock,
                                       max_store_bytes=self.store.max_store_bytes)
        if "people" in vars(self.store):
            store.people = self.store.people
        walker = SharePointCapture(
            store, self.readers, self.actor, site_drive=self.site_drive, estate=self.estate,
            max_content_bytes=self.max_content_bytes, monotonic=self._monotonic,
            sleep=self._sleep, extract_workers=self.extract_workers,
            read_content=self.read_content, extraction_processes=self.extraction_processes,
            reads=self.reads)
        walker._deadline = self._deadline
        walker.list_item_columns = self.list_item_columns
        walker.permission_reread_hours = self.permission_reread_hours
        walker.retry_first, walker.named_items = self.retry_first, self.named_items
        walker.first_tried, walker.failed_reads = self.first_tried, self.failed_reads
        walker.repaired = self.repaired
        walker._reread_down, walker._reread_failed = self._reread_down, self._reread_failed
        return walker

    def _sweep_streams(self) -> int:
        """Remove the temporary stream files (``.stream.<pid>.<thread>.<n>.tmp``) a
        killed capture left in the blob directory: only those of a process no longer
        running, never this one's or a live one's. Returns how many."""
        removed = 0
        for leftover in self.store.blobs.glob(".stream.*.tmp"):
            pid = leftover.name.split(".")[2]
            if not pid.isdigit() or int(pid) == os.getpid():
                continue
            try:
                os.kill(int(pid), 0)
                continue   # its process still runs
            except ProcessLookupError:
                pass
            except OSError:
                continue   # another user's live process
            leftover.unlink(missing_ok=True)
            removed += 1
        return removed

    def _run(self, scope: CaptureScope) -> dict[str, Any]:
        """One capture run over the scope; per-target and per-root outcomes plus
        ``complete_bound`` / ``bound_total`` over every scope root (a root of a target
        that could not be resolved is bound and incomplete, with the target's reason).
        A ``discover`` rule adds one target (``discovered``, root ``/``) per library it
        finds (:meth:`_discover`) and one incomplete bound per discovery gap. Each root
        either follows its drive's change feed or is walked, and every root is done
        before any is reconciled (see :meth:`_finish`)."""
        self.list_item_columns = scope.list_item_columns
        self.permission_reread_hours = scope.permission_reread_hours
        self._reread_down = set()
        self._reread_auth = False
        self._downloads_ok = self._reread_streak = 0
        self._reread_failed = set()
        self._discovery_waits = 0
        settled = self._settle_backlog()
        targets: list[dict[str, Any]] = []
        plans: list[tuple[dict[str, Any], Any, str, str, CaptureTarget]] = []
        walks: list[tuple[dict[str, Any], dict[str, Any]]] = []
        claimed: dict[str, list[str]] = {}   # drive id -> roots of earlier targets
        for index, target in enumerate(scope.targets):
            entry: dict[str, Any] = {"index": index, "roots": []}
            targets.append(entry)
            try:
                drive_id = target.drive_id or self._site(target.site)
            except SourceNotFound:
                entry.update(status="site_not_found", complete=False)
                continue
            except (SourceUnavailable, NotVisible, ValueError) as exc:
                detail = unavailable_detail(exc) if isinstance(exc, SourceUnavailable) else None
                entry.update(status="source_error:" + (detail or "site_unresolved"),
                             complete=False)
                continue
            earlier = claimed.setdefault(drive_id, [])
            if any(_under(a, b) or _under(b, a) for a in target.folders for b in earlier):
                # Two targets on one drive whose roots nest: nothing of this target is
                # walked (one item would be attributed to two roots).
                entry.update(status="scope_root_nested", complete=False)
                continue
            earlier.extend(target.folders)
            reader = self.readers(drive_id)
            refused = self._classify(scope, reader, drive_id, target.site)
            if refused is not None:
                entry.update(status=refused, complete=False)
                continue
            entry["drive_id"] = drive_id
            for root in target.folders:
                plans.append((entry, reader, drive_id, root, target))
        discovery = (None if scope.discover is None
                     else self._discover(scope, claimed, targets, plans))
        # The (drive id, root) this run planned: kept on the capture, never in the run's
        # result (which callers print), for the CLI's cross-run progress.
        self.planned = [(p[2], p[3]) for p in plans]
        # A whole estate plan (discovery complete, every target resolved) is every root
        # there is: an empty root it no longer names is retired before any walk, so a run
        # the time budget or a drain ends still settles it. A named-target scope (no
        # discovery) never judges the roots it does not name.
        if discovery is not None and discovery["complete"] \
                and not any("status" in entry for entry in targets):
            self.store.retire_unplanned_roots(self.planned)
        # The items a caller names first (module docstring, Named items first): before
        # any root, without touching a root's state.
        named = self._named_pass(plans)
        # The capture scheduler's order (capture_mail.schedule_units, shared with mail).
        ordered = schedule_units(plans, lambda plan: self._standing(plan[2], plan[3]))
        self.first_tried, self.failed_reads, self.repaired = set(), set(), {}
        if self.retry_first is not None:
            self._retry_first(ordered)
        hours = scope.full_walk_hours
        feeds = self._feeds(ordered, hours)
        results: dict[tuple[int, str], dict[str, Any]] = {}
        bounds: list[CaptureTarget] = []   # each walk's target (its depth and folder bounds)
        # First every root that follows its drive's change feed applies it, a root whose
        # refresh is due too (it follows until its refresh starts; decision
        # 2026-12-15-sharepoint-follow-until-refresh): a follow reads only what changed,
        # so no walk, however long, holds back another library's new changes.
        planned: list[tuple[tuple, str]] = []   # (plan, why) of each root that walks
        settling: dict[tuple[int, str], int] = {}   # follows whose folders wait: their walk

        def follows(plan: tuple) -> bool:
            drive_id, root = plan[2], plan[3]
            feed = feeds[drive_id]
            if feed["changes"] is None or root in feed["expire"]:
                return False
            if self.store.walk_position(drive_id, root) is not None:
                return self._refresh_open(drive_id, root)
            return self._follows(drive_id, root, hours) is not None

        # Each follow's slice of FOLLOW_PASS_SHARE of the budget left: a follow its slice
        # cuts keeps its root complete and its feed position; every entry it applied is
        # captured, so the next run passes those by their eTags and goes on from there.
        following = [plan for plan in ordered if follows(plan)]
        # without a walk to leave room for (every root only follows), the follows share
        # the whole budget
        walking = any(plan not in following or self.store.walk_position(plan[2], plan[3])
                      is not None or self._full_walk_due(plan[2], plan[3], hours) is not None
                      for plan in ordered)
        follow_end = (None if self._deadline is None else self._monotonic()
                      + (FOLLOW_PASS_SHARE if walking else 1.0)
                      * max(0.0, self._deadline - self._monotonic()))
        followed = 0

        def follow(plan: tuple, **kwargs: Any) -> dict[str, Any] | None:
            nonlocal followed
            entry, reader, drive_id, root, _target = plan
            if follow_end is not None:
                now = self._monotonic()
                self._slice = now + max(0.0, follow_end - now) / max(
                    1, len(following) - followed)
                self._slice_moved = False   # a slice cuts only after one entry applied
            followed += 1
            try:
                return self._follow(reader, drive_id, root, feeds[drive_id]["changes"],
                                    max_depth=_target.max_depth, **kwargs)
            finally:
                self._slice, self._slice_moved = None, True

        for plan in ordered:
            entry, reader, drive_id, root, _target = plan
            feed = feeds[drive_id]
            if self._spent():
                results[(entry["index"], root)] = self._deferred(drive_id, root, hours)
                continue
            if self.store.walk_position(drive_id, root) is not None:
                if plan in following:
                    # Its refresh is open: what changed under the folders it listed again
                    # is captured now, not only once the refresh ends.
                    walks.append((entry, follow(plan, during_refresh=True)))
                    bounds.append(_target)
                planned.append((plan, "resumed"))
                continue
            why = self._full_walk_due(drive_id, root, hours)
            if plan in following:
                held = (self.store.permission_position(drive_id, root)
                        if root in feed["reread"] else None)
                walk = follow(plan, reread_since=None if held is None
                              else held["reread_at"] or feed["read_at"])
                if walk is not None:
                    walks.append((entry, walk))
                    bounds.append(_target)
                    if walk.get("folders") is not None:
                        # Its folder changes: a walk of their own (rank 1), settled with
                        # a walk's share below (capture_sharepoint_follow); a refresh due
                        # too waits for a run that settled them.
                        settling[(entry["index"], root)] = len(walks) - 1
                        planned.append((plan, FOLDER_CHANGE))
                        continue
                    if why is None:
                        continue
                else:
                    # The feed cannot settle it: its copy is behind until a walk, so the
                    # walk is its own (rank 1), never a turn in the refreshes' shared share, even when
                    # its refresh is due too (live 12-01..16: 19 libraries due for their
                    # refresh met one such change and waited 10-15 days in that share behind
                    # the open walks, their feed position frozen).
                    why = "structural_change"
            elif why is None or why == "walk_due":
                # It could not follow this run (its feed refused or unread, no feed
                # position, an unknown permission position): behind like the above, so
                # it walks on its own, never in the shared share of the refreshes whose roots
                # follow their feeds meanwhile.
                why = (feed["why"] if root in feed["expire"]
                       else "permissions_unknown" if why == "walk_due"
                       and self._permissions_unknown(drive_id, root)
                       else feed["why"] or "no_cursor")
            planned.append((plan, why))
        # Then every walk gets a fair share of what is left (module docstring,
        # Scheduling): open walks (a cut refresh or a cut first walk) the one due longest
        # first, then walks not started yet, then refreshes not started, the one walked
        # longest ago first, then roots with a terminal reason. The refreshes share one
        # share between them: its root follows its feed until a refresh
        # starts, so they run one after another, the open one first, and a cut of that share
        # stops starting new ones, while every library with no current copy gets its own share.
        planned.sort(key=lambda pair: self._walk_rank(pair[0][2], pair[0][3], pair[1], hours))
        lane = [pair for pair in planned
                if pair[1] == "walk_due" or self._refresh_open(pair[0][2], pair[0][3])]
        units: list[Any] = []   # each walk on its own
        for pair in planned:
            if pair not in lane:
                units.append(pair)
            elif "lane" not in units:
                units.append("lane")
        # The budget the first pass leaves for the walks its slices cut.
        reserve = (0.0 if self._deadline is None else (1 - FIRST_WALK_PASS_SHARE)
                   * max(0.0, self._deadline - self._monotonic()))
        # The open walk due longest ago resumes with at least ROOT_SLICE_MIN_SECONDS, so a
        # root larger than one budget still completes within a bounded number of runs;
        # only it, so it cannot starve the rest.
        oldest_floored = False
        waiting: dict[tuple[int, str], str] = {}   # roots the budget left unwalked: why
        started: set[tuple[int, str]] = set()

        def defer(entry: dict[str, Any], drive_id: str, root: str, why: str) -> None:
            results[(entry["index"], root)] = self._deferred(drive_id, root, hours)
            waiting[(entry["index"], root)] = why

        def settle_one(pair: tuple, roots_left: int, least: float, res: float) -> None:
            # A follow's folder changes in this walk's share (capture_sharepoint_follow):
            # settled, the follow moves its root to the run's cursor; else the root walks
            # in full, now, or (the budget spent) from the next run.
            from .capture_sharepoint_follow import settle_folders
            (entry, reader, drive_id, root, target), _why = pair
            walk = walks[settling[(entry["index"], root)]][1]
            folders = walk.pop("folders")
            if self._deadline is not None:
                now = self._monotonic()
                left = max(0.0, self._deadline - now)
                self._slice_length = max(least, (left - res if left > res else left)
                                         / max(1, roots_left))
                self._slice, self._slice_moved = now + self._slice_length, False
            try:
                settled = settle_folders(self, reader, drive_id, root, folders["subtrees"],
                                         folders["moved"], folders["dropped"],
                                         walk["started"], walk["counts"],
                                         max_depth=folders["max_depth"])
            finally:
                self._slice, self._slice_moved, self._slice_length = None, True, 0.0
            if settled:
                walk["cut"] = False
            elif self._spent():
                walk["reasons"].add(TIME_BUDGET)   # incomplete: it walks next run
            else:
                walk_one(((entry, reader, drive_id, root, target), "structural_change"),
                         roots_left, least, res=res)

        appending = threading.Lock()   # walks and bounds stay paired (concurrent walks)

        def walk_one(pair: tuple, roots_left: int, least: float, *, res: float = 0.0,
                     until: float | None = None, by: "SharePointCapture | None" = None
                     ) -> dict[str, Any]:
            (entry, reader, drive_id, root, target), why = pair
            feed = feeds[drive_id]
            walk = (by or self)._sliced_walk(
                roots_left, reader, drive_id, root, reserve=res, least=least, until=until,
                max_depth=target.max_depth, max_folders=target.max_folders, why=why,
                cursor=feed["cursor"], cursor_read_at=feed["read_at"])
            with appending:
                walks.append((entry, walk))
                bounds.append(target)
            return walk

        def run_lane(roots_left: int, least: float, res: float) -> None:
            # One share for every refresh left: each refresh in turn until the share ends
            # or one is cut (its slice ended it: the next run, or a reserve pass, resumes it).
            until = None
            if self._deadline is not None:
                left = max(0.0, self._deadline - self._monotonic())
                share = (left - res if left > res else left) / max(1, roots_left)
                until = self._monotonic() + max(least, share)
            for pair in lane:
                (entry, _reader, drive_id, root, _target), why = pair
                key = (entry["index"], root)
                if key in started:
                    continue
                if self._spent() or (until is not None and self._monotonic() >= until):
                    defer(entry, drive_id, root, why)
                    continue
                started.add(key)
                results.pop(key, None)
                waiting.pop(key, None)
                if walk_one(pair, 1, 0.0, until=until).get("position") is not None:
                    until = self._monotonic()   # cut: no other refresh starts this pass

        # Walks of several roots at once (``_ConcurrentWalks``): each on its own walker (a
        # sibling capture: its own store connection and slice), as many as Graph's
        # throttling allows.
        together = (_ConcurrentWalks(self) if self.walk_width > 1
                    and self._deadline is not None else None)
        if together is not None:
            together.start()
            # Those follow here meanwhile.
            for unit in units:
                if unit == "lane" or unit[1] == FOLDER_CHANGE:
                    continue
                why = unit[1]
                floor = why == "resumed" and not oldest_floored
                oldest_floored = oldest_floored or floor
                least_here = ROOT_SLICE_MIN_SECONDS if floor else 0.0
                together.add(lambda by, slices, unit=unit, least_here=least_here:
                             walk_one(unit, slices, least_here, res=reserve, by=by),
                             lambda unit=unit: defer(unit[0][0], unit[0][2], unit[0][3],
                                                     unit[1]))
        for number, unit in enumerate(units):
            if together is not None and unit != "lane" and unit[1] != FOLDER_CHANGE:
                continue   # with the walkers (above)
            if unit == "lane":
                first = lane[0][1] == "resumed" and not oldest_floored
                oldest_floored = oldest_floored or first
                run_lane(len(units) - number, ROOT_SLICE_MIN_SECONDS if first else 0.0,
                         reserve)
                continue
            (entry, _reader, drive_id, root, _target), why = unit
            if self._spent():
                defer(entry, drive_id, root, why)
                continue
            if why == FOLDER_CHANGE:
                settle_one(unit, len(units) - number, 0.0, reserve)
                continue
            floor = why == "resumed" and not oldest_floored
            oldest_floored = oldest_floored or floor
            walk_one(unit, len(units) - number, ROOT_SLICE_MIN_SECONDS if floor else 0.0,
                     res=reserve)
        if together is not None:
            together.finish()
        for _pass in range(ROOT_PASSES_MAX):
            # Budget left after every walk had its share: the walks slices cut resume in
            # turn, each at least ROOT_SLICE_MIN_SECONDS, pass after pass, the one with the
            # fewest folders left first (the nearest its end as far as the walk knows). Once none is cut, what is
            # left starts the refreshes still waiting.
            again = sorted((k for k, (_e, w) in enumerate(walks) if w.get("slice_cut")),
                           key=lambda k: (walks[k][1]["position"]["folders_left"], k))
            if self._spent():
                break
            if not again:
                if any((p[0][0]["index"], p[0][3]) not in started for p in lane):
                    run_lane(1, 0.0, 0.0)
                    continue
                break
            def again_one(k: int, roots_left: int,
                          by: "SharePointCapture | None" = None) -> None:
                entry, earlier = walks[k]
                walk = (by or self)._sliced_walk(roots_left, earlier["reader"],
                                                 earlier["drive_id"], earlier["root"],
                                                 least=ROOT_SLICE_MIN_SECONDS,
                                                 max_depth=bounds[k].max_depth,
                                                 max_folders=bounds[k].max_folders)
                # One root, one result: what every slice read, the outcome of the last.
                walk["counts"] = {key: earlier["counts"].get(key, 0) + value
                                  for key, value in walk["counts"].items()}
                walk["why"], walk["slices"] = earlier["why"], earlier.get("slices", 1) + 1
                with appending:
                    walks[k] = (entry, walk)

            if together is not None:
                together.start()
                for k in again:
                    together.add(lambda by, slices, k=k: again_one(k, slices, by),
                                 lambda: None)
                together.finish()
                continue
            for number, k in enumerate(again):
                if self._spent():
                    break
                again_one(k, len(again) - number)
        if together is not None:
            together.close()
        finished = [(entry, walk, self._finish(walk)) for entry, walk in walks]
        for entry, walk, result in finished:
            drive_id, root = walk["drive_id"], walk["root"]
            feed = feeds[drive_id]
            if walk.get("during_refresh"):
                pass   # its feed position stays the one read before its refresh (replayed)
            elif walk["round"] == "incremental" and not walk.get("cut") and not walk["reasons"]:
                # Every entry applied: the root moves to the run's new cursor. A re-read
                # that ended moves its permission position to the cursor of its first run
                # (every entry since read again at or after it).
                self.store.save_position(drive_id, root, feed["cursor"], feed["read_at"])
                if walk["reread"]:
                    held = self.store.permission_position(drive_id, root) or {}
                    self.store.save_permission_position(
                        drive_id, root, held.get("reread_url") or feed["cursor"],
                        held.get("reread_at") or feed["read_at"])
            elif "walk_cursor" in walk:
                # A walk that ended starts from the cursor read before its first run; when
                # it listed everything, every item's permissions were read after it.
                self.store.save_position(drive_id, root, walk["walk_cursor"],
                                         walk["cursor_read_at"])
                if result["reason"] in (None, CONTENT_INCOMPLETE):
                    self.store.save_permission_position(drive_id, root, walk["walk_cursor"],
                                                        walk["cursor_read_at"])
            if walk.get("cut") and not walk.get("during_refresh"):
                result["deferred"] = True   # complete, its follow left for a later run
                if walk["reread"]:   # the next run resumes it past what it read
                    self.store.open_reread(drive_id, root, feed["cursor"], feed["read_at"])
        for drive_id, feed in feeds.items():
            for root in feed["expire"]:
                # Its position is gone (HTTP 410) or its feed unreadable: unless a walk
                # of it ended this run, it walks next run.
                if self.store.walk_position(drive_id, root) is None and not any(
                        w["drive_id"] == drive_id and w["root"] == root and "walk_cursor" in w
                        for _e, w in walks):
                    self.store.expire_walk(drive_id, root)
        for entry, walk, result in finished:
            # ``walk_position``: the next run resumes the cut walk; ``drive_delta``: it
            # follows its drive's change feed from its position; ``None``: it walks again.
            follows = self._follows(walk["drive_id"], walk["root"],
                                    scope.full_walk_hours) is not None
            result["cursor"] = ("walk_position" if walk.get("position") is not None
                                or walk.get("during_refresh")
                                else "drive_delta" if follows else None)
            if walk.get("slices", 1) > 1:
                result["walk_slices"] = walk["slices"]   # resumed by this run's later passes
            key = (entry["index"], walk["root"])
            followed = results.get(key)
            if followed is not None and followed.get("round") == "incremental":
                # It followed its feed, then its walk started: one result, every count.
                result["counts"] = {name: followed["counts"].get(name, 0) + value
                                    for name, value in result["counts"].items()}
                result["followed"] = True
            elif key in waiting and walk["round"] == "incremental":
                # It followed its feed; the walk due after it waits for a later run.
                result.update(deferred=True, walk_deferred=waiting[key])
            results[key] = result
        for entry, _reader, _drive_id, root, _target in plans:   # in the scope's order
            entry["roots"].append(results[(entry["index"], root)])
        for entry in targets:
            if "drive_id" in entry:
                # Complete only when every root is, and was brought current this run.
                entry["complete"] = all(r["complete"] and not r.get("deferred")
                                        for r in entry["roots"])
                entry["status"] = "complete" if entry["complete"] else "incomplete"
        bound = [(r["complete"], r["reason"]) for t in targets for r in t["roots"]]
        bound += [(False, t["status"]) for t, target in zip(targets, scope.targets)
                  if "drive_id" not in t for _root in target.folders]
        result = {"targets": targets, "originals_settled": settled,
                  "complete": bool(targets) and all(t["complete"] for t in targets)}
        if named is not None:
            result["named_items"] = named
        if discovery is not None:
            bound += [(False, gap) for gap in discovery["gaps"]]
            result["discovery"] = discovery
            result["complete"] = (all(t["complete"] for t in targets)
                                  and discovery["complete"])
        return {**result, "complete_bound": sum(1 for done, _r in bound if done),
                "bound_total": len(bound),
                "incomplete_reasons": sorted({r for done, r in bound if not done and r})}

    def _classify(self, scope: CaptureScope, reader: Any, drive_id: str,
                  site: str | None, library: Any = None) -> str | None:
        """Record the class the scope gives this drive's library; the refusal status
        when it may not be walked (module docstring, Library classes), else None.
        ``library`` is the listed library (discovery); a named target reads its own."""
        security_class = scope.library_class(drive_id, site, None)
        if security_class is None:
            if library is None:
                try:
                    library = reader.library(self.actor)
                except (NotVisible, SourceNotFound, SourceUnavailable) as exc:
                    detail = (unavailable_detail(exc) if isinstance(exc, SourceUnavailable)
                              else None) or "not_visible"
                    return "library_unclassified:" + detail
            name = library.get("name")
            security_class = scope.library_class(drive_id, site, name)
            if security_class is None and taxonomy.known_library_class(name) is not None:
                self.store.save_drive_class(drive_id, taxonomy.UNRESOLVED_CLASS)
                return "restricted_library_unclassified"
        self.store.save_drive_class(drive_id, security_class)
        return None

    def _discover(self, scope: CaptureScope, claimed: dict[str, list[str]],
                  targets: list[dict[str, Any]], plans: list[tuple]) -> dict[str, Any]:
        """Every readable library of every site on the configured host or its tenant's
        OneDrive host (:func:`estate_hosts`), planned as a
        ``discovered`` target with root ``/`` unless excluded (``rule``), not a document
        library, or already a drive of an explicit target (that target governs it).
        Nothing is dropped silently: a site listing that fails or is cut, a site whose
        libraries cannot be listed, and dropped ids are ``gaps`` (each an incomplete
        bound); a library the capture actor may not read is planned and its root ends
        incomplete with the walk's reason (``not_visible``, ``source_error:http_403``). A
        restricted library the scope does not classify is refused, counted and a gap.
        ``sites``: each seen site's URL name -> ``listed``, ``failed`` when its libraries
        could not be listed or one was refused, ``locked`` (a personal site answering
        HTTP 423, counted ``sites_locked``, no gap), ``excluded`` or ``other_host`` (on any
        host but those two; a personal site has no URL name);
        ``sites_complete``: the site listing itself was read whole (never printed by the
        CLI; it names only sites a registry already names, :func:`registry_site_outcomes`).
        Each library planned is kept in the store with its site
        (``note_planned_libraries``); while the site listing or a site's library listing
        fails, the site libraries planned before are carried (:meth:`_carry`)."""
        rule = scope.discover
        counts = {key: 0 for key in DISCOVERY_COUNTS}
        gaps: list[str] = []
        sites_seen: dict[str | None, str] = {}
        sites_complete = False

        def outcome() -> dict[str, Any]:
            return {"status": "incomplete" if gaps else "complete", "complete": not gaps,
                    "gaps": gaps, "counts": counts, "sites": sites_seen,
                    "sites_complete": sites_complete}

        if self.estate is None:
            gaps.append("discovery_unavailable")
            return outcome()
        try:
            sites, done = self._listing(lambda: self.estate.sites(max_items=rule.max_sites))
        except (SourceUnavailable, NotVisible) as exc:
            gaps.append("discovery_sites:" + (unavailable_detail(exc) or "not_visible"))
            self._carry(scope, claimed, targets, plans, counts, settled=set(), only=None)
            return outcome()
        if not done.get("complete", False):
            gaps.append("discovery_sites_truncated")
        if done.get("provenance_dropped"):
            gaps.append("discovery_provenance_dropped")
        sites_complete = not gaps
        hosts = estate_hosts(self.estate.host)
        people = _OneDriveOwners(self.estate)
        settled: set[str] = set()   # site ids whose libraries were listed whole this run
        unlisted: set[str] = set()  # site ids whose library listing failed or was cut
        noted: list[dict[str, Any]] = []   # the libraries planned (note_planned_libraries)
        for site in sites:
            counts["sites_seen"] += 1
            if site["host"] not in hosts:
                # Content downloads are pinned to the tenant's two hosts: a site on any
                # other host is out of scope, counted.
                counts["sites_other_host"] += 1
                sites_seen.setdefault(site["name"], "other_host")
                continue
            personal = site["host"] != self.estate.host
            if personal:
                # A personal site on the tenant's OneDrive host: walked like any other
                # library, every item re-gated per reader on its item permissions.
                counts["sites_personal"] += 1
                # Unless its owner is an excluded person (``people_exclusion``): refused
                # before its libraries are listed, counted only. Without a usable guard,
                # or with an owner the path does not name, every OneDrive is withheld
                # (fail closed, a typed gap).
                refusal = people.unavailable(site)
                if refusal == "excluded":
                    counts["sites_people_excluded"] += 1
                    continue
                if refusal:
                    counts["sites_people_withheld"] += 1
                    if refusal not in gaps:
                        gaps.append(refusal)
                    sites_seen.setdefault(site["name"], "withheld")
                    continue
            if rule.site_excluded(site["name"]):
                counts["sites_excluded"] += 1
                sites_seen[site["name"]] = "excluded"
                continue
            try:
                libraries, done = self._listing(lambda: self.estate.libraries(
                    site["id"], max_items=rule.max_libraries))
            except (SourceUnavailable, NotVisible) as exc:
                detail = unavailable_detail(exc)
                if personal and detail in LOCKED_DETAILS:
                    # A personal site SharePoint has locked (HTTP 423: a OneDrive held
                    # for a removed user), readable by nobody: counted and typed
                    # (``sites_locked``), not a discovery gap. A locked site on the site
                    # host stays a gap.
                    counts["sites_locked"] += 1
                    sites_seen.setdefault(site["name"], "locked")
                    continue
                gaps.append("library_listing:" + (detail or "not_visible"))
                sites_seen[site["name"]] = "failed"
                unlisted.add(site["id"])
                continue
            counts["sites_listed"] += 1
            if sites_seen.get(site["name"]) != "failed":
                sites_seen[site["name"]] = "listed"
            if not done.get("complete", False):
                gaps.append("library_listing_truncated")
                sites_seen[site["name"]] = "failed"
            if done.get("provenance_dropped"):
                gaps.append("discovery_provenance_dropped")
                sites_seen[site["name"]] = "failed"
            if done.get("complete", False) and not done.get("provenance_dropped"):
                settled.add(site["id"])
            else:
                unlisted.add(site["id"])
            for library in libraries:
                counts["libraries_seen"] += 1
                # Graph types a OneDrive for Business drive "business": a library on the
                # OneDrive host only; on the site host only "documentLibrary" is walked.
                if library["drive_type"] not in (PERSONAL_DRIVE_TYPES if personal
                                                 else ("documentLibrary",)):
                    counts["libraries_not_document_library"] += 1
                elif rule.library_excluded(site["name"], library["name"]):
                    counts["libraries_excluded"] += 1
                elif library["id"] in claimed:
                    counts["libraries_covered_by_target"] += 1
                elif self._classify(scope, None, library["id"], site["name"], library):
                    counts["libraries_restricted_unclassified"] += 1
                    gaps.append("restricted_library_unclassified")
                    sites_seen[site["name"]] = "failed"
                else:
                    self._plan_library(rule, claimed, targets, plans, library["id"],
                                       site["name"], personal)
                    noted.append({"drive_id": library["id"], "site_id": site["id"],
                                  "site_name": site["name"], "host": site["host"],
                                  "personal": personal, "library_name": library["name"]})
                    counts["libraries_planned"] += 1
                    counts["libraries_personal_planned"] += personal
        self.store.note_planned_libraries(noted)
        if sites_complete:
            counts["libraries_forgotten"] = self.store.prune_planned_libraries(
                {site["id"] for site in sites}, settled, {lib["drive_id"] for lib in noted})
        if not sites_complete:
            # The site listing was cut: every site it did not list whole may hold a
            # library planned before.
            self._carry(scope, claimed, targets, plans, counts, settled=settled, only=None)
        elif unlisted:
            self._carry(scope, claimed, targets, plans, counts, settled=settled,
                        only=unlisted)
        return outcome()

    def _plan_library(self, rule: Any, claimed: dict[str, list[str]],
                      targets: list[dict[str, Any]], plans: list[tuple], drive_id: str,
                      site_name: str | None, personal: bool, *, carried: bool = False
                      ) -> None:
        """Plan one library from its root ``/`` as a ``discovered`` target."""
        claimed[drive_id] = ["/"]
        target = CaptureTarget({"id": "discovered", "drive_id": drive_id,
                                "folders": ["/"], "max_depth": rule.max_depth,
                                "max_folders": rule.max_folders})
        entry = {"index": len(targets), "discovered": True, "roots": [],
                 "drive_id": drive_id, "site": site_name, "personal": personal}
        if carried:
            entry["carried"] = True
        targets.append(entry)
        plans.append((entry, self.readers(drive_id), drive_id, "/", target))

    def _carry(self, scope: CaptureScope, claimed: dict[str, list[str]],
               targets: list[dict[str, Any]], plans: list[tuple], counts: dict[str, int],
               *, settled: set[str], only: set[str] | None) -> None:
        """Plan the site libraries an earlier discovery planned
        (``store.planned_libraries``) whose site this run could not list whole: the site
        listing failed or was cut (``only`` None: any site not in ``settled``, the sites
        whose libraries this run listed whole), or the site's own library listing did
        (``only``: those site ids). Capture continues over them while Graph refuses a
        listing (11-19: HTTP 429 on getAllSites for hours planned no root at all).

        Each is judged again on the scope as it is now, never on what was true when it
        was planned: a OneDrive (its owner's people exclusion needs the live site) or a
        library on any host but the site host, on an excluded site, itself excluded, or
        restricted and unclassified (:meth:`_classify`) is never carried
        (``libraries_carry_refused``); a drive this run already plans or a named target
        holds is skipped. Discovery stays incomplete (its gaps are kept), so no root is
        retired (``retire_unplanned_roots``). Counted ``libraries_carried``.

        Known limit: exclusions match site and library *names*, and a carried library is
        judged on the names stored when it was last planned. A site or library renamed
        upstream since then is carried under its old name, so an exclusion written for
        its new name does not apply until the next complete listing stores the new one
        (every complete discovery refreshes the names; one that no longer names the site
        forgets it, ``prune_planned_libraries``). Add the old name to an exclusion to
        close that window while Graph keeps refusing the listing."""
        rule = scope.discover
        for row in self.store.planned_libraries():
            drive_id, site, name = row["drive_id"], row["site_name"], row["library_name"]
            if row["site_id"] in settled or (only is not None and row["site_id"] not in only):
                continue
            if drive_id in claimed:
                continue
            if (row["personal"] != 0 or row["host"] != self.estate.host
                    or rule.site_excluded(site) or rule.library_excluded(site, name)
                    or self._classify(scope, None, drive_id, site, {"name": name})):
                counts["libraries_carry_refused"] += 1
                continue
            self._plan_library(rule, claimed, targets, plans, drive_id, site, False,
                               carried=True)
            counts["libraries_carried"] += 1

    def _site(self, site: str | None) -> str:
        if site is None or self.site_drive is None:
            raise ValueError("site_unresolved")
        return self.site_drive(site)


# ------------------------------------------------------------------ CLI (counts only)


def incomplete_scope(run: Mapping[str, Any], scope: "CaptureScope", *,
                     persisted: bool) -> list[dict[str, Any]]:
    """Every root that ended ``run`` incomplete, by target and root ordinal with its
    typed reasons: never counted complete. A scope target is named by its id, a library
    an estate rule discovered by its ordinal in the run (``library<n>``: never its name).
    ``resumable``: the time budget cut it, so its walk (the stored position, or from the
    start for a root no walk reached) carries on in the next run; ``persisted``: the
    store was carried into this invocation (observed: it existed before, and the caller
    did not say it is not kept), so the next run finds it; a resumable cut over a store
    not proven kept names the ``later_ask`` live-host-persistent-state-dir. Ids,
    ordinals, enums and booleans only."""
    out: list[dict[str, Any]] = []
    for entry in run["targets"]:
        target = (f"library{entry['index']}" if entry.get("discovered")
                  else scope.targets[entry["index"]].id)
        roots = entry["roots"] or [None]
        for ordinal, root in enumerate(roots):
            if root is not None and root["complete"]:
                continue
            reasons = sorted(_root_reasons(root)) if root is not None else \
                [str(entry.get("status") or "unresolved")]
            resumable = TIME_BUDGET in reasons
            out.append({"target": target, "root": ordinal, "reasons": reasons,
                        "resumable": resumable, "persisted": persisted,
                        "later_ask": PERSISTENT_STATE_ASK if resumable and not persisted
                        else None})
    return out


def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--state-dir", default=None,
                        help="Workbench state directory (outside every git work tree); "
                             "default the host's, kept across runs (default_state_dir)")
    parser.add_argument("--state-name", default=None,
                        help="keep this check's store in its own named directory of the "
                             "host's state base (state_name_dir), carried across the "
                             "check's runs, beside the default store and never shared "
                             "with it; excludes --state-dir")
    parser.add_argument("--scope", default=str(DEFAULT_SCOPE),
                        help="plx-sharepoint-capture-scope/v1 file")
    parser.add_argument("--live-audience", required=True,
                        help="plx-live-source-audience/v1 file granting the capture principal")
    parser.add_argument("--principal", default=CAPTURE_PRINCIPAL)
    parser.add_argument("--withheld-principal", default="staff:sharepoint-capture-withheld",
                        help="a principal the audience does not grant; the store is read "
                             "as it to prove a withheld file leaks nothing")
    parser.add_argument("--folder-only-principal", default="staff:sharepoint-folder-only",
                        help="a principal shaped like a live employee: granted every "
                             "captured root folder but holding no source identity, so the "
                             "item permissions must withhold every file from it")
    parser.add_argument("--runs", type=int, default=2,
                        help="capture runs; run 2+ re-walks and keeps unchanged versions")
    parser.add_argument("--max-store-bytes", type=int, default=MAX_STORE_BYTES,
                        help="explicit bound on the capture store (SQLite + blobs); "
                             "default: the blobs' disk down to its floor")
    parser.add_argument("--verify-sample", type=int, default=None,
                        help="resolve and re-hash at most this many captured handles after "
                             "the run (spread over the index), so the self-check of a large "
                             "store ends within the caller's grace; default every handle")
    parser.add_argument("--budget-seconds", type=float, default=None,
                        help="wall-time bound over all runs; a root it cuts is incomplete "
                             "with reason time_budget")
    parser.add_argument("--registry", default=None,
                        help="plx-source-registry/v1 file: an estate run names every site its "
                             "sharepoint site entries name, by outcome, with the typed reason "
                             "of each one not captured (registry_sites)")
    parser.add_argument("--walk-width", type=int, default=None,
                        help="roots walked at once (1..%d; default %d, or 1 when reads are "
                             "one at a time), never more than half the read width Graph's "
                             "throttling leaves" % (MOST_WALKS, MOST_WALKS))
    parser.add_argument("--read-width", type=int, default=None,
                        help="most listed children a walk reads at once (1..8); default: "
                             "set by the source's own throttling up to 8 on the live "
                             "transport (integrations.read_width), one at a time on an "
                             "injected one")
    parser.add_argument("--named-originals", action="store_true",
                        help="each run first captures every SharePoint item a case original "
                             "under <state-dir>/case-originals names (named items first; "
                             "within the scope and the people exclusion only)")


def library_currency(state_dir: Path | str) -> list[dict[str, Any]] | None:
    """Every root of the capture store at ``state_dir`` and how current it is, read-only
    (the one definition the capture freshness alarm reads, ``ops_alarms``):
    ``current_at`` is the moment up to which the root holds every change its drive's feed
    listed (its feed position: a follow that applied every entry moves it, a walk that
    ended sets the cursor read before it; None: none kept), given only for a root that
    completed a full walk (``walked_at``); a root that never did is ``first_seen`` (its
    first captured version, else when its open walk started). ``open_walk``: a walk of it
    is cut and open (``refresh``: a refresh, during which the root follows no feed).
    ``terminal``: a terminal reason (``not_visible``, ``source_error:http_403``). Names:
    the planned library's site and library (none for a named target); never a path or a
    file. None when the store cannot be read."""
    import sqlite3
    path = Path(state_dir) / STORE_DIR / DB_FILE
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            rows = conn.execute(
                "SELECT r.drive_id, r.root_path, r.status, r.reason, w.walked_at, c.read_at, "
                "p.started_at, p.position, l.site_name, l.library_name, l.personal "
                "FROM roots r LEFT JOIN root_walks w USING (drive_id, root_path) "
                "LEFT JOIN root_cursors c USING (drive_id, root_path) "
                "LEFT JOIN walk_positions p USING (drive_id, root_path) "
                "LEFT JOIN planned_libraries l USING (drive_id)").fetchall()
            out = []
            for (drive_id, root, status, reason, walked, read_at, started, position, site,
                 library, personal) in rows:
                first = None
                if walked is None:
                    first = conn.execute(
                        "SELECT min(recorded_at) FROM items WHERE drive_id = ? AND "
                        "root_path = ?", (drive_id, root)).fetchone()[0] or started
                refresh = bool(json.loads(position).get("refresh")) if position else False
                out.append({"status": status, "terminal": bool(terminal_reason(reason)),
                            "walked_at": walked,
                            "current_at": read_at if walked is not None else None,
                            "first_seen": first,
                            "open_walk": None if started is None else {
                                "started_at": started, "refresh": refresh},
                            "site": site, "library": library,
                            "personal": None if personal is None else bool(personal)})
            return out
        finally:
            conn.close()
    except (sqlite3.Error, ValueError):
        return None


def budget_cut_causes(run: Mapping[str, Any]) -> dict[str, dict[str, int]]:
    """Every root the time budget cut (reason ``time_budget``) by its root class
    (``personal``: a discovered OneDrive library, ``site``: a discovered site library,
    ``named``: a scope target) and its typed cause: ``unreached`` (deferred, nothing of it
    read this run), ``start_cut`` (its walk began but the budget ended before it listed
    any folder, so no position is kept and the next run walks it from the start),
    ``walk_cut`` (walked, its walk position kept: the budget ended before it listed
    everything), ``finish_cut`` (listed everything, the budget ended while reconciling
    it). The causes are exhaustive: the counts sum to ``roots_budget_cut``."""
    out: dict[str, dict[str, int]] = {}
    for target in run["targets"]:
        kind = ("named" if not target.get("discovered")
                else "personal" if target.get("personal") else "site")
        for root in target["roots"]:
            if TIME_BUDGET not in _root_reasons(root):
                continue
            if root.get("round") is None:
                cause = "unreached"
            elif root.get("walk_position") is not None:
                cause = "walk_cut"
            elif (root.get("round") == "full"
                  and not (root.get("counts") or {}).get("folders_listed")):
                cause = "start_cut"
            else:
                cause = "finish_cut"
            row = out.setdefault(kind, {c: 0 for c in BUDGET_CUT_CAUSES})
            row[cause] += 1
    return dict(sorted(out.items()))


def registry_site_outcomes(run: Mapping[str, Any], names: Sequence[str]
                           ) -> dict[str, Any]:
    """Every one of ``names`` (registry site names, matched case-insensitively) by the
    run's outcome for that site, and ``reasons``: the typed reason of each one not
    captured (the first of its gaps, by name):

    * ``captured``: its libraries listed whole and every library of it the run planned
      walked to the end (an incomplete source at most);
    * ``partial``: one library of it walked to the end, another cut by the time budget
      (``time_budget``): never credited as captured;
    * ``unexercised``: nothing of it walked: every planned library cut by the time
      budget (``time_budget``), none planned (``no_library_planned``), the site left out
      by the scope (``site_excluded``) or on another host (``other_host``);
    * ``failed``: a library of it with a walk gap (that gap, e.g. ``not_visible``), its
      libraries not listed whole or one refused (``library_listing_failed``), or the
      discovery did not list the site (``not_listed``; ``discovery_incomplete`` when the
      site listing itself failed or was cut).

    Without a discovery (a scope of named targets only) nothing is named."""
    out: dict[str, Any] = {"captured": [], "partial": [], "unexercised": [], "failed": [],
                           "reasons": {}}
    discovery = run.get("discovery")
    if discovery is None:
        return out
    seen: dict[str, str] = {}
    for name, state in discovery["sites"].items():   # a site on this host wins a name
        if state != "other_host" or str(name or "").casefold() not in seen:
            seen[str(name or "").casefold()] = state
    roots: dict[str, list[set[str]]] = {}
    for target in run["targets"]:
        if target.get("discovered"):
            roots.setdefault(str(target.get("site") or "").casefold(), []).extend(
                _root_reasons(r) for r in target["roots"])
    for name in sorted(set(names)):
        key = name.casefold()
        state, reasons = seen.get(key), roots.get(key, [])
        gaps = sorted({g for r in reasons for g in r - {TIME_BUDGET} - INCOMPLETE_SOURCE})
        walked = sum(1 for r in reasons if not r - INCOMPLETE_SOURCE)
        if state is None:
            outcome, why = "failed", ("not_listed" if discovery.get("sites_complete")
                                      else "discovery_incomplete")
        elif state in ("excluded", "other_host"):
            outcome, why = "unexercised", "site_excluded" if state == "excluded" else state
        elif gaps:
            outcome, why = "failed", gaps[0]
        elif state == "failed":
            outcome, why = "failed", "library_listing_failed"
        elif state == "locked":
            outcome, why = "failed", "site_locked"
        elif not reasons:
            outcome, why = "unexercised", "no_library_planned"
        elif walked == len(reasons):
            outcome, why = "captured", None
        else:
            outcome, why = ("partial" if walked else "unexercised"), TIME_BUDGET
        out[outcome].append(name)
        if why is not None:
            out["reasons"][name] = why
    return out


def registry_site_readback(run: Mapping[str, Any], names: Sequence[str],
                           outcomes: Mapping[str, Any], store: SharePointCaptureStore,
                           actor: Actor, audience: LiveSourceAudience) -> dict[str, Any]:
    """Counts only, per registry site name (names the registry already commits): the
    ``libraries`` the run planned, ``items_read`` (current files the capture actor holds
    in them), ``withheld`` (items the listings withheld from it this run), ``items_listed``
    (the two together) and, when nothing was read, the typed ``reason``:

    * ``no_access``: a library or its listing refused the capture principal, or the
      listings withheld every item;
    * ``empty_site``: its libraries were walked and held no file;
    * ``not_in_scope``: the site was not listed, was excluded, is on another host or has
      no library planned;
    * ``not_walked``: the time budget reached none of its libraries;
    * ``source_error``: another walk gap stopped it.

    ``outcomes`` is :func:`registry_site_outcomes` of the same run."""
    current = {r["drive_id"]: r["current_files"]
               for r in store.completeness(actor, audience)["roots"]}
    drives: dict[str, list[tuple[str, list[dict[str, Any]]]]] = {}
    for target in run["targets"]:
        if target.get("discovered"):
            drives.setdefault(str(target.get("site") or "").casefold(), []).append(
                (target["drive_id"], target["roots"]))
    out: dict[str, Any] = {}
    for name in sorted(set(names)):
        planned = drives.get(name.casefold(), [])
        read = sum(current.get(drive_id, 0) for drive_id, _roots in planned)
        withheld = sum(r["counts"]["withheld"] for _d, roots in planned for r in roots)
        why = outcomes["reasons"].get(name)
        reason = None
        if not read:
            if withheld or why in NO_ACCESS_GAPS or why == "library_listing_failed":
                reason = "no_access"
            elif why == TIME_BUDGET:
                reason = "not_walked"
            elif why in (None, "no_library_planned") and planned:
                reason = "empty_site"
            elif why in (None, "site_excluded", "other_host", "not_listed",
                         "discovery_incomplete", "no_library_planned"):
                reason = "not_in_scope"
            else:
                reason = "source_error"
        out[name] = {"libraries": len(planned), "items_listed": read + withheld,
                     "items_read": read, "withheld": withheld, "reason": reason}
    return out


def _progress_marks(store: SharePointCaptureStore, actor: Actor,
                    audience: LiveSourceAudience) -> dict[str, Any]:
    """The store's estate progress marks: ``complete``, the capture actor's complete
    roots (``summary.roots_complete``), and ``visited``, every (drive id, root) some walk
    has reached: one walk of it ended (complete or with a gap) or holds a position. A
    root only deferred so far (``time_budget``, nothing read) is not visited."""
    visited = set()
    for row in store.db.execute("SELECT drive_id, root_path, status, reason, "
                                "rounds_complete FROM roots"):
        root = (row["drive_id"], row["root_path"])
        if (row["rounds_complete"] or row["reason"] not in (None, TIME_BUDGET)
                or row["status"] == "complete"
                or store.walk_position(*root) is not None):
            visited.add(root)
    return {"visited": visited,
            "complete": sum(1 for r in store.completeness(actor, audience)["roots"]
                            if r["complete"])}


def _walk_ages(store: SharePointCaptureStore, roots: Sequence[tuple[str, str]],
               hours: int) -> dict[str, Any]:
    """The roots by the age of their last full walk that listed everything
    (``full_walk_age``: ``fresh`` younger than ``hours``, ``due`` up to ``STALE_HOURS``,
    ``stale`` older, ``never``), and the oldest age in hours (None: none walked)."""
    bands = {"fresh": 0, "due": 0, "stale": 0, "never": 0}
    ages = [store.full_walk_age(*root)["age_hours"] for root in roots]
    for age in ages:
        bands["never" if age is None else "fresh" if age < hours
              else "due" if age < STALE_HOURS else "stale"] += 1
    walked = [age for age in ages if age is not None]
    return {"full_walk_age": bands, "full_walk_age_max_hours": max(walked, default=None)}


def carried_estate(store: SharePointCaptureStore, actor: Actor, audience: LiveSourceAudience,
                   planned: Sequence[tuple[str, str]]) -> dict[str, Any]:
    """The estate judged across runs, not by one:
    of the planned roots, ``roots_complete`` are complete for ``actor`` (a
    full walk listed everything and every current file's bytes are captured) with their
    last full walk younger than ``STALE_HOURS`` (a due refresh inside that window keeps
    serving its complete state; one older is ``roots_stale``), ``roots_unvisited`` no walk
    has reached, ``roots_incomplete`` visited but not complete. ``complete`` only when
    roots are planned and every one is complete and not stale: one unvisited, stale or
    incomplete root fails it. Counts and a boolean only."""
    rows = {(r["drive_id"], r["root"]): r for r in store.completeness(actor, audience)["roots"]}
    marks = _progress_marks(store, actor, audience)["visited"]
    complete = stale = unvisited = incomplete = 0
    for root in planned:
        row = rows.get(root)
        if root not in marks:
            unvisited += 1
        elif row is None or not row["complete"]:
            incomplete += 1
        elif row["age_hours"] is None or row["age_hours"] >= STALE_HOURS:
            stale += 1
        else:
            complete += 1
    return {"roots_planned": len(planned), "roots_complete": complete,
            "roots_unvisited": unvisited, "roots_incomplete": incomplete,
            "roots_stale": stale,
            "complete": bool(planned) and complete == len(planned)}


def run_cli(args: argparse.Namespace, *, environ: Mapping[str, str] | None = None,
            sender: Any = None, sleep: Callable[[float], None] | None = None,
            monotonic: Callable[[], float] = time.monotonic,
            retry_first: Callable[[Mapping[str, Any]], bool] | None = None) -> dict[str, Any]:
    """Capture ``--runs`` times, then read the store back as the capture actor, as a
    withheld actor and as a folder-only actor (:func:`folder_only_audience`). Prints
    counts, booleans and enums only. ``retry_first``: the degraded versions whose bytes
    each run retries before walking (:meth:`SharePointCapture._retry_first`; reported as
    ``retried_first``, the bytes it recovered)."""

    from .graph_read import SharePointReader, SharePointSites, build_graph, resolve_site_drive
    from .live_source_guard import BoundedBackoff, sharepoint_host_from_env

    if isinstance(args.runs, bool) or not 1 <= args.runs <= 5:
        raise ValueError("runs must be 1..5")
    state_name = getattr(args, "state_name", None)
    if state_name is not None and args.state_dir is not None:
        raise ValueError("state_name_with_state_dir")
    if state_name is not None and STATE_NAME.fullmatch(str(state_name)) is None:
        raise ValueError("state_name_invalid")
    scope = CaptureScope.from_file(args.scope)
    audience = LiveSourceAudience.from_file(args.live_audience)
    registry = getattr(args, "registry", None)
    registry_sites = None if registry is None else registry_site_names(registry)
    env = os.environ if environ is None else environ
    state_base = None
    if args.state_dir is None:
        state_dir, base, state_base = (
            state_name_dir(env, state_name, injected=sender is not None)
            if state_name is not None else
            check_state_dir(env, CHECK_STATE[-1], injected=sender is not None))
        assert_outside_git(state_dir)
        # The directories it makes below the host's state base: 0700.
        for n in range(1, len(state_dir.relative_to(base).parts) + 1):
            base.joinpath(*state_dir.relative_to(base).parts[:n]).mkdir(
                mode=0o700, parents=True, exist_ok=True)
    else:
        state_dir = Path(args.state_dir).expanduser()
    carried = store_exists(state_dir)
    store = SharePointCaptureStore(state_dir, max_store_bytes=MAX_STORE_BYTES if
                                   args.max_store_bytes is None else args.max_store_bytes)
    try:
        api, transport = build_graph(environ, sender=sender, retry=BoundedBackoff(
            sleep=sleep or time.sleep, budget_seconds=60))
        host = sharepoint_host_from_env(environ)
        readers: dict[str, Any] = {}

        def reader_for(drive_id: str) -> Any:
            if drive_id not in readers:
                readers[drive_id] = SharePointReader(api, audience, drive_id,
                                                     transport=transport,
                                                     read_permissions=True,
                                                     max_acl_reads=MAX_ACL_READS)
            return readers[drive_id]

        def site_drive(name: str) -> str:
            if host is None:
                raise ValueError("site_host_unconfigured")
            return resolve_site_drive(api, host, name)

        actor = Actor(audience.tenant, frozenset({args.principal}), "restricted")
        withheld = Actor(audience.tenant, frozenset({args.withheld_principal}), "restricted")
        most = getattr(args, "read_width", None)
        if most is None:
            most = 1 if transport.sender_injected else MOST_READS
        reads = (ReadWidth.inline() if most == 1 else ReadWidth(
            most=most, start=min(most, START_READS), throttled=transport.throttled_total))
        # roots walked at once: as many as the reads allow (one at a time with an injected
        # sender or inline reads, as before)
        walk_width = getattr(args, "walk_width", None)
        if walk_width is None:
            walk_width = 1 if most == 1 else MOST_WALKS
        capture = SharePointCapture(store, reader_for, actor, site_drive=site_drive,
                                    estate=None if host is None else SharePointSites(api, host),
                                    max_content_bytes=scope.max_content_bytes,
                                    budget_seconds=getattr(args, "budget_seconds", None),
                                    monotonic=monotonic, sleep=sleep or time.sleep,
                                    read_content=getattr(args, "read_content", True),
                                    extraction_processes=True, reads=reads,
                                    walk_width=walk_width)
        capture.retry_first = retry_first
        if getattr(args, "named_originals", False):
            from integrations.case_original_receipts import sharepoint_items
            capture.named_items = sharepoint_items(state_dir)
        before = _progress_marks(store, actor, audience)
        started_at = store.now()   # a version recorded from here on is new to this run
        from . import drain
        raw_runs: list[dict[str, Any]] = []
        for _n in range(args.runs):
            raw_runs.append(capture.run(scope))
            if drain.requested():
                break
        runs = [_report_run(n, run) for n, run in enumerate(raw_runs, 1)]

        def drained() -> dict[str, Any] | None:
            """The runs' report without the self-check, once a drain is requested (the
            ingest host's SIGTERM): the store-wide self-check below takes minutes on the
            estate store (~80-140 s live, 11-19), past the host's drain bound, so a drained
            run used to be killed in it and its walk never recorded (11-19: a 2 h walk,
            2:10-4:08 AM ET). Checked before and between its steps."""
            if not drain.requested():
                return None
            report = {"check": "capture.sharepoint", "drained": True,
                      "self_check": "skipped_drained",
                      "evidence_label": "injected-transport" if transport.sender_injected
                      else "live-read",
                      "read_only_guard": "GET-only; token POST only",
                      "runs": runs,
                      "incomplete_scope": (named := incomplete_scope(
                          raw_runs[-1], scope,
                          persisted=carried and getattr(args, "state_kept", None)
                          is not False)),
                      "blocked_upstream": blocked_scope(
                          named, (raw_runs[-1].get("discovery") or {}).get("gaps") or [],
                          carried=carried and getattr(args, "state_kept", None)
                          is not False),
                      "requests_sent": transport.requests_sent,
                      "request_mix": transport.request_mix(),
            "read_width": {"most": reads.most, "widest": reads.widest,
                           "narrowed": reads.narrowed},
            "walk_width": capture.walk_width,
                      "throttle_hold": capture.throttle_hold,
                      "retry_after_waits": capture.retry_after_waits,
                      "retry_after_seconds": round(capture.retry_after_seconds, 1),
                      "operations_read": sorted(transport.operations_read),
                      "ok": False}
            if retry_first is not None:
                report["retried_first"] = capture.first_counts["contents_recovered"]
            return report

        if (cut := drained()) is not None:
            return cut
        # Offline resolution of what was captured (no source read).
        index = store.index(actor, audience, limit=INDEX_LIMIT)
        # The offline self-check resolves (as three actors) and re-hashes each handle it
        # checks: over a whole estate store (57k files live) that ran past the host's grace
        # every cycle (child_timeout, live 2026-11-01 20:00Z: the walk ended at its budget,
        # the process was killed in this loop), so a caller may sample it.
        # Every version this run recorded is checked; only unchanged ones are sampled.
        fresh = [i for i in index["items"] if (i.get("recorded_at") or "") >= started_at]
        unchanged = [i for i in index["items"] if (i.get("recorded_at") or "") < started_at]
        sampled = _spread(unchanged, getattr(args, "verify_sample", None))
        checked = fresh + sampled
        # the capture's own integrity (every version resolves offline), not what the
        # people exclusion serves: carried mail is decided at read (DOC-008)
        if (cut := drained()) is not None:
            return cut
        resolved = sum(1 for item in checked
                       if store.resolve(item["l1_handle"], actor, audience) is not None)
        if (cut := drained()) is not None:
            return cut
        pinned = [i for i in checked if i["content_sha256"]]
        verified, failed_bytes = 0, {}
        for i in pinned:
            # Pinned bytes that fail the re-hash (or are gone, or fail any other way) are
            # a typed count, never a crash.
            try:
                verified += store.original_verified(
                    f"{i['l1_handle']}#sha256={i['content_sha256']}", actor, audience)
            except Exception as exc:   # noqa: BLE001 - each failure is counted by type
                code = (exc.code if isinstance(exc, CaptureError) else "blob_unreadable"
                        if isinstance(exc, OSError) else "unexpected:" + type(exc).__name__)
                failed_bytes[code] = failed_bytes.get(code, 0) + 1
        if (cut := drained()) is not None:
            return cut
        hidden_index = store.index(withheld, audience, limit=INDEX_LIMIT)
        hidden_counts = store.counts(withheld, audience)
        hidden_roots = store.completeness(withheld, audience)["roots"]
        hidden_resolved = sum(1 for item in checked
                              if store.resolve(item["l1_handle"], withheld, audience)
                              is not None)
        walked = [(r["drive_id"], r["root_path"]) for r in store.db.execute(
            "SELECT drive_id, root_path FROM roots ORDER BY drive_id, root_path")]
        folder_principal = getattr(args, "folder_only_principal",
                                   "staff:sharepoint-folder-only")
        folder_actor = Actor(audience.tenant, frozenset({folder_principal}), "restricted")
        folder_audience = folder_only_audience(audience, folder_principal, walked)
        folder_rows = store.index(folder_actor, folder_audience, limit=INDEX_LIMIT)["items"]
        folder_resolved = sum(1 for item in checked
                              if store.resolve(item["l1_handle"], folder_actor,
                                               folder_audience) is not None)
        if (cut := drained()) is not None:
            return cut
        counts = store.counts(actor, audience)
        completeness = store.completeness(actor, audience)
        if (cut := drained()) is not None:
            return cut
        last = runs[-1]
        report = {
            "check": "capture.sharepoint",
            "evidence_label": "injected-transport" if transport.sender_injected
            else "live-read",
            "read_only_guard": "GET-only; token POST only",
            "storage": {"outside_git_tree": True,
                        "under_state_dir": Path(store.root).parent == state_dir.resolve(),
                        # Kept across runs in the host's state directory (no --state-dir),
                        # and carried: the store existed before this invocation.
                        "host_state": args.state_dir is None, "carried": carried,
                        # Which host state base (capture_mail.check_state_dir): only
                        # workbench_state_dir is kept between the verifier's daily runs.
                        "state_base": state_base},
            "runs": runs,
            # What the last run left incomplete, by scope target and root, typed (module
            # docstring, Scope not finished); [] only when every scope root is complete.
            "incomplete_scope": (named := incomplete_scope(
                raw_runs[-1], scope,
                persisted=carried and getattr(args, "state_kept", None) is not False)),
            "blocked_upstream": blocked_scope(
                named, (raw_runs[-1].get("discovery") or {}).get("gaps") or [],
                carried=carried and getattr(args, "state_kept", None) is not False),
            "summary": {"roots": len(completeness["roots"]),
                        "roots_complete": sum(1 for r in completeness["roots"]
                                              if r["complete"]),
                        "files_current": counts["files_current"],
                        "versions": counts["versions"],
                        "contents_captured": counts["contents_captured"],
                        # Content a metadata-only capture (read_content False) skipped.
                        "contents_skipped": counts["contents_skipped"],
                        "roots_metadata_complete": sum(1 for r in completeness["roots"]
                                                       if r["metadata_complete"]),
                        "texts_extracted": counts["texts_extracted"],
                        "texts_ocr": counts["texts_ocr"],
                        "texts_ocr_unavailable": counts["texts_ocr_unavailable"],
                        "content_exceeds_cap": sum(r["content_exceeds_cap"]
                                                   for r in completeness["roots"]),
                        "content_unavailable": sum(r["content_unavailable"]
                                                   for r in completeness["roots"]),
                        # New versions written by the last re-walk (unchanged files keep
                        # their version; None after a single run).
                        "rewalk_versions_new": sum(
                            r["counts"]["versions_new"] for t in last["targets"]
                            for r in t["roots"]) if len(runs) > 1 else None,
                        "store_bytes": store.store_bytes(),
                        "store_full": store.store_full()},
            # Over a truncated index (more than INDEX_LIMIT current files) the counts are
            # a lower bound: index_truncated, and the check is never ok.
            "resolve_check": {"index_truncated": index["truncated"] is not False,
                              "handles_checked": len(checked),
                              "handles_indexed": len(index["items"]),
                              "handles_new_checked": len(fresh),
                              # True: unchanged handles were sampled (--verify-sample), so
                              # ok is no check of every handle
                              "sampled": len(sampled) < len(unchanged),
                              "resolved_offline": resolved,
                              "contents_checked": len(pinned),
                              "content_bytes_verified": verified,
                              "content_bytes_failed": failed_bytes},
            "leak_check": {"withheld_actor_roots": len(hidden_roots),
                           "withheld_actor_rows": len(hidden_index["items"]),
                           "withheld_actor_counts": sum(hidden_counts.values()),
                           "withheld_actor_resolved": hidden_resolved,
                           "folder_only_actor_rows": len(folder_rows),
                           "folder_only_actor_counts": sum(
                               store.counts(folder_actor, folder_audience).values()),
                           "folder_only_actor_resolved": folder_resolved},
            # The ontology relation (source family sharepoint) this run holds records of.
            "relations": ({"driveItems": counts["files_current"]}
                          if counts["files_current"] else {}),
            "requests_sent": transport.requests_sent,
            "request_mix": transport.request_mix(),
            "read_width": {"most": reads.most, "widest": reads.widest,
                           "narrowed": reads.narrowed},
            "walk_width": capture.walk_width,
            "throttle_hold": capture.throttle_hold,
            # Throttled reads read again once after the source's own Retry-After wait.
            "retry_after_waits": capture.retry_after_waits,
            "retry_after_seconds": round(capture.retry_after_seconds, 1),
            # The Graph reads it made (grammar operations): the endpoints a pass evaluates.
            "operations_read": sorted(transport.operations_read),
        }
        if retry_first is not None:
            report["retried_first"] = capture.first_counts["contents_recovered"]
        if getattr(args, "named_originals", False):
            # How many of the named items the store holds as current now (a count only).
            report["named_items_held"] = sum(
                1 for drive_id, item_id in set(map(tuple, capture.named_items))
                if (row := store.current(drive_id, item_id)) is not None
                and row["removed_reason"] is None)
        if scope.discover is None:
            settled = bool(last["complete"] and report["summary"]["roots"]
                           and report["summary"]["roots_complete"]
                           == report["summary"]["roots"])
        else:
            # The estate outlasts one check's wall time: a root the time budget cut is
            # reported partial (summary.roots_complete < summary.roots, estate
            # .roots_budget_cut), never as read. So is a root walked to the end whose
            # source withheld some files' bytes (estate.roots_incomplete_source; the files'
            # metadata and permissions are captured, their bytes retried every run). Every
            # reason is named (estate.root_gaps, estate.contents_unavailable by detail); any
            # other gap fails the check (estate.roots_other_gaps).
            reasons = [_root_reasons(r) for t in last["targets"] for r in t["roots"]]
            gaps = [r - {TIME_BUDGET} for r in reasons]
            named: dict[str, int] = {}
            for reason in sorted(x for r in gaps for x in r):
                named[reason] = named.get(reason, 0) + 1
            if (cut := drained()) is not None:
                return cut
            unavailable: dict[str, int] = {}
            for row in store._visible_rows(actor, audience):
                if str(row["content_status"]).startswith(_UNAVAILABLE):
                    detail = row["content_status"][len(_UNAVAILABLE):]
                    unavailable[detail] = unavailable.get(detail, 0) + 1
            if (cut := drained()) is not None:
                return cut
            after = _progress_marks(store, actor, audience)
            planned = capture.planned
            if (cut := drained()) is not None:
                return cut
            judged = carried_estate(store, actor, audience, planned)
            if (cut := drained()) is not None:
                return cut
            unvisited_before = sum(1 for root in planned if root not in before["visited"])
            unvisited = sum(1 for root in planned if root not in after["visited"])
            report["estate"] = {**last["discovery"]["counts"],
                                "discovery_complete": all(r["discovery"]["complete"]
                                                          for r in runs),
                                "roots_budget_cut": sum(1 for r in reasons if TIME_BUDGET in r),
                                # Each cut root's typed cause by root class
                                # (:func:`budget_cut_causes`).
                                "roots_budget_cut_by": budget_cut_causes(raw_runs[-1]),
                                "roots_incomplete_source": sum(
                                    1 for r in gaps if r and r <= INCOMPLETE_SOURCE),
                                "roots_other_gaps": sum(1 for r in gaps
                                                        if r - INCOMPLETE_SOURCE),
                                "root_gaps": dict(sorted(named.items())),
                                "contents_unavailable": dict(sorted(unavailable.items())),
                                # How old each planned root's captured state is
                                # (counts by band, module docstring, Refresh walks).
                                **_walk_ages(store, capture.planned, scope.full_walk_hours),
                                # Complete roots whose due full walk (a refresh) the time
                                # budget cut: they keep their state and resume next run.
                                "roots_refresh_cut": sum(
                                    1 for t in raw_runs[-1]["targets"] for r in t["roots"]
                                    if r.get("walk_position") is not None
                                    and TIME_BUDGET not in _root_reasons(r)),
                                # The estate judged across runs (:func:`carried_estate`).
                                "carried": judged,
                                # Across invocations on the host state (module docstring,
                                # Estate progress): complete roots never fewer, roots no
                                # walk has reached fewer each run until none is left.
                                "progress": {
                                    "carried": carried,
                                    "roots_complete_before": before["complete"],
                                    "roots_complete": after["complete"],
                                    "roots_complete_not_falling":
                                        after["complete"] >= before["complete"],
                                    "roots_unvisited_before": unvisited_before,
                                    "roots_unvisited": unvisited,
                                    "roots_unvisited_falling": (unvisited < unvisited_before
                                                                or unvisited == 0)}}
            if (cut := drained()) is not None:
                return cut
            if registry_sites is not None:
                report["registry_sites"] = registry_site_outcomes(raw_runs[-1],
                                                                  registry_sites)
                readback = registry_site_readback(raw_runs[-1], registry_sites,
                                                  report["registry_sites"], store, actor,
                                                  audience)
                credit_readback(report["registry_sites"], readback)
                report["registry_sites"]["readback"] = readback
            settled = bool(report["estate"]["discovery_complete"]
                           and all(t["roots"] for t in last["targets"])
                           and not report["estate"]["roots_other_gaps"]
                           and report["summary"]["roots_complete"])
        sound = bool(not report["resolve_check"]["index_truncated"]
                     and resolved == len(checked) and verified == len(pinned)
                     and not any(report["leak_check"].values()))
        report["ok"] = bool(settled and sound)
        if not sound:   # blocked only while the scope is the whole failure
            report["blocked_upstream"] = []
        return report
    finally:
        store.close()


# ------------------------------------------------------------------ compact (one-time)

def compact_cli(argv: Sequence[str] | None = None) -> int:
    """``python3 -m integrations.capture_sharepoint compact --state-dir D``: compact a
    store captured before compact storage (:meth:`SharePointCaptureStore.compact`),
    holding the host's cycle lock (``<D>/host/cycle.lock``) so no capture runs beside it.
    Prints counts and bytes only."""
    from .capture_mail import _locked

    parser = argparse.ArgumentParser(prog="python3 -m integrations.capture_sharepoint compact",
                                     description=compact_cli.__doc__.splitlines()[0])
    parser.add_argument("--state-dir", required=True,
                        help="Workbench state directory holding sharepoint-capture/")
    parser.add_argument("--no-vacuum", action="store_true",
                        help="compress and drop only; leave the SQLite file as it is")
    parser.add_argument("--defer-ocr", action="store_true",
                        help="also drop the bytes of scans whose OCR is pending (status "
                             "ocr_deferred; a later walk re-fetches and OCR-reads them)")
    parser.add_argument("--compress-originals", action="store_true",
                        help="only store the kept originals zlib-compressed "
                             "(SharePointCaptureStore.compress_originals); no drop, no vacuum")
    parser.add_argument("--max-seconds", type=float, default=None,
                        help="with --compress-originals: stop after this long (resumable)")
    args = parser.parse_args(argv)
    if args.compress_originals:
        return _locked(args.state_dir, lambda store: store.compress_originals(
            max_seconds=args.max_seconds),
            open_store=lambda state: SharePointCaptureStore(state, max_store_bytes=None),
            exists=store_exists, missing="sharepoint_capture_missing")
    return _locked(args.state_dir, lambda store: store.compact(
        vacuum=not args.no_vacuum, defer_ocr=args.defer_ocr),
        open_store=lambda state: SharePointCaptureStore(state, max_store_bytes=None),
        exists=store_exists, missing="sharepoint_capture_missing")


def main(argv: Sequence[str] | None = None) -> int:
    import sys

    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["compact"]:
        return compact_cli(argv[1:])
    print("usage: python3 -m integrations.capture_sharepoint compact --state-dir D "
          "[--no-vacuum] [--defer-ocr]\n(capture runs: python3 -m integrations.graph_read "
          "sharepoint-capture ...)")
    return 2


__all__ = ["ABSENT", "CAPTURE_PRINCIPAL", "CaptureScope", "CaptureTarget", "DISCOVERY_COUNTS",
           "CONTENT_NOT_READ", "CONTENT_SKIPPED", "EXCEEDS_CAP", "MAX_STORE_BYTES", "PRUNED",
           "FOLDER_COUNTS", "MOVED_OUT", "OCR_FAILED", "OCR_UNAVAILABLE", "SHAREPOINT_KIND",
           "SharePointCapture", "SharePointCaptureStore", "TEXT_OCR", "add_cli_arguments",
           "compact_cli", "folder_only_audience", "main", "run_cli", "store_exists",
           "version_handle"]


if __name__ == "__main__":
    raise SystemExit(main())


class ReadAhead:
    """What :meth:`SharePointCaptureStore.resolve` reads of many version handles, read in
    a few statements for one tool call: each handle's latest captured row (``_latest``),
    each item's latest version (``_item_latest``), and per drive and root its class and
    walk state (``drive_class``, ``full_walk_age``) once. The same rows the per-handle
    reads take, only fewer statements; a handle not read ahead is read alone. Kept for
    one call only (the capture changes between calls)."""

    def __init__(self, store: "SharePointCaptureStore") -> None:
        self.store = store
        self._latest: dict[str, Any] = {}
        self._items: dict[tuple[str, str], Any] = {}
        self._classes: dict[str, str | None] = {}
        self._walks: dict[tuple[str, str], dict[str, Any]] = {}

    def read(self, handles: Iterable[str]) -> None:
        """Read the rows of ``handles`` (plain version handles; others are left alone)
        not read yet, 900 per statement."""
        todo = [h for h in dict.fromkeys(handles) if isinstance(h, str)
                and h.startswith(SCHEME + "://") and "#" not in h and h not in self._latest]
        db = self.store.db
        for at in range(0, len(todo), 900):
            chunk = todo[at:at + 900]
            found = {row["l1_handle"]: row for row in db.execute(
                "SELECT * FROM items WHERE version_id IN (SELECT MAX(version_id) FROM items "
                "WHERE l1_handle IN (SELECT value FROM json_each(?)) GROUP BY l1_handle)",
                (json.dumps(chunk),))}
            for handle in chunk:
                self._latest[handle] = found.get(handle)
            pairs = sorted({(row["drive_id"], row["item_id"]) for row in found.values()}
                           - set(self._items))
            if pairs:
                for row in db.execute(
                        "SELECT version_id, resources, source_acl, removed_reason, drive_id, "
                        "item_id FROM items WHERE version_id IN (SELECT MAX(i.version_id) "
                        "FROM json_each(?) p JOIN items i ON i.drive_id = "
                        "json_extract(p.value, '$[0]') AND i.item_id = "
                        "json_extract(p.value, '$[1]') GROUP BY i.drive_id, i.item_id)",
                        (json.dumps(pairs),)):
                    self._items[(row["drive_id"], row["item_id"])] = row

    def latest(self, handle: str) -> Any:
        if handle in self._latest:
            return self._latest[handle]
        return self.store._latest(handle)

    def item_latest(self, row: Mapping[str, Any]) -> Any:
        found = self._items.get((row["drive_id"], row["item_id"]))
        return found if found is not None else self.store._item_latest(row)

    def drive_class(self, drive_id: str) -> str | None:
        if drive_id not in self._classes:
            self._classes[drive_id] = self.store.drive_class(drive_id)
        return self._classes[drive_id]

    def full_walk_age(self, drive_id: str, root_path: str) -> dict[str, Any]:
        key = (drive_id, root_path)
        if key not in self._walks:
            self._walks[key] = self.store.full_walk_age(drive_id, root_path)
        return dict(self._walks[key])
