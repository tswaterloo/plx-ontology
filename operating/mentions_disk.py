"""Identifier mentions of a document text, kept on disk by the text's SHA-256.

``ontology.mentions.extract`` of a text is a pure function of the text and the extractor
code. ``plx.documents`` reads it for every readable original's text on every identifier
search (``EvidenceTools._original_documents_in``), and every Ask session runs its tools in
fresh host processes, so a memo held in one process (``_text_mentions``) never served the
next session: live 12-15, a cold host spent 2.7-4.4 s of a 4-8 s originals search
extracting the mentions of the same 122 texts again.

A :class:`MentionsDisk` keeps each text's mentions in
``<state>/text-mentions/<code>/u<uid>/<sha[:2]>/<sha>.json``. ``code`` is
``ontology.mention_cache.extractor_code`` (the one definition of what extracted mentions
are a function of: the extractor, the identifier grammar and its modules, units included,
the page layout, the Python version), so a change to any of them reads nothing an earlier
code wrote; the folders of all but the newest ``KEEP_CODES`` codes are swept when a
process starts a new one. Each user keeps its own folder, owner-only (0700 folders, 0600
files, as the originals store's extractions): the API's hosts and the owner's processes run
as different users, and a folder one of them made owner-only could never be written by the
other. Only ``text-mentions`` and the code folders, which hold no data, are shared with the
state's group. Reader-independent: a file holds what the extractor found in one text, and is
read only by a caller that already opened that text through its own gate (the key is the
SHA-256 of the text it holds). A file that does not read back as exactly this format, code
and text is a miss (logged), never a result; a write that fails is logged once and the
mentions are returned as derived.
"""

from __future__ import annotations

import functools
import json
import logging
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any, Mapping, Sequence

DIR = "text-mentions"
FORMAT = "plx-text-mentions/v1"
KEEP_CODES = 2            # code folders kept: the current one and the newest other
_SHA = re.compile(r"^[0-9a-f]{64}$")
_CODE = re.compile(r"^[0-9a-f]{16}$")
_LOG = logging.getLogger(__name__)
SHARED_MODE = 0o2770      # text-mentions and its code folders: no data, every user's folder
OWN_MODE = 0o700          # a user's folder and its shards
FILE_MODE = 0o600


@functools.lru_cache(maxsize=1)
def code() -> str:
    """What the kept mentions were derived under (``mention_cache.extractor_code``)."""
    from ontology.mention_cache import extractor_code
    return extractor_code()[:16]


def _mkdir(folder: Path, mode: int) -> None:
    if folder.is_dir():
        return
    try:
        folder.mkdir(mode=mode)
        os.chmod(folder, mode)   # the umask narrows mkdir's mode
    except FileExistsError:
        pass


class MentionsDisk:
    """The kept mentions under ``state_dir`` (see the module docstring)."""

    def __init__(self, state_dir: str | Path, *, uid: int | None = None) -> None:
        self.base = Path(state_dir) / DIR
        self.uid = os.geteuid() if uid is None else uid
        self.root = self.base / code() / f"u{self.uid}"
        self.writable = True   # False after a write the file system refused (logged once)

    def _path(self, text_sha256: str) -> Path:
        return self.root / text_sha256[:2] / f"{text_sha256}.json"

    def get(self, text_sha256: str) -> tuple[dict[str, Any], ...] | None:
        """The kept mentions of the text with this SHA-256, or None (not kept, or a file
        that does not read back as this format, code and text: logged)."""
        if not _SHA.match(text_sha256):
            return None
        path = self._path(text_sha256)
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as error:
            _LOG.warning(json.dumps({"mentions_disk": "unreadable",
                                     "error": type(error).__name__}))
            return None
        try:
            value = json.loads(raw)
        except ValueError:
            value = None
        if not (isinstance(value, Mapping) and value.get("format") == FORMAT
                and value.get("code") == code() and value.get("text_sha256") == text_sha256
                and isinstance(value.get("mentions"), list)
                and all(isinstance(m, dict) for m in value["mentions"])):
            _LOG.warning(json.dumps({"mentions_disk": "invalid_file"}))
            return None
        return tuple(value["mentions"])

    def put(self, text_sha256: str, found: Sequence[Mapping[str, Any]]) -> bool:
        """Keep ``found`` for the text with this SHA-256 (written whole or not at all);
        False when it could not be written (logged)."""
        if not _SHA.match(text_sha256) or not self.writable:
            return False
        path = self._path(text_sha256)
        try:
            body = json.dumps({"format": FORMAT, "code": code(), "text_sha256": text_sha256,
                               "mentions": [dict(m) for m in found]},
                              ensure_ascii=False, sort_keys=True).encode("utf-8")
            exact = json.loads(body)["mentions"] == [dict(m) for m in found]
        except (TypeError, ValueError) as error:
            _LOG.warning(json.dumps({"mentions_disk": "not_written",
                                     "error": type(error).__name__}))
            return False
        if not exact:
            # a value JSON does not keep as it is (a tuple, a non-string key): not kept,
            # so a later read never differs from a fresh extraction
            _LOG.warning(json.dumps({"mentions_disk": "not_json_exact"}))
            return False
        tmp = None
        try:
            started = not self.root.is_dir()
            for folder, mode in ((self.base, SHARED_MODE), (self.root.parent, SHARED_MODE),
                                 (self.root, OWN_MODE), (path.parent, OWN_MODE)):
                _mkdir(folder, mode)
            if started:
                self.sweep()
            fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
            with os.fdopen(fd, "wb") as out:
                out.write(body)
            os.chmod(tmp, FILE_MODE)
            os.replace(tmp, path)
            tmp = None
            return True
        except OSError as error:
            # a read-only or full state: said once, then this process keeps none
            self.writable = False
            _LOG.warning(json.dumps({"mentions_disk": "not_written_stopped",
                                     "error": type(error).__name__}))
            return False
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def sweep(self) -> int:
        """Remove this user's folders of all but the newest ``KEEP_CODES`` code folders
        (the current code always kept; the others newest first by modification time), and
        a code folder left empty. Another user's folder is that user's to sweep. Returns
        the folders removed (logged)."""
        current = self.root.parent
        try:
            others = sorted((p for p in self.base.iterdir()
                             if p.is_dir() and _CODE.match(p.name) and p != current),
                            key=lambda p: p.stat().st_mtime_ns, reverse=True)
        except OSError as error:
            _LOG.warning(json.dumps({"mentions_disk": "sweep_unreadable",
                                     "error": type(error).__name__}))
            return 0
        removed, failed = 0, 0
        for old in others[KEEP_CODES - 1:]:
            mine = old / self.root.name
            try:
                if mine.is_dir():
                    shutil.rmtree(mine)
                    removed += 1
                if not any(old.iterdir()):
                    old.rmdir()
            except OSError:
                failed += 1
        if removed or failed:
            (_LOG.warning if failed else _LOG.info)(json.dumps(
                {"mentions_disk": "swept", "removed": removed, "failed": failed}))
        return removed


_HELD: dict[str, MentionsDisk] = {}


def for_dir(state_dir: str | Path | None) -> MentionsDisk | None:
    """The one :class:`MentionsDisk` of a state directory in this process (None: none)."""
    if state_dir is None:
        return None
    key = str(state_dir)
    disk = _HELD.get(key)
    if disk is None:
        disk = _HELD.setdefault(key, MentionsDisk(state_dir))
    return disk
