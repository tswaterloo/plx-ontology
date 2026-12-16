"""A person's own page (a living document, ``operating.living_doc.to_html``) printed as a PDF
by headless Chromium (``PLX_REPORT_CHROMIUM``, the host's unit names it, or one on the PATH).
Nothing of ours is added to the page: it prints as it is (owner 12-14: no house layout).

The printer never reaches outside the page: it prints under a content policy that loads
nothing but inline styles and ``data:`` fonts and images, with every host name
unresolvable. No browser: ``PdfRefused("pdf_unavailable")`` (the caller says so and offers
the Word file). Evidence: isolated-fixture (``operating/tests/test_html_print.py``)."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

CHROMIUM_SECONDS = 120
PRINT_CSP = ("default-src 'none'; style-src 'unsafe-inline'; font-src data:; img-src data:; "
             "base-uri 'none'; form-action 'none'")


class PdfRefused(ValueError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code, self.detail = code, detail


def chromium() -> Optional[str]:
    """The headless browser: ``PLX_REPORT_CHROMIUM``, else the first on PATH; None."""
    named = os.environ.get("PLX_REPORT_CHROMIUM")
    if named and os.access(named, os.X_OK):
        return named
    for name in ("chromium", "chromium-browser", "google-chrome", "chrome-headless-shell"):
        found = shutil.which(name)
        if found:
            return found
    return None


def html_pdf(html: str) -> bytes:
    """``html`` printed as a PDF (module doc); ``PdfRefused`` when it can't be."""
    chrome = chromium()
    if chrome is None:
        raise PdfRefused("pdf_unavailable", "no headless Chromium on this server")
    with tempfile.TemporaryDirectory(prefix="plx-print-") as tmp:
        src, out = Path(tmp) / "page.html", Path(tmp) / "page.pdf"
        policy = f'<meta http-equiv="Content-Security-Policy" content="{PRINT_CSP}">'
        at = html.find("<head>")
        src.write_text(html[:at + 6] + policy + html[at + 6:] if at >= 0 else policy + html,
                       "utf-8")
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


__all__ = ["PdfRefused", "chromium", "html_pdf"]
