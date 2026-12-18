"""A living document's content and its conversions (``operator_api.living_docs`` keeps them).

The content is ProseMirror JSON in the editor's own schema (TipTap's node and mark names, the
app's ``living-doc`` component): one format the editor edits, the store keeps and versions,
and a later real-time editor can map onto a shared Yjs document (``y-prosemirror`` takes the
same JSON). Everything here is the standard library:

* ``validate``: a content tree of known nodes, marks and attributes only; anything else is
  refused (``DocRefused``), never kept or rendered.
* ``from_markdown``: an Ask answer (its own Markdown) as a document.
* ``from_docx``: a Word file as a document, with ``notes`` naming every part of the file the
  editor does not carry (headers, footers, charts, text boxes ...), counted, so a save never
  drops them unsaid. Word's own tracked changes and comments come in as suggestions and
  comments.
* ``to_docx``: the document as a Word file: headings, lists (numbered lists restart), check
  lists as Word check boxes, tables, links, images, pending suggestions as Word tracked
  changes and comments as Word comments. No house style: Word's own default look.
* ``to_html``: the document as a plain printable page (``operating.html_print`` prints it).
* ``to_markdown``: the document as Markdown.

The model writes the content and its structure; nothing here decides what a document is.
Evidence label of the tests: ``isolated-fixture``."""
from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import html
import io
import json
import re
from typing import Any, Iterable, Iterator, Mapping, Optional, Sequence
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape
import zipfile

# ---------------------------------------------------------------- schema

BLOCKS = {
    "paragraph": {"textAlign"},
    "heading": {"level", "textAlign"},
    "bulletList": set(),
    "orderedList": {"start", "type"},
    "listItem": set(),
    "taskList": set(),
    "taskItem": {"checked"},
    "blockquote": set(),
    "codeBlock": {"language"},
    "horizontalRule": set(),
    "table": set(),
    "tableRow": set(),
    "tableCell": {"colspan", "rowspan", "colwidth"},
    "tableHeader": {"colspan", "rowspan", "colwidth"},
    "image": {"src", "alt", "title", "width", "height"},
}
INLINES = {"text": set(), "hardBreak": set()}
NODES = {"doc": set(), **BLOCKS, **INLINES}
MARKS = {
    "bold": set(), "italic": set(), "underline": set(), "strike": set(), "code": set(),
    "link": {"href", "target", "rel", "class", "title"},
    "highlight": {"color"},
    "comment": {"id"},
    # the suggestion marks (``@handlewithcare/prosemirror-suggest-changes``)
    "insertion": {"id"}, "deletion": {"id"},
    "modification": {"id", "type", "attrName", "previousValue", "newValue"},
}
SAFE_HREF = re.compile(r"^(https?:|mailto:|tel:|/|#)", re.I)
IMAGE_SRC = re.compile(r"^data:image/(png|jpeg|gif|webp|bmp);base64,[A-Za-z0-9+/=\s]*$", re.I)
COMMENT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class DocRefused(ValueError):
    """A content tree or file this module will not take; ``code`` says why in one word."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code, self.detail = code, detail


def _scalar(v: Any) -> bool:
    return v is None or isinstance(v, (str, int, float, bool))


def validate(doc: Any) -> dict[str, Any]:
    """``doc`` when it is a content tree of known nodes, marks and attributes; else
    ``DocRefused``. A link whose address is not web, mail, phone or in-app, or an image
    that is not an embedded picture, is refused (nothing in a document fetches)."""
    if not isinstance(doc, dict) or doc.get("type") != "doc":
        raise DocRefused("not_a_document", "the top node is not a document")
    stack: list[tuple[Any, int]] = [(doc, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > 200:
            raise DocRefused("too_deep", "the document nests more than 200 levels")
        if not isinstance(node, dict):
            raise DocRefused("bad_node", "a node is not an object")
        kind = node.get("type")
        if kind not in NODES:
            raise DocRefused("unknown_node", str(kind)[:60])
        extra = set(node) - {"type", "attrs", "content", "marks", "text"}
        if extra:
            raise DocRefused("unknown_field", sorted(extra)[0][:60])
        attrs = node.get("attrs") or {}
        if not isinstance(attrs, dict):
            raise DocRefused("bad_attrs", kind)
        for k, v in attrs.items():
            if k not in NODES[kind]:
                raise DocRefused("unknown_attr", f"{kind}.{k}"[:80])
            if k == "colwidth":
                if v is not None and not (isinstance(v, list) and all(isinstance(x, (int, float)) or x is None for x in v)):
                    raise DocRefused("bad_attr", f"{kind}.{k}")
            elif not _scalar(v):
                raise DocRefused("bad_attr", f"{kind}.{k}")
        if kind == "image" and not IMAGE_SRC.match(str(attrs.get("src") or "")):
            raise DocRefused("image_not_embedded", "an image must be an embedded picture")
        if kind == "heading" and attrs.get("level") not in (1, 2, 3, 4, 5, 6):
            raise DocRefused("bad_attr", "heading.level")
        if kind == "text":
            if not isinstance(node.get("text"), str) or node["text"] == "":
                raise DocRefused("bad_text", "a text node holds no text")
        elif "text" in node:
            raise DocRefused("bad_text", f"{kind} holds text")
        for mk in node.get("marks") or []:
            if not isinstance(mk, dict) or mk.get("type") not in MARKS:
                raise DocRefused("unknown_mark", str(mk.get("type") if isinstance(mk, dict) else mk)[:60])
            mattrs = mk.get("attrs") or {}
            if not isinstance(mattrs, dict) or set(mk) - {"type", "attrs"}:
                raise DocRefused("bad_mark", mk["type"])
            for k, v in mattrs.items():
                if k not in MARKS[mk["type"]]:
                    raise DocRefused("unknown_attr", f"{mk['type']}.{k}"[:80])
                if mk["type"] == "modification" and k in ("previousValue", "newValue"):
                    continue   # the attribute's old/new value (any JSON the editor wrote)
                if not _scalar(v):
                    raise DocRefused("bad_attr", f"{mk['type']}.{k}")
            if mk["type"] == "link" and not SAFE_HREF.match(str(mattrs.get("href") or "")):
                raise DocRefused("unsafe_link", str(mattrs.get("href"))[:80])
            if mk["type"] == "comment" and not COMMENT_ID.match(str(mattrs.get("id") or "")):
                raise DocRefused("bad_attr", "comment.id")
        content = node.get("content")
        if content is not None:
            if not isinstance(content, list):
                raise DocRefused("bad_content", kind)
            if kind in INLINES:
                raise DocRefused("bad_content", f"{kind} holds content")
            stack.extend((c, depth + 1) for c in content)
    return doc


def _text(t: str, marks: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "text", "text": t}
    if marks:
        out["marks"] = [dict(m) for m in marks]
    return out


def _para(inl: list[dict[str, Any]]) -> dict[str, Any]:
    return {"type": "paragraph", "content": inl} if inl else {"type": "paragraph"}


def plain_text(node: Mapping[str, Any]) -> str:
    """The text of a node (blocks on lines of their own)."""
    if node.get("type") == "text":
        return str(node.get("text") or "")
    if node.get("type") == "hardBreak":
        return "\n"
    parts = [plain_text(c) for c in node.get("content") or []]
    return ("\n" if node.get("type") in ("doc", "bulletList", "orderedList", "taskList",
                                          "blockquote", "listItem", "taskItem", "table",
                                          "tableRow") else "").join(parts)


def title_of(doc: Mapping[str, Any]) -> str:
    """The document's first heading's text, else its first line (empty: no text)."""
    for block in doc.get("content") or []:
        if block.get("type") == "heading":
            t = plain_text(block).strip()
            if t:
                return t
    for block in doc.get("content") or []:
        t = plain_text(block).strip()
        if t:
            return t.splitlines()[0]
    return ""


# ---------------------------------------------------------------- Markdown in

_INLINE = re.compile(
    r"\\(?P<esc>[!-/:-@\[-`{-~])"
    r"|(?P<code>`+)(?P<codetext>.+?)(?P=code)"
    r"|\[(?P<ltext>[^\]]+)\]\((?P<href>[^)\s]+)(?:\s+\"[^\"]*\")?\)"
    r"|<(?P<auto>https?://[^>\s]+)>"
    r"|(?P<bi>\*\*\*|___)(?P<bitext>.+?)(?P=bi)"
    r"|(?P<b>\*\*|__)(?P<btext>.+?)(?P=b)"
    r"|~~(?P<stext>.+?)~~"
    r"|==(?P<htext>.+?)=="
    r"|(?<![\w*])\*(?P<itext>[^*\s](?:[^*]*[^*\s])?)\*(?!\*)"
    r"|(?<![\w_])_(?P<itext2>[^_\s](?:[^_]*[^_\s])?)_(?![\w_])",
    re.S)


def inline_markdown(text: str, marks: Sequence[Mapping[str, Any]] = ()) -> list[dict[str, Any]]:
    """Markdown inline text as text nodes with marks (bold, italic, strike, code, links,
    highlight); a line break inside a paragraph is a hard break."""
    out: list[dict[str, Any]] = []
    pos = 0
    lines = text.split("\n")
    if len(lines) > 1:
        for i, line in enumerate(lines):
            if i:
                out.append({"type": "hardBreak"})
            out.extend(inline_markdown(line.rstrip("\\").rstrip(), marks))
        return out
    for m in _INLINE.finditer(text):
        if m.start() > pos:
            out.append(_text(text[pos:m.start()], marks))
        g = m.groupdict()
        if g["esc"] is not None:
            out.append(_text(g["esc"], marks))
        elif g["code"]:
            out.append(_text(g["codetext"], [*marks, {"type": "code"}]))
        elif g["ltext"] is not None:
            href = g["href"]
            if SAFE_HREF.match(href):
                out.extend(inline_markdown(g["ltext"], [*marks, {"type": "link", "attrs": {"href": href}}]))
            else:
                out.extend(inline_markdown(g["ltext"], marks))
        elif g["auto"]:
            out.append(_text(g["auto"], [*marks, {"type": "link", "attrs": {"href": g["auto"]}}]))
        elif g["bi"]:
            out.extend(inline_markdown(g["bitext"], [*marks, {"type": "bold"}, {"type": "italic"}]))
        elif g["b"]:
            out.extend(inline_markdown(g["btext"], [*marks, {"type": "bold"}]))
        elif g["stext"] is not None:
            out.extend(inline_markdown(g["stext"], [*marks, {"type": "strike"}]))
        elif g["htext"] is not None:
            out.extend(inline_markdown(g["htext"], [*marks, {"type": "highlight"}]))
        else:
            out.extend(inline_markdown(g["itext"] or g["itext2"], [*marks, {"type": "italic"}]))
        pos = m.end()
    if pos < len(text):
        out.append(_text(text[pos:], marks))
    return _merge([n for n in out if n.get("type") != "text" or n["text"]])


_LIST = re.compile(r"^(?P<ind>[ \t]*)(?P<mark>[-*+]|\d{1,9}[.)])[ \t]+(?P<rest>.*)$")
_TASK = re.compile(r"^\[(?P<x>[ xX])\][ \t]+(?P<rest>.*)$")
_HEAD = re.compile(r"^(?P<h>#{1,6})[ \t]+(?P<t>.*?)[ \t]*#*[ \t]*$")
_HR = re.compile(r"^[ \t]*([-*_])([ \t]*\1){2,}[ \t]*$")
_FENCE = re.compile(r"^[ \t]*(?P<f>`{3,}|~{3,})[ \t]*(?P<lang>[\w+#.-]*)")
_TABLE_SEP = re.compile(r"^[ \t]*\|?[ \t]*:?-{2,}:?[ \t]*(\|[ \t]*:?-{2,}:?[ \t]*)*\|?[ \t]*$")


def _cells(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", s)]


def _indent(s: str) -> int:
    return len(s.replace("\t", "    "))


def from_markdown(md: str) -> dict[str, Any]:
    """A document from Markdown (an Ask answer as written): every line is kept."""
    lines = str(md or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return {"type": "doc", "content": _md_blocks(lines) or [_para([])]}


def _md_blocks(lines: list[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    i, n = 0, len(lines)
    while i < n:
        if not lines[i].strip():
            i += 1
            continue
        node, i = markdown_block(lines, i)
        out.append(node)
    return out


_SETEXT = re.compile(r"^ {0,3}(?P<u>=+|-+)[ \t]*$")


def markdown_block(lines: list[str], i: int, item_spans: Optional[list[tuple[int, int]]] = None) -> tuple[dict[str, Any], int]:
    """The block starting at line ``i`` (not blank) and the line after it; a list's items' own
    lines go in ``item_spans`` when given."""
    n = len(lines)
    line = lines[i]
    fence = _FENCE.match(line)
    if fence:
        f = fence.group("f")
        body: list[str] = []
        i += 1
        while i < n and not lines[i].strip().startswith(f):
            body.append(lines[i])
            i += 1
        i += 1
        node: dict[str, Any] = {"type": "codeBlock", "attrs": {"language": fence.group("lang") or None}}
        if "\n".join(body):
            node["content"] = [_text("\n".join(body))]
        return node, min(i, n)
    head = _HEAD.match(line)
    if head:
        return {"type": "heading", "attrs": {"level": len(head.group("h"))},
                **({"content": c} if (c := inline_markdown(head.group("t"))) else {})}, i + 1
    if _HR.match(line):
        return {"type": "horizontalRule"}, i + 1
    if "|" in line and i + 1 < n and _TABLE_SEP.match(lines[i + 1]):
        rows = [_cells(line)]
        i += 2
        while i < n and lines[i].strip() and "|" in lines[i]:
            rows.append(_cells(lines[i]))
            i += 1
        width = max(len(r) for r in rows)
        trs = []
        for ri, r in enumerate(rows):
            cell = "tableHeader" if ri == 0 else "tableCell"
            trs.append({"type": "tableRow", "content": [
                {"type": cell, "content": [_para(inline_markdown(c))]}
                for c in r + [""] * (width - len(r))]})
        return {"type": "table", "content": trs}, i
    if line.lstrip().startswith(">"):
        quoted = []
        while i < n and lines[i].lstrip().startswith(">"):
            quoted.append(re.sub(r"^[ \t]*>[ \t]?", "", lines[i]))
            i += 1
        return {"type": "blockquote", "content": _md_blocks(quoted) or [_para([])]}, i
    if _LIST.match(line):
        return _md_list(lines, i, item_spans)
    para = [line.strip()]
    i += 1
    while i < n and lines[i].strip() and not (
            _HEAD.match(lines[i]) or _FENCE.match(lines[i]) or _LIST.match(lines[i])
            or lines[i].lstrip().startswith(">") or _HR.match(lines[i])
            or ("|" in lines[i] and i + 1 < n and _TABLE_SEP.match(lines[i + 1]))):
        if _SETEXT.match(lines[i]):
            break
        para.append(lines[i].strip())
        i += 1
    # a paragraph underlined with === or --- is a heading (CommonMark's setext heading)
    if i < n and (setext := _SETEXT.match(lines[i])):
        return {"type": "heading", "attrs": {"level": 1 if setext.group("u")[0] == "=" else 2},
                **({"content": c} if (c := inline_markdown("\n".join(para))) else {})}, i + 1
    return _para(inline_markdown("\n".join(para))), i


def _md_list(lines: list[str], i: int, item_spans: Optional[list[tuple[int, int]]] = None) -> tuple[dict[str, Any], int]:
    """A list from line ``i``; ``item_spans`` (when given) gets each item's own lines (start, end)."""
    first = _LIST.match(lines[i])
    assert first is not None
    base = _indent(first.group("ind"))
    ordered = first.group("mark")[0].isdigit()
    task = not ordered and bool(_TASK.match(first.group("rest")))
    items: list[dict[str, Any]] = []
    n = len(lines)
    while i < n:
        m = _LIST.match(lines[i])
        if not m or _indent(m.group("ind")) != base or m.group("mark")[0].isdigit() != ordered:
            break
        item_start = i
        rest = m.group("rest")
        tm = _TASK.match(rest) if task else None
        if task and not tm:
            break
        text_lines = [tm.group("rest") if tm else rest]
        i += 1
        child: list[str] = []
        while i < n:
            nxt = lines[i]
            if not nxt.strip():
                # a blank line ends the item unless the next line is indented under it
                if i + 1 < n and lines[i + 1].strip() and _indent(re.match(r"^[ \t]*", lines[i + 1]).group(0)) > base:
                    child.append("")
                    i += 1
                    continue
                break
            ind = _indent(re.match(r"^[ \t]*", nxt).group(0))
            if ind > base:
                if not child and not (_LIST.match(nxt) or _HEAD.match(nxt.strip()) or _FENCE.match(nxt)
                                      or nxt.lstrip().startswith(">") or _HR.match(nxt)):
                    text_lines.append(nxt.strip())   # the item's own paragraph, continued
                else:
                    child.append(nxt)
                i += 1
            elif not _LIST.match(nxt) and not child and not _HEAD.match(nxt):
                text_lines.append(nxt.strip())   # a lazy continuation line
                i += 1
            else:
                break
        content = [_para(inline_markdown("\n".join(text_lines)))]
        if child:
            content.extend(_md_blocks(_dedent(child)))
        if task:
            items.append({"type": "taskItem", "attrs": {"checked": tm.group("x").lower() == "x"}, "content": content})
        else:
            items.append({"type": "listItem", "content": content})
        if item_spans is not None:
            item_spans.append((item_start, i))
        while i < n and not lines[i].strip() and i + 1 < n and (m2 := _LIST.match(lines[i + 1])) \
                and _indent(m2.group("ind")) == base:
            i += 1   # a loose list: the blank line between items
    if task:
        return {"type": "taskList", "content": items}, i
    if ordered:
        start = int(re.match(r"\d+", first.group("mark")).group(0))
        return {"type": "orderedList", "attrs": {"start": start}, "content": items}, i
    return {"type": "bulletList", "content": items}, i


