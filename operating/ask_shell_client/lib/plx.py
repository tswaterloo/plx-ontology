"""The person's data inside the Ask workspace (``operating/ask_shell.py``), standard library only.

Every call goes to the workspace's broker (``$PLX_BROKER``), which runs it as the person through
plx.sql, plx.search or plx.open: the same views, permissions and markings (a withheld cell reads
None and is named in ``withheld``). There is no database connection here.

Python::

    import plx
    df = plx.sql("SELECT ...")      # every row; a pandas DataFrame when pandas is installed
    df.attrs["withheld"], df.attrs["result"], df.attrs["read_from"]
    plx.sql(describe=True)          # the views and their columns (plx.sql's describe)
    plx.search("words", sources=["graph_mail"]);  plx.open("<handle>")

Shell: ``psql -c "SELECT ..."`` / ``plx-sql`` (``--csv``, ``--json``, ``-A``, ``-t``, ``-F``,
``-f file``, stdin; ``\\d`` and ``\\d <view>`` describe), ``plx-search "words"``,
``plx-read <handle>``."""
from __future__ import annotations

import base64
import builtins
import datetime as _dt
import decimal as _decimal
import json
import os
import socket
import sys
import warnings
from typing import Any, Iterator

__all__ = ["sql", "search", "open", "describe", "Rows", "BrokerError"]


class BrokerError(RuntimeError):
    """The broker refused or the tool answered an error (its text says why)."""


def _ask(request: dict) -> dict:
    path = os.environ.get("PLX_BROKER", "/plx/broker.sock")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.connect(path)
        s.sendall(json.dumps(request).encode("utf-8") + b"\n")
        buf = bytearray()
        while True:
            chunk = s.recv(1 << 20)
            if not chunk:
                break
            buf += chunk
            if buf.endswith(b"\n"):
                break
    if not buf:
        raise BrokerError("the broker closed the connection without a reply")
    reply = json.loads(bytes(buf))
    if not reply.get("ok"):
        detail = reply.get("detail")
        if not isinstance(detail, str):
            detail = json.dumps(detail, ensure_ascii=False) if detail is not None else ""
        raise BrokerError(f"{reply.get('error')}: {detail}".rstrip(": "))
    return reply


