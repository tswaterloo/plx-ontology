#!/usr/bin/env node
// The quality watch's browser (evals/watch, docs/quality-watch.md): one walk session of the live
// app (sudo plx-mint-link --walk; the server refuses it every send, approved write, upload and
// live Autopilot) that does three things a person's use would, and records what it saw. It
// judges nothing: evals/watch grades the result.
//
//   node tools/quality_walk.mjs --job JOB.json --out DIR [--link FILE] [--local] [--conc N]
//
// JOB.json: {"pages": [{"id", "path"}], "dynamic": [{"id", "pattern"}], "asks": [{"id", "turns"}],
//            "gets": [{"id", "path"}], "ask_timeout_s": 7560, "settle_ms": 60000}
//   pages    each page is opened and left to settle; recorded: final URL, load seconds, console
//            and page errors, failed and slow /api calls, the visible text of <main> (whole),
//            the buttons, tabs and links on it, every in-app link it shows, every /api call it made
//   dynamic  a route with parameters (/po/[ref]): the first in-app link any page showed whose
//            path matches the pattern (a regex) is opened as a page; none seen is said so
//   asks     each question (its turns in one conversation, the earlier turns as history, as the
//            app's client sends them) is posted to /api/ask; the answer payload is kept whole,
//            and every cited source in it (an object with "handle" and "open_url") is opened
//            through GET /api/source as the reader opens it
//   gets     GET reads of API paths: status, seconds, bytes
//   expand   [{"list", "keys", "item", "prefix"}]: each item id in the answer's lists read through the item path
// Writes DIR/result.json. Exit 0 when the walk ran (whatever it found), 2 for a sign-in or
// usage problem. The ticket is read from the link file and never printed.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

function usage(message) {
  process.stderr.write(`quality_walk: ${message}\n`);
  process.exit(2);
}

const args = process.argv.slice(2);
const opts = { link: path.join(os.homedir(), ".config/plx/ops-walk-access-link"), local: false, out: "", job: "", conc: 2 };
for (let i = 0; i < args.length; i++) {
  const a = args[i];
  if (a === "--out") opts.out = args[++i] ?? "";
  else if (a === "--job") opts.job = args[++i] ?? "";
  else if (a === "--link") opts.link = args[++i] ?? "";
  else if (a === "--conc") opts.conc = Math.max(1, Number(args[++i] ?? "2") || 1);
  else if (a === "--local") opts.local = true;
  else usage(`unknown option ${a}`);
}
if (!opts.out || !opts.job) usage("--job FILE and --out DIR are required");
let job;
try {
  job = JSON.parse(fs.readFileSync(opts.job, "utf8"));
} catch (e) {
  usage(`cannot read the job ${opts.job}: ${e.message}`);
}
// How long one Ask turn is waited for: the job says it (evals/watch reads the API's own wait), never a
// walker default, so the walk never ends an answer the API is still working on.
const askWaitS = Number(job.ask_timeout_s);
if ((job.asks ?? []).length && !(Number.isFinite(askWaitS) && askWaitS > 0)) usage("a job with asks needs ask_timeout_s (seconds, > 0)");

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
const origin = new URL(link.slice(0, cut)).origin;
link = "";

fs.mkdirSync(opts.out, { recursive: true });
const shots = path.join(opts.out, "shots");
fs.mkdirSync(shots, { recursive: true });
const browser = await chromium.launch({ args: opts.local ? [`--host-resolver-rules=MAP ${new URL(origin).hostname} 127.0.0.1`] : [] });
const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
const signIn = await context.request.post(`${origin}/api/auth/service-login`, { data: { ticket } }).catch((e) => e);
if (!signIn.status || signIn.status() !== 200) {
  await browser.close();
  usage(`the walk sign-in was refused or unreachable (${signIn.status ? `HTTP ${signIn.status()}` : String(signIn.message).slice(0, 200)}); a link signs in once: mint a new one`);
}
await context.route(`${origin}/api/auth/config`, async (route) => {
  try {
    const res = await route.fetch();
    const body = await res.json();
    await route.fulfill({ response: res, json: { ...body, mode: "dev", dev_login: false, sign_in: "access_link" } });
  } catch {
    await route.continue().catch(() => undefined);
  }
});

const result = { origin, started: new Date().toISOString(), pages: [], asks: [], gets: [] };
const seenLinks = new Set();
const settleMs = Number(job.settle_ms ?? 60000);

