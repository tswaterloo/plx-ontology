import { expect, type BrowserContext, type Page, type Route } from "@playwright/test";

// A person signed in with Microsoft, as the real app runs (from e2e/stay-signed-in.spec.ts):
// real MSAL in the browser against a stubbed Microsoft (no request leaves this machine), and every
// /api read carries the Bearer token the app sends. The token is checked here the way operator_api
// checks it (known and not refused, else 401 sign_in_required); an accepted read is passed to the
// fixture API with the fixture's session cookie (``jar``, renewed after the API restarts), which
// the browser itself never holds.

const tenant = "3f1c2b4a-1111-2222-3333-444455556666";
const authority = `https://login.microsoftonline.com/${tenant}`;
const clientId = "00000000-aaaa-bbbb-cccc-000000000000";
const scope = "api://plx-workbench/access";
const oid = "aaaaaaaa-0000-4000-8000-0000000000a1";
const user = "ana@plx.test";

type Behaviour = "ok" | "timeout" | "abort" | "invalid_grant";

/** The stubbed Microsoft and the API's token check, shared by every tab of a context. */
export class Microsoft {
  issued = new Set<string>();
  refused = new Set<string>();
  n = 0;
  expiresIn = 3600;
  /** what the token endpoint does next (one entry per call), then `always` */
  next: Behaviour[] = [];
  always: Behaviour = "ok";
  silentRefuses = false;
  grants: string[] = [];
  authorize: URLSearchParams[] = [];
  nonce: string | null = null;
  apiRefused = 0;
  /** reads the API answered for a valid token */
  served = 0;

  refuseAll() {
    for (const t of this.issued) this.refused.add(t);
  }
}

const b64 = (o: unknown) => Buffer.from(JSON.stringify(o)).toString("base64url");
export const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));
const cors = { "access-control-allow-origin": "*", "access-control-allow-headers": "*", "access-control-allow-methods": "GET, POST, OPTIONS" };

