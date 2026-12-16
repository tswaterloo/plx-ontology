import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useEffect, useState } from "react";
import { describe, expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({
  getAuthConfig: vi.fn(),
  getMe: vi.fn(),
  getHome: vi.fn(),
  logout: vi.fn(),
  setTokenProvider: vi.fn(),
}));
vi.mock("@/lib/api", async (original) => ({ ...(await original<object>()), ...api }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: vi.fn(), push: vi.fn() }), usePathname: () => "/", useSearchParams: () => new URLSearchParams() }));

import { AuthProvider, useAuth } from "./auth";
import { ApiError } from "@/lib/errors";
import { loadHome } from "./shell";

/** Today's /api/home as the page shows it: read once through the shared cache. */
function HomeProbe() {
  const { state, refresh, signOut } = useAuth();
  const [home, setHome] = useState<string>("none");
  useEffect(() => {
    if (state.status !== "signed-in") return;
    let live = true;
    loadHome().then((h) => live && setHome((h as unknown as { who: string }).who), () => undefined);
    return () => {
      live = false;
    };
  }, [state.status]);
  return (
    <div>
      <span data-testid="home">{home}</span>
      <button onClick={refresh}>refresh</button>
      <button onClick={() => void signOut()}>sign out</button>
    </div>
  );
}

const me = (who: string) => ({ principal: `plx:staff:${who}`, display_name: who });

describe("a different person in the same tab (WEB-001)", () => {
  it("never sees what was read for the last one, even a read still in flight", async () => {
    api.getAuthConfig.mockResolvedValue({ mode: "dev", dev_login: true });
    api.logout.mockResolvedValue(undefined);
    let finishAna: (v: unknown) => void = () => undefined;
    api.getHome
      .mockImplementationOnce(() => Promise.resolve({ who: "ana" }))
      .mockImplementationOnce(() => new Promise((r) => (finishAna = r)))   // Ana's second read, slow
      .mockImplementation(() => Promise.resolve({ who: "ben" }));
    api.getMe.mockResolvedValueOnce(me("ana")).mockResolvedValueOnce(me("ana"));
    render(<AuthProvider><HomeProbe /></AuthProvider>);
    await waitFor(() => expect(screen.getByTestId("home").textContent).toBe("ana"));
    expect(api.getHome).toHaveBeenCalledTimes(1);
    // the same person again: the page load's read is kept
    fireEvent.click(screen.getByText("refresh"));
    await waitFor(() => expect(api.getMe).toHaveBeenCalledTimes(2));
    expect(api.getHome).toHaveBeenCalledTimes(1);
    // Ana signs out; a fresh read starts for her and is still in flight when Ben signs in
    fireEvent.click(screen.getByText("sign out"));
    await waitFor(() => expect(api.logout).toHaveBeenCalled());
    api.getMe.mockResolvedValueOnce(me("ana"));
    fireEvent.click(screen.getByText("refresh"));
    await waitFor(() => expect(api.getHome).toHaveBeenCalledTimes(2));
    api.getMe.mockResolvedValueOnce(me("ben"));
    fireEvent.click(screen.getByText("refresh"));
    await waitFor(() => expect(screen.getByTestId("home").textContent).toBe("ben"));
    await act(async () => finishAna({ who: "ana" }));
    expect(screen.getByTestId("home").textContent).toBe("ben");
    expect(api.getHome).toHaveBeenCalledTimes(3);
  });
});

describe("sign-out that the server did not complete (WEB-014)", () => {
  it("stays signed in and says so; a retry that works signs out", async () => {
    api.getAuthConfig.mockResolvedValue({ mode: "dev", dev_login: true });
    api.getHome.mockResolvedValue({ who: "ana" });
    api.getMe.mockResolvedValue(me("ana"));
    function Probe() {
      const { state, signOut, signOutError } = useAuth();
      return (
        <div>
          <span data-testid="status">{state.status}</span>
          <span data-testid="err">{signOutError ?? ""}</span>
          <button onClick={() => void signOut()}>out</button>
        </div>
      );
    }
    render(<AuthProvider><Probe /></AuthProvider>);
    await waitFor(() => expect(screen.getByTestId("status").textContent).toBe("signed-in"));
    api.logout.mockRejectedValueOnce(new TypeError("network"));
    fireEvent.click(screen.getByText("out"));
    await waitFor(() => expect(screen.getByTestId("err").textContent).toContain("still signed in"));
    expect(screen.getByTestId("status").textContent).toBe("signed-in");
    api.logout.mockResolvedValueOnce(undefined);
    fireEvent.click(screen.getByText("out"));
    await waitFor(() => expect(screen.getByTestId("status").textContent).toBe("signed-out"));
    expect(screen.getByTestId("err").textContent).toBe("");
  });
});

