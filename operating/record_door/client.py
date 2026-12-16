"""The API's side of the record door: one batched call per page or Ask read.

``DoorClient.open`` takes the sealed cells a page or a tool read holds (``Cell``: where the
value lives, its row's access label, the stored sealed text), attaches the wrapped key records
their headers name (from the box's key table: the door has no database), sends them in one
request (several only past ``door.MAX_ITEMS`` values or ``MAX_REQUEST_BYTES``, each a full
request: a Lambda URL carries 6 MB at most), and answers per
cell: the opened text, ``WITHHELD`` (the door decided this reader may not open it) or an
``Unreadable`` with the door's reason. A refusal of the whole call (frozen, stopped, token
refused, the door unreachable) raises ``DoorRefused`` with its code: a caller shows that, it
never shows the cell as empty.

Transports: ``InProcess`` (the door in this process: the local mode with the interim key,
and the tests) and ``FunctionUrl`` (the Lambda's function URL with IAM auth, SigV4 signed with
the box's instance role through the pinned AWS sender).
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import json
from typing import Any, Mapping, Optional, Sequence, Union

from operating.crypto.envelope import AccessLabel, parse_header
from operating.crypto.errors import CryptoError, ProviderError
from operating.record_door.door import MAX_ITEMS

# a Lambda function URL carries at most 6 MB each way: a request is split so its blobs (base64,
# a third larger) and the answer stay under this many bytes of values
MAX_REQUEST_BYTES = 4 << 20


class DoorRefused(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


@dataclass(frozen=True)
class Cell:
    ref: str
    table: str
    column: str
    row: str
    label: AccessLabel
    blob: bytes


@dataclass(frozen=True)
class Unreadable:
    reason: str


WITHHELD = object()
Result = Union[str, object, Unreadable]


class InProcess:
    def __init__(self, door: Any, caller: str):
        self.door, self.caller = door, caller

    def call(self, request: Mapping[str, Any]) -> dict[str, Any]:
        return self.door.handle(json.loads(json.dumps(request)), self.caller)


class FunctionUrl:
    def __init__(self, url: str, region: str, credentials: Any, timeout: float = 10.0):
        self.url, self.region, self.credentials, self.timeout = url, region, credentials, timeout

    def call(self, request: Mapping[str, Any]) -> dict[str, Any]:
        from operating.record_door.aws import function_url_post
        body = json.dumps(request, separators=(",", ":")).encode("utf-8")
        try:
            status, reply = function_url_post(self.url, body, self.region, self.credentials,
                                              timeout=self.timeout)
        except (OSError, ProviderError) as error:
            raise DoorRefused("door_unreachable", type(error).__name__) from None
        try:
            answer = json.loads(reply)
        except ValueError:
            raise DoorRefused("door_bad_reply", f"HTTP {status}") from None
        if not isinstance(answer, dict):
            raise DoorRefused("door_bad_reply", f"HTTP {status}")
        return answer


class DoorClient:
    def __init__(self, transport: Any, keys: Any):
        self.transport, self.keys = transport, keys

    def _send(self, request: Mapping[str, Any]) -> dict[str, Any]:
        answer = self.transport.call(request)
        if not answer.get("ok"):
            raise DoorRefused(str(answer.get("error") or "refused"),
                              str(answer.get("message") or ""))
        return answer

    def call(self, op: str, identity: Mapping[str, Any], **fields: Any) -> dict[str, Any]:
        """A non-opening op (``issue_grant``, ``lift``, ``stop``, ``resume``, ``status``)."""
        return self._send({"op": op, **dict(identity), **fields})

    def open(self, who: Mapping[str, Any], cells: Sequence[Cell], *, purpose: str,
             why: Any = None, grant: Optional[str] = None) -> dict[str, Result]:
        """{ref: text | WITHHELD | Unreadable} for every cell (each ref once). ``who``: the
        person's ``{"token": ...}`` (or, local mode only, ``{"session": ...}``), or ``{}`` for
        a job (the transport's identity)."""
        out: dict[str, Result] = {}
        self.requests = 0
        if not cells:
            return out
        if len({c.ref for c in cells}) != len(cells):
            raise ValueError("every cell has its own ref")
        headers: dict[str, bytes] = {}
        for cell in cells:
            try:
                headers[cell.ref] = parse_header(cell.blob).dek_id
            except CryptoError as error:
                out[cell.ref] = Unreadable(type(error).__name__)
        records = self.keys.many(list(set(headers.values())))
        send = [c for c in cells if c.ref in headers and headers[c.ref] in records]
        for c in cells:
            if c.ref in headers and headers[c.ref] not in records:
                out[c.ref] = Unreadable("no_key_record")
        parts, part, size = [], [], 0
        for c in send:
            if part and (len(part) >= MAX_ITEMS or size + len(c.blob) > MAX_REQUEST_BYTES):
                parts.append(part)
                part, size = [], 0
            part.append(c)
            size += len(c.blob)
        if part:
            parts.append(part)
        self.requests = len(parts)
        for part in parts:
            used = {headers[c.ref] for c in part}
            request = {
                "op": "open_restricted" if grant else "open", **dict(who),
                "purpose": purpose, "why": why,
                "keys": {d.hex(): {"kek": r.kek_id, "class": r.data_class.value,
                                   "scope": r.scope, "period": r.period,
                                   "wrapped": base64.b64encode(r.wrapped).decode("ascii")}
                         for d, r in records.items() if d in used},
                "items": [{"ref": c.ref, "table": c.table, "column": c.column, "row": c.row,
                           "label": {"class": c.label.access_class, "handle": c.label.handle},
                           "blob": base64.b64encode(c.blob).decode("ascii")} for c in part]}
            if grant:
                request["grant"] = grant
            answer = self._send(request)
            for ref, value in (answer.get("values") or {}).items():
                out[ref] = base64.b64decode(value).decode("utf-8")
            for ref in answer.get("withheld") or ():
                out[ref] = WITHHELD
            for ref, reason in (answer.get("unreadable") or {}).items():
                out[ref] = Unreadable(str(reason))
        missing = [c.ref for c in cells if c.ref not in out]
        if missing:
            raise DoorRefused("door_incomplete", f"{len(missing)} cells had no answer")
        return out
