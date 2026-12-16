"""What an interactive page may load: the hosts Claude's own artifacts load libraries and
typefaces from (Anthropic, "Share session output as artifacts", Page constraints, and its
"Third-party hosts for artifact fonts and libraries": cdnjs, cdn.jsdelivr.net,
cdn.tailwindcss.com, code.jquery.com, unpkg, cdn.plot.ly; typefaces from Google Fonts), each
at a fixed version, through the page's own policy (``file_build.artifact_csp``: what its own
source names; no other request, ``connect-src 'none'``, so the page's data stays in it).

* **Pinned** (``pinned``; ``why_not`` says why a request the page made was not one): an
  address of one of these hosts is loaded only as one file of one published version: jsdelivr
  ``/npm/[@scope/]name@X.Y.Z/<file>``, unpkg ``/[@scope/]name@X.Y.Z/<file>``, cdnjs
  ``/ajax/libs/<name>/X.Y.Z/<file>``, Tailwind's ``/X.Y.Z``, jQuery's
  ``/jquery-X.Y.Z[.slim][.min].js`` and ``/ui/X.Y.Z/<file>``, Plotly's
  ``/plotly[-<bundle>]-X.Y.Z[.min].js``, a Google font file ``fonts.gstatic.com/s/<family>/
  v<N>/<file>`` (a pre-release tag allowed, ``1.2.3-rc.1``). Refused: a moving or partial
  version (``@latest``, ``@1.2``, none), a GitHub path (``/gh/``), any ``.`` or ``..``
  segment, any percent-escape (``%2e``, ``%2f``), a backslash, an empty segment, a port,
  user info, query or fragment. A Google Fonts stylesheet
  (``fonts.googleapis.com/css2?family=...``) is the one address with a query: only
  ``family`` (a family name and its axes) and ``display``. An address of any other host is
  refused; the two Google Fonts origins alone are allowed bare (a ``preconnect`` hint).
* **Only what it names** (``sources``): the page's policy allows exactly the package
  versions and files its own source names (``https://<host>/<package>@<version>/``, an
  immutable published version, or the one file), never a whole library host: a script
  built from pieces at run time that reaches another path of the same CDN is blocked by the
  browser. A page that names a Google Fonts stylesheet may load that stylesheet path
  (style) and Google's font files (font), nothing else of Google.
* **Checked as it will run** (``within``, ``fetch``): the build sandbox has no network, so
  when the browser checking a page asks for an address its own policy allows (a library,
  a file its stylesheet names relative to it, a chunk it loads, a font), the host fetches
  it once (GET, these hosts only, cached by its address: a pinned version never changes)
  and answers the browser with it (``page_check``); a file over ``MAX_BYTES`` is not
  fetched, which is said. The page itself is never changed.

What remains (said in ``file_build``'s module doc too): a browser matches a policy source
by path and ignores a query, so a page that builds an address of one of its own allowed
paths at run time with its data in the query sends that query to that CDN or to Google.

Evidence: isolated-fixture (``operator_api/tests/test_file_build.py``)."""
from __future__ import annotations

import hashlib
import html
import logging
import os
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

LOG = logging.getLogger("operator_api.artifact_cdn")
# package CDNs (a version's root path holds its files) and single-file hosts (the file is it)
PACKAGES = ("cdnjs.cloudflare.com", "cdn.jsdelivr.net", "unpkg.com")
FILES = ("cdn.tailwindcss.com", "code.jquery.com", "cdn.plot.ly")
HOSTS = PACKAGES + FILES
FONT_CSS = "fonts.googleapis.com"
FONT_FILES = "fonts.gstatic.com"
ORIGINS = (FONT_CSS, FONT_FILES)   # named bare only as a preconnect hint
# an address as written; a backslash is kept in it (a browser reads it as "/") so it is refused
_URL = re.compile(r"""https?://[^\s'"`<>()]+""", re.I)
_V = r"\d+\.\d+\.\d+(?:-[0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*)?"
_VERSION = re.compile(_V)
_SEGMENT = re.compile(r"[A-Za-z0-9_~@-][A-Za-z0-9._~@-]*")
_NAME = r"[a-z0-9][a-z0-9._~-]*"
_PACKAGE = re.compile(rf"(?:@{_NAME}/)?{_NAME}", re.I)
_ONE_FILE = {
    "cdn.tailwindcss.com": re.compile(rf"/{_V}"),
    "code.jquery.com": re.compile(rf"/jquery-{_V}(?:\.slim)?(?:\.min)?\.(?:js|map)"),
    "cdn.plot.ly": re.compile(rf"/plotly(?:-[a-z0-9]+)?-{_V}(?:\.min)?\.js"),
}
_JQUERY_UI = re.compile(rf"/ui/({_V})/")
_FONT_FILE = re.compile(r"/s/[a-z0-9]+/v\d+/[A-Za-z0-9_-]+\.(?:woff2|woff|ttf|otf)")
_FAMILY = re.compile(r"[A-Za-z0-9 ]+(?::[A-Za-z,]+@[0-9.,;]+)?")
_DISPLAY = frozenset({"auto", "block", "swap", "fallback", "optional"})
# the stylesheet Google sends a current browser (woff2), as the person's browser gets it
_BROWSER = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36")
SECONDS = 30
MAX_BYTES = int(os.environ.get("PLX_ARTIFACT_CDN_MAX_BYTES") or 25_000_000)


