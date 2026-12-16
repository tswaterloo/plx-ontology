import { render, screen, waitFor, act } from "@testing-library/react";
import { useEffect } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: vi.fn(), push: vi.fn() }), usePathname: () => "/", useSearchParams: () => new URLSearchParams() }));

import { AuthProvider, RequireAuth } from "./auth";
import { beginAuthCheck, setTokenProvider, settleAuth } from "@/lib/api";
import { resetSessionCaches } from "@/lib/session-cache";
import { getRecurring } from "@/lib/api";

const mounts = vi.hoisted(() => ({ n: 0 }));
function Page() {
  useEffect(() => {
    mounts.n += 1;
    void getRecurring().catch(() => undefined);   // the page's own read, at its first render
  }, []);
  return <div>page</div>;
}

afterEach(() => {
  vi.unstubAllGlobals();
  setTokenProvider(null);
  resetSessionCaches();
  mounts.n = 0;
});

function json(status: number, body: unknown) {
  return Promise.resolve(new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } }));
}

describe("W1: the page's reads do not wait for the sign-in check", () => {
  it("the page is drawn and reads while the check is open, and is not mounted a second time when it answers", async () => {
    const asked: string[] = [];
    let answerMe: (r: Response) => void = () => undefined;
    vi.stubGlobal("fetch", vi.fn((u: string) => {
      asked.push(String(u));
      if (String(u) === "/api/auth/config") return json(200, { mode: "dev", dev_login: true });
      if (String(u) === "/api/me") return new Promise<Response>((r) => (answerMe = r));
      return json(200, { items: [] });
    }));
    render(<AuthProvider><RequireAuth fallback={<div>skeleton</div>}><Page /></RequireAuth></AuthProvider>);
    expect(screen.getByText("page")).toBeTruthy();
    await waitFor(() => expect(asked).toContain("/api/instructions/recurring"));
    expect(asked.indexOf("/api/me")).toBeGreaterThan(-1);
    await act(async () => answerMe(await json(200, { principal: "plx:staff:ana" })));
    await waitFor(() => expect(screen.getByText("page")).toBeTruthy());
    expect(mounts.n).toBe(1);
    expect(asked.filter((u) => u === "/api/instructions/recurring")).toHaveLength(1);
  });

  it("a refused sign-in check replaces the page with the fallback", async () => {
    vi.stubGlobal("fetch", vi.fn((u: string) => {
      if (String(u) === "/api/auth/config") return json(200, { mode: "dev", dev_login: true });
      if (String(u) === "/api/me") return json(401, { error: { code: "sign_in_required" } });
      return json(401, { error: { code: "sign_in_required" } });
    }));
    render(<AuthProvider><RequireAuth fallback={<div>skeleton</div>}><Page /></RequireAuth></AuthProvider>);
    await waitFor(() => expect(screen.getByText("skeleton")).toBeTruthy());
  });

  it("Microsoft mode: a read sent before the token is installed is sent once more with it; cookie mode keeps its 401", async () => {
    const sent: Array<string | null> = [];
    vi.stubGlobal("fetch", vi.fn((u: string, init?: RequestInit) => {
      const auth = (init?.headers as Record<string, string> | undefined)?.Authorization ?? null;
      sent.push(auth);
      return auth ? json(200, { items: [] }) : json(401, { error: { code: "sign_in_required" } });
    }));
    beginAuthCheck();
    const read = getRecurring();
    await waitFor(() => expect(sent).toHaveLength(1));
    setTokenProvider(async () => "tok");
    settleAuth();
    await expect(read).resolves.toEqual({ items: [] });
    expect(sent).toEqual([null, "Bearer tok"]);
    // cookie mode: the check settles with no provider, the 401 is the answer
    setTokenProvider(null);
    resetSessionCaches();
    beginAuthCheck();
    const plain = getRecurring().catch((e) => e);
    await waitFor(() => expect(sent).toHaveLength(3));
    settleAuth();
    expect(await plain).toMatchObject({ status: 401 });
    expect(sent).toHaveLength(3);
  });

  it("Microsoft mode: a page's first read, started before the provider's own effects, is sent again with the token", async () => {
    // 12-15: reopening /ask?c=<chat> read the chat in the page's first effect, before the
    // provider opened its check, so the 401 was final: "Your session has ended"
    settleAuth();
    const sent: Array<string | null> = [];
    vi.stubGlobal("fetch", vi.fn((u: string, init?: RequestInit) => {
      if (String(u) === "/api/auth/config") return new Promise<Response>(() => undefined);   // still asking
      const auth = (init?.headers as Record<string, string> | undefined)?.Authorization ?? null;
      sent.push(auth);
      return auth ? json(200, { items: [] }) : json(401, { error: { code: "sign_in_required" } });
    }));
    const got: unknown[] = [];
    function FirstRead() {
      useEffect(() => {
        getRecurring().then((r) => got.push(r), (e) => got.push(e));
      }, []);
      return <div>reader</div>;
    }
    render(<AuthProvider><FirstRead /></AuthProvider>);
    await waitFor(() => expect(sent).toHaveLength(1));
    setTokenProvider(async () => "tok");
    settleAuth();
    await waitFor(() => expect(got).toHaveLength(1));
    expect(got[0]).toEqual({ items: [] });
    expect(sent).toEqual([null, "Bearer tok"]);
  });

  it("Microsoft mode: a first read whose 401 arrives after the sign-in check settled is still sent again with the token", async () => {
    // 12-15 phone walk of /artifacts: the check settled while the read was in flight, so the
    // tokenless 401 was taken as the end of the session
    beginAuthCheck();
    const sent: Array<string | null> = [];
    let answer: (r: Response) => void = () => undefined;
    vi.stubGlobal("fetch", vi.fn((_u: string, init?: RequestInit) => {
      const auth = (init?.headers as Record<string, string> | undefined)?.Authorization ?? null;
      sent.push(auth);
      if (auth) return json(200, { items: [] });
      return new Promise<Response>((r) => (answer = r));
    }));
    const got = getRecurring();
    await waitFor(() => expect(sent).toHaveLength(1));
    setTokenProvider(async () => "tok");
    settleAuth();                                                    // settled mid-flight
    answer(new Response(JSON.stringify({ error: { code: "sign_in_required" } }), { status: 401, headers: { "Content-Type": "application/json" } }));
    await expect(got).resolves.toEqual({ items: [] });
    expect(sent).toEqual([null, "Bearer tok"]);
  });

  it("ticket sign-in redeems the ticket before calling /api/me so no 401 occurs", async () => {
    window.history.replaceState(null, "", "/?ticket=secret-123");
    const order: string[] = [];
    let loggedIn = false;
    vi.stubGlobal("fetch", vi.fn((u: string) => {
      const path = String(u);
      order.push(path);
      if (path === "/api/auth/config") return json(200, { mode: "dev", dev_login: true, sign_in: "access_link" });
      if (path === "/api/auth/dev-login") {
        loggedIn = true;
        return json(200, { ok: true });
      }
      if (path === "/api/me") {
        return loggedIn ? json(200, { principal: "plx:staff:ana" }) : json(401, { error: { code: "sign_in_required" } });
      }
      return json(200, { items: [] });
    }));
    render(<AuthProvider><RequireAuth fallback={<div>skeleton</div>}><div>signed-in-page</div></RequireAuth></AuthProvider>);
    await waitFor(() => expect(order).toContain("/api/me"));
    expect(order.indexOf("/api/auth/dev-login")).toBeGreaterThan(-1);
    expect(order.indexOf("/api/auth/dev-login")).toBeLessThan(order.indexOf("/api/me"));
    await waitFor(() => expect(screen.getByText("signed-in-page")).toBeTruthy());
    expect(window.location.search).toBe("");
  });
});
