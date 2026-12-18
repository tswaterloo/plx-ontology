"""The editable workbook grid's routes (``/api/files/sheet``): a workbook opened for editing
and the grid's edits saved back into it (``operating.xlsx_edit``).

* **the door**: a workbook is opened through ``file_pages.opened``, the reader's own door
  (a file Ask made for them, ``file:<id>``; a mail attachment or SharePoint file their access
  opens now). Not one they may open reads as not found. ``may_edit`` is the one place that
  says who may save a workbook: today whoever opens it (a save is a new file kept for the
  saver only, never a change to the original); a shared workbook's rule goes there.
* **versions**: a save never changes a file. The saved workbook is the next version of the
  saver's made item of that workbook (``SheetSaves``, ``UploadDesk.prepare`` with
  ``version_of``, as Ask keeps the files it makes: the one store of made things). Opening
  that workbook again opens its newest version for that person; every version stays and can
  be made the newest again (``restore``: a new version with the older content). Another
  person's saves are never read: the item is the saver's.
* **one writer**: a save names the version it was made on (``base``); when that is no
  longer the newest (another tab saved first) it is refused (409) and nothing is written.
"""
from __future__ import annotations

import re
import threading
import time
from typing import Any, Callable, Optional

from fastapi import Body, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from operating import xlsx_edit
from .errors import UserFacing

SAVE_BODY_MAX = 64 * 1024 * 1024    # a memory bound on one save's body, after sign-in
_LOCK = threading.Lock()
_FILE = re.compile(r"file:(f_[0-9a-f]{24})")


# ------------------------------------------------------------------- the versions

class SheetSaves:
    """A saver's versions of a workbook (module doc), as versions of one made item
    (``operating.made_store``): the workbook itself when it is a file of the saver's (an Ask
    file), else the item the saver's first save made (``meta.sheet_root``: the workbook first
    opened, a mail attachment or a SharePoint file)."""

    def __init__(self, desk: Any) -> None:
        self.desk = desk

    def item(self, keys: tuple[str, ...], root: str) -> Optional[dict[str, Any]]:
        store = self.desk.store
        first = _FILE.fullmatch(root)
        if first:
            held = store.file_item(keys, first.group(1))
            if held is not None:
                return held
        return next((i for i in store.owned_by_any(keys)
                     if (i.get("meta") or {}).get("sheet_root") == root), None)

    def rows(self, keys: tuple[str, ...], root: str) -> list[dict[str, Any]]:
        """The saves of ``root``, oldest first: each version after the workbook itself."""
        item = self.item(keys, root)
        if item is None:
            return []
        first = _FILE.fullmatch(root)
        out = []
        for v in reversed(self.desk.store.version_list(item["id"])):
            if v["n"] == 1 and first and v["file_id"] == first.group(1):
                continue    # the workbook first opened, not a save
            row = {"file_id": v["file_id"], "at": time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(v["at"]))}
            if v["source"] == "restore" and v.get("label"):
                row["restored"] = v["label"]
            out.append(row)
        return out

    def head(self, keys: tuple[str, ...], root: str) -> str:
        item = self.item(keys, root)
        current = self.desk.store.version(item["id"]) if item is not None else None
        return f"file:{current['file_id']}" if current and current.get("file_id") else root

    def commit(self, keys: tuple[str, ...], root: str, base: str,
               make: "Callable[[Optional[str]], dict[str, Any]]") -> Optional[dict[str, Any]]:
        """The version ``make(version_of)`` keeps, as the newest, when ``base`` is still the
        newest version; None (nothing kept) when it is not. One save at a time: the store
        keeps the version only while ``base`` is the item's newest (``strict_version``)."""
        from operating import instruct_files as files
        with _LOCK:
            if self.head(keys, root) != base:
                return None
            on = _FILE.fullmatch(base)
            try:
                row = make(on.group(1) if on and self.item(keys, root) is not None else None)
            except files.FileRefused as refused:
                if refused.code == "overtaken":
                    return None
                raise
            if not on or self.item(keys, root) is None:
                # the first save of a workbook that is not a file of the saver's: its item
                held = self.desk.store.file_item(keys, row["file_id"])
                if held is not None:
                    self.desk.store.merge_meta(held["id"], put={"sheet_root": root})
            return row


def _saves(backend: Any) -> SheetSaves:
    return SheetSaves(backend._uploads())


def _keys(backend: Any, reader: Any) -> tuple[str, ...]:
    fn = getattr(backend, "_upload_reader_keys", None)
    return tuple(fn(reader)) if callable(fn) else (reader.key,)


# ------------------------------------------------------------------- the rules

