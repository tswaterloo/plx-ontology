"""Files the model makes for the person outside a chat: a chart saved as a Word, PowerPoint
or PDF file, a brief's attachment, an answer saved to SharePoint when no file was made of
it. Owner 12-14: no house layout; these used to be laid out here and are now made the way
Ask makes any file: an Ask run for the person (their reads, their door) with
``plx.build_file`` and Anthropic's file skills (``make``).

* **One definition** (``make``): the question names the file (kind and name) and carries
  what the person was shown, as it was shown; the run's answer must hold a kept file of
  that kind (``documents``) or nothing is made and what the model said is the reason.
  ``instruct_api`` makes its drafted documents with it too.
* **In the background** (``ModelFilesMixin``): a run takes minutes, longer than a request
  may wait at the proxy, so ``model_file_start`` answers at once (``running``; the same
  request from the same person while its run goes on joins it, ``_model_file_claim``) and
  the page follows ``model_file_state``: ``made`` (the file, kept for the person only), ``running``
  or ``not_made`` (why). A run not done after ``STALE_SECONDS`` is said as stopped.
* **What it may carry**: the person's own words or a chart they were shown (its rows and
  what it says of them, ``plain_files.chart_table``/``chart_notes``), or a chat of theirs
  (its answer, read from their own work log). At most ``MAX_BRIEF`` characters (said,
  never cut). Nothing is sent or written: the file is kept for the person; attaching it
  to an email or saving it to SharePoint goes through those desks' own confirms.

Evidence: isolated-fixture (``operator_api/tests/test_model_files.py``)."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from pydantic import BaseModel, ConfigDict, Field

from .errors import UserFacing

LOG = logging.getLogger("operator_api.model_files")
KINDS = {"docx": "Word", "pptx": "PowerPoint", "pdf": "PDF", "xlsx": "Excel", "csv": "CSV"}
MAX_BRIEF = 400_000          # characters of what the person was shown, handed to the run
STALE_SECONDS = float(os.environ.get("PLX_MODEL_FILE_STALE_SECONDS") or 1800)
_JOB = re.compile(r"^mf_[0-9a-f]{20}$")
_FILE_URL = re.compile(r"^/api/instruct/files/(f_[0-9a-f]{24})$")
_CLAIMS_LOCK = threading.Lock()


def _field(obj: Any, key: str) -> Any:
    return obj.get(key) if isinstance(obj, Mapping) else getattr(obj, key, None)


def make(backend: Any, reader: Any, kind: str, name: str, brief: str) -> str:
    """The file id of ``name`` (``kind``) the model made in an Ask run for the reader from
    ``brief``; ``UserFacing`` with what the model answered when it made none of that kind."""
    from . import models as m
    from .tiles import _consume
    question = (f"Make the file {name} ({kind}) from what is below, which I was shown: "
                "every word, figure and [placeholder] as it is, designed as the document it "
                f"is. Build it with plx.build_file and keep it as {name}; then say in one "
                f"line what it holds.\n\n{brief}")
    answer = _consume(backend.ask(reader, m.AskRequest(question=question), quiet=True))
    made = [d for d in _field(answer, "documents") or ()
            if str(_field(d, "kind") or "") == kind
            and _FILE_URL.fullmatch(str(_field(d, "download_url") or ""))]
    made.sort(key=lambda d: _field(d, "name") != name)   # the one named as asked first
    if not made:
        said = str(_field(answer, "direct_answer") or "")[:600]
        raise UserFacing("document_not_made", f"The {kind} file {name} was not made"
                         + (f": {said}" if said else "; ask again."), 502)
    return _FILE_URL.fullmatch(str(_field(made[0], "download_url"))).group(1)


def chart_brief(chart: Mapping[str, Any]) -> str:
    """A chart as the person saw it, for the model: its title, kind, what it says of its
    numbers and every row it holds (``ValueError`` when its values do not line up)."""
    from operating import plain_files
    rows = plain_files.chart_table(chart)
    lines = [f"A {chart.get('kind') or 'chart'} chart: {plain_files.clean(chart.get('title') or '')}",
             *plain_files.chart_notes(chart),
             "Its rows (draw the chart from them):",
             *("\t".join("" if v is None else str(v) for v in r) for r in rows)]
    if chart.get("sql"):
        lines.append("Read with: " + " ".join(plain_files.clean(chart["sql"]).split()))
    return "\n".join(lines)


class ModelFilesMixin:
    """``/api/model-files``: start a file the model makes, and follow it."""

    def _model_files_dir(self) -> Optional[Path]:
        state = getattr(self, "state_dir", None)
        return Path(state) / "model-files" if state else None

    def _model_file_path(self, reader: Any, job_id: str) -> Optional[Path]:
        root = self._model_files_dir()
        if root is None:
            return None
        who = hashlib.sha256(str(reader.key).encode()).hexdigest()[:24]
        return root / who / f"{job_id}.json"

    def _model_file_put(self, reader: Any, job_id: str, state: Mapping[str, Any]) -> None:
        path = self._model_file_path(reader, job_id)
        if path is None:
            self.__dict__.setdefault("_model_file_mem", {})[(reader.key, job_id)] = dict(state)
            return
        from operating.file_modes import keep_private
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        keep_private(path.parent.parent, 0o700)
        keep_private(path.parent, 0o700)
        tmp = path.with_name(f".{job_id}.{secrets.token_hex(4)}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(state))
        os.replace(tmp, path)

    def _model_file_drop(self, reader: Any, job_id: str) -> None:
        """A job that joined another run before it started: never followed, removed."""
        path = self._model_file_path(reader, job_id)
        if path is None:
            self.__dict__.get("_model_file_mem", {}).pop((reader.key, job_id), None)
        else:
            path.unlink(missing_ok=True)

    def _model_file_get(self, reader: Any, job_id: str) -> Optional[dict[str, Any]]:
        if not _JOB.match(str(job_id or "")):
            return None
        path = self._model_file_path(reader, job_id)
        if path is None:
            got = self.__dict__.get("_model_file_mem", {}).get((reader.key, job_id))
            return dict(got) if got else None
        try:
            return json.loads(path.read_text("utf-8"))
        except FileNotFoundError:
            return None

    def _model_file_claim(self, reader: Any, same: str, job_id: str) -> Optional[str]:
        """Claim the one run of request ``same`` for ``job_id``: None when this call holds
        it now; the running job's id when another run of it goes on (not done, not stale).
        Atomic across processes (an exclusive claim file; a finished or stale claim is moved
        away first, which only one caller can do)."""
        def live(held: Optional[str], at: float) -> bool:
            got = self._model_file_get(reader, held) if held else None
            if got is None:   # its state is written before its claim: none is no run
                return False
            return got.get("state") == "running" \
                and time.time() - float(got.get("at") or 0) < STALE_SECONDS
        path = self._model_file_path(reader, f"claim-{same}")
        if path is None:
            with _CLAIMS_LOCK:
                claims = self.__dict__.setdefault("_model_file_claims", {})
                held, at = claims.get((reader.key, same), (None, 0.0))
                if live(held, at):
                    return held
                claims[(reader.key, same)] = (job_id, time.time())
                return None
        from operating.file_modes import keep_private
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        keep_private(path.parent.parent, 0o700)
        keep_private(path.parent, 0o700)
        # the claim's content is written first, then linked into place: the link is the
        # exclusive step, so a reader never sees a claim without its job
        tmp = path.with_name(f".{same}.{secrets.token_hex(4)}.new")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"job_id": job_id, "at": time.time()}))
        try:
            for _ in range(3):
                try:
                    os.link(tmp, path)
                    return None
                except FileExistsError:
                    pass
                try:
                    claim = json.loads(path.read_text("utf-8"))
                    held, at = claim.get("job_id"), float(claim.get("at") or 0)
                except (FileNotFoundError, ValueError):
                    held, at = None, 0.0
                if live(held, at):
                    return held
                try:   # finished or stale: moved away by exactly one caller
                    os.replace(path, path.with_name(f".{same}.{secrets.token_hex(4)}.old"))
                except FileNotFoundError:
                    pass
                for old in path.parent.glob(f".{same}.*.old"):
                    old.unlink(missing_ok=True)
        finally:
            tmp.unlink(missing_ok=True)
        raise UserFacing("busy", "That file is being started by another request; try again "
                         "in a moment.", 409)

    def _model_file_spawn(self, work: Callable[[], None]) -> None:
        """Run ``work`` in the background (a test runs it its own way)."""
        threading.Thread(target=work, name="model-file", daemon=True).start()

    def _model_file_brief(self, reader: Any, body: Mapping[str, Any]) -> str:
        """What the file is made from (module doc): the person's words, a chart they were
        shown, or a chat of theirs."""
        if body.get("chart") is not None:
            try:
                return chart_brief(body["chart"])
            except (ValueError, KeyError, TypeError) as why:
                raise UserFacing("invalid_request", f"That chart can't be read: {why}",
                                 422) from None
        chat = str(body.get("chat") or "")
        if chat:
            if not re.fullmatch(r"chat:[A-Za-z0-9_-]{1,80}", chat):
                raise UserFacing("invalid_request", "chat is chat:<conversation id>.", 422)
            details = getattr(self, "_sp_chat_details", lambda r, a: [])(reader, chat)
            for detail in details:
                answer = detail.get("answer")
                found = next((str(v).strip() for v in (
                    detail.get("direct_answer"), detail.get("markdown"),
                    answer if isinstance(answer, str) else None,
                    *((answer.get("direct_answer"),) if isinstance(answer, Mapping) else ()))
                    if v and str(v).strip()), "")
                if found:
                    return found
            raise UserFacing("not_found", "That chat has no answer of yours to make a file "
                             "of.", 404)
        text = str(body.get("text") or "").strip()
        if not text:
            raise UserFacing("invalid_request", "Give the words, a chart or a chat to make "
                             "the file from.", 422)
        return text

    def model_file_start(self, reader: Any, body: Mapping[str, Any]) -> dict[str, Any]:
        """Start the file (module doc); its state at once (``running``)."""
        from operating import instruct_files as files
        if getattr(getattr(reader, "session", None), "view_as", False):
            raise UserFacing("view_as_refused", "Nothing is made while you view as someone "
                             "else.", 403)
        kind = str(body.get("kind") or "")
        if kind not in KINDS:
            raise UserFacing("invalid_request", "kind is docx, pptx, pdf, xlsx or csv.", 422)
        brief = self._model_file_brief(reader, body)
        if len(brief) > MAX_BRIEF:
            raise UserFacing("too_large", f"That is {len(brief):,} characters; a file is made "
                             f"from at most {MAX_BRIEF:,} here. Ask for it in a chat, where "
                             "the model reads the data itself.", 422)
        name = files.file_name(str(body.get("name") or "").strip() or "Document", kind)
        # one run per request: the same brief from the same person while its run goes on
        # (a double click, a retry, a second tab) joins that run, as Quote Finish does
        same = hashlib.sha256(json.dumps([reader.key, kind, name, brief]).encode()).hexdigest()[:32]
        job_id = "mf_" + secrets.token_hex(10)
        # its state first, so a request that joins it always finds the job
        self._model_file_put(reader, job_id, {"state": "running", "at": time.time(),
                                              "kind": kind, "name": name})
        running = self._model_file_claim(reader, same, job_id)
        if running is not None:
            self._model_file_drop(reader, job_id)
            return self.model_file_state(reader, running)

        def work() -> None:
            try:
                file_id = make(self, reader, kind, name, brief)
                desk = self._uploads()  # type: ignore[attr-defined]
                row = next((r for r in reversed(desk._rows()) if r.get("event") == "prepared"
                            and r.get("file_id") == file_id), {})
                state = {"state": "made", "at": time.time(), "kind": kind,
                         "name": str(row.get("name") or name), "file_id": file_id,
                         "size": int(row.get("size") or 0)}
            except UserFacing as refused:
                state = {"state": "not_made", "at": time.time(), "why": refused.message}
            except Exception as err:  # noqa: BLE001 - said on the page, logged, never lost
                LOG.warning(json.dumps({"model_file": "failed", "job": job_id,
                                        "error": type(err).__name__}))
                state = {"state": "not_made", "at": time.time(),
                         "why": f"The file was not made (the run stopped: "
                                f"{type(err).__name__}); try again."}
            self._model_file_put(reader, job_id, {**state, "kind": kind, "name": state.get(
                "name") or name})
        try:
            self._model_file_spawn(work)
        except Exception:
            self._model_file_put(reader, job_id, {"state": "not_made", "at": time.time(),
                                                  "why": "The run could not start; try again."})
            raise
        return self.model_file_state(reader, job_id)

    def model_file_state(self, reader: Any, job_id: str) -> dict[str, Any]:
        """Where a file the model makes is (module doc); 404 for any other reader's."""
        got = self._model_file_get(reader, job_id)
        if got is None:
            raise UserFacing("not_found", "No file of yours is being made with that id.", 404)
        out: dict[str, Any] = {"job_id": job_id, "kind": got.get("kind"), "name": got.get("name")}
        if got.get("state") == "made":
            return {**out, "status": "made", "file_id": got["file_id"], "size": got.get("size"),
                    "download_url": f"/api/instruct/files/{got['file_id']}"}
        if got.get("state") == "running":
            age = max(0, int(time.time() - float(got.get("at") or 0)))
            if age < STALE_SECONDS:
                word = KINDS.get(str(got.get("kind")), "the")
                return {**out, "status": "running", "running_for_s": age,
                        "message": f"Still making the {word} file ({age} s so far); it takes "
                                   "a few minutes."}
            return {**out, "status": "not_made", "why": "The run stopped without making the "
                    "file; try again."}
        return {**out, "status": "not_made", "why": str(got.get("why") or "")}


