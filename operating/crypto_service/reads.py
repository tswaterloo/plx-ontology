"""The app's one way to read sealed values: behind ONE switch, ``PLX_CRYPTO_SERVICE`` (``on``
only; anything else, unset included, is off and the app reads its tables as today).

With the switch on, a reader of sealed rows asks the crypto service for all the sealed fields of
one page or one Ask read in a single round trip (``CryptoClient.open_batch``: binary, pooled
connection), as the signed-in person (an Entra access token for the service's audience from
``TokenSource``, on-behalf-of the person's own token). It never falls back to another path:
the service not answering, the person's token not exchangeable, or a refusal is
``SealedReadUnavailable`` with the reason, and a cell the person's door withholds comes back
as ``WITHHELD`` (never as an empty value).

Wired: the person's pages (``operating.page_reads.PageReads.call``: record pages, account
pages, lists) for the classes in ``PLX_CRYPTO_SERVICE_CLASSES``, through ``open_page_reads``.
Not wired yet (stated, REVIEW): Ask SQL results, background readers, the API's readers of
message text (``operator_api``: source
viewer, page parts, Ask evidence and blocks, served pages, ~20 modules) and Ask SQL, whose
text predicates (``subject ILIKE ...``) cannot run on sealed columns: they need the sealed
search's in-memory text index to give the candidate rows. The on-behalf-of exchange needs the
crypto service's Entra app registration and the API app's credential (a person sets them up).
"""
from __future__ import annotations

import os
import threading
from typing import Any, Mapping, Optional, Protocol, Sequence

SWITCH = "PLX_CRYPTO_SERVICE"
CLASSES_ENV = "PLX_CRYPTO_SERVICE_CLASSES"   # the classes read through the service, e.g. "identity"
SOCKET_ENV = "PLX_CRYPTO_SERVICE_SOCKET"
DEFAULT_SOCKET = "/run/plx-crypto/crypto.sock"

# The first switch-on set (coordinator 12-10): the identity columns no Ask statement filters on and no app
# statement joins or filters on. Defined once: the page-read hook, the conversion specs and the
# service's column ids (``<view>.<column>``) all read it. Filtered identity columns wait for
# the sealed text index.
SEALED_COLUMNS: dict[tuple[str, str], str] = {
    ("customers", "salesperson"): "identity",
    ("customers", "contact_person"): "identity",
    ("customers", "phone"): "identity",
    ("sales_orders", "salesperson"): "identity",
    ("staff", "manager"): "identity",
    ("suppliers", "phone"): "identity",
}


class Withheld:
    """A cell the person's door does not open. It is not a value: ``bool()``, ``str()`` and
    formatting raise, so a reader that forgets to check (``if cell:``, an f-string) fails
    loudly instead of treating it as empty or showing it. Test with ``is WITHHELD``."""
    __slots__ = ()

    def __bool__(self) -> bool:
        raise TypeError("a withheld cell has no truth value: test `is WITHHELD`")

    def __str__(self) -> str:
        raise TypeError("a withheld cell is not shown: test `is WITHHELD`")

    def __format__(self, spec: str) -> str:
        raise TypeError("a withheld cell is not shown: test `is WITHHELD`")

    def __repr__(self) -> str:
        return "WITHHELD"


WITHHELD = Withheld()   # the one instance


