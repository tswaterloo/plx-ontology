"""Mail and Teams text read live from Microsoft 365 when a question needs it, and not saved
(security plan v4 part A, ``/data/scratch/security-1214/BUILD-PLAN.md``).

The switch ``PLX_COMMS_TEXT`` decides where the text Ask is shown comes from:

- ``stored`` (default, today): the text captured into Postgres (``ontology.text_chunks``,
  ``biz.emails.said``, ``biz.teams_messages.said``).
- ``live``: Microsoft Graph, by the item's id, at the moment it is read. Nothing read here is
  written anywhere (no table, file, cache or log holds the text; logs carry counts and status
  codes only).

Who reads it (``PLX_COMMS_TEXT_AS``):

- ``app`` (default until Vince grants the Entra delegated scopes and the Exchange read rights):
  the Workbench's application credential (``MICROSOFT_GRAPH_*``, the one GET-only client
  ``live_source_guard`` through ``graph_read.build_graph``), and only for an item the asking
  reader's own guarded views already return: the reader's door decides what may be read, this
  module fetches the text of exactly those items. Every result says so (``APP_NOTE``).
- ``person``: on-behalf-of reads as the asking person. Not configured yet: every read answers
  ``person_read_not_configured`` (fails closed; it never falls back to the app credential).

Same text check: a mail's text is Graph's text body (``outlook.body-content-type="text"``),
exactly what the capture hashed, so ``sha256`` of the live text equals the stored
``ontology.text_fields.text_digest`` (= the capture's ``body_sha256``) when the message is
unchanged; a Teams message's text is ``capture_teams.message_row``'s ``body_text`` (one
definition, the capture's own). ``matches`` compares them; a difference is reported, never
hidden.

Throughput: at most ``PER_MAILBOX`` (4, Exchange's per-app-per-mailbox concurrency limit,
measured 12-10: 0 throttled at 4, 107 429s at 16) requests in flight per mailbox or chat
across the whole process; every item asked for is read (no count, size or time cut); a 429 is
retried by ``BoundedBackoff`` honouring Retry-After, and an item still refused is
``throttled``, said per item.

Evidence label: ``injected-transport`` (unit tests); live-unverified until
live check ``comms_live.text`` has a verifier result."""
from __future__ import annotations

import concurrent.futures as cf
from dataclasses import dataclass
import hashlib
import json
import logging
import os
import threading
import time
from typing import Any, Callable, Mapping, Sequence

LOG = logging.getLogger("integrations.comms_live")

SWITCH = "PLX_COMMS_TEXT"
MODES = ("stored", "live")
READ_AS = "PLX_COMMS_TEXT_AS"
READERS = ("app", "person")
PER_MAILBOX = 4
WORKERS = 32
# The guard's own bound on one JSON response (``live_source_guard.MAX_RESPONSE_BYTES``, a
# safety bound of the transport, not a read limit): a message past it is ``failed``, said,
# never cut.
from .live_source_guard import MAX_RESPONSE_BYTES  # noqa: E402

APP_NOTE = ("read live from Microsoft 365 with the Workbench's application credential, only "
            "for items this reader's own views already show; reading as the person waits on "
            "the Entra delegated scopes and Exchange read rights")
PERSON_NOTE = "read live from Microsoft 365 as the asking person"

_MAIL_PREFER = {"Prefer": 'IdType="ImmutableId", outlook.body-content-type="text"'}
_MAIL_SELECT = "id,changeKey,body,bodyPreview"
_TEAMS_SELECT = None   # the whole chatMessage: ``message_row`` reads body and attachments

OK = "ok"
NOT_FOUND = "not_found"
THROTTLED = "throttled"
FAILED = "failed"
NOT_COMMS = "not_comms"
PERSON_NOT_CONFIGURED = "person_read_not_configured"
NOT_CONFIGURED = "not_configured"
STATUSES = (OK, NOT_FOUND, THROTTLED, FAILED, NOT_COMMS, PERSON_NOT_CONFIGURED, NOT_CONFIGURED)


class SwitchInvalid(ValueError):
    """``PLX_COMMS_TEXT`` or ``PLX_COMMS_TEXT_AS`` holds a value this module does not know."""


class NotConfigured(RuntimeError):
    """This host holds no usable Graph read credential (``MICROSOFT_GRAPH_*``)."""


def mode(environ: Mapping[str, str] | None = None) -> str:
    """``stored`` or ``live``; unset or blank: ``stored``. Anything else raises
    ``SwitchInvalid`` (the caller serves no text and says why: never a guessed mode)."""
    env = os.environ if environ is None else environ
    raw = str(env.get(SWITCH) or "").strip().lower() or "stored"
    if raw not in MODES:
        raise SwitchInvalid(f"{SWITCH} must be one of {', '.join(MODES)}")
    return raw


