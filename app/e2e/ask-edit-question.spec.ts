import { expect, test, type Page } from "@playwright/test";
import { Microsoft, signedInContext } from "./microsoft";

// 12-15 (walk of chat 30ca5e125894ad61): "Edit question" dropped the question into the
// composer, where it stayed as a draft across reloads and in every later chat, New chat
// included. Edit now edits the question where it stands and sends it as a new turn; the composer
// keeps an unsent question per chat only. Runs as a person signed in with Microsoft (Bearer only).

const SHOTS = process.env.E2E_SHOTS_DIR || "test-results/ask-edit-question";

async function shot(page: Page, name: string) {
  await page.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: false });
}

const composer = (page: Page) => page.getByRole("combobox", { name: "Ask a question" });

test.setTimeout(240_000);

test("Edit question edits in place and resends; no draft is left in the composer, here, after a reload or in a new chat", async ({ browser }) => {
  const ms = new Microsoft();
  const { page } = await signedInContext(browser, ms);
  await page.goto("/ask?new=1");
  const first = "why is the soap order late";
  await composer(page).fill(first);
  await composer(page).press("Enter");
  await expect(page.getByRole("button", { name: "Yes, this answer was right" }).first()).toBeVisible({ timeout: 60_000 });
  await expect(page).toHaveURL(/[?&]c=/);

  await page.getByTestId("user-question").first().hover();
  await page.getByRole("button", { name: "Edit question" }).first().click();
  await shot(page, "1-editing");
  const editor = page.getByRole("textbox", { name: "Edit your question" });
  await expect(editor).toBeVisible();
  await expect(editor).toHaveValue(first);
  await expect(composer(page)).toHaveValue("");          // nothing put in the composer
  const changed = "why is the soap order from maple leaf late";
  await editor.fill(changed);
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await expect(page.getByText(changed).first()).toBeVisible({ timeout: 30_000 });
  await expect(page.getByRole("button", { name: "Yes, this answer was right" }).nth(1)).toBeVisible({ timeout: 60_000 });
  await expect(editor).toHaveCount(0);
  await expect(composer(page)).toHaveValue("");
  await shot(page, "2-resent");

  await page.reload();
  await expect(page.getByText(changed).first()).toBeVisible({ timeout: 30_000 });
  await expect(composer(page)).toHaveValue("");
  await shot(page, "3-after-reload");

  // a draft typed in this chat stays with this chat; New chat opens empty
  await composer(page).fill("draft for this chat only");
  await page.getByRole("button", { name: "New chat" }).first().click();
  await expect(page).not.toHaveURL(/[?&]c=/);
  await expect(composer(page)).toHaveValue("");
  await shot(page, "4-new-chat-empty");
});
