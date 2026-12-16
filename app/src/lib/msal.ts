"use client";

// Microsoft sign-in (Entra ID) in the browser: SPA authorization code + PKCE
// via MSAL. operator_api is a resource server; it only ever sees the access
// token in Authorization: Bearer. Configuration comes from the public
// GET /api/auth/config (identifiers only, no secrets).
//
// Live-unverified: exercised only through types and the sign-in page wiring;
// the first real Entra sign-in needs the app registration's redirect URI.

import {
  CacheLookupPolicy,
  createStandardPublicClientApplication,
  InteractionRequiredAuthError,
  type AccountInfo,
  type IPublicClientApplication,
} from "@azure/msal-browser";
import { checkEntraConfig } from "./entra-config";
import { ApiError } from "./errors";
import type { EntraConfig } from "./types";

let pca: IPublicClientApplication | null = null;
let pcaInit: Promise<IPublicClientApplication> | null = null;
let scopes: string[] = [];
let cachedToken: { token: string; expiresAt: number } | null = null;
let tokenInFlight: Promise<TokenOutcome> | null = null;
let redirecting = false;

/** The bound on ONE silent renewal (a hung socket, nothing else): MSAL renews with the refresh
 *  token (a fetch to login.microsoftonline.com, CacheLookupPolicy.AccessTokenAndRefreshToken) and
 *  never opens a hidden iframe, which X-Frame-Options: DENY and frame-ancestors 'none' block.
 *  12-15: this was 3 s and ANY failure signed the person out; a laptop waking from sleep, a
 *  slow Wi-Fi join or a Microsoft hiccup ended the session. A renewal that times out or fails on
 *  the network is now retried (RENEW_RETRY_MS) and then reported as "retry", never as signed out. */
const SILENT_TOKEN_TIMEOUT_MS = 10_000;
/** Start-up of the library and the sign-in redirect's own code exchange (a network call too). */
const MSAL_START_TIMEOUT_MS = 15_000;
/** Waits between renewal attempts after a transient failure (then the caller hears "retry" and
 *  the next request tries again: nothing is given up for good). */
const RENEW_RETRY_MS = [700, 2500];
const TOKEN_SKEW_MS = 60_000;
/** A sign-in Microsoft can finish without the person (prompt=none) is tried at most this often
 *  per tab, so a refused one lands on the sign-in page instead of looping. */
const SILENT_SIGN_IN_EVERY_MS = 10 * 60_000;
const SILENT_KEY = "plx.entra.silent_sign_in_at";
const TOKEN_LOCK = "plx.entra.token";

/** What a token request came to: a token; `sign_in` when only the person can go on (Microsoft
 *  says interaction is required, the refresh token is expired or gone, no account); `retry` when
 *  Microsoft could not be reached or answered with a transient failure (timeout, network, 5xx,
 *  throttled): the person stays signed in and the next request tries again. */
export type TokenOutcome =
  | { token: string }
  | { need: "sign_in"; code: string }
  | { need: "retry"; code: string };

// The codes that mean only the person can go on. invalid_grant: the refresh token is expired
// (a single-page app's refresh token lives 24 h, AADSTS700084), revoked or for a disabled account.
const SIGN_IN_CODES = new Set([
  "invalid_grant", "interaction_required", "login_required", "consent_required", "bad_token",
  "ui_not_allowed", "interrupted_user", "no_tokens_found", "refresh_token_expired",
  "no_account_error", "no_account_found", "no_account_in_silent_request", "user_null",
  "invalid_client", "unauthorized_client", "invalid_scope", "invalid_resource",
]);
// The codes that mean Microsoft or the network failed for now.
const RETRY_CODES = new Set([
  "silent_token_timeout", "timed_out", "monitor_window_timeout", "no_network_connectivity",
  "post_request_failed", "get_request_failed", "network_error", "endpoints_resolution_error",
  "openid_config_error", "server_error", "temporarily_unavailable", "interaction_in_progress",
  "msal_init_timeout", "msal_redirect_timeout",
]);

/** Who decides: Microsoft's own error code (a fixed rule for sign-in plumbing). An unknown code
 *  fails closed to `sign_in` (the person signs in again; nothing is read without a token). */
export function tokenFailure(e: unknown): { need: "sign_in" | "retry"; code: string } {
  if (e instanceof InteractionRequiredAuthError) return { need: "sign_in", code: e.errorCode || "interaction_required" };
  const err = e as { errorCode?: unknown; message?: unknown; name?: unknown } | null;
  const code = typeof err?.errorCode === "string" && err.errorCode
    ? err.errorCode
    : typeof err?.message === "string" && RETRY_CODES.has(err.message)
      ? err.message
      : err?.name === "TypeError"   // fetch itself failed: the network
        ? "network_error"
        : "unknown";
  if (SIGN_IN_CODES.has(code)) return { need: "sign_in", code };
  if (RETRY_CODES.has(code)) return { need: "retry", code };
  return { need: "sign_in", code };
}

