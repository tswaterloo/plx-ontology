"""A SharePoint root's change feed applied (``capture_sharepoint`` module docstring,
Incremental), its folder changes included.

Folder changes. A new folder under a walked one (created, or moved in: the feed lists it
without its descendants), a walked folder renamed, moved or re-shared, a walked folder
deleted and a captured file moved out of the walked folders are settled by walking only
the folders they touched, never the whole library (live 12-16: five libraries whose
feeds met one such change were 10-15 days behind while their full walks re-read up to
26,325 files' permissions, the feed frozen until each ended). Each folder to list is
listed again by its item id where it is now, with every folder under it, exactly as a
walk lists (every child's permissions read, every new version captured, every folder
recorded with its path, parent and depth); then what was captured under the old path of
a moved or renamed folder (or at a moved-out file's path) and not seen again is
reconciled there as a walk's reconcile does (asked where it is now: still under the
root, captured there; elsewhere, moved out of scope; gone, absent), and what lay under a
deleted folder is absent. The follow applies the feed's file changes at once; the
folders are settled in the run's walks, as a walk of their own with a walk's fair share
of the budget (``capture_sharepoint`` module docstring, Scheduling), and only then does
the root's feed position move on; the root stays complete throughout. A settlement the
run's budget does not reach keeps the feed position, so the next run's follow finds the
change again. When the folders cannot all be listed to their ends without a gap (a child
withheld or unreadable, a depth bound, a source error) within that share, nothing is
reconciled and the root walks in full, as before.
"""

from __future__ import annotations

from collections import deque
from typing import Any, Mapping, Sequence

from .capture_mail_scope import CaptureError
from .capture_sharepoint import (ABSENT, FOLLOW_OPEN, LIST_MAX_ITEMS, LIST_MAX_PAGES,
                                 LIST_PAGE_SIZE, _depth_below,
                                 _Extraction, _Fetched, _new_counts)
from .capture_sharepoint_scope import _in_root, _under
from .live_source_guard import NotVisible, SourceNotFound, SourceUnavailable


