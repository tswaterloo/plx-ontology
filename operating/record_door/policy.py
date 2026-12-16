"""Who may open what at the record door, from signed inputs only.

The door never takes a reader scope from its caller (the v2 service did, from the API: a
compromised API could hand it a wider door). It decides itself from:

* the person's Entra access token (checked by the door: ``tokens.Validator``), and in it the
  app ROLES Entra assigned the person (``roles`` claim; app roles are assigned to Entra groups,
  so group membership decides them, and unlike a ``groups`` claim they never overflow into a
  Graph lookup the door, without internet, could not make);
* the row's access label (``AccessLabel(access_class, handle)``), which is bound into the
  ciphertext's associated data (envelope v2), so a label changed in the database makes the
  value fail to open: the caller cannot claim a row's label;
* this policy file, shipped inside the door's code package (Lambda code signing: a change is
  a signed release and, by SCP, a two-person change).

Rules (who decides: a fixed PERMISSION rule, ``tools/decision-rules.json`` class permission):

* a label whose handle is ``person:<oid>`` (a person's own Ask history, kept answers, notes)
  opens for that person, and for a holder of a ``full_roles`` role (A full
  reader reads everyone's history, as ``operator_api.ask_history`` does today);
* a label with an integer ``access_class`` opens for a holder of a role ``class_roles`` lists
  for that class, or of a ``full_roles`` role;
* anything else (no class and no person, an unknown handle form, a class no role lists):
  refused. Restricted (K2) values additionally need a grant (``door``), whatever the role.

A background job (Assist's summary builder, the search service loading its index) is a named
job: the IAM role it calls with (in AWS) or its configured identity (locally), the data
classes it may open, and its own budget. There is no identity that reads everything.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any, Mapping, Optional

from operating.crypto.classes import DataClass
from operating.crypto.envelope import AccessLabel

PERSON_PREFIX = "person:"


class PolicyError(ValueError):
    """A policy file that is not the shape below (the door refuses to start)."""


@dataclass(frozen=True)
class Job:
    name: str
    classes: frozenset          # DataClass values it may open
    restricted: bool = False    # never true today: no job opens payroll/HR/legal


@dataclass(frozen=True)
class Policy:
    columns: Mapping[tuple, DataClass]          # (table, column) -> its data class
    full_roles: frozenset
    class_roles: Mapping[int, frozenset]
    lifters: Mapping[str, str]                  # oid -> name: may lift a freeze or the stop
    grant_issuers: Mapping[str, str]            # oid -> name: may grant Restricted access
    grant_max_hours: float
    api_callers: frozenset                      # caller identities that carry person tokens
    jobs: Mapping[str, Job] = field(default_factory=dict)   # caller identity -> job

    def column_class(self, table: str, column: str) -> Optional[DataClass]:
        return self.columns.get((table, column))

    def person_may_open(self, oid: str, roles: frozenset, label: AccessLabel) -> bool:
        if not oid:
            return False
        full = bool(roles & self.full_roles)
        handle = label.handle
        if isinstance(handle, str) and handle.startswith(PERSON_PREFIX):
            owner = handle[len(PERSON_PREFIX):]
            return bool(owner) and (owner == oid or full)
        if label.access_class is None:
            return False
        if full:
            return True
        return bool(roles & self.class_roles.get(label.access_class, frozenset()))

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "Policy":
        try:
            columns = {}
            for entry in data["columns"]:
                columns[(str(entry["table"]), str(entry["column"]))] = DataClass(entry["class"])
            class_roles = {int(k): frozenset(str(r) for r in v)
                           for k, v in (data.get("class_roles") or {}).items()}
            jobs = {str(ident): Job(str(j["name"]), frozenset(DataClass(c).value
                                                              for c in j["classes"]))
                    for ident, j in (data.get("jobs") or {}).items()}
            if any(DataClass.RESTRICTED.value in j.classes for j in jobs.values()):
                raise PolicyError("no job opens Restricted values")
            hours = float(data.get("grant_max_hours", 8))
            if not 0 < hours <= 24:
                raise PolicyError("grant_max_hours is more than 0 and at most 24")
            return cls(columns=columns,
                       full_roles=frozenset(str(r) for r in data.get("full_roles") or ()),
                       class_roles=class_roles,
                       lifters={str(k): str(v) for k, v in (data.get("lifters") or {}).items()},
                       grant_issuers={str(k): str(v)
                                      for k, v in (data.get("grant_issuers") or {}).items()},
                       grant_max_hours=hours,
                       api_callers=frozenset(str(c) for c in data.get("api_callers") or ()),
                       jobs=jobs)
        except PolicyError:
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise PolicyError(f"door policy: {type(error).__name__}: {error}") from None

    @classmethod
    def load(cls, path: Path) -> "Policy":
        return cls.from_json(json.loads(Path(path).read_text("utf-8")))


# The company's shared notes (the data notebook): one access class, opened for the roles the
# policy's ``class_roles`` lists for it (every signed-in staff role). Finer rules (a note's
# markings, the records it cites) stay the notebook's own, applied after opening, as today.
COMPANY_NOTES_CLASS = 0


def company_label(kind: str) -> AccessLabel:
    return AccessLabel(COMPANY_NOTES_CLASS, f"company:{kind}")


def person_label(oid: str) -> AccessLabel:
    """The label of a row that is one person's own (their Ask history, kept answers, notes)."""
    if not isinstance(oid, str) or not oid.strip():
        raise ValueError("a person's row needs the person's directory id")
    return AccessLabel(None, PERSON_PREFIX + oid)
