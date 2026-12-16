import { execSync } from "node:child_process";
import { expect, test, type Page } from "@playwright/test";
import { fixtureCookie, Microsoft, signedInContext } from "./microsoft";

// 12-15 (reproduced live): a NEW Ask chat stopped about a second in showed "Stopped."
// and Ask it again, then on a reload (or a second later) "This conversation couldn't be opened.
// Couldn't find that, or you don't have access to it.": a run that ended before its first answer
// left nothing in the work log, so the thread read answered 404. Each scenario runs as a person
// signed in with Microsoft (Bearer only, no session cookie in the browser) and reopens the chat
// after a reload and on a second device.
//
// The fixture API (``serve --mock``) runs with ``--mock-step-delay`` >= 1 so a Stop lands mid-run,
// PLX_WORK_LOG_DIR so its work log outlives a restart, PLX_MOCK_ASK_FAIL_WORD=kaboom (a question
// with that word fails in the fixture), and E2E_API_RESTART: a command that restarts it the way a
// deploy does (SIGTERM, a new process over the same state) and returns once it answers again.

const SHOTS = process.env.E2E_SHOTS_DIR || "test-results/ask-stopped-reopens";
const COULD_NOT_OPEN = /couldn't be opened|don't have access/i;

async function shot(page: Page, name: string) {
  await page.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: false });
}

function box(page: Page) {
  return page.getByRole("combobox", { name: "Ask a question" });
}

async function ask(page: Page, question: string) {
  await box(page).fill(question);
  await box(page).press("Enter");
}

async function stopSoon(page: Page, ms = 1000) {
  await page.waitForTimeout(ms);
  await page.getByRole("button", { name: "Stop" }).first().click();
}

/** The chat as it reads now: the question, "Stopped." and Ask it again (never the open failure). */
async function expectStopped(page: Page, question: string) {
  await expect(page.getByText(question).first()).toBeVisible({ timeout: 30_000 });
  await expect(page.getByText("Stopped.", { exact: true }).last()).toBeVisible({ timeout: 30_000 });
  await expect(page.getByRole("button", { name: "Ask it again" }).last()).toBeVisible();
  await expect(page.getByText(COULD_NOT_OPEN)).toHaveCount(0);
}

async function conversationOf(page: Page): Promise<string> {
  await expect(page).toHaveURL(/[?&]c=[A-Za-z0-9_-]+/, { timeout: 30_000 });
  return new URL(page.url()).searchParams.get("c")!;
}

/** Reload, wait, and open the same chat on a second device (another browser, its own sign-in). */
async function reopenEverywhere(page: Page, browser: import("@playwright/test").Browser, ms: Microsoft, cid: string,
  expectIt: (p: Page) => Promise<void>, name: string) {
  const before = page.url();
  await page.waitForTimeout(2500);        // "sometimes after a second without a reload"
  await shot(page, `${name}-after-wait`);
  expect(page.url(), "the page stays on the chat it showed").toBe(before);
  await expectIt(page);
  await page.reload();
  await expectIt(page);
  await shot(page, `${name}-after-reload`);
  const other = await signedInContext(browser, ms);
  await other.page.goto(`/ask?c=${cid}`);
  await expectIt(other.page);
  await shot(other.page, `${name}-second-device`);
  await other.context.close();
}

test.describe.configure({ mode: "serial" });
test.setTimeout(300_000);

test("a new chat stopped before its first answer reopens after a reload and on a second device", async ({ browser }) => {
  const ms = new Microsoft();
  const { page } = await signedInContext(browser, ms);
  await page.goto("/ask?new=1");
  const q = "What were our top 3 customers last month?";
  await ask(page, q);
  await stopSoon(page);
  await expectStopped(page, q);
  await shot(page, "1-new-chat-stopped");
  const cid = await conversationOf(page);
  await reopenEverywhere(page, browser, ms, cid, (p) => expectStopped(p, q), "1-new-chat");
});

