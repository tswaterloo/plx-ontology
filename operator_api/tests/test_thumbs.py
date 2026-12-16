"""The library's thumbnail picture (``operator_api.thumbs``): the top of the file at a legible
scale, its own colour and its own title (owner 12-15: whole pages shrunk into white boxes)."""
from __future__ import annotations

import io
import unittest

from operator_api import thumbs

try:
    from PIL import Image, ImageDraw
except ImportError:  # pragma: no cover - the cut needs Pillow (module doc)
    Image = None


def page(width=1275, height=1650, ground=(255, 255, 255), bar=(37, 99, 235)):
    """A printed page: margins, a dark heading near the top-left, a coloured bar under it."""
    im = Image.new("RGB", (width, height), ground)
    d = ImageDraw.Draw(im)
    d.rectangle((150, 150, 700, 210), fill=(20, 20, 20))        # the heading
    d.rectangle((150, 260, 1100, 420), fill=bar)                 # a chart's bar
    d.rectangle((150, 1400, 400, 1420), fill=(20, 20, 20))      # a footer, far below
    out = io.BytesIO()
    im.save(out, "PNG")
    return out.getvalue()


@unittest.skipIf(Image is None, "Pillow is not installed here")
class Framed(unittest.TestCase):
    def test_the_top_of_what_is_on_the_page_fills_the_card_sharp_and_its_colour_is_kept(self):
        png, tone = thumbs.framed(page())
        im = Image.open(io.BytesIO(png)).convert("RGB")
        self.assertEqual(im.size, (thumbs.OUT_WIDTH, round(thumbs.OUT_WIDTH / thumbs.ASPECT)))
        # cut at the content's top-left: the heading sits near the corner, not 150 px of margin
        # into a shrunk page, and is drawn larger than on the page (its width 550 px of 1275)
        dark = [x for x in range(im.size[0]) if sum(im.getpixel((x, 40))) < 150]
        self.assertTrue(dark and dark[0] < 80, dark[:3])
        self.assertGreater(len(dark), 550 * thumbs.OUT_WIDTH / 1275)
        self.assertEqual(tone, "#2563eb")

    def test_a_page_with_no_colour_keeps_none_and_a_dark_page_is_cut_against_its_own_ground(self):
        _png, tone = thumbs.framed(page(bar=(90, 90, 90)))
        self.assertIsNone(tone)                       # the card stays neutral, never invented
        png, _tone = thumbs.framed(page(ground=(18, 18, 18), bar=(220, 38, 38)))
        im = Image.open(io.BytesIO(png)).convert("RGB")
        self.assertEqual(im.getpixel((im.size[0] - 2, im.size[1] - 2)), (18, 18, 18))

    def test_a_small_page_is_never_enlarged(self):
        im = Image.new("RGB", (300, 200), (255, 255, 255))
        ImageDraw.Draw(im).rectangle((20, 20, 220, 40), fill=(20, 20, 20))
        buf = io.BytesIO()
        im.save(buf, "PNG")
        png, _tone = thumbs.framed(buf.getvalue())
        out = Image.open(io.BytesIO(png)).convert("RGB")
        dark = [x for x in range(out.size[0]) if sum(out.getpixel((x, 25))) < 150]
        self.assertEqual(len(dark), 201)            # drawn at its own size, not blown up

    def test_bytes_that_are_no_picture_are_kept_as_drawn(self):
        self.assertEqual(thumbs.framed(b"PNG"), (b"PNG", None))


class Sandbox(unittest.TestCase):
    def test_a_page_is_drawn_in_the_build_sandbox_with_no_network(self):
        """A page's scripts run to draw it: only ever inside ``file_build.run``'s sandbox,
        whose namespace has no network (``--unshare-net``)."""
        from unittest import mock
        from operator_api import file_build
        seen: list[list[str]] = []

        def popen(cmd, **kw):
            seen.append(list(cmd))
            raise OSError("not run in this test")
        with mock.patch.object(file_build, "_chromium", lambda: "/opt/chrome/chrome"), \
                mock.patch.object(file_build.shutil, "which", lambda name: "/usr/bin/" + name), \
                mock.patch.object(file_build, "_scope", lambda: False), \
                mock.patch.object(file_build.subprocess, "Popen", popen):
            with self.assertRaises(RuntimeError):
                thumbs._page_png(b"<html><script>fetch('https://x.example')</script></html>")
        self.assertEqual(len(seen), 1)
        cmd = seen[0]
        self.assertIn("/usr/bin/bwrap", cmd)
        self.assertIn("--unshare-net", cmd)
        self.assertLess(cmd.index("--unshare-net"), cmd.index("/opt/chrome/chrome"))


