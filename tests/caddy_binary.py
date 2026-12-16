"""The Caddy binary the tests that need a real one use: the host's own ``caddy`` when it has
one, else a pinned release downloaded once into a cache and checked against its SHA-512 (the
Sparks have none). Never skip-when-missing for a core test: ``find()`` raises when no binary can
be had, so the test errors instead of passing unrun."""

from __future__ import annotations

import hashlib
import os
import platform
import shutil
import tarfile
import tempfile
import urllib.request
from pathlib import Path

VERSION = "2.11.7"
# from caddy_2.11.7_checksums.txt of the release
SHA512 = {
    "amd64": "a7a433a1b133efc3c8d10eb0b99d52a24b5ef5c322dc77f5282182b1c0402139ab83f3a99f0c52409df77d20123fb0b523edad8a66d8f5e49136197bf61ef0e7",
    "arm64": "3db36ba90c7a6e8dda40ee3dd71fa08844c76b5fb08f61b31e5e78d2ed38e71c51dc7baed875e50d1ca1279196e84302967237386ae87c91ae9f2aaceada682e",
}
URL = "https://github.com/caddyserver/caddy/releases/download/v{v}/caddy_{v}_linux_{arch}.tar.gz"


def find() -> str:
    found = shutil.which("caddy")
    if found:
        return found
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine())
    if arch is None or platform.system() != "Linux":
        raise RuntimeError(f"no caddy on PATH and no pinned build for {platform.system()} "
                           f"{platform.machine()}")
    cache = Path(os.environ.get("PLX_TEST_TOOLS", Path.home() / ".cache" / "plx-test-tools"))
    binary = cache / f"caddy-{VERSION}-{arch}"
    if binary.is_file() and os.access(binary, os.X_OK):
        return str(binary)
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache) as tmp:
        archive = Path(tmp) / "caddy.tar.gz"
        with urllib.request.urlopen(URL.format(v=VERSION, arch=arch), timeout=120) as resp:
            archive.write_bytes(resp.read())
        if hashlib.sha512(archive.read_bytes()).hexdigest() != SHA512[arch]:
            raise RuntimeError("the downloaded caddy does not match its pinned SHA-512")
        with tarfile.open(archive) as tar:
            member = tar.getmember("caddy")
            staged = Path(tmp) / "caddy"
            staged.write_bytes(tar.extractfile(member).read())
        staged.chmod(0o755)
        os.replace(staged, binary)   # atomic: a parallel run sees all of it or none
    return str(binary)
