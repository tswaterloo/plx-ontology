import { beforeEach, describe, expect, it, vi } from "vitest";

const pca = vi.hoisted(() => ({
  loginRedirect: vi.fn(async (_r: Record<string, unknown>) => undefined),
  handleRedirectPromise: vi.fn(async () => null),
  getActiveAccount: vi.fn(() => null as unknown),
  getAllAccounts: vi.fn(() => [] as unknown[]),
  setActiveAccount: vi.fn(),
  clearCache: vi.fn(),
  acquireTokenSilent: vi.fn(),
}));
vi.mock("@azure/msal-browser", () => {
  class InteractionRequiredAuthError extends Error {
    constructor(public errorCode: string) {
      super(errorCode);
    }
  }
  return {
    CacheLookupPolicy: { AccessTokenAndRefreshToken: 1 },
    InteractionRequiredAuthError,
    createStandardPublicClientApplication: vi.fn(async () => pca),
  };
});

import { entraSignIn, knownLoginHint, signInRequest, startEntra } from "./msal";

const cfg = { client_id: "c", authority: "https://login.microsoftonline.com/11111111-1111-1111-1111-111111111111", scopes: ["api://x/.default"], tenant_id: "11111111-1111-1111-1111-111111111111" } as never;

describe("Microsoft sign-in account choice", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
    pca.loginRedirect.mockClear();
    pca.getActiveAccount.mockReturnValue(null);
    pca.getAllAccounts.mockReturnValue([]);
  });

  it("names the known account and shows no picker", () => {
    expect(signInRequest(["s"], "/x", "a@plx.test", false)).toEqual({ scopes: ["s"], state: "/x", loginHint: "a@plx.test" });
  });

  it("shows the picker with no known account, or when the person switches", () => {
    expect(signInRequest(["s"], "/x", null, false).prompt).toBe("select_account");
    const sw = signInRequest(["s"], "/x", "a@plx.test", true);
    expect(sw.prompt).toBe("select_account");
    expect(sw.loginHint).toBeUndefined();
  });

  it("signs in with the remembered account across tabs, and with the picker for a first sign-in or a switch", async () => {
    await startEntra(cfg);
    await entraSignIn("/home");
    expect(pca.loginRedirect.mock.calls[0][0]).toMatchObject({ prompt: "select_account" });

    pca.getActiveAccount.mockReturnValue({ username: "ana@plx.test" });
    pca.handleRedirectPromise.mockResolvedValueOnce({ account: { username: "ana@plx.test" }, state: "/home" } as never);
    await startEntra(cfg);
    expect(knownLoginHint()).toBe("ana@plx.test");

    pca.getActiveAccount.mockReturnValue(null);   // new tab: the session cache is empty
    await entraSignIn("/home");
    const req = pca.loginRedirect.mock.calls[1][0] as Record<string, unknown>;
    expect(req.loginHint).toBe("ana@plx.test");
    expect(req.prompt).toBeUndefined();

    await entraSignIn("/home", true);
    expect(pca.loginRedirect.mock.calls[2][0]).toMatchObject({ prompt: "select_account" });
  });

  it("keeps the sign-in for new tabs, and signing out clears it from both stores", async () => {
    const { createStandardPublicClientApplication } = await import("@azure/msal-browser");
    const { clearEntraActiveAccount } = await import("./msal");
    clearEntraActiveAccount();
    vi.mocked(createStandardPublicClientApplication).mockClear();
    vi.resetModules();
    const fresh = await import("./msal");
    await fresh.startEntra(cfg);
    const made = vi.mocked(createStandardPublicClientApplication).mock.calls[0][0] as { cache: { cacheLocation: string } };
    expect(made.cache.cacheLocation).toBe("localStorage");
    window.localStorage.setItem("msal.account.keys", "x");
    window.sessionStorage.setItem("msal.interaction.status", "x");
    window.localStorage.setItem("plx.other", "kept");
    fresh.clearEntraActiveAccount();
    expect(window.localStorage.getItem("msal.account.keys")).toBeNull();
    expect(window.sessionStorage.getItem("msal.interaction.status")).toBeNull();
    expect(window.localStorage.getItem("plx.other")).toBe("kept");
  });

  it("ignores a stored hint that is not an address", () => {
    window.localStorage.setItem("plx.entra.login_hint", "junk");
    expect(knownLoginHint()).toBeNull();
  });
});

