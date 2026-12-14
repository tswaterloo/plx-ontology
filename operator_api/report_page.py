"""A report page the model designs itself (``plx.make_document`` ``page``), the way an
artifact is made for its content: its own HTML, CSS and inline SVG, with every figure bound
to the answer's checked results and filled in here.

What the model may write (an allowlist; anything else refuses the page with each problem
named, never silently dropped):

* HTML text structure, tables, figures, ``<style>`` and inline SVG (shapes, paths, text,
  gradients); no script, no frame, no form, no image, no ``<base>``, ``<link>`` or
  ``<meta>`` (a charset or viewport one is dropped: the page's head is ours), no outside
  address (an ``href`` is a ``#fragment``; CSS ``url()`` only ``url(#id)``; no
  ``@import``, ``@font-face``, ``image-set()`` or other at-rule or function that loads:
  the page has the embedded "Report Sans" and the reader's own system fonts);
* figures as references in double braces, the answer's own grammar (``ask_refs``):
  ``{{sum(sql://<id>.amount, USD)}}``, ``{{sql://<id>#row=0.total}}`` in any text or in
  ``title``/``aria-label``; an element ``data-plx-ref="<ref>"`` with
  ``data-plx-format="exact|compact"`` gets the figure as its content;
* a table of a result: ``<table data-plx-table='{"from": "sql://<id>", "columns":
  [{"column", "name", "type", "currency"}], "where": {...}, "rename": {...}}'>`` (every
  row, the first ``data-plx-rows`` shown and the rest one switch away, a filter said
  under it);
* a chart: ``<figure data-plx-chart='{"type": "bar|line|area|waterfall", "from": ...,
  "x", "y", "split", "stacked", "horizontal"}' or '{"type", "points": [{"label",
  "ref"}]}'>`` (the chart is drawn here from the result, in the page's colours
  ``--plx-s0`` .. ``--plx-s9``, ``--plx-ink``, ``--plx-muted``, ``--plx-rule``);
* ``data-plx-sources``: an element that gets, in plain words, the results its section
  read (one is added at the end when the page has none).

A quantity (money, a count, a measure, a share) typed into the page's words outside a
reference refuses it; an identifier or text holding digits (an address, a postal code, a
phone number, an item, quote or PO number, a date) is no quantity and stays when a read of
this answer holds it as words (``typed_check``: by the result's column types), bound
(``{{sql://<id>#row=0.<column>}}``, a text column printed as stored) or typed whole. A
reference that does not resolve, a ``from`` that is no result of the answer, a column a
result lacks, or currencies mixed in one series refuse it too. Where money is in play (a
customer document, a row that states a currency, a part marked ``data-plx-currency`` with
one a result holds) a number no view types money says what it is (``{{<ref>|money}}``,
``| N``, ``| id``; a table column its ``type``), else the page is refused: an amount
the model computed in its SQL never prints without its cents (``ask_refs.money_unsaid``).
A whole number that is a read's own LIMIT, reached ("Top 10"), is that read's wording. ``{{today}}`` is the date
the document is issued (the host's, Eastern time; a quote or letter must print it), and an
element marked ``data-plx-required`` that is printed empty refuses the page. The
words a reader reads in a ``title``/``aria-label`` or ``<title>`` are checked the same way,
and CSS ``content`` carries no digits.

The page is parsed into a tree and written again from it (every text and attribute
escaped); nothing passes through as the model wrote it. A ``<style>`` is taken out of the
body into the page's head (never inside an ``<svg>``, where a browser reads its text as
markup) and holds no ``<``; CSS is checked as a browser reads it, comments removed and
escapes decoded (``\75 rl(`` is ``url(``).
Every filled value and table cell passes the made-file masking. A slide deck is the same
page language: ``<section data-plx-slide>`` sections, 1280 x 720 CSS px each.
Evidence: isolated-fixture."""
from __future__ import annotations

import datetime as dt
import html
from decimal import Decimal
import json
import re
from html.parser import HTMLParser
from typing import Any, Callable, Mapping, Optional, Sequence

from operating import report_html as rh
from operator_api import report_layout as rl
from operating import report_model as rm

HTML_TAGS = frozenset("""html head body title style main article section header footer
aside div span p h1 h2 h3 h4 h5 h6 strong b em i u s small sup sub br hr ul ol li dl dt dd
blockquote q cite figure figcaption table caption colgroup col thead tbody tfoot tr th td a
abbr time mark details summary label wbr meta""".split())
SVG_TAGS = frozenset("""svg g defs title desc rect circle ellipse line polyline polygon path
text tspan lineargradient radialgradient stop marker clippath pattern use symbol""".split())
VOID = frozenset({"br", "hr", "wbr", "col", "meta", "input", "img"})
DROP_TAGS = frozenset({"meta"})          # allowed, but never kept (the page has its own head)
FORBIDDEN = frozenset("""script iframe frame frameset object embed img image picture video
audio source track canvas form input button select textarea link base applet noscript
template portal foreignobject animate animatemotion animatetransform set""".split())
GLOBAL_ATTRS = frozenset("""class id style title role lang dir hidden tabindex colspan rowspan
scope headers datetime open""".split())
SVG_ATTRS = frozenset("""width height viewbox xmlns preserveaspectratio x y x1 y1 x2 y2 cx cy
r rx ry d points fill stroke stroke-width stroke-linecap stroke-linejoin stroke-dasharray
stroke-dashoffset stroke-opacity stroke-miterlimit opacity fill-opacity fill-rule clip-rule
transform text-anchor dominant-baseline alignment-baseline baseline-shift font-size
font-weight font-family font-style letter-spacing word-spacing offset stop-color
stop-opacity marker-start marker-mid marker-end markerwidth markerheight markerunits refx
refy orient gradientunits gradienttransform spreadmethod fx fy fr clip-path
clippathunits patternunits patterntransform vector-effect paint-order dx dy rotate
textlength lengthadjust href shape-rendering text-rendering""".split())
VIEWPORT_META = frozenset({"charset", "name", "content"})
BOUND = ("data-plx-table", "data-plx-chart", "data-plx-ref", "data-plx-format",
         "data-plx-sources", "data-plx-slide", "data-plx-rows", "data-plx-asof",
         "data-plx-width", "data-plx-letterhead")
