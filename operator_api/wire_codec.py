"""Negotiated ultra-compact wire protocol (``X-PLX-Wire: 1``) and coalesced ``GET /api/batch``.

Wire Protocol v1 (``X-PLX-Wire: 1``)
------------------------------------
Standard callers (no ``X-PLX-Wire: 1`` request header) receive 100% standard JSON untouched.
When a client sends ``X-PLX-Wire: 1`` and the response is >= ``WIRE_MIN_BYTES`` JSON whose
compact form saves bytes, the middleware encodes the JSON body into a lossless, reversible
shape-table envelope and sets response header ``X-PLX-Wire: 1``:

    {"$w": 1, "$k": [["id", "title", ...], ...], "$s": ["repeated string", ...], "$d": <encoded>}

Inside ``$d``:
- ``["~", sid, v0, v1, ...]``  -> object with keys ``$k[sid]`` and recursively decoded values.
- ``["~r", sid, [v0, ...], ...]`` -> homogeneous array of >= 2 objects sharing shape ``$k[sid]``.
- ``["~s", str_id]`` -> interned string ``$s[str_id]`` (optional ``$s`` table, emitted only when it shrinks bytes).
- ``["~~", e0, e1, ...]`` -> escaped literal array whose first element is ``"~"``, ``"~r"``, ``"~s"``, or ``"~~"``.
- All other values (objects, arrays, strings, numbers, booleans, ``null``) pass through unchanged.

Every ``null`` value, key order, and type is preserved 100% losslessly (strict JS ``!== null``
checks remain identical after decoding).
"""

from __future__ import annotations

import asyncio
from collections import Counter
import json
from typing import Any, Callable, Mapping, Optional, Sequence
from urllib.parse import unquote, urlsplit

try:
    import orjson as _orjson
except ImportError:
    _orjson = None

WIRE_HEADER = "X-PLX-Wire"
WIRE_HEADER_BYTES = b"x-plx-wire"
WIRE_VERSION = "1"
WIRE_VERSION_BYTES = b"1"
WIRE_MIN_BYTES = 512

# Internal ASGI scope key marking a sub-request dispatched by GET /api/batch so
# middleware can avoid duplicate latency/adoption log spam while enforcing 100% of
# auth, permissions, door, View-As, canary/walk gates, masking, and hot-read caching.
BATCH_SUB_SCOPE_KEY = object()
MAX_BATCH_ITEMS = 12
_BATCH_FORBIDDEN_EXACT = frozenset({
    "/api/batch",
    "/api/events",
    "/api/insights/all/stream",
    "/api/files/original",
    "/api/data-health/export",
})
_BATCH_FORWARD_HEADERS = frozenset({
    b"cookie",
    b"authorization",
    b"x-plx-view-as",
    b"x-plx-ahead",  # prefetch must never count as opening a brief
    b"host",
    b"x-forwarded-host",
    b"x-forwarded-for",
    b"x-forwarded-proto",
    b"origin",
    b"user-agent",
})
_RESERVED_TAGS = frozenset({"~", "~r", "~s", "~~"})
_INTERN_MIN_LEN = 10
_INTERN_MIN_COUNT = 3


def _loads(raw: bytes) -> Any:
    if _orjson is not None:
        return _orjson.loads(raw)
    return json.loads(raw)


