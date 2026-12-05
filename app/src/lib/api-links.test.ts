import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setTokenProvider } from "./api";
import { apiPathOf, dispositionName, installApiLinks, onApiLinkProblem, openHref } from "./api-links";

// Pilot 12-04: in Microsoft sign-in a plain <a href="/api/..." download> carries no Bearer
// header and the server answered 401 while the fetched preview worked. Every same-origin /api
// link goes through one delegated handler; cookie mode stays the browser's own.

function link(href: string, attrs: Record<string, string> = {}): HTMLAnchorElement {
  const a = document.createElement("a");
  a.setAttribute("href", href);
  for (const [k, v] of Object.entries(attrs)) a.setAttribute(k, v);
  a.textContent = "file";
  document.body.appendChild(a);
  return a;
}

function click(el: Element, init: MouseEventInit = {}): MouseEvent {
  const ev = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0, ...init });
  el.dispatchEvent(ev);
  return ev;
}

describe("same-origin /api links in every sign-in mode", () => {
  let uninstall: () => void;
  type FetchFn = (input: string, init?: RequestInit) => Promise<Response>;
  let fetchMock: ReturnType<typeof vi.fn<FetchFn>>;
  let saved: { href: string; download: string }[];
  const realClick = HTMLAnchorElement.prototype.click;

  beforeEach(() => {
    uninstall = installApiLinks();
    fetchMock = vi.fn<FetchFn>(async () => new Response("PK", { status: 200, headers: { "content-disposition": "attachment; filename*=UTF-8''Robertet%202025.xlsx" } }));
    vi.stubGlobal("fetch", fetchMock);
    saved = [];
    HTMLAnchorElement.prototype.click = function (this: HTMLAnchorElement) {
      saved.push({ href: this.href, download: this.download });
    };
    (URL as unknown as { createObjectURL: unknown }).createObjectURL = vi.fn(() => "blob:http://localhost/1");
    (URL as unknown as { revokeObjectURL: unknown }).revokeObjectURL = vi.fn();
  });

  afterEach(() => {
    uninstall();
    setTokenProvider(null);
    vi.unstubAllGlobals();
    HTMLAnchorElement.prototype.click = realClick;
    document.body.innerHTML = "";
  });

  it("downloads with the Microsoft token and the link's file name", async () => {
    setTokenProvider(async () => "tok-1");
    const ev = click(link("/api/instruct/files/f_abc", { download: "Robertet.xlsx" }));
    expect(ev.defaultPrevented).toBe(true);
    await vi.waitFor(() => expect(saved).toHaveLength(1));
    const [path, init] = fetchMock.mock.calls[0];
    expect(path).toBe("/api/instruct/files/f_abc");
    expect((init?.headers as Record<string, string>).Authorization).toBe("Bearer tok-1");
    expect(saved[0]).toEqual({ href: "blob:http://localhost/1", download: "Robertet.xlsx" });
  });

  it("takes the server's name when the link names none, and a click inside the link counts", async () => {
    setTokenProvider(async () => "tok-1");
    const a = link("/api/instruct/files/f_abc", { download: "" });
    const inner = document.createElement("span");
    a.appendChild(inner);
    click(inner);
    await vi.waitFor(() => expect(saved).toHaveLength(1));
    expect(saved[0].download).toBe("Robertet 2025.xlsx");
  });

  it("opens an /api original in a tab opened at the click", async () => {
    setTokenProvider(async () => "tok-1");
    const tab = { closed: false, close: vi.fn(), location: { href: "" }, opener: {} };
    const open = vi.fn(() => tab);
    vi.stubGlobal("open", open);
    click(link("/api/files/original?handle=sp%3A1", { target: "_blank" }));
    expect(open).toHaveBeenCalledTimes(1);   // synchronously, inside the click
    await vi.waitFor(() => expect(tab.location.href).toBe("blob:http://localhost/1"));
    expect(fetchMock.mock.calls[0][0]).toBe("/api/files/original?handle=sp%3A1");
    expect(tab.opener).toBeNull();
  });

  it("leaves cookie mode, other origins and non-/api links to the browser", () => {
    const cookie = click(link("/api/instruct/files/f_abc", { download: "a.xlsx" }));
    expect(cookie.defaultPrevented).toBe(false);
    setTokenProvider(async () => "tok-1");
    for (const href of ["https://contoso.sharepoint.com/api/x", "/ask?c=1", "/apix/1"]) {
      expect(click(link(href)).defaultPrevented).toBe(false);
    }
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("says why a download failed, and closes the tab it opened", async () => {
    setTokenProvider(async () => "tok-1");
    fetchMock.mockImplementation(async () => new Response(JSON.stringify({ error: { code: "not_found", message: "x" } }), { status: 404 }));
    const tab = { closed: false, close: vi.fn(), location: { href: "" }, opener: {} };
    vi.stubGlobal("open", vi.fn(() => tab));
    const said: string[] = [];
    const off = onApiLinkProblem((p) => said.push(p.message));
    openHref("/api/instruct/files/f_gone");
    await vi.waitFor(() => expect(said).toHaveLength(1));
    expect(said[0]).toMatch(/^The file did not open: /);
    expect(tab.close).toHaveBeenCalled();
    off();
  });

  it("reads paths and file names strictly", () => {
    expect(apiPathOf("/api/a?b=1", "http://localhost")).toBe("/api/a?b=1");
    expect(apiPathOf("http://evil.test/api/a", "http://localhost")).toBeNull();
    expect(apiPathOf("javascript:alert(1)", "http://localhost")).toBeNull();
    expect(apiPathOf(null, "http://localhost")).toBeNull();
    expect(dispositionName('attachment; filename="Plain name.pdf"')).toBe("Plain name.pdf");
    expect(dispositionName("attachment")).toBeNull();
  });
});
