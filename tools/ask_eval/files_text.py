"""files_text.py RUN_DIR ANSWERS_DIR: put the text of every file the Ask produced into its
answer JSON, so the judge grades what the files say, not only their names.

RUN_DIR is one run (rN) with app-data/instruct/files/<id>; ANSWERS_DIR holds that run's
answer JSONs (jroot/runs/rN). Each document entry with a download_url
/api/instruct/files/<id> gets "text" (stdlib extraction of docx, pptx, xlsx, csv, md, txt,
html, json; pdf through the product's PDF reader) or "text_error". Edits the JSONs in place."""
import glob
import html
import io
import json
import os
import re
import sys
import zipfile

MOST = 40_000


def _xml_text(xml: str, para: str) -> str:
    xml = re.sub(r"</%s>" % para, "\n", xml)
    xml = re.sub(r"<w:tab/>|<a:tab/>", "\t", xml)
    xml = re.sub(r"</w:tc>|</a:tc>", " | ", xml)
    return html.unescape(re.sub(r"<[^>]+>", "", xml))


def _docx(data: bytes) -> str:
    z = zipfile.ZipFile(io.BytesIO(data))
    parts = ["word/document.xml"] + sorted(n for n in z.namelist()
                                           if re.match(r"word/(header|footer|footnotes)\d*\.xml", n))
    return "\n".join(_xml_text(z.read(n).decode("utf-8", "replace"), "w:p")
                     for n in parts if n in z.namelist())


def _pptx(data: bytes) -> str:
    z = zipfile.ZipFile(io.BytesIO(data))
    slides = sorted((n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                    key=lambda n: int(re.findall(r"\d+", n)[-1]))
    return "\n".join(f"--- slide {i} ---\n" + _xml_text(z.read(n).decode("utf-8", "replace"), "a:p")
                     for i, n in enumerate(slides, 1))


def _xlsx(data: bytes) -> str:
    z = zipfile.ZipFile(io.BytesIO(data))
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        sx = z.read("xl/sharedStrings.xml").decode("utf-8", "replace")
        shared = [html.unescape(re.sub(r"<[^>]+>", "", si)) for si in re.findall(r"<si>(.*?)</si>", sx, re.S)]
    names = re.findall(r'<sheet [^>]*name="([^"]*)"', z.read("xl/workbook.xml").decode("utf-8", "replace")) \
        if "xl/workbook.xml" in z.namelist() else []
    out = []
    sheets = sorted((n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n)),
                    key=lambda n: int(re.findall(r"\d+", n)[-1]))
    for i, n in enumerate(sheets):
        out.append(f"--- sheet {names[i] if i < len(names) else i + 1} ---")
        sx = z.read(n).decode("utf-8", "replace")
        for row in re.findall(r"<row[^>]*>(.*?)</row>", sx, re.S):
            cells = []
            for attrs, body in re.findall(r"<c([^>]*)>(.*?)</c>", row, re.S):
                v = re.search(r"<v>(.*?)</v>", body, re.S)
                t = re.search(r"<t[^>]*>(.*?)</t>", body, re.S)
                if 't="s"' in attrs and v:
                    k = int(v.group(1))
                    cells.append(shared[k] if k < len(shared) else "")
                elif t:
                    cells.append(html.unescape(t.group(1)))
                elif v:
                    cells.append(html.unescape(v.group(1)))
            out.append("\t".join(cells))
    return "\n".join(out)


def _pdf(data: bytes) -> str:
    """The product's one PDF reading (integrations.document_understanding.read_pages, the
    only place that chooses a PDF reader): the judge reads what Ask's own readers read.
    run.sh puts the repository on PYTHONPATH for this."""
    from integrations.document_understanding import read_pages
    reading = read_pages(data, "pdf")
    if reading.failure or reading.status != "extracted":
        raise ValueError(f"pdf not read: {reading.failure or reading.status}")
    return reading.text


def extract(data: bytes, kind: str, name: str) -> str:
    k = (kind or os.path.splitext(name or "")[1].lstrip(".")).lower()
    if data[:2] == b"PK":
        z = zipfile.ZipFile(io.BytesIO(data)).namelist()
        k = "docx" if "word/document.xml" in z else "pptx" if any(n.startswith("ppt/") for n in z) \
            else "xlsx" if "xl/workbook.xml" in z else k
    if k == "docx":
        return _docx(data)
    if k == "pptx":
        return _pptx(data)
    if k == "xlsx":
        return _xlsx(data)
    if k == "pdf" or data[:4] == b"%PDF":
        return _pdf(data)
    text = data.decode("utf-8", "replace")
    return html.unescape(re.sub(r"<[^>]+>", " ", text)) if k in ("html", "htm") else text


def fill(doc: dict, files_dir: str) -> bool:
    url = str(doc.get("download_url") or "")
    m = re.search(r"/files/(f_[A-Za-z0-9]+)", url)
    if not m:
        return False
    path = os.path.join(files_dir, m.group(1))
    try:
        data = open(path, "rb").read()
        text = extract(data, str(doc.get("kind") or ""), str(doc.get("name") or ""))
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        doc["text"] = text if len(text) <= MOST else text[:MOST] + f"\n[FILE CUT: {MOST:,} of {len(text):,} characters]"
    except Exception as err:  # noqa: BLE001 - the judge is told the file could not be read
        doc["text_error"] = f"{type(err).__name__}: {err}"[:200]
    return True


def main(run_dir: str, answers_dir: str) -> None:
    files_dir = os.path.join(run_dir, "app-data", "instruct", "files")
    n_files = n_answers = 0
    for f in sorted(glob.glob(os.path.join(answers_dir, "*.json"))):
        d = json.load(open(f))
        hit = 0
        for holder in [d, *(d.get("turns") or [])]:
            for key in ("documents", "attachments"):
                for doc in holder.get(key) or []:
                    if isinstance(doc, dict):
                        hit += fill(doc, files_dir)
        if hit:
            n_files += hit
            n_answers += 1
            tmp = f + ".tmp"
            json.dump(d, open(tmp, "w"), default=str)
            os.replace(tmp, f)
    print(f"files_text: {n_files} produced files read into {n_answers} answers under {answers_dir}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
