"""The company's own logo (``company_logo``): kept only when safe, read back against its
digest. Evidence: isolated-fixture."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from operator_api import company_logo as cl

LOGO = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 40 10"><defs><clipPath id="c">'
        b'<rect width="40" height="10"/></clipPath></defs><g clip-path="url(#c)">'
        b'<path d="M0 0H40V10H0Z" fill="#2a7" style="fill:url(#c)"/></g></svg>')


class Logo(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)

    def test_the_logo_is_kept_only_when_safe_and_read_back_whole(self):
        meta = cl.install(self.state, LOGO, {"handle": "sharepoint://d/i@v", "path":
                                             "/Brand Guidelines/letterhead.docx",
                                             "member": "word/media/image6.svg"})
        logo = cl.load(self.state)
        self.assertEqual((logo["sha256"], logo["source"]["path"], logo["mime"]),
                         (meta["sha256"], "/Brand Guidelines/letterhead.docx", "image/svg+xml"))
        for bad in (b'<svg xmlns="http://www.w3.org/2000/svg"><script>x()</script></svg>',
                    b'<svg xmlns="http://www.w3.org/2000/svg" onload="x()"/>',
                    b'<svg xmlns="http://www.w3.org/2000/svg" xmlns:l="http://www.w3.org/1999'
                    b'/xlink"><image l:href="https://evil.example/x.png"/></svg>',
                    b'<!DOCTYPE svg [<!ENTITY e "x">]><svg xmlns="http://www.w3.org/2000/svg"/>',
                    b'<svg xmlns="http://www.w3.org/2000/svg"><foreignObject/></svg>',
                    # CSS that loads, read as a browser reads it (escapes and comments)
                    b'<svg xmlns="http://www.w3.org/2000/svg"><rect style="fill:u\\72l(http'
                    b'://e.example/x)"/></svg>',
                    b'<svg xmlns="http://www.w3.org/2000/svg"><rect style="fill:ur/**/l('
                    b'//e.example/x)"/></svg>',
                    b'<svg xmlns="http://www.w3.org/2000/svg"><rect style="@\\69mport x"/></svg>',
                    b'<svg xmlns="http://www.w3.org/2000/svg"><rect style="b:image-set(a)"/></svg>',
                    b'GIF89a', b''):
            with self.assertRaises(cl.LogoRefused, msg=bad):
                cl.install(self.state, bad, {})
        self.assertEqual(cl.load(self.state)["sha256"], meta["sha256"])   # the kept one stays
        (self.state / "doc-style" / meta["file"]).write_bytes(LOGO + b" ")   # damaged
        with self.assertLogs("operator_api.company_logo", "WARNING"):
            self.assertIsNone(cl.load(self.state))

    def test_the_logo_uploaded_on_the_artifacts_page_is_the_one_a_build_gets(self):
        """Owner 12-14: the logo the company uploaded (Brand & Logo) is the one a file Ask
        builds may carry; an installed original wins; an unsafe upload is never given."""
        import base64
        kit = self.state / "brand-kit"
        kit.mkdir()

        def upload(data: bytes, mime: str = "image/svg+xml") -> None:
            (kit / "brand_kit.json").write_text(json.dumps({
                "company_name": "Acme", "logo_filename": "mark.svg", "logo_data_url":
                f"data:{mime};base64," + base64.b64encode(data).decode()}))
        self.assertIsNone(cl.load(self.state))
        upload(LOGO)
        got = cl.load(self.state)
        self.assertEqual((got["mime"], got["source"]["uploaded"]), ("image/svg+xml", "mark.svg"))
        upload(b'<svg xmlns="http://www.w3.org/2000/svg"><script>x()</script></svg>')
        with self.assertLogs("operator_api.company_logo", "WARNING"):
            self.assertIsNone(cl.load(self.state))
        webp = b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"\x00" * 8
        upload(webp, "image/webp")
        self.assertEqual(cl.load(self.state)["mime"], "image/webp")
        installed = cl.install(self.state, LOGO, {"path": "/Brand/logo.svg"})
        self.assertEqual(cl.load(self.state)["sha256"], installed["sha256"])


if __name__ == "__main__":
    unittest.main()