export async function install(context: BrowserContext, ms: Microsoft, jar: { cookie: string }) {
  await context.route("https://login.microsoftonline.com/**", async (r: Route) => {
    const req = r.request();
    const url = new URL(req.url());
    if (req.method() === "OPTIONS") return r.fulfill({ status: 204, headers: cors });
    if (url.pathname.includes("openid-configuration")) {
      return r.fulfill({
        headers: cors,
        json: {
          issuer: `${authority}/v2.0`,
          authorization_endpoint: `${authority}/oauth2/v2.0/authorize`,
          token_endpoint: `${authority}/oauth2/v2.0/token`,
          end_session_endpoint: `${authority}/oauth2/v2.0/logout`,
          jwks_uri: `${authority}/discovery/v2.0/keys`,
        },
      });
    }
    if (url.pathname.includes("discovery/instance")) {
      return r.fulfill({ headers: cors, json: { tenant_discovery_endpoint: `${authority}/v2.0/.well-known/openid-configuration`, metadata: [] } });
    }
    if (url.pathname.endsWith("/oauth2/v2.0/authorize")) {
      const q = url.searchParams;
      ms.authorize.push(q);
      ms.nonce = q.get("nonce");
      const back = new URL(q.get("redirect_uri")!);
      const answer = new URLSearchParams({ state: q.get("state") || "" });
      if (q.get("prompt") === "none" && ms.silentRefuses) {
        answer.set("error", "login_required");
        answer.set("error_description", "AADSTS50058: A silent sign-in request was sent but no user is signed in.");
      } else {
        answer.set("code", `code-${++ms.n}`);
        answer.set("client_info", b64({ uid: oid, utid: tenant }));
      }
      return r.fulfill({ status: 302, headers: { location: `${back.origin}${back.pathname}#${answer}` } });
    }
    if (url.pathname.endsWith("/oauth2/v2.0/token")) {
      const form = new URLSearchParams(req.postData() || "");
      const grant = form.get("grant_type") || "?";
      ms.grants.push(grant);
      const how = ms.next.shift() ?? ms.always;
      if (how === "abort") return r.abort("internetdisconnected");
      if (how === "timeout") await sleep(12_000);   // past the app's 10 s bound on one renewal
      if (how === "invalid_grant" && grant === "refresh_token") {
        return r.fulfill({
          status: 400,
          headers: cors,
          json: {
            error: "invalid_grant",
            error_description: "AADSTS700084: The refresh token was issued to a single page app (SPA), and therefore has a fixed, limited lifetime of 1.00:00:00.",
            error_codes: [700084],
          },
        });
      }
      const now = Math.floor(Date.now() / 1000);
      const access = `at-${++ms.n}`;
      ms.issued.add(access);
      const id = `${b64({ alg: "none", typ: "JWT" })}.${b64({
        aud: clientId, iss: `${authority}/v2.0`, tid: tenant, oid, sub: "sub-ana", ver: "2.0",
        preferred_username: user, name: "Ana", iat: now, nbf: now, exp: now + 3600,
        ...(grant === "authorization_code" && ms.nonce ? { nonce: ms.nonce } : {}),
      })}.sig`;
      return r.fulfill({
        headers: cors,
        json: {
          token_type: "Bearer", scope: `${scope} openid profile offline_access`,
          expires_in: ms.expiresIn, ext_expires_in: ms.expiresIn,
          access_token: access, refresh_token: `rt-${ms.n}`, id_token: id,
          client_info: b64({ uid: oid, utid: tenant }),
        },
      });
    }
    return r.fulfill({ status: 404, headers: cors, body: "" });
  });

  await context.route(/\/api\//, async (r: Route) => {
    const req = r.request();
    const url = new URL(req.url());
    if (!url.pathname.startsWith("/api/")) return r.continue();
    if (url.pathname === "/api/auth/config") {
      return r.fulfill({
        json: {
          mode: "entra", dev_login: false, sign_in_available: true, message: null,
          entra: { authority, tenant_id: tenant, client_id: clientId, scopes: [scope], redirect_uri: null },
        },
      });
    }
    const headers = { ...req.headers() };
    const bearer = (headers.authorization || "").replace(/^Bearer /, "");
    delete headers.authorization;
    if (!bearer || !ms.issued.has(bearer) || ms.refused.has(bearer)) {
      ms.apiRefused += 1;
      return r.fulfill({
        status: 401,
        headers: { "www-authenticate": 'Bearer realm="plx-workbench"', ...(bearer ? { "x-plx-session": "refused" } : {}) },
        json: { error: { code: "sign_in_required", message: "Please sign in with your PLX Microsoft account." } },
      });
    }
    // the push stream stays open for ever: not passed on (the page goes on without pushes)
    if (url.pathname === "/api/events") return r.abort("failed");
    ms.served += 1;
    // passed on from the test runner (not the browser) with the fixture API's session cookie
    const response = await r.fetch({ headers: { ...headers, cookie: jar.cookie }, timeout: 120_000 });
    return r.fulfill({ response });
  });
}

/** The fixture API's own session cookie (demo sign-in in a context of its own). */
export async function fixtureCookie(browser: import("@playwright/test").Browser): Promise<string> {
  const c = await browser.newContext();
  const p = await c.newPage();
  await p.goto("/signin");
  await p.getByRole("button", { name: "Continue with demo sign-in" }).click({ timeout: 30_000 });
  await expect(p).not.toHaveURL(/\/signin/, { timeout: 20_000 });
  const cookies = await c.cookies();
  await c.close();
  return cookies.map((k) => `${k.name}=${k.value}`).join("; ");
}

export async function signedInContext(browser: import("@playwright/test").Browser, ms: Microsoft, jar?: { cookie: string }): Promise<{ context: BrowserContext; page: Page; jar: { cookie: string } }> {
  const held = jar ?? { cookie: await fixtureCookie(browser) };
  const context = await browser.newContext();
  await install(context, ms, held);
  const page = await context.newPage();
  await page.goto("/signin?next=%2F");
  await page.getByRole("button", { name: /Sign in with Microsoft/ }).click({ timeout: 30_000 });
  await expect(page).not.toHaveURL(/\/signin/, { timeout: 30_000 });
  await expectSignedIn(page);
  // the browser holds no session cookie: the Microsoft token is the identity
  expect((await context.cookies()).filter((k) => k.name === "plx_app_session")).toEqual([]);
  return { context, page, jar: held };
}


export async function expectSignedIn(page: Page, timeout = 30_000) {
  await expect(page.getByRole("button", { name: /Account and settings/ })).toBeVisible({ timeout });
  await expect(page).not.toHaveURL(/\/signin/);
  await expect(page.getByRole("button", { name: /Sign in with Microsoft/ })).toHaveCount(0);
}
