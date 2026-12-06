"""The bound parts of a designed page (``report_page``) drawn from their results: a chart
of a result as inline SVG in the page's own colours (``var(--plx-...)``; these palettes are
only the fallback when the page sets none) and a table of a result with every row (the
rows past the first few open with a switch on screen and all print). The page around them
is the model's own design. Evidence: isolated-fixture."""
from __future__ import annotations

import base64
import functools
import html
import math
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from operating import report_model as rm

FIRST_ROWS = 12          # rows a table shows before its "Show all" switch (all print)
APPENDIX_COLUMNS = 7     # columns per appendix table (the first, the row's key, on each)

LIGHT = {"paper": "#FBFAF7", "ink": "#16181D", "ink2": "#3E4450", "muted": "#6B717C",
         "rule": "#E3E0D8", "rule2": "#CFCBC1", "wash": "#F2F0EA", "accent": "#24527D",
         "action": "#24527D", "risk": "#9A4A1C", "note": "#5D6470",
         "series": ("#24527D", "#C98A3D", "#5E8E6E", "#8D6A93", "#B4545B", "#7C8696",
                    "#6FA3C7", "#A7894F", "#3F6F5A", "#C9A3B9"),
         "up": "#24527D", "down": "#C98A3D", "total": "#3E4450"}
DARK = {"paper": "#15171B", "ink": "#ECEDEF", "ink2": "#C4C8CF", "muted": "#979DA8",
        "rule": "#2B2F36", "rule2": "#3A3F48", "wash": "#1C1F24", "accent": "#8DB4DC",
        "action": "#8DB4DC", "risk": "#E0A06A", "note": "#A9AFB8",
        "series": ("#8DB4DC", "#E3B072", "#8DC09D", "#BE9CC4", "#E28A90", "#A9B2C0",
                    "#B9D6EE", "#CDB27A", "#6FA58C", "#E6C6D8"),
        "up": "#8DB4DC", "down": "#E3B072", "total": "#C4C8CF"}


@functools.lru_cache(maxsize=1)
def _font() -> str:
    path = Path(__file__).with_name("assets") / "inter-latin-wght.woff2"
    return base64.b64encode(path.read_bytes()).decode("ascii")


def _e(text: Any) -> str:
    return html.escape(rm.text_of(text), quote=True)


# ------------------------------------------------------------------------------ charts

def _nice_ticks(lo: float, hi: float, count: int = 5) -> list[float]:
    """Round ticks covering lo..hi: the step (1, 2, 2.5 or 5 times a power of ten) that
    wastes the least room beyond the data."""
    if hi <= lo:
        hi = lo + 1
    raw = (hi - lo) / max(count - 1, 1)
    mag = 10 ** math.floor(math.log10(raw)) if raw > 0 else 1
    best = None
    for m in (0.5, 1, 2, 2.5, 5, 10):
        st = m * mag
        a, b = math.floor(lo / st) * st, math.ceil(hi / st) * st
        n = round((b - a) / st)
        if 3 <= n <= 9:
            waste = (b - a) - (hi - lo)
            if best is None or waste < best[0] - 1e-9:
                best = (waste, st)
    step = best[1] if best else next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    start = math.floor(lo / step) * step
    out, v = [], start
    while v <= hi + step * 1e-9:
        out.append(round(v, 10))
        v += step
    if out[-1] < hi:
        out.append(out[-1] + step)
    return out


def _short(v: float) -> str:
    a = abs(v)
    for size, word in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if a >= size:
            q = v / size
            text = f"{q:.1f}".rstrip("0").rstrip(".") if a < size * 100 else f"{q:.0f}"
            return text + word
    return f"{v:,.0f}" if v == int(v) else f"{v:,.2f}".rstrip("0").rstrip(".")


def _full(v: float, currency: Optional[str]) -> str:
    text = f"{v:,.2f}" if currency or v != int(v) else f"{v:,.0f}"
    return (f"{currency} " if currency else "") + text