class SealedReadUnavailable(RuntimeError):
    """A sealed read that could not be done; ``reason`` says why (shown, never swallowed)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class TokenSource(Protocol):
    def token_for(self, reader: Any) -> Any:
        """An access token for the crypto service's audience, on behalf of ``reader`` (str);
        or, TEMPORARY until the service's Entra app exists, the API's verified session
        identity {"session": {"oid", "name"}} (``SessionIdentity``; the service accepts it
        only from the API's uid and only while its ``session_identity`` is on)."""


class SessionIdentity:
    """The temporary identity source: the reader's verified session (its directory object id
    and name), passed over the socket. Replaced by the on-behalf-of exchange."""

    def token_for(self, reader: Any) -> dict[str, Any]:
        session = getattr(reader, "session", None)
        employee = getattr(session, "employee", None)   # resolved from an Entra sign-in only
        oid = getattr(employee, "object_id", None)
        if not isinstance(oid, str) or not oid:
            raise SealedReadUnavailable("the session is not a resolved employee's")
        return {"session": {"oid": oid, "name": str(getattr(session, "email", "") or "")}}


def enabled(environ: Mapping[str, str] = os.environ) -> bool:
    return environ.get(SWITCH) == "on"


def classes_on(environ: Mapping[str, str] = os.environ) -> frozenset:
    """The classes read through the service now: none while the switch is off."""
    if not enabled(environ):
        return frozenset()
    return frozenset(c.strip() for c in (environ.get(CLASSES_ENV) or "").split(",") if c.strip())


def sealed_in(view: str, columns: Sequence[str],
              environ: Mapping[str, str] = os.environ) -> list[str]:
    """The columns of ``view`` in ``columns`` whose class is switched on."""
    on = classes_on(environ)
    return [c for c in columns if SEALED_COLUMNS.get((view, c)) in on]


def open_page_reads(reads_: Mapping[str, dict[str, Any]], views: Mapping[str, str],
                    actor: Any, sealed: Optional["SealedReads"] = None,
                    environ: Mapping[str, str] = os.environ) -> dict[str, Any]:
    """Open the sealed cells of a page's reads in ONE round trip: ``reads_`` = {read name:
    {"columns", "rows"}} (rows are lists, changed in place), ``views`` = {read name: the view
    it reads}. A read naming a sealed column must also select ``handle`` (the row key the
    envelope is bound to); one that does not is refused, never shown as empty. Returns
    {read name: {column: [handles withheld]}} (cells set to None there, the page says so)."""
    plan: list[tuple[str, int, int, str]] = []   # (read, column index, handle index, column id)
    groups: dict[str, dict[str, Any]] = {}
    for name, got in reads_.items():
        view = views.get(name)
        cols = got.get("columns") or []
        hit = sealed_in(view, cols, environ) if view else []
        if not hit:
            continue
        if "handle" not in cols:
            raise SealedReadUnavailable(f"{name} reads a sealed column without its handle")
        hi = cols.index("handle")
        keys = [row[hi] for row in got["rows"] if row[hi] is not None]
        group = groups.setdefault(view, {"columns": [], "keys": []})
        for col in hit:
            cid = f"{view}.{col}"
            if cid not in group["columns"]:
                group["columns"].append(cid)
            plan.append((name, cols.index(col), hi, cid))
        group["keys"] = sorted(set(group["keys"]) | set(keys))
    if not plan:
        refuse_sealed_left(reads_)
        return {}
    reader = sealed or shared(SessionIdentity())
    if reader is None:
        raise SealedReadUnavailable("the crypto service switch is off")
    opened = reader.open(actor, [g for g in groups.values() if g["keys"]], "page",
                         "record page") if any(g["keys"] for g in groups.values()) else {}
    withheld: dict[str, Any] = {}
    for name, ci, hi, cid in plan:
        vals = opened.get(cid, {})
        for row in reads_[name]["rows"]:
            h = row[hi]
            if h is None or row[ci] is None:
                continue
            v = vals.get(h)
            if v is None or v is WITHHELD:
                row[ci] = None
                withheld.setdefault(name, {}).setdefault(cid.split(".", 1)[1], []).append(h)
            else:
                row[ci] = v
    refuse_sealed_left(reads_)
    return withheld


def looks_sealed(value: Any) -> bool:
    """Whether a cell holds an envelope (``operating.crypto.envelope``: version byte, a known
    class code, at least the header and tag): what is never shown to a person."""
    from operating.crypto.classes import CLASS_CODES
    from operating.crypto.envelope import OVERHEAD_BYTES, VERSIONS
    if not isinstance(value, (bytes, bytearray, memoryview)):
        return False
    raw = bytes(value[:2])
    return len(value) >= OVERHEAD_BYTES and len(raw) == 2 and raw[0] in VERSIONS \
        and raw[1] in CLASS_CODES.values()


def refuse_sealed_left(reads_: Mapping[str, dict[str, Any]]) -> None:
    """Fail closed: a sealed value still in a page's reads after the hook (a join, a
    subselect, an alias the view-and-name mapping did not see) refuses the page, never shows
    the ciphertext."""
    for name, got in reads_.items():
        cols = got.get("columns") or []
        for row in got.get("rows") or ():
            for i, cell in enumerate(row):
                if looks_sealed(cell):
                    col = cols[i] if i < len(cols) else str(i)
                    raise SealedReadUnavailable(f"{name}.{col} holds a sealed value not opened")


class SealedReads:
    def __init__(self, tokens: Optional[TokenSource], client: Any = None,
                 socket_path: Optional[str] = None):
        if client is None:
            from operating.crypto_service.client import CryptoClient
            client = CryptoClient(socket_path or os.environ.get(SOCKET_ENV) or DEFAULT_SOCKET)
        self.client, self.tokens = client, tokens

    def open(self, reader: Any, groups: Sequence[Mapping[str, Any]], purpose: str,
             why: str) -> dict[str, dict[str, Any]]:
        """{column id: {key: text or WITHHELD}} for ``groups`` ([{"columns", "keys"}]).
        A key the service does not hold (no such row) is absent."""
        from operating.crypto_service.client import ServiceRefused, ServiceUnavailable
        if self.tokens is None:
            raise SealedReadUnavailable("no on-behalf-of token source is configured")
        try:
            token = self.tokens.token_for(reader)
        except Exception as error:  # noqa: BLE001 - said, typed, never swallowed
            raise SealedReadUnavailable(f"token: {type(error).__name__}") from error
        try:
            got = self.client.open_batch(token, list(groups), purpose, why)
        except ServiceUnavailable as error:
            raise SealedReadUnavailable(str(error)) from error
        except ServiceRefused as error:
            raise SealedReadUnavailable(f"refused: {error.code}") from error
        out: dict[str, dict[str, Any]] = {}
        for cid, vals in got["values"].items():
            col = out.setdefault(cid, {})
            for key, raw in vals.items():
                col[key] = raw.decode("utf-8")
            for key in got.get("withheld", {}).get(cid, ()):
                col[key] = WITHHELD
            bad = got.get("unreadable", {}).get(cid) or {}
            if bad:
                raise SealedReadUnavailable(f"{len(bad)} value(s) of {cid} do not open")
        return out


_SHARED: Optional[SealedReads] = None
_LOCK = threading.Lock()


def shared(tokens: Optional[TokenSource] = None) -> Optional[SealedReads]:
    """The process's ``SealedReads`` while the switch is on, else None (read as today)."""
    global _SHARED
    if not enabled():
        return None
    with _LOCK:
        if _SHARED is None:
            _SHARED = SealedReads(tokens)
        elif tokens is not None and _SHARED.tokens is None:
            _SHARED.tokens = tokens
        return _SHARED
