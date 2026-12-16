import { expect, test, type Page } from "@playwright/test";
import { Microsoft, signedInContext } from "./microsoft";

// 12-15 walk (chat 30ca5e125894ad61): an answer's More menu offered Copy CSV, Download CSV and
// Export to Excel on an answer that shows no table, beside an unclear "Saved". The menu offers
// only what applies to the answer shown. Runs as a person signed in with Microsoft (Bearer only).

const SHOTS = process.env.E2E_SHOTS_DIR || "test-results/ask-more-menu";

async function shot(page: Page, name: string) {
  await page.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: false });
}

test.setTimeout(180_000);

test("an answer with no table offers no CSV or Excel actions, and the save item says where it saves", async ({ browser }) => {
  const ms = new Microsoft();
  const { page } = await signedInContext(browser, ms);
  await page.goto("/ask?new=1");
  const box = page.getByRole("combobox", { name: "Ask a question" });
  await box.fill("why is the soap order late");
  await box.press("Enter");
  await expect(page.getByRole("button", { name: "Yes, this answer was right" }).first()).toBeVisible({ timeout: 60_000 });
  // an answered turn is never left marked busy (a residual of 12-15: one stayed aria-busy)
  await expect(page.locator('[data-testid="answer-card"][aria-busy="true"], [data-testid="simple-answer"][aria-busy="true"]')).toHaveCount(0);
  await page.getByTestId("answer-more-actions").first().click();
  await expect(page.getByTestId("answer-save-btn")).toBeVisible();
  await shot(page, "more-menu");
  await expect(page.getByTestId("answer-copy-csv-menu")).toHaveCount(0);
  await expect(page.getByTestId("answer-download-csv-menu")).toHaveCount(0);
  await expect(page.getByText("Export to Excel")).toHaveCount(0);
  await expect(page.getByTestId("answer-save-btn")).toHaveText(/Save to sidebar/);
});