def _ci(series: Any, k: int) -> int:
    """A series' colour: the one the report gave its name (the same name, the same colour
    in every chart of the report), else its place."""
    got = series.get("colour") if isinstance(series, Mapping) else None
    return (got if isinstance(got, int) else k) % 10


def _legend(series: Sequence[Mapping[str, Any]]) -> str:
    if len(series) < 2:
        return ""
    return '<div class="legend">' + "".join(
        f'<span><i style="background:var(--s{_ci(s, i)})"></i>{_e(s.get("name"))}</span>'
        for i, s in enumerate(series)) + "</div>"


def _text_w(text: str, size: float = 12.0) -> float:
    return len(text) * size * 0.56


def _hbar(chart: Mapping[str, Any], W: int = 760) -> str:
    labels = [rm.text_of(x) if x is not None else "Not recorded" for x in chart["labels"]]
    series = list(chart["series"])
    stacked = bool((chart.get("spec") or {}).get("stacked"))
    cur = chart.get("currency")
    label_w = min(max((_text_w(x, 12.5) for x in labels), default=60) + 14, 260)
    vals = [[(v if v is not None else 0.0) for v in s["values"]] for s in series]
    if stacked:
        ends = [sum(max(s[i], 0) for s in vals) for i in range(len(labels))]
        lows = [sum(min(s[i], 0) for s in vals) for i in range(len(labels))]
    else:
        ends = [max([s[i] for s in vals] + [0]) for i in range(len(labels))]
        lows = [min([s[i] for s in vals] + [0]) for i in range(len(labels))]
    hi, lo = max(ends + [0]), min(lows + [0])
    ticks = _nice_ticks(lo, hi)
    lo, hi = ticks[0], ticks[-1]
    band = 18 if (stacked or len(series) == 1) else 12 * len(series)
    row_h = band + 14
    top, plot_w = 26, W - label_w - 70
    H = top + row_h * len(labels) + 8

    def x(v: float) -> float:
        return label_w + (v - lo) / (hi - lo or 1) * plot_w

    out = [f'<svg viewBox="0 0 {W} {H:.0f}" role="img" font-family="Report Sans, sans-serif" aria-label="{_e(chart.get("title"))}">']
    for t in ticks:
        out.append(f'<line x1="{x(t):.1f}" x2="{x(t):.1f}" y1="{top - 6}" y2="{H - 6:.0f}" '
                   f'stroke="var(--rule)" stroke-width="1"/>'
                   f'<text x="{x(t):.1f}" y="{top - 12}" font-size="11" fill="var(--muted)" '
                   f'text-anchor="middle" class="num">{_e(_short(t))}</text>')
    for i, lab in enumerate(labels):
        y0 = top + row_h * i + 7
        out.append(f'<text x="{label_w - 12:.1f}" y="{y0 + band / 2 + 4:.1f}" font-size="12.5" '
                   f'fill="var(--ink)" text-anchor="end">{_e(lab)}</text>')
        if stacked:
            pos = neg = 0.0
            for k, s in enumerate(series):
                v = vals[k][i]
                a, pos = (pos, pos + v) if v >= 0 else (neg + v, neg)
                if v < 0:
                    neg += v
                    a, b = neg, neg - v
                else:
                    b = pos
                    a = pos - v
                out.append(f'<rect x="{x(a):.1f}" y="{y0}" width="{max(x(b) - x(a), 0):.1f}" '
                           f'height="{band}" fill="var(--s{_ci(series[k], k)})"><title>{_e(lab)}, '
                           f'{_e(s["name"])}: {_e(_full(v, cur))}</title></rect>')
            total = sum(vals[k][i] for k in range(len(series)))
            out.append(f'<text x="{x(max(pos, 0)) + 6:.1f}" y="{y0 + band / 2 + 4:.1f}" '
                       f'font-size="11.5" fill="var(--ink2)" class="num">{_e(_short(total))}</text>')
        else:
            h = band / len(series)
            for k, s in enumerate(series):
                v = s["values"][i]
                if v is None:
                    continue
                a, b = (x(0), x(v)) if v >= 0 else (x(v), x(0))
                yy = y0 + h * k
                out.append(f'<rect x="{a:.1f}" y="{yy:.1f}" width="{max(b - a, .5):.1f}" '
                           f'height="{h - (2 if len(series) > 1 else 0):.1f}" fill="var(--s{_ci(series[k], k)})">'
                           f'<title>{_e(lab)}{", " + _e(s["name"]) if len(series) > 1 else ""}: '
                           f'{_e(_full(v, cur))}</title></rect>')
                tx, anchor = (b + 6, "start") if v >= 0 else (a - 6, "end")
                out.append(f'<text x="{tx:.1f}" y="{yy + h / 2 + 4 - (1 if len(series) > 1 else 0):.1f}" '
                           f'font-size="{11 if len(series) > 1 else 11.5}" fill="var(--ink2)" '
                           f'text-anchor="{anchor}" class="num">{_e(_short(v))}</text>')
    out.append(f'<line x1="{x(0):.1f}" x2="{x(0):.1f}" y1="{top - 6}" y2="{H - 6:.0f}" '
               'stroke="var(--ink2)" stroke-width="1"/></svg>')
    return _legend(series) + "".join(out)