def follow(capture: Any, reader: Any, drive_id: str, root: str, changes: Sequence[Mapping],
           *, reread_since: str | None = None, during_refresh: bool = False,
           max_depth: int | None = None) -> dict[str, Any] | None:
    """Apply the drive's change-feed entries to one root whose last full walk was complete
    (``capture_sharepoint`` module docstring, Incremental). ``reread_since``: its
    permission position is older than the bound, so an entry whose version is captured
    already is read again too, unless its permissions were read at or after this time
    (the first run of the re-read), after the changed entries (``capture_sharepoint``
    module docstring, Permission re-reads). A change to the folders themselves is
    settled by walking only the folders it touched (module docstring, Folder changes);
    ``None`` when that cannot settle it and the root needs a full walk instead
    (``max_depth``: the target's depth bound, which those folders keep too).
    ``during_refresh``: the root's refresh is open (``capture_sharepoint`` module
    docstring, Refresh walks): only new or changed files under the folders the refresh
    listed again are captured; whatever needs a walk is left to the refresh, and the
    root's state and feed position stay as they are (the replay after the refresh
    applies the rest)."""
    store = capture.store
    folders = store.walked_folders(drive_id, root)
    files: list[Mapping[str, Any]] = []
    rereads: list[Mapping[str, Any]] = []
    deleted: list[str] = []   # captured files of the root the feed says were deleted
    # Folder changes (module docstring, Folder changes): the folders to list again
    # by item id (new under a walked one, or a walked one moved, renamed or
    # re-shared), each with its parent; the paths whose captured contents left them
    # (a walked folder deleted, moved or renamed, a captured file moved out of the
    # walked folders); ``dropped``: those whose folder is deleted (nothing to ask).
    subtrees: dict[str, str | None] = {}
    moved: list[str] = []
    dropped: list[str] = []
    for change in changes:
        known = folders.get(change["id"])
        if known is not None:
            relocated = ((known["parent_id"] is not None
                          and change["parent_id"] != known["parent_id"])
                         or (change["name"] is not None and known["name"] is not None
                             and change["name"] != known["name"]))
            if change["deleted"] or relocated or change["shared_changed"]:
                if during_refresh:
                    continue
                if change["deleted"]:
                    dropped.append(known["path"])
                    continue
                if relocated:
                    moved.append(known["path"])
                subtrees[change["id"]] = change["parent_id"]
            continue
        current = store.current(drive_id, change["id"])
        in_root = current is not None and current["root_path"] == root
        if change["deleted"]:
            if in_root and not during_refresh:
                # A captured file deleted: items holds files only, and a walked
                # folder was settled above (a deleted entry may lack its file facet,
                # and a stored record keeps no kind: it is known by its item id). It
                # is gone from where it was, as the walk's
                # reconcile would say, hidden from every reader; the rest of the
                # feed still applies (live 12-01..16: one deletion froze a library's
                # feed until a full walk).
                deleted.append(change["id"])
            continue
        if change["kind"] == "folder" and change["parent_id"] in folders:
            if during_refresh:
                continue
            subtrees[change["id"]] = change["parent_id"]   # created or moved in
            continue
        if change["kind"] != "file":
            continue
        if change["parent_id"] in folders:
            parent = folders[change["parent_id"]]["path"]
            if (in_root and change["etag"] is not None
                    and change["etag"] == current["etag"]
                    and not change["shared_changed"]
                    and change["name"] in (None, current["path"].rsplit("/", 1)[1])
                    and current["path"].rsplit("/", 1)[0] == parent.rstrip("/")):
                if (reread_since is None
                        or current["last_seen_at"] >= reread_since):
                    continue  # applied already: this version is captured where it is
                rereads.append(change)   # its permissions may have changed unannotated
                continue
            files.append(change)
        elif in_root and not during_refresh:
            # Moved out of the walked folders: into a folder listed below, or out of
            # the root; where it is now is asked once the folders are walked.
            moved.append(current["path"])
    counts = _new_counts()
    counts["permissions_reread"] = len(rereads)
    files += rereads
    started = store.now()
    before = store.root_state(drive_id, root) or {}

    def walk_instead() -> None:
        # the feed cannot settle it after all: the root's state back as it was
        if not during_refresh:
            store.save_root(drive_id, root, status=before.get("status", "complete"),
                            reason=before.get("reason"))

    if not during_refresh:
        store.save_root(drive_id, root, status="in_progress", reason=FOLLOW_OPEN,
                        round_started_at=started)
    reasons: set[str] = set()
    cut = False
    try:
        for item_id in deleted:   # local writes, no source read: never cut
            counts[ABSENT] += store.remove_deleted(drive_id, item_id)
        for change in files:
            if capture._spent():
                # The root stays complete: its position is kept, and the next follow
                # passes over the entries applied here (their eTags are captured).
                cut = True
                break
            try:
                record = reader.get_item(capture.actor, change["id"])
            except (NotVisible, SourceNotFound, SourceUnavailable):
                if during_refresh:
                    continue
                walk_instead()
                return None   # withheld or gone since: the full walk records which
            if record.get("kind") != "file" or not _under(record["path"], root):
                if during_refresh:
                    continue
                walk_instead()
                return None
            counts["feed_changes"] += 1
            capture._capture_file(reader, drive_id, root, record, counts)
            capture._slice_moved = True   # its slice may cut it from here on
        if not cut and not capture._spent():
            # Versions an earlier reader could not read: a followed root is walked in
            # full only every ``full_walk_hours``, so they are read again here too.
            capture._reread_stale(drive_id, root, counts, reader=reader)
    except CaptureError as exc:
        if exc.code != "store_full":
            raise
        return {"reader": reader, "drive_id": drive_id, "root": root, "started": started,
                "reasons": {"store_full"}, "counts": counts, "round": "incremental",
                "why": None}
    walk = {"reader": reader, "drive_id": drive_id, "root": root, "started": started,
            "reasons": reasons, "counts": counts, "round": "incremental", "why": None,
            "cut": cut, "reread": reread_since is not None,
            "during_refresh": during_refresh}
    if not cut and (subtrees or moved or dropped):
        # Its folder changes are settled in the run's walks, with a walk's own share
        # (:func:`settle_folders`); until then the follow holds its feed position.
        walk.update(cut=True, folders={"subtrees": subtrees, "moved": moved,
                                       "dropped": dropped, "max_depth": max_depth})
    return walk


