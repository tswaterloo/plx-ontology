"""ACL-safe Ask thread sharing routes:

* ``GET /api/ask/chats/{conversation_id}/shares``: active shares created by the owner.
* ``POST /api/ask/chats/{conversation_id}/share``: owner shares their own Ask thread with a
  colleague validated against the staff directory + ``people_exclusion`` fail-closed.
* ``DELETE /api/ask/chats/{conversation_id}/share/{recipient_key}``: owner revokes a share.
* ``GET /api/ask/shared``: active Ask threads shared WITH the current reader (revoked shares
  and excluded owners omitted fail-closed).

Reading a shared thread via ``GET /api/work-log/threads/{thread:path}`` ALWAYS re-checks
every turn through ``kept_turns(who, ...)`` under the recipient's own access (zero cross-user
leak; any turn citing sources the recipient cannot read is withheld fail-closed).
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import Depends, Query
from fastapi.responses import JSONResponse

from . import models as m
from . import view_as
from . import work_log as wl
from .auth import Reader
from .errors import UserFacing

_NON_PERSONAL_PREFIXES = ("group:", "role:", "dept:", "department:", "scope:", "tenant:", "link-scope:")
_UNIFORM_SHARE_404 = "That conversation or colleague is not available for sharing."
# Each refusal says what went wrong (the app words each code, lib/errors.ts). The thread is
# checked first, so a colleague is only ever told apart on a conversation that is yours.
_STILL_ANSWERING = "This conversation is still being answered. Share it when the answer is finished."
_NO_COLLEAGUE = "That colleague cannot be found among the people you can share with."
_PAUSED = "Sharing is paused while access rules cannot be verified."


def _is_personal_ident(val: str) -> bool:
    """True only for personal identity tokens (OIDs, entra:<oid>, staff:<person>, emails),
    never group/role/tenant/scope principals."""
    if not val or val == "unknown":
        return False
    if val.startswith(_NON_PERSONAL_PREFIXES):
        return False
    return "@" in val or val.startswith(("entra:", "staff:")) or bool(wl.fb._UUID.fullmatch(val))


def recipient_identities(backend: Any, who: Reader) -> tuple[set[str], set[str]]:
    """Return ``(recipient_keys, recipient_emails)`` that uniquely identify ``who`` for
    matching ``thread_shares`` rows (both opaque ``view_as.key_of(oid)`` keys and verified
    personal session identities/emails — never group or role principals)."""
    keys: set[str] = set()
    emails: set[str] = set()
    raw_ids: set[str] = set()

    def _add_ident(val: Any) -> None:
        if not isinstance(val, str) or not val.strip():
            return
        low = val.strip().lower()
        if not _is_personal_ident(low):
            return
        raw_ids.add(low)
        if low.startswith("entra:"):
            bare = low[len("entra:"):]
            if bare and not bare.startswith(_NON_PERSONAL_PREFIXES):
                raw_ids.add(bare)
        if "@" in low:
            emails.add(low)

    if who.key:
        for part in who.key.split(","):
            _add_ident(part)
    session = getattr(who, "session", None)
    if session is not None:
        _add_ident(getattr(session, "subject_oid", None))
        for ident in getattr(session, "identities", ()) or ():
            _add_ident(ident)
    _add_ident(who.email)
    me_fn = getattr(backend, "_apa_me", None)
    if callable(me_fn):
        try:
            for ident in me_fn(who) or ():
                _add_ident(ident)
        except Exception:  # noqa: BLE001 - fall back to session identities
            pass
    for ident in raw_ids:
        keys.add(ident)
        keys.add(view_as.key_of(ident))
    for em in emails:
        keys.add(view_as.key_of(em))
    return keys, emails


def _self_ids(backend: Any, who: Reader) -> set[str]:
    keys, emails = recipient_identities(backend, who)
    return keys | emails


def _oid_of_key(backend: Any) -> Callable[[str], Optional[str]]:
    """A share recipient key's object id, from the people directory (``view_as`` table);
    None when it holds no such key."""
    def oid_of(key: str) -> Optional[str]:
        viewing = getattr(backend, "view_as", None)
        table = viewing._table() if viewing is not None and hasattr(viewing, "_table") else {}
        found = table.get(str(key or "").strip().lower())
        return str(found[0]).strip().lower() if found and found[0] else None
    return oid_of


def _resolve_colleague(backend: Any, who: Reader, to_key: str, guard: Any
                       ) -> Optional[tuple[str, str, str, str]]:
    """Resolve ``to_key`` against ``backend.view_as`` (re-checking ``people_exclusion`` fail
    closed and refusing self-sharing; ``guard``: the work log's exclusion, which decides the
    colleague's address). Returns ``(colleague_key, email, name, object_id)`` or None."""
    viewing = getattr(backend, "view_as", None)
    if viewing is None or not getattr(viewing, "available", False):
        return None
    me = _self_ids(backend, who)

    needle = str(to_key or "").strip().lower()
    if not needle:
        return None
    listed = viewing.people(me)
    matched = next(
        (p for p in listed if str(p.get("key") or "").lower() == needle
         or (p.get("email") and str(p["email"]).lower() == needle)),
        None,
    )
    if matched is None:
        return None
    col_key = str(matched["key"]).strip().lower()
    email = str(matched.get("email") or "").strip().lower()
    name = str(matched.get("name") or email or "Colleague").strip()
    oid = ""
    # Double-check against raw table + exclusion fail closed. ``viewing.excluded()`` decides
    # object ids only (the env-loaded list has no directory: an address put to it raises,
    # which refused EVERY colleague with an email, pilot 12-04); the person's object id
    # decides, and the address is put to the work log's guard, which decides addresses
    # where its directory does (``feedback.person_excluded``), as ``share_thread`` and every
    # read of the share do.
    table_entry = viewing._table().get(col_key) if hasattr(viewing, "_table") else None
    if table_entry is not None:
        t_oid, t_email, _t_display = table_entry
        oid = str(t_oid or "").strip().lower()
        if not email and t_email:
            email = str(t_email).strip().lower()
        try:
            excluded_fn = viewing.excluded()
        except Exception:  # noqa: BLE001 - fail closed
            return None
        if excluded_fn is None:
            return None
        try:
            if excluded_fn(t_oid):
                return None
        except Exception:  # noqa: BLE001 - fail closed
            return None
        if wl.fb.person_excluded(guard, [v for v in (t_oid, email) if v]):
            return None
    return col_key, email, name, oid


def _not_yours(app: Any, who: Reader, conversation_id: str) -> UserFacing:
    """The refusal for a thread with no finished turn of ``who``'s: still answering when a
    run of theirs is under way in it (its first turn is logged when it finishes), else the
    uniform not found."""
    runs = getattr(getattr(app, "state", None), "ask_runs", None)
    live = runs.get(who.key, conversation_id) if runs is not None else None
    if live is not None and not live.done:
        return UserFacing("share_still_answering", _STILL_ANSWERING, 409)
    return UserFacing("not_found", _UNIFORM_SHARE_404, 404)


def install(app: Any, backend: Any, work: Any, reader: Callable[..., Reader], *,
            on_change: Optional[Callable[[str], None]] = None) -> None:
    """Register Ask thread sharing routes on ``app``."""

    @app.get(
        "/api/ask/chats/{conversation_id}/shares",
        response_model=m.AskThreadShares,
        tags=["ask"],
        responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse}},
    )
    def ask_chat_shares_list(
        conversation_id: str,
        who: Reader = Depends(reader),
    ) -> JSONResponse:
        """Active shares you created for one of your own Ask conversations."""
        thread = f"ask:{conversation_id}"
        if not wl.valid_thread(thread):
            raise UserFacing("not_found", _UNIFORM_SHARE_404, 404)
        if not work.owns_ask_thread(who.key, thread):
            raise _not_yours(app, who, conversation_id)
        shares = work.thread_shares_by_owner(who.key, thread, recipient_oid_of=_oid_of_key(backend))
        out = m.AskThreadShares(shares=[
            m.AskThreadShare(**{k: v for k, v in s.items() if k != "thread"}) for s in shares
        ])
        return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    @app.post(
        "/api/ask/chats/{conversation_id}/share",
        response_model=m.AskThreadShares,
        tags=["ask"],
        responses={
            401: {"model": m.ErrorResponse},
            403: {"model": m.ErrorResponse},
            404: {"model": m.ErrorResponse},
            422: {"model": m.ErrorResponse},
        },
    )
    def ask_chat_share(
        conversation_id: str,
        body: m.AskThreadShareRequest,
        who: Reader = Depends(reader),
    ) -> JSONResponse:
        """Share one of your own Ask conversations with a colleague (ACL-checked on every read)."""
        thread = f"ask:{conversation_id}"
        # Check thread ownership FIRST (uniform 404) so unowned threads cannot enumerate colleagues
        if not wl.valid_thread(thread):
            raise UserFacing("not_found", _UNIFORM_SHARE_404, 404)
        if not work.owns_ask_thread(who.key, thread):
            raise _not_yours(app, who, conversation_id)
        guard = work.guard()
        if guard is None or getattr(guard, "unavailable", "absent"):
            raise UserFacing("share_paused", _PAUSED, 403)   # nobody can be decided now
        resolved = _resolve_colleague(backend, who, body.to, guard)
        if resolved is None:
            raise UserFacing("share_colleague_unavailable", _NO_COLLEAGUE, 404)
        col_key, col_email, col_name, col_oid = resolved
        owner_name = who.display_name
        viewing = getattr(backend, "view_as", None)
        if viewing is not None and (not owner_name or owner_name == "Demo reader"):
            dir_name = viewing.name_among(_self_ids(backend, who))
            if dir_name and dir_name != "A colleague":
                owner_name = dir_name
        try:
            work.share_thread(
                who,
                thread,
                recipient_key=col_key,
                recipient_email=col_email,
                recipient_name=col_name,
                owner_name=owner_name,
                note=body.note,
                recipient_oid=col_oid,
            )
        except KeyError:
            raise UserFacing("not_found", _UNIFORM_SHARE_404, 404) from None
        except PermissionError as refused:
            if str(refused.args[0] if refused.args else "") == "recipient_excluded":
                raise UserFacing("share_colleague_unavailable", _NO_COLLEAGUE, 404) from None
            raise UserFacing("share_paused", _PAUSED, 403) from None
        except ValueError:
            raise UserFacing("invalid_request", "That conversation cannot be shared.", 422) from None
        if on_change is not None:
            on_change(conversation_id)
        shares = work.thread_shares_by_owner(who.key, thread, recipient_oid_of=_oid_of_key(backend))
        out = m.AskThreadShares(shares=[
            m.AskThreadShare(**{k: v for k, v in s.items() if k != "thread"}) for s in shares
        ])
        return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    @app.delete(
        "/api/ask/chats/{conversation_id}/share/{recipient_key}",
        response_model=m.AskThreadShares,
        tags=["ask"],
        responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse}},
    )
    def ask_chat_share_revoke(
        conversation_id: str,
        recipient_key: str,
        who: Reader = Depends(reader),
    ) -> JSONResponse:
        """Revoke a colleague's access to one of your shared Ask conversations."""
        thread = f"ask:{conversation_id}"
        try:
            revoked = work.revoke_share(who.key, thread, recipient_key)
        except ValueError:
            raise UserFacing("not_found", "That share was not found.", 404) from None
        if not revoked:
            raise UserFacing("not_found", "That share was not found.", 404)
        if on_change is not None:
            on_change(conversation_id)
        shares = work.thread_shares_by_owner(who.key, thread, recipient_oid_of=_oid_of_key(backend))
        out = m.AskThreadShares(shares=[
            m.AskThreadShare(**{k: v for k, v in s.items() if k != "thread"}) for s in shares
        ])
        return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    @app.get(
        "/api/ask/shared",
        response_model=m.AskSharedChats,
        tags=["ask"],
        responses={401: {"model": m.ErrorResponse}},
    )
    def ask_shared_chats(
        limit: int = Query(100, ge=1, le=500),
        who: Reader = Depends(reader),
    ) -> JSONResponse:
        """Ask conversations colleagues have shared with you (revoked and excluded hidden)."""
        keys, emails = recipient_identities(backend, who)
        found = work.shared_with(keys, recipient_emails=emails, recipient_reader=who, limit=limit)
        out = m.AskSharedChats(
            available=found is not None,
            chats=[m.AskSharedChat(**{k: v for k, v in c.items() if k != "thread"}) for c in (found or ())],
        )
        return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})
