"""Diagnostics shared by callers of failed Claude CLI sessions.

Only inspect diagnostics from a failed call. Document text and successful answers
never participate in failure classification.
"""

import re
from typing import Any, Mapping, Optional

HTTP_STATUS = re.compile(r"(?:^\s*|\b(?:api error|status(?: code)?|http)\s*[:=]?\s*)"
                         r"(401|429)(?=\s|:|$)", re.I)
LIMIT_TEXT = re.compile(r"hit your (?:\w+[ -])?limit|usage limit|limit reached|rate[ -]limit"
                        r"|out of (?:extra )?usage|quota (?:exceeded|reached)|overloaded",
                        re.I)
AUTH_TEXT = re.compile(
    r"invalid api key|run /login|please log ?in|not logged in"
    r"|(?:oauth\s+)?(?:access\s+)?token\s+(?:has\s+)?expired"
    r"|re-?authenticate|authentication[_ ](?:error|failed)"
    r"|unauthori[sz]ed|credit balance is too low"
    r"|(?:api\s+error|status|http)\s*:?\s*401\b"
    r"|\b401\b[^\n]{0,80}(?:auth|token|oauth|expired|unauthori[sz]ed|credential)",
    re.I,
)


def provider_code(data: Mapping[str, Any]) -> Optional[str]:
    """Read the provider error type and HTTP status, ignoring unrelated metadata."""
    error = data.get("error")
    detail = error if isinstance(error, dict) else {}
    kind = detail.get("type") if detail else error
    status = detail.get("status_code") or data.get("status_code") or data.get("api_error_status")
    if kind in ("authentication", "authentication_error") or status in (401, "401"):
        return "authentication"
    if kind in ("rate_limit", "rate_limit_error") or status in (429, "429"):
        return "rate_limit"
    if kind in ("billing_error", "account_error"):
        return "account"
    return None
