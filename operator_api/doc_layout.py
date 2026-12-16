"""A document the person may read, opened for a file build (``_opened``): a ``file:`` (their
own upload or made file), ``sharepoint://`` or mail-attachment handle, through the same door
as ``plx.read_document`` (``doc_read_tool._open``: the reader's own access, then the people
exclusion over its whole text), for ``plx.build_file`` to read or match exactly. The company's
own sent quotations are read by the Ask itself (``plx.search``, ``plx.read_document``), never
parsed into a layout here; a company default layout opens by its ``layout:<id>`` handle as
its kept document does for that reader (``layout_choices``).

Evidence: isolated-fixture (``operator_api/tests/test_file_build.py``)."""
from __future__ import annotations

from typing import Any, Mapping


# ---- a document opened as the person ------------------------------------------------------

class Unopened(Exception):
    """The reference is not read: ``result`` is the error the model gets."""

    def __init__(self, result: Mapping[str, Any]) -> None:
        said = result.get("error") if isinstance(result.get("error"), Mapping) else {}
        self.code, self.message = str(said.get("code") or ""), str(said.get("message") or "")
        super().__init__(self.message or self.code)
        self.result = dict(result)


def _opened(backend: Any, reader: Any, handle: str, *, text: bool = True
            ) -> tuple[str, bytes]:
    """(name, bytes) of the reference through ``plx.read_document``'s door, its whole text
    screened by the people exclusion; Unopened with why otherwise. ``text=False``: the
    bytes only, never decoded to text (a file to be looked at: a picture has none)."""
    from operating import doc_read
    from . import doc_read_tool as drt
    try:
        guard = backend._instruct_guard()
    except Exception:  # noqa: BLE001 - undecidable: nothing read, said
        guard = None
    if guard is None or getattr(guard, "unavailable", "absent"):
        raise Unopened(drt._error("not_ready", "Documents can't be read right now: the list "
                                  "of people whose data stays out is not loaded."))
    from . import layout_choices
    if handle.startswith(layout_choices.HANDLE):
        # the company's default layout: its kept document, opened through THIS reader's own
        # door now (``layout_choices.open_default``); a refusal names nothing of it
        got = layout_choices.open_default(backend, reader, handle)
    else:
        got = drt._open(backend, reader, handle)
    if isinstance(got, dict):
        raise Unopened(got)
    name, data = got
    if name.endswith(drt.CAPTURED_SUFFIX):
        raise Unopened(drt._error("not_readable", "Only the text of that document is kept "
                                  "here, not its original: the file itself can't be given. "
                                  "Use another document or ask for the file."))
    if not text:
        return name, data
    try:
        doc_read.read(name, data, ocr=False)
    except doc_read.Unread as why:
        raise Unopened(drt._error("unreadable", str(why))) from None
    return name, data


__all__ = ["Unopened"]
