"""Shared items: what Ask makes (a document, a sheet, an interactive page, a file) shared
between people at Petra, co-edited live, commented with @-mentions, with its versions.

The store is the one store of made things (``operating.made_store``, Postgres schema
``made``; SQLite ``shared-items/shared.sqlite`` until 12-15): ``SharedItems`` is its routes'
names. A shared item is a made item:

* the item, its owner (the asker who made it), the Ask answer it was made from
  (``answer_id``, the owner's own kept answer, checked when it is made); a page or a file
  shared from an answer is the item already holding that file (its current version);
* access rows: who it is shared with and as what (``view`` < ``comment`` < ``edit``); a
  ``link_access`` on the item lets any signed-in colleague with the link open it as that role;
* the co-editing log: every Yjs update of a co-edited item in order (``seq``), so a version
  is a ``seq`` and the item at it is every update up to it. The server never reads Yjs: it
  stores and relays (the clients merge; Yjs updates commute and repeat safely);
* figures: every data-bearing embed (a chart, a table, a block of an Ask answer). Its values
  are kept here, never in the shared document: the document holds a reference, and each
  viewer gets each figure decided for them (below);
* comments and notices (an @-mention's in-app notice), named versions (marks);
* segments and heads: once enough updates gather (``COMPACT_UPDATES``), they are merged by
  Yjs's own ``mergeUpdates`` (``yjs_merge``, the app's yjs under node: the server never
  interprets an update) into one segment per version point and one head; the merged updates
  are removed. A client joining gets the head and the updates after it. Without node and yjs
  nothing is merged, said in the log, and every update stays stored.

Bounds (plumbing, each said to the person when met, never a silent cut): one update at most
``UPDATE_MAX_BYTES`` (under the socket's 16 MiB frame), and an item keeps at most
``ITEM_MAX_BYTES`` with its history; past it, changes are refused with the reason. An update
that changes nothing is never stored.

Anyone who may view an item may read every version of it (its whole history), as in any
shared document: a version holds only what people typed and figure references, never a
figure's values, which are decided per viewer each time.

The permission rule: everything an item shows that came from data is decided for the
viewer with the one decision Ask uses for a kept answer shown again
(``ask_reopen.withheld_now``, the maker's own view ``withheld_own``): the item through the
answer it was made from, each figure through the answer it came from. Withheld: the viewer
is told the one plain line why and gets none of it. Anything that cannot be decided is
withheld (``UNDECIDED``), said so. The people exclusion is decided on every read for the
owner and the viewer (fail closed: an unloaded list refuses).
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional, Sequence

from operating import made_store as made
from operating.instruct_files import content_type

LOG = logging.getLogger("operator_api.shared_items")

KINDS, ROLES, RANK, LINK_ACCESS = made.KINDS, made.ROLES, made.RANK, made.LINK_ACCESS
EDITABLE = frozenset({"doc", "sheet"})      # co-edited through the sync socket
# what a person may type, refused (never cut) past it: a title, a comment
TITLE_MAX = 300
COMMENT_MAX = 20_000
# plumbing bounds, each stated to the person when met (never a silent cut): one update (under
# the socket's 16 MiB frame), and everything one item keeps (its state and its history)
UPDATE_MAX_BYTES = int(os.environ.get("PLX_SHARED_UPDATE_MAX_BYTES", str(8 * 2**20)))
ITEM_MAX_BYTES = int(os.environ.get("PLX_SHARED_ITEM_MAX_BYTES", str(256 * 2**20)))
# the stored updates are merged (``compact``) past either
COMPACT_UPDATES = int(os.environ.get("PLX_SHARED_COMPACT_UPDATES", "400"))
COMPACT_BYTES = 2 * 2**20
READ_PAGE = made.READ_PAGE
EMPTY_UPDATE = b"\x00\x00"     # a Yjs update that changes nothing
# a decision kept for one viewer, item answer and door mark (a page loads several figures)
DECIDED_SECONDS = 60.0
MARK_SECONDS = 5.0     # a viewer's door mark, read once per this for a burst of reads

GONE = "This item was deleted by its owner."
NOT_KEPT_SOURCE = "The Ask answer this was made from is no longer kept, so it cannot be checked against your access."
UNKNOWN_PART = "unknown_part"


class TooBig(ValueError):
    """An update past ``UPDATE_MAX_BYTES``, or one the item cannot keep (``ITEM_MAX_BYTES``):
    ``message`` says which to the person."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _mb(n: int) -> str:
    return f"{n / 2**20:.1f} MB"


