"""``plx.live``: a source system itself, read now, when its capture lags (permissions are the only difference).

Served to the Ask's workspace only (``operating.ask_shell``: ``plx-live`` and python's
``plx.live``), as the session's person, on the session host, with the source's own GET-only
client and its read credentials, which the host holds and the sandbox never sees (its
environment is empty; nothing here prints or logs a key):

* ``{"source": "portal", "relation": R, "where": [...], "after": cursor}``: the Portal
  reporting API's rows of ``R`` now (``integrations.workbench_read_api``, one keyset page of
  ``PORTAL_PAGE`` rows a call, ``next`` continues it until the relation ends: every row is
  reachable), each row through the same door as its captured copy (``source_rows.Door``: the
  relation's class, its markings for this person, the people rule by the row's citation);
* ``{"read": "<handle>"}``: one record as its source holds it now (``CaseRuntime.read_live``:
  mail and SharePoint live, BC, Teams and Mission Control from their captures, said), through
  the runtime's item gates;
* ``{"source": "mail" | "sharepoint" | "bc", ...}``: the source's own listing
  (``CaseRuntime.list_live``: a mailbox folder, a drive folder, a BC entity set), through the
  same gates, with the source's own completeness (``completeness.truncated``: more exist than
  its one page);
* Mission Control has no GET-only live client: a call for it is refused, said (its capture is
  read with ``plx-source``).

A source this host holds no read access to answers ``source_not_configured`` by name, never
an empty result. Evidence: isolated-fixture / injected-transport only; live-unverified
(live check ``ask_shell.live_reads``)."""
from __future__ import annotations

import json
import logging
import os
import threading
from typing import Any, Callable, Mapping, Optional

from operating import source_rows

LOG = logging.getLogger("operating.source_live")

TOOL_NAME = "plx.live"
TOOL_NAMES = (TOOL_NAME,)
PORTAL_PAGE = 1000
# the Portal reporting API's address and the name of its read key in the host's environment
PORTAL_URL_ENV, PORTAL_KEY_ENV = "PLX_WORKBENCH_API_URL", "PLX_WORKBENCH_API_KEY"
LISTED = {"mail": ("mailbox", "folder", "received_since", "limit"),
          "sharepoint": ("drive_id", "path", "limit"),
          "bc": ("company_id", "entity_set", "equals", "limit")}
SOURCES = ("portal", *LISTED, "mc")

DESCRIPTION = (
    "A source system read now (when its capture lags), GET-only, as this person: "
    "{\"source\": \"portal\", \"relation\": R, \"where\": [[column, op, value]], \"after\": "
    "next} (the Portal reporting API's rows, through the same door as the captured copy); "
    "{\"read\": \"<handle>\"} (one record as its source holds it now); {\"source\": "
    "\"mail\"|\"sharepoint\"|\"bc\", ...} (the source's own listing).")
INPUT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "source": {"type": "string", "enum": list(SOURCES)},
        "relation": {"type": "string"}, "where": {"type": "array"},
        "after": {"type": "string"}, "read": {"type": "string"},
        "mailbox": {"type": "string"}, "folder": {"type": "string"},
        "received_since": {"type": "string"}, "drive_id": {"type": "string"},
        "path": {"type": "string"}, "company_id": {"type": "string"},
        "entity_set": {"type": "string"}, "equals": {"type": "array"},
        "limit": {"type": "integer", "minimum": 1},
    },
}
TOOL = {"name": TOOL_NAME, "description": DESCRIPTION, "inputSchema": INPUT_SCHEMA,
        "annotations": {"readOnlyHint": True}}


class _Portal:
    """The Portal reporting API's GET-only client (built from the host's environment on first
    use) and its relation catalog, read once per process (each relation's approved columns
    and key)."""

    def __init__(self, environ: Mapping[str, str]) -> None:
        from integrations.workbench_read_api import WorkbenchReadApiClient
        url, key = environ.get(PORTAL_URL_ENV), environ.get(PORTAL_KEY_ENV)
        if not url or not key:
            raise source_rows.Refused("source_not_configured", "this host holds no Portal "
                                      "reporting API read access (its address or key is not "
                                      "set here)")
        self.client = WorkbenchReadApiClient(url, key)
        self._catalog: Optional[dict[str, Any]] = None
        self._lock = threading.Lock()

    def entry(self, relation: str) -> Mapping[str, Any]:
        with self._lock:
            if self._catalog is None:
                self._catalog = self.client.relations()
            got = self._catalog.get(relation)
        if got is None:
            raise source_rows.Refused("unknown_relation", f"the Portal reporting API serves no "
                                      f"{relation}")
        return got


_PORTALS: dict[str, _Portal] = {}
_PORTALS_LOCK = threading.Lock()


def _portal(environ: Mapping[str, str]) -> _Portal:
    key = (environ.get(PORTAL_URL_ENV) or "") + "\n" + str(len(environ.get(PORTAL_KEY_ENV) or ""))
    with _PORTALS_LOCK:
        got = _PORTALS.get(key)
        if got is None:
            got = _PORTALS[key] = _Portal(environ)
        return got


