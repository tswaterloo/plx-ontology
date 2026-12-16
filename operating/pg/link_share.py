"""One read of each link type per business-views refresh, shared by every view of the run,
in every worker process (``business_views.Reader.link_rows`` is ``rows``).

Each view read the link types it follows itself (12-15: stock_history 45 s of link reads,
products 69 s, stock_monthly 60 s, mostly the same inventory link types). The refresh
(``business_views_parallel.build``) makes one folder for the run (``run``); the first view
of any worker that asks for a link type reads it from the store and leaves its rows there
(``get``: a pickle written by this run alone, in a folder only its user can open); every
other view, in that process or another, loads them. A per-type lock makes a second asker
wait for the first read instead of reading again. The folder goes with the run.

Every view's feed mark (``build_many``'s ``seen``) is taken by the refresh before the
folder is made, so a link changed after a shared read is after every mark: the views that
read it are stale and rebuilt next run, as when each view read it itself."""
from __future__ import annotations

import fcntl
import hashlib
import os
import pickle
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

PREFIX = "plx-bv-links-"


def rows(rd: Any, link_types: Sequence[str], tiers: Sequence[str] | None) -> list[tuple]:
    """``Reader.link_rows``: each link type is read once per Reader (with its ``share``:
    once per refresh, in any of its processes), at every tier, the first time any view asks
    for it; every later ask (the same view's or another's) takes it from the Reader's cache
    and keeps only the tiers it asked for. Each type's rows stay in the order the store
    gave them; the types come in the order asked. Every ask counts its link types in the
    views building now (``business_views_reads.took_links``), read or taken."""
    if not link_types:
        return []
    from operating.pg import business_views_reads as reads
    cache = rd._link_cache
    wanted = list(dict.fromkeys(link_types))
    missing = [t for t in wanted if t not in cache]
    if missing and rd.share is not None:
        for t in missing:
            def read(t: str = t) -> list[tuple]:
                with reads.attributed([t]):
                    return rd._link_rows([t], None)
            cache[t] = rd.share.get(t, read)
    elif missing:
        with reads.attributed(missing):
            got = rd._link_rows(missing, None)
        for t in missing:
            cache[t] = []
        for row in got:
            cache[row[3]].append(row)
    reads.took_links(wanted)
    keep = None if tiers is None else set(tiers)
    return [r for t in wanted for r in cache[t] if keep is None or r[4] in keep]


class LinkShare:
    """The run's folder of link rows by type."""

    def __init__(self, folder: str) -> None:
        self.folder = folder
        self.read = 0     # types this process read from the store
        self.loaded = 0   # types this process took from the folder

    def _path(self, link_type: str) -> str:
        return os.path.join(self.folder, hashlib.sha256(link_type.encode()).hexdigest()[:32])

    def get(self, link_type: str, read: Callable[[], list]) -> list:
        """The rows of ``link_type``: loaded when this run read them already, else
        ``read()`` and left for the others (written whole, then renamed: never half)."""
        path = self._path(link_type)
        with open(path + ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                if os.path.exists(path + ".pkl"):
                    with open(path + ".pkl", "rb") as f:
                        got = pickle.load(f)
                    if got[0] != link_type:   # a name clash of the hash: never taken
                        raise RuntimeError(f"link share holds {got[0]!r}, not {link_type!r}")
                    self.loaded += 1
                    return got[1]
                rows = read()
                tmp = f"{path}.{os.getpid()}.tmp"
                with open(tmp, "wb") as f:
                    pickle.dump((link_type, rows), f, protocol=pickle.HIGHEST_PROTOCOL)
                os.replace(tmp, path + ".pkl")
                self.read += 1
                return rows
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)


STALE_S = 24 * 3600   # a run folder this old was left by a killed refresh (a run is hours)


def sweep_stale(max_age_s: float = STALE_S, now: float | None = None) -> int:
    """Remove the run folders (``PREFIX``) a killed refresh left: this user's, older than
    ``max_age_s`` (by their newest change), never through a symlink; under this unit's
    process folders (``operating.tmp``) and, where earlier runs made them, the system temp
    folder. How many went (said on stderr when any)."""
    from operating.tmp import process_dir
    now = time.time() if now is None else now
    places = [process_dir().parent, Path(tempfile.gettempdir())]
    gone = 0
    for place in places:
        for path in list(place.glob(f"*/{PREFIX}*")) + list(place.glob(f"{PREFIX}*")):
            try:
                st = path.lstat()
                if (path.is_symlink() or not path.is_dir() or st.st_uid != os.getuid()
                        or now - st.st_mtime < max_age_s):
                    continue
                shutil.rmtree(path)
                gone += 1
            except OSError as exc:
                print(f"link share: {path} not swept: {type(exc).__name__}", file=sys.stderr,
                      flush=True)
    if gone:
        print(f"link share: {gone} leftover run folder(s) swept", file=sys.stderr, flush=True)
    return gone


@contextmanager
def run() -> Iterator[str]:
    """A folder for one refresh's link rows (mode 0700, under this process's own temp
    folder: ``operating.tmp.mkdtemp``), removed when the run ends; folders killed runs
    left are swept first (``sweep_stale``)."""
    from operating.tmp import mkdtemp
    sweep_stale()
    folder = mkdtemp(prefix=PREFIX)
    os.chmod(folder, 0o700)
    try:
        yield folder
    finally:
        try:
            shutil.rmtree(folder)
        except OSError as exc:   # said: a run's leftover folder holds link rows only
            print(f"link share: {folder} not removed: {type(exc).__name__}: {exc}",
                  file=sys.stderr, flush=True)


def open_share(folder: Any) -> LinkShare | None:
    """The share of ``folder`` (None: none, each Reader keeps its own)."""
    if not folder:
        return None
    if not os.path.isdir(folder):
        raise RuntimeError(f"link share folder {folder!r} is missing")
    return LinkShare(str(folder))
