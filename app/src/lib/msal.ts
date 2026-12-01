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
  type AccountInfo,
  type IPublicClientApplication,
} from "@azure/msal-browser";
import { checkEntraConfig } from "./entra-config";
import type { EntraConfig } from "./types";

let pca: IPublicClientApplication | null = null;
let scopes: string[] = [];
let cachedToken: { token: string; expiresAt: number } | null = null;
let tokenInFlight: Promise<string | null> | null = null;
let redirecting = false;

/** Upper bound on a silent token acquisition: avoids a hang if token renewal stalls.
 *  We use CacheLookupPolicy.AccessTokenAndRefreshToken so MSAL renews via refresh token
 *  (fetch to login.microsoftonline.com) and NEVER opens a hidden iframe that X-Frame-Options: DENY
 *  and frame-ancestors 'none' would block. */
const SILENT_TOKEN_TIMEOUT_MS = 3000;
const TOKEN_SKEW_MS = 60_000;

export interface EntraStart {
  account: AccountInfo | null;
  /** Where to go after a sign-in redirect completed (a same-origin path), if any. */
  next: string | null;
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

function clearMsalInteractionStatus(): void {
  if (typeof window === "undefined") return;
  try {
    for (let i = window.sessionStorage.length - 1; i >= 0; i--) {
      const k = window.sessionStorage.key(i);
      if (k && k.includes("interaction.status")) {
        window.sessionStorage.removeItem(k);
      }
    }
  } catch {
    // ignore storage errors
  }
}

function purgeMsalSessionStorage(): void {
  if (typeof window === "undefined") return;
  try {
    for (let i = window.sessionStorage.length - 1; i >= 0; i--) {
      const k = window.sessionStorage.key(i);
      if (k && (k.startsWith("msal.") || k.includes("login.windows.net") || k.includes("login.microsoftonline.com"))) {
        window.sessionStorage.removeItem(k);
      }
    }
  } catch {
    // private window / storage restricted
  }
}

export async function startEntra(raw: EntraConfig): Promise<EntraStart> {
  const cfg = checkEntraConfig(raw); // fails closed: a /common authority never reaches MSAL
  scopes = cfg.scopes;
  if (!pca) {
    try {
      pca = await withTimeout(
        createStandardPublicClientApplication({
          auth: {
            clientId: cfg.client_id,
            authority: cfg.authority,
            redirectUri: cfg.redirect_uri ?? `${window.location.origin}/signin`,
            postLogoutRedirectUri: `${window.location.origin}/signin`,
          },
          cache: { cacheLocation: "sessionStorage" },
          system: {
            iframeBridgeTimeout: SILENT_TOKEN_TIMEOUT_MS,
            redirectNavigationTimeout: SILENT_TOKEN_TIMEOUT_MS,
          },
        }),
        SILENT_TOKEN_TIMEOUT_MS,
        "msal_init_timeout",
      );
    } catch {
      clearEntraActiveAccount();
      return { account: null, next: null };
    }
  }
  let result = null;
  try {
    result = await withTimeout(pca.handleRedirectPromise(), SILENT_TOKEN_TIMEOUT_MS, "msal_redirect_timeout");
  } catch {
    // Corrupted or interrupted redirect state in sessionStorage: fail closed to signed-out
    // instead of hanging or crashing the sign-in flow.
    clearEntraActiveAccount();
    return { account: null, next: null };
  }
  if (result?.accessToken) {
    const exp = result.expiresOn ? result.expiresOn.getTime() : Date.now() + 5 * 60_000;
    cachedToken = { token: result.accessToken, expiresAt: exp };
  }
  const account = result?.account ?? pca.getActiveAccount() ?? pca.getAllAccounts()[0] ?? null;
  if (account) pca.setActiveAccount(account);
  return { account, next: result?.state ?? null };
}

/** Drops the cached active account, in-memory token, and stale sessionStorage entries so /signin
 *  shows the sign-in button immediately instead of resurrecting a dead account via getAllAccounts(). */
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

/** A current access token for operator_api, or null (caller treats as signed out).
 *  Single-flight + memory-cached so parallel page reads never stampede acquireTokenSilent,
 *  uses AccessTokenAndRefreshToken (direct fetch, never blocked hidden iframes), and fails
 *  closed cleanly to signed-out instead of auto-triggering a deadlock-prone silent redirect. */
export async function entraToken(): Promise<string | null> {
  if (!pca) return null;
  const account = pca.getActiveAccount();
  if (!account) return null;
  if (cachedToken && Date.now() + TOKEN_SKEW_MS < cachedToken.expiresAt) {
    return cachedToken.token;
  }
  if (tokenInFlight) return tokenInFlight;
  const client = pca;
  tokenInFlight = (async () => {
    try {
      const r = await withTimeout(
        client.acquireTokenSilent({
          scopes,
          account,
          cacheLookupPolicy: CacheLookupPolicy.AccessTokenAndRefreshToken,
        }),
        SILENT_TOKEN_TIMEOUT_MS,
        "silent_token_timeout",
      );
      const exp = r.expiresOn ? r.expiresOn.getTime() : Date.now() + 5 * 60_000;
      cachedToken = { token: r.accessToken, expiresAt: exp };
      return r.accessToken;
    } catch {
      // Refresh token expired/missing, InteractionRequired, or timeout:
      // fail closed to signed-out cleanly so RequireAuth sends the user to /signin
      // instead of hanging on a blocked iframe or stalled silent redirect.
      clearEntraActiveAccount();
      return null;
    } finally {
      tokenInFlight = null;
    }
  })();
  return tokenInFlight;
}

export async function entraSignIn(next: string): Promise<void> {
  if (!pca) throw Object.assign(new Error("entra not configured"), { code: "microsoft_sign_in_failed" });
  cachedToken = null;
  redirecting = true;
  clearMsalInteractionStatus();
  removeStaleMsalIframes();
  try {
    await pca.loginRedirect({ scopes, state: next, prompt: "select_account" });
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
