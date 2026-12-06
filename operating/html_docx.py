"""An editable Word file of a designed page (``report_page``), laid out as the page prints:
WeasyPrint (pinned, the PDF engine) computes the page's CSS and its print layout, and the
laid-out boxes are written as Word paragraphs, runs and tables with the same type sizes,
weights, colours, shading, borders, alignment and column widths. Blocks the page sets side
by side (a letterhead beside its title, two address boxes) become a borderless table row;
a bordered or shaded block a one-cell table; an SVG drawing a picture of itself. Nothing
is typed here: the words and figures are the filled page's. Evidence: isolated-fixture."""
from __future__ import annotations

import re
from typing import Any, Optional
from xml.sax.saxutils import escape

from operating import chart_ooxml as ox

TWIP = 15          # twips per CSS px (1 px = 0.75 pt = 15 twips)
EMU = 9525         # EMU per CSS px
FONT_MAP = {"report sans": "Arial", "inter": "Arial", "system-ui": "Arial",
            "-apple-system": "Arial", "sans-serif": "Arial", "serif": "Georgia",
            "monospace": "Consolas", "ui-monospace": "Consolas"}
W_NS = ('xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture"')


def _hex(colour: Any) -> Optional[str]:
    """A computed colour as RRGGBB, None when transparent."""
    try:
        r, g, b, a = (float(x) for x in colour)
    except (TypeError, ValueError):
        m = re.search(r"srgb ([\d.]+) ([\d.]+) ([\d.]+) / ([\d.]+)", str(colour))
        if not m:
            return None
        r, g, b, a = (float(x) for x in m.groups())
    if a < 0.05:
        return None
    if a < 1:   # over white paper
        r, g, b = (1 - a) + a * r, (1 - a) + a * g, (1 - a) + a * b
    return "%02X%02X%02X" % (round(r * 255), round(g * 255), round(b * 255))


def _font(style: Any) -> str:
    for fam in style["font_family"] or ():
        name = str(fam).strip("'\" ").lower()
        if name in FONT_MAP:
            return FONT_MAP[name]
        if name:
            return str(fam).strip("'\" ")
    return "Arial"


def _rpr(style: Any) -> str:
    size = max(2, round(float(style["font_size"]) * 0.75 * 2))   # half-points
    bold = int(style["font_weight"]) >= 600
    italic = style["font_style"] in ("italic", "oblique")
    colour = _hex(style["color"]) or "000000"
    font = escape(_font(style))
    caps = str(style["text_transform"]) == "uppercase"
    spacing = style["letter_spacing"]
    sp = ""
    if spacing not in ("normal", None) and isinstance(spacing, (int, float)) and spacing:
        sp = f'<w:spacing w:val="{round(float(spacing) * TWIP)}"/>'
    return (f'<w:rPr><w:rFonts w:ascii="{font}" w:hAnsi="{font}" w:cs="{font}"/>'
            + ("<w:b/>" if bold else "") + ("<w:i/>" if italic else "")
            + ("<w:caps/>" if caps else "") + sp
            + f'<w:color w:val="{colour}"/><w:sz w:val="{size}"/><w:szCs w:val="{size}"/></w:rPr>')


def _border(style: Any, side: str) -> str:
    width = float(style[f"border_{side}_width"] or 0)
    if width <= 0 or style[f"border_{side}_style"] in ("none", "hidden"):
        return ""
    colour = _hex(style[f"border_{side}_color"]) or "000000"
    kind = {"dashed": "dashed", "dotted": "dotted", "double": "double"}.get(
        str(style[f"border_{side}_style"]), "single")
    tag = {"top": "top", "bottom": "bottom", "left": "left", "right": "right"}[side]
    return f'<w:{tag} w:val="{kind}" w:sz="{max(2, round(width * 6))}" w:space="0" w:color="{colour}"/>'


def _borders(style: Any, tag: str) -> str:
    inner = "".join(_border(style, s) for s in ("top", "left", "bottom", "right"))
    return f"<w:{tag}>{inner}</w:{tag}>" if inner else ""