def _decode(value: Any) -> Any:
    if isinstance(value, dict):
        tag = value.get("__plx__")
        if tag is not None and set(value) == {"__plx__", "v"}:
            v = value["v"]
            if tag == "decimal":
                return _decimal.Decimal(v)
            if tag == "datetime":
                return _dt.datetime.fromisoformat(v)
            if tag == "date":
                return _dt.date.fromisoformat(v)
            if tag == "time":
                return _dt.time.fromisoformat(v)
            if tag == "bytes":
                return base64.b64decode(v)
        return {k: _decode(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_decode(v) for v in value]
    return value


class Rows(list):
    """Every row of a plx.sql result as dicts (when pandas is not installed), with the
    result's ``columns``, ``withheld``, ``result`` (sql://...), ``read_from`` and
    ``complete``."""
    columns: list
    attrs: dict


def _stream(head: dict) -> Iterator[list]:
    offset = 0
    while offset is not None and offset < head["row_count"]:
        page = _ask({"op": "rows", "result": head["result"], "offset": offset})
        for row in page["rows"]:
            yield _decode(row)
        offset = page["next"]


def _query(args: dict) -> tuple[dict, list[list]]:
    head = _ask({"op": "call", "tool": "plx.sql", "args": args})
    if "columns" not in head:   # describe, names and other modes: the tool's own answer
        return head, []
    return head, list(_stream(head))


def _attrs(head: dict) -> dict:
    return {"result": head.get("result"), "withheld": head.get("withheld") or [],
            "read_from": head.get("read_from"), "complete": head.get("complete", True),
            **({"primary_because": head["primary_because"]}
               if head.get("primary_because") else {})}


def sql(statement: str | None = None, **args: Any) -> Any:
    """One plx.sql call as the person: ``statement`` is its ``sql``; other plx.sql arguments
    (``over``, ``describe``, ``names``, ``measure``, ...) by name. A result's every row comes
    back: a pandas DataFrame (``attrs``: result, withheld, read_from, complete) when pandas is
    installed, else ``Rows``. A mode with no rows returns plx.sql's answer as a dict."""
    if statement is not None:
        args = {"sql": statement, **args}
    head, rows = _query(args)
    if "columns" not in head:
        return head.get("result")
    attrs = _attrs(head)
    if not attrs["complete"]:
        warnings.warn(f"{attrs['result']}: plx.sql did not keep every row of this result "
                      f"(see attrs/meta)", stacklevel=2)
    try:
        import pandas
    except ImportError:
        out = Rows(dict(zip(head["columns"], r)) for r in rows)
        out.columns, out.attrs = list(head["columns"]), {**attrs, "meta": head.get("meta")}
        return out
    frame = pandas.DataFrame(rows, columns=head["columns"])
    frame.attrs.update(attrs)
    return frame


def describe(view: Any = True) -> Any:
    return sql(describe=view)


def search(query: str | None = None, **args: Any) -> Any:
    """plx.search as the person (its arguments by name)."""
    if query is not None:
        args = {"query": query, **args}
    return _decode(_ask({"op": "call", "tool": "plx.search", "args": args})["result"])


def open(citation: Any = None, **args: Any) -> Any:  # noqa: A001 - plx.open's own name
    """plx.open as the person: one handle (or ``citations=[...]``; ``text_offset`` pages)."""
    if citation is not None:
        args = {"citation": citation, **args}
    return _decode(_ask({"op": "call", "tool": "plx.open", "args": args})["result"])


# --------------------------------------------------------------------------------------------
# command line

def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str)
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    return str(value)


def _statements(text: str) -> list[str]:
    """``text``'s statements, split on ``;`` outside quotes; ``\\d`` lines kept as their own."""
    out, cur, quote = [], [], None
    for line in text.splitlines(keepends=True):
        if quote is None and not "".join(cur).strip() and line.strip().startswith("\\"):
            out.append(line.strip())
            continue
        for ch in line:
            if quote:
                quote = None if ch == quote else quote
            elif ch in ("'", '"'):
                quote = ch
            elif ch == ";":
                out.append("".join(cur))
                cur = []
                continue
            cur.append(ch)
    out.append("".join(cur))
    return [s.strip() for s in out if s.strip()]


def _print_rows(head: dict, rows: list, fmt: str, sep: str, tuples_only: bool,
                out: Any) -> None:
    cols = head["columns"]
    if fmt == "csv":
        import csv
        w = csv.writer(out, lineterminator="\n")
        if not tuples_only:
            w.writerow(cols)
        for r in rows:
            w.writerow([_text(v) for v in r])
    elif fmt == "json":
        for r in rows:
            out.write(json.dumps(dict(zip(cols, r)), ensure_ascii=False, default=str) + "\n")
    elif fmt == "unaligned":
        if not tuples_only:
            out.write(sep.join(cols) + "\n")
        for r in rows:
            out.write(sep.join(_text(v) for v in r) + "\n")
    else:
        cells = [[_text(v).replace("\n", "\\n") for v in r] for r in rows]
        widths = [max([len(c)] + [len(r[i]) for r in cells]) for i, c in enumerate(cols)]
        if not tuples_only:
            out.write(" | ".join(c.ljust(w) for c, w in zip(cols, widths)).rstrip() + "\n")
            out.write("-+-".join("-" * w for w in widths) + "\n")
        for r in cells:
            out.write(" | ".join(v.ljust(w) for v, w in zip(r, widths)).rstrip() + "\n")
    if not tuples_only and fmt in ("aligned", "unaligned"):
        out.write(f"({len(rows)} row{'s' if len(rows) != 1 else ''})\n")
    notes = [f"result {head['result']}", f"read from the {head.get('read_from')}"]
    if head.get("primary_because"):
        notes.append(f"primary because {head['primary_because']}")
    if head.get("withheld"):
        notes.append("withheld from this person (NULL): "
                     + json.dumps(head["withheld"], ensure_ascii=False, default=str))
    if not head.get("complete", True):
        notes.append("NOT every row was kept: " + json.dumps(head.get("meta"), default=str))
    sys.stderr.write("-- " + "; ".join(notes) + "\n")


