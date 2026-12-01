"""The words of the sealed value cells, held only in the sealed search process's memory.

``ontology.value_cells``' declared personal fields are sealed at rest (``operating/crypto/
cells.py``): a sealed cell's ``value`` is NULL and its text is in ``value_enc``, so the value
word index (``value_cells_words``, a GIN index over ``ontology.sq_words(value)``) holds none of
its words. This index holds them instead, in the search process's memory only (sealed on disk
like every other artifact of that process, ``sealed.Sealer``): the database keeps no word list,
token or trigram of a sealed value. Chosen over keyed word tokens in Postgres on measurements
(docs/data-protection-around-db.md 2c): with a key per scope a query carries one token per
scope the reader may read (6,848 scopes hold sealed cells), and the token match took 0.37 to
11 s against today's milliseconds; grouping scopes under fewer keys to make it fast makes equal
words share a token across every scope of the group (the equality and frequency leakage of
deterministic tokens, IACR 2017/024), which this index does not have.

Build (``build_from``): one REPEATABLE READ snapshot of a session that may open the sealed cells
(the reader key pack, ``comms.attach_reader``) reads each sealed cell of a word-indexed kind
(``text``, ``identifier``, ``enum``: ``value_words``' own rule) with its words cut by
``ontology.sq_words`` over the opened value (``cells.opened``): the function the GIN index is
built on, so the words are exactly the index's, never a second tokenizer. The same snapshot
reads the cut-off: the largest value source id it saw and the table's oid.

Cut-off (``as_of``): ``{"table": <oid of ontology.value_cells>, "after": <largest src>,
"version": <ontology.sq_data_version()>}``, read in the build's snapshot. New cells only come
with new sources (``cells.Writer`` seals the delta's new sources' cells; a changed version's
cells are deleted and written again under new sources); the writers that rewrite cells in place
keep the cells switch refused (``cells.PENDING_WRITERS``). So a reader (``rows_part``):

* index current (its ``version`` is the data version the reader reads): no cell was written
  or deleted since its build (every writer of cells moves the data version: the delta records
  its layer in ``load_state`` in the same transaction; a load, swap or migration writes it
  too, and the writers still to convert keep the switch refused), so the process's keys are
  the sealed cells exactly and the reader adds them to today's statement as they are.
* index behind (a delta landed since: cells of replaced versions deleted, new ones written):
  each key is checked on the live table (still there, still sealed) and every sealed cell past
  ``after`` opened and matched: exact, and slower (measured: docs/data-protection-around-db.md
  2c) until delta segments keep the process current (``sealed_search.PENDING``).

An answer built on another table (a swap or compaction since) is refused, never read. The
cells past the cut-off are opened with the session's reader key pack: a reader whose pack does
not hold one of them is refused (the statement raises), never shown fewer matches; so a
restricted reader's word reads need the process current (delta segments) as well.

Queries: the ``tsquery`` text ``operating.pg.words.tsquery`` writes (terms, ``:*`` prefixes,
``&``, ``|``, ``!``), the same match ``sq_words(value) @@ query`` makes on a plain cell: a prefix
is a contiguous range of the byte-ordered lexicon, ``!`` the complement within the sealed cells.
Any other input is refused (``IndexInputError``).
"""
from __future__ import annotations

import base64
import re
from typing import Any, Mapping, Optional, Sequence

import numpy as np

from operating.sealed_search import packed
from operating.sealed_search.packed import Packed

FORMAT = "plx-sealed-cell-words/v1"
OP = "value_words"
TABLE = "ontology.value_cells"
INDEXED_TYPES = ("text", "identifier", "enum")   # value_words' kinds (migration 0010)
FIELD_BITS = 20                                    # a cell's key: (src << 20) | field


class CellWordsError(ValueError):
    """An answer or a cut-off of another shape: refused, never read as an empty match."""


