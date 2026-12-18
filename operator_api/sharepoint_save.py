"""A made file saved to SharePoint or OneDrive: browse, check, save.

* **Browse** (``sharepoint_browse``): the real directory as the SharePoint capture walked
  it (``walked_folders``: every folder of every captured library, with its Graph item id,
  parent and depth; ``planned_libraries``: each library's site and name). A person sees
  the business sites' libraries (the staff read model: every business record), a
  restricted-class library (Finance, Business Central, Staff Scratch) only with finance
  reading, and of the personal OneDrives only one whose captured files inherit an owner
  grant naming them. Every folder of a library, and every folder whose name or path holds
  a search's words, is served: no cut-off (display pages carry their total and the next
  offset, so "show more" reaches every row). The answer says when the library was walked.
* **Check** (``sharepoint_check``) and **save** (``sharepoint_upload_artifact``) read the
  chosen folder live through the one GET-only Graph client (``ActionsMixin._graph``):
  that it still exists, its permissions now (``graph_read.permission_acl``, read at this
  moment) and whether a file of that name is already there. The person may save only
  where a grant naming them or every staff member holds write or owner
  (``instruct_files.folder_writable``); a grant only to a group or site group, whose
  members are not read here, is "not confirmed" and nothing is written.
* **The write** is the approved write path (``autopilot_write`` executor, the
  ``sharepoint_write`` adapter's ``file_upload``): a new file only,
  ``conflictBehavior=fail``, never a replace; the person's confirm in the dialog is the
  approval of that one upload (``Approval``, ``confirmed_live``), journalled with its undo.
  Afterwards the file is read back (its size) before the save is called done.

Every answer is a typed outcome the dialog shows (``status`` and ``reason``): saved, a
name taken (with the next free name), no write access, not confirmed, too large, locked,
SharePoint busy or not answering for certain (``retry``: safe, since a retry can never
overwrite), writes not opened on this server. Nothing fails silently: each save attempt
and its outcome is logged (``operator_api.sharepoint_save``), names never.

Evidence: injected-transport (``operator_api/tests/test_sharepoint_save.py``);
live-unverified until live check ``sharepoint.save_made_file`` has a result.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import quote, unquote

from operating import instruct_files as files

from .auth import Reader
from .errors import UserFacing
from .service_login import outside_world

log = logging.getLogger("operator_api.sharepoint_save")

PAGE = 200                      # a display page of folders; ``next_offset`` reaches the rest
_GRAPH_ID = re.compile(r"^[A-Za-z0-9!_-]{2,200}$")
_FILE_ID = re.compile(r"^f_[0-9a-f]{24}$")
_OWNERS_TTL = 3600.0
_FLAGS_TTL = 86400.0            # a library's or folder's SharePoint flags: read again daily
_FLAGS_RETRY = 300.0            # a flag read that failed: tried again after five minutes

# what the person reads for each outcome (``reason``); ``retry``: trying again is safe
WORDS = {
    "no_capture": "The SharePoint directory is not available on this server.",
    "folder_unknown": "That folder is not in the SharePoint directory here.",
    "folder_gone": "That folder is no longer in SharePoint (moved or deleted since the "
                   "directory was read). Choose it again.",
    "no_write": "Your SharePoint access to this folder does not include adding files. "
                "Choose another folder or download the file.",
    "write_unconfirmed": "Your write access to this folder could not be confirmed: it comes "
                         "through a SharePoint group whose members the Workbench cannot "
                         "read, or its permissions could not be read in full. Nothing was "
                         "saved. Choose a folder you were given directly, or download the file.",
    "needs_signin": "Saving to a team site needs your own Microsoft sign-in, which is "
                    "pending admin approval. Nothing was saved. Save to your OneDrive or "
                    "download the file.",
    "sharepoint_unreachable": "SharePoint didn't answer, so nothing was saved; try again "
                              "in a minute.",
    "name_taken": "A file with this name is already in that folder. Nothing was "
                  "overwritten.",
    "name_refused": "SharePoint names may hold only letters, digits, spaces and . _ ( ) -",
    "too_large": "This file is over 4 MB, larger than this build can save to SharePoint. "
                 "Download it instead.",
    "locked": "The file or folder is open or checked out by someone in SharePoint, so "
              "nothing was saved; try again once they close it.",
    "busy": "SharePoint is busy (it asked us to slow down). Nothing was saved. Try again "
            "in a minute.",
    "uncertain": "SharePoint did not confirm the save. Try again: a retry never "
                 "overwrites, and if the first try landed it says the name is taken.",
    "denied": "SharePoint refused the save for your account on this folder.",
    "writes_closed": "Saving to SharePoint is not switched on on this server.",
    "excluded": "This file names a person who may not be included in a SharePoint save.",
    "not_confirmed": "Nothing is saved without your confirm.",
    "unverified": "SharePoint accepted the file but it could not be read back. Open the "
                  "folder in SharePoint to check it.",
    "nothing_to_save": "There is no file or text to save. Open the file in Ask again.",
    "no_made_file": "No file was made of this answer yet: the model makes it first "
                    "(POST /api/model-files with its chat), then that file is saved.",
    "not_yours": "That file is not one of yours.",
    "read_only_view": "Saving is off while viewing as another person.",
}
# a team-site library's line in the browser: the app's own token can prove write only where a
# grant names the person (their OneDrive, a folder shared with them directly); elsewhere the
# person's delegated Microsoft sign-in is needed, which the tenant admin has not approved
TEAM_SITE_NOTE = "Needs your Microsoft sign-in (pending admin approval)"
RETRY_SAFE = frozenset({"sharepoint_unreachable", "busy", "uncertain", "locked"})


def outcome(status: str, reason: str = "", **extra: Any) -> dict[str, Any]:
    """One answer of the save routes: ``status`` (``ok``/``saved`` or the reason's code),
    the sentence the person reads and whether retrying is safe."""
    return {"status": status, "reason": reason, "message": WORDS.get(reason, ""),
            "retry": reason in RETRY_SAFE, **extra}


class SharePointSaveMixin:
    """Backend methods for browsing, checking and saving to SharePoint (module doc).
    Seams: ``sharepoint_capture_dir`` (the capture store), ``_graph()`` (the GET-only
    client), ``_apa_state``/``_apa_executor``/``_apa_me`` (the write path),
    ``_uploads()``/``instruct_file`` (the reader's made files)."""

    # ---- the directory ----------------------------------------------------------------

    def _sp_db(self) -> Any:
        """The capture store, opened read-only (caller closes it); ``UserFacing`` without one."""
        from integrations import capture_sharepoint as cs
        folder = getattr(self, "sharepoint_capture_dir", None)
        if not folder or not cs.store_exists(Path(folder)):
            raise UserFacing("no_capture", WORDS["no_capture"], 503)
        return cs.SharePointCaptureStore.open_read_only(Path(folder))

    def _sp_own(self, reader: Reader) -> frozenset[str]:
        """The reader's own ids and addresses (``source_links.LinkReader.own``): the ones a
        SharePoint grant must name."""
        from .card_evidence import link_reader
        return files.own_claims(link_reader(self, reader).own())

    def _sp_personal_owners(self, db: Any) -> dict[str, frozenset[str]]:
        """drive id -> who holds its owner grant (personal OneDrives): the site's owner grant
        any of its captured files inherits, read from the first file that inherits one. 12-16:
        only the first file's permissions were read, and a file shared with someone carries
        none inherited, so the owner's own OneDrive (44 files, its first one shared) was not
        offered and the picker opened on a hidden cache library instead. Kept an hour (a
        OneDrive's owner does not change)."""
        held = getattr(self, "_sp_owners", None)
        if held is not None and time.monotonic() - held[0] < _OWNERS_TTL:
            return held[1]
        owners: dict[str, frozenset[str]] = {}
        for (drive,) in db.execute(
                "SELECT drive_id FROM planned_libraries WHERE personal = 1").fetchall():
            row = db.execute(
                "SELECT g.value FROM items i, json_each(i.source_acl, '$.grants') g "
                "WHERE i.drive_id = ? AND i.superseded_at IS NULL AND json_valid(i.source_acl) "
                "AND json_extract(g.value, '$.inherited') = 1 AND EXISTS (SELECT 1 FROM "
                "json_each(g.value, '$.roles') r WHERE r.value = 'owner') LIMIT 1",
                (drive,)).fetchone()
            try:
                grant = json.loads(row[0]) if row else {}
            except (TypeError, ValueError):
                log.warning("sharepoint_save: unreadable permission list on a OneDrive")
                grant = {}
            names = files.own_claims(grant.get("identities") or ()) \
                if isinstance(grant, Mapping) else frozenset()
            owners[str(drive)] = frozenset(n for n in names if not n.startswith(
                ("group:", "sitegroup:", "link-scope:")))
        self._sp_owners = (time.monotonic(), owners)
        return owners

    def _sp_worked(self) -> Optional[dict[str, list[tuple[str, str, str]]]]:
        """person (address, lower case) -> ``[(drive, folder path, last change)]``: the
        folders whose files they last changed, as the SharePoint capture read each file's
        ``lastModifiedBy`` and time, the latest first, each folder once. One read of the
        whole capture for everyone (12-16: ~10 s cold over 2.4 GB, so never on a request):
        read in the background and kept an hour; None while the first read runs."""
        held = getattr(self, "_sp_worked_held", None)
        fresh = held is not None and time.monotonic() - held[0] < _OWNERS_TTL
        if not fresh:
            lock = self.__dict__.setdefault("_sp_worked_lock", threading.Lock())
            if lock.acquire(blocking=False):
                self._sp_worked_failed = False
                threading.Thread(target=self._sp_worked_read, args=(lock,), daemon=True,
                                 name="sharepoint-worked").start()
        return held[1] if held is not None else None

    def _sp_worked_read(self, lock: Any) -> None:
        try:
            db = self._sp_db()
            try:
                latest: dict[tuple[str, str, str], str] = {}
                for who, drive, path, at in db.db.execute(
                        "SELECT lower(json_extract(record, '$.last_modified_by')), drive_id, path, "
                        "json_extract(record, '$.last_modified') FROM items WHERE superseded_at "
                        "IS NULL AND removed_reason IS NULL AND json_valid(record)"):
                    if not who or not path or "/" not in str(path):
                        continue
                    folder = str(path).rsplit("/", 1)[0] or "/"
                    key = (str(who), str(drive), folder)
                    if str(at or "") > latest.get(key, ""):
                        latest[key] = str(at or "")
            finally:
                db.close()
            out: dict[str, list[tuple[str, str, str]]] = {}
            for (who, drive, folder), at in sorted(latest.items(), key=lambda kv: kv[1],
                                                   reverse=True):
                out.setdefault(who, []).append((drive, folder, at))
            self._sp_worked_held = (time.monotonic(), out)
        except Exception:  # noqa: BLE001 - the picker says it could not read them; logged
            log.warning("sharepoint_save: the folders people changed files in were not read",
                        exc_info=True)
            self._sp_worked_failed = True
        finally:
            lock.release()

    def _sp_suggested(self, reader: Reader, db: Any, by_drive: Mapping[str, Any],
                      recent: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
        """Folders to offer first beside the ones saved into before, and their status: the
        folders, in a library the reader may browse, where they last changed files
        themselves (the capture's ``lastModifiedBy``), the latest first, each with when,
        and none SharePoint itself marks as an app's (``_sp_app_folder``: 12-16 the owner's
        list led with a hidden cache library, Teams' chat-files folder and Outlook's
        attachments folder). Every other one; "reading" while the capture's read or a
        folder's SharePoint flags are still being read, "failed" when the capture could not
        be read (said in the picker, logged), else "ok"."""
        worked = self._sp_worked()
        if worked is None:
            return [], "failed" if getattr(self, "_sp_worked_failed", False) else "reading"
        own = self._sp_own(reader)
        addrs = {a for a in own if "@" in a}
        seen = {(r["drive_id"], r["folder_id"]) for r in recent}
        rows: dict[tuple[str, str], str] = {}
        for addr in addrs:
            for drive, folder, at in worked.get(addr, ()):
                if drive in by_drive and at > rows.get((drive, folder), ""):
                    rows[(drive, folder)] = at
        out, unread = [], []
        for (drive, folder), at in sorted(rows.items(), key=lambda kv: kv[1], reverse=True):
            row = db.execute("SELECT drive_id, folder_id, path, name, parent_id, depth FROM "
                             "walked_folders WHERE drive_id = ? AND path = ?",
                             (drive, folder)).fetchone()
            if row is None or (row[0], row[1]) in seen:
                continue
            seen.add((row[0], row[1]))
            flag = self._sp_app_folder(row[0], row[1], own)
            if flag is None:
                unread.append((row[0], row[1]))
                continue
            if flag:
                continue
            out.append({**self._sp_folder_row(by_drive[drive], tuple(row), db),
                        "why": "You changed files here", "at": at})
        if unread:
            self._sp_read_flags(unread, own)
            return out, "reading"
        return out, "ok"

    # ---- SharePoint's own flags ---------------------------------------------------------

    def _sp_flags(self) -> dict[Any, Any]:
        return self.__dict__.setdefault("_sp_flags_held", {})

    def _sp_library_hidden(self, drive: str) -> Optional[bool]:
        """Whether SharePoint marks a library hidden (``list.hidden``) or as a system one
        (the ``system`` facet): a cache or app library nobody saves into (12-16: the owner's
        ``PersonalCacheLibrary``, hidden). None while not read; read once a day in the
        background (``_sp_read_flags``); unreadable: not hidden (listed), logged, read again
        after five minutes."""
        held = self._sp_flags().get(("lib", drive))
        if held is not None and time.monotonic() - held[0] < held[2]:
            return held[1]
        return None

    def _sp_app_folder(self, drive: str, folder: str, own: frozenset[str]) -> Optional[bool]:
        """Whether a folder is an app's, by SharePoint's own record of it: in a hidden or
        system library, a special folder (Graph's ``specialFolder``: Documents, Attachments,
        Recordings ...), or made by an application with every file the person has there put
        there once and never changed (12-16: ``Microsoft Teams Chat Files``, made by Teams,
        42 chat attachments, none ever edited).
        None while not read."""
        hidden = self._sp_library_hidden(drive)
        held = self._sp_flags().get(("folder", drive, folder, own))
        if hidden is None or held is None or time.monotonic() - held[0] >= held[2]:
            return None
        return bool(hidden or held[1])

    def _sp_read_flags(self, folders: list[tuple[str, str]], own: frozenset[str],
                       drives: tuple[str, ...] = ()) -> None:
        """Read the flags ``_sp_app_folder`` needs, in the background through the GET-only
        client (one read per library and per folder, kept a day); a read already running
        for the same folders is not started again."""
        key = ("reading", tuple(sorted(folders)), own, tuple(sorted(drives)))
        flags = self._sp_flags()
        if flags.get(key):
            return
        flags[key] = True

        def run() -> None:
            try:
                self._sp_flags_read(folders, own, drives)
            finally:
                flags.pop(key, None)
        threading.Thread(target=run, daemon=True, name="sharepoint-flags").start()

    def _sp_flags_read(self, folders: list[tuple[str, str]], own: frozenset[str],
                       drives: tuple[str, ...] = ()) -> None:
        from integrations import live_source_grammar as grammar
        api = self._sp_api()
        if api is None:
            # no Graph client on this server: nothing is read, every place stays listed and
            # offered (the flags are tried again after _FLAGS_RETRY), said in the log
            log.warning("sharepoint_save: no Graph client; SharePoint's flags not read")
        flags = self._sp_flags()
        now = time.monotonic()
        ids = {i for i in own if "@" not in i}
        for drive in dict.fromkeys([*drives, *(d for d, _ in folders)]):
            if self._sp_library_hidden(drive) is not None:
                continue
            hidden, ttl = False, _FLAGS_RETRY if api is None else _FLAGS_TTL
            try:
                got = api.get_json(grammar.url("graph.drive_list", {"$select": "list,system"},
                                               drive=drive)) if api is not None else {}
                facet = got.get("list") if isinstance(got, Mapping) else None
                hidden = bool(isinstance(facet, Mapping) and facet.get("hidden")) \
                    or (isinstance(got, Mapping) and got.get("system") is not None)
            except Exception as error:  # noqa: BLE001 - listed as not hidden; logged
                log.warning("sharepoint_save: library flags unread (%s)", type(error).__name__)
                ttl = _FLAGS_RETRY
            flags[("lib", drive)] = (now, hidden, ttl)
        for drive, folder in folders:
            app, ttl = False, _FLAGS_RETRY if api is None else _FLAGS_TTL
            try:
                if api is not None:
                    item = api.get_json(grammar.url(
                        "graph.drive_item", {"$select": "id,specialFolder,createdBy"},
                        drive=drive, item=folder))
                    maker = ((item.get("createdBy") or {}).get("application") or {}).get("id")
                    if item.get("specialFolder") is not None:
                        app = True
                    elif maker:
                        raws, done = api.get_pages(grammar.url(
                            "graph.drive_children", {
                                "$select": "id,folder,lastModifiedBy,createdDateTime,"
                                           "lastModifiedDateTime", "$top": "200"},
                            drive=drive, item=folder), max_pages=50, max_items=5000)
                        mine = [r for r in raws if not r.get("folder") and str(
                            ((r.get("lastModifiedBy") or {}).get("user") or {}).get("id")
                            or "").lower() in ids]
                        complete = not (isinstance(done, Mapping) and done.get("truncated"))
                        # an application's drop folder: every file the person has there was
                        # put there once and never changed since (12-16: all 42 of the
                        # owner's Teams chat files); every one read, else a working folder.
                        # createdBy.application alone is not enough: 2 of 30 sampled
                        # business-site folders were made by OneDrive's sync app and the
                        # browser's own folder command names an application too, so this
                        # rule on SharePoint's own times stays (a shape rule, said here)
                        app = complete and bool(mine) and all(
                            r.get("createdDateTime") and
                            r.get("createdDateTime") == r.get("lastModifiedDateTime") for r in mine)
            except Exception as error:  # noqa: BLE001 - offered as a working folder; logged
                log.warning("sharepoint_save: folder flags unread (%s)", type(error).__name__)
                ttl = _FLAGS_RETRY
            flags[("folder", drive, folder, own)] = (now, app, ttl)

    def _sp_libraries(self, reader: Reader, db: Any) -> list[dict[str, Any]]:
        """The libraries this reader may browse (module doc), each with its root folder."""
        from operating import doc_metadata_taxonomy as taxonomy
        from .ask_optionality import _can_see_finance
        own = self._sp_own(reader)
        owners = self._sp_personal_owners(db)
        classes = dict(db.execute("SELECT drive_id, security_class FROM drive_classes"))
        restricted = set(taxonomy.RESTRICTED_CLASS_READERS) | {"SCRATCH"}
        finance = _can_see_finance(reader)
        out, unread = [], []
        for drive, site, personal, library, walked, root, folders in db.execute(
                "SELECT p.drive_id, p.site_name, p.personal, p.library_name, w.walked_at, "
                "(SELECT folder_id FROM walked_folders f WHERE f.drive_id = p.drive_id "
                " AND f.depth = 0 LIMIT 1), "
                "(SELECT count(*) FROM walked_folders f WHERE f.drive_id = p.drive_id) "
                "FROM planned_libraries p LEFT JOIN root_walks w "
                "ON w.drive_id = p.drive_id AND w.root_path = '/'"):
            if not root:
                continue            # not walked yet: no folder of it is known
            if personal:
                if not owners.get(drive, frozenset()) & own:
                    continue        # someone else's OneDrive
            elif classes.get(drive) in restricted and not finance:
                continue
            hidden = self._sp_library_hidden(drive)
            if hidden is None:
                unread.append(drive)    # listed until SharePoint's flag is read (background)
            elif hidden:
                continue            # SharePoint's own hidden or system library (a cache)
            out.append({"drive_id": drive, "folder_id": root,
                        "site": "OneDrive" if personal else (site or "Unnamed site"),
                        "library": library or "Documents", "personal": bool(personal),
                        "folders": int(folders or 0) - 1, "walked_at": walked,
                        "note": "" if personal else TEAM_SITE_NOTE})
        if unread:
            self._sp_read_flags([], frozenset(), tuple(unread))
        out.sort(key=lambda d: (not d["personal"], d["site"].lower(), d["library"].lower()))
        return out

    def sharepoint_browse(self, reader: Reader, *, drive_id: Optional[str] = None,
                          folder_id: Optional[str] = None, q: Optional[str] = None,
                          offset: int = 0) -> dict[str, Any]:
        """Libraries (no ``drive_id``), a folder's sub-folders, or every folder whose
        name or path holds ``q``'s words across the reader's libraries; a page of
        ``PAGE`` with ``total`` and ``next_offset``."""
        db = self._sp_db()
        try:
            libraries = self._sp_libraries(reader, db.db)
            by_drive = {d["drive_id"]: d for d in libraries}
            words = [w for w in str(q or "").lower().split() if w]
            if words:
                rows = []
                drives = sorted(by_drive)
                if drives:
                    where = " AND ".join("lower(path) LIKE ? ESCAPE '\\'" for _ in words)
                    marks = ",".join("?" * len(drives))
                    rows = db.db.execute(
                        "SELECT drive_id, folder_id, path, name, parent_id, depth FROM "
                        f"walked_folders WHERE depth > 0 AND drive_id IN ({marks}) AND {where} "
                        "ORDER BY depth, lower(path)",
                        (*drives, *("%" + _like(w) + "%" for w in words))).fetchall()
                page = rows[offset:offset + PAGE]
                return {"kind": "search", "q": q, "total": len(rows),
                        "next_offset": offset + PAGE if offset + PAGE < len(rows) else None,
                        "folders": [self._sp_folder_row(by_drive[r[0]], r, db.db)
                                    for r in page]}
            if not drive_id:
                page = libraries[offset:offset + PAGE]
                recent = self._sp_recent(reader, db.db, by_drive) if not offset else []
                suggested, said = self._sp_suggested(reader, db.db, by_drive, recent) \
                    if not offset else ([], "ok")
                return {"kind": "libraries", "total": len(libraries),
                        "next_offset": offset + PAGE if offset + PAGE < len(libraries)
                        else None, "libraries": page, "recent": recent,
                        "suggested": suggested, "suggested_status": said}
            library = by_drive.get(drive_id)
            if library is None:
                raise UserFacing("folder_unknown", WORDS["folder_unknown"], 404)
            here = self._sp_walked(db.db, drive_id, folder_id or library["folder_id"])
            rows = [tuple(r) for r in db.db.execute(
                "SELECT drive_id, folder_id, path, name, parent_id, depth FROM walked_folders "
                "WHERE drive_id = ? AND parent_id = ?", (drive_id, here[1])).fetchall()]
            live = self._sp_live_children(here)
            if live["status"] in ("ok", "partial"):
                # a folder made since the library was last walked is read here, live
                known = {r[1] for r in rows}
                rows += [r for r in live["folders"] if r[1] not in known]
            rows.sort(key=lambda r: str(r[3] or "").lower())
            page = rows[offset:offset + PAGE]
            return {"kind": "folder", "library": library,
                    "folder": self._sp_folder_row(library, here, db.db),
                    "trail": self._sp_trail(db.db, library, here),
                    "total": len(rows),
                    "next_offset": offset + PAGE if offset + PAGE < len(rows) else None,
                    "folders": [self._sp_folder_row(library, r, db.db) for r in page],
                    "live": {k: v for k, v in live.items() if k != "folders"}}
        finally:
            db.close()

    def _sp_recent(self, reader: Reader, db: Any, by_drive: Mapping[str, Any]
                   ) -> list[dict[str, Any]]:
        """The folders this reader saved files into, the latest first (``saved_places``),
        each still in a library they may browse and still in the directory; every one of
        them. Unreadable: none, logged (the libraries still list every place)."""
        try:
            places = self._uploads().saved_places(reader.key)   # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - logged; the picker still lists every library
            log.warning("sharepoint_save: recent places unread", exc_info=True)
            return []
        out = []
        for drive, folder in places:
            library = by_drive.get(drive)
            if library is None:
                continue          # a library this reader may no longer browse
            row = db.execute("SELECT drive_id, folder_id, path, name, parent_id, depth FROM "
                             "walked_folders WHERE drive_id = ? AND folder_id = ?",
                             (drive, folder)).fetchone()
            if row is not None:
                out.append(self._sp_folder_row(library, tuple(row), db))
        return out

    def _sp_walked(self, db: Any, drive_id: str, folder_id: str) -> tuple:
        """``(drive, folder, path, name, parent, depth)`` of a folder: as the SharePoint walk
        recorded it, else (a folder made since its library was last walked) read live through
        the GET-only client, in the same library (``_sp_live_folder``)."""
        row = db.execute("SELECT drive_id, folder_id, path, name, parent_id, depth FROM "
                         "walked_folders WHERE drive_id = ? AND folder_id = ?",
                         (drive_id, folder_id)).fetchone()
        if row is not None:
            return tuple(row)
        found = self._sp_live_folder(drive_id, folder_id)
        if found is None:
            raise UserFacing("folder_unknown", WORDS["folder_unknown"], 404)
        return found

    @staticmethod
    def _sp_row_of(raw: Any, drive_id: str) -> Optional[tuple]:
        """A live drive item as a folder row, when it is a folder of ``drive_id`` whose place
        the item states (``parentReference.path`` ``/drives/<id>/root:/A/B``); else None."""
        if not isinstance(raw, Mapping) or not isinstance(raw.get("folder"), Mapping):
            return None
        parent = raw.get("parentReference") if isinstance(raw.get("parentReference"), Mapping) else {}
        where = str(parent.get("path") or "")
        name, ident, up = raw.get("name"), raw.get("id"), parent.get("id")
        if parent.get("driveId") not in (None, drive_id) or ":" not in where \
                or not isinstance(name, str) or not name or not _GRAPH_ID.fullmatch(str(ident or "")) \
                or not _GRAPH_ID.fullmatch(str(up or "")):
            return None
        base = unquote(where.split(":", 1)[1]).rstrip("/")
        path = f"{base}/{name}"
        return (drive_id, str(ident), path, name, str(up), len([p for p in path.split("/") if p]))

    def _sp_live_folder(self, drive_id: str, folder_id: str) -> Optional[tuple]:
        """One folder read live (a folder the walk has not recorded yet); None when it is not
        a folder of this library or cannot be read now (logged)."""
        from integrations import live_source_grammar as grammar
        api = self._sp_api()
        if api is None or not _GRAPH_ID.fullmatch(drive_id or "") \
                or not _GRAPH_ID.fullmatch(folder_id or ""):
            return None
        try:
            raw = api.get_json(grammar.url("graph.drive_item",
                                           {"$select": "id,name,folder,parentReference"},
                                           drive=drive_id, item=folder_id))
        except Exception as error:  # noqa: BLE001 - logged; the folder is not offered
            log.warning("sharepoint_save: live folder read failed (%s)", type(error).__name__)
            return None
        return self._sp_row_of(raw, drive_id)

    def _sp_live_children(self, here: tuple) -> dict[str, Any]:
        """The sub-folders of ``here`` read live now through the GET-only client: ``status``
        ok (every one), partial (the read guard's ceiling of 5,000 items reached: said),
        unreachable or not_run (no client here); ``folders`` as rows."""
        from integrations import live_source_grammar as grammar
        api = self._sp_api()
        if api is None:
            return {"status": "not_run", "folders": []}
        drive, folder = here[0], here[1]
        try:
            raws, done = api.get_pages(grammar.url(
                "graph.drive_children", {"$select": "id,name,folder,parentReference",
                                         "$top": "200"}, drive=drive, item=folder),
                max_pages=50, max_items=5000)
        except Exception as error:  # noqa: BLE001 - said on the page; the walked folders stand
            log.warning("sharepoint_save: live sub-folder read failed (%s)", type(error).__name__)
            return {"status": "unreachable", "folders": []}
        rows = [r for r in (self._sp_row_of(x, drive) for x in raws) if r and r[4] == folder]
        truncated = isinstance(done, Mapping) and bool(done.get("truncated"))
        return {"status": "partial" if truncated else "ok", "folders": rows,
                "read_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}

    @staticmethod
    def _sp_folder_row(library: Mapping[str, Any], row: Any, db: Any) -> dict[str, Any]:
        drive, folder, path, name, _parent, depth = row
        children = db.execute("SELECT count(*) FROM walked_folders WHERE drive_id = ? AND "
                              "parent_id = ?", (drive, folder)).fetchone()[0]
        return {"drive_id": drive, "folder_id": folder, "path": path or "/",
                "name": name or library["library"], "depth": int(depth or 0),
                "children": int(children), "site": library["site"],
                "library": library["library"], "personal": bool(library["personal"]),
                "location": _location(library, path or "/")}

    def _sp_trail(self, db: Any, library: Mapping[str, Any], here: tuple) -> list[dict[str, Any]]:
        """The folders from the library's root down to ``here``."""
        trail = [here]
        while trail[0][5] and trail[0][4]:
            trail.insert(0, self._sp_walked(db, library["drive_id"], trail[0][4]))
        return [{"folder_id": r[1], "name": r[3] or library["library"]} for r in trail]

    # ---- the live check ---------------------------------------------------------------

    def _sp_api(self) -> Any:
        graph = getattr(self, "_graph", None)
        return graph() if callable(graph) else None

    def _sp_target(self, reader: Reader, drive_id: str, folder_id: str
                   ) -> tuple[dict[str, Any], dict[str, Any]]:
        """(library, folder row) of a folder the reader may browse; ``UserFacing`` else."""
        if not _GRAPH_ID.fullmatch(drive_id or "") or not _GRAPH_ID.fullmatch(folder_id or ""):
            raise UserFacing("invalid_request", "That SharePoint folder id is malformed.", 422)
        db = self._sp_db()
        try:
            library = next((d for d in self._sp_libraries(reader, db.db)
                            if d["drive_id"] == drive_id), None)
            if library is None:
                raise UserFacing("folder_unknown", WORDS["folder_unknown"], 404)
            return library, self._sp_folder_row(library, self._sp_walked(
                db.db, drive_id, folder_id), db.db)
        finally:
            db.close()

    def _sp_live(self, reader: Reader, folder: Mapping[str, Any], name: str
                 ) -> dict[str, Any]:
        """The folder read live now: ``ok`` with ``writable`` True, else the reason; with
        ``taken`` (a file of ``name`` is there) and ``free_name`` (the next free one)."""
        from integrations import graph_read
        from integrations import live_source_grammar as grammar
        from integrations.live_source_guard import (NotVisible, SourceNotFound,
                                                    SourceUnavailable)
        api = self._sp_api()
        if api is None:
            log.warning("sharepoint_save: no Graph read client on this server")
            return outcome("sharepoint_unreachable", "sharepoint_unreachable")
        drive, item = folder["drive_id"], folder["folder_id"]
        try:
            raw = api.get_json(grammar.url("graph.drive_item", {"$select": "id,folder,webUrl"},
                                           drive=drive, item=item))
            if not isinstance(raw, Mapping) or raw.get("id") != item \
                    or not isinstance(raw.get("folder"), Mapping):
                return outcome("folder_gone", "folder_gone")
            perms, complete = api.get_pages(grammar.url("graph.drive_permissions",
                                                        drive=drive, item=item),
                                            max_pages=50, max_items=5000)
        except SourceNotFound:
            return outcome("folder_gone", "folder_gone")
        except (SourceUnavailable, NotVisible, ValueError) as error:
            log.warning("sharepoint_save: folder read failed (%s)", type(error).__name__)
            return outcome("sharepoint_unreachable", "sharepoint_unreachable")
        acl = {**graph_read.permission_acl(perms, complete),
               "read_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        writable = files.folder_writable(acl, None, self._sp_own(reader))
        if writable is not True:
            # not confirmed on a team site: write there comes through site groups, which
            # only the person's own sign-in can use (``needs_signin``, TEAM_SITE_NOTE)
            reason = ("no_write" if writable is False else "write_unconfirmed"
                      if folder.get("personal", True) else "needs_signin")
            return outcome(reason, reason, web_url=str(raw.get("webUrl") or ""))
        found = self._sp_free_name(api, folder["path"], drive, name)
        if found.get("status") != "ok":
            return found
        return outcome("ok", "", writable=True, web_url=str(raw.get("webUrl") or ""),
                       taken=found["taken"], free_name=found["free_name"])

    @staticmethod
    def _sp_free_name(api: Any, path: str, drive: str, name: str) -> dict[str, Any]:
        """Whether ``name`` is taken in the folder at ``path`` and the first free name of
        ``name (2)``, ``name (3)``, ... (each asked of SharePoint, every one until free)."""
        from integrations import live_source_grammar as grammar
        from integrations.live_source_guard import (NotVisible, SourceNotFound,
                                                    SourceUnavailable)
        stem, dot, ext = name.rpartition(".")
        stem, ext = (stem, dot + ext) if dot else (name, "")
        taken, n = False, 1
        while True:
            candidate = name if n == 1 else f"{stem} ({n}){ext}"
            try:
                api.get_json(grammar.url("graph.drive_path", {"$select": "id"}, drive=drive,
                                         path=(path.rstrip("/") + "/" + candidate)))
            except SourceNotFound:
                return {"status": "ok", "taken": taken, "free_name": candidate}
            except (SourceUnavailable, NotVisible, ValueError) as error:
                log.warning("sharepoint_save: name check failed (%s)", type(error).__name__)
                return outcome("sharepoint_unreachable", "sharepoint_unreachable")
            taken = taken or n == 1
            n += 1

    def sharepoint_check(self, reader: Reader, *, drive_id: str, folder_id: str,
                         name: str) -> dict[str, Any]:
        """Whether the reader can save ``name`` into the folder now (read live)."""
        from operating import autopilot_write_adapters as wa
        library, folder = self._sp_target(reader, drive_id, folder_id)
        if wa.SharePointAdapter.file_name_refused(name):
            return outcome("name_refused", "name_refused", folder=folder)
        found = self._sp_live(reader, folder, name)
        return {**found, "folder": folder, "library": library,
                "acknowledge": files.ACKNOWLEDGE_WORDS["operation_not_routine:file_upload"]}

    # ---- the file ------------------------------------------------------------------------

    def _sp_chat_details(self, reader: Reader, artifact_id: str) -> list[Mapping[str, Any]]:
        """The work-log event details of a ``chat:<conv_id>`` artifact, newest first (every
        event of the thread, page by page)."""
        work_log = getattr(self, "work_log", None)
        if work_log is None:
            return []
        out: list[Mapping[str, Any]] = []
        offset = 0
        while True:
            rows, total = work_log.events(reader=reader.key, thread=f"ask:{artifact_id[5:]}",
                                          limit=50, offset=offset)
            for ev in rows:
                raw = ev.get("detail")
                if isinstance(raw, str):
                    try:
                        raw = json.loads(raw)
                    except ValueError:
                        log.warning("sharepoint_save: an unreadable work-log detail")
                        raw = None
                if isinstance(raw, Mapping):
                    out.append(raw)
            offset += len(rows)
            if not rows or total is None or offset >= total:
                return out

    def _sp_file_id(self, artifact_id: Optional[str], source_url: Optional[str],
                    reader: Reader) -> Optional[str]:
        for raw in (source_url, artifact_id):
            candidate = str(raw or "").rsplit("/api/instruct/files/", 1)[-1].split("?", 1)[0]
            if _FILE_ID.fullmatch(candidate.strip()):
                return candidate.strip()
        if artifact_id and artifact_id.startswith("chat:"):
            for detail in self._sp_chat_details(reader, artifact_id):
                for doc in detail.get("documents") or () if isinstance(
                        detail.get("documents"), list) else ():
                    for raw in (doc.get("file_id"), doc.get("download_url")) \
                            if isinstance(doc, Mapping) else ():
                        candidate = str(raw or "").rsplit("/api/instruct/files/", 1)[-1]
                        if _FILE_ID.fullmatch(candidate.split("?", 1)[0]):
                            return candidate.split("?", 1)[0]
        return None

    def _sp_bytes(self, reader: Reader, *, title: str, fmt: str, artifact_id: Optional[str],
                  source_url: Optional[str], content_markdown: str
                  ) -> tuple[bytes, str, str, list[str], Optional[str]]:
        """(bytes, kind, name, people named, the made file's id) of the file to save: the
        reader's made file the artifact names; ``UserFacing`` (``no_made_file``) for an
        answer's words with no file made of them."""
        file_id = self._sp_file_id(artifact_id, source_url, reader)
        if file_id:
            data, kind, name = self.instruct_file(reader, file_id)  # type: ignore[attr-defined]
            row = next((r for r in self._uploads()._rows()          # type: ignore[attr-defined]
                        if r.get("file_id") == file_id), {})
            return (data, kind, name or files.file_name(title, kind),
                    list(row.get("people") or ()), file_id)
        # only a file a person or the model made is saved: the Workbench lays out no
        # document of its own from an answer's words (owner 12-14: no house style)
        raise UserFacing("no_made_file", WORDS["no_made_file"], 422)

    # ---- the save --------------------------------------------------------------------------

    @outside_world
    def sharepoint_upload_artifact(self, reader: Reader, *, title: str, fmt: str,
                                   drive_id: str, folder_id: str, name: Optional[str] = None,
                                   confirm: bool = False, artifact_id: Optional[str] = None,
                                   source_url: Optional[str] = None,
                                   content_markdown: str = "") -> dict[str, Any]:
        """Save the file into the folder after the person's confirm (module doc); a typed
        outcome, logged, for every attempt."""
        from operating import autopilot_write as aw
        from operating import autopilot_write_adapters as wa
        if getattr(getattr(reader, "session", None), "view_as", False) \
                or getattr(reader, "view_as", False):
            raise UserFacing("view_as_read_only", WORDS["read_only_view"], 403)
        library, folder = self._sp_target(reader, drive_id, folder_id)
        data, kind, made_name, people, file_id = self._sp_bytes(
            reader, title=str(title or "").strip() or "Document", fmt=fmt,
            artifact_id=artifact_id, source_url=source_url, content_markdown=content_markdown)
        if file_id is None:
            # a file made here from the text: kept for the reader, so whatever the save's
            # outcome they can download it
            file_id = str(self._uploads().prepare(  # type: ignore[attr-defined]
                reader.key, name=made_name, kind=kind, data=data, target=None,
                people=people)["file_id"])
        filename = str(name or "").strip() or made_name
        extra = {"folder": folder, "filename": filename, "size_bytes": len(data),
                 "download_url": f"/api/instruct/files/{file_id}"}

        def done(result: dict[str, Any], upload_id: str = "") -> dict[str, Any]:
            log.info("sharepoint_save: %s", json.dumps({
                "status": result["status"], "reason": result.get("reason"),
                "upload": upload_id, "bytes": len(data), "kind": kind}))
            return {**result, **extra}

        # the file's own kind's extension and no other (a page is never ``.html.docx``)
        if files.with_kind(filename, kind) != filename:
            filename = files.with_kind(filename, kind)
            extra["filename"] = filename
        if wa.SharePointAdapter.file_name_refused(filename):
            return done(outcome("name_refused", "name_refused"))
        if len(data) > wa.SharePointAdapter.MAX_BYTES:
            return done(outcome("too_large", "too_large"))
        if not confirm:
            return done(outcome("not_confirmed", "not_confirmed"))
        live = self._sp_live(reader, folder, filename)
        if live["status"] != "ok":
            return done(live)
        if live["taken"]:
            return done(outcome("name_taken", "name_taken", free_name=live["free_name"]))
        target = files.Target(anchor=f"sharepoint://{quote(drive_id, safe='')}/"
                                     f"{quote(folder_id, safe='')}@folder",
                              drive=drive_id, folder=folder["location"], label=filename,
                              parent=folder_id)
        row = self._uploads().prepare(reader.key, name=filename, kind=kind,  # type: ignore[attr-defined]
                                      data=data, target=target, people=people)
        upload_id = str(row["upload_id"])
        missing = self._upload_missing(reader, row)   # type: ignore[attr-defined]
        found = self._upload_item(reader, row)        # type: ignore[attr-defined]
        if missing is None or found is None or missing:
            if missing:
                log.warning("sharepoint_save: writes not open: %s", "; ".join(missing)[:300])
            return done(outcome("writes_closed", "writes_closed",
                                missing=list(missing or ())), upload_id)
        item, executor, me = found
        results = executor.run(item, datetime.now(timezone.utc), aw.Approval(
            by=me, origin="instruction", confirmed_live=True,
            acknowledged=tuple(self._acknowledge(reader, row))))   # type: ignore[attr-defined]
        last = results[-1] if results else {"status": "refused", "reasons": ["no_action"]}
        self._uploads().record_outcome(reader.key, upload_id,   # type: ignore[attr-defined]
                                       str(last.get("status")), list(last.get("reasons") or ()))
        answer = _mapped(last, live["free_name"])
        if answer["status"] == "saved":
            answer = self._sp_verify(folder, filename, len(data), answer, live["web_url"])
        return done(answer, upload_id)

    def _sp_verify(self, folder: Mapping[str, Any], filename: str, size: int,
                   answer: dict[str, Any], folder_url: str) -> dict[str, Any]:
        """The saved file read back (its size and link) before the save is called done."""
        from integrations import live_source_grammar as grammar
        from integrations.live_source_guard import NotVisible, SourceUnavailable
        api = self._sp_api()
        try:
            raw = api.get_json(grammar.url(
                "graph.drive_path", {"$select": "id,size,webUrl"}, drive=folder["drive_id"],
                path=folder["path"].rstrip("/") + "/" + filename)) if api else None
        except (SourceUnavailable, NotVisible, ValueError) as error:
            log.warning("sharepoint_save: read-back failed (%s)", type(error).__name__)
            raw = None
        if not isinstance(raw, Mapping) or raw.get("size") != size:
            return outcome("unverified", "unverified", web_url=folder_url)
        return {**answer, "web_url": str(raw.get("webUrl") or ""), "file_item": raw.get("id")}


def _mapped(result: Mapping[str, Any], free_name: str) -> dict[str, Any]:
    """The write path's result (``autopilot_write.Executor.run``) as the person's outcome."""
    status = str(result.get("status") or "")
    code = result.get("http_status")
    if status == "done":
        return {"status": "saved", "reason": "", "message": "", "retry": False}
    if status == "failed" and code == 409:
        return outcome("name_taken", "name_taken", free_name=free_name)
    if status == "failed" and code == 423:
        return outcome("locked", "locked")
    if status == "failed" and code in (401, 403):
        return outcome("denied", "denied")
    if status == "failed" and code == 413:
        return outcome("too_large", "too_large")
    if status == "rate_limited" or code in (429, 503):
        return outcome("busy", "busy")
    if status == "excluded":
        return outcome("excluded", "excluded")
    if status in ("unknown", "pending", "failed"):
        return outcome("uncertain", "uncertain", http_status=code)
    # refused, not routine, unavailable, killed, a dry run: the write path did not open
    log.warning("sharepoint_save: write path answered %s %s", status,
                ";".join(str(r) for r in result.get("reasons") or ())[:300])
    return outcome("writes_closed", "writes_closed",
                   missing=[str(r) for r in result.get("reasons") or ()])


def _like(word: str) -> str:
    return word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _location(library: Mapping[str, Any], path: str) -> str:
    """Where a folder is, as a person reads it: ``Site › Library › Folder › Sub``, the
    library once when it is named as its site (``OneDrive › Workbench test``)."""
    inner = [p for p in str(path or "/").split("/") if p]
    head = [library["site"]] if library["library"] == library["site"] else \
        [library["site"], library["library"]]
    return " › ".join([*head, *inner])


class _Probe(SharePointSaveMixin):
    """The read-only probe's backend: one person, the capture, the GET-only client."""

    def __init__(self, state_dir: str, person: str, environ: Mapping[str, str]) -> None:
        self.sharepoint_capture_dir = state_dir
        self._person = person
        self._env = environ

    def _sp_own(self, reader: Reader) -> frozenset[str]:
        return files.own_claims([self._person])

    def _graph(self) -> Any:
        from integrations.graph_read import build_graph
        return build_graph(self._env)[0]


def main(argv: Optional[list[str]] = None) -> int:
    """``python3 -m operator_api.sharepoint_save probe --state-dir D --person a@b [--drive X
    --folder Y --name N]``: what the person may browse (counts) and, for a folder, the live
    check a save makes (GET only: the folder, its permissions, the name). Never writes;
    prints counts and states, never a file name or a grant."""
    import argparse
    import os
    from types import SimpleNamespace
    parser = argparse.ArgumentParser(prog="python3 -m operator_api.sharepoint_save")
    sub = parser.add_subparsers(dest="command", required=True)
    probe = sub.add_parser("probe")
    probe.add_argument("--state-dir", default=os.environ.get("PLX_WORKBENCH_STATE_DIR"))
    # defaults: the live check's sandbox (the live-check specssharepoint.save_made_file``)
    probe.add_argument("--person", default=os.environ.get("PLX_SAVE_CHECK_PERSON"))
    probe.add_argument("--drive", default=os.environ.get("PLX_SAVE_CHECK_DRIVE"))
    probe.add_argument("--folder", default=os.environ.get("PLX_SAVE_CHECK_FOLDER"))
    probe.add_argument("--name", default="Workbench save check.docx")
    args = parser.parse_args(argv)
    if not args.person or not args.state_dir:
        parser.error("--person and --state-dir (or PLX_SAVE_CHECK_PERSON, "
                     "PLX_WORKBENCH_STATE_DIR) are required")
    backend = _Probe(args.state_dir, args.person.strip().lower(), os.environ)
    reader = SimpleNamespace(key=args.person, session=SimpleNamespace(principals=(),
                                                                     marking_grants=()))
    db = backend._sp_db()
    try:
        libraries = backend._sp_libraries(reader, db.db)   # type: ignore[arg-type]
    finally:
        db.close()
    out: dict[str, Any] = {"schema": "plx-sharepoint-save-probe/v1",
                           "libraries": len(libraries),
                           "personal": sum(1 for d in libraries if d["personal"]),
                           "folders": sum(d["folders"] for d in libraries)}
    if args.drive and args.folder:
        _lib, folder = backend._sp_target(reader, args.drive, args.folder)  # type: ignore[arg-type]
        found = backend._sp_live(reader, folder, args.name)               # type: ignore[arg-type]
        out["check"] = {k: found.get(k) for k in ("status", "reason", "retry", "taken")}
        # the folder's sub-folders read live (a folder made since the last walk shows here)
        live = backend._sp_live_children((folder["drive_id"], folder["folder_id"]))
        out["live_children"] = {"status": live["status"], "folders": len(live["folders"])}
    print(json.dumps(out, sort_keys=True))
    return 0


__all__ = ["SharePointSaveMixin", "WORDS", "outcome"]


if __name__ == "__main__":
    raise SystemExit(main())
