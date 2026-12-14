"""Offline OCR for previously unread container members, one captured version at a time.

An isolated index builder passes an authorized CapturedRecord to produce(), then
passes its current record and that in-memory batch to project(). Index the returned
replacement documents only beside their records, through the ordinary audience and
time filters. Keep the reading with the document for page evidence. No API, shared
memo of OCR results, or automatic projection hook. No durable private text files.

The caller supplies the local OCR engine and language-data revision. Changing that
revision or the reader code invalidates the batch. Rebuild from the capture on a
miss. Partial OCR never replaces a gap or an existing reading.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from typing import Iterator, Mapping

from integrations import captured_text as ct
from integrations import document_understanding as du
from integrations.kept_members import MEMBER_MODULES
from ontology import project_graph as graph
from ontology.mentions import Document, file_text_fields
from ontology.project import CapturedRecord
from ontology.store import canonical
from operating.use_case_parts import members


@dataclass(frozen=True)
class Batch:
    key: str
    readings: tuple[tuple[str, ct.CapturedText], ...] = field(repr=False)


@dataclass(frozen=True, repr=False)
class IndexedMember:
    record: CapturedRecord
    document: Document
    reading: ct.CapturedText


def _key(record: CapturedRecord, engine: str) -> str:
    if not engine.strip() or not record.audience_key or not record.l1_handle:
        raise ValueError("OCR needs an engine revision and a scoped capture")
    code = ct.readings_code(MEMBER_MODULES + ("operating.member_ocr",))
    row = record.row
    pin = (code, engine, record.source, record.relation, record.record_key,
           record.audience_key, record.l1_handle, record.digest, record.recorded_at,
           record.superseded_at, record.missing_from_source_since, record.removals,
           row.get("content_sha256"), ct.file_type(row))
    return sha256(canonical(pin).encode()).hexdigest()


def _unread(member: ct.Member) -> bool:
    reading = member.reading
    return (not member.container and reading is not None
            and not reading.ocr_deferred and not reading.text_withheld
            and reading.text is None and member.text_status in ("unsupported", "no_text")
            and reading.source_sha256 == member.sha256)


def _complete(reading: ct.CapturedText) -> bool:
    return bool(not reading.ocr_deferred and not reading.text_withheld
                and reading.ocr_pages and reading.text)


def _scan(member: ct.Member, data: bytes) -> ct.CapturedText | None:
    if not _unread(member):
        return None
    info = {"name": member.name, "mime_type": member.mime_type}
    if ct.is_paged_file(info):
        if member.text_status != "no_text":  # encrypted or otherwise unsupported PDF
            return None
        result = ct.read_text(data, member.mime_type, filename=member.name, local_pdf_ocr=True)
    elif du.has_image_magic(data):
        status, text = ct.capture_text(data, info, image_ocr=True)
        if status != ct.TEXT_OCR or not text:
            return None
        result = ct.read_text(data, member.mime_type, filename=member.name, text=text)
    else:
        return None
    if _complete(result):
        return result
    return None


def produce(record: CapturedRecord, blobs: Path, *, engine: str) -> Batch:
    """Read only verified archive bytes. Missing originals yield no supplemental text."""
    key = _key(record, engine)
    data = ct.read_blob(blobs, record.row.get("content_sha256"))
    if data is None:
        return Batch(key, ())
    mime, name = ct.file_type(record.row)
    base = ct.read_container(data, name, mime)
    if base is None or base.retry:
        return Batch(key, ())
    files = members(data, name, mime)
    if not files:
        return Batch(key, ())
    index = {(m.path, m.sha256): m for m in base.members}
    readings = []
    for part in files["files"]:
        member = index.get((part["path"], part["sha256"]))
        if member is None or sha256(part["data"]).hexdigest() != member.sha256:
            continue
        try:
            result = _scan(member, part["data"])
        except (ValueError, RuntimeError, OSError):
            continue  # unavailable or failed OCR leaves the original gap intact
        if result is not None and result.source_sha256 == member.sha256:
            readings.append((member.path, result))
    return Batch(key, tuple(readings))


def project(record: CapturedRecord, blobs: Path, keys: Mapping[str, str],
            batch: Batch, *, engine: str) -> Iterator[IndexedMember]:
    """Yield only matched replacements. Do not use a stale batch or a dropped original."""
    if not batch.readings or _key(record, engine) != batch.key:
        return
    digest = record.row.get("content_sha256")
    if not isinstance(digest, str) or ct.read_blob(blobs, digest) is None:
        return
    base = ct.container_members(blobs, record.row)
    if base is None or base.retry or base.source_sha256 != digest:
        return
    unread = {(m.path, m.sha256) for m in base.members if _unread(m)}
    container = ct.byte_pinned(record.l1_handle, digest)
    readings = {ct.member_handle(container, path, r.source_sha256): r
                for path, r in batch.readings
                if (path, r.source_sha256) in unread and _complete(r)}
    if not readings:
        return
    records = {r.l1_handle: r for r in graph.member_records([record], blobs, keys)
               if r.l1_handle in readings and r.row.get("reason") in
               ("text_no_text", "text_unsupported")}
    for doc in graph.member_documents(record.l1_handle, record.row, blobs,
                                      recorded_at=record.recorded_at,
                                      superseded_at=record.superseded_at):
        rec = records.get(doc.citation)
        if rec is None or doc.text_withheld:
            continue
        reading = readings[doc.citation]
        text = reading.text
        if not text:
            continue
        fields = file_text_fields(doc.citation, graph.TEXT_FIELD, text, paged=reading.paged)
        row = dict(rec.row, state=graph.MEMBER_READ, reason=None, text_status=ct.TEXT_OCR,
                   ocr_pages=sorted(reading.ocr_pages),
                   text_sha256=sha256(text.encode()).hexdigest())
        yield IndexedMember(
            replace(rec, row=row, digest=sha256(canonical(row).encode()).hexdigest()),
            replace(doc, fields=doc.fields + fields), reading)
