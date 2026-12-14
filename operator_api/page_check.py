"""An interactive page the Ask built (``plx.build_file``), run and used before it is kept, for
its safety only (what it says is the model's own):
headless Chromium in the build sandbox, driven over its DevTools pipe (no port, no socket),
loads the page, clicks every button, link and clickable element, steps every select through
its options, types into every field and toggles every box. What it finds:

* **Anything leaving** (``problems``): a request for anything but the page itself (``data:``
  and ``blob:`` excepted) is blocked and refuses the page; so does any navigation of the
  page or a frame after it loaded (a link, a location change, a meta refresh) and any new
  window. ``static_problems`` refuses, before anything runs, the source forms that navigate
  or run strings as code (a location assignment, a meta refresh, ``window.name``,
  ``eval``/``Function``/``import()``, a ``src``/``srcdoc``/``href`` set at runtime, a
  ``window.open``, ``document.write``, a form, a base, a frame or an object).

The app keeps a third layer: it blanks the frame on any second load (``artifact-frame``).
What remains possible is said in ``file_build``'s module doc. Evidence: isolated-fixture
(``operator_api/tests/test_file_build.py``)."""
from __future__ import annotations

import base64
import json
import logging
import os
import queue
import re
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
  return { opened: !!window.__plxOpened,
           nav: window.__plxNav || '', controls: els.length };
})()
"""

# the source forms that navigate the page or run strings as code (module doc)
_STATIC = [
    (r"\b(?:window|self|top|parent|document|globalThis)\s*\.\s*location\b|"
     r"(?<![\w.$])location\s*(?:=[^=]|\.\s*(?:href|assign|replace|reload)\b)",
     "it changes the page's location"),
    (r"<meta\b[^>]*http-equiv\s*=\s*['\"]?\s*refresh", "it has a meta refresh"),
    (r"\b(?:window|self|top)\s*\.\s*name\b", "it uses window.name"),
    (r"(?<![\w.$])eval\s*\(|(?<![\w.$])(?:new\s+)?Function\s*\(|(?<![\w.$])import\s*\(",
     "it runs a string as code (eval, Function or import())"),
    (r"\bset(?:Timeout|Interval)\s*\(\s*['\"`]", "it runs a string as code on a timer"),
    (r"\.\s*(?:src|srcdoc|href|action|formAction|data)\s*=[^=]|"
     r"setAttribute\s*\(\s*['\"](?:src|srcdoc|href|action|formaction|data|http-equiv)['\"]",
     "it sets an address (src, srcdoc, href, action) at runtime"),
    (r"\bwindow\s*\.\s*open\b|(?<![\w.$])open\s*\(\s*['\"`]", "it opens a window"),
    (r"\bdocument\s*\.\s*write(?:ln)?\s*\(", "it writes the document with document.write"),
    (r"<\s*(?:form|base|iframe|frame|object|embed|link|portal)\b", "it holds a form, base, "
     "frame, object or link element"),
    (r"\b(?:fetch|XMLHttpRequest|WebSocket|EventSource|sendBeacon)\b", "it makes requests"),
]


def static_problems(source: str) -> list[str]:
    """What in the page's source navigates or runs strings as code (module doc)."""
    out = []
    for pattern, why in _STATIC:
        m = re.search(pattern, source, re.I)
        if m:
            out.append(f"{why} ({m.group(0).strip()[:60]!r})")
    return out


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


def exercise(work: Path, name: str, run: Any, chrome: str, browser_dir: str,
             csp: str) -> dict[str, Any]:
    """Run and exercise ``/work/out/<name>`` (module doc): ``{"png", "problems",
    "controls"}``, or ``{"why"}`` when the browser could not do it."""
    src = (work / "out" / name).read_text("utf-8", "replace")
    view = work / "render" / "exercised-page.html"   # a plain name: its address as asked
    policy = f'<meta http-equiv="Content-Security-Policy" content="{csp}">'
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
                                   ("Network.enable", {}),
                                   ("Fetch.enable", {"patterns": [{"urlPattern": "*"}]}),
                                   ("Page.addScriptToEvaluateOnNewDocument",
                                    {"source": INSTRUMENT}),
                                   ("Emulation.setDeviceMetricsOverride",
                                    {"width": 1280, "height": 1600, "deviceScaleFactor": 1,
                                     "mobile": False})):
                cdp.call(method, params, sid)
            blocked: list[str] = []
            stop = threading.Event()

            def gate() -> None:   # every request the page makes: itself, or blocked and said
                done = 0
                while not stop.is_set():
                    for e in cdp.events[done:]:
                        if e.get("method") == "Fetch.requestPaused":
                            asked = e["params"]["request"]["url"]
                            rid = e["params"]["requestId"]
                            try:
                                if asked == url or asked.startswith(("data:", "blob:")):
                                    cdp.call("Fetch.continueRequest", {"requestId": rid}, sid)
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
            loaded = len(cdp.events)
            time.sleep(0.3)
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
            problems = [f"it asked for {u[:80]!r} (blocked)" for u in dict.fromkeys(blocked)]
            if any(e.get("method") in ("Page.frameRequestedNavigation",
                                       "Page.frameScheduledNavigation") or
                   (e.get("method") == "Page.frameNavigated" and e.get("sessionId") == sid)
                   for e in later):
                problems.append("it navigates when used (a link, a location change or a "
                                "refresh): a page shown in the app never leaves itself")
            if value.get("nav"):
                problems.append(f"a link or control leaves the page ({str(value['nav'])[:80]!r})"
                                ": a page shown in the app never leaves itself")
            if value.get("opened") or any(e.get("method") == "Target.targetCreated" and
                                          e["params"]["targetInfo"].get("type") == "page" and
                                          e["params"]["targetInfo"]["targetId"] != target
                                          for e in later):
                problems.append("it opens a window")
            result.update({"problems": problems,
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


__all__ = ["exercise", "static_problems"]