def _host(url: str) -> str:
    return url.split("://", 1)[1].split("/", 1)[0].lower()


def _split(url: str) -> "urllib.parse.SplitResult | None":
    """The address parsed, or None when it has a backslash, an escape, a port, user info or
    is not https (module doc)."""
    if "\\" in url or "%" in url:
        return None
    try:
        got = urllib.parse.urlsplit(url)
        port = got.port
    except ValueError:
        return None
    host = (got.hostname or "").lower()
    if got.scheme != "https" or got.username or got.password or port is not None \
            or got.netloc.lower() != host:
        return None
    return got


def _parts(url: str) -> "tuple[str, str] | None":
    """(host, what of it the page may load: a version's root path ending in "/", or the one
    file's path) of a pinned library or font file, or None (module doc)."""
    got = _split(url)
    if got is None or got.query or got.fragment or "?" in url or "#" in url:
        return None
    host = got.hostname or ""
    if host not in HOSTS and host != FONT_FILES:
        return None
    segs = got.path.split("/")
    if segs[0] != "" or len(segs) < 2 or not all(_SEGMENT.fullmatch(x) for x in segs[1:]):
        return None   # an empty, "." or ".." segment, or a character no file name needs
    if host == FONT_FILES:
        return (host, got.path) if _FONT_FILE.fullmatch(got.path) else None
    if host in FILES:
        if _ONE_FILE[host].fullmatch(got.path):
            return host, got.path
        ui = _JQUERY_UI.match(got.path) if host == "code.jquery.com" else None
        return (host, ui.group(0)) if ui and len(segs) >= 4 else None
    segs = segs[1:]
    if len(segs) < 2:
        return None
    if host == "cdnjs.cloudflare.com":
        if len(segs) < 5 or segs[:2] != ["ajax", "libs"] or not _VERSION.fullmatch(segs[3]):
            return None
        return host, "/" + "/".join(segs[:4]) + "/"
    if host == "cdn.jsdelivr.net":
        if segs[0] != "npm":
            return None
        segs = segs[1:]
    scoped = segs[0].startswith("@")
    head = segs[:2] if scoped else segs[:1]
    rest = segs[len(head):]
    package, _, version = "/".join(head).rpartition("@")
    if not rest or not _PACKAGE.fullmatch(package or "") or not _VERSION.fullmatch(version):
        return None
    root = ("/npm/" if host == "cdn.jsdelivr.net" else "/") + "/".join(head) + "/"
    return host, root