def _dumps(obj: Any) -> bytes:
    if _orjson is not None:
        try:
            return _orjson.dumps(obj)
        except TypeError:
            pass
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def encode_wire_obj(data: Any) -> Optional[dict[str, Any]]:
    """Encode parsed JSON value ``data`` into a ``{"$w":1,"$k":[...],"$s"?:[...],"$d":...}`` envelope.

    Returns ``None`` when neither object shapes nor repeated strings benefit from compaction."""
    counts: Counter[tuple[str, ...]] = Counter()
    str_counts: Counter[str] = Counter()
    stack: list[Any] = [data]
    while stack:
        cur = stack.pop()
        t = type(cur)
        if t is dict:
            if len(cur) >= 2:
                counts[tuple(cur.keys())] += 1
            stack.extend(cur.values())
        elif t is list:
            stack.extend(cur)
        elif t is str and len(cur) >= _INTERN_MIN_LEN:
            str_counts[cur] += 1

    scored: list[tuple[int, tuple[str, ...]]] = []
    for ks, cnt in counts.items():
        if cnt < 2:
            continue
        key_cost = sum(len(k) + 3 for k in ks)
        # Net raw byte savings across all occurrences vs one copy in $k + tag overhead
        savings = (cnt - 1) * key_cost - cnt * 6 - 4
        if savings >= 16:
            scored.append((savings, ks))

    scored.sort(key=lambda item: -item[0])
    shapes: dict[tuple[str, ...], int] = {}
    shape_list: list[list[str]] = []
    for _, ks in scored:
        shapes[ks] = len(shape_list)
        shape_list.append(list(ks))

    # Score repeated string values (>= 10 chars, >= 3 occurrences) for optional $s interning.
    str_candidates: list[tuple[int, int, int, str]] = []
    for s, cnt in str_counts.items():
        if cnt < _INTERN_MIN_COUNT:
            continue
        b = len(s.encode("utf-8"))
        # Conservative estimate assuming 1-digit index (["~s",0] = 8 bytes vs b+2 raw)
        est = (cnt - 1) * b - cnt * 6 - 3
        if est > 0:
            str_candidates.append((est, b, cnt, s))

    str_table: dict[str, int] = {}
    str_list: list[str] = []
    str_total_savings = 0
    if str_candidates:
        str_candidates.sort(key=lambda item: -item[0])
        for _, b, cnt, s in str_candidates:
            idx = len(str_list)
            digits = 1 if idx < 10 else (2 if idx < 100 else (3 if idx < 1000 else 4))
            net = (cnt - 1) * b - cnt * (5 + digits) - 3
            if net > 0:
                str_table[s] = idx
                str_list.append(s)
                str_total_savings += net
        # Require net savings exceeding the 8-byte `"$s":[],` envelope overhead
        if str_total_savings < 10:
            str_table.clear()
            str_list.clear()
            str_total_savings = 0

    if not shape_list and str_total_savings < 24:
        return None

    def walk(v: Any) -> Any:
        tv = type(v)
        if tv is dict:
            ks = tuple(v.keys())
            sid = shapes.get(ks)
            if sid is not None:
                return ["~", sid, *(walk(v[k]) for k in ks)]
            return {k: walk(val) for k, val in v.items()}
        if tv is list:
            n = len(v)
            if n >= 2 and type(v[0]) is dict:
                ks0 = tuple(v[0].keys())
                sid0 = shapes.get(ks0)
                if sid0 is not None and all(
                    type(x) is dict and tuple(x.keys()) == ks0 for x in v
                ):
                    return ["~r", sid0, *([walk(x[k]) for k in ks0] for x in v)]
            out = [walk(x) for x in v]
            if out and type(out[0]) is str and out[0] in _RESERVED_TAGS:
                return ["~~", *out]
            return out
        if tv is str and str_table:
            stid = str_table.get(v)
            if stid is not None:
                return ["~s", stid]
        return v

    env: dict[str, Any] = {"$w": 1, "$k": shape_list}
    if str_list:
        env["$s"] = str_list
    env["$d"] = walk(data)
    return env


def encode_wire_bytes(raw: bytes) -> Optional[bytes]:
    """Encode compact UTF-8 JSON ``raw`` into ``X-PLX-Wire: 1`` bytes when it saves >= 16 bytes.

    Returns ``None`` if ``raw`` is below ``WIRE_MIN_BYTES``, not valid JSON, or does not shrink."""
    if len(raw) < WIRE_MIN_BYTES:
        return None
    try:
        parsed = _loads(raw)
    except Exception:  # noqa: BLE001
        return None
    env = encode_wire_obj(parsed)
    if env is None:
        return None
    encoded = _dumps(env)
    # Require net savings exceeding the 15-byte ``x-plx-wire: 1\r\n`` header overhead.
    if len(encoded) + 16 >= len(raw):
        return None
    return encoded


def decode_wire_obj(payload: Any) -> Any:
    """Losslessly decode a ``{"$w":1,"$k":[...],"$s"?:[...],"$d":...}`` envelope back to standard JSON data.

    Non-envelope payloads pass through unchanged."""
    if not (
        isinstance(payload, dict)
        and payload.get("$w") == 1
        and isinstance(payload.get("$k"), list)
        and "$d" in payload
    ):
        return payload
    shapes: list[list[str]] = payload["$k"]
    raw_strings = payload.get("$s")
    strings: Optional[list[str]] = raw_strings if isinstance(raw_strings, list) else None

    def unwalk(v: Any) -> Any:
        if isinstance(v, list):
            if v and isinstance(v[0], str):
                tag = v[0]
                if tag == "~":
                    keys = shapes[v[1]]
                    return {keys[i]: unwalk(v[i + 2]) for i in range(len(keys))}
                if tag == "~r":
                    keys = shapes[v[1]]
                    return [{keys[i]: unwalk(row[i]) for i in range(len(keys))} for row in v[2:]]
                if tag == "~s" and strings is not None and len(v) == 2 and type(v[1]) is int:
                    return strings[v[1]]
                if tag == "~~":
                    return [unwalk(x) for x in v[1:]]
            return [unwalk(x) for x in v]
        if isinstance(v, dict):
            return {k: unwalk(val) for k, val in v.items()}
        return v

    return unwalk(payload["$d"])


