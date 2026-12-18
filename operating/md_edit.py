"""A Markdown file opened in the document editor formatted (headings, lists, tables, quotes,
code, links, bold and italic as they read), and its edits saved back as Markdown.

The file's own text is the truth: it is read as top-level blocks (``living_doc``'s one
converter, ``markdown_block``), each block keeping the exact lines it came from. A save
writes every block the person did not change as those same lines, byte for byte (its blank
lines, its list marks, its line endings); only a block they changed or added is written from
the editor's document (``living_doc.to_markdown``), in the file's own line ending. So a
one-word edit changes one block of the file and nothing else.

A block the converter would not write back as it reads (front matter, raw HTML, a reference
link or footnote, a table column's alignment, indented code, a link to a relative address, an
image, anything whose converted form reads differently) is opened as its own Markdown text
(``raw``), shown as such and edited as text: nothing in it is reinterpreted or lost.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Mapping, Optional

from operating import living_doc as ld

# CommonMark constructs ``living_doc``'s converter does not read: a block holding one is
# opened as its own Markdown text
_FRONT = re.compile(r"^(---|\+\+\+)[ \t]*$")
_HTML_START = re.compile(r"^ {0,3}<(?:!--|[A-Za-z][A-Za-z0-9-]*(?:[\s/>]|$)|/[A-Za-z])")
_REF_DEF = re.compile(r"^ {0,3}\[[^\]]+\]:[ \t]*\S")
_INDENTED = re.compile(r"^(?: {4}|\t)")
# a link or image's address in the source (the converter keeps a link only to a safe address)
_LINK_TARGET = re.compile(r"(!?)\[[^\]]*\]\(\s*<?([^)\s>]*)")
_ALIGN_SEP = re.compile(r"(^|\|)[ \t]*:?-+:[ \t]*(\||$)|(^|\|)[ \t]*:-+[ \t]*(\||$)")


def _texts(node: Mapping[str, Any]) -> list[str]:
    out = []
    stack = [node]
    while stack:
        n = stack.pop()
        if n.get("type") == "text":
            out.append(str(n.get("text") or ""))
        stack.extend(n.get("content") or [])
    return out


_HARD_BREAK = re.compile(r"( {2,}|\\)$")


def _soft_breaks(node: dict[str, Any]) -> dict[str, Any]:
    """A block whose lines end with no hard-break mark (two spaces or a backslash): each line
    end inside a paragraph is a space, as CommonMark reads it (the converter keeps every line
    end as a break, which Ask's answers want)."""
    content = node.get("content")
    if not content:
        return node
    if any(c.get("type") == "hardBreak" for c in content):
        merged: list[dict[str, Any]] = []
        for c in content:
            merged.append({"type": "text", "text": " "} if c.get("type") == "hardBreak" else c)
        content = ld._merge(merged)
    return {**node, "content": [_soft_breaks(c) if c.get("type") != "text" else c for c in content]}


def _raw_why(src_lines: list[str], node: Mapping[str, Any]) -> Optional[str]:
    """Why a block is opened as its own Markdown text (None: it is drawn formatted)."""
    for ln in src_lines:
        if _REF_DEF.match(ln):
            return "a link reference"
    for ln in src_lines:
        for bang, href in _LINK_TARGET.findall(ln):
            if bang:
                return "an image"
            if not ld.SAFE_HREF.match(href):
                return "a link to a relative address"
    texts = _texts(node)
    joined = "\n".join(texts)
    if "](" in joined or "![" in joined:
        return "a link or image this editor does not draw"
    if "][" in joined or "[^" in joined:
        return "a reference link or footnote"
    if node.get("type") == "table" and len(src_lines) > 1 and _ALIGN_SEP.search(src_lines[1]):
        return "a table with aligned columns"
    if node.get("type") == "paragraph" and any(_INDENTED.match(ln) for ln in src_lines):
        return "indented text"
    once = ld.to_markdown({"type": "doc", "content": [node]})
    if ld.from_markdown(once).get("content", [None])[0] != node:
        return "Markdown this editor would write differently"
    return None


def _blocks(text: str) -> tuple[list[dict[str, Any]], str]:
    """The file as blocks, each with its own lines, the text before it (``gap``) and how it
    opens (``node`` or ``raw``), and the text after the last block. Blocks are read on the
    lines without their carriage returns; their own bytes (``src``, ``gap``, the tail) keep
    each line's own ending, so a file with mixed line endings keeps them."""
    raw = text.split("\n")
    lines = [ln[:-1] if ln.endswith("\r") else ln for ln in raw]
    out: list[dict[str, Any]] = []
    i, n = 0, len(lines)
    gap_from = 0
    while i < n:
        if not lines[i].strip():
            i += 1
            continue
        start = i
        why: Optional[str] = None
        node: Optional[dict[str, Any]] = None
        if start == 0 and _FRONT.match(lines[0]):
            close = next((j for j in range(1, n) if lines[j].strip() in (lines[0].strip(), "...")), None)
            if close is not None:
                i, why = close + 1, "front matter"
        if why is None and _HTML_START.match(lines[i]):
            comment = lines[i].lstrip().startswith("<!--")
            while i < n and lines[i].strip():
                i += 1
                if comment and "-->" in lines[i - 1]:
                    break
            why = "HTML"
        spans: list[tuple[int, int]] = []
        if why is None:
            node, i = ld.markdown_block(lines, i, spans)
            while i > start + 1 and not lines[i - 1].strip():
                i -= 1                     # blank lines a block took in belong between blocks
            if node.get("type") not in ("codeBlock",) and not any(_HARD_BREAK.search(ln) for ln in lines[start:i]):
                node = _soft_breaks(node)
            why = _raw_why(lines[start:i], node)
        # the text between the previous block's last line and this one: that line's own end,
        # then every blank line (before the first block: the blank lines the file starts with)
        gap = ("\n" if out else "") + "".join(ln + "\n" for ln in raw[gap_from:start])
        entry: dict[str, Any] = {"gap": gap, "src": "\n".join(raw[start:i]), "norm": "\n".join(lines[start:i]), "why": why,
                                 "node": None if why else ld.validate({"type": "doc", "content": [node]})["content"][0]}
        if not why and spans and node is not None and len(spans) == len(node.get("content") or []):
            # a list: each item's own lines, and whether blank lines part its items (a loose list)
            entry["items"] = ["\n".join(raw[a:b]) for a, b in spans]
            entry["loose"] = any(not ln.strip() for (_a, b), (c, _d) in zip(spans, spans[1:]) for ln in lines[b:c])
        out.append(entry)
        gap_from = i
    if not out:
        return out, text
    return out, ("\n" + "\n".join(raw[gap_from:]) if gap_from < n else "")


def _item_md(list_node: Mapping[str, Any], item: Mapping[str, Any]) -> str:
    one = {k: v for k, v in list_node.items() if k != "content"}
    return ld.to_markdown({"type": "doc", "content": [{**one, "content": [item]}]}).rstrip("\n")


_MARK = re.compile(r"^(\s*)([-*+]|\d{1,9}([.)]))")


def _list_body(node: Mapping[str, Any], own: Mapping[str, Any], nl: str = "\n") -> str:
    """A changed list written item by item: an item that reads as one of the list's own (in
    order) keeps that item's own lines; a new or changed item is written with the list's own
    mark (``*`` stays ``*``, ``1)`` stays ``)``), since another mark would start a new list."""
    old_items = own["node"].get("content") or []
    old_md = [_item_md(own["node"], it) for it in old_items]
    first = _MARK.match(own["items"][0]) if own["items"] else None
    out: list[str] = []
    used = 0
    start = int((node.get("attrs") or {}).get("start") or 1)
    for k, item in enumerate(node.get("content") or []):
        text = _item_md(node, item)
        hit = next((j for j in range(used, len(old_md)) if old_md[j] == text), None)
        if hit is not None:
            out.append(own["items"][hit])
            used = hit + 1
            continue
        if first is not None:
            mark = first.group(2)
            ordered = mark[0].isdigit()
            # an ordered item is numbered where it stands; a bullet takes the list's own bullet
            text = _MARK.sub(lambda m: m.group(1) + (f"{start + k}{mark[-1]}" if ordered else mark), text, count=1)
        out.append(text.replace("\n", nl))
    body = ""
    for k, item in enumerate(out):
        body += (_sep(body, nl, bool(own.get("loose"))) if k else "") + item
    return body


def _decode(data: bytes, refused: Callable[[str, str], Exception]) -> tuple[str, str, bool]:
    bom = data.startswith(b"\xef\xbb\xbf")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise refused("unreadable", "This file is not UTF-8 text, so it is not edited here.") from None
    crlf = text.count("\r\n")
    # the ending a changed or new line is written with: the file's own, the one most of its lines have
    nl = "\r\n" if crlf > text.count("\n") - crlf else "\n"
    return text, nl, bom


def _sep(prev: str, nl: str, blank: bool) -> str:
    """Between ``prev`` (written) and what follows: a line end (the one ``prev``'s own last line
    already began, else the file's own) and a blank line when ``blank``."""
    return ("\n" if prev.endswith("\r") else nl) + (nl if blank else "")


def open_markdown(data: bytes, refused: Callable[[str, str], Exception]) -> dict[str, Any]:
    """``{"kind": "markdown", "blocks": [{"id", "node" | "raw", "why"?}]}``: each block of the
    file formatted (a content node of ``living_doc``'s schema) or as its own text."""
    text, _nl, _bom = _decode(data, refused)
    blocks, _tail = _blocks(text)
    out = []
    for n, b in enumerate(blocks):
        entry: dict[str, Any] = {"id": f"m{n + 1}"}
        if b["node"] is None:
            entry.update(raw=b["norm"], why=b["why"])
        else:
            entry["node"] = b["node"]
        out.append(entry)
    return {"kind": "markdown", "blocks": out}


def save_markdown(data: bytes, edit: Mapping[str, Any], refused: Callable[[str, str], Exception]) -> bytes:
    """The file with ``edit`` (``{"blocks": [{"id": a block's id or None, "node": a content
    node} | {"id", "raw": its Markdown text}]}``, the document's blocks in order) in it: an
    unchanged block's own lines, a changed or new block written as Markdown (module doc)."""
    if set(edit) - {"blocks"} or not isinstance(edit.get("blocks"), list):
        raise refused("bad_edit", "The edit is not one this saves.")
    text, nl, bom = _decode(data, refused)
    blocks, tail = _blocks(text)
    by_id = {f"m{n + 1}": b for n, b in enumerate(blocks)}
    seen: set[str] = set()
    pieces: list[str] = []
    last_generated = False
    for e in edit["blocks"]:
        if not isinstance(e, Mapping) or set(e) - {"id", "node", "raw"} or ("node" in e) == ("raw" in e):
            raise refused("bad_edit", "A block is not one this saves.")
        bid = e.get("id")
        if bid is not None and (not isinstance(bid, str) or bid not in by_id):
            raise refused("bad_edit", f"This document has no block {bid!r}.")
        own = by_id[bid] if bid is not None and bid not in seen else None
        if bid is not None:
            seen.add(bid)
        if "raw" in e:
            if not isinstance(e["raw"], str):
                raise refused("bad_edit", "A block's text is text.")
            body = e["raw"].replace("\r\n", "\n")
            generated = not (own is not None and own["node"] is None and body == own["norm"])
            body = body.replace("\n", nl) if generated else own["src"]   # type: ignore[index]
        else:
            try:
                node = ld.validate({"type": "doc", "content": [e["node"]]})["content"][0]
            except ld.DocRefused as why:
                raise refused("bad_edit", f"A block is not one this saves ({why}).") from None
            body = ld.to_markdown({"type": "doc", "content": [node]}).rstrip("\n")
            generated = True
            if own is not None and own["node"] is not None and \
                    body == ld.to_markdown({"type": "doc", "content": [own["node"]]}).rstrip("\n"):
                body, generated = own["src"], False   # reads the same as it did: its own lines, as they were
            elif own is not None and own.get("items") and node.get("type") == own["node"].get("type"):
                body = _list_body(node, own, nl)
            else:
                body = body.replace("\n", nl)
        if not body.strip():
            continue                       # an emptied or empty block: Markdown has no empty block
        written = "".join(pieces)
        if own is None:
            gap = _sep(written, nl, True) if pieces else ""
        else:
            gap = own["gap"]
            if not pieces and own is not blocks[0]:
                gap = blocks[0]["gap"]     # the file's first block went: the file starts as it did
            elif pieces and last_generated and nl == "\r\n" and gap.startswith("\n") and not written.endswith("\r"):
                gap = "\r" + gap          # after a written line, the line end it would have had
        pieces.append(gap + body)
        last_generated = generated
    written = "".join(pieces)
    if blocks and pieces and last_generated and nl == "\r\n" and tail.startswith("\n") and not written.endswith("\r"):
        tail = "\r" + tail
    out = written + (tail if blocks else nl)
    if not blocks and not out.strip():
        out = ""
    encoded = (b"\xef\xbb\xbf" if bom else b"") + out.encode("utf-8")
    if encoded == data:
        raise refused("unchanged", "Nothing changed, so no new version was saved.")
    return encoded


__all__ = ["open_markdown", "save_markdown"]
