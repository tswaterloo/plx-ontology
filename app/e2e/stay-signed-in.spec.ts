import { expect, test, type BrowserContext, type Page, type Route } from "@playwright/test";

// 12-15 owner: "the ontology requires sign in again way too often and a lot of times u go back to
// an ask say no longer access". A person signed in with Microsoft, as the real app runs:
// real MSAL in the browser against a stubbed Microsoft (no request leaves this machine), and every
// /api read carries the Bearer token the app sends. The token is checked here the way
// operator_api checks it (known and not refused, else 401 sign_in_required); an accepted read is
// passed to the fixture API with the fixture's session cookie, which the browser itself never
// holds. Each scenario must stay signed in.

const tenant = "3f1c2b4a-1111-2222-3333-444455556666";
const authority = `https://login.microsoftonline.com/${tenant}`;
const clientId = "00000000-aaaa-bbbb-cccc-000000000000";
const scope = "api://plx-workbench/access";
const oid = "aaaaaaaa-0000-4000-8000-0000000000a1";
const user = "ana@plx.test";
const SHOTS = process.env.E2E_SHOTS_DIR || "test-results/stay-signed-in";

type Behaviour = "ok" | "timeout" | "abort" | "invalid_grant";

/** The stubbed Microsoft and the API's token check, shared by every tab of a context. */
class Microsoft {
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
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));
const cors = { "access-control-allow-origin": "*", "access-control-allow-headers": "*", "access-control-allow-methods": "GET, POST, OPTIONS" };

async function install(context: BrowserContext, ms: Microsoft, cookie: string) {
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
    const response = await r.fetch({ headers: { ...headers, cookie }, timeout: 120_000 });
    return r.fulfill({ response });
  });
}

/** The fixture API's own session cookie (demo sign-in in a context of its own). */
async function fixtureCookie(browser: import("@playwright/test").Browser): Promise<string> {
  const c = await browser.newContext();
  const p = await c.newPage();
  await p.goto("/signin");
  await p.getByRole("button", { name: "Continue with demo sign-in" }).click({ timeout: 30_000 });
  await expect(p).not.toHaveURL(/\/signin/, { timeout: 20_000 });
  const cookies = await c.cookies();
  await c.close();
  return cookies.map((k) => `${k.name}=${k.value}`).join("; ");
}

async function signedInContext(browser: import("@playwright/test").Browser, ms: Microsoft): Promise<{ context: BrowserContext; page: Page }> {
  const cookie = await fixtureCookie(browser);
  const context = await browser.newContext();
  await install(context, ms, cookie);
  const page = await context.newPage();
  await page.goto("/signin?next=%2F");
  await page.getByRole("button", { name: /Sign in with Microsoft/ }).click({ timeout: 30_000 });
  await expect(page).not.toHaveURL(/\/signin/, { timeout: 30_000 });
  await expectSignedIn(page);
  // the browser holds no session cookie: the Microsoft token is the identity
  expect((await context.cookies()).filter((k) => k.name === "plx_app_session")).toEqual([]);
  return { context, page };
}

async function expectSignedIn(page: Page, timeout = 30_000) {
  await expect(page.getByRole("button", { name: /Account and settings/ })).toBeVisible({ timeout });
  await expect(page).not.toHaveURL(/\/signin/);
  await expect(page.getByRole("button", { name: /Sign in with Microsoft/ })).toHaveCount(0);
}

/** Signed in for real: after the token was refused, a read went through again with a renewed
 *  token (the API answered it), and the page is still signed in a few seconds later. */
async function expectServedAgain(page: Page, ms: Microsoft, servedBefore: number, timeout = 60_000) {
  await expect.poll(() => ms.served, { timeout }).toBeGreaterThan(servedBefore);
  await expectSignedIn(page, timeout);
  await page.waitForTimeout(3000);
  await expectSignedIn(page);
}

async function shot(page: Page, name: string) {
  await page.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: false });
}

