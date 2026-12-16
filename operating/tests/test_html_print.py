"""``operating.html_print``: a person's page as a PDF by headless Chromium, loading nothing
from outside; no browser is said. Evidence: isolated-fixture."""
import unittest
from unittest import mock

from operating import html_print as hp


class Print(unittest.TestCase):
    def test_no_browser_is_said_never_a_page_of_ours(self):
        with mock.patch.object(hp, "chromium", return_value=None):
            with self.assertRaises(hp.PdfRefused) as got:
                hp.html_pdf("<html><head></head><body>x</body></html>")
        self.assertEqual(got.exception.code, "pdf_unavailable")

    def test_the_page_prints_under_a_policy_that_loads_nothing(self):
        seen = {}

        def run(cmd, **kw):
            page = [c for c in cmd if c.startswith("file://")][0][len("file://"):]
            seen["html"] = open(page, encoding="utf-8").read()
            seen["cmd"] = cmd
            out = [c for c in cmd if c.startswith("--print-to-pdf=")][0].split("=", 1)[1]
            open(out, "wb").write(b"%PDF-1.4 x")
        with mock.patch.object(hp, "chromium", return_value="/bin/chromium"), \
                mock.patch("subprocess.run", run):
            pdf = hp.html_pdf('<html><head></head><body><img src="https://e.example/x"></body></html>')
        self.assertTrue(pdf.startswith(b"%PDF"))
        self.assertIn(hp.PRINT_CSP, seen["html"])
        self.assertIn("--host-resolver-rules=MAP * ~NOTFOUND", seen["cmd"])

    @unittest.skipUnless(hp.chromium(), "no headless Chromium here")
    def test_a_real_page_prints(self):
        self.assertTrue(hp.html_pdf("<html><head></head><body><h1>Note</h1></body></html>")
                        .startswith(b"%PDF"))


if __name__ == "__main__":
    unittest.main()
