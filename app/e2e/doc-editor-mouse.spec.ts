import fs from "node:fs";
import { expect, test, type Locator, type Page } from "@playwright/test";
import { Microsoft, signedInContext } from "./microsoft";

// The document editor edited with the mouse, as a person does it, on the files the fixture API
// makes (a real .docx, .pptx and .md kept for the reader): select words by dragging, bold them
// from the toolbar, click after a paragraph's last word and type, undo and redo, save, and the
// saved version reopened as the file now has it. A change that would remove a table or slide is
// refused and said; closing with unsaved changes asks first. Runs as a person signed in with
// Microsoft (Bearer only), against the fixture API (`operator_api serve --mock`).

const SHOTS = process.env.E2E_SHOTS_DIR || "test-results/doc-editor-mouse";
test.setTimeout(240_000);

/** The context each test signs in, closed at its end with its routes (a page read still in
 * flight then is dropped, not failed). */
const open: import("@playwright/test").BrowserContext[] = [];
test.afterEach(async () => {
  for (const c of open.splice(0)) {
    await c.unrouteAll({ behavior: "ignoreErrors" });
    await c.close();
  }
});
async function signIn(browser: import("@playwright/test").Browser) {
  const { context, page } = await signedInContext(browser, new Microsoft());
  open.push(context);
  return page;
}

async function openEditor(page: Page, question: string) {
  await page.goto("/ask?new=1");
  const box = page.getByRole("combobox", { name: "Ask a question" });
  await box.fill(question);
  await box.press("Enter");
  await page.getByTestId("side-panel-edit").first().click({ timeout: 60_000 });
  const content = page.getByTestId("side-panel-lightbox").getByTestId("doc-editor-content");
  await expect(content).toBeVisible({ timeout: 30_000 });
  return content;
}

/** The on-screen box of `phrase` inside `scope` (the first text node holding it). */
async function boxOf(scope: Locator, phrase: string) {
  const r = await scope.evaluate((el, p) => {
    const walk = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    for (let n = walk.nextNode(); n; n = walk.nextNode()) {
      const i = (n.textContent ?? "").indexOf(p);
      if (i < 0) continue;
      const range = document.createRange();
      range.setStart(n, i);
      range.setEnd(n, i + p.length);
      const b = range.getBoundingClientRect();
      return { x0: b.left + 1, x1: b.right - 1, y: b.top + b.height / 2 };
    }
    return null;
  }, phrase);
  expect(r, `"${phrase}" on screen`).not.toBeNull();
  return r!;
}

/** Drag across `phrase` with the mouse, then click its toolbar button. */
async function dragSelect(page: Page, scope: Locator, phrase: string) {
  const r = await boxOf(scope, phrase);
  await page.mouse.move(r.x0, r.y);
  await page.mouse.down();
  await page.mouse.move(r.x1, r.y, { steps: 10 });
  await page.mouse.up();
}

/** Click just after the last character of `phrase`'s paragraph and type `text`. */
async function typeAtEnd(page: Page, scope: Locator, phrase: string, text: string) {
  const end = await scope.evaluate((el, p) => {
    const walk = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    let holder: Element | null = null;
    for (let n = walk.nextNode(); n; n = walk.nextNode()) if ((n.textContent ?? "").includes(p)) { holder = n.parentElement!.closest("p, li") ?? n.parentElement; break; }
    if (!holder) return null;
    const texts = document.createTreeWalker(holder, NodeFilter.SHOW_TEXT);
    let last: Node | null = null;
    for (let n = texts.nextNode(); n; n = texts.nextNode()) if ((n.textContent ?? "").trim()) last = n;
    const range = document.createRange();
    range.setStart(last!, last!.textContent!.length - 1);
    range.setEnd(last!, last!.textContent!.length);
    const b = range.getBoundingClientRect();
    return { x: b.right + 2, y: b.top + b.height / 2 };
  }, phrase);
  expect(end).not.toBeNull();
  await page.mouse.click(end!.x, end!.y);
  await page.keyboard.type(text, { delay: 10 });
}

async function saveAndWait(page: Page) {
  const panel = page.getByTestId("side-panel-lightbox");
  await expect(panel.getByTestId("doc-status")).toHaveText(/Unsaved changes/);
  await expect(panel.getByTestId("doc-save")).toBeEnabled();
  await panel.getByTestId("doc-save").click();
  await expect(panel.getByTestId("doc-status")).toHaveText(/Saved .* as a new version/, { timeout: 30_000 });
  await expect(panel.getByTestId("doc-save")).toBeDisabled();
}

