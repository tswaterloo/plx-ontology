"""SSRF-hardened external web link reader for Ask (``plx.read_web_link``) and Assist.

Allows Ask and Assist to open and read public web pages and PDFs referenced in emails,
Teams messages, or user questions (e.g., vendor documentation, guidance articles, technical
papers, shipment tracking pages) while strictly refusing internal/private/metadata hosts.

Security guarantees:
- Only ``http`` and ``https`` schemes are accepted; credentials in URLs are rejected.
- Hostname is resolved via DNS and EVERY resolved IPv4/IPv6 address must be globally
  routable (rejects loopback, RFC1918 private, link-local / cloud IMDS 169.254.169.254,
  multicast, reserved, and unspecified ranges).
- Redirects are followed manually (at most ``max_redirects`` hops) and EVERY hop is
  re-validated before connecting (blocks redirect-to-private-IP SSRF).
- Response downloads are bounded by ``timeout`` and ``max_bytes`` to prevent stalls/OOM.
"""
from __future__ import annotations

import html
import ipaddress
import re
import subprocess
import urllib.parse
from html.parser import HTMLParser
from typing import Any, Callable, Optional

from integrations import document_understanding
from integrations import http as _http

NAME = "plx.read_web_link"
DEFAULT_TIMEOUT = 12.0
DEFAULT_MAX_BYTES = 1_500_000
DEFAULT_MAX_CHARS = 18_000
MAX_REDIRECTS = 4
USER_AGENT = "PLX-Workbench-LinkReader/1.0 (+https://petralabx.com)"

_CGNAT_NET = ipaddress.IPv4Network((0x64400000, 10))  # RFC 6598 shared address space (CGNAT)
_BLOCKED_HOST_SUFFIXES = (
    ".local",
    ".localhost",
    ".internal",
    ".home.arpa",
    ".ts.net",
    ".lan",
)
_BLOCKED_HOSTS = frozenset({
    "localhost",
    "localhost.localdomain",
    "metadata.google.internal",
    "metadata",
    "instance-data",
})

# Noise/boilerplate URLs commonly embedded in email signatures & Exchange headers
_NOISE_URL_PATTERNS = (
    re.compile(r"aka\.ms/LearnAboutSenderIdentification", re.I),
    re.compile(r"schemas\.microsoft\.com", re.I),
    re.compile(r"schemas\.openxmlformats\.org", re.I),
    re.compile(r"www\.w3\.org/", re.I),
    re.compile(r"(?:unsubscribe|optout|opt-out|manage-preferences|mailchimp\.com/track)", re.I),
    re.compile(r"\.(?:png|jpe?g|gif|webp|ico|svg|woff2?|ttf|css|mp4|mov)(?:\?|$)", re.I),
    re.compile(r"^https?://(?:graph\.microsoft\.com|login\.microsoftonline\.com)/", re.I),
)

_URL_RE = re.compile(r"https?://[^\s<>\"'\]\)]+", re.I)


class UnsafeUrlError(ValueError):
    """Raised when a URL fails scheme, hostname, or IP SSRF validation."""