def _dedent(lines: list[str]) -> list[str]:
    widths = [_indent(re.match(r"^[ \t]*", ln).group(0)) for ln in lines if ln.strip()]
    cut = min(widths) if widths else 0
    out = []
    for ln in lines:
        s = ln.replace("\t", "    ")
        out.append(s[cut:] if len(s) - len(s.lstrip()) >= cut else s.lstrip())
    return out


# ---------------------------------------------------------------- Markdown out

def _md_inline(nodes: Iterable[Mapping[str, Any]]) -> str:
    out = []
    for n in nodes:
        if n.get("type") == "hardBreak":
            out.append("  \n")
            continue
        t = str(n.get("text") or "")
        kinds = {m.get("type"): m for m in n.get("marks") or []}
        if "deletion" in kinds:
            continue   # a pending deletion is not in the text as it reads
        if "code" in kinds:
            t = f"`{t}`"
        else:
            t = re.sub(r"([\\`*_\[\]])", r"\\\1", t)
            # a literal ~~ or == would read back as strikethrough or highlight
            t = t.replace("~~", "\\~\\~").replace("==", "\\=\\=")
        if "bold" in kinds:
            t = f"**{t}**"
        if "italic" in kinds:
            t = f"*{t}*"
        if "strike" in kinds:
            t = f"~~{t}~~"
        if "highlight" in kinds:
            t = f"=={t}=="
        if "link" in kinds:
            t = f"[{t}]({(kinds['link'].get('attrs') or {}).get('href', '')})"
        out.append(t)
    return "".join(out)


# a paragraph's first characters that Markdown reads as a block of another kind
_BLOCK_START = re.compile(r"^(#{1,6}[ \t]|>|[-+*][ \t]|\d{1,9}[.)][ \t]|[-*_]([ \t]*[-*_]){2,}[ \t]*$|=+[ \t]*$|`{3,}|~{3,})")


def to_markdown(doc: Mapping[str, Any]) -> str:
    """The document as Markdown (pending deletions left out, insertions in)."""
    return "\n\n".join(b for b in (_md_block(c, "") for c in doc.get("content") or []) if b is not None).strip() + "\n"


