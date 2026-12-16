"""Code proven to derive and read what an earlier commit's code did keeps that commit's
digests (the pattern of generation 8's tables, 2026-10, which went with DI-02 phase 3b).

Three digests key what the served store keeps beyond its rows and step code:

* the **derivation code** (``ontology.project.derivation_code``): the kept document fields
  (``document_fields.KeptFields``, the delta's ``BoundedFields``), the delta layers'
  ``derivation`` stamp and its checkpoint key, and part of ``document_code``;
* the **readings code** (``integrations.captured_text.readings_code``): the kept readings of
  captured files (``KeptReadings``: the API's, the delta's, the primer's, page counts) and
  part of ``document_code``;
* ``document_code`` (``ontology.project``: ``document_groups`` keys), which digests the two
  above with six whole files.

A change that derives and reads the same records still moves them, so every kept field and
reading would be read again. Each table below names, file by file, how this tree differs
from BASE_COMMIT's, with why it derives and reads the same records. Only those differences
are undone before digesting (each must be exactly as listed, or the digest is the plain
one); a file differing in any other way is digested as it is, so any other change moves
the digest exactly as it would without this table. ``ontology/tests/test_code_equivalence.py``
recomputes BASE_COMMIT's side from its own tree.

This module's own bytes are not part of what it pins: like ``project._NOT_DERIVATION``'s
entries for it, what it changes is the value it returns.

Stdlib only.
"""

from __future__ import annotations

from typing import Iterable, Mapping

# Train 3's PIN (2026-11-15): the served code the tables below reach back to.
BASE_COMMIT = "c387ba7453"

_SELF = "ontology/code_equivalence.py"

# blob-zstd: the bytes form of a captured file may be held
# as ``<sha256>.zst``, one zstd frame of the same bytes (``integrations.blob_zstd``). Every
# ``blob_pack`` read of the bytes form (read, open_blob, head, size, exists) falls back to it
# and gives the bytes themselves; ``captured_text`` reads the bytes and tests a held form
# through ``blob_pack`` (read_blob, stored_text, _may_contain, reading_kept, the container
# memo's present test, blob_held) in place of the path, and so does ``document_fields``
# (``_bytes_held``; ``_bytes_kept`` through reading_kept). A test or read differs only for a form held packed or ``.zst`` and not
# as a file: none of the documents' blobs on the served store (counted 2026-11-15), and a ``.zst`` the compress pass writes holds the
# bytes its file held (verified before the file goes). So each file is read into the same
# bytes, the same reading and the same derived records.
_ZSTD: Mapping[str, tuple[str | None, str]] = {
    "integrations/blob_pack.py": (
        "5a7625b2bbb1c4222c779559402eec047686df80ea481496a4e8e07665d64e47",
        "1119f92bad61b3613c8595ae878054e9dc1b2e10ed25897404e21102e45ffa10"),
    "integrations/blob_zstd.py": (
        None,
        "f55f8f77d650a91571e97ec3b20a2f30df0e1debfae259561bd60321d35f2c13"),
    "integrations/captured_text.py": (
        "438700feeb874b844c36b31333e03b625f90d951652234330a518d4feb358ae3",
        "9f2d87f1aa11639528a3a562e3c684b7c5606d7605eecdf382c49702ac7c3f16"),
    "ontology/document_fields.py": (
        "3b9d6bca6910f9e729d24dec3d75db04e5f7b19a71fd8e07fbd5961c560d002d",
        "42a978e26ccf8db64257228ce7ff3d6bface52696782ea48e0930e2d9f61a426"),
}

# The capture store's new writer-side method (11-19):
# ``CaptureStore.acl_state`` returns the saved source ACL of a unit's current versions, for
# ``ListCapture``'s permission reuse. Only the captures call it
# (``integrations.capture_sharepoint_lists``, itself not derivation code); no derivation
# module names it (test) and no existing line of capture_store moved. ``then`` is the file
# the served key (c5e12474) was made with (main's capture_store before this change).
_ACL_STATE: Mapping[str, tuple[str | None, str]] = {
    "integrations/capture_store.py": (
        "18903995a90e60702e8cfa466787c3c5a0352d4bd4e54d61868f2c1614f1ea35",
        "c522cff66c20060044534029fb3ce9c30adaaf479c2590b2d0107dada3a7a698"),
}

