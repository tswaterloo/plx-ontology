"""The layout a person keeps as their go-to for a kind of document, and the company's default
(owner 12-15: "do they get the same template? Vince is going to want to keep one as his
go-to"). Kept beside the company's mined layouts and logo (``<state>/doc-style``).

* **What is kept** is a reference to a real document, never its content and never template
  code: a file the person made or uploaded (``file:f_...``), a SharePoint file or a mail
  attachment, which the model opens and follows each time (``plx.look``, ``plx.build_file``
  files), the way Claude follows project knowledge. The kind is the person's own words
  ("customer quote"); the model decides which kept layout a request is for. Nothing here reads
  meaning from words.
* **A person's own choice** is theirs only and opened by its handle through their own door
  on every use (``doc_layout._opened``): what they may no longer open is refused then.
* **The company default** is only ever one of the owner's OWN Workbench files (made or
  uploaded here: no per-reader access rules hang on it), never a SharePoint file, a mail
  attachment or anyone else's file, whose access is per reader (12-15 review: a copied
  SharePoint or mail document would have become readable by all staff). The owner sees that
  file and confirms that everyone making that kind of document will open it. It is told to
  readers as ``layout:<id>`` (its name only to the owner) and read from the owner's live item
  on each open (``open_default``): nothing is copied, and deleting or replacing the file ends
  it. Re-checking each reader's access to the source instead was weighed and not taken: the
  owner's own made files open for the owner only, so such a default would reach no one.
* **Who sets what.** A person's own choice: by them, in Ask (``plx.template`` prefer) or on
  the file. The company default: only the owner-open reader, only as their own confirmed
  action in the app (``POST /api/layouts`` with ``confirm``, the file menu's two steps); the
  model may propose it to the owner but never sets it (an email it reads could ask it to).
* **Failures are said**: an unreadable or unwritable file of choices is refused and logged,
  never read as none or overwritten.

Evidence: isolated-fixture (``operator_api/tests/test_layout_choices.py``)."""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import logging
import os
import re
import threading
from pathlib import Path
from typing import Any, Mapping, Optional

from pydantic import BaseModel, Field

LOG = logging.getLogger("operator_api.layout_choices")
SCHEMA = "plx-layout-choices/v2"
SCOPES = ("me", "company")
HANDLE = "layout:"
_ID = re.compile(r"[0-9a-f]{24}")
_FILE = re.compile(r"file:(f_[0-9a-f]{24})")
_LOCK = threading.Lock()



class ChoiceRefused(ValueError):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _dir(state_dir: Any) -> Optional[Path]:
    return Path(str(state_dir)) / "doc-style" if state_dir else None


def _who(reader: Any) -> str:
    return hashlib.sha256(str(reader.key).encode()).hexdigest()[:24]


def kind_key(kind: Any) -> str:
    """The kind as a key: the person's words, case and spacing aside (not a meaning)."""
    return " ".join(str(kind or "").split()).casefold()[:80]


def _load(state_dir: Any) -> dict[str, Any]:
    """The kept choices; none yet: empty. Unreadable: ``ChoiceRefused`` (logged), never read
    as empty, so a write never overwrites what could not be read."""
    base = _dir(state_dir)
    if base is None:
        raise ChoiceRefused("Layouts can't be kept on this server (no state directory).")
    path = base / "layout-choices.json"
    try:
        got = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return {"schema": SCHEMA, "company": {}, "people": {}}
    except (OSError, ValueError) as err:
        LOG.warning("layout choices unreadable: %s", type(err).__name__)
        raise ChoiceRefused("The kept layouts could not be read; nothing was changed.") from None
    if not isinstance(got, dict) or got.get("schema") != SCHEMA:
        LOG.warning("layout choices: unknown schema")
        raise ChoiceRefused("The kept layouts are in a form this version does not read; "
                            "nothing was changed.")
    got.setdefault("company", {})
    got.setdefault("people", {})
    return got


def _save(state_dir: Any, data: Mapping[str, Any]) -> None:
    base = _dir(state_dir)
    assert base is not None
    base.mkdir(parents=True, exist_ok=True)
    tmp = base / f".layout-choices.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, base / "layout-choices.json")


@contextlib.contextmanager
def _said_write() -> Any:
    """A choice that could not be written (a read-only or full disk) is refused, said and
    logged; never a half-kept choice reported as kept."""
    try:
        yield
    except OSError as err:
        LOG.warning("layout choice not written: %s", type(err).__name__)
        raise ChoiceRefused(f"The layout could not be kept here ({type(err).__name__}); "
                            "nothing was changed.") from None


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def _checked(backend: Any, reader: Any, kind: Any, scope: Any, *, confirmed: bool) -> str:
    """The kind's key once the reader may change this scope (module doc), or refused."""
    key = kind_key(kind)
    if not key:
        raise ChoiceRefused("kind: the kind of document in the person's words (a customer "
                            "quote, an order confirmation).")
    if scope not in SCOPES:
        raise ChoiceRefused("for is me or company.")
    if getattr(getattr(reader, "session", None), "view_as", False):
        raise ChoiceRefused("Nothing is changed while viewing as someone else.")
    if scope == "company":
        if not _owner(backend, reader):
            raise ChoiceRefused("Only the owner sets the company's default layout; keep it as "
                                "yours (for: me).")
        if not confirmed:
            raise ChoiceRefused("The company's default layout is set by the owner themself: "
                                "on the file, ··· then Company default, confirmed. Tell them "
                                "that; nothing was changed.")
    return key