async function walkPage(spec) {
  const page = await context.newPage();
  const row = { id: spec.id, path: spec.path, url: null, seconds: null, settled: true, errors: [], failed: [], slow: [], text: "", controls: { buttons: [], tabs: [], links: 0 }, hrefs: [], calls: [], shot: null, problem: null };
  const calls = new Set();
  page.on("console", (m) => { if (m.type() === "error") row.errors.push(m.text().slice(0, 300)); });
  page.on("pageerror", (e) => row.errors.push(String(e.message).slice(0, 300)));
  page.on("response", (r) => {
    const u = new URL(r.url());
    if (u.pathname.startsWith("/api/") && r.status() >= 400) row.failed.push(`${r.request().method()} ${u.pathname} ${r.status()}`);
  });
  page.on("requestfinished", (q) => {
    const u = new URL(q.url());
    const t = q.timing();
    if (u.pathname.startsWith("/api/") && !u.pathname.includes("events") && t.responseEnd > 2000) row.slow.push(`${q.method()} ${u.pathname} ${Math.round(t.responseEnd)}ms`);
  });
  // settled = no /api read in flight (event streams aside) and nothing marked aria-busy for 1.5 s;
  // a page not settled within settle_ms is recorded as it is and said unsettled
  let inflight = 0;
  let quietSince = Date.now();
  const isRead = (q) => { const u = new URL(q.url()); return u.pathname.startsWith("/api/") && !u.pathname.includes("events") && !u.pathname.includes("stream"); };
  page.on("request", (q) => {
    const u = new URL(q.url());
    if (u.pathname.startsWith("/api/")) calls.add(`${q.method()} ${u.pathname}`);
    if (isRead(q)) inflight += 1;
  });
  const done = (q) => { if (isRead(q)) { inflight = Math.max(0, inflight - 1); quietSince = Date.now(); } };
  page.on("requestfinished", done);
  page.on("requestfailed", done);
  const t0 = Date.now();
  try {
    await page.goto(origin + spec.path, { waitUntil: "domcontentloaded", timeout: 60_000 });
    const until = t0 + settleMs;
    for (;;) {
      await page.waitForTimeout(500);
      const busy = inflight > 0 || (await page.locator("[aria-busy=true]").count()) > 0;
      if (busy) quietSince = Date.now();
      if (!busy && Date.now() - quietSince >= 1500) break;
      if (Date.now() > until) { row.settled = false; break; }
    }
    row.seconds = Math.round((Math.min(Date.now(), quietSince) - t0) / 100) / 10;
    row.url = new URL(page.url()).pathname + new URL(page.url()).search;
    const main = page.locator("main").first();
    row.text = (await main.count()) ? await main.innerText() : await page.locator("body").innerText();
    row.controls = await page.evaluate(() => {
      const name = (el) => (el.getAttribute("aria-label") || el.innerText || el.title || "").trim().replace(/\s+/g, " ").slice(0, 80);
      const buttons = [...document.querySelectorAll("main button, main [role=button]")].map(name).filter(Boolean);
      const tabs = [...document.querySelectorAll("[role=tab]")].map(name).filter(Boolean);
      return { buttons, tabs, links: document.querySelectorAll("main a[href]").length };
    });
    row.hrefs = await page.evaluate(() => [...new Set([...document.querySelectorAll("a[href]")].map((a) => a.getAttribute("href")).filter((h) => h && h.startsWith("/")))]);
    for (const h of row.hrefs) seenLinks.add(h);
    const file = path.join(shots, `${spec.id.replace(/[^A-Za-z0-9._-]+/g, "_")}.png`);
    await page.screenshot({ path: file, fullPage: true });
    row.shot = file;
    if (new URL(page.url()).pathname.startsWith("/signin")) row.problem = "the app showed its sign-in page";
  } catch (e) {
    row.problem = String(e.message).split("\n")[0].slice(0, 300);
    row.seconds = Math.round((Date.now() - t0) / 100) / 10;
  }
  await page.close();
  row.calls = [...calls];
  result.pages.push(row);
  process.stdout.write(`page ${row.problem ? "FAIL" : "ok  "} ${spec.path} ${row.seconds}s${row.failed.length ? ` failed=${row.failed.length}` : ""}\n`);
}

