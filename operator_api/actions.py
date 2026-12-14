"""The app's card actions (``/api/actions/*``) over ``operating.card_actions``, shared by the
real and the mock backend. The card is always re-read as this reader's own suggestion
(never taken from the request), the sender is always the reader's own mailbox, and the
journal lives in the state directory (in memory without one)."""

from __future__ import annotations

from datetime import date
import os
import threading
from typing import Any, Mapping, Optional

from operating import card_actions as ca

from . import models as m
from .auth import Reader
from .errors import UserFacing
from .service_login import outside_world


class ActionsMixin:
    """Needs ``suggestions(reader)`` and ``state_dir``; ``actions_environ`` and
    ``action_sender`` may be set (tests: a fake Graph)."""

    actions_environ: Optional[Mapping[str, str]] = None
    action_sender: Any = None
    # (mailbox, message id) -> the message's sender and Reply-To; chat id -> its members.
    # Default: read through the GET-only Graph client; tests inject fakes.
    action_thread: Any = None
    action_chat_members: Any = None
    _action_graph: Any = None
    _action_desk: Any = None
    _action_desk_lock = threading.Lock()

    def _desk(self) -> ca.ActionDesk:
        with self._action_desk_lock:
            if self._action_desk is None:
                from integrations.graph_send import ActionSender
                sender = self.action_sender or ActionSender(self._actions_env())
                self._action_desk = ca.ActionDesk(
                    ca.Journal.for_state_dir(getattr(self, "state_dir", None)), sender)
            return self._action_desk

    def _actions_env(self) -> Mapping[str, str]:
        return os.environ if self.actions_environ is None else self.actions_environ

    def _today(self) -> date:
        today = getattr(self, "today", None)
        return today() if callable(today) else date.today()

    @staticmethod
    def _mailbox(reader: Reader) -> Optional[str]:
        """The reader's own address: the signed-in token's, else the session's own."""
        return reader.email or next((i for i in sorted(reader.session.identities)
                                     if "@" in i), None)

    def _action_context(self, reader: Reader) -> ca.Context:
        env = self._actions_env()
        return ca.Context(actor_name=reader.display_name, sender=self._mailbox(reader),
                          sender_oid=reader.session.subject_oid,
                          exclusion=ca.exclusion_for(env, getattr(self, "state_dir", None)),
                          today=self._today(), environ=env,
                          history_domains=self._history_domains(),
                          thread=self.action_thread or self._read_thread,
                          chat_members=self.action_chat_members or self._read_chat_members,
                          attachment=lambda upload_id: self._action_attachment(reader,
                                                                               upload_id))

    def _known_cache(self):
        cache = getattr(self, "_known_domains_cache", None)
        if cache is None:
            pg = getattr(self, "pg", None)
            if not callable(pg):
                return None
            from operating.known_domains import Cache
            from operating import card_actions as _ca
            env = self._actions_env()

            def internal():
                ctx = _ca.Context(actor_name="", sender=None, sender_oid=None,
                                  exclusion=_ca.exclusion_for(env, getattr(self, "state_dir", None)),
                                  today=self._today(), environ=env)
                return ctx.internal_domains
            cache = self._known_domains_cache = Cache(lambda: self.pg().connection(), internal)
        return cache

    def warm_known_domains(self) -> None:
        """Start the background read of the known-domain set (API start)."""
        cache = self._known_cache()
        if cache is not None:
            cache.refresh_async()

    def _history_domains(self):
        """The known-domain history reader (one expiring set), None without a database."""
        cache = self._known_cache()
        return cache.get if cache is not None else None

    def _action_attachment(self, reader: Reader, upload_id: str) -> Optional[dict[str, Any]]:
        """A file a card attaches: this reader's own kept upload and its bytes (None: not
        theirs, or the file is gone). Read again at preview and at confirm."""
        uploads = getattr(self, "_uploads", None)
        if not callable(uploads) or not isinstance(upload_id, str):
            return None
        desk = uploads()
        row = desk.get(reader.key, upload_id)
        data = desk.file(reader.key, row["file_id"]) if row else None
        return {**row, "data": data} if row and data is not None else None

    def _graph(self) -> Any:
        """The GET-only Graph client (``integrations.graph_read.build_graph``), or None
        without credentials (a reply or a Teams note then cannot be checked: refused)."""
        if self._action_graph is None:
            from integrations.graph_read import build_graph
            from integrations.live_source_guard import SourceUnavailable
            try:
                self._action_graph = build_graph(self._actions_env())[0]
            except (SourceUnavailable, ValueError):
                return None
        return self._action_graph

    def _read_thread(self, mailbox: str, message_id: str) -> Optional[dict[str, Any]]:
        from integrations import live_source_grammar as grammar
        from integrations.live_source_guard import NotVisible, SourceUnavailable
        api = self._graph()
        if api is None:
            return None
        try:
            raw = api.get_json(grammar.url("graph.message", {"$select": "from,replyTo,subject"},
                                           user=mailbox, message=message_id),
                               headers={"Prefer": 'IdType="ImmutableId"'})
        except (SourceUnavailable, NotVisible, ValueError):
            return None
        return thread_parties(raw)

    def _read_chat_members(self, chat_id: str) -> Optional[list[dict[str, Any]]]:
        from integrations import live_source_grammar as grammar
        from integrations.live_source_guard import NotVisible, SourceUnavailable
        api = self._graph()
        if api is None:
            return None
        try:
            items, completeness = api.get_pages(grammar.url("graph.chat_members", chat=chat_id),
                                                max_pages=5, max_items=250)
        except (SourceUnavailable, NotVisible, ValueError):
            return None
        if completeness.get("truncated"):
            return None
        return [{"id": m.get("userId"), "email": m.get("email")} for m in items]

    def _card(self, reader: Reader, card_id: str) -> dict[str, Any]:
        from operating import alert_playbooks as ap
        if card_id.startswith(ap.CARD_PREFIX):
            # an alert's playbook, rebuilt now as this reader's own (never from the request)
            built = self.alert_playbook_dict(reader, card_id[len(ap.CARD_PREFIX):])
            if built is None:
                raise UserFacing("not_found", "That alert is no longer on your list.", 404)
            return ap.card(built)
        if card_id.startswith("ask:"):
            # a draft one of this reader's own kept Asks wrote (never from the request)
            built = self.ask_draft_card(reader, card_id)  # type: ignore[attr-defined]
            if built is None:
                raise UserFacing("not_found", "That draft is not one of your Asks.", 404)
            return built
        if card_id.startswith("reply:"):
            built = self.reply_card_of(reader, card_id)
            if built is None:
                raise UserFacing("not_found", "That message is no longer on your list.", 404)
            return built
        if card_id.startswith("nudge:"):
            built = self.nudge_card_of(reader, card_id)
            if built is None:
                raise UserFacing("not_found", "That approval is no longer on your list.", 404)
            return built
        if card_id.startswith("autopilot:"):
            # an autopilot's prepared message, rebuilt now from the reader's own queue
            built = self.my_work_card_of(reader, card_id)  # type: ignore[attr-defined]
            if built is None:
                raise UserFacing("not_found", "That item is no longer on your list.", 404)
            return built
        if card_id.startswith("fill:"):
            # a filled form's reply, rebuilt now from this reader's own kept file
            built = self.fill_reply_card(reader, card_id)  # type: ignore[attr-defined]
            if built is None:
                raise UserFacing("not_found", "That filled form is not one of yours.", 404)
            return built
        if card_id.startswith("brief:"):
            # an emailed brief or answer with its chart, rebuilt for this reader only
            built = self.brief_email_card(reader, card_id)  # type: ignore[attr-defined]
            if built is None:
                raise UserFacing("not_found", "That email draft is not one of yours.", 404)
            return built
        if card_id.startswith("pack:"):
            # a record's document pack, rebuilt now as this reader's own (never the request's)
            built = self.record_pack_dict(reader, card_id[len("pack:"):])
            if built is None:
                raise UserFacing("not_found", "That record is not one you can open.", 404)
            return built["card"]
        if card_id.startswith("meeting:"):
            # a meeting action item's draft, rebuilt now from a follow-up this reader may see
            built = self.meeting_card(reader, card_id)
            if built is None:
                raise UserFacing("not_found", "That meeting is not one you attended.", 404)
            return built
        if card_id.startswith("dh:"):
            # a data-health finding, rebuilt now from this reader's own trimmed read: it can
            # be assigned (kept in the Workbench, nobody messaged), never sent or written
            built = self.finding_card(reader, card_id[3:])
            if built is None:
                raise UserFacing("not_found", "That finding is no longer on your list.", 404)
            return built
        found = self.suggestions(reader)
        card = ca.card_dict(found.items, card_id) if found.status == "read" else None
        if card is None:
            raise UserFacing("not_found", "That suggestion is no longer on your list.", 404)
        return card

    @staticmethod
    def _edits(request: m.ActionRequest) -> dict[str, Any]:
        return request.payload.model_dump(exclude_none=True) if request.payload else {}

    def action_preview(self, reader: Reader, request: m.ActionRequest) -> m.ActionPreview:
        card = self._card(reader, request.card_id)
        try:
            found = self._desk().preview(card, request.kind, self._edits(request),
                                         self._action_context(reader))
        except ca.ActionRefused as refused:
            raise UserFacing("action_refused", " ".join(refused.problems), refused.status)
        return m.ActionPreview(**{k: v for k, v in found.items() if k != "message_id"})

    @outside_world
    def action_confirm(self, reader: Reader, request: m.ActionConfirm) -> m.ActionResult:
        card = self._card(reader, request.card_id)
        try:
            result = self._desk().confirm(
                card, request.kind, self._edits(request), self._action_context(reader),
                confirmed=request.confirm, idempotency_key=request.idempotency_key,
                shown_hash=request.payload_hash,
                confirm_unknown_domains=request.confirm_unknown_domains,
                checked_sent_items=request.checked_sent_items)
        except ca.ActionRefused as refused:
            raise UserFacing("action_refused", " ".join(refused.problems), refused.status)
        return m.ActionResult(**result)

    def alert_playbook_dict(self, reader: Reader, alert_id: str) -> Optional[dict[str, Any]]:
        """The playbook of one alert this reader may see (None: not theirs to see)."""
        raise NotImplementedError

    def finding_card(self, reader: Reader, ref: str) -> Optional[dict[str, Any]]:
        """The card of one data-health finding (``<check>:<id>``) this reader may see."""
        raise NotImplementedError

    def alert_playbook(self, reader: Reader, alert_id: str) -> m.AlertPlaybook:
        from operating import alert_playbooks as ap
        built = self.alert_playbook_dict(reader, alert_id)
        if built is None:
            raise UserFacing("not_found", "That alert is no longer on your list.", 404)
        return playbook_model(built, ca.offers(ap.card(built)))

    def action_states(self, reader: Reader) -> m.ActionStates:
        states = self._desk().states(self._mailbox(reader), reader.display_name, self._today(),
                                     oid=reader.session.subject_oid)
        return m.ActionStates(cards={k: m.ActionResult(**v) for k, v in states.items()})

    def actions_log(self, reader: Reader, limit: int = 200) -> m.ActionsLog:
        rows = self._desk().log(self._mailbox(reader), reader.display_name, limit,
                                oid=reader.session.subject_oid)
        return m.ActionsLog(rows=[m.ActionLogRow(**r) for r in rows])