def _md_block(node: Mapping[str, Any], ind: str) -> Optional[str]:
    kind = node.get("type")
    content = node.get("content") or []
    if kind == "paragraph":
        text = _md_inline(content)
        if _BLOCK_START.match(text):
            # an ordered list's mark is escaped at its dot (a digit is no escape)
            text = re.sub(r"^(\d+)([.)])", r"\1\\\2", text) if text[:1].isdigit() else "\\" + text
        return ind + text
    if kind == "heading":
        return "#" * int((node.get("attrs") or {}).get("level") or 1) + " " + _md_inline(content)
    if kind == "codeBlock":
        lang = (node.get("attrs") or {}).get("language") or ""
        return f"```{lang}\n{plain_text(node)}\n```"
    if kind == "horizontalRule":
        return "---"
    if kind == "blockquote":
        inner = "\n\n".join(b for b in (_md_block(c, "") for c in content) if b is not None)
        return "\n".join("> " + ln for ln in inner.split("\n"))
    if kind == "image":
        a = node.get("attrs") or {}
        return f"![{a.get('alt') or ''}](embedded image)"
    if kind in ("bulletList", "orderedList", "taskList"):
        start = int((node.get("attrs") or {}).get("start") or 1)
        lines = []
        for k, item in enumerate(content):
            if kind == "orderedList":
                mark = f"{start + k}. "
            elif kind == "taskList":
                mark = "- [x] " if (item.get("attrs") or {}).get("checked") else "- [ ] "
            else:
                mark = "- "
            kids = [(c.get("type"), b) for c in item.get("content") or [] if (b := _md_block(c, "")) is not None]
            # a later paragraph of the item is its own paragraph: a blank line before it
            body = "".join(("\n\n" if t == "paragraph" else "\n") + b if k else b
                           for k, (t, b) in enumerate(kids)).split("\n")
            pad = " " * len(mark)
            lines.append(ind + mark + body[0] + "".join("\n" + (ind + pad + ln if ln else "") for ln in body[1:]))
        return "\n".join(lines)
    if kind == "table":
        rows = [[_md_inline_cell(c) for c in r.get("content") or []] for r in content]
        if not rows:
            return None
        width = max(len(r) for r in rows)
        rows = [r + [""] * (width - len(r)) for r in rows]
        out = ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * width]
        out += ["| " + " | ".join(r) + " |" for r in rows[1:]]
        return "\n".join(out)
    return None


def _md_inline_cell(cell: Mapping[str, Any]) -> str:
    return " ".join(_md_inline(p.get("content") or []) for p in cell.get("content") or []).replace("|", "\\|")


# ---------------------------------------------------------------- HTML out

PRINT_CSS = """
@page { size: A4; margin: 22mm 20mm; }
body { font-family: "Helvetica Neue", Arial, sans-serif; font-size: 11pt; line-height: 1.5; color: #111; }
h1 { font-size: 20pt; margin: 0 0 10pt; } h2 { font-size: 15pt; margin: 16pt 0 6pt; }
h3 { font-size: 12.5pt; margin: 12pt 0 4pt; } h4, h5, h6 { font-size: 11pt; margin: 10pt 0 4pt; }
p { margin: 0 0 7pt; } ul, ol { margin: 0 0 7pt; padding-left: 18pt; }
ul.tasks { list-style: none; padding-left: 4pt; } ul.tasks li::before { content: "\\2610  "; }
ul.tasks li.done::before { content: "\\2611  "; }
table { border-collapse: collapse; width: 100%; margin: 6pt 0 10pt; table-layout: auto; }
th, td { border: 0.5pt solid #999; padding: 3pt 5pt; vertical-align: top; text-align: left; word-break: break-word; }
th { font-weight: 600; } blockquote { margin: 0 0 7pt; padding-left: 10pt; border-left: 2pt solid #bbb; color: #333; }
pre { font-family: Menlo, Consolas, monospace; font-size: 9pt; white-space: pre-wrap; word-break: break-word; }
code { font-family: Menlo, Consolas, monospace; font-size: 9.5pt; }
img { max-width: 100%; } hr { border: 0; border-top: 0.5pt solid #999; margin: 10pt 0; }
ins { color: #146c2e; text-decoration: underline; } del { color: #a31515; }
mark { background: #fff3a3; } a { color: #1a4fa0; }
"""


def to_html(doc: Mapping[str, Any], title: str = "") -> str:
    """A whole printable page: the document as plain HTML under ``PRINT_CSS`` (pending
    insertions underlined, deletions struck through, as Word prints a marked-up copy)."""
    body = "".join(_html_block(c) for c in doc.get("content") or [])
    return ("<!doctype html><html><head><meta charset=\"utf-8\">"
            f"<title>{html.escape(title or title_of(doc) or 'Document')}</title>"
            f"<style>{PRINT_CSS}</style></head><body>{body}</body></html>")


def _html_inline(nodes: Iterable[Mapping[str, Any]]) -> str:
    out = []
    for n in nodes:
        if n.get("type") == "hardBreak":
            out.append("<br>")
            continue
        t = html.escape(str(n.get("text") or ""))
        for mk in n.get("marks") or []:
            kind, attrs = mk.get("type"), mk.get("attrs") or {}
            if kind == "link":
                t = f'<a href="{html.escape(str(attrs.get("href") or ""))}">{t}</a>'
            elif kind in ("comment", "modification"):
                continue
            else:
                tag = {"bold": "strong", "italic": "em", "underline": "u", "strike": "s",
                       "code": "code", "highlight": "mark", "insertion": "ins",
                       "deletion": "del"}[kind]
                t = f"<{tag}>{t}</{tag}>"
        out.append(t)
    return "".join(out)


def _html_block(node: Mapping[str, Any]) -> str:
    kind = node.get("type")
    attrs = node.get("attrs") or {}
    content = node.get("content") or []
    inner = lambda: "".join(_html_block(c) for c in content)  # noqa: E731
    if kind == "paragraph":
        return f"<p>{_html_inline(content) or '&nbsp;'}</p>"
    if kind == "heading":
        lv = int(attrs.get("level") or 1)
        return f"<h{lv}>{_html_inline(content)}</h{lv}>"
    if kind == "bulletList":
        return f"<ul>{inner()}</ul>"
    if kind == "orderedList":
        return f'<ol start="{int(attrs.get("start") or 1)}">{inner()}</ol>'
    if kind == "taskList":
        return f'<ul class="tasks">{inner()}</ul>'
    if kind == "listItem":
        return f"<li>{inner()}</li>"
    if kind == "taskItem":
        return f'<li class="{"done" if attrs.get("checked") else ""}">{inner()}</li>'
    if kind == "blockquote":
        return f"<blockquote>{inner()}</blockquote>"
    if kind == "codeBlock":
        return f"<pre><code>{html.escape(plain_text(node))}</code></pre>"
    if kind == "horizontalRule":
        return "<hr>"
    if kind == "image":
        return f'<p><img src="{html.escape(str(attrs.get("src") or ""))}" alt="{html.escape(str(attrs.get("alt") or ""))}"></p>'
    if kind == "table":
        return f"<table>{inner()}</table>"
    if kind == "tableRow":
        return f"<tr>{inner()}</tr>"
    if kind in ("tableCell", "tableHeader"):
        tag = "th" if kind == "tableHeader" else "td"
        span = "".join(f' {k}="{int(attrs[k])}"' for k in ("colspan", "rowspan") if (attrs.get(k) or 1) != 1)
        return f"<{tag}{span}>{inner()}</{tag}>"
    return ""


# ---------------------------------------------------------------- Word in

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
W14 = "http://schemas.microsoft.com/office/word/2010/wordml"
PR = "http://schemas.openxmlformats.org/package/2006/relationships"
WPS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
C = "http://schemas.openxmlformats.org/drawingml/2006/chart"
MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"


def w(tag: str) -> str:
    return f"{{{W}}}{tag}"


# Uncompressed bytes a Word file may expand to here: a memory guard against a hostile file
# (a zip bomb), not a limit on what is read; a file over it is refused and said, never cut.
ZIP_GUARD_BYTES = 1 << 30
MEDIA_TYPES = {"png": "png", "jpeg": "jpeg", "jpg": "jpeg", "gif": "gif", "bmp": "bmp", "webp": "webp"}


def _zip_part(zf: zipfile.ZipFile, name: str, budget: list[int]) -> Optional[bytes]:
    try:
        info = zf.getinfo(name)
    except KeyError:
        return None
    if info.file_size > budget[0]:
        raise DocRefused("file_too_large", "the Word file expands past the memory guard")
    chunks, total = [], 0
    with zf.open(info) as fh:
        while chunk := fh.read(1 << 16):
            total += len(chunk)
            if total > budget[0]:
                raise DocRefused("file_too_large", "the Word file expands past the memory guard")
            chunks.append(chunk)
    budget[0] -= total
    return b"".join(chunks)


def _xml(data: Optional[bytes]) -> Optional[ET.Element]:
    if data is None:
        return None
    if b"<!DOCTYPE" in data[:4096] or b"<!ENTITY" in data:
        raise DocRefused("unsafe_xml", "the Word file declares its own XML entities")
    try:
        return ET.fromstring(data)
    except ET.ParseError as exc:
        raise DocRefused("not_a_word_file", f"unreadable XML ({exc})") from exc


def _rels(zf: zipfile.ZipFile, part: str, budget: list[int]) -> dict[str, tuple[str, str, str]]:
    folder, _, name = part.rpartition("/")
    root = _xml(_zip_part(zf, f"{folder}/_rels/{name}.rels", budget))
    out: dict[str, tuple[str, str, str]] = {}
    if root is None:
        return out
    for rel in root.findall(f"{{{PR}}}Relationship"):
        target = rel.get("Target") or ""
        mode = rel.get("TargetMode") or ""
        if mode != "External" and not target.startswith("/"):
            target = f"{folder}/{target}" if folder else target
        out[rel.get("Id") or ""] = (rel.get("Type", "").rsplit("/", 1)[-1], target.lstrip("/"), mode)
    return out