def may_edit(backend: Any, reader: Any, handle: str) -> None:
    """Who may save edits to the workbook ``handle``: whoever opens it through their own
    door (the save is their own new file; the original is never changed). Raises
    LookupError (read as not found) when they may not."""
    from . import file_pages
    file_pages.opened(backend, reader, handle)


def _open(backend: Any, reader: Any, handle: str) -> tuple[str, str, bytes]:
    """(the newest version's handle, its name, its bytes) of ``handle`` for ``reader``."""
    from . import file_pages
    head = _saves(backend).head(_keys(backend, reader), handle)
    name, data = file_pages.opened(backend, reader, head)
    return head, name, data


def _versions(backend: Any, reader: Any, root: str) -> list[dict[str, Any]]:
    rows = _saves(backend).rows(_keys(backend, reader), root)
    first = _FILE.fullmatch(root)
    out = [{"handle": root, "at": None, "saved": False,
            **({"download_url": f"/api/instruct/files/{first.group(1)}"} if first else {})}]
    out += [{"handle": f"file:{r['file_id']}", "at": r.get("at"), "saved": True,
             "download_url": f"/api/instruct/files/{r['file_id']}",
             **({"restored": r["restored"]} if r.get("restored") else {})} for r in rows]
    return out


CHANGED = ("This workbook was saved from somewhere else since you opened it. Reopen it to "
           "see that version; your edits here are still on screen.")


