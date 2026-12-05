"""The Ask's result window at a small size, for tests of what happens past it.

A result longer than what the client shows the model whole
(``mcp_server_evidence.CLIENT_SHOWN_CHARS``) is cut to fit and says what is left. The
fixtures of those tests are a few hundred rows or messages; the window (400,000 characters
since 12-04) holds them whole, so the tests set it to 48,000 and the package budgets to
what they were under it. The mechanics are the same at any size."""
from unittest import mock

from operating import mcp_server, mcp_server_calls, mcp_server_evidence
from operating import ontology_tools_packages as packages

SMALL_CHARS = 48_000
SMALL_PACKAGE_CHARS = 44_000
SMALL_PACKAGE_ENVELOPE_BYTES = 43_000


def small(test, chars: int = SMALL_CHARS) -> None:
    """For the rest of ``test`` the client shows ``chars`` of one result."""
    for module in (mcp_server, mcp_server_calls, mcp_server_evidence):
        patch = mock.patch.object(module, "CLIENT_SHOWN_CHARS", chars)
        patch.start()
        test.addCleanup(patch.stop)


def finalize_small(payload: dict, tool: str) -> dict:
    """``ontology_tools_packages._finalize_package`` with the small window's budgets."""
    return packages._fit_budget(
        packages._envelope_package(packages._strip_nulls(packages._add_refs_deep(payload)), tool),
        tool, max_chars=SMALL_PACKAGE_CHARS, max_envelope_bytes=SMALL_PACKAGE_ENVELOPE_BYTES)