def _shade(style: Any) -> str:
    bg = _hex(style["background_color"])
    return f'<w:shd w:val="clear" w:color="auto" w:fill="{bg}"/>' if bg else ""


def _align(style: Any) -> str:
    a = str(style["text_align_all"])
    return {"right": "right", "end": "right", "center": "center", "justify": "both"}.get(a, "left")


class _Writer:
    def __init__(self) -> None:
        self.media: dict[str, bytes] = {}
        self.rels: list[tuple[str, str, str]] = []
        self.pic = 0
        self.seen_heads: set[int] = set()

    # -------------------------------------------------------------------- inline content
    def runs(self, box: Any, breaks: bool = False) -> str:
        """``breaks``: the block's lines are its writer's own (a <br> in it: an address),
        kept as line breaks; else Word wraps the words itself."""
        out = []
        for c in getattr(box, "children", None) or ():
            name = type(c).__name__
            if name == "TextBox":
                text = c.text
                if text:
                    out.append(f"<w:r>{_rpr(c.style)}<w:t xml:space=\"preserve\">"
                               f"{escape(text)}</w:t></w:r>")
            elif name in ("InlineReplacedBox", "BlockReplacedBox"):
                out.append(self.picture(c))
            elif name == "LineBox":
                # Word wraps the words itself (its fonts measure differently): a space where
                # the page broke the line, never a forced break; a <br> stays a break
                if out and breaks:
                    out.append("<w:r><w:br/></w:r>")
                elif out and not out[-1].endswith(" </w:t></w:r>"):
                    out.append('<w:r><w:t xml:space="preserve"> </w:t></w:r>')
                out.append(self.runs(c, breaks))
            else:
                out.append(self.runs(c, breaks))
        return "".join(out)

    def picture(self, box: Any) -> str:
        """A drawing (an SVG of the page) as a picture of itself, at its laid-out size."""
        from operating import report_pdf
        el = getattr(box, "element", None)
        if el is None:
            return ""
        try:
            import xml.etree.ElementTree as ET
            ET.register_namespace("", "http://www.w3.org/2000/svg")
            svg = ET.tostring(el, encoding="unicode")
        except Exception:  # noqa: BLE001 - a drawing that cannot be read is said, not lost
            return '<w:r><w:t xml:space="preserve">[drawing]</w:t></w:r>'
        w, h = max(1, round(box.width)), max(1, round(box.height))
        page = (f'<html><head><style>@page{{size:{w}px {h}px;margin:0}} body{{margin:0}} '
                f'svg{{width:{w}px;height:{h}px;display:block}}</style></head><body>{svg}</body></html>')
        try:
            png = report_pdf.pngs(report_pdf.html_pdf(page), dpi=192)[0]
        except (report_pdf.PdfRefused, IndexError):
            return '<w:r><w:t xml:space="preserve">[drawing]</w:t></w:r>'
        self.pic += 1
        name = f"media/drawing{self.pic}.png"
        self.media["word/" + name] = png
        rid = f"rIdPic{self.pic}"
        self.rels.append((rid, "image", name))
        cx, cy = w * EMU, h * EMU
        return ('<w:r><w:drawing><wp:inline distT="0" distB="0" distL="0" distR="0">'
                f'<wp:extent cx="{cx}" cy="{cy}"/><wp:docPr id="{self.pic}" name="Drawing {self.pic}"/>'
                '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
                f'<pic:pic><pic:nvPicPr><pic:cNvPr id="{self.pic}" name="drawing{self.pic}.png"/>'
                '<pic:cNvPicPr/></pic:nvPicPr><pic:blipFill>'
                f'<a:blip r:embed="{rid}"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
                f'<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
                '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr></pic:pic>'
                "</a:graphicData></a:graphic></wp:inline></w:drawing></w:r>")

    # -------------------------------------------------------------------- blocks
    def paragraph(self, box: Any, indent: float = 0, bare: bool = False) -> str:
        """``bare``: the box's borders and shading are its table cell's, not the line's."""
        st = box.style
        before = max(0, round(float(box.margin_top or 0) + float(box.padding_top or 0)) * TWIP)
        after = max(0, round(float(box.margin_bottom or 0) + float(box.padding_bottom or 0)) * TWIP)
        line = float(st["font_size"]) * 1.25
        lines = [c for c in box.children if type(c).__name__ == "LineBox"]
        if lines:
            line = max(1.0, sum(c.height for c in lines) / len(lines))
        ratio = max(1.0, min(2.0, line / max(1.0, float(st["font_size"]))))
        ppr = (f'<w:pPr><w:spacing w:before="{before}" w:after="{after}" '
               f'w:line="{round(240 * ratio)}" w:lineRule="auto"/>'
               + (f'<w:ind w:left="{round(indent * TWIP)}"/>' if indent > 0.5 else "")
               + f'<w:jc w:val="{_align(st)}"/>'
               + ("" if bare else _borders(st, "pBdr") + _shade(st)) + "</w:pPr>")
        el = getattr(box, "element", None)
        has_br = el is not None and any(str(getattr(x, "tag", "")).endswith("br") for x in el.iter())
        return f"<w:p>{ppr}{self.runs(box, has_br)}</w:p>"

    def block(self, box: Any, x0: float, width: float) -> str:
        name = type(box).__name__
        if name in ("TableBox", "TableWrapperBox") or getattr(box, "element_tag", "") == "table" \
                and any(type(c).__name__ == "TableBox" for c in box.children or ()):
            table = box if name == "TableBox" else next(
                (c for c in box.children if type(c).__name__ == "TableBox"), None)
            return self.table(table, float(table.position_x) - x0) if table is not None else ""
        kids = [c for c in getattr(box, "children", None) or ()]
        lines = [c for c in kids if type(c).__name__ == "LineBox"]
        if lines and any(sum(type(i).__name__ == "InlineBlockBox" for i in ln.children or ()) >= 2
                         for ln in lines):
            # blocks set side by side in a line (inline-block figures, flex items laid out
            # as a row): a row of cells, each as wide as the page draws it
            out = []
            for ln in lines:
                cells = [i for i in ln.children or () if type(i).__name__ == "InlineBlockBox"]
                out.append(self.row_table(cells, box) if len(cells) >= 2 else
                           "".join(self.block(i, x0, width) for i in cells))
            return "".join(out)
        if lines:
            return self.paragraph(box, indent=float(box.content_box_x()) - x0)
        if name in ("BlockReplacedBox",):
            return f"<w:p>{self.picture(box)}</w:p>"
        blocks = [c for c in kids if hasattr(c, "position_y") and type(c).__name__ != "LineBox"]
        if not blocks:
            return ""
        st = getattr(box, "style", None)
        framed = st is not None and (_hex(st["background_color"]) or any(
            float(st[f"border_{s}_width"] or 0) > 0 and st[f"border_{s}_style"] not in ("none", "hidden")
            for s in ("top", "left", "bottom", "right")))
        side = self._side_by_side(blocks)
        if side:
            inner = self.row_table(blocks, box)
        else:
            inner = "".join(self.block(c, x0, width) for c in blocks)
        if framed and getattr(box, "element_tag", "") not in ("html", "body"):
            w = max(1, round(box.border_width() * TWIP))
            tcpr = (f'<w:tcPr><w:tcW w:w="{w}" w:type="dxa"/>{_borders(st, "tcBorders")}'
                    f'{_shade(st)}<w:tcMar><w:top w:w="{round(float(box.padding_top) * TWIP)}" '
                    f'w:type="dxa"/><w:left w:w="{round(float(box.padding_left) * TWIP)}" w:type="dxa"/>'
                    f'<w:bottom w:w="{round(float(box.padding_bottom) * TWIP)}" w:type="dxa"/>'
                    f'<w:right w:w="{round(float(box.padding_right) * TWIP)}" w:type="dxa"/></w:tcMar></w:tcPr>')
            body = inner if "<w:p" in inner[-300:] or inner.endswith("</w:p>") else inner + "<w:p/>"
            return (f'<w:tbl><w:tblPr><w:tblW w:w="{w}" w:type="dxa"/><w:tblLayout w:type="fixed"/>'
                    f'</w:tblPr><w:tblGrid><w:gridCol w:w="{w}"/></w:tblGrid><w:tr><w:tc>{tcpr}'
                    f"{body}</w:tc></w:tr></w:tbl><w:p><w:pPr><w:spacing w:before=\"0\" w:after=\"0\" "
                    f'w:line="{max(20, round(float(box.margin_bottom or 0) * TWIP))}" '
                    'w:lineRule="exact"/></w:pPr></w:p>')
        return inner

    @staticmethod
    def _side_by_side(blocks: list[Any]) -> bool:
        if len(blocks) < 2:
            return False
        ys = [(float(b.position_y), float(b.position_y) + float(b.margin_height())) for b in blocks]
        overlap = all(a[0] < b[1] - 1 and b[0] < a[1] - 1 for a, b in zip(ys, ys[1:]))
        row = sorted(blocks, key=lambda b: float(b.position_x))
        apart = all(float(b.position_x) >= float(a.position_x) + float(a.margin_width()) - 1
                    for a, b in zip(row, row[1:]))
        return overlap and apart

    def row_table(self, blocks: list[Any], holder: Any) -> str:
        blocks = sorted(blocks, key=lambda b: float(b.position_x))
        total = max(1.0, float(holder.width))
        widths = []
        for i, b in enumerate(blocks):
            nxt = float(blocks[i + 1].position_x) if i + 1 < len(blocks) else \
                float(holder.content_box_x()) + total
            widths.append(max(10, nxt - float(b.position_x)))
        cells = []
        for b, w in zip(blocks, widths):
            inner = self.block(b, float(b.content_box_x()), w) or "<w:p/>"
            if not inner.rstrip().endswith("</w:p>"):
                inner += "<w:p/>"
            cells.append(f'<w:tc><w:tcPr><w:tcW w:w="{round(w * TWIP)}" w:type="dxa"/>'
                         '<w:tcMar><w:left w:w="0" w:type="dxa"/><w:right w:w="180" w:type="dxa"/>'
                         f"</w:tcMar></w:tcPr>{inner}</w:tc>")
        grid = "".join(f'<w:gridCol w:w="{round(w * TWIP)}"/>' for w in widths)
        return (f'<w:tbl><w:tblPr><w:tblW w:w="{round(sum(widths) * TWIP)}" w:type="dxa"/>'
                '<w:tblLayout w:type="fixed"/><w:tblBorders><w:top w:val="nil"/><w:left w:val="nil"/>'
                '<w:bottom w:val="nil"/><w:right w:val="nil"/><w:insideH w:val="nil"/>'
                f'<w:insideV w:val="nil"/></w:tblBorders></w:tblPr><w:tblGrid>{grid}</w:tblGrid>'
                f"<w:tr>{''.join(cells)}</w:tr></w:tbl>")

    def table(self, table: Any, indent: float = 0) -> str:
        rows = []
        widths: list[float] = []
        for group in table.children or ():
            el = getattr(group, "element", None)
            head = getattr(group, "element_tag", "") == "thead"
            if head and el is not None and id(el) in self.seen_heads:
                continue   # a header repeated on the next printed page: once in Word
            if head and el is not None:
                self.seen_heads.add(id(el))
            for row in group.children or ():
                cells = []
                for cell in row.children or ():
                    w = float(cell.border_width())
                    if len(widths) < len(row.children):
                        widths.append(w)
                    st = cell.style
                    inner = "".join(self.block(c, float(cell.content_box_x()), w)
                                    for c in cell.children or () if hasattr(c, "position_y")) \
                        if not any(type(c).__name__ == "LineBox" for c in cell.children or ()) \
                        else self.paragraph(cell, bare=True)
                    if not inner.rstrip().endswith("</w:p>"):
                        inner += "<w:p/>"
                    span = getattr(cell, "colspan", 1) or 1
                    valign = {"middle": "center", "bottom": "bottom"}.get(str(st["vertical_align"]), "top")
                    cells.append(
                        f'<w:tc><w:tcPr><w:tcW w:w="{round(w * TWIP)}" w:type="dxa"/>'
                        + (f'<w:gridSpan w:val="{span}"/>' if span > 1 else "")
                        + _borders(st, "tcBorders") + _shade(st)
                        + f'<w:tcMar><w:top w:w="{round(float(cell.padding_top) * TWIP)}" w:type="dxa"/>'
                        f'<w:left w:w="{round(float(cell.padding_left) * TWIP)}" w:type="dxa"/>'
                        f'<w:bottom w:w="{round(float(cell.padding_bottom) * TWIP)}" w:type="dxa"/>'
                        f'<w:right w:w="{round(float(cell.padding_right) * TWIP)}" w:type="dxa"/></w:tcMar>'
                        f'<w:vAlign w:val="{valign}"/></w:tcPr>{inner}</w:tc>')
                trpr = "<w:trPr><w:tblHeader/></w:trPr>" if head else ""
                rows.append(f"<w:tr>{trpr}{''.join(cells)}</w:tr>")
        grid = "".join(f'<w:gridCol w:w="{round(w * TWIP)}"/>' for w in widths)
        ind = f'<w:tblInd w:w="{round(indent * TWIP)}" w:type="dxa"/>' if indent > 1 else ""
        return (f'<w:tbl><w:tblPr><w:tblW w:w="{round(sum(widths) * TWIP)}" w:type="dxa"/>{ind}'
                '<w:tblLayout w:type="fixed"/><w:tblBorders><w:top w:val="nil"/><w:left w:val="nil"/>'
                '<w:bottom w:val="nil"/><w:right w:val="nil"/><w:insideH w:val="nil"/>'
                f'<w:insideV w:val="nil"/></w:tblBorders></w:tblPr><w:tblGrid>{grid}</w:tblGrid>'
                f"{''.join(rows)}</w:tbl><w:p/>")


