"""Shared items over HTTP and one websocket (``operator_api.shared_items``; the document
editor and the spreadsheet grid plug in through ``app/src/lib/shared``).

Every route resolves the person (the session cookie), the item and their role on it (owner;
an access row naming them; the item's link access), and decides the people exclusion for the
owner and them now (an unloaded exclusion refuses every route: ``paused``). Anything from
data is decided for them (``shared_items.Decisions``): the item through its source answer,
each figure through its own. A role too weak for a route, or no role at all, is the same 404
as an item that does not exist: nobody learns an item is there by asking for it.

The sync socket (``/api/shared/items/{id}/sync``) relays Yjs updates and cursors between the
people in an item: its first frame says the role (or why the item is withheld); every update
is stored before it is relayed (``SharedItems.append``), so a socket that reconnects with
``since`` misses nothing. Another API process (the warm standby) serving the same item is
caught up from the store (``Room.follow``). Access is decided again on every grant,
revocation and deletion (the room closes a socket whose person lost it) and every
``RECHECK_SECONDS``.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import json
import re
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Iterator, Literal, Optional, Sequence

from fastapi import Body, Depends, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import ask_share_routes as asr
from . import feedback as fb
from . import shared_items as si
from . import view_as
from . import work_log as wl
from .auth import AuthRequired, Reader
from .errors import UserFacing

LOG = logging.getLogger("operator_api.shared")

NOT_FOUND = UserFacing("not_found", "That item is not shared with you, or no longer exists.", 404)
PAUSED = UserFacing("share_paused", "Sharing is paused while access rules cannot be verified.", 503)
RECHECK_SECONDS = 30.0
MERGE_BACKOFF, MERGE_BACKOFF_MAX = 60, 6 * 3600
FOLLOW_SECONDS = 1.0
MSG_UPDATE, MSG_AWARENESS = 1, 2
SYNC_PATH = "/api/shared/items/{item_id}/sync"
# A browser's websocket carries no Authorization header, and a person signed in with Microsoft
# is known by that header alone (``auth.EntraAuth``: a cookie is never a person's session), so
# the socket was refused (4401) for every real person (12-15 two-person walk). The app offers
# its bearer as a subprotocol (``plx.bearer.<token>``) beside ``SUBPROTOCOL``; the server
# reads it as that header and answers with ``SUBPROTOCOL`` alone (the token is never echoed or
# logged).
SUBPROTOCOL = "plx.v1"
BEARER_PROTOCOL = "plx.bearer."


def socket_headers(headers: Any) -> tuple[dict[str, str], bool]:
    """(the headers to authenticate the socket with, whether the app offered ``SUBPROTOCOL``):
    its own, with the offered bearer as the Authorization header when it sent none."""
    out = {k.lower(): v for k, v in headers.items()}
    offered = [p.strip() for p in out.get("sec-websocket-protocol", "").split(",") if p.strip()]
    bearer = next((p[len(BEARER_PROTOCOL):] for p in offered if p.startswith(BEARER_PROTOCOL)),
                  "")
    if bearer and "authorization" not in out:
        out["authorization"] = f"Bearer {bearer}"
    return out, SUBPROTOCOL in offered
WITHHELD_TITLE = "Withheld item"


# ------------------------------------------------------------------------------ models


class SharedAccess(BaseModel):
    key: str
    name: str
    email: Optional[str] = None
    role: str


class SharedItemOut(BaseModel):
    """An item as the person may see it. Withheld from them: its id, role, url, the title
    "Withheld item" and why, nothing else (no kind, owner, times or access list)."""
    id: str
    kind: Optional[str] = None
    title: str
    owner_name: Optional[str] = None
    role: str
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    link_access: Optional[str] = None
    url: str
    thread: Optional[str] = None           # the chat it was made in (its owner only)
    answer_id: Optional[str] = None        # the answer it was made from (its owner only)
    file_id: Optional[str] = None          # the file it shares (its owner only)
    withheld: Optional[str] = None         # why its content is not shown to you, one line
    file_name: Optional[str] = None
    file_url: Optional[str] = None
    page_url: Optional[str] = None
    access: list[SharedAccess] = []
    seq: int = 0
    # when the person last wrote to it (an item shared with them that they edited): the
    # library lists it under "Created or edited"; None: they only read it
    edited_at: Optional[str] = None


class SharedItemsOut(BaseModel):
    items: list[SharedItemOut]
    total: int


class SharedCreate(BaseModel):
    kind: Literal["doc", "sheet", "page", "file"]
    title: str = Field(min_length=1)
    answer_id: Optional[str] = None
    file_id: Optional[str] = None
    seed: Optional[str] = None             # base64 Yjs update (doc, sheet)


class SharedPatch(BaseModel):
    title: Optional[str] = None
    link_access: Optional[Literal["off", "view", "comment", "edit"]] = None


class MadePatch(BaseModel):
    """A made file in the person's own library: a name of theirs (``""``: the name it was
    made with again), or removed from / brought back to the library. The file and the chat
    that made it are not changed."""
    name: Optional[str] = None
    removed: Optional[bool] = None


class MadeMark(BaseModel):
    file_id: str
    name: str
    made_name: str
    removed: bool


class SharedGrant(BaseModel):
    person: str = Field(min_length=1)
    role: Literal["view", "comment", "edit"]


class SharedUpdateIn(BaseModel):
    update: str = Field(min_length=1)      # base64 Yjs update


class SharedSeq(BaseModel):
    seq: int


class SharedFigureIn(BaseModel):
    answer_id: str = Field(min_length=1)
    part: str = Field(min_length=1)


class SharedFigureRef(BaseModel):
    figure_id: str


class SharedFigureOut(BaseModel):
    status: Literal["shown", "withheld"]
    reason: Optional[str] = None
    figure: Optional[dict[str, Any]] = None


class SharedCommentIn(BaseModel):
    body: str = Field(min_length=1)
    anchor: Optional[str] = None
    parent_id: Optional[str] = None
    mentions: list[str] = []


class SharedCommentPatch(BaseModel):
    body: Optional[str] = None
    resolved: Optional[bool] = None


class SharedComment(BaseModel):
    id: str
    parent_id: Optional[str] = None
    anchor: Optional[str] = None
    author_name: str
    mine: bool
    body: str
    mentions: list[str]
    created_at: str
    edited_at: Optional[str] = None
    resolved_at: Optional[str] = None


class SharedComments(BaseModel):
    comments: list[SharedComment]
    not_shared: list[str] = []             # people mentioned who cannot open it: no notice


class SharedNotice(BaseModel):
    id: str
    item_id: str
    item_title: str
    comment_id: Optional[str] = None
    kind: str
    actor_name: str
    snippet: str
    created_at: str
    read: bool


class SharedNotices(BaseModel):
    notices: list[SharedNotice]
    unread: int


class SharedReadIn(BaseModel):
    ids: Optional[list[str]] = None


class SharedVersion(BaseModel):
    seq: int
    at: str
    authors: list[str]
    label: Optional[str] = None
    updates: int


class SharedVersions(BaseModel):
    versions: list[SharedVersion]
    next: Optional[int] = None             # ``before`` of the next page; None: the last


class MadeFile(BaseModel):
    """A file the person made in an Ask chat: their own, shared or not."""
    file_id: str
    # its name and chat: None while ``decided`` is false (nothing of a file is said before
    # its answer is decided for the person; the thumbnail read gives them once it is)
    name: Optional[str] = None
    kind: str                              # the file's extension (docx, xlsx, html, ...)
    size: Optional[int] = None
    at: Optional[str] = None               # when the answer that made it was given
    answer_id: Optional[str] = None
    conversation_id: Optional[str] = None
    chat_title: Optional[str] = None
    shared_item: Optional[str] = None      # its shared item's url, when shared
    withheld: Optional[str] = None         # a source it was made from is closed to them now
    # False: not decided in this listing (it answers at once); the file's own thumbnail
    # read decides it (``/thumb``: ``withheld`` or its picture), and until then the app
    # shows the card closed
    decided: bool = True
    artifact_url: Optional[str] = None     # an interactive page's own route (its frame)
    made_name: Optional[str] = None        # the name it was made with, when renamed here
    removed: bool = False                  # removed from the library (listed only when asked)


DECIDE_MAX = 40      # files decided in one request (the app asks in batches of this size)


class MadeDecided(BaseModel):
    """One made file decided for the person: its name, or why it is closed to them now."""
    file_id: str
    name: Optional[str] = None             # None while withheld: nothing of it is said
    withheld: Optional[str] = None


class MadeDecisions(BaseModel):
    """``items``: one per asked file that is one of the person's, held for them; a file
    asked for and not in ``items`` is not theirs to open (said so, never guessed)."""
    items: list[MadeDecided]


class GoneFile(BaseModel):
    """A file an answer of yours made that is not kept for you to open."""
    at: Optional[str] = None
    conversation_id: Optional[str] = None
    name: Optional[str] = None
    chat_title: Optional[str] = None
    elsewhere: bool = False          # kept under another account (every one listed is)


class MadeFiles(BaseModel):
    items: list[MadeFile]
    total: int
    removed: int = 0                       # files the person removed from their library
    # files an answer of theirs made that are not kept for them to open (never a broken
    # card): how many, and one plain line saying why; their chats are still in Ask
    not_kept: int = 0
    not_kept_reason: Optional[str] = None
    # each of those, to say which they were: when made and in which chat (its chat still opens);
    # its name only once its answer is decided for the reader, as a card's
    gone: list[GoneFile] = Field(default_factory=list)




# 12-15: "31 files ... were not kept" said neither what happened nor whether they could come
# back. One the store holds for another account is said so. One the store never held at all is
# no file of the library (its bytes in its own folder; since 12-15 a link is made only after the one store kept
# the bytes, ``file_build._keep``): it is logged, never listed or said
ELSEWHERE_REASON = ("{n} file{s} made in your chats {are} kept under another account, so {it} "
                    "cannot be opened here. The chat{s} that made {them} {are} still in Ask.")


def not_kept_reason(elsewhere: int) -> Optional[str]:
    """The library's line for the made files it holds under another account (None: none)."""
    if not elsewhere:
        return None
    one = elsewhere == 1
    return ELSEWHERE_REASON.format(n=elsewhere, s="" if one else "s", are="is" if one else "are",
                                   it="it" if one else "they", them="it" if one else "them")


