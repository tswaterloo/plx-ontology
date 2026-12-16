"use client";

import { usePathname, useRouter } from "next/navigation";
import { createContext, Fragment, useCallback, useContext, useEffect, useLayoutEffect, useRef, useState } from "react";
import { beginAuthCheck, devLogin, getAuthConfig, getMe, logout, onUnauthorized, setBundlePrincipal, setTokenProvider, settleAuth } from "@/lib/api";
import { ApiError, plainError } from "@/lib/errors";
import { safeNext } from "@/lib/format";
import { clearPending } from "@/lib/pending";
import { startEvents } from "@/lib/events";
import { installApiLinks } from "@/lib/api-links";
import { ApiLinkNotice } from "@/components/api-link-notice";
import { clearSavedFor, setSavedUser } from "@/lib/saved";
import { startReadStore, storeMayDraw, wipeStoreNow } from "@/lib/read-store";
import { resetSessionCaches } from "@/lib/session-cache";
import { captureTicket, takeTicket, ticketComing } from "@/lib/ticket";
import type { AuthConfig, Me } from "@/lib/types";

/** The last guard on the Microsoft library hanging at sign-in (each of its calls has its own
 *  bound; renewal retries take up to ~35 s on a bad network). */
const MSAL_WATCHDOG_MS = 45_000;
/** Codes of a sign-in check that could not be made just now (still signed in). */
const RETRY_CODES = new Set(["sign_in_unreachable", "access_check_unavailable", "network", "busy", "connection_stalled"]);

/** Where the person is (path and query): a sign-in redirect comes back here. */
function currentPath(): string {
  if (typeof window === "undefined") return "/";
  // on the sign-in page itself: where it was going to send the person
  if (window.location.pathname === "/signin") return safeNext(new URLSearchParams(window.location.search).get("next") ?? "/");
  return window.location.pathname + window.location.search;
}

export type AuthState =
  | { status: "loading"; config: AuthConfig | null; exchanging?: boolean }
  | { status: "signed-in"; config: AuthConfig; me: Me }
  | { status: "signed-out"; config: AuthConfig; message?: string }
  | { status: "error"; config: AuthConfig | null; message: string; retrying?: boolean };

interface AuthCtx {
  state: AuthState;
  refresh: () => void;
  /** True once the session is ended; false when the server could not end it (still signed in; `signOutError` says so). */
  signOut: () => Promise<boolean>;
  /** Set when the last sign-out did not finish: you are still signed in. */
  signOutError: string | null;
  /** Set by the Entra start-up when a sign-in redirect returned with a destination. */
  redirectNext: string | null;
}

