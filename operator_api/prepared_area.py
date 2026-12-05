"""The prepared writes of the app (``operating.prepared_writes``): the person's own write
tools for the Ask (``prepared_tools``), their prepared changes and the two-step confirm
(``/api/prepared...``), one desk over the autopilot's write state and executor.

"Could the person do this themselves" (``_pw_may``) reuses each system's own permission
source, never a new one:

* mail and calendar: their own mailbox and calendar (the executor forces both);
* BC: the write grants file (``write_intents.WriteGrants``, ``bc:<entity set>``);
* SharePoint files (upload, replace): the write or owner role the capture recorded on the
  folder or the file (``instruct_files.folder_writable``, as the upload desk reads it);
  SharePoint lists: the write grants file (``sharepoint:list:<list id>``);
* Mission Control: approving a gate needs an MC admin/owner role in the approver roster
  (``operating/approver_roster.json``, ``mc_role``) and never one the person requested;
  a task note needs the person on that roster;
* Planner, Teams and Portal: the write grants file (``<system>:<plan, chat or entity>``):
  no membership is read yet, so nobody holds one unless the owner granted it.

Anything else, or a source that cannot be read, refuses (fail closed). A full reader
(the owner, the CEO) skips this check only.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
import re
from typing import Any, Mapping, Optional

from operating import file_measure
from operating import prepared_writes as pw

from . import models as m
from .auth import Reader
from .errors import UserFacing
from .teams_connect import TeamsConnectMixin
from .service_login import outside_world

LOG = logging.getLogger(__name__)


# the spec is the desk's (an autopilot job proposes edits with the same one)
DOC_TOOL = pw.DOC_TOOL_SPEC
# what one edit names (``doc_edit.edit``)
EDIT_KEYS = (
    "find", "replace", "sheet", "cell", "value", "changes", "fields",
    "add_sheet", "append_rows", "named_cells",
)


def _flatten_change_text(value: Any) -> list[str]:
    """Extract every string key/value from nested change payloads for people-exclusion checks."""
    out: list[str] = []
    if isinstance(value, Mapping):
        for k, v in value.items():
            out.append(str(k))
            out.extend(_flatten_change_text(v))
    elif isinstance(value, (list, tuple)):
        for item in value:
            out.extend(_flatten_change_text(item))
    elif value is not None:
        out.append(str(value))
    return out


EDIT_MADE_NOTE = file_measure.note("edited_copy.made")


class DocumentEditMixin:
    """``plx.edit_document``: the general document edit (``operating.doc_edit``) over a
    file the reader may read. The bytes are the capture's of exactly the cited version,
    read only after the reader's own host opened that citation (their source gate); the
    write is a ``file_replace`` over that version's eTag, so a file changed since is
    refused by SharePoint (412), never overwritten."""

    prepared_doc_read: Any = None   # tests: (reader, citation) -> (name, bytes, etag) | None
    prepared_doc_text: Any = None   # tests: (reader, citation) -> (name, text, etag) | None

    def _sp_store_dir(self) -> Optional[Path]:
        """Resolve the state directory containing ``sharepoint-capture/capture.db`` whether
        ``sharepoint_capture_dir`` points to the state root or directly to the
        ``sharepoint-capture`` subdirectory, falling back to ``state_dir``."""
        from integrations import capture_sharepoint as cs
        candidates = [
            getattr(self, "sharepoint_capture_dir", None),
            getattr(self, "state_dir", None),
            getattr(getattr(self, "agent_ask", None), "state_dir", None),
        ]
        for raw in candidates:
            if not raw:
                continue
            p = Path(raw).expanduser()
            if cs.store_exists(p):
                return p
            if p.name == cs.STORE_DIR and (p / cs.DB_FILE).is_file() and cs.store_exists(p.parent):
                return p.parent
        return None

    def _mail_store_dir(self) -> Optional[Path]:
        """Resolve the state directory containing ``mail-capture/capture.db`` whether
        ``mail_capture_dir`` points to the state root or directly to ``mail-capture``."""
        from integrations import capture_mail as cm
        candidates = [
            getattr(self, "mail_capture_dir", None),
            getattr(self, "state_dir", None),
            getattr(getattr(self, "agent_ask", None), "state_dir", None),
        ]
        for raw in candidates:
            if not raw:
                continue
            p = Path(raw).expanduser()
            if cm.store_exists(p):
                return p
            if p.name == cm.STORE_DIR and (p / cm.DB_FILE).is_file() and cm.store_exists(p.parent):
                return p.parent
        return None

    @staticmethod
    def _read_sp_blob(store: Any, digest: Any) -> Optional[bytes]:
        """Read a SharePoint capture blob by SHA-256 from ``store`` (raw or compressed),
        falling back to the configured offload blob directory if present, always verifying
        exact SHA-256 integrity."""
        import os
        from integrations import capture_sharepoint as cs
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            return None
        try:
            return store.blob(digest)
        except cs.CaptureError as exc:
            if "mismatch" in str(exc):
                return None
        except PermissionError as exc:
            LOG.warning("sharepoint blob permission denied for sha256=%s: %s", digest[:12], exc)
        except OSError:
            pass
        offload_root = os.environ.get(
            "PLX_SHAREPOINT_OFFLOAD_BLOBS",
            "/data2/plx-offload/sharepoint-capture-blobs",
        )
        if offload_root:
            offload_sha = Path(offload_root) / "sha256"
            try:
                if offload_sha.is_dir() and offload_sha.resolve() != store.blobs.resolve():
                    raw = cs.blob_path(offload_sha, digest)
                    packed = cs.blob_path(offload_sha, digest, cs.COMPRESSED_SUFFIX)
                    content: Optional[bytes] = None
                    if raw.is_file():
                        content = raw.read_bytes()
                    elif packed.is_file():
                        content = cs.inflate(packed.read_bytes())
                    if content is not None and hashlib.sha256(content).hexdigest() == digest:
                        return content
            except PermissionError as exc:
                LOG.warning(
                    "sharepoint offload blob permission denied for sha256=%s: %s",
                    digest[:12],
                    exc,
                )
                return None
            except (OSError, cs.CaptureError):
                return None
        return None

    @staticmethod
    def _sp_row_name(row: Mapping[str, Any]) -> str:
        record = json.loads(row.get("record") or "{}")
        return str(record.get("name") or str(row.get("path") or "").rsplit("/", 1)[-1])

    def _pw_doc_bytes(
        self,
        reader: Reader,
        citation: str,
        *,
        allow_current_fallback: bool = False,
    ) -> Optional[tuple[str, bytes, str]]:
        if self.prepared_doc_read is not None:
            return self.prepared_doc_read(reader, citation)
        from integrations import capture_sharepoint as cs
        from integrations.live_source_guard import parse_handle
        base, sep, frag = citation.partition("#")
        (drive, item), version, _x = parse_handle(base, "sharepoint", 2)
        folder = self._sp_store_dir()
        if not folder:
            return None
        canon = cs.version_handle(drive, item, version)
        canon_cite = f"{canon}#{frag}" if sep else canon
        exact_opened = bool(self._host_opens(reader, citation))  # type: ignore[attr-defined]
        if not exact_opened and canon_cite != citation:
            exact_opened = bool(self._host_opens(reader, canon_cite))  # type: ignore[attr-defined]
        frag_l = frag.lower()
        has_pin = ("sha256=" in frag_l or "member=" in frag_l)
        can_fallback_cur = allow_current_fallback and not has_pin
        if not exact_opened and not can_fallback_cur:
            return None
        store = cs.SharePointCaptureStore.open_read_only(folder)
        try:
            cur = store.current(drive, item)
            if exact_opened:
                if cur is not None and cur.get("etag") == version:
                    row: Optional[dict[str, Any]] = cur
                else:
                    raw_row = store._latest(canon)
                    row = dict(raw_row) if raw_row is not None else None
                if row is not None and row.get("removed_reason") is not None:
                    row = None
                data = self._read_sp_blob(store, row.get("content_sha256")) if row is not None else None
                if data is not None and row is not None:
                    return self._sp_row_name(row), data, str(row.get("etag") or version)
            # If the exact cited version's original was pruned or superseded by a newer
            # captured version (e.g. sharepoint_files holds an earlier etag), allow reading
            # the current non-removed version ONLY when explicitly opted in by read-only
            # callers (allow_current_fallback=True, never write/edit callers or pinned
            # #sha256=/#member= citations) AND the reader's own host explicitly opens that
            # current handle too (same ACL + exclusion + file-class gates).
            if (can_fallback_cur and cur is not None and cur.get("removed_reason") is None
                    and cur.get("etag") != version and cur.get("l1_handle")
                    and self._host_opens(reader, str(cur["l1_handle"]))):  # type: ignore[attr-defined]
                cur_data = self._read_sp_blob(store, cur.get("content_sha256"))
                if cur_data is not None:
                    return self._sp_row_name(cur), cur_data, str(cur.get("etag") or version)
            return None
        finally:
            close = getattr(store, "close", None)
            if close is not None:
                close()

    def _pw_doc_text(
        self,
        reader: Reader,
        citation: str,
        *,
        allow_current_fallback: bool = False,
    ) -> Optional[tuple[str, str, str]]:
        """(name, captured text, version) of a SharePoint file the reader's host opens when its
        ORIGINAL bytes are not held (dropped for disk: 29,473 of 70,954 PDFs on 11-21) but the
        text the capture extracted from it is; None: no such text, or not opened for this
        reader. The same host gate and version check as ``_pw_doc_bytes``."""
        if self.prepared_doc_text is not None:
            return self.prepared_doc_text(reader, citation)
        from integrations import capture_sharepoint as cs
        from integrations.live_source_guard import parse_handle
        base, sep, frag = citation.partition("#")
        (drive, item), version, _x = parse_handle(base, "sharepoint", 2)
        folder = self._sp_store_dir()
        if not folder:
            return None
        canon = cs.version_handle(drive, item, version)
        canon_cite = f"{canon}#{frag}" if sep else canon
        exact_opened = bool(self._host_opens(reader, citation))  # type: ignore[attr-defined]
        if not exact_opened and canon_cite != citation:
            exact_opened = bool(self._host_opens(reader, canon_cite))  # type: ignore[attr-defined]
        frag_l = frag.lower()
        has_pin = ("sha256=" in frag_l or "member=" in frag_l)
        can_fallback_cur = allow_current_fallback and not has_pin
        if not exact_opened and not can_fallback_cur:
            return None
        store = cs.SharePointCaptureStore.open_read_only(folder)
        try:
            cur = store.current(drive, item)
            candidates = []
            opened_handle = canon_cite if exact_opened else ""
            served_version = version
            if exact_opened:
                if cur is not None and cur.get("etag") == version:
                    row: Optional[dict[str, Any]] = cur
                else:
                    raw_row = store._latest(canon)
                    row = dict(raw_row) if raw_row is not None else None
                if row is not None and row.get("removed_reason") is not None:
                    row = None
                if row is not None:
                    candidates.append(row)
            if (can_fallback_cur and cur is not None and cur.get("removed_reason") is None
                    and cur.get("etag") != version and cur.get("l1_handle")
                    and self._host_opens(reader, str(cur["l1_handle"]))):  # type: ignore[attr-defined]
                candidates.append(cur)
                if not opened_handle:
                    opened_handle = str(cur["l1_handle"])
                    served_version = str(cur.get("etag") or version)
            if not exact_opened and not candidates:
                return None
            for cand in candidates:
                if not cand.get("text_sha256") \
                        or not str(cand.get("text_status") or "").startswith("extracted"):
                    continue
                raw = self._read_sp_blob(store, cand.get("text_sha256"))
                if raw is None:
                    continue
                text = raw.decode("utf-8", "replace")
                if text.strip():
                    return self._sp_row_name(cand), text, str(cand.get("etag") or version)
            # Final read-only fallback: if local text blob wasn't directly readable, read
            # paginated ACL-cleared text from the reader's own host (agent_ask.read_source).
            agent_ask = getattr(self, "agent_ask", None)
            read_source = getattr(agent_ask, "read_source", None)
            if callable(read_source) and agent_ask.serves(reader.session) and opened_handle:
                from contextlib import nullcontext
                orig_ctx = getattr(self, "_original_reads", None)
                chunks: list[str] = []
                offset = 0
                # P0: never touch raw ``cur`` without ACL + non-removed verification;
                # only use already-verified ``candidates[0]`` or ``read_source``'s own row name.
                fallback_name = self._sp_row_name(candidates[0]) if candidates else ""
                with (orig_ctx(reader) if callable(orig_ctx) else nullcontext()):
                    for _ in range(32):
                        try:
                            got = read_source(reader.session, opened_handle, offset)
                        except Exception:  # noqa: BLE001
                            break
                        if not isinstance(got, Mapping):
                            break
                        row_obj = got.get("row") if isinstance(got.get("row"), Mapping) else {}
                        if not fallback_name and isinstance(row_obj.get("name"), str) \
                                and row_obj["name"].strip():
                            fallback_name = row_obj["name"].strip()
                        piece = (got.get("text") if isinstance(got.get("text"), str) else None) \
                            or (row_obj.get("content_text") if isinstance(row_obj.get("content_text"), str) else None)
                        if not piece:
                            break
                        chunks.append(piece)
                        nxt = got.get("next_offset")
                        if not isinstance(nxt, int) or nxt <= offset:
                            break
                        offset = nxt
                full_text = "".join(chunks)
                if full_text.strip():
                    return fallback_name or item, full_text, served_version
            return None
        finally:
            close = getattr(store, "close", None)
            if close is not None:
                close()

    prepared_mail_attachment: Any = None   # tests: (reader, citation) -> (name, bytes|None, text|None)

    def _pw_mail_attachment(self, reader: Reader, citation: str
                            ) -> Optional[tuple[str, Optional[bytes], Optional[str]]]:
        """(name, original bytes, captured text) of a mail attachment (a byte-pinned
        ``graph-mail://...#attachment=...&sha256=...`` citation) the reader's host opens: the
        original when the capture holds it, else the text extracted from it (either may be
        None; both None: not read). The same host gate as a SharePoint file's; the pin must
        be the stored attachment's own digest."""
        if self.prepared_mail_attachment is not None:
            return self.prepared_mail_attachment(reader, citation)
        from integrations import capture_mail as cm
        from ontology.mentions import cited_page
        folder = self._mail_store_dir()
        base = cited_page(citation)[0]
        if not folder or "#attachment=" not in base \
                or not self._host_opens(reader, citation):  # type: ignore[attr-defined]
            return None
        store = cm.MailCaptureStore.open_read_only(folder)
        try:
            row = store.db.execute(
                "SELECT metadata, content_sha256, text_status, text_sha256 FROM attachments "
                "WHERE l1_handle = ?", (base,)).fetchone()
            if row is None or not row["content_sha256"] \
                    or not base.endswith("sha256=" + row["content_sha256"]):
                return None
            name = str(json.loads(row["metadata"]).get("name") or "attachment")
            data = text = None
            if not store.original_dropped(row["content_sha256"]):
                try:
                    data = store.blob(row["content_sha256"])
                except PermissionError as exc:
                    LOG.warning("prepared_area: mail attachment blob unreadable (%s): %s",
                                str(row["content_sha256"])[:12], exc)
                    data = None
                except (cm.CaptureError, OSError):
                    data = None
            if data is None and row["text_sha256"] \
                    and str(row["text_status"] or "").startswith("extracted"):
                try:
                    text = store.blob(row["text_sha256"]).decode("utf-8", "replace")
                except PermissionError as exc:
                    LOG.warning("prepared_area: mail attachment text blob unreadable (%s): %s",
                                str(row["text_sha256"])[:12], exc)
                    text = None
                except (cm.CaptureError, OSError):
                    text = None
            return (name, data, text) if (data is not None or (text or "").strip()) else None
        finally:
            close = getattr(store, "close", None)
            if close is not None:
                close()

    @staticmethod
    def _pw_withheld(text: str, guard: Any) -> Optional[str]:
        """Why a document's text may not reach the model (None: it may): an excluded (or undecidable) person's address or id in it, or the
        exclusion list not loaded. The same detection every read uses; the reason never
        names what was found."""
        from .feedback import _ADDRESS, _UUID, _excluded_address, _excluded_id
        if guard is None or getattr(guard, "unavailable", "absent"):
            return ("Documents can't be edited right now; nothing was changed. Try again in "
                    "a few minutes.")
        if any(_excluded_id(guard, oid.lower()) for oid in _UUID.findall(text)) or any(
                _excluded_address(guard, a.lower()) for a in _ADDRESS.findall(text)):
            return ("That document names a person whose data the assistant may not read, "
                    "so it is not edited here: edit it in SharePoint.")
        return None

    def _pw_doc_tool(self, reader: Reader, desk: pw.Desk, person: pw.Person) -> Any:
        import base64
        from operating import doc_edit
        from operating.agent_session import LocalTool
        from integrations.live_source_guard import parse_handle

        def call(arguments: dict[str, Any]) -> Any:
            if not isinstance(arguments, Mapping) or set(arguments) - set(
                    DOC_TOOL["inputSchema"]["properties"]):  # type: ignore[index]
                return {"refused": ["Unknown fields."]}
            citation = str(arguments.get("citation") or "")
            if "compare_with" in arguments:
                return self._pw_redline(reader, desk, citation, arguments)
            if citation.startswith("file:"):
                return self._pw_own_file_edit(reader, desk, citation, arguments)
            try:
                (drive, item), _v, _x = parse_handle(citation.split("#", 1)[0], "sharepoint", 2)
            except ValueError:
                return {"refused": ["Give the document's sharepoint:// citation as read."]}
            read = self._pw_doc_bytes(reader, citation)
            if read is None:
                return {"refused": ["That document is not one you can read here as that "
                                    "version (or it changed since): read it again."]}
            name, data, etag = read
            change = {k: arguments[k] for k in EDIT_KEYS if k in arguments}
            try:
                _ext, kind = doc_edit.kind_of(name)
                # the whole text first, filtered as every read is, before any of it (the
                # diff, a refusal quoting the find) can reach the model
                text = doc_edit.text_of(name, data)
            except doc_edit.Refused as refused:
                return {"refused": [str(refused)]}
            try:   # the people exclusion the writes are cleared by
                guard = desk.executor().guard
            except Exception:  # noqa: BLE001 - undecidable: refused
                guard = None
            withheld = self._pw_withheld(" \n".join(
                [name, text, *_flatten_change_text(change),
                 str(arguments.get("reason") or "")]), guard)
            if withheld:
                return {"refused": [withheld]}
            try:
                new, diff = doc_edit.edit(name, data, change)
            except doc_edit.Refused as refused:
                return {"refused": [str(refused)]}
            from operating.card_text import mask_served_in
            diff = mask_served_in(diff)
            request = {"system": "sharepoint", "operation": "file_replace",
                       # the file's name is the card's record (as read), not a target key
                       "target": {"drive_id": drive, "item_id": item},
                       "change": {"content_b64": base64.b64encode(new).decode("ascii"),
                                  "content_type": kind},
                       "precondition": {"etag": etag, "prior": {
                           "content_b64": base64.b64encode(data).decode("ascii")}},
                       "title": f"Edit {name}"[:200],
                       "reason": str(arguments.get("reason") or "")[:600]}
            try:
                card = desk.prepare(person, request, citations=[citation], diff=diff,
                                    read={"name": name})
            except pw.Refused as refused:
                # For authorized Office documents (.docx/.xlsx/.pptx) that already passed
                # ACL + people-exclusion checks, fall back to creating a reader-only
                # downloadable edited copy ONLY when SharePoint write-back itself was
                # refused for lack of SharePoint write permissions (never on exclusion,
                # rate-limit, or malformed-request refusals; never writing to SharePoint).
                _sp_perm_only = (
                    refused.status != 429
                    and bool(refused.problems)
                    and all(
                        any(tok in str(p).lower() for tok in (
                            "sharepoint does not record a write or owner role of yours there",
                            "its sharepoint permissions are not known",
                            "you hold no write grant for that sharepoint list",
                        ))
                        for p in refused.problems
                    )
                )
                if kind in (doc_edit.DOCX, doc_edit.XLSX, doc_edit.PPTX) and _sp_perm_only:
                    copy = self._pw_edited_copy(reader, name, kind, new)
                    if copy:
                        return {
                            "diff": diff,
                            "edited_copy": copy,
                            "edited_from": citation,
                            "citation": f"file:{copy['download_url'].rsplit('/', 1)[-1]}",
                            "sharepoint_write_refused": list(refused.problems),
                            "note": (
                                "Edited copy made for the person only; nothing in SharePoint "
                                "changed (no write-back prepared). It is shown under your "
                                "answer to download: say so, never its link. A further change: "
                                "call again with this result's citation. "
                                + EDIT_MADE_NOTE
                            ),
                        }
                return {"refused": refused.problems}
            out = {"prepared_id": card["prepared_id"], "diff": card["diff"],
                   "note": "Prepared, not done: the person confirms it in the app."}
            copy = self._pw_edited_copy(reader, name, kind, new)
            if copy:
                out["edited_copy"] = copy
                out["citation"] = f"file:{copy['download_url'].rsplit('/', 1)[-1]}"
                out["note"] = ("Prepared, not done: the file in SharePoint changes only when "
                               "the person confirms it in the app. The edited copy is kept "
                               "for them only and shown under your answer to download now: "
                               "say so, never its link. " + EDIT_MADE_NOTE)
            return out

        return LocalTool(spec=DOC_TOOL, call=call)

    def _pw_own_file_edit(self, reader: Reader, desk: pw.Desk, citation: str,
                          arguments: Mapping[str, Any]) -> dict[str, Any]:
        """One edit of a file that is the reader's own (``file:<id>``: a file they attached,
        ``backend_ask._keep_attached``, or one the Ask made or edited for them): the edited
        copy kept for them only, nothing written anywhere and nothing to confirm. The file
        is read only as theirs (``_pw_file``: another reader's id, or a file naming a person
        excluded since, is none) and its whole text filtered before any of it can reach the
        model, as every document edit is."""
        from operating import doc_edit
        import base64
        own = self._pw_file(reader, citation[len("file:"):])
        if own is None:
            return {"refused": ["That file is not one of yours here: use the file: citation "
                                "you were given."]}
        name, data = str(own["name"]), base64.b64decode(own["content_b64"])
        change = {k: arguments[k] for k in EDIT_KEYS if k in arguments}
        try:
            _ext, kind = doc_edit.kind_of(name)
            text = doc_edit.text_of(name, data)
        except doc_edit.Refused as refused:
            return {"refused": [str(refused)]}
        try:
            guard = desk.executor().guard
        except Exception:  # noqa: BLE001 - undecidable: refused
            guard = None
        withheld = self._pw_withheld(" \n".join(
            [name, text, *_flatten_change_text(change),
             str(arguments.get("reason") or "")]), guard)
        if withheld:
            return {"refused": [withheld.replace(": edit it in SharePoint.", ".")]}
        try:
            new, diff = doc_edit.edit(name, data, change)
        except doc_edit.Refused as refused:
            return {"refused": [str(refused)]}
        from operating.card_text import mask_served_in
        diff = mask_served_in(diff)
        copy = self._pw_edited_copy(reader, name, kind, new)
        if not copy:
            return {"refused": ["The edited copy could not be kept: nothing was changed."]}
        return {"diff": diff, "edited_copy": copy, "edited_from": citation,
                "citation": f"file:{copy['download_url'].rsplit('/', 1)[-1]}",
                "note": "Edited copy made for the person only; nothing in any system changed "
                        "and nothing waits for a confirm. It is shown under your answer to "
                        "download: say so, never its link. A further change: call again "
                        "with this result's citation. " + EDIT_MADE_NOTE}

    def _pw_redline(self, reader: Reader, desk: pw.Desk, citation: str,
                    arguments: Mapping[str, Any]) -> dict[str, Any]:
        """A redline of two versions of a Word document the reader may read (each a file
        of theirs or a SharePoint version they open): the newer one with every difference
        as Word tracked changes, kept as their own copy; nothing written anywhere and
        nothing to confirm. Both documents' whole text is filtered as every document edit
        is before any of it can reach the model."""
        from operating import doc_edit
        if set(arguments) - {"citation", "compare_with", "reason"}:
            return {"refused": ["A redline names the older version (citation) and the newer "
                                "one (compare_with) only."]}
        try:   # the people exclusion the writes are cleared by
            guard = desk.executor().guard
        except Exception:  # noqa: BLE001 - undecidable: refused
            guard = None
        read = []
        for cited in (citation, str(arguments.get("compare_with") or "")):
            got = self._pw_read_doc(reader, cited)
            if got is None:
                return {"refused": [f"{cited[:80] or 'That'} is not a document you can read "
                                    "here: use the citation you were given."]}
            name, data = got
            try:
                text = doc_edit.text_of(name, data)
            except doc_edit.Refused as refused:
                return {"refused": [str(refused)]}
            withheld = self._pw_withheld(f"{name} \n{text}", guard)
            if withheld:
                return {"refused": [withheld.replace(": edit it in SharePoint.", ".")]}
            read.append(got)
        try:
            new, diff = doc_edit.redline(read[0][0], read[0][1], read[1][0], read[1][1])
        except doc_edit.Refused as refused:
            return {"refused": [str(refused)]}
        copy = self._pw_edited_copy(reader, read[1][0], doc_edit.DOCX, new, "redline")
        if not copy:
            return {"refused": ["The redline could not be kept."]}
        return {"diff": diff, "edited_copy": copy,
                "citation": f"file:{copy['download_url'].rsplit('/', 1)[-1]}",
                "note": "Redline made for the person only (the newer version with each "
                        "change as a Word tracked change); nothing in any system changed. It "
                        "is shown under your answer to download: say so, never its link. "
                        "Report exactly the changes in diff, nothing else."}

    def _pw_read_doc(self, reader: Reader, citation: str) -> Optional[tuple[str, bytes]]:
        """(name, bytes) of a document the reader may read: a file of theirs (``file:``)
        or the cited SharePoint version their host opens; None otherwise."""
        import base64
        if citation.startswith("file:"):
            own = self._pw_file(reader, citation[len("file:"):])
            return None if own is None else (str(own["name"]),
                                              base64.b64decode(own["content_b64"]))
        try:
            got = self._pw_doc_bytes(reader, citation)
        except ValueError:
            return None
        return None if got is None else (got[0], got[1])

    def _pw_edited_copy(self, reader: Reader, name: str, mime: str, data: bytes,
                        label: str = "edited") -> Optional[dict[str, Any]]:
        """The edited bytes kept as the reader's own file (the made documents' store,
        ``instruct_files.UploadDesk``: theirs only, the people it names cleared again before
        a download), so the edit can be downloaded at once while the write-back waits for
        its confirm. Supports Word, Excel, PowerPoint, and text files (.txt, .csv, .md);
        None when it cannot be kept (the edit stands without it)."""
        from operating import doc_edit
        from operating.instruct_files import file_name
        from .feedback import _ADDRESS
        kind = {
            doc_edit.DOCX: "docx",
            doc_edit.XLSX: "xlsx",
            doc_edit.PPTX: "pptx",
            "text/plain": "txt",
            "text/csv": "csv",
            "text/markdown": "md",
        }.get(mime)
        uploads = getattr(self, "_uploads", None)
        if kind is None or not callable(uploads):
            return None
        try:
            text = doc_edit.text_of(name, data)
            stem = name.rsplit(".", 1)[0] if "." in name else name
            stem = re.sub(r"(?:\s*\((?:edited|redline)\))+$", "", stem)   # edited again
            row = uploads().prepare(
                reader.key, name=file_name(f"{stem} ({label})", kind), kind=kind, data=data,
                target=None, people=sorted({a.lower() for a in _ADDRESS.findall(text)}))
        except Exception:  # noqa: BLE001 - the prepared edit stands without its copy
            return None
        return {"name": row["name"], "kind": kind, "size": int(row["size"]),
                "download_url": f"/api/instruct/files/{row['file_id']}",
                # what the edited bytes hold (no chart or table is drawn by an edit)
                "made": file_measure.made(kind, data, name=str(row["name"]))}


class PreparedWritesMixin(DocumentEditMixin, TeamsConnectMixin):
    """Needs ``AutopilotAreaMixin`` (``_apa_state``, ``_apa_executor``, ``_ap_env``) and
    ``InstructMixin`` (``_captured_acls``)."""

    prepared_roster: Any = None   # tests: the approver roster's approvers mapping
    prepared_read: Any = None     # (reader, person, action) -> {name, values, requested_by}

    # ------------------------------------------------------------ plumbing

    def _pw_person(self, reader: Reader) -> pw.Person:
        session = reader.session
        employee = getattr(session, "employee", None)
        ids = {str(i).strip().lower() for i in (
            reader.email, getattr(session, "email", None),
            getattr(employee, "object_id", None), getattr(session, "subject_oid", None),
            *(getattr(session, "identities", ()) or ())) if isinstance(i, str) and i.strip()}
        # the owner-open reader (``feedback.owner_open``, the autopilot's owner test)
        full = bool(self._apa_is_owner(reader))  # type: ignore[attr-defined]
        # the email first: the item's owner is the person's mailbox
        email = (reader.email or getattr(session, "email", None) or "").strip().lower()
        ordered = tuple([email] if email else []) + tuple(sorted(ids - {email}))
        return pw.Person(ids=ordered, full=full)

    def _pw_desk(self, reader: Reader) -> pw.Desk:
        state = self._apa_state()  # type: ignore[attr-defined]
        if state is None:
            raise UserFacing("action_refused", "Prepared changes are not configured on this "
                             "server.", 409)
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        return pw.Desk(state, lambda: self._apa_executor(state),  # type: ignore[attr-defined]
                       may=self._pw_may(reader), read=self._pw_read(reader))

    def _pw_read(self, reader: Reader) -> Optional[pw.Read]:
        """The system's current record for an action (``prepared_writes.Read``): the
        record's name, the current values of the fields a write sets and an MC gate's
        requester, read with the reader's own access. ``prepared_read`` (tests and the
        per-system readers) answers it; by default ``operating.prepared_read.SystemReader``
        (BC, Planner, calendar, SharePoint list items, MC gates; a system it cannot read
        leaves edits refused, never shown against the model's word)."""
        hook = self.prepared_read
        if hook is not None:
            return lambda person, action: hook(reader, person, action)
        state = self._apa_state()  # type: ignore[attr-defined]
        held: dict[str, Any] = {}

        def read(person: pw.Person, action: Mapping[str, Any]) -> Any:
            # the per-system readers (``operating.prepared_read``): built on first use with
            # the executor's adapters, so BC is read in the environment and company the
            # write goes to
            if "reader" not in held:
                from operating.prepared_read import SystemReader
                held["reader"] = SystemReader(dict(self._ap_env()),  # type: ignore[attr-defined]
                                              self._apa_executor(state).adapters)  # type: ignore[attr-defined]
            return held["reader"](person, action)
        return read

    def _pw_roster(self) -> Mapping[str, Any]:
        if self.prepared_roster is not None:
            return self.prepared_roster
        try:
            raw = json.loads((Path(__file__).resolve().parents[1] / "operating"
                              / "approver_roster.json").read_text(encoding="utf-8"))
            approvers = raw.get("approvers") if raw.get("schema") == \
                "plx-approver-roster/v1" else None
        except (OSError, ValueError, AttributeError):
            approvers = None
        return {str(k).lower(): v for k, v in approvers.items()} \
            if isinstance(approvers, Mapping) else {}

    def _pw_may(self, reader: Reader) -> pw.Check:
        from operating import write_intents as wi
        from operating.autopilot_write_adapters import BCAdapter
        env = dict(self._ap_env())  # type: ignore[attr-defined]
        grants = wi.WriteGrants.from_env(env)

        def granted(ids: tuple[str, ...], system: str, scope: str) -> bool:
            return grants.holds(ids, system, scope) or grants.holds(ids, system, "*")

        def file_role(ids: tuple[str, ...], drive: str, node: str) -> Optional[bool]:
            """A write or owner role of the person's own on the folder (an upload) or the
            file (a replace), as the capture recorded its whole permission list."""
            from operating import instruct_files as files
            acls = getattr(self, "folder_acls", None) or self._captured_acls()  # type: ignore[attr-defined]
            if acls is None:
                return None
            try:
                return files.folder_writable(acls(drive, node), None, ids) if node else None
            except Exception:  # noqa: BLE001 - permissions that cannot be read: not known
                return None

        def may(person: pw.Person, action: Mapping[str, Any]) -> Optional[str]:
            kind = str(action.get("kind") or "")
            operation = str(action.get("operation") or "")
            target = action.get("target") if isinstance(action.get("target"), Mapping) else {}
            ids = person.ids
            if kind == "bc_write":
                entity: Optional[str] = None
                line = BCAdapter.LINE_OPERATIONS.get(operation)
                if line:
                    entity = line.get("lines")
                elif operation in BCAdapter.DOC_UPDATES:
                    entity = BCAdapter.DOC_UPDATES[operation].get("set")
                elif operation in BCAdapter.LINE_UPDATES:
                    entity = BCAdapter.LINE_UPDATES[operation].get("lines")
                elif operation in BCAdapter.DELETES:
                    entity = BCAdapter.DELETES[operation].get("set")
                elif operation in BCAdapter.CHARGE_LINES:
                    entity = BCAdapter.CHARGE_LINES[operation].get("lines")
                elif operation in BCAdapter.ATTACHES:
                    entity = {
                        "purchase_order_attach": "purchaseOrders",
                        "sales_order_attach": "salesOrders",
                        "sales_invoice_attach": "salesInvoices",
                    }.get(operation)
                else:
                    entity = (wi.OPERATIONS.get(operation) or {}).get("entity_set")
                return None if entity and granted(ids, "bc", str(entity)) else (
                    f"you hold no BC write grant for {entity or operation}")
            if kind == "sharepoint_write":
                if operation in ("file_upload", "file_replace", "upload_document", "put_file", "create_folder"):
                    drive = str(target.get("drive_id") or "")
                    node = str(target.get("item_id") if operation == "file_replace"
                               else target.get("parent_id") or "")
                    held = file_role(ids, drive, node) if (drive and node) else None
                    if held is True:
                        return None
                    if drive and operation in ("upload_document", "put_file", "create_folder") \
                            and granted(ids, "sharepoint", f"drive:{drive}"):
                        return None
                    return ("SharePoint does not record a write or owner role of yours there"
                            if held is False else "its SharePoint permissions are not known")
                lst = str(target.get("list_id") or "")
                return None if lst and granted(ids, "sharepoint", f"list:{lst}") else (
                    "you hold no write grant for that SharePoint list")
            if kind in ("mc_approval", "mc_task"):
                entry = next((v for k, v in self._pw_roster().items() if k in ids), None)
                if not isinstance(entry, Mapping):
                    return "you are not on the Mission Control approver roster"
                if kind == "mc_approval":
                    if str(entry.get("mc_role") or "").lower() not in ("admin", "owner"):
                        return "Mission Control lets only its admins and owners decide gates"
                    # the requester as Mission Control holds it (Desk.prepare reads it)
                    asked = [str(x).lower() for x in action.get("people") or () if x]
                    if not asked or asked[0] in ids:
                        return "you requested it, and nobody approves their own request"
                return None
            payload = action.get("payload") if isinstance(action.get("payload"), Mapping) else {}
            # For planner_write: task_create carries payload.planId; task_update does not.
            # Never trust an untrusted target.plan_id — resolve the task's authoritative planId
            # from server-read prior state or the ontology store (or allow a wildcard planner:* grant).
            planner_plan = payload.get("planId")
            if kind == "planner_write" and not planner_plan:
                if grants.holds(ids, "planner", "*"):
                    return None
                pre = action.get("precondition") if isinstance(action.get("precondition"), Mapping) else {}
                prior = pre.get("prior") if isinstance(pre.get("prior"), Mapping) else (
                    action.get("prior") if isinstance(action.get("prior"), Mapping) else {})
                planner_plan = (pre.get("plan_id") or pre.get("planId")
                                or prior.get("planId") or prior.get("plan_id"))
                if not planner_plan and target.get("task_id"):
                    store = getattr(self, "store", None)
                    if store is not None:
                        try:
                            task_id = str(target.get("task_id"))
                            hit = next((o for o in store.find(task_id, object_type="PlannerTask", limit=5)
                                        if getattr(o, "object_id", "").endswith(task_id)), None)
                            if hit is not None:
                                vals = store.values(hit.object_id) if hasattr(store, "values") else {}
                                planner_plan = (vals.get("plan_id") or vals.get("planId")
                                                if isinstance(vals, Mapping) else None)
                        except Exception:  # noqa: BLE001 - fail closed when plan lookup fails
                            planner_plan = None
            scope = {"planner_write": ("planner", planner_plan),
                     "send_teams": ("teams", target.get("chat_id") or target.get("team_id")),
                     "portal_write": ("portal", target.get("entity") or operation)}.get(kind)
            if scope and scope[1] and granted(ids, scope[0], str(scope[1])):
                return None
            if scope:
                return f"the Workbench cannot read your {scope[0]} membership, and you hold " \
                       "no write grant there"
            return "the Workbench cannot check your own access there"
        return may

    def prepared_tools(self, reader: Reader) -> list[Any]:
        """The Ask's write tools bound to this reader (``simple_ask.write_tools``); none
        for a session that is not the person's own (viewing as someone, the Ask canary):
        nothing is prepared in another person's name."""
        session = getattr(reader, "session", None)
        if getattr(session, "view_as", False) or getattr(session, "canary", False):
            return []
        desk = self._pw_desk(reader)
        person = self._pw_person(reader)
        tools = [self._pw_with_files(reader, pw.tool(desk, person))]
        opener = getattr(self, "_pw_doc_tool", None)
        if callable(opener):
            tools.append(opener(reader, desk, person))
        return tools

    def _pw_file(self, reader: Reader, file_id: Any) -> Optional[dict[str, Any]]:
        """One file the reader's Ask made for them (``assistant_tools``, kept by the
        instruction engine's file store): its name, type, bytes (base64) and digest; None
        for any other id (another reader's file, or none)."""
        import base64
        from operating import instruct_files as files
        uploads = getattr(self, "_uploads", None)
        if not isinstance(file_id, str) or not callable(uploads):
            return None
        desk = uploads()
        key_fn = getattr(self, "_upload_reader_keys", None)
        keys = key_fn(reader) if callable(key_fn) else (reader.key,)
        data = desk.file_for(keys, file_id) if hasattr(desk, "file_for") else desk.file(reader.key, file_id)
        allowed = set(keys)
        rows = [r for r in desk._rows() if r.get("event") == "prepared"
                and r.get("reader") in allowed and r.get("file_id") == file_id]
        if data is None or not rows:
            return None
        # a person the file names, excluded since it was made (or no list to decide
        # with): never sent anywhere, as it is never downloaded (``instruct_file``)
        from .feedback import _excluded_address
        named = next((r["people"] for r in rows if r.get("people")), ())
        guard = self._instruct_guard() if named else None  # type: ignore[attr-defined]
        if named and (guard is None or any(_excluded_address(guard, str(a)) for a in named)):
            return None
        digest = hashlib.sha256(data).hexdigest()
        return {"file_id": file_id, "name": rows[-1]["name"],
                "content_type": files.MEDIA.get(rows[-1]["kind"]) or {
                    "xls": "application/vnd.ms-excel", "doc": "application/msword"
                }[rows[-1]["kind"]], "size": len(data),
                "sha256": digest, "content_b64": base64.b64encode(data).decode("ascii"),
                "people": sorted({str(a).lower() for a in named})}

    def _pw_beside(self, reader: Reader, handle: Any) -> Optional[dict[str, str]]:
        """``{drive_id, parent_id, folder}`` of the folder holding a SharePoint file the
        reader may open now (``folder``: its path in words); None when they may not, or its
        folder is not known."""
        from operating import instruct_files as files
        if not isinstance(handle, str) or not handle.startswith("sharepoint://"):
            return None
        try:
            opened = self.source(reader, handle, 0)  # type: ignore[attr-defined]
        except (KeyError, LookupError, ValueError, PermissionError):
            return None
        where = files.target_of(handle, opened.fields or {}, opened.label)
        if where is None:
            return None
        from urllib.parse import unquote
        parent = where.parent or self._pw_parent(handle)
        # a path field may name the file itself: its folder is the path above it
        folder = where.folder
        if opened.label and folder.endswith("/" + opened.label):
            folder = folder[:-len(opened.label) - 1] or "/"
        return {"drive_id": unquote(where.drive), "parent_id": parent,
                "folder": folder} if parent else None

    def _pw_parent(self, handle: str) -> Optional[str]:
        """The id of the folder holding a file, as the SharePoint capture walked it: the
        folder at the path above the file's current version (``walked_folders``; the drive's
        ``root`` for a file at its top), read-only; None when it was not walked."""
        from integrations import capture_sharepoint as cs
        from integrations.live_source_guard import parse_handle
        from urllib.parse import unquote
        folder = getattr(self, "sharepoint_capture_dir", None)
        try:
            (drive, item), _v, _x = parse_handle(handle.split("#", 1)[0], "sharepoint", 2)
        except (ValueError, TypeError):
            return None
        if not folder or not cs.store_exists(Path(folder)):
            return None
        store = cs.SharePointCaptureStore.open_read_only(Path(folder))
        try:
            row = store.current(unquote(drive), unquote(item)) or {}
            path = str(row.get("path") or "")
            if "/" not in path:
                return None
            above = path.rsplit("/", 1)[0]
            if not above:
                return "root"
            got = store.db.execute("SELECT folder_id FROM walked_folders WHERE drive_id = ? "
                                   "AND path = ? LIMIT 1", (unquote(drive), above)).fetchone()
            return str(got[0]) if got and got[0] else None
        finally:
            close = getattr(store, "close", None)
            if close is not None:
                close()

    def _pw_resolve(self, reader: Reader, arguments: Any) -> tuple[Any, Optional[str]]:
        """(the prepare request with the reader's own made files and a ``beside`` folder
        resolved, None) or (None, why it is refused): ``_pw_with_files``. Every path that
        prepares a change from a model's request (the Ask, an autopilot job) goes through
        it, so a file reaches a card only from the reader's own file store, and the people
        the file names go with it (the executor clears them again as the change runs)."""
        if not isinstance(arguments, Mapping) or not isinstance(arguments.get("change"),
                                                                Mapping):
            return arguments, None
        system = str(arguments.get("system") or "").strip().lower()
        change = dict(arguments["change"])
        if system == "mail" and "attachments" in change:
            ids = change["attachments"]
            got = [self._pw_file(reader, i) for i in ids] if isinstance(ids, list) else [None]
            if any(g is None for g in got):
                return None, ("An attachment must be a file you made here "
                              "(plx.make_document), named by its file_id.")
            change["attachments"] = got
        elif system == "sharepoint" and "file_id" in change:
            got = self._pw_file(reader, change.pop("file_id"))
            if got is None or str(arguments.get("operation")) not in ("file_upload", "upload_document", "put_file"):
                return None, ("A file to save to SharePoint must be one you made here "
                              "(plx.make_document), uploaded with file_upload, upload_document, or put_file.")
            change["content_b64"] = got["content_b64"]
            change["content_type"] = got["content_type"]
            change.setdefault("name", got["name"])
            # whom the file names: the write reaches them (cleared again as it runs)
            arguments = {**arguments, "people": [
                *[p for p in arguments.get("people") or () if isinstance(p, str)],
                *got["people"]]}
        target = arguments.get("target")
        if system == "sharepoint" and isinstance(target, Mapping) and "beside" in target:
            # the folder of a file the reader opens now (their own read), as an upload
            # draft names it (``instruct_files.target_of``)
            where = self._pw_beside(reader, target.get("beside"))
            if where is None:
                return None, ("The file to save beside is not one you can open, or its "
                              "folder is not known: name another file there.")
            folder = where.pop("folder")
            arguments = {**arguments, "target": {
                **{k: v for k, v in target.items() if k != "beside"}, **where}}
            # the card says where it goes in words, not only by the folder's id
            arguments.setdefault("title", f"Save {change.get('name') or 'the file'} "
                                          f"in {folder}"[:200])
        return {**arguments, "change": change}, None

    def _pw_with_files(self, reader: Reader, tool: Any) -> Any:
        """``plx.prepare_write`` taking the reader's own made files by id: an email's
        ``change.attachments`` (file ids) and a SharePoint ``file_upload``'s
        ``change.file_id`` become the files' bytes, read here from the reader's own files
        (any other id, or an attachment given any other way, is refused: a card's attachment
        is always a file the person can open from it); a SharePoint ``target.beside`` (a
        file there) names its folder (``_pw_beside``)."""
        from operating.agent_session import LocalTool

        def call(arguments: dict[str, Any]) -> Any:
            resolved, refused = self._pw_resolve(reader, arguments)
            return {"refused": [refused]} if refused else tool.call(resolved)

        return LocalTool(spec=tool.spec, call=call)

    @staticmethod
    def _pw_card(card: Mapping[str, Any]) -> m.PreparedWrite:
        return m.PreparedWrite(**{k: v for k, v in card.items()
                                  if k in m.PreparedWrite.model_fields})

    def _pw_do(self, step: Any) -> Any:
        try:
            return step()
        except pw.Refused as refused:
            code = {404: "not_found", 403: "forbidden", 429: "busy"}.get(
                refused.status, "action_refused")
            raise UserFacing(code, " ".join(refused.problems)[:600], refused.status) from None

    # ------------------------------------------------------------ the routes

    def prepared_list(self, reader: Reader) -> m.PreparedWrites:
        desk, person = self._pw_desk(reader), self._pw_person(reader)
        return m.PreparedWrites(items=[self._pw_card(c) for c in self._pw_do(
            lambda: desk.mine(person))])

    def prepared_preview(self, reader: Reader, pid: str) -> m.PreparedWrite:
        desk, person = self._pw_desk(reader), self._pw_person(reader)
        return self._pw_card(self._pw_do(lambda: desk.preview(person, pid)))

    @outside_world
    def prepared_confirm(self, reader: Reader, pid: str,
                         body: m.PreparedConfirmRequest) -> m.PreparedWrite:
        desk, person = self._pw_desk(reader), self._pw_person(reader)
        card = self._pw_card(self._pw_do(lambda: desk.confirm(
            person, pid, preview_hash=body.preview_hash, confirm=body.confirm,
            now=datetime.now(timezone.utc))))
        self._apa_job_decided(reader, pid)  # type: ignore[attr-defined]
        return card

    def prepared_dismiss(self, reader: Reader, pid: str) -> m.PreparedWrite:
        desk, person = self._pw_desk(reader), self._pw_person(reader)
        card = self._pw_card(self._pw_do(lambda: desk.dismiss(person, pid)))
        self._apa_job_decided(reader, pid)  # type: ignore[attr-defined]
        return card

    @outside_world
    def prepared_undo(self, reader: Reader, pid: str) -> m.PreparedWrite:
        desk, person = self._pw_desk(reader), self._pw_person(reader)
        card = self._pw_card(self._pw_do(lambda: desk.undo(person, pid)))
        self._apa_job_decided(reader, pid)  # type: ignore[attr-defined]
        return card

    @outside_world
    def prepared_retry(self, reader: Reader, pid: str) -> m.PreparedWrite:
        """Prepare again a change that was dismissed, expired, failed or recorded as a
        dry run: a new item, every check run anew (``Desk.retry``)."""
        desk, person = self._pw_desk(reader), self._pw_person(reader)
        return self._pw_card(self._pw_do(lambda: desk.retry(person, pid)))