def build_sql() -> str:
    """The sealed cells' keys, kinds and words (the words of the opened value, by the index's
    own function), for a session holding the reader key pack."""
    from operating.crypto import cells
    return ("SELECT c.src, c.field, c.kind, tsvector_to_array(ontology.sq_words("
            + cells.opened("c", opened_now=True) + ")) FROM ontology.value_cells c "
            "WHERE c.value_enc IS NOT NULL AND c.value_num IS NULL AND c.kind IN "
            "(SELECT kind FROM ontology.value_kinds WHERE value_type IN ('text', 'identifier', "
            "'enum')) AND NOT EXISTS (SELECT 1 FROM ontology.packed_sources p "
            "WHERE p.src = c.src)")


CUTOFF_SQL = ("SELECT 'ontology.value_cells'::regclass::oid::bigint, "
              "(SELECT max(src) FROM ontology.value_sources), ontology.sq_data_version()::text")


class CellWords:
    """Sealed cells' keys (ascending), kinds, and the byte-ordered lexicon with each word's
    postings (positions in ``keys``)."""

    def __init__(self, keys: np.ndarray, kinds: np.ndarray, lex_blob: bytes,
                 lex_offs: np.ndarray, post: Packed, as_of: Mapping[str, int]):
        self.keys = np.asarray(keys, dtype=np.int64)
        self.kinds = np.asarray(kinds, dtype=np.int32)
        self.blob = bytes(lex_blob)
        self.offs = np.asarray(lex_offs, dtype=np.int64)
        self.post = post
        self.n_lex = len(self.offs) - 1
        self.as_of = check_as_of(as_of)

    # -- build ------------------------------------------------------------------------------
    @classmethod
    def from_rows(cls, rows: Sequence[tuple[int, int, int, Optional[Sequence[str]]]],
                  as_of: Mapping[str, int]) -> "CellWords":
        """``rows``: (src, field, kind, words) of every sealed cell (words as the index cuts
        them; a cell without a word is held too, so ``!`` matches it as Postgres does)."""
        got = sorted(((int(s) << FIELD_BITS) | int(f), int(k), w or ()) for s, f, k, w in rows)
        for s, f, _k, _w in rows:
            if not 0 <= int(f) < (1 << FIELD_BITS) or int(s) < 0:
                raise CellWordsError("a cell key outside (src << 20) | field")
        keys = np.array([g[0] for g in got], dtype=np.int64)
        if len(keys) > 1 and (np.diff(keys) <= 0).any():
            raise CellWordsError("a cell twice")
        lists: dict[bytes, list[int]] = {}
        for at, (_key, _kind, words) in enumerate(got):
            for w in set(words):
                lists.setdefault(w.encode("utf-8"), []).append(at)
        lex = sorted(lists)
        offs = np.zeros(len(lex) + 1, dtype=np.int64)
        np.cumsum([len(b) for b in lex], out=offs[1:])
        starts = np.zeros(len(lex) + 1, dtype=np.int64)
        np.cumsum([len(lists[b]) for b in lex], out=starts[1:])
        values = np.fromiter((p for b in lex for p in lists[b]), dtype=np.int64,
                             count=int(starts[-1]))
        enc = packed.encode(starts, values)
        return cls(keys, np.array([g[1] for g in got], dtype=np.int32), b"".join(lex), offs,
                   Packed(enc["gaps"], enc["starts"], enc["exc"], enc["exc_starts"]), as_of)

    @classmethod
    def build_from(cls, conn: Any) -> "CellWords":
        """From a session that opens the sealed cells (its own snapshot for words and
        cut-off)."""
        conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        try:
            oid, after, version = conn.execute(CUTOFF_SQL).fetchone()
            rows = conn.execute(build_sql()).fetchall()
        finally:
            conn.execute("ROLLBACK")
        return cls.from_rows(rows, {"table": int(oid), "after": int(after or 0),
                                    "version": str(version)})

    def arrays(self) -> dict[str, np.ndarray]:
        return {"keys": self.keys, "kinds": self.kinds,
                "lex_blob": np.frombuffer(self.blob, dtype=np.uint8), "lex_offs": self.offs,
                **packed.prefixed("p_", {"gaps": self.post.gaps, "starts": self.post.starts,
                                         "exc": self.post.exc, "exc_starts": self.post.exc_starts})}

    @classmethod
    def from_arrays(cls, arrays: Mapping[str, np.ndarray], as_of: Mapping[str, int]
                    ) -> "CellWords":
        return cls(arrays["keys"], arrays["kinds"], arrays["lex_blob"].tobytes(),
                   arrays["lex_offs"], Packed.from_arrays(dict(arrays), "p_"), as_of)

    def nbytes(self) -> int:
        return self.keys.nbytes + self.kinds.nbytes + len(self.blob) + self.offs.nbytes + \
            self.post.nbytes()

    # -- match ------------------------------------------------------------------------------
    def _key(self, k: int) -> bytes:
        return self.blob[self.offs[k]:self.offs[k + 1]]

    def _lower(self, b: bytes) -> int:
        lo, hi = 0, self.n_lex
        while lo < hi:
            mid = (lo + hi) // 2
            if self._key(mid) < b:
                lo = mid + 1
            else:
                hi = mid
        return lo

    def term(self, word: str, prefix: bool) -> np.ndarray:
        """Positions (ascending) of the cells holding ``word`` (``prefix``: a word starting
        with it, as ``'word':*`` matches)."""
        b = word.encode("utf-8")
        lo = self._lower(b)
        if not prefix:
            if lo < self.n_lex and self._key(lo) == b:
                return self.post.get(lo)
            return np.zeros(0, np.int64)
        hi, end = lo, self.n_lex
        while hi < end:   # the first lexeme past the prefix's range (binary search)
            mid = (hi + end) // 2
            if self._key(mid).startswith(b):
                hi = mid + 1
            else:
                end = mid
        if hi == lo:
            return np.zeros(0, np.int64)
        if hi - lo == 1:
            return self.post.get(lo)
        rows = self.post.range(lo, hi)
        if len(rows) * 16 < len(self.keys):
            return np.unique(rows)
        seen = np.zeros(len(self.keys), dtype=bool)   # a common prefix: a pass over the cells
        seen[rows] = True
        return np.flatnonzero(seen).astype(np.int64)

    def _eval(self, tree: Any) -> np.ndarray:
        op = tree[0] if isinstance(tree, tuple) and tree else None
        if op == "term" and len(tree) == 3 and isinstance(tree[1], str) and tree[1]:
            return self.term(tree[1], bool(tree[2]))
        if op == "!" and len(tree) == 2:
            return np.setdiff1d(np.arange(len(self.keys), dtype=np.int64), self._eval(tree[1]),
                                assume_unique=True)
        if op in ("&", "|") and len(tree) == 3:
            a, b = self._eval(tree[1]), self._eval(tree[2])
            return (np.intersect1d(a, b, assume_unique=True) if op == "&"
                    else np.union1d(a, b))
        from operating.sealed_search.index import IndexInputError
        raise IndexInputError("not a word query of the value word index")

    def match(self, query: str) -> tuple[np.ndarray, np.ndarray]:
        """The keys (ascending) and kinds of the sealed cells whose words match ``query`` (a
        ``words.tsquery`` text) as ``sq_words(value) @@ query`` matches a plain cell."""
        rows = self._eval(parse(query))
        return self.keys[rows], self.kinds[rows]

    def answer(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """The ``value_words`` op of the search process (``server.answer``)."""
        keys, kinds = self.match(request.get("query"))
        return {"ok": True, "n": int(len(keys)), "as_of": dict(self.as_of),
                "keys": base64.b64encode(keys.astype("<i8").tobytes()).decode("ascii"),
                "kinds": base64.b64encode(kinds.astype("<i4").tobytes()).decode("ascii")}


_TOKEN = re.compile(r"\s*(?:'((?:[^']|'')*)'(:\*)?|([&|!()]))")


def parse(query: Any) -> Any:
    """A ``words.tsquery`` text as a tree (('term', word, prefix) | ('&' | '|', a, b) |
    ('!', a)), every character read; anything else ``IndexInputError`` (never a part of the
    query taken for the whole)."""
    from operating.sealed_search.index import IndexInputError
    if not isinstance(query, str) or not query.strip():
        raise IndexInputError("an empty word query")
    tokens, at = [], 0
    while at < len(query):
        m = _TOKEN.match(query, at)
        if m is None or m.end() == at:
            if query[at:].strip():
                raise IndexInputError("not a word query of the value word index")
            break
        tokens.append(m.groups())
        at = m.end()
    pos = 0

    def peek() -> Any:
        return tokens[pos][2] if pos < len(tokens) else None

    def primary() -> Any:
        nonlocal pos
        if pos >= len(tokens):
            raise IndexInputError("a word query ends early")
        word, prefix, op = tokens[pos]
        pos += 1
        if op == "(":
            out = alternatives()
            if peek() != ")":
                raise IndexInputError("an unclosed parenthesis")
            pos += 1
            return out
        if op == "!":
            return ("!", primary())
        if op is not None or not word:
            raise IndexInputError("not a word query of the value word index")
        return ("term", word.replace("''", "'").replace("\\\\", "\\"), bool(prefix))

    def conjunction() -> Any:
        nonlocal pos
        out = primary()
        while peek() == "&":
            pos += 1
            out = ("&", out, primary())
        return out

    def alternatives() -> Any:
        nonlocal pos
        out = conjunction()
        while peek() == "|":
            pos += 1
            out = ("|", out, conjunction())
        return out
    tree = alternatives()
    if pos != len(tokens):
        raise IndexInputError("not a word query of the value word index")
    return tree


def check_as_of(as_of: Any) -> dict[str, Any]:
    if not isinstance(as_of, Mapping) or set(as_of) != {"table", "after", "version"} or not all(
            isinstance(as_of[k], int) and not isinstance(as_of[k], bool) and as_of[k] >= 0
            for k in ("table", "after")) or not isinstance(as_of["version"], str) \
            or not as_of["version"]:
        raise CellWordsError(f"not a value word cut-off: {as_of!r}")
    return {"table": int(as_of["table"]), "after": int(as_of["after"]),
            "version": as_of["version"]}


def decode(got: Mapping[str, Any]) -> tuple[np.ndarray, np.ndarray, dict[str, Any]]:
    """A ``value_words`` answer as (keys, kinds, as_of); any other shape raises."""
    try:
        keys = np.frombuffer(base64.b64decode(got["keys"], validate=True), dtype="<i8")
        kinds = np.frombuffer(base64.b64decode(got["kinds"], validate=True), dtype="<i4")
        n = got["n"]
    except (KeyError, TypeError, ValueError) as exc:
        raise CellWordsError("not a value_words answer") from exc
    if len(keys) != n or len(kinds) != n:
        raise CellWordsError("a value_words answer of the wrong length")
    return keys.astype(np.int64), kinds.astype(np.int32), check_as_of(got.get("as_of"))


def ask(query: str, service: Any = None) -> tuple[np.ndarray, np.ndarray, dict[str, Any]]:
    """The search process's answer for ``query`` (keys, kinds, as_of): the socket client of
    ``sealed_search.service()``; a service that answers no value words (an in-process index,
    a process without the artifact) is ``SealedSearchUnavailable``, never an empty match."""
    from operating import sealed_search
    svc = service if service is not None else sealed_search.service()
    fn = getattr(svc, "value_words", None)
    if fn is None:
        raise sealed_search.SealedSearchUnavailable(
            "the sealed search service answers no value words (its socket client is needed)")
    return decode(fn(query))


# The answer's table, tested once per statement (a one-time filter: no row is read when it
# fails): an index built on another value_cells table (swapped or compacted since) raises
# division by zero, turned into ``CellWordsError`` by ``refused`` (never read as current).
_GUARD = "1 / ((('ontology.value_cells'::regclass)::oid::bigint = {table})::int) = 1"


def _rows_sql(ph: Any, bounded: bool, fields: bool, keys: bool = True) -> str:
    """``rows_sql`` with placeholders from ``ph(name)`` (named, or positional in the order this
    text names them); ``keys`` False: only the cells past the cut-off (an index that is
    current: ``rows_part``)."""
    from operating.crypto import cells
    sealed = ("c.value_enc IS NOT NULL AND c.value_num IS NULL AND NOT EXISTS "
              "(SELECT 1 FROM ontology.packed_sources p WHERE p.src = c.src) AND c.kind IN "
              "(SELECT kind FROM ontology.value_kinds WHERE value_type IN ('text', "
              "'identifier', 'enum'))")

    def extra() -> str:
        return ((f" AND c.src >= {ph('lo')} AND c.src <= {ph('hi')}" if bounded else "")
                + (f" AND (c.field + 0) = ANY({ph('fields')})" if fields else ""))
    first = "" if not keys else (
             f"SELECT c.src, c.field, c.kind FROM unnest({ph('keys')}::bigint[]) k JOIN "
             "ontology.value_cells c ON c.src = k >> 20 AND c.field = (k & 1048575)::int "
             f"WHERE {_GUARD.format(table=ph('table'))} AND c.src <= {ph('after')} AND "
             f"{sealed}{extra()}")
    second = (f"SELECT c.src, c.field, c.kind FROM ontology.value_cells c WHERE "
              f"{_GUARD.format(table=ph('table'))} AND c.src > {ph('after')} AND "
              f"{sealed}{extra()} AND ontology.sq_words("
              + cells.opened("c", opened_now=True) + f") @@ {ph('q')}::tsquery")
    return f"{first} UNION ALL {second}" if keys else second


def rows_sql(*, bounded: bool = False, fields: bool = False,
             names: Optional[Mapping[str, str]] = None) -> str:  # the full check (behind)
    """The sealed cells a word query matches, as (src, field, kind), in SQL on the live table:
    the index's keys still sealed there (``%(keys)s``), and every sealed cell past the cut-off
    (``%(after)s``) opened and matched by the index's own function (``%(q)s``); never a packed
    source's cell, only word-indexed kinds (``value_words``' rules); refused when the live
    table is not the one the answer was built on (``%(table)s``). ``bounded``: within
    ``%(lo)s`` .. ``%(hi)s`` (src); ``fields``: of ``%(fields)s`` only. Read in a session
    holding the reader key pack (the cut-off's cells are opened)."""
    names = names or {}
    return _rows_sql(lambda n: f"%({names.get(n, n)})s", bounded, fields)


def window(matched: tuple[np.ndarray, np.ndarray, Mapping[str, Any]], *,
           lo: Optional[int] = None, hi: Optional[int] = None,
           fields: Optional[Sequence[int]] = None) -> tuple[np.ndarray, np.ndarray]:
    """The answer's keys and kinds within src ``lo`` .. ``hi`` and of ``fields`` (when given)."""
    keys, kinds, _as_of = matched
    pick = np.ones(len(keys), dtype=bool)
    if lo is not None:
        src = keys >> FIELD_BITS
        pick &= (src >= lo) & (src <= hi)
    if fields is not None:
        pick &= np.isin(keys & ((1 << FIELD_BITS) - 1), np.asarray(list(fields)))
    return keys[pick], kinds[pick]


def known(matched: tuple[np.ndarray, np.ndarray, Mapping[str, Any]], **where: Any
          ) -> list[tuple[int, int, int]]:
    """A current index's rows (src, field, kind) within ``window``'s bounds."""
    keys, kinds = window(matched, **where)
    return [(int(k) >> FIELD_BITS, int(k) & ((1 << FIELD_BITS) - 1), int(t))
            for k, t in zip(keys, kinds)]


def part_sql(query: str, as_of: Mapping[str, Any], keys: Optional[np.ndarray] = None, *,
             lo: Optional[int] = None, hi: Optional[int] = None,
             fields: Optional[Sequence[int]] = None) -> tuple[str, list[Any]]:
    """The SQL (positional parameters, and their values) of a read's sealed cells, to read in
    the same statement as the plain cells' match (``UNION ALL``): ``keys`` None (the index is
    current): the cells past the cut-off only; else (behind) ``keys`` checked on the live
    table as well (module doc)."""
    values = {"keys": None if keys is None else keys.tolist(), "after": as_of["after"],
              "table": as_of["table"], "q": query, "lo": lo, "hi": hi,
              "fields": None if fields is None else list(fields)}
    order: list[str] = []

    def ph(name: str) -> str:
        order.append(name)
        return "%s"
    sql = _rows_sql(ph, lo is not None, fields is not None, keys=keys is not None)
    return sql, [values[n] for n in order]


def current(as_of: Mapping[str, Any], version: Any) -> bool:
    """Whether an index of ``as_of`` is current with the data version ``version`` a reader
    reads (``WordWindows.version``)."""
    return version is not None and str(version) == as_of["version"]


def rows_part(query: str, matched: tuple[np.ndarray, np.ndarray, Mapping[str, Any]], *,
              version: Any = None, lo: Optional[int] = None, hi: Optional[int] = None,
              fields: Optional[Sequence[int]] = None
              ) -> tuple[str, list[Any], list[tuple[int, int, int]]]:
    """``part_sql`` and ``known`` for one read with a resolved answer: (SQL, parameters, rows
    already known); current: the cells past the cut-off (none while current) and the keys as
    rows."""
    where = {"lo": lo, "hi": hi, "fields": fields}
    if current(matched[2], version):
        return (*part_sql(query, matched[2], **where), known(matched, **where))
    keys, _kinds = window(matched, **where)
    return (*part_sql(query, matched[2], keys, **where), [])


def refused(exc: BaseException) -> Optional[CellWordsError]:
    """``CellWordsError`` for a statement the table guard stopped (``_GUARD``), else None."""
    import psycopg
    if isinstance(exc, psycopg.errors.DivisionByZero):
        return CellWordsError("the sealed value words were built on another value_cells table "
                              "(swapped or compacted since): rebuild the index; refused, never "
                              "read as current")
    return None


def fence_sql(param: str) -> str:
    """The sealed cells' rows of ``value_words`` (row_no, src, field, words) a word read of the
    compatibility layer adds to its fenced match (``sqlite_compat.translate``): parameters
    ``<param>`` (the tsquery), ``<param>__sealed_keys``, ``<param>__sealed_after`` and
    ``<param>__sealed_table`` (the process's answer, filled by the connection:
    ``fill_fence``). ``words`` is NULL: the fence has already matched them."""
    names = {"keys": f"{param}__sealed_keys", "after": f"{param}__sealed_after",
             "table": f"{param}__sealed_table", "q": param}
    return ("SELECT (s.src << 20) | o.ord AS row_no, s.src, s.field, NULL::tsvector AS words "
            f"FROM ({rows_sql(names=names)}) s JOIN ontology.value_field_order o ON "
            "o.field = s.field")


FENCE_PARAM = re.compile(r"%\(([A-Za-z_][A-Za-z0-9_]*)__sealed_keys\)s")


def fill_fence(text: str, params: Mapping[str, Any], service: Any = None) -> dict[str, Any]:
    """``params`` with each fenced word read's sealed answer (``fence_sql``) filled in; the
    tsquery parameter is already tsquery text (``PgCompatConnection._word_queries``)."""
    out = dict(params)
    for name in sorted(set(FENCE_PARAM.findall(text))):
        keys, _kinds, as_of = ask(out[name], service)
        out[f"{name}__sealed_keys"] = keys.tolist()
        out[f"{name}__sealed_after"] = as_of["after"]
        out[f"{name}__sealed_table"] = as_of["table"]
    return out