def thread_parties(raw: Any) -> Optional[dict[str, Any]]:
    """A Graph message's sender, Reply-To addresses and subject ({"from", "reply_to",
    "subject"}), or None when the answer is not a message (an unreadable party is ``None``:
    the reply is refused; an unreadable subject is ``None``: Graph words the reply's)."""
    if not isinstance(raw, Mapping):
        return None

    def address(value: Any) -> Optional[str]:
        found = (value or {}).get("emailAddress") if isinstance(value, Mapping) else None
        found = found.get("address") if isinstance(found, Mapping) else None
        return found.strip().lower() if isinstance(found, str) and "@" in found else None

    reply_to = raw.get("replyTo")
    parties = [address(v) for v in reply_to] if isinstance(reply_to, list) else None
    return {"from": address(raw.get("from")),
            "reply_to": None if parties is None or None in parties else parties,
            "subject": raw["subject"] if isinstance(raw.get("subject"), str) else None}


def playbook_model(built: Mapping[str, Any], offers: Any) -> m.AlertPlaybook:
    """A playbook (``operating.alert_playbooks.build``) as the API states it."""
    body = {k: v for k, v in built.items() if k != "schema"}
    body["facts"] = [{"fact": f["fact"], "value": f["value"], "citation": f["citation"]}
                     for f in built.get("facts") or ()]
    return m.AlertPlaybook(**body, offers=offers)