def portal_rows(door: source_rows.Door, relation: str, where: Any, after: Any,
                portal: _Portal) -> dict[str, Any]:
    """One page of ``relation`` read now, each row as this door lets its person see it."""
    from integrations.source_mirror import make_citation
    clauses = source_rows.check_where(where)
    if not isinstance(relation, str) or not relation.strip():
        raise source_rows.Refused("invalid_relation", "relation names one Portal relation")
    status, why = door.relation(source_rows.PORTAL, relation, f"api:{relation}")
    if status == source_rows.REFUSED:
        raise source_rows.Refused("refused", f"{relation}: {why}")
    if after is not None and not isinstance(after, str):
        raise source_rows.Refused("invalid_after", "after is an earlier page's next")
    entry = portal.entry(relation)
    page = portal.client.read_page(relation, entry, columns=list(entry["columns"]),
                                   cursor=after, page_size=PORTAL_PAGE)
    rows, withheld_rows, withheld_cols = [], 0, set()
    for row in page["rows"]:
        key = {k: row[k] for k in entry["key"]}
        handle = make_citation(relation, key, 0)
        shown, hidden = door.row(source_rows.PORTAL, relation, handle, row)
        if shown is None:
            withheld_rows += 1
            continue
        if not source_rows._matches(shown, clauses):
            continue
        withheld_cols.update(hidden)
        rows.append({**shown, "@key": key, "@withheld": sorted(hidden)})
    return {"system": "Portal reporting API (live)", "relation": relation, "rows": rows,
            "read": len(page["rows"]), "rows_withheld": withheld_rows,
            "columns_withheld": sorted(withheld_cols), "access": status, "why": why,
            "next": page["next_cursor"]}


def call(runtime: Any, door_of: Callable[[], source_rows.Door], actor: Any,
         arguments: Mapping[str, Any], environ: Mapping[str, str] = os.environ
         ) -> dict[str, Any]:
    """One ``plx.live`` call (``INPUT_SCHEMA``); a refusal is an ``error`` said by name."""
    args = dict(arguments or {})
    try:
        unknown = sorted(set(args) - set(INPUT_SCHEMA["properties"]))
        if unknown:
            raise source_rows.Refused("invalid_request", "unknown argument(s): "
                                      + ", ".join(unknown))
        if "read" in args:
            if set(args) - {"read"}:
                raise source_rows.Refused("invalid_request", "read goes alone")
            return runtime.read_live(str(args["read"]), actor)
        source = args.pop("source", None)
        if source == "portal":
            if set(args) - {"relation", "where", "after"}:
                raise source_rows.Refused("invalid_request", "portal takes relation, where, "
                                          "after")
            return portal_rows(door_of(), args.get("relation"), args.get("where"),
                               args.get("after"), _portal(environ))
        if source == "mc":
            raise source_rows.Refused("no_live_client", "Mission Control has no GET-only live "
                                      "client; its capture is read with plx-source "
                                      "(mc-capture/mission_control)")
        if source in LISTED:
            extra = sorted(set(args) - set(LISTED[source]))
            if extra:
                raise source_rows.Refused("invalid_request", f"{source} takes "
                                          + ", ".join(LISTED[source]))
            return runtime.list_live(actor, source, **args)
        raise source_rows.Refused("invalid_request", "source is one of " + ", ".join(SOURCES)
                                  + ", or read a handle")
    except source_rows.Refused as exc:
        return {"error": {"code": exc.code, "message": exc.message}}
    except Exception as exc:  # noqa: BLE001 - a source that failed is said by type, never empty
        from integrations.live_source_guard import SourceUnavailable
        from operating.case_runtime import LiveSourceNotConfigured
        code = ("source_not_configured" if isinstance(exc, LiveSourceNotConfigured) else
                "source_unavailable" if isinstance(exc, SourceUnavailable) else
                "live_read_failed")
        LOG.warning(json.dumps({"source_live_failed": code, "kind": type(exc).__name__}))
        return {"error": {"code": code, "message": type(exc).__name__}}


def register(table: dict[str, dict[str, Any]], tools: Any, runtime: Any) -> None:
    """``plx.live`` on a host tool table (internal: the workspace's broker calls it, as the
    session's person, under the policy the host set on ``tools`` for the call)."""
    from ontology import raw_markings
    if TOOL_NAME in table:
        raise ValueError(f"tool already registered: {TOOL_NAME}")
    state_dir = getattr(runtime, "state_dir", None)

    def handler(arguments: Any, actor: Any) -> dict[str, Any]:
        if runtime is None or state_dir is None:
            return {"error": {"code": "not_ready", "message": "this host reads no state"}}

        def door() -> source_rows.Door:
            return source_rows.door_for(tools.policy, actor, state_dir,
                                        raw_markings.state_dirs_of(runtime))
        return call(runtime, door, actor, arguments if isinstance(arguments, Mapping) else {})
    table[TOOL_NAME] = dict(TOOL, handler=handler)


def main(argv: Optional[list] = None) -> int:
    """``python3 -m operating.source_live check --relation R``: the live check's one read
    (live check ``ask_shell.live_reads``): one Portal page of ``R`` through the
    GET-only client, counts only (never a value or the key)."""
    import argparse
    parser = argparse.ArgumentParser(prog="python3 -m operating.source_live")
    sub = parser.add_subparsers(dest="cmd", required=True)
    check = sub.add_parser("check")
    check.add_argument("--relation", required=True)
    args = parser.parse_args(argv)
    try:
        portal = _portal(os.environ)
        entry = portal.entry(args.relation)
        page = portal.client.read_page(args.relation, entry, columns=list(entry["columns"]),
                                       page_size=PORTAL_PAGE)
    except source_rows.Refused as exc:
        print(json.dumps({"schema": "plx-live-check/v1", "error": exc.code}))
        return 1
    print(json.dumps({"schema": "plx-live-check/v1", "relation": args.relation,
                      "rows": len(page["rows"]), "more": page["next_cursor"] is not None}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["DESCRIPTION", "INPUT_SCHEMA", "LISTED", "SOURCES", "TOOL", "TOOL_NAME",
           "TOOL_NAMES", "call", "main", "portal_rows", "register"]
