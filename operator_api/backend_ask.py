"""The workspace backend's Ask helpers: clarifying, memory, general knowledge, ready answers."""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import json
import logging
import queue
import re
import secrets
import threading
import time
from concurrent.futures import Future, TimeoutError as FutureTimeout
from typing import get_args, Any, Callable, Iterable, Iterator, Mapping, Optional, Sequence
from urllib.parse import quote

from operating import currency_display
from operating import general_answer

from . import errors, models as m
from .ask_drafts import draft_models
from .auth import Reader
from .serving import (
    _Watched, ASK_TIMEOUT_SECONDS, FIRST_PARTIAL, HOST_READ_SCHEMES, INTENT_RULES,
    MAX_ANSWERS_KEPT, MAX_SOURCES_PER_FACT, object_url, open_url, plain, READ_TIMEOUT_SECONDS,
    record_words, submit, system_of
)
from .answers import (
    ACCESS_CAVEAT, aged_to_today, at_risk_gaps, AT_RISK_KINDS, attention_items, claim_refusal,
    hidden_message, late_rule_behind, named_late_pos, understanding_event,
    visible_understanding, without_tests
)

from .backend_common import KEPT_LATE_PAGE, MEMORY_DECIDE_SECONDS
from .backend_run import _keep_found


# One request's door mark (``door_mark_pinned``): the reader's door state read once and used
# for every kept answer the request decides, instead of read again per answer (a listing of
# 39 made files read it 39 times over, 4.9 s live on 12-14).
_PINNED_MARK: "contextvars.ContextVar[Optional[tuple[Any, Optional[str]]]]" = \
    contextvars.ContextVar("plx_pinned_door_mark", default=None)


@contextlib.contextmanager
def door_mark_pinned(reader: Any, mark: Optional[str]) -> Iterator[None]:
    """Within this block (this thread or task), ``_ask_door_mark`` of this same reader
    session answers ``mark`` (read by the caller once for the request, None included:
    unreadable stays unreadable, fail closed). Another reader is read as before."""
    token = _PINNED_MARK.set((getattr(reader, "session", None), mark))
    try:
        yield
    finally:
        _PINNED_MARK.reset(token)



def _understood(question: str, *, choice: Optional[str] = None,
                asked: str = "") -> str:
    """The question the answer path works with: the person's words, then what they
    meant (their pick or their own answer to ``asked``)."""
    question = question.strip()
    if choice:
        meant = f"Asked \"{asked}\", they answered: {choice}" if asked else \
            f"They mean: {choice}"
        return f"{question}\n({meant})"
    return question


