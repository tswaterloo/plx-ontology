"""An interactive page the Ask built (``plx.build_file``), run and used before it is kept, for
its safety only (what it says is the model's own):
headless Chromium in the build sandbox, driven over its DevTools pipe (no port, no socket),
loads the page, clicks every button, link and clickable element, steps every select through
its options, types into every field and toggles every box. What it finds:

* **Anything leaving** (``problems``): what the page DOES, never strings in its source (owner
  decision 12-15: library code names URLs and namespaces it never requests). It runs under the
  policy the app frames it with (``file_build.check_csp``); every request it makes is seen in the
  browser's request log: the page itself, ``data:`` and ``blob:`` go on; one its own policy
  allows (``artifact_cdn.within``: a pinned library it names, a file under that version, a
  Google font) is fetched by the host and answered (one that cannot be fetched is said and
  refuses the page: whether it leaves the page is not known); any other is blocked and
  refuses the page. So does any navigation of the page or a frame after it loaded (a link, a
  location change, a meta refresh, a form), any new window, and any resource hint it holds or
  adds (dns-prefetch, preconnect, prefetch, ...) to an origin its own policy does not allow: a
  hint resolves a name with no request to see (review 12-15). The page's responses also send
  ``X-DNS-Prefetch-Control: off`` (``file_build.NO_PREFETCH``).
* **What went wrong** (``errors``): an uncaught error, a ``console.error`` and a browser
  message at error level (a script the policy blocked, a resource that failed) while it
  loaded and was used, said to the model; ``file_build.rendered_page`` keeps no page until it
  runs clean. Its screenshot waits for its typefaces and two frames.

The app keeps a third layer: it blanks the frame on any second load (``ask-side-panel``).
What remains possible is said in ``file_build``'s module doc. Evidence: isolated-fixture
(``operator_api/tests/test_file_build.py``)."""
from __future__ import annotations

import base64
import json
import logging
import os
import queue
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional

LOG = logging.getLogger("operator_api.page_check")
SECONDS = 180.0          # the whole exercise of one page (a hung page), said when reached
SETTLE = 1.5             # after the exercise: a navigation scheduled on a timer still shows

INSTRUMENT = r"""
(() => {
  window.open = function () { window.__plxOpened = true; return null; };
  // a link that would leave the page is recorded and kept from leaving (a fragment stays)
  // every resource hint the page holds or adds (a dns-prefetch or preconnect resolves a name
  // without a request the policy or the request log sees): recorded as it enters the document
  window.__plxHints = [];
  const HINT = /(^|\s)(dns-prefetch|preconnect|prefetch|prerender|preload|modulepreload)(\s|$)/i;
  const note = (n) => {
    if (n && n.tagName === 'LINK' && HINT.test(n.getAttribute('rel') || ''))
      window.__plxHints.push({ rel: n.getAttribute('rel'), href: n.href || n.getAttribute('href') || '' });
  };
  new MutationObserver((ms) => {
    for (const m of ms) {
      if (m.type === 'attributes') note(m.target);
      for (const n of m.addedNodes || []) {
        note(n);
        if (n.querySelectorAll) n.querySelectorAll('link').forEach(note);
      }
    }
  }).observe(document, { childList: true, subtree: true, attributes: true,
                         attributeFilter: ['rel', 'href'] });
  document.addEventListener('click', (e) => {
    const a = e.target && e.target.closest && e.target.closest('a[href], area[href]');
    if (a && !String(a.getAttribute('href')).startsWith('#')) { window.__plxNav = a.href; e.preventDefault(); }
  }, true);
})();
"""

EXERCISE = r"""
(async () => {
  const pause = (ms) => new Promise((r) => setTimeout(r, ms));
  const fire = (el, kind) => el.dispatchEvent(new Event(kind, { bubbles: true }));
  const els = Array.from(document.querySelectorAll(
    'button, a, summary, details, label, th, [onclick], [role=button], [tabindex], input, select, textarea'));
  for (const el of els) {
    try {
      if (el.tagName === 'SELECT') {
        const was = el.selectedIndex;
        for (let i = 0; i < el.options.length; i++) {
          el.selectedIndex = i; fire(el, 'input'); fire(el, 'change'); await pause(25);
        }
        el.selectedIndex = was; fire(el, 'change');
      } else if (el.tagName === 'INPUT' && ['checkbox', 'radio'].includes(el.type)) {
        el.click(); await pause(25); el.click(); await pause(25);
      } else if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') {
        const was = el.value;
        for (const t of ['a', 'e', '']) { el.value = t; fire(el, 'input'); fire(el, 'change'); await pause(25); }
        el.value = was; fire(el, 'input'); fire(el, 'change');
      } else {
        el.click(); await pause(25);
      }
    } catch (e) { /* a control that throws is still exercised as far as it goes */ }
  }
  return { opened: !!window.__plxOpened, hints: window.__plxHints || [],
           nav: window.__plxNav || '', controls: els.length };
})()
"""