class SheetGrid(unittest.TestCase):
    def grid(self, cells, **sheet):
        return {"styles": [{}, {"b": True, "bg": "#1f4e78", "c": "#ffffff"}],
                "sheets": [{"name": "Empty", "cells": []},
                           {"name": "AP", "cells": cells, "cols": [], "default_col_px": 64,
                            **sheet}]}

    def draw(self, grid):
        from unittest import mock
        from operator_api import file_pages
        with mock.patch.object(file_pages, "grid", lambda name, data: grid):
            return thumbs.sheet_html("ap.xlsx", b"PK")

    def test_a_sheet_is_its_used_range_as_excel_shows_it_never_a_blank_grid(self):
        # 12-15 live: a title in A1 and the data from row 4, column C, drawn as a 14 x 8 grid
        # from A1 with blank rows and narrow empty columns
        cells = [[0, 0, "Robertet Sage AP (vendor ROBE11, Robertet, Inc.)", 0, "s"],
                 [3, 2, "Invoice", 1, "s"], [3, 3, "Amount", 1, "s"],
                 [4, 2, "INV-10422 <draft>", 0, "s"], [4, 3, "612,400", 0, "n"],
                 [80, 2, "far below", 0, "s"], [3, 40, "far right", 0, "s"]]
        page = self.draw(self.grid(cells))
        self.assertIn('colspan="4"', page)                   # A1's title runs on, as in Excel
        self.assertIn("Robertet Sage AP (vendor ROBE11, Robertet, Inc.)", page)
        self.assertEqual(page.count("<tr>"), 1 + 5)          # its rows 1-5 only, no padding
        self.assertNotIn(">6</th>", page)
        self.assertIn("background:#1f4e78", page)            # the file's own header fill
        self.assertIn("text-align:right", page)              # a number to the right
        self.assertIn("INV-10422 &lt;draft&gt;", page)       # text never runs as markup
        self.assertNotIn("far below", page)
        self.assertNotIn("far right", page)
        widths = [int(w) for w in __import__("re").findall(r'<th style="width:(\d+)px">[A-Z]', page)]
        self.assertGreater(widths[2], 64)                    # autofit: "INV-10422 <draft>"

    def test_a_used_range_starting_lower_and_right_starts_the_picture_there(self):
        page = self.draw(self.grid([[9, 5, "Q1", 0, "s"], [10, 5, "1.82", 0, "n"]]))
        self.assertIn("<th>10</th>", page)                   # its first row, numbered as Excel
        self.assertIn(">F</th>", page)
        self.assertNotIn(">A</th>", page)

    def test_a_workbook_opening_on_a_one_line_tab_shows_its_fullest_sheet(self):
        page = self.draw({"styles": [{}], "sheets": [
            {"name": "Summary", "cells": [[0, 0, "See the other tabs", 0, "s"]]},
            {"name": "Hidden", "hidden": True, "cells": [[r, 0, f"h{r}", 0, "s"] for r in range(50)]},
            {"name": "Invoices", "cells": [[r, 0, f"INV-{r}", 0, "s"] for r in range(5)]}]})
        self.assertIn("INV-4", page)
        self.assertNotIn("See the other tabs", page)
        self.assertNotIn("h1<", page)                        # a hidden sheet never shown

    def test_a_workbook_with_no_cells_is_said(self):
        with self.assertRaises(RuntimeError):
            self.draw({"sheets": [{"name": "E", "cells": [[0, 0, "  ", 0, "s"]]}]})


