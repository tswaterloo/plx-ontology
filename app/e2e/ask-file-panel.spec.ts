import { expect, test, type Page } from "@playwright/test";
import { Microsoft, signedInContext } from "./microsoft";

// F2 (12-15 walk, chat ecf1e0e50dc6ccf8): one made workbook had three views: a read-only viewer
// in the side panel when it was made, an editable grid with a ribbon in the chat column after a
// reload, and a full page from its card. Now it is one: the side panel, the same on creation,
// from its card and after a reload; Expand for room; one Edit opening the editor expanded.
// Runs as a person signed in with Microsoft (Bearer only); the fixture API keeps a real .xlsx.

const SHOTS = process.env.E2E_SHOTS_DIR || "test-results/ask-file-panel";

async function shot(page: Page, name: string) {
  await page.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: false });
}

const panel = (page: Page) => page.getByRole("complementary", { name: /File: customers\.xlsx/ });

test.setTimeout(240_000);

test("a made workbook opens in the side panel on creation, from its card and after a reload; Edit opens the editor with room", async ({ browser }) => {
  const ms = new Microsoft();
  const { page } = await signedInContext(browser, ms);
  await page.goto("/ask?new=1");
  const box = page.getByRole("combobox", { name: "Ask a question" });
  await box.fill("Make a workbook of our top customers last month");
  await box.press("Enter");
  await expect(page.getByRole("button", { name: "Yes, this answer was right" }).first()).toBeVisible({ timeout: 60_000 });
  await page.waitForTimeout(1500);
  await shot(page, "1-on-creation");
  await expect(panel(page)).toBeVisible({ timeout: 30_000 });
  await expect(panel(page).getByTestId("workbook-grid")).toBeVisible({ timeout: 30_000 });

  await page.reload();
  await expect(page.getByTestId("answer-made-card").first()).toBeVisible({ timeout: 30_000 });
  await page.waitForTimeout(1500);
  await shot(page, "2-after-reload");
  await expect(page.getByTestId("answer-sheets")).toHaveCount(0);      // no grid drawn in the chat
  await page.getByTestId("answer-made-card").first().click();
  await page.waitForTimeout(1000);
  await shot(page, "3-card-opens-panel");
  await expect(panel(page)).toBeVisible({ timeout: 30_000 });
  await expect(page.getByTestId("ask-reader")).toHaveCount(0);         // never a page of its own
  await expect(panel(page).getByTestId("workbook-grid")).toBeVisible({ timeout: 30_000 });

  await panel(page).getByTestId("side-panel-edit").click();
  const editor = page.getByTestId("side-panel-lightbox").getByTestId("side-panel-editor");
  await expect(editor).toBeVisible({ timeout: 30_000 });
  await page.waitForTimeout(3000);
  await shot(page, "4-edit-expanded");
  const size = await page.getByTestId("side-panel-lightbox").boundingBox();
  expect(size!.width).toBeGreaterThan(1000);                              // room to work
  await page.keyboard.press("Escape");
  await expect(page.getByTestId("side-panel-lightbox")).toHaveCount(0);
  await expect(panel(page)).toBeVisible();                                // back to the same panel
  await shot(page, "5-back-to-panel");
});
