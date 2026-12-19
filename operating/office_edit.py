"""A document opened for editing in place in the app (Word, PowerPoint, Markdown and plain
text, and a PDF's notes and fill-in fields), and the edits saved back into the same file,
stdlib (and pypdf for a PDF) only. A workbook is ``xlsx_edit``'s; this is every other kind the
app's one editor opens (``app/src/components/doc-editor``). Ask's own find-and-replace edit of
a document (``plx.edit_document``) is ``doc_edit``'s: this is the person's edit in the editor.

* ``editable(data, name)``: the document as the editor draws it. Word: the header, body and
  footer's paragraphs, tables and pictures in order, every run with its own formatting resolved
  from the file's styles (size, font, colour, bold, italic, underline), each paragraph's
  alignment, spacing, indent and list; a table as its style draws it (borders, shading, cell
  margins, column widths and the style's conditional parts: header row, banded rows and
  columns, first and last column), its cells' text editable. PowerPoint: each slide at its own
  size and background, with the layout's and master's own shapes under it; every shape where
  the slide puts it (a placeholder's place from its layout or master, a grouped shape through
  its group) with its fill, outline and outline shape and its text; tables (cell text
  editable); charts drawn from the chart's own cached values; pictures. Markdown: its blocks
  formatted (``md_edit``). Text: one paragraph per line. A PDF: its pages, its fill-in fields
  with their values and the notes kept on it.
* ``save(data, name, edit)``: the file with the edits in it. The package is patched, never
  rebuilt: a part no edit touches is copied byte for byte, and inside an edited part only
  the paragraphs that changed are written, each from its own XML: its paragraph properties
  kept as they were, each run keeping its own run properties (bold, italic and underline set
  only where the person changed them), a new paragraph made from the one it was split from.
  So the file's styles, numbering, headers, section layout, pictures, fields and anything
  this module does not know stay as the file had them.

Inside an editable paragraph, a piece that is not plain text (a field, a tracked insertion or
deletion, a picture or chart, a page break, a footnote mark, a content control) is a *kept
piece*: shown as the file has it, said in a sentence (``label``), written back byte for byte
where the person left it, never dropped or moved (a save that leaves one out or moves one is
refused). A link's text is edited and stays the link. What is not edited at all is shown and
said: a paragraph that ends a section, a field that runs across paragraphs, a chart's
numbers, a diagram or embedded object on a slide (the slide says which).

What is refused is said (``EditRefused``: a code and a sentence the person reads): a file
this does not open, an edit naming a paragraph the file does not have or a run its part does
not have, an unknown field, an edit that changes nothing (``unchanged``: no version is made of
it).
"""
from __future__ import annotations

import base64
import html
import io
import posixpath
import re
import zipfile
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Optional

from operating import office_look as look

EDITABLE = frozenset({"docx", "pptx", "md", "markdown", "txt", "pdf"})
MARKDOWN = frozenset({"md", "markdown"})
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
EMU_PER_PT = 12700
IMAGE_MIMES = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
               "bmp": "image/bmp", "svg": "image/svg+xml", "webp": "image/webp"}
# CT_RPr's child order (ECMA-376 17.3.2.28): a property set by the person goes in its place
RPR_ORDER = ("rStyle rFonts b bCs i iCs caps smallCaps strike dstrike outline shadow emboss "
             "imprint noProof snapToGrid vanish webHidden color spacing w kern position sz "
             "szCs highlight u effect bdr shd fitText vertAlign rtl cs em lang "
             "eastAsianLayout specVanish oMath").split()
# a Word run whose text is edited holds only these; any other run is a kept piece
W_RUN_TEXT = frozenset({"w:rPr", "w:t", "w:tab", "w:br", "w:lastRenderedPageBreak"})
# marks with no text of their own: written at the paragraph's start when it is rewritten
W_MARKS = frozenset({"w:bookmarkStart", "w:bookmarkEnd", "w:permStart", "w:permEnd"})
A_RUN_TEXT = frozenset({"a:rPr", "a:t"})


class EditRefused(ValueError):
    """The edit is not saved: ``code`` and a sentence the person reads."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


def kind(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def editable_kind(name: str) -> bool:
    return kind(name) in EDITABLE


# ------------------------------------------------------------------- the XML, as spans

_TAG = re.compile(
    r"<(?:!--.*?-->|\?.*?\?>|!\[CDATA\[.*?\]\]>|!DOCTYPE[^>]*>|"
    r"(/)?([A-Za-z_][\w.\-]*(?::[\w.\-]+)?)((?:\s+[^\s=/>]+\s*=\s*(?:\"[^\"]*\"|'[^']*'))*)\s*(/)?>)",
    re.S)
_ATTR = re.compile(r"([^\s=/>]+)\s*=\s*(?:\"([^\"]*)\"|'([^']*)')")


@dataclass
class Node:
    """An element of a part as it sits in the part's text: where it starts and ends (``start``,
    ``end``: the whole element; ``istart``, ``iend``: its content), its attributes and its
    child elements in order."""
    name: str
    attrs: dict[str, str]
    start: int
    istart: int
    iend: int = -1
    end: int = -1
    children: list["Node"] = field(default_factory=list)

    def kids(self, name: str) -> list["Node"]:
        return [c for c in self.children if c.name == name]

    def kid(self, name: str) -> Optional["Node"]:
        return next((c for c in self.children if c.name == name), None)

    def find(self, *path: str) -> Optional["Node"]:
        node: Optional[Node] = self
        for step in path:
            node = node.kid(step) if node is not None else None
        return node

    def walk(self) -> Iterable["Node"]:
        for c in self.children:
            yield c
            yield from c.walk()


def tree(xml: str) -> Node:
    """The part's elements as spans of its text (``Node``); refused when it is not well formed."""
    root = Node("#root", {}, 0, 0)
    stack = [root]
    for m in _TAG.finditer(xml):
        close, name, attrs, empty = m.group(1), m.group(2), m.group(3), m.group(4)
        if name is None:
            continue                      # a comment, declaration or CDATA: not an element
        if close:
            node = stack.pop()
            if node.name != name or len(stack) < 1:
                raise EditRefused("unreadable", "This file's XML is not well formed.")
            node.iend, node.end = m.start(), m.end()
            continue
        node = Node(name, {a: html.unescape(b if b is not None else c)
                           for a, b, c in _ATTR.findall(attrs or "")}, m.start(), m.end())
        stack[-1].children.append(node)
        if empty:
            node.iend, node.end = m.end(), m.end()
        else:
            stack.append(node)
    if len(stack) != 1:
        raise EditRefused("unreadable", "This file's XML is not well formed.")
    root.iend = root.end = len(xml)
    return root


def _text_of(xml: str, n: Node) -> str:
    return html.unescape(xml[n.istart:n.iend]) if n.iend > n.istart else ""


