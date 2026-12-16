"""Assist's documents made into real files, and every made file's keeping and upload to
SharePoint as a draft a person approves.

* **Files** (``make``): the drafting engine Assist runs (deferred by the owner, 12-09) asks
  for a .docx, .xlsx, .pptx, .pdf or .csv of the text it wrote; the file holds that text as
  written in the kind's plainest form (``operating.plain_files.document``: nothing
  designed, no house style; owner 12-14). Every other file is the model's own (Ask,
  ``plx.build_file``). A file's bytes are the same for the same content (fixed zip
  timestamps), so its digest names it.
* **Uploads** (``UploadDesk``): an upload is prepared for one reader, one file and one
  target (a SharePoint drive and folder the reader opened through a file there: the
  ``anchor``, re-opened as the reader at preview and at approval, so a target they lost
  access to is refused). The reader must also hold a write or owner role on the folder
  itself (``folder_writable``: the SharePoint grant roles the capture recorded with the
  folder, or the grants the anchor file inherits from it), checked at preview and again
  at approval; a read-only reader, or one whose write access is not known, is refused:
  the app's own write grant never stands in for theirs. The preview shows before (the folder as cited, the file absent
  from this draft) and after (the folder with the new file: name, size, digest), and a
  ``preview_hash``; approval needs the reader's own confirm for that hash. The approved
  upload then runs through the gated write path (``autopilot_write.Executor``, SharePoint
  ``file_upload``: never a replace) as the reader's approval: it is made only when the
  owner opened SharePoint to approved writes and the preview the reader confirmed said so;
  otherwise it is journalled ``would_upload`` with what a live upload lacks.

Kept in the one store of made things (``operating.made_store``, Postgres schema ``made``: each
file an item with its versions, the journal ``made.upload_events``; in memory without
Postgres). Until 12-15: 0600 files under ``<state>/instruct``. Evidence label of tests:
``isolated-fixture``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import secrets
import threading
from typing import Any, Callable, Iterable, Mapping, Optional
from operating.card_text import mask_served, without_doubt_marks
from operating.file_modes import keep_private

KINDS = ("docx", "xlsx", "pdf", "pptx", "csv")
MEDIA = {"docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
         "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
         "pdf": "application/pdf",
         "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
         "csv": "text/csv; charset=utf-8"}
# The content type of every kind of file a person is given (``MEDIA`` above: the kinds
# Assist makes itself; ``plx.build_file`` keeps any kind its program writes): the ONE table
# the download route, a made file reopened (``plx.look``, ``plx.read_document``, a build
# copying it) and a SharePoint save read through ``content_type`` (12-15: a made page could
# not be reopened, a second table had no "html").
CONTENT_TYPES = {**MEDIA,
                 "html": "text/html; charset=utf-8", "htm": "text/html; charset=utf-8",
                 "txt": "text/plain; charset=utf-8", "md": "text/markdown; charset=utf-8",
                 "json": "application/json", "xml": "application/xml",
                 "tsv": "text/tab-separated-values; charset=utf-8",
                 "svg": "image/svg+xml", "png": "image/png", "jpg": "image/jpeg",
                 "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp",
                 "xls": "application/vnd.ms-excel",
                 "xlsm": "application/vnd.ms-excel.sheet.macroEnabled.12",
                 "doc": "application/msword", "ppt": "application/vnd.ms-powerpoint",
                 "rtf": "application/rtf", "odt": "application/vnd.oasis.opendocument.text",
                 "ods": "application/vnd.oasis.opendocument.spreadsheet",
                 "odp": "application/vnd.oasis.opendocument.presentation",
                 "zip": "application/zip"}
# a kind no table names is still the person's file: its bytes, typed as bytes
UNKNOWN_CONTENT_TYPE = "application/octet-stream"


def content_type(kind: Any) -> str:
    """The content type of a file of ``kind`` (``CONTENT_TYPES``; bytes for any other)."""
    return CONTENT_TYPES.get(str(kind or "").lower(), UNKNOWN_CONTENT_TYPE)


# SharePoint grant roles that let a person add a file to a folder
WRITE_ROLES = frozenset({"write", "owner"})
NO_WRITE = "Your SharePoint access to that folder does not include adding files."
WRITE_UNKNOWN = ("Whether you may add files to that folder is not known (its SharePoint "
                 "permissions were not read in full), so it is not uploaded.")
# the not-routine reasons an approval accepts, in the words the preview shows them
ACKNOWLEDGE_WORDS = {"operation_not_routine:file_upload":
                     "Adding a file to SharePoint is not a routine write: your confirm "
                     "approves this one upload."}
LIVE_MISSING = ("This build has no SharePoint upload path: the approved upload is recorded, "
                "not made.")
# the write path's outcome -> the upload's state (anything else: recorded, not made)
OUTCOME_STATUS = {"done": "uploaded", "failed": "failed", "unknown": "unknown",
                  "pending": "unknown"}
_NAME = re.compile(r"[^A-Za-z0-9 ._()-]+")


class FileRefused(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# the extensions a made or given file's name may already end in: every one is taken off before
# the file's own kind is put on, so a name never carries two (12-15: an interactive page saved
# as ``petra-fy-growth.html.docx``)
_FILE_EXTS = re.compile(r"(?:\.(?:docx|xlsx|xlsm|pdf|pptx|csv|xls|doc|ppt|html|htm|md|txt))+$",
                        re.I)


def with_kind(name: str, kind: str) -> str:
    """``name`` as the person wrote it, ending in the file's own kind's extension and no
    other (``Growth.html.docx`` of a page: ``Growth.html``)."""
    base = _FILE_EXTS.sub("", str(name or "").strip()).strip(" .") or "Document"
    return f"{base}.{kind}"


def file_name(raw: Any, kind: str) -> str:
    """A safe file name with the kind's extension (and no other)."""
    base = _NAME.sub(" ", str(raw or "")).strip(" .")
    base = _FILE_EXTS.sub("", base)[:80].strip(" .") or "Document"
    return f"{base}.{kind}"


