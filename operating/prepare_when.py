"""When Assist's expensive preparation runs: when a person opens the item, never ahead.

A reply draft, an act plan, the
options of a question, a prepared session or a job's proposals are built when a person opens the
item (``POST /api/autopilot/items/{id}/draft`` -> ``operating.assist_worker``) and kept until a
newer message arrives; nothing runs a model on an item no one has opened. Reading and
classifying messages (the Haiku readings), placement and ranking and the choice of who an item
is for stay in the background: they are cheap and the Needs-you list needs them.

``PLX_ASSIST_PREPARE_AHEAD=1`` brings the old preparation ahead of time back for a replay or a
measurement; no unit sets it. This is the one definition every background preparer asks
(``autopilot._process``, ``reply_drafts.cli``, ``assist_prepared.main``); a preparer that skips
says ``prepares_on_open`` (typed, counted), never a silent nothing.
"""
from __future__ import annotations

import os
from typing import Mapping, Optional

AHEAD_ENV = "PLX_ASSIST_PREPARE_AHEAD"
SKIPPED = "prepares_on_open"      # the typed reason a background preparer leaves an item for open-time


def ahead(environ: Optional[Mapping[str, str]] = None) -> bool:
    """True only when ``PLX_ASSIST_PREPARE_AHEAD`` is an explicit yes; unset or anything else:
    prepared on open."""
    env = os.environ if environ is None else environ
    return str(env.get(AHEAD_ENV) or "").strip().lower() in ("1", "true", "yes", "on")