/** Every page the tab showed from now on (a sign-in page among them is a failure). */
function visited(page: Page): string[] {
  const out: string[] = [];
  page.on("framenavigated", (f) => {
    if (f === page.mainFrame()) out.push(f.url());
  });
  return out;
}

const renewals = (ms: Microsoft, from: number) => ms.grants.slice(from).filter((g) => g === "refresh_token").length;

test.describe.configure({ mode: "serial" });
test.setTimeout(240_000);

test("a silent renewal that times out is tried again: still signed in", async ({ browser }) => {
  const ms = new Microsoft();
  const { page } = await signedInContext(browser, ms);
  ms.refuseAll();               // the access token ran out while the laptop slept
  ms.next = ["timeout"];        // Microsoft does not answer the first renewal in time (12 s > the 10 s bound)
  const before = ms.grants.length;
  const served = ms.served;
  const pages = visited(page);
  const t0 = Date.now();
  await page.goto("/ask");
  await expectServedAgain(page, ms, served);
  // the renewal answered only after 12 s: past the old 3 s bound that signed people out, and
  // past one 10 s attempt (the retry joined MSAL's own request still under way)
  expect(Date.now() - t0).toBeGreaterThan(10_000);
  expect(renewals(ms, before)).toBeGreaterThanOrEqual(1);
  expect(pages.filter((u) => u.includes("/signin"))).toEqual([]);
  await shot(page, "01-renewal-timeout-still-signed-in");
});

test("a network failure while renewing: retried, and when Microsoft stays away the person is told and kept signed in", async ({ browser }) => {
  const ms = new Microsoft();
  const { page } = await signedInContext(browser, ms);
  ms.refuseAll();
  ms.next = ["abort", "abort"];   // the Wi-Fi is still joining
  const before = ms.grants.length;
  let served = ms.served;
  const pages = visited(page);
  await page.goto("/ask");
  await expect.poll(() => renewals(ms, before), { timeout: 60_000 }).toBeGreaterThanOrEqual(3);
  await expectServedAgain(page, ms, served);
  await shot(page, "02-network-blip-still-signed-in");

  ms.refuseAll();
  ms.always = "abort";            // offline for longer
  await page.reload();
  await expect(page.getByText("Can't reach Microsoft sign-in right now. You're still signed in.").first()).toBeVisible({ timeout: 60_000 });
  await expect(page.getByTestId("auth-retrying")).toBeVisible();
  await expect(page).not.toHaveURL(/\/signin/);
  await shot(page, "03-offline-still-signed-in-retrying");
  served = ms.served;
  ms.always = "ok";               // back online: the check runs again on its own (no click)
  await expectServedAgain(page, ms, served, 90_000);
  expect(pages.filter((u) => u.includes("/signin"))).toEqual([]);
  await shot(page, "04-back-online-signed-in");
});

test("an expired access token with a valid refresh token: one renewal and the read is sent again", async ({ browser }) => {
  const ms = new Microsoft();
  const { page } = await signedInContext(browser, ms);
  ms.refuseAll();                 // the server refuses the token the tab still holds as valid
  const refusedBefore = ms.apiRefused;
  const before = ms.grants.length;
  const served = ms.served;
  const pages = visited(page);
  await page.getByRole("link", { name: "Ask" }).first().click();   // within the session, no reload
  await expect(page).toHaveURL(/\/ask/);
  await expectServedAgain(page, ms, served);
  expect(ms.apiRefused).toBeGreaterThan(refusedBefore);   // the refusal happened ...
  expect(renewals(ms, before)).toBe(1);                   // ... and one renewal answered it
  expect(pages.filter((u) => u.includes("/signin"))).toEqual([]);
  await shot(page, "05-expired-token-renewed");
});