class KeptAndBackfilled(unittest.TestCase):
    def setUp(self):
        import tempfile
        from unittest import mock
        from operating import made_store as made
        self.tmp = tempfile.mkdtemp(prefix="test-thumbs-")
        self.drawn: list[bytes] = []
        self.patches = [mock.patch.object(thumbs, "_draw", lambda name, kind, data: (
            self.drawn.append(data) or (_ for _ in ()).throw(RuntimeError("no browser here"))
            if data == b"broken" else self.drawn.append(data) or page()))]
        for p in self.patches:
            p.start()
        self.hooks = list(made.ON_FILE_KEPT)
        self.store = made.MadeStore.memory()

    def tearDown(self):
        from operating import made_store as made
        for p in self.patches:
            p.stop()
        made.ON_FILE_KEPT[:] = self.hooks
        thumbs._HOME[0] = None

    def _file(self, name, kind, body, item_kind="file"):
        from operating import made_store as made
        return self.store.create(kind=item_kind, title=name, owner_key="k", owner_name="K",
                                 owner_ids=["k"], origin="assist", body=body, name=name,
                                 source="assist", file_kind=kind, file_id=made.file_id_of(body))

    def test_every_kept_file_starts_its_thumbnail_and_the_backfill_draws_the_rest_once(self):
        import time
        # kept before the library was registered: no thumbnail yet (an older file)
        self._file("old.pdf", "pdf", b"old pdf")
        self._file("a.zip", "zip", b"zip bytes")                 # a kind with no thumbnail
        self._file("bad.docx", "docx", b"broken", "doc")         # cannot be drawn
        thumbs.register(self.tmp)                                # kept under <state>/thumbs
        self._file("new.xlsx", "xlsx", b"new sheet", "sheet")    # kept now: started at once
        for _ in range(100):
            if thumbs.drawn(b"new sheet"):
                break
            time.sleep(0.05)
        self.assertTrue(thumbs.drawn(b"new sheet"))
        self.assertTrue((thumbs._root() / f"thumb3-{__import__('hashlib').sha256(b'new sheet').hexdigest()}.png").is_file())
        said: list[str] = []
        counts = thumbs.backfill(self.store, dry_run=True, say=said.append)
        self.assertEqual(counts, {"files": 4, "kept": 1, "drawn": 2, "failed": 0, "none": 1})
        self.assertFalse(thumbs.drawn(b"old pdf"))               # a dry run draws nothing
        counts = thumbs.backfill(self.store, say=said.append)
        self.assertEqual(counts, {"files": 4, "kept": 1, "drawn": 1, "failed": 1, "none": 1})
        self.assertTrue(thumbs.drawn(b"old pdf"))
        self.assertTrue(any("bad.docx" in s or "no browser here" in s for s in said), said)
        again = thumbs.backfill(self.store, say=said.append)
        self.assertEqual((again["kept"], again["drawn"]), (2, 0))  # never drawn twice


class RegisterAtApiStart(unittest.TestCase):
    """``register`` runs inside ``create_app`` under the API unit's sandbox: what it does there
    must never stop the API from starting (12-15: both warm switches of 06aecd9be5 failed on
    ``PermissionError: [Errno 1] Operation not permitted: '/data/plx-state/thumbs'``)."""

    def tearDown(self):
        thumbs._HOME[0] = None

    def test_the_folder_is_made_under_the_units_set_id_filter(self):
        """RestrictSUIDSGID=true refuses (EPERM) any mkdir whose mode asks for a set-id bit,
        as its seccomp filter does; the folder is made without one."""
        import errno
        import os
        import tempfile
        from unittest import mock
        state = tempfile.mkdtemp(prefix="test-thumbs-sgid-")
        real = os.mkdir

        def filtered(path, mode=0o777, *a, **kw):
            if mode & 0o6000:
                raise PermissionError(errno.EPERM, "Operation not permitted", str(path))
            return real(path, mode, *a, **kw)
        with mock.patch.object(os, "mkdir", filtered):
            thumbs.register(state)
        home = os.path.join(state, "thumbs")
        self.assertTrue(os.path.isdir(home))
        self.assertEqual(thumbs._root(), __import__("pathlib").Path(home))
        self.assertFalse(os.stat(home).st_mode & 0o7002)           # no set-id, never world-writable

    def test_a_folder_that_cannot_be_made_is_said_and_the_api_still_starts(self):
        import errno
        import os
        import tempfile
        from unittest import mock
        state = tempfile.mkdtemp(prefix="test-thumbs-ro-")

        def refused(path, *a, **kw):
            raise PermissionError(errno.EROFS, "Read-only file system", str(path))
        with mock.patch.object(os, "mkdir", refused), \
                self.assertLogs("operator_api.thumbs", "WARNING") as said:
            thumbs.register(state)                                  # no exception: the API starts
        self.assertIn("FALLBACK", said.output[0])
        self.assertIsNone(thumbs._HOME[0])
        self.assertNotEqual(thumbs._root(), __import__("pathlib").Path(state) / "thumbs")


