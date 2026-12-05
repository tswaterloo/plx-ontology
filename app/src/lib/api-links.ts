// Same-origin /api links (downloads, "open original") for every sign-in mode.
//
// In Microsoft (Entra) mode the session is a Bearer token sent as a header by lib/api.ts; a
// plain `<a href="/api/..." download>` or a tab opened on an /api URL carries no header and the
// server answers 401 (pilot 12-04: four refused downloads while the fetched preview worked).
// One delegated click handler (`installApiLinks`) takes every such link instead of each site:
// it fetches the file with the session's headers and saves it under the link's name (or the
// server's), or shows it in a new tab. Cookie mode (dev and access links) is left to the
// browser exactly as before. Code that opens a URL itself goes through `openHref`.

import { fetchApiFile, usesBearerToken } from "./api";
import { plainError } from "./errors";

/** The same-origin `/api/` path (with its query) `href` names, or null for anything else. */
export function apiPathOf(href: string | null | undefined, origin: string = typeof location !== "undefined" ? location.origin : ""): string | null {
  if (!href || typeof href !== "string" || !origin) return null;
  let u: URL;
  try {
    u = new URL(href, origin);
  } catch {
    return null;
  }
  if (u.origin !== origin || !u.pathname.startsWith("/api/")) return null;
  return `${u.pathname}${u.search}`;
}

/** The file name a response states (Content-Disposition `filename*` first, then `filename`). */
export function dispositionName(header: string | null | undefined): string | null {
  if (!header) return null;
  const star = /filename\*\s*=\s*([^;]+)/i.exec(header);
  if (star) {
    const raw = star[1].trim().replace(/^"(.*)"$/, "$1");
    const value = raw.includes("''") ? raw.slice(raw.indexOf("''") + 2) : raw;
    try {
      const name = decodeURIComponent(value).trim();
      if (name) return name;
    } catch {
      // a malformed encoding: try the plain name
    }
  }
  const plain = /filename\s*=\s*("([^"]*)"|[^;]+)/i.exec(header);
  const name = (plain?.[2] ?? plain?.[1] ?? "").trim();
  return name || null;
}

function lastSegment(path: string): string {
  const seg = path.split("?")[0].split("/").filter(Boolean).pop() ?? "download";
  try {
    return decodeURIComponent(seg);
  } catch {
    return seg;
  }
}

type Problem = { message: string; at: number };
const problemListeners = new Set<(p: Problem) => void>();
/** Called when a download or an open failed (the notice says why); returns the unsubscribe. */
export function onApiLinkProblem(f: (p: Problem) => void): () => void {
  problemListeners.add(f);
  return () => void problemListeners.delete(f);
}
function tellProblem(err: unknown): void {
  const message = `The file did not open: ${plainError(err)}`;
  for (const f of [...problemListeners]) {
    try {
      f({ message, at: Date.now() });
    } catch {
      // a listener never breaks the others
    }
  }
}

// a blob URL lives long enough for a large file to be read by the tab or the save
const BLOB_KEEP_MS = 5 * 60_000;

function saveBlob(blob: Blob, name: string): void {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.rel = "noopener";
  a.style.display = "none";
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), BLOB_KEEP_MS);
}

/** Fetches `path` with the session's identity, then saves it (`download`: the name; "" = the
 * server's name) or shows it in `tab` (opened at the click, so no popup blocker stops it; when
 * none could be opened, e.g. the desktop app, the file is saved instead). */
export async function openApiFile(path: string, opts: { download?: string | null; tab?: Window | null } = {}): Promise<void> {
  const tab = opts.tab ?? null;
  try {
    const res = await fetchApiFile(path);
    const blob = await res.blob();
    const name = (opts.download || "").trim() || dispositionName(res.headers.get("content-disposition")) || lastSegment(path);
    if (opts.download == null && tab && !tab.closed) {
      const url = URL.createObjectURL(blob);
      tab.location.href = url;
      setTimeout(() => URL.revokeObjectURL(url), BLOB_KEEP_MS);
      return;
    }
    if (tab && !tab.closed) tab.close();
    saveBlob(blob, name);
  } catch (err) {
    if (tab && !tab.closed) tab.close();
    tellProblem(err);
  }
}

function blankTab(): Window | null {
  const w = window.open("", "_blank");
  if (w) {
    try {
      w.opener = null;
    } catch {
      // some browsers make opener read-only: the blob page holds no script either way
    }
  }
  return w;
}

/** Opens `href` in a new tab: a same-origin /api URL through the session's identity in Entra
 * mode (a bare tab would be refused), anything else as a normal link. */
export function openHref(href: string): void {
  const path = apiPathOf(href);
  if (path && usesBearerToken()) {
    void openApiFile(path, { tab: blankTab() });
    return;
  }
  window.open(href, "_blank", "noopener,noreferrer");
}

function linkOf(target: EventTarget | null): HTMLAnchorElement | null {
  const el = target instanceof Element ? target : target instanceof Node ? target.parentElement : null;
  const a = el?.closest("a[href]");
  return a instanceof HTMLAnchorElement ? a : null;
}

/** The delegated handler: a click (or middle click) on any same-origin /api link while the
 * session is a Microsoft token. Returns true when it took the click. */
export function handleApiLinkClick(e: MouseEvent): boolean {
  if (e.defaultPrevented || !usesBearerToken()) return false;
  if (e.button !== 0 && e.button !== 1) return false;
  const a = linkOf(e.target);
  if (!a) return false;
  const path = apiPathOf(a.getAttribute("href"));
  if (!path) return false;
  e.preventDefault();
  const download = a.hasAttribute("download") ? a.getAttribute("download") ?? "" : null;
  // a link that would leave the app (same tab) opens its file in a new tab instead: the blob
  // page would replace the Workbench otherwise
  void openApiFile(path, { download, tab: download == null ? blankTab() : null });
  return true;
}

/** Installs the handler once on the document; returns the uninstall. */
export function installApiLinks(doc: Document = document): () => void {
  const onClick = (e: MouseEvent) => void handleApiLinkClick(e);
  doc.addEventListener("click", onClick);
  doc.addEventListener("auxclick", onClick);
  return () => {
    doc.removeEventListener("click", onClick);
    doc.removeEventListener("auxclick", onClick);
  };
}