def _is_ip_public(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return False
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET:
        return False
    return bool(ip.is_global)


def validate_public_url(
    url: str,
    *,
    resolver: Optional[Callable[[str, int], list[str]]] = None,
) -> tuple[str, str]:
    """Validate ``url`` for SSRF safety and return ``(normalized_url, host)``.

    Raises :class:`UnsafeUrlError` if the URL scheme, host, or any resolved IP is unsafe.
    """
    raw = (url or "").strip()
    if not raw or len(raw) > 2048:
        raise UnsafeUrlError("invalid_url")
    parsed = urllib.parse.urlsplit(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise UnsafeUrlError(f"unsupported_scheme:{scheme or 'none'}")
    if parsed.username or parsed.password:
        raise UnsafeUrlError("credentials_in_url_forbidden")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise UnsafeUrlError("missing_host")
    if host in _BLOCKED_HOSTS or any(host.endswith(suf) for suf in _BLOCKED_HOST_SUFFIXES):
        raise UnsafeUrlError(f"blocked_host:{host}")
    port = parsed.port or (443 if scheme == "https" else 80)
    if port < 1 or port > 65535:
        raise UnsafeUrlError("invalid_port")

    # Direct IP literal check first
    try:
        ipaddress.ip_address(host)
    except ValueError:
        ips = _resolve_ips(host, port, resolver=resolver)
    else:
        ips = [host]

    if not ips:
        raise UnsafeUrlError(f"dns_unresolved:{host}")
    for ip_str in ips:
        if not _is_ip_public(ip_str):
            raise UnsafeUrlError(f"blocked_ip:{ip_str}")
    return raw, host


def _resolve_ips(
    host: str,
    port: int,
    *,
    resolver: Optional[Callable[[str, int], list[str]]] = None,
) -> list[str]:
    if resolver is not None:
        return list(resolver(host, port))
    try:
        proc = subprocess.run(
            ["getent", "ahosts", host],
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise UnsafeUrlError(f"dns_error:{type(exc).__name__}") from exc
    if proc.returncode != 0:
        raise UnsafeUrlError(f"dns_unresolved:{host}")
    out: list[str] = []
    for line in proc.stdout.splitlines():
        parts = line.split()
        if not parts:
            continue
        ip_tok = parts[0].strip()
        if ip_tok and ip_tok not in out:
            out.append(ip_tok)
    return out


class _HTMLTextExtractor(HTMLParser):
    """Lightweight HTML -> clean title, meta description, and visible text extractor."""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "template", "iframe"})
    _BLOCK_TAGS = frozenset({
        "p", "div", "section", "article", "main", "header", "footer", "nav",
        "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "br", "hr", "pre", "blockquote",
    })

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.description: str = ""
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if t == "title" and self._skip_depth == 0:
            self._in_title = True
        elif t == "meta" and self._skip_depth == 0:
            amap = {k.lower(): (v or "") for k, v in attrs}
            name = amap.get("name", "").lower() or amap.get("property", "").lower()
            if name in ("description", "og:description") and not self.description:
                self.description = amap.get("content", "").strip()
        if t in self._BLOCK_TAGS and self._skip_depth == 0:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if t == "title":
            self._in_title = False
        if t in self._BLOCK_TAGS and self._skip_depth == 0:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
        else:
            self.parts.append(data)

    def result(self) -> tuple[str, str]:
        title = re.sub(r"\s+", " ", html.unescape("".join(self.title_parts))).strip()
        raw = html.unescape("".join(self.parts))
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw.splitlines()]
        clean_lines: list[str] = []
        prev_blank = False
        for ln in lines:
            if not ln:
                if not prev_blank and clean_lines:
                    clean_lines.append("")
                prev_blank = True
            else:
                clean_lines.append(ln)
                prev_blank = False
        text = "\n".join(clean_lines).strip()
        if self.description and self.description.lower() not in text[:600].lower():
            text = f"{self.description}\n\n{text}".strip()
        return title, text


def _extract_pdf_text(data: bytes, max_chars: int) -> str:
    try:
        reading = document_understanding.read_pages(
            data,
            "pdf",
            max_pages=20,
            max_text=max_chars,
        )
        return (reading.text or "").strip()
    except Exception:
        return ""


