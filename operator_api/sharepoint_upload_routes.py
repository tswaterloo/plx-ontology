"""Routes for saving a made file to SharePoint or OneDrive (``sharepoint_save``).

* ``GET /api/sharepoint/browse``: the reader's libraries, one folder's sub-folders, or
  every folder matching a search (pages with their total; ``offset`` reaches the rest).
* ``GET /api/sharepoint/check``: whether the reader can save a name into a folder now
  (the folder, its permissions and the name read live).
* ``POST /api/artifacts/sharepoint-upload``: the save itself, only with ``confirm``; a
  typed outcome (``status``, ``reason``, ``message``, ``retry``) for every attempt.
* ``GET /api/sharepoint/folders``: the reader's libraries (each its root folder), for
  the callers that load them ahead of the dialog.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import Depends, Query
from pydantic import BaseModel, Field

from . import models as m
from .auth import Reader
from .errors import UserFacing

_ERR = {code: {"model": m.ErrorResponse} for code in (401, 403, 404, 422, 503)}


class SharePointFolder(BaseModel):
    """A library (its root folder) as the older folder list served it."""
    path: str
    label: str
    drive_id: str = ""
    parent_id: str = ""
    site: str = ""
    file_count: int = 0
    source: str = "capture"


class SharePointFoldersResponse(BaseModel):
    folders: list[SharePointFolder] = Field(default_factory=list)


class SharePointUploadRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=240)
    format: str = Field(default="docx", max_length=32)
    drive_id: str = Field(..., min_length=2, max_length=200)
    folder_id: str = Field(..., min_length=2, max_length=200)
    name: Optional[str] = Field(default=None, max_length=240)
    confirm: bool = False
    content_markdown: str = Field(default="", max_length=60_000)
    artifact_id: Optional[str] = Field(default=None, max_length=160)
    source_url: Optional[str] = Field(default=None, max_length=500)


def _backend_fn(backend: Any, name: str) -> Callable[..., Any]:
    fn = getattr(backend, name, None)
    if not callable(fn):
        raise UserFacing("no_capture", "Saving to SharePoint is not available on this "
                                       "server.", 503)
    return fn


def install(app: Any, backend: Any, reader: Callable[..., Reader]) -> None:
    """Register the SharePoint save routes on ``app``."""

    @app.get("/api/sharepoint/browse", tags=["actions"], responses=_ERR,
             include_in_schema=False)
    def sharepoint_browse(drive_id: Optional[str] = Query(None, max_length=200),
                          folder_id: Optional[str] = Query(None, max_length=200),
                          q: Optional[str] = Query(None, max_length=200),
                          offset: int = Query(0, ge=0),
                          who: Reader = Depends(reader)) -> dict[str, Any]:
        """Where a file can go: libraries, a folder's sub-folders, or matching folders."""
        return _backend_fn(backend, "sharepoint_browse")(
            who, drive_id=drive_id, folder_id=folder_id, q=q, offset=offset)

    @app.get("/api/sharepoint/check", tags=["actions"], responses=_ERR,
             include_in_schema=False)
    def sharepoint_check(drive_id: str = Query(..., max_length=200),
                         folder_id: str = Query(..., max_length=200),
                         name: str = Query(..., min_length=1, max_length=240),
                         who: Reader = Depends(reader)) -> dict[str, Any]:
        """Whether a file of ``name`` can be saved into the folder now (read live)."""
        return _backend_fn(backend, "sharepoint_check")(
            who, drive_id=drive_id, folder_id=folder_id, name=name)

    @app.get("/api/sharepoint/folders", response_model=SharePointFoldersResponse,
             tags=["actions"], responses=_ERR, include_in_schema=False)
    def sharepoint_folders_list(who: Reader = Depends(reader)) -> SharePointFoldersResponse:
        """The reader's libraries, every one (each its root folder)."""
        fn = _backend_fn(backend, "sharepoint_browse")
        rows: list[dict[str, Any]] = []
        offset: Optional[int] = 0
        while offset is not None:
            page = fn(who, offset=offset)
            rows.extend(page["libraries"])
            offset = page.get("next_offset")
        return SharePointFoldersResponse(folders=[SharePointFolder(
            path=f"{r['site']} / {r['library']}", label=r["library"], drive_id=r["drive_id"],
            parent_id=r["folder_id"], site=r["site"], file_count=0) for r in rows])

    @app.post("/api/artifacts/sharepoint-upload", tags=["actions"], responses=_ERR,
              include_in_schema=False)
    def artifact_sharepoint_upload(body: SharePointUploadRequest,
                                   who: Reader = Depends(reader)) -> dict[str, Any]:
        """Save a made file into the chosen folder after the person's confirm."""
        if getattr(getattr(who, "session", None), "view_as", False) \
                or getattr(who, "view_as", False):
            raise UserFacing("view_as_read_only",
                             "Saving is off while viewing as another person.", 403)
        return _backend_fn(backend, "sharepoint_upload_artifact")(
            who, title=body.title, fmt=body.format, drive_id=body.drive_id,
            folder_id=body.folder_id, name=body.name, confirm=body.confirm,
            artifact_id=body.artifact_id, source_url=body.source_url,
            content_markdown=body.content_markdown)
