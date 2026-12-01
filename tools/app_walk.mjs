#!/usr/bin/env node
// Walk the live Workbench app as an operator agent (docs/ops-walk.md): sign in with the walk
// session the caller minted (sudo plx-mint-link --walk [TTL]), screenshot each page in light and
// dark mode, sign out. The ticket is read from the link file and never printed.
//
//   node tools/app_walk.mjs --out DIR [--link FILE] [--local] [--modes light,dark] [PAGE ...]
//
//   --out DIR      where the screenshots (<page>-<mode>.png) and walk.json go (made if missing)
//   --link FILE    the walk's link file (default ~/.config/plx/ops-walk-access-link)
//   --local        reach the app host on this machine (127.0.0.1), as the box's own tools do
//   --modes LIST   light, dark or both (default light,dark): the browser's colour preference
//   PAGE           app paths, e.g. / /late /ask (default /)
//
// walk.json lists, per page and mode, the screenshot, the page's final URL, its console errors
// and every /api response that failed (method, path, status): a refused send or write of the
// walk shows as 403 ops_walk_outside_refused there. Exit 0 when every page was shot, 1 when a
// page could not be, 2 for a sign-in or usage problem. Playwright comes from the app's
// node_modules (PLX_APP_DIR, else this checkout's app/, else /data/OntologyProject/app).
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

function usage(message) {
  process.stderr.write(`app_walk: ${message}\n`);
  process.exit(2);
}

const args = process.argv.slice(2);
const opts = { link: path.join(os.homedir(), ".config/plx/ops-walk-access-link"), modes: ["light", "dark"], local: false, out: "", pages: [] };
for (let i = 0; i < args.length; i++) {
  const a = args[i];
  if (a === "--out") opts.out = args[++i] ?? "";
  else if (a === "--link") opts.link = args[++i] ?? "";
  else if (a === "--local") opts.local = true;
  else if (a === "--modes") opts.modes = (args[++i] ?? "").split(",").filter(Boolean);
  else if (a.startsWith("--")) usage(`unknown option ${a}`);
  else opts.pages.push(a);
}
if (!opts.out) usage("--out DIR is required");
if (!opts.modes.length || opts.modes.some((m) => m !== "light" && m !== "dark")) usage("--modes takes light, dark or both");
if (!opts.pages.length) opts.pages = ["/"];
for (const p of opts.pages) if (!p.startsWith("/")) usage(`a page is an app path starting with /: ${p}`);

const here = path.dirname(fileURLToPath(import.meta.url));
const appDirs = [process.env.PLX_APP_DIR, path.join(here, "..", "app"), "/data/OntologyProject/app"].filter(Boolean);
const appDir = appDirs.find((d) => fs.existsSync(path.join(d, "node_modules", "playwright")));
if (!appDir) usage(`no Playwright in ${appDirs.join(", ")} (node_modules/playwright)`);
const { chromium } = createRequire(path.join(appDir, "package.json"))("playwright");

let link;
try {
  link = fs.readFileSync(opts.link, "utf8").trim();
} catch (e) {
  usage(`cannot read the link file ${opts.link} (${e.code ?? e.message}); mint one: sudo plx-mint-link --walk`);
}
const cut = link.indexOf("#ticket=");
if (cut < 0) usage(`${opts.link} holds no walk link`);
const ticket = link.slice(cut + "#ticket=".length);
let origin;
try {
  origin = new URL(link.slice(0, cut)).origin;
} catch {
  usage(`${opts.link} holds no app address`);
}
link = "";