class _Pipe:
    """Chromium's DevTools over its pipe (``--remote-debugging-pipe``: JSON messages, each
    ended by a NUL byte, on fds 3 and 4 of the browser)."""

    def __init__(self, write_fd: int, read_fd: int) -> None:
        self.w, self.r, self.n = write_fd, read_fd, 0
        self.events: list[dict[str, Any]] = []
        self.replies: dict[int, dict[str, Any]] = {}
        self.closed = False
        self.lock = threading.Lock()
        self.ready = threading.Condition(self.lock)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        buf = b""
        while True:
            try:
                chunk = os.read(self.r, 1 << 16)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while b"\0" in buf:
                raw, buf = buf.split(b"\0", 1)
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                with self.ready:
                    if "id" in msg:
                        self.replies[msg["id"]] = msg
                    else:
                        self.events.append(msg)
                    self.ready.notify_all()
        with self.ready:
            self.closed = True
            self.ready.notify_all()

    def call(self, method: str, params: Optional[dict] = None, session: str = "",
             wait: float = 30.0) -> dict[str, Any]:
        """One command and its reply (any thread may call)."""
        with self.lock:
            self.n += 1
            n = self.n
            msg = {"id": n, "method": method, "params": params or {}}
            if session:
                msg["sessionId"] = session
            os.write(self.w, json.dumps(msg).encode() + b"\0")
            end = time.monotonic() + wait
            while n not in self.replies:
                left = end - time.monotonic()
                if self.closed:
                    raise ConnectionError("the browser closed")
                if left <= 0:
                    raise TimeoutError(method)
                self.ready.wait(left)
            got = self.replies.pop(n)
        if "error" in got:
            raise RuntimeError(f"{method}: {got['error'].get('message')}")
        return got.get("result") or {}

    def wait_for(self, method: str, seconds: float) -> bool:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if any(e.get("method") == method for e in self.events):
                return True
            time.sleep(0.05)
        return False


# what a page reports going wrong as it runs: an uncaught error, console.error, a browser
# message at error level (a library its policy blocks, a resource that failed)
ERRORS = ("Runtime.exceptionThrown", "Runtime.consoleAPICalled", "Log.entryAdded")
# the screenshot waits for the page's typefaces and two frames (a script that draws on load)
SETTLED = ("document.fonts.ready.then(() => new Promise((r) => "
           "requestAnimationFrame(() => requestAnimationFrame(r))))")


def _error(e: dict[str, Any]) -> "tuple[str, str] | None":
    """(what went wrong, the address it concerns or "") of one browser event, or None."""
    p = e.get("params") or {}
    if e.get("method") == "Runtime.exceptionThrown":
        d = p.get("exceptionDetails") or {}
        return (str((d.get("exception") or {}).get("description") or d.get("text") or
                    "an uncaught error"), str(d.get("url") or ""))
    if e.get("method") == "Runtime.consoleAPICalled" and p.get("type") in ("error", "assert"):
        said = " ".join(str(a.get("value", a.get("description", ""))) for a in p.get("args") or [])
        return f"console.{p['type']}: {said}", ""
    entry = p.get("entry") or {}
    if e.get("method") == "Log.entryAdded" and entry.get("level") == "error":
        return str(entry.get("text") or ""), str(entry.get("url") or "")
    return None


def _origins(allowed: dict[str, list[str]]) -> set[str]:
    """The origins of what the page's own policy allows (``artifact_cdn.sources``)."""
    from urllib.parse import urlsplit
    out = set()
    for srcs in allowed.values():
        for src in srcs:
            u = urlsplit(src)
            if u.scheme == "https" and u.netloc:
                out.add(f"https://{u.netloc.lower()}")
    return out


def _hint_allowed(href: str, reach: set[str], allowed: dict[str, list[str]]) -> bool:
    """A resource hint the page may hold: to itself (no host), or to an origin, or under a
    library, its own policy already allows (it names nothing new to the browser)."""
    from urllib.parse import urlsplit
    from . import artifact_cdn
    u = urlsplit(href)
    if u.scheme in ("data", "blob", "about") or (u.scheme in ("", "file") and not u.netloc):
        return True     # the page itself; "//host" checked from file:// names a host, as in the app
    origin = f"{u.scheme}://{u.netloc.lower()}"
    return origin in reach and (u.path in ("", "/") or
                                artifact_cdn.within(href, allowed) is not None)