class SharedVersionIn(BaseModel):
    label: str = Field(min_length=1)


# ------------------------------------------------------------------------------ helpers


def _iso(ts: float) -> str:
    return si._iso(ts)


def _guard(work: Any) -> Any:
    guard = work.guard()
    if guard is None or getattr(guard, "unavailable", "absent"):
        raise PAUSED
    return guard


def _ids(backend: Any, who: Reader) -> set[str]:
    keys, emails = asr.recipient_identities(backend, who)
    return {*keys, *emails, str(who.key)}


def role_of(store: si.SharedItems, item: dict[str, Any], who: Reader, ids: set[str]
            ) -> Optional[str]:
    """The person's role on the item: owner, the strongest access row naming them, or the
    item's link access for any signed-in colleague; None: no access."""
    if item["owner_key"] and (item["owner_key"] == who.key or item["owner_key"] in ids):
        return "owner"     # its maker: their session key or one of their verified ids
    best: Optional[str] = None
    for row in store.access(item["id"]):
        if row["person_key"] in ids or (row["email"] and row["email"] in ids):
            if best is None or si.RANK[row["role"]] > si.RANK[best]:
                best = row["role"]
    link = item.get("link_access") or "off"
    if link != "off" and (best is None or si.RANK[link] > si.RANK[best]):
        best = link
    return best


class Shared:
    """Resolution shared by the HTTP routes and the socket."""

    def __init__(self, backend: Any, work: Any, store: si.SharedItems) -> None:
        self.backend, self.work, self.store = backend, work, store
        self.decisions = si.Decisions(backend, work)
        self.pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="shared-decide")
        self.compactor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="shared-compact")
        self.merge: Optional[Callable[[Any], bytes]] = getattr(store, "merge", None)
        self.merge_off: Optional[str] = None
        # an item whose merge failed waits before the next try (``MERGE_BACKOFF``, doubling)
        self.failed: dict[str, dict[str, Any]] = {}
        self.queued: set[str] = set()
        self._merge_lock = threading.Lock()
        if self.merge is None:
            self.merge_off = si.merge_available()
            if self.merge_off is None:
                self.merge = si.yjs_merge
            else:   # said, and alarmed (merge-health.json): every update stays stored whole
                LOG.warning("shared items: updates are not merged (%s); each item keeps every "
                            "update until its size bound", self.merge_off)
        si.write_merge_health(store.directory, off=self.merge_off, failing={})

    def after_append(self, item_id: str) -> None:
        """Merge an item's stored updates in the background once enough have gathered; one
        at a time per item, and after a failure only once its wait is over."""
        if self.merge is None:
            return
        with self._merge_lock:
            fail = self.failed.get(item_id)
            if item_id in self.queued or (fail and time.time() < fail["next_at"]):
                return
            if not self.store.compact_due(item_id):
                return
            self.queued.add(item_id)

        def run() -> None:
            try:
                self.store.compact(item_id, self.merge)
            except Exception as error:  # noqa: BLE001 - logged, alarmed, retried later
                with self._merge_lock:
                    n = int(self.failed.get(item_id, {}).get("count", 0)) + 1
                    wait = min(MERGE_BACKOFF * 2 ** (n - 1), MERGE_BACKOFF_MAX)
                    self.failed[item_id] = {"count": n, "error": type(error).__name__,
                                            "next_at": time.time() + wait}
                LOG.warning("shared items: merging %s failed (%s), try %d; next in %ds; its "
                            "updates stay stored", item_id, type(error).__name__, n, wait)
            else:
                with self._merge_lock:
                    self.failed.pop(item_id, None)
            finally:
                with self._merge_lock:
                    self.queued.discard(item_id)
                    failing = {k: {"count": v["count"], "error": v["error"]}
                               for k, v in self.failed.items()}
                si.write_merge_health(self.store.directory, off=self.merge_off, failing=failing)
        self.compactor.submit(run)

    def open(self, who: Reader, item_id: str, need: str = "view"
             ) -> tuple[dict[str, Any], str]:
        """(item, role) when ``who`` holds at least ``need`` on it and neither they nor its
        owner is excluded now; else the uniform 404 (``PAUSED``: the exclusion is unread)."""
        guard = _guard(self.work)
        item = self.store.get(item_id)
        if item is None or self.work._owner_key_excluded(guard, item["owner_key"]) \
                or wl._actor_excluded(guard, who):
            raise NOT_FOUND
        role = role_of(self.store, item, who, _ids(self.backend, who))
        if role is None or si.RANK[role] < si.RANK[need]:
            raise NOT_FOUND
        return item, role

    def withheld(self, who: Reader, item: dict[str, Any]) -> Optional[str]:
        return self.decisions.withheld(who, item["owner_key"], item.get("answer_id"))

    def out(self, who: Reader, item: dict[str, Any], role: str, *,
            withheld: Optional[str], full: bool = False) -> SharedItemOut:
        url = f"/shared/{item['id']}"
        shown = withheld is None
        if not shown and role != "owner":
            return SharedItemOut(id=item["id"], title=WITHHELD_TITLE, role=role, url=url,
                                 withheld=withheld)
        out = SharedItemOut(
            id=item["id"], kind=item["kind"],
            title=item["title"] if shown or role == "owner" else WITHHELD_TITLE,
            owner_name=item["owner_name"], role=role, created_at=_iso(item["created_at"]),
            updated_at=_iso(item["updated_at"]), link_access=item.get("link_access") or "off",
            url=url, thread=item.get("thread") if role == "owner" else None, withheld=withheld,
            answer_id=item.get("answer_id") if role == "owner" else None,
            file_id=item.get("file_id") if role == "owner" else None,
            file_name=item.get("file_name") if shown else None)
        if shown and item["kind"] in ("page", "file"):
            out.file_url = f"/api/shared/items/{item['id']}/file"
            if item["kind"] == "page":
                out.page_url = f"/api/shared/items/{item['id']}/artifact.html"
        if full:
            out.access = [SharedAccess(key=a["person_key"], name=a["name"] or a["email"] or "",
                                       email=a["email"] if role == "owner" else None,
                                       role=a["role"]) for a in self.store.access(item["id"])]
        # its latest version, also in a listing: the library draws a shared document's top
        # from it (``versions/{seq}``); 0 when its content is withheld
        out.seq = self.store.last_seq(item["id"]) if shown else 0
        return out

    def listing(self, who: Reader, pairs: list[tuple[dict[str, Any], str]]
                ) -> list[SharedItemOut]:
        """Every item of ``pairs`` as the person may see it: each one decided (in parallel,
        none skipped)."""
        def one(pair: tuple[dict[str, Any], str]) -> SharedItemOut:
            item, role = pair
            # the owner's own list names their own items; opening one decides it
            why = None if role == "owner" else self.withheld(who, item)
            return self.out(who, item, role, withheld=why, full=role == "owner")
        return list(self.pool.map(one, pairs))

    def can_open(self, item: dict[str, Any], person: tuple[str, str, str, str]) -> bool:
        """Whether a colleague (``_resolve_colleague``'s tuple) holds a role on the item."""
        col_key, email, _name, oid = person
        theirs = {col_key, email, oid, view_as.key_of(oid) if oid else "",
                  view_as.key_of(email) if email else ""} - {""}
        if theirs & set(item["owner_ids"]):
            return True
        if (item.get("link_access") or "off") != "off":
            return True
        return any(a["person_key"] in theirs or (a["email"] and a["email"] in theirs)
                   for a in self.store.access(item["id"]))


