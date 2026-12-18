"""``python3 -m integrations.image_ocr_gpu``: read the mail store's OCR-read images again
with a local vision-language model on the GPU hosts (the DGX Sparks).

Tesseract reads 0.684 of the hand-labelled image fields (50 images, 383 fields; its best
variant per image ~0.76); a local Qwen3-VL model on a Spark reads ~0.93 of them.
This pass makes
those readings; it never changes the capture:

* ``plan``: every distinct image (by content hash) the mail store holds an OCR reading of
  (``extracted_ocr`` / ``ocr_no_text``, an OCR image type), read from the store opened
  read-only, into this pass's own ``image-ocr-gpu.sqlite`` (its one writer).
* ``read``: each planned image not yet read by the configured engine is checked again,
  just before its bytes leave the box (``Gate``), and only then shipped over an ``ssh``
  pipe to ``integrations/image_ocr_gpu_worker.py`` on each host (the embed pass's pattern,
  ``operating.embed.remote``). An image is sent only when every message carrying it is
  still stored and readable; who sent, received or owns the mail decides nothing (owner
  2026-12-13), and Freightcom data is read like any other (owner 11-23). Anything
  unreadable refuses (counted, never sent). The
  answers are stored by content hash under the engine's key (model, revision, prompt,
  bounds): resumable, an image read twice is stored once.

What the readings change is decided by a later apply step (the capture's own write path,
its own review): the reading is the GPU text; a ``truncated`` or ``unreadable`` answer
never replaces anything. No credential reaches the hosts; nothing but image bytes and
the worker leaves the box. Prints JSON lines of counts only (never a text, name, address
or hash). Exit 0 done, 2 refused, 1 failed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import re
import shlex
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from operating import declared_schema as _schemas
from operating.declared_schema import image_ocr_gpu as _IMAGE_OCR_GPU

from . import image_ocr_gpu_worker as worker

DB_NAME = "image-ocr-gpu.sqlite"
OCR_READ = ("extracted_ocr", "ocr_no_text")


def engine_key(hello: Mapping[str, Any]) -> str:
    """The key of the readings one engine makes: a reading under another key is another
    engine's (a changed prompt or bound is a new key)."""
    keep = {k: hello.get(k) for k in ("engine", "model", "revision", "prompt_sha256",
                                      "max_pixels", "max_new_tokens", "repetition_penalty", "worker")}
    return hashlib.sha256(json.dumps(keep, sort_keys=True).encode()).hexdigest()[:16]


def expected_hello() -> dict[str, Any]:
    return worker.hello_of("cuda")


def check_hello(hello: Mapping[str, Any]) -> str | None:
    """Why a host's worker is not the configured engine; None when it is."""
    want = expected_hello()
    for key in ("engine", "model", "revision", "prompt_sha256", "max_pixels",
                "max_new_tokens", "repetition_penalty", "worker"):
        if hello.get(key) != want[key]:
            return f"host_{key}_differs"
    return None


