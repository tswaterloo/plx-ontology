"""Read-only Genie MCP (JSON-RPC 2.0) endpoint for external tools.

Exposes the business views, the caller's own SQL over them (``genie_sql``) and the
package tools, strictly through the authenticated ``Reader`` and their Postgres ``Door``.
No formula catalogue: the model decides what a figure means from the data (owner 12-08).
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
from typing import Any, Mapping, Optional

from fastapi import Request
from fastapi.responses import JSONResponse

from .errors import UserFacing

LOG = logging.getLogger(__name__)


class _InvalidToolParams(ValueError):
    """Safe, explicitly constructed validation error for MCP tool arguments."""

PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "genie-mcp", "version": "1.0.0"}
SPACE_RESOURCE_URI = "genie://space"
VIEWS_RESOURCE_URI = "genie://views"
PLAYBOOKS_RESOURCE_URI = "genie://playbooks"
OPTIONALITY_RESOURCE_URI = "genie://optionality"

# JSON-RPC 2.0 error codes
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

_TOOLS: list[dict[str, Any]] = [
    {
        "name": "genie_sql",
        "description": (
            "Run one read-only SELECT you write over the business views and every relation "
            "the reader may read (the Ask's plx.sql), through the reader's guarded Postgres "
            "door: rows with citations, the statement and as_of. There is no catalogue of "
            "agreed formulas: decide from the data what a figure means and state your "
            "assumptions. {describe: true} lists the views; {describe: '<view>'} gives a "
            "view's columns, samples and how full each column is; {page, offset} reads on."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "sql": {"type": "string", "description": "One SELECT (or WITH ... SELECT)."},
                "describe": {"oneOf": [{"type": "boolean"}, {"type": "string", "maxLength": 64}]},
                "over": {"type": "string", "description": "With sql: an earlier result id "
                         "(sql://...) to query further as the table result."},
                "page": {"type": "string", "description": "A result id to read on from."},
                "offset": {"type": "integer", "minimum": 0},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "genie_list_views",
        "description": (
            "List the business views / data catalog visible to the reader through their "
            "guarded Postgres door, or describe one named view."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "view": {
                    "type": "string",
                    "description": "Optional single view name to describe with columns and reader-scoped sample.",
                },
                "search": {
                    "type": "string",
                    "description": "Optional case-insensitive filter on view names and descriptions when listing all views.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "genie_space_context",
        "description": (
            "Read the Genie space context for the reader: their standing instructions, "
            "the visible views count, and sample questions in plain words."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "department": {
                    "type": "string",
                    "description": "Optional department filter for Ask skills & playbooks (purchasing, sales, quality, operations, finance, executive).",
                },
                "include_optionality": {
                    "type": "boolean",
                    "description": "Include Ask modes, slash commands, display formats, and skill counts (default true).",
                },
                "sample_limit": {
                    "type": "integer",
                    "description": "Optional maximum number of curated sample questions to return (omit for full catalog).",
                },
            },
            "additionalProperties": False,
        },
    },
]

_RESOURCES: list[dict[str, Any]] = [
    {
        "uri": SPACE_RESOURCE_URI,
        "name": "Genie Space Context",
        "description": "Standing instructions, the visible views count, and sample questions in plain words.",
        "mimeType": "application/json",
    },
    {
        "uri": VIEWS_RESOURCE_URI,
        "name": "Business Views Catalog",
        "description": "Reader-scoped curated SQL business views accessible through Genie and Ask.",
        "mimeType": "application/json",
    },
    {
        "uri": PLAYBOOKS_RESOURCE_URI,
        "name": "Operational Playbooks & Skills",
        "description": "Departmental playbooks and case investigation workflows (read-only metadata).",
        "mimeType": "application/json",
    },
    {
        "uri": OPTIONALITY_RESOURCE_URI,
        "name": "Ask Optionality Capabilities",
        "description": "Ask execution modes, slash commands, MCP data sources, and display formats.",
        "mimeType": "application/json",
    },
]


def _rpc_result(req_id: Any, result: Any) -> JSONResponse:
    return JSONResponse(
        {"jsonrpc": "2.0", "id": req_id, "result": result},
        headers={"Cache-Control": "no-store"},
    )


def _rpc_error(req_id: Any, code: int, message: str, status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}},
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


def _is_full_reader(who: Any) -> bool:
    from .feedback import owner_open

    return bool(owner_open(getattr(who, "session", None)))


def _list_views(backend: Any, who: Any, args: Mapping[str, Any] | None = None) -> tuple[dict[str, Any], bool]:
    from . import insights as ins
    from operating.pg import business_views as bv

    view_name = (args or {}).get("view")
    if view_name is not None and (not isinstance(view_name, str) or not view_name.strip()):
        raise _InvalidToolParams("view must be a non-empty string")
    describe_arg: Any = view_name.strip() if isinstance(view_name, str) else True

    worker = getattr(backend, "reads", None) or getattr(backend, "access_worker", None)
    if worker is not None:
        result = worker.run(
            who,
            lambda view: view._call("plx.sql", {"describe": describe_arg}),
            timeout=ins.RUN_SECONDS,
        )
        if isinstance(result, Mapping):
            if "error" in result:
                return dict(result), True
            raw_views = result.get("views")
            if isinstance(raw_views, Mapping):
                views_out: list[dict[str, Any]] = []
                for name, meta in sorted(raw_views.items()):
                    if isinstance(meta, Mapping):
                        doc = str(meta.get("about") or "").strip()
                        entry: dict[str, Any] = {
                            "name": name,
                            "description": doc.splitlines()[0] if doc else "",
                        }
                        if isinstance(meta.get("columns"), Mapping):
                            entry["columns"] = dict(meta["columns"])
                        views_out.append(entry)
                    else:
                        text = str(meta or "").strip()
                        views_out.append(
                            {
                                "name": name,
                                "description": text.splitlines()[0] if text else "",
                            }
                        )
                payload: dict[str, Any] = {"views": views_out}
                if "sample" in result:
                    payload["sample"] = result["sample"]
                return payload, False
            return dict(result), False

    full = _is_full_reader(who)
    views_out = []
    for name, view in sorted(bv.listed().items()):
        if isinstance(view_name, str) and name != view_name.strip():
            continue
        if not full and (getattr(view, "scope", None) == "full" or getattr(view, "full_only", False)):
            continue
        doc = getattr(view, "doc", "") or ""
        views_out.append(
            {
                "name": name,
                "description": doc.strip().splitlines()[0] if doc.strip() else "",
            }
        )
    return {"views": views_out}, False


def _space_context(backend: Any, who: Any, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Genie space context for ``who``: their standing instructions, the views they may
    read, sample questions in plain words (the tiles' questions: ``tiles.catalogue``, no
    formula or definition carried) and Ask optionality capabilities. Genie answers a
    question by reasoning over the data (``genie_sql``), never from a formula catalogue."""
    from operating.pg import business_views as bv
    from .tiles import catalogue

    opts = args or {}
    raw_limit = opts.get("sample_limit")
    sample_limit = int(raw_limit) if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) and raw_limit > 0 else None
    include_opt = opts.get("include_optionality", True)
    department = str(opts.get("department") or "").strip().lower() or None

    full = _is_full_reader(who)
    sample_questions: list[dict[str, Any]] = [
        {"question": str(q["question"]), "domain": str(q.get("group") or "Company")}
        for q in catalogue().get("questions") or () if isinstance(q, Mapping) and q.get("question")]

    views_count = 0
    for _name, view in bv.listed().items():
        if not full and (getattr(view, "scope", None) == "full" or getattr(view, "full_only", False)):
            continue
        views_count += 1

    instructions: list[dict[str, Any]] = []
    store = getattr(backend, "memory", None)
    if store is not None and not getattr(getattr(who, "session", None), "view_as", False):
        try:
            decide = getattr(backend, "_memory_decide", None)
            rows = store.list(who, decide=decide) if callable(getattr(store, "list", None)) else []
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                if row.get("kind") in ("instruction", "preference") and str(row.get("text") or "").strip():
                    instructions.append(
                        {
                            "id": row.get("id"),
                            "kind": row.get("kind"),
                            "text": str(row.get("text")).strip(),
                        }
                    )
        except Exception:  # noqa: BLE001 - unreadable memory never blocks Genie context
            instructions = []

    out: dict[str, Any] = {
        "views_count": views_count,
        "instructions": instructions,
        "sample_questions": sample_questions[:sample_limit] if sample_limit and sample_limit > 0 else sample_questions,
    }
    if include_opt:
        try:
            from . import ask_optionality as ao

            cat = ao.catalog(who, department=department)
            out["ask_optionality"] = {
                "modes": [m["id"] for m in cat["modes"]],
                "commands": [c["command"] for c in cat["commands"]],
                "display_formats": [f["id"] for f in cat["display_formats"]],
                "mcp_sources": [s["id"] for s in cat["mcp_sources"]],
                "skills_count": len(cat["skills"]),
                "template_kinds_count": len(cat["template_kinds"]),
            }
        except Exception:  # noqa: BLE001 - optionality enrichment is best-effort
            pass
    return out