# ------------------------------------------------------------------------------ rooms


def _uvarint(buf: bytes, at: int) -> tuple[int, int]:
    out = shift = 0
    while True:
        if at >= len(buf) or shift > 56:
            raise ValueError("varint")
        b = buf[at]
        at += 1
        out |= (b & 0x7F) << shift
        if b < 0x80:
            return out, at
        shift += 7


def _put_uvarint(n: int) -> bytes:
    out = bytearray()
    while n >= 0x80:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


_COLOR = re.compile(r"#[0-9a-fA-F]{6}")


def stamp_awareness(payload: bytes, peer: "Peer") -> Optional[bytes]:
    """A person's awareness update (y-protocols: count, then client id, clock and JSON state
    each) as the others may see it: only the Yjs client this socket speaks for (the first it
    named), its ``user`` name set by the server from the session (never taken from the
    client), a colour only when it is one. None: nothing of theirs to relay (or unreadable)."""
    try:
        count, at = _uvarint(payload, 0)
        out: list[bytes] = []
        for _ in range(count):
            client, at = _uvarint(payload, at)
            clock, at = _uvarint(payload, at)
            size, at = _uvarint(payload, at)
            raw = payload[at:at + size]
            if len(raw) != size:
                return None
            at += size
            if peer.client is None:
                peer.client = client
            if client != peer.client:
                continue
            state = json.loads(raw.decode("utf-8"))
            if state is not None:
                if not isinstance(state, dict):
                    return None
                user = state.get("user") if isinstance(state.get("user"), dict) else {}
                color = user.get("color") if isinstance(user.get("color"), str) else ""
                state["user"] = {"name": peer.name,
                                 "color": color if _COLOR.fullmatch(color) else "#6b7280"}
            text = json.dumps(state, separators=(",", ":")).encode("utf-8")
            out.append(_put_uvarint(client) + _put_uvarint(clock) + _put_uvarint(len(text))
                       + text)
        return _put_uvarint(len(out)) + b"".join(out) if out else None
    except (ValueError, UnicodeDecodeError):
        return None


class Peer:
    def __init__(self, ws: WebSocket, who: Reader, role: str, name: str) -> None:
        self.ws, self.who, self.role, self.name = ws, who, role, name
        self.lock = asyncio.Lock()
        self.client: Optional[int] = None
        # updates relayed while its history is still being sent, sent after it in order
        self.buffer: Optional[list[bytes]] = []

    async def send_bytes(self, data: bytes) -> None:
        async with self.lock:
            await self.ws.send_bytes(data)

    async def send_json(self, data: dict[str, Any]) -> None:
        async with self.lock:
            await self.ws.send_json(data)


def update_frame(seq: int, data: bytes) -> bytes:
    return bytes([MSG_UPDATE]) + struct.pack(">Q", seq) + data


class Room:
    """The people in one item on this process. ``sent``: the last seq relayed to them; a seq
    stored by another process is relayed by ``follow``, which also watches the item's access
    epoch (moved by any process) and decides every socket again when it moves."""

    def __init__(self, item_id: str, store: si.SharedItems, rooms: "Rooms") -> None:
        self.item_id, self.store, self.rooms = item_id, store, rooms
        self.peers: set[Peer] = set()
        self.lock = asyncio.Lock()
        self.sent = store.last_seq(item_id)
        self.epoch = store.access_epoch(item_id)
        self.task: Optional[asyncio.Task] = None

    async def drop(self, peer: Peer, code: int = 4403) -> None:
        self.peers.discard(peer)
        try:
            await peer.ws.close(code=code)
        except Exception:  # noqa: BLE001 - already gone
            pass

    async def relay(self, seq: int, data: bytes) -> None:
        frame = update_frame(seq, data)
        for peer in list(self.peers):
            if peer.buffer is not None:
                peer.buffer.append(frame)
                continue
            try:
                await peer.send_bytes(frame)
            except Exception:  # noqa: BLE001 - a gone socket is closed and left
                await self.drop(peer, 1011)

    async def catch_up(self) -> None:
        async with self.lock:
            # the store's history from ``sent``: the merged head first when a compaction
            # passed it (another process stored and merged meanwhile), then each update
            fresh = await run_in_threadpool(lambda: list(self.store.history(self.item_id,
                                                                            self.sent)))
            for seq, data in fresh:
                await self.relay(seq, data)
                self.sent = max(self.sent, seq)

    async def follow(self) -> None:
        """Relay what another process stored; decide every socket again when the access
        epoch moves, and every ``RECHECK_SECONDS`` (the people exclusion, the sources);
        end when the room is empty."""
        ticks = 0
        while self.peers:
            await asyncio.sleep(FOLLOW_SECONDS)
            try:
                await self.catch_up()
                epoch = await run_in_threadpool(self.store.access_epoch, self.item_id)
                ticks += 1
                if epoch != self.epoch or ticks * FOLLOW_SECONDS >= RECHECK_SECONDS:
                    self.epoch, ticks = epoch, 0
                    await self.rooms.recheck(self.item_id)
            except Exception as error:  # noqa: BLE001 - fail closed: everyone is let go
                LOG.warning("shared room follow failed, sockets closed: %s",
                            type(error).__name__)
                for peer in list(self.peers):
                    await self.drop(peer, 1011)
        self.rooms.rooms.pop(self.item_id, None)


class Rooms:
    def __init__(self, shared: Shared) -> None:
        self.shared = shared
        self.rooms: dict[str, Room] = {}

    def room(self, item_id: str) -> Room:
        got = self.rooms.get(item_id)
        if got is None:
            got = self.rooms[item_id] = Room(item_id, self.shared.store, self)
        return got

    async def recheck(self, item_id: str) -> None:
        """Decide every socket in the item again: one that lost access, whose item is now
        withheld from them, or whose decision fails for any reason is closed (fail closed);
        a changed role is told."""
        room = self.rooms.get(item_id)
        if room is None:
            return
        for peer in list(room.peers):
            why: Optional[str] = None
            try:
                item, role = await run_in_threadpool(self.shared.open, peer.who, item_id)
                why = await run_in_threadpool(self.shared.withheld, peer.who, item)
            except UserFacing:
                role = None
            except Exception as error:  # noqa: BLE001 - undecidable: closed, logged
                LOG.warning("shared recheck failed, socket closed: %s", type(error).__name__)
                role = None
            if role is None or why is not None:
                if why is not None:
                    try:
                        await peer.send_json({"t": "withheld", "reason": why})
                    except Exception:  # noqa: BLE001 - already gone
                        pass
                await room.drop(peer)
            elif role != peer.role:
                peer.role = role
                try:
                    await peer.send_json({"t": "role", "role": role})
                except Exception:  # noqa: BLE001 - gone
                    await room.drop(peer, 1011)

    def changed(self, item_id: str, loop: Optional[asyncio.AbstractEventLoop]) -> None:
        """Called from a route's thread after an access change: decide the room on this
        process now (other processes see the access epoch move within ``FOLLOW_SECONDS``)."""
        if loop is None or loop.is_closed() or item_id not in self.rooms:
            return
        loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self.recheck(item_id)))


# ------------------------------------------------------------------------------ routes


def _decode_seed(seed: Optional[str]) -> Optional[bytes]:
    if not seed:
        return None
    try:
        return base64.b64decode(seed, validate=True)
    except (binascii.Error, ValueError):
        raise UserFacing("invalid_request", "The item's first content could not be read.", 422)