const Ctx = createContext<AuthCtx>({
  state: { status: "loading", config: null },
  refresh: () => undefined,
  signOut: async () => true,
  signOutError: null,
  redirectNext: null,
});

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [state, setState] = useState<AuthState>({ status: "loading", config: null });
  const [redirectNext, setRedirectNext] = useState<string | null>(null);
  const configRef = useRef<AuthConfig | null>(null);
  const principalRef = useRef<string | null>(null);
  const statusRef = useRef<AuthState["status"]>("loading");
  const refreshRunRef = useRef(0);
  const pathname = usePathname();
  // The sign-in check is open from this provider's first render, before any page's effects run
  // (a child's effects run before its parent's): a read a page starts at once is then known to
  // be sent before the sign-in mode, and in Microsoft mode is sent again with the token (12-15:
  // a chat reopened by its link was read without the token and said "Your session has ended").
  useState(() => {
    if (typeof window !== "undefined") beginAuthCheck();
    return null;
  });

  // Any page an access link opens: take the #ticket= out of the URL first.
  useLayoutEffect(() => captureTicket(), []);
  // the desktop app: answers kept on this machine fill the page's memory (a browser: nothing)
  useEffect(() => startReadStore(), []);
  // every same-origin /api link (downloads, originals) carries the Microsoft token in Entra mode
  useEffect(() => installApiLinks(), []);

  useEffect(() => {
    statusRef.current = state.status;
    const principal = state.status === "signed-in" ? state.me.principal : null;
    principalRef.current = principal;
    setSavedUser(principal);
  }, [state]);

  // A settled 401 that survived a token renewal (`sendWithIdentity`): the session is over. In
  // Microsoft mode, first a sign-in Microsoft can finish without the person (its own session is
  // usually still live when the app's 24 h refresh token runs out): the page comes back signed in.
  useEffect(() => {
    return onUnauthorized(() => {
      if (statusRef.current !== "signed-in") return;
      const cfg = configRef.current;
      if (!cfg) return;
      const end = () => {
        if (statusRef.current !== "signed-in") return;
        if (cfg.mode === "entra") {
          setTokenProvider(null);
          void import("@/lib/msal").then((m) => m.clearEntraActiveAccount()).catch(() => undefined);
        }
        resetSessionCaches();
        setBundlePrincipal(null);
        setState({ status: "signed-out", config: cfg });
      };
      if (cfg.mode !== "entra") return end();
      void import("@/lib/msal")
        .then((m) => m.entraSilentSignIn(currentPath()))
        .then((navigating) => { if (!navigating) end(); }, end);
    });
  }, []);

  // Microsoft or the server's access check could not be reached at sign-in: not signed out.
  // The check runs again on its own (sooner when the browser says it is back online).
  const retryRef = useRef(0);
  useEffect(() => {
    if (state.status !== "error" || !state.retrying) {
      if (state.status === "signed-in") retryRef.current = 0;
      return;
    }
    const wait = [2000, 5000, 10_000, 20_000, 30_000][Math.min(retryRef.current, 4)];
    retryRef.current += 1;
    const again = () => refreshRef.current();
    const t = setTimeout(again, wait);
    window.addEventListener("online", again);
    return () => {
      clearTimeout(t);
      window.removeEventListener("online", again);
    };
  }, [state]);

  // Open the long-lived SSE push stream only once signed in and inside the app (never on /signin
  // right before navigating away to the workspace).
  useEffect(() => {
    if (state.status === "signed-in" && pathname !== "/signin") {
      startEvents();
    }
  }, [state.status, pathname]);

  const refresh = useCallback(() => {
    const runId = ++refreshRunRef.current;
    const c = new AbortController();
    beginAuthCheck();
    // Safety watchdog for the Microsoft sign-in library only (a silent token can hang in its
    // iframe): never leave the app stuck in "loading" on MSAL. Our own reads (/api/auth/config,
    // /api/me) are not timed here: the page renders while they load, and a slow server is not a
    // failed or ended session (12-01: a 6.5 s watchdog over both turned 5-6 s server stalls into
    // "Could not check your session", and would have signed Microsoft users out).
    let watchdog: ReturnType<typeof setTimeout> | undefined;
    const armWatchdog = () => setTimeout(() => {
      if (c.signal.aborted) return;
      c.abort();
      if (refreshRunRef.current === runId) settleAuth();
      setBundlePrincipal(null);
      const cfg = configRef.current;
      // every Microsoft call below has its own bound (a hung socket); this is the last guard
      // against the library itself hanging. Not a sign-out: the account is kept, the check
      // runs again on its own.
      setState({ status: "error", config: cfg, message: plainError(new ApiError(503, "sign_in_unreachable")), retrying: cfg?.mode === "entra" });
    }, MSAL_WATCHDOG_MS);
    (async () => {
      let config = configRef.current;
      try {
        if (!config) {
          config = await getAuthConfig(c.signal);
          configRef.current = config;
        }
        if (config.mode === "entra") {
          if (!config.entra) {
            setBundlePrincipal(null);
            settleAuth();
            setState({ status: "error", config, message: plainError(new ApiError(503, "not_served")) });
            return;
          }
          watchdog = armWatchdog();
          const msal = await import("@/lib/msal");
          const start = await msal.startEntra(config.entra);
          if (c.signal.aborted) return;
          if (start.next) setRedirectNext(safeNext(start.next));
          if (!start.account) {
            setTokenProvider(null);
            setBundlePrincipal(null);
            settleAuth();
            if (start.unreachable) {
              setState({ status: "error", config, message: plainError(new ApiError(503, "sign_in_unreachable")), retrying: true });
            } else {
              setState({ status: "signed-out", config });
            }
            return;
          }
          // Pre-acquire the access token once before waking waiting page reads so 12 parallel
          // Home/Sidebar requests never stampede acquireTokenSilent or hang on an expired session.
          const got = await msal.entraTokenOutcome();
          if (c.signal.aborted) return;
          if (!("token" in got)) {
            setTokenProvider(null);
            setBundlePrincipal(null);
            if (got.need === "retry") {
              // Microsoft could not be reached: still signed in (the account and its refresh
              // token are kept); the check runs again on its own
              settleAuth();
              setState({ status: "error", config, message: plainError(new ApiError(503, "sign_in_unreachable")), retrying: true });
              return;
            }
            // Microsoft needs the person: first a sign-in it can finish on its own
            if (await msal.entraSilentSignIn(currentPath())) {
              clearTimeout(watchdog);
              return;   // navigating to Microsoft and back
            }
            msal.clearEntraActiveAccount();
            settleAuth();
            setState({ status: "signed-out", config });
            return;
          }
          setTokenProvider(msal.entraToken);
          clearTimeout(watchdog);
        } else {
          setTokenProvider(null);
          captureTicket();
          if (config.dev_login && ticketComing() && !c.signal.aborted) {
            const pendingTicket = takeTicket();
            if (pendingTicket) {
              setState({ status: "loading", config, exchanging: true });
              try {
                await devLogin(pendingTicket);
              } catch (e) {
                settleAuth();
                if (c.signal.aborted) return;
                setBundlePrincipal(null);
                setState({ status: "signed-out", config, message: plainError(e) });
                return;
              }
            }
          }
        }
        settleAuth();
        const me = await getMe(c.signal);
        // another person in this tab (an access link or dev sign-in over a session):
        // nothing read for the last one is kept
        if (principalRef.current !== null && principalRef.current !== me.principal) resetSessionCaches();
        // what this tab kept for anyone else (also across a reload) is dropped before Home reads
        setBundlePrincipal(me.principal);
        storeMayDraw();   // the desktop store's answers may be drawn now that /api/me has answered
        setState({ status: "signed-in", config, me });
      } catch (e) {
        settleAuth();
        if (c.signal.aborted) return;
        setBundlePrincipal(null);   // nobody is known: nothing kept for anyone is shown
        if (e instanceof ApiError && e.status === 401 && config) {
          if (config.mode === "entra") {
            // refused even after a renewal, or Microsoft needs the person (the 24 h refresh
            // token ran out): first a sign-in Microsoft can finish on its own
            const msal = await import("@/lib/msal");
            if (await msal.entraSilentSignIn(currentPath())) return;
            setTokenProvider(null);
            void import("@/lib/msal").then((m) => m.clearEntraActiveAccount()).catch(() => undefined);
          }
          if (principalRef.current !== null) resetSessionCaches();   // the session ended
          setBundlePrincipal(null);
          setState({ status: "signed-out", config });
        } else if (e instanceof ApiError && e.status === 403 && config) {
          // Signed in, but no Workbench access: say so plainly, offer sign-out.
          setState({ status: "signed-out", config, message: plainError(e) });
        } else {
          // a check that could not be made now (Microsoft, the access check or the network
          // failed for a moment) runs again on its own; anything else waits for "Try again"
          const transient = e instanceof TypeError || (e instanceof ApiError && RETRY_CODES.has(e.code));
          setState({ status: "error", config, message: plainError(e), retrying: transient });
        }
      } finally {
        clearTimeout(watchdog);
        if (refreshRunRef.current === runId) settleAuth();
      }
    })();
    return () => {
      clearTimeout(watchdog);
      c.abort();
    };
  }, []);

  const [signOutError, setSignOutError] = useState<string | null>(null);
  const signOut = useCallback(async (): Promise<boolean> => {
    const config = configRef.current;
    setSignOutError(null);
    wipeStoreNow();   // before the server is asked: still wiped when it cannot be reached
    try {
      await logout();
    } catch (e) {
      // the server did not end the session: the cookie may still be good, so this browser is
      // still signed in and says so rather than showing a signed-out page
      if (config?.mode !== "entra") {
        setSignOutError(`You are still signed in: the Workbench could not end your session (${plainError(e).replace(/\.$/, "")}). Try again before you leave this computer.`);
        return false;
      }
    }
    setTokenProvider(null);
    resetSessionCaches();
    setBundlePrincipal(null);
    clearSavedFor(principalRef.current);
    clearPending();
    if (config?.mode === "entra") {
      const msal = await import("@/lib/msal");
      await msal.entraSignOut();
      return true;
    }
    if (config) setState({ status: "signed-out", config });
    return true;
  }, []);

  const refreshRef = useRef(refresh);
  refreshRef.current = refresh;
  useEffect(() => refresh(), [refresh]);
  // Keyed by who is signed in: a different person remounts every page, so no component
  // keeps state or an in-flight read from the last one.
  // The first sign-in of a tab does NOT remount: the page already started its reads at first
  // render (they carry the cookie; the sign-in check runs beside them). Anything that changes
  // who is signed in after that (another person, a sign-out) bumps the key and remounts.
  const who = state.status === "signed-in" ? state.me.principal : "";
  const seen = useRef("");
  const gen = useRef(0);
  if (who !== seen.current) {
    if (seen.current) gen.current += 1;
    seen.current = who;
  }
  return (
    <Ctx.Provider value={{ state, refresh, signOut, signOutError, redirectNext }}>
      <Fragment key={gen.current}>{children}</Fragment>
      <ApiLinkNotice />
    </Ctx.Provider>
  );
}

