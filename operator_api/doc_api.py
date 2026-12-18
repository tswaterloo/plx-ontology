"""The document editor's routes (``/api/files/doc``): a Word file, a PowerPoint deck, a
Markdown or text file or a PDF opened for editing in place, and the edits saved back into it
(``operating.office_edit``). A workbook is the grid's (``sheet_api``); this is every other kind.

The same rules as the grid, from the same code (``sheet_api``): a document is opened through
the reader's own door (``file_pages.opened``, ``sheet_api.may_edit``); a save never changes a
file, it is the next version of the saver's made item of that document, kept for them only,
and every version stays and can be made the newest again (``restore``); a save names the
version it was made on (``base``) and is refused (409) when that is no longer the newest.
"""
from __future__ import annotations

from typing import Any

from fastapi import Body, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from operating import office_edit
from . import sheet_api
from .errors import UserFacing

SAVE_BODY_MAX = sheet_api.SAVE_BODY_MAX
CHANGED = ("This document was saved from somewhere else since you opened it. Reopen it to "
           "see that version; your edits here are still on screen.")
NOT_YOURS = "That file is not one you can open."


class DocEdit(BaseModel):
    """A save of the editor: the document first opened (``handle``), the version the edits were
    made on (``base``) and the edit (``operating.office_edit.save``)."""
    model_config = ConfigDict(extra="forbid")
    handle: str = Field(..., min_length=3, max_length=2000)
    base: str = Field(..., min_length=3, max_length=2000)
    edit: dict[str, Any]


class DocRestore(BaseModel):
    """An earlier version made the newest again."""
    model_config = ConfigDict(extra="forbid")
    handle: str = Field(..., min_length=3, max_length=2000)
    base: str = Field(..., min_length=3, max_length=2000)
    version: str = Field(..., min_length=3, max_length=2000)


class DocSaved(BaseModel):
    """A save's result: the newest version's handle and download, and every version."""
    handle: str
    file_id: str
    download_url: str
    notes: list[str] = []
    versions: list[dict[str, Any]] = []


class FileVersions(BaseModel):
    """A file's newest version for this reader and every version."""
    handle: str
    head: str
    versions: list[dict[str, Any]] = []


class EditableDoc(BaseModel):
    """A document opened for editing (``operating.office_edit.editable``) at its newest version
    for this reader (``head``), with every version."""
    model_config = ConfigDict(extra="allow")
    handle: str
    head: str
    name: str
    kind: str
    editable: bool
    download_url: str | None = None
    versions: list[dict[str, Any]] = []


async def _read_edit(request: Request) -> DocEdit:
    """The save's body, read after the reader's sign-in was checked, up to ``SAVE_BODY_MAX``."""
    too_large = UserFacing("too_large", "This document's edit is larger than one save takes "
                           f"({SAVE_BODY_MAX >> 20} MiB); download the file to edit it.", 413)
    stated = request.headers.get("content-length")
    if stated is not None and (not stated.isdigit() or int(stated) > SAVE_BODY_MAX):
        raise too_large
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > SAVE_BODY_MAX:
            raise too_large
        chunks.append(chunk)
    try:
        return DocEdit.model_validate_json(b"".join(chunks))
    except ValidationError:
        raise UserFacing("bad_edit", "The edit is not one this saves.", 422) from None


def _keep(backend: Any, who: Any, root: str, base: str, name: str, data: bytes,
          restored: str | None = None) -> dict[str, Any]:
    try:
        text = office_edit.words(data, name)
    except office_edit.EditRefused as why:
        raise UserFacing(why.code, why.message, 422) from None
    return sheet_api._keep(backend, who, root, base, name, data, restored, kind=office_edit.kind(name),
                           source="inline_edit", changed=CHANGED, text=text)