const HINT_KEY = "plx.entra.login_hint";

/** The work account this browser last signed in with (its sign-in name, not a secret): kept
 *  across tabs and sign-outs so the next sign-in goes straight to it. */
export function knownLoginHint(): string | null {
  try {
    const v = typeof window === "undefined" ? null : window.localStorage.getItem(HINT_KEY);
    return v && v.includes("@") ? v : null;
  } catch {
    return null;
  }
}

function rememberLoginHint(account: AccountInfo | null): void {
  try {
    if (account?.username && typeof window !== "undefined") window.localStorage.setItem(HINT_KEY, account.username);
  } catch {
    // storage restricted: the next sign-in shows the picker
  }
}

/** The redirect request for a sign-in: with a known account (and no request to switch) it
 *  names that account, so Microsoft signs in silently when its session is live; with none, or
 *  when the person chose to switch, it shows the account picker. */
export function signInRequest(
  scopes: string[],
  next: string,
  hint: string | null,
  switchAccount: boolean,
): { scopes: string[]; state: string; prompt?: string; loginHint?: string } {
  if (hint && !switchAccount) return { scopes, state: next, loginHint: hint };
  return { scopes, state: next, prompt: "select_account" };
}

export interface EntraStart {
  account: AccountInfo | null;
  /** Where to go after a sign-in redirect completed (a same-origin path), if any. */
  next: string | null;
  /** Set when Microsoft could not be reached (the code): not signed out, try again. */
  unreachable?: string;
}

function withTimeout<T>(p: Promise<T>, ms: number, label: string): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  return Promise.race([
    p,
    new Promise<never>((_, reject) => {
      timer = setTimeout(() => reject(new Error(label)), ms);
    }),
  ]).finally(() => {
    if (timer !== undefined) clearTimeout(timer);
  });
}

function removeStaleMsalIframes(): void {
  if (typeof document === "undefined") return;
  try {
    const frames = document.querySelectorAll('iframe[id^="msal"], iframe[src*="login.microsoftonline.com"]');
    for (const f of frames) f.remove();
  } catch {
    // ignore DOM cleanup failures
  }
}

/** Both browser stores MSAL writes: the account and tokens (``cacheLocation``) and the
 *  in-flight redirect state (always the tab's own session store). */
function msalStores(): Storage[] {
  if (typeof window === "undefined") return [];
  const out: Storage[] = [];
  try { out.push(window.localStorage); } catch { /* storage restricted */ }
  try { out.push(window.sessionStorage); } catch { /* storage restricted */ }
  return out;
}

function clearMsalInteractionStatus(): void {
  for (const store of msalStores()) {
    try {
      for (let i = store.length - 1; i >= 0; i--) {
        const k = store.key(i);
        if (k && k.includes("interaction.status")) store.removeItem(k);
      }
    } catch {
      // ignore storage errors
    }
  }
}

function purgeMsalSessionStorage(): void {
  for (const store of msalStores()) {
    try {
      for (let i = store.length - 1; i >= 0; i--) {
        const k = store.key(i);
        if (k && (k.startsWith("msal.") || k.includes("login.windows.net") || k.includes("login.microsoftonline.com"))) {
          store.removeItem(k);
        }
      }
    } catch {
      // private window / storage restricted
    }
  }
}