export function useAuth() {
  return useContext(Ctx);
}

/** Sends a signed-out visitor to /signin, keeping where they were going. Fails closed. */
export function RequireAuth({ children, fallback }: { children: React.ReactNode; fallback: React.ReactNode }) {
  const { state, refresh } = useAuth();
  const router = useRouter();
  const path = usePathname();
  const [hydrated, setHydrated] = useState(false);
  useEffect(() => {
    setHydrated(true);
  }, []);
  useEffect(() => {
    if (state.status !== "signed-out") return;
    const next = typeof window !== "undefined" ? window.location.pathname + window.location.search : path;
    const target = `/signin?next=${encodeURIComponent(next)}`;
    router.replace(target);
    // Hard-navigation fallback if Next.js App Router aborts or stalls the client transition.
    const t = setTimeout(() => {
      if (typeof window !== "undefined" && window.location.pathname !== "/signin") {
        window.location.replace(target);
      }
    }, 400);
    return () => clearTimeout(t);
  }, [state.status, router, path]);
  if (state.status === "error") {
    return (
      <div className="mx-auto max-w-[460px] px-6 py-16">
        <div className="rounded-[16px] border border-[var(--w-line)] bg-[var(--w-canvas)] p-6 shadow-sm">
          <h2 className="text-[17px] font-semibold text-[var(--w-ink)]">Could not check your session</h2>
          <p className="mt-2 text-[14px] leading-5 text-[var(--w-ink-2)]">{state.message}</p>
          {state.retrying && <p className="mt-1 text-[13px] leading-5 text-[var(--w-ink-2)]" data-testid="auth-retrying">Trying again on its own.</p>}
          <div className="mt-4 flex items-center gap-2.5">
            <button type="button" onClick={refresh} className="btn btn-primary">Try again</button>
            <a href="/signin" className="btn">Go to sign in</a>
          </div>
        </div>
      </div>
    );
  }
  // Loading renders the page at once so its reads start with the sign-in check, not after it;
  // a refused check (signed-out) replaces it with the fallback and goes to sign-in.
  // Defer the window-only ticketComing() branch until after hydration so SSR and client match.
  if (state.status === "signed-in" || (state.status === "loading" && !state.exchanging && (!hydrated || !ticketComing()))) return <>{children}</>;
  return <>{fallback}</>;
}
