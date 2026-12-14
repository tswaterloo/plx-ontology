import { beforeEach, describe, expect, it, vi } from "vitest";

const pca = vi.hoisted(() => ({
  loginRedirect: vi.fn(async (_r: Record<string, unknown>) => undefined),
  handleRedirectPromise: vi.fn(async () => null),
  getActiveAccount: vi.fn(() => null as unknown),
  getAllAccounts: vi.fn(() => [] as unknown[]),
  setActiveAccount: vi.fn(),
  clearCache: vi.fn(),
}));
vi.mock("@azure/msal-browser", () => ({
  CacheLookupPolicy: { AccessTokenAndRefreshToken: 1 },
  createStandardPublicClientApplication: vi.fn(async () => pca),
}));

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