class AskMixin:
    """Ask helpers: clarifying, memory, general knowledge and the ready answers."""

    # ---- sources ------------------------------------------------------------------------

    @staticmethod
    def _source(view: Any, handle: str, *, fields: Mapping[str, str] | None = None,
                quote_text: str | None = None, label: str | None = None,
                openable: bool | None = None) -> m.Source:
        if openable is None:
            openable = view.access.decide([handle]).get(handle) is None \
                and view._can_open(handle)
        # the field the fact cites opens first on the source page (``&field=``)
        cited = next(iter(fields), None) if fields else None
        return m.Source(system=system_of(handle), handle=handle,
                        label=label or record_words(handle), quote=quote_text,
                        fields=dict(fields) if fields else None,
                        open_url=(open_url(handle) + (f"&field={quote(str(cited)[:80], safe='')}"
                                                      if cited else ""))
                        if openable else None)

    def _claim_sources(self, view: Any, claim: Mapping[str, Any]) -> list[m.Source]:
        """A gate-kept claim's sources with what the gate checked of each."""
        per: dict[str, dict[str, Any]] = {}
        for value in claim.get("value_claims") or ():
            if not isinstance(value, Mapping) or not isinstance(value.get("citation"), str):
                continue
            entry = per.setdefault(value["citation"], {"fields": {}, "quote": None})
            field = str(value.get("field") or "value").split(".")[-1].replace("_", " ")
            shown = plain(value.get("value"))
            if shown is not None:
                unit = value.get("unit") or value.get("currency")
                if not unit and currency_display.is_unstated(value):
                    shown = shown if currency_display.NOT_STATED in shown \
                        else currency_display.amount_words(shown)
                entry["fields"][field] = f"{shown} {unit}" if unit and str(unit) not in shown \
                    else shown
            if isinstance(value.get("quote"), str):
                entry["quote"] = value["quote"][:600]
        out = []
        for handle in list(dict.fromkeys(claim.get("citations") or ()))[:MAX_SOURCES_PER_FACT]:
            entry = per.get(handle, {})
            out.append(self._source(view, handle, fields=entry.get("fields") or None,
                                    quote_text=entry.get("quote")))
        return out

    # ---- ask ------------------------------------------------------------------------------




    def _memory_decisions(self) -> Any:
        """The read policy's decisions on what memory cites, held per person
        (``memory.Decisions``), so a turn's memory read never waits for the policy."""
        held = getattr(self, "_memory_decided", None)
        if held is None:
            from .memory import Decisions

            def ask(reader: Reader, handles: list[str]) -> dict[str, Any]:
                from .memory import ASK_SOURCE
                kept = [h for h in handles if h.startswith(ASK_SOURCE)]
                rest = [h for h in handles if not h.startswith(ASK_SOURCE)]
                out = {h: self._memory_answer_withheld(reader, h[len(ASK_SOURCE):])
                       for h in kept}
                if not rest:
                    return out

                def job(view: Any) -> dict[str, Any]:
                    with view._request():
                        return {**out, **dict(view.access.decide(list(rest)))}
                # Run access decisions on the fast check/access workers instead of the
                # heavy page read pool so memory decisions never time out behind slow walks.
                worker = getattr(self, "check_worker", None)
                if worker is None or worker.stopped.is_set():
                    worker = getattr(self, "access_worker", None)
                if worker is None or worker.stopped.is_set():
                    worker = self.reads
                return worker.run(reader, job, timeout=MEMORY_DECIDE_SECONDS, priority=-1)
            held = self._memory_decided = Decisions(ask)
        return held

    def _memory_answer_withheld(self, reader: Reader, answer_id: str) -> Optional[dict]:
        """A kept Ask answer memory cites (``memory.ASK_SOURCE``), decided as reopening that
        chat turn decides it (``ask_reopen.withheld_own``: withheld on a proven loss of
        access); not kept or not the reader's: withheld; None: they may still see it."""
        from . import ask_reopen
        work = getattr(self, "work_log", None)
        detail = work.ask_detail(reader.key, answer_id) if work is not None else None
        if detail is None:
            return {"reason": "answer_not_kept"}
        held = ask_reopen.withheld_own(self, reader, detail, budget=ask_reopen.Budget())
        return {"reason": str(held)} if held else None

    def _memory_decide(self, reader: Reader, *, wait: bool = False
                       ) -> Callable[[list[str]], Mapping[str, Any]]:
        """Handles -> the read policy's decision for ``reader`` (None: may open), for what
        memory shows them: the held decisions (the rest asked in the background and
        withheld meanwhile), or asked now (``wait``: the tool, the review screen)."""
        return self._memory_decisions().decider(reader, wait=wait)

    def _memory_warm(self, reader: Reader) -> None:
        """Ask ahead, in the background, for the decisions the reader's memory will need."""
        memory = getattr(self, "memory", None)
        if memory is None or getattr(reader.session, "view_as", False):
            return

        def warm() -> None:
            try:
                self._memory_decisions().warm(reader, memory.handles(reader))
            except Exception:  # noqa: BLE001 - a warm-up never fails a request
                pass
        threading.Thread(target=warm, daemon=True, name="plx-memory-warm").start()

    def _memory_turn(self, reader: Reader, request: m.AskRequest, conversation: str,
                     roots: Sequence[Mapping[str, Any]]) -> Optional[tuple[str, Any]]:
        """The reader's memory for this Ask turn (``operator_api.memory``): the context
        before the task and the ``plx.memory`` tool; None without a memory store."""
        memory = getattr(self, "memory", None)
        if memory is None or getattr(reader.session, "view_as", False) \
                or getattr(reader.session, "canary", False):
            # memory is the person's own: never shown to someone viewing as them, never fed
            # to (or by) the Ask canary's service session
            return None
        try:   # the reader's own applied lessons into their memory (learning's hand-off)
            from operating import learning
            memory.submit(lambda: learning.sync_memory(memory, reader, self.state_dir))
        except ImportError:
            pass
        records = [str(r.get("object_id")) for r in roots if r.get("object_id")]
        return (memory.context(reader, request.question, conversation=conversation,
                               records=records, decide=self._memory_decide(reader)),
                memory.tool(reader, self._memory_decide(reader, wait=True)))

    def _clarified(self, reader: Reader, request: m.AskRequest) -> m.AskRequest:
        """A reply to the question an earlier answer asked back: that question again,
        with the record picked as ``object_id`` or the person's words added. When the
        earlier answer is not this reader's own, no longer kept (a restart) or kept no
        question, the reply's own words are answered as they stand (never another
        reader's question or records), and never asked back again."""
        reply = request.clarified
        assert reply is not None
        with self._lock:
            kept = self._answers.get(reply.answer_id)
        if not kept or kept.get("reader") != reader.key or not kept.get("clarify"):
            return request
        held = kept["clarify"]
        if request.context is None and held.get("context"):
            # the page the question was asked on
            request = request.model_copy(update={
                "context": m.InstructContext.model_validate(held["context"])})
        memory = getattr(self, "memory", None)
        if memory is not None:
            choice = reply.text if reply.option is None else (
                held["options"][reply.option]["label"]
                if reply.option < len(held["options"]) else None)
            if choice:
                memory.observe("clarify", reader, held["question"],
                               str(held.get("asked") or ""), str(choice), reply.answer_id,
                               request.conversation_id)
        if reply.option is not None:
            if reply.option >= len(held["options"]):
                return request
            picked = held["options"][reply.option]
            return request.model_copy(update={
                "question": _understood(held["question"], choice=picked["label"]),
                "object_id": picked.get("object_id") or request.object_id})
        return request.model_copy(update={"question": _understood(
            held["question"], choice=reply.text, asked=held.get("asked") or "")})



    def _ask_door_mark(self, reader: Reader) -> Optional[str]:
        """Fail-closed permission door digest for ``reader`` (reader identity, decided door
        access_mark, revocation epoch, hidden-document state, and people-exclusion stamp).
        Returns None whenever unreadable. Inside ``door_mark_pinned`` for this reader's
        session: the request's one reading."""
        pinned = _PINNED_MARK.get()
        if pinned is not None and pinned[0] is not None \
                and pinned[0] is getattr(reader, "session", None):
            return pinned[1]
        try:
            from . import ask_answer_cache
            mark = ask_answer_cache.resolve_door_mark(
                getattr(self, "agent_ask", None), reader.session, backend=self, reader=reader,
            )
        except Exception:  # noqa: BLE001 - unreadable door fails closed
            return None
        return mark if isinstance(mark, str) and mark else None

    def ask_withheld(self, reader: Reader, handles: list[str], *,
                     answer: Optional[Mapping[str, Any]] = None,
                     rechecked: Optional[list[str]] = None,
                     budget: Any = None,
                     shared_owner_key: Optional[str] = None) -> Optional[str]:
        """Why a kept answer is not shown to this reader now (one plain line,
        ``ask_reopen.REASONS``), or None; raises when undecidable. A source it cites that
        the read policy withholds from them (``feedback_grant``) withholds it. A captured
        mail original or SharePoint file (``HOST_READ_SCHEMES``) the store leaves to the
        reader's host is read through that host again (their mailbox and site access now),
        every one of them; a host that does not open it, or no host, withholds the turn.

        A query result it cites (``sql://``, plx.sql over the reader's door) opens as it is
        while the door mark it was read under is the reader's live one, and is otherwise
        read again through their door now (``ask_reopen.check``: ``answer`` is the kept
        answer, its cited tables and ``_door_mark``); each result so re-checked is added to
        ``rechecked``. A row it read without its record's handle (``record://``) is a row of
        one of those results, decided with them (``ask_reopen.check``'s ``rows``), never by
        the record read policy (which knows no such handle: every such turn was withheld,
        12-05). ``budget`` (``ask_reopen.Budget``): the page request's time for re-reads
        and host re-opens; what it leaves undecided withholds (``UNDECIDED``)."""
        # A shared answer can display result tables without any evidence cards.
        if not handles and shared_owner_key is None:
            return None
        from . import ask_reopen
        budget = budget or ask_reopen.Budget()
        sql_handles = [h for h in handles if h.startswith("sql://")]
        row_handles = [h for h in handles if h.startswith("record://")]
        from . import who_tool   # the who-does-what matrix: open to every reader it serves
        other_handles = [h for h in handles if not h.startswith(("sql://", "record://"))
                         and not who_tool.open_to(reader, h)]
        if sql_handles or row_handles or shared_owner_key is not None:
            why, again = ask_reopen.check(self, reader, answer or {}, sql_handles,
                                          self._ask_door_mark(reader), budget,
                                          shared_owner_key=shared_owner_key,
                                          rows=row_handles)
            if why:
                return why
            if rechecked is not None:
                rechecked.extend(again)
        if not other_handles:
            return None
        other_handles = list(dict.fromkeys(other_handles))
        from operator_api.workspace.object_workspace import ITEM_REFUSED
        # Do not let ``feedback_grant`` (store-side policy/batch check) starve the
        # ``host_opens`` budget if the budget still had time left before it started;
        # an already-spent budget (e.g. Budget(0)) stays spent.
        before_grant = time.monotonic()
        had_budget = (getattr(budget, "until", before_grant) - before_grant) > 0.05
        _held, decided = self.feedback_grant(reader, other_handles)
        if had_budget and hasattr(budget, "until"):
            elapsed_grant = max(0.0, time.monotonic() - before_grant)
            budget.until += elapsed_grant
        hosted: list[str] = []
        unsettled: list[str] = []
        for handle in other_handles:
            marker = decided.get(handle, {"reason": "undecided"})
            if marker is None:
                continue
            if (handle.startswith(tuple(HOST_READ_SCHEMES)) and isinstance(marker, Mapping)
                    and marker.get("reason") in (ITEM_REFUSED, "item_refused")):
                hosted.append(handle)
                continue
            if not _door_names(handle) or handle not in decided:
                # the door said nothing about it: a handle naming no record it keeps (a
                # tool's own reference such as ``workbench://plx.sql``, no audience unit,
                # no item permissions) or one it did not decide. Not a refusal, so never
                # "no longer open to you" (12-09: the owner's late-PO tile); undecided
                unsettled.append(handle)
                continue
            # said in the log (scheme and rule only), so a withheld turn is never unexplained
            logging.getLogger("operator_api.ask_reopen").info(
                "ask reopen: a cited %s: source is withheld (%s)",
                handle.partition(":")[0],
                marker.get("reason") if isinstance(marker, Mapping) else marker)
            return ask_reopen.SOURCE_CLOSED
        if hosted:
            opened = ask_reopen.hosts_open(self, reader, hosted, budget)
            if opened is None:
                return ask_reopen.UNDECIDED
            if not opened:
                return ask_reopen.SOURCE_CLOSED
        if unsettled:
            logging.getLogger("operator_api.ask_reopen").info(
                "ask reopen: %d cited source(s) the door does not decide (%s)", len(unsettled),
                ", ".join(sorted({h.partition(":")[0] for h in unsettled})))
            return ask_reopen.UNDECIDED
        return None

    def _host_opens(self, reader: Reader, handle: str) -> bool:
        """Whether the reader's own host opens this captured original or SharePoint file
        now (``AgentAsk.read_source``); any failure, or no host for them, is no."""
        if self.agent_ask is None or not self.agent_ask.serves(reader.session):
            return False
        try:
            with self._original_reads(reader):
                self.agent_ask.read_source(reader.session, handle, 0)
        except Exception:  # noqa: BLE001 - refused, unknown, busy or failed alike: no
            return False
        return True

    def ask_uploads(self) -> Any:
        """The store of files streamed to ``POST /api/ask/files`` (``operator_api.ask_files``)."""
        from . import ask_files
        return ask_files.store(self)

    def _attached(self, request: m.AskRequest, reader: Optional[Reader] = None
                  ) -> Optional["ask_attachments.Batch"]:
        """The request's attachments as read (``operating.ask_attachments``), their text
        cleaned of secret-looking strings (``feedback.clean``; a person they name, excluded
        or not); None without attachments. With the
        ``reader``,
        each Word, Excel or PowerPoint file is kept as their own file to edit, and a PDF, CSV or
        old .xls/.doc file whose text was cut for the question as their own file to read on
        (``_keep_attached``); no other file's bytes outlive this call."""
        if not request.attachments:
            return None
        from operating import ask_attachments
        from . import ask_files
        batch = ask_attachments.decode(ask_files.items(self, request, reader))
        batch.files = ask_attachments.screened(batch.files)
        from .feedback import clean
        batch.files = [dataclasses.replace(f, text=clean(f.text, None, len(f.text) + 1)
                                           or "") if f.text else f for f in batch.files]
        batch.files = [_attached_kept(self, reader, f)
                       if f.data else
                       dataclasses.replace(f, data=None, whole=None) for f in batch.files]
        batch.files = [_keep_copy(self, reader, f) for f in batch.files]
        return batch

    def _ocr_rest(self, reader: Reader, citation: str) -> bool:
        """The rest of a kept scan read by OCR in the background (``ocr_background``);
        whether it is being read."""
        from . import ocr_background
        uploads = getattr(self, "_uploads", None)
        if not callable(uploads) or not citation.startswith("file:"):
            return False
        return ocr_background.start(uploads(), citation[len("file:"):]) in (
            "started", "running", "done")

    def _keep_attached(self, reader: Reader, f: "ask_attachments.Attached"
                       ) -> Optional[str]:
        """An attached Word, Excel or PowerPoint file kept as the reader's own file (the
        made documents' store, ``instruct_files.UploadDesk``: theirs only, downloaded only
        while nobody it names is excluded, the same as the copies the Ask edits), so the
        Ask can edit it (``plx.edit_document`` with the ``file:`` citation answered) and
        hand the edited copy back. None, and nothing kept: a session not the person's own
        (viewing as someone, the canary), a file whose text is not readable whole, or no
        store."""
        from operating import ask_attachments, doc_edit
        from operating.instruct_files import file_name
        from .feedback import _ADDRESS
        session = getattr(reader, "session", None)
        kind = ask_attachments.EDITABLE.get(f.media_type or "")
        if kind is None and f.cut:
            # a file cut for the question, kept to be read to the end (not to be edited)
            kind = "pdf" if f.kind == "pdf" else "csv" \
                if (f.media_type or "").startswith("text/") else \
                (("xls" if f.kind == "spreadsheet" else "doc") if not f.media_type
                 else None)   # an old binary Excel or Word file: no media type, read by its bytes
        uploads = getattr(self, "_uploads", None)
        if kind is None or not f.data or not callable(uploads) \
                or getattr(session, "view_as", False) or getattr(session, "canary", False):
            return None
        name = file_name(f.name, kind)
        try:
            text = doc_edit.text_of(name, f.data) if kind in \
                ask_attachments.EDITABLE.values() else (f.whole or f.text)
            row = uploads().prepare(reader.key, name=name, kind=kind, data=f.data,
                                    target=None,
                                    people=sorted({a.lower() for a in _ADDRESS.findall(text)}))
        except Exception:  # noqa: BLE001 - not kept: the file is still read for the answer
            return None
        return f"file:{row['file_id']}"





    def _drain(self, events: "queue.Queue[tuple[str, Any]]", future: Future,
               seconds: float, cancel: Optional[threading.Event] = None
               ) -> Iterator[tuple[str, Any]]:
        """Yield ``events`` until ``future`` is done (it puts ``("done", None)``); past
        ``seconds`` the Ask times out (a queued job never runs; a running one is dropped).
        However the drain ends before ``done`` (a timeout, or the reader gone: the stream
        closed), the job is cancelled and ``cancel`` set, which ends the agent session
        still running for it (API-011)."""
        deadline = time.monotonic() + seconds
        finished = False
        try:
            while True:
                if cancel is not None and cancel.is_set():
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise errors.ASK_TIMEOUT from None
                try:
                    name, payload = events.get(timeout=min(1.0, max(0.05, remaining)))
                except queue.Empty:
                    if time.monotonic() >= deadline:
                        raise errors.ASK_TIMEOUT from None
                    continue
                if name == "done":
                    finished = True
                    return
                yield name, payload
        finally:
            if not finished:
                future.cancel()
                if cancel is not None:
                    cancel.set()












    def _units(self) -> dict[str, Any]:
        """``search.audience_units`` (label, people per unit); {} without
        Postgres, so every unit falls back to its family's rule."""
        pool = self.pg()
        if pool is None:
            return {}
        held = getattr(self, "_units_cache", None)
        if held is not None and held[0] > time.monotonic():
            return held[1]
        from operating.pg.permissions import units_in
        try:
            with pool.connection() as conn:
                units = units_in(conn)
        except Exception:  # noqa: BLE001 - no units table: family rules (fail closed)
            units = {}
        self._units_cache = (time.monotonic() + 60, units)
        return units

    def _hidden(self, view: Any, ran: Mapping[str, Any]) -> m.Hidden:
        """Claims the loop kept that cite a record this reader may not open, counted by
        the rule (``operating.pg.permissions``): an owner is named only for a shared
        unit or one the reader may open; other people's mail, chats and files are one
        unnamed bucket; a unit of an excluded person is never counted, nor a record whose
        unit cannot be told; no count at all while the exclusion list is not loaded.
        Nothing of a claim is shown."""
        from operating.pg.permissions import (PRIVATE_BUCKET, _label, is_excluded, is_shared,
                                              load_exclusion)
        from operator_api.workspace.object_workspace import audience_unit

        exclusion = load_exclusion()
        if exclusion.unavailable:
            return m.Hidden(count=None, by_owner=[], message=None)
        shown = {id(c) for c in ran.get("claims") or ()}
        kept = (ran.get("loop") or {}).get("claims") or ()
        withheld = [c for c in kept if id(c) not in shown][:int(ran.get("withheld") or 0)]
        if not withheld:
            return m.Hidden(count=0, by_owner=[], message=None)
        units = self._units()
        gated, policy = view.access.reader_policy()
        named: dict[str, int] = {}
        unnamed = 0
        for claim in withheld:
            handles = [h for h in claim.get("citations") or () if isinstance(h, str)]
            decided = view.access.decide(handles) if handles else {}
            closed = [h for h in handles if decided.get(h) is not None] or handles
            key = audience_unit(closed[0]) if closed else None
            if key is None:
                continue   # its unit cannot be told: never counted (fail closed)
            unit = units.get(key)
            if is_excluded(key, unit, exclusion):
                continue
            try:
                readable = bool(policy.may_read(gated, key))
            except Exception:  # noqa: BLE001 - undecidable: not the reader's
                readable = False
            if readable or is_shared(key, unit):
                label = _label(key, unit)
                named[label] = named.get(label, 0) + 1
            else:
                unnamed += 1
        total = sum(named.values()) + unnamed
        if not total:
            return m.Hidden(count=0, by_owner=[], message=None)
        owners = [m.HiddenOwner(owner_or_team=label, count=n, named=True)
                  for label, n in sorted(named.items(), key=lambda kv: (-kv[1], kv[0]))]
        if unnamed:
            owners.append(m.HiddenOwner(owner_or_team=PRIVATE_BUCKET, count=unnamed,
                                        named=False))
        return m.Hidden(count=total, by_owner=owners, message=hidden_message(total, owners))

    def _conflicts(self, view: Any, raw: Iterable[Any], subject: str) -> list[m.Conflict]:
        """The subject's conflict cards: ``operating.answer_conflicts`` decides (system of
        record, then newest, then most specific document, else none trusted; each value
        says why) over the values this reader may open (``view.access.decide``); a
        disagreement with one side hidden is no card."""
        from operating.answer_conflicts import tool_conflicts

        def visible(handles: Any) -> set:
            decided = view.access.decide(list(handles)) if handles else {}
            return {h for h in handles if decided.get(h) is None}

        out = []
        for found in tool_conflicts(raw, visible=visible, subject=subject):
            winner = next((v for v in found["values"] if v.get("trusted")), None)
            winner_src = self._source(view, winner["source"]) if winner is not None else None
            winner_label = (winner_src.label if winner_src is not None else "") or ""
            winner_label = re.sub(r"\b(?:Portal|Sage)\s+oe\s+order\s+header\b", "Sage order",
                                  winner_label, flags=re.I)
            items = []
            for v in found["values"]:
                why_text = str(v["why"] or "")
                why_text = re.sub(r"\b(?:Portal|Sage)\s+oe\s+order\s+header\b", "Sage order",
                                  why_text, flags=re.I)
                if v.get("trusted"):
                    # Keep the winning side's explanation free of "trusted here" /
                    # "declared precedence" so the UI never labels the winner as
                    # "The other record wins for this field."
                    why_text = re.sub(
                        r"(?:Declared precedence:\s*|which is trusted here[:.]?\s*|trusted here[:.]?\s*)",
                        "",
                        why_text,
                        flags=re.I,
                    ).strip()
                    if not why_text or why_text.lower().startswith("system of record"):
                        why_text = f"Authoritative source ({winner_label or 'system of record'})."
                elif winner_label and re.search(r"trusted here|declared precedence", why_text, re.I):
                    if not re.search(r"with the .+? record, which is trusted here", why_text, re.I):
                        why_text = f"Disagrees with the {winner_label} record, which is trusted here."
                items.append(m.ConflictValue(
                    value=v["value"], trusted=v["trusted"], why=why_text[:600],
                    source=value_source(self._source(view, v["source"],
                                                     fields={found["field"]: v["value"]}), v)))
            out.append(m.Conflict(field=found["field"], subject=subject, values=items))
        return out