def settle_folders(capture: Any, reader: Any, drive_id: str, root: str,
                    subtrees: Mapping[str, str | None], moved: Sequence[str],
                    dropped: Sequence[str], started: str, counts: dict[str, int], *,
                    max_depth: int | None) -> bool:
    """A follow's folder changes settled (module docstring, Folder changes): each
    folder of ``subtrees`` (item id -> its parent's) listed again by its id with every
    folder under it, as a walk lists them (every child's permissions read, every new
    version captured, every folder recorded where it is now); then whatever was
    captured under a path of ``moved`` and not seen again since ``started`` is
    reconciled there as a walk's reconcile does (asked where it is now: still under
    the root, captured there; elsewhere, moved out of scope; gone, absent), and
    whatever was under a path of ``dropped`` (a deleted folder) is absent. Run as a walk
    of the run (``SharePointCapture._run``), within that walk's share of the budget.
    False, with nothing reconciled, when they could not all be listed to their ends
    without a gap within it: the root then walks in full, as before."""
    store = capture.store
    # Nothing of the walked folders is written until every listing ended: they are
    # recorded with the reconcile, in one transaction, so a process killed (or a
    # failure) before it leaves the follow to find the same changes next run.
    notes: list[tuple] = []
    queue: deque[tuple[str, str | None]] = deque(subtrees.items())
    listed: set[str] = set()
    capture._extraction = _Extraction(capture.extract_workers, capture._read_text)
    try:
        while queue:
            folder_id, parent_id = queue.popleft()
            if folder_id in listed:
                continue
            if capture._spent():
                return False
            held: set[str] = set()
            subfolders: list[tuple[str, str]] = []

            def each(item: dict[str, Any], *, prepared: _Fetched | None = None,
                     held: set[str] = held,
                     subfolders: list[tuple[str, str]] = subfolders) -> bool | None:
                if not _in_root(item["path"], root):
                    if prepared is not None:
                        prepared.discard()
                    return None
                if item.get("kind") == "folder":
                    subfolders.append((item["id"], item["path"]))
                elif item.get("kind") == "file":
                    if capture._spent() and prepared is None:
                        return False
                    capture._capture_file(reader, drive_id, root, item, counts,
                                       fetched=prepared)
                elif prepared is not None:
                    prepared.discard()
                held.add(item["id"])
                capture._slice_moved = True
                return None

            resume: Mapping[str, Any] | None = None
            while True:
                try:
                    listing = capture._throttled(lambda: reader.list_folder(
                        capture.actor, "/", page_size=LIST_PAGE_SIZE,
                        max_pages=LIST_MAX_PAGES, max_items=LIST_MAX_ITEMS,
                        stop=capture._spent, skip=frozenset(held), each=each,
                        folder_id=folder_id, start=resume, reads=capture.reads,
                        prepare=lambda raw: capture._read_ahead_bytes(reader, drive_id,
                                                                   raw)))
                except (NotVisible, SourceUnavailable) as exc:
                    capture._note_hold(exc)
                    return False   # the full walk records the gap
                done = listing["completeness"]
                counts["withheld"] += done.get("withheld_count", 0)
                counts["acl_reads"] += done.get("acl_reads", 0)
                if (done.get("budget_cut") or done.get("withheld_count", 0)
                        or done.get("provenance_dropped", 0)
                        or done.get("acl_reads_capped")
                        or not (done.get("next") or done.get("complete", False))):
                    return False
                resume = done.get("next")
                if resume is None:
                    break
                resume = {"url": resume["url"], "offset": 0}
            listed.add(folder_id)
            if not _in_root(listing["path"], root):
                continue   # moved out of the root: its old path is reconciled below
            depth = _depth_below(listing["path"], root)
            if max_depth is not None and (depth > max_depth or (
                    subfolders and depth + 1 > max_depth)):
                return False
            counts["folders_listed"] += 1
            notes.append((drive_id, listing["folder_id"], root, listing["path"],
                          listing["path"].rsplit("/", 1)[-1] or None, parent_id, depth))
            queue.extend((sub_id, listing["folder_id"]) for sub_id, _path in subfolders)
        # Every file read is recorded before anything is reconciled.
        capture._extraction.drain()
    finally:
        capture._extraction.close()
        capture._extraction = _Extraction(1, capture._read_text)
    asked = capture._where_now(reader) if moved else None

    def where_now(item_id: str) -> Mapping[str, Any] | None:
        # what lay under a deleted folder is gone with it: no source read
        held = store.current(drive_id, item_id)
        if asked is None or (held is not None and any(
                _in_root(held["path"], path) for path in dropped)):
            return None
        return asked(item_id)

    gone, within = store.reconcile_root(drive_id, root, started, under=[*moved, *dropped],
                                        where_now=where_now,
                                        folders=([*moved, *dropped], notes))
    for reason, number in gone.items():
        counts[reason] += number
    for record in within:
        capture._capture_file(reader, drive_id, root, record, counts)
    return True