def choose(backend: Any, reader: Any, *, kind: Any, ref: Any, scope: Any = "me",
           confirmed: bool = False) -> dict[str, Any]:
    """Keep ``ref`` as the go-to layout of ``kind`` for the reader (``me``) or, by the owner's
    own confirmed action, for the company (module doc); the kept choice, or refused."""
    from . import doc_layout
    key = _checked(backend, reader, kind, scope, confirmed=confirmed)
    handle = str(ref or "").strip()
    if not handle or handle.startswith(HANDLE):
        raise ChoiceRefused("file: the document to follow (file:<id>, a SharePoint file or a "
                            "mail attachment).")
    try:   # the chooser must be able to open it now, through their own door
        name, _data = doc_layout._opened(backend, reader, handle, text=False)
    except doc_layout.Unopened as why:
        raise ChoiceRefused(f"{handle} can't be opened for you ({why}); nothing was kept."
                            ) from None
    choice: dict[str, Any] = {"kind": " ".join(str(kind).split())[:80], "name": name,
                              "source": handle, "chosen_by": _who(reader), "at": _now()}
    if scope == "company":
        m = _FILE.fullmatch(handle)
        keys = _keys(backend, reader)
        if m is None or _served(backend, keys, m.group(1)) is None:
            raise ChoiceRefused("The company's default can only be a file you made or uploaded "
                                "here yourself (a SharePoint file or a mail attachment opens "
                                "differently for each person); nothing was changed.")
        if _names_excluded(backend, keys, m.group(1)):
            raise ChoiceRefused("That file names someone whose data stays with you, so it "
                                "can't be every person's layout; choose another.")
        choice["owner_keys"] = keys
    state = getattr(backend, "state_dir", None)
    with _LOCK, _said_write():
        kept = _load(state)
        if scope == "company":
            choice["id"] = hashlib.sha256(f"{key}|{handle}".encode()).hexdigest()[:24]
            kept["company"][key] = choice
        else:
            kept["people"].setdefault(_who(reader), {})[key] = choice
        _save(state, kept)
    LOG.info("layout chosen: scope=%s", scope)
    return {"kept": True, "for": scope, "kind": choice["kind"], "name": name,
            "ref": HANDLE + choice["id"] if scope == "company" else handle}


def clear(backend: Any, reader: Any, *, kind: Any, scope: Any = "me",
          confirmed: bool = False) -> dict[str, Any]:
    """Drop the reader's choice (or, by the owner's confirmed action, the company's)."""
    key = _checked(backend, reader, kind, scope, confirmed=confirmed)
    state = getattr(backend, "state_dir", None)
    with _LOCK, _said_write():
        kept = _load(state)
        where = kept["company"] if scope == "company" else kept["people"].get(_who(reader), {})
        gone = where.pop(key, None)
        if gone is not None:
            _save(state, kept)
    return {"cleared": gone is not None, "for": scope, "kind": key}


def chosen(backend: Any, reader: Any) -> dict[str, Any]:
    """``{"mine": [...], "company": [...]}`` as this reader may be told them: their own
    choices whole; each company default as its kind and ``layout:<id>`` only (its name and
    source only to the owner who set it), ``overridden`` where their own choice of the kind
    comes first. An unreadable file of choices: both empty, and ``unreadable`` (said)."""
    try:
        kept = _load(getattr(backend, "state_dir", None))
    except ChoiceRefused as why:
        return {"mine": [], "company": [], "unreadable": why.message}
    me = _who(reader) if getattr(reader, "key", None) else ""
    mine = kept["people"].get(me, {})
    company = []
    for k, c in sorted(kept["company"].items()):
        told: dict[str, Any] = {"kind": c["kind"], "ref": HANDLE + c["id"]}
        if c.get("chosen_by") == me:
            told.update(name=c.get("name"), source=c.get("source"))
        if k in mine:
            told["overridden"] = True
        company.append(told)
    return {"mine": [{"kind": c["kind"], "name": c["name"], "ref": c["source"]}
                     for _k, c in sorted(mine.items())], "company": company}


def context_lines(backend: Any, reader: Any) -> list[str]:
    """What each Ask turn is told of the layouts kept (none: nothing said)."""
    got = chosen(backend, reader)
    if got.get("unreadable"):
        return [f"The kept document layouts could not be read ({got['unreadable']}); say so "
                "if the person asks for a document they keep a layout for."]
    parts = [f"{c['kind']}: theirs, {c['name']} ({c['ref']})" for c in got["mine"]]
    parts += [f"{c['kind']}: the company's default ({c['ref']})"
              for c in got["company"] if not c.get("overridden")]
    if not parts:
        return []
    return ["Layouts kept for documents this person makes: " + "; ".join(parts) + ". When "
            "they ask for one of these kinds, open that document (plx.look, or give it in "
            "plx.build_file files) and follow its layout with this request's content, unless "
            "they ask for another; one that does not open is said and left out. To keep another "
            "as theirs (\"use this one from now on\"), plx.template action prefer."]


