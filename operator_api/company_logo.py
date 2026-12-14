"""The company's own logo, kept as a company asset beside its mined document layouts
(``<state>/doc-style/company-logo.json`` and the image it names) and printed by the host in
the letterhead of a document the model designs (``report_page.fill``: ``data-plx-letterhead``).

* **Where it comes from.** A person names one captured original (a SharePoint file of the
  SharePoint capture, by its ``sharepoint://`` handle, and for an Office file the member
  inside it, ``word/media/image6.svg``); ``install`` copies those bytes, read-only from the
  capture store, and keeps the handle, path, version time and digests with it. Nothing is
  chosen from names or shapes here: the asset is the file a person named.
* **What it may be.** An SVG (checked as an XML tree: the drawing elements a designed page
  may use, ``report_page.SVG_TAGS``, an embedded PNG/JPEG picture at most; no script, event
  attribute, DOCTYPE or entity, outside address, ``@import`` or loading CSS) or a PNG or
  JPEG (by its bytes). Anything else is refused with why, never kept.
* **How it is printed.** As ``<img src="data:...">`` the host writes after the page is
  sanitised (the model itself can never write an image): the page's content policy allows
  only ``data:`` images, nothing loads, and an SVG in an image runs nothing.
* **Reading** (``load``): the kept bytes are checked against their recorded digest on every
  read; none on record is ``None`` (the letterhead prints its lines alone), a damaged or
  unreadable asset is logged and ``None`` too, never a broken picture.

CLI (after review): ``python3 -m operator_api.company_logo install
--state-dir <state> --sharepoint '<handle>' [--member <path inside it>]``; ``show``
prints what is kept and where it came from. Evidence: isolated-fixture
(``operator_api/tests/test_report_layout.py``)."""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import io
import json
import logging
import re
import sqlite3
import sys
import zipfile
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence
from xml.etree import ElementTree as ET

LOG = logging.getLogger("operator_api.company_logo")
META = "company-logo.json"
MIMES = {"svg": "image/svg+xml", "png": "image/png", "jpeg": "image/jpeg"}
MAX_BYTES = 2_000_000      # a letterhead logo; a larger file is refused, said, never cut
_SVG_NS = "{http://www.w3.org/2000/svg}"
_XLINK = "{http://www.w3.org/1999/xlink}href"
_PICTURE = re.compile(r"data:image/(?:png|jpeg);base64,[A-Za-z0-9+/=\s]+")


class LogoRefused(ValueError):
    """The file is not kept as the logo: ``why`` says what is wrong with it."""


def kind_of(data: bytes) -> str:
    """``svg``, ``png`` or ``jpeg`` from the bytes; LogoRefused for anything else."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    head = data[:512].lstrip(b"\xef\xbb\xbf \t\r\n")
    if head.startswith((b"<svg", b"<?xml")):
        return "svg"
    raise LogoRefused("not an SVG, PNG or JPEG image")


def svg_problems(data: bytes) -> list[str]:
    """What keeps an SVG from being the letterhead's logo (module doc); [] when none."""
    from . import report_page as rp
    text = data.decode("utf-8", "replace")
    if re.search(r"<!DOCTYPE|<!ENTITY", text, re.I):
        return ["it declares a DOCTYPE or entity"]
    try:
        root = ET.fromstring(data)
    except ET.ParseError as err:
        return [f"it is not well-formed XML ({err})"]
    problems: list[str] = []
    if root.tag not in (_SVG_NS + "svg", "svg"):
        problems.append("its root is not <svg>")
    for el in root.iter():
        name = el.tag.split("}")[-1]
        if name.lower() not in rp.SVG_TAGS and name != "image":
            problems.append(f"<{name}> is not a drawing element a page may hold")
        for key, value in el.attrib.items():
            attr = key.split("}")[-1].lower()
            if attr.startswith("on"):
                problems.append(f"<{name}> has the event attribute {attr}")
            elif key == _XLINK or attr == "href":
                v = value.strip()
                if not (v.startswith("#") or (name == "image" and _PICTURE.fullmatch(v))):
                    problems.append(f"<{name}> links to {v[:60]!r}: only #ids and an "
                                    "embedded PNG/JPEG picture")
            elif attr == "style":
                problems += [f"<{name}> style: {p}" for p in rp.css_problems(value, "style")]
        if name == "image" and not any(k == _XLINK or k.split("}")[-1] == "href"
                                       for k in el.attrib):
            problems.append("<image> without an embedded picture")
    return list(dict.fromkeys(problems))


def checked(data: bytes) -> str:
    """The logo's kind once it may be kept (module doc); LogoRefused with every problem."""
    if not data or len(data) > MAX_BYTES:
        raise LogoRefused(f"{len(data or b'')} bytes: a logo is 1 to {MAX_BYTES} bytes")
    kind = kind_of(data)
    if kind == "svg":
        problems = svg_problems(data)
        if problems:
            raise LogoRefused("; ".join(problems))
    return kind