def _keep(backend: Any, reader: Any, root: str, base: str, name: str, data: bytes,
          restored: Optional[str] = None, *, kind: Optional[str] = None,
          source: str = "grid_edit", changed: str = CHANGED,
          text: Optional[str] = None) -> dict[str, Any]:
    """The new version kept for ``reader`` and recorded as the newest, only while ``base`` is
    still the newest: a save another one overtook keeps no file (409)."""
    from .feedback import _ADDRESS
    # the addresses the file names (``text``: its words when its bytes are not text, a
    # packaged Word or PowerPoint file)
    said = text if text is not None else data.decode("utf-8", "ignore")
    people = sorted({a.lower() for a in _ADDRESS.findall(said)})

    def make(version_of: Optional[str]) -> dict[str, Any]:
        kept = backend._uploads().prepare(
            reader.key, name=name, kind=kind or xlsx_edit.kind(name), data=data, target=None,
            people=people, version_of=version_of, strict_version=version_of is not None,
            source="restore" if restored else source,
            label=restored or None)
        row = {"reader": reader.key, "root": root, "file_id": kept["file_id"], "from": base,
               "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        if restored:
            row["restored"] = restored
        return row
    row = _saves(backend).commit(_keys(backend, reader), root, base, make)
    if row is None:
        raise UserFacing("changed", changed, 409)
    return {"handle": f"file:{row['file_id']}", "file_id": row["file_id"],
            "download_url": f"/api/instruct/files/{row['file_id']}"}


# ------------------------------------------------------------------- the routes

class SheetEdit(BaseModel):
    """A save of the grid: the workbook first opened (``handle``), the version the edits were
    made on (``base``) and the edit (``operating.xlsx_edit.save``)."""
    model_config = ConfigDict(extra="forbid")
    handle: str = Field(..., min_length=3, max_length=2000)
    base: str = Field(..., min_length=3, max_length=2000)
    edit: dict[str, Any]


class SheetRestore(BaseModel):
    """An earlier version made the newest again."""
    model_config = ConfigDict(extra="forbid")
    handle: str = Field(..., min_length=3, max_length=2000)
    base: str = Field(..., min_length=3, max_length=2000)
    version: str = Field(..., min_length=3, max_length=2000)


class SheetSaved(BaseModel):
    """A save's result: the newest version's handle and download, what the person is told
    about the save, and every version."""
    handle: str
    file_id: str
    download_url: str
    notes: list[str] = []
    versions: list[dict[str, Any]] = []


class EditableWorkbook(BaseModel):
    """A workbook opened for editing (``operating.xlsx_edit.editable``) at its newest
    version for this reader (``head``), with every version."""
    model_config = ConfigDict(extra="allow")
    handle: str
    head: str
    name: str
    kind: str
    editable: bool
    download_url: Optional[str] = None
    versions: list[dict[str, Any]] = []
    sheets: list[dict[str, Any]] = []


async def _read_edit(request: Request) -> SheetEdit:
    """The save's body, read after the reader's sign-in was checked (the route's dependency
    runs first; the app's body bound skips this path, ``STREAMED``), up to ``SAVE_BODY_MAX``."""
    stated = request.headers.get("content-length")
    if stated is not None and (not stated.isdigit() or int(stated) > SAVE_BODY_MAX):
        raise UserFacing("too_large", "This workbook's edit is larger than one save takes "
                         f"({SAVE_BODY_MAX >> 20} MiB); download the file to edit it.", 413)
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > SAVE_BODY_MAX:
            raise UserFacing("too_large", "This workbook's edit is larger than one save takes "
                             f"({SAVE_BODY_MAX >> 20} MiB); download the file to edit it.", 413)
        chunks.append(chunk)
    try:
        return SheetEdit.model_validate_json(b"".join(chunks))
    except ValidationError:
        raise UserFacing("bad_edit", "The edit is not one this saves.", 422) from None


def register(app: Any, backend: Any, reader: Any) -> None:
    """The routes on ``app`` (``reader``: the app's reader dependency)."""
    from .auth import Reader

    @app.get("/api/files/sheet", response_model=EditableWorkbook, tags=["search"])
    def sheet_open(handle: str = Query(..., min_length=3, max_length=2000),
                   who: Reader = Depends(reader)) -> JSONResponse:
        """A workbook your access opens, ready to edit in the grid: its newest version you
        saved (or the file itself), every cell's value, formula and format, the sheets'
        layout and charts. Not one you may open reads as not found."""
        try:
            head, name, data = _open(backend, who, handle)
        except LookupError:
            raise UserFacing("not_found", "That file is not one you can open.", 404) from None
        try:
            got = xlsx_edit.editable(data, name)
        except xlsx_edit.EditRefused as why:
            raise UserFacing(why.code, why.message, 422) from None
        m = _FILE.fullmatch(head)
        out = {**got, "handle": handle, "head": head, "kind": xlsx_edit.kind(name),
               "editable": True, "versions": _versions(backend, who, handle),
               "download_url": f"/api/instruct/files/{m.group(1)}" if m else None}
        return JSONResponse(out, headers={"Cache-Control": "private, no-store"})

    @app.post("/api/files/sheet/save", response_model=SheetSaved, tags=["search"],
              openapi_extra={"requestBody": {"required": True, "content": {
                  "application/json": {"schema": SheetEdit.model_json_schema()}}}})
    async def sheet_save(request: Request, who: Reader = Depends(reader)) -> JSONResponse:
        """Save the grid's edits: a new version of the workbook kept for you only (the
        version you edited is kept too). Refused when another save came first (409), the edit
        is not one Excel would keep (422) or it changes nothing (422 ``unchanged``), with
        nothing written. The body is read only
        once you are signed in (``SAVE_BODY_MAX``, a memory bound, said when hit)."""
        body = await _read_edit(request)
        return await run_in_threadpool(_save, body, who)

    def _save(body: SheetEdit, who: Any) -> JSONResponse:
        try:
            may_edit(backend, who, body.handle)
            head, name, data = _open(backend, who, body.handle)
        except LookupError:
            raise UserFacing("not_found", "That file is not one you can open.", 404) from None
        if head != body.base:
            raise UserFacing("changed", CHANGED, 409)
        try:
            saved, notes = xlsx_edit.save(data, name, body.edit)
        except xlsx_edit.EditRefused as why:
            raise UserFacing(why.code, why.message, 422) from None
        got = _keep(backend, who, body.handle, head, name, saved)
        return JSONResponse({**got, "notes": notes,
                             "versions": _versions(backend, who, body.handle)},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/files/sheet/restore", response_model=SheetSaved, tags=["search"])
    def sheet_restore(body: SheetRestore = Body(...),
                      who: Reader = Depends(reader)) -> JSONResponse:
        """Make an earlier version of the workbook the newest again (a new version; none is
        removed)."""
        from . import file_pages
        try:
            may_edit(backend, who, body.handle)
            head, name, _data = _open(backend, who, body.handle)
        except LookupError:
            raise UserFacing("not_found", "That file is not one you can open.", 404) from None
        known = {v["handle"] for v in _versions(backend, who, body.handle)}
        if body.version not in known:
            raise UserFacing("not_found", "That is not a version of this workbook.", 404)
        if head != body.base:
            raise UserFacing("changed", CHANGED, 409)
        try:
            _name, data = file_pages.opened(backend, who, body.version)
        except LookupError:
            raise UserFacing("not_found", "That version is not one you can open.", 404) \
                from None
        got = _keep(backend, who, body.handle, head, name, data, restored=body.version)
        return JSONResponse({**got, "notes": [],
                             "versions": _versions(backend, who, body.handle)},
                            headers={"Cache-Control": "no-store"})


__all__ = ["register", "may_edit", "SheetSaves", "SAVE_BODY_MAX"]