def make(kind: str, content: str) -> bytes:
    """Assist's file of ``kind`` holding ``content`` as written (module doc): no card,
    secret, doubt mark or em dash in it. ``FileRefused`` with the reason's code (a kind not
    made here, nothing to hold, more rows than Excel holds, no PDF library)."""
    from operating import plain_files
    if kind not in KINDS:
        raise FileRefused("kind_unknown")
    if not str(content or "").strip():
        raise FileRefused("content_size")
    text = without_doubt_marks(mask_served(str(content))).replace("\u2014", " - ")
    try:
        return plain_files.document(kind, text)
    except plain_files.Refused as refused:
        raise FileRefused(refused.code) from None


# ---- the upload desk --------------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class Target:
    """Where an upload goes: a SharePoint drive and folder, named by a file there the
    reader opened (``anchor``)."""
    anchor: str
    drive: str
    folder: str
    label: str
    parent: str = ""        # the folder's drive item id (the anchor file's parent), if known


def target_of(handle: str, fields: Mapping[str, str], label: str) -> Optional[Target]:
    """The folder of a ``sharepoint://<drive>/<item>@<eTag>`` file (its parent path when its
    fields state one); None for any other handle."""
    from integrations.live_source_guard import parse_handle
    try:
        (drive, _item), _v, _x = parse_handle(handle.split("#", 1)[0], "sharepoint", 2)
    except (ValueError, TypeError):
        return None
    folder = next((str(v) for k, v in fields.items()
                   if k.rsplit(".", 1)[-1].lower() in ("parent_path", "folder", "path")
                   and v), "")
    parent = next((str(v) for k, v in fields.items()
                   if k.rsplit(".", 1)[-1].lower() in ("parent_id", "parentid") and v), "")
    return Target(handle, drive, folder or "(the folder of " + label + ")", label, parent)