def validate_batch_subpath(raw_target: str) -> Optional[tuple[str, str]]:
    """Validate and split a batch sub-request target into ``(path, query_string)``, or None."""
    if not raw_target or len(raw_target) > 1024:
        return None
    if any(ch in raw_target for ch in ("\r", "\n", "\x00", "\\")):
        return None
    if not raw_target.startswith("/api/") or "#" in raw_target:
        return None
    # The outer query has already been decoded. Decode the inner path exactly
    # once, as the ASGI server does, before applying any route exclusions.
    parts = urlsplit(raw_target)
    try:
        path = unquote(parts.path, errors="strict")
    except UnicodeDecodeError:
        return None
    if "\\" in path or any(ord(c) < 32 or ord(c) == 127 for c in path):
        return None
    if not path.startswith("/api/") or ".." in path:
        return None
    if path in _BATCH_FORBIDDEN_EXACT or path.endswith("/stream") or path.endswith("/order-import"):
        return None
    return path, parts.query


async def _dispatch_subrequest(
    app: Any,
    outer_scope: Mapping[str, Any],
    raw_target: str,
    if_none_match: Optional[str],
) -> dict[str, Any]:
    validated = validate_batch_subpath(raw_target)
    if validated is None:
        return {
            "path": raw_target,
            "status": 400,
            "body": {"error": {"code": "invalid_request", "message": "Invalid batch sub-path."}},
        }
    path, query = validated
    fwd_headers: list[tuple[bytes, bytes]] = [
        (k, v)
        for k, v in (outer_scope.get("headers") or ())
        if k.lower() in _BATCH_FORWARD_HEADERS
    ]
    fwd_headers.append((b"accept", b"application/json"))
    fwd_headers.append((b"accept-encoding", b"identity"))
    if if_none_match:
        fwd_headers.append((b"if-none-match", if_none_match.encode("latin-1", "ignore")))

    sub_scope: dict[str, Any] = {
        "type": "http",
        "asgi": outer_scope.get("asgi", {"version": "3.0", "spec_version": "2.3"}),
        "http_version": outer_scope.get("http_version", "1.1"),
        "method": "GET",
        "scheme": outer_scope.get("scheme", "http"),
        "root_path": outer_scope.get("root_path", ""),
        "path": path,
        "raw_path": raw_target.partition("?")[0].encode("utf-8"),
        "query_string": query.encode("utf-8"),
        "headers": fwd_headers,
        "client": outer_scope.get("client"),
        "server": outer_scope.get("server"),
        BATCH_SUB_SCOPE_KEY: True,
    }

    status_code = 500
    resp_headers: dict[bytes, bytes] = {}
    body_chunks: list[bytes] = []
    aborted_non_json = False

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code, aborted_non_json
        mtype = message.get("type")
        if mtype == "http.response.start":
            status_code = int(message.get("status", 200))
            for hk, hv in message.get("headers") or ():
                resp_headers[hk.lower()] = hv
            ct = resp_headers.get(b"content-type", b"").lower()
            if status_code not in (204, 304) and ct and not ct.startswith(b"application/json"):
                aborted_non_json = True
        elif mtype == "http.response.body" and not aborted_non_json:
            chunk = message.get("body") or b""
            if chunk:
                body_chunks.append(chunk)

    await app(sub_scope, receive, send)

    if aborted_non_json:
        return {
            "path": raw_target,
            "status": 406,
            "body": {"error": {"code": "invalid_request", "message": "Batch only serves JSON GET routes."}},
        }

    item: dict[str, Any] = {"path": raw_target, "status": status_code}
    etag_b = resp_headers.get(b"etag")
    if etag_b:
        item["etag"] = etag_b.decode("latin-1", "ignore")
    if status_code == 304:
        return item

    raw_body = b"".join(body_chunks) if len(body_chunks) > 1 else (body_chunks[0] if body_chunks else b"")
    if raw_body:
        try:
            item["body"] = _loads(raw_body)
        except Exception:  # noqa: BLE001
            item["body"] = None
    else:
        item["body"] = None
    return item


async def dispatch_batch(
    app: Any,
    outer_scope: Mapping[str, Any],
    paths: Sequence[str],
    etags_list: Sequence[str] = (),
    etags_map: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """Dispatch up to ``MAX_BATCH_ITEMS`` read-only JSON GET sub-requests concurrently."""
    tasks = []
    for idx, raw_target in enumerate(paths):
        inm: Optional[str] = None
        if etags_map and raw_target in etags_map:
            inm = str(etags_map[raw_target])
        elif idx < len(etags_list) and etags_list[idx]:
            inm = etags_list[idx]
        tasks.append(_dispatch_subrequest(app, outer_scope, raw_target, inm))
    items = await asyncio.gather(*tasks)
    return {"items": list(items)}


__all__ = [
    "BATCH_SUB_SCOPE_KEY",
    "MAX_BATCH_ITEMS",
    "WIRE_HEADER",
    "WIRE_HEADER_BYTES",
    "WIRE_MIN_BYTES",
    "WIRE_VERSION",
    "WIRE_VERSION_BYTES",
    "decode_wire_obj",
    "dispatch_batch",
    "encode_wire_bytes",
    "encode_wire_obj",
    "validate_batch_subpath",
]