def exercise(work: Path, name: str, run: Any, chrome: str, browser_dir: str) -> dict[str, Any]:
    """Run and exercise ``/work/out/<name>`` (module doc) under the policy the app frames it
    with (``file_build.check_csp``): ``{"png", "problems", "errors", "controls"}``, or
    ``{"why"}`` when the browser could not do it. ``errors``: what the page reported going
    wrong as it loaded and was used (said to the model; the page is still its own)."""
    from . import artifact_cdn
    from .file_build import check_csp
    src = (work / "out" / name).read_text("utf-8", "replace")
    allowed = artifact_cdn.sources(src)
    view = work / "render" / "exercised-page.html"   # a plain name: its address as asked
    policy = f'<meta http-equiv="Content-Security-Policy" content="{check_csp(src)}">'
    at = src.lower().find("<head>")
    view.write_text(src[:at + 6] + policy + src[at + 6:] if at >= 0 else policy + src, "utf-8")
    url = f"file:///work/render/{view.name}"
    import fcntl

    def high(fd: int) -> int:   # numbers past 4, so the browser's 3 and 4 are free to take
        moved = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 10)
        os.close(fd)
        return moved
    to_r, to_w = (high(fd) for fd in os.pipe())
    from_r, from_w = (high(fd) for fd in os.pipe())
    argv = ["/bin/bash", "-c", f'exec "$0" "$@" 3<&{to_r} 4>&{from_w} {to_r}<&- {from_w}>&-',
            chrome, "--headless=new", "--no-sandbox", "--disable-gpu", "--hide-scrollbars",
            "--remote-debugging-pipe", "--user-data-dir=/work/.home/chrome-check",
            "--host-resolver-rules=MAP * ~NOTFOUND", "about:blank"]
    result: dict[str, Any] = {}

    def drive() -> None:
        cdp = _Pipe(to_w, from_r)
        try:
            cdp.call("Target.setDiscoverTargets", {"discover": True})
            target = cdp.call("Target.createTarget", {"url": "about:blank"})["targetId"]
            sid = cdp.call("Target.attachToTarget", {"targetId": target, "flatten": True})[
                "sessionId"]
            for method, params in (("Page.enable", {}), ("Runtime.enable", {}),
                                   ("Network.enable", {}), ("Log.enable", {}),
                                   ("Fetch.enable", {"patterns": [{"urlPattern": "*"}]}),
                                   ("Page.addScriptToEvaluateOnNewDocument",
                                    {"source": INSTRUMENT}),
                                   ("Emulation.setDeviceMetricsOverride",
                                    {"width": 1280, "height": 1600, "deviceScaleFactor": 1,
                                     "mobile": False})):
                cdp.call(method, params, sid)
            blocked: list[str] = []
            missing: list[str] = []
            stop = threading.Event()

            def answer(rid: str, asked: str, fetch_url: str) -> None:
                # a library, font or file its own policy allows: the host's copy (GET, cached)
                try:
                    body = artifact_cdn.fetch(fetch_url)
                except OSError as err:
                    LOG.warning("artifact library not fetched: %s", str(err)[:200])
                    missing.append(asked)
                    body = None
                try:
                    if body is None:
                        cdp.call("Fetch.failRequest", {"requestId": rid,
                                                       "errorReason": "Failed"}, sid)
                    else:
                        cdp.call("Fetch.fulfillRequest", {
                            "requestId": rid, "responseCode": 200, "body":
                            base64.b64encode(body).decode(), "responseHeaders": [
                                {"name": "Content-Type",
                                 "value": artifact_cdn.content_type(fetch_url)},
                                {"name": "Access-Control-Allow-Origin", "value": "*"}]},
                            sid, wait=60)
                except (RuntimeError, TimeoutError, ConnectionError):
                    pass

            def gate() -> None:   # every request the page makes: itself, its own policy's, or blocked
                done = 0
                while not stop.is_set():
                    for e in cdp.events[done:]:
                        if e.get("method") == "Fetch.requestPaused":
                            asked = e["params"]["request"]["url"]
                            rid = e["params"]["requestId"]
                            fetch_url = artifact_cdn.within(asked, allowed)
                            try:
                                if asked == url or asked.startswith(("data:", "blob:")):
                                    cdp.call("Fetch.continueRequest", {"requestId": rid}, sid)
                                elif fetch_url:
                                    threading.Thread(target=answer, args=(rid, asked, fetch_url),
                                                     daemon=True).start()
                                else:
                                    blocked.append(asked)
                                    cdp.call("Fetch.failRequest", {
                                        "requestId": rid, "errorReason": "BlockedByClient"}, sid)
                            except (RuntimeError, TimeoutError, ConnectionError):
                                pass
                    done = len(cdp.events)
                    time.sleep(0.02)
            threading.Thread(target=gate, daemon=True).start()
            cdp.call("Page.navigate", {"url": url}, sid)
            if not cdp.wait_for("Page.loadEventFired", 30):
                result["why"] = "the page did not finish loading"
                return
            time.sleep(0.3)
            try:
                cdp.call("Runtime.evaluate", {"expression": SETTLED, "awaitPromise": True},
                         sid, wait=15)
            except (RuntimeError, TimeoutError):
                pass   # a page whose fonts never settle is drawn as it stands
            loaded = len(cdp.events)
            shot = cdp.call("Page.captureScreenshot", {"format": "png"}, sid)
            try:
                got = cdp.call("Runtime.evaluate", {"expression": EXERCISE,
                                                    "awaitPromise": True,
                                                    "returnByValue": True}, sid, wait=SECONDS)
            except RuntimeError as err:   # the page left itself while being used
                if "navigated" not in str(err) and "destroyed" not in str(err):
                    raise
                got = {"result": {"value": {"nav": "(the page itself)"}}}
            time.sleep(SETTLE)
            stop.set()
            value = (got.get("result") or {}).get("value") or {}
            later = cdp.events[loaded:]
            problems = [f"the library {u[:80]!r} could not be fetched to check the page"
                        for u in dict.fromkeys(missing)]
            problems += [f"it asked for {u[:80]!r} (blocked: {artifact_cdn.why_not(u)})"
                         for u in dict.fromkeys(blocked)]
            said = set(blocked) | set(missing)
            errors = [err for err, at in filter(None, map(_error, list(cdp.events)))
                      if at not in said]
            if any(e.get("method") in ("Page.frameRequestedNavigation",
                                       "Page.frameScheduledNavigation") or
                   (e.get("method") == "Page.frameNavigated" and e.get("sessionId") == sid)
                   for e in later):
                problems.append("it navigates when used (a link, a location change or a "
                                "refresh): a page shown in the app never leaves itself")
            if value.get("nav"):
                problems.append(f"a link or control leaves the page ({str(value['nav'])[:80]!r})"
                                ": a page shown in the app never leaves itself")
            reach = _origins(allowed)
            for hint in {(str(h.get("rel")), str(h.get("href"))) for h in
                         value.get("hints") or [] if isinstance(h, dict)}:
                if not _hint_allowed(hint[1], reach, allowed):
                    problems.append(f"it hints the browser to reach {hint[1][:80]!r} "
                                    f"({hint[0]}): a host outside the libraries it names; a "
                                    "page shown in the app reaches no other")
            if value.get("opened") or any(e.get("method") == "Target.targetCreated" and
                                          e["params"]["targetInfo"].get("type") == "page" and
                                          e["params"]["targetInfo"]["targetId"] != target
                                          for e in later):
                problems.append("it opens a window")
            result.update({"problems": problems,
                           "errors": [e if len(e) <= 500 else e[:500] + " (cut)"
                                      for e in dict.fromkeys(errors)],
                           "controls": value.get("controls", 0),
                           "png": base64.b64decode(shot["data"]) if shot.get("data") else None})
        except (RuntimeError, TimeoutError, ConnectionError, KeyError) as err:
            result["why"] = f"the browser could not run the page ({type(err).__name__}: {err})"
        finally:
            try:   # the browser ends with the exercise, never waits for its run's bound
                cdp.call("Browser.close", wait=5)
            except (RuntimeError, TimeoutError, ConnectionError, OSError):
                pass

    driver = threading.Thread(target=drive, daemon=True)
    open_fds = {to_r, to_w, from_r, from_w}

    def close(fd: int) -> None:   # each once: a closed number may be another file's next
        if fd in open_fds:
            open_fds.discard(fd)
            os.close(fd)
    try:
        def started() -> None:   # the browser holds its ends now
            close(to_r)
            close(from_w)
            driver.start()
        ran = run(work, argv, extra=[browser_dir], timeout=SECONDS + 60,
                  pass_fds=(to_r, from_w), started=started, address_space=False)
    finally:
        for fd in list(open_fds):
            close(fd)
    driver.join(timeout=5)
    if not result:
        result["why"] = "the browser stopped: " + (ran.stderr[-300:] or ran.stopped or "")
    return result


__all__ = ["exercise"]