# CSS, read as a browser reads it (``css_plain``): a function that loads something, an at-rule
# outside this list, or a script address refuses the page
URL_IN_CSS = re.compile(r"(?<![\w-])url\s*\(\s*(?!['\"]?\s*#)", re.I)
LOADS_CSS = re.compile(r"(?<![\w-])(?:src|image|image-set|-webkit-image-set|cross-fade|"
                       r"-webkit-cross-fade|element|-moz-element|expression|paint|attr)\s*\(",
                       re.I)
BAD_CSS = re.compile(r"javascript:|vbscript:|behavior\s*:|-moz-binding|-o-link", re.I)
AT_RULES = frozenset("""media page supports keyframes -webkit-keyframes container layer property
counter-style top-left-corner top-left top-center top-right top-right-corner bottom-left-corner
bottom-left bottom-center bottom-right bottom-right-corner left-top left-middle left-bottom
right-top right-middle right-bottom""".split())
AT_RULE = re.compile(r"@(-?[a-z_][a-z0-9_-]*)", re.I)
CONTENT = re.compile(r"(?<![\w-])content\s*:([^;}]*)", re.I)
ATTR_NAME = re.compile(r"[a-z][a-z0-9_.:-]*")
TEXT_ATTRS = ("title", "aria-label")     # attributes whose words a reader reads
GEOMETRY = frozenset("x y x1 y1 x2 y2 cx cy r rx ry width height dx dy points d "
                     "transform offset".split())


def _geometry(value: str, r: Any) -> str:
    """An SVG attribute with references printed as plain numbers (no grouping), so a bar's
    length or a point's place is a figure of the results, never typed."""
    from operator_api import ask_refs

    def one(m: re.Match[str]) -> str:
        got = r.ref(m.group(1), "a drawing's size")
        if got is None or got[0].number is None:
            return "0"
        n, places = got[0].number, got[1]
        return format(n.quantize(Decimal(1).scaleb(-(places if places is not None else 2))), "f")
    return ask_refs._REF.sub(one, value)
SLIDE_W, SLIDE_H = 1280, 720
INLINE = frozenset("span time b strong em i small mark abbr q cite".split())
# an amount as written in words: digits with a decimal fraction (55,489.14; 76905.80; 1.25)
AMOUNT = re.compile(r"(?<![\w.#/-])\d{1,3}(?:,\d{3})*\.\d+(?![\w.])|(?<![\w.#/-])\d{4,}\.\d+(?![\w.])")


class Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag: str, attrs: list[tuple[str, Optional[str]]],
                 parent: Optional["Node"] = None) -> None:
        self.tag, self.attrs, self.children, self.parent = tag, attrs, [], parent

    def get(self, name: str) -> Optional[str]:
        return next((v for k, v in self.attrs if k == name), None)

    def has(self, name: str) -> bool:
        return any(k == name for k, _ in self.attrs)

    def drop(self, name: str) -> None:
        self.attrs = [(k, v) for k, v in self.attrs if k != name]

    def walk(self) -> Any:
        yield self
        for c in self.children:
            if isinstance(c, Node):
                yield from c.walk()