describe("Entra silent token failure never hangs signed-in loading", () => {
  it("transitions cleanly to signed-out and clears active account when Microsoft needs the person and cannot sign in silently", async () => {
    const clearEntraActiveAccount = vi.fn();
    vi.doMock("@/lib/msal", () => ({
      startEntra: vi.fn().mockResolvedValue({ account: { homeAccountId: "a" }, next: null }),
      entraToken: vi.fn().mockResolvedValue(null),
      entraTokenOutcome: vi.fn().mockResolvedValue({ need: "sign_in", code: "invalid_grant" }),
      entraSilentSignIn: vi.fn().mockResolvedValue(false),
      isEntraRedirecting: vi.fn().mockReturnValue(false),
      clearEntraActiveAccount,
      entraSignIn: vi.fn(),
      entraSignOut: vi.fn(),
    }));
    api.getAuthConfig.mockResolvedValue({
      mode: "entra",
      dev_login: false,
      entra: {
        tenant_id: "3f1c2b4a-1111-2222-3333-444455556666",
        client_id: "00000000-aaaa-bbbb-cccc-000000000000",
        authority: "https://login.microsoftonline.com/3f1c2b4a-1111-2222-3333-444455556666/v2.0",
        scopes: ["api://plx-workbench/access"],
        redirect_uri: null,
      },
    });
    api.getMe.mockClear();
    function StatusProbe() {
      const { state } = useAuth();
      return <span data-testid="entra-status">{state.status}</span>;
    }
    render(<AuthProvider><StatusProbe /></AuthProvider>);
    await waitFor(() => expect(screen.getByTestId("entra-status").textContent).toBe("signed-out"));
    expect(clearEntraActiveAccount).toHaveBeenCalledTimes(1);
    expect(api.getMe).not.toHaveBeenCalled();
    vi.doUnmock("@/lib/msal");
  });

  it("never deadlocks when Microsoft needs the person even if isEntraRedirecting reports true", async () => {
    const clearEntraActiveAccount = vi.fn();
    vi.doMock("@/lib/msal", () => ({
      startEntra: vi.fn().mockResolvedValue({ account: { homeAccountId: "a" }, next: null }),
      entraToken: vi.fn().mockResolvedValue(null),
      entraTokenOutcome: vi.fn().mockResolvedValue({ need: "sign_in", code: "login_required" }),
      entraSilentSignIn: vi.fn().mockResolvedValue(false),
      isEntraRedirecting: vi.fn().mockReturnValue(true),
      clearEntraActiveAccount,
      entraSignIn: vi.fn(),
      entraSignOut: vi.fn(),
    }));
    api.getAuthConfig.mockResolvedValue({
      mode: "entra",
      dev_login: false,
      entra: {
        tenant_id: "3f1c2b4a-1111-2222-3333-444455556666",
        client_id: "00000000-aaaa-bbbb-cccc-000000000000",
        authority: "https://login.microsoftonline.com/3f1c2b4a-1111-2222-3333-444455556666/v2.0",
        scopes: ["api://plx-workbench/access"],
        redirect_uri: null,
      },
    });
    api.getMe.mockClear();
    function StatusProbe() {
      const { state } = useAuth();
      return <span data-testid="entra-status-2">{state.status}</span>;
    }
    render(<AuthProvider><StatusProbe /></AuthProvider>);
    await waitFor(() => expect(screen.getByTestId("entra-status-2").textContent).toBe("signed-out"));
    expect(clearEntraActiveAccount).toHaveBeenCalledTimes(1);
    vi.doUnmock("@/lib/msal");
  });
});

describe("a slow server is not a failed session (pagespeed 12-01)", () => {
  it("keeps checking past the MSAL watchdog and signs in when /api/me answers", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      api.getAuthConfig.mockResolvedValue({ mode: "dev", dev_login: false });
      let answer: (v: unknown) => void = () => undefined;
      api.getMe.mockImplementationOnce(() => new Promise((r) => (answer = r)));
      function Probe() {
        const { state } = useAuth();
        return <span data-testid="st">{state.status}</span>;
      }
      render(<AuthProvider><Probe /></AuthProvider>);
      await act(async () => {
        vi.advanceTimersByTime(20_000);   // a stalled /api/me, well past the old 6.5 s
      });
      expect(screen.getByTestId("st").textContent).toBe("loading");
      await act(async () => answer(me("ana")));
      await waitFor(() => expect(screen.getByTestId("st").textContent).toBe("signed-in"));
    } finally {
      vi.useRealTimers();
    }
  });
});