def _esc(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _esc_attr(text: str) -> str:
    return _esc(text).replace('"', "&quot;")


def _declares(xml: str, prefix: str, ns: str) -> bool:
    """Whether the part's root names ``prefix`` for ``ns`` (what this module writes)."""
    head = xml[:4000]
    return f'xmlns:{prefix}="{ns}"' in head or f"xmlns:{prefix}='{ns}'" in head


def _flag(value: Optional[str]) -> bool:
    return (value or "1").lower() not in ("0", "false", "off", "none")


def _rels(z: zipfile.ZipFile, part: str) -> dict[str, str]:
    """A part's relationships: id -> the target part's name in the package."""
    base, leaf = posixpath.split(part)
    name = posixpath.join(base, "_rels", leaf + ".rels")
    if name not in z.namelist():
        return {}
    xml = z.read(name).decode("utf-8")
    out = {}
    for n in tree(xml).walk():
        if n.name.endswith("Relationship") and n.attrs.get("TargetMode") != "External":
            out[n.attrs.get("Id", "")] = posixpath.normpath(posixpath.join(base, n.attrs.get("Target", "")))
    return out


def _picture(z: zipfile.ZipFile, target: Optional[str]) -> Optional[str]:
    """A picture of the package as a data address the editor draws (its own bytes)."""
    if not target or target not in z.namelist():
        return None
    mime = IMAGE_MIMES.get(kind(target))
    if not mime:
        return None
    return f"data:{mime};base64,{base64.b64encode(z.read(target)).decode('ascii')}"


# ------------------------------------------------------------------- one model for every kind

@dataclass
class Kept:
    """A kept piece of a paragraph: where it sits in its part's text (written back as it is)."""
    kid: str
    start: int
    end: int


@dataclass
class Para:
    """An editable paragraph: its node, its runs' nodes, each run's link (Word: the
    ``w:hyperlink`` it sits in), its kept pieces and what the editor gets."""
    pid: str
    part: str
    node: Node
    runs: list[Node]
    model: dict[str, Any]
    base: list[dict[str, bool]]          # each run's bold/italic/underline from its styles only
    wraps: list[Optional[Node]] = field(default_factory=list)
    keeps: list[Kept] = field(default_factory=list)
    pptx: bool = False
    # its text-less marks (Word bookmarks, proofing marks) outside every kept piece, each with
    # what it sits right before: ("r", a run's start), ("k", a kept piece's id) or None (the end)
    marks: list[tuple[Node, Optional[tuple]]] = field(default_factory=list)


@dataclass
class Box:
    """Consecutive editable paragraphs of one parent: the span an edit of them replaces. Its
    runs are numbered across the box (``r`` in the model), so a run that moves to another
    paragraph of the box (two paragraphs joined) keeps its own formatting."""
    bid: str
    part: str
    paras: list[Para]
    runs: list[tuple[Para, int]] = field(default_factory=list)
    keeps: dict[str, Kept] = field(default_factory=dict)
    keep_order: list[str] = field(default_factory=list)
    anchors: dict[tuple, list[Node]] = field(default_factory=dict)
    done: set[int] = field(default_factory=set)     # the marks a save has written (by start)
    owner: dict[int, str] = field(default_factory=dict)   # a mark's start -> its paragraph's id
    listed: set[str] = field(default_factory=set)         # the paragraph ids a save lists

    def add(self, para: Para) -> None:
        """``para`` into the box, its runs' ``r`` and its kept pieces numbered in the box's order."""
        offset = len(self.runs)
        for entry in para.model["runs"]:
            if "r" in entry and isinstance(entry["r"], int):
                entry["r"] += offset
        self.runs.extend((para, i) for i in range(len(para.runs)))
        for k in para.keeps:
            self.keeps[k.kid] = k
            self.keep_order.append(k.kid)
        for mark, anchor in para.marks:
            self.owner[mark.start] = para.pid
            if anchor is not None:
                self.anchors.setdefault(anchor, []).append(mark)
        self.paras.append(para)


@dataclass
class Opened:
    model: dict[str, Any]
    boxes: dict[str, Box] = field(default_factory=dict)
    parts: dict[str, str] = field(default_factory=dict)       # part name -> its text


def _runs_key(runs: Iterable[Mapping[str, Any]]) -> list[tuple]:
    """Runs as compared: adjacent runs of the same source and formatting joined, empty dropped,
    a kept piece by its id."""
    out: list[list] = []
    for r in runs:
        if "keep" in r:
            out.append(["keep", r["keep"]])
            continue
        text = str(r.get("text") or "")
        if not text:
            continue
        key = ["run", r.get("r"), bool(r.get("b")), bool(r.get("i")), bool(r.get("u"))]
        if out and out[-1][:5] == key:
            out[-1][5] += text
        else:
            out.append([*key, text])
    return [tuple(x) for x in out]


def _px(v: float) -> str:
    return f"{v:.2f}".rstrip("0").rstrip(".")


# ------------------------------------------------------------------- Word

class _Styles:
    """What a Word file's styles say of a run and a paragraph (docDefaults, the paragraph's
    style and the run's style, each with what it is based on)."""

    def __init__(self, z: zipfile.ZipFile) -> None:
        self.xml = z.read("word/styles.xml").decode("utf-8") if "word/styles.xml" in z.namelist() else ""
        self.root = tree(self.xml) if self.xml else Node("#root", {}, 0, 0)
        st = self.root.find("w:styles")
        self.by_id: dict[str, Node] = {}
        self.default_para: Optional[str] = None
        self.doc_rpr = self.doc_ppr = None
        if st is not None:
            dd = st.kid("w:docDefaults")
            if dd is not None:
                self.doc_rpr = dd.find("w:rPrDefault", "w:rPr")
                self.doc_ppr = dd.find("w:pPrDefault", "w:pPr")
            for s in st.kids("w:style"):
                sid = s.attrs.get("w:styleId", "")
                self.by_id[sid] = s
                if s.attrs.get("w:type") == "paragraph" and _flag(s.attrs.get("w:default", "0")):
                    self.default_para = sid
        theme = "word/theme/theme1.xml"
        self.fonts: dict[str, str] = {}
        if theme in z.namelist():
            txml = z.read(theme).decode("utf-8")
            for n in tree(txml).walk():
                if n.name in ("a:majorFont", "a:minorFont"):
                    lat = n.kid("a:latin")
                    if lat is not None:
                        self.fonts["major" if n.name == "a:majorFont" else "minor"] = lat.attrs.get("typeface", "")
        self.numbering: dict[tuple[str, str], str] = {}
        if "word/numbering.xml" in z.namelist():
            nxml = z.read("word/numbering.xml").decode("utf-8")
            nroot = tree(nxml).find("w:numbering")
            abstract: dict[str, dict[str, str]] = {}
            if nroot is not None:
                for a in nroot.kids("w:abstractNum"):
                    abstract[a.attrs.get("w:abstractNumId", "")] = {
                        lvl.attrs.get("w:ilvl", "0"): (lvl.find("w:numFmt").attrs.get("w:val", "")
                                                      if lvl.find("w:numFmt") is not None else "")
                        for lvl in a.kids("w:lvl")}
                for num in nroot.kids("w:num"):
                    aid = num.find("w:abstractNumId")
                    for ilvl, fmt in abstract.get(aid.attrs.get("w:val", "") if aid else "", {}).items():
                        self.numbering[(num.attrs.get("w:numId", ""), ilvl)] = fmt

    def chain(self, sid: Optional[str]) -> list[Node]:
        """The style and every style it is based on, the most basic first."""
        out: list[Node] = []
        seen: set[str] = set()
        while sid and sid in self.by_id and sid not in seen:
            seen.add(sid)
            out.append(self.by_id[sid])
            based = self.by_id[sid].kid("w:basedOn")
            sid = based.attrs.get("w:val") if based is not None else None
        return list(reversed(out))


def _w_rpr_props(rpr: Optional[Node], into: dict[str, Any]) -> None:
    if rpr is None:
        return
    for c in rpr.children:
        v = c.attrs.get("w:val")
        if c.name in ("w:b", "w:i", "w:caps", "w:strike", "w:smallCaps", "w:vanish"):
            into[c.name[2:]] = _flag(v)
        elif c.name == "w:u":
            into["u"] = (v or "single") != "none"
        elif c.name == "w:sz" and v and v.isdigit():
            into["size"] = int(v) / 2
        elif c.name == "w:color" and v and re.fullmatch(r"[0-9A-Fa-f]{6}", v):
            into["color"] = "#" + v
        elif c.name == "w:highlight" and v and v != "none":
            into["highlight"] = v
        elif c.name == "w:rFonts":
            if c.attrs.get("w:ascii"):
                into["font"] = c.attrs["w:ascii"]
            elif c.attrs.get("w:asciiTheme"):
                into["font_theme"] = "major" if "major" in c.attrs["w:asciiTheme"] else "minor"
        elif c.name == "w:vertAlign" and v in ("superscript", "subscript"):
            into["valign"] = v


def _w_ppr_props(ppr: Optional[Node], into: dict[str, Any]) -> None:
    if ppr is None:
        return
    for c in ppr.children:
        if c.name == "w:jc":
            into["align"] = c.attrs.get("w:val")
        elif c.name == "w:spacing":
            for k in ("before", "after"):
                v = c.attrs.get(f"w:{k}")
                if v and v.lstrip("-").isdigit():
                    into[k] = int(v) / 20
            line, rule = c.attrs.get("w:line"), c.attrs.get("w:lineRule", "auto")
            if line and line.isdigit():
                into["line"] = (int(line) / 240, "auto") if rule == "auto" else (int(line) / 20, "pt")
        elif c.name == "w:ind":
            for k, attr in (("left", "w:left"), ("left", "w:start"), ("first", "w:firstLine")):
                v = c.attrs.get(attr)
                if v and v.lstrip("-").isdigit():
                    into[k] = int(v) / 20
            v = c.attrs.get("w:hanging")
            if v and v.isdigit():
                into["first"] = -int(v) / 20
        elif c.name == "w:numPr":
            num, lvl = c.kid("w:numId"), c.kid("w:ilvl")
            into["num"] = (num.attrs.get("w:val", "") if num else "", lvl.attrs.get("w:val", "0") if lvl else "0")
        elif c.name == "w:pStyle":
            into["pstyle"] = c.attrs.get("w:val")
        elif c.name == "w:pBdr":
            # a paragraph's own borders (Word draws them with their spacing from the text)
            edges = dict(into.get("pbdr") or {})
            edges.update(look.w_borders(c))
            into["pbdr"] = edges
            space = dict(into.get("pbdr_space") or {})
            for e in c.children:
                edge = {"start": "left", "end": "right"}.get(e.name[2:], e.name[2:])
                if e.attrs.get("w:space", "").isdigit():
                    space[edge] = int(e.attrs["w:space"])
            into["pbdr_space"] = space
        elif c.name == "w:shd":
            fill = look.w_shading(c)
            if fill:
                into["pshd"] = fill


_HIGHLIGHT = {"yellow": "#fff200", "green": "#00ff00", "cyan": "#00ffff", "magenta": "#ff00ff",
              "blue": "#0000ff", "red": "#ff0000", "darkBlue": "#000080", "darkCyan": "#008080",
              "darkGreen": "#008000", "darkMagenta": "#800080", "darkRed": "#800000",
              "darkYellow": "#808000", "darkGray": "#808080", "lightGray": "#c0c0c0", "black": "#000000"}


def _run_css(props: Mapping[str, Any], fonts: Mapping[str, str]) -> str:
    """A run's look as CSS, without bold, italic and underline (the editor's own marks)."""
    out = []
    if props.get("size"):
        out.append(f"font-size:{props['size']:g}pt")
    font = props.get("font") or fonts.get(props.get("font_theme") or "", "")
    if font:
        out.append(f"font-family:'{font.replace(chr(39), '')}',var(--doc-font)")
    if props.get("color"):
        out.append(f"color:{props['color']}")
    if props.get("highlight") in _HIGHLIGHT:
        out.append(f"background-color:{_HIGHLIGHT[props['highlight']]}")
    if props.get("caps"):
        out.append("text-transform:uppercase")
    if props.get("smallCaps"):
        out.append("font-variant:small-caps")
    if props.get("strike"):
        out.append("text-decoration-line:line-through")
    if props.get("valign"):
        out.append(f"vertical-align:{'super' if props['valign'] == 'superscript' else 'sub'};font-size:smaller")
    return ";".join(out)


def _mark_css(props: Mapping[str, Any], fonts: Mapping[str, str], empty: bool) -> str:
    """The look text typed into a paragraph gets before any run of its own: the paragraph
    mark's; an empty paragraph's text is drawn bold, italic or underlined as its style makes
    it (a new run there is written with what its style gives, ``write_para``)."""
    css = _run_css(props, fonts)
    if empty:
        extra = [("font-weight:bold", props.get("b")), ("font-style:italic", props.get("i")),
                 ("text-decoration-line:underline", props.get("u"))]
        css = ";".join([css] + [x for x, on in extra if on]).strip(";")
    return css


def _para_css(props: Mapping[str, Any]) -> str:
    out = []
    align = {"center": "center", "right": "right", "end": "right", "both": "justify",
             "distribute": "justify"}.get(str(props.get("align") or ""))
    if align:
        out.append(f"text-align:{align}")
    if "before" in props:
        out.append(f"margin-top:{props['before']:g}pt")
    if "after" in props:
        out.append(f"margin-bottom:{props['after']:g}pt")
    if props.get("left"):
        out.append(f"margin-left:{props['left']:g}pt")
    if props.get("first"):
        out.append(f"text-indent:{props['first']:g}pt")
    if props.get("line"):
        v, unit = props["line"]
        out.append(f"line-height:{v:g}" if unit == "auto" else f"line-height:{v:g}pt")
    for edge, css in (props.get("pbdr") or {}).items():
        if edge in ("top", "left", "bottom", "right") and css != look.NONE_BORDER:
            out.append(f"border-{edge}:{css}")
            out.append(f"padding-{edge}:{(props.get('pbdr_space') or {}).get(edge, 0):g}pt")
    if props.get("pshd"):
        out.append(f"background-color:{props['pshd']}")
    return ";".join(out)


def _fld_chars(r: Node) -> list[str]:
    """The field characters a run holds, in order (``begin``, ``separate``, ``end``)."""
    return [c.attrs.get("w:fldCharType", "") for c in r.walk() if c.name == "w:fldChar"]


def _balanced(nodes: Iterable[Node]) -> bool:
    depth = 0
    for n in nodes:
        for f in _fld_chars(n):
            depth += 1 if f == "begin" else -1 if f == "end" else 0
            if depth < 0:
                return False
    return depth == 0


def _plain_run(r: Node) -> bool:
    for c in r.children:
        if c.name not in W_RUN_TEXT:
            return False
        if c.name == "w:br" and c.attrs.get("w:type", "textWrapping") != "textWrapping":
            return False
    return True


_KEPT_SAYS = {
    "field": "A field Word fills in{code}; it is kept as it is.",
    "inserted": "Added{by} as a tracked change; accept or reject it in Word.",
    "deleted": "Deleted{by} as a tracked change; accept or reject it in Word.",
    "chart": "A chart; its numbers are edited in Word or PowerPoint.",
    "picture": "A picture, kept where it is.",
    "break": "A page or column break.",
    "note": "A footnote or endnote mark; the note itself is edited in Word.",
    "comment": "Where a comment is anchored; comments are read in Word.",
    "control": "A content control, kept as it is.",
    "equation": "An equation, kept as it is.",
    "symbol": "A symbol character.",
    "kept": "Kept as the file has it (this editor does not change this part).",
}


def _what(nodes: list[Node]) -> tuple[str, dict[str, str]]:
    """What a kept piece is, from its elements' names (``_KEPT_SAYS``), and the words its
    sentence names (a field's code, a change's author)."""
    first = nodes[0]
    names = {n.name for x in nodes for n in [x, *x.walk()]}
    if first.name in ("w:ins", "w:moveTo"):
        return "inserted", {"by": first.attrs.get("w:author", "")}
    if first.name in ("w:del", "w:moveFrom"):
        return "deleted", {"by": first.attrs.get("w:author", "")}
    if first.name == "w:fldSimple" or "w:fldChar" in names:
        return "field", {}
    if "c:chart" in names:
        return "chart", {}
    if names & {"a:blip", "v:imagedata", "w:drawing", "w:pict", "w:object"}:
        return "picture", {}
    if first.name in ("w:commentRangeStart", "w:commentRangeEnd") or "w:commentReference" in names:
        return "comment", {}
    if names & {"w:footnoteReference", "w:endnoteReference"}:
        return "note", {}
    if first.name == "w:sdt":
        return "control", {}
    if first.name.startswith("m:"):
        return "equation", {}
    if "w:sym" in names:
        return "symbol", {}
    if "w:br" in names or "w:cr" in names:
        return "break", {}
    return "kept", {}


class _Word:
    def __init__(self, z: zipfile.ZipFile) -> None:
        self.z = z
        self.styles = _Styles(z)
        self.op = Opened(model={})
        self.n_para = self.n_box = self.n_keep = 0
        self.link_targets: dict[str, str] = {}
        theme = "word/theme/theme1.xml"
        self.theme = look.Theme.read(tree(z.read(theme).decode("utf-8"))) if theme in z.namelist() else None

    # -- what a paragraph and its runs look like

    def para_props(self, p: Node, table_style: Optional[str] = None, cond: tuple[Node, ...] = ()) -> dict[str, Any]:
        props: dict[str, Any] = {}
        _w_ppr_props(self.styles.doc_ppr, props)
        # a table's style (and its conditional parts) comes between the document's defaults
        # and the paragraph's style
        for s in self.styles.chain(table_style):
            _w_ppr_props(s.kid("w:pPr"), props)
        for c in cond:
            _w_ppr_props(c.kid("w:pPr"), props)
        direct: dict[str, Any] = {}
        _w_ppr_props(p.kid("w:pPr"), direct)
        sid = direct.get("pstyle") or self.styles.default_para
        for s in self.styles.chain(sid):
            _w_ppr_props(s.kid("w:pPr"), props)
        props.update(direct)
        props["style"] = sid
        props["table_style"] = table_style
        props["cond"] = cond
        return props

    def run_props(self, pprops: Mapping[str, Any], r: Optional[Node], direct: bool = True) -> dict[str, Any]:
        props: dict[str, Any] = {}
        _w_rpr_props(self.styles.doc_rpr, props)
        for s in self.styles.chain(pprops.get("table_style")):
            _w_rpr_props(s.kid("w:rPr"), props)
        for c in pprops.get("cond") or ():
            _w_rpr_props(c.kid("w:rPr"), props)
        for s in self.styles.chain(pprops.get("style")):
            _w_rpr_props(s.kid("w:rPr"), props)
        rpr = r.kid("w:rPr") if r is not None else None
        if rpr is not None:
            rs = rpr.kid("w:rStyle")
            if rs is not None:
                for s in self.styles.chain(rs.attrs.get("w:val")):
                    _w_rpr_props(s.kid("w:rPr"), props)
            if direct:
                _w_rpr_props(rpr, props)
        return props

    def list_of(self, pprops: Mapping[str, Any]) -> Optional[dict[str, Any]]:
        num = pprops.get("num")
        if not num or not num[0] or num[0] == "0":
            return None
        fmt = self.styles.numbering.get((num[0], num[1]), "")
        if fmt == "none":
            return None
        return {"kind": "bullet" if fmt in ("bullet", "") else "number", "id": f"{num[0]}:{num[1]}",
                "level": int(num[1]) if num[1].isdigit() else 0}

    def run_text(self, xml: str, r: Node) -> str:
        out = []
        for c in r.children:
            if c.name in ("w:t", "w:delText"):
                out.append(_text_of(xml, c))
            elif c.name == "w:tab":
                out.append("\t")
            elif c.name == "w:br":
                out.append("\n")
            elif c.name == "w:noBreakHyphen":
                out.append("‑")
        return "".join(out)

    def segments(self, p: Node) -> Optional[list[tuple]]:
        """A paragraph as the editor edits it: its runs (``("run", node, link)``) and kept
        pieces (``("keep", [nodes], what, words)``) in order; None when it is shown
        read-only (it ends a section, or a field in it starts or ends in another paragraph)."""
        ppr = p.kid("w:pPr")
        if ppr is not None and ppr.kid("w:sectPr") is not None:
            return None
        kids = [c for c in p.children if c.name not in ("w:pPr", "w:proofErr") and c.name not in W_MARKS]
        segs: list[tuple] = []
        i = 0
        while i < len(kids):
            c = kids[i]
            chars = _fld_chars(c) if c.name == "w:r" else []
            if chars and chars[0] == "begin":
                depth, j = 0, i
                while j < len(kids):
                    for f in _fld_chars(kids[j]):
                        depth += 1 if f == "begin" else -1 if f == "end" else 0
                    if depth <= 0:
                        break
                    j += 1
                if depth != 0:
                    return None                       # the field runs on into another paragraph
                group = kids[i:j + 1]
                segs.append(("keep", group, "field", {}))
                i = j + 1
                continue
            if chars:
                return None                           # a field's middle or end without its start
            if c.name == "w:r" and _plain_run(c):
                segs.append(("run", c, None))
            elif (c.name == "w:hyperlink" and any(k.name == "w:r" for k in c.children)
                  and all((k.name == "w:r" and _plain_run(k)) or k.name in W_MARKS or k.name == "w:proofErr"
                          for k in c.children)):
                segs.extend(("run", k, c) for k in c.kids("w:r"))
            else:
                if not _balanced([c]):
                    return None
                what, words = _what([c])
                segs.append(("keep", [c], what, words))
            i += 1
        return segs

    @staticmethod
    def anchored_marks(p: Node, wraps: list[Optional[Node]], keeps: list[Kept]) -> list[tuple[Node, Optional[tuple]]]:
        """The paragraph's bookmarks and proofing marks outside every kept piece (one inside a
        kept piece is written with its bytes), each with what follows it: the run or kept piece
        it is written before, wherever that ends up, so a bookmark keeps its place in the text."""
        links = {id(w) for w in wraps if w is not None}
        seq: list[Node] = []
        for c in p.children:
            seq.extend(c.children if c.name == "w:hyperlink" and id(c) in links else [c])
        out: list[tuple[Node, Optional[tuple]]] = []
        pending: list[Node] = []
        for c in seq:
            kept = next((k for k in keeps if k.start <= c.start < k.end), None)
            if kept is not None:
                if c.start == kept.start:
                    out += [(m, ("k", kept.kid)) for m in pending]
                    pending = []
                continue
            if c.name in W_MARKS or c.name == "w:proofErr":
                pending.append(c)
            elif c.name == "w:r":
                out += [(m, ("r", c.start)) for m in pending]
                pending = []
        return out + [(m, None) for m in pending]

    def display_run(self, xml: str, pprops: Mapping[str, Any], r: Node, rels: Mapping[str, str]) -> dict[str, Any]:
        rp = self.run_props(pprops, r)
        entry: dict[str, Any] = {"text": self.run_text(xml, r), "b": bool(rp.get("b")), "i": bool(rp.get("i")),
                                 "u": bool(rp.get("u")), "css": _run_css(rp, self.styles.fonts)}
        pics = [x for x in (self.picture(blip, rels, r) for blip in r.walk() if blip.name == "a:blip") if x]
        if pics:
            entry["pictures"] = pics
        chart = self.chart(r, rels)
        if chart is not None:
            entry["chart"] = chart
        return entry

    def kept_model(self, xml: str, pprops: Mapping[str, Any], nodes: list[Node], what: str,
                   words: Mapping[str, str], rels: Mapping[str, str]) -> dict[str, Any]:
        """A kept piece as the editor shows it: its runs as the file draws them (a field: its
        shown result, not its code), what it is and the sentence that says so."""
        runs: list[dict[str, Any]] = []
        code: list[str] = []
        for top in nodes:
            if top.name == "w:fldSimple":
                code.append(top.attrs.get("w:instr", ""))
        shown = True
        for top in nodes:
            for r in ([top] if top.name == "w:r" else [n for n in top.walk() if n.name == "w:r"]):
                chars = _fld_chars(r)
                code += [_text_of(xml, t) for t in r.children if t.name == "w:instrText"]
                if "begin" in chars:
                    shown = False
                if "separate" in chars:
                    shown = True
                    continue
                if "end" in chars:
                    shown = True
                    continue
                if shown:
                    entry = self.display_run(xml, pprops, r, rels)
                    if entry["text"] or entry.get("pictures") or entry.get("chart"):
                        runs.append(entry)
        word = " ".join(code).split()
        says = _KEPT_SAYS[what].format(code=f" ({word[0]})" if word else "",
                                       by=f" by {words['by']}" if words.get("by") else "")
        return {"what": what, "label": says, "runs": runs}

    def para_model(self, xml: str, p: Node, rels: Mapping[str, str], segs: Optional[list[tuple]],
                   table_style: Optional[str] = None, cond: tuple[Node, ...] = ()) -> tuple[dict[str, Any], list[Node], list[dict[str, bool]], list[Optional[Node]], list[Kept]]:
        pprops = self.para_props(p, table_style, cond)
        runs: list[dict[str, Any]] = []
        nodes: list[Node] = []
        base: list[dict[str, bool]] = []
        wraps: list[Optional[Node]] = []
        keeps: list[Kept] = []
        if segs is None:
            for r in p.walk():
                if r.name == "w:r":
                    runs.append(self.display_run(xml, pprops, r, rels))
        else:
            for seg in segs:
                if seg[0] == "run":
                    r, wrap = seg[1], seg[2]
                    entry = self.display_run(xml, pprops, r, rels)
                    bp = self.run_props(pprops, r, direct=False)
                    entry["r"] = len(nodes)
                    if wrap is not None:
                        entry["link"] = self.link_targets.get(wrap.attrs.get("r:id", ""), "") or (
                            "#" + wrap.attrs["w:anchor"] if wrap.attrs.get("w:anchor") else "")
                    nodes.append(r)
                    wraps.append(wrap)
                    base.append({"b": bool(bp.get("b")), "i": bool(bp.get("i")), "u": bool(bp.get("u"))})
                    runs.append(entry)
                else:
                    _tag, group, what, words = seg
                    self.n_keep += 1
                    kid = f"k{self.n_keep}"
                    keeps.append(Kept(kid, group[0].start, group[-1].end))
                    runs.append({"keep": kid, **self.kept_model(xml, pprops, group, what, words, rels)})
        mark = self.run_props(pprops, None)
        ppr = p.kid("w:pPr")
        _w_rpr_props(ppr.kid("w:rPr") if ppr is not None else None, mark)
        model: dict[str, Any] = {"css": _para_css(pprops),
                                 "mark_css": _mark_css(mark, self.styles.fonts, not runs),
                                 "runs": runs}
        if segs is None:
            model["why"] = ("This paragraph ends a section of the document (its page layout), so it "
                            "is edited in Word." if ppr is not None and ppr.kid("w:sectPr") is not None else
                            "A field here runs on into another paragraph, so this paragraph is edited in Word.")
        lst = self.list_of(pprops)
        if lst:
            model["list"] = lst
        return model, nodes, base, wraps, keeps

    def picture(self, blip: Node, rels: Mapping[str, str], within: Node) -> Optional[dict[str, Any]]:
        src = _picture(self.z, rels.get(blip.attrs.get("r:embed", "")))
        if not src:
            return None
        w, h = self.extent(within)
        return {"src": src, "w": w, "h": h}

    @staticmethod
    def extent(within: Node) -> tuple[Optional[float], Optional[float]]:
        ext = next((n for n in within.walk() if n.name == "wp:extent"), None)
        if ext is None:
            return None, None
        try:
            return int(ext.attrs.get("cx", "0")) / EMU_PER_PT, int(ext.attrs.get("cy", "0")) / EMU_PER_PT
        except ValueError:
            return None, None

    def chart(self, within: Node, rels: Mapping[str, str]) -> Optional[dict[str, Any]]:
        ref = next((n for n in within.walk() if n.name == "c:chart"), None)
        target = rels.get(ref.attrs.get("r:id", "")) if ref is not None else None
        if not target or target not in self.z.namelist():
            return None
        cxml = self.z.read(target).decode("utf-8")
        got = look.read_chart(tree(cxml), lambda n: _text_of(cxml, n), self.theme)
        got["w"], got["h"] = self.extent(within)
        return got

    # -- tables, as their style and their own properties draw them

    def table(self, part: str, xml: str, tbl: Node, rels: Mapping[str, str], editable: bool) -> dict[str, Any]:
        tblpr = tbl.kid("w:tblPr")
        style = tblpr.find("w:tblStyle") if tblpr is not None else None
        tstyle = style.attrs.get("w:val") if style is not None else None
        chain = self.styles.chain(tstyle)
        look_ = look.table_look(tblpr.kid("w:tblLook") if tblpr is not None else None)
        edges: dict[str, str] = {}
        mar = {"top": 0.0, "bottom": 0.0, "left": 5.4, "right": 5.4}
        band = {"row": 1, "col": 1}
        for holder in [s.kid("w:tblPr") for s in chain] + [tblpr]:
            if holder is None:
                continue
            edges.update(look.w_borders(holder.kid("w:tblBorders")))
            _w_margins(holder.kid("w:tblCellMar"), mar)
            for k, tag in (("row", "w:tblStyleRowBandSize"), ("col", "w:tblStyleColBandSize")):
                v = holder.kid(tag)
                if v is not None and v.attrs.get("w:val", "").isdigit():
                    band[k] = max(1, int(v.attrs["w:val"]))
        grid = tbl.kid("w:tblGrid")
        widths = [int(g.attrs.get("w:w", "0")) / 20 for g in grid.kids("w:gridCol")] if grid is not None else []
        widths = [w for w in widths if w > 0] if all(w > 0 for w in widths) else []
        trs = [tr for tr in _rows_of(tbl)]
        header_rows = 0
        for tr in trs:
            trpr = tr.kid("w:trPr")
            if trpr is not None and trpr.kid("w:tblHeader") is not None and _flag(trpr.kid("w:tblHeader").attrs.get("w:val")):
                header_rows += 1
            else:
                break
        ncols = len(widths) or max((sum(_span(tc) for tc in _cells_of(tr)) for tr in trs), default=1)
        rows: list[dict[str, Any]] = []
        above: dict[int, dict[str, Any]] = {}       # grid column -> the cell a vertical merge continues
        for ri, tr in enumerate(trs):
            trpr = tr.kid("w:trPr")
            col = 0
            before = trpr.kid("w:gridBefore") if trpr is not None else None
            if before is not None and before.attrs.get("w:val", "").isdigit():
                col = int(before.attrs["w:val"])
            cells: list[dict[str, Any]] = []
            for tc in _cells_of(tr):
                tcpr = tc.kid("w:tcPr")
                span = _span(tc)
                vm = tcpr.kid("w:vMerge") if tcpr is not None else None
                if vm is not None and vm.attrs.get("w:val", "continue") != "restart" and col in above:
                    above[col]["rowspan"] = above[col].get("rowspan", 1) + 1
                    col += span
                    continue
                conds = look.cell_conditions(ri, col, len(trs), ncols, look_, header_rows, band["row"], band["col"])
                cond_nodes = tuple(n for c in conds for s in chain for n in s.kids("w:tblStylePr")
                                   if n.attrs.get("w:type") == c)
                fill = None
                cedges = {"top": edges.get("top") if ri == 0 else edges.get("insideH"),
                          "bottom": edges.get("bottom") if ri == len(trs) - 1 else edges.get("insideH"),
                          "left": edges.get("left") if col == 0 else edges.get("insideV"),
                          "right": edges.get("right") if col + span >= ncols else edges.get("insideV")}
                cmar = dict(mar)
                valign = None
                for holder in [s.kid("w:tcPr") for s in chain] + [n.kid("w:tcPr") for n in cond_nodes] + [tcpr]:
                    if holder is None:
                        continue
                    fill = look.w_shading(holder.kid("w:shd")) or fill
                    got = look.w_borders(holder.kid("w:tcBorders"))
                    for k in ("top", "bottom", "left", "right"):
                        if k in got:
                            cedges[k] = got[k]
                    _w_margins(holder.kid("w:tcMar"), cmar)
                    va = holder.kid("w:vAlign")
                    if va is not None:
                        valign = va.attrs.get("w:val")
                for n in cond_nodes:     # a conditional part's own table borders (its row's edges)
                    got = look.w_borders(n.find("w:tblPr", "w:tblBorders"))
                    for k in ("top", "bottom", "left", "right"):
                        if k in got:
                            cedges[k] = got[k]
                css = [f"border-{k}:{v}" for k, v in cedges.items() if v]
                css.append("padding:" + " ".join(f"{_px(cmar[k])}pt" for k in ("top", "right", "bottom", "left")))
                if fill:
                    css.append(f"background-color:{fill}")
                if valign in ("center", "bottom"):
                    css.append(f"vertical-align:{'middle' if valign == 'center' else 'bottom'}")
                cell: dict[str, Any] = {"flow": self.flow(part, xml, tc, rels, editable, tstyle, cond_nodes),
                                        "css": ";".join(css)}
                if span > 1:
                    cell["span"] = span
                if vm is not None:
                    for c in range(col, col + span):
                        above[c] = cell
                else:
                    for c in range(col, col + span):
                        above.pop(c, None)
                cells.append(cell)
                col += span
            row: dict[str, Any] = {"cells": cells}
            height = trpr.kid("w:trHeight") if trpr is not None else None
            if height is not None and height.attrs.get("w:val", "").isdigit():
                row["css"] = f"height:{_px(int(height.attrs['w:val']) / 20)}pt"   # a row's height is at least this
            rows.append(row)
        tcss = []
        jc = tblpr.kid("w:jc") if tblpr is not None else None
        if jc is not None and jc.attrs.get("w:val") in ("center", "right", "end"):
            tcss.append("margin-left:auto;margin-right:auto" if jc.attrs["w:val"] == "center" else "margin-left:auto")
        ind = tblpr.kid("w:tblInd") if tblpr is not None else None
        if ind is not None and ind.attrs.get("w:type", "dxa") == "dxa" and ind.attrs.get("w:w", "").lstrip("-").isdigit():
            tcss.append(f"margin-left:{_px(int(ind.attrs['w:w']) / 20)}pt")
        out: dict[str, Any] = {"t": "table", "rows": rows, "css": ";".join(tcss)}
        if widths:
            out["widths"] = widths
        return out

    # -- a part's flow: boxes of editable paragraphs, read-only paragraphs, tables

    def flow(self, part: str, xml: str, parent: Node, rels: Mapping[str, str], editable: bool,
             table_style: Optional[str] = None, cond: tuple[Node, ...] = ()) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        box: Optional[Box] = None
        box_model: Optional[dict[str, Any]] = None
        for c in parent.children:
            segs = self.segments(c) if c.name == "w:p" and editable else None
            if c.name == "w:p" and segs is not None:
                if box is None:
                    self.n_box += 1
                    box = Box(f"b{self.n_box}", part, [])
                    box_model = {"t": "box", "id": box.bid, "paras": []}
                    out.append(box_model)
                    self.op.boxes[box.bid] = box
                self.n_para += 1
                model, nodes, base, wraps, keeps = self.para_model(xml, c, rels, segs, table_style, cond)
                model["id"] = f"p{self.n_para}"
                box.add(Para(model["id"], part, c, nodes, model, base, wraps, keeps,
                             marks=self.anchored_marks(c, wraps, keeps)))
                assert box_model is not None
                box_model["paras"].append(model)
                continue
            box, box_model = None, None
            if c.name == "w:p":
                model, _n, _b, _w, _k = self.para_model(xml, c, rels, None, table_style, cond)
                if not editable:
                    model.pop("why", None)
                out.append({"t": "fixed", "para": model})
            elif c.name == "w:tbl":
                out.append(self.table(part, xml, c, rels, editable))
            elif c.name == "w:sdt":
                content = c.kid("w:sdtContent")
                if content is not None:
                    out.extend(self.flow(part, xml, content, rels, False, table_style, cond))
        return out

    def open(self, data: bytes) -> Opened:
        z = self.z
        part = "word/document.xml"
        xml = z.read(part).decode("utf-8")
        if not _declares(xml, "w", W_NS):
            raise EditRefused("unreadable", "This Word file is not written in the form this editor saves.")
        self.op.parts[part] = xml
        root = tree(xml)
        body = root.find("w:document", "w:body")
        if body is None:
            raise EditRefused("unreadable", "This Word file has no body.")
        rels = _rels(z, part)
        page: dict[str, Any] = {}
        sect = body.kid("w:sectPr")
        if sect is not None:
            pg, mar = sect.kid("w:pgSz"), sect.kid("w:pgMar")
            if pg is not None and (pg.attrs.get("w:w") or "").isdigit():
                page["width"] = int(pg.attrs["w:w"]) / 20
            if mar is not None:
                for k in ("left", "right", "top", "bottom"):
                    v = mar.attrs.get(f"w:{k}")
                    if v and v.lstrip("-").isdigit():
                        page[k] = int(v) / 20
        regions: list[tuple[str, str, str, Node]] = []
        if sect is not None:
            for ref_name, slot in (("w:headerReference", "header"), ("w:footerReference", "footer")):
                ref = next((r for r in sect.kids(ref_name) if r.attrs.get("w:type", "default") == "default"), None)
                target = rels.get(ref.attrs.get("r:id", "")) if ref is not None else None
                if target and target in z.namelist():
                    hxml = z.read(target).decode("utf-8")
                    hroot = tree(hxml)
                    top = hroot.children[0] if hroot.children else None
                    if top is not None:
                        regions.append((slot, target, hxml, top))
        # the header first, then the body, then the footer: the order the editor shows them
        def region(slot: str) -> list[dict[str, Any]]:
            for name, target, hxml, top in regions:
                if name == slot:
                    self.op.parts[target] = hxml
                    self.link_targets = _external_rels(z, target)
                    return self.flow(target, hxml, top, _rels(z, target), True)
            return []
        header = region("header")
        self.link_targets = _external_rels(z, part)
        body_flow = self.flow(part, xml, body, rels, True)
        footer = region("footer")
        self.op.model = {"kind": "docx", "page": page, "header": header, "footer": footer,
                         "body": body_flow, "fonts": self.styles.fonts}
        return self.op

    # -- writing a paragraph

    def write_rpr(self, xml: str, r: Optional[Node], want: Mapping[str, bool], base: Mapping[str, bool]) -> str:
        """The run's own properties with bold, italic and underline set to ``want`` (each one
        that matches what its styles give alone is left to them)."""
        rpr = r.kid("w:rPr") if r is not None else None
        keep: list[tuple[str, str]] = []
        if rpr is not None:
            for c in rpr.children:
                if c.name in ("w:b", "w:i", "w:u"):
                    continue
                keep.append((c.name, xml[c.start:c.end]))
        for flag, tag in (("b", "w:b"), ("i", "w:i"), ("u", "w:u")):
            if bool(want.get(flag)) == bool(base.get(flag)):
                continue
            if tag == "w:u":
                keep.append((tag, '<w:u w:val="single"/>' if want.get(flag) else '<w:u w:val="none"/>'))
            else:
                keep.append((tag, f"<{tag}/>" if want.get(flag) else f'<{tag} w:val="0"/>'))
        if not keep:
            return ""
        order = {n: i for i, n in enumerate(RPR_ORDER)}
        keep.sort(key=lambda kv: order.get(kv[0][2:], len(order)))
        open_tag = xml[rpr.start:rpr.istart] if rpr is not None and rpr.iend > rpr.istart else "<w:rPr>"
        return open_tag + "".join(x for _n, x in keep) + "</w:rPr>"

    @staticmethod
    def write_text(text: str) -> str:
        out = []
        for i, line in enumerate(text.split("\n")):
            if i:
                out.append("<w:br/>")
            for j, piece in enumerate(line.split("\t")):
                if j:
                    out.append("<w:tab/>")
                if piece:
                    out.append(f'<w:t xml:space="preserve">{_esc(piece)}</w:t>')
        return "".join(out)

    def write_para(self, xml: str, box: Box, src: Para, runs: list[Mapping[str, Any]], new: bool) -> str:
        p = src.node
        ppr = p.kid("w:pPr")
        head = "<w:p>" if new else xml[p.start:p.istart] if p.iend > p.istart else "<w:p>"
        out = [head]
        if ppr is not None:
            text = xml[ppr.start:ppr.end]
            if new:
                sect = ppr.kid("w:sectPr")
                if sect is not None:
                    text = xml[ppr.start:sect.start] + xml[sect.end:ppr.end]
            out.append(text)
        def marks_before(anchor: tuple) -> None:
            for m in box.anchors.get(anchor, []):
                # in its own paragraph, or wherever its run went when that paragraph was joined away
                mine = not new and box.owner[m.start] == src.pid
                if m.start not in box.done and (mine or box.owner[m.start] not in box.listed):
                    box.done.add(m.start)
                    out.append(xml[m.start:m.end])
        wrap_open: Optional[Node] = None
        for r in runs:
            if "keep" in r:
                if wrap_open is not None:
                    out.append("</w:hyperlink>")
                    wrap_open = None
                marks_before(("k", r["keep"]))
                k = box.keeps[r["keep"]]
                out.append(xml[k.start:k.end])
                continue
            idx = r.get("r")
            if isinstance(idx, int):
                owner, local = box.runs[idx]
                node, base, wrap = owner.runs[local], owner.base[local], owner.wraps[local]
            elif src.runs:
                node, base, wrap = src.runs[-1], src.base[-1], None
            else:
                node, base, wrap = None, {}, None
            if wrap is not wrap_open and wrap_open is not None:
                out.append("</w:hyperlink>")
                wrap_open = None
            if isinstance(idx, int):
                marks_before(("r", node.start))
            body = self.write_text(str(r.get("text") or ""))
            if not body:
                continue
            if wrap is not wrap_open:
                if wrap is not None:
                    out.append(xml[wrap.start:wrap.istart])
                wrap_open = wrap
            if node is not None:
                rpr = self.write_rpr(xml, node, r, base)
            else:
                # a run in a paragraph that had none: the paragraph mark's own properties, and
                # bold, italic or underline only where set (its style gives the rest)
                mark = ppr.kid("w:rPr") if ppr is not None else None
                kept = [xml[c.start:c.end] for c in (mark.children if mark is not None else [])
                        if c.name not in ("w:ins", "w:del", "w:moveFrom", "w:moveTo", "w:rPrChange")]
                pprops = self.para_props(p)
                styled = self.run_props(pprops, None)
                flags = [f"<{t}/>" for f, t in (("b", "w:b"), ("i", "w:i")) if r.get(f) and not styled.get(f)]
                if r.get("u") and not styled.get("u"):
                    flags.append('<w:u w:val="single"/>')
                parts = [x for x in kept if not re.match(r"<w:(b|i|u)[\s/>]", x)] + flags
                order = {n: i for i, n in enumerate(RPR_ORDER)}
                parts.sort(key=lambda x: order.get(re.match(r"<w:([A-Za-z]+)", x).group(1), len(order)))  # type: ignore[union-attr]
                rpr = "<w:rPr>" + "".join(parts) + "</w:rPr>" if parts else ""
            out.append("<w:r>" + rpr + body + "</w:r>")
        if wrap_open is not None:
            out.append("</w:hyperlink>")
        if not new:
            # this paragraph's marks whose place went (their run was deleted): at its end
            for m, _anchor in src.marks:
                if m.start not in box.done:
                    box.done.add(m.start)
                    out.append(xml[m.start:m.end])
        out.append("</w:p>")
        return "".join(out)


def _w_margins(holder: Optional[Node], into: dict[str, float]) -> None:
    """Cell margins (``w:tblCellMar`` / ``w:tcMar``) in points, the ones the holder sets."""
    if holder is None:
        return
    for c in holder.children:
        edge = c.name.split(":", 1)[-1]
        edge = {"start": "left", "end": "right"}.get(edge, edge)
        w = c.attrs.get("w:w", "")
        if edge in into and c.attrs.get("w:type", "dxa") == "dxa" and w.lstrip("-").isdigit():
            into[edge] = int(w) / 20


def _rows_of(tbl: Node) -> list[Node]:
    out = []
    for c in tbl.children:
        if c.name == "w:tr":
            out.append(c)
        elif c.name == "w:sdt" and c.kid("w:sdtContent") is not None:
            out += _rows_of(c.kid("w:sdtContent"))   # type: ignore[arg-type]
    return out


def _cells_of(tr: Node) -> list[Node]:
    out = []
    for c in tr.children:
        if c.name == "w:tc":
            out.append(c)
        elif c.name == "w:sdt" and c.kid("w:sdtContent") is not None:
            out += _cells_of(c.kid("w:sdtContent"))   # type: ignore[arg-type]
    return out


def _span(tc: Node) -> int:
    g = tc.find("w:tcPr", "w:gridSpan")
    v = g.attrs.get("w:val", "") if g is not None else ""
    return max(1, int(v)) if v.isdigit() else 1


def _external_rels(z: zipfile.ZipFile, part: str) -> dict[str, str]:
    """A part's external relationships (a link's address): id -> target."""
    base, leaf = posixpath.split(part)
    name = posixpath.join(base, "_rels", leaf + ".rels")
    if name not in z.namelist():
        return {}
    xml = z.read(name).decode("utf-8")
    return {n.attrs.get("Id", ""): n.attrs.get("Target", "") for n in tree(xml).walk()
            if n.name.endswith("Relationship") and n.attrs.get("TargetMode") == "External"}


# ------------------------------------------------------------------- PowerPoint

_PPT_DEFAULT_PT = 18.0
_INSETS = (91440, 45720, 91440, 45720)          # a text body's default insets: left, top, right, bottom
_CELL_MARGINS = (91440, 45720, 91440, 45720)    # a table cell's default margins, the same order
_FRAME_KINDS = {"diagram": "a SmartArt diagram", "ole": "an embedded object", "chart": "a chart",
                "table": "a table"}

XF = Callable[[tuple[int, int, int, int]], tuple[float, float, float, float]]
_PT = re.compile(r"(font-size|line-height|margin-top|margin-bottom):([\d.]+)pt")


def _fit_css(css: str) -> str:
    """A slide text's sizes relative to its shape's fit factor (``--de-fs``, 1 unless the shape
    shrinks its text to fit, which the editor measures as PowerPoint does)."""
    return _PT.sub(lambda m: f"{m.group(1)}:calc({m.group(2)}pt * var(--de-fs, 1))", css)


class _Slides:
    def __init__(self, z: zipfile.ZipFile) -> None:
        self.z = z
        self.op = Opened(model={})
        self.n_para = self.n_box = self.n_keep = 0
        self.parsed: dict[str, tuple[str, Node]] = {}
        self.themes: dict[str, look.Theme] = {}

    def part(self, name: str) -> tuple[str, Node]:
        if name not in self.parsed:
            xml = self.z.read(name).decode("utf-8")
            self.parsed[name] = (xml, tree(xml))
        return self.parsed[name]

    # -- where a slide's layout, master and theme are

    def layout_of(self, part: str) -> Optional[str]:
        if "slideLayouts/" in part:
            return part
        return next((t for t in _rels(self.z, part).values() if "slideLayouts/" in t), None)

    def master_of(self, part: str) -> Optional[str]:
        if "slideMasters/" in part:
            return part
        layout = self.layout_of(part)
        return next((t for t in _rels(self.z, layout).values() if "slideMasters/" in t), None) if layout else None

    def theme_of(self, part: str) -> Optional[look.Theme]:
        master = self.master_of(part)
        if not master:
            return None
        if master not in self.themes:
            target = next((t for t in _rels(self.z, master).values() if "theme/" in t), None)
            theme = look.Theme.read(self.part(target)[1]) if target and target in self.z.namelist() else look.Theme({})
            cmap = self.part(master)[1].find("p:sldMaster", "p:clrMap")
            if cmap is not None:
                theme.cmap.update(cmap.attrs)
            self.themes[master] = theme
        return self.themes[master]

    @staticmethod
    def ph_of(sp: Node) -> Optional[Node]:
        for path in (("p:nvSpPr", "p:nvPr", "p:ph"), ("p:nvPicPr", "p:nvPr", "p:ph"),
                     ("p:nvGraphicFramePr", "p:nvPr", "p:ph")):
            got = sp.find(*path)
            if got is not None:
                return got
        return None

    @staticmethod
    def xfrm(sp: Node) -> Optional[tuple[int, int, int, int]]:
        x = sp.find("p:spPr", "a:xfrm") or sp.find("p:xfrm") or sp.find("p:grpSpPr", "a:xfrm")
        if x is None:
            return None
        off, ext = x.kid("a:off"), x.kid("a:ext")
        try:
            return (int(off.attrs["x"]), int(off.attrs["y"]), int(ext.attrs["cx"]), int(ext.attrs["cy"]))  # type: ignore[union-attr]
        except (KeyError, ValueError, AttributeError):
            return None

    def matching(self, part: str, ph: Node) -> Optional[Node]:
        """The shape of ``part`` (a layout or master) for placeholder ``ph``: same idx, else same type."""
        _xml, root = self.part(part)
        tree_ = root.find("p:sldLayout", "p:cSld", "p:spTree") or root.find("p:sldMaster", "p:cSld", "p:spTree")
        if tree_ is None:
            return None
        idx, typ = ph.attrs.get("idx"), ph.attrs.get("type", "body")
        cands = [s for s in tree_.children if s.name == "p:sp" and self.ph_of(s) is not None]
        for s in cands:
            if idx is not None and self.ph_of(s).attrs.get("idx") == idx:  # type: ignore[union-attr]
                return s
        for s in cands:
            t = self.ph_of(s).attrs.get("type", "body")  # type: ignore[union-attr]
            if t == typ or (typ == "ctrTitle" and t == "title") or (typ == "subTitle" and t == "body"):
                return s
        return None

    # -- text

    def lvl_props(self, xml: str, lst: Optional[Node], lvl: int, into: dict[str, Any], theme: Optional[look.Theme]) -> None:
        if lst is None:
            return
        node = lst.kid(f"a:lvl{lvl + 1}pPr")
        if node is None:
            return
        self.ppr_props(node, into)
        d = node.kid("a:defRPr")
        if d is not None:
            self.rpr_props(xml, d, into, theme)

    @staticmethod
    def ppr_props(ppr: Optional[Node], into: dict[str, Any]) -> None:
        """A paragraph's alignment, bullet, spacing and line spacing (``a:pPr`` or a level's)."""
        if ppr is None:
            return
        if ppr.attrs.get("algn"):
            into["align"] = ppr.attrs["algn"]
        if ppr.kid("a:buNone") is not None:
            into["bullet"] = None
        elif ppr.kid("a:buChar") is not None:
            into["bullet"] = "bullet"
        elif ppr.kid("a:buAutoNum") is not None:
            into["bullet"] = "number"
        for tag, key in (("a:spcBef", "before"), ("a:spcAft", "after"), ("a:lnSpc", "line")):
            holder = ppr.kid(tag)
            if holder is None:
                continue
            pts, pct = holder.kid("a:spcPts"), holder.kid("a:spcPct")
            if pts is not None and pts.attrs.get("val", "").isdigit():
                into[key] = ("pt", int(pts.attrs["val"]) / 100)
            elif pct is not None and pct.attrs.get("val", "").isdigit():
                into[key] = ("pct", int(pct.attrs["val"]) / 100000)

    def rpr_props(self, xml: str, rpr: Optional[Node], into: dict[str, Any], theme: Optional[look.Theme]) -> None:
        if rpr is None:
            return
        a = rpr.attrs
        if a.get("sz", "").isdigit():
            into["size"] = int(a["sz"]) / 100
        for k in ("b", "i"):
            if k in a:
                into[k] = _flag(a[k])
        if "u" in a:
            into["u"] = a["u"] != "none"
        if a.get("cap") == "all":
            into["caps"] = True
        if a.get("strike") in ("sngStrike", "dblStrike"):
            into["strike"] = True
        col = look.color(rpr.kid("a:solidFill"), theme)
        if col is not None:
            into["color"] = col
        lat = rpr.kid("a:latin")
        if lat is not None and lat.attrs.get("typeface") and not lat.attrs["typeface"].startswith("+"):
            into["font"] = lat.attrs["typeface"]

    def inherited(self, part: str, sp: Node, lvl: int, body: Optional[Node], theme: Optional[look.Theme]) -> dict[str, Any]:
        """What a shape's (or table cell's) text gets from its master's text styles, its layout
        and master placeholder, the shape's style and its own list style, before its runs'
        own properties."""
        props: dict[str, Any] = {"size": _PPT_DEFAULT_PT}
        ph = self.ph_of(sp)
        layout = self.layout_of(part) if "slideMasters/" not in part else None
        master = self.master_of(part)
        if master:
            mxml, mroot = self.part(master)
            styles = mroot.find("p:sldMaster", "p:txStyles")
            typ = ph.attrs.get("type", "body") if ph is not None else None
            which = ("p:titleStyle" if typ in ("title", "ctrTitle") else
                     "p:bodyStyle" if typ is not None else "p:otherStyle")
            self.lvl_props(mxml, styles.kid(which) if styles is not None else None, lvl, props, theme)
        for holder in (master, layout):
            if holder and holder != part and ph is not None:
                pxml, _root = self.part(holder)
                match = self.matching(holder, ph)
                if match is not None:
                    self.lvl_props(pxml, match.find("p:txBody", "a:lstStyle"), lvl, props, theme)
        font_ref = sp.find("p:style", "a:fontRef")
        col = look.color(font_ref, theme) if font_ref is not None else None
        if col is not None:
            props["color"] = col
        sxml, _root = self.part(part)
        self.lvl_props(sxml, body.kid("a:lstStyle") if body is not None else None, lvl, props, theme)
        return props

    def place(self, part: str, sp: Node) -> Optional[tuple[int, int, int, int]]:
        got = self.xfrm(sp)
        if got is not None:
            return got
        ph = self.ph_of(sp)
        if ph is None:
            return None
        for holder in (self.layout_of(part), self.master_of(part)):
            if holder and holder != part:
                match = self.matching(holder, ph)
                if match is not None and self.xfrm(match) is not None:
                    return self.xfrm(match)
        return None

    def para_model(self, part: str, xml: str, sp: Node, body: Node, p: Node, editable: bool, scale: float,
                   theme: Optional[look.Theme]) -> tuple[dict[str, Any], list[Node], list[dict[str, bool]], list[Kept]]:
        ppr = p.kid("a:pPr")
        lvl = int(ppr.attrs.get("lvl", "0")) if ppr is not None and ppr.attrs.get("lvl", "0").isdigit() else 0
        inh = self.inherited(part, sp, lvl, body, theme)
        pprops = dict(inh)
        self.ppr_props(ppr, pprops)
        runs: list[dict[str, Any]] = []
        nodes: list[Node] = []
        base: list[dict[str, bool]] = []
        keeps: list[Kept] = []

        def look_of(c: Node) -> dict[str, Any]:
            props = dict(inh)
            self.rpr_props(xml, c.kid("a:rPr"), props, theme)
            if props.get("size"):
                props["size"] = props["size"] * scale
            t = c.kid("a:t")
            return {"text": _text_of(xml, t) if t is not None else "", "b": bool(props.get("b")),
                    "i": bool(props.get("i")), "u": bool(props.get("u")), "css": _fit_css(_run_css(props, {}))}

        for c in p.children:
            if c.name in ("a:pPr", "a:endParaRPr"):
                continue
            if c.name == "a:br":
                if runs and "r" in runs[-1]:
                    runs[-1]["text"] += "\n"
                elif editable:
                    # a break with no run of its own before it: kept where it is
                    self.n_keep += 1
                    keeps.append(Kept(f"k{self.n_keep}", c.start, c.end))
                    runs.append({"keep": f"k{self.n_keep}", "what": "break", "label": "A line break.", "runs": [{"text": "\n", "b": False, "i": False, "u": False, "css": ""}]})
                continue
            if c.name == "a:r" and all(k.name in A_RUN_TEXT for k in c.children):
                entry = look_of(c)
                if editable:
                    entry["r"] = len(nodes)
                    nodes.append(c)
                    base.append({"b": bool(inh.get("b")), "i": bool(inh.get("i")), "u": bool(inh.get("u"))})
                runs.append(entry)
                continue
            shown = look_of(c) if c.name in ("a:fld", "a:r") else {"text": "", "b": False, "i": False, "u": False, "css": ""}
            if not editable:
                runs.append(shown)
                continue
            self.n_keep += 1
            kid = f"k{self.n_keep}"
            keeps.append(Kept(kid, c.start, c.end))
            if c.name == "a:fld":
                what, says = "field", f"A field PowerPoint fills in ({c.attrs.get('type', 'field')}); it is kept as it is."
            else:
                what, says = "kept", _KEPT_SAYS["kept"]
            runs.append({"keep": kid, "what": what, "label": says, "runs": [shown] if shown["text"] else []})
        align = pprops.get("align")
        css = [{"l": "", "ctr": "text-align:center", "r": "text-align:right", "just": "text-align:justify",
                "dist": "text-align:justify"}.get(align or "", "")]
        for key, prop in (("before", "margin-top"), ("after", "margin-bottom")):
            v = pprops.get(key)
            if v and v[0] == "pt":
                css.append(f"{prop}:{_px(v[1] * scale)}pt")
            elif v and v[0] == "pct":
                css.append(f"{prop}:{_px(v[1] * (inh.get('size') or _PPT_DEFAULT_PT) * scale)}pt")
        line = pprops.get("line")
        if line:
            css.append(f"line-height:{_px(line[1] * 1.2)}" if line[0] == "pct" else f"line-height:{_px(line[1] * scale)}pt")
        mark = dict(inh)
        self.rpr_props(xml, p.kid("a:endParaRPr"), mark, theme)
        if mark.get("size"):
            mark["size"] = mark["size"] * scale
        model: dict[str, Any] = {"css": _fit_css(";".join(x for x in css if x)),
                                 "mark_css": _fit_css(_mark_css(mark, {}, not runs)), "runs": runs}
        if pprops.get("bullet"):
            model["list"] = {"kind": pprops["bullet"], "id": f"{sp.start}", "level": lvl}
        return model, nodes, base, keeps

    def text_flow(self, part: str, xml: str, sp: Node, body: Optional[Node], editable: bool, scale: float,
                  theme: Optional[look.Theme]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        box: Optional[Box] = None
        box_model: Optional[dict[str, Any]] = None
        for p in body.kids("a:p") if body is not None else []:
            if editable:
                if box is None:
                    self.n_box += 1
                    box = Box(f"b{self.n_box}", part, [])
                    box_model = {"t": "box", "id": box.bid, "paras": []}
                    out.append(box_model)
                    self.op.boxes[box.bid] = box
                self.n_para += 1
                model, nodes, base, keeps = self.para_model(part, xml, sp, body, p, True, scale, theme)  # type: ignore[arg-type]
                model["id"] = f"p{self.n_para}"
                box.add(Para(model["id"], part, p, nodes, model, base, [None] * len(nodes), keeps, pptx=True))
                assert box_model is not None
                box_model["paras"].append(model)
            else:
                model, _n, _b, _k = self.para_model(part, xml, sp, body, p, False, scale, theme)  # type: ignore[arg-type]
                if any(r.get("text") for r in model["runs"]):
                    out.append({"t": "fixed", "para": model})
        return out

    # -- shapes, tables, charts, pictures: each where the slide puts it

    def shape_css(self, sp: Node, place: tuple[int, int, int, int], theme: Optional[look.Theme]) -> tuple[list[str], Optional[str]]:
        """A shape's fill, outline, outline shape and turn as CSS, and what of it is not drawn
        (an outline shape drawn as its rectangle)."""
        sppr = sp.kid("p:spPr")
        style = sp.kid("p:style")
        css: list[str] = []
        fill: Optional[str] = None
        if sppr is not None and sppr.kid("a:noFill") is None:
            fill = look.color(sppr.kid("a:solidFill"), theme)
            grad = sppr.kid("a:gradFill")
            if fill is None and grad is not None:
                stops = [(int(gs.attrs.get("pos", "0")) / 1000, look.color(gs, theme)) for gs in grad.walk() if gs.name == "a:gs"]
                stops = [(pos, c) for pos, c in stops if c]
                if stops:
                    lin = grad.kid("a:lin")
                    ang = int(lin.attrs.get("ang", "0")) / 60000 + 90 if lin is not None and lin.attrs.get("ang", "").isdigit() else 180
                    css.append(f"background:linear-gradient({_px(ang)}deg,{','.join(f'{c} {_px(pos)}%' for pos, c in stops)})")
            if fill is None and grad is None and style is not None and sppr.kid("a:solidFill") is None and sppr.kid("a:pattFill") is None:
                ref = style.kid("a:fillRef")
                if ref is not None and ref.attrs.get("idx", "0") not in ("0", ""):
                    fill = look.color(ref, theme)
        if fill:
            css.append(f"background-color:{fill}")
        line = look.line_css(sppr.kid("a:ln") if sppr is not None else None, theme)
        if line is None and style is not None:
            ref = style.kid("a:lnRef")
            if ref is not None and ref.attrs.get("idx", "0") not in ("0", "") and (sppr is None or sppr.kid("a:ln") is None):
                col = look.color(ref, theme)
                line = f"0.75pt solid {col}" if col else None
        if line and line != "none":
            css.append(f"border:{line}")
        geom = sppr.find("a:prstGeom") if sppr is not None else None
        shape_css, drawn = look.shape_outline_css(geom, place[2], place[3])
        if shape_css:
            css.append(shape_css)
        x = sppr.find("a:xfrm") if sppr is not None else None
        rot = x.attrs.get("rot", "") if x is not None else ""
        if rot.lstrip("-").isdigit() and int(rot) % 21600000:
            css.append(f"transform:rotate({_px(int(rot) / 60000)}deg)")
        undrawn = None
        if not drawn and (fill or (line and line != "none")):
            undrawn = f"a {geom.attrs.get('prst', 'custom') if geom is not None else 'custom'} shape (drawn as a box)"
        elif sppr is not None and sppr.kid("a:custGeom") is not None and (fill or (line and line != "none")):
            undrawn = "a freeform shape (drawn as a box)"
        return css, undrawn

    def table_model(self, part: str, xml: str, frame: Node, tbl: Node, editable: bool, theme: Optional[look.Theme]) -> dict[str, Any]:
        grid = tbl.kid("a:tblGrid")
        widths = [int(g.attrs.get("w", "0")) / EMU_PER_PT for g in grid.kids("a:gridCol")] if grid is not None else []
        rows = []
        for tr in tbl.kids("a:tr"):
            cells = []
            for tc in tr.kids("a:tc"):
                if _flag(tc.attrs.get("hMerge", "0")) or _flag(tc.attrs.get("vMerge", "0")):
                    continue
                pr = tc.kid("a:tcPr")
                css: list[str] = []
                fill = look.color(pr.kid("a:solidFill"), theme) if pr is not None else None
                if fill:
                    css.append(f"background-color:{fill}")
                for tag, edge in (("a:lnL", "left"), ("a:lnR", "right"), ("a:lnT", "top"), ("a:lnB", "bottom")):
                    got = look.line_css(pr.kid(tag) if pr is not None else None, theme)
                    if got:
                        css.append(f"border-{edge}:{got}")
                mar = []
                for key, default in zip(("marT", "marR", "marB", "marL"), (_CELL_MARGINS[1], _CELL_MARGINS[2], _CELL_MARGINS[3], _CELL_MARGINS[0])):
                    v = pr.attrs.get(key, "") if pr is not None else ""
                    mar.append(int(v) / EMU_PER_PT if v.isdigit() else default / EMU_PER_PT)
                css.append("padding:" + " ".join(f"{_px(m)}pt" for m in mar))
                anchor = pr.attrs.get("anchor") if pr is not None else None
                if anchor in ("ctr", "b"):
                    css.append(f"vertical-align:{'middle' if anchor == 'ctr' else 'bottom'}")
                body = tc.kid("a:txBody")
                cell: dict[str, Any] = {"flow": self.text_flow(part, xml, frame, body, editable, 1.0, theme), "css": ";".join(css)}
                for attr, key in (("gridSpan", "span"), ("rowSpan", "rowspan")):
                    v = tc.attrs.get(attr, "")
                    if v.isdigit() and int(v) > 1:
                        cell[key] = int(v)
                cells.append(cell)
            row: dict[str, Any] = {"cells": cells}
            h = tr.attrs.get("h", "")
            if h.isdigit():
                row["css"] = f"height:{_px(int(h) / EMU_PER_PT)}pt"
            rows.append(row)
        return {"t": "table", "rows": rows, "widths": widths, "css": "width:100%"}

    def items(self, part: str, xml: str, holder: Node, xf: XF, editable: bool, theme: Optional[look.Theme],
              size: tuple[int, int], kept: list[str], decor: bool = False) -> list[dict[str, Any]]:
        """Every shape, table, chart, picture and line of ``holder`` (a shape tree or a group)
        in drawing order, placed on the slide through ``xf`` (a group maps its children's
        coordinates); what is not drawn is said in ``kept``."""
        out: list[dict[str, Any]] = []
        rels = _rels(self.z, part)
        w_slide, h_slide = size

        def frac(b: tuple[float, float, float, float]) -> dict[str, float]:
            return {"x": b[0] / w_slide, "y": b[1] / h_slide, "w": b[2] / w_slide, "h": b[3] / h_slide}

        for sp in holder.children:
            if sp.name == "mc:AlternateContent":
                fb = sp.kid("mc:Fallback")
                if fb is not None:
                    out += self.items(part, xml, fb, xf, editable, theme, size, kept, decor)
                else:
                    kept.append("an item this editor does not draw")
                continue
            if decor and self.ph_of(sp) is not None:
                continue                        # a layout's or master's placeholder: the slide's own
            if sp.name == "p:grpSp":
                gx = sp.find("p:grpSpPr", "a:xfrm")
                if gx is None or gx.kid("a:chOff") is None or gx.kid("a:chExt") is None:
                    out += self.items(part, xml, sp, xf, editable, theme, size, kept, decor)
                    continue
                try:
                    ox, oy = int(gx.kid("a:off").attrs["x"]), int(gx.kid("a:off").attrs["y"])        # type: ignore[union-attr]
                    ex, ey = int(gx.kid("a:ext").attrs["cx"]), int(gx.kid("a:ext").attrs["cy"])      # type: ignore[union-attr]
                    cx, cy = int(gx.kid("a:chOff").attrs["x"]), int(gx.kid("a:chOff").attrs["y"])    # type: ignore[union-attr]
                    cw, ch = int(gx.kid("a:chExt").attrs["cx"]), int(gx.kid("a:chExt").attrs["cy"])  # type: ignore[union-attr]
                except (KeyError, ValueError, AttributeError):
                    kept.append("a group whose place is not readable")
                    continue
                sx, sy = (ex / cw if cw else 1.0), (ey / ch if ch else 1.0)

                def inner(b: tuple[int, int, int, int], parent: XF = xf, ox=ox, oy=oy, cx=cx, cy=cy, sx=sx, sy=sy) -> tuple[float, float, float, float]:
                    return parent((round(ox + (b[0] - cx) * sx), round(oy + (b[1] - cy) * sy), round(b[2] * sx), round(b[3] * sy)))
                out += self.items(part, xml, sp, inner, editable, theme, size, kept, decor)
                continue
            if sp.name == "p:sp":
                place = self.place(part, sp)
                body = sp.kid("p:txBody")
                if place is None:
                    if body is not None and "".join(_text_of(xml, t) for t in body.walk() if t.name == "a:t").strip():
                        kept.append("a text box with no place of its own")
                    continue
                box = xf(place)
                bpr = body.kid("a:bodyPr") if body is not None else None
                fit = bpr.find("a:normAutofit") if bpr is not None else None
                scale = int(fit.attrs["fontScale"]) / 100000 if fit is not None and fit.attrs.get("fontScale", "").isdigit() else 1.0
                flow = self.text_flow(part, xml, sp, body, editable and not decor, scale, theme) if body is not None else []
                css, undrawn = self.shape_css(sp, place, theme)
                if undrawn:
                    kept.append(undrawn)
                if not flow and not css:
                    continue
                if body is not None:
                    insets = []
                    for key, default in zip(("tIns", "rIns", "bIns", "lIns"), (_INSETS[1], _INSETS[2], _INSETS[3], _INSETS[0])):
                        v = bpr.attrs.get(key, "") if bpr is not None else ""
                        insets.append(int(v) / EMU_PER_PT if v.isdigit() else default / EMU_PER_PT)
                    css.append("padding:" + " ".join(f"{_px(i)}pt" for i in insets))
                if bpr is not None and bpr.attrs.get("wrap") == "none":
                    css.append("white-space:pre")
                anchor = (bpr.attrs.get("anchor") if bpr is not None else None) or "t"
                item: dict[str, Any] = {"kind": "text", **frac(box), "anchor": anchor, "css": ";".join(css), "flow": flow}
                if fit is not None:
                    item["fit"] = True      # the file asks for its text shrunk to fit the shape
                out.append(item)
            elif sp.name == "p:pic":
                place = self.place(part, sp)
                blip = next((n for n in sp.walk() if n.name == "a:blip"), None)
                src = _picture(self.z, rels.get(blip.attrs.get("r:embed", ""))) if blip is not None else None
                if place is None or not src:
                    kept.append("a picture this editor cannot show")
                    continue
                out.append({"kind": "picture", **frac(xf(place)), "src": src})
            elif sp.name == "p:graphicFrame":
                place = self.xfrm(sp) or self.place(part, sp)
                data = sp.find("a:graphic", "a:graphicData")
                uri = data.attrs.get("uri", "") if data is not None else ""
                what = uri.rsplit("/", 1)[-1]
                if place is None or data is None:
                    kept.append(_FRAME_KINDS.get(what, "an item") + " with no place of its own")
                    continue
                spot = frac(xf(place))
                tbl = data.kid("a:tbl")
                ref = data.kid("c:chart")
                if what == "table" and tbl is not None:
                    out.append({"kind": "table", **spot, "table": self.table_model(part, xml, sp, tbl, editable and not decor, theme)})
                elif what == "chart" and ref is not None:
                    target = rels.get(ref.attrs.get("r:id", ""))
                    if not target or target not in self.z.namelist():
                        kept.append("a chart whose data is missing from the file")
                        continue
                    cxml, croot = self.part(target)
                    chart = look.read_chart(croot, lambda n, cxml=cxml: _text_of(cxml, n), theme)
                    out.append({"kind": "chart", **spot, "chart": chart})
                    if not chart["drawn"]:
                        kept.append(f"a {chart['kind']} chart (named on the slide, not drawn)")
                else:
                    kept.append(_FRAME_KINDS.get(what, "an embedded item"))
            elif sp.name == "p:cxnSp":
                place = self.place(part, sp)
                sppr = sp.kid("p:spPr")
                stroke = look.line_css(sppr.kid("a:ln") if sppr is not None else None, theme)
                if stroke is None:
                    ref = sp.find("p:style", "a:lnRef")
                    col = look.color(ref, theme) if ref is not None else None
                    stroke = f"0.75pt solid {col}" if col else None
                if place is None or not stroke or stroke == "none":
                    continue
                x = sppr.find("a:xfrm") if sppr is not None else None
                flips = {"flipH": bool(x is not None and _flag(x.attrs.get("flipH", "0"))),
                         "flipV": bool(x is not None and _flag(x.attrs.get("flipV", "0")))}
                width, _style, col = stroke.split(" ", 2)
                out.append({"kind": "line", **frac(xf(place)), **flips, "stroke": col, "width": width})
            elif sp.name in ("p:contentPart",):
                kept.append("ink or a drawn mark")
        return out

    def background(self, part: str, theme: Optional[look.Theme]) -> Optional[str]:
        """The slide's background as CSS: its own, else its layout's, else its master's."""
        for holder in (part, self.layout_of(part), self.master_of(part)):
            if not holder:
                continue
            _xml, root = self.part(holder)
            top = root.children[0] if root.children else None
            bg = top.find("p:cSld", "p:bg") if top is not None else None
            if bg is None:
                continue
            pr = bg.kid("p:bgPr")
            if pr is not None:
                col = look.color(pr.kid("a:solidFill"), theme)
                if col:
                    return f"background-color:{col}"
                grad = pr.kid("a:gradFill")
                if grad is not None:
                    stops = [(int(gs.attrs.get("pos", "0")) / 1000, look.color(gs, theme)) for gs in grad.walk() if gs.name == "a:gs"]
                    stops = [(p, c) for p, c in stops if c]
                    if stops:
                        return f"background:linear-gradient(180deg,{','.join(f'{c} {_px(p)}%' for p, c in stops)})"
                blip = next((n for n in pr.walk() if n.name == "a:blip"), None)
                if blip is not None:
                    src = _picture(self.z, _rels(self.z, holder).get(blip.attrs.get("r:embed", "")))
                    if src:
                        return f"background:center/cover no-repeat url('{src}')"
            ref = bg.kid("p:bgRef")
            if ref is not None:
                col = look.color(ref, theme)
                if col:
                    return f"background-color:{col}"
            return None
        return None

    def open(self) -> Opened:
        z = self.z
        pres = "ppt/presentation.xml"
        pxml, proot = self.part(pres)
        size = proot.find("p:presentation", "p:sldSz")
        width = int(size.attrs.get("cx", "12192000")) if size is not None else 12192000
        height = int(size.attrs.get("cy", "6858000")) if size is not None else 6858000
        rels = _rels(z, pres)
        lst = proot.find("p:presentation", "p:sldIdLst")
        slides = []
        same: XF = lambda b: (float(b[0]), float(b[1]), float(b[2]), float(b[3]))  # noqa: E731
        for sid in lst.kids("p:sldId") if lst is not None else []:
            part = rels.get(sid.attrs.get("r:id", ""))
            if not part or part not in z.namelist():
                continue
            xml, root = self.part(part)
            if not (_declares(xml, "a", A_NS) and _declares(xml, "p", P_NS)):
                raise EditRefused("unreadable", "This presentation is not written in the form this editor saves.")
            self.op.parts[part] = xml
            theme = self.theme_of(part)
            sld = root.find("p:sld")
            kept: list[str] = []
            items: list[dict[str, Any]] = []
            # the master's and layout's own shapes (not their placeholders) under the slide's
            layout, master = self.layout_of(part), self.master_of(part)
            show_master = sld is None or _flag(sld.attrs.get("showMasterSp", "1"))
            if layout and show_master:
                lroot = self.part(layout)[1].find("p:sldLayout")
                if master and (lroot is None or _flag(lroot.attrs.get("showMasterSp", "1"))):
                    mxml, mroot = self.part(master)
                    mtree = mroot.find("p:sldMaster", "p:cSld", "p:spTree")
                    if mtree is not None:
                        items += self.items(master, mxml, mtree, same, False, theme, (width, height), [], decor=True)
                lxml, lroot2 = self.part(layout)
                ltree = lroot2.find("p:sldLayout", "p:cSld", "p:spTree")
                if ltree is not None:
                    items += self.items(layout, lxml, ltree, same, False, theme, (width, height), [], decor=True)
            sp_tree = root.find("p:sld", "p:cSld", "p:spTree")
            if sp_tree is not None:
                items += self.items(part, xml, sp_tree, same, True, theme, (width, height), kept)
            slides.append({"part": part, "items": items, "kept": kept, "bg": self.background(part, theme)})
        self.op.model = {"kind": "pptx", "width_pt": width / EMU_PER_PT, "height_pt": height / EMU_PER_PT,
                         "slides": slides}
        return self.op

    @staticmethod
    def write_rpr(xml: str, r: Optional[Node], want: Mapping[str, bool], base: Mapping[str, bool]) -> str:
        rpr = r.kid("a:rPr") if r is not None else None
        attrs: list[tuple[str, str]] = []
        inner = ""
        if rpr is not None:
            attrs = [(k, v) for k, v in rpr.attrs.items() if k not in ("b", "i", "u")]
            inner = xml[rpr.istart:rpr.iend] if rpr.iend > rpr.istart else ""
        for flag in ("b", "i", "u"):
            if bool(want.get(flag)) == bool(base.get(flag)):
                continue
            attrs.append((flag, ("sng" if want.get(flag) else "none") if flag == "u" else ("1" if want.get(flag) else "0")))
        if rpr is None and not attrs:
            return ""
        attr_text = "".join(f' {k}="{_esc_attr(v)}"' for k, v in attrs)
        return f"<a:rPr{attr_text}>{inner}</a:rPr>" if inner else f"<a:rPr{attr_text}/>"

    def write_para(self, xml: str, box: Box, src: Para, runs: list[Mapping[str, Any]], new: bool) -> str:
        p = src.node
        head = "<a:p>" if new or p.iend <= p.istart else xml[p.start:p.istart]
        out = [head]
        ppr = p.kid("a:pPr")
        if ppr is not None:
            out.append(xml[ppr.start:ppr.end])
        for r in runs:
            if "keep" in r:
                k = box.keeps[r["keep"]]
                out.append(xml[k.start:k.end])
                continue
            idx = r.get("r")
            if isinstance(idx, int):
                owner, local = box.runs[idx]
                node, base = owner.runs[local], owner.base[local]
            elif src.runs:
                node, base = src.runs[-1], src.base[-1]
            else:
                node, base = None, {"b": False, "i": False, "u": False}
            rpr = self.write_rpr(xml, node, r, base)
            for i, line in enumerate(str(r.get("text") or "").split("\n")):
                if i:
                    out.append(f"<a:br>{rpr}</a:br>" if rpr else "<a:br/>")
                if line:
                    out.append(f"<a:r>{rpr}<a:t>{_esc(line)}</a:t></a:r>")
        end = p.kid("a:endParaRPr")
        if end is not None:
            out.append(xml[end.start:end.end])
        out.append("</a:p>")
        return "".join(out)


# ------------------------------------------------------------------- text

def _text_open(data: bytes) -> tuple[Opened, str, str, bool]:
    bom = data.startswith(b"\xef\xbb\xbf")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise EditRefused("unreadable", "This file is not UTF-8 text, so it is not edited here.") from None
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(nl)
    trailing = bool(lines) and lines[-1] == "" and len(lines) > 1
    if trailing:
        lines = lines[:-1]
    paras = [{"id": f"p{i + 1}", "css": "", "runs": [{"r": 0, "text": line, "b": False, "i": False, "u": False, "css": ""}]}
             for i, line in enumerate(lines or [""])]
    op = Opened(model={"kind": "text", "body": [{"t": "box", "id": "b1", "paras": paras}]})
    return op, nl, "\n" if trailing else "", bom


# ------------------------------------------------------------------- PDF

def _pdf_open(data: bytes) -> dict[str, Any]:
    try:
        from pypdf import PdfReader
    except ImportError:
        raise EditRefused("not_ready", "PDF editing is not installed on this server (pypdf).") from None
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise EditRefused("locked", "This PDF is locked with a password, so it is not edited here.")
        pages, fields, notes = [], [], []
        for n, page in enumerate(reader.pages):
            box = page.mediabox
            pages.append({"w": float(box.width), "h": float(box.height), "x0": float(box.left), "y0": float(box.bottom)})
            for a in page.get("/Annots") or []:
                a = a.get_object()
                rect = [float(v) for v in a.get("/Rect", [0, 0, 0, 0])]
                if a.get("/Subtype") == "/Widget" and a.get("/T") is not None:
                    ft = a.get("/FT") or (a.get("/Parent") or {}).get("/FT")
                    value = a.get("/V")
                    fields.append({"name": str(a.get("/T")), "page": n, "rect": rect,
                                   "type": {"/Tx": "text", "/Btn": "check", "/Ch": "choice"}.get(str(ft), "other"),
                                   "value": str(value) if value is not None else "",
                                   "options": [str(o if not isinstance(o, list) else o[-1]) for o in a.get("/Opt") or []]})
                elif a.get("/Subtype") == "/FreeText":
                    notes.append({"page": n, "rect": rect, "text": str(a.get("/Contents") or "")})
    except EditRefused:
        raise
    except Exception as exc:  # noqa: BLE001 - a PDF pypdf cannot read is said, never half-read
        raise EditRefused("unreadable", f"This PDF could not be read ({type(exc).__name__}).") from None
    return {"kind": "pdf", "pages": pages, "fields": fields, "notes": notes}


def _pdf_save(data: bytes, edit: Mapping[str, Any]) -> tuple[bytes, list[str]]:
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import (ArrayObject, DecodedStreamObject, DictionaryObject, FloatObject,
                               NameObject, NumberObject, TextStringObject)
    unknown = set(edit) - {"notes", "fields"}
    if unknown:
        raise EditRefused("bad_edit", f"The edit names something this does not save ({sorted(unknown)[0]}).")
    reader = PdfReader(io.BytesIO(data))
    writer = PdfWriter(clone_from=reader)
    model = _pdf_open(data)
    notes_in = edit.get("notes") or []
    fields_in = edit.get("fields") or {}
    if not isinstance(notes_in, list) or not isinstance(fields_in, dict):
        raise EditRefused("bad_edit", "The edit is not one this saves.")
    changed = False
    for note in notes_in:
        if not isinstance(note, dict) or set(note) - {"page", "x", "y", "w", "h", "text", "size"}:
            raise EditRefused("bad_edit", "A note is not one this saves.")
        page_n, text = note.get("page"), str(note.get("text") or "")
        if not isinstance(page_n, int) or not 0 <= page_n < len(writer.pages):
            raise EditRefused("bad_edit", "A note is on a page this PDF does not have.")
        if not text.strip():
            continue
        try:
            x, y, w, h = (float(note[k]) for k in ("x", "y", "w", "h"))
            size = float(note.get("size") or 11)
        except (KeyError, TypeError, ValueError):
            raise EditRefused("bad_edit", "A note's place is not a number.") from None
        pg = model["pages"][page_n]
        # the editor gives the note's box from the page's top-left in points; PDF counts from the bottom
        llx, lly = pg["x0"] + x, pg["y0"] + pg["h"] - y - h
        rect = ArrayObject([FloatObject(llx), FloatObject(lly), FloatObject(llx + w), FloatObject(lly + h)])
        lines = text.split("\n")
        ops = ["q", "BT", f"/Helv {size:g} Tf", "0 0 0 rg", f"{size * 1.2:g} TL", f"2 {h - size - 2:g} Td"]
        for i, line in enumerate(lines):
            safe = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            ops.append(f"({safe.encode('latin-1', 'replace').decode('latin-1')}) Tj" + (" T*" if i < len(lines) - 1 else ""))
        ops += ["ET", "Q"]
        ap = DecodedStreamObject()
        ap.set_data("\n".join(ops).encode("latin-1", "replace"))
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica"),
                                 NameObject("/Encoding"): NameObject("/WinAnsiEncoding")})
        ap.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Form"),
                   NameObject("/BBox"): ArrayObject([FloatObject(0), FloatObject(0), FloatObject(w), FloatObject(h)]),
                   NameObject("/Resources"): DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/Helv"): font})})})
        annot = DictionaryObject({
            NameObject("/Type"): NameObject("/Annot"), NameObject("/Subtype"): NameObject("/FreeText"),
            NameObject("/Rect"): rect, NameObject("/Contents"): TextStringObject(text),
            NameObject("/DA"): TextStringObject(f"/Helv {size:g} Tf 0 g"),
            NameObject("/F"): NumberObject(4),
            NameObject("/AP"): DictionaryObject({NameObject("/N"): writer._add_object(ap)}),
        })
        writer.add_annotation(page_n, annot)
        changed = True
    known = {f["name"]: f for f in model["fields"]}
    fields_changed = False
    for name, value in fields_in.items():
        if name not in known:
            raise EditRefused("bad_edit", f"This PDF has no field {name!r}.")
        if str(value) == known[name]["value"]:
            continue
        page = writer.pages[known[name]["page"]]
        writer.update_page_form_field_values(page, {name: str(value)}, auto_regenerate=False)
        changed = fields_changed = True
    if not changed:
        raise EditRefused("unchanged", "Nothing changed, so no new version was saved.")
    if fields_changed:
        writer.set_need_appearances_writer(True)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue(), []