def _title(text: str, guard: Any) -> str:
    if len(text) > si.TITLE_MAX:
        raise UserFacing("too_long", f"A title holds at most {si.TITLE_MAX} characters.", 422)
    got = fb.clean(text, guard, si.TITLE_MAX)
    if not got:
        raise UserFacing("invalid_request", "An item needs a title.", 422)
    return got


def _made_file(answer: dict[str, Any], file_id: str) -> bool:
    """Whether the kept answer lists the file among the documents it made."""
    tail = f"/api/instruct/files/{file_id}"
    return any(isinstance(d, dict) and str(d.get("download_url") or "") == tail
               for d in answer.get("documents") or ())


def install(app: Any, backend: Any, work: Any, auth: Any, reader: Callable[..., Reader], *,
            allowed_origins: frozenset[str] = frozenset(),
            origin_allowed: Optional[Callable[..., bool]] = None,
            session_gate: Optional[Callable[..., Any]] = None,
            artifact_views: Any = None) -> Shared:
    """Register the shared-item routes on ``app``; returns the resolver (tests).
    ``artifact_views``: a shared page's frame opens with a one-time view
    (``operator_api.artifact_views``), as a made page's does (``app.create_app`` passes it)."""
    store = getattr(backend, "shared_items", None) or si.SharedItems.for_backend(backend)
    shared = Shared(backend, work, store)
    rooms = Rooms(shared)
    app.state.shared_items = shared
    loop_box: list[Optional[asyncio.AbstractEventLoop]] = [None]

    def _json(model: BaseModel, status: int = 200) -> JSONResponse:
        return JSONResponse(model.model_dump(mode="json"), status_code=status,
                            headers={"Cache-Control": "no-store"})

    # -- items --

    @app.post("/api/shared/items", response_model=SharedItemOut, tags=["shared"])
    def shared_create(body: SharedCreate, who: Reader = Depends(reader)) -> JSONResponse:
        """Make a shared item of something Ask made for you (you own it; nobody else sees it
        until you share it)."""
        guard = _guard(work)
        if wl._actor_excluded(guard, who):
            raise NOT_FOUND
        title = _title(body.title, guard)
        answer: Optional[dict[str, Any]] = None
        if body.answer_id:
            answer = work.ask_detail(who.key, body.answer_id)
            if not isinstance(answer, dict):
                raise UserFacing("not_found", "That answer is not one of yours.", 404)
        if body.kind in ("page", "file"):
            if answer is None or not body.file_id or not _made_file(answer, body.file_id):
                raise UserFacing("not_found", "That file was not made by one of your answers.",
                                 404)
            data, fkind, fname = backend.instruct_file(who, body.file_id)
            from . import file_build
            if body.kind == "page" and fkind not in file_build.PAGES:
                raise UserFacing("not_artifact", "That file is not an interactive page.", 422)
        else:
            data = fkind = fname = None
        seed = _decode_seed(body.seed) if body.kind in si.EDITABLE else None
        if seed is not None:
            try:
                si.check_update(seed, 0)
            except si.TooBig as big:
                raise UserFacing("too_big", big.message, 413)
            except ValueError:
                seed = None     # an empty first state changes nothing
        conv = (answer or {}).get("conversation_id")
        item = store.create(
            kind=body.kind, title=title, owner_key=who.key,
            owner_name=fb.clean(who.display_name, guard, 120) or "Colleague",
            owner_ids=_ids(backend, who), answer_id=body.answer_id,
            thread=f"ask:{conv}" if isinstance(conv, str) and conv else None,
            file_id=body.file_id if data is not None else None, file_name=fname,
            file_kind=fkind, file_bytes=data, seed=seed)
        return _json(shared.out(who, item, "owner", withheld=None, full=True), 201)

    @app.get("/api/shared/items", response_model=SharedItemsOut, tags=["shared"])
    def shared_list(scope: Literal["mine", "shared"] = Query("mine"),
                    thread: Optional[str] = Query(None),
                    who: Reader = Depends(reader)) -> JSONResponse:
        """The gallery: what you made (``mine``; ``thread``: made in that chat of yours), or
        what is shared with you (``shared``), newest first, every one."""
        guard = _guard(work)
        if wl._actor_excluded(guard, who):
            return _json(SharedItemsOut(items=[], total=0))
        if scope == "mine":
            pairs = [(i, "owner") for i in store.owned(who.key)
                     if thread is None or i.get("thread") == thread]
        else:
            pairs = [(i, a["role"]) for i, a in store.shared_with(_ids(backend, who))
                     if i["owner_key"] != who.key
                     and not work._owner_key_excluded(guard, i["owner_key"])]
        items = shared.listing(who, pairs)
        if scope == "shared":
            edited = store.edited_by(who.key, [i.id for i in items if i.withheld is None])
            for i in items:
                if i.id in edited:
                    i.edited_at = _iso(edited[i.id])
        return _json(SharedItemsOut(items=items, total=len(items)))

    def _reader_keys(who: Reader) -> tuple[str, ...]:
        """The keys the person's own made files are kept under (the upload desk's rule)."""
        keys = getattr(backend, "_upload_reader_keys", None)
        return tuple(keys(who)) if callable(keys) else (str(who.key),)

    def _made_rows(who: Reader, words: Sequence[str]) -> list[dict[str, Any]]:
        rows = work.asks_matching(who.key, list(words))
        if rows is None:
            raise PAUSED
        return rows

    def _made_reduce(row: dict[str, Any]) -> Optional[dict[str, Any]]:
        """One answer reduced to what the library uses (its made files, never its record)."""
        try:
            detail = json.loads(row["detail"] or "null")
        except ValueError:
            LOG.warning("shared made: an answer's record is unreadable (seq %s)", row["seq"])
            return None
        if not isinstance(detail, dict):
            return None
        files = []
        for d in detail.get("documents") or ():
            url = str(d.get("download_url") or "") if isinstance(d, dict) else ""
            if url.startswith("/api/instruct/files/"):
                files.append({"fid": url.rsplit("/", 1)[-1], "name": str(d.get("name") or ""),
                              "kind": str(d.get("kind") or ""),
                              "size": d.get("size") if isinstance(d.get("size"), int) else None})
        if not files:
            return None
        return {"seq": row["seq"], "at": row["at"], "title": row["title"],
                "answer_id": detail.get("answer_id"),
                "conversation_id": detail.get("conversation_id"), "files": files}

    def _made_index(who: Reader) -> list[dict[str, Any]]:
        """Every answer of theirs that made files, newest first, reduced (``_made_reduce``)
        and kept per person while unchanged (``WorkLog.asks_reduced``); the people exclusion
        decided on every call."""
        got = work.asks_reduced(who.key, "made-files", ["/api/instruct/files/"], _made_reduce)
        if got is None:
            raise PAUSED
        return got

    def _documents(rows: list[dict[str, Any]], seq_label: str
                   ) -> Iterator[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]]:
        """(row, the answer's detail, one document it lists) for every made document."""
        for row in rows:
            try:
                detail = json.loads(row["detail"] or "null")
            except ValueError:
                LOG.warning("%s: an answer's record is unreadable (seq %s)", seq_label,
                            row["seq"])
                continue
            if not isinstance(detail, dict):
                continue
            for d in detail.get("documents") or ():
                if isinstance(d, dict):
                    yield row, detail, d

    @app.get("/api/shared/made", response_model=MadeFiles, tags=["shared"])
    def shared_made(removed_too: bool = Query(False, alias="removed"),
                    who: Reader = Depends(reader)) -> JSONResponse:
        """Every file you made in any Ask chat that is kept for you to open, newest first,
        shared or not: each from the answer that made it (your own kept answers only), its
        shared item when you shared it, under your own name for it when you renamed it here;
        the ones you removed from your library are counted in ``removed`` and listed only
        with ``?removed=true`` (each ``removed: true``, to be put back).
        Every one: nothing cut. A file the store does not open for you (``instruct_file``'s
        own rule) is never a card: it is counted in ``not_kept`` with the reason.

        Whether a source it was made from is closed to you now (withheld only on a proven
        loss, as your own reopened answer is) is decided per answer and takes seconds, so
        this listing does not wait for it: an answer decided for you in the last minute is
        given (``withheld``), any other is ``decided: false`` and the file's own thumbnail
        read decides it before anything of it is shown."""
        guard = _guard(work)
        if wl._actor_excluded(guard, who):
            return _json(MadeFiles(items=[], total=0))
        clock = [time.perf_counter()]
        spent: dict[str, float] = {}

        def lap(name: str) -> None:     # each part's time, said as Server-Timing (live checks)
            now = time.perf_counter()
            spent[name] = round((now - clock[0]) * 1000, 1)
            clock[0] = now
        answers = _made_index(who)
        lap("answers")
        shared_of = {(i.get("answer_id"), i.get("file_id")): i["id"] for i in store.owned(who.key)
                     if i.get("file_id")}
        from . import file_build
        docs: list[tuple[dict[str, Any], dict[str, Any], str]] = []
        seen: set[str] = set()
        for ans in answers:
            for d in ans["files"]:
                if d["fid"] and d["fid"] not in seen:
                    seen.add(d["fid"])
                    docs.append((ans, d, d["fid"]))
        # the reader's own item of each file (one read): its title is the library's name for
        # it, and its mark says whether they removed it from their library
        lap("files")
        marks = store.library(_reader_keys(who), [fid for *_x, fid in docs])
        lap("library")
        found: list[tuple[MadeFile, str]] = []
        removed = 0
        for ans, d, fid in docs:
            aid = ans.get("answer_id")
            mark = marks.get(fid) or {}
            gone_here = mark.get("removed_at") is not None
            if gone_here:
                removed += 1
                if not removed_too:
                    continue
            item = shared_of.get((aid, fid))
            kind = d["kind"]
            made_name = d["name"] or fid
            title = str(mark.get("title") or made_name)
            found.append((MadeFile(
                file_id=fid, name=title, kind=kind, size=d["size"],
                at=ans["at"], answer_id=aid, conversation_id=ans.get("conversation_id"),
                chat_title=ans["title"], shared_item=f"/shared/{item}" if item else None,
                artifact_url=(f"/api/instruct/files/{fid}/artifact.html"
                              if kind.lower() in file_build.PAGES else None),
                made_name=made_name if title != made_name else None, removed=gone_here),
                str(aid or "")))

        held = backend.instruct_files_held(who, [m.file_id for m, _ in found])
        missing = [m.file_id for m, _ in found if m.file_id not in held]
        stored = backend.instruct_files_stored(missing) if missing else set()
        lost = sum(1 for f in missing if f not in stored)
        gone = len(missing) - lost      # kept, under another account
        gone_rows = [(m, aid) for m, aid in found
                     if m.file_id not in held and m.file_id in stored and not m.removed]
        found = [(m, aid) for m, aid in found if m.file_id in held]
        if missing:
            # a file link is only made after its bytes are stored (12-15), so a file with no
            # stored bytes now was lost after it was saved: loud, never only an info line
            (LOG.warning if lost else LOG.info)(
                "shared made: %d made file(s) not opened for their reader (%d with no stored "
                "bytes: not listed; %d kept under another account)", len(missing), lost, gone)
        lap("built")
        peek = shared.decisions.peek(who)
        items = []
        for made, aid in found:
            made.decided, made.withheld = peek(who.key, aid or None)
            if not made.decided:
                # nothing of it is said before its answer is decided for them
                made.name = made.chat_title = made.made_name = None
            items.append(made)
        gone_list = []
        for made, aid in gone_rows:
            decided, withheld = peek(who.key, aid or None)
            said = decided and not withheld
            gone_list.append(GoneFile(at=made.at, conversation_id=made.conversation_id,
                                      name=made.name if said else None,
                                      chat_title=made.chat_title if said else None,
                                      elsewhere=True))
        lap("decided")
        out = _json(MadeFiles(
            items=items, total=len(items), removed=removed, not_kept=gone,
            not_kept_reason=not_kept_reason(gone), gone=gone_list))
        out.headers["Server-Timing"] = ", ".join(f"{k};dur={v}" for k, v in spent.items())
        return out

    @app.patch("/api/shared/made/{file_id}", response_model=MadeMark, tags=["shared"])
    def shared_made_mark(file_id: str, body: MadePatch, who: Reader = Depends(reader)
                         ) -> JSONResponse:
        """Rename one of your made files in your library, or remove it from (or bring it
        back to) your library. Only a file made by one of your own kept answers and kept for
        you; the file and its chat are not changed."""
        guard = _guard(work)
        if wl._actor_excluded(guard, who):
            raise UserFacing("not_found", "That file is not one of yours.", 404)
        if body.name is None and body.removed is None:
            raise UserFacing("invalid_request", "Say a name, or whether it is removed.", 422)
        made_name = None
        for _row, _detail, d in _documents(
                _made_rows(who, [f"/api/instruct/files/{file_id}"]), "shared made mark"):
            if str(d.get("download_url") or "") == f"/api/instruct/files/{file_id}":
                made_name = str(d.get("name") or file_id)
                break
        if made_name is None or file_id not in backend.instruct_files_held(who, [file_id]):
            raise UserFacing("not_found", "That file is not one of yours.", 404)
        name = None
        if body.name is not None:
            if len(body.name) > si.TITLE_MAX:
                raise UserFacing("too_long",
                                 f"A name holds at most {si.TITLE_MAX} characters.", 422)
            name = fb.clean(body.name, guard, si.TITLE_MAX) if body.name.strip() else ""
            if body.name.strip() and not name:
                raise UserFacing("invalid_request", "That name could not be kept.", 422)
        try:
            mark = store.mark_made(_reader_keys(who), file_id, made_name=made_name, name=name,
                                   removed=body.removed)
        except LookupError:
            raise UserFacing("not_found", "That file is not one of yours.", 404) from None
        return _json(MadeMark(file_id=file_id, name=mark.get("title") or made_name,
                              made_name=made_name, removed=mark.get("removed_at") is not None))

    def _thumb(name: str, kind: str, data: bytes, label: Optional[str] = None) -> Response:
        """``label``: the file's name in the person's library, said once its answer is decided
        for them (``X-Thumb-Name``, or ``name`` while no picture is ready)."""
        from urllib.parse import quote as _q
        from . import thumbs
        state, png, why = thumbs.thumb(name, kind, data)
        if state == "ready" and png is not None:
            # the file's own colour and title (``thumbs.look``), for the card around it
            seen = thumbs.look(data)
            extra = {"X-Thumb-Tone": seen["tone"]} if seen.get("tone") else {}
            if seen.get("title"):
                extra["X-Thumb-Title"] = _q(seen["title"], safe="")
            if label:
                extra["X-Thumb-Name"] = _q(label, safe="")
            return Response(png, media_type="image/png", headers={
                "Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff",
                **extra})
        # not ready: the app shows its placeholder and asks again while ``pending``
        return JSONResponse({"status": state, "reason": why,
                             **({"name": label} if label else {})}, status_code=202 if
                            state == "pending" else 200, headers={"Cache-Control": "no-store"})

    def _file_withheld(who: Reader, withheld: Callable[..., Optional[str]],
                       index: list[dict[str, Any]], file_id: str,
                       first: Optional[str] = None) -> Optional[str]:
        """Why a made file is closed to them now, None when open: every answer of theirs
        that made these bytes is decided (a file's id is its content's digest, so two answers
        can name one file) and one withheld answer hides it. ``first``: the answer the
        caller named, decided first (never instead of the others)."""
        answers = [str(a["answer_id"]) for a in index if a.get("answer_id")
                   and any(d["fid"] == file_id for d in a["files"])]
        if first and first in answers:
            answers.remove(first)
            answers.insert(0, first)
        for aid in dict.fromkeys(answers):
            why = withheld(who.key, aid)
            if why:
                return why
        return None

    @app.get("/api/shared/made/decided", response_model=MadeDecisions, tags=["shared"])
    def shared_made_decided(file: list[str] = Query(default=[]),
                            who: Reader = Depends(reader)) -> JSONResponse:
        """The decision of many made files at once, with no picture: for each file asked
        that is one of yours, its name (your own name for it when you renamed it here) or
        ``withheld`` when a source it was made from is closed to you now, the same decision
        as the file's ``/thumb`` read. The door state is read once for the whole request,
        where a thumbnail read per file read it again each time it aged out (seconds each:
        the sidebar's names took 25 s). A file you do not hold is left out."""
        guard = _guard(work)
        asked = list(dict.fromkeys(f for f in file if f))
        if len(asked) > DECIDE_MAX:     # refused whole: never cut to the first ones unsaid
            raise UserFacing("too_many", f"Ask for at most {DECIDE_MAX} files at a time.", 422)
        if wl._actor_excluded(guard, who):
            return _json(MadeDecisions(items=[]))
        held = backend.instruct_files_held(who, asked) if asked else set()
        index = _made_index(who)
        called = {d["fid"]: d["name"] for a in index for d in a["files"] if d["fid"] in held}
        marks = store.library(_reader_keys(who), [f for f in asked if f in held])
        out: list[MadeDecided] = []
        with shared.decisions.one_reading(who) as withheld:
            for fid in asked:
                if fid not in held:
                    continue
                why = _file_withheld(who, withheld, index, fid)
                out.append(MadeDecided(
                    file_id=fid, withheld=why,
                    name=None if why else str((marks.get(fid) or {}).get("title")
                                              or called.get(fid) or fid)))
        return _json(MadeDecisions(items=out))

    @app.get("/api/shared/made/{file_id}/thumb", tags=["shared"])
    def shared_made_thumb(file_id: str, answer: Optional[str] = Query(None),
                          who: Reader = Depends(reader)) -> Response:
        """A file you made, as a thumbnail: its first screen or first page (``thumbs``),
        through the file's own door (yours only). 202 while it is drawn. Every answer of
        yours that made it is decided for you first (the library's decision for a card it
        listed undecided): ``{"status": "withheld"}`` when one is withheld, no picture.
        ``answer``: the answer the library named it under, decided first; every other answer
        that made the same bytes is decided too, and any other value is ignored."""
        data, kind, name = backend.instruct_file(who, file_id)
        # every answer of theirs that made these bytes (a file's id is its content's digest:
        # two answers that made the same bytes name the same file) is decided: one withheld
        # answer hides it, whichever answer the library named (``answer`` is only decided
        # first, never instead of the others)
        # the listing's own scan of their answers (kept between calls while nothing changed),
        # only the records naming this file parsed
        with shared.decisions.one_reading(who) as withheld:
            why = _file_withheld(who, withheld, _made_index(who), file_id, answer)
        if why:
            return JSONResponse({"status": "withheld", "reason": why},
                                headers={"Cache-Control": "no-store"})
        mark = store.library(_reader_keys(who), [file_id]).get(file_id) or {}
        return _thumb(name or file_id, kind, data, label=str(mark.get("title") or name or file_id))

    @app.get("/api/shared/items/{item_id}/thumb", tags=["shared"])
    def shared_item_thumb(item_id: str, who: Reader = Depends(reader)) -> Response:
        """A shared page or file as a thumbnail, when its source is open to you."""
        item, _role = _content(who, item_id)
        data = store.file_bytes(item_id) if item["kind"] in ("page", "file") else None
        if data is None:
            return JSONResponse({"status": "none", "reason": None},
                                headers={"Cache-Control": "no-store"})
        return _thumb(item.get("file_name") or item_id, item.get("file_kind") or "", data)

    @app.get("/api/shared/items/{item_id}", response_model=SharedItemOut, tags=["shared"])
    def shared_get(item_id: str, who: Reader = Depends(reader)) -> JSONResponse:
        """One item as you may see it: your role, who has it, why its content is withheld."""
        item, role = shared.open(who, item_id)
        return _json(shared.out(who, item, role, withheld=shared.withheld(who, item), full=True))

    @app.patch("/api/shared/items/{item_id}", response_model=SharedItemOut, tags=["shared"])
    def shared_patch(item_id: str, body: SharedPatch, who: Reader = Depends(reader)
                     ) -> JSONResponse:
        """Rename it, or set what anyone with the link may do (its owner)."""
        item, role = shared.open(who, item_id, "owner")
        guard = _guard(work)
        store.update_item(item_id, title=_title(body.title, guard) if body.title else None,
                          link_access=body.link_access)
        rooms.changed(item_id, loop_box[0])
        item = store.get(item_id) or item
        return _json(shared.out(who, item, role, withheld=shared.withheld(who, item), full=True))

    @app.delete("/api/shared/items/{item_id}", status_code=204, tags=["shared"])
    def shared_delete(item_id: str, who: Reader = Depends(reader)) -> Response:
        """Delete it for everyone (its owner)."""
        shared.open(who, item_id, "owner")
        store.delete(item_id)
        rooms.changed(item_id, loop_box[0])
        return Response(status_code=204)

    @app.post("/api/shared/items/{item_id}/access", response_model=SharedItemOut,
              tags=["shared"])
    def shared_grant(item_id: str, body: SharedGrant, who: Reader = Depends(reader)
                     ) -> JSONResponse:
        """Share it with a colleague as viewer, commenter or editor (its owner). They see
        what came from data only as their own access allows."""
        item, role = shared.open(who, item_id, "owner")
        guard = _guard(work)
        person = asr._resolve_colleague(backend, who, body.person, guard)
        if person is None:
            raise UserFacing("share_no_colleague", asr._NO_COLLEAGUE, 404)
        col_key, email, name, oid = person
        store.grant(item_id, person_key=col_key, email=email, name=name, oid=oid,
                    role=body.role, granted_by=who.key)
        store.notify(recipient_key=col_key, recipient_email=email, item_id=item_id,
                     comment_id=None, kind="shared", actor_name=item["owner_name"],
                     snippet=f"shared it with you to {body.role}")
        rooms.changed(item_id, loop_box[0])
        return _json(shared.out(who, store.get(item_id) or item, role, withheld=None, full=True))

    @app.delete("/api/shared/items/{item_id}/access/{person_key}", response_model=SharedItemOut,
                tags=["shared"])
    def shared_revoke(item_id: str, person_key: str, who: Reader = Depends(reader)
                      ) -> JSONResponse:
        """Stop sharing it with a colleague (its owner); their open copy closes now."""
        item, role = shared.open(who, item_id, "owner")
        if not store.revoke(item_id, person_key.strip().lower()):
            raise NOT_FOUND
        rooms.changed(item_id, loop_box[0])
        return _json(shared.out(who, item, role, withheld=None, full=True))

    def _content(who: Reader, item_id: str, need: str = "view") -> tuple[dict[str, Any], str]:
        item, role = shared.open(who, item_id, need)
        why = shared.withheld(who, item)
        if why is not None:
            raise UserFacing("withheld", why, 403)
        return item, role

    @app.get("/api/shared/items/{item_id}/file", tags=["shared"])
    def shared_file(item_id: str, who: Reader = Depends(reader)) -> Response:
        """The file as it was shared (a page or a file item), when its source is open to you."""
        from urllib.parse import quote
        from operating.instruct_files import content_type
        item, _role = _content(who, item_id)
        data = store.file_bytes(item_id) if item["kind"] in ("page", "file") else None
        if data is None:
            raise NOT_FOUND
        name = item.get("file_name") or f"{item_id}.{item.get('file_kind') or 'bin'}"
        return Response(data, media_type=content_type(item.get("file_kind")),
                        headers={"Cache-Control": "no-store",
                                 "Content-Disposition": "attachment; filename*=UTF-8''"
                                 + quote(name, safe="")})

    def _page(who: Reader, item_id: str) -> str:
        item, _role = _content(who, item_id)
        data = store.file_bytes(item_id) if item["kind"] == "page" else None
        if data is None:
            raise NOT_FOUND
        return data.decode("utf-8", "replace")

    @app.get("/api/shared/items/{item_id}/artifact-view", tags=["shared"])
    def shared_artifact_view(item_id: str, who: Reader = Depends(reader)) -> JSONResponse:
        """A one-time view of a shared interactive page, for the frame the app shows it in
        (a frame carries no sign-in header): the page's URL with the view, good once and for
        a minute."""
        if artifact_views is None:
            raise UserFacing("not_served", "Shared pages aren't framed on this server.", 503)
        from .file_build import NO_PREFETCH
        page = _page(who, item_id)
        return JSONResponse({"url": artifact_views.url("shared", item_id, page)},
                            headers={"Cache-Control": "no-store", **NO_PREFETCH})

    @app.get("/api/shared/items/{item_id}/artifact.html", response_class=HTMLResponse,
             tags=["shared"])
    def shared_artifact(request: Request, item_id: str,
                        view: Optional[str] = Query(None, max_length=64)) -> Response:
        """A shared interactive page, under the Ask's own page policy for it
        (``file_build.artifact_csp``: its scripts run, only the pinned library versions it
        names load, nothing else is fetched, no parent). ``view``: a one-time view from
        ``artifact-view``; without one, the request's sign-in."""
        from . import file_build
        from .artifact_views import GONE_CSP, GONE_PAGE
        if view is None:
            page: Optional[str] = _page(reader(request), item_id)
        else:
            page = artifact_views.redeem(view, "shared", item_id) \
                if artifact_views is not None else None
        if page is None:
            return HTMLResponse(GONE_PAGE, status_code=410, headers={
                "Cache-Control": "no-store", "Content-Security-Policy": GONE_CSP,
                **file_build.NO_PREFETCH,
                "X-Frame-Options": "SAMEORIGIN", "X-Content-Type-Options": "nosniff"})
        return HTMLResponse(page, headers={
            "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": file_build.artifact_csp(page), **file_build.NO_PREFETCH,
            "X-Frame-Options": "SAMEORIGIN", "X-Content-Type-Options": "nosniff"})

    @app.post("/api/shared/items/{item_id}/updates", response_model=SharedSeq, tags=["shared"])
    def shared_update(item_id: str, body: SharedUpdateIn, who: Reader = Depends(reader)
                      ) -> JSONResponse:
        """Add one Yjs update without the socket (an editor): stored, then relayed to everyone
        in the item as any other. Past the bound for one change, or the item's: refused, said
        why; one that changes nothing is not stored."""
        item, _role = _content(who, item_id, "edit")
        if item["kind"] not in si.EDITABLE:
            raise NOT_FOUND
        if len(body.update) > (si.UPDATE_MAX_BYTES * 4) // 3 + 4:
            raise UserFacing("too_big", f"One change can be at most "
                             f"{si._mb(si.UPDATE_MAX_BYTES)}.", 413)
        data = _decode_seed(body.update) or b""
        try:
            seq = store.append(item_id, who.key, fb.clean(who.display_name, _guard(work), 120)
                               or "Colleague", data)
        except si.TooBig as big:
            raise UserFacing("too_big", big.message, 413)
        except ValueError:
            return _json(SharedSeq(seq=store.last_seq(item_id)))
        shared.after_append(item_id)
        return _json(SharedSeq(seq=seq), 201)

    # -- figures --

    @app.post("/api/shared/items/{item_id}/figures", response_model=SharedFigureRef,
              tags=["shared"])
    def shared_figure_add(item_id: str, body: SharedFigureIn, who: Reader = Depends(reader)
                          ) -> JSONResponse:
        """Put a figure of one of your answers in the item (an editor): kept here, each
        person sees it as their own access allows."""
        _content(who, item_id, "edit")
        answer = work.ask_detail(who.key, body.answer_id)
        if not isinstance(answer, dict):
            raise UserFacing("not_found", "That answer is not one of yours.", 404)
        payload = si.figure_part(answer, body.part)
        if payload is None:
            raise UserFacing(si.UNKNOWN_PART, "That answer has no such figure.", 422)
        why = shared.decisions.withheld(who, who.key, body.answer_id)
        if why is not None:
            raise UserFacing("withheld", why, 403)
        fid = store.add_figure(item_id, answer_id=body.answer_id, answer_owner=who.key,
                               part=body.part, payload=payload, added_by=who.key)
        return _json(SharedFigureRef(figure_id=fid), 201)

    @app.get("/api/shared/items/{item_id}/figures/{figure_id}", response_model=SharedFigureOut,
             tags=["shared"])
    def shared_figure(item_id: str, figure_id: str, who: Reader = Depends(reader)
                      ) -> JSONResponse:
        """One figure decided for you now: shown, or withheld with the reason."""
        _content(who, item_id)
        fig = store.figure(item_id, figure_id)
        if fig is None:
            raise NOT_FOUND
        why = shared.decisions.withheld(who, fig["answer_owner"], fig["answer_id"])
        if why is not None:
            return _json(SharedFigureOut(status="withheld", reason=why))
        return _json(SharedFigureOut(status="shown", figure=fig["payload"]))

    # -- comments --

    def _comments(who: Reader, item_id: str, not_shared: list[str] = []) -> JSONResponse:
        return _json(SharedComments(comments=[
            SharedComment(id=c["id"], parent_id=c["parent_id"], anchor=c["anchor"],
                          author_name=c["author_name"], mine=c["author_key"] == who.key,
                          body=c["body"], mentions=c["mentions"], created_at=c["created_at"],
                          edited_at=c["edited_at"], resolved_at=c["resolved_at"])
            for c in store.comments(item_id)], not_shared=not_shared))

    @app.get("/api/shared/items/{item_id}/comments", response_model=SharedComments,
             tags=["shared"])
    def shared_comments(item_id: str, who: Reader = Depends(reader)) -> JSONResponse:
        """Every comment on the item, oldest first."""
        _content(who, item_id)
        return _comments(who, item_id)

    @app.post("/api/shared/items/{item_id}/comments", response_model=SharedComments,
              tags=["shared"])
    def shared_comment_add(item_id: str, body: SharedCommentIn, who: Reader = Depends(reader)
                           ) -> JSONResponse:
        """Comment (a commenter or editor); each colleague @-mentioned who can open the item
        gets a notice in the app; one who cannot is listed in ``not_shared`` (no notice)."""
        item, _role = _content(who, item_id, "comment")
        guard = _guard(work)
        if len(body.body) > si.COMMENT_MAX:
            raise UserFacing("too_long",
                             f"A comment holds at most {si.COMMENT_MAX:,} characters.", 422)
        text = fb.clean(body.body, guard, si.COMMENT_MAX)
        if not text:
            raise UserFacing("invalid_request", "A comment needs some words.", 422)
        if body.parent_id is not None:
            parent = store.comment(body.parent_id)
            if parent is None or parent["item_id"] != item_id:
                raise NOT_FOUND
        people = []
        not_shared: list[str] = []
        for key in dict.fromkeys(m.strip().lower() for m in body.mentions if m.strip()):
            person = asr._resolve_colleague(backend, who, key, guard)
            if person is None:
                not_shared.append(key)
            elif shared.can_open(item, person):
                people.append(person)
            else:
                not_shared.append(person[2])
        name = fb.clean(who.display_name, guard, 120) or "Colleague"
        made = store.add_comment(item_id, parent_id=body.parent_id, anchor=body.anchor,
                                 author_key=who.key, author_name=name, body=text,
                                 mentions=[p[0] for p in people])
        for col_key, email, _n, _oid in people:
            store.notify(recipient_key=col_key, recipient_email=email, item_id=item_id,
                         comment_id=made["id"], kind="mention", actor_name=name,
                         snippet=text[:200])
        return _comments(who, item_id, not_shared)

    @app.patch("/api/shared/items/{item_id}/comments/{comment_id}",
               response_model=SharedComments, tags=["shared"])
    def shared_comment_edit(item_id: str, comment_id: str, body: SharedCommentPatch,
                            who: Reader = Depends(reader)) -> JSONResponse:
        """Edit your comment, or resolve or reopen a thread (a commenter or editor)."""
        _content(who, item_id, "comment")
        got = store.comment(comment_id)
        if got is None or got["item_id"] != item_id or got["deleted_at"] is not None:
            raise NOT_FOUND
        text = None
        if body.body is not None:
            if got["author_key"] != who.key:
                raise NOT_FOUND
            if len(body.body) > si.COMMENT_MAX:
                raise UserFacing("too_long",
                                 f"A comment holds at most {si.COMMENT_MAX:,} characters.", 422)
            text = fb.clean(body.body, _guard(work), si.COMMENT_MAX)
            if not text:
                raise UserFacing("invalid_request", "A comment needs some words.", 422)
        store.edit_comment(comment_id, body=text, resolved=body.resolved)
        return _comments(who, item_id)

    @app.delete("/api/shared/items/{item_id}/comments/{comment_id}",
                response_model=SharedComments, tags=["shared"])
    def shared_comment_delete(item_id: str, comment_id: str, who: Reader = Depends(reader)
                              ) -> JSONResponse:
        """Delete your own comment (or any, as the item's owner)."""
        _item, role = _content(who, item_id, "comment")
        got = store.comment(comment_id)
        if got is None or got["item_id"] != item_id or \
                (got["author_key"] != who.key and role != "owner"):
            raise NOT_FOUND
        store.edit_comment(comment_id, deleted=True)
        return _comments(who, item_id)

    # -- notices --

    @app.get("/api/shared/notifications", response_model=SharedNotices, tags=["shared"])
    def shared_notices(who: Reader = Depends(reader)) -> JSONResponse:
        """Your notices (shared with you, @-mentioned), newest first; one on an item you can
        no longer open is left out."""
        guard = _guard(work)
        if wl._actor_excluded(guard, who):
            return _json(SharedNotices(notices=[], unread=0))
        ids = _ids(backend, who)
        out: list[SharedNotice] = []
        titles: dict[str, Optional[str]] = {}
        for n in store.notices(ids):
            if n["item_id"] not in titles:
                try:
                    item, _role = shared.open(who, n["item_id"])
                    why = shared.withheld(who, item)
                    titles[n["item_id"]] = item["title"] if why is None else WITHHELD_TITLE
                except UserFacing:
                    titles[n["item_id"]] = None
            title = titles[n["item_id"]]
            if title is None:
                continue
            out.append(SharedNotice(id=n["id"], item_id=n["item_id"], item_title=title,
                                    comment_id=n["comment_id"], kind=n["kind"],
                                    actor_name=n["actor_name"],
                                    snippet=n["snippet"] if title != WITHHELD_TITLE else "",
                                    created_at=_iso(n["created_at"]),
                                    read=n["read_at"] is not None))
        return _json(SharedNotices(notices=out, unread=sum(1 for n in out if not n.read)))

    @app.post("/api/shared/notifications/read", response_model=SharedNotices, tags=["shared"])
    def shared_notices_read(body: SharedReadIn = Body(default_factory=SharedReadIn),
                            who: Reader = Depends(reader)) -> JSONResponse:
        """Mark your notices read (``ids``; none named: all)."""
        store.mark_read(_ids(backend, who), body.ids)
        return shared_notices(who)

    # -- versions --

    @app.get("/api/shared/items/{item_id}/versions", response_model=SharedVersions,
             tags=["shared"])
    def shared_versions(item_id: str, before: Optional[int] = Query(None, ge=1),
                        limit: int = Query(100, ge=1, le=500),
                        who: Reader = Depends(reader)) -> JSONResponse:
        """Versions newest first, a page at a time (``next``: ask with ``before`` for the
        next; every version is on some page): each editing session and each named one.
        Anyone who may view the item may read every version of it."""
        _content(who, item_id)
        page, nxt = store.versions(item_id, before, limit)
        return _json(SharedVersions(versions=[SharedVersion(**v) for v in page], next=nxt))

    @app.post("/api/shared/items/{item_id}/versions", response_model=SharedVersions,
              tags=["shared"])
    def shared_version_name(item_id: str, body: SharedVersionIn, who: Reader = Depends(reader)
                            ) -> JSONResponse:
        """Name the item as it is now (an editor)."""
        _content(who, item_id, "edit")
        guard = _guard(work)
        label = _title(body.label, guard)
        store.name_version(item_id, label, who.key,
                           fb.clean(who.display_name, guard, 120) or "Colleague")
        return shared_versions(item_id, None, 100, who)

    @app.get("/api/shared/items/{item_id}/versions/{seq}", tags=["shared"])
    def shared_version_state(item_id: str, seq: int, who: Reader = Depends(reader)
                             ) -> Response:
        """The item at version ``seq``: its updates, each a 4-byte length and its bytes,
        streamed a page at a time."""
        _content(who, item_id)
        got = store.version_state(item_id, seq) if seq >= 0 else None
        if got is None:
            raise NOT_FOUND
        return StreamingResponse((struct.pack(">I", len(d)) + d for d in got),
                                 media_type="application/octet-stream",
                                 headers={"Cache-Control": "no-store"})

    # -- the sync socket --

    @app.websocket("/api/shared/items/{item_id}/sync")
    async def shared_sync(ws: WebSocket, item_id: str, since: int = 0) -> None:
        loop_box[0] = asyncio.get_running_loop()
        origin = ws.headers.get("origin")
        allowed = origin_allowed or (lambda *_a: True)
        if origin is None or not allowed(origin, ws.headers, allowed_origins):
            await ws.close(code=4403)
            return
        heads, offered = socket_headers(ws.headers)
        try:
            who = auth.authenticate(heads, ws.cookies)
            if session_gate is not None:   # the same gate every request passes (``reader``)
                session_gate(auth, who, method="GET", path=ws.url.path, route_path=SYNC_PATH,
                             has_view_as_header=ws.headers.get(view_as.HEADER) is not None)
        except AuthRequired:
            await ws.close(code=4401)
            return
        # a person's own session only: never viewing as someone, a service or the canary
        if ws.headers.get(view_as.HEADER) is not None or \
                getattr(who.session, "view_as", False) or \
                getattr(who.session, "warm_ahead", False) or \
                getattr(who.session, "service", None) is not None or \
                getattr(who.session, "canary", False):
            await ws.close(code=4403)
            return
        try:
            item, role = await run_in_threadpool(shared.open, who, item_id)
            why = await run_in_threadpool(shared.withheld, who, item)
        except UserFacing as refused:
            await ws.close(code=4404 if refused.status == 404 else 4503)
            return
        # sealed co-editing content (``made_store``) opens for this socket's person: the
        # history it is sent, and what its room relays (the room's task copies this context)
        from operating.record_door import context as door
        door.read_for_task(door.door_identity(who.session))
        await ws.accept(subprotocol=SUBPROTOCOL if offered else None)
        if why is not None:
            await ws.send_json({"t": "withheld", "reason": why})
            await ws.close(code=4403)
            return
        if item["kind"] not in si.EDITABLE:
            await ws.send_json({"t": "refused", "reason": "not_editable"})
            await ws.close(code=4400)
            return
        name = fb.clean(who.display_name, _guard(work), 120) or "Colleague"
        room = rooms.room(item_id)
        peer = Peer(ws, who, role, name)
        async with room.lock:      # joined first, buffered: nothing relayed now is missed
            room.peers.add(peer)
            upto = room.sent = max(room.sent, await run_in_threadpool(store.last_seq, item_id))
        await peer.send_json({"t": "hello", "role": role, "seq": upto,
                              "max_update": si.UPDATE_MAX_BYTES})
        # the history goes out a page at a time, outside the room's lock (others go on)
        history = store.history(item_id, max(0, since))
        while True:
            page = await run_in_threadpool(lambda: [x for _, x in zip(range(si.READ_PAGE),
                                                                       history)])
            for seq, data in page:     # past ``upto`` too: applying twice changes nothing
                await peer.send_bytes(update_frame(seq, data))
            if len(page) < si.READ_PAGE:
                break
        async with room.lock:
            held, peer.buffer = peer.buffer or [], None
            for frame in held:
                await peer.send_bytes(frame)
        await peer.send_json({"t": "synced", "seq": room.sent})
        if room.task is None or room.task.done():
            room.task = asyncio.ensure_future(room.follow())
        try:
            while True:
                msg = await ws.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                data = msg.get("bytes")
                if not data:
                    continue
                if peer not in room.peers:      # access lost (``recheck``)
                    break
                kind, payload = data[0], data[1:]
                if kind == MSG_UPDATE:
                    if si.RANK[peer.role] < si.RANK["edit"]:
                        await peer.send_json({"t": "refused", "reason": "read_only"})
                        continue
                    if not payload or payload == si.EMPTY_UPDATE:
                        continue                # changes nothing: never stored
                    async with room.lock:
                        try:
                            seq = await run_in_threadpool(store.append, item_id, who.key, name,
                                                          payload)
                        except si.TooBig as big:
                            await peer.send_json({"t": "too_big", "message": big.message})
                            continue
                        # anything another process stored first goes out before it
                        for s_, d in await run_in_threadpool(
                                lambda: [x for x in store.history(item_id, room.sent)
                                         if x[0] < seq]):
                            await room.relay(s_, d)
                        await room.relay(seq, payload)
                        room.sent = seq
                    shared.after_append(item_id)
                elif kind == MSG_AWARENESS:
                    stamped = stamp_awareness(payload, peer)
                    if stamped is None:
                        continue
                    frame = bytes([MSG_AWARENESS]) + stamped
                    for other in list(room.peers):
                        if other is not peer and other.buffer is None:
                            try:
                                await other.send_bytes(frame)
                            except Exception:  # noqa: BLE001 - gone: closed and left
                                await room.drop(other, 1011)
        except WebSocketDisconnect:
            pass
        finally:
            room.peers.discard(peer)

    return shared


__all__ = ["Shared", "install", "role_of"]