# the page ``to_docx`` writes (US Letter, 1 in margins): a file on any other page says so
DEFAULT_PAGE = (("12240", "15840", None), ("1440", "1440", "1440", "1440"))


def _page_of(sect: ET.Element) -> tuple:
    sz, mar = sect.find(w("pgSz")), sect.find(w("pgMar"))
    return ((sz.get(w("w")), sz.get(w("h")), sz.get(w("orient"))) if sz is not None else None,
            tuple(mar.get(w(k)) for k in ("top", "right", "bottom", "left")) if mar is not None else None)


class _Notes:
    """What the Word file holds that the document does not carry, counted by kind."""

    WORDS = {
        "header": "page headers", "footer": "page footers", "footnote": "footnotes",
        "endnote": "endnotes", "chart": "charts", "textbox": "text boxes", "shape": "shapes",
        "smartart": "SmartArt diagrams", "equation": "equations", "object": "embedded objects",
        "image_unread": "pictures in a format the editor cannot show",
        "linked_image": "linked (not embedded) pictures", "field": "fields (kept as their shown text)",
        "section": "section and page layout", "font": "fonts, colours and sizes",
        "alt_content": "alternative content blocks (kept as their fallback)",
        "symbol_unread": "symbols in a font the editor cannot read",
        "comment_unanchored": "comments not attached to any text",
    }

    def __init__(self) -> None:
        self.counts: dict[str, int] = {}

    def add(self, kind: str, n: int = 1) -> None:
        if n > 0:
            self.counts[kind] = self.counts.get(kind, 0) + n

    def said(self) -> list[dict[str, Any]]:
        return [{"kind": k, "count": v, "what": self.WORDS.get(k, k)} for k, v in sorted(self.counts.items())]


def _style_map(root: Optional[ET.Element]) -> dict[str, dict[str, Any]]:
    """styleId -> {name, level (outline level 1-6 or None), based}: what the file's own
    style definitions say (a heading is a style whose name is Word's heading/title style or
    whose definition carries an outline level)."""
    out: dict[str, dict[str, Any]] = {}
    if root is None:
        return out
    for st in root.findall(w("style")):
        sid = st.get(w("styleId")) or ""
        name_el = st.find(w("name"))
        name = (name_el.get(w("val")) if name_el is not None else sid) or ""
        lvl_el = st.find(f"{w('pPr')}/{w('outlineLvl')}")
        based = st.find(w("basedOn"))
        level: Optional[int] = None
        low = name.lower()
        if m := re.fullmatch(r"heading ([1-9])", low):
            level = min(int(m.group(1)), 6)
        elif low == "title":
            level = 1
        elif lvl_el is not None and (lvl_el.get(w("val")) or "").isdigit() and int(lvl_el.get(w("val"))) < 9:
            level = min(int(lvl_el.get(w("val"))) + 1, 6)
        out[sid] = {"name": name, "level": level,
                    "based": based.get(w("val")) if based is not None else None,
                    "quote": low in ("quote", "intense quote")}
    # a style based on a heading style is a heading of that level
    for sid, s in out.items():
        seen = {sid}
        cur = s
        while cur["level"] is None and cur["based"] and cur["based"] in out and cur["based"] not in seen:
            seen.add(cur["based"])
            cur = out[cur["based"]]
        if s["level"] is None:
            s["level"] = cur["level"]
    return out


def _numbering(root: Optional[ET.Element]) -> dict[tuple[str, int], dict[str, Any]]:
    """(numId, level) -> {fmt, start}: what kind of list each numbering is."""
    out: dict[tuple[str, int], dict[str, Any]] = {}
    if root is None:
        return out
    abstract: dict[str, dict[int, dict[str, Any]]] = {}
    for ab in root.findall(w("abstractNum")):
        lv: dict[int, dict[str, Any]] = {}
        for lvl in ab.findall(w("lvl")):
            fmt = lvl.find(w("numFmt"))
            start = lvl.find(w("start"))
            lv[int(lvl.get(w("ilvl")) or 0)] = {
                "fmt": fmt.get(w("val")) if fmt is not None else "decimal",
                "start": int(start.get(w("val"))) if start is not None and (start.get(w("val")) or "").isdigit() else 1}
        abstract[ab.get(w("abstractNumId")) or ""] = lv
    for num in root.findall(w("num")):
        ref = num.find(w("abstractNumId"))
        lv = {k: dict(v) for k, v in abstract.get(ref.get(w("val")) if ref is not None else "", {}).items()}
        for ov in num.findall(w("lvlOverride")):
            so = ov.find(w("startOverride"))
            il = int(ov.get(w("ilvl")) or 0)
            if so is not None and (so.get(w("val")) or "").isdigit():
                lv.setdefault(il, {"fmt": "decimal", "start": 1})["start"] = int(so.get(w("val")))
        for il, v in lv.items():
            out[(num.get(w("numId")) or "", il)] = v
    return out


def _w14_on(el: Optional[ET.Element]) -> bool:
    """A Word 2010 check box's checked state (``w14:checked w14:val``)."""
    if el is None:
        return False
    return (el.get(f"{{{W14}}}val") or el.get(w("val")) or "1").lower() in ("1", "true", "on")


def _on(el: Optional[ET.Element]) -> bool:
    """A Word on/off property: present and not set to false."""
    if el is None:
        return False
    return (el.get(w("val")) or "true").lower() not in ("0", "false", "off", "none")


