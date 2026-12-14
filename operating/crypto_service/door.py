"""The person's permissions at the decrypt door: the existing permission door's decision
(``operating.pg.door.reader_scope``, held per reader by ``operator_api.doors.Doors``), read the
same way the guarded views read it, applied per row before any value is opened.

A row is opened for a reader only when its ``access_class`` is one the door holds outright
(``plx.classes``), or a document-resolved class it holds (``plx.dclasses``) for a handle that
is not hidden (``plx.d_hidden``). A row with no class, an unreadable door or a person without
a door: refused (fail closed). A full reader holds every class by the
door's own decision; nothing here widens it.

``PermissionSource`` is where the decided door comes from. ``StaticDoors`` (a file of decided
doors per person, the benchmark and the tests) and ``CallableDoors`` (any function from a person
to a decided door: the API process's ``Doors`` today, the service deciding doors itself with
its own read-only role next) are the two. Residual, stated: until the service decides doors
itself, the door is decided by the API's code, so a compromised API could hand a wider door.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any, Callable, Mapping, Optional, Protocol

from operating.crypto.errors import AccessDenied

_INTS = re.compile(r"^\{([0-9,\s]*)\}$")


@dataclass(frozen=True)
class ReaderScope:
    classes: frozenset
    dclasses: frozenset
    hidden: frozenset
    full: bool = False

    def may_open(self, access_class: Optional[int], handle: Optional[str]) -> bool:
        if access_class is None:
            return False
        if access_class in self.classes:
            return True
        return access_class in self.dclasses and handle is not None and handle not in self.hidden


def _int_array(text: Any) -> frozenset:
    match = _INTS.match(str(text or ""))
    if match is None:
        raise AccessDenied("door setting is not an integer array")
    return frozenset(int(x) for x in match.group(1).replace(" ", "").split(",") if x)


def _text_array(text: Any) -> frozenset:
    body = str(text or "{}")
    if not (body.startswith("{") and body.endswith("}")):
        raise AccessDenied("door setting is not an array")
    out, cur, quoted, i = [], "", False, 1
    while i < len(body) - 1:
        ch = body[i]
        if quoted and ch == "\\":
            i += 1
            cur += body[i]
        elif ch == '"':
            quoted = not quoted
        elif ch == "," and not quoted:
            out.append(cur)
            cur = ""
        else:
            cur += ch
        i += 1
    if cur or out:
        out.append(cur)
    return frozenset(out)


def from_decided(decided: Mapping[str, Any], *, full: bool = False) -> ReaderScope:
    """The scope of one decided door (``door.reader_scope``'s answer)."""
    settings = decided.get("settings") if isinstance(decided, Mapping) else None
    if not isinstance(settings, Mapping) or "plx.classes" not in settings:
        raise AccessDenied("not a decided door")
    return ReaderScope(_int_array(settings["plx.classes"]),
                       _int_array(settings.get("plx.dclasses", "{}")),
                       _text_array(settings.get("plx.d_hidden", "{}")), full)


class PermissionSource(Protocol):
    def scope_for(self, oid: str) -> ReaderScope:
        """The person's scope now; ``AccessDenied`` when it cannot be decided."""


class StaticDoors:
    """``{"<oid>": {"door": <decided door>, "full": bool}}`` from a file."""

    def __init__(self, data: Mapping[str, Any]):
        self._scopes = {oid: from_decided(v["door"], full=bool(v.get("full")))
                        for oid, v in data.items()}

    @classmethod
    def from_file(cls, path: Path) -> "StaticDoors":
        return cls(json.loads(Path(path).read_text("utf-8")))

    def scope_for(self, oid: str) -> ReaderScope:
        scope = self._scopes.get(oid)
        if scope is None:
            raise AccessDenied("no door for this person")
        return scope


class CallableDoors:
    def __init__(self, decide: Callable[[str], Optional[tuple[Mapping[str, Any], bool]]]):
        self._decide = decide

    def scope_for(self, oid: str) -> ReaderScope:
        got = self._decide(oid)
        if not got:
            raise AccessDenied("the person's door could not be decided")
        return from_decided(got[0], full=bool(got[1]))