// 12-15 owner: "requires sign in again way too often". What Microsoft or the access check could
// not answer for a moment keeps the person signed in; only Microsoft needing the person ends it.
describe("staying signed in (12-15)", () => {
  const entraConfig = {
    mode: "entra",
    dev_login: false,
    entra: {
      tenant_id: "3f1c2b4a-1111-2222-3333-444455556666",
      client_id: "00000000-aaaa-bbbb-cccc-000000000000",
      authority: "https://login.microsoftonline.com/3f1c2b4a-1111-2222-3333-444455556666/v2.0",
      scopes: ["api://plx-workbench/access"],
      redirect_uri: null,
    },
  };
  function Probe() {
    const { state } = useAuth();
    return (
      <span data-testid="st">
        {state.status}
        {state.status === "error" && state.retrying ? ":retrying" : ""}
      </span>
    );
  }
  function msalMock(over: Record<string, unknown>) {
    const m = {
      startEntra: vi.fn().mockResolvedValue({ account: { homeAccountId: "a", username: "ana@plx.test" }, next: null }),
      entraToken: vi.fn().mockResolvedValue("tok"),
      entraTokenOutcome: vi.fn().mockResolvedValue({ token: "tok" }),
      entraSilentSignIn: vi.fn().mockResolvedValue(false),
      isEntraRedirecting: vi.fn().mockReturnValue(false),
      clearEntraActiveAccount: vi.fn(),
      entraSignIn: vi.fn(),
      entraSignOut: vi.fn(),
      ...over,
    };
    vi.doMock("@/lib/msal", () => m);
    return m;
  }

  it("Microsoft unreachable at start-up: not signed out, the account kept, and the check runs again on its own", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const m = msalMock({
        entraTokenOutcome: vi.fn()
          .mockResolvedValueOnce({ need: "retry", code: "silent_token_timeout" })
          .mockResolvedValue({ token: "tok" }),
      });
      api.getAuthConfig.mockResolvedValue(entraConfig);
      api.getMe.mockReset().mockResolvedValue(me("ana"));
      render(<AuthProvider><Probe /></AuthProvider>);
      await waitFor(() => expect(screen.getByTestId("st").textContent).toBe("error:retrying"));
      expect(m.clearEntraActiveAccount).not.toHaveBeenCalled();
      await act(async () => {
        vi.advanceTimersByTime(2500);
      });
      await waitFor(() => expect(screen.getByTestId("st").textContent).toBe("signed-in"));
      expect(m.clearEntraActiveAccount).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
      vi.doUnmock("@/lib/msal");
    }
  });

  it("Microsoft needs the person: a silent sign-in first, never the sign-in page while it runs", async () => {
    const m = msalMock({
      entraTokenOutcome: vi.fn().mockResolvedValue({ need: "sign_in", code: "invalid_grant" }),
      entraSilentSignIn: vi.fn().mockResolvedValue(true),
    });
    api.getAuthConfig.mockResolvedValue(entraConfig);
    api.getMe.mockReset();
    render(<AuthProvider><Probe /></AuthProvider>);
    await waitFor(() => expect(m.entraSilentSignIn).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId("st").textContent).toBe("loading");
    expect(m.clearEntraActiveAccount).not.toHaveBeenCalled();
    vi.doUnmock("@/lib/msal");
  });

  it("the access check unavailable at sign-in (503) is try-again, not 'no access'", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const m = msalMock({});
      api.getAuthConfig.mockResolvedValue(entraConfig);
      api.getMe.mockReset()
        .mockRejectedValueOnce(new ApiError(503, "access_check_unavailable"))
        .mockResolvedValue(me("ana"));
      render(<AuthProvider><Probe /></AuthProvider>);
      await waitFor(() => expect(screen.getByTestId("st").textContent).toBe("error:retrying"));
      await act(async () => {
        vi.advanceTimersByTime(2500);
      });
      await waitFor(() => expect(screen.getByTestId("st").textContent).toBe("signed-in"));
      expect(m.clearEntraActiveAccount).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
      vi.doUnmock("@/lib/msal");
    }
  });
});
