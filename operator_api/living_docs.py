"""Living documents: what Ask writes (an answer, a Word file it made) or a Word file the
person opens, kept as a document they edit in the chat (the app's ``living-doc`` component).

Routes (all under ``/api/ask-docs``, every one through the reader's own door):

* ``POST /api/ask-docs``: open a document from an answer's text (``markdown`` with its
  ``answer_id``), a file Ask made for the reader (``file_id``, read through
  ``instruct_file``), or an original the reader may open (``source``, read through
  ``file_finder.original``). The same origin opened again by the same person is the same
  document, with every edit since.
* ``GET /api/ask-docs/{id}``: the document, its comments and its version list.
* ``PUT /api/ask-docs/{id}``: save the content (``rev``: the revision it was edited from; an
  older one is refused 409 ``doc_changed``, never written over).
* ``GET /api/ask-docs/{id}/versions/{n}`` and ``POST .../restore``: version history.
* ``POST /api/ask-docs/{id}/comments``, ``POST .../comments/{cid}/replies``,
  ``PATCH .../comments/{cid}`` (resolve, reopen), ``DELETE .../comments/{cid}``.
* ``GET /api/ask-docs/{id}/export.{docx|pdf|md}``: the document as a file.
* ``POST /api/ask-docs/{id}/file``: save it as a Word file among the reader's Ask files; for a
  document opened from a file Ask made, this is that file saved back (a new Word file under
  the same name, the earlier one kept as it was: files are named by their content).
* ``POST /api/ask-docs/markdown``: Markdown (an Ask answer) as document content, for the
  editor to put a rewritten part in place.

Storage (``DocStore``): each document is an item of the one store of made things
(``operating.made_store``, Postgres schema ``made``; in memory without Postgres; until 12-15
JSON files under ``<state>/ask_docs``), written whole under a per-document lock held across
API processes, each of its versions a version of the item. Each document carries an ``acl`` (today: its
owner) and a ``rev``; sharing adds principals to ``acl`` and real-time editing can keep a
shared Yjs state beside ``content`` (the same ProseMirror JSON, ``operating.living_doc``)
without changing either. A document is never shown to anyone the ``acl`` does not list: any
other id reads as not found. Viewing as someone, nothing is written.

Evidence label of the tests: ``isolated-fixture``."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import logging
import re
import secrets
from typing import Any, Callable, Literal, Optional
from urllib.parse import quote

from fastapi import Depends, Path as PathParam
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from operating import living_doc as ld

from .auth import Reader
from .errors import UserFacing

LOG = logging.getLogger("operator_api.living_docs")
DOC_ID = ld.DOC_ID
# Edits by the same person within this long of the last version are that version (one
# version per sitting); a named step (an Ask rewrite, a restore) is always a version of its own.
SITTING = timedelta(minutes=10)
NOT_FOUND = UserFacing("not_found", "That document is not one of yours.", 404)
VIEWING_AS = UserFacing("view_as_read_only",
                        "You're viewing as someone else: documents can't be changed.", 403)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _when(at: str) -> datetime:
    return datetime.strptime(at, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------- store

DocStore = ld.DocStore      # the documents' storage: the one store of made things


# ---------------------------------------------------------------- the door

def may(doc: dict[str, Any], who: Reader, need: Literal["read", "edit", "own"]) -> bool:
    """True when ``doc``'s acl gives ``who`` ``need``. Today every document has its owner
    alone."""
    rank = {"read": 0, "comment": 1, "edit": 2, "own": 3}
    for entry in doc.get("acl") or []:
        if entry.get("principal") == who.key and rank.get(entry.get("role"), -1) >= rank[need]:
            return True
    return False


def _viewing_as(who: Reader) -> bool:
    return bool(getattr(getattr(who, "session", None), "view_as", False))


def _acl_door(store: DocStore, who: Reader, doc_id: str, need: Literal["read", "edit", "own"]) -> dict[str, Any]:
    if need != "read" and _viewing_as(who):
        raise VIEWING_AS
    doc = store.get(doc_id)
    if doc is None or not may(doc, who, need):
        raise NOT_FOUND
    return doc


def _refused(exc: ld.DocRefused) -> UserFacing:
    words = {
        "not_a_word_file": "That file isn't a Word document, so it can't open as a document.",
        "file_too_large": "That Word file is too large to open here.",
        "unsafe_xml": "That Word file can't be opened safely.",
        "unsafe_link": "A link in the document isn't a web, mail or phone address.",
        "image_not_embedded": "A picture in the document isn't embedded in it.",
    }
    return UserFacing(f"doc_{exc.code}", words.get(exc.code, f"The document can't be kept ({exc.code})."), 422)


# ---------------------------------------------------------------- bodies

class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DocOpen(_Body):
    markdown: Optional[str] = Field(None, description="An answer's text (Markdown).")
    answer_id: Optional[str] = Field(None, max_length=120)
    conversation_id: Optional[str] = Field(None, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    file_id: Optional[str] = Field(None, pattern=r"^f_[0-9a-f]{24}$")
    source: Optional[str] = Field(None, min_length=3, max_length=2000)
    title: Optional[str] = Field(None, max_length=300)


class DocSave(_Body):
    rev: int = Field(ge=0)
    content: dict[str, Any]
    title: Optional[str] = Field(None, max_length=300)
    label: Optional[str] = Field(None, max_length=200, description="A named version (an Ask rewrite, a restore).")
    mode: Optional[Literal["edit", "suggest"]] = None


class DocRestore(_Body):
    rev: int = Field(ge=0)


class CommentNew(_Body):
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$", description="The id the comment mark in the content carries.")
    body: str = Field(min_length=1, max_length=20000)
    quote: str = Field("", max_length=20000)


class ReplyNew(_Body):
    body: str = Field(min_length=1, max_length=20000)


class CommentSet(_Body):
    resolved: bool


class MarkdownIn(_Body):
    markdown: str


class ContentIn(_Body):
    content: dict[str, Any]


# ---------------------------------------------------------------- shapes sent

def _shown(doc: dict[str, Any], versions: list[dict[str, Any]], who: Reader) -> dict[str, Any]:
    return {
        "id": doc["id"], "title": doc.get("title") or "", "rev": doc["rev"],
        "content": doc["content"], "mode": doc.get("mode") or "edit",
        "origin": {k: v for k, v in (doc.get("origin") or {}).items() if k != "key"},
        "created_at": doc["created_at"], "updated_at": doc["updated_at"],
        "comments": doc.get("comments") or [],
        "import_notes": doc.get("import_notes") or [],
        "file": doc.get("file"),
        "role": next((e.get("role") for e in doc.get("acl") or [] if e.get("principal") == who.key), None),
        "versions": [{k: v.get(k) for k in ("n", "rev", "at", "by", "label")} for v in versions],
    }


def _sent(body: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- the routes

def install(app: Any, backend: Any, reader: Callable[..., Reader],
            store: Optional[DocStore] = None) -> DocStore:
    """Register the living-document routes on ``app`` (module doc)."""
    # one store per backend: every app over it (each reader's) reads the same documents
    docs = store or getattr(backend, "_living_doc_store", None) \
        or DocStore.for_backend(backend)
    backend._living_doc_store = docs
    app.state.living_docs = docs
    errs = {401: {"description": "not signed in"}, 404: {"description": "not yours"},
            409: {"description": "changed since"}, 422: {"description": "refused"}}

    def _original_still_open(doc: dict[str, Any], who: Reader) -> None:
        """A document opened from a file is shown only while its reader may still open that
        file (the file's own door, now): access lost since is refused like any other."""
        origin = doc.get("origin") or {}
        try:
            if origin.get("kind") == "file":
                backend.instruct_file(who, str(origin.get("file_id")))
            elif origin.get("kind") == "source":
                from . import file_finder
                file_finder.original(backend, who, str(origin.get("source")))
        except UserFacing:
            raise NOT_FOUND from None
        except LookupError as exc:
            if str(exc.args[0] if exc.args else "") == "original_not_held":
                return   # still theirs to open; only the bytes were not kept
            raise NOT_FOUND from None
        except ValueError:
            raise NOT_FOUND from None

    def _door(store: DocStore, who: Reader, doc_id: str, need: Literal["read", "edit", "own"]) -> dict[str, Any]:
        """The one door of every route: the document's acl, then its origin still open to
        the reader now (a document opened from a file they have since lost is not theirs)."""
        doc = _acl_door(store, who, doc_id, need)
        _original_still_open(doc, who)
        return doc

    def _new_doc(who: Reader, origin: dict[str, Any], content: dict[str, Any], title: str,
                 comments: list[dict[str, Any]], notes: list[dict[str, Any]], label: str) -> dict[str, Any]:
        at = _now()
        doc = {"id": "d_" + secrets.token_hex(12), "schema": 1, "owner": who.key,
               "acl": [{"principal": who.key, "role": "own", "name": who.display_name}],
               "origin": origin, "title": title or ld.title_of(content) or "Untitled document",
               "created_at": at, "updated_at": at, "rev": 1, "content": content, "mode": "edit",
               "comments": comments, "import_notes": notes, "file": None}
        docs.put(doc)
        docs.put_versions(doc["id"], [{"n": 1, "rev": 1, "at": at, "by": who.display_name,
                                      "label": label, "content": content, "title": doc["title"]}])
        return doc

    @app.post("/api/ask-docs", tags=["ask"], responses=errs)
    def doc_open(body: DocOpen, who: Reader = Depends(reader)) -> JSONResponse:
        """Open a document from an answer, a file Ask made for you, or an original you may
        open; the same one again opens the same document with your edits."""
        if _viewing_as(who):
            raise VIEWING_AS
        given = [k for k in ("markdown", "file_id", "source") if getattr(body, k) is not None]
        if len(given) != 1:
            raise UserFacing("doc_origin", "Open a document from one answer, file or original.", 422)
        if body.markdown is not None:
            if not body.answer_id:
                raise UserFacing("doc_origin", "An answer's document needs the answer it is from.", 422)
            key = f"answer:{body.answer_id}"
            origin = {"kind": "answer", "answer_id": body.answer_id,
                      "conversation_id": body.conversation_id, "key": key}
        elif body.file_id is not None:
            key = f"file:{body.file_id}"
            origin = {"kind": "file", "file_id": body.file_id,
                      "conversation_id": body.conversation_id, "key": key}
        else:
            key = f"source:{body.source}"
            origin = {"kind": "source", "source": body.source, "key": key}
        with docs.locked("origins"):
            got = docs.by_origin(who.key, key)
            doc = docs.get(got) if got else None
            if doc is not None and may(doc, who, "read"):
                _original_still_open(doc, who)
                return _sent(_shown(doc, docs.versions(doc["id"]), who))
            comments: list[dict[str, Any]] = []
            notes: list[dict[str, Any]] = []
            title = body.title or ""
            if body.markdown is not None:
                content = ld.validate(ld.from_markdown(body.markdown))
                label = "Made from the answer"
            else:
                if body.file_id is not None:
                    data, kind, name = backend.instruct_file(who, body.file_id)   # its own door
                    if kind != "docx":
                        raise UserFacing("doc_not_word", "Only a Word file opens as a document.", 422)
                else:
                    from . import file_finder
                    try:
                        got_file = file_finder.original(backend, who, str(body.source))
                    except ValueError:
                        raise NOT_FOUND from None
                    except LookupError as exc:
                        if str(exc.args[0] if exc.args else "") == "original_not_held":
                            raise UserFacing("original_not_held",
                                             "Only that file's text was kept, not the Word file.", 410) from None
                        raise NOT_FOUND from None
                    data, name = got_file.content, got_file.name
                try:
                    read = ld.from_docx(data)
                except ld.DocRefused as exc:
                    raise _refused(exc) from None
                content, notes = read["content"], read["notes"]
                comments = [{"id": c["id"], "body": c["text"], "quote": "", "by": c["author"] or "Word",
                             "at": c["date"] or _now(), "resolved": False, "replies": [], "imported": True}
                            for c in read["comments"]]
                origin["name"] = name
                title = title or re.sub(r"\.docx$", "", name or "", flags=re.I)
                label = f"Opened from {name}" if name else "Opened from the Word file"
            doc = _new_doc(who, origin, content, title, comments, notes, label)
            docs.keep_origin(who.key, key, doc["id"])
        LOG.info("living doc %s opened from %s", doc["id"], origin["kind"])
        return _sent(_shown(doc, docs.versions(doc["id"]), who), 201)

    @app.post("/api/ask-docs/markdown", tags=["ask"], responses=errs)
    def doc_markdown(body: MarkdownIn, who: Reader = Depends(reader)) -> JSONResponse:
        """Markdown (an Ask answer) as document content."""
        return _sent({"content": ld.validate(ld.from_markdown(body.markdown))})

    @app.post("/api/ask-docs/as-markdown", tags=["ask"], responses=errs)
    def doc_as_markdown(body: ContentIn, who: Reader = Depends(reader)) -> JSONResponse:
        """Document content as Markdown (what Ask reads when it rewrites a part)."""
        try:
            return _sent({"markdown": ld.to_markdown(ld.validate(body.content))})
        except ld.DocRefused as exc:
            raise _refused(exc) from None

    @app.get("/api/ask-docs/{doc_id}", tags=["ask"], responses=errs)
    def doc_get(doc_id: str = PathParam(..., pattern=DOC_ID), who: Reader = Depends(reader)) -> JSONResponse:
        """One of your documents with its comments and versions."""
        doc = _door(docs, who, doc_id, "read")
        return _sent(_shown(doc, docs.versions(doc_id), who))

    @app.put("/api/ask-docs/{doc_id}", tags=["ask"], responses=errs)
    def doc_save(body: DocSave, doc_id: str = PathParam(..., pattern=DOC_ID),
                 who: Reader = Depends(reader)) -> JSONResponse:
        """Save the document's content (from revision ``rev``)."""
        try:
            content = ld.validate(body.content)
        except ld.DocRefused as exc:
            raise _refused(exc) from None
        with docs.locked(doc_id):
            doc = _door(docs, who, doc_id, "edit")
            if body.rev != doc["rev"]:
                return _sent({"error": {"code": "doc_changed", "message":
                                        "This document changed in another window; it has been reloaded."}}, 409)
            at = _now()
            doc["content"] = content
            doc["rev"] += 1
            doc["updated_at"] = at
            if body.title is not None:
                doc["title"] = body.title.strip() or doc["title"]
            if body.mode is not None:
                doc["mode"] = body.mode
            versions = docs.versions(doc_id)
            last = versions[-1] if versions else None
            entry = {"rev": doc["rev"], "at": at, "by": who.display_name, "content": content,
                     "title": doc["title"]}
            sitting = (last is not None and body.label is None and last.get("label") == "Edited"
                       and last.get("by") == who.display_name and _when(at) - _when(last["started"]) < SITTING)
            if sitting:
                last.update(entry)
            else:
                versions.append({"n": len(versions) + 1, "label": body.label or "Edited", "started": at, **entry})
            docs.put(doc)
            docs.put_versions(doc_id, versions)
        return _sent(_shown(doc, versions, who))

    @app.get("/api/ask-docs/{doc_id}/versions/{n}", tags=["ask"], responses=errs)
    def doc_version(n: int, doc_id: str = PathParam(..., pattern=DOC_ID),
                    who: Reader = Depends(reader)) -> JSONResponse:
        """One version's content, as it was."""
        _door(docs, who, doc_id, "read")
        versions = docs.versions(doc_id)
        if not 1 <= n <= len(versions):
            raise UserFacing("not_found", "That version is not in this document's history.", 404)
        v = versions[n - 1]
        return _sent({k: v.get(k) for k in ("n", "rev", "at", "by", "label", "title", "content")})

    @app.post("/api/ask-docs/{doc_id}/versions/{n}/restore", tags=["ask"], responses=errs)
    def doc_restore(body: DocRestore, n: int, doc_id: str = PathParam(..., pattern=DOC_ID),
                    who: Reader = Depends(reader)) -> JSONResponse:
        """Make version ``n`` the document again (the current one stays in the history)."""
        with docs.locked(doc_id):
            doc = _door(docs, who, doc_id, "edit")
            if body.rev != doc["rev"]:
                return _sent({"error": {"code": "doc_changed", "message":
                                        "This document changed in another window; it has been reloaded."}}, 409)
            versions = docs.versions(doc_id)
            if not 1 <= n <= len(versions):
                raise UserFacing("not_found", "That version is not in this document's history.", 404)
            at = _now()
            doc["content"] = copy.deepcopy(versions[n - 1]["content"])
            doc["title"] = versions[n - 1].get("title") or doc["title"]
            doc["rev"] += 1
            doc["updated_at"] = at
            versions.append({"n": len(versions) + 1, "rev": doc["rev"], "at": at, "started": at,
                             "by": who.display_name, "label": f"Restored version {n}",
                             "content": doc["content"], "title": doc["title"]})
            docs.put(doc)
            docs.put_versions(doc_id, versions)
        return _sent(_shown(doc, versions, who))

    def _comment(doc: dict[str, Any], cid: str) -> dict[str, Any]:
        for c in doc.get("comments") or []:
            if c.get("id") == cid:
                return c
        raise UserFacing("not_found", "That comment is not on this document.", 404)

    @app.post("/api/ask-docs/{doc_id}/comments", tags=["ask"], responses=errs)
    def comment_new(body: CommentNew, doc_id: str = PathParam(..., pattern=DOC_ID),
                    who: Reader = Depends(reader)) -> JSONResponse:
        """A comment on the part of the document its mark covers."""
        with docs.locked(doc_id):
            doc = _door(docs, who, doc_id, "edit")
            if any(c.get("id") == body.id for c in doc.get("comments") or []):
                raise UserFacing("comment_exists", "That comment is already on this document.", 409)
            doc.setdefault("comments", []).append({
                "id": body.id, "body": body.body, "quote": body.quote, "by": who.display_name,
                "by_key": who.key, "at": _now(), "resolved": False, "replies": []})
            docs.put(doc)
        return _sent(_shown(doc, docs.versions(doc_id), who), 201)

    @app.post("/api/ask-docs/{doc_id}/comments/{cid}/replies", tags=["ask"], responses=errs)
    def comment_reply(body: ReplyNew, cid: str, doc_id: str = PathParam(..., pattern=DOC_ID),
                      who: Reader = Depends(reader)) -> JSONResponse:
        """A reply under a comment."""
        with docs.locked(doc_id):
            doc = _door(docs, who, doc_id, "edit")
            c = _comment(doc, cid)
            c.setdefault("replies", []).append({"id": "r_" + secrets.token_hex(6), "body": body.body,
                                                "by": who.display_name, "by_key": who.key, "at": _now()})
            docs.put(doc)
        return _sent(_shown(doc, docs.versions(doc_id), who), 201)

    @app.patch("/api/ask-docs/{doc_id}/comments/{cid}", tags=["ask"], responses=errs)
    def comment_set(body: CommentSet, cid: str, doc_id: str = PathParam(..., pattern=DOC_ID),
                    who: Reader = Depends(reader)) -> JSONResponse:
        """Resolve a comment, or open it again."""
        with docs.locked(doc_id):
            doc = _door(docs, who, doc_id, "edit")
            c = _comment(doc, cid)
            c["resolved"] = body.resolved
            c["resolved_by"] = who.display_name if body.resolved else None
            docs.put(doc)
        return _sent(_shown(doc, docs.versions(doc_id), who))

    @app.delete("/api/ask-docs/{doc_id}/comments/{cid}", tags=["ask"], responses=errs)
    def comment_delete(cid: str, doc_id: str = PathParam(..., pattern=DOC_ID),
                       who: Reader = Depends(reader)) -> JSONResponse:
        """Take one of your own comments off (its thread with it)."""
        with docs.locked(doc_id):
            doc = _door(docs, who, doc_id, "edit")
            c = _comment(doc, cid)
            if c.get("by_key") not in (None, who.key) and not c.get("imported"):
                raise UserFacing("not_your_comment", "Only the person who wrote a comment can delete it.", 403)
            doc["comments"] = [x for x in doc["comments"] if x.get("id") != cid]
            docs.put(doc)
        return _sent(_shown(doc, docs.versions(doc_id), who))

    def _file_name(doc: dict[str, Any]) -> str:
        name = (doc.get("origin") or {}).get("name") or doc.get("title") or "Document"
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", name).strip() or "Document"
        return name if name.lower().endswith(".docx") else f"{name}.docx"

    def _docx(doc: dict[str, Any], who: Reader) -> bytes:
        return ld.to_docx(doc["content"], title=doc.get("title") or "",
                          comments=doc.get("comments") or [], author=who.display_name)

    @app.get("/api/ask-docs/{doc_id}/export.{fmt}", tags=["ask"], responses=errs)
    def doc_export(fmt: str = PathParam(..., pattern="^(docx|pdf|md)$"),
                   doc_id: str = PathParam(..., pattern=DOC_ID), who: Reader = Depends(reader)) -> Response:
        """The document as a Word file (suggestions as tracked changes, comments as Word
        comments), a PDF, or Markdown."""
        doc = _door(docs, who, doc_id, "read")
        name = _file_name(doc)
        if fmt == "docx":
            data = _docx(doc, who)
        elif fmt == "md":
            data = ld.to_markdown(doc["content"]).encode("utf-8")
            name = name[:-5] + ".md"
        else:
            from operating import html_print
            try:
                data = html_print.html_pdf(ld.to_html(doc["content"], doc.get("title") or ""))
            except html_print.PdfRefused as why:
                LOG.warning("living doc pdf refused: %s", why)
                raise UserFacing("pdf_unavailable", "The PDF can't be made on this server right now; "
                                 "download the Word file instead.", 503) from None
            name = name[:-5] + ".pdf"
        plain = re.sub(r"[^A-Za-z0-9 ._()-]", "_", name)
        from operating.instruct_files import content_type
        return Response(data, media_type=content_type(fmt), headers={
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(name, safe='')}"})

    @app.post("/api/ask-docs/{doc_id}/file", tags=["ask"], responses=errs)
    def doc_file(doc_id: str = PathParam(..., pattern=DOC_ID), who: Reader = Depends(reader)) -> JSONResponse:
        """Save the document as a Word file among your Ask files (a file Ask made: saved
        back under its own name; its earlier bytes stay as they were)."""
        with docs.locked(doc_id):
            doc = _door(docs, who, doc_id, "edit")
            data = _docx(doc, who)
            name = _file_name(doc)
            uploads = backend._uploads()
            row = uploads.prepare(who.key, name=name, kind="docx", data=data, target=None)
            doc["file"] = {"file_id": row["file_id"], "name": name, "rev": doc["rev"], "at": _now(),
                           "size": len(data), "download_url": f"/api/instruct/files/{row['file_id']}",
                           "replaces": (doc.get("origin") or {}).get("file_id")}
            docs.put(doc)
        return _sent(_shown(doc, docs.versions(doc_id), who))

    return docs


__all__ = ["DocStore", "install", "may"]