def _keys(backend: Any, reader: Any) -> list[str]:
    """The reader's own ids their made files are kept under (``_upload_reader_keys``)."""
    fn = getattr(backend, "_upload_reader_keys", None)
    got = fn(reader) if callable(fn) else (reader.key,)
    return sorted({str(k) for k in got if isinstance(k, str) and k})


def _names_excluded(backend: Any, keys: Any, file_id: str) -> bool:
    """Whether the file names anyone the people exclusion keeps to the owner (the addresses
    its keeping recorded); undecidable (no list loaded): True, fail closed."""
    guard_of = getattr(backend, "_instruct_guard", None)
    guard = guard_of() if callable(guard_of) else None
    if guard is None or getattr(guard, "unavailable", False):
        return True
    uploads = getattr(backend, "_uploads", None)
    rows = uploads()._rows(reader_keys=list(keys), file_id=file_id) if callable(uploads) else []
    named = {str(a) for r in rows for a in r.get("people") or ()}
    try:
        return any(guard.is_excluded(a) for a in named)
    except Exception:  # noqa: BLE001 - a guard that cannot answer clears nobody
        LOG.warning("layout choice: the people list could not decide a named address")
        return True


def _served(backend: Any, keys: Any, file_id: str) -> Optional[tuple[bytes, str, str]]:
    uploads = getattr(backend, "_uploads", None)
    desk = uploads() if callable(uploads) else None
    return desk.served(keys, file_id) if desk is not None and hasattr(desk, "served") else None


def open_default(backend: Any, reader: Any, handle: str) -> Any:
    """A company default by its ``layout:<id>``: (name, bytes) of the owner's file as their
    live item holds it now, for a signed-in reader (``doc_layout._opened`` has checked the
    people list first), or an error result naming nothing of it (none kept now, or the file
    is gone)."""
    from . import doc_read_tool as drt
    lid = handle[len(HANDLE):] if handle.startswith(HANDLE) else ""
    try:
        kept = _load(getattr(backend, "state_dir", None)) if _ID.fullmatch(lid) else None
    except ChoiceRefused as why:
        return drt._error("not_ready", why.message)
    found = next((c for c in (kept or {}).get("company", {}).values() if c.get("id") == lid),
                 None)
    m = _FILE.fullmatch(str((found or {}).get("source") or ""))
    got = _served(backend, found.get("owner_keys") or (), m.group(1)) if m and found else None
    if got is None:
        return drt._error("not_found", "No company layout is kept under that handle now.")
    return str(got[2] or found.get("name") or "layout"), got[0]


def _owner(backend: Any, reader: Any) -> bool:
    check = getattr(backend, "_is_owner", None)
    try:
        return bool(check(reader)) if callable(check) else False
    except Exception:  # noqa: BLE001 - undecidable: not the owner (fail closed)
        LOG.warning("owner check failed for a layout choice")
        return False


class LayoutChoiceBody(BaseModel):
    """A layout to keep (``file``) for a kind of document, or ``clear`` to drop it; the
    company's default needs ``confirm`` (the owner's second step in the app)."""
    kind: str = Field(min_length=1, max_length=80)
    file: str = Field(default="", max_length=400)
    scope: str = Field(default="me", pattern="^(me|company)$")
    clear: bool = False
    confirm: bool = False


def install(app: Any, backend: Any, reader: Any) -> None:
    """``GET /api/layouts`` (what this reader may be told of the kept layouts) and ``POST
    /api/layouts`` (keep or clear one; the company's default only by the owner, confirmed)."""
    from fastapi import Depends

    from .errors import UserFacing

    @app.get("/api/layouts", tags=["documents"])
    def layouts(who: Any = Depends(reader)) -> dict[str, Any]:
        """The layouts kept for the documents you make: yours and the company's defaults."""
        return chosen(backend, who)

    @app.post("/api/layouts", tags=["documents"])
    def layouts_keep(body: LayoutChoiceBody, who: Any = Depends(reader)) -> dict[str, Any]:
        """Keep a document as the layout to follow for a kind of document (yours, or the
        company's default by the owner, confirmed), or clear it. Nothing else changes."""
        try:
            if body.clear:
                return clear(backend, who, kind=body.kind, scope=body.scope,
                             confirmed=body.confirm)
            return choose(backend, who, kind=body.kind, ref=body.file, scope=body.scope,
                          confirmed=body.confirm)
        except ChoiceRefused as why:
            raise UserFacing("layout_refused", why.message, 422) from None


__all__ = ["ChoiceRefused", "HANDLE", "choose", "chosen", "clear",
           "context_lines", "install", "kind_key", "open_default"]