def _door_names(handle: str) -> bool:
    """Whether ``handle`` is a record the read policy keeps (a source scheme, or one with an
    audience unit): only the door's refusal of such a record is a lost source."""
    from operator_api.workspace.object_workspace import SOURCE_SCHEMES, audience_unit
    return handle.startswith(SOURCE_SCHEMES) or audience_unit(handle) is not None


def value_source(source: m.Source, value: Mapping[str, Any]) -> m.Source:
    """A conflict value's source named by the system the value is from
    (``answer_conflicts.Reading.system``: a FileMaker table the Portal's database holds is
    FileMaker's, by its lineage), never by the database that serves its handle."""
    system = value.get("system")
    if isinstance(system, str) and system != source.system and system in get_args(m.System):
        return source.model_copy(update={"system": system})
    return source


def _keep_copy(backend: Any, reader: Optional[Reader], f: "ask_attachments.Attached"
               ) -> "ask_attachments.Attached":
    """``f`` with ``file_id``: the file as it arrived, kept as the reader's own copy in the
    one store of made things (the same rule as every made file: theirs only), so the
    question shows it and opens it later, in a reopened chat too (12-16: a pasted image
    had no stored copy, so a reopened chat could not show or open it). The copy
    ``_keep_attached`` already kept is the same item (same content). Nothing kept, and no
    ``file_id``, for a session that is not the person's own (viewing as someone, the
    canary) or with no store; a store that refuses is logged and said by the missing
    ``file_id`` (the turn then shows the file's name without opening it). The bytes are
    dropped either way."""
    from operating.instruct_files import file_name
    from .feedback import _ADDRESS
    session = getattr(reader, "session", None)
    uploads = getattr(backend, "_uploads", None)
    data = f.original
    if reader is None or not data or not callable(uploads) \
            or getattr(session, "view_as", False) or getattr(session, "canary", False):
        return dataclasses.replace(f, original=None)
    kind = _attachment_kind(f)
    try:
        same = not kind or f.name.lower().endswith("." + kind)
        row = uploads().prepare(reader.key, name=f.name if same else file_name(f.name, kind),
                                kind=kind, data=data, target=None, origin="ask_attachment",
                                source="upload", people=sorted(
                                    {a.lower() for a in _ADDRESS.findall(f.text or "")}))
    except Exception as exc:  # noqa: BLE001 - the answer still reads it; said in the log
        logging.getLogger("operator_api.ask").warning(
            "an attached file's copy was not kept: %s", type(exc).__name__)
        return dataclasses.replace(f, original=None)
    return dataclasses.replace(f, original=None, file_id=str(row["file_id"]))


