"""The Ask's result window at a small size, for tests of what happens past it.

A result longer than what the client shows the model whole
(``mcp_server_evidence.CLIENT_SHOWN_CHARS``) is cut to fit and says what is left. The
fixtures of those tests are a few hundred rows or messages; the window (400,000 characters
since 12-04) holds them whole, so the tests set it to 48,000. The mechanics are the same at
any size."""
from unittest import mock

from operating import mcp_server, mcp_server_calls, mcp_server_evidence

SMALL_CHARS = 48_000


def small(test, chars: int = SMALL_CHARS) -> None:
    """For the rest of ``test`` the client shows ``chars`` of one result."""
    for module in (mcp_server, mcp_server_calls, mcp_server_evidence):
        patch = mock.patch.object(module, "CLIENT_SHOWN_CHARS", chars)
        patch.start()
        test.addCleanup(patch.stop)