def _run_sql(backend: Any, who: Any, args: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    """``genie_sql``: the caller's own statement (or describe / page) through ``plx.sql`` as
    the reader, their door deciding every row and cell. A saved catalogue measure is not a
    way in here (``measure`` is not an argument): the model writes what it reads."""
    call_args = {k: args[k] for k in ("sql", "describe", "over", "page", "offset")
                 if args.get(k) is not None}
    if not call_args:
        raise _InvalidToolParams("give sql, describe or page")
    from . import insights as ins

    worker = getattr(backend, "reads", None) or getattr(backend, "access_worker", None)
    if worker is None:
        raise RuntimeError("genie_sql is not available on this backend")
    result = worker.run(who, lambda view: view._call("plx.sql", call_args), timeout=ins.RUN_SECONDS)
    if isinstance(result, Mapping):
        payload = dict(result)
        return payload, "error" in payload
    return {"result": result}, False


def _all_tools() -> list[dict[str, Any]]:
    from operating import ontology_tools_packages as pkg

    return [
        *_TOOLS,
        *(
            {
                "name": spec["name"],
                "description": spec["description"],
                "inputSchema": spec["inputSchema"],
            }
            for spec in pkg.TOOL_SPECS
        ),
    ]


def _run_package_tool(backend: Any, who: Any, name: str,
                      args: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    from . import insights as ins

    worker = getattr(backend, "reads", None) or getattr(backend, "access_worker", None)
    if worker is None:
        raise RuntimeError(f"{name} is not available on this backend")
    result = worker.run(
        who,
        lambda view: view._call(name, dict(args)),
        timeout=ins.RUN_SECONDS,
    )
    if isinstance(result, Mapping):
        payload = dict(result)
        return payload, "error" in payload
    return {"result": result}, False


def _tool_result(data: Any, *, is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, default=str)}],
        "isError": is_error,
    }