class Store:
    """``<dir>/image-ocr-gpu.sqlite``: the plan, the readings by content hash and engine
    key, and why an image was refused (no reason text beyond a code)."""

    def __init__(self, root: str | Path) -> None:
        path = Path(root).expanduser().resolve()
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(path / DB_NAME, timeout=60, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.db:
            self.db.execute("PRAGMA journal_mode=WAL")
        _schemas.apply(self.db, _IMAGE_OCR_GPU)

    def plan(self, mail_db: sqlite3.Connection, is_ocr_image: Callable[[str, str], bool]
             ) -> dict[str, int]:
        counts = {"seen": 0, "not_image": 0, "listed": 0}
        now, batch = time.time(), set()
        rows = mail_db.execute(
            "SELECT content_sha256, metadata FROM attachments WHERE content_status='captured' "
            "AND text_status IN (?, ?) AND content_sha256 IS NOT NULL", OCR_READ)
        for sha, meta in rows:
            counts["seen"] += 1
            try:
                m = json.loads(meta)
            except ValueError:
                counts["not_image"] += 1
                continue
            if not is_ocr_image(str(m.get("name") or ""), str(m.get("content_type") or "")):
                counts["not_image"] += 1
                continue
            batch.add(sha)
        with self.lock, self.db:
            before = self.db.execute("SELECT COUNT(*) FROM plan").fetchone()[0]
            self.db.executemany("INSERT OR IGNORE INTO plan VALUES (?, ?)",
                                [(s, now) for s in sorted(batch)])
            counts["listed"] = self.db.execute("SELECT COUNT(*) FROM plan").fetchone()[0] - before
        counts["planned"] = before + counts["listed"]
        return counts

    def pending(self, key: str, after: str, limit: int) -> list[str]:
        with self.lock:
            return [r[0] for r in self.db.execute(
                "SELECT p.content_sha256 FROM plan p WHERE p.content_sha256 > ? AND NOT EXISTS "
                "(SELECT 1 FROM readings r WHERE r.content_sha256=p.content_sha256 AND "
                "r.engine_key=?) ORDER BY p.content_sha256 LIMIT ?", (after, key, limit))]

    def put(self, key: str, shas: Sequence[str], results: Sequence[Mapping[str, Any]]) -> None:
        now = time.time()
        with self.lock, self.db:
            self.db.executemany(
                "INSERT OR REPLACE INTO readings VALUES (?,?,?,?,?,?,?)",
                [(s, key, r["status"], r.get("text"), int(r.get("pages") or 0),
                  int(bool(r.get("truncated"))), now) for s, r in zip(shas, results)])
            self.db.executemany("DELETE FROM refused WHERE content_sha256=? AND engine_key=?",
                                [(s, key) for s in shas])

    def refuse(self, key: str, sha: str, reason: str) -> None:
        with self.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO refused VALUES (?,?,?,?)",
                            (sha, key, reason, time.time()))

    def counts(self, key: str) -> dict[str, int]:
        with self.lock:
            out = {"planned": self.db.execute("SELECT COUNT(*) FROM plan").fetchone()[0]}
            for status, n in self.db.execute("SELECT status, COUNT(*) FROM readings WHERE "
                                             "engine_key=? GROUP BY status", (key,)):
                out[f"read_{status}"] = n
            out["truncated"] = self.db.execute("SELECT COUNT(*) FROM readings WHERE "
                                               "engine_key=? AND truncated=1", (key,)).fetchone()[0]
            out["refused"] = self.db.execute("SELECT COUNT(*) FROM refused WHERE engine_key=?",
                                             (key,)).fetchone()[0]
        return out


# --- which image may go -------------------------------------------------------------