test("a follow-up stopped keeps the answer before it, in order", async ({ browser }) => {
  const ms = new Microsoft();
  const { page } = await signedInContext(browser, ms);
  await page.goto("/ask?new=1");
  await ask(page, "why is the soap order late");
  // answered (the card's own aria-busy stays "true" after the answer: a separate defect, reported)
  await expect(page.getByRole("button", { name: "Yes, this answer was right" }).first()).toBeVisible({ timeout: 60_000 });
  await shot(page, "2-first-answer");
  const follow = "and what did the supplier say about it";
  await ask(page, follow);
  await stopSoon(page);
  await expectStopped(page, follow);
  await shot(page, "2-follow-up-stopped");
  const cid = await conversationOf(page);
  await reopenEverywhere(page, browser, ms, cid, async (p) => {
    await expectStopped(p, follow);
    await expect(p.getByText("why is the soap order late").first()).toBeVisible();
    await expect(p.getByText(/12 days late/).first()).toBeVisible();     // the answer before it
    // in the order asked: the answer above the stopped follow-up
    const answerY = (await p.getByText(/12 days late/).first().boundingBox())!.y;
    const followY = (await p.getByText(follow).last().boundingBox())!.y;
    expect(answerY).toBeLessThan(followY);
  }, "2-follow-up");
});

test("a run stopped while it makes a file reopens stopped", async ({ browser }) => {
  const ms = new Microsoft();
  const { page } = await signedInContext(browser, ms);
  await page.goto("/ask?new=1");
  const q = "Make a workbook of our top customers last month";
  await ask(page, q);
  // stopped after the fixture kept the file (its first step takes the step delay, then the file
  // is kept): the proxied stream reaches the page whole, so the Stop is timed, not watched for
  await stopSoon(page, 2000);
  await expectStopped(page, q);
  await shot(page, "3-file-stopped");
  const cid = await conversationOf(page);
  // the file it had kept shows with the stopped turn once the chat is opened again (the
  // page that stopped it got no event of it: this test's proxy hands the stream over whole)
  let opened = 0;
  await reopenEverywhere(page, browser, ms, cid, async (p) => {
    await expectStopped(p, q);
    if (opened++ > 0) await expect(p.getByTestId("ended-files").getByText("customers.xlsx")).toBeVisible();
  }, "3-file");
});

test("a chat whose only turn failed reopens with what the person was told", async ({ browser }) => {
  const ms = new Microsoft();
  const { page } = await signedInContext(browser, ms);
  await page.goto("/ask?new=1");
  const q = "kaboom: which invoices are overdue";
  await ask(page, q);
  const said = page.getByText(/went wrong|incident|didn't finish/i).last();
  await expect(said).toBeVisible({ timeout: 60_000 });
  const told = (await said.textContent())!.trim();
  await shot(page, "4-failed");
  const cid = await conversationOf(page);
  await reopenEverywhere(page, browser, ms, cid, async (p) => {
    await expect(p.getByText(q).first()).toBeVisible({ timeout: 30_000 });
    await expect(p.getByText(told).last()).toBeVisible();
    await expect(p.getByText(COULD_NOT_OPEN)).toHaveCount(0);
  }, "4-failed");
});

test("a run under way when the API restarts (a deploy) reopens", async ({ browser }) => {
  const restart = process.env.E2E_API_RESTART;
  test.skip(!restart, "E2E_API_RESTART is not set: the deploy scenario needs a command that restarts the fixture API");
  const ms = new Microsoft();
  const { page, jar } = await signedInContext(browser, ms);
  await page.goto("/ask?new=1");
  const q = "why is the soap order from maple leaf late";
  await ask(page, q);
  const cid = await conversationOf(page);
  execSync(restart!, { stdio: "inherit", timeout: 240_000 });
  jar.cookie = await fixtureCookie(browser);     // the restarted fixture API's own session
  const opened = async (p: Page) => {
    await expect(p.getByText(q).first()).toBeVisible({ timeout: 30_000 });
    await expect(p.getByText(COULD_NOT_OPEN)).toHaveCount(0);
    // the run finished in the old process (a warm switch's grace), or it is said cut off
    await expect(p.getByText(/12 days late|interrupted when the Workbench restarted|still being finished/).first())
      .toBeVisible({ timeout: 30_000 });
  };
  await page.reload();
  await opened(page);
  await shot(page, "5-deploy-after-reload");
  const other = await signedInContext(browser, ms, jar);
  await other.page.goto(`/ask?c=${cid}`);
  await opened(other.page);
  await shot(other.page, "5-deploy-second-device");
  await other.context.close();
});
