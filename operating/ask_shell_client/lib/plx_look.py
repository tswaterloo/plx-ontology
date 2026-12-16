"""``plx-look`` and ``plx-show`` inside the Ask workspace (``operating/ask_shell.py``): see a
file as the person sees it, the way an analyst renders a file and looks at the pictures.

``plx-look <file> [--pages 1,3-5] [--parts 1-4] [--dpi N]`` renders ``<file>`` to page
pictures under ``/work/.plx/look/<name>/`` (a spreadsheet: each sheet whole on one page, as
on screen; any other office file or an SVG drawing printed by LibreOffice; a PDF; a picture
as is), prints how many pages
there are and where each is, and shows the pages asked for (the first 4 when none are
named) to the model as images when the command ends. ``plx-show <picture>... [--parts
1-4]`` shows any picture in /work (a chart you drew, a page rendered your own way). A
picture larger than one image is shown in parts (row bands by column bands, reading order;
the first 4 unless ``--parts`` names others), each part's count said in the result. An HTML
page is not drawn here (a browser does not run under this workspace's memory bounds and the
workspace has no network for its libraries): it is named in ``GIVE`` as a page to look at,
and when the command ends the session's host reads it out and the app runs and uses it under
the policy it is shown with, exactly as a page given is checked (``operator_api.file_build.
give``), and shows it to the model with what it reports going wrong; nothing is kept.
Standard library only; the rest of the rendering runs here, in the sandbox."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys

SHOW = "/work/.plx/show.jsonl"   # what the runner shows the model when the command ends
GIVE = "/work/.plx/give.jsonl"   # a page to look at goes the way a given file goes (plx_give)
PAGES = ("html", "htm")
LOOK_DIR = "/work/.plx/look"
LOOK = 4
# one drawn page's pixels at most (the host decodes up to 100,000,000: page_images): a larger
# page is drawn at a lower resolution, said; crop it with pdftoppm -x -y -W -H for detail
MOST_PIXELS = 64_000_000
OFFICE = set("xlsx xlsm xls docx doc pptx ppt odt ods odp rtf csv svg".split())
SHEETS = set("xlsx xlsm xls ods csv".split())
PICTURES = set("png jpg jpeg gif webp".split())
SHEET_FILTER = 'pdf:calc_pdf_Export:{"SinglePageSheets":{"type":"boolean","value":"true"}}'


class Failed(Exception):
    pass


def numbers(text: str) -> list[int]:
    """``1,3-5`` as [1, 3, 4, 5]; anything else refused."""
    out: list[int] = []
    for piece in text.split(","):
        lo, _, hi = piece.strip().partition("-")
        if not lo.isdigit() or (hi and not hi.isdigit()) or int(lo) < 1:
            raise Failed(f"not page or part numbers: {text!r} (like 1,3-5)")
        out += list(range(int(lo), int(hi or lo) + 1))
    return out


def show(path: str, parts: list[int]) -> None:
    os.makedirs(os.path.dirname(SHOW), exist_ok=True)
    with open(SHOW, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"path": os.path.realpath(path), "parts": parts}) + "\n")


def _run(argv: list[str], what: str) -> None:
    got = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if got.returncode != 0:
        raise Failed(f"{what} failed ({got.returncode}): {(got.stderr or got.stdout)[-600:]}")


def render(src: str, dpi: int, pages: list) -> tuple:
    """(how many pages it has, the asked pages drawn: (page, PNG file, dpi drawn at)), only
    the pages asked for (None: the first ``LOOK``) ever drawn."""
    ext = src.rsplit(".", 1)[-1].lower() if "." in os.path.basename(src) else ""
    stem = os.path.basename(src).rsplit(".", 1)[0] or "file"
    out = os.path.join(LOOK_DIR, os.path.basename(src))
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(out)
    if ext in PICTURES:
        return 1, [(1, src, None)]
    pdf = src
    if ext in OFFICE:
        soffice = shutil.which("soffice") or shutil.which("libreoffice")
        if soffice is None:
            raise Failed("LibreOffice is not installed on this server")
        _run([soffice, "--headless", "--norestore", "--nolockcheck",
              "-env:UserInstallation=file:///work/.plx/lo", "--convert-to",
              SHEET_FILTER if ext in SHEETS else "pdf", "--outdir", out, src], "LibreOffice")
        pdf = os.path.join(out, stem + ".pdf")
    elif ext != "pdf":
        raise Failed(f"can't draw a .{ext or '?'} file: render it yourself to PNG or PDF "
                     "and look at that")
    if not os.path.isfile(pdf):
        raise Failed("LibreOffice wrote no PDF")
    info = subprocess.run(["pdfinfo", "-f", "1", "-l", "2147483647", pdf], capture_output=True,
                          text=True, stdin=subprocess.DEVNULL)
    sizes = [(float(w), float(h)) for w, h in re.findall(
        r"^Page\s+\d+\s+size:\s+([\d.]+)\s+x\s+([\d.]+)\s+pts", info.stdout, re.M)]
    if info.returncode != 0 or not sizes:
        raise Failed(f"pdfinfo failed: {info.stderr[-300:]}")
    drawn = []
    for p in (pages or range(1, min(LOOK, len(sizes)) + 1)):
        if p > len(sizes):
            continue
        w, h = sizes[p - 1]
        at = min(dpi, int((MOST_PIXELS / (w * h)) ** 0.5 * 72)) or 1
        base = os.path.join(out, f"page-{p}")
        _run(["pdftoppm", "-r", str(at), "-f", str(p), "-l", str(p), "-png", "-singlefile",
              pdf, base], "pdftoppm")
        drawn.append((p, base + ".png", at))
    return len(sizes), drawn


def _options(argv: list[str], names: tuple[str, ...]) -> tuple[list[str], dict[str, str]]:
    rest, opts, i = [], {}, 0
    while i < len(argv):
        if argv[i] in names and i + 1 < len(argv):
            opts[argv[i]] = argv[i + 1]
            i += 2
        elif argv[i].startswith("--"):
            raise Failed(f"unknown option {argv[i]}")
        else:
            rest.append(argv[i])
            i += 1
    return rest, opts


def look_main(argv: list[str]) -> int:
    files, opts = _options(argv, ("--pages", "--parts", "--dpi"))
    if len(files) != 1:
        raise Failed("usage: plx-look <file> [--pages 1,3-5] [--parts 1-4] [--dpi N]")
    if not os.path.isfile(files[0]):
        raise Failed(f"no such file: {files[0]}")
    ext = files[0].rsplit(".", 1)[-1].lower()
    if ext in PAGES:
        return look_page(files[0])
    dpi = int(opts.get("--dpi") or (96 if ext in SHEETS else 70))
    if not 30 <= dpi <= 300:
        raise Failed("--dpi is from 30 to 300")
    count, drawn = render(files[0], dpi, numbers(opts["--pages"]) if "--pages" in opts
                          else None)
    parts = numbers(opts["--parts"]) if "--parts" in opts else []
    for _p, png, _at in drawn:
        show(png, parts)
    lower = {p: at for p, _f, at in drawn if at is not None and at < dpi}
    print(json.dumps({"file": files[0], "pages": count, "shown_pages": [p for p, _f, _a in drawn],
                      "page_files": [f for _p, f, _a in drawn],
                      **({"drawn_at_lower_dpi": {str(p): at for p, at in lower.items()},
                          "why": f"a page is drawn at most {MOST_PIXELS:,} pixels; for detail "
                                 "crop it: pdftoppm -r <dpi> -f <p> -l <p> -x -y -W -H"}
                         if lower else {})}, indent=1))
    return 0


def look_page(path: str) -> int:
    """An HTML page named to be run and shown by the app when the command ends (module doc)."""
    real = os.path.realpath(path)
    if not real.startswith("/work/") or real.startswith("/work/.plx/"):
        raise Failed(f"{path}: only a page you made in /work is looked at")
    os.makedirs(os.path.dirname(GIVE), exist_ok=True)
    with open(GIVE, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"path": real, "look": True}) + "\n")
    print(json.dumps({"file": path, "page": "run and used by the app when this command ends, "
                      "as the person will see it: its screenshot and what it reports going "
                      "wrong come with the result (nothing is given)"}, indent=1))
    return 0


def show_main(argv: list[str]) -> int:
    files, opts = _options(argv, ("--parts",))
    if not files:
        raise Failed("usage: plx-show <picture>... [--parts 1-4]")
    parts = numbers(opts["--parts"]) if "--parts" in opts else []
    for f in files:
        if not os.path.isfile(f):
            raise Failed(f"no such file: {f}")
        show(f, parts)
    print(f"{len(files)} picture(s) shown when this command ends")
    return 0


if __name__ == "__main__":
    try:
        sys.exit((look_main if sys.argv[1:2] == ["look"] else show_main)(sys.argv[2:]))
    except (Failed, ValueError) as err:
        sys.stderr.write(f"ERROR: {err}\n")
        sys.exit(1)