export async function startEntra(raw: EntraConfig): Promise<EntraStart> {
  const cfg = checkEntraConfig(raw); // fails closed: a /common authority never reaches MSAL
  scopes = cfg.scopes;
  if (!pca) {
    // one start-up per page: a retry after a slow start waits on the same one
    pcaInit ??= createStandardPublicClientApplication({
      auth: {
        clientId: cfg.client_id,
        authority: cfg.authority,
        redirectUri: cfg.redirect_uri ?? `${window.location.origin}/signin`,
        postLogoutRedirectUri: `${window.location.origin}/signin`,
      },
      // the signed-in account and its tokens are kept for the browser profile, so a new
      // tab or window is signed in already (owner 12-09). Trade-off: the refresh token now
      // outlives the tab and stays on the device until sign-out or its expiry; script
      // running on this origin could read it either way (sessionStorage too). Signing out
      // clears both stores.
      cache: { cacheLocation: "localStorage" },
      system: {
        iframeBridgeTimeout: SILENT_TOKEN_TIMEOUT_MS,
        redirectNavigationTimeout: SILENT_TOKEN_TIMEOUT_MS,
      },
    });
    try {
      pca = await withTimeout(pcaInit, MSAL_START_TIMEOUT_MS, "msal_init_timeout");
    } catch (e) {
      const failed = tokenFailure(e);
      if (failed.need === "retry") return { account: null, next: null, unreachable: failed.code };
      pcaInit = null;
      clearEntraActiveAccount();
      return { account: null, next: null };
    }
  }
  let result = null;
  try {
    result = await withTimeout(pca.handleRedirectPromise(), MSAL_START_TIMEOUT_MS, "msal_redirect_timeout");
  } catch (e) {
    const failed = tokenFailure(e);
    if (failed.need === "retry") {
      // the redirect's code exchange could not reach Microsoft: an account already kept in
      // this browser is still good (its refresh token is untouched)
      const kept = pca.getActiveAccount() ?? pca.getAllAccounts()[0] ?? null;
      if (kept) pca.setActiveAccount(kept);
      return { account: kept, next: null, unreachable: failed.code };
    }
    // Microsoft refused the sign-in (a silent one it could not finish, a cancelled one) or the
    // redirect state is corrupted: signed out, and the sign-in page shows its button.
    clearEntraActiveAccount();
    return { account: null, next: null };
  }
  if (result?.accessToken) {
    const exp = result.expiresOn ? result.expiresOn.getTime() : Date.now() + 5 * 60_000;
    cachedToken = { token: result.accessToken, expiresAt: exp };
  }
  const account = result?.account ?? pca.getActiveAccount() ?? pca.getAllAccounts()[0] ?? null;
  if (account) pca.setActiveAccount(account);
  rememberLoginHint(account);
  return { account, next: result?.state ?? null };
}

/** Drops the cached active account, in-memory token, and MSAL's stored entries so /signin
 *  shows the sign-in button immediately instead of resurrecting a dead account via getAllAccounts().
 *  Only for a session that is really over (sign-out, Microsoft requires the person, the server
 *  refused a fresh token): the stores are shared by every tab of the browser. */
export function clearEntraActiveAccount(): void {
  cachedToken = null;
  tokenInFlight = null;
  redirecting = false;
  try {
    pca?.setActiveAccount(null);
  } catch {
    // ignore if MSAL is not initialized
  }
  removeStaleMsalIframes();
  purgeMsalSessionStorage();
}

/** True when MSAL has already started an interactive redirect (caller should wait for navigation). */
export function isEntraRedirecting(): boolean {
  return redirecting;
}

const sleep = (ms: number) => new Promise<void>((r) => setTimeout(r, ms));

/** `run` holding the browser-wide token lock where the browser has one (Web Locks), so two tabs
 *  renewing at once renew once: the second finds the first one's token in MSAL's shared cache. */
function underTokenLock<T>(run: () => Promise<T>): Promise<T> {
  const locks = typeof navigator !== "undefined" ? (navigator as Navigator & { locks?: LockManager }).locks : undefined;
  if (!locks?.request) return run();
  return locks.request(TOKEN_LOCK, run) as Promise<T>;
}

async function renewOnce(client: IPublicClientApplication, account: AccountInfo, rejected: string | null): Promise<string> {
  const silent = (forceRefresh: boolean) =>
    withTimeout(
      client.acquireTokenSilent({ scopes, account, forceRefresh, cacheLookupPolicy: CacheLookupPolicy.AccessTokenAndRefreshToken }),
      SILENT_TOKEN_TIMEOUT_MS,
      "silent_token_timeout",
    );
  let r = await silent(false);   // another tab may have renewed already: its token is in the shared cache
  if (rejected && r.accessToken === rejected) r = await silent(true);   // the server refused this one: a new one
  const exp = r.expiresOn ? r.expiresOn.getTime() : Date.now() + 5 * 60_000;
  cachedToken = { token: r.accessToken, expiresAt: exp };
  return r.accessToken;
}

/** A current access token for operator_api, or why there is none (`TokenOutcome`).
 *  Single-flight in the tab and across tabs (Web Locks), memory-cached so parallel page reads
 *  never stampede acquireTokenSilent. ``rejected``: the token the server just refused (401):
 *  a different one is fetched instead of the cached one. A transient failure is retried with
 *  backoff and keeps the account; only `sign_in` (Microsoft needs the person) ends the session. */