# The image OCR reading: ``document_understanding.local_image_text``
# prepares an image before tesseract reads it (EXIF orientation, transparency flattened,
# size, an orientation retry; every page of a TIFF). Only the captures run it:
# ``captured_text.capture_text`` with ``image_ocr`` (capture_mail, capture_sharepoint,
# attach_fetch) and the case intake's ``use_case_parts.local_image_ocr``. Nothing that
# derives or reads a kept record does: an image's kept reading is read from its pinned
# OCR text (``captured_text.ocr_digest`` is in its reading key), a container member is
# read by ``read_text`` without image OCR, and an image without pinned text is read
# without OCR, as before. A newly captured image gets the new reading as its pinned
# text: data the delta reads as any changed text, not a re-keying. No other line of
# document_understanding moved, and no function the derivation, reading, member,
# projection, delta or mention code can reach runs the image OCR (call graph:
# ontology/tests/test_code_equivalence.py ImageOcrPinTest).
_IMAGE_OCR: Mapping[str, tuple[str | None, str]] = {
    "integrations/document_understanding.py": (
        "29818b68078b2724ae8753ca76651cf10f005ce72352fd5a5abe9a8944bb53a8",
        "fa8c5c80af674319c8e0e12c9417664627e00fc01684e455af1835deb9367e6c"),
}

# The PDF structural walk's operand visitor:
# ``document_understanding.pdf_page_text`` gains the
# keyword ``operand_visitor`` (pypdf's ``visitor_operand_before``), so the document tools
# (then ``doc_layout`` and ``report_pages``, both since removed) open PDFs through the one
# reader. Without it the function runs exactly as before (the new branch is taken only when it is passed), and no line
# outside ``pdf_page_text`` moved. Nothing that derives, reads, keeps members, projects,
# runs the delta or extracts mentions calls ``pdf_page_text`` at all (call graph:
# ontology/tests/test_code_equivalence.py PdfOperandPinTest); its callers are the Workbench's
# document tools (doc_fill, doc_style). Measured on 200 real PDFs
# (100 mail attachments, 100 SharePoint files) on a Spark: read_pages, extract_document and
# every pdf_page_text mode equal, output for output, in both trees. ``then`` is main's file
# (0b006ab428, the T11 train's), the one the current keys were made with.
_PDF_OPERANDS: Mapping[str, tuple[str | None, str]] = {
    "integrations/document_understanding.py": (
        "e0a4d70a3f0001c0236105476583c234c1b711bc192f1844863c2133c6515b72",
        "5f86a8c094e1d67db07d91356da9b7188318736e037cebd309f3764e7affbd08"),
}

# The transport out of the derivation (writes owner, 11-18): the mail
# source's people relation (``ontology.project``'s ``_exclusion``, read as records like
# capture_mail's) imported ``integrations.people_exclusion``, which imports
# ``live_source_guard`` and its grammar, so the guarded transport, its grammar, its write
# shapes, ``plx_hub_guard`` and ``integrations.http`` were derivation code: every new read
# or write path moved the digest (11-18: writes-on c5e12474 -> 40809e01). Now
# ``project._NOT_DERIVATION`` names that import (the only line of project.py that moved),
# so the derivation reaches none of the six. No derived record moves: none of them runs
# while a document's fields or members are derived, and the people relation is
# fingerprinted as the records it reads. ``then`` is the served key's (c5e12474, main
# 68cf23d9d7); ``ABSENT``: a file the derivation no longer reaches.
ABSENT = ""
_TRANSPORT_OUT: Mapping[str, tuple[str | None, str]] = {
    "ontology/project.py": (
        "b65638145828db3f1c116361c1cd575e7794d593d0f959299ff03c93b3fecd65",
        "f79c461449d3664388aabbeae567496f8a7d19bb5b0a618dafe5257b2879a01e"),
    "integrations/people_exclusion.py": (
        "ce71c3e42cdf87edc1c1be771d3ae80d5ebf12a4c0c5261728bf332dfea209ae", ABSENT),
    "integrations/live_source_guard.py": (
        "332383f0d5a832b0b405af37e9e444fddeeb508d61f1b8c1f0b689017cbc56c5", ABSENT),
    "integrations/live_source_grammar.py": (
        "89e3e82f243233af259c7bd967d22477b389df93b57fae3b4d23e595342b7eec", ABSENT),
    "integrations/plx_hub_guard.py": (
        "515032235e71503f3085f752ceb39dbaf75bbfdaac8798046e6b5d67439fd026", ABSENT),
    "integrations/http.py": (
        "706b74388fbfa936f1ad75751be61abba5a6326538a1c489a518e6be12872254", ABSENT),
}
# ``document_code`` digests project.py's bytes whole (with the derivation and readings
# codes): its value with _TRANSPORT_OUT's project.py and nothing else moved -> the served
# key (one line of project.py moved, no document is read differently).
VALUES: Mapping[str, Mapping[str, str]] = {"document_code": {
    "de06e1aaf36dbc15a0e76c9a4d2e84f7b73d3a50d844bb444c93adac4a1196d0":
    "2ba0a66b527095643cad850274adfa952303e7ddb0c1c84c2733b10c9d2b6e3b"}}

