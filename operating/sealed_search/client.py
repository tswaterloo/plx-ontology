"""The API's side of the sealed search process: one request per connection over a Unix socket,
the sockets tried in order (the running process, then the standby a restart brings up), so a
planned restart never leaves search without an index. No socket answering is
``SealedSearchUnavailable`` (the retriever then fails with that note, or, where the database
still holds today's indexes and ``PLX_SEALED_SEARCH_FALLBACK=sql``, runs the SQL retriever and
the search says ``sealed_search_fallback:sql``). An input the index refuses is
``IndexInputError`` from every socket alike, so it is never retried elsewhere."""
from __future__ import annotations

import json
import socket
from typing import Any, Sequence

from operating.sealed_search.index import IndexInputError
from operating.sealed_search.server import _read_frame, send_frame

# a hung socket is the one bound a read may have (guardrail 1); a search itself takes < 2 s
SOCKET_TIMEOUT_S = 60.0


class SocketClient:
    def __init__(self, paths: Sequence[str], timeout: float = SOCKET_TIMEOUT_S):
        if not paths:
            raise ValueError("no sealed search socket")
        self.paths = list(paths)
        self.timeout = timeout

    def _call(self, request: dict[str, Any]) -> dict[str, Any]:
        from operating.sealed_search import SealedSearchUnavailable
        problems = []
        for path in self.paths:
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(self.timeout)
                    s.connect(path)
                    send_frame(s, request)
                    got = json.loads(_read_frame(s))
            except (OSError, ConnectionError, ValueError) as exc:
                problems.append(f"{path}: {type(exc).__name__}")
                continue
            if got.get("ok"):
                if got.get("behind"):   # the process could not catch up: said, counted
                    from operating import sealed_search
                    sealed_search.note_behind(request.get("op"), got["behind"])
                return got
            if got.get("error") == "IndexInputError":
                raise IndexInputError(got.get("message") or "refused by the index")
            problems.append(f"{path}: {got.get('error')}")
        raise SealedSearchUnavailable("no sealed search process answered: " + "; ".join(problems))

    def status(self) -> dict[str, Any]:
        return self._call({"op": "status"})

    def dense(self, scope: Any, vectors: Any, model: str, limit: int) -> list[tuple[str, float]]:
        got = self._call({"op": "dense", "scope": scope, "model": model, "limit": limit,
                          "vectors": [list(map(float, v)) for v in vectors]})
        return [(c, float(s)) for c, s in got["rows"]]

    def bm25(self, scope: Any, lexemes: Sequence[str], limit: int) -> list[tuple[str, float]]:
        got = self._call({"op": "bm25", "scope": scope, "lexemes": list(lexemes), "limit": limit})
        return [(c, float(s)) for c, s in got["rows"]]

    def fuzzy_terms(self, scope: Any, terms: Sequence[str], limit: int) -> list[tuple[str, float]]:
        got = self._call({"op": "fuzzy", "scope": scope, "terms": list(terms), "limit": limit})
        return [(c, float(s)) for c, s in got["rows"]]

    def candidates(self, table: str, column: str, pattern: str, escape: str = "\\"
                   ) -> dict[str, Any]:
        """docs/sealed-search-candidates-api.md: status some/none/all, handles, as_of."""
        return self._call({"op": "candidates", "table": table, "column": column,
                           "pattern": pattern, "escape": escape})

    def value_words(self, query: str, version: Any = None) -> dict[str, Any]:
        """The sealed value cells whose words match ``query`` (``cell_words``: keys, kinds,
        as_of; decoded by ``cell_words.decode``). ``version``: the data version the reader
        reads (the process catches up first when it holds another)."""
        request = {"op": "value_words", "query": query}
        if version is not None:
            request["version"] = str(version)
        return self._call(request)