export async function entraTokenOutcome(opts: { rejected?: string | null } = {}): Promise<TokenOutcome> {
  if (!pca) return { need: "sign_in", code: "not_started" };
  const account = pca.getActiveAccount();
  if (!account) return { need: "sign_in", code: "no_account_error" };
  const rejected = opts.rejected ?? null;
  if (cachedToken && cachedToken.token !== rejected && Date.now() + TOKEN_SKEW_MS < cachedToken.expiresAt) {
    return { token: cachedToken.token };
  }
  if (tokenInFlight) {
    const shared = await tokenInFlight;
    // a renewal already under way answers this caller too, unless it came back with the very
    // token this caller had refused
    if (!("token" in shared) || shared.token !== rejected) return shared;
  }
  const client = pca;
  tokenInFlight = (async (): Promise<TokenOutcome> => {
    let last: { need: "sign_in" | "retry"; code: string } = { need: "retry", code: "unknown" };
    for (let attempt = 0; attempt <= RENEW_RETRY_MS.length; attempt++) {
      if (attempt > 0) await sleep(RENEW_RETRY_MS[attempt - 1]);
      try {
        return { token: await underTokenLock(() => renewOnce(client, account, rejected)) };
      } catch (e) {
        last = tokenFailure(e);
        if (last.need === "sign_in") break;
      }
    }
    if (last.need === "retry") {
      // still signed in: a token that has not expired yet is still good to send
      if (cachedToken && cachedToken.token !== rejected && Date.now() < cachedToken.expiresAt) return { token: cachedToken.token };
      console.warn(`Microsoft sign-in could not renew the token (${last.code}); still signed in, the next request tries again`);
    }
    return last;
  })();
  try {
    return await tokenInFlight;
  } finally {
    tokenInFlight = null;
  }
}

/** The token provider requests use (`setTokenProvider`): a token; null when only the person can
 *  go on (the request then goes without one and the server's 401 ends the session); throws
 *  ApiError 503 `sign_in_unreachable` when Microsoft could not be reached (a plain, retryable
 *  notice: still signed in). */
export async function entraToken(opts: { rejected?: string | null } = {}): Promise<string | null> {
  const out = await entraTokenOutcome(opts);
  if ("token" in out) return out.token;
  if (out.need === "retry") throw new ApiError(503, "sign_in_unreachable");
  return null;
}

/** When Microsoft needs the person (the 24 h refresh token of a single-page app has run out),
 *  first try a sign-in Microsoft can finish on its own: a top-level redirect with the known
 *  account and prompt=none. Microsoft's own session then signs the person in again without a
 *  click and comes back to ``next``; if it cannot, it comes back with login_required and the
 *  sign-in page shows its button. True: the page is navigating. At most once per
 *  SILENT_SIGN_IN_EVERY_MS per tab, and never after a sign-out (no account kept). */
export async function entraSilentSignIn(next: string): Promise<boolean> {
  if (!pca || redirecting) return redirecting;
  const known = pca.getActiveAccount() ?? pca.getAllAccounts()[0] ?? null;
  const hint = known?.username || null;
  if (!hint || !hint.includes("@")) return false;
  try {
    const last = Number(window.sessionStorage.getItem(SILENT_KEY) || 0);
    if (Date.now() - last < SILENT_SIGN_IN_EVERY_MS) return false;
    window.sessionStorage.setItem(SILENT_KEY, String(Date.now()));
  } catch {
    return false;   // nowhere to note the attempt: never risk a redirect loop
  }
  cachedToken = null;
  redirecting = true;
  clearMsalInteractionStatus();
  try {
    await pca.loginRedirect({ scopes, state: next, loginHint: hint, prompt: "none" });
    return true;
  } catch {
    redirecting = false;
    return false;
  }
}

/** ``switchAccount``: show the account picker even when an account is known. */
export async function entraSignIn(next: string, switchAccount = false): Promise<void> {
  if (!pca) throw Object.assign(new Error("entra not configured"), { code: "microsoft_sign_in_failed" });
  cachedToken = null;
  redirecting = true;
  clearMsalInteractionStatus();
  removeStaleMsalIframes();
  try {
    const known = pca.getActiveAccount() ?? pca.getAllAccounts()[0] ?? null;
    const hint = known?.username || knownLoginHint();
    await pca.loginRedirect(signInRequest(scopes, next, hint, switchAccount));
  } catch (e) {
    redirecting = false;
    throw e;
  }
}

export async function entraSignOut(): Promise<void> {
  cachedToken = null;
  tokenInFlight = null;
  redirecting = false;
  if (!pca) return;
  const account = pca.getActiveAccount() ?? undefined;
  await pca.logoutRedirect({ account });
}