# ------------------------------------------------------------------- the API of this module

def _open(data: bytes, name: str) -> tuple[Opened, Optional[zipfile.ZipFile]]:
    k = kind(name)
    if k not in EDITABLE:
        raise EditRefused("not_editable", f"A .{k or '?'} file is not edited here.")
    if k in ("docx", "pptx"):
        try:
            z = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise EditRefused("unreadable", "This file is not a readable Office file.") from None
        try:
            if k == "docx":
                return _Word(z).open(data), z
            return _Slides(z).open(), z
        except KeyError as missing:
            raise EditRefused("unreadable", f"This file is missing a part it needs ({missing}).") from None
    return _text_open(data)[0], None


def editable(data: bytes, name: str) -> dict[str, Any]:
    """The document as the editor draws it (module doc)."""
    if kind(name) == "pdf":
        return _pdf_open(data)
    if kind(name) in MARKDOWN:
        from operating import md_edit
        return md_edit.open_markdown(data, EditRefused)
    return _open(data, name)[0].model


def words(data: bytes, name: str) -> str:
    """Every word the document shows (its runs, kept pieces, read-only parts, notes and field
    values; a PDF's page text too; a Markdown file's own text): what the people a saved version
    names are read from."""
    if kind(name) in MARKDOWN:
        try:
            return data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise EditRefused("unreadable", "This file is not UTF-8 text, so it is not edited here.") from None
    model = editable(data, name)
    out: list[str] = []

    def walk(v: Any) -> None:
        if isinstance(v, dict):
            for k, x in v.items():
                if k in ("text", "value") and isinstance(x, str):
                    out.append(x)
                elif k not in ("src", "css", "label"):
                    walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
    walk(model)
    if kind(name) == "pdf":
        # the page text through the one PDF reading (document_understanding.read_pages)
        from integrations.document_understanding import read_pages
        try:
            reading = read_pages(data, "pdf")
        except Exception as exc:  # noqa: BLE001 - said: the names come from notes and fields only
            raise EditRefused("unreadable", f"This PDF's text could not be read ({type(exc).__name__}).") from None
        if reading.failure:
            raise EditRefused("unreadable", f"This PDF's text could not be read ({reading.failure}).")
        out.append(reading.text)
    return "\n".join(out)


