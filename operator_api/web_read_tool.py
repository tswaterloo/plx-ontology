"""``plx.read_web_link``: Ask & Assist tool to safely open and read public HTTP(S) web links
referenced in emails, Teams chats, or user prompts (wrapping ``operating.web_link_reader``).

Security:
- Strictly refuses loopback, RFC1918 private, link-local / cloud IMDS (169.254.169.254),
  Tailscale/CGNAT, non-http(s) schemes, and redirect-to-private-IP hops.
- Read-only; writes nothing anywhere.
"""
from __future__ import annotations

from typing import Any, Mapping

from operating import web_link_reader

NAME = web_link_reader.NAME

SPEC = {
    "name": NAME,
    "description": (
        "Open and read a public HTTP or HTTPS web page or PDF referenced in an email, "
        "Teams message, or question (for example: supplier documentation, technical "
        "guidance articles, OWASP/AWS docs, standards, or external references). "
        "Returns the page title, final URL, domain, and clean readable text. "
        "Refuses private/internal/loopback/metadata network addresses. Read-only."
    ),
    "inputSchema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["url"],
        "properties": {
            "url": {"type": "string", "maxLength": 2048},
            "max_chars": {"type": "integer", "minimum": 500, "maximum": 24000},
        },
    },
    "annotations": {"readOnlyHint": True, "destructiveHint": False},
}


def call(backend: Any, reader: Any, args: Mapping[str, Any]) -> dict[str, Any]:
    """Execute one ``plx.read_web_link`` call as ``reader``."""
    url = str(args.get("url") or "").strip()
    if not url:
        return {"ok": False, "error": "missing_url", "reason": "url is required"}
    raw_max = args.get("max_chars")
    max_chars = int(raw_max) if isinstance(raw_max, int) and 500 <= raw_max <= 24000 else web_link_reader.DEFAULT_MAX_CHARS
    return web_link_reader.fetch_web_link(url, max_chars=max_chars)


def tool(backend: Any, reader: Any) -> Any:
    """Build a ``LocalTool`` bound to ``backend`` and ``reader``."""
    from operating.agent_session import LocalTool
    return LocalTool(spec=SPEC, call=lambda a: call(backend, reader, a))