def _vbar(chart: Mapping[str, Any], W: int = 760) -> str:
    """Columns (a time axis, few categories) and lines."""
    labels = [rm.text_of(x) if x is not None else "Not recorded" for x in chart["labels"]]
    series = list(chart["series"])
    kind = chart["kind"]
    stacked = bool((chart.get("spec") or {}).get("stacked"))
    cur = chart.get("currency")
    H, left, top, bottom = 300, 56, 16, 44
    vals = [[v for v in s["values"]] for s in series]
    flat = [v for s in vals for v in s if v is not None]
    if stacked:
        flat += [sum(max(s[i] or 0, 0) for s in vals) for i in range(len(labels))]
    ticks = _nice_ticks(min(flat + [0]), max(flat + [0]))
    lo, hi = ticks[0], ticks[-1]
    pw, ph = W - left - 12, H - top - bottom

    def y(v: float) -> float:
        return top + ph - (v - lo) / (hi - lo or 1) * ph

    step = pw / max(len(labels), 1)
    out = [f'<svg viewBox="0 0 {W} {H}" role="img" font-family="Report Sans, sans-serif" aria-label="{_e(chart.get("title"))}">']
    for t in ticks:
        out.append(f'<line x1="{left}" x2="{W - 12}" y1="{y(t):.1f}" y2="{y(t):.1f}" '
                   f'stroke="var(--rule)"/><text x="{left - 8}" y="{y(t) + 4:.1f}" font-size="11" '
                   f'fill="var(--muted)" text-anchor="end" class="num">{_e(_short(t))}</text>')
    every = max(1, math.ceil(len(labels) / 12))
    for i, lab in enumerate(labels):
        if i % every == 0:
            out.append(f'<text x="{left + step * (i + .5):.1f}" y="{H - bottom + 18}" font-size="11.5" '
                       f'fill="var(--ink2)" text-anchor="middle">{_e(_label_short(lab))}</text>')
    if kind in ("line", "area"):
        for k, s in enumerate(vals):
            pts = [(left + step * (i + .5), y(v)) for i, v in enumerate(s) if v is not None]
            if not pts:
                continue
            path = " ".join(f"{'M' if j == 0 else 'L'}{px:.1f},{py:.1f}" for j, (px, py) in enumerate(pts))
            if kind == "area":
                out.append(f'<path d="{path} L{pts[-1][0]:.1f},{y(max(lo, 0)):.1f} '
                           f'L{pts[0][0]:.1f},{y(max(lo, 0)):.1f}Z" fill="var(--s{_ci(series[k], k)})" opacity=".14"/>')
            out.append(f'<path d="{path}" fill="none" stroke="var(--s{_ci(series[k], k)})" stroke-width="2.2" '
                       'stroke-linejoin="round" stroke-linecap="round"/>')
            for i, v in enumerate(s):
                if v is not None and len(pts) <= 40:
                    out.append(f'<circle cx="{left + step * (i + .5):.1f}" cy="{y(v):.1f}" r="3" '
                               f'fill="var(--paper)" stroke="var(--s{_ci(series[k], k)})" stroke-width="2">'
                               f'<title>{_e(labels[i])}: {_e(_full(v, cur))}</title></circle>')
    else:
        bw = step * (.62 if stacked or len(series) == 1 else .78)
        for i in range(len(labels)):
            x0 = left + step * i + (step - bw) / 2
            base = 0.0
            for k, s in enumerate(vals):
                v = s[i]
                if v is None:
                    continue
                if stacked:
                    a, b = base, base + v
                    base = b
                    xx, w = x0, bw
                else:
                    a, b = 0, v
                    w = bw / len(series)
                    xx = x0 + w * k
                out.append(f'<rect x="{xx:.1f}" y="{min(y(a), y(b)):.1f}" width="{w - 1:.1f}" '
                           f'height="{abs(y(b) - y(a)):.1f}" fill="var(--s{_ci(series[k], k)})"><title>'
                           f'{_e(labels[i])}: {_e(_full(v, cur))}</title></rect>')
    out.append(f'<line x1="{left}" x2="{W - 12}" y1="{y(max(lo, 0)):.1f}" y2="{y(max(lo, 0)):.1f}" '
               'stroke="var(--ink2)"/></svg>')
    return _legend(series) + "".join(out)