def check_update(data: bytes, item_bytes: int) -> None:
    """Refuse an empty update (``ValueError``) or one past a bound (``TooBig``, said why)."""
    if not data or data == EMPTY_UPDATE:
        raise ValueError("empty_update")
    if len(data) > UPDATE_MAX_BYTES:
        raise TooBig(f"That change is {_mb(len(data))}; one change can be at most "
                     f"{_mb(UPDATE_MAX_BYTES)}. Undo it, or make it in smaller parts.")
    if item_bytes + len(data) > ITEM_MAX_BYTES:
        raise TooBig(f"This item has reached the {_mb(ITEM_MAX_BYTES)} it can keep with its "
                     "history, so it takes no more changes. Ask its owner to start a copy.")


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


new_id = made.new_id


class SharedItems:
    """Shared items over the one store of made things (``operating.made_store``, Postgres
    schema ``made``; module doc): the routes' names for it. A shared item IS a made item: a
    page or file shared from an Ask answer is the item that already holds that file (its
    owner's), with access rows; a doc or sheet shared to co-edit is a new item holding the
    co-editing log. ``directory`` is only where the merge's health file is written for the
    ops alarm (``write_merge_health``)."""

    def __init__(self, store: made.MadeStore, directory: Optional[Path] = None) -> None:
        self.made = store
        self.directory = Path(directory) if directory is not None else None
        if self.directory is not None:
            self.directory.mkdir(parents=True, exist_ok=True)

    @classmethod
    def memory(cls) -> "SharedItems":
        return cls(made.MadeStore.memory())

    @classmethod
    def for_backend(cls, backend: Any) -> "SharedItems":
        override = os.environ.get("PLX_SHARED_ITEMS_DIR")
        state = getattr(backend, "state_dir", None)
        directory = Path(override) if override else Path(state) / "shared-items" if state \
            else None
        return cls(made.MadeStore.for_backend(backend), directory)

    # -- items --

    @staticmethod
    def _shown(item: Optional[dict[str, Any]], version: Optional[Mapping[str, Any]] = None
               ) -> Optional[dict[str, Any]]:
        if item is None:
            return None
        meta = item.get("meta") or {}
        item["file_id"] = meta.get("file_id")
        item["file_name"] = meta.get("file_name")
        item["file_kind"] = meta.get("file_kind")
        return item

    def create(self, *, kind: str, title: str, owner_key: str, owner_name: str,
               owner_ids: Iterable[str], answer_id: Optional[str], thread: Optional[str],
               file_id: Optional[str] = None, file_name: Optional[str] = None,
               file_kind: Optional[str] = None, file_bytes: Optional[bytes] = None,
               seed: Optional[bytes] = None) -> dict[str, Any]:
        if kind not in KINDS:
            raise ValueError("kind")
        if seed:
            check_update(seed, 0)
        meta = {"shared_item": True, "file_id": file_id, "file_name": file_name,
                "file_kind": file_kind}
        held = self.made.file_item([owner_key], file_id) if file_id else None
        if held is not None:
            # the file is already an item of its owner's: sharing it is that item
            self.made.update_item(held["id"], title=title, kind=kind, answer_id=answer_id,
                                  thread=thread)
            self.made.merge_meta(held["id"], put=meta)
            item_id = held["id"]
        else:
            body = file_bytes
            item_id = self.made.create(
                kind=kind, title=title, owner_key=owner_key, owner_name=owner_name,
                owner_ids=owner_ids, origin="share", answer_id=answer_id, thread=thread,
                meta=meta, body=body, name=file_name or title,
                media=content_type(file_kind) if file_kind else "", source="share",
                file_kind=file_kind or "",
                file_id=made.file_id_of(body) if body is not None else None)["id"]
        if seed:
            self.made.append(item_id, owner_key, owner_name, seed)
        return self.get(item_id) or {}

    def file_bytes(self, item_id: str) -> Optional[bytes]:
        """The shared page's or file's content: its item's current version."""
        return self.made.body(item_id)

    def get(self, item_id: str, *, deleted: bool = False) -> Optional[dict[str, Any]]:
        return self._shown(self.made.get(item_id, deleted=deleted))

    def update_item(self, item_id: str, *, title: Optional[str] = None,
                    link_access: Optional[str] = None) -> None:
        self.made.update_item(item_id, title=title, link_access=link_access)

    def delete(self, item_id: str) -> None:
        """Delete it for everyone. An item made elsewhere (an Ask file shared from its answer)
        stays its owner's: only its sharing ends (every access row revoked, the link off),
        so the owner's chat keeps the file; one made by sharing is deleted."""
        item = self.made.get(item_id)
        if item is None or item["origin"] == "share":
            self.made.delete(item_id)
            return
        for a in self.made.access(item_id):
            self.made.revoke(item_id, a["person_key"])
        self.made.update_item(item_id, link_access="off")
        self.made.merge_meta(item_id, put={"shared_item": False})

    def touch(self, item_id: str) -> None:
        self.made.touch(item_id)

    def owned(self, owner_key: str) -> list[dict[str, Any]]:
        """The items ``owner_key`` made into shared items (shared or not yet)."""
        return [self._shown(i) for i in self.made.owned(owner_key)  # type: ignore[misc]
                if (i.get("meta") or {}).get("shared_item")]

    def edited_by(self, author_key: str, item_ids: Iterable[str]) -> dict[str, float]:
        """Which of ``item_ids`` ``author_key`` wrote to (``MadeStore.written_by``)."""
        return self.made.written_by(author_key, item_ids)

    # -- the library's own marks on a person's made files: its name, removed --

    def library(self, reader_keys: Iterable[str], file_ids: Iterable[str]
                ) -> dict[str, dict[str, Any]]:
        """``file_id`` -> ``{item_id, title, removed_at}`` of the reader's own item holding
        each file (the newest such): its title is the name the library shows."""
        keys = {k for k in reader_keys if isinstance(k, str) and k}
        out: dict[str, dict[str, Any]] = {}
        for v in self.made.file_versions(file_ids):
            if not (v["owner_key"] in keys or set(v["owner_ids"]) & keys):
                continue
            had = out.get(v["file_id"])
            if had is None or v["at"] > had["at"]:
                out[v["file_id"]] = {"item_id": v["item_id"], "title": v["title"],
                                     "removed_at": (v.get("meta") or {}).get(made.REMOVED),
                                     "at": v["at"]}
        return out

    def mark_made(self, reader_keys: Iterable[str], file_id: str, *, made_name: str,
                  name: Optional[str] = None, removed: Optional[bool] = None
                  ) -> dict[str, Any]:
        """Rename (``name``; ``""``: the name it was made with) or remove / bring back
        (``removed``) the reader's own made file in their library: its item's title and its
        ``library_removed_at`` mark. The file's content and the chat that made it are not
        changed. LookupError when no item of theirs holds it."""
        item = self.made.file_item(reader_keys, file_id)
        if item is None:
            raise LookupError(file_id)
        if removed is True:
            self.made.merge_meta(item["id"], put={made.REMOVED: made.now()})
        elif removed is False:
            self.made.merge_meta(item["id"], drop=(made.REMOVED,))
        if name is not None:
            self.made.update_item(item["id"], title=name or made_name)
        got = self.made.get(item["id"]) or item
        return {"item_id": got["id"], "title": got["title"],
                "removed_at": (got.get("meta") or {}).get(made.REMOVED)}

    def shared_with(self, ids: Iterable[str]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        return [(self._shown(i), a) for i, a in self.made.shared_with(ids)]  # type: ignore[misc]

    # -- access --

    def grant(self, item_id: str, *, person_key: str, email: str, name: str, oid: str,
              role: str, granted_by: str) -> None:
        self.made.grant(item_id, person_key=person_key, email=email, name=name, oid=oid,
                        role=role, granted_by=granted_by)

    def revoke(self, item_id: str, person_key: str) -> bool:
        return self.made.revoke(item_id, person_key)

    def access_epoch(self, item_id: str) -> Optional[int]:
        return self.made.access_epoch(item_id)

    def access(self, item_id: str) -> list[dict[str, Any]]:
        return self.made.access(item_id)

    # -- sync log --

    def append(self, item_id: str, author_key: str, author_name: str, data: bytes) -> int:
        """Store one update; its seq. Refused (``TooBig``) past ``UPDATE_MAX_BYTES`` or when the
        item would pass ``ITEM_MAX_BYTES``; an empty update is never stored (``ValueError``)."""
        return self.made.append(item_id, author_key, author_name, data, check=check_update)

    def last_seq(self, item_id: str) -> int:
        return self.made.last_seq(item_id)

    def head_seq(self, item_id: str) -> int:
        return self.made.head_seq(item_id)

    def updates(self, item_id: str, after: int = 0, upto: Optional[int] = None
                ) -> list[tuple[int, bytes]]:
        return self.made.updates(item_id, after, upto)

    def history(self, item_id: str, since: int = 0) -> Iterator[tuple[int, bytes]]:
        return self.made.history(item_id, since)

    def compact_due(self, item_id: str) -> bool:
        return self.made.compact_due(item_id, COMPACT_UPDATES, COMPACT_BYTES)

    def compact(self, item_id: str, merge: Callable[[Sequence[bytes]], bytes]) -> int:
        return self.made.compact(item_id, merge)

    # -- versions --

    def name_version(self, item_id: str, label: str, author_key: str, author_name: str
                     ) -> int:
        return self.made.name_mark(item_id, label, author_key, author_name)

    def versions(self, item_id: str, before: Optional[int] = None, limit: int = 100
                 ) -> tuple[list[dict[str, Any]], Optional[int]]:
        return self.made.timeline(item_id, before, limit)

    def version_state(self, item_id: str, seq: int) -> Optional[Iterator[bytes]]:
        return self.made.state_at(item_id, seq)

    # -- figures --

    def add_figure(self, item_id: str, *, answer_id: str, answer_owner: str, part: str,
                   payload: Mapping[str, Any], added_by: str) -> str:
        return self.made.add_figure(item_id, answer_id=answer_id, answer_owner=answer_owner,
                                    part=part, payload=payload, added_by=added_by)

    def figure(self, item_id: str, figure_id: str) -> Optional[dict[str, Any]]:
        return self.made.figure(item_id, figure_id)

    # -- comments and notices --

    def add_comment(self, item_id: str, *, parent_id: Optional[str], anchor: Optional[str],
                    author_key: str, author_name: str, body: str, mentions: Sequence[str]
                    ) -> dict[str, Any]:
        got = self.made.add_comment(item_id, parent_id=parent_id, anchor=anchor,
                                    author_key=author_key, author_name=author_name, body=body,
                                    mentions=mentions)
        return _comment(got) if got else {}

    def comment(self, comment_id: str) -> Optional[dict[str, Any]]:
        got = self.made.comment(comment_id)
        return _comment(got) if got is not None else None

    def comments(self, item_id: str) -> list[dict[str, Any]]:
        return [_comment(c) for c in self.made.comments(item_id)]

    def edit_comment(self, comment_id: str, *, body: Optional[str] = None,
                     resolved: Optional[bool] = None, deleted: bool = False) -> None:
        self.made.edit_comment(comment_id, body=body, resolved=resolved, deleted=deleted)

    def notify(self, *, recipient_key: str, recipient_email: str, item_id: str,
               comment_id: Optional[str], kind: str, actor_name: str, snippet: str) -> None:
        self.made.notify(recipient_key=recipient_key, recipient_email=recipient_email,
                         item_id=item_id, comment_id=comment_id, kind=kind,
                         actor_name=actor_name, snippet=snippet)

    def notices(self, ids: Iterable[str]) -> list[dict[str, Any]]:
        return self.made.notices(ids)

    def mark_read(self, ids: Iterable[str], notice_ids: Optional[Sequence[str]]) -> int:
        return self.made.mark_read(ids, notice_ids)


def _comment(row: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(row)
    for k in ("created_at", "edited_at", "resolved_at"):
        out[k] = _iso(out[k]) if out.get(k) is not None else None
    return out


# ---------------------------------------------------------------------------- merging


MERGE_SCRIPT = Path(__file__).resolve().parents[1] / "app" / "scripts" / "yjs-merge.mjs"
MERGE_SECONDS = 120


# production installs node here (deploy/systemd/plx-app.service), off the API's PATH
NODE_PATHS = ("/data/tools/node/bin/node",)
MERGE_HEALTH = "merge-health.json"
MERGE_HEALTH_SCHEMA = "plx.shared_merge_health.v1"


def node_path() -> Optional[str]:
    """The node that runs the merge: ``PLX_NODE``, else the installed one, else PATH's."""
    import shutil
    named = os.environ.get("PLX_NODE")
    if named:
        return named if os.access(named, os.X_OK) else None
    for path in NODE_PATHS:
        if os.access(path, os.X_OK):
            return path
    return shutil.which("node")


def merge_available() -> Optional[str]:
    """None when Yjs's own merge can run here (node and the app's yjs); else why not."""
    if os.environ.get("PLX_SHARED_MERGE", "on") == "off":
        return "switched off (PLX_SHARED_MERGE=off)"
    if node_path() is None:
        return "node is not installed (PLX_NODE, " + ", ".join(NODE_PATHS) + " or PATH)"
    if not (MERGE_SCRIPT.parents[1] / "node_modules" / "yjs").is_dir():
        return "the app's yjs package is not installed"
    return None


def yjs_merge(updates: Sequence[bytes]) -> bytes:
    """``Y.mergeUpdates`` of ``updates`` (one update holding all of them), by the app's own
    yjs in a node process with a bare environment (none of the API's): the server never
    interprets an update itself."""
    import subprocess
    node = node_path()
    if node is None:
        raise RuntimeError("node is not installed")
    framed = b"".join(len(u).to_bytes(4, "big") + u for u in updates)
    env = {"PATH": f"{os.path.dirname(node)}:/usr/bin:/bin", "LANG": "C.UTF-8",
           "NODE_ENV": "production"}
    done = subprocess.run([node, str(MERGE_SCRIPT)], input=framed, capture_output=True,
                          timeout=MERGE_SECONDS, cwd=str(MERGE_SCRIPT.parents[1]), env=env,
                          check=False)
    if done.returncode != 0 or not done.stdout:
        raise RuntimeError("yjs merge failed: " + done.stderr.decode("utf-8", "replace")[-300:])
    return done.stdout


def write_merge_health(directory: Optional[Path], *, off: Optional[str],
                       failing: Mapping[str, Mapping[str, Any]]) -> None:
    """The merge's health for the ops alarm (``operating.ops_alarms.shared_merge_checks``):
    whether it can run and which items fail to merge."""
    if directory is None:
        return
    doc = {"schema": MERGE_HEALTH_SCHEMA, "ok": off is None and not failing, "off": off,
           "failing": {k: dict(v) for k, v in failing.items()}, "at": _iso(time.time())}
    tmp = Path(directory) / (MERGE_HEALTH + ".part")
    try:
        tmp.write_text(json.dumps(doc), encoding="utf-8")
        os.replace(tmp, Path(directory) / MERGE_HEALTH)
    except OSError as error:   # said in the log; the alarm then reads an old or no file
        LOG.warning("shared items: merge health not written: %s", type(error).__name__)


# ---------------------------------------------------------------------------- decisions


def figure_part(answer: Mapping[str, Any], part: str) -> Optional[dict[str, Any]]:
    """The part of a kept Ask answer a figure shows, as the answer kept it: ``chart:<i>``,
    ``block:<i>``, ``table:<i>`` (a cited query result) or ``answer`` (its direct answer).
    None for any other part (refused, never guessed)."""
    if part == "answer":
        text = answer.get("direct_answer")
        return {"kind": "answer", "text": text} if isinstance(text, str) and text else None
    name, _, index = part.partition(":")
    lists = {"chart": "charts", "block": "blocks", "table": "cited"}
    if name not in lists or not index.isdigit():
        return None
    got = answer.get(lists[name])
    i = int(index)
    if not isinstance(got, list) or i >= len(got) or not isinstance(got[i], Mapping):
        return None
    shown = {k: v for k, v in got[i].items() if not str(k).startswith("_")}
    if name == "table":   # the statement stays with the answer; the rows are the figure
        shown.pop("query", None)
    return {"kind": name, **shown}


class Decisions:
    """The one decision (module doc) for a viewer and an Ask answer, kept ``DECIDED_SECONDS``
    per viewer, answer and the viewer's door mark (a new mark decides again at once)."""

    def __init__(self, backend: Any, work: Any) -> None:
        self.backend, self.work = backend, work
        self._kept: dict[tuple[str, str, str, str], tuple[float, Optional[str]]] = {}
        self._marks: dict[str, tuple[float, str]] = {}
        self._lock = threading.Lock()

    def _read_mark(self, viewer: Any) -> Optional[str]:
        """The viewer's door mark (``backend._ask_door_mark``: their identity, access, the
        exclusion and revocation state, read live, and slow: a library's burst of thumbnail
        reads read it once per card), read once per ``MARK_SECONDS`` for this viewer: a door
        change is seen within that, well inside the ``DECIDED_SECONDS`` a decision is kept.
        An unreadable mark (None) is never kept: read again next time, decided fail closed."""
        fn = getattr(self.backend, "_ask_door_mark", None)
        if not callable(fn):
            return ""
        key, now = str(viewer.key), time.monotonic()
        with self._lock:
            hit = self._marks.get(key)
        if hit is not None and now - hit[0] < MARK_SECONDS:
            return hit[1]
        mark = fn(viewer)
        if isinstance(mark, str) and mark:
            with self._lock:
                if len(self._marks) > 4096:
                    self._marks = {k: v for k, v in self._marks.items()
                                   if now - v[0] < MARK_SECONDS}
                self._marks[key] = (now, mark)
        return mark

    def _mark(self, viewer: Any) -> str:
        try:
            return str(self._read_mark(viewer) or "")
        except Exception as error:  # noqa: BLE001 - no mark: decided now, kept under ""
            LOG.info("shared: door mark unread (%s)", type(error).__name__)
            return ""

    @contextlib.contextmanager
    def one_reading(self, viewer: Any) -> Iterator[Callable[..., Optional[str]]]:
        """``withheld`` for many answers of one request, the viewer's door state read once
        (``backend_ask.door_mark_pinned``): the cache key and every re-check in the decision
        use that one reading, in whichever thread the decision runs."""
        fn = getattr(self.backend, "_ask_door_mark", None)
        if not callable(fn):        # no door mark on this backend: nothing to read again
            yield lambda owner_key, answer_id: self.withheld(viewer, owner_key, answer_id)
            return
        from .backend_ask import door_mark_pinned
        try:
            mark = self._read_mark(viewer)   # the backend's own answer, None included
        except Exception as error:  # noqa: BLE001 - unreadable: None, decided fail closed
            LOG.info("shared: door mark unread (%s)", type(error).__name__)
            mark = None

        def withheld(owner_key: str, answer_id: Optional[str]) -> Optional[str]:
            with door_mark_pinned(viewer, mark):
                return self.withheld(viewer, owner_key, answer_id)
        yield withheld

    def peek(self, viewer: Any) -> Callable[[str, Optional[str]], tuple[bool, Optional[str]]]:
        """``(decided, why)`` for an answer from what was decided for ``viewer`` within
        ``DECIDED_SECONDS`` under their door mark now; nothing is decided here (a listing
        that must answer at once says which it has not decided, and the item's own read
        decides it). No answer: decided, shown. With nothing decided for ``viewer`` lately,
        their door is not even read (nothing could be given)."""
        now = time.monotonic()
        me = str(viewer.key)
        with self._lock:
            any_kept = any(k[0] == me and now - v[0] < DECIDED_SECONDS
                           for k, v in self._kept.items())
        if not any_kept:
            return lambda owner_key, answer_id: (not answer_id, None)
        mark = self._mark(viewer)

        def one(owner_key: str, answer_id: Optional[str]) -> tuple[bool, Optional[str]]:
            if not answer_id:
                return True, None
            with self._lock:
                hit = self._kept.get((str(viewer.key), owner_key, answer_id, mark))
            if hit is not None and now - hit[0] < DECIDED_SECONDS:
                return True, hit[1]
            return False, None
        return one

    def withheld(self, viewer: Any, owner_key: str, answer_id: Optional[str]) -> Optional[str]:
        """Why what came from ``owner_key``'s answer ``answer_id`` is not shown to
        ``viewer`` now, one plain line; None: shown. No answer (an item people wrote
        themselves): nothing to decide."""
        if not answer_id:
            return None
        key = (str(viewer.key), owner_key, answer_id, self._mark(viewer))
        now = time.monotonic()
        with self._lock:
            hit = self._kept.get(key)
            if hit is not None and now - hit[0] < DECIDED_SECONDS:
                return hit[1]
        why = self._decide(viewer, owner_key, answer_id)
        with self._lock:
            if len(self._kept) > 4096:
                self._kept = {k: v for k, v in self._kept.items()
                              if now - v[0] < DECIDED_SECONDS}
            self._kept[key] = (now, why)
        return why

    def _decide(self, viewer: Any, owner_key: str, answer_id: str) -> Optional[str]:
        from . import ask_reopen
        try:
            answer = self.work.ask_detail(owner_key, answer_id)
        except Exception as error:  # noqa: BLE001 - undecidable: withheld, said so
            LOG.warning("shared: source answer unread: %s", type(error).__name__)
            return ask_reopen.UNDECIDED
        if not isinstance(answer, dict):
            return NOT_KEPT_SOURCE
        if str(viewer.key) == owner_key and not getattr(viewer.session, "view_as", False):
            return ask_reopen.withheld_own(self.backend, viewer, answer)
        held = ask_reopen.withheld_now(self.backend, viewer, answer,
                                       shared_owner_key=owner_key)
        return ask_reopen.reason(held) if held else None


__all__ = ["COMMENT_MAX", "TooBig", "check_update", "merge_available", "yjs_merge", "Decisions", "EDITABLE", "KINDS", "LINK_ACCESS", "RANK", "ROLES",
           "SharedItems", "TITLE_MAX", "figure_part", "new_id"]