def fetch_web_link(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_chars: int = DEFAULT_MAX_CHARS,
    max_redirects: int = MAX_REDIRECTS,
    resolver: Optional[Callable[[str, int], list[str]]] = None,
    fetcher: Optional[Callable[[str, dict[str, str], int, float], tuple[int, str, str | None, bytes, bool]]] = None,
) -> dict[str, Any]:
    """Safely fetch and extract readable text from a public HTTP(S) web page or PDF."""
    try:
        current_url, host = validate_public_url(url, resolver=resolver)
    except UnsafeUrlError as exc:
        return {"ok": False, "url": url, "error": "blocked_url", "reason": str(exc)}

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/pdf,text/plain;q=0.9,*/*;q=0.5",
        "Accept-Language": "en-US,en;q=0.9",
    }
    status = 0
    content_type = ""
    raw_bytes = b""
    bytes_truncated = False

    for hop in range(max_redirects + 1):
        try:
            if fetcher is not None:
                status, content_type, location, raw_bytes, bytes_truncated = fetcher(
                    current_url, headers, max_bytes, timeout
                )
            else:
                status, content_type, location, raw_bytes, bytes_truncated = _http.get_web_bytes(
                    current_url, headers, max_bytes=max_bytes, timeout_seconds=timeout
                )
        except _http.SourceHttpError as exc:
            code = int(exc.status or 0)
            return {
                "ok": False,
                "url": url,
                "final_url": current_url,
                "error": f"http_{code}",
                "status": code,
                "reason": str(exc),
            }
        except Exception as exc:
            return {
                "ok": False,
                "url": url,
                "final_url": current_url,
                "error": "fetch_failed",
                "reason": f"{type(exc).__name__}: {exc}",
            }

        if status in (301, 302, 303, 307, 308):
            if not location:
                return {"ok": False, "url": url, "final_url": current_url, "error": "redirect_missing_location", "status": status}
            if hop >= max_redirects:
                return {"ok": False, "url": url, "final_url": current_url, "error": "too_many_redirects", "status": status}
            next_url = urllib.parse.urljoin(current_url, location.strip())
            try:
                current_url, host = validate_public_url(next_url, resolver=resolver)
            except UnsafeUrlError as block_exc:
                return {"ok": False, "url": url, "final_url": next_url, "error": "blocked_redirect", "reason": str(block_exc)}
            continue
        break

    title = ""
    text = ""
    if content_type == "application/pdf" or current_url.lower().split("?")[0].endswith(".pdf"):
        text = _extract_pdf_text(raw_bytes, max_chars=max_chars)
        title = urllib.parse.urlsplit(current_url).path.rsplit("/", 1)[-1] or host
        if not text:
            return {
                "ok": False,
                "url": url,
                "final_url": current_url,
                "domain": host,
                "status": status,
                "content_type": content_type or "application/pdf",
                "error": "pdf_text_unavailable",
                "reason": "Could not extract text from PDF",
            }
    elif content_type in ("text/html", "application/xhtml+xml") or (
        not content_type and b"<html" in raw_bytes[:512].lower()
    ):
        decoded = raw_bytes.decode("utf-8", errors="replace")
        parser = _HTMLTextExtractor()
        parser.feed(decoded)
        parser.close()
        title, text = parser.result()
    elif content_type.startswith("text/") or content_type in ("application/json", "application/xml"):
        text = raw_bytes.decode("utf-8", errors="replace").strip()
        title = host
    else:
        return {
            "ok": False,
            "url": url,
            "final_url": current_url,
            "domain": host,
            "status": status,
            "content_type": content_type or "unknown",
            "error": "unsupported_content_type",
            "reason": f"Unsupported content type: {content_type or 'unknown'}",
        }

    text_truncated = bytes_truncated or len(text) > max_chars
    if len(text) > max_chars:
        text = text[:max_chars].rstrip() + "\n… [truncated]"

    return {
        "ok": True,
        "url": url,
        "final_url": current_url,
        "domain": host,
        "status": status,
        "content_type": content_type or "text/html",
        "title": title or host,
        "text": text,
        "truncated": text_truncated,
        "char_count": len(text),
    }


def extract_urls(text: str, *, limit: int = 5) -> list[str]:
    """Extract unique, non-noise HTTP(S) URLs from message/email text."""
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for match in _URL_RE.finditer(text):
        u = match.group(0).rstrip(".,;:!?\"'<>)]}")
        if not u or u in seen:
            continue
        if any(pat.search(u) for pat in _NOISE_URL_PATTERNS):
            continue
        seen.add(u)
        found.append(u)
        if len(found) >= limit:
            break
    return found


def read_links_in_text(
    text: str,
    *,
    limit: int = 3,
    per_link_chars: int = 3500,
    timeout: float = 8.0,
) -> list[dict[str, Any]]:
    """Extract up to ``limit`` public web links from ``text`` and safely fetch their readable text."""
    urls = extract_urls(text, limit=limit)
    out: list[dict[str, Any]] = []
    for u in urls:
        res = fetch_web_link(u, timeout=timeout, max_chars=per_link_chars)
        if res.get("ok"):
            out.append(res)
    return out