def _check_runs(runs: Any, box: Box) -> list[dict[str, Any]]:
    """A paragraph's runs as saved: each a run of the box (``r``, its own formatting) with its
    text and marks, or a kept piece of the box by its id."""
    if not isinstance(runs, list):
        raise EditRefused("bad_edit", "A paragraph's runs are a list.")
    out: list[dict[str, Any]] = []
    for r in runs:
        if isinstance(r, dict) and "keep" in r:
            if set(r) != {"keep"} or not isinstance(r["keep"], str) or r["keep"] not in box.keeps:
                raise EditRefused("bad_edit", "A kept part is not one this part of the document has.")
            out.append({"keep": r["keep"]})
            continue
        if not isinstance(r, dict) or set(r) - {"r", "text", "b", "i", "u"}:
            raise EditRefused("bad_edit", "A run is not one this saves.")
        idx = r.get("r")
        if idx is not None and (not isinstance(idx, int) or isinstance(idx, bool) or not 0 <= idx < len(box.runs)):
            raise EditRefused("bad_edit", "A run names formatting its part of the document does not have.")
        if not isinstance(r.get("text", ""), str):
            raise EditRefused("bad_edit", "A run's text is text.")
        if any(not isinstance(r.get(k, False), bool) for k in ("b", "i", "u")):
            raise EditRefused("bad_edit", "Bold, italic and underline are true or false.")
        out.append({"r": idx, "text": r.get("text", ""),
                    "b": r.get("b", False), "i": r.get("i", False), "u": r.get("u", False)})
    return out