def _label_short(text: str) -> str:
    day = rm.iso_day(text)
    if day:
        return rm.shown(day, {"type": "date"})
    return text if len(text) <= 16 else text[:15] + "…"


def _waterfall(chart: Mapping[str, Any], W: int = 760) -> str:
    labels = [rm.text_of(x) for x in chart["labels"]]
    vals = [v or 0.0 for v in chart["series"][0]["values"]]
    total = chart.get("total") or {"label": "Total", "value": sum(vals)}
    cur = chart.get("currency")
    bars, run = [], 0.0
    for lab, v in zip(labels, vals):
        bars.append((lab, run, run + v, "up" if v >= 0 else "down", v))
        run += v
    bars.append((rm.text_of(total["label"]), 0.0, float(total["value"]), "total", float(total["value"])))
    H, left, top, bottom = 300, 56, 22, 44
    ticks = _nice_ticks(min([0.0] + [min(a, b) for _, a, b, _, _ in bars]),
                        max([0.0] + [max(a, b) for _, a, b, _, _ in bars]))
    lo, hi = ticks[0], ticks[-1]
    pw, ph = W - left - 12, H - top - bottom

    def y(v: float) -> float:
        return top + ph - (v - lo) / (hi - lo or 1) * ph

    step = pw / len(bars)
    bw = min(step * .56, 120)
    out = [f'<svg viewBox="0 0 {W} {H}" role="img" font-family="Report Sans, sans-serif" aria-label="{_e(chart.get("title"))}">']
    for t in ticks:
        out.append(f'<line x1="{left}" x2="{W - 12}" y1="{y(t):.1f}" y2="{y(t):.1f}" stroke="var(--rule)"/>'
                   f'<text x="{left - 8}" y="{y(t) + 4:.1f}" font-size="11" fill="var(--muted)" '
                   f'text-anchor="end" class="num">{_e(_short(t))}</text>')
    for i, (lab, a, b, tone, v) in enumerate(bars):
        x0 = left + step * i + (step - bw) / 2
        out.append(f'<rect x="{x0:.1f}" y="{min(y(a), y(b)):.1f}" width="{bw:.1f}" '
                   f'height="{max(abs(y(b) - y(a)), 1):.1f}" fill="var(--{tone})"><title>{_e(lab)}: '
                   f'{_e(_full(v, cur))}</title></rect>')
        out.append(f'<text x="{x0 + bw / 2:.1f}" y="{min(y(a), y(b)) - 7:.1f}" font-size="12" '
                   f'font-weight="560" fill="var(--ink)" text-anchor="middle" class="num">'
                   f'{_e(_full(v, cur) if abs(v) < 1e6 else _short(v))}</text>')
        if i < len(bars) - 1:
            nx = left + step * (i + 1) + (step - bw) / 2
            out.append(f'<line x1="{x0 + bw:.1f}" x2="{nx:.1f}" y1="{y(b):.1f}" y2="{y(b):.1f}" '
                       'stroke="var(--muted)" stroke-dasharray="2 3"/>')
        words = _wrap(lab, 18)
        for j, w in enumerate(words[:2]):
            out.append(f'<text x="{x0 + bw / 2:.1f}" y="{H - bottom + 18 + 14 * j}" font-size="12" '
                       f'fill="var(--ink2)" text-anchor="middle"'
                       f'{" font-weight=\"600\"" if tone == "total" else ""}>{_e(w)}</text>')
    out.append(f'<line x1="{left}" x2="{W - 12}" y1="{y(0):.1f}" y2="{y(0):.1f}" stroke="var(--ink2)"/></svg>')
    return "".join(out)