async def handle_mcp_request(request: Request, backend: Any, who: Any,
                             builder: bool = False) -> JSONResponse:
    """Handle one MCP JSON-RPC 2.0 POST request for an authenticated ``Reader``."""
    try:
        body = await request.json()
    except Exception:
        return _rpc_error(None, PARSE_ERROR, "Parse error", status_code=400)

    if not isinstance(body, Mapping) or body.get("jsonrpc") != "2.0":
        return _rpc_error(None, INVALID_REQUEST, "Invalid JSON-RPC 2.0 request", status_code=400)

    req_id = body.get("id")
    method = body.get("method")
    params = body.get("params") or {}
    if not isinstance(method, str):
        return _rpc_error(req_id, INVALID_REQUEST, "Method must be a string", status_code=400)
    if not isinstance(params, Mapping):
        return _rpc_error(req_id, INVALID_PARAMS, "Params must be an object", status_code=400)

    # JSON-RPC 2.0 notifications have no id
    if "id" not in body:
        return JSONResponse({"ok": True}, status_code=202, headers={"Cache-Control": "no-store"})

    if method == "initialize":
        return _rpc_result(
            req_id,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": SERVER_INFO,
            },
        )
    if method == "ping":
        return _rpc_result(req_id, {})
    if method == "tools/list":
        return _rpc_result(req_id, {"tools": _all_tools()})
    if method == "resources/list":
        return _rpc_result(req_id, {"resources": _RESOURCES})
    if method == "resources/read":
        uri = params.get("uri")
        if uri == SPACE_RESOURCE_URI:
            data = _space_context(backend, who)
        elif uri == VIEWS_RESOURCE_URI:
            data, _err = await asyncio.to_thread(_list_views, backend, who, {})
        elif uri == PLAYBOOKS_RESOURCE_URI:
            from . import ask_optionality as ao

            data = {"playbooks": ao.list_skills(who)}
        elif uri == OPTIONALITY_RESOURCE_URI:
            from . import ask_optionality as ao

            data = ao.catalog(who)
        else:
            return _rpc_error(req_id, INVALID_PARAMS, f"Unknown resource: {uri!r}")
        return _rpc_result(
            req_id,
            {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": json.dumps(data, ensure_ascii=False, default=str),
                    }
                ]
            },
        )
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(name, str) or not isinstance(args, Mapping):
            return _rpc_error(req_id, INVALID_PARAMS, "Invalid tools/call parameters")
        if name == "genie_space_context":
            return _rpc_result(req_id, _tool_result(_space_context(backend, who, args)))
        if name == "genie_list_views":
            try:
                res, is_error = await asyncio.to_thread(_list_views, backend, who, args)
                search_q = str(args.get("search") or "").strip().lower()
                if not is_error and search_q and not args.get("view"):
                    views_list = [
                        v
                        for v in res.get("views", [])
                        if search_q in f"{v.get('name', '')} {v.get('description', '')}".lower()
                    ]
                    res = {**res, "views": views_list}
                return _rpc_result(req_id, _tool_result(res, is_error=is_error))
            except _InvalidToolParams as exc:
                return _rpc_result(req_id, _tool_result({"error": str(exc), "code": "invalid_params"}, is_error=True))
            except UserFacing as exc:
                return _rpc_result(req_id, _tool_result({"error": exc.message, "code": exc.code}, is_error=True))
            except TimeoutError:
                return _rpc_result(req_id, _tool_result({"error": "Tool execution timed out.", "code": "timeout"}, is_error=True))
            except Exception:
                LOG.warning("genie_mcp tool %s failed", name, exc_info=True)
                return _rpc_result(req_id, _tool_result({"error": "Tool execution failed.", "code": "internal"}, is_error=True))
        if name == "genie_sql":
            try:
                res, is_error = await asyncio.to_thread(_run_sql, backend, who, args)
                return _rpc_result(req_id, _tool_result(res, is_error=is_error))
            except _InvalidToolParams as exc:
                return _rpc_result(req_id, _tool_result({"error": str(exc), "code": "invalid_params"}, is_error=True))
            except UserFacing as exc:
                return _rpc_result(req_id, _tool_result({"error": exc.message, "code": exc.code}, is_error=True))
            except TimeoutError:
                return _rpc_result(req_id, _tool_result({"error": "Tool execution timed out.", "code": "timeout"}, is_error=True))
            except Exception:
                LOG.warning("genie_mcp tool %s failed", name, exc_info=True)
                return _rpc_result(req_id, _tool_result({"error": "Tool execution failed.", "code": "internal"}, is_error=True))
        from operating import ontology_tools_packages as pkg
        if name in pkg.TOOL_NAMES:
            try:
                res, is_error = await asyncio.to_thread(_run_package_tool, backend, who, name, args)
                return _rpc_result(req_id, _tool_result(res, is_error=is_error))
            except _InvalidToolParams as exc:
                return _rpc_result(req_id, _tool_result({"error": str(exc), "code": "invalid_params"}, is_error=True))
            except UserFacing as exc:
                return _rpc_result(req_id, _tool_result({"error": exc.message, "code": exc.code}, is_error=True))
            except TimeoutError:
                return _rpc_result(req_id, _tool_result({"error": "Tool execution timed out.", "code": "timeout"}, is_error=True))
            except Exception:
                LOG.warning("genie_mcp tool %s failed", name, exc_info=True)
                return _rpc_result(req_id, _tool_result({"error": "Tool execution failed.", "code": "internal"}, is_error=True))
        return _rpc_error(req_id, METHOD_NOT_FOUND, f"Unknown or disallowed tool: {name!r}")

    return _rpc_error(req_id, METHOD_NOT_FOUND, f"Method not found: {method!r}")