// 12-15 owner: "requires sign in again way too often". A renewal that fails for a moment keeps
// the person signed in; only Microsoft saying the person is needed ends the session.
describe("Microsoft token renewal keeps the person signed in", () => {
  const ana = { username: "ana@plx.test", homeAccountId: "ana" };
  const later = () => new Date(Date.now() + 3600_000);
  const fail = (errorCode: string) => Object.assign(new Error(errorCode), { errorCode });

  beforeEach(async () => {
    vi.useRealTimers();
    window.localStorage.clear();
    window.sessionStorage.clear();
    const m = await import("./msal");   // (the module as the earlier test left the registry)
    m.clearEntraActiveAccount();
    pca.acquireTokenSilent.mockReset();
    pca.setActiveAccount.mockClear();
    pca.loginRedirect.mockClear();
    pca.getActiveAccount.mockReturnValue(ana);
    pca.getAllAccounts.mockReturnValue([ana]);
    await m.startEntra(cfg);
    window.localStorage.setItem("msal.token.keys.c", "kept");   // MSAL's shared store (every tab)
    pca.setActiveAccount.mockClear();
  });

  async function settle<T>(p: Promise<T>): Promise<T> {
    vi.useFakeTimers();
    try {
      const out = p.then((v) => ({ v }), (e) => ({ e }));
      await vi.runAllTimersAsync();
      const r = (await out) as { v?: T; e?: unknown };
      if ("e" in r) throw r.e;
      return r.v as T;
    } finally {
      vi.useRealTimers();
    }
  }

  it("retries a timeout or a network failure and comes back with a token", async () => {
    const { entraToken } = await import("./msal");
    pca.acquireTokenSilent
      .mockRejectedValueOnce(fail("no_network_connectivity"))
      .mockRejectedValueOnce(fail("timed_out"))
      .mockResolvedValueOnce({ accessToken: "tok-2", expiresOn: later() });
    expect(await settle(entraToken())).toBe("tok-2");
    expect(pca.setActiveAccount).not.toHaveBeenCalledWith(null);
    expect(window.localStorage.getItem("msal.token.keys.c")).toBe("kept");
  });

  it("when Microsoft stays unreachable: a plain retryable error, still signed in, and the next request tries again", async () => {
    const { entraToken } = await import("./msal");
    pca.acquireTokenSilent.mockRejectedValue(fail("post_request_failed"));
    await expect(settle(entraToken())).rejects.toMatchObject({ status: 503, code: "sign_in_unreachable" });
    expect(pca.acquireTokenSilent).toHaveBeenCalledTimes(3);
    expect(pca.setActiveAccount).not.toHaveBeenCalledWith(null);
    expect(window.localStorage.getItem("msal.token.keys.c")).toBe("kept");
    pca.acquireTokenSilent.mockReset().mockResolvedValueOnce({ accessToken: "tok-3", expiresOn: later() });
    expect(await settle(entraToken())).toBe("tok-3");
  });

  it("an expired refresh token (invalid_grant), interaction required or an unknown failure needs the person", async () => {
    const { entraTokenOutcome, InteractionRequiredAuthError } = { ...(await import("./msal")), ...(await import("@azure/msal-browser")) };
    for (const [err, code] of [
      [fail("invalid_grant"), "invalid_grant"],
      [new (InteractionRequiredAuthError as unknown as new (c: string) => Error)("login_required"), "login_required"],
      [fail("something_new"), "something_new"],
    ] as const) {
      pca.acquireTokenSilent.mockReset().mockRejectedValueOnce(err);
      expect(await settle(entraTokenOutcome())).toEqual({ need: "sign_in", code });
      expect(pca.acquireTokenSilent).toHaveBeenCalledTimes(1);   // not retried
    }
  });

  it("a token the server refused is renewed, not served again from the cache", async () => {
    const { entraToken } = await import("./msal");
    pca.acquireTokenSilent.mockResolvedValueOnce({ accessToken: "tok-a", expiresOn: later() });
    expect(await entraToken()).toBe("tok-a");
    expect(await entraToken()).toBe("tok-a");   // cached
    pca.acquireTokenSilent
      .mockResolvedValueOnce({ accessToken: "tok-a", expiresOn: later() })   // MSAL's cache still has it
      .mockResolvedValueOnce({ accessToken: "tok-b", expiresOn: later() });  // forced
    expect(await entraToken({ rejected: "tok-a" })).toBe("tok-b");
    expect(pca.acquireTokenSilent.mock.calls.at(-1)?.[0]).toMatchObject({ forceRefresh: true });
  });

  it("parallel requests and other tabs renew once (single flight, under the browser's token lock)", async () => {
    const { entraToken } = await import("./msal");
    const held: string[] = [];
    const locks = { request: vi.fn(async (name: string, run: () => Promise<unknown>) => { held.push(name); return run(); }) };
    Object.defineProperty(navigator, "locks", { value: locks, configurable: true });
    try {
      let answer: (v: unknown) => void = () => undefined;
      pca.acquireTokenSilent.mockImplementationOnce(() => new Promise((r) => (answer = r)));
      const all = Promise.all([entraToken(), entraToken(), entraToken()]);
      await vi.waitFor(() => expect(pca.acquireTokenSilent).toHaveBeenCalled());
      answer({ accessToken: "tok-1", expiresOn: later() });
      expect(await all).toEqual(["tok-1", "tok-1", "tok-1"]);
      expect(pca.acquireTokenSilent).toHaveBeenCalledTimes(1);
      expect(held).toEqual(["plx.entra.token"]);
    } finally {
      Object.defineProperty(navigator, "locks", { value: undefined, configurable: true });
    }
  });

  it("signs in again without a click when Microsoft can (prompt=none, the known account), once per 10 minutes", async () => {
    const { entraSilentSignIn } = await import("./msal");
    expect(await entraSilentSignIn("/ask?c=abc")).toBe(true);
    expect(pca.loginRedirect.mock.calls[0][0]).toMatchObject({ prompt: "none", loginHint: "ana@plx.test", state: "/ask?c=abc" });
    const { clearEntraActiveAccount } = await import("./msal");
    clearEntraActiveAccount();   // (only to reset the redirecting flag of this test tab)
    pca.getActiveAccount.mockReturnValue(ana);
    expect(await entraSilentSignIn("/ask?c=abc")).toBe(false);   // came back refused: the sign-in page, no loop
    expect(pca.loginRedirect).toHaveBeenCalledTimes(1);
  });

  it("never tries a silent sign-in after a sign-out (no account kept)", async () => {
    const { entraSilentSignIn } = await import("./msal");
    pca.getActiveAccount.mockReturnValue(null);
    pca.getAllAccounts.mockReturnValue([]);
    expect(await entraSilentSignIn("/home")).toBe(false);
    expect(pca.loginRedirect).not.toHaveBeenCalled();
  });
});