class Refused(Exception):
    """An image may not leave the box; ``code`` says why (no name, no address)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class Gate:
    """Whether an image may go to a GPU host, decided just before its bytes would leave:
    some attachment row carries it and every message carrying it is still stored and
    readable. Who sent, received or owns a message decides nothing (owner 2026-12-13,
    "don't keep any mail out"; every agent and tool reads everything, 2026-11-23): until
    2026-12-14 an image in an excluded person's mailbox, in mail naming one, or naming an
    address the capture could not decide was refused here."""

    def __init__(self, mail: Any) -> None:
        self._mail = mail

    def why_not(self, mail_db: sqlite3.Connection, sha: str) -> str | None:
        """None when the image may go to a GPU host, else the refusal's code. Every
        attachment row carrying these bytes (any status, any version) must pass; none is a
        refusal; anything unreadable refuses."""
        try:
            self._check(mail_db, sha)
        except Refused as refused:
            return refused.code
        except Exception:  # noqa: BLE001 - a broken check refuses
            return "check_failed"
        return None

    def _check(self, mail_db: sqlite3.Connection, sha: str) -> None:
        rows = mail_db.execute(
            "SELECT a.mailbox_id, a.metadata, a.message_handle "
            "FROM attachments a WHERE a.content_sha256 = ?", (sha,)).fetchall()
        if not rows:
            raise Refused("no_carrier")
        for _mailbox, meta, message in rows:
            try:
                (json.loads(meta) or {}).get("name")
            except (ValueError, TypeError, AttributeError):
                raise Refused("record_unreadable") from None
            self.check_message(mail_db, message)

    @staticmethod
    def check_message(mail_db: sqlite3.Connection, message: Any) -> None:
        """Raise ``Refused`` unless the captured message ``message`` (every stored version
        under that handle) is still stored and readable."""
        versions = mail_db.execute("SELECT record FROM messages WHERE l1_handle = ?",
                                   (message,)).fetchall()
        if not versions:
            raise Refused("message_missing")
        for (record,) in versions:
            try:
                rec = json.loads(record)
            except (ValueError, TypeError):
                raise Refused("record_unreadable") from None
            if not isinstance(rec, Mapping):
                raise Refused("record_unreadable")


# --- the hosts ------------------------------------------------------------------------

class HostFailed(RuntimeError):
    pass


class Host:
    """One worker behind a pipe (``ssh host python image_ocr_gpu_worker.py``)."""

    def __init__(self, name: str, argv: Sequence[str], log: Path | None = None, *,
                 answer_seconds: float = 1800.0, preamble: bytes = b"") -> None:
        self.name = name
        self.answer_seconds = answer_seconds
        self._log = open(log, "ab") if log else subprocess.DEVNULL
        self.proc = subprocess.Popen(list(argv), stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=self._log,
                                     env=_scrubbed(os.environ))
        if preamble:   # the job's envelope line, before any frame of the worker's own
            try:
                assert self.proc.stdin is not None
                self.proc.stdin.write(preamble)
                self.proc.stdin.flush()
            except OSError as error:
                raise HostFailed(f"{name}:{type(error).__name__}") from error
        self.hello: dict[str, Any] = {}

    def _frame(self) -> dict[str, Any]:
        try:
            body = worker.read_frame(self.proc.stdout)
        except (OSError, ValueError, EOFError) as error:
            raise HostFailed(f"{self.name}:{type(error).__name__}") from error
        if body is None:
            raise HostFailed(f"{self.name}:pipe_ended")
        try:
            out = json.loads(body.decode("utf-8"))
        except ValueError as error:
            raise HostFailed(f"{self.name}:bad_frame") from error
        if not isinstance(out, dict):
            raise HostFailed(f"{self.name}:bad_frame")
        return out

    def start(self) -> dict[str, Any]:
        timer = threading.Timer(self.answer_seconds, self.proc.kill)
        timer.daemon = True
        timer.start()
        try:
            self.hello = self._frame()
        finally:
            timer.cancel()
        why = check_hello(self.hello)
        if why:
            raise HostFailed(f"{self.name}:{why}")
        return self.hello

    def read(self, images: Sequence[bytes]) -> list[dict[str, Any]]:
        """The host's results for ``images``; a host that has not answered within
        ``answer_seconds`` (hung) is killed, which fails it like a pipe that ended."""
        timer = threading.Timer(self.answer_seconds, self.proc.kill)
        timer.daemon = True
        timer.start()
        try:
            return self._read(images)
        finally:
            timer.cancel()

    def _read(self, images: Sequence[bytes]) -> list[dict[str, Any]]:
        try:
            worker.write_frame(self.proc.stdin, json.dumps({"n": len(images)}).encode())
            for image in images:
                worker.write_frame(self.proc.stdin, image)
            self.proc.stdin.flush()
        except (OSError, ValueError) as error:
            raise HostFailed(f"{self.name}:{type(error).__name__}") from error
        answer = self._frame()
        results = answer.get("results")
        if "error" in answer or answer.get("n") != len(images) or not isinstance(results, list) \
                or len(results) != len(images):
            raise HostFailed(f"{self.name}:bad_answer")
        for r in results:
            if not isinstance(r, dict) or r.get("status") not in ("text", "no_text",
                                                                   "unreadable") \
                    or (r["status"] == "text") != isinstance(r.get("text"), str):
                raise HostFailed(f"{self.name}:bad_result")
        return [clean_result(r) for r in results]

    def close(self) -> None:
        try:
            if self.proc.stdin and not self.proc.stdin.closed:
                self.proc.stdin.write(b"\0\0\0\0")
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        if self.proc.stdout:
            self.proc.stdout.close()
        if self._log is not subprocess.DEVNULL:
            self._log.close()


# What the box keeps of a host's text: control characters other than tab, line feed and
# form feed (the page break) stripped, and at most this much per page; a cut reading is
# ``truncated`` (it then never replaces a reading, ``capture_mail.apply_gpu_ocr_pass``).
MAX_TEXT_PER_PAGE = 64 * 1024
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0d-\x1f\x7f-\x9f]")


# The model's "no text" answer said inside a reading instead of as the whole answer
# (stored readings: after a transcription, after one made-up word on a logo, as "NO TEXT"):
# the underscore form anywhere (no real text spells it), the spaced form only as a line.
_NO_TEXT_TOKEN = re.compile(r"(?<![^\W_])no_text(?![^\W_])", re.I)
_NO_TEXT_LINE = re.compile(r"^[^\w\n]*no[ -]text[^\w\n]*$", re.I | re.M)
_WORD = re.compile(r"[^\W_]{2,}")
# a page that also said "no text" keeps its text only with this many real words left
MIN_WORDS_BESIDE_NO_TEXT = 3


def _without_no_text(page: str) -> str:
    """One page with the model's NO_TEXT marker taken out; a page that said NO_TEXT and
    keeps fewer than ``MIN_WORDS_BESIDE_NO_TEXT`` words read nothing (the made-up word)."""
    kept = _NO_TEXT_LINE.sub("", _NO_TEXT_TOKEN.sub("", page))
    if kept == page:
        return page
    return kept.strip() if len(_WORD.findall(kept)) >= MIN_WORDS_BESIDE_NO_TEXT else ""


def clean_result(result: Mapping[str, Any]) -> dict[str, Any]:
    """A host's result as the box stores it (``MAX_TEXT_PER_PAGE``, no control
    characters, no NO_TEXT marker, a cut page's loop trimmed); text that is empty after
    that is ``no_text``. Idempotent: the apply cleans stored readings again, so a reading
    stored before a rule here was added gets it without a re-read."""
    out = {"status": result["status"], "text": result.get("text"),
           "pages": int(result.get("pages") or 0) if isinstance(result.get("pages"), int)
           else 0, "truncated": bool(result.get("truncated"))}
    if out["status"] != "text":
        out["text"] = None
        return out
    pages = [_without_no_text(page) for page in _CONTROL.sub("", out["text"]).split("\f")]
    if out["truncated"]:   # as the worker does: only a page cut at the bound can loop
        pages = [worker.trim_loops(page).strip() for page in pages]
    text = "\f".join(pages)
    cap = MAX_TEXT_PER_PAGE * min(max(out["pages"], 1), worker.MAX_FRAMES)
    if len(text) > cap:
        text, out["truncated"] = text[:cap], True
    text = text.strip()
    out["text"] = text or None
    if not text:
        out["status"] = "no_text"
    return out


def _scrubbed(env: Mapping[str, str]) -> dict[str, str]:
    """The ssh child's environment: no credential-shaped variable reaches it."""
    bad = re.compile(r"KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|DSN|AZURE|PLX_", re.I)
    return {k: v for k, v in env.items() if not bad.search(k)}