def reader_kind(environ: Mapping[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    raw = str(env.get(READ_AS) or "").strip().lower() or "app"
    if raw not in READERS:
        raise SwitchInvalid(f"{READ_AS} must be one of {', '.join(READERS)}")
    return raw


def note(environ: Mapping[str, str] | None = None) -> str:
    return PERSON_NOTE if reader_kind(environ) == "person" else APP_NOTE


@dataclass(frozen=True)
class Got:
    """One item's live read. ``text``: its whole text (status ``ok`` only); ``preview``: a
    mail's Graph ``bodyPreview`` (what ``biz.emails.said`` is made of); ``sha256``: of
    ``text``; ``ms``: wall time of its request(s); ``detail``: the failure's status code or
    error token (never a message, URL or id)."""
    handle: str
    status: str
    text: str | None = None
    preview: str | None = None
    sha256: str | None = None
    ms: float = 0.0
    detail: str | None = None

    def matches(self, stored_digest: Any) -> bool | None:
        """Whether the live text is the stored one (its sha256 is the stored digest); None
        when either is unknown."""
        if self.sha256 is None or not isinstance(stored_digest, str) or not stored_digest:
            return None
        return self.sha256 == stored_digest


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def target(handle: Any, reply_to: str | None = None) -> tuple[str, str, dict[str, str]] | None:
    """``(op, group, params)`` of the one Graph GET that reads ``handle``'s text, or None for a
    handle that is not a whole mail message or Teams message (an attachment, a page, any
    other scheme). ``group``: the mailbox or conversation whose concurrency it counts in."""
    from .live_source_guard import parse_handle
    if not isinstance(handle, str) or "#" in handle:
        return None
    try:
        if handle.startswith("graph-mail://"):
            (mailbox, message), _v, _x = parse_handle(handle, "graph-mail", 2)
            return "graph.message", f"mail:{mailbox.lower()}", {"user": mailbox.lower(),
                                                                 "message": message}
        if handle.startswith("teams-chat://"):
            (chat, message), _v, _x = parse_handle(handle, "teams-chat", 2)
            return "graph.chat_message", f"chat:{chat}", {"chat": chat, "message": message}
        if handle.startswith("teams-channel://"):
            (team, channel, message), _v, _x = parse_handle(handle, "teams-channel", 3)
            if reply_to and reply_to != message:
                return ("graph.channel_message_reply", f"channel:{channel}",
                        {"team": team, "channel": channel, "parent": reply_to,
                         "message": message})
            return ("graph.channel_message", f"channel:{channel}",
                    {"team": team, "channel": channel, "message": message})
    except ValueError:
        return None
    return None


def teams_text(op: str, params: Mapping[str, str], raw: Mapping[str, Any]) -> str:
    """A Teams message's text exactly as the capture makes it (``capture_teams.message_row``):
    the one definition, so its sha256 is the stored digest's when unchanged."""
    from .capture_teams import Conversation, message_row
    if op == "graph.chat_message":
        conversation = Conversation("chat", params["chat"])
    else:
        conversation = Conversation("channel", params["channel"], params["team"])
    return str(message_row(conversation, raw).get("body_text") or "")


class LiveText:
    """Reads items' text from Graph (``read``). ``api``: a callable giving this thread's
    ``SourceApi`` (default ``graph_read.build_graph`` with ``BoundedBackoff``, one per
    thread, each with its own token cache); tests inject one over a fake transport."""

    def __init__(self, api: Callable[[], Any] | None = None, *, environ: Mapping[str, str]
                 | None = None, per_mailbox: int = PER_MAILBOX, workers: int = WORKERS,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._environ = dict(os.environ if environ is None else environ)
        self._make = api if api is not None else self._default_api
        self._local = threading.local()
        self._per = per_mailbox
        self._groups: dict[str, threading.BoundedSemaphore] = {}
        self._groups_lock = threading.Lock()
        self._pool = cf.ThreadPoolExecutor(max_workers=workers,
                                           thread_name_prefix="comms-live")
        self._clock = clock

    def _default_api(self) -> Any:
        from .graph_read import build_graph
        from .live_source_guard import BoundedBackoff, ClientCredentials, SourceUnavailable
        try:
            credentials = ClientCredentials.from_env("MICROSOFT_GRAPH", self._environ)
        except SourceUnavailable:
            raise NotConfigured("no Graph read credential on this host") from None
        api, _transport = build_graph(self._environ, retry=BoundedBackoff(),
                                      credentials=credentials)
        return api

    def _api(self) -> Any:
        api = getattr(self._local, "api", None)
        if api is None:
            api = self._local.api = self._make()
        return api

    def _group(self, key: str) -> threading.BoundedSemaphore:
        with self._groups_lock:
            group = self._groups.get(key)
            if group is None:
                group = self._groups[key] = threading.BoundedSemaphore(self._per)
            return group

    def read(self, handles: Sequence[str], *, reply_to: Mapping[str, str] | None = None
             ) -> dict[str, Got]:
        """Every handle's live read (each distinct handle once). ``reply_to``: a channel
        reply's parent message id by handle (a reply is read under its parent)."""
        kind = reader_kind(self._environ)
        out: dict[str, Got] = {}
        jobs: dict[str, cf.Future] = {}
        for handle in dict.fromkeys(handles):
            plan = target(handle, (reply_to or {}).get(handle))
            if plan is None:
                out[handle] = Got(handle, NOT_COMMS)
            elif kind == "person":
                out[handle] = Got(handle, PERSON_NOT_CONFIGURED)
            else:
                jobs[handle] = self._pool.submit(self._one, handle, *plan)
        for handle, job in jobs.items():
            out[handle] = job.result()
        counts: dict[str, int] = {}
        for got in out.values():
            counts[got.status] = counts.get(got.status, 0) + 1
        if out:
            LOG.info(json.dumps({"comms_live_read": counts}))
        return out

    def _one(self, handle: str, op: str, group: str, params: Mapping[str, str]) -> Got:
        from . import live_source_grammar as grammar
        from .live_source_guard import SourceNotFound, failure_diagnostics
        started = self._clock()
        with self._group(group):
            try:
                api = self._api()
                if op == "graph.message":
                    raw = api.get_json(grammar.url(op, {"$select": _MAIL_SELECT}, **params),
                                       headers=_MAIL_PREFER, max_bytes=MAX_RESPONSE_BYTES)
                else:
                    raw = api.get_json(grammar.url(op, None, **params),
                                       max_bytes=MAX_RESPONSE_BYTES)
            except SourceNotFound:
                return Got(handle, NOT_FOUND, ms=(self._clock() - started) * 1000,
                           detail="404")
            except NotConfigured:
                LOG.warning(json.dumps({"comms_live_failed": NOT_CONFIGURED}))
                return Got(handle, NOT_CONFIGURED, ms=(self._clock() - started) * 1000)
            except Exception as exc:  # noqa: BLE001 - every failure is a typed status
                diag = failure_diagnostics(exc)
                status = THROTTLED if diag.get("http_status") == 429 else FAILED
                LOG.warning(json.dumps({"comms_live_failed": status,
                                        **{k: v for k, v in diag.items() if v is not None}}))
                return Got(handle, status, ms=(self._clock() - started) * 1000,
                           detail=str(diag.get("http_status") or diag.get("error_code")
                                      or diag.get("error_class")))
        ms = (self._clock() - started) * 1000
        if not isinstance(raw, Mapping) or str(raw.get("id") or "") != params["message"]:
            # another item than the one asked for is never shown as it
            LOG.warning(json.dumps({"comms_live_failed": FAILED, "detail": "other_identity"}))
            return Got(handle, FAILED, ms=ms, detail="other_identity")
        if op == "graph.message":
            body = raw.get("body") if isinstance(raw.get("body"), Mapping) else {}
            text = body.get("content") if isinstance(body.get("content"), str) else ""
            preview = raw.get("bodyPreview") if isinstance(raw.get("bodyPreview"), str) \
                else None
        else:
            text, preview = teams_text(op, params, raw), None
        return Got(handle, OK, text=text, preview=preview, sha256=_sha(text), ms=ms)

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)


_READER: LiveText | None = None
_READER_LOCK = threading.Lock()


def reader() -> LiveText:
    """The process's one live reader (its per-mailbox groups are shared by every Ask, so the
    process as a whole keeps Exchange's 4-per-mailbox limit)."""
    global _READER
    with _READER_LOCK:
        if _READER is None:
            _READER = LiveText()
        return _READER


def use(live: LiveText | None) -> LiveText | None:
    """Set the process's reader (tests, the comparison tool); returns the previous one."""
    global _READER
    with _READER_LOCK:
        previous, _READER = _READER, live
        return previous


__all__ = ["APP_NOTE", "Got", "LiveText", "MODES", "READERS", "READ_AS", "STATUSES", "SWITCH",
           "NotConfigured", "SwitchInvalid", "mode", "note", "reader", "reader_kind", "target", "teams_text",
           "use"]