def register(app: Any, backend: Any, reader: Any) -> None:
    """The routes on ``app`` (``reader``: the app's reader dependency)."""
    from .auth import Reader

    @app.get("/api/files/doc", response_model=EditableDoc, tags=["search"])
    def doc_open(handle: str = Query(..., min_length=3, max_length=2000),
                 who: Reader = Depends(reader)) -> JSONResponse:
        """A document your access opens, ready to edit in place: its newest version you saved
        (or the file itself) as the editor draws it, with every version. Not one you may open
        reads as not found; a kind this does not edit is said (422)."""
        try:
            head, name, data = sheet_api._open(backend, who, handle)
        except LookupError:
            raise UserFacing("not_found", NOT_YOURS, 404) from None
        try:
            got = office_edit.editable(data, name)
        except office_edit.EditRefused as why:
            raise UserFacing(why.code, why.message, 422) from None
        m = sheet_api._FILE.fullmatch(head)
        out = {"doc": got, "handle": handle, "head": head, "name": name,
               "kind": office_edit.kind(name), "editable": True,
               "versions": sheet_api._versions(backend, who, handle),
               "download_url": f"/api/instruct/files/{m.group(1)}" if m else None}
        return JSONResponse(out, headers={"Cache-Control": "private, no-store"})

    @app.get("/api/files/versions", response_model=FileVersions, tags=["search"])
    def file_versions(handle: str = Query(..., min_length=3, max_length=2000),
                      who: Reader = Depends(reader)) -> JSONResponse:
        """The newest version of a file you saved in the grid or the document editor, and
        every version (the file itself first): what a viewer shows once you saved one. Not one
        you may open reads as not found."""
        try:
            sheet_api.may_edit(backend, who, handle)
        except LookupError:
            raise UserFacing("not_found", NOT_YOURS, 404) from None
        keys = sheet_api._keys(backend, who)
        return JSONResponse({"handle": handle, "head": sheet_api._saves(backend).head(keys, handle),
                             "versions": sheet_api._versions(backend, who, handle)},
                            headers={"Cache-Control": "private, no-store"})

    @app.post("/api/files/doc/save", response_model=DocSaved, tags=["search"],
              openapi_extra={"requestBody": {"required": True, "content": {
                  "application/json": {"schema": DocEdit.model_json_schema()}}}})
    async def doc_save(request: Request, who: Reader = Depends(reader)) -> JSONResponse:
        """Save the editor's edits: a new version of the document kept for you only (the
        version you edited is kept too). Refused when another save came first (409), the edit
        is not one this saves (422) or it changes nothing (422 ``unchanged``), with nothing
        written."""
        body = await _read_edit(request)
        return await run_in_threadpool(_save, body, who)

    def _save(body: DocEdit, who: Any) -> JSONResponse:
        try:
            sheet_api.may_edit(backend, who, body.handle)
            head, name, data = sheet_api._open(backend, who, body.handle)
        except LookupError:
            raise UserFacing("not_found", NOT_YOURS, 404) from None
        if head != body.base:
            raise UserFacing("changed", CHANGED, 409)
        try:
            saved, notes = office_edit.save(data, name, body.edit)
        except office_edit.EditRefused as why:
            raise UserFacing(why.code, why.message, 422) from None
        got = _keep(backend, who, body.handle, head, name, saved)
        return JSONResponse({**got, "notes": notes,
                             "versions": sheet_api._versions(backend, who, body.handle)},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/files/doc/restore", response_model=DocSaved, tags=["search"])
    def doc_restore(body: DocRestore = Body(...), who: Reader = Depends(reader)) -> JSONResponse:
        """Make an earlier version of the document the newest again (a new version; none is
        removed)."""
        from . import file_pages
        try:
            sheet_api.may_edit(backend, who, body.handle)
            head, name, _data = sheet_api._open(backend, who, body.handle)
        except LookupError:
            raise UserFacing("not_found", NOT_YOURS, 404) from None
        known = {v["handle"] for v in sheet_api._versions(backend, who, body.handle)}
        if body.version not in known:
            raise UserFacing("not_found", "That is not a version of this document.", 404)
        if head != body.base:
            raise UserFacing("changed", CHANGED, 409)
        try:
            _name, data = file_pages.opened(backend, who, body.version)
        except LookupError:
            raise UserFacing("not_found", "That version is not one you can open.", 404) from None
        got = _keep(backend, who, body.handle, head, name, data, restored=body.version)
        return JSONResponse({**got, "notes": [],
                             "versions": sheet_api._versions(backend, who, body.handle)},
                            headers={"Cache-Control": "no-store"})


__all__ = ["register", "SAVE_BODY_MAX"]