def docx(page_html: str) -> bytes:
    """The page as an editable Word file, laid out as it prints."""
    from operating import report_pdf
    doc = report_pdf.render(page_html)   # reads nothing outside the page
    w = _Writer()
    body = []
    first = doc.pages[0]._page_box if doc.pages else None
    for page in doc.pages:
        box = page._page_box
        for top in box.children or ():
            body.append(w.block(top, float(box.content_box_x()), float(box.width)))
    sect = ""
    if first is not None:
        pw, ph = round(float(first.margin_width()) * TWIP), round(float(first.margin_height()) * TWIP)
        mt, mr = round(float(first.margin_top) * TWIP), round(float(first.margin_right) * TWIP)
        mb, ml = round(float(first.margin_bottom) * TWIP), round(float(first.margin_left) * TWIP)
        sect = (f'<w:sectPr><w:pgSz w:w="{pw}" w:h="{ph}"/><w:pgMar w:top="{mt}" w:right="{mr}" '
                f'w:bottom="{mb}" w:left="{ml}" w:header="0" w:footer="0" w:gutter="0"/></w:sectPr>')
    xml = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document {W_NS}><w:body>'
           + "".join(body) + sect + "</w:body></w:document>")
    xml = re.sub(r"(<w:tbl>.*?</w:tbl>)(?=<w:tbl>)", r"\1<w:p/>", xml)
    main = "application/vnd.openxmlformats-officedocument.wordprocessingml."
    types = ox.content_types({**ox.BASE_TYPES, **({"png": "image/png"} if w.media else {})},
                             {"/word/document.xml": main + "document.main+xml"})
    return ox.zip_parts({"[Content_Types].xml": types,
                         "_rels/.rels": ox.rels([("rId1", "officeDocument", "word/document.xml")]),
                         "word/document.xml": xml,
                         "word/_rels/document.xml.rels": ox.rels(w.rels), **w.media})