class BackfillRunsAsTheService(unittest.TestCase):
    def test_it_refuses_another_user_and_its_files_are_readable_by_the_service_group(self):
        import os
        import stat
        import tempfile
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest import mock
        state = tempfile.mkdtemp(prefix="test-thumbs-own-")
        out = StringIO()
        with redirect_stdout(out):                                   # no thumbs folder yet
            self.assertEqual(thumbs.main(["backfill", "--state-dir", state, "--dry-run"]), 2)
        os.mkdir(os.path.join(state, "thumbs"))
        with mock.patch.object(os, "geteuid", lambda: os.stat(state).st_uid + 1), \
                redirect_stdout(out):                                # someone else
            self.assertEqual(thumbs.main(["backfill", "--state-dir", state, "--dry-run"]), 2)
        self.assertIn("run it as the API's own user", out.getvalue())
        old = os.umask(0o077)                                        # a strict service umask
        try:
            path = __import__("pathlib").Path(state) / "thumbs" / "x.png"
            thumbs._put(path, b"png")
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)


class TitlesAreBounded(unittest.TestCase):
    def docx(self, parts):
        import io
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for name, body in parts:
                z.writestr(name, body)
        return buf.getvalue()

    def test_a_stalled_title_read_is_ended_and_said_never_holding_a_worker(self):
        import subprocess
        from unittest import mock
        def stall(*a, **k):
            raise subprocess.TimeoutExpired(a[0], k.get("timeout"))
        with mock.patch("subprocess.run", stall), self.assertLogs("operator_api.thumbs", "WARNING") as said:
            self.assertIsNone(thumbs.title_of("x.pdf", "pdf", b"%PDF-1.4"))
        self.assertIn("ended", said.output[0])

    def test_a_title_is_read_in_a_child_process_within_its_bounds(self):
        import subprocess
        from unittest import mock
        seen = {}
        real = subprocess.run
        def spy(cmd, **kw):
            seen.update(kw, cmd=cmd)
            return real(cmd, **kw)
        with mock.patch("subprocess.run", spy):
            got = thumbs.title_of("a.html", "html", b"<title>Child read</title>")
        self.assertEqual(got, "Child read")
        self.assertEqual(seen["timeout"], thumbs.TITLE_SECONDS)
        self.assertEqual(seen["cmd"][1:4], ["-m", "operator_api.thumbs", "title"])

    def test_an_office_file_past_the_part_count_or_unpacked_budget_is_never_read(self):
        from unittest import mock
        from operating import doc_read
        title = b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:pPr><w:outlineLvl w:val="0"/></w:pPr><w:r><w:t>Real title</w:t></w:r></w:p></w:body></w:document>'
        ok = self.docx([("word/document.xml", title)])
        self.assertEqual(thumbs._office_title("docx", ok), "Real title")
        many = self.docx([("word/document.xml", title)] + [(f"p/{i}", b"") for i in range(30)])
        with mock.patch.object(thumbs, "MOST_ENTRIES", 20), self.assertRaises(ValueError):
            thumbs._office_title("docx", many)
        with mock.patch.object(doc_read, "MAX_UNZIPPED", 50), self.assertRaises(ValueError):
            thumbs._office_title("docx", ok)                    # unpacks past the budget


class Titles(unittest.TestCase):
    def test_a_files_own_title(self):
        self.assertEqual(thumbs.title_of("a.html", "html", b"<html><head><title> Petra  FY\ngrowth "
                                         b"</title></head><body><h1>x</h1></body></html>"),
                         "Petra FY growth")
        self.assertEqual(thumbs.title_of("a.html", "html", b"<body><h1>Plant capacity</h1></body>"),
                         "Plant capacity")
        self.assertIsNone(thumbs.title_of("a.html", "html", b"<body><p>no title</p></body>"))
        self.assertIsNone(thumbs.title_of("t.xlsx", "xlsx", b"PK"))      # a sheet states none
        # a document's own first line of text, its markup marks dropped
        self.assertEqual(thumbs.title_of("b.md", "md", b"\n\n# Board update: December\nRevenue 2.64M"),
                         "Board update: December")
        # 12-15 live: a PDF titled "Page 1" (its first line, a running header); its title is the
        # text it sets largest, and a Word file's is its first top-level heading
        from operating import plain_files
        made = "Page 1\n\n# Top 5 Customers by Revenue - 2026 Year to Date\n\nRevenue 2.64M"
        for kind in ("pdf", "docx"):
            self.assertEqual(thumbs.title_of(f"x.{kind}", kind, plain_files.document(kind, made)),
                             "Top 5 Customers by Revenue - 2026 Year to Date", kind)
        # the reader's own part markers ([page 1], [slide 1]) are never a title
        from operating import plain_files
        for kind in ("pdf", "pptx", "docx"):
            self.assertEqual(thumbs.title_of(f"b.{kind}", kind, plain_files.document(
                kind, "# Board update: December\n\nRevenue 2.64M")), "Board update: December", kind)


if __name__ == "__main__":
    unittest.main()