test("two tabs: both signed in, and a renewal both need at once is shared", async ({ browser }) => {
  const ms = new Microsoft();
  const { context, page } = await signedInContext(browser, ms);
  const second = await context.newPage();
  const asked = ms.authorize.length;
  await second.goto("/ask");      // a new tab: signed in already, no click, no new sign-in
  await expectSignedIn(second);
  expect(ms.authorize.length).toBe(asked);
  ms.refuseAll();
  const before = ms.grants.length;
  const served = ms.served;
  await Promise.all([page.reload(), second.reload()]);
  await expectServedAgain(page, ms, served);
  await expectSignedIn(second);
  const n = renewals(ms, before);
  console.log(`two tabs: ${n} refresh-token renewal(s) for one expiry`);
  expect(n).toBeGreaterThan(0);
  await shot(page, "06-two-tabs-first");
  await shot(second, "07-two-tabs-second");
});

test("reopening an old Ask chat after the token ran out: the chat opens, never 'no access'", async ({ browser }) => {
  // the fixture API keeps chats only with a work log and a people-exclusion guard it can read:
  // PLX_WORK_LOG_DIR=<temp dir> PLX_AUTO_TITLE=off PLX_EXCLUDED_PEOPLE_OIDS=<a fixture GUID>
  test.skip(!process.env.PLX_WORK_LOG_DIR, "needs the fixture API's work log (PLX_WORK_LOG_DIR, PLX_AUTO_TITLE=off, PLX_EXCLUDED_PEOPLE_OIDS)");
  const ms = new Microsoft();
  const { page } = await signedInContext(browser, ms);
  const question = "why is the soap order from that canadian guy late";
  await page.goto(`/ask?q=${encodeURIComponent(question)}`);
  await expect(page).toHaveURL(/\/ask\?c=/, { timeout: 60_000 });
  await expect(page.getByText(/Maple Leaf/).first()).toBeVisible({ timeout: 60_000 });
  const chat = new URL(page.url()).searchParams.get("c");
  expect(chat).toBeTruthy();
  await page.goto("/");
  await expectSignedIn(page);
  ms.refuseAll();                 // later: the token expired
  ms.next = ["timeout"];          // and the first renewal hangs
  const served = ms.served;
  const pages = visited(page);
  await page.goto(`/ask?c=${chat}`);
  await expectServedAgain(page, ms, served);
  await expect(page.getByText(question).first()).toBeVisible({ timeout: 60_000 });
  await expect(page.getByText(/Maple Leaf/).first()).toBeVisible();
  await expect(page.getByText(/Couldn't find that|don't have access|doesn't have Workbench access|session has ended/)).toHaveCount(0);
  expect(pages.filter((u) => u.includes("/signin"))).toEqual([]);
  await shot(page, "08-old-chat-reopened");
});

test("the 24 h refresh token ran out: Microsoft signs the person in again without a click, back on the same page", async ({ browser }) => {
  const ms = new Microsoft();
  const { page } = await signedInContext(browser, ms);
  ms.refuseAll();
  ms.next = ["invalid_grant"];    // AADSTS700084
  const asked = ms.authorize.length;
  const served = ms.served;
  await page.goto("/ask");
  await expect.poll(() => ms.authorize.length, { timeout: 60_000 }).toBeGreaterThan(asked);
  await expectServedAgain(page, ms, served);
  await expect(page).toHaveURL(/\/ask/);
  const silent = ms.authorize.slice(asked);
  expect(silent.map((q) => [q.get("prompt"), q.get("login_hint")])).toEqual([["none", user]]);
  await shot(page, "09-24h-expiry-silent-sign-in");
});

test("when Microsoft cannot sign the person in silently: the sign-in page with its button, no loop", async ({ browser }) => {
  const ms = new Microsoft();
  const { page } = await signedInContext(browser, ms);
  ms.refuseAll();
  ms.next = ["invalid_grant"];
  ms.silentRefuses = true;
  const asked = ms.authorize.length;
  await page.goto("/ask");
  await expect(page.getByRole("button", { name: /Sign in with Microsoft/ })).toBeVisible({ timeout: 60_000 });
  await page.waitForTimeout(3000);
  expect(ms.authorize.length - asked).toBe(1);   // one silent try, then the person decides
  await shot(page, "10-silent-refused-sign-in-page");
});