def _dir(state_dir: Any) -> Path:
    return Path(str(state_dir or "")) / "doc-style"


def load(state_dir: Any) -> Optional[dict[str, Any]]:
    """The kept logo: ``{"data_uri", "mime", "sha256", "source"}``, or None (module doc)."""
    if not state_dir:
        return None
    meta_path = _dir(state_dir) / META
    try:
        meta = json.loads(meta_path.read_text("utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as err:
        LOG.warning("company logo not read (%s): the letterhead prints without it",
                    type(err).__name__)
        return None
    try:
        name = str(meta["file"])
        if "/" in name or name.startswith("."):
            raise ValueError("file")
        data = (_dir(state_dir) / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != meta["sha256"]:
            raise ValueError("digest")
        kind = checked(data)
    except (OSError, KeyError, TypeError, ValueError) as err:
        LOG.warning("company logo damaged (%s: %s): the letterhead prints without it",
                    type(err).__name__, str(err)[:200])
        return None
    mime = MIMES[kind]
    return {"data_uri": f"data:{mime};base64," + base64.b64encode(data).decode("ascii"),
            "mime": mime, "sha256": meta["sha256"], "source": meta.get("source") or {}}


def install(state_dir: Any, data: bytes, source: Mapping[str, Any]) -> dict[str, Any]:
    """Keep ``data`` as the company's logo with where it came from (``source``); the
    metadata written, or LogoRefused. Written whole (a temporary file renamed over)."""
    from operating import doc_style as ds
    kind = checked(data)
    root = _dir(state_dir)
    root.mkdir(parents=True, exist_ok=True)
    gid = Path(str(state_dir)).stat().st_gid
    name = f"company-logo.{kind}"
    meta = {"file": name, "kind": kind, "sha256": hashlib.sha256(data).hexdigest(),
            "bytes": len(data), "source": dict(source),
            "installed_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    for target, body in ((root / name, data),
                         (root / META, json.dumps(meta, indent=1).encode("utf-8"))):
        tmp = target.with_name(f".{target.name}.tmp")
        tmp.write_bytes(body)
        ds.share(tmp, 0o640, gid)
        tmp.replace(target)
    return meta


def from_sharepoint(state_dir: Any, handle: str, member: Optional[str] = None
                    ) -> tuple[bytes, dict[str, Any]]:
    """The bytes of a captured SharePoint original (and of ``member`` inside it), read-only
    from the capture store, with where they came from. LogoRefused when it is not held."""
    from operating import doc_style_mine as mine
    state = Path(str(state_dir))
    found = None
    for path in sorted((state / "sharepoint-capture").glob("*.db")):
        db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        try:
            row = db.execute("SELECT record, content_sha256 FROM items WHERE l1_handle = ? "
                             "AND superseded_at IS NULL AND content_status = 'captured'",
                             (handle,)).fetchone()
        finally:
            db.close()
        if row and row[1]:
            found = (path, json.loads(row[0]), row[1])
            break
    if found is None:
        raise LogoRefused("no captured original holds that handle")
    path, record, digest = found
    try:
        data = mine._blob(state, {"store": "sharepoint", "db": str(path), "digest": digest})
    except FileNotFoundError:
        raise LogoRefused("the capture no longer holds that original's bytes") from None
    source = {"handle": handle, "path": record.get("path"), "name": record.get("name"),
              "last_modified": record.get("last_modified"), "container_sha256": digest}
    if member:
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                data = z.read(member)
        except (zipfile.BadZipFile, KeyError):
            raise LogoRefused(f"{member!r} is not a file inside it") from None
        source["member"] = member
    return data, source


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m operator_api.company_logo")
    sub = parser.add_subparsers(dest="cmd", required=True)
    put = sub.add_parser("install", help="keep a captured original as the company's logo")
    put.add_argument("--state-dir", required=True)
    put.add_argument("--sharepoint", required=True, help="the original's sharepoint:// handle")
    put.add_argument("--member", help="the file inside an Office original (word/media/...)")
    show = sub.add_parser("show", help="what is kept and where it came from")
    show.add_argument("--state-dir", required=True)
    args = parser.parse_args(argv)
    if args.cmd == "show":
        got = load(args.state_dir)
        print(json.dumps({k: v for k, v in (got or {}).items() if k != "data_uri"}
                         or {"logo": "none on record (or damaged: see the log)"}, indent=1))
        return 0 if got else 1
    try:
        data, source = from_sharepoint(args.state_dir, args.sharepoint, args.member)
        meta = install(args.state_dir, data, source)
    except LogoRefused as why:
        print(f"not kept: {why}", file=sys.stderr)
        return 2
    print(json.dumps(meta, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
