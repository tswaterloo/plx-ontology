"""The company's recurring workflows (``workflows.json``): one name for what a message, a
task, a prepared autopilot item or a person's real action is about, so the replay
(``operating.autopilot_replay``) scores each workflow of each role and the live engine
switches each one on only after it passed.

A message's workflow is its WORK TYPE, read by a model (``operating.work_types``: one reading per
message, the ``workflows`` entries' meanings are the model's vocabulary); no keyword, pattern or
priority order decides it. ``classify(handle)`` returns it, or the file's ``unread`` name
(``unclassified``) for a message no model has labelled (counted in ``work_types.status()``).
``of_item`` names a prepared item's workflow: its autopilot's when that autopilot has one, else the
record it is about, else its event's message's work type. A file whose tables name an unknown
workflow is refused (``WorkflowsInvalid``).
"""

from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path
from typing import Any, Mapping

FILE = Path(__file__).with_name("workflows.json")


class WorkflowsInvalid(ValueError):
    pass


@lru_cache(maxsize=4)
def load(path: str | None = None) -> dict[str, Any]:
    raw = json.loads(Path(path or FILE).read_text(encoding="utf-8"))
    if raw.get("schema") != "plx-workflows/v2":
        raise WorkflowsInvalid("schema")
    names = set()
    for w in raw["workflows"]:
        if set(w) != {"id", "label", "means"} or not all(str(w[k]).strip() for k in w):
            raise WorkflowsInvalid(f"workflow {w.get('id')}")
        if w["id"] in names:
            raise WorkflowsInvalid(f"workflow {w['id']} twice")
        names.add(w["id"])
    if set(raw["fallback"].values()) - names:
        raise WorkflowsInvalid("fallback")
    if not str(raw.get("unread") or "").strip():
        raise WorkflowsInvalid("unread")
    names.add(raw["unread"])
    # workflows a system event names (no words to read: an MC question asked of a person)
    names |= {str(n) for n in raw.get("system_workflows") or ()}
    if set(raw.get("scored_by_records") or ()) - names:
        raise WorkflowsInvalid("scored_by_records")
    for table in ("autopilot_workflow", "record_workflow"):
        if set(raw[table].values()) - names:
            raise WorkflowsInvalid(table)
    return {**raw, "names": frozenset(names)}


def names() -> frozenset[str]:
    return load()["names"]


def label(workflow: str) -> str:
    """The workflow's plain name (``workflows.json`` ``label``); a system workflow's id in words."""
    for w in load()["workflows"]:
        if w["id"] == workflow:
            return w["label"]
    return str(workflow or "").replace("_", " ")


def classify(handle: str) -> str:
    """The message's work type (``operating.work_types``), or ``unread`` when it has none."""
    from operating import work_types
    return work_types.of_handle(handle) or load()["unread"]


def of_item(autopilot: str, event: Mapping[str, Any]) -> str:
    spec = load()
    if autopilot in spec["autopilot_workflow"]:
        return spec["autopilot_workflow"][autopilot]
    otype = str(event.get("object_type") or "")
    if otype in spec["record_workflow"]:
        return spec["record_workflow"][otype]
    handles = [str(h) for h in (event.get("handles") or ()) if h]
    return classify(handles[0] if handles else "")
