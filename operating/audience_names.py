"""Stored audience tokens: their grammar and this process's map back to the written keys.

With ``PLX_AUDIENCE_TOKENS`` on (``operating.crypto.audience``), the business database
holds every audience key (who may see a row: ``mail:<mailbox>``, ``teams:<chat>``,
``sharepoint:<drive>`` ...) as a keyed token of the same family (``teams:aud1_<26 base32>``),
and every domain as ``dom1_<26 base32>``. Storage and SQL only ever compare keys for
equality (``audience_key = ANY(...)``, class key sets, the shared key sets, the 1-bit copy),
so a reader's token set selects exactly the rows its key set selected. What decides a key
by its written form (a reader's grant patterns, ``api:public.app_*``: ``operating.crypto.
audience.token_policy``; the people exclusion, ``mail:<oid>``) asks ``written`` here for it.

This module is the light half (no crypto import), read by the hot policy code: ``NAMES``
is empty and ``ACTIVE`` false while the switch is off, so nothing reads it on that path.
``operating.crypto.audience.load_names`` fills ``NAMES`` from the
vault database (sealed there; opened only in this process) and sets ``ACTIVE``.

Fail closed: with tokens active, a token this process cannot name is decided as granted to
no one (``unknown``: counted, logged once, a reload asked), never by its family alone.
"""
from __future__ import annotations

import logging
import re
import threading
from typing import Callable, Optional

TOKEN_MARK = "aud1_"
DOMAIN_MARK = "dom1_"
BODY = 26   # base32 characters of 128 bits
# guard-ok: syntax of our own stored tokens, never meaning read from text
FAMILY_RE = re.compile(r"[a-z][a-z0-9-]*")
TOKEN_RE = re.compile(rf"[a-z][a-z0-9-]*:{TOKEN_MARK}[a-z2-7]{{{BODY}}}")
DOMAIN_RE = re.compile(rf"{DOMAIN_MARK}[a-z2-7]{{{BODY}}}")

# token -> written key or domain. Mutated in place only (``replace``), never rebound, so a
# module that bound it at import sees every load.
NAMES: dict[str, str] = {}
BY_WRITTEN: dict[str, str] = {}   # written key -> its token (the audience names only)
ACTIVE = False
VERSION = 0   # bumped by every load (``replace``): what a token policy was expanded against
_LOCK = threading.Lock()
_UNKNOWN: set[str] = set()
_ON_UNKNOWN: list[Callable[[], None]] = []
_LOG = logging.getLogger("operating.audience_names")


def is_token(key: object) -> bool:
    return isinstance(key, str) and TOKEN_RE.fullmatch(key) is not None


def is_domain_token(value: object) -> bool:
    return isinstance(value, str) and DOMAIN_RE.fullmatch(value) is not None


def written(key: str) -> Optional[str]:
    """The written key ``key`` stands for: ``key`` itself when it is not a token (or tokens
    are off), its name when this process holds it, else None (decide nothing on it)."""
    if not ACTIVE:
        return key
    name = NAMES.get(key)
    if name is not None:
        return name
    if is_token(key) or is_domain_token(key):
        unknown(key)
        return None
    return key


def stored_key(key: str) -> str:
    """The stored form of a key built from a written unit (``mail:<mailbox>``): ``key``
    while tokens are off; its token when named; else ``key`` (no stored row carries a
    written key, so it matches nothing: fail closed)."""
    if not ACTIVE:
        return key
    return BY_WRITTEN.get(key, key)


def unknown(key: str) -> None:
    """A token this process cannot name: counted, logged once per token, and the loader
    asked to reload (it registers before writing, so a reload names it)."""
    with _LOCK:
        new = key not in _UNKNOWN
        _UNKNOWN.add(key)
        hooks = list(_ON_UNKNOWN)
    if new:
        _LOG.warning("audience token not named in this process; decided as granted to no one "
                     "until the names reload")
        for hook in hooks:
            hook()


def replace(names: dict[str, str], *, active: bool) -> None:
    """Install a full name map (the loader) and the active flag."""
    global ACTIVE, VERSION
    with _LOCK:
        NAMES.clear()
        NAMES.update(names)
        BY_WRITTEN.clear()
        BY_WRITTEN.update((w, t) for t, w in names.items() if TOKEN_RE.fullmatch(t))
        _UNKNOWN.difference_update(names)
        ACTIVE = bool(active)
        VERSION += 1


def on_unknown(hook: Callable[[], None]) -> None:
    with _LOCK:
        if hook not in _ON_UNKNOWN:
            _ON_UNKNOWN.append(hook)


def status() -> dict[str, object]:
    """For health pages: whether tokens are active, how many names, how many unnamed."""
    with _LOCK:
        return {"active": ACTIVE, "names": len(NAMES), "unknown": len(_UNKNOWN)}


def reset() -> None:
    """Tests: back to off."""
    global ACTIVE, VERSION
    VERSION += 1
    with _LOCK:
        NAMES.clear()
        BY_WRITTEN.clear()
        _UNKNOWN.clear()
        _ON_UNKNOWN.clear()
        ACTIVE = False