KEPT_MOVED = ("A part of this document kept as the file has it (a field, a tracked change, a "
              "picture or chart, a break) was removed or moved, so nothing was saved. Reopen the "
              "document and edit around it.")


def save(data: bytes, name: str, edit: Mapping[str, Any]) -> tuple[bytes, list[str]]:
    """The file with ``edit`` in it (module doc): ``{"boxes": {box id: [{"id", "like", "runs":
    [{"r", "text", "b", "i", "u"} | {"keep"}]}]}}`` for a Word, PowerPoint or text file, each
    box's paragraphs in order (an id the box had and does not list is removed; an entry without
    its own id, or repeating one, is a new paragraph made from ``like``; every kept piece of the
    box listed once, in its order); ``{"notes", "fields"}`` for a PDF; ``{"blocks"}`` for
    Markdown (``md_edit.save_markdown``)."""
    if not isinstance(edit, Mapping):
        raise EditRefused("bad_edit", "The edit is not one this saves.")
    k = kind(name)
    if k == "pdf":
        return _pdf_save(data, edit)
    if k in MARKDOWN:
        from operating import md_edit
        return md_edit.save_markdown(data, edit, EditRefused), []
    if set(edit) - {"boxes"} or not isinstance(edit.get("boxes"), Mapping):
        raise EditRefused("bad_edit", "The edit is not one this saves.")
    op, z = _open(data, name)
    writer: Any = None
    if k == "docx":
        writer = _Word(z)          # type: ignore[arg-type]
    elif k == "pptx":
        writer = _Slides(z)        # type: ignore[arg-type]
    splices: dict[str, list[tuple[int, int, str]]] = {}
    text_lines: Optional[list[str]] = None
    for bid, entries in edit["boxes"].items():
        box = op.boxes.get(bid) if k in ("docx", "pptx") else None
        if k not in ("docx", "pptx"):
            if bid != "b1":
                raise EditRefused("bad_edit", f"This document has no part {bid!r}.")
        elif box is None:
            raise EditRefused("bad_edit", f"This document has no part {bid!r}.")
        if not isinstance(entries, list) or not entries:
            raise EditRefused("bad_edit", "Each part keeps at least one paragraph.")
        if k not in ("docx", "pptx"):
            text_lines = []
            for e in entries:
                if not isinstance(e, Mapping) or set(e) - {"id", "like", "runs"} or not isinstance(e.get("runs"), list):
                    raise EditRefused("bad_edit", "A paragraph is not one this saves.")
                if any(not isinstance(r, Mapping) or "keep" in r or not isinstance(r.get("text", ""), str) for r in e["runs"]):
                    raise EditRefused("bad_edit", "A run's text is text.")
                text_lines.append("".join(str(r.get("text") or "") for r in e["runs"]))
            continue
        assert box is not None
        xml = op.parts[box.part]
        own = {p.pid: p for p in box.paras}
        box.listed = {e.get("id") for e in entries if isinstance(e, Mapping) and isinstance(e.get("id"), str)}
        seen: set[str] = set()
        pieces: list[str] = []
        listed_keeps: list[str] = []
        last: Para = box.paras[0]
        for e in entries:
            if not isinstance(e, Mapping) or set(e) - {"id", "like", "runs"}:
                raise EditRefused("bad_edit", "A paragraph is not one this saves.")
            pid, like = e.get("id"), e.get("like")
            for v in (pid, like):
                if v is not None and v not in own:
                    raise EditRefused("bad_edit", f"Paragraph {v!r} is not in this part of the document.")
            runs = _check_runs(e.get("runs"), box)
            listed_keeps += [r["keep"] for r in runs if "keep" in r]
            if pid is not None and pid not in seen:
                seen.add(pid)
                src = own[pid]
                if _runs_key(runs) == _runs_key(src.model["runs"]):
                    pieces.append(xml[src.node.start:src.node.end])
                    box.done.update(m.start for m, _a in src.marks)
                else:
                    pieces.append(writer.write_para(xml, box, src, runs, new=False))
                last = src
            else:
                src = own[like] if like is not None else own[pid] if pid is not None else last
                pieces.append(writer.write_para(xml, box, src, runs, new=True))
        if listed_keeps != box.keep_order:
            raise EditRefused("bad_edit", KEPT_MOVED)
        left = [m for p in box.paras for m, _a in p.marks if m.start not in box.done]
        if left and pieces and pieces[-1].endswith("</w:p>"):
            # marks of a paragraph removed whole: kept, at the end of the part's last paragraph
            pieces[-1] = pieces[-1][:-len("</w:p>")] + "".join(xml[m.start:m.end] for m in left) + "</w:p>"
        first, final = box.paras[0].node, box.paras[-1].node
        original = xml[first.start:final.end]
        joined = "".join(pieces)
        if joined != original:
            splices.setdefault(box.part, []).append((first.start, final.end, joined))
    if k not in ("docx", "pptx"):
        if text_lines is None:
            raise EditRefused("unchanged", "Nothing changed, so no new version was saved.")
        _op, nl, tail, bom = _text_open(data)
        text = nl.join(text_lines) + (nl if tail else "")
        out = (b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8")
        if out == data:
            raise EditRefused("unchanged", "Nothing changed, so no new version was saved.")
        return out, []
    if not splices:
        raise EditRefused("unchanged", "Nothing changed, so no new version was saved.")
    new_parts = {}
    for part, cuts in splices.items():
        xml = op.parts[part]
        for start, end, text in sorted(cuts, reverse=True):
            xml = xml[:start] + text + xml[end:]
        tree(xml)                                   # still well formed, or refused
        new_parts[part] = xml.encode("utf-8")
    assert z is not None
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as out_z:
        for info in z.infolist():
            out_z.writestr(info, new_parts.get(info.filename, z.read(info.filename)))
    return buf.getvalue(), []


__all__ = ["EDITABLE", "EditRefused", "editable", "editable_kind", "kind", "save", "tree", "words"]
