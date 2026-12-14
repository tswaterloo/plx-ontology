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
from urllib.parse import quote

from operating import instruct_files as files

from .auth import Reader
from .errors import UserFacing
from .service_login import outside_world

log = logging.getLogger("operator_api.sharepoint_save")

PAGE = 200                      # a display page of folders; ``next_offset`` reaches the rest
_GRAPH_ID = re.compile(r"^[A-Za-z0-9!_-]{2,200}$")
_FILE_ID = re.compile(r"^f_[0-9a-f]{24}$")
_OWNERS_TTL = 3600.0
FORMATS = {"xlsx": "xlsx", "excel": "xlsx", "sheet": "xlsx", "chart": "xlsx",
           "docx": "docx", "doc": "docx", "word": "docx",
           "pptx": "pptx", "slides": "pptx", "ppt": "pptx", "csv": "csv", "pdf": "pdf"}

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
        """drive id -> who its captured files inherit an owner grant from (personal
        OneDrives); kept an hour (a OneDrive's owner does not change)."""
        held = getattr(self, "_sp_owners", None)
        if held is not None and time.monotonic() - held[0] < _OWNERS_TTL:
            return held[1]
        owners: dict[str, frozenset[str]] = {}
        for (drive,) in db.execute(
                "SELECT drive_id FROM planned_libraries WHERE personal = 1").fetchall():
            row = db.execute("SELECT source_acl FROM items WHERE drive_id = ? AND "
                             "superseded_at IS NULL LIMIT 1", (drive,)).fetchone()
            names: set[str] = set()
            try:
                acl = json.loads(row[0]) if row else {}
            except (TypeError, ValueError):
                log.warning("sharepoint_save: unreadable permission list on a OneDrive")
                acl = {}
            for grant in acl.get("grants") or () if isinstance(acl, Mapping) else ():
                if isinstance(grant, Mapping) and grant.get("inherited") is True \
                        and "owner" in (grant.get("roles") or ()):
                    names |= files.own_claims(grant.get("identities") or ())
            owners[str(drive)] = frozenset(n for n in names if not n.startswith(
                ("group:", "sitegroup:", "link-scope:")))
        self._sp_owners = (time.monotonic(), owners)
        return owners

    def _sp_libraries(self, reader: Reader, db: Any) -> list[dict[str, Any]]:
        """The libraries this reader may browse (module doc), each with its root folder."""
        from operating import doc_metadata_taxonomy as taxonomy
        from .ask_optionality import _can_see_finance
        own = self._sp_own(reader)
        owners = self._sp_personal_owners(db)
        classes = dict(db.execute("SELECT drive_id, security_class FROM drive_classes"))
        restricted = set(taxonomy.RESTRICTED_CLASS_READERS) | {"SCRATCH"}
        finance = _can_see_finance(reader)
        out = []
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
            out.append({"drive_id": drive, "folder_id": root,
                        "site": "OneDrive" if personal else (site or "Unnamed site"),
                        "library": library or "Documents", "personal": bool(personal),
                        "folders": int(folders or 0) - 1, "walked_at": walked,
                        "note": "" if personal else TEAM_SITE_NOTE})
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
                return {"kind": "libraries", "total": len(libraries),
                        "next_offset": offset + PAGE if offset + PAGE < len(libraries)
                        else None, "libraries": page}
            library = by_drive.get(drive_id)
            if library is None:
                raise UserFacing("folder_unknown", WORDS["folder_unknown"], 404)
            here = self._sp_walked(db.db, drive_id, folder_id or library["folder_id"])
            rows = db.db.execute(
                "SELECT drive_id, folder_id, path, name, parent_id, depth FROM walked_folders "
                "WHERE drive_id = ? AND parent_id = ? ORDER BY lower(name)",
                (drive_id, here[1])).fetchall()
            page = rows[offset:offset + PAGE]
            return {"kind": "folder", "library": library,
                    "folder": self._sp_folder_row(library, here, db.db),
                    "trail": self._sp_trail(db.db, library, here),
                    "total": len(rows),
                    "next_offset": offset + PAGE if offset + PAGE < len(rows) else None,
                    "folders": [self._sp_folder_row(library, r, db.db) for r in page]}
        finally:
            db.close()

    @staticmethod
    def _sp_walked(db: Any, drive_id: str, folder_id: str) -> tuple:
        row = db.execute("SELECT drive_id, folder_id, path, name, parent_id, depth FROM "
                         "walked_folders WHERE drive_id = ? AND folder_id = ?",
                         (drive_id, folder_id)).fetchone()
        if row is None:
            raise UserFacing("folder_unknown", WORDS["folder_unknown"], 404)
        return tuple(row)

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
        """(bytes, kind, name, people named, the made file's id or None) of the file to
        save: the reader's made file
        when the artifact names one, else one made from the given text or the chat's
        answer; ``UserFacing`` when there is nothing to save."""
        from .instruct_api import _ADDRESS
        file_id = self._sp_file_id(artifact_id, source_url, reader)
        if file_id:
            data, kind, name = self.instruct_file(reader, file_id)  # type: ignore[attr-defined]
            row = next((r for r in self._uploads()._rows()          # type: ignore[attr-defined]
                        if r.get("file_id") == file_id), {})
            return (data, kind, name or files.file_name(title, kind),
                    list(row.get("people") or ()), file_id)
        text = str(content_markdown or "").strip()
        if not text and artifact_id and artifact_id.startswith("chat:"):
            for detail in self._sp_chat_details(reader, artifact_id):
                answer = detail.get("answer")
                found = next((str(v).strip() for v in (
                    detail.get("direct_answer"), detail.get("markdown"), detail.get("summary"),
                    answer if isinstance(answer, str) else None,
                    *((answer.get("direct_answer"), answer.get("answer"))
                      if isinstance(answer, Mapping) else ())) if v and str(v).strip()), "")
                if found:
                    text = f"# {title}\n\n{found}\n"
                    break
        if not text:
            raise UserFacing("nothing_to_save", WORDS["nothing_to_save"], 422)
        from operating.card_text import mask_served
        from .feedback import clean
        people = {a.lower() for a in _ADDRESS.findall(text)}
        guard = self._instruct_guard()   # type: ignore[attr-defined]
        if guard is not None:
            text = clean(text, guard, max(len(text), 1)) or text
        text = mask_served(text)
        kind = FORMATS.get(str(fmt or "").strip().lower())
        if kind is None:
            raise UserFacing("invalid_request", "That file format is not one the Workbench "
                                                "makes (.xlsx, .docx, .pptx, .csv, .pdf).", 422)
        try:
            data = files.make(kind, text)
        except files.FileRefused as refused:
            words = ("A PDF cannot be made on this server. Choose .docx."
                     if refused.code == "pdf_unavailable" else WORDS["nothing_to_save"])
            raise UserFacing(refused.code, words, 422) from None
        return data, kind, files.file_name(title, kind), sorted(
            people | {a.lower() for a in _ADDRESS.findall(text)}), None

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

        if not filename.lower().endswith("." + kind):
            filename = files.file_name(filename, kind)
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
    print(json.dumps(out, sort_keys=True))
    return 0


__all__ = ["SharePointSaveMixin", "WORDS", "outcome"]


if __name__ == "__main__":
    raise SystemExit(main())