# A recorded permission list older than this (its ``read_at``) no longer says who may
# write: a capture that stalled leaves a removed grant in force (ACT-009). The SharePoint
# capture re-reads item permissions hourly when it runs.
ACL_MAX_AGE = timedelta(hours=24)
# A read_at this far ahead of the clock is a wrong clock: not trusted either.
ACL_FUTURE_SKEW = timedelta(minutes=5)


def acl_current(acl: Mapping[str, Any], now: Optional[datetime] = None) -> bool:
    """Whether a recorded permission list was read recently enough to act on: its
    ``read_at`` (ISO instant with offset) within ``ACL_MAX_AGE`` of ``now``; no read_at,
    an unreadable one or one in the future: not current."""
    text = acl.get("read_at")
    if not isinstance(text, str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?(Z|[+-]\d{2}:\d{2})", text.strip()):
        return False
    try:
        read = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return False
    now = now or datetime.now(timezone.utc)
    return now - ACL_MAX_AGE <= read <= now + ACL_FUTURE_SKEW


# SharePoint's claims for every member of the organisation ("Everyone except external users",
# "Everyone"): a grant to one of them reaches every staff member (``source_links`` reads
# links by the same claims)
SP_EVERYONE = ("spo-grid-all-users/", "c:0(.s|true", "c:0-.f|rolemanager|spo-grid-all-users")
# a grant holder that stands for people the capture does not list (a Microsoft 365 group, a
# SharePoint site group, a group claim, a sharing link): whether the person is among them is
# not known here
_THROUGH_GROUP = ("group:", "sitegroup:", "link-scope:", "c:0o.c|", "c:0t.c|")


def own_claims(identities: Any) -> frozenset[str]:
    """``identities`` as a permission list names a person: lower case, with SharePoint's
    one-user claim (``i:0#.f|membership|<address>``) read as the address."""
    named = {str(i).strip().lower() for i in identities or () if isinstance(i, str)
             and str(i).strip()}
    return frozenset(named | {i.rsplit("|", 1)[-1] for i in named
                              if i.startswith("i:0#.f|membership|")})


def _grants_held(acl: Any, identities: frozenset[str], *, inherited_only: bool,
                 now: Optional[datetime] = None) -> Optional[tuple[bool, int, bool]]:
    """(whether a grant naming one of ``identities`` or every staff member holds a write
    role, how many grants counted, whether a write grant goes to a group the person may be
    in) from a recorded permission list (``graph_read.permission_acl``); None when it
    cannot say: not read in full, read too long ago (``acl_current``), or a grant without
    its roles (or, for ``inherited_only``, without whether it is inherited)."""
    if isinstance(acl, str):
        try:
            acl = json.loads(acl)
        except ValueError:
            return None
    if not isinstance(acl, Mapping) or acl.get("status") != "read" \
            or not acl_current(acl, now):
        return None
    grants = acl.get("grants")
    if not isinstance(grants, list):
        return None
    counted, held, through_group = 0, False, False
    for grant in grants:
        if not isinstance(grant, Mapping) or not isinstance(grant.get("roles"), list) \
                or not isinstance(grant.get("identities"), list):
            return None
        if inherited_only and not isinstance(grant.get("inherited"), bool):
            return None
        if inherited_only and not grant["inherited"]:
            continue        # the file's own grant: not the folder's
        counted += 1
        if not {str(r).lower() for r in grant["roles"]} & WRITE_ROLES:
            continue
        names = own_claims(grant["identities"])
        if names & identities or any(any(e in n for e in SP_EVERYONE) for n in names):
            held = True
        elif any(n.startswith(_THROUGH_GROUP) for n in names):
            through_group = True
    return held, counted, through_group


def folder_writable(folder_acl: Any, anchor_acl: Any, identities: Any, *,
                    now: Optional[datetime] = None) -> Optional[bool]:
    """Whether a person holds a write or owner role on a SharePoint folder: from the
    folder's own recorded grants, else from the grants its file (the anchor) inherits from
    it. None: not known (no list read in full or read within ``ACL_MAX_AGE``, a grant
    without its roles, a file with no inherited grants to read, or write held only by a
    group or site group, whose members the capture does not read). Only grants naming the
    person's own identities or every staff member count; a group or a sharing link never
    proves it, and never disproves it either."""
    ids = own_claims(i for i in identities or () if isinstance(i, str)
                     and not str(i).startswith(("group:", "link-scope:")))
    if not ids:
        return None
    for acl, inherited_only in ((folder_acl, False), (anchor_acl, True)):
        found = _grants_held(acl, ids, inherited_only=inherited_only, now=now)
        if found is None or (inherited_only and found[1] == 0):
            continue    # not known here (a file's own grants do not show the folder's)
        held, _counted, through_group = found
        return True if held else (None if through_group else False)
    return None


# the kind of made thing a file is (``made_store.KINDS``), from its file kind
ITEM_KIND = {"docx": "doc", "doc": "doc", "md": "doc", "txt": "doc", "rtf": "doc",
             "xlsx": "sheet", "xls": "sheet", "csv": "sheet", "html": "page", "htm": "page"}


class UploadDesk:
    """Prepared and approved uploads and their files (module doc). The files are items of the
    one store of made things (``operating.made_store``: each file one item, a later file
    given as its next version one more version of it), the journal is ``made.upload_events``.
    ``directory``: where caches beside the made files are kept (a PDF's read text,
    ``ocr_background``), never the files themselves."""

    def __init__(self, directory: Optional[Path], store: Any = None) -> None:
        from operating import made_store
        self.dir = directory
        self.store = store if store is not None else made_store.MadeStore.memory()
        self._lock = threading.Lock()
        if directory is not None:
            (directory / "files").mkdir(parents=True, exist_ok=True, mode=0o700)
            keep_private(directory, 0o700)

    @classmethod
    def for_state_dir(cls, state_dir: Any, store: Any = None) -> "UploadDesk":
        """The desk of ``state_dir`` over ``store`` (default: ``PLX_PG_DSN``'s, outside the
        API: an Assist job)."""
        from operating import made_store
        if store is None:
            store = made_store.MadeStore.default() if state_dir else \
                made_store.MadeStore.memory()
        return cls(Path(state_dir) / "instruct" if state_dir else None, store)

    def _rows(self, *, reader_keys: Optional[Iterable[str]] = None,
              upload_id: Optional[str] = None, file_id: Optional[str] = None
              ) -> list[dict[str, Any]]:
        """The journal's rows in order, only those of ``reader_keys`` / ``upload_id`` /
        ``file_id`` when given."""
        sql, args = "SELECT row FROM made.upload_events WHERE 1 = 1", []
        if reader_keys is not None:
            keys = sorted({k for k in reader_keys if isinstance(k, str) and k})
            if not keys:
                return []
            sql += f" AND reader IN ({','.join('?' * len(keys))})"
            args += keys
        for col, value in (("upload_id", upload_id), ("file_id", file_id)):
            if value is not None:
                sql += f" AND {col} = ?"
                args.append(value)
        with self.store.engine.tx() as tx:
            return [json.loads(r["row"]) for r in tx.q(sql + " ORDER BY seq", args)]

    def _append(self, row: Mapping[str, Any]) -> None:
        with self.store.engine.tx() as tx:
            tx.x("INSERT INTO made.upload_events (event, upload_id, reader, file_id, item_id, "
                 "row) VALUES (?,?,?,?,?,?)",
                 (row["event"], row.get("upload_id"), row.get("reader"), row.get("file_id"),
                  row.get("item_id"), json.dumps(dict(row), sort_keys=True)))

    def kept_bytes(self, file_id: str) -> Optional[bytes]:
        """A kept file's bytes with no reader check: only for a caller that decided access
        itself (a template file the template store let the reader use)."""
        if not re.fullmatch(r"f_[0-9a-f]{24}", file_id or ""):
            return None
        return self.store.file_bytes_by_id(file_id)

    def file(self, reader_key: str, file_id: str) -> Optional[bytes]:
        """A kept file, only for the reader an upload of it was prepared for."""
        return self.file_for((reader_key,), file_id)

    def file_for(self, reader_keys: Iterable[str], file_id: str) -> Optional[bytes]:
        """A kept file, only when it is a version of an item one of ``reader_keys`` (the
        reader's own session key or verified identity ids) owns."""
        got = self.served(reader_keys, file_id)
        return got[0] if got is not None else None

    def served(self, reader_keys: Iterable[str], file_id: str
               ) -> Optional[tuple[bytes, str, str]]:
        """(bytes, kind, file name) of the kept file ``file_id`` as its own version row says
        (the one source of what a made file is served as: Ask's, an upload's, an Assist
        document's alike), when it is a version of an item one of ``reader_keys`` owns; None
        for any other. The newest such version when several hold the same content."""
        keys = {str(k) for k in reader_keys if isinstance(k, str) and k}
        mine = [v for v in self.store.file_versions((file_id,)) if v["owner_key"] in keys]
        if not mine:
            return None
        v = max(mine, key=lambda x: x["at"])
        data = self.store.body(v["item_id"], int(v["n"]))
        if data is None:
            return None
        kind = v.get("file_kind") or ""
        return data, kind, str(v.get("name") or (f"{file_id}.{kind}" if kind else file_id))

    def held_for(self, reader_keys: Iterable[str], file_ids: Iterable[str]) -> set[str]:
        """Which of ``file_ids`` ``file_for`` opens for ``reader_keys`` (the one rule: a
        version of an item one of them owns), for all of them in one read, no content read."""
        allowed = {str(k) for k in reader_keys if isinstance(k, str) and k}
        if not allowed:
            return set()
        return {v["file_id"] for v in self.store.file_versions(file_ids)
                if v["owner_key"] in allowed}

    def stored(self, file_ids: Iterable[str]) -> set[str]:
        """Which of ``file_ids`` the store holds at all, whoever owns them (no content read)."""
        return {v["file_id"] for v in self.store.file_versions(file_ids)}

    def item_of(self, reader_keys: Iterable[str], file_id: str) -> Optional[dict[str, Any]]:
        """The made item (``made_store``) holding ``file_id`` that one of ``reader_keys``
        owns, with its versions newest first (``versions``)."""
        item = self.store.file_item(reader_keys, file_id)
        if item is None:
            return None
        return {**item, "versions": self.store.version_list(item["id"])}

    def prepare(self, reader_key: str, *, name: str, kind: str, data: bytes,
                target: Optional[Target], people: tuple[str, ...] | list[str] = (),
                reply_to: Optional[str] = None, drafted: Optional[str] = None,
                version_of: Optional[str] = None, source: Optional[str] = None,
                origin: str = "ask", strict_version: bool = False,
                label: Optional[str] = None) -> dict[str, Any]:
        """A draft upload (``people``: the addresses the document names, cleared by the
        people exclusion before it is made; ``reply_to``: the email the document answers,
        whose reply may carry it as an attachment, ``card_actions``; ``drafted``: the
        drafted text the file was made from, so a retried instruction finds its file).
        The file is kept as a made item of the reader's: a new item, or, with ``version_of``
        (``f_...``, a file of the reader's), the next version of the item holding it
        (``source``: how, e.g. ``ask_follow_up``, ``grid_edit``; ``FileRefused``
        ``version_of_unknown`` when the reader holds no such file; ``strict_version``: only
        while ``version_of`` is still the newest version, ``FileRefused`` ``overtaken``
        otherwise, nothing kept; ``label``: what the history says of it). The same content
        prepared again for the reader is the item that already holds it."""
        from operating import made_store
        digest = hashlib.sha256(data).hexdigest()
        file_id = made_store.file_id_of(data)
        where = target.__dict__ if target else None
        with self._lock:
            item = self._keep(reader_key, name=name, kind=kind, data=data, file_id=file_id,
                              version_of=version_of, source=source, origin=origin,
                              strict=strict_version, label=label)
            # the same file to the same folder, still waiting for this reader: the same
            # draft (a retried instruction prepares no second upload)
            rows = self._rows(reader_keys=(reader_key,), file_id=file_id)
            approved = {r.get("upload_id") for r in self._rows(reader_keys=(reader_key,))
                        if r["event"] == "approved"}
            for r in reversed(rows):
                if r["event"] == "prepared" and r["reader"] == reader_key and \
                        r["digest"] == digest and r["name"] == name and r["kind"] == kind \
                        and r["target"] == where and r.get("reply_to") == reply_to \
                        and r.get("drafted") == drafted and r["upload_id"] not in approved:
                    return r
            row = {"event": "prepared", "upload_id": "up_" + secrets.token_hex(12),
                   "reader": reader_key, "file_id": file_id, "item_id": item,
                   "name": name, "kind": kind,
                   "size": len(data), "digest": digest, "target": where,
                   "people": sorted({str(p).lower() for p in people})[:200], "at": _now()}
            if reply_to:
                row["reply_to"] = reply_to
            if drafted:
                row["drafted"] = drafted
            if version_of:
                row["version_of"] = version_of
            self._append(row)
        return row

    def _keep(self, reader_key: str, *, name: str, kind: str, data: bytes, file_id: str,
              version_of: Optional[str], source: Optional[str], origin: str,
              strict: bool = False, label: Optional[str] = None) -> str:
        """The made item that keeps this file for ``reader_key`` (module doc of ``prepare``)."""
        from operating import made_store
        media = content_type(kind)
        if version_of:
            older = self.store.file_item((reader_key,), version_of)
            if older is None:
                raise FileRefused("version_of_unknown")
            current = self.store.version(older["id"])
            if strict or current is None or current.get("file_id") != file_id:
                try:
                    self.store.add_version(older["id"], body=data, name=name, media=media,
                                           by_key=reader_key,
                                           source=source or "ask_follow_up", file_id=file_id,
                                           label=label, kind=kind,
                                           expect_file_id=version_of if strict else None)
                except made_store.Overtaken:
                    raise FileRefused("overtaken") from None
            return str(older["id"])
        held = self.store.file_item((reader_key,), file_id)
        if held is not None:
            return str(held["id"])
        return str(self.store.create(
            kind=ITEM_KIND.get(kind.lower(), "file"), title=name, owner_key=reader_key,
            owner_name="", owner_ids=(reader_key,), origin=origin, body=data, name=name,
            media=media, source=source or origin, file_id=file_id, file_kind=kind)["id"])

    def saved_places(self, reader_key: str) -> list[tuple[str, str]]:
        """``[(drive id, folder id), ...]``: every folder the reader's own files were saved
        into (an upload the write path finished, ``done``), the latest save first, each once;
        all of them (the destination picker's "Recent", newest first)."""
        rows = self._rows(reader_keys=(reader_key,))
        done = {r.get("upload_id") for r in rows
                if r["event"] == "outcome" and r.get("reader") == reader_key
                and r.get("status") == "done"}
        out: dict[tuple[str, str], None] = {}
        for r in reversed(rows):
            target = r.get("target") if r["event"] == "prepared" else None
            if r.get("reader") == reader_key and r.get("upload_id") in done \
                    and isinstance(target, Mapping) and target.get("drive") and target.get("parent"):
                out.setdefault((str(target["drive"]), str(target["parent"])), None)
        return list(out)

    def get(self, reader_key: str, upload_id: str) -> Optional[dict[str, Any]]:
        """The reader's own upload with its state (``prepared`` or ``would_upload``)."""
        rows = [r for r in self._rows(upload_id=upload_id) if r["reader"] == reader_key]
        first = next((r for r in rows if r["event"] == "prepared"), None)
        if first is None:
            return None
        done = next((r for r in rows if r["event"] == "approved"), None)
        outcome = next((r for r in rows if r["event"] == "outcome"), None)
        if done is None:
            status = "prepared"
        elif outcome is None:
            # approved, the write path not done with it yet: a live one may be made now
            status = "unknown" if done.get("live") else "would_upload"
        else:
            status = OUTCOME_STATUS.get(outcome.get("status"), "would_upload")
        return {**first, "status": status, "approved_at": done["at"] if done else None,
                "ran": outcome is not None,
                "reasons": list((outcome or {}).get("reasons") or ())}

    def record_outcome(self, reader_key: str, upload_id: str, status: str,
                       reasons: list[str]) -> None:
        """What the write path did with an approved upload (its own row; once)."""
        with self._lock:
            if not any(r["event"] == "outcome" for r in self._rows(upload_id=upload_id)):
                self._append({"event": "outcome", "upload_id": upload_id,
                              "reader": reader_key, "status": status,
                              "reasons": [str(x)[:200] for x in reasons][:8], "at": _now()})

    @staticmethod
    def preview(upload: Mapping[str, Any], opens: Callable[[str], bool],
                missing: Optional[list[str]] = None, *,
                writes: Callable[[Mapping[str, Any]], Optional[bool]],
                acknowledge: tuple[str, ...] = ()) -> dict[str, Any]:
        """Before and after for the upload as the reader may do it now (``opens``: whether
        the reader opens the target's anchor file now; ``writes``: whether they hold write
        access to the target folder now, None when not known: refused either way unless
        True; ``missing``: what a live upload lacks now, empty when approving it uploads,
        None when unknown; ``acknowledge``: the not-routine reasons the confirm accepts,
        shown and covered by the hash)."""
        target = upload.get("target") or None
        problems = []
        if target is None:
            problems.append("No SharePoint folder is chosen: open a file in the folder it "
                            "belongs in and ask again, or name the folder.")
        elif not opens(target["anchor"]):
            problems.append("You can no longer open the folder this goes to.")
        else:
            writable = writes(target)
            if writable is not True:
                problems.append(NO_WRITE if writable is False else WRITE_UNKNOWN)
        where = (target or {}).get("folder") or "no folder"
        after = f"{where} with {upload['name']} ({upload['size']} bytes) added"
        acknowledge = tuple(sorted(set(acknowledge)))
        shown = {"upload_id": upload["upload_id"], "name": upload["name"],
                 "digest": upload["digest"], "target": target,
                 "acknowledge": list(acknowledge)}
        return {"before": f"{where}, without {upload['name']}" if target else "Not chosen",
                "after": after if target else "Not chosen", "problems": problems,
                "missing": [LIVE_MISSING] if missing is None else list(missing),
                "live": missing == [],
                "acknowledge": acknowledge,
                "acknowledge_words": [ACKNOWLEDGE_WORDS.get(r, "Not a routine write: " + r)
                                      for r in acknowledge],
                # whether approving uploads is part of what the reader confirms
                "preview_hash": hashlib.sha256(json.dumps({**shown, "live": missing == []},
                                                          sort_keys=True)
                                               .encode()).hexdigest()}

    def approve(self, reader_key: str, upload: Mapping[str, Any], shown: Mapping[str, Any],
                *, confirm: bool, preview_hash: str) -> bool:
        """Record the reader's approval of the preview they saw; nothing is uploaded.
        True only for the one request that recorded it (a double click's second request,
        or a later one, gets False and must not run the upload)."""
        if confirm is not True:
            raise FileRefused("not_confirmed")
        if shown["problems"]:
            raise FileRefused("problems")
        if preview_hash != shown["preview_hash"]:
            raise FileRefused("preview_changed")
        with self._lock:
            if self.get(reader_key, upload["upload_id"])["status"] != "prepared":
                return False
            self._append({"event": "approved", "upload_id": upload["upload_id"],
                          "reader": reader_key, "preview_hash": preview_hash,
                          "live": bool(shown.get("live")), "at": _now()})
            return True


__all__ = ["FileRefused", "KINDS", "LIVE_MISSING", "MEDIA", "NO_WRITE", "Target", "UploadDesk",
           "WRITE_UNKNOWN", "file_name", "folder_writable", "make", "target_of"]