def _ssh_base(args: argparse.Namespace) -> list[str]:
    base = ["ssh", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=30"]
    return base + (["-F", args.ssh_config] if args.ssh_config else [])


def _home_rel(path: str) -> str:
    return os.path.normpath(path[2:] if path.startswith("~/") else path)


def worker_job(host: str, args: argparse.Namespace) -> tuple[list[str], bytes]:
    """The ocr_worker job on ``host`` (docs/spark-protocol.md): the worker travels in the
    signed job bundle; its folder, interpreter, model cache and settings are the envelope's
    inputs. The argv and the envelope line to write first; HostFailed when it cannot be sent."""
    from integrations.spark_job_client import protocol
    proto = protocol()
    folder = _home_rel(args.remote_dir)
    inputs = {"folder": folder, "python": os.path.normpath(os.path.join(folder, args.remote_python)),
              "hf": _home_rel(args.remote_hf), "include": _home_rel(args.remote_include),
              "nice": int(args.nice), "gpu_memory": float(args.gpu_memory), "max_seqs": int(args.max_seqs)}
    try:
        return proto.prepared(host, "ocr_worker", inputs, ssh=_ssh_base(args), env=_scrubbed(os.environ))
    except (OSError, proto.Refused, proto.SchemaError, subprocess.SubprocessError) as error:
        raise HostFailed(f"{host}:not_sent") from error


# --- the pass -------------------------------------------------------------------------

def image_bytes(mail: Any, sha: str, fetch_dir: str | Path | None) -> bytes | None:
    """The image's bytes, re-hashed: the mail store's copy, else (an original the store
    dropped after reading it) the fast path's fetched copy; None when neither holds it."""
    try:
        return mail.blob(sha)   # re-hashed by the store
    except Exception:  # noqa: BLE001 - dropped or missing: try the fetched copy
        pass
    if fetch_dir is None:
        return None
    from .attach_fetch import blob_file
    try:
        content = blob_file(Path(fetch_dir).expanduser().resolve(), sha).read_bytes()
    except OSError:
        return None
    return content if hashlib.sha256(content).hexdigest() == sha else None


def read_pass(store: Store, mail: Any, hosts: Sequence[Host], gate: Gate, *,
              batch: int = 32, budget_seconds: float,
              fetch_dir: str | Path | None = None,
              monotonic: Callable[[], float] = time.monotonic,
              progress: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    """Read every planned image not yet read under the hosts' engine key, ``batch`` at a
    time per host, until done or ``budget_seconds``; a failing host is dropped and its
    batch goes to another (none left: the run ends, ``hosts_failed``)."""
    key = engine_key(hosts[0].hello)
    deadline = monotonic() + budget_seconds
    counts: dict[str, Any] = {"sent": 0, "stored": 0, "refused": 0, "bytes_missing": 0,
                              "hosts_failed": 0, "budget_spent": 0}
    refusals: dict[str, int] = {}
    work: "queue.Queue[list[tuple[str, bytes]]]" = queue.Queue(maxsize=2 * len(hosts))
    lock = threading.Lock()
    alive = {id(h) for h in hosts}   # a host named twice runs two workers
    redo: list[list[tuple[str, bytes]]] = []

    done = threading.Event()
    gate_lock = threading.Lock()   # the producer and a re-sent batch share the gate

    def gated(sha: str) -> bool:
        """Whether ``sha`` may leave now; a refusal is stored and counted."""
        with gate_lock:
            why = gate.why_not(mail.db, sha)   # re-reads the list as it changes
        if why is None:
            return True
        store.refuse(key, sha, why)
        with lock:
            counts["refused"] += 1
            refusals[why] = refusals.get(why, 0) + 1
        return False

    def hand(chunk: list[tuple[str, bytes]]) -> None:
        while alive:
            try:
                work.put(chunk, timeout=2)
                return
            except queue.Full:
                continue

    def producer() -> None:
        after, chunk = "", []
        try:
            while alive:
                if monotonic() >= deadline:
                    counts["budget_spent"] = 1
                    break
                shas = store.pending(key, after, 256)
                if not shas:
                    break
                after = shas[-1]
                for sha in shas:
                    # decided now, just before the bytes would leave the box
                    if not gated(sha):
                        continue
                    if monotonic() >= deadline:
                        counts["budget_spent"] = 1
                        break
                    content = image_bytes(mail, sha, fetch_dir)
                    if content is None:
                        with lock:
                            counts["bytes_missing"] += 1
                        continue
                    chunk.append((sha, content))
                    if len(chunk) >= batch:
                        hand(chunk)
                        chunk = []
            if chunk:
                hand(chunk)
        finally:
            done.set()

    def next_item() -> list[tuple[str, bytes]] | None:
        while True:
            with lock:
                again = redo.pop() if redo else None
            if again is not None:
                # a failed host's batch: decided again before it goes to another host
                again = [(sha, content) for sha, content in again if gated(sha)]
                if again:
                    return again
                continue
            try:
                return work.get(timeout=1)
            except queue.Empty:
                if done.is_set() and work.empty():
                    with lock:
                        if not redo:
                            return None

    def consumer(host: Host) -> None:
        while True:
            item = next_item()
            if item is None:
                return
            try:
                results = host.read([c for _, c in item])
            except HostFailed:
                with lock:
                    alive.discard(id(host))
                    counts["hosts_failed"] += 1
                    redo.append(item)
                return
            store.put(key, [s for s, _ in item], results)
            with lock:
                counts["sent"] += len(item)
                counts["stored"] += len(item)
            if progress:
                progress({"progress": True, **counts})

    threads = [threading.Thread(target=consumer, args=(h,), daemon=True) for h in hosts]
    for t in threads:
        t.start()
    producer()
    for t in threads:
        t.join()
    while True:   # every host gone: what is still queued is read on a later run
        try:
            item = work.get_nowait()
        except queue.Empty:
            break
        if item:
            redo.append(item)
    counts["left_unsent"] = sum(len(i) for i in redo)
    counts["refusals"] = refusals
    return counts


def _print(value: Mapping[str, Any]) -> None:
    print(json.dumps(value, sort_keys=True), flush=True)


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python3 -m integrations.image_ocr_gpu",
                                description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("plan", "read", "counts"):
        s = sub.add_parser(name)
        s.add_argument("--state-dir", required=True, help="the workbench state (mail store)")
        s.add_argument("--out-dir", required=True, help="this pass's own store")
    r = sub.choices["read"]
    r.add_argument("--host", action="append", required=True)
    r.add_argument("--ssh-config")
    r.add_argument("--remote-dir", default="plx-ocr/gpu-worker")
    r.add_argument("--fetch-dir", help="the fast path's store (attach_fetch): bytes of "
                   "originals the mail store dropped")
    r.add_argument("--remote-python", default="../vllm/bin/python")
    r.add_argument("--remote-hf", default="plx-ocr/hf")
    r.add_argument("--remote-include", default="plx-ocr/env/include/python3.12")
    r.add_argument("--gpu-memory", type=float, default=0.25)
    r.add_argument("--max-seqs", type=int, default=128)
    r.add_argument("--nice", type=int, default=5)
    r.add_argument("--batch", type=int, default=128)
    r.add_argument("--budget-seconds", type=float, required=True)
    r.add_argument("--answer-seconds", type=float, default=1800.0,
                   help="a host silent this long on one batch is dropped (hung)")
    r.add_argument("--logs", help="directory of the hosts' stderr logs")
    r.add_argument("--dry-run", action="store_true",
                   help="check the hosts' hello; send no image")
    r.add_argument("--local-cmd", action="append", help=argparse.SUPPRESS)  # tests
    return p


def main(argv: Sequence[str] | None = None, *, environ: Mapping[str, str] | None = None
         ) -> int:
    args = parser().parse_args(argv)
    del environ   # nothing of the environment decides which image goes (``Gate``)
    from .capture_mail import MailCaptureStore
    from .captured_text import _ocr_image
    store = Store(args.out_dir)
    mail = MailCaptureStore.open_read_only(args.state_dir, timeout=60)
    key = engine_key(expected_hello())
    if args.command == "plan":
        _print({"ok": True, **store.plan(mail.db, _ocr_image)})
        return 0
    if args.command == "counts":
        _print({"ok": True, "engine_key": key, **store.counts(key)})
        return 0
    gate = Gate(mail)
    hosts: list[Host] = []
    try:
        for i, name in enumerate(args.host):
            preamble = b""
            if args.local_cmd:
                argv_ = shlex.split(args.local_cmd[i % len(args.local_cmd)])
            else:
                argv_, preamble = worker_job(name, args)
            log = Path(args.logs) / f"image-ocr-gpu-{name}-{i}.log" if args.logs else None
            host = Host(name, argv_, log, answer_seconds=args.answer_seconds, preamble=preamble)
            hosts.append(host)
            host.start()
        if args.dry_run:
            _print({"ok": True, "dry_run": True, "hosts": len(hosts), "engine_key": key,
                    **store.counts(key)})
            return 0
        out = read_pass(store, mail, hosts, gate, batch=args.batch,
                        budget_seconds=args.budget_seconds, fetch_dir=args.fetch_dir,
                        progress=None)
    except HostFailed as error:
        _print({"ok": False, "error": "host_refused", "why": str(error).split(":", 1)[-1]})
        return 2
    finally:
        for h in hosts:
            h.close()
    _print({"ok": out["hosts_failed"] < len(hosts), **out, **store.counts(key)})
    return 0 if out["hosts_failed"] < len(hosts) else 1


if __name__ == "__main__":
    sys.exit(main())
