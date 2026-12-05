"""The content key of a document record (``plx.around``'s object refs): the identifier that is
the record's own content, not a business number, so a page lists the same file or message
held in two places (two mailboxes, two mails attaching one PDF) once."""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable, Sequence

# the identifier kinds that name a document's own content: a file's bytes (content_sha256) and
# a mail message's own id (internet_message_id), each its type's declared identity key
# (Attachment, SharePointFile, ContainerMember, Email)
CONTENT_KINDS = ("content_sha256", "internet_message_id")

log = logging.getLogger(__name__)

# a content key is built by the Workbench, never copied from a source: a mail's message id is
# sender-controlled text, so only these characters survive (no space, so no phrase) and 200 at most
_KEY_DROP = re.compile(r"[^A-Za-z0-9._@<>+=-]")
KEY_MAX = 200


def key_value(raw: Any) -> str:
    """``raw`` reduced to the characters a content key may carry; '' when none remain."""
    return _KEY_DROP.sub("", str(raw or ""))[:KEY_MAX]


def content_keys(conn: Any, scope: Any, ids: Sequence[str],
                 check: Callable[[Any], int] | None) -> dict[str, str]:
    """object id -> the key of the content it holds, read as the display's identifiers are
    (live at the scope's time, the reader's markings, the call's item gate: in SQL, or
    ``check`` on each row's handle when the gate is known in Python)."""
    from operating.ontology_tools_traverse import _all_pass, _item_gate_sql, _live
    if not ids:
        return {}
    gate = None if check is not None else scope.gate
    gated = "" if gate is None else f"AND {_item_gate_sql(gate, 'i.l1_handle')} "
    out: dict[str, str] = {}
    for row in conn.execute(
            "SELECT i.object_id, i.identifier_kind, i.normalized, i.l1_handle FROM "
            "identifiers i WHERE i.object_id IN (SELECT value FROM json_each(:ids)) AND "
            "i.identifier_kind IN (SELECT value FROM json_each(:kinds)) AND "
            f"{_live('i')} AND i.markings IN (SELECT value FROM json_each(:marks)) "
            f"{gated}ORDER BY i.object_id, i.identifier_kind, i.normalized",
            scope.params(ids=json.dumps(sorted(set(ids))), kinds=json.dumps(list(CONTENT_KINDS)))):
        if row["normalized"] and (check is None or _all_pass(check, [row["l1_handle"]])):
            value = key_value(row["normalized"])
            if not value:
                log.info("content key of %s has no usable characters: left out", row["object_id"])
                continue
            out.setdefault(row["object_id"], f"{row['identifier_kind']}:{value}")
    return out
