import { expect, test, type Page, type Route } from "@playwright/test";
import { Microsoft, signedInContext } from "./microsoft";

// 12-15 walk (chat 30ca5e125894ad61), A1, A2, A4, A5: every number and code underlined, citation
// marks repeated back to back and starting lines, a serif section heading over bold sans points,
// and a floating "Sections" toggle. The answer below has the same shape (made up: a quote with a
// bold-only section line, bold-lead points backed by the same sources, figures the sources hold).
// Its stream is answered by the browser; everything else goes to the fixture API as a person
// signed in with Microsoft.

const SHOTS = process.env.E2E_SHOTS_DIR || "test-results/ask-answer-typography";

const lead = "- **$41.20 is their contract price.**";
const body = "The price book has a customer price of $41.20 for Brookside on GX100, in effect since 2 June 2026.";
const ANSWER = {
  answer_id: "a".repeat(24), question: "Quote 40 cases of GX100 for Brookside", conversation_id: "typography01",
  outcome: "answered", latency_ms: 900, access_label: null,
  direct_answer: [
    "I've made the quote for Brookside Athletic Club: **40 cases of GX100 Body Wash at $41.20 a case, so $1,648.00 before tax.**",
    "",
    "**How I got the price**",
    `${lead} ${body}`,
    "- **It matches what they pay now.** Every GX100 invoice since June is at $41.20, most recently 12 cases on 8 Dec.",
    "- **List price is higher.** The retail price list has GX100 at $49.00. Its quantity discounts start at 1,000 units.",
    "",
    "**Two things to check before sending**",
    "- **Their account is on hold.** They owe $840.10 across two invoices.",
  ].join("\n"),
  facts: [], not_found: [], hidden: { count: 0, by_owner: [] }, conflicts: [], freshness: { as_of: "2026-12-15T12:00:00Z" },
  cited: [],   // the Ask's answers carry what they read: the answer people see (isSimple)
  evidence: [
    { handle: "record://prices/1", system: "Sage", kind: "Price", title: "Customer price", opened: true,
      backs: [{ text: lead, sentence: lead, figures: ["41.20"] }, { text: body, sentence: body, figures: ["41.20", "GX100"] }] },
    { handle: "record://invoices/2", system: "Sage", kind: "Invoice", title: "Invoices since June", opened: true,
      backs: [{ text: "Every GX100 invoice since June is at $41.20, most recently 12 cases on 8 Dec.",
        sentence: "Every GX100 invoice since June is at $41.20, most recently 12 cases on 8 Dec.", figures: ["41.20", "12"] }] },
  ],
};

async function stubAsk(page: Page) {
  await page.route(/\/api\/ask$/, async (r: Route) => {
    if (r.request().method() !== "POST") return r.continue();
    const frames = [
      `event: status\ndata: ${JSON.stringify({ step: "reading", message: "Looking up Brookside's contract price for GX100", elapsed_ms: 10 })}\n\n`,
      // the Ask streams its answer whole first (the simple answer the app shows), then ends it
      `event: token\ndata: ${JSON.stringify({ text: ANSWER.direct_answer, whole: true })}\n\n`,
      `event: answer\ndata: ${JSON.stringify(ANSWER)}\n\n`,
    ].join("");
    return r.fulfill({ status: 200, headers: { "content-type": "text/event-stream", "x-plx-conversation-id": "typography01" }, body: frames });
  });
}

test.setTimeout(180_000);

test("an answer reads as calm prose: plain figures, one mark per backed claim, one heading style, no Sections toggle", async ({ browser }) => {
  const ms = new Microsoft();
  const { page } = await signedInContext(browser, ms);
  await stubAsk(page);
  await page.goto("/ask?new=1");
  const box = page.getByRole("combobox", { name: "Ask a question" });
  await box.fill("Quote 40 cases of GX100 for Brookside");
  await box.press("Enter");
  await expect(page.getByText("How I got the price").first()).toBeVisible({ timeout: 30_000 });
  await page.waitForTimeout(800);
  await page.screenshot({ path: `${SHOTS}/answer.png`, fullPage: false });

  // A1: no figure or record in the answer is underlined until hovered
  const decorated = await page.locator(".ask-answer :is(.ans-fig, .rec-link)").evaluateAll((els) =>
    els.filter((el) => getComputedStyle(el).textDecorationLine !== "none").map((el) => el.textContent));
  expect(decorated).toEqual([]);
  // A2: the contract-price point carries one mark, after the sentence it backs
  const point = page.locator("li", { hasText: "is their contract price" }).first();
  await expect(point.locator(".ans-cite")).toHaveCount(1);
  // A4: the section line is in the answer's own face, not a serif display face
  const heading = page.locator("[data-standalone-bold]", { hasText: "How I got the price" }).first();
  const face = await heading.evaluate((el) => getComputedStyle(el).fontFamily);
  expect(face).not.toMatch(/Iowan|Palatino|Georgia|(^|, )serif$/);
  // A5: no floating Sections toggle
  await expect(page.getByText("Sections", { exact: true })).toHaveCount(0);
});