def _wrap(text: str, width: int) -> list[str]:
    lines, cur = [], ""
    for word in text.split():
        if cur and len(cur) + 1 + len(word) > width:
            lines.append(cur)
            cur = word
        else:
            cur = f"{cur} {word}".strip()
    if cur:
        lines.append(cur)
    if len(lines) > 2:
        lines = [lines[0], " ".join(lines[1:])[:width - 1] + "…"]
    return lines


# ------------------------------------------------------------------------------ tables

def _head(col: Mapping[str, Any]) -> str:
    name = rm.text_of(col.get("name"))
    if col.get("type") == "money" and col.get("currency") \
            and col["currency"].lower() not in name.lower():
        name = f"{name} ({col['currency']})"
    return name


def _cell(cell: Any, col: Mapping[str, Any]) -> str:
    text = rm.shown(cell, col)
    numeric = col.get("type") in rm.NUMERIC
    cls = ["n"] if numeric else []
    if numeric or col.get("type") in ("date", "id") or len(text) <= 22:
        cls.append("w")
    elif len(text) > 60:
        cls.append("long")
    inner = _e(text)
    if isinstance(cell, Mapping) and str(cell.get("url") or "").startswith(("http://", "https://")):
        inner = f'<a href="{_e(cell["url"])}" target="_blank" rel="noreferrer">{inner}</a>'
    return f'<td class="{" ".join(cls)}">{inner}</td>'


def table_html(columns: Sequence[Mapping[str, Any]], rows: Sequence[Sequence[Any]],
               totals: Mapping[str, Any], *, key: str, first: Optional[int] = FIRST_ROWS) -> str:
    head = "".join(f'<th class="{"n" if c.get("type") in rm.NUMERIC else ""}">{_e(_head(c))}</th>'
                   for c in columns)
    body = []
    for r, row in enumerate(rows):
        extra = first is not None and r >= first
        body.append(f'<tr{" class=\"extra\"" if extra else ""}>'
                    + "".join(_cell(row[c] if c < len(row) else None, col)
                              for c, col in enumerate(columns)) + "</tr>")
    foot = ""
    if totals and len(rows) > 1:
        label_at = next((c for c in range(len(columns)) if str(c) not in totals), None)
        foot = "<tfoot><tr>" + "".join(
            f'<td class="n w">{_e(rm.shown(totals[str(c)], col))}</td>' if str(c) in totals
            else f'<td>{"Total" if c == label_at else ""}</td>'
            for c, col in enumerate(columns)) + "</tr></tfoot>"
    more = ""
    toggle = ""
    if first is not None and len(rows) > first:
        toggle = f'<input type="checkbox" class="more" id="m-{key}">'
        more = (f'<label class="more-l" for="m-{key}"><span class="open">Show all '
                f'{len(rows):,} rows</span><span class="shut">Show the first {first}</span></label>')
    return (f'{toggle}<div class="tbl-wrap"><table><thead><tr>{head}</tr></thead>'
            f'<tbody>{"".join(body)}</tbody>{foot}</table></div>{more}')