def _attachment_kind(f: "ask_attachments.Attached") -> str:
    """The kept copy's file kind: its name's own extension when the store knows it, else
    the kind its bytes were read as (a pasted picture named without one: its media type)."""
    from operating.instruct_files import CONTENT_TYPES
    ext = f.name.rsplit(".", 1)[-1].lower() if "." in f.name else ""
    if ext in CONTENT_TYPES:
        return ext
    media = (f.media_type or "").split(";")[0].strip().lower()
    return next((k for k, v in CONTENT_TYPES.items() if v.split(";")[0] == media), "")


def _attached_kept(backend: Any, reader: Reader, f: "ask_attachments.Attached"
                   ) -> "ask_attachments.Attached":
    """``f`` once kept as the reader's own file (``_keep_attached``), its bytes and whole
    text dropped. A file cut for the question says so first in its text, with the
    ``file:`` citation ``plx.read_document`` reads the rest of it by; an editable one
    also carries that citation as ``kept`` (``plx.edit_document`` edits it)."""
    from operating import ask_attachments
    kept = backend._keep_attached(reader, f)
    text = f.text
    if kept and f.cut:
        total = len(f.whole) if f.whole else None
        text = ("[The question holds only the start of this file" + (
            f" (its whole text is {total:,} characters)" if total else "")
            + "; plx.read_document " + json.dumps({"citation": kept})
            + " reads all of it: offset pages on, find searches it.]\n" + text)
    elif f.cut and f.whole:
        # the rest of this file could not be kept to read on (a session that is not the
        # person's own, a file whose text is not readable whole): said, never silent
        text = (f"[The question holds only the start of this file ({len(f.whole):,} "
                "characters in all); the rest could not be kept to read on here, so it was "
                "NOT read: say so in the answer.]\n" + text)
    if f.ocr_pending:
        # a scan of more pages than one request reads: say how many were, and read on
        started = kept and f.kind == "pdf" and backend._ocr_rest(reader, kept)
        done = f.ocr_total - f.ocr_pending
        text = (f"[Scanned pages: {done} of {f.ocr_total} were read by OCR for this answer; "
                + (f"the other {f.ocr_pending} are still being read in the background: "
                   "ask again in a few minutes and plx.read_document will have them.]\n"
                   if started else f"the other {f.ocr_pending} were not read.]\n") + text)
    editable = ask_attachments.EDITABLE.get(f.media_type or "") is not None
    return dataclasses.replace(f, text=text, data=None, whole=None,
                               kept=kept if editable else None)
