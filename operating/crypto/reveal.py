"""Operator CLI: reveal vault tokens through the audited operator door (business rule 2, 11-30).

    python3 -m operating.crypto.reveal --principal claude-code --purpose "check PO 1234 buyer" \\
        tk_aaaa... tk_bbbb...                  # one line per token: token<TAB>value
    psql -d plx -c "SELECT ... " | python3 -m operating.crypto.reveal --principal claude-code \\
        --purpose "who sent the late PO mail"     # stdin with every token replaced

Every call is recorded twice before anything is shown: the door's audit file (principal,
purpose, the tokens; never the values) and the vault's own access log (``vault.reveal``). The
door is off unless its policy file says ``enabled: true`` and names the principal; turning it
off is editing that file (soft) or removing the operator principal from the identity KMS key
policy (hard). Streamed input is read in blocks of ``BLOCK`` lines, one door call per block (a
psql result of any size is revealed whole, block after block; nothing is skipped).
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
from typing import Iterable, Iterator, Sequence, TextIO

from operating.crypto.envelope import Unreadable
from operating.crypto.errors import CryptoError
from operating.crypto.identity import TOKEN_RE, operator_vault
from operating.crypto.operator_door import FileAuditSink, OperatorDoor

POLICY_ENV = "PLX_OPERATOR_DOOR_POLICY"
AUDIT_ENV = "PLX_OPERATOR_DOOR_AUDIT"
DEFAULT_POLICY = "/etc/plx/operator-door.json"
DEFAULT_AUDIT = "/data/plx-state/crypto/operator-door.jsonl"
BLOCK = 2000


def door() -> OperatorDoor:
    # the operator's own vault login (the full-reader role): the app login is refused '*'
    v = operator_vault()
    return OperatorDoor(v.envelope, Path(os.environ.get(POLICY_ENV, DEFAULT_POLICY)),
                        FileAuditSink(Path(os.environ.get(AUDIT_ENV, DEFAULT_AUDIT))), v)


def _shown(value: object) -> str:
    if isinstance(value, Unreadable):
        return f"<unreadable: {type(value.error).__name__}>"
    return str(value)


def reveal_tokens(d: OperatorDoor, principal: str, purpose: str, tokens: Sequence[str]
                  ) -> dict[str, str]:
    wanted = sorted(set(tokens))
    if not wanted:
        return {}
    return dict(zip(wanted, (_shown(v) for v in d.detokenize(principal, purpose, wanted))))


def reveal_stream(d: OperatorDoor, principal: str, purpose: str, lines: Iterable[str]
                  ) -> Iterator[str]:
    block: list[str] = []
    for line in lines:
        block.append(line)
        if len(block) >= BLOCK:
            yield from _block(d, principal, purpose, block)
            block = []
    if block:
        yield from _block(d, principal, purpose, block)


def _block(d: OperatorDoor, principal: str, purpose: str, block: list[str]) -> Iterator[str]:
    found = reveal_tokens(d, principal, purpose,
                          [t for line in block for t in TOKEN_RE.findall(line)])
    for line in block:
        yield TOKEN_RE.sub(lambda m: found[m.group(0)], line) if found else line


def main(argv: Sequence[str] | None = None, stdin: TextIO = sys.stdin,
         stdout: TextIO = sys.stdout, d: OperatorDoor | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m operating.crypto.reveal")
    ap.add_argument("--principal", required=True, help="who reads (the agent session, a person)")
    ap.add_argument("--purpose", required=True, help="why, recorded with every reveal")
    ap.add_argument("tokens", nargs="*", help="tokens; none: replace tokens in stdin")
    a = ap.parse_args(argv)
    try:
        d = d or door()
        if a.tokens:
            bad = [t for t in a.tokens if not TOKEN_RE.fullmatch(t)]
            if bad:
                print(f"{len(bad)} arguments are not vault tokens (tk_ and 26 base32 "
                      "characters)", file=sys.stderr)
                return 2
            for token, value in reveal_tokens(d, a.principal, a.purpose, a.tokens).items():
                stdout.write(f"{token}\t{value}\n")
            return 0
        for line in reveal_stream(d, a.principal, a.purpose, stdin):
            stdout.write(line)
        return 0
    except CryptoError as error:   # refused, audit failed, vault down: said, nothing shown
        print(f"reveal refused: {type(error).__name__}: {error}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