class ModelFileBody(BaseModel):
    """What the model makes a file from: words, a chart, or a chat of the reader's."""
    model_config = ConfigDict(extra="forbid")
    kind: str = Field(max_length=8)
    name: str = Field(default="", max_length=200)
    text: str = Field(default="", max_length=MAX_BRIEF + 1)
    chart: Optional[dict[str, Any]] = None
    chat: str = Field(default="", max_length=90)


def install(app: Any, backend: Any, reader: Callable[..., Any]) -> None:
    from fastapi import Depends

    if not callable(getattr(backend, "model_file_start", None)):
        return

    @app.post("/api/model-files", tags=["documents"])
    def model_files_start(body: ModelFileBody, who: Any = Depends(reader)) -> dict[str, Any]:
        """Have the model make a file for you (a chart as Word, PowerPoint or PDF, a brief's
        attachment, an answer to save): it runs in the background; follow
        ``GET /api/model-files/{job_id}``. Nothing is sent or written."""
        return backend.model_file_start(who, body.model_dump())

    @app.get("/api/model-files/{job_id}", tags=["documents"])
    def model_files_state(job_id: str, who: Any = Depends(reader)) -> dict[str, Any]:
        """Where a file the model makes for you is: made (its link), running or not made."""
        return backend.model_file_state(who, job_id)


__all__ = ["KINDS", "ModelFilesMixin", "chart_brief", "install", "make"]
