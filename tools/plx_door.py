#!/usr/bin/env python3
"""The operator door for SQL (business rule 11-30): developers and coding agents read message text
in plaintext through the app's keys, psql-style, every statement recorded first; revoked by one
switch. docs/data-protection.md 13.5.

    python3 tools/plx_door.py --principal claude-code --purpose "check said of PO 1234 mails" \\
        -c "SELECT d.handle, d.subject, d.said FROM plx_door.emails() d JOIN biz.emails e
            USING (handle) WHERE e.received_date = '2026-11-28'"
    echo "SELECT ..." | python3 tools/plx_door.py --principal t3-code --purpose "..."

What it does, in order: the policy (``operating.crypto.operator_door``: ``enabled`` and the
principal, read on every call; ``PLX_OPERATOR_DOOR_POLICY``) or a refusal; one audit line
(who, why, when, the statement as written, then the row count; mode 600, fsynced; a failed
write means nothing is read; ``PLX_OPERATOR_DOOR_AUDIT``); a connection with the comms
database-open key loaded (``comms.attach``: the KMS key policy must let this process unwrap
it, the hard switch); the statement in a READ ONLY transaction; rows printed as TSV. The
``plx_door`` schema (``operating.crypto.comms_setup``) has one function per comms table,
``plx_door.<table>()``, its row key and text opened; any other SQL may call ``plx_open_text``
/ ``plx_open_body`` itself.

Revoking: ``enabled: false`` in the policy file (the next call is refused), or the operator
principal removed from the comms KMS key policy (the key does not unwrap: nothing opens).
A raw psql login sees ciphertext either way.
"""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import sys
from typing import Any, Optional, Sequence
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from operating.crypto.operator_door import FileAuditSink, OperatorDoor  # noqa: E402

# the same names as the vault's reveal door (operating.crypto.reveal): one policy, one log
POLICY_ENV = "PLX_OPERATOR_DOOR_POLICY"
AUDIT_ENV = "PLX_OPERATOR_DOOR_AUDIT"
DEFAULT_POLICY = "/etc/plx/operator-door.json"
DEFAULT_AUDIT = "/data/plx-state/crypto/operator-door.jsonl"


class SqlDoor(OperatorDoor):
    """``OperatorDoor`` for a SQL statement over the opened tables (its policy and audit)."""

    def sql(self, principal: str, purpose: str, statement: str, connect: Any,
            out: Any = sys.stdout) -> int:
        self._allow(principal)
        self._record(principal, purpose, "sql", statement=statement,
                     sha256=hashlib.sha256(statement.encode("utf-8")).hexdigest())
        from operating.crypto import comms
        with connect() as conn:
            # the door opens every column whatever the switch, with the database-open key
            comms.attach(conn, {comms.SWITCH: "read", comms.REHEARSAL_ENV: "1",
                                comms.KEYS_ENV: "writer"})
            conn.read_only = True
            with conn.transaction():
                cur = conn.execute(statement)
                if cur.description is None:
                    n = 0
                else:
                    out.write("\t".join(d.name for d in cur.description) + "\n")
                    n = 0
                    for row in cur:
                        out.write("\t".join(_cell(d.name, v) for d, v in
                                            zip(cur.description, row)) + "\n")
                        n += 1
        self._record(principal, purpose, "sql_done", sha256=hashlib.sha256(
            statement.encode("utf-8")).hexdigest(), rows=n)
        return n


def _cell(name: str, value: Any) -> str:
    if value is None:
        return "\\N"
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        if name == "body":   # a document text chunk: its zlib text
            try:
                return zlib.decompress(raw).decode("utf-8", "replace").replace("\t", " ") \
                    .replace("\n", "\\n")
            except zlib.error:
                pass
        return "\\x" + raw.hex()
    return str(value).replace("\t", " ").replace("\n", "\\n")


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="tools/plx_door.py", description=__doc__.split("\n")[0])
    ap.add_argument("--principal", required=True, help="who reads (the agent session, you)")
    ap.add_argument("--purpose", required=True, help="why (recorded)")
    ap.add_argument("-c", "--command", help="the SQL (default: stdin)")
    ap.add_argument("--dsn", default=os.environ.get("PLX_PG_DSN", ""),
                    help="business database (default PLX_PG_DSN)")
    a = ap.parse_args(argv)
    statement = a.command if a.command is not None else sys.stdin.read()
    door = SqlDoor(None, Path(os.environ.get(POLICY_ENV, DEFAULT_POLICY)),  # type: ignore[arg-type]
                   FileAuditSink(Path(os.environ.get(AUDIT_ENV, DEFAULT_AUDIT))))
    from operating.pg import pool
    door.sql(a.principal, a.purpose, statement,
             lambda: pool.connect(a.dsn or None, attach_keys=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
