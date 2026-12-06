"""A designed page (``report_page``) as a PDF: printed by its own print CSS on A4, by WeasyPrint (pinned in ``deploy/requirements-report-pdf.txt``) or, where it is
not installed, by a headless Chromium (``PLX_REPORT_CHROMIUM`` or one on the PATH). A page
whose content runs past the printed width is never handed out: ``overflow`` names what
runs over and ``report_files.make_page`` refuses it (``PdfRefused``), so a clipped figure or column cannot
reach a reader. Neither engine: ``PdfRefused("pdf_unavailable")`` (the caller says so and
makes the Word file).

The printer never reaches outside the document: every WeasyPrint document is made by
``weasy_html``, whose fetcher serves only ``data:`` addresses (the embedded font) and refuses
anything else, and a document that asked for anything else is refused
(``PdfRefused("pdf_outside_address")``), never printed without it; Chromium prints under a
content policy of the same rule with every host name unresolvable. Evidence: isolated-fixture."""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Optional


LOG = logging.getLogger("operating.report_pdf")
CHROMIUM_SECONDS = 120
SLACK = 8.0   # CSS px a box may sit past the content edge (into the margin, never off the paper)


class PdfRefused(ValueError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code, self.detail = code, detail


def _weasy() -> Any:
    try:
        import weasyprint  # type: ignore[import-not-found]
    except ImportError:
        return None
    return weasyprint


# Chromium: the same rule as the report route's own policy, and no host resolves
PRINT_CSP = ("default-src 'none'; style-src 'unsafe-inline'; font-src data:; img-src data:; "
             "base-uri 'none'; form-action 'none'")


class _Refusals(list):  # type: ignore[type-arg]
    """The outside addresses a document asked the printer for (each one refused)."""


def _fetcher(weasy: Any, refused: _Refusals) -> Any:
    """A WeasyPrint fetcher that serves ``data:`` only and refuses (and records) the rest."""

    def allowed(url: str) -> bool:
        return str(url or "").strip().lower().startswith("data:")

    base = getattr(getattr(weasy, "urls", None), "URLFetcher", None)
    if base is not None:   # WeasyPrint 66+ (pinned 70): a URLFetcher subclass
        class DataOnly(base):  # type: ignore[misc, valid-type]
            def fetch(self, url: str, headers: Any = None) -> Any:
                if not allowed(url):
                    refused.append(str(url)[:200])
                    LOG.warning("report print: refused an outside address %r", str(url)[:200])
                    raise ValueError("a report document reads nothing outside itself")
                return super().fetch(url, headers)
        return DataOnly(allowed_protocols=("data",), allow_redirects=False)

    def fetch(url: str) -> Any:   # older WeasyPrint: a plain function
        if not allowed(url):
            refused.append(str(url)[:200])
            LOG.warning("report print: refused an outside address %r", str(url)[:200])
            raise ValueError("a report document reads nothing outside itself")
        return weasy.default_url_fetcher(url)
    return fetch


def _checked(refused: _Refusals) -> None:
    if refused:
        raise PdfRefused("pdf_outside_address",
                         "the document asks for " + ", ".join(dict.fromkeys(refused))[:300])


def render(html: str) -> Any:
    """The document laid out by WeasyPrint (``.pages``), reading nothing outside itself."""
    weasy = _weasy()
    if weasy is None:
        raise PdfRefused("pdf_unavailable", "WeasyPrint is not installed")
    refused = _Refusals()
    doc = weasy.HTML(string=html, url_fetcher=_fetcher(weasy, refused)).render()
    _checked(refused)
    return doc


def overflow(html: str, *, height: bool = False) -> list[str]:
    """What on the printed pages runs past the page's content width (WeasyPrint's layout):
    one line per box, "page 1: div.figs 612px > 595px"; ``height``: also past its foot (a
    slide is one page and holds what fits). Empty: everything fits."""
    doc = render(html)
    found: list[str] = []
    for n, page in enumerate(doc.pages, 1):
        box = page._page_box
        right = box.content_box_x() + box.width
        foot = box.content_box_y() + box.height
        stack = [box]
        while stack:
            b = stack.pop()
            kids = getattr(b, "children", None) or []
            stack.extend(kids)
            x, w = getattr(b, "position_x", None), None
            try:
                w = b.margin_width()
            except (AttributeError, TypeError):
                continue
            if x is None or w is None:
                continue
            edge = x + w - (getattr(b, "margin_right", 0) or 0)
            low = None
            if height:
                try:
                    low = (getattr(b, "position_y", 0) or 0) + b.margin_height() \
                        - (getattr(b, "margin_bottom", 0) or 0)
                except (AttributeError, TypeError):
                    low = None
            if low is not None and low > foot + SLACK and type(b).__name__ not in (
                    "PageBox", "MarginBox") and getattr(b, "element_tag", "") not in ("html", "body"):
                found.append(f"page {n}: {getattr(b, 'element_tag', '') or type(b).__name__} "
                             f"runs {low - foot:.0f}px past the foot")
            if edge > right + SLACK and type(b).__name__ not in ("PageBox", "MarginBox"):
                tag = getattr(b, "element_tag", "") or type(b).__name__
                cls = ""
                el = getattr(b, "element", None)
                if el is not None and el.get("class"):
                    cls = "." + ".".join(str(el.get("class")).split())
                found.append(f"page {n}: {tag}{cls} {edge:.0f}px > {right:.0f}px")
    return found


def _chromium() -> Optional[str]:
    named = os.environ.get("PLX_REPORT_CHROMIUM")
    if named and os.access(named, os.X_OK):
        return named
    for name in ("chromium", "chromium-browser", "google-chrome", "chrome-headless-shell"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _print_chromium(chrome: str, html: str) -> bytes:
    with tempfile.TemporaryDirectory(prefix="plx-report-") as tmp:
        src, out = Path(tmp) / "report.html", Path(tmp) / "report.pdf"
        policy = f'<meta http-equiv="Content-Security-Policy" content="{PRINT_CSP}">'
        at = html.find("<head>")
        html = (html[:at + 6] + policy + html[at + 6:]) if at >= 0 else policy + html
        src.write_text(html, "utf-8")
        cmd = [chrome, "--headless=new", "--disable-gpu", "--no-pdf-header-footer",
               "--host-resolver-rules=MAP * ~NOTFOUND",
               f"--user-data-dir={tmp}/profile", f"--print-to-pdf={out}", src.as_uri()]
        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=CHROMIUM_SECONDS)
        except (subprocess.SubprocessError, OSError) as err:
            raise PdfRefused("pdf_failed", f"Chromium: {type(err).__name__}") from None
        if not out.is_file():
            raise PdfRefused("pdf_failed", "Chromium wrote no file")
        return out.read_bytes()


def html_pdf(html: str) -> bytes:
    """Any page of ours (already checked) printed by WeasyPrint, or by Chromium."""
    weasy = _weasy()
    if weasy is not None:
        refused = _Refusals()
        pdf = weasy.HTML(string=html, url_fetcher=_fetcher(weasy, refused)).write_pdf()
        _checked(refused)
        return pdf
    chrome = _chromium()
    if chrome is None:
        raise PdfRefused("pdf_unavailable", "neither WeasyPrint nor Chromium is installed")
    return _print_chromium(chrome, html)


def pngs(pdf_bytes: bytes, dpi: int = 144) -> list[bytes]:
    """Each page of a PDF as a PNG (poppler's pdftoppm, on the host with the PDF engine)."""
    tool = shutil.which("pdftoppm")
    if tool is None:
        raise PdfRefused("pdf_unavailable", "pdftoppm (poppler-utils) is not installed")
    with tempfile.TemporaryDirectory(prefix="plx-slides-") as tmp:
        src = Path(tmp) / "deck.pdf"
        src.write_bytes(pdf_bytes)
        try:
            subprocess.run([tool, "-r", str(dpi), "-png", str(src), f"{tmp}/s"], check=True,
                           capture_output=True, timeout=CHROMIUM_SECONDS)
        except (subprocess.SubprocessError, OSError) as err:
            raise PdfRefused("pdf_failed", f"pdftoppm: {type(err).__name__}") from None
        return [p.read_bytes() for p in sorted(Path(tmp).glob("s-*.png"),
                                               key=lambda p: int(p.stem.split("-")[-1]))]