class _WordReader:
    def __init__(self, zf: zipfile.ZipFile, budget: list[int]) -> None:
        self.zf, self.budget = zf, budget
        self.notes = _Notes()
        self.rels = _rels(zf, "word/document.xml", budget)
        styles_root = _xml(_zip_part(zf, "word/styles.xml", budget))
        self.styles = _style_map(styles_root)
        self.char_styles = {sid: s["name"] for sid, s in self.styles.items()}
        self.numbering = _numbering(_xml(_zip_part(zf, "word/numbering.xml", budget)))
        self.comments: dict[str, dict[str, Any]] = {}
        self.open_comments: list[str] = []
        self.track_ids: dict[str, int] = {}
        self._fonts_seen = False
        self._in_box = False
        croot = _xml(_zip_part(zf, "word/comments.xml", budget))
        if croot is not None:
            for c in croot.findall(w("comment")):
                text = "\n".join(
                    "".join(t.text or "" for t in p.iter(w("t"))) for p in c.findall(w("p"))).strip()
                self.comments[c.get(w("id")) or ""] = {
                    "author": c.get(w("author")) or "", "date": c.get(w("date")) or "", "text": text}
        for kind, target, _mode in self.rels.values():
            if kind in ("header", "footer", "footnotes", "endnotes"):
                part = _xml(_zip_part(zf, target, budget))
                has_text = part is not None and any((t.text or "").strip() for t in part.iter(w("t")))
                if has_text:
                    self.notes.add({"footnotes": "footnote", "endnotes": "endnote"}.get(kind, kind),
                                   1 if kind in ("header", "footer") else max(
                                       0, len(part.findall(w(kind[:-1]))) - 2))

    # -- blocks
    def body(self, root: ET.Element) -> list[dict[str, Any]]:
        body = root.find(w("body"))
        if body is None:
            raise DocRefused("not_a_word_file", "the file has no document body")
        sect = body.find(w("sectPr"))
        if sect is not None and _page_of(sect) != DEFAULT_PAGE:
            self.notes.add("section")
        if len(body.findall(f".//{w('pPr')}/{w('sectPr')}")):
            self.notes.add("section")
        return self._block_list(list(body))

    def _block_list(self, els: list[ET.Element]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        lists: list[tuple[dict[str, Any], int, str]] = []   # (list node, level, numId) open
        for el in els:
            tag = el.tag
            if tag == w("sdt"):
                inner = el.find(w("sdtContent"))
                box = el.find(f"{w('sdtPr')}/{{{W14}}}checkbox")
                if box is not None and inner is not None:
                    checked = _w14_on(box.find(f"{{{W14}}}checked"))
                    paras = [self._paragraph(p) for p in inner.findall(w("p"))]
                    item = {"type": "taskItem", "attrs": {"checked": checked},
                            "content": [b for p in paras for b in p if b["type"] == "paragraph"] or [_para([])]}
                    if lists and lists[-1][0]["type"] == "taskList":
                        lists[-1][0]["content"].append(item)
                    else:
                        lists = []
                        node = {"type": "taskList", "content": [item]}
                        out.append(node)
                        lists.append((node, 0, "task"))
                    continue
                if inner is not None:
                    lists = []
                    out.extend(self._block_list(list(inner)))
                continue
            if tag == w("tbl"):
                lists = []
                out.append(self._table(el))
                continue
            if tag == w("p"):
                box = next((sd for sd in el.findall(w("sdt"))
                            if sd.find(f"{w('sdtPr')}/{{{W14}}}checkbox") is not None), None)
                if box is not None:
                    chk = box.find(f"{w('sdtPr')}/{{{W14}}}checkbox/{{{W14}}}checked")
                    rest = [c for c in el if c is not box]
                    self._in_box = True
                    inl = _merge(self._runs([c for c in rest if c.tag != w("pPr")], [], []))
                    self._in_box = False
                    if inl and inl[0].get("type") == "text":
                        first = inl[0]["text"].lstrip(" ")
                        inl = ([{**inl[0], "text": first}] if first else []) + inl[1:]
                    item = {"type": "taskItem", "attrs": {"checked": _w14_on(chk)},
                            "content": [_para(inl)]}
                    if lists and lists[-1][0]["type"] == "taskList":
                        lists[-1][0]["content"].append(item)
                    else:
                        node = {"type": "taskList", "content": [item]}
                        out.append(node)
                        lists = [(node, 0, "task")]
                    continue
                numpr = el.find(f"{w('pPr')}/{w('numPr')}")
                blocks = self._paragraph(el)
                num_id = numpr.find(w("numId")).get(w("val")) if numpr is not None and numpr.find(w("numId")) is not None else None
                if num_id and num_id != "0":
                    il_el = numpr.find(w("ilvl"))
                    level = int(il_el.get(w("val"))) if il_el is not None and (il_el.get(w("val")) or "").isdigit() else 0
                    self._list_item(out, lists, blocks, num_id, level)
                    continue
                lists = []
                for b in blocks:
                    if b["type"] == "blockquote" and out and out[-1]["type"] == "blockquote":
                        out[-1]["content"].extend(b["content"])
                    else:
                        out.append(b)
                continue
            if tag in (w("customXml"), w("smartTag")):
                out.extend(self._block_list(list(el)))
                continue
            if tag in (w("ins"),):
                out.extend(self._block_list(list(el)))
        return out

    def _list_item(self, out: list[dict[str, Any]], lists: list[tuple[dict[str, Any], int, str]],
                   blocks: list[dict[str, Any]], num_id: str, level: int) -> None:
        info = self.numbering.get((num_id, level)) or {"fmt": "decimal", "start": 1}
        ordered = info["fmt"] not in ("bullet", "none")
        kind = "orderedList" if ordered else "bulletList"
        while lists and (lists[-1][1] > level or lists[-1][0]["type"] == "taskList"):
            lists.pop()
        if lists and lists[-1][1] == level and (lists[-1][0]["type"] != kind or lists[-1][2] != num_id and ordered):
            lists.pop()
        item = {"type": "listItem", "content": blocks or [_para([])]}
        if lists and lists[-1][1] == level:
            lists[-1][0]["content"].append(item)
            return
        node: dict[str, Any] = {"type": kind, "content": [item]}
        if ordered and info.get("start", 1) != 1:
            node["attrs"] = {"start": info["start"]}
        if lists and lists[-1][1] < level:
            lists[-1][0]["content"][-1]["content"].append(node)
        else:
            lists.clear()
            out.append(node)
        lists.append((node, level, num_id))

    def _table(self, tbl: ET.Element) -> dict[str, Any]:
        rows = []
        for tr in tbl.findall(w("tr")):
            header = _on(tr.find(f"{w('trPr')}/{w('tblHeader')}"))
            cells = []
            for tc in tr.findall(w("tc")):
                pr = tc.find(w("tcPr"))
                vm = pr.find(w("vMerge")) if pr is not None else None
                if vm is not None and (vm.get(w("val")) or "continue") == "continue":
                    continue   # the rest of a vertically merged cell (its text is in the first)
                span = pr.find(w("gridSpan")) if pr is not None else None
                attrs: dict[str, Any] = {}
                if span is not None and (span.get(w("val")) or "").isdigit() and int(span.get(w("val"))) > 1:
                    attrs["colspan"] = int(span.get(w("val")))
                blocks = [b for b in self._block_list(list(tc)) if b["type"] != "table"]
                nested = [b for b in self._block_list(list(tc)) if b["type"] == "table"]
                for t in nested:   # a table inside a cell: its text stays, as paragraphs
                    blocks.extend(_para([_text(ln)]) for ln in plain_text(t).splitlines() if ln.strip())
                cell = {"type": "tableHeader" if header else "tableCell", "content": blocks or [_para([])]}
                if attrs:
                    cell["attrs"] = attrs
                cells.append(cell)
            if cells:
                rows.append({"type": "tableRow", "content": cells})
        return {"type": "table", "content": rows or [{"type": "tableRow", "content": [{"type": "tableCell", "content": [_para([])]}]}]}

    def _paragraph(self, p: ET.Element) -> list[dict[str, Any]]:
        """One Word paragraph: a paragraph or heading, plus any picture in it as a block
        after it (the editor's pictures stand on their own line)."""
        ppr = p.find(w("pPr"))
        style = ppr.find(w("pStyle")).get(w("val")) if ppr is not None and ppr.find(w("pStyle")) is not None else ""
        st = self.styles.get(style or "", {})
        level = st.get("level")
        lvl_el = ppr.find(w("outlineLvl")) if ppr is not None else None
        if level is None and lvl_el is not None and (lvl_el.get(w("val")) or "").isdigit() and int(lvl_el.get(w("val"))) < 9:
            level = min(int(lvl_el.get(w("val"))) + 1, 6)
        images: list[dict[str, Any]] = []
        inl = self._runs(list(p), [], images)
        if ppr is not None and ppr.find(f"{w('rPr')}/{w('del')}") is not None and not inl:
            pass
        if level:
            block: dict[str, Any] = {"type": "heading", "attrs": {"level": level}}
        elif st.get("quote"):
            block = {"type": "blockquote", "content": [_para(_merge(inl))]}
            return [block, *images]
        else:
            block = {"type": "paragraph"}
        inl = _merge(inl)
        if inl:
            block["content"] = inl
        if images and not inl:
            return images
        if not inl and not images and ppr is not None and ppr.find(f"{w('pBdr')}/{w('bottom')}") is not None:
            return [{"type": "horizontalRule"}]
        return [block, *images]

    def _runs(self, els: list[ET.Element], marks: list[dict[str, Any]],
              images: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for el in els:
            tag = el.tag
            if tag == w("r"):
                out.extend(self._run(el, marks, images))
            elif tag == w("hyperlink"):
                rid = el.get(f"{{{R}}}id")
                href = None
                if rid and rid in self.rels:
                    href = self.rels[rid][1]
                elif el.get(w("anchor")):
                    href = "#" + el.get(w("anchor"))
                sub = [*marks, {"type": "link", "attrs": {"href": href}}] if href and SAFE_HREF.match(href) else marks
                out.extend(self._runs(list(el), sub, images))
            elif tag in (w("ins"), w("moveTo")):
                out.extend(self._runs(list(el), [*marks, {"type": "insertion", "attrs": {"id": self._track(el)}}], images))
            elif tag in (w("del"), w("moveFrom")):
                out.extend(self._runs(list(el), [*marks, {"type": "deletion", "attrs": {"id": self._track(el)}}], images))
            elif tag == w("commentRangeStart"):
                cid = el.get(w("id")) or ""
                if cid in self.comments:
                    self.open_comments.append(cid)
            elif tag == w("commentRangeEnd"):
                cid = el.get(w("id")) or ""
                if cid in self.open_comments:
                    self.open_comments.remove(cid)
            elif tag in (w("smartTag"), w("customXml"), w("fldSimple"), w("bdo"), w("dir")):
                if tag == w("fldSimple"):
                    self.notes.add("field")
                out.extend(self._runs(list(el), marks, images))
            elif tag == w("sdt"):
                inner = el.find(w("sdtContent"))
                if inner is not None:
                    out.extend(self._runs(list(inner), marks, images))
            elif tag == f"{{{MC}}}AlternateContent":
                self.notes.add("alt_content")
                fb = el.find(f"{{{MC}}}Fallback")
                if fb is not None:
                    out.extend(self._runs(list(fb), marks, images))
            elif tag.endswith("}oMath") or tag.endswith("}oMathPara"):
                self.notes.add("equation")
        return out

    def _track(self, el: ET.Element) -> int:
        key = el.get(w("id")) or str(len(self.track_ids))
        if key not in self.track_ids:
            self.track_ids[key] = len(self.track_ids) + 1
        return self.track_ids[key]

    def _run(self, r: ET.Element, marks: list[dict[str, Any]], images: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rpr = r.find(w("rPr"))
        mk = list(marks)
        if rpr is not None:
            if _on(rpr.find(w("b"))):
                mk.append({"type": "bold"})
            if _on(rpr.find(w("i"))):
                mk.append({"type": "italic"})
            u = rpr.find(w("u"))
            if u is not None and (u.get(w("val")) or "single") != "none":
                mk.append({"type": "underline"})
            if _on(rpr.find(w("strike"))) or _on(rpr.find(w("dstrike"))):
                mk.append({"type": "strike"})
            hl = rpr.find(w("highlight"))
            if hl is not None and (hl.get(w("val")) or "none") != "none":
                mk.append({"type": "highlight"})
            rstyle = rpr.find(w("rStyle"))
            if rstyle is not None and self.char_styles.get(rstyle.get(w("val")) or "", "").lower() == "inline code":
                mk.append({"type": "code"})
            if any(rpr.find(w(t)) is not None for t in ("rFonts", "color", "sz")) and not self._fonts_seen \
                    and not self._in_box:
                self._fonts_seen = True
                self.notes.add("font")
        if self.open_comments:
            mk.append({"type": "comment", "attrs": {"id": "w" + self.open_comments[-1]}})
        out: list[dict[str, Any]] = []
        for el in r:
            tag = el.tag
            if tag in (w("t"), w("delText"), w("instrText")):
                if tag == w("instrText"):
                    self.notes.add("field")
                    continue
                if el.text:
                    out.append(_text(el.text, mk))
            elif tag == w("tab"):
                out.append(_text("\t", mk))
            elif tag in (w("br"), w("cr")):
                if (el.get(w("type")) or "") == "page":
                    self.notes.add("section")
                out.append({"type": "hardBreak"})
            elif tag == w("noBreakHyphen"):
                out.append(_text("‑", mk))
            elif tag == w("sym"):
                ch = el.get(w("char")) or ""
                try:
                    out.append(_text(chr(int(ch, 16)), mk))
                except ValueError:
                    self.notes.add("symbol_unread")
            elif tag == w("drawing"):
                self._drawing(el, images)
            elif tag in (w("pict"), w("object")):
                self.notes.add("object" if tag == w("object") else "shape")
            elif tag == f"{{{MC}}}AlternateContent":
                self.notes.add("alt_content")
                fb = el.find(f"{{{MC}}}Choice")
                drawing = fb.find(w("drawing")) if fb is not None else None
                if drawing is not None:
                    self._drawing(drawing, images)
            elif tag in (w("footnoteReference"), w("endnoteReference")):
                pass   # counted from the notes part itself
        return out

    def _drawing(self, el: ET.Element, images: list[dict[str, Any]]) -> None:
        if el.find(f".//{{{C}}}chart") is not None:
            self.notes.add("chart")
            return
        if el.find(f".//{{{WPS}}}txbx") is not None:
            self.notes.add("textbox")
            return
        if el.find(".//{http://schemas.openxmlformats.org/drawingml/2006/diagram}relIds") is not None:
            self.notes.add("smartart")
            return
        blip = el.find(f".//{{{A}}}blip")
        if blip is None:
            self.notes.add("shape")
            return
        rid = blip.get(f"{{{R}}}embed")
        if not rid:
            self.notes.add("linked_image")
            return
        rel = self.rels.get(rid)
        if rel is None or rel[2] == "External":
            self.notes.add("linked_image")
            return
        ext = rel[1].rsplit(".", 1)[-1].lower()
        data = _zip_part(self.zf, rel[1], self.budget)
        if data is None or ext not in MEDIA_TYPES:
            self.notes.add("image_unread")
            return
        alt = ""
        doc_pr = el.find(".//{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}docPr")
        if doc_pr is not None:
            alt = doc_pr.get("descr") or doc_pr.get("title") or ""
        attrs: dict[str, Any] = {"src": f"data:image/{MEDIA_TYPES[ext]};base64," + base64.b64encode(data).decode("ascii"),
                                 "alt": alt}
        extent = el.find(".//{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}extent")
        if extent is not None and (extent.get("cx") or "").isdigit():
            attrs["width"] = round(int(extent.get("cx")) / 9525)
            attrs["height"] = round(int(extent.get("cy") or 0) / 9525) or None
        images.append({"type": "image", "attrs": attrs})


def _same_marks(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    return a.get("type") == b.get("type") == "text" and (a.get("marks") or []) == (b.get("marks") or [])


def _merge(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Neighbouring text with the same marks as one text node; marks de-duplicated."""
    out: list[dict[str, Any]] = []
    for n in nodes:
        if n.get("marks"):
            seen, uniq = set(), []
            for m in n["marks"]:
                key = (m["type"], tuple(sorted((m.get("attrs") or {}).items())))
                if m["type"] in [u["type"] for u in uniq] and m["type"] not in ("comment",):
                    continue
                if key not in seen:
                    seen.add(key)
                    uniq.append(m)
            n = {**n, "marks": uniq}
        if out and _same_marks(out[-1], n):
            out[-1] = {**out[-1], "text": out[-1]["text"] + n["text"]}
        else:
            out.append(n)
    return out


def from_docx(data: bytes) -> dict[str, Any]:
    """{"content": document, "comments": [{id, author, date, text}], "notes": [{kind,
    count, what}]}: a Word file as a document. ``notes`` names what the file holds that the
    editor does not carry, so saving it back is never a silent loss."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise DocRefused("not_a_word_file", "the file is not a Word document") from exc
    budget = [ZIP_GUARD_BYTES]
    with zf:
        root = _xml(_zip_part(zf, "word/document.xml", budget))
        if root is None:
            raise DocRefused("not_a_word_file", "the file has no word/document.xml")
        rd = _WordReader(zf, budget)
        blocks = rd.body(root)
    if len(blocks) >= 2 and blocks[-1] == {"type": "paragraph"} and blocks[-2]["type"] == "table":
        blocks.pop()   # the empty paragraph Word requires after a table at the end of a body
    used = {m["attrs"]["id"] for m in _all_marks(blocks) if m.get("type") == "comment"}
    comments = [{"id": "w" + cid, **c} for cid, c in rd.comments.items() if "w" + cid in used]
    unanchored = len(rd.comments) - len(comments)
    rd.notes.add("comment_unanchored", unanchored)
    doc = validate({"type": "doc", "content": blocks or [_para([])]})
    return {"content": doc, "comments": comments, "notes": rd.notes.said()}


def _all_marks(nodes: Iterable[Mapping[str, Any]]) -> Iterable[Mapping[str, Any]]:
    stack = list(nodes)
    while stack:
        n = stack.pop()
        yield from n.get("marks") or []
        stack.extend(n.get("content") or [])


# ---------------------------------------------------------------- Word out

NS_DECL = (f'xmlns:w="{W}" xmlns:r="{R}" xmlns:w14="{W14}" '
           'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
           f'xmlns:a="{A}" xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture" '
           f'xmlns:mc="{MC}" mc:Ignorable="w14"')

_STYLES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="%s"><w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:asciiTheme="minorHAnsi" w:hAnsiTheme="minorHAnsi" w:eastAsiaTheme="minorEastAsia" w:cstheme="minorBidi"/><w:sz w:val="22"/><w:szCs w:val="22"/><w:lang w:val="en-US"/></w:rPr></w:rPrDefault><w:pPrDefault><w:pPr><w:spacing w:after="160" w:line="259" w:lineRule="auto"/></w:pPr></w:pPrDefault></w:docDefaults>
<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:qFormat/></w:style>
%s
<w:style w:type="paragraph" w:styleId="Quote"><w:name w:val="Quote"/><w:basedOn w:val="Normal"/><w:qFormat/><w:pPr><w:ind w:left="720"/></w:pPr><w:rPr><w:i/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="Code"><w:name w:val="Code"/><w:basedOn w:val="Normal"/><w:pPr><w:spacing w:after="0" w:line="240" w:lineRule="auto"/></w:pPr><w:rPr><w:rFonts w:ascii="Consolas" w:hAnsi="Consolas"/><w:sz w:val="19"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="ListParagraph"><w:name w:val="List Paragraph"/><w:basedOn w:val="Normal"/><w:qFormat/><w:pPr><w:ind w:left="720"/><w:contextualSpacing/></w:pPr></w:style>
<w:style w:type="character" w:styleId="InlineCode"><w:name w:val="Inline Code"/><w:rPr><w:rFonts w:ascii="Consolas" w:hAnsi="Consolas"/></w:rPr></w:style>
<w:style w:type="character" w:styleId="Hyperlink"><w:name w:val="Hyperlink"/><w:rPr><w:color w:val="0563C1" w:themeColor="hyperlink"/><w:u w:val="single"/></w:rPr></w:style>
<w:style w:type="table" w:styleId="TableGrid"><w:name w:val="Table Grid"/><w:tblPr><w:tblBorders><w:top w:val="single" w:sz="4" w:space="0" w:color="auto"/><w:left w:val="single" w:sz="4" w:space="0" w:color="auto"/><w:bottom w:val="single" w:sz="4" w:space="0" w:color="auto"/><w:right w:val="single" w:sz="4" w:space="0" w:color="auto"/><w:insideH w:val="single" w:sz="4" w:space="0" w:color="auto"/><w:insideV w:val="single" w:sz="4" w:space="0" w:color="auto"/></w:tblBorders><w:tblCellMar><w:left w:w="108" w:type="dxa"/><w:right w:w="108" w:type="dxa"/></w:tblCellMar></w:tblPr><w:tblStylePr w:type="firstRow"><w:rPr><w:b/></w:rPr></w:tblStylePr></w:style>
</w:styles>"""
_HEADING_STYLE = ('<w:style w:type="paragraph" w:styleId="Heading{n}"><w:name w:val="heading {n}"/>'
                  '<w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:qFormat/><w:pPr><w:keepNext/>'
                  '<w:spacing w:before="{before}" w:after="80"/><w:outlineLvl w:val="{lvl}"/></w:pPr>'
                  '<w:rPr><w:b/><w:sz w:val="{sz}"/><w:szCs w:val="{sz}"/></w:rPr></w:style>')
_HEADING_SIZES = {1: 36, 2: 30, 3: 26, 4: 24, 5: 22, 6: 22}


class _WordWriter:
    def __init__(self, comments: Sequence[Mapping[str, Any]], author: str, when: str) -> None:
        self.rels: list[tuple[str, str, str, str]] = []   # (id, type, target, mode)
        self.media: list[tuple[str, bytes]] = []
        self.nums: list[tuple[int, str, int]] = []   # (numId, "bullet"|"decimal", start)
        self.comments = {str(c.get("id")): c for c in comments}
        self.comment_ids: dict[str, int] = {}
        self.author, self.when = author or "Author", when
        self.change_id = 100
        self.pic_id = 0

    def rel(self, kind: str, target: str, external: bool = False) -> str:
        rid = f"rId{len(self.rels) + 10}"
        self.rels.append((rid, kind, target, "External" if external else ""))
        return rid

    def num(self, kind: str, start: int) -> int:
        nid = len(self.nums) + 1
        self.nums.append((nid, kind, start))
        return nid

    def blocks(self, nodes: Iterable[Mapping[str, Any]], *, list_ctx: Optional[tuple[int, int]] = None) -> str:
        return "".join(self.block(n, list_ctx=list_ctx) for n in nodes)

    def block(self, node: Mapping[str, Any], *, list_ctx: Optional[tuple[int, int]] = None,
              ppr_extra: str = "") -> str:
        kind = node.get("type")
        attrs = node.get("attrs") or {}
        content = node.get("content") or []
        block_marks = node.get("marks") or []
        if kind == "paragraph":
            return self.para(content, self._ppr(list_ctx, ppr_extra, block_marks))
        if kind == "heading":
            lv = int(attrs.get("level") or 1)
            return self.para(content, self._ppr(list_ctx, f'<w:pStyle w:val="Heading{lv}"/>' + ppr_extra, block_marks))
        if kind in ("bulletList", "orderedList"):
            level = (list_ctx[1] + 1) if list_ctx else 0
            nid = list_ctx[0] if list_ctx and kind == "bulletList" and self._kind_of(list_ctx[0]) == "bullet" else None
            if nid is None or kind == "orderedList":
                nid = self.num("decimal" if kind == "orderedList" else "bullet", int(attrs.get("start") or 1))
            out = []
            for item in content:
                first = True
                for child in item.get("content") or []:
                    if child.get("type") in ("bulletList", "orderedList", "taskList"):
                        out.append(self.block(child, list_ctx=(nid, level)))
                    elif first:
                        out.append(self.block(child, list_ctx=(nid, level)))
                        first = False
                    else:
                        out.append(self.block(child, ppr_extra=f'<w:ind w:left="{720 * (level + 1)}"/>'))
            return "".join(out)
        if kind == "taskList":
            level = (list_ctx[1] + 1) if list_ctx else 0
            out = []
            for item in content:
                checked = bool((item.get("attrs") or {}).get("checked"))
                kids = item.get("content") or [_para([])]
                first, rest = kids[0], kids[1:]
                box = ('<w:sdt><w:sdtPr><w14:checkbox><w14:checked w14:val="%d"/>'
                       '<w14:checkedState w14:val="2612" w14:font="MS Gothic"/>'
                       '<w14:uncheckedState w14:val="2610" w14:font="MS Gothic"/></w14:checkbox></w:sdtPr>'
                       '<w:sdtContent><w:r><w:rPr><w:rFonts w:ascii="MS Gothic" w:eastAsia="MS Gothic" w:hAnsi="MS Gothic"/></w:rPr>'
                       '<w:t>%s</w:t></w:r></w:sdtContent></w:sdt><w:r><w:t xml:space="preserve"> </w:t></w:r>'
                       % (1 if checked else 0, "☒" if checked else "☐"))
                ind = f'<w:ind w:left="{360 + 360 * level}"/>'
                out.append(self.para(first.get("content") or [], f"<w:pPr>{ind}</w:pPr>", lead=box))
                for child in rest:
                    out.append(self.block(child, list_ctx=None if child.get("type") not in ("bulletList", "orderedList", "taskList") else (0, level),
                                          ppr_extra=ind if child.get("type") not in ("bulletList", "orderedList", "taskList") else ""))
            return "".join(out)
        if kind == "blockquote":
            out = []
            for child in content:
                if child.get("type") == "paragraph":
                    out.append(self.para(child.get("content") or [], '<w:pPr><w:pStyle w:val="Quote"/></w:pPr>'))
                else:
                    out.append(self.block(child))
            return "".join(out)
        if kind == "codeBlock":
            lines = plain_text(node).split("\n")
            return "".join(self.para([_text(ln)] if ln else [], '<w:pPr><w:pStyle w:val="Code"/></w:pPr>') for ln in lines)
        if kind == "horizontalRule":
            return ('<w:p><w:pPr><w:pBdr><w:bottom w:val="single" w:sz="6" w:space="1" w:color="auto"/>'
                    '</w:pBdr></w:pPr></w:p>')
        if kind == "image":
            return f"<w:p>{self.image(attrs)}</w:p>"
        if kind == "table":
            return self.table(node)
        return ""

    def _kind_of(self, nid: int) -> str:
        for n, k, _s in self.nums:
            if n == nid:
                return k
        return ""

    def _ppr(self, list_ctx: Optional[tuple[int, int]], extra: str, block_marks: Sequence[Mapping[str, Any]] = ()) -> str:
        parts = ""
        if list_ctx and list_ctx[0]:
            parts += f'<w:pStyle w:val="ListParagraph"/><w:numPr><w:ilvl w:val="{min(list_ctx[1], 8)}"/><w:numId w:val="{list_ctx[0]}"/></w:numPr>'
        parts += extra
        rpr = ""
        for m in block_marks:
            if m.get("type") == "insertion":
                rpr = f'<w:rPr><w:ins w:id="{self._cid()}" w:author="{escape(self.author)}" w:date="{self.when}"/></w:rPr>'
            elif m.get("type") == "deletion":
                rpr = f'<w:rPr><w:del w:id="{self._cid()}" w:author="{escape(self.author)}" w:date="{self.when}"/></w:rPr>'
        return f"<w:pPr>{parts}{rpr}</w:pPr>" if parts or rpr else ""

    def _cid(self) -> int:
        self.change_id += 1
        return self.change_id

    def para(self, inline: Sequence[Mapping[str, Any]], ppr: str = "", lead: str = "") -> str:
        return f"<w:p>{ppr}{lead}{self.runs(inline)}</w:p>"

    def runs(self, nodes: Sequence[Mapping[str, Any]]) -> str:
        out: list[str] = []
        open_comment: Optional[str] = None
        for n in nodes:
            marks = {m.get("type"): (m.get("attrs") or {}) for m in n.get("marks") or []}
            cmt = marks.get("comment", {}).get("id")
            cmt = str(cmt) if cmt is not None and str(cmt) in self.comments else None
            if cmt != open_comment:
                if open_comment is not None:
                    out.append(self._comment_end(open_comment))
                if cmt is not None:
                    out.append(f'<w:commentRangeStart w:id="{self._comment_num(cmt)}"/>')
                open_comment = cmt
            if n.get("type") == "hardBreak":
                out.append(self._wrap("<w:r><w:br/></w:r>", marks))
                continue
            if n.get("type") == "image":
                out.append(self.image(n.get("attrs") or {}))
                continue
            text = str(n.get("text") or "")
            rpr = ""
            if "bold" in marks:
                rpr += "<w:b/><w:bCs/>"
            if "italic" in marks:
                rpr += "<w:i/><w:iCs/>"
            if "underline" in marks or "link" in marks:
                rpr += '<w:u w:val="single"/>'
            if "strike" in marks:
                rpr += "<w:strike/>"
            if "code" in marks:
                rpr = '<w:rStyle w:val="InlineCode"/>' + rpr
            if "highlight" in marks:
                rpr += '<w:highlight w:val="yellow"/>'
            if "link" in marks:
                rpr = '<w:rStyle w:val="Hyperlink"/>' + rpr.replace('<w:u w:val="single"/>', "")
            deleted = "deletion" in marks
            pieces = re.split(r"(\t)", text)
            body = "".join("<w:tab/>" if p == "\t" else
                           f'<w:{"delText" if deleted else "t"} xml:space="preserve">{escape(p)}</w:{"delText" if deleted else "t"}>'
                           for p in pieces if p)
            run = f"<w:r>{f'<w:rPr>{rpr}</w:rPr>' if rpr else ''}{body}</w:r>"
            if "link" in marks:
                href = str(marks["link"].get("href") or "")
                if href.startswith("#"):
                    run = f'<w:hyperlink w:anchor="{escape(href[1:])}">{run}</w:hyperlink>'
                elif href:
                    rid = self.rel("hyperlink", href, external=True)
                    run = f'<w:hyperlink r:id="{rid}">{run}</w:hyperlink>'
            out.append(self._wrap(run, marks))
        if open_comment is not None:
            out.append(self._comment_end(open_comment))
        return "".join(out)

    def _wrap(self, run: str, marks: Mapping[str, Any]) -> str:
        if "insertion" in marks:
            return f'<w:ins w:id="{self._cid()}" w:author="{escape(self.author)}" w:date="{self.when}">{run}</w:ins>'
        if "deletion" in marks:
            return f'<w:del w:id="{self._cid()}" w:author="{escape(self.author)}" w:date="{self.when}">{run}</w:del>'
        return run

    def _comment_num(self, cid: str) -> int:
        if cid not in self.comment_ids:
            self.comment_ids[cid] = len(self.comment_ids)
        return self.comment_ids[cid]

    def _comment_end(self, cid: str) -> str:
        n = self._comment_num(cid)
        return (f'<w:commentRangeEnd w:id="{n}"/><w:r><w:rPr><w:rStyle w:val="CommentReference"/></w:rPr>'
                f'<w:commentReference w:id="{n}"/></w:r>')

    def image(self, attrs: Mapping[str, Any]) -> str:
        m = re.match(r"^data:image/(\w+);base64,(.*)$", str(attrs.get("src") or ""), re.S)
        if not m:
            return ""
        data = base64.b64decode(re.sub(r"\s", "", m.group(2)))
        ext = {"jpeg": "jpeg", "png": "png", "gif": "gif", "bmp": "bmp", "webp": "png"}.get(m.group(1).lower(), "png")
        name = f"image{len(self.media) + 1}_{hashlib.sha256(data).hexdigest()[:8]}.{ext}"
        self.media.append((name, data))
        rid = self.rel("image", f"media/{name}")
        wpx = attrs.get("width") or _png_size(data)[0] or 400
        hpx = attrs.get("height") or _png_size(data)[1] or int(wpx * 0.6)
        scale = min(1.0, 600 / float(wpx))   # within the page's text width (about 6.25 in)
        cx, cy = int(float(wpx) * scale * 9525), int(float(hpx) * scale * 9525)
        self.pic_id += 1
        alt = escape(str(attrs.get("alt") or ""), {'"': "&quot;"})
        return (f'<w:r><w:drawing><wp:inline distT="0" distB="0" distL="0" distR="0"><wp:extent cx="{cx}" cy="{cy}"/>'
                f'<wp:docPr id="{self.pic_id}" name="Picture {self.pic_id}" descr="{alt}"/>'
                '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
                f'<pic:pic><pic:nvPicPr><pic:cNvPr id="{self.pic_id}" name="{name}"/><pic:cNvPicPr/></pic:nvPicPr>'
                f'<pic:blipFill><a:blip r:embed="{rid}"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
                f'<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
                '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr></pic:pic></a:graphicData></a:graphic>'
                '</wp:inline></w:drawing></w:r>')

    def table(self, node: Mapping[str, Any]) -> str:
        rows = node.get("content") or []
        width = max((sum(int((c.get("attrs") or {}).get("colspan") or 1) for c in r.get("content") or []) for r in rows), default=1)
        col = int(9000 / max(width, 1))
        out = [f'<w:tbl><w:tblPr><w:tblStyle w:val="TableGrid"/><w:tblW w:w="0" w:type="auto"/>'
               f'<w:tblLook w:val="04A0" w:firstRow="1" w:lastRow="0" w:firstColumn="1" w:lastColumn="0" w:noHBand="0" w:noVBand="1"/></w:tblPr>'
               "<w:tblGrid>" + ('<w:gridCol w:w="%d"/>' % col) * width + "</w:tblGrid>"]
        for r in rows:
            cells = r.get("content") or []
            header = bool(cells) and all(c.get("type") == "tableHeader" for c in cells)
            out.append("<w:tr>" + ("<w:trPr><w:tblHeader/></w:trPr>" if header else ""))
            for c in cells:
                span = int((c.get("attrs") or {}).get("colspan") or 1)
                tcpr = f'<w:tcPr><w:tcW w:w="{col * span}" w:type="dxa"/>' + (f'<w:gridSpan w:val="{span}"/>' if span > 1 else "") + "</w:tcPr>"
                inner = self.blocks(c.get("content") or [])
                out.append(f"<w:tc>{tcpr}{inner or '<w:p/>'}</w:tc>")
            out.append("</w:tr>")
        out.append("</w:tbl>")
        return "".join(out)

    def numbering_xml(self) -> str:
        abstracts, nums = [], []
        for nid, kind, start in self.nums:
            lvls = []
            for il in range(9):
                if kind == "bullet":
                    glyph = "•◦▪"[il % 3]
                    lvls.append(f'<w:lvl w:ilvl="{il}"><w:start w:val="1"/><w:numFmt w:val="bullet"/><w:lvlText w:val="{glyph}"/>'
                                f'<w:lvlJc w:val="left"/><w:pPr><w:ind w:left="{720 * (il + 1)}" w:hanging="360"/></w:pPr></w:lvl>')
                else:
                    fmt = ("decimal", "lowerLetter", "lowerRoman")[il % 3]
                    lvls.append(f'<w:lvl w:ilvl="{il}"><w:start w:val="{start if il == 0 else 1}"/><w:numFmt w:val="{fmt}"/>'
                                f'<w:lvlText w:val="%{il + 1}."/><w:lvlJc w:val="left"/>'
                                f'<w:pPr><w:ind w:left="{720 * (il + 1)}" w:hanging="360"/></w:pPr></w:lvl>')
            abstracts.append(f'<w:abstractNum w:abstractNumId="{nid}"><w:multiLevelType w:val="hybridMultilevel"/>{"".join(lvls)}</w:abstractNum>')
            nums.append(f'<w:num w:numId="{nid}"><w:abstractNumId w:val="{nid}"/></w:num>')
        return (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<w:numbering xmlns:w="{W}">'
                + "".join(abstracts) + "".join(nums) + "</w:numbering>")

    def comments_xml(self) -> str:
        out = []
        for cid, n in sorted(self.comment_ids.items(), key=lambda kv: kv[1]):
            c = self.comments[cid]
            paras = [str(c.get("body") or c.get("text") or "")]
            for rp in c.get("replies") or []:
                paras.append(f"{rp.get('by') or ''}: {rp.get('body') or ''}")
            body = "".join(f'<w:p><w:r><w:t xml:space="preserve">{escape(p)}</w:t></w:r></w:p>' for p in paras)
            out.append(f'<w:comment w:id="{n}" w:author="{escape(str(c.get("by") or c.get("author") or self.author), {chr(34): "&quot;"})}" '
                       f'w:date="{escape(str(c.get("at") or c.get("date") or self.when))}" w:initials="">{body}</w:comment>')
        return f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<w:comments xmlns:w="{W}">{"".join(out)}</w:comments>'


def _png_size(data: bytes) -> tuple[Optional[int], Optional[int]]:
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) > 24:
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    return None, None


_FIXED = (1980, 1, 1, 0, 0, 0)


def to_docx(doc: Mapping[str, Any], *, title: str = "", comments: Sequence[Mapping[str, Any]] = (),
            author: str = "", when: Optional[str] = None) -> bytes:
    """The document as a Word file. Pending suggestions are Word tracked changes by
    ``author``; comments (open ones) are Word comments with their replies."""
    validate(dict(doc))
    when = when or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    wr = _WordWriter([c for c in comments if not c.get("resolved")], author, when)
    body = wr.blocks(doc.get("content") or [])
    if body.endswith("</w:tbl>") or not body:
        body += "<w:p/>"   # Word ends a body with a paragraph
    sect = ('<w:sectPr><w:pgSz w:w="12240" w:h="15840"/><w:pgMar w:top="1440" w:right="1440" '
            'w:bottom="1440" w:left="1440" w:header="708" w:footer="708" w:gutter="0"/></w:sectPr>')
    document = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<w:document {NS_DECL}>'
                f"<w:body>{body}{sect}</w:body></w:document>")
    heads = "".join(_HEADING_STYLE.format(n=n, lvl=n - 1, sz=_HEADING_SIZES[n], before=240 if n <= 2 else 160)
                    for n in range(1, 7))
    styles = _STYLES % (W, heads)
    rels = ['<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>',
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/numbering" Target="numbering.xml"/>']
    if wr.comment_ids:
        rels.append('<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments" Target="comments.xml"/>')
    for rid, kind, target, mode in wr.rels:
        rels.append(f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/{kind}" '
                    f'Target="{escape(target, {chr(34): "&quot;"})}"' + (' TargetMode="External"' if mode else "") + "/>")
    ctypes = ['<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
              '<Default Extension="xml" ContentType="application/xml"/>',
              '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>',
              '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>',
              '<Override PartName="/word/numbering.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml"/>',
              '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>']
    if wr.comment_ids:
        ctypes.append('<Override PartName="/word/comments.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml"/>')
    for ext in sorted({n.rsplit(".", 1)[-1] for n, _ in wr.media}):
        ctypes.append(f'<Default Extension="{ext}" ContentType="image/{ext}"/>')
    core = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<cp:coreProperties '
            'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
            'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
            f"<dc:title>{escape(title or title_of(doc))}</dc:title></cp:coreProperties>")
    parts = {
        "[Content_Types].xml": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">' + "".join(ctypes) + "</Types>",
        "_rels/.rels": ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
                        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/></Relationships>'),
        "word/document.xml": document,
        "word/styles.xml": styles,
        "word/numbering.xml": wr.numbering_xml(),
        "word/_rels/document.xml.rels": ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                                         + "".join(rels) + "</Relationships>"),
        "docProps/core.xml": core,
    }
    if wr.comment_ids:
        parts["word/comments.xml"] = wr.comments_xml()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, text in parts.items():
            zf.writestr(zipfile.ZipInfo(name, _FIXED), text.encode("utf-8"), zipfile.ZIP_DEFLATED)
        for name, data in wr.media:
            zf.writestr(zipfile.ZipInfo(f"word/media/{name}", _FIXED), data, zipfile.ZIP_DEFLATED)
    return buf.getvalue()


__all__ = ["DOC_ID", "DocRefused", "DocStore", "validate", "from_markdown", "from_docx", "to_docx", "to_html",
           "to_markdown", "title_of", "plain_text", "inline_markdown"]


# ---------------------------------------------------------------- storage

DOC_ID = r"^d_[0-9a-f]{24}$"


class DocStore:
    """The documents (module doc), each an item of the one store of made things
    (``operating.made_store``: kind ``doc``, origin ``living_doc``, the item id is the
    document's id): the document with its comments is the item's working state, each of its
    versions one version of the item (the sitting's newest replaced in place, by the sitting
    rule). ``store`` None: in memory (a fixture)."""

    def __init__(self, store: Any = None) -> None:
        from operating import made_store
        self.made = store if store is not None else made_store.MadeStore.memory()

    @classmethod
    def for_backend(cls, backend: Any) -> "DocStore":
        from operating import made_store
        return cls(made_store.MadeStore.for_backend(backend))

    @contextmanager
    def locked(self, key: str) -> Iterator[None]:
        """One writer of ``key`` at a time, across every API process."""
        with self.made.locked("ask_doc:" + key):
            yield

    def get(self, doc_id: str) -> Optional[dict[str, Any]]:
        if not re.fullmatch(DOC_ID, doc_id or ""):
            return None
        raw = self.made.state(doc_id)
        return json.loads(raw) if raw is not None else None

    def put(self, doc: dict[str, Any]) -> None:
        body = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        title = str(doc.get("title") or "Untitled document")
        if self.made.get(doc["id"]) is None:
            owner = next((a for a in doc.get("acl") or [] if a.get("role") == "own"), {})
            self.made.create(kind="doc", title=title, owner_key=doc["owner"],
                             owner_name=str(owner.get("name") or ""), owner_ids=(doc["owner"],),
                             origin="living_doc", item_id=doc["id"])
        else:
            self.made.update_item(doc["id"], title=title)
        self.made.put_state(doc["id"], body)

    def versions(self, doc_id: str) -> list[dict[str, Any]]:
        out = []
        for v in reversed(self.made.version_list(doc_id)):
            raw = self.made.body(doc_id, int(v["n"]))
            if raw is not None:
                out.append(json.loads(raw))
        return out

    def put_versions(self, doc_id: str, versions: list[dict[str, Any]]) -> None:
        """Keep ``versions`` (the document's whole list): a new one is a new version of the
        item; the newest one changed is the sitting's newest replaced. An earlier one never
        changes (``ValueError``)."""
        kept = {int(v["n"]): v for v in self.made.version_list(doc_id)}
        newest = max(kept, default=0)
        owner = str((self.made.get(doc_id) or {}).get("owner_key") or "")
        for v in versions:
            n = int(v["n"])
            body = json.dumps(v, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            name = str(v.get("title") or "document")
            if n > newest:
                got = self.made.add_version(doc_id, body=body, name=name, by_key=str(
                    v.get("by_key") or owner), by_name=str(v.get("by") or ""),
                    source="living_doc" if n == 1 else "inline_edit",
                    label=v.get("label"), media="application/json")
                newest = int(got["n"])
            elif n == newest and kept[n]["sha256"] != hashlib.sha256(body).hexdigest():
                self.made.replace_newest(doc_id, n, body=body, name=name, label=v.get("label"))
            elif n < newest and kept[n]["sha256"] != hashlib.sha256(body).hexdigest():
                raise ValueError("an earlier version never changes")

    def by_origin(self, owner: str, origin_key: str) -> Optional[str]:
        """The id of ``owner``'s document opened from ``origin_key`` (None: none yet)."""
        return next((i["id"] for i in self.made.owned(owner, origin="living_doc")
                     if (i.get("meta") or {}).get("origin_key") == origin_key), None)

    def keep_origin(self, owner: str, origin_key: str, doc_id: str) -> None:
        self.made.merge_meta(doc_id, put={"origin_key": origin_key})
