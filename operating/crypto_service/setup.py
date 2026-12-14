"""Setting up the crypto service by hand (a person with root; never on deploy).

    python3 -m operating.crypto_service.setup make-credentials --dir /etc/plx/credentials/crypto
    python3 -m operating.crypto_service.setup public-key --dir /etc/plx/credentials/crypto
    python3 -m operating.crypto_service.setup install-keytable --dsn postgresql:///plx

``make-credentials`` writes the interim KEKs (``kek-K1``, ``kek-K2``) and the capture wrapping
key (``capture-x25519``), 32 random bytes each, mode 0400, refusing to overwrite: the unit's
``LoadCredential=`` hands them to the service's user only. ``public-key`` prints the capture
key's public half (hex) for the service config's ``capture_public_key``: public, so capture and
the conversion runner need no credential. ``install-keytable`` creates ``crypto_svc.data_keys``.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Optional, Sequence

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

NAMES = ("kek-K1", "kek-K2", "capture-x25519")


def make_credentials(directory: Path) -> list[str]:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    made = []
    for name in NAMES:
        fd = os.open(directory / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
        with os.fdopen(fd, "wb") as handle:
            handle.write(os.urandom(32))
        made.append(name)
    return made


def public_key(directory: Path) -> str:
    raw = (directory / "capture-x25519").read_bytes()
    return X25519PrivateKey.from_private_bytes(raw).public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for cmd in ("make-credentials", "public-key"):
        sub.add_parser(cmd).add_argument("--dir", required=True)
    sub.add_parser("install-keytable").add_argument("--dsn", required=True)
    args = ap.parse_args(argv)
    if args.cmd == "make-credentials":
        print("made", ", ".join(make_credentials(Path(args.dir))))
    elif args.cmd == "public-key":
        print(public_key(Path(args.dir)))
    else:
        import psycopg
        from operating.crypto_service.keystore import PgKeyTable
        PgKeyTable(lambda: psycopg.connect(args.dsn)).install()
        print("crypto_svc.data_keys ready")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
