"""What the captures read of the two excluded people (owner 2026-12-13, "don't keep any
mail out", applied to mail, Teams chats and meetings alike): everything, always.

``capture_guard`` is the guard of every mail, Teams and meetings capture
(``graph_read.build_graph(capture=...)``): their mailboxes, calendars and chats are opened,
enumerated and kept like anyone's, and no message, chat message, meeting or transcript is
dropped or held back for who sent, received, attended or took part in it, nor for a
participant the guard cannot decide. Who may read what was captured is decided after
capture by the normal permission model: a person their own mail and the chats and meetings
they are in, full readers all of it; an excluded person's own mailbox and calendar stay the
owner's (``operating.pg.people_excluded`` ``own_unit``). Their own
content stays out of tuning, evaluation and learning (``operating.excluded_people.
tuning_barred``). Until 2026-12-14 Teams and meetings included the people only where
``PLX_CAPTURE_PEOPLE`` was ``include``; that switch is gone.

``IncludingExclusion`` is the including guard: the same ID list (``PeopleExclusion``), bound
and recorded as before (the tenant listing keeps the excluded people's addresses offline,
``tenant_withheld_rows``, for the people set), but it excludes no one: ``is_excluded`` is
False for every identity once the list loads, so ``refuse`` and ``excluded`` never refuse or
drop. A list that does not load still fails closed (``require``). A OneDrive stays refused
(``refuse_onedrive_path`` reads the list itself): the people set does not decide SharePoint
items, so nothing of a OneDrive may be captured where a full reader could read it. Every
other Graph reader (live reads, the org and SharePoint captures) keeps the plain guard, which
decides only whose mailbox or OneDrive may be opened."""
from __future__ import annotations

from typing import Any, Mapping

from .people_exclusion import PeopleExclusion


class IncludingExclusion(PeopleExclusion):
    """A ``PeopleExclusion`` that excludes no one from a capture (module docstring)."""

    def is_excluded(self, value: Any) -> bool:
        self.require()
        return False


def capture_guard(environ: Mapping[str, str]) -> PeopleExclusion:
    """The guard every mail, Teams and meetings capture reads with: ``IncludingExclusion``
    (owner 2026-12-13)."""
    return IncludingExclusion.from_env(environ)