class _Tree(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("#root", [])
        self.cur = self.root

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        node = Node(tag, attrs, self.cur)
        self.cur.children.append(node)
        if tag not in VOID:
            self.cur = node

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        self.cur.children.append(Node(tag, attrs, self.cur))

    def handle_endtag(self, tag: str) -> None:
        n = self.cur
        while n is not self.root and n.tag != tag:
            n = n.parent  # type: ignore[assignment]
        if n is not self.root:
            self.cur = n.parent  # type: ignore[assignment]

    def handle_data(self, data: str) -> None:
        self.cur.children.append(data)

    def handle_comment(self, data: str) -> None:
        pass   # comments are never kept

    def handle_decl(self, decl: str) -> None:
        pass


def parse(markup: str) -> Node:
    t = _Tree()
    t.feed(markup or "")
    t.close()
    return t.root


def serialize(node: Any) -> str:
    """The tree written again: every text and attribute escaped, nothing as it was typed."""
    if isinstance(node, str):
        return html.escape(node, quote=False)
    if node.tag == "#root":
        return "".join(serialize(c) for c in node.children)
    if node.tag in DROP_TAGS:
        return ""
    if node.tag == "style":   # the page's CSS is written once, in its head (``document``)
        return ""
    attrs = "".join(f' {k}="{html.escape(v, quote=True)}"' if v is not None else f" {k}"
                    for k, v in node.attrs)
    tag = _SVG_CASE.get(node.tag, node.tag)
    if node.tag in VOID:
        return f"<{tag}{attrs}>"
    inner = "".join(serialize(c) for c in node.children)
    return f"<{tag}{attrs}>{inner}</{tag}>"


_SVG_CASE = {"lineargradient": "linearGradient", "radialgradient": "radialGradient",
             "clippath": "clipPath"}
_SVG_ATTR_CASE = {"viewbox": "viewBox", "preserveaspectratio": "preserveAspectRatio",
                  "markerwidth": "markerWidth", "markerheight": "markerHeight",
                  "markerunits": "markerUnits", "refx": "refX", "refy": "refY",
                  "gradientunits": "gradientUnits", "gradienttransform": "gradientTransform",
                  "spreadmethod": "spreadMethod", "clippathunits": "clipPathUnits",
                  "patternunits": "patternUnits", "patterntransform": "patternTransform",
                  "textlength": "textLength", "lengthadjust": "lengthAdjust"}


def _in_svg(node: Node) -> bool:
    n: Optional[Node] = node
    while n is not None:
        if n.tag == "svg":
            return True
        n = n.parent
    return False


def css_plain(css: str) -> str:
    """CSS as a browser reads it: comments removed (an unclosed one runs to the end), then
    every escape decoded (``\\75 rl`` and ``u\\72l`` are ``url``; ``@\\69mport`` is
    ``@import``)."""
    css = re.sub(r"/\*.*?(?:\*/|\Z)", "", css or "", flags=re.S)

    def one(m: re.Match[str]) -> str:
        if m.group(1):
            cp = int(m.group(1), 16)
            return chr(cp) if 0 < cp <= 0x10FFFF and not 0xD800 <= cp <= 0xDFFF else "\ufffd"
        ch = m.group(2)
        return "" if ch is None or ch in "\n\r\f" else ch
    return re.sub(r"\\(?:([0-9a-fA-F]{1,6})(?:\r\n|[ \t\r\n\f])?|(.)|\Z)", one, css,
                  flags=re.S)


def css_problems(css: str, where: str) -> list[str]:
    """What in ``css`` (a <style> or a style attribute) a report page may not hold, each
    named: a load (url() other than url(#id), image-set(), @import ...), an at-rule outside
    the list, a script address, or a digit in ``content`` (a figure is a reference)."""
    plain = css_plain(css)
    problems = []
    if URL_IN_CSS.search(plain) or LOADS_CSS.search(plain):
        problems.append(f"{where}: no outside address (url() only to #id; no image-set(), "
                        "attr() or other function that loads)")
    for name in dict.fromkeys(m.group(1).lower() for m in AT_RULE.finditer(plain)):
        if name not in AT_RULES:
            problems.append(f"{where}: no @{name} (no @import, @font-face or @namespace)")
    if BAD_CSS.search(plain):
        problems.append(f"{where}: no script address or binding")
    for m in CONTENT.finditer(plain):
        if re.search(r"\d|(?<![\w-])var\s*\(", m.group(1)):
            problems.append(f"{where}: CSS content holds a figure ({m.group(1).strip()[:40]!r}); "
                            "a figure is a {{...}} reference in the page's words")
    return problems


def sanitise(root: Node) -> list[str]:
    """The page checked against the allowlist, in place: the problems, each named (the
    caller refuses a page with any). Nothing outside the allowlist is ever kept."""
    problems: list[str] = []
    for node in list(root.walk()):
        if node is root:
            continue
        tag = node.tag
        if tag in DROP_TAGS:   # the page's own head (charset, viewport): ours replaces it
            names = {k for k, _ in node.attrs}
            if not names <= VIEWPORT_META or ("content" in names and
                                              (node.get("name") or "").lower() != "viewport"):
                problems.append(f"<meta {' '.join(sorted(names))}> is not allowed: the page's "
                                "head is the host's (only a charset or viewport is dropped)")
            node.attrs, node.children = [], []
            continue
        if tag in FORBIDDEN or (tag not in HTML_TAGS and tag not in SVG_TAGS):
            problems.append(f"<{tag}> is not allowed in a report page")
            continue
        if tag == "style" and _in_svg(node):
            # inside an <svg> a browser reads a style's text as markup (foreign content)
            problems.append("<style> inside <svg> is not allowed: give the page's CSS in one "
                            "<style> outside the drawing")
            node.attrs, node.children = [], []
            continue
        kept = []
        for k, v in node.attrs:
            value = v or ""
            if not ATTR_NAME.fullmatch(k):
                problems.append(f"<{tag}> has an attribute name a browser may read otherwise "
                                f"({k[:40]!r})")
                continue
            if k in ("href", "xlink:href") or k.endswith(":href"):
                if value.startswith("#") and _in_page(value):
                    kept.append((k, v))
                else:
                    problems.append(f"<{tag} {k}>: a link leaves the page: only #fragments "
                                    "(the page has no network)")
                continue
            if k.startswith("on"):
                problems.append(f"<{tag} {k}>: no event handlers (a report page runs no script)")
                continue
            if k in BOUND or k.startswith("aria-") or k in GLOBAL_ATTRS \
                    or k.startswith("data-plx-") or (_in_svg(node) and k in SVG_ATTRS):
                if re.search(r"javascript:|data:|vbscript:", value, re.I) and k != "data-plx-table" \
                        and k != "data-plx-chart":
                    problems.append(f"<{tag} {k}>: no script or data address")
                    continue
                if k == "style":
                    bad = css_problems(value, f"<{tag} style>")
                    if bad:
                        problems += bad
                        continue
                kept.append((_SVG_ATTR_CASE.get(k, k), v))
            elif k in ("data-theme",):
                continue
            else:
                problems.append(f"<{tag} {k}> is not allowed")
        node.attrs = kept
        if tag == "style":
            css = "".join(c for c in node.children if isinstance(c, str))
            if "<" in css:   # it is written raw in the page's head: nothing may close it
                problems.append("<style>: CSS holds no '<'")
            problems += css_problems(css, "<style>")
            node.children = [css]   # its text only (a parser that nests markup in it: none kept)
    return problems


def _in_page(value: str) -> bool:
    """An in-page link: ``#`` and an id, nothing a browser could read as an address."""
    return re.fullmatch(r"#[\w.:-]*", value) is not None


def _text_nodes(root: Node) -> list[tuple[Node, int]]:
    out = []
    for node in root.walk():
        if node.tag == "style":
            continue
        for i, c in enumerate(node.children):
            if isinstance(c, str) and c.strip():
                out.append((node, i))
    return out


def _section_of(node: Node) -> Node:
    n: Optional[Node] = node
    while n is not None:
        if n.tag == "section" or n.has("data-plx-slide"):
            return n
        n = n.parent
    return node


def _has_content(node: Node) -> bool:
    """Whether an element holds anything a reader sees (words or elements)."""
    return any(isinstance(c, Node) or c.strip() for c in node.children)


def _part_keys(root: Node) -> dict[int, Any]:
    """Each element's part of the page: its <section> (or slide), else the run under the
    page's last <h2> before it (a page written without sections), else the page."""
    keys: dict[int, Any] = {}
    heading = [0]

    def visit(n: Node, sec: Any) -> None:
        if n.tag == "section" or n.has("data-plx-slide"):
            sec = ("s", id(n))
        if n.tag == "h2" and sec is None:
            heading[0] += 1
        keys[id(n)] = sec if sec is not None else ("h", heading[0])
        for c in n.children:
            if isinstance(c, Node):
                visit(c, sec)
    visit(root, None)
    return keys


class Filled:
    """The filled page: its markup, what it drew from (per section), its charts and its
    tables (for the other kinds of file), and the problems found."""

    def __init__(self) -> None:
        self.problems: list[str] = []
        self.charts: list[dict[str, Any]] = []
        self.tables: list[dict[str, Any]] = []
        self.used: dict[int, list[str]] = {}


def fill(markup: str, sources: Mapping[str, rl.Source], *, found: Optional[Mapping[str, Any]],
         clean: Callable[[str], str], today: dt.date,
         typed: Optional[Callable[[str], list[str]]] = None,
         theme_colours: Optional[Mapping[str, str]] = None,
         extras: bool = True, letterhead: Sequence[str] = (),
         logo: Optional[Mapping[str, Any]] = None,
         internal: bool = True, dated: bool = False) -> tuple[Node, Filled]:
    """``markup`` sanitised and filled from ``sources``: references printed, tables and
    charts drawn, sources said; ``typed(text)``: the figures typed in the words that may
    not be (``typed_check``: each a text, or a pair of it and why); ``dated``: a document
    issued on a date (a quote, a letter) that must print it (``{{today}}``); ``letterhead``
    and ``logo`` (``company_logo.load``): the company's own, printed where the page puts
    ``data-plx-letterhead`` (the logo as a ``data:`` image the host writes after the page
    is sanitised: the model never writes an image)."""
    from operator_api import ask_refs
    out = Filled()
    root = parse(markup)
    out.problems += sanitise(root)
    r = rl._Resolver(sources, clean, today)
    r.customer = not internal
    if found is not None:
        r.found = dict(found)

    parts = _part_keys(root)
    said_ccy = _currencies(root, r, out)

    def money_at(node: Node) -> None:
        """Where ``node`` is, money is in play by the writer's say: a customer document, or
        a part marked with its currency (``data-plx-currency``)."""
        r.money_context = not internal or said_ccy.get(id(node)) is not None

    def used_in(node: Node, rids: Sequence[str]) -> None:
        sec = parts.get(id(node), ("h", 0))
        bucket = out.used.setdefault(sec, [])
        for x in rids:
            if x in sources and x not in bucket:
                bucket.append(x)

    # a quantity's unit is said once on a line: a table row whose cells print a quantity
    # and its own unit column prints the quantity bare (``ask_refs.unit_beside``)
    bare: dict[int, set[str]] = {}
    for row in (n for n in root.walk() if n.tag == "tr"):
        bodies = [b for n in row.walk() for c in n.children if isinstance(c, str)
                  for b in ask_refs._REF.findall(c)]
        held = ask_refs.unit_beside(bodies, r.found)
        if held:
            for n in row.walk():
                bare[id(n)] = held
    # words: typed figures, then references printed and masked
    for node, i in _text_nodes(root):
        text = node.children[i]
        outside = ask_refs._REF.sub(" ", text)
        if typed is not None:
            for fig in typed(outside):
                out.problems.append(_typed_problem(fig, "page"))
        for amount in dict.fromkeys(AMOUNT.findall(outside)):
            # an amount (a figure with decimals) is always a reference, even one a result
            # holds: the page never carries a copied figure
            out.problems.append(f"{amount!r} is an amount typed into the page: give it as a "
                                "{{...}} reference to the result it comes from")
        if "{{" in text:
            r.used = []
            money_at(node)
            text = _money_in(text, said_ccy.get(id(node)))
            lead = text[:len(text) - len(text.lstrip())]
            tail = text[len(text.rstrip()):]
            printed = r.words(text, "page text", bare.get(id(node), ()))
            for left in ask_refs._REF.findall(printed):
                # a reference that reads no result (days of typed dates, a typed sum) is
                # never shown as braces: it is refused like any other
                out.problems.append(f"{{{{{left.strip()}}}}} reads no result of this answer: "
                                    "every reference names a result (sql:// or doc://)")
            node.children[i] = lead + printed + tail
            used_in(node, r.used)
        else:   # the words cleaned, the spaces around them kept ("in <b>bold</b> words")
            lead = text[:len(text) - len(text.lstrip())]
            tail = text[len(text.rstrip()):]
            node.children[i] = lead + re.sub(r"[ \t]+", " ", clean(text.strip())) + tail
    for node in root.walk():
        if _in_svg(node):   # a drawing's geometry may be a figure: by reference, as a plain number
            for k, v in list(node.attrs):
                if v and "{{" in v and k.lower() in GEOMETRY:
                    r.used = []
                    node.attrs = [(a, _geometry(b, r) if a == k else b) for a, b in node.attrs]
                    used_in(node, r.used)
        for k in TEXT_ATTRS:
            v = node.get(k)
            if v:   # words a reader reads (a tooltip, a screen reader): checked as text is
                outside = ask_refs._REF.sub(" ", v)
                for fig in (typed(outside) if typed is not None else ()):
                    out.problems.append(_typed_problem(fig, f"page's {k}"))
                for amount in dict.fromkeys(AMOUNT.findall(outside)):
                    out.problems.append(f"{amount!r} is an amount typed into the page's {k}: "
                                        "give it as a {{...}} reference")
            if v and "{{" in v:
                r.used = []
                money_at(node)
                ccy = said_ccy.get(id(node))
                node.attrs = [(a, r.words(_money_in(b, ccy), k) if a == k else b)
                              for a, b in node.attrs]
                used_in(node, r.used)
    # bound elements
    for node in list(root.walk()):
        ref = node.get("data-plx-ref")
        if ref is not None:
            r.used = []
            money_at(node)
            got = r.ref(_money_in(ref, said_ccy.get(id(node)), whole=True), "data-plx-ref",
                        printed=True)
            if got is not None:
                fig = rl.figure_value(got[0], got[1])
                # every digit of a figure; a date or text as a reader reads it
                shown = fig["exact"] if (node.get("data-plx-format") or "exact") == "exact" \
                    and fig["kind"] in ("money", "number") else fig["shown"]
                node.children = [rm.text_of(rm.masked_cell(shown))]
                node.attrs.append(("title", " ".join(x for x in (fig.get("currency") or "",
                                                                 fig["exact"]) if x)))
            used_in(node, r.used)
        spec = node.get("data-plx-table")
        if spec is not None:
            r.used = []
            money_at(node)
            _table(node, spec, r, out, internal=internal)
            used_in(node, r.used)
        spec = node.get("data-plx-chart")
        if spec is not None:
            r.used = []
            _chart(node, spec, r, out, theme_colours or {})
            used_in(node, r.used)
    for node in root.walk():   # the company's own letterhead, from its own sent documents
        if node.has("data-plx-letterhead"):
            if not letterhead and not logo:
                out.problems.append("data-plx-letterhead: no letterhead of the company's own "
                                    "documents is on record here; write the page without it")
                continue
            lines = "".join(f'<span class="plx-lh-line">{html.escape(t)}</span>'
                            for t in letterhead[1:])
            name = (f'<strong class="plx-lh-name">{html.escape(letterhead[0])}</strong>'
                    if letterhead else "")
            mark = (f'<img class="plx-lh-logo" alt="{html.escape(letterhead[0] if letterhead else "")}"'
                    f' src="{html.escape(str(logo["data_uri"]), quote=True)}">' if logo else "")
            node.children = []
            _insert(node, 0, f"{mark}{name}{lines}")
    for node in root.walk():
        # a field the writer marked as one the document cannot go without (a quote's date,
        # its customer): printed empty, the page is refused, never made with a blank
        if node.has("data-plx-required"):
            if not _words(node).strip():
                label = (node.get("data-plx-required") or node.get("aria-label")
                         or node.get("id") or f"<{node.tag}>")
                out.problems.append(f"{label}: a required field is empty: fill it from the "
                                    "records (a reference) or, if the records do not hold "
                                    "it, leave the mark off and say so in your answer")
            node.drop("data-plx-required")
    if r.customer and r.currencies:
        # a customer document is in one currency, said on it: amounts in several are
        # refused (one document per currency), and the one it is in is printed on it
        if len(r.currencies) > 1:
            out.problems.append("the amounts on this document are in different currencies ("
                                + ", ".join(sorted(r.currencies)) + " by their records): a "
                                "customer document is in one currency: make one per currency")
        else:
            code = next(iter(r.currencies))
            if not re.search(rf"(?<![A-Za-z]){code}(?![A-Za-z])", _said(root)):
                out.problems.append(f"the amounts are in {code} (their records' currency) and "
                                    f"the page never says {code}: print it (the currency "
                                    "column, bound) beside the totals or in the heading")
    if dated and not r.dated:
        out.problems.append("a quote or letter carries the date it is issued: write it as "
                            "{{today}} (the host prints today's date, Eastern time)")
    out.problems += r.problems
    # sources, in words, where the page asks for them (else at its end)
    # a bound element (a table, a chart, a figure) keeps its content: the attribute on it
    # is the writer's note, never a place for the sources line
    holders = [n for n in root.walk() if n.has("data-plx-sources") and not n.get("data-plx-n")
               and n.get("data-plx-ref") is None]
    every = list(dict.fromkeys(x for b in out.used.values() for x in b))
    for n in holders:
        # a part's line says what that part read; one before any part (the page's head) or
        # after the last, with nothing read in it, says the whole page's
        rids = out.used.get(parts.get(id(n), ("h", 0))) or (
            every if parts.get(id(n)) in (("h", 0), None) else [])
        # a document the customer gets (a quote, a letter) carries no internal sources line:
        # where its figures came from is kept with it in the app, never printed on it
        line = ("Source: " + "; ".join(dict.fromkeys(
            rl.source_words(rl._source_line(sources[x])) for x in rids))) if rids and internal else ""
        if not _has_content(n):
            n.children = [line] if line else []
        elif line:   # the mark holds the writer's own content: the line goes right after
            # it, never inside it (live 12-05: inside a grid of key figures it became a
            # squeezed cell of the grid); on the page's body, at its end
            inside = n.tag in ("body", "html") or n.parent is None
            holder = n if inside else n.parent
            at = len(holder.children) if inside else holder.children.index(n) + 1
            para = Node("p", [("class", "plx-sources")], holder)
            para.children = [line]
            holder.children.insert(at, para)
        n.attrs = [(k, None if k == "data-plx-sources" else v) for k, v in n.attrs]
    if not holders and every and extras and internal:
        body = next((n for n in root.walk() if n.tag == "body"), root)
        foot = Node("footer", [("class", "plx-sources")], body)
        foot.children = ["Sources: " + "; ".join(dict.fromkeys(
            rl.source_words(rl._source_line(sources[x])) for x in every))]
        body.children.append(foot)
    out.used_all = every  # type: ignore[attr-defined]
    # when the data was read, where the page says it (else a line at its top): the data's
    # own time, never the time the page is drawn
    stamps = [sources[x].as_of for x in every if sources[x].as_of]
    if stamps and internal:
        said = "Data as of " + rl.when(max(stamps, key=rl._instant))
        marks = [n for n in root.walk() if n.has("data-plx-asof")]
        for n in marks:   # an empty mark gets the line; one holding the page keeps it all
            if not _has_content(n):
                # inside the writer's own sentence ("Data read <span data-plx-asof>") the
                # mark is the time alone (live 12-06: "Data read Data as of ...")
                n.children = [rl.when(max(stamps, key=rl._instant))
                              if n.tag in INLINE else said]
            else:
                n.children.insert(0, Node("p", [("class", "plx-asof")], n))
                n.children[0].children = [said]  # type: ignore[union-attr]
        if not marks and extras:
            body = next((n for n in root.walk() if n.tag == "body"), root)
            body.children.insert(0, Node("p", [("class", "plx-asof")], body))
            body.children[0].children = [said]  # type: ignore[union-attr]
    if not internal:   # a customer document: an empty mark (and its rule or border) goes
        for n in [n for n in root.walk() if (n.has("data-plx-sources") or n.has("data-plx-asof"))
                  and not _has_content(n) and n.parent is not None]:
            n.parent.children.remove(n)
    return root, out


def _currencies(root: Node, r: Any, out: Filled) -> dict[int, Optional[str]]:
    """Each element's said currency: the nearest ``data-plx-currency`` round it (the
    attribute taken off). A code is one the host knows that a result of this answer holds
    (the page's currency is the records', never typed); any other refuses the page."""
    from operator_api import ask_refs
    held = {str(ask_refs._plain(c) or "").strip().upper() for res in r.found.values()
            for cells in res.rows.values() for c in cells
            if isinstance(ask_refs._plain(c), str)}
    said: dict[int, Optional[str]] = {}

    def visit(n: Node, ccy: Optional[str]) -> None:
        raw = n.get("data-plx-currency")
        if raw is not None:
            code = raw.strip().upper()
            n.drop("data-plx-currency")
            if code not in ask_refs._ISO_CURRENCY_CODES or code not in held:
                out.problems.append(
                    f"data-plx-currency={raw.strip()[:12]!r}: a part's currency is one a "
                    "result of this answer holds (" + (", ".join(sorted(
                        held & ask_refs._ISO_CURRENCY_CODES)) or "none of them holds one")
                    + "): select the currency column with the amounts")
            else:
                ccy = code
        said[id(n)] = ccy
        for c in n.children:
            if isinstance(c, Node):
                visit(c, ccy)
    visit(root, None)
    return said


def _money_in(text: str, ccy: Optional[str], whole: bool = False) -> str:
    """``text`` with each ``| money`` reference that names no currency given the part's
    (``ccy``); ``whole``: ``text`` is one reference's body (``data-plx-ref``)."""
    if not ccy:
        return text

    def one(body: str) -> str:
        m = re.search(r"\|\s*money\s*$", body, re.I)
        return body[:m.start()] + f"| money {ccy}" if m else body
    if whole:
        body = text.strip()
        braced = body.startswith("{{") and body.endswith("}}")
        return "{{" + one(body[2:-2]) + "}}" if braced else one(body)
    return re.sub(r"\{\{(.*?)\}\}", lambda m: "{{" + one(m.group(1)) + "}}", text, flags=re.S)


def _typed_problem(fig: Any, where: str) -> str:
    if isinstance(fig, tuple):
        return fig[1] if where == "page" else f"{fig[1]} (in the {where})"
    return (f"{fig!r} is typed in the {where} and no result holds it: give it as a {{{{...}}}} "
            "reference")


def held_as_text(events: Sequence[Mapping[str, Any]], today: dt.date) -> Any:
    """What the session's reads hold as words and identifiers (``ask_refs.Backing``): every
    cell of a result column that is not a number column (its profile does not sum it:
    a code, an address line, a postal code, a phone number, a date), and every text of
    another read (a message, a document, a record opened) that is not itself a number, and
    the row count of a read that stopped at its own LIMIT (its "Top 10"); never a number
    column's cell, a sum, or a number field. A figure only those hold is a
    quantity (money, a count, a measure, a share) and is written as a reference."""
    from operator_api import ask_refs
    from operator_api import ask_refs_figures as fig
    back = fig.Backing()

    def text(value: Any) -> None:
        value = fig._plain(value)
        if isinstance(value, str) and value.strip() and fig._number(value) is None:
            back.read(value)
            day = fig._as_date(value)
            if day is not None:
                back.dates.add((day.month, day.day, day.year))
    found = ask_refs.results(events)
    for res in found.values():
        # a read that stopped at its own LIMIT n with n rows (``result_profile
        # .statement_facts``: limit_hit): n is the page's wording of that read ("Top 10
        # customers"), bound to the statement, never a figure of its rows
        rows = res.profile.get("rows")
        if res.profile.get("limit_hit") is True and isinstance(rows, int) \
                and not isinstance(rows, bool) and rows > 0:
            back.numbers.add(Decimal(rows))
        words = [i for i, c in enumerate(res.columns) if not res.numeric(c)]
        for cells in res.rows.values():
            for i in words:
                if i < len(cells):
                    cell = fig._plain(cells[i])
                    if isinstance(cell, str) and cell.strip():
                        back.read(cell)   # a text column's cell, digits and all ("0575")
                        day = fig._as_date(cell)
                        if day is not None:
                            back.dates.add((day.month, day.day, day.year))
                    elif isinstance(cell, int) and not isinstance(cell, bool):
                        back.read(str(cell))   # a code stored as a number in a text column
    for event in events:
        name = str(event.get("name") or "")
        if event.get("type") != "tool_call" or event.get("is_error") \
                or name not in fig.EVIDENCE_TOOLS:
            continue
        got = fig._parsed(event.get("result"))
        if isinstance(got, Mapping) and (got.get("error") or str(got.get("result") or "")
                                         .startswith(("sql://", "doc://"))):
            continue   # a result's cells are read by their columns above
        for value in fig._strings(got) if not isinstance(got, str) else (got,):
            text(value)
    for day in (today, today - dt.timedelta(days=1)):
        back.dates.add((day.month, day.day, day.year))
    return back


def typed_check(events: Sequence[Mapping[str, Any]], today: dt.date
                ) -> Callable[[str], list[tuple[str, str]]]:
    """The page's typed-figure rule: a figure, date or code typed in its words is kept only
    when a read of the answer holds it as words or an identifier (``held_as_text``: an
    address's street number, a postal code, a phone number, an item, quote or PO number, a
    date); one a result holds only as a number (a quantity, an amount, a count, a share) is
    a reference; one no read holds is refused. What is a figure is read by the answer's own
    tokenizer (``ask_refs.typed``); which is which by the result's column types."""
    from operator_api import ask_refs
    every = ask_refs.backing(events, today=today)
    words = held_as_text(events, today)

    def check(text: str) -> list[tuple[str, str]]:
        nowhere = set(ask_refs.typed(text, every))
        out = []
        for got in ask_refs.typed(text, words):
            if got in nowhere:
                out.append((got, f"{got!r} is typed in the page and no read of this answer "
                                 "holds it: an address, number or date on the page comes "
                                 "from the records read in this answer (read it again here "
                                 "if an earlier answer read it), bound as {{sql://<id>#row=N"
                                 ".<column>}} or written exactly as the record holds it"))
            else:
                out.append((got, f"{got!r} is a figure a result holds as a number (a "
                                 "quantity, amount, count or share): give it as a {{...}} "
                                 "reference to that result"))
        return out
    return check


def _json_attr(raw: str, what: str, r: Any) -> Optional[dict[str, Any]]:
    try:
        got = json.loads(raw)
    except ValueError as err:
        r.problem(what, f"its JSON can't be read ({err.msg})")
        return None
    if not isinstance(got, dict):
        r.problem(what, "is a JSON object")
        return None
    return got


def _insert(holder: Node, at: int, markup: str) -> None:
    for c in reversed(parse(markup).children):
        if isinstance(c, Node):
            c.parent = holder
        holder.children.insert(at, c)


def _table(node: Node, raw: str, r: Any, out: Filled, *, internal: bool = True) -> None:
    """The model's table element filled with every row of its result: the first
    ``data-plx-rows`` shown and a switch (no script: a checkbox the page's CSS reads) for
    the rest, every row printed; a filter and the columns left out said under it."""
    spec = _json_attr(raw, "data-plx-table", r)
    if spec is None:
        return
    block = r.table(spec, "data-plx-table")
    if block is None:
        return
    out.tables.append(block)
    node.attrs.append(("data-plx-n", f"t{len(out.tables) - 1}"))
    first = node.get("data-plx-rows")
    shown = int(first) if first and first.isdigit() else rh.FIRST_ROWS
    key = f"t{len(out.tables)}"
    inner = rh.table_html(block["columns"], block["rows"], block.get("totals") or {},
                          key=key, first=shown)
    m = re.search(r"<table>(.*)</table>", inner, re.S)
    node.children = []
    _insert(node, 0, m.group(1) if m else "")
    node.drop("data-plx-table")
    node.drop("data-plx-rows")
    holder = node.parent
    assert holder is not None
    at = holder.children.index(node)
    after = []
    if len(block["rows"]) > shown:
        after.append(f'<label class="more-l" for="m-{key}"><span class="open">Show all '
                     f'{len(block["rows"]):,} rows</span><span class="shut">Show the first '
                     f"{shown}</span></label>")
    note = block.get("totals_note") or ""
    hidden = int(block.get("all_columns") or 0) - len(block.get("columns") or ())
    # a document the customer gets says nothing of our workbook (its columns stay with us)
    if hidden > 0 and internal:
        note = (note + f" {hidden} more {'column is' if hidden == 1 else 'columns are'} in "
                "the workbook.").strip()
    if note:
        after.append(f'<p class="plx-note">{html.escape(note)}</p>')
    if after:
        _insert(holder, at + 1, "".join(after))
    if len(block["rows"]) > shown:
        _insert(holder, at, f'<input type="checkbox" class="plx-more" id="m-{key}">')


def _chart(node: Node, raw: str, r: Any, out: Filled, colours: Mapping[str, str]) -> None:
    spec = _json_attr(raw, "data-plx-chart", r)
    if spec is None:
        return
    block = r.chart(spec, "data-plx-chart")
    if block is None:
        return
    out.charts.append(block)
    node.attrs.append(("data-plx-n", f"c{len(out.charts) - 1}"))
    chart = block["chart"]
    for k, s in enumerate(chart.get("series") or ()):
        s["colour"] = k
    kind = chart.get("kind")
    # drawn at the width it is shown at (data-plx-width: the column's width in px), so its
    # words keep their size; a figure without one is drawn for a half-width column
    W = int(node.get("data-plx-width")) if (node.get("data-plx-width") or "").isdigit() else 560
    W = max(280, min(W, 1200))
    if kind == "waterfall" and chart.get("total") is not None:
        svg = rh._waterfall(chart, W)
    elif kind == "bar" and ((chart.get("spec") or {}).get("horizontal")
                            or len(chart.get("labels") or ()) > 8):
        svg = rh._hbar(chart, W)
    else:
        svg = rh._vbar(chart, W)
    # the page's own colours: var(--plx-...) with the house colour as the fallback
    svg = re.sub(r"var\(--([a-z0-9]+)\)", lambda m: _colour_var(m.group(1)), svg)
    drawn = parse(svg)
    # the figure keeps what its writer put in it (a caption, a note); the drawing goes after
    # its caption (or first), never over the writer's words
    kids = [c for c in node.children if not (isinstance(c, Node) and c.tag == "svg")]
    at = next((i + 1 for i, c in enumerate(kids) if isinstance(c, Node) and c.tag == "figcaption"), 0)
    node.children = [*kids[:at], *drawn.children, *kids[at:]]
    for c in node.children:
        if isinstance(c, Node):
            c.parent = node
    node.drop("data-plx-chart")


_HOUSE = {"ink": rh.LIGHT["ink"], "ink2": rh.LIGHT["ink2"], "muted": rh.LIGHT["muted"],
          "rule": rh.LIGHT["rule"], "paper": rh.LIGHT["paper"], "up": rh.LIGHT["up"],
          "down": rh.LIGHT["down"], "total": rh.LIGHT["total"]}


def _colour_var(name: str) -> str:
    if name.startswith("s") and name[1:].isdigit():
        i = int(name[1:])
        return f"var(--plx-s{i}, {rh.LIGHT['series'][i % len(rh.LIGHT['series'])]})"
    return f"var(--plx-{name}, {_HOUSE.get(name, '#666')})"


def css_vars(markup: str, theme: str) -> dict[str, str]:
    """The page's own custom properties (every ``--name``) for ``theme``: its plain rules,
    then (dark) the rules whose selector names the dark theme; so a print engine without CSS
    variables in SVG draws the page's colours."""
    styles = "".join(re.findall(r"<style[^>]*>(.*?)</style>", markup or "", re.S | re.I))
    plain: dict[str, str] = {}
    dark: dict[str, str] = {}
    for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", styles):
        if "print" in sel:
            continue
        into = dark if "dark" in sel else plain
        for k, v in re.findall(r"--([A-Za-z0-9_-]+)\s*:\s*([^;}]+)", body):
            into[k] = v.strip()
    return {**plain, **dark} if theme == "dark" else plain


BASE_CSS = """
@font-face{font-family:"Report Sans";src:url(data:font/woff2;base64,%s) format("woff2");
font-weight:100 900;font-style:normal;font-display:block}
.plx-more{display:none} tr.extra{display:none} .plx-more:checked~table tr.extra,
.plx-more:checked~* tr.extra{display:table-row}
.more-l{display:inline-block;margin-top:8px;font-size:12.5px;cursor:pointer;
text-decoration:underline;text-underline-offset:3px}
.more-l .shut{display:none}.plx-more:checked~.more-l .shut{display:inline}
.plx-more:checked~.more-l .open{display:none}
.plx-note,.plx-sources,.plx-asof{font-size:12px;opacity:.75;margin-top:8px}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums} td.w{white-space:nowrap}
.plx-lh-name,.plx-lh-line{display:block} .plx-lh-logo{display:block;height:18mm;width:auto;
max-width:80mm;margin:0 0 2mm}
.legend{display:flex;flex-wrap:wrap;gap:4px 16px;font-size:12.5px;margin:0 0 8px}
.legend i{display:inline-block;width:10px;height:10px;margin-right:6px;vertical-align:-1px}
figure svg{display:block;width:100%%;height:auto;overflow:visible}
svg{max-width:100%%;height:auto} body{overflow-wrap:break-word}
@media (max-width:640px){table{display:block;overflow-x:auto;max-width:100%%}
html{padding:0 14px}}
@media print{tr.extra{display:table-row}.more-l,.plx-screen{display:none}
svg,figure,tr{break-inside:avoid}
table{max-width:100%%!important} td,th{overflow-wrap:anywhere} td.w{white-space:normal}
pre,code{white-space:pre-wrap}}
"""


# The paper the page is printed on and shown as, after the writer's own CSS so a page
# written edge to edge (live 12-06: body{margin:0}, the quote flush against the frame) still
# has margins: A4 with 15 mm round it in print, and on screen the same margin round the
# page (narrow screens: a small one). A slide deck has its own paper (``SLIDE_CSS``).
PAPER_MM = 15
PAPER_CSS = ("@page{margin:%dmm}"
             "@media screen{html{box-sizing:border-box;padding:%dmm}}"
             "@media screen and (max-width:640px){html{padding:14px}}" % (PAPER_MM, PAPER_MM))


def document(root: Node, *, theme: str = "light", title: str = "") -> str:
    """The filled page as one self-contained document: the model's styles and body, our
    embedded font and the few rules its bound parts need; ``theme`` on the root element."""
    styles = [n for n in root.walk() if n.tag == "style"]
    body = next((n for n in root.walk() if n.tag == "body"), None)
    head_title = next((n for n in root.walk() if n.tag == "title"), None)
    content = body if body is not None else root
    css_model = "".join("".join(c for c in s.children if isinstance(c, str)) for s in styles)
    inner = "".join(serialize(c) for c in content.children
                    if not (isinstance(c, Node) and c.tag in ("style", "head", "title")))
    name = title or ("".join(c for c in head_title.children if isinstance(c, str))
                     if head_title is not None else "Report")
    theme = "dark" if theme == "dark" else "light"
    base = BASE_CSS % rh._font()
    body_attrs = "".join(f' {k}="{html.escape(v or "", quote=True)}"'
                         for k, v in (body.attrs if body is not None else ()))
    return (f'<!doctype html><html lang="en" data-theme="{theme}"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>{html.escape(name)}</title><style>{base}</style><style>{css_model}</style>"
            f"<style>{PAPER_CSS}</style></head><body{body_attrs}>{inner}</body></html>")


def concrete(doc: str, theme: str = "light") -> str:
    """The document with every ``var(--x)`` / ``var(--x, fallback)`` inside its SVG written
    as the colour the page gives it for ``theme`` (else the fallback, else the house ink):
    for print engines that draw SVG without CSS variables."""
    colours = css_vars(doc, theme)

    def resolve(name: str, fallback: Optional[str], depth: int = 0) -> str:
        got = colours.get(name)
        if got and got.startswith("var(") and depth < 5:
            m = re.match(r"var\(--([A-Za-z0-9_-]+)\s*(?:,\s*([^)]+))?\)", got)
            if m:
                return resolve(m.group(1), m.group(2), depth + 1)
        return got or (fallback.strip() if fallback else rh.LIGHT["ink"])

    def svg(m: re.Match[str]) -> str:
        return re.sub(r"var\(--([A-Za-z0-9_-]+)\s*(?:,\s*([^)]+))?\)",
                      lambda v: resolve(v.group(1), v.group(2)), m.group(0))
    return re.sub(r"<svg\b.*?</svg>", svg, doc, flags=re.S)


def slides(root: Node) -> list[Node]:
    """The deck's slides: the page's ``data-plx-slide`` sections, in order."""
    return [n for n in root.walk() if n.has("data-plx-slide")]


SLIDE_CSS = ("@page{size:%dpx %dpx;margin:0} html,body{margin:0;padding:0}"
             "[data-plx-slide]{width:%dpx;height:%dpx;overflow:hidden;box-sizing:border-box;"
             "break-after:page;page-break-after:always;position:relative}"
             % (SLIDE_W, SLIDE_H, SLIDE_W, SLIDE_H))


def slides_document(root: Node, theme: str = "light") -> str:
    """The deck's slides as one printable document, one slide a page of 1280 x 720 px."""
    doc = document(root, theme=theme)
    return doc.replace("</head>", f"<style>{SLIDE_CSS}</style></head>", 1)


def _said(node: Any) -> str:
    """Every text a reader reads on the page (drawings' too), word by word."""
    if isinstance(node, str):
        return node
    return "" if node.tag == "style" else " ".join(_said(c) for c in node.children)


def _words(node: Any) -> str:
    if isinstance(node, str):
        return node
    if node.tag in ("style", "svg", "input", "label"):
        return ""
    return "".join(_words(c) for c in node.children)


def outline(root: Node) -> list[tuple[str, Any]]:
    """The page's reading order for a Word file: headings, paragraphs, list items, and the
    bound tables and charts by number (``data-plx-n``)."""
    out: list[tuple[str, Any]] = []

    def visit(n: Node) -> None:
        tag = n.tag
        mark = n.get("data-plx-n")
        if mark:
            out.append(("table" if mark[0] == "t" else "chart", int(mark[1:])))
            return
        if tag in ("h1", "h2", "h3", "h4"):
            out.append((tag, " ".join(_words(n).split())))
            return
        if tag in ("p", "li", "figcaption", "blockquote", "dt", "dd"):
            words = " ".join(_words(n).split())
            if words:
                out.append(("li" if tag == "li" else "p", words))
            return
        if tag in ("svg", "style", "table"):
            return
        for c in n.children:
            if isinstance(c, Node):
                visit(c)
            elif c.strip() and tag in ("div", "section", "header", "footer", "article", "aside", "span"):
                out.append(("p", " ".join(c.split())))
    visit(root)
    return out


def kept(root: Node, out: Filled, slides_root: Optional[Node], sources: Mapping[str, rl.Source],
         title: str) -> dict[str, Any]:
    """What the app keeps beside the file: the filled page (its theme set when shown), the
    deck's slides, the reading order, the bound tables and charts, and the sources."""
    used = list(getattr(out, "used_all", []))
    stamps = [sources[x].as_of for x in used if x in sources and sources[x].as_of]
    as_of = max(stamps, key=rl._instant) if stamps else None
    deck = None
    if slides_root is not None:
        deck = {"doc": slides_document(slides_root),
                "text": [" ".join(_words(sl).split()) for sl in slides(slides_root)]}
    return {"kind": "page", "title": title, "as_of": as_of, "page": document(root, title=title),
            "deck": deck, "outline": outline(root), "tables": out.tables,
            "charts": [c["chart"] for c in out.charts],
            "sources": [rl._source_line(sources[x]) for x in used if x in sources]}


def letterhead_lines(state_dir: Any) -> list[str]:
    """The company's letterhead as its own most recent sent quotation prints it (the house
    quotation layout, ``doc_layout.house``): the fixed lines at the top left, from the
    first row down to the first gap of two rows, a label and its value joined ("Phone:
    905-..."). Read from the record by position, never from the words. Empty: none on record."""
    from operator_api import doc_layout
    best = doc_layout.house(state_dir, "quote")
    if best is None:
        return []
    rows: dict[int, dict[int, str]] = {}
    for u in best.get("units") or ():
        if u.get("role") == "fixed" and isinstance(u.get("row"), int) and u.get("col") in (-1, 0, 1):
            rows.setdefault(u["row"], {})[u["col"]] = str(u.get("text") or "").strip()
    lines, last = [], None
    for row in sorted(rows):
        if last is not None and row - last > 2:
            break
        cells = rows[row]
        first = cells.get(0) or cells.get(-1)
        if not first:
            continue
        if first.endswith(":") and cells.get(1):
            first = f"{first} {cells[1]}"
        lines.append(first)
        last = row
    return lines