def _sql_main(argv: list[str]) -> int:
    fmt, sep, tuples_only, texts, raw = "aligned", "|", False, [], None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-c", "--command"):
            i += 1
            texts.append(argv[i])
        elif a in ("-f", "--file"):
            i += 1
            with builtins.open(argv[i], encoding="utf-8") as fh:
                texts.append(fh.read())
        elif a == "--csv":
            fmt = "csv"
        elif a == "--json":
            fmt = "json"
        elif a in ("-A", "--no-align"):
            fmt = "unaligned"
        elif a in ("-t", "--tuples-only"):
            tuples_only = True
        elif a in ("-F", "--field-separator"):
            i += 1
            sep = argv[i]
        elif a == "--args":   # plx.sql's own arguments as JSON (over, names, measure, ...)
            i += 1
            raw = json.loads(argv[i])
        elif a in ("-d", "-h", "-p", "-U", "--dbname", "--host", "--port", "--username"):
            i += 1   # a connection option: the person's data is the only database here
        elif a in ("-X", "-q", "--quiet", "-w", "--no-password", "--no-psqlrc"):
            pass
        elif a.startswith("-"):
            sys.stderr.write(f"plx-sql: unknown option {a}\n")
            return 2
        else:
            pass   # a database name: the person's data is the only database here
        i += 1
    if raw is not None:
        texts = []
        work = [raw]
    else:
        if not texts:
            texts = [sys.stdin.read()]
        work = []
        for text in texts:
            for st in _statements(text):
                if st in ("\\d", "\\dv", "\\dt", "\\d+"):
                    work.append({"describe": True})
                elif st.startswith("\\d"):
                    work.append({"describe": st.split(None, 1)[1].strip()})
                elif st.startswith("\\"):
                    sys.stderr.write(f"plx-sql: {st.split()[0]} is not available here\n")
                    return 2
                else:
                    work.append({"sql": st})
    code = 0
    for args in work:
        try:
            head, rows = _query(args)
        except BrokerError as exc:
            sys.stderr.write(f"ERROR: {exc}\n")
            code = 1
            continue
        if "columns" not in head:
            sys.stdout.write(json.dumps(head.get("result"), ensure_ascii=False, indent=1,
                                        default=str) + "\n")
            continue
        _print_rows(head, rows, fmt, sep, tuples_only, sys.stdout)
    return code


def _main(argv: list[str]) -> int:
    if not argv:
        sys.stderr.write("usage: python3 -m plx sql|search|read ...\n")
        return 2
    cmd, rest = argv[0], argv[1:]
    if cmd == "sql":
        return _sql_main(rest)
    try:
        if cmd == "search":
            if rest and rest[0] == "--args":
                got = search(**json.loads(rest[1]))
            else:
                got = search(" ".join(rest))
        elif cmd == "read":
            if rest and rest[0] == "--args":
                got = open(**json.loads(rest[1]))
            elif len(rest) >= 3 and rest[1] == "--offset":
                got = open(rest[0], text_offset=int(rest[2]))
            elif len(rest) == 1:
                got = open(rest[0])
            else:
                sys.stderr.write("usage: plx-read <handle> [--offset N] | --args JSON\n")
                return 2
        else:
            sys.stderr.write(f"unknown command {cmd}\n")
            return 2
    except BrokerError as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return 1
    sys.stdout.write(json.dumps(got, ensure_ascii=False, indent=1, default=str) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