fs.mkdirSync(opts.out, { recursive: true });
const launchArgs = opts.local ? [`--host-resolver-rules=MAP ${new URL(origin).hostname} 127.0.0.1`] : [];
const browser = await chromium.launch({ args: launchArgs });
const results = [];
let failedPages = 0;
let cookies = null;
try {
  for (const mode of opts.modes) {
    // one context (one cookie jar) per mode; each signs in with the same session cookie
    const context = await browser.newContext({ colorScheme: mode, viewport: { width: 1440, height: 900 } });
    if (!cookies) {
      let got;
      try {
        got = await context.request.post(`${origin}/api/auth/service-login`, { data: { ticket } });
      } catch (e) {
        await browser.close();
        usage(`cannot reach ${origin} (${String(e.message).split("\n")[0].slice(0, 200)})`);
      }
      if (got.status() !== 200) {
        let code = "";
        try { code = (await got.json())?.error?.code ?? ""; } catch { /* not JSON */ }
        await context.close();
        usage(`the walk sign-in was refused: HTTP ${got.status()} ${code} (a link signs in once: mint a new one)`);
      }
      cookies = (await context.storageState()).cookies;
    } else {
      await context.addCookies(cookies);
    }
    // the front end asks Microsoft for a token in Microsoft mode; the walk holds a session
    // cookie instead, so it is shown the cookie path (the server still decides every request)
    await context.route(`${origin}/api/auth/config`, async (route) => {
      const res = await route.fetch();
      const body = await res.json();
      await route.fulfill({ response: res, json: { ...body, mode: "dev", dev_login: false, sign_in: "access_link" } });
    });
    await context.addInitScript((m) => { try { localStorage.setItem("theme", m); } catch { /* none */ } }, mode);
    for (const page_path of opts.pages) {
      const page = await context.newPage();
      const errors = [];
      const failed = [];
      page.on("console", (m) => { if (m.type() === "error") errors.push(m.text().slice(0, 300)); });
      page.on("pageerror", (e) => errors.push(String(e.message).slice(0, 300)));
      page.on("response", (r) => {
        const u = new URL(r.url());
        if (u.pathname.startsWith("/api/") && r.status() >= 400) failed.push(`${r.request().method()} ${u.pathname} ${r.status()}`);
      });
      const slug = (page_path.replace(/^\/+|\/+$/g, "").replace(/[^A-Za-z0-9._-]+/g, "_") || "home");
      const file = path.join(opts.out, `${slug}-${mode}.png`);
      const row = { page: page_path, mode, screenshot: file, url: null, settled: true, errors, failed, problem: null };
      try {
        await page.goto(origin + page_path, { waitUntil: "domcontentloaded", timeout: 60_000 });
        // a page still loading after a minute is shot as it is and marked unsettled
        await page.waitForLoadState("networkidle", { timeout: 60_000 }).catch(() => { row.settled = false; });
        row.url = new URL(page.url()).pathname;
        await page.screenshot({ path: file, fullPage: true });
        if (row.url.startsWith("/signin")) row.problem = "the app showed its sign-in page (session refused or expired)";
      } catch (e) {
        row.problem = String(e.message).split("\n")[0].slice(0, 300);
        row.screenshot = null;
      }
      if (row.problem) failedPages += 1;
      results.push(row);
      process.stdout.write(`${row.problem ? "FAIL" : "ok  "} ${mode.padEnd(5)} ${page_path}${row.problem ? `: ${row.problem}` : ""}${row.settled ? "" : " (unsettled)"}${failed.length ? ` (${failed.length} failed api reads)` : ""}\n`);
      await page.close();
    }
    await context.close();
  }
} finally {
  if (cookies) {
    // sign out: the walk session ends now, not at its ticket's expiry
    const context = await browser.newContext();
    await context.addCookies(cookies);
    await context.request.post(`${origin}/api/auth/logout`).catch(() => undefined);
    await context.close();
  }
  await browser.close();
}
fs.writeFileSync(path.join(opts.out, "walk.json"), JSON.stringify({ origin, pages: results }, null, 2));
process.stdout.write(`${results.length - failedPages} of ${results.length} shots taken; ${path.join(opts.out, "walk.json")}\n`);
process.exit(failedPages ? 1 : 0);