# kind -> groups of {file: (sha256 at BASE_COMMIT or None: not there, sha256 now)}, each
# group undone only while every file it lists is exactly its listed version.
# ``derivation``: ``project.derivation_files``
# paths; ``readings_code``: ``captured_text.READING_MODULES`` module names (of which only
# captured_text moved).
# _IMAGE_OCR is retired from the groups: document_understanding moved past its ``now`` at
# 0b006ab428 (the T11 train, a declared migration that re-keyed), so it can never hold
# again; _PDF_OPERANDS lists the same file at main's version, and a file sits in one group.
CHANGES: Mapping[str, tuple[Mapping[str, tuple[str | None, str]], ...]] = {
    "derivation": (_ZSTD, _ACL_STATE, _PDF_OPERANDS, _TRANSPORT_OUT),
    "readings_code": ({"integrations.captured_text": _ZSTD["integrations/captured_text.py"]},
                      {"integrations.document_understanding":
                       _PDF_OPERANDS["integrations/document_understanding.py"]}),
}


def earlier_files(kind: str, files: Iterable[tuple[str, str | None]]
                  ) -> list[tuple[str, str | None]]:
    """``files`` (name, sha256 or None: missing) as BASE_COMMIT's tree had them, as far
    as ``CHANGES[kind]`` proves: each group whose files are all exactly their listed
    versions now is put back to its BASE_COMMIT versions (a file BASE_COMMIT had not
    dropped); every other file as given, in the given order. A file a group lists as
    ``ABSENT`` (no longer reached) holds only while it is not among ``files``; put back,
    the derivation's order is restored (its modules by path, then its data files)."""
    files = [(name, sha) for name, sha in files if name != _SELF]
    held = dict(files)
    undo: dict[str, str | None] = {}
    for group in CHANGES.get(kind) or ():
        if all((name not in held) if now == ABSENT else held.get(name, "") == now
               for name, (_, now) in group.items()):
            undo.update({name: then for name, (then, _) in group.items()})
    out = [(name, undo[name] if name in undo else sha) for name, sha in files
           if name not in undo or undo[name] is not None]
    back = [(name, then) for name, then in undo.items() if name not in held and then]
    if not back:
        return out
    from pathlib import PurePosixPath
    from ontology.project import _DERIVATION_DATA
    data = [f for f in out if f[0] in _DERIVATION_DATA]
    modules = sorted([f for f in out if f[0] not in _DERIVATION_DATA] + back,
                     key=lambda f: PurePosixPath(f[0]).parts)
    return modules + data


def equivalent_derivation_code(files: Iterable[tuple[str, str]]) -> str | None:
    """The derivation code of ``files`` (``project.derivation_files``) with the proven
    changes undone (:func:`earlier_files`, with this Python and libraries); None (the plain
    digest) when they do not apply."""
    files = list(files)
    earlier = earlier_files("derivation", files)
    if earlier == [(name, sha) for name, sha in files if name != _SELF]:
        return None
    from ontology.project import environment_digest
    return environment_digest(earlier)


def earlier_value(kind: str, value: str) -> str:
    """``value`` itself, but a ``document_code`` value ``VALUES`` pins: that served key (no
    memo code is otherwise kept by value: ``mention_memo`` and ``text_index_memo`` digest
    no file the tables change; ``document_code`` keeps BASE_COMMIT's through the derivation
    and readings codes it digests). A value is a digest of every input, so it equals the
    pinned one only when nothing but the listed change moved."""
    return VALUES.get(kind, {}).get(value, value)


__all__ = ["BASE_COMMIT", "CHANGES", "earlier_files", "earlier_value",
           "equivalent_derivation_code"]