test("a Word document: drag to select, bold from the toolbar, type after a paragraph, undo/redo, save and reopen", async ({ browser }) => {
  const page = await signIn(browser);
  const content = await openEditor(page, "Make a Word document memo about the late soap order");
  const panel = page.getByTestId("side-panel-lightbox");
  await expect(panel.getByTestId("doc-save")).toBeDisabled();             // nothing to save yet

  await dragSelect(page, content, "lavender soap bars");
  await panel.getByTestId("doc-bold").click();
  await expect(panel.getByTestId("doc-bold")).toHaveAttribute("aria-pressed", "true");
  await typeAtEnd(page, content, "Chase the supplier", " Today, by phone.");
  await expect(content).toContainText("Chase the supplier for a new ship date. Today, by phone.");
  await panel.getByTestId("doc-undo").click();
  await expect(content).not.toContainText("by phone.");
  await panel.getByTestId("doc-redo").click();
  await expect(content).toContainText("Today, by phone.");
  await page.screenshot({ path: `${SHOTS}/docx-edited.png` });

  await saveAndWait(page);
  // the saved version, opened again from the server: the bold and the typed words are the file's
  const reopened = panel.getByTestId("doc-editor-content");
  await expect(reopened).toContainText("Today, by phone.");
  await expect(reopened.locator("strong", { hasText: "lavender soap bars" })).toHaveCount(1);
  await expect(panel.getByTestId("doc-versions")).toHaveText(/Versions \(2\)/);
  await page.screenshot({ path: `${SHOTS}/docx-saved.png` });

  // removing the table (everything selected, deleted) is not done, and said
  await reopened.click();
  await page.keyboard.press("ControlOrMeta+a");
  await page.keyboard.press("Delete");
  await expect(panel.getByTestId("doc-status")).toHaveText(/keep their shape/);
  await expect(reopened).toContainText("PO-1042");
});

test("a Markdown note: formatted, bold and a heading from the toolbar, saved as Markdown", async ({ browser }) => {
  const page = await signIn(browser);
  const content = await openEditor(page, "Make a markdown note about the late soap order");
  const panel = page.getByTestId("side-panel-lightbox");
  // drawn formatted: a heading, bold, a list (not Markdown's marks)
  await expect(content.locator("h1", { hasText: "Late soap order" })).toHaveCount(1);
  await expect(content.locator("strong", { hasText: "Maple Leaf Soapworks" })).toHaveCount(1);
  await expect(content.locator("li")).toHaveCount(2);
  await expect(content).not.toContainText("**");

  await dragSelect(page, content, "two days late");
  await panel.getByTestId("doc-bold").click();
  await typeAtEnd(page, content, "Tell the customer", " today");
  await page.screenshot({ path: `${SHOTS}/md-edited.png` });
  await saveAndWait(page);
  const reopened = panel.getByTestId("doc-editor-content");
  await expect(reopened.locator("strong", { hasText: "two days late" })).toHaveCount(1);
  await expect(reopened.locator("li", { hasText: "Tell the customer today" })).toHaveCount(1);
  // the saved file is Markdown: its own text, the change in Markdown's marks
  const [file] = await Promise.all([page.waitForEvent("download"), panel.getByTestId("doc-download").click()]);
  const text = fs.readFileSync((await file.path())!, "utf8");
  expect(text).toContain("are **two days late**.");
  expect(text).toContain("- Tell the customer today");
  expect(text.startsWith("# Late soap order\n\n")).toBe(true);
});

test("a deck: a slide's text edited with the mouse and saved; closing with unsaved changes asks first", async ({ browser }) => {
  const page = await signIn(browser);
  const content = await openEditor(page, "Make a deck of slides about the late soap order");
  const panel = page.getByTestId("side-panel-lightbox");
  await expect(content.locator("[data-slide]").first()).toBeVisible();
  await typeAtEnd(page, content, "Late soap order", " (update)");
  await expect(content).toContainText("Late soap order (update)");

  // Escape with unsaved changes: asked, and staying keeps the editor and the edit
  let asked = "";
  page.once("dialog", (d) => { asked = d.message(); void d.dismiss(); });
  await page.keyboard.press("Escape");
  await expect.poll(() => asked).toContain("unsaved changes");
  await expect(panel).toBeVisible();
  await expect(content).toContainText("(update)");

  await saveAndWait(page);
  await expect(panel.getByTestId("doc-editor-content")).toContainText("Late soap order (update)");
  await page.screenshot({ path: `${SHOTS}/pptx-saved.png` });
});