def font_sheet(url: str) -> "str | None":
    """The path of a Google Fonts stylesheet address (``/css2`` or ``/css``, only ``family``
    and ``display`` in its query), or None (module doc)."""
    got = _split(url.replace("%20", "+"))
    if got is None or got.hostname != FONT_CSS or got.path not in ("/css2", "/css") \
            or got.fragment or not got.query:
        return None
    try:
        pairs = urllib.parse.parse_qsl(got.query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    families = [v for k, v in pairs if k == "family"]
    if not families or any(k not in ("family", "display") for k, _ in pairs):
        return None
    if not all(_FAMILY.fullmatch(f) for f in families):
        return None
    if any(v not in _DISPLAY for k, v in pairs if k == "display"):
        return None
    return got.path


def pinned(url: str) -> bool:
    """Whether ``url`` names one file of one fixed version of a published library, or a
    Google font file, on an allowed host (module doc)."""
    return _parts(url) is not None


def addresses(source: str) -> list[str]:
    """Every outside address the page's source names, once each, in order, as the browser
    reads it (an attribute's ``&amp;`` is ``&``)."""
    return list(dict.fromkeys(html.unescape(u).rstrip(".,;") for u in _URL.findall(source)))


def sources(source: str) -> dict[str, list[str]]:
    """Each pinned package version's root or file, once
    (``https://cdn.jsdelivr.net/npm/chart.js@4.4.1/``); a Google Fonts stylesheet's path
    (style) and Google's font files (font). Empty lists for a page that names none."""
    libs, sheets, fonts = [], [], []
    for url in addresses(source):
        got = _parts(url)
        if got is not None:
            (fonts if got[0] == FONT_FILES else libs).append(f"https://{got[0]}{got[1]}")
        elif font_sheet(url) is not None:
            sheets.append(f"https://{FONT_CSS}{font_sheet(url)}")
    if sheets:   # a stylesheet names Google's font files: their host
        fonts = [f"https://{FONT_FILES}"]
    libs = list(dict.fromkeys(libs))
    return {"script": libs, "style": libs + list(dict.fromkeys(sheets)),
            "font": libs + list(dict.fromkeys(fonts))}


def csp_sources(source: str) -> str:
    """The library sources ``source`` names, as a policy writes them ("" for none)."""
    return " ".join(sources(source)["script"])


def why_not(url: str) -> str:
    """Why a request a page made was blocked (``page_check``: what it did, never what its
    source names), in words the model can act on."""
    if url.lower().startswith("http://") or _host(url) not in HOSTS + ORIGINS:
        return (f"not an allowed library host (allowed: {', '.join(HOSTS)}, and typefaces "
                f"from {FONT_CSS})")
    if _host(url) == FONT_CSS:
        return (f"not a Google Fonts stylesheet of families: https://{FONT_CSS}/css2?family="
                "Name:wght@400;700&display=swap")
    if not pinned(url.split("#", 1)[0]):
        return ("not one file of a fixed version: name the package's full version and the "
                "file (pkg@1.2.3/dist/x.js), no '..', escapes, query or GitHub path")
    return "a library the page's own source does not name (its policy allows only those)"


def within(url: str, allowed: dict[str, list[str]]) -> "str | None":
    """The address to fetch for a request the page's own policy (``sources``) allows, or
    None: under one of its library roots or files (a query is dropped: a pinned file is the
    same file), its Google Fonts stylesheet, or a Google font file when it names one."""
    bare = url.split("#", 1)[0].split("?", 1)[0]
    if pinned(bare):
        for src in set(allowed.get("script", ())) | set(allowed.get("font", ())):
            if bare == src or (src.endswith("/") and bare.startswith(src)) or \
                    (src == f"https://{FONT_FILES}" and _host(bare) == FONT_FILES):
                return bare
        return None
    if font_sheet(url) is not None and f"https://{FONT_CSS}{font_sheet(url)}" in \
            allowed.get("style", ()):
        return url
    return None


def _cache() -> Path:
    root = Path(os.environ.get("PLX_BUILD_DIR") or tempfile.gettempdir()) / "artifact-cdn"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _fetchable(url: str) -> bool:
    return pinned(url) or font_sheet(url) is not None


def fetch(url: str) -> bytes:
    """The bytes of a pinned library, font file or Google Fonts stylesheet (cached by its
    address); OSError when it can't be had."""
    if not _fetchable(url):
        raise OSError(f"not a pinned library address: {url[:80]}")
    kept = _cache() / hashlib.sha256(url.encode()).hexdigest()
    if kept.is_file():
        return kept.read_bytes()
    req = urllib.request.Request(url, headers={"User-Agent": _BROWSER})
    try:
        with urllib.request.urlopen(req, timeout=SECONDS) as got:   # noqa: S310 - pinned CDN only
            if not _fetchable(got.geturl()):
                raise OSError(f"{url[:80]} moved to an address that is not pinned")
            size = got.headers.get("Content-Length")
            if size and size.isdigit() and int(size) > MAX_BYTES:
                raise OSError(f"{url[:80]} is {int(size):,} bytes, over {MAX_BYTES:,}")
            data = got.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise OSError(f"{url[:80]} is over {MAX_BYTES:,} bytes")
    except (urllib.error.URLError, TimeoutError) as err:
        raise OSError(f"{url[:80]}: {err}") from err
    tmp = kept.with_suffix(".part")
    tmp.write_bytes(data)
    tmp.replace(kept)
    return data


TYPES = {"js": "text/javascript", "mjs": "text/javascript", "css": "text/css",
         "woff2": "font/woff2", "woff": "font/woff", "ttf": "font/ttf", "otf": "font/otf",
         "svg": "image/svg+xml", "png": "image/png", "gif": "image/gif", "jpg": "image/jpeg",
         "json": "application/json", "map": "application/json", "wasm": "application/wasm"}


def content_type(url: str) -> str:
    """The type a CDN serves the file with (a Google Fonts stylesheet: CSS; a Tailwind
    version: its script)."""
    if font_sheet(url) is not None:
        return "text/css"
    if _host(url) == "cdn.tailwindcss.com":
        return "text/javascript"
    ext = url.split("?", 1)[0].rsplit("/", 1)[-1].rpartition(".")[2].lower()
    return TYPES.get(ext, "application/octet-stream")


__all__ = ["FILES", "FONT_CSS", "FONT_FILES", "HOSTS", "MAX_BYTES", "PACKAGES", "addresses",
           "content_type", "csp_sources", "fetch", "font_sheet", "pinned", "why_not",
           "sources", "within"]