function sseEvents(body) {
  const out = [];
  for (const block of body.split(/\r?\n\r?\n/)) {
    let event = "";
    const data = [];
    for (const line of block.split(/\r?\n/)) {
      if (line.startsWith("event:")) event = line.slice(6).trim();
      else if (line.startsWith("data:")) data.push(line.slice(5).replace(/^ /, ""));
    }
    if (!event && !data.length) continue;
    let parsed = null;
    try { parsed = data.length ? JSON.parse(data.join("\n")) : null; } catch { parsed = { unparsed: data.join("\n").slice(0, 300) }; }
    out.push([event, parsed]);
  }
  return out;
}

function sourcesOf(value, found = new Map()) {
  if (Array.isArray(value)) value.forEach((v) => sourcesOf(v, found));
  else if (value && typeof value === "object") {
    if (typeof value.handle === "string" && "open_url" in value && !found.has(value.handle)) found.set(value.handle, value.open_url ?? null);
    Object.values(value).forEach((v) => sourcesOf(v, found));
  }
  return found;
}

async function ask(spec) {
  const row = { id: spec.id, turns: [], seconds: null, answer: null, error: null, error_kind: null, sources: [] };
  const conv = `qw-${spec.id.replace(/[^A-Za-z0-9-]+/g, "-")}-${Date.now()}`;
  const history = [];
  const t0 = Date.now();
  for (const turn of spec.turns) {
    const ts = Date.now();
    let answer = null;
    let error = null;
    let kind = null;   // what ended the turn, said by the code that saw it (never read back out of the text)
    try {
      const res = await context.request.post(`${origin}/api/ask`, {
        data: { question: turn, conversation_id: conv, history: history.slice(-12) },
        headers: { Accept: "text/event-stream", "X-PLX-Machine-Ask": "1" },
        timeout: askWaitS * 1000,
      });
      if (res.status() !== 200) error = kind = `http_${res.status()}`;
      else {
        for (const [event, data] of sseEvents(await res.text())) {
          if (event === "answer") answer = data;
          else if (event === "error" && !answer) {
            error = String(data?.code ?? data?.message ?? "error").slice(0, 120);
            kind = data?.code ? `api_error:${String(data.code).slice(0, 60)}` : "api_error";
          }
        }
        if (!answer && !error) error = kind = "no_answer_event";
      }
    } catch (e) {
      error = String(e.message).split("\n")[0].slice(0, 200);
      kind = e?.name === "TimeoutError" ? "walk_wait_ended" : "transport";
    }
    const said = answer ? String(answer.direct_answer ?? "") : "";
    row.turns.push({ turn, seconds: Math.round((Date.now() - ts) / 100) / 10, error });
    history.push({ role: "user", text: turn.slice(0, 4000) }, { role: "assistant", text: said.slice(0, 4000) || "(no answer)" });
    row.answer = answer;
    row.error = error;
    row.error_kind = kind;
    if (error && stopping) row.aborted = true;   // the walk was stopped: never graded as an answer
    if (error) break;
  }
  row.seconds = Math.round((Date.now() - t0) / 100) / 10;
  for (const [handle, openUrl] of sourcesOf(row.answer)) {
    const check = { handle, open_url: openUrl, status: null };
    try {
      const res = await context.request.get(`${origin}/api/source?handle=${encodeURIComponent(handle)}`, { timeout: 60_000 });
      check.status = res.status();
    } catch (e) {
      check.status = `error:${String(e.message).split("\n")[0].slice(0, 80)}`;
    }
    row.sources.push(check);
  }
  result.asks.push(row);
  process.stdout.write(`ask  ${row.error ? "ERR " : "ok  "} ${spec.id} ${row.seconds}s sources=${row.sources.length}\n`);
}

