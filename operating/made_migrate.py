"""Copy the four old made-thing directories into the one store (``operating.made_store``),
verified by count and digest, and undo a copy exactly. The old directories are only read.

    python3 -m operating.made_migrate migrate --state-dir /data/plx-state [--dry-run]
    python3 -m operating.made_migrate verify --run <run_id> --state-dir /data/plx-state
    python3 -m operating.made_migrate undo --run <run_id>
    python3 -m operating.made_migrate restore --work-log <work-log.sqlite> --from DIR [--from DIR]... [--dry-run]

``restore`` (12-16: 31 of the owner's 41 made files were "gone"): every file an answer in the
work log lists (``/api/instruct/files/<id>``) that the store does not hold for that answer's
reader, copied from a directory where a copy of it survived (a test Workbench's own
``instruct/files``, a backup unpacked), only when the copy's content is the file its id names
(the id is its digest), as the reader's own item. Each one found nowhere is listed with its
answer, never guessed. Undone like a migration (``undo --run``).

On the box, from the release being cut over to, each source as the user who can read it
(measured 12-15: ``instruct``, ``ask_docs`` and ``shared-items`` are the API user's, 0600;
0600) and with that user's own database login (the
plain ``postgresql:///plx`` names the OS user's role: there is no "plx-workbench" role):

    cd /data/plx-releases/<release>
    sudo -n -u plx-workbench env PLX_PG_DSN='postgresql://plx_api@/plx' \
        /data/venv/bin/python3 -m operating.made_migrate migrate --state-dir /data/plx-state \
        --sources instruct,shared,ask_docs [--dry-run]
    PLX_PG_DSN='postgresql:///plx' /data/venv/bin/python3 -m operating.made_migrate migrate \
        --state-dir /data/plx-state --sources assist [--dry-run]       # as the account that owns the Assist documents

A source this user cannot read in full is refused before anything is written (named).

Sources (each copied once: ``made.migrated`` keys every source row, so a second run copies
only what is new, and ``undo`` deletes exactly the items its run added):

* ``instruct``: ``uploads.jsonl`` (the upload desk's journal, every row in order, into
  ``made.upload_events``) and ``files/f_*`` (each file the content its name is the digest of;
  one item per reader and file, from the journal's ``prepared`` rows; a file no row names is an
  item nobody owns, ``owner_key`` empty: kept, shown to no one). A PDF's read-text cache
  (``files/<id>.ocr.json``) and the deleted report-page stack's outlines
  (``files/<id>.report.json``) are not made things: counted, left where they are.
* ``shared-items/shared.sqlite`` (+ ``files/<id>``): every table as it is.
* ``ask_docs``: each document with its versions and the origins index (``living_docs``).
* ``assist-docs/<artifact_id>/<file>``: one item per file, its owner the person of the Assist
  matter whose plan lists the artifact (``assist.matters``), else nobody (empty owner).

Anything else found in those directories stops the run before anything is written (named): a
file this tool does not know is never skipped quietly. Exit 0: done and verified; 1: a count
or digest did not match (printed); 2: refused (unknown files, a bad run id).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from typing import Any, Iterable, Optional

from operating import made_store as made

OCR_CACHE = re.compile(r"f_[0-9a-f]{24}\.ocr\.json")
# a page's outline the report-page stack wrote beside its file (deleted 12-14 in 3d32a4189b,
# "No house layers"); nothing reads them now: counted, left where they are
REPORT_SIDECAR = re.compile(r"f_[0-9a-f]{24}\.report\.json")
ASK_DOC = re.compile(r"(d_[0-9a-f]{24})(\.versions)?\.json")
# the Assist prepared documents' owners, read from the matters whose plans list them
EVENT = "event:"   # made.migrated's item_id of a journal row: the made.upload_events seq
SHARED_TABLES = ("items", "access", "updates", "segments", "heads", "versions", "figures",
                 "comments", "notices")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


SOURCES = ("instruct", "shared", "ask_docs", "assist")


def _readable(paths: Iterable[Path]) -> list[str]:
    return [str(p) for p in paths if not os.access(p, os.R_OK)]


def survey(state: Path, sources: Iterable[str] = SOURCES) -> dict[str, Any]:
    """What the old directories of ``sources`` hold, the files this tool does not know
    (``unknown``) and what this user cannot read (``unreadable``): only those directories
    are touched (12-15: the API's user cannot read the Assist documents, their writer cannot
    read the API's private folders)."""
    sources = set(sources)
    out: dict[str, Any] = {"unknown": [], "unreadable": [], "instruct_files": [],
                           "instruct_ocr_cache": [], "instruct_report_sidecars": [],
                           "instruct_rows": [], "shared_db": None, "ask_docs": [],
                           "assist_files": []}

    def listing(d: Path) -> list[Path]:
        try:
            return sorted(d.iterdir()) if d.is_dir() else []
        except OSError:
            out["unreadable"].append(f"{d}/")
            return []
    if "instruct" in sources:
        ins = state / "instruct"
        files = listing(ins / "files")
        out["instruct_files"] = [p for p in files if made.FILE_ID.fullmatch(p.name)]
        out["instruct_ocr_cache"] = [p for p in files if OCR_CACHE.fullmatch(p.name)]
        out["instruct_report_sidecars"] = [p for p in files
                                           if REPORT_SIDECAR.fullmatch(p.name)]
        out["unknown"] += [str(p) for p in files if p not in out["instruct_files"]
                           and p not in out["instruct_ocr_cache"]
                           and p not in out["instruct_report_sidecars"]]
        out["unknown"] += [str(p) for p in listing(ins) if p.name not in ("files",
                                                                         "uploads.jsonl")]
        journal = ins / "uploads.jsonl"
        out["unreadable"] += _readable([*out["instruct_files"],
                                        *([journal] if journal.is_file() else [])])
        if journal.is_file() and os.access(journal, os.R_OK):
            out["instruct_rows"] = [json.loads(line) for line in
                                    journal.read_text("utf-8").splitlines() if line.strip()]
    if "shared" in sources:
        shared = state / "shared-items"
        db = shared / "shared.sqlite"
        out["shared_db"] = db if db.is_file() else None
        out["unknown"] += [str(p) for p in listing(shared) if p.name not in (
            "shared.sqlite", "shared.sqlite-wal", "shared.sqlite-shm", "files",
            "merge-health.json")]
        out["unreadable"] += _readable([*([db] if db.is_file() else []),
                                        *listing(shared / "files")])
    if "ask_docs" in sources:
        docs = state / "ask_docs"
        entries = listing(docs)
        names = [p.name for p in entries]
        out["ask_docs"] = sorted({m.group(1) for n in names for m in [ASK_DOC.fullmatch(n)]
                                  if m})
        out["unknown"] += [str(docs / n) for n in names if not ASK_DOC.fullmatch(n)
                           and n != "origins.json" and not n.endswith(".lock")]
        out["unreadable"] += _readable([p for p in entries if not p.name.endswith(".lock")])
    if "assist" in sources:
        for sub in listing(state / "assist-docs"):
            if not sub.is_dir():
                out["unknown"].append(str(sub))
                continue
            for f in listing(sub):
                (out["assist_files"] if f.is_file() else out["unknown"]).append(
                    f if f.is_file() else str(f))
        out["unreadable"] += _readable(out["assist_files"])
    return out


class Run:
    """One migration run: every source key it copies is recorded under ``run_id``."""

    def __init__(self, store: made.MadeStore, state: Path, dry: bool) -> None:
        self.store, self.state, self.dry = store, state, dry
        self.run_id = made.new_id("run")
        self.counts: dict[str, int] = {}

    def done(self, source: str, key: str) -> Optional[str]:
        with self.store.engine.tx() as tx:
            row = tx.one("SELECT item_id FROM made.migrated WHERE source = ? AND source_key = ?",
                         (source, key))
        return row["item_id"] if row else None

    def mark(self, source: str, key: str, item_id: str, tx: Any = None) -> None:
        """``key`` of ``source`` copied as ``item_id`` (once: a mark already made stays).
        ``tx``: inside the transaction that wrote the copy, so a crash leaves both or
        neither."""
        self.counts[source] = self.counts.get(source, 0) + 1
        if self.dry:
            return
        sql = ("INSERT INTO made.migrated (run_id, source, source_key, item_id) "
               "VALUES (?,?,?,?) ON CONFLICT (source, source_key) DO NOTHING")
        if tx is not None:
            tx.x(sql, (self.run_id, source, key, item_id))
            return
        with self.store.engine.tx() as own:
            own.x(sql, (self.run_id, source, key, item_id))

    def held(self, item_id: str) -> bool:
        """Whether ``item_id`` is in the store already: a run that stopped between copying
        an item and marking it (the item ids are the source's own or ``item_id_of`` it), so
        a resumed run marks it and never copies it twice."""
        return self.store.get(item_id, deleted=True) is not None

    def start(self) -> None:
        if not self.dry:
            with self.store.engine.tx() as tx:
                tx.x("INSERT INTO made.migration_runs (run_id, started_at, state_dir) "
                     "VALUES (?,?,?)", (self.run_id, made.now(), str(self.state)))

    def finish(self) -> None:
        if not self.dry:
            with self.store.engine.tx() as tx:
                tx.x("UPDATE made.migration_runs SET finished_at = ?, counts = ? "
                     "WHERE run_id = ?", (made.now(), json.dumps(self.counts), self.run_id))


def _instruct(run: Run, found: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    by_id = {p.name: p for p in found["instruct_files"]}
    data_of: dict[str, bytes] = {}
    for fid, path in by_id.items():
        data = path.read_bytes()
        if made.file_id_of(data) != fid:
            problems.append(f"instruct_digest:{fid}")
            continue
        data_of[fid] = data
    owned: set[str] = set()
    for i, row in enumerate(found["instruct_rows"]):
        key = f"row:{i}:{_sha(json.dumps(row, sort_keys=True).encode())[:16]}"
        item_id = ""
        if row.get("event") == "prepared" and row.get("file_id") in data_of:
            fid, reader = row["file_id"], str(row.get("reader") or "")
            fkey = f"file:{reader}:{fid}"
            item_id = run.done("instruct_file", fkey) or ""
            if not item_id and fkey not in owned:
                item_id = _file_item(run, reader, fid, data_of[fid], str(row.get("name") or fid),
                                     str(row.get("kind") or ""), "ask",
                                     float(_epoch(row.get("at"))), "instruct_file", fkey)
            owned.add(fkey)
            owned.add(f"any:{fid}")
        if run.done("instruct_row", key):
            continue
        if run.dry:
            run.mark("instruct_row", key, "")
            continue
        # the journal row and its mark in one transaction: a crash leaves both or neither
        with run.store.engine.tx() as tx:
            seq = int(tx.one(
                "INSERT INTO made.upload_events (event, upload_id, reader, file_id, "
                "item_id, row) VALUES (?,?,?,?,?,?) RETURNING seq",
                (row.get("event") or "", row.get("upload_id"), row.get("reader"),
                 row.get("file_id"), item_id or None,
                 json.dumps({**row, **({"item_id": item_id} if item_id else {})},
                            sort_keys=True)))["seq"])  # type: ignore[index]
            # a journal row is not an item: its key names the row it became
            run.mark("instruct_row", key, f"{EVENT}{seq}", tx)
    for fid, data in data_of.items():       # a file no journal row names: nobody's
        if f"any:{fid}" in owned or run.done("instruct_file", f"file::{fid}"):
            continue
        _file_item(run, "", fid, data, fid, "", "migration",
                   by_id[fid].stat().st_mtime, "instruct_file", f"file::{fid}")
    return problems


def _epoch(at: Any) -> float:
    if isinstance(at, (int, float)):
        return float(at)
    if isinstance(at, str) and at:
        from datetime import datetime
        try:
            return datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return made.now()


def item_id_of(source: str, key: str) -> str:
    """The item id a source row is copied as: the same on every run (``Run.held``)."""
    return "m_" + hashlib.sha256(f"{source}\n{key}".encode("utf-8")).hexdigest()[:24]


def _file_item(run: Run, owner: str, fid: str, data: bytes, name: str, kind: str, origin: str,
               at: float, source: str, key: str,
               meta: Optional[dict[str, Any]] = None) -> str:
    from operating.instruct_files import ITEM_KIND, content_type
    if run.dry:
        run.mark(source, key, "")
        return ""
    item_id = item_id_of(source, key)
    if not run.held(item_id):
        run.store.create(
            kind=ITEM_KIND.get(kind.lower(), "file"), title=name, owner_key=owner,
            owner_name="", owner_ids=(owner,) if owner else (), origin=origin, body=data,
            name=name, media=content_type(kind) if kind else "", source="migration",
            file_id=fid, at=at, meta={"migrated_from": source, **(meta or {})},
            item_id=item_id, file_kind=kind)
    run.mark(source, key, item_id)
    return item_id


def _shared(run: Run, found: dict[str, Any]) -> list[str]:
    db = found["shared_db"]
    if db is None:
        return []
    src = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    try:
        rows = {t: [dict(r) for r in src.execute(f"SELECT * FROM {t}")] for t in SHARED_TABLES}
    finally:
        src.close()
    for item in rows["items"]:
        if run.done("shared_item", item["id"]):
            continue
        if run.dry:
            run.mark("shared_item", item["id"], "")
            continue
        if run.held(item["id"]):          # copied by a run that stopped before its mark
            run.mark("shared_item", item["id"], item["id"])
            continue
        file_path = db.parent / "files" / item["id"]
        body = file_path.read_bytes() if file_path.is_file() else None
        meta = {"shared_item": True, "file_id": item.get("file_id"),
                "file_name": item.get("file_name"), "file_kind": item.get("file_kind"),
                "migrated_from": "shared_item"}
        run.store.create(kind=item["kind"], title=item["title"], owner_key=item["owner_key"],
                         owner_name=item["owner_name"],
                         owner_ids=json.loads(item["owner_ids"] or "[]"), origin="share",
                         answer_id=item["answer_id"], thread=item["thread"], meta=meta,
                         body=body, name=item.get("file_name") or item["title"],
                         media=item.get("file_kind") or "", source="migration",
                         file_kind=item.get("file_kind") or "",
                         file_id=made.file_id_of(body) if body is not None else None,
                         item_id=item["id"], at=item["created_at"])
        with run.store.engine.tx() as tx:
            tx.x("UPDATE made.items SET link_access = ?, seq = ?, bytes = ?, access_epoch = ?, "
                 "updated_at = ?, deleted_at = ? WHERE item_id = ?",
                 (item["link_access"], item["seq"], item["bytes"], item["access_epoch"],
                  item["updated_at"], item["deleted_at"], item["id"]))
            for t, cols in (("access", None), ("figures", None), ("comments", None),
                            ("notices", None), ("updates", None), ("segments", None),
                            ("heads", None)):
                for r in rows[t]:
                    if r.get("item_id") == item["id"]:
                        if t in ("updates", "segments", "heads"):   # content: sealed as made
                            at = r["seq_to"] if t == "segments" else r["seq"]
                            r["data"], r["sealed"] = made._seal(
                                f"made.{t}", "data", f"{item['id']}|{at}", bytes(r["data"]))
                        names = list(r)
                        tx.x(f"INSERT INTO made.{t} ({', '.join(names)}) VALUES "
                             f"({','.join('?' * len(names))})", [r[n] for n in names])
            for r in rows["versions"]:
                if r["item_id"] == item["id"]:
                    tx.x("INSERT INTO made.marks (item_id, seq, label, author_key, author_name, "
                         "at) VALUES (?,?,?,?,?,?)", (r["item_id"], r["seq"], r["label"],
                                                      r["author_key"], r["author_name"], r["at"]))
        run.mark("shared_item", item["id"], item["id"])
    return []


def _ask_docs(run: Run, found: dict[str, Any]) -> list[str]:
    from operating.living_doc import DocStore
    folder = run.state / "ask_docs"
    store = DocStore(run.store)
    for doc_id in found["ask_docs"]:
        if run.done("ask_doc", doc_id):
            continue
        if run.dry:
            run.mark("ask_doc", doc_id, "")
            continue
        if run.held(doc_id):             # copied by a run that stopped before its mark
            run.mark("ask_doc", doc_id, doc_id)
            continue
        doc = json.loads((folder / f"{doc_id}.json").read_text("utf-8"))
        store.put(doc)
        vpath = folder / f"{doc_id}.versions.json"
        if vpath.is_file():
            store.put_versions(doc_id, json.loads(vpath.read_text("utf-8")))
        run.mark("ask_doc", doc_id, doc_id)
    origins = folder / "origins.json"
    if origins.is_file() and not run.dry:
        for key, doc_id in json.loads(origins.read_text("utf-8")).items():
            owner, _, origin_key = key.partition("\n")
            store.keep_origin(owner, origin_key, doc_id)
    return []


def _assist(run: Run, found: dict[str, Any], owners: dict[str, str]) -> list[str]:
    for path in found["assist_files"]:
        artifact = path.parent.name
        key = f"{artifact}/{path.name}"
        if run.done("assist_doc", key):
            continue
        if run.dry:
            run.mark("assist_doc", key, "")
            continue
        data = path.read_bytes()
        # its kind: the extension assist_doc_prep gave it (instruct_files.file_name)
        kind = path.suffix.lstrip(".").lower()
        _file_item(run, owners.get(artifact, ""), made.file_id_of(data), data, path.name, kind,
                   "assist", path.stat().st_mtime, "assist_doc", key,
                   meta={"artifact_id": artifact})
    return []


def _assist_owners(store: made.MadeStore) -> dict[str, str]:
    """artifact id -> the person of the Assist matter whose plan lists it, read through
    ``made.assist_document_owners()`` (migration 0143: the API's login reads only these
    pairs). One listed by matters of two people is nobody's (conservative: shown to no one).
    No assist.matters here: none. assist.matters without the function (0143 not applied):
    refused, never read as "no owners".

    A plan stored sealed (``PLX_APP_CRYPTO``: a jsonb string 0143's SQL cannot look into)
    comes through ``made.assist_sealed_plans()`` (migration 0154) as its ciphertext and is
    opened here (``app_seal.open_values``, the matter's row key and scope). Without that
    function, or a sealed plan that does not open (switch off, no key: ``SealedUnreadable``),
    the run is refused, never read as "no owner" for that plan's documents."""
    if not getattr(store.engine, "pg", False):
        return {}
    with store.engine.tx() as tx:
        if tx.one("SELECT to_regclass('assist.matters') AS t")["t"] is None:  # type: ignore[index]
            return {}
        for fn, number in (("assist_document_owners", "0143"), ("assist_sealed_plans", "0154")):
            if tx.one(f"SELECT to_regprocedure('made.{fn}()') AS f")["f"] is None:  # type: ignore[index]
                raise RuntimeError(f"made.{fn}() is missing: apply migration {number}")
        rows = tx.q("SELECT artifact_id, owner_person FROM made.assist_document_owners()")
        sealed = tx.q("SELECT matter_id, owner_person, plan FROM made.assist_sealed_plans()")
    pairs = [(str(r["artifact_id"]), r["owner_person"]) for r in rows]
    if sealed:
        from operating.crypto import app_seal
        plans = app_seal.open_values("assist.matters", "plan",
                                     [(str(r["matter_id"]), r["plan"]) for r in sealed])
        for r, plan in zip(sealed, plans):
            if not isinstance(plan, dict):   # still sealed (switch off) or not a plan at all
                raise RuntimeError(f"assist.matters {r['matter_id']}: its plan is stored as a "
                                   "string that did not open to a plan (PLX_APP_CRYPTO off, or "
                                   "not a sealed plan): refused, not read as no owner")
            docs = plan.get("prepared_documents")
            for d in docs if isinstance(docs, list) else ():
                if isinstance(d, dict) and d.get("artifact_id") is not None:
                    pairs.append((str(d["artifact_id"]), r["owner_person"]))
    owners: dict[str, set[str]] = {}
    for artifact, person in pairs:
        owners.setdefault(artifact, set()).add(str(person or ""))
    return {a: (next(iter(o)) if len(o) == 1 else "") for a, o in owners.items()}


def migrate(store: made.MadeStore, state: Path, *, dry: bool = False,
            sources: Iterable[str] = SOURCES) -> tuple[int, dict]:
    sources = [x for x in SOURCES if x in set(sources)]
    found = survey(state, sources)
    if found["unknown"]:
        return 2, {"refused": "unknown files in the old directories", "unknown": found["unknown"]}
    if found["unreadable"]:
        return 2, {"refused": "this user cannot read every file of these sources: run each "
                   "source as a user who can (--sources)", "sources": sources,
                   "unreadable": len(found["unreadable"]),
                   "first": found["unreadable"][:10]}
    run = Run(store, state, dry)
    run.start()
    owners = _assist_owners(store) if "assist" in sources else {}
    steps = {"instruct": lambda: _instruct(run, found), "shared": lambda: _shared(run, found),
             "ask_docs": lambda: _ask_docs(run, found),
             "assist": lambda: _assist(run, found, owners)}
    problems = [p for src in sources for p in steps[src]()]   # only what was asked
    run.finish()
    out = {"run_id": None if dry else run.run_id, "dry_run": dry, "sources": sources,
           "copied": run.counts,
           "found": {"instruct_files": len(found["instruct_files"]),
                     "instruct_rows": len(found["instruct_rows"]),
                     "instruct_ocr_cache_left": len(found["instruct_ocr_cache"]),
                     "instruct_report_sidecars_left": len(found["instruct_report_sidecars"]),
                     "ask_docs": len(found["ask_docs"]),
                     "assist_files": len(found["assist_files"]),
                     "assist_with_owner": sum(1 for p in found["assist_files"]
                                              if p.parent.name in owners)},
           "problems": problems}
    if not dry:
        out["verify"] = verify(store, state, run.run_id, sources)
        problems += out["verify"]["problems"]
    return (1 if problems else 0), out


def verify(store: made.MadeStore, state: Path, run_id: str,
           sources: Iterable[str] = SOURCES) -> dict[str, Any]:
    """Every source file copied is in the store with the same digest and size, and the store
    holds as many of each source as the directories do (every run so far together), for
    ``sources``."""
    sources = [x for x in SOURCES if x in set(sources)]
    found = survey(state, sources)
    problems: list[str] = []
    with store.engine.tx() as tx:
        rows = tx.q("SELECT source, source_key, item_id FROM made.migrated")
        events = tx.one("SELECT COUNT(*) AS n FROM made.upload_events")["n"]  # type: ignore
    by_source: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_source.setdefault(r["source"], []).append(r)
    want = {k: n for k, n, src in (("instruct_row", len(found["instruct_rows"]), "instruct"),
                                   ("assist_doc", len(found["assist_files"]), "assist"),
                                   ("ask_doc", len(found["ask_docs"]), "ask_docs"))
            if src in sources}
    for source, n in want.items():
        got = len(by_source.get(source, []))
        if got != n:
            problems.append(f"count:{source}:{n}!={got}")
    if int(events) < len(found["instruct_rows"]):
        problems.append(f"count:upload_events:{len(found['instruct_rows'])}>{events}")
    files = {p.name: p for p in found["instruct_files"]}
    copied = {r["source_key"].rsplit(":", 1)[-1] for r in by_source.get("instruct_file", [])}
    for fid in files:
        if fid not in copied:
            problems.append(f"missing:instruct_file:{fid}")
    checked = (by_source.get("instruct_file", []) if "instruct" in sources else []) + \
        (by_source.get("assist_doc", []) if "assist" in sources else [])
    for r in checked:
        v = store.version(r["item_id"], 1)
        if v is None:
            problems.append(f"missing_version:{r['item_id']}")
            continue
        if r["source"] == "instruct_file":
            src = files.get(r["source_key"].rsplit(":", 1)[-1])
        else:
            art, _, name = r["source_key"].partition("/")
            src = state / "assist-docs" / art / name
        if src is None or not src.is_file():
            problems.append(f"source_gone:{r['source_key']}")
            continue
        data = src.read_bytes()
        if v["sha256"] != _sha(data) or int(v["size"]) != len(data):
            problems.append(f"digest:{r['source_key']}")
    if "ask_docs" in sources:
        problems += _verify_docs(store, state, by_source.get("ask_doc", []))
    if "shared" in sources:
        problems += _verify_shared(store, found["shared_db"], by_source.get("shared_item", []))
    return {"run_id": run_id, "items": len({r["item_id"] for r in rows if r["item_id"]
                                            and not r["item_id"].startswith(EVENT)}),
            "by_source": {k: len(v) for k, v in sorted(by_source.items())},
            "problems": problems}


def _verify_docs(store: made.MadeStore, state: Path, marked: list[dict[str, Any]]
                 ) -> list[str]:
    """Each living document copied reads back as its file: the document and every version."""
    from operating.living_doc import DocStore
    docs, folder, problems = DocStore(store), state / "ask_docs", []
    for r in marked:
        doc_id = r["source_key"]
        src = folder / f"{doc_id}.json"
        vsrc = folder / f"{doc_id}.versions.json"
        if not src.is_file():
            problems.append(f"source_gone:ask_doc:{doc_id}")
            continue
        if docs.get(doc_id) != json.loads(src.read_text("utf-8")):
            problems.append(f"digest:ask_doc:{doc_id}")
        want = json.loads(vsrc.read_text("utf-8")) if vsrc.is_file() else []
        if docs.versions(doc_id) != want:
            problems.append(f"digest:ask_doc_versions:{doc_id}")
    return problems


def _verify_shared(store: made.MadeStore, db: Optional[Path], marked: list[dict[str, Any]]
                   ) -> list[str]:
    """Each shared item copied holds what its SQLite rows and file held: the file's digest,
    the co-editing log's bytes in order, and as many access, comment, notice, figure, segment,
    head and named-version rows."""
    if not marked or db is None:
        return []
    problems: list[str] = []
    src = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        for r in marked:
            item = r["source_key"]
            path = db.parent / "files" / item
            if path.is_file():
                v = store.version(item, 1)
                if v is None or v["sha256"] != _sha(path.read_bytes()):
                    problems.append(f"digest:shared_file:{item}")
            log = b"".join(bytes(d) for (d,) in src.execute(
                "SELECT data FROM updates WHERE item_id = ? ORDER BY seq", (item,)))
            if b"".join(d for _s, d in store.updates(item)) != log:
                problems.append(f"digest:shared_updates:{item}")
            for t, mine in (("access", "access"), ("comments", "comments"),
                            ("notices", "notices"), ("figures", "figures"),
                            ("segments", "segments"), ("heads", "heads"),
                            ("versions", "marks")):
                (n,) = src.execute(f"SELECT COUNT(*) FROM {t} WHERE item_id = ?",
                                   (item,)).fetchone()
                with store.engine.tx() as tx:
                    got = tx.one(f"SELECT COUNT(*) AS n FROM made.{mine} WHERE item_id = ?",
                                 (item,))["n"]  # type: ignore[index]
                if int(got) != int(n):
                    problems.append(f"count:shared_{t}:{item}:{n}!={got}")
    finally:
        src.close()
    return problems


def undo(store: made.MadeStore, run_id: str) -> tuple[int, dict]:
    """Delete exactly the items and journal rows ``run_id`` added (items people changed since
    are deleted too: their versions after the copy are listed first, so nothing goes unsaid)."""
    with store.engine.tx() as tx:
        if tx.one("SELECT run_id FROM made.migration_runs WHERE run_id = ?", (run_id,)) is None:
            return 2, {"refused": "no such run"}
        marked = [r["item_id"] for r in tx.q(
            "SELECT item_id FROM made.migrated WHERE run_id = ? AND item_id <> ''", (run_id,))]
        items = sorted({i for i in marked if not i.startswith(EVENT)})
        events = sorted({int(i[len(EVENT):]) for i in marked if i.startswith(EVENT)
                         and i[len(EVENT):].isdigit()})
        later = tx.q("SELECT v.item_id, v.n, v.source FROM made.versions v JOIN made.migrated m "
                     "ON m.item_id = v.item_id WHERE m.run_id = ? AND v.source <> 'migration'",
                     (run_id,))
        rows = 0
        for at in range(0, len(events), made.READ_PAGE):
            part = events[at:at + made.READ_PAGE]
            rows += tx.x(f"DELETE FROM made.upload_events WHERE seq IN "
                         f"({','.join('?' * len(part))})", part)
        n = 0
        for at in range(0, len(items), made.READ_PAGE):
            part = items[at:at + made.READ_PAGE]
            n += tx.x(f"DELETE FROM made.items WHERE item_id IN ({','.join('?' * len(part))})",
                      part)
        tx.x("DELETE FROM made.migrated WHERE run_id = ?", (run_id,))
        tx.x("UPDATE made.migration_runs SET undone_at = ? WHERE run_id = ?", (made.now(), run_id))
    return 0, {"run_id": run_id, "items_deleted": n, "journal_rows_deleted": rows,
               "versions_made_since": later}


RESTORED = "restored_file"
_MADE_URL = re.compile(r"/api/instruct/files/(f_[0-9a-f]{24})")


def answered_files(work_log: Path) -> list[dict[str, Any]]:
    """Every (reader, file) an answer in the work log lists, its first answer's name, kind and
    time (the work log read only)."""
    db = sqlite3.connect(f"file:{work_log}?mode=ro", uri=True)
    try:
        rows = db.execute("SELECT seq, at, reader, detail FROM event WHERE detail LIKE ? "
                          "ORDER BY seq", ("%/api/instruct/files/%",)).fetchall()
    finally:
        db.close()
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for seq, at, reader, detail in rows:
        try:
            got = json.loads(detail or "null")
        except ValueError:
            continue
        for d in (got.get("documents") or ()) if isinstance(got, dict) else ():
            m = _MADE_URL.search(str(d.get("download_url") or "")) if isinstance(d, dict) else None
            if m and (reader, m.group(1)) not in out:
                out[(reader, m.group(1))] = {"reader": reader, "file_id": m.group(1),
                                             "name": str(d.get("name") or m.group(1)),
                                             "kind": str(d.get("kind") or ""), "at": at,
                                             "seq": seq}
    return list(out.values())


def restore(store: made.MadeStore, work_log: Path, sources: Iterable[Path], *,
            dry: bool = False) -> tuple[int, dict]:
    """``restore`` (module doc). Exit 0: every copy found was restored (some may be found
    nowhere: listed); 1: a copy did not match its id, or a restored item reads back wrong."""
    wanted = answered_files(work_log)
    held = {(v["owner_key"], v["file_id"]) for v in store.file_versions(
        sorted({w["file_id"] for w in wanted}))}
    missing = [w for w in wanted if (w["reader"], w["file_id"]) not in held]
    copies: dict[str, list[Path]] = {}
    for root in sources:
        for path in sorted(Path(root).rglob("f_*")):
            if path.is_file() and re.fullmatch(r"f_[0-9a-f]{24}", path.name):
                copies.setdefault(path.name, []).append(path)
    run = Run(store, work_log, dry)
    run.start()
    restored, nowhere, mismatched = [], [], []
    for w in missing:
        fid = w["file_id"]
        data, origin = None, ""
        for path in copies.get(fid, ()):
            got = path.read_bytes()
            if made.file_id_of(got) == fid:
                data, origin = got, str(path)
                break
            mismatched.append({"file_id": fid, "path": str(path)})
        if data is None:
            nowhere.append({k: w[k] for k in ("file_id", "name", "kind", "at", "seq")})
            continue
        item = _file_item(run, w["reader"], fid, data, w["name"], w["kind"], "ask",
                          _epoch(w["at"]), RESTORED, f"file:{w['reader']}:{fid}",
                          meta={"restored_from": origin})
        restored.append({"file_id": fid, "name": w["name"], "item_id": item, "from": origin})
    run.finish()
    problems = [f"copy_digest:{m['file_id']}" for m in mismatched]
    if not dry:
        back = {(v["owner_key"], v["file_id"]) for v in store.file_versions(
            [r["file_id"] for r in restored])}
        problems += [f"not_held_after:{w['file_id']}" for w in missing
                     if any(r["file_id"] == w["file_id"] for r in restored)
                     and (w["reader"], w["file_id"]) not in back]
    out = {"run_id": None if dry else run.run_id, "dry_run": dry, "answered_files": len(wanted),
           "missing": len(missing), "restored": restored, "found_nowhere": nowhere,
           "copy_mismatched": mismatched, "problems": problems}
    return (1 if problems else 0), out


def main(argv: Optional[Iterable[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="python3 -m operating.made_migrate")
    p.add_argument("command", choices=("migrate", "verify", "undo", "restore"))
    p.add_argument("--work-log", help="restore: the work log (read only)")
    p.add_argument("--from", dest="sources_from", action="append", default=[],
                   help="restore: a directory holding surviving copies (repeatable)")
    p.add_argument("--state-dir", default=os.environ.get("PLX_STATE_DIR", "/data/plx-state"))
    p.add_argument("--run")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--sources", default=",".join(SOURCES),
                   help="comma-separated: " + ", ".join(SOURCES) + " (default all)")
    args = p.parse_args(list(argv) if argv is not None else None)
    sources = [x.strip() for x in args.sources.split(",") if x.strip()]
    if not sources or set(sources) - set(SOURCES):
        print(json.dumps({"refused": f"--sources: some of {', '.join(SOURCES)}"}))
        return 2
    store = made.MadeStore.default()
    if not getattr(store.engine, "pg", False):
        print(json.dumps({"refused": "PLX_PG_DSN is not set"}))
        return 2
    state = Path(args.state_dir)
    if args.command == "migrate":
        code, out = migrate(store, state, dry=args.dry_run, sources=sources)
    elif args.command == "restore":
        if not args.work_log or not args.sources_from:
            code, out = 2, {"refused": "restore needs --work-log and at least one --from"}
        else:
            code, out = restore(store, Path(args.work_log),
                                [Path(x) for x in args.sources_from], dry=args.dry_run)
    elif not args.run:
        code, out = 2, {"refused": "--run is required"}
    elif args.command == "verify":
        out = verify(store, state, args.run, sources)
        code = 1 if out["problems"] else 0
    else:
        code, out = undo(store, args.run)
    print(json.dumps(out, indent=2, sort_keys=True, default=str))
    return code


if __name__ == "__main__":
    sys.exit(main())