// The box first: no question starts while the load average is over
// max_load or IO pressure (avg10) is over max_io; the wait is said in the result and ends after
// max_wait_s, when the questions not yet asked are left unasked (never answered as failures).
let stopping = false;
for (const sig of ["SIGTERM", "SIGINT"]) process.on(sig, () => { stopping = true; });
function boxBusy() {
  try {
    const load = Number(fs.readFileSync("/proc/loadavg", "utf8").split(" ")[0]);
    const io = Number((fs.readFileSync("/proc/pressure/io", "utf8").match(/some avg10=([\d.]+)/) || [])[1] ?? 0);
    return load > Number(job.max_load ?? 16) || io > Number(job.max_io ?? 30) ? { load, io } : null;
  } catch {
    return null;   // no /proc (not Linux): nothing to gate on
  }
}
result.waits = [];
async function untilQuiet() {
  const until = Date.now() + Number(job.max_wait_s ?? 7200) * 1000;
  let busy = boxBusy();
  if (!busy) return true;
  const started = Date.now();
  while (busy && Date.now() < until && !stopping) {
    await new Promise((r) => setTimeout(r, 30_000));
    busy = boxBusy();
  }
  result.waits.push({ seconds: Math.round((Date.now() - started) / 1000), gave_up: Boolean(busy), last: busy });
  return !busy && !stopping;
}
async function pool(items, n, fn) {
  const queue = [...items];
  await Promise.all(Array.from({ length: Math.min(n, queue.length) }, async () => {
    while (queue.length && !stopping) {
      if (!(await untilQuiet())) break;
      const next = queue.shift();
      if (next) await fn(next);
    }
  }));
  result.unasked = queue.map((q) => q.id);
}

try {
  for (const spec of job.pages ?? []) {
    if (!(await untilQuiet())) { result.pages.push({ id: spec.id, path: spec.path, problem: "not opened: the box stayed busy", unreached: true }); continue; }
    await walkPage(spec);
  }
  // each dynamic route through the first link any opened page showed; a route reached opens
  // more links, so the routes are tried again until a pass reaches none
  let left = [...(job.dynamic ?? [])];
  for (let progress = true; progress && left.length;) {
    progress = false;
    for (const dyn of [...left]) {
      const rx = new RegExp(dyn.pattern);
      const href = [...seenLinks].find((h) => rx.test(decodeURIComponent(h.split("?")[0])) || rx.test(h.split("?")[0]));
      if (!href) continue;
      left = left.filter((d) => d !== dyn);
      progress = true;
      await walkPage({ id: dyn.id, path: href });
    }
  }
  for (const dyn of left) result.pages.push({ id: dyn.id, path: null, problem: "no opened page links to this route", unreached: true });
  // a list endpoint whose items are read one by one (the Insights tiles): each item of the
  // answer's named lists (keys) gives one read of the item template ({id} replaced)
  for (const ex of job.expand ?? []) {
    try {
      const res = await context.request.get(origin + ex.list, { timeout: 120_000 });
      const ids = new Set();
      const body = await res.json();
      for (const k of ex.keys ?? []) for (const x of body?.[k] ?? []) if (x && typeof x.id === "string") ids.add(x.id);
      const known = new Set((job.gets ?? []).map((g) => g.path));
      for (const id of ids) {
        const p = ex.item.replace("{id}", encodeURIComponent(id));
        if (!known.has(p)) (job.gets ??= []).push({ id: `${ex.prefix}${id}`, path: p });
      }
      result.expanded = { ...(result.expanded ?? {}), [ex.list]: { status: res.status(), ids: ids.size } };
    } catch (e) {
      result.expanded = { ...(result.expanded ?? {}), [ex.list]: { status: `error:${String(e.message).slice(0, 80)}` } };
    }
  }
  for (const spec of job.gets ?? []) {
    if (!(await untilQuiet())) { result.gets.push({ id: spec.id, path: spec.path, status: "not_read:box_busy" }); continue; }
    const t0 = Date.now();
    const row = { id: spec.id, path: spec.path, status: null, seconds: null, bytes: null };
    try {
      const res = await context.request.get(origin + spec.path, { timeout: 120_000 });
      row.status = res.status();
      row.bytes = (await res.body()).length;
    } catch (e) {
      row.status = `error:${String(e.message).split("\n")[0].slice(0, 80)}`;
    }
    row.seconds = Math.round((Date.now() - t0) / 100) / 10;
    result.gets.push(row);
  }
  await pool(job.asks ?? [], opts.conc, ask);
} finally {
  await context.request.post(`${origin}/api/auth/logout`).catch(() => undefined);
  await browser.close();
  result.finished = new Date().toISOString();
  result.stopped = stopping;
  fs.writeFileSync(path.join(opts.out, "result.json"), JSON.stringify(result));
}
process.stdout.write(`pages ${result.pages.length}, gets ${result.gets.length}, asks ${result.asks.length}: ${path.join(opts.out, "result.json")}\n`);
