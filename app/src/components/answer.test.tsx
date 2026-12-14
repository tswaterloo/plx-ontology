import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Answer, Fact, Hidden, Source } from "@/lib/types";
import { AnswerCard, bulletFact, lateRows, type Turn } from "./answer-card";
import { ConflictCard, FactList, HiddenNotice } from "./answer-parts";
import { ObjectView } from "./object-view";
import { SourceChip } from "./source-chip";

// a record page now ends in its "Ask about this" box, whose composer reads the app router
vi.mock("next/navigation", async (importOriginal) => ({
  ...(await importOriginal<typeof import("next/navigation")>()),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), prefetch: vi.fn(), back: vi.fn() }),
}));

afterEach(() => vi.unstubAllGlobals());

const bc: Source = {
  system: "BC",
  handle: "bc://purchaseReceipts/PR-1",
  label: "Receipt PR-1",
  fields: { "Quantity received": "3,000" },
  open_url: "/o/po/1",
};

describe("HiddenNotice", () => {
  it("shows the count and who to ask", () => {
    render(<HiddenNotice hidden={{ count: 4, by_owner: [{ owner_or_team: "Finance", count: 3, named: true }, { owner_or_team: "Purchasing", count: 1, named: true }] }} />);
    const n = screen.getByTestId("hidden-notice");
    expect(n).toHaveTextContent("4 more items match, but you don't have access.");
    expect(n).toHaveTextContent("Ask Finance or Purchasing");
  });

  it("renders nothing about hidden items beyond counts and owners, even if the payload carries more", () => {
    const leaky = {
      count: 1,
      by_owner: [{ owner_or_team: "Finance", count: 1, title: "SECRET-TITLE", snippet: "SECRET-SNIPPET" }],
      items: [{ title: "SECRET-TITLE", sender: "SECRET-SENDER", snippet: "SECRET-SNIPPET" }],
      title: "SECRET-TITLE",
      message: "SECRET-TITLE from SECRET-SENDER",
    } as unknown as Hidden;
    const { container } = render(<HiddenNotice hidden={leaky} />);
    expect(container.textContent).toContain("1 more item matches");
    expect(container.innerHTML).not.toMatch(/SECRET/);
  });

  it("renders nothing for zero, missing or malformed counts", () => {
    for (const h of [{ count: 0, by_owner: [] }, undefined, null, { count: NaN, by_owner: [] }, { count: -3, by_owner: [] }]) {
      const { container } = render(<HiddenNotice hidden={h as Hidden} />);
      expect(container).toBeEmptyDOMElement();
    }
  });
});

describe("SourceChip", () => {
  it("is named by its record, never the environment, and opens the evidence drawer on click or tap (no new tab)", async () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => undefined)));
    const { container } = render(<SourceChip source={{ ...bc, label: "BC production" }} />);
    const chip = screen.getByRole("button", { name: /Business Central, BC · Receipt/ });
    expect(chip).not.toHaveTextContent("production");
    expect(container.querySelector('a[target="_blank"]')).toBeNull();
    await userEvent.click(chip);
    expect(await screen.findByTestId("evidence-drawer")).toBeInTheDocument();
    await userEvent.keyboard("{Escape}");
    expect(screen.queryByTestId("evidence-drawer")).toBeNull();
    // focus returns to the chip
    expect(document.activeElement).toBe(chip);
  });

  it("is not a link when the source URL is unsafe, and opens nothing without a handle", () => {
    const { container } = render(<SourceChip source={{ ...bc, handle: "", open_url: "javascript:alert(1)" }} />);
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
    expect(container.innerHTML).not.toContain("javascript:");
  });

  it("shows the record fields on keyboard focus", async () => {
    render(<SourceChip source={bc} />);
    await userEvent.tab();
    expect(await screen.findByTestId("source-preview")).toHaveTextContent("Quantity received3,000");
  });
});

describe("ConflictCard", () => {
  it("shows both values, marks the trusted one and says why", () => {
    render(
      <ConflictCard
        conflict={{
          field: "quantity received",
          values: [
            { value: "3,000", source: bc, trusted: true, why: "BC is the system of record for receipts." },
            { value: "3,200", source: { ...bc, system: "Portal", label: "Order 1" }, trusted: false, why: "Copied nightly from BC." },
          ],
        }}
      />,
    );
    const card = screen.getByTestId("conflict-card");
    expect(card).toHaveTextContent("3,000");
    expect(card).toHaveTextContent("3,200");
    expect(within(card).getAllByText("Used")).toHaveLength(1);
    expect(card).toHaveTextContent("Systems disagree on quantity received");
    expect(card).toHaveTextContent("BC is the system of record for receipts.");
    expect(card).toHaveTextContent("Copied nightly from BC.");
  });

  it("reads a Sage order total as money and the table by its plain name", () => {
    const sage = { ...bc, system: "Portal" as const, handle: "api://portal.sage_oe_order_header/8041409", label: "Portal Oe order header" };
    render(<ConflictCard conflict={{ field: "total_amount", values: [{ value: "25113.600", source: sage, trusted: true, why: "" }, { value: "19881.6", source: { ...sage, handle: "api://portal.app_sales_order/x", label: "Portal Sales order" }, trusted: false, why: "" }] }} />);
    const card = screen.getByTestId("conflict-card");
    expect(card).toHaveTextContent("25,113.60");
    expect(card).toHaveTextContent("19,881.60");
    expect(card).not.toHaveTextContent(/Oe order header/i);
    expect(card).toHaveTextContent("Sage order");
  });

  it("never claims a trusted value when none is marked", () => {
    render(<ConflictCard conflict={{ field: "date", values: [{ value: "a", source: bc, trusted: false, why: "" }, { value: "b", source: bc, trusted: false, why: "" }] }} />);
    expect(screen.queryByText("Used")).toBeNull();
    expect(screen.getByTestId("conflict-card")).toHaveTextContent("Neither value is confirmed");
    expect(screen.getByTestId("conflict-card")).toHaveTextContent("Neither value is confirmed, so neither is used.");
  });

  it("shows dates as dates, never ISO, and leaves other text alone", () => {
    render(<ConflictCard conflict={{ field: "expected_receipt_date", values: [{ value: "2025-10-17", source: bc, trusted: true, why: "" }, { value: "pending", source: bc, trusted: false, why: "" }] }} />);
    const card = screen.getByTestId("conflict-card");
    expect(card).toHaveTextContent("17 Oct 2025");
    expect(card).not.toHaveTextContent("2025-10-17");
    expect(card).toHaveTextContent("pending");
  });

  it("hides false disagreements when every copy normalizes to the same displayed value", () => {
    const sage = { ...bc, system: "Sage" as const, handle: "api://sage.oe_order_header/1", label: "Sage order" };
    const portal = { ...bc, system: "Portal" as const, handle: "api://portal.app_sales_order/1", label: "Portal sales order" };
    const { container } = render(
      <ConflictCard
        conflict={{
          field: "total_amount",
          values: [
            { value: "25113.600", source: sage, trusted: true, why: "Most recently updated" },
            { value: "25,113.60", source: portal, trusted: false, why: "" },
          ],
        }}
      />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("deduplicates Sage Sage order labels and collapses dense statistical calibration prose behind details", () => {
    const sage = { ...bc, system: "Sage" as const, handle: "api://portal.sage_oe_order_header/8041409", label: "Sage order", as_of: "2026-10-30T10:00:00Z" };
    const portal = { ...bc, system: "Portal" as const, handle: "api://portal.app_sales_order/8041409", label: "Portal sales order" };
    render(
      <ConflictCard
        conflict={{
          field: "total_amount",
          values: [
            {
              value: "25113.60",
              source: sage,
              trusted: true,
              why: "measured against the posted invoices where the copies disagreed, the Portal's copy from Sage 5%, Sage 5% agreed over 88 samples",
            },
            { value: "19881.60", source: portal, trusted: false, why: "" },
          ],
        }}
      />,
    );
    const card = screen.getByTestId("conflict-card");
    expect(card).toHaveTextContent("Sage order");
    expect(card).not.toHaveTextContent(/Sage\s+Sage/i);
    expect(card).toHaveTextContent(/Using the newest copy \(updated 30 Oct/);
    expect(screen.getByTestId("conflict-why-detail")).toHaveTextContent("measured against the posted invoices");
  });
});

const answer: Answer = {
  answer_id: "a1",
  question: "why late",
  conversation_id: "c1",
  outcome: "answered",
  latency_ms: 900,
  access_label: null,
  direct_answer: "PO 1 is 3 days late.",
  facts: [{ text: "Due Oct 26.", sources: [bc], check: "value_matches_record" }],
  not_found: [{ what: "A new ship date", where_it_would_live: "supplier email" }],
  hidden: { count: 2, by_owner: [{ owner_or_team: "Finance", count: 2, named: true }] },
  conflicts: [],
  freshness: { as_of: "2026-10-29T11:00:00Z" },
};

describe("AnswerCard", () => {
  it("puts the direct answer first, then facts, not-found, hidden, freshness and feedback", () => {
    const turn: Turn = { id: "t", question: "q", phase: "done", streamed: "PO 1 is", answer };
    render(<AnswerCard turn={turn} />);
    const card = screen.getByTestId("answer-card");
    const order = ["direct-answer", "source-chip", "not-found", "hidden-notice", "freshness", "feedback"].map((id) =>
      card.innerHTML.indexOf(`data-testid="${id}"`),
    );
    expect(order.every((i) => i >= 0)).toBe(true);
    expect([...order].sort((a, b) => a - b)).toEqual(order);
    expect(card).toHaveAttribute("aria-busy", "false");
  });

  it("an answer that says a read failed offers the question again; one that read everything does not", async () => {
    const failed: Answer = {
      ...answer,
      outcome: "partial",
      direct_answer: "Purchase order 106001 lines and NOPE-1 could not be read.",
      not_found: [{ what: "NOPE-1 code lookup", where_it_would_live: "Tool execution failed." }],
    };
    const onRetry = vi.fn();
    const { unmount } = render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: failed }} onRetry={onRetry} />);
    await userEvent.click(within(screen.getByTestId("read-failed-retry")).getByRole("button", { name: "Try again" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
    unmount();
    // a failure said only in the not-found list is still a failed read
    const quiet: Answer = { ...answer, not_found: [{ what: "BC lookup", where_it_would_live: "timed out" }] };
    const second = render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: quiet }} onRetry={onRetry} />);
    expect(screen.getByTestId("read-failed-retry")).toBeInTheDocument();
    second.unmount();
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer }} onRetry={onRetry} />);
    expect(screen.queryByTestId("read-failed-retry")).toBeNull();
  });

  it("wraps long words and links inside the answer instead of widening a phone's page", () => {
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer }} />);
    const card = screen.getByTestId("answer-card");
    expect(card.className).toContain("[overflow-wrap:anywhere]");
    expect(card.className).toContain("min-w-0");
  });

  it("a question asked back lists no sources or checks and offers no save, only its replies and feedback", () => {
    const asked = {
      ...answer, outcome: "partial", direct_answer: "Which order do you mean?", facts: [], not_found: [], hidden: { count: 0 },
      freshness: {}, clarify: { question: "Which order do you mean?", free_text: true, options: [{ label: "SO-1", detail: null }] },
    } as unknown as Answer;
    render(<AnswerCard turn={{ id: "t", question: "is it shipped", phase: "done", streamed: "", answer: asked }} onClarify={vi.fn()} />);
    expect(screen.getByTestId("clarify")).toBeInTheDocument();
    expect(screen.queryByTestId("what-checked")).toBeNull();
    expect(screen.queryByRole("complementary", { name: "Sources and records" })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Save/ })).toBeNull();
    expect(screen.getByTestId("feedback")).toBeInTheDocument();
  });

  it("shows an Ask's drafts in full, an email's send only behind its preview, and nothing sent on render", async () => {
    const fetch = vi.fn(() => new Promise(() => undefined));
    vi.stubGlobal("fetch", fetch);
    const drafts: Answer["drafts"] = [
      { id: "ask:a1:0", kind: "email", title: "Late shipment", email_subject: "Late shipment", body: "Hello [supplier name],\nPlease confirm a ship date.", details: [], actions: [{ kind: "send_email", label: "Send email", outbound: true }], missing: ["Add the recipient's address before sending."], sent: false },
      { id: "ask:a1:1", kind: "payment", title: "Pay the freight invoice", email_subject: null, body: "What: Pay the freight invoice\nAmount: [amount]", details: [{ label: "What", value: "Pay the freight invoice" }, { label: "Amount", value: "[amount]" }], actions: [{ kind: "assign", label: "Assign", outbound: false }], missing: [], sent: false },
    ];
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: { ...answer, drafts } }} />);
    const shown = screen.getAllByTestId("ask-draft");
    expect(shown[0]).toHaveTextContent("Please confirm a ship date.");
    expect(within(shown[1]).getByTestId("ask-draft-details")).toHaveTextContent("Amount[amount]");
    // the send opens its preview first; no confirm is ever posted from rendering or opening it
    await userEvent.click(within(shown[0]).getByTestId("action-send_email"));
    // the preview dialog loads on first open, so its preview request follows a moment later
    const urls = () => fetch.mock.calls.map((c) => String((c as unknown[])[0]));
    await waitFor(() => expect(urls().some((u) => u.includes("/api/actions/preview"))).toBe(true));
    expect(urls().some((u) => u.includes("/api/actions/confirm"))).toBe(false);
  });

  it("renders markdown as text (never literal ** or list dashes), the lead first and the rest as facts", () => {
    const md = "PO 1 is a **Draft** in Business Central.\n\n**Portal copy:** says Complete.\n\n- **Pick-up email:** ready on 2 Sep\n- **Invoice:** not linked";
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: { ...answer, direct_answer: md } }} />);
    const card = screen.getByTestId("answer-card");
    expect(card).not.toHaveTextContent("**");
    expect(card).not.toHaveTextContent(/(^|\s)- \S/);
    const lead = screen.getByTestId("direct-answer");
    expect(lead).toHaveTextContent("PO 1 is a Draft in Business Central.");
    expect(within(lead).getByText("Draft").tagName).toBe("STRONG");
    const facts = screen.getByTestId("fact-list");
    expect(facts).toHaveTextContent("Pick-up email: ready on 2 Sep");
    expect(facts).toHaveTextContent("Invoice: not linked");
  });

  it("never leads with a field dump, labels a passage by its source and says money with its currency", () => {
    const mail: Source = { system: "Email", handle: "graph-mail://b/1", label: "Email message", fields: { "row.from": "ross@vendor.example" } };
    const a: Answer = {
      ...answer,
      direct_answer: "PO number: 106093\nStatus: Draft\nTotal cost: 9680",
      subjects: [{ object_id: "PurchaseOrder:9", type: "PurchaseOrder", label: "106093", open_url: "/object/PurchaseOrder/9" }],
      facts: [
        { text: "Currency (BC): USD", sources: [bc], check: "read_from_record" },
        { text: "Total cost: 9680", sources: [bc], check: "read_from_record" },
        { text: "Body text: next cheque run on October 25", sources: [mail], check: "read_from_record" },
      ],
    };
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: a }} />);
    const lead = screen.getByTestId("direct-answer");
    expect(lead).toHaveTextContent("PO 106093:");
    const card = screen.getByTestId("answer-card");
    expect(card).not.toHaveTextContent("Body text");
    expect(card).not.toHaveTextContent("(BC)");
    expect(card).toHaveTextContent("Email from ross@vendor.example: “next cheque run on October 25”");
    expect(card).toHaveTextContent("Total cost: $9,680.00 USD");
  });

  it("says each fact's amount in its own record's currency, never another fact's (WEB-028)", () => {
    const cadPo: Source = { system: "BC", handle: "bc://po/1", label: "PO", fields: { currencyCode: "CAD" } };
    const usdPo: Source = { system: "BC", handle: "bc://po/2", label: "PO", fields: { currencyCode: "usd" } };
    const named: Source = { system: "BC", handle: "bc://po/3", label: "PO", fields: {} };
    const bare: Source = { system: "BC", handle: "bc://po/4", label: "PO", fields: {} };
    const both: Source = { system: "BC", handle: "bc://po/5", label: "PO", fields: { currency: "CAD", "row.currency_code": "USD" } };
    const facts: Fact[] = [
      { text: "Total cost: 100", sources: [usdPo], check: "read_from_record" },
      { text: "Total cost: 250", sources: [cadPo], check: "read_from_record" },
      { text: "Currency: EUR", sources: [named], check: "read_from_record" },
      { text: "Total cost: 40", sources: [named], check: "read_from_record" },
      { text: "Total cost: 75", sources: [bare], check: "read_from_record" },
      { text: "Total cost: 9", sources: [both], check: "read_from_record" },
    ];
    render(<FactList facts={facts} />);
    const items = within(screen.getByTestId("fact-list")).getAllByRole("listitem").map((li) => li.textContent ?? "");
    expect(items[0]).toContain("Total cost: $100.00 USD");
    expect(items[1]).toContain("Total cost: $250.00 CAD");
    expect(items[3]).toContain("Total cost: €40.00 EUR");
    // no currency of its own record: shown as written, never in a neighbour's currency
    expect(items[4]).toContain("Total cost: 75");
    expect(items[4]).not.toMatch(/CAD|USD|EUR/);
    expect(items[5]).toContain("Total cost: 9");
    expect(items[5]).not.toMatch(/CAD|USD/);
  });

  it("says the data's age when a source is stale even if it was read today, and stays quiet when nothing is behind", () => {
    const today = new Date().toISOString();
    const mk = (stale: boolean) => ({ as_of: today, sources: [{ system: "BC" as const, as_of: today, age_seconds: 60, stale }] });
    const { unmount } = render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: { ...answer, freshness: mk(true) } }} />);
    expect(screen.getByTestId("freshness")).toHaveTextContent(/^Data as of/);
    unmount();
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: { ...answer, freshness: mk(false) } }} />);
    expect(screen.getByTestId("freshness")).not.toHaveTextContent(/Data as of/);
  });

  it("shows data age as one grey line: no capture states, no amber unless a used source is over a week old", () => {
    const fresh = {
      as_of: "2026-10-29T10:34:00Z",
      sources: [
        { system: "BC" as const, as_of: "2026-10-31T23:51:00Z", age_seconds: 80000, stale: false, capture: "complete" as const },
        { system: "Email" as const, as_of: "2026-10-30T15:11:00Z", age_seconds: 200000, stale: true, capture: "partial" as const },
        { system: "MC" as const, as_of: "2026-10-01T00:00:00Z", age_seconds: 2700000, stale: true, capture: "failed" as const },
      ],
    };
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: { ...answer, freshness: fresh } }} />);
    const f = screen.getByTestId("freshness");
    expect(f).toHaveTextContent(/^Data as of 29 Oct/);
    expect(f).not.toHaveTextContent(/Out of date|capture|continuing/i);
    expect(screen.queryByTestId("freshness-old")).toBeNull();
    // the systems list names only the systems the answer used, never one it did not touch
    expect(screen.getByTestId("checked-list")).toHaveTextContent("Business Central");
    expect(screen.getByTestId("checked-list")).not.toHaveTextContent("Mission Control");
  });

  it("states the data cut-off and names each source read over a day before it", () => {
    const cut = {
      as_of: "2026-11-01T22:40:07Z",
      sources: [
        { system: "BC" as const, as_of: "2026-11-01T22:40:07Z", age_seconds: 70000, stale: false },
        { system: "Portal" as const, as_of: "2026-11-01T21:42:45Z", age_seconds: 74000, stale: false },
        { system: "Email" as const, as_of: "2026-10-30T15:11:10Z", age_seconds: 270000, stale: true },
        { system: "Teams" as const, as_of: "2026-10-30T14:18:31Z", age_seconds: 317000, stale: true },
      ],
    };
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: { ...answer, freshness: cut } }} />);
    expect(screen.getByTestId("freshness")).toHaveTextContent(/^Data as of 1 Nov/);
    expect(screen.getByTestId("freshness-behind")).toHaveTextContent("some records last read: Teams and Email 30 Oct");
    expect(screen.getByTestId("freshness-behind")).not.toHaveTextContent("Portal");
    // the stalest part's read is never said as where the source's data ends
    expect(screen.getByTestId("freshness")).not.toHaveTextContent(/\bto 30 Oct/);
  });

  it("warns when search cannot find records captured after its index", () => {
    const lagging = {
      as_of: "2026-11-05T06:51:00Z",
      sources: [
        { system: "Email" as const, as_of: "2026-11-05T06:51:00Z", searchable_to: "2026-10-29T15:16:00Z", stale: false },
        { system: "Teams" as const, as_of: "2026-11-04T22:00:00Z", searchable_to: "2026-10-28T15:00:00Z", stale: false },
        { system: "File" as const, as_of: "2026-11-04T10:00:00Z", searchable_to: "2026-11-04T09:00:00Z", stale: false },
      ],
    };
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: { ...answer, freshness: lagging } }} />);
    const lag = screen.getByTestId("freshness-search-lag");
    expect(lag).toHaveTextContent("searchable text: Teams to 28 Oct, Email to 29 Oct");
    expect(lag).not.toHaveTextContent("File");
  });

  it("never repeats the full-read label on a card: the page says it once", () => {
    const full = { ...answer, access_label: "Viewing with full-read access" };
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: full }} />);
    expect(screen.queryByTestId("access-label")).toBeNull();
    expect(screen.getByTestId("answer-card")).not.toHaveTextContent("full-read");
  });

  it("says the assistant is unavailable, not that nothing was found", () => {
    const down = {
      ...answer,
      outcome: "partial" as const,
      direct_answer: "The assistant is unavailable right now (its usage limit has been reached). Here is what the records show.",
      assistant_unavailable: "its usage limit has been reached",
    };
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: down }} />);
    expect(screen.getByTestId("outcome-badge")).toHaveTextContent("Assistant unavailable");
    expect(screen.getByTestId("outcome-badge")).not.toHaveTextContent("Not found");
    expect(screen.getByTestId("direct-answer")).not.toHaveTextContent(/couldn't find/);
  });

  it("offers business records only when a number matches several", async () => {
    const pick = vi.fn();
    render(
      <AnswerCard
        turn={{
          id: "t",
          question: "po 106093 status",
          phase: "done",
          streamed: "",
          understanding: {
            intent: "status",
            entities: [
              {
                text: "106093",
                resolved: null,
                ambiguous: true,
                candidates: [
                  { object_id: "PurchaseOrder:x", type: "PurchaseOrder", label: "106093", score: null },
                  { object_id: "BcEntityMapping:y", type: "BcEntityMapping", label: "106093", score: null },
                ],
              },
            ],
            time_frame: null,
            rewrites: [],
          },
        }}
        onPick={pick}
      />,
    );
    expect(screen.queryByTestId("did-you-mean")).toBeNull();
    expect(screen.getByTestId("answer-card")).not.toHaveTextContent(/entity mapping/i);
  });

  it("lists the plain-words steps and shows the verdict before the answer streams", () => {
    render(
      <AnswerCard
        turn={{ id: "t", question: "q", phase: "thinking", streamed: "", steps: ["Reading your question", "Finding PO 90412", "Checking supplier confirmations in mail"], verdict: "PO 90412 is 12 days late." }}
      />,
    );
    const progress = screen.getByTestId("progress");
    expect(progress).toHaveTextContent("Finding PO 90412");
    expect(progress).toHaveTextContent("Checking supplier confirmations in mail");
    expect(screen.getByTestId("verdict")).toHaveTextContent("PO 90412 is 12 days late.");
  });

  it("says a refusal as itself: no 'didn't finish' before it and no Try again that cannot help", () => {
    const refusal = "You don't have access to this. Ask the owner or your team lead if you need it.";
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "error", streamed: "", steps: [], error: refusal }} onRetry={() => undefined} />);
    const card = screen.getByTestId("answer-card");
    expect(card).toHaveTextContent(refusal);
    expect(card).not.toHaveTextContent("didn't finish");
    expect(screen.queryByRole("button", { name: /Try again/ })).toBeNull();
  });

  it("says a withheld saved answer's own reason with one Ask it again, never 'didn't finish'", () => {
    const why = "A result this answer read can no longer be read with your access.";
    const asked: string[] = [];
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "error", streamed: "", steps: [], error: why, notice: "withheld" }} onRetry={() => asked.push("again")} />);
    const card = screen.getByTestId("answer-card");
    expect(card).toHaveTextContent(why);
    expect(card).not.toHaveTextContent("didn't finish");
    expect(screen.queryByRole("button", { name: /Try again/ })).toBeNull();
    screen.getByRole("button", { name: "Ask it again" }).click();
    expect(asked).toEqual(["again"]);
  });

  it("marks the early verdict as not confirmed when the answer errors or is stopped", () => {
    for (const error of ["The Workbench server failed on this request. Try again.", "Stopped."]) {
      const { unmount } = render(<AnswerCard turn={{ id: "t", question: "q", phase: "error", streamed: "", steps: [], verdict: "PO 90412 is 12 days late.", error, ...(error === "Stopped." ? { stopped: true } : {}) }} />);
      const shown = screen.getByTestId("direct-answer");
      expect(shown).toHaveTextContent(/^Early reading, not confirmed/);
      expect(shown).toHaveTextContent("PO 90412 is 12 days late.");
      expect(shown).toHaveClass("text-muted");
      expect(screen.getByTestId("answer-card")).toHaveTextContent(error.startsWith("Stopped") ? "Stopped." : "This answer didn't finish.");
      unmount();
    }
    // while it is still being worked out, and once it lands, the line carries no such mark
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "thinking", streamed: "", steps: [], verdict: "PO 90412 is 12 days late." }} />);
    expect(screen.queryByTestId("early-reading")).toBeNull();
  });

  it("shows streamed text with a busy state before the answer lands", () => {
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "streaming", streamed: "PO 1 is", status: "Checking mail" }} />);
    expect(screen.getByTestId("direct-answer")).toHaveTextContent("PO 1 is");
    expect(screen.getByTestId("answer-card")).toHaveAttribute("aria-busy", "true");
    expect(screen.queryByTestId("feedback")).toBeNull();
  });

  it("offers each candidate of an ambiguous entity", async () => {
    const pick = vi.fn();
    render(
      <AnswerCard
        onPick={pick}
        turn={{
          id: "t",
          question: "5280",
          phase: "done",
          streamed: "",
          understanding: {
            intent: "status",
            time_frame: null,
            entities: [
              {
                text: "5280",
                resolved: null,
                ambiguous: true,
                candidates: [
                  { object_id: "PurchaseOrder:5280", type: "PurchaseOrder", label: "5280", score: 0.9 },
                  { object_id: "SalesOrder:5280", type: "SalesOrder", label: "5280", score: 0.9 },
                ],
              },
            ],
          },
        }}
      />,
    );
    await userEvent.click(screen.getByRole("button", { name: /5280.*Customer order/ }));
    expect(pick).toHaveBeenCalledWith(expect.objectContaining({ object_id: "SalesOrder:5280" }));
  });
});

describe("AnswerCard payload parts", () => {
  it("marks only checked facts as checked, offers did-you-mean picks and links the subjects", async () => {
    const pick = vi.fn();
    render(
      <AnswerCard
        onPick={pick}
        turn={{
          id: "t",
          question: "q",
          phase: "done",
          streamed: "",
          answer: {
            ...answer,
            outcome: "partial",
            facts: [
              { text: "Checked fact.", sources: [bc], check: "value_matches_record" },
              { text: "Unchecked fact.", sources: [bc] },
            ],
            did_you_mean: [{ object_id: "Customer:a", type: "Customer", label: "Glow Botanicals", open_url: "/object/Customer/Customer%3Aa" }],
            subjects: [{ object_id: "PurchaseOrder:1", type: "PurchaseOrder", label: "PO 1", open_url: "javascript:alert(1)" }],
          },
        }}
      />,
    );
    expect(screen.getByTestId("outcome-badge")).toHaveTextContent("Partly answered");
    // no tick on every line: only an unconfirmed fact says so, in words
    expect(screen.getAllByText(/\(not confirmed\)/)).toHaveLength(1);
    expect(screen.getByTestId("fact-list").children[1]).toHaveTextContent("Unchecked fact. (not confirmed)");
    // a partial answer opens "What's missing"
    expect(screen.getByTestId("whats-missing")).toHaveAttribute("open");
    await userEvent.click(screen.getByRole("button", { name: /Glow Botanicals.*Customer/ }));
    expect(pick).toHaveBeenCalledWith({ object_id: "Customer:a", type: "Customer", label: "Glow Botanicals" });
    // An unsafe open_url falls back to the app's own object route.
    expect(screen.getByTestId("subject-link")).toHaveAttribute("href", "/object/PurchaseOrder/PurchaseOrder%3A1");
  });
});

describe("AnswerCard: a question that needs a pick, and a stale read", () => {
  it("shows one list of choices in readable words and says to pick one, never 'partly answered'", async () => {
    const pick = vi.fn();
    render(
      <AnswerCard
        onPick={pick}
        turn={{
          id: "t",
          question: "po 100109 - did they confirm?",
          phase: "done",
          streamed: "",
          understanding: {
            intent: "status",
            time_frame: null,
            entities: [{ text: "100109", resolved: null, ambiguous: true, candidates: [
              { object_id: "PurchaseOrder:a", type: "PurchaseOrder", label: "100109", score: 0.9 },
              { object_id: "PurchaseOrder:b", type: "PurchaseOrder", label: "100109", score: 0.9 },
            ] }],
          },
          answer: {
            ...answer,
            outcome: "partial",
            facts: [],
            direct_answer: "100109 names 2 different records that share the number. Which did you mean?",
            did_you_mean: [
              { object_id: "PurchaseOrder:a", type: "PurchaseOrder", label: "100109 in Business Central (Acme Ltd, order date 2099-07-14, po number PO100109)", open_url: "/object/PurchaseOrder/a" },
              { object_id: "PurchaseOrder:b", type: "PurchaseOrder", label: "100109 in the Portal (Other Co, order date 2099-09-30, fm po number PO5174)", open_url: "/object/PurchaseOrder/b" },
            ],
          },
        }}
      />,
    );
    expect(screen.getAllByTestId("did-you-mean")).toHaveLength(1);
    expect(screen.getByTestId("outcome-badge")).toHaveTextContent("Pick one to get the answer");
    const choice = screen.getByRole("button", { name: /Acme Ltd/ });
    expect(choice).toHaveTextContent("100109 in Business Central (Acme Ltd, order date 14 Jul 2099, PO100109)");
    expect(screen.getByRole("button", { name: /Other Co/ })).toHaveTextContent("Portal PO5174");
    expect(screen.getByTestId("did-you-mean")).not.toHaveTextContent(/2099-07-14|po number/);
    await userEvent.click(choice);
    expect(pick).toHaveBeenCalledWith(expect.objectContaining({ object_id: "PurchaseOrder:a" }));
  });

  it("says a stale source as data that may be out of date, never as 'isn't on record'", () => {
    render(
      <AnswerCard
        turn={{
          id: "t",
          question: "q",
          phase: "done",
          streamed: "",
          answer: { ...answer, outcome: "partial", not_found: [{ what: "the Portal", where_it_would_live: "stale source" }] },
        }}
      />,
    );
    expect(screen.getByTestId("outcome-badge")).toHaveTextContent("Partly answered: Portal data is out of date");
    expect(screen.getByTestId("outcome-badge")).not.toHaveTextContent("isn't on record");
  });
});

describe("Feedback", () => {
  it("posts a thumbs-down with reasons and note to /api/feedback", async () => {
    const f = vi.fn(async () => new Response(JSON.stringify({ ok: true, feedback_id: "f1", stored_in: ["feedback_log"] }), { status: 200 }));
    vi.stubGlobal("fetch", f);
    render(<AnswerCard turn={{ id: "t", question: "why late", phase: "done", streamed: "", answer }} />);
    await userEvent.click(screen.getByRole("button", { name: "No, something was wrong" }));
    expect(screen.getByRole("button", { name: "Submit feedback" })).toBeDisabled();
    await userEvent.click(screen.getByRole("button", { name: "Wrong number" }));
    await userEvent.type(screen.getByLabelText("What was wrong, or what did you expect?"), "qty is 3,000");
    await userEvent.click(within(screen.getByTestId("feedback-claims")).getAllByRole("checkbox")[0]);
    await userEvent.type(screen.getByLabelText(/The right answer is/), "3,000");
    await userEvent.click(screen.getByRole("button", { name: "Submit feedback" }));
    expect(await screen.findByTestId("feedback-thanks")).toBeInTheDocument();
    const [url, init] = f.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("/api/feedback");
    expect(JSON.parse(init.body as string)).toEqual({
      answer_id: "a1",
      rating: -1,
      note: "[Wrong number] qty is 3,000",
      claims: [0],
      expected: "3,000",
      page: "/",
      app_version: "0.1.0",
    });
  });

  it("keeps the form and shows a plain error when sending fails", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response('{"detail":"Traceback (most recent call last)"}', { status: 500 })));
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer }} />);
    await userEvent.click(screen.getByRole("button", { name: "Yes, this answer was right" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("The Workbench server failed on this request");
    expect(alert).not.toHaveTextContent("Traceback");
  });
});

describe("optional and unknown hidden counts", () => {
  it("says some items may be hidden when no count may be given, and never shows a number", () => {
    render(<HiddenNotice hidden={{ count: null, by_owner: [{ owner_or_team: "Finance", count: 2, named: true }] }} />);
    const n = screen.getByTestId("hidden-notice");
    expect(n).toHaveTextContent("Some items may be hidden from you");
    expect(n).toHaveTextContent("Ask Finance if you need them.");
    expect(n.textContent).not.toMatch(/\b0\b|null|undefined/);
  });

  it("counts the unnamed private bucket but names nobody to ask for it", () => {
    render(<HiddenNotice hidden={{ count: 3, by_owner: [{ owner_or_team: "Other people's mail, chats and files", count: 3, named: false }] }} />);
    const n = screen.getByTestId("hidden-notice");
    expect(n).toHaveTextContent("3 more items match");
    expect(n).toHaveTextContent("They are in other people's private mail, chats or files.");
    expect(n).not.toHaveTextContent("Ask");
  });

  it("lists named owners to ask and the private items separately", () => {
    render(
      <HiddenNotice
        hidden={{
          count: 4,
          by_owner: [
            { owner_or_team: "Purchasing", count: 3, named: true },
            { owner_or_team: "private", count: 1, named: false },
          ],
        }}
      />,
    );
    const n = screen.getByTestId("hidden-notice");
    expect(n).toHaveTextContent("Ask Purchasing if you need them.");
    expect(n).toHaveTextContent("1 item is in other people's private mail, chats or files.");
  });

  it("shows nothing when the payload carries no hidden field", () => {
    const { container } = render(<HiddenNotice hidden={undefined} />);
    expect(container).toBeEmptyDOMElement();
  });
});

describe("server states on the ask stream", () => {
  it("shows busy as a calm banner with retry, and ask-switched-off without retry", () => {
    const retry = vi.fn();
    const { rerender } = render(
      <AnswerCard onRetry={retry} turn={{ id: "t", question: "q", phase: "error", streamed: "", error: "The Workbench is answering several questions right now. Try again in a minute.", notice: "busy" }} />,
    );
    expect(screen.getByTestId("server-notice")).toHaveTextContent("answering several questions");
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
    rerender(<AnswerCard onRetry={retry} turn={{ id: "t", question: "q", phase: "error", streamed: "", error: "Asking questions isn't switched on", notice: "off" }} />);
    expect(screen.getByTestId("server-notice")).toHaveTextContent("isn't switched on");
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
  });

  it("shows interrupted restart error verbatim with a 1-click Resend button", async () => {
    const retry = vi.fn();
    const msg = "This answer was interrupted (the app restarted while it was running) — please resend your question.";
    render(
      <AnswerCard
        onRetry={retry}
        turn={{ id: "t_int", question: "Summarize open POs", phase: "error", streamed: "", error: msg, retryLabel: "Resend" }}
      />,
    );
    expect(screen.getByRole("alert")).toHaveTextContent(msg);
    expect(screen.getByRole("alert").textContent).not.toContain("This answer didn't finish.");
    await userEvent.click(screen.getByRole("button", { name: "Resend" }));
    expect(retry).toHaveBeenCalledTimes(1);
  });
});

describe("object page with optional sections absent", () => {
  it("omits the people and hidden sections instead of showing empty boxes or 0", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(
          JSON.stringify({
            object_id: "PurchaseOrder:1",
            type: "PurchaseOrder",
            label: "PO 1",
            summary: "Supplier X",
            status: { state: "open", text: "Open", sources: [] },
            freshness: { as_of: "2026-10-29T11:00:00Z" },
          }),
          { status: 200 },
        ),
      ),
    );
    render(<ObjectView type="PurchaseOrder" id="PurchaseOrder:1" />);
    expect(await screen.findByTestId("object-title")).toHaveTextContent("PO 1");
    expect(screen.queryByTestId("people")).toBeNull();
    expect(screen.queryByTestId("hidden-notice")).toBeNull();
    expect(screen.queryByTestId("late-lines")).toBeNull();
    expect(document.body.textContent).not.toMatch(/\b0 (more )?items?\b/);
    // its "Ask about this" sits at the foot of the record's own column, beside the details panel, never in it
    const ask = screen.getByTestId("record-ask");
    expect(ask.closest("aside")).toBeNull();
    expect(ask.parentElement!.contains(screen.getByTestId("object-title"))).toBe(true);
  });
});

describe("a long list, a repeated pick and a page read in two steps", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    sessionStorage.clear();
  });

  it("says '12 of 34 shown' with a show-all link, and offers the last pick first", async () => {
    const two = [
      { object_id: "Customer:b", type: "Customer", label: "Diversified (C01100)", open_url: "/object/Customer/b" },
      { object_id: "Customer:a", type: "Customer", label: "Diversified (DIVE11)", open_url: "/object/Customer/a" },
    ];
    const facts = Array.from({ length: 12 }, (_, i) => ({ text: `PO ${i}: late.`, sources: [] }));
    const late = { ...answer, facts, list_total: 34, did_you_mean: two };
    const pick = vi.fn();
    const { unmount } = render(<AnswerCard onPick={pick} turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: late }} />);
    expect(screen.getByTestId("show-all")).toHaveTextContent("12 of 34 shown. Show all");
    expect(screen.getByTestId("show-all")).toHaveAttribute("href", "/?show=late");
    await userEvent.click(screen.getByRole("button", { name: /DIVE11/ }));
    expect(pick).toHaveBeenCalledWith({ object_id: "Customer:a", type: "Customer", label: "Diversified (DIVE11)" });
    unmount();
    render(<AnswerCard onPick={pick} turn={{ id: "t2", question: "q", phase: "done", streamed: "", answer: late }} />);
    const buttons = within(screen.getByTestId("did-you-mean")).getAllByRole("button");
    expect(buttons[0]).toHaveTextContent("DIVE11");
    expect(buttons[0]).toHaveTextContent("last picked");
  });

  it("asks for no section when the quick read comes back whole", async () => {
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        calls.push(String(url));
        const whole = {
          object_id: "PurchaseOrder:1", type: "PurchaseOrder", label: "PO 1", summary: "Supplier X",
          status: { state: "open", text: "Open", sources: [] }, freshness: { as_of: "2026-10-29T11:00:00Z" }, complete: true,
        };
        // the page is kept whole: the core read answers it (no core flag) before the quick read
        if (String(url).includes("core=1")) return new Response(JSON.stringify(whole), { status: 200 });
        if (String(url).includes("quick=1")) {
          await new Promise((r) => setTimeout(r, 30));
          return new Response(JSON.stringify(whole), { status: 200 });
        }
        return new Response(JSON.stringify({ status: "read", items: [], cards: {} }), { status: 200 });
      }),
    );
    render(<ObjectView type="PurchaseOrder" id="PurchaseOrder:1" />);
    expect(await screen.findByTestId("object-title")).toHaveTextContent("PO 1");
    await waitFor(() => expect(calls.filter((u) => u.includes("quick=1") && !u.includes("core=1"))).toHaveLength(1));
    await new Promise((r) => setTimeout(r, 60));
    expect(calls.filter((u) => u.includes("core=1"))).toHaveLength(1);
    expect(calls.filter((u) => u.startsWith("/api/object-section/"))).toEqual([]);
    expect(screen.queryByTestId("checking")).toBeNull();
  });

  it("paints the quick read first, a skeleton per slow section, and merges each section as it lands", async () => {
    const base = {
      object_id: "PurchaseOrder:1", type: "PurchaseOrder", label: "PO 1", summary: "Supplier X",
      status: { state: "open", text: "Open", sources: [] }, freshness: { as_of: "2026-10-29T11:00:00Z" },
    };
    const held: Record<string, (r: Response) => void> = {};
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        calls.push(String(url));
        if (String(url).includes("quick=1")) return new Response(JSON.stringify({ ...base, complete: false }), { status: 200 });
        const name = /object-section\/([a-z_]+)\//.exec(String(url))?.[1] ?? "?";
        return new Promise<Response>((r) => (held[name] = r));
      }),
    );
    render(<ObjectView type="PurchaseOrder" id="1" />);
    expect(await screen.findByTestId("object-title")).toHaveTextContent("PO 1");
    expect(screen.getByTestId("checking")).toHaveTextContent("late lines, people, landed cost and evidence");
    for (const name of ["late", "people", "landed_cost", "trail"]) expect(screen.getAllByTestId(`section-loading-${name}`).length).toBeGreaterThan(0);
    // each section is its own call, for the record the quick read resolved
    expect(calls.filter((u) => u.startsWith("/api/object-section/")).sort()).toEqual(
      ["landed_cost", "late", "people", "trail"].map((n) => `/api/object-section/${n}/PurchaseOrder/PurchaseOrder%3A1`),
    );
    const section = (name: string, extra: object) => new Response(JSON.stringify({ object_id: "PurchaseOrder:1", section: name, applies: true, late_lines: [], ...extra }), { status: 200 });
    held.people(section("people", { people: [{ name: "Dana Ortiz", role: "buyer", sources: [] }] }));
    expect(await screen.findByTestId("people")).toHaveTextContent("Dana Ortiz");
    expect(screen.queryByTestId("section-loading-people")).toBeNull();
    expect(screen.getByTestId("checking")).toHaveTextContent("late lines, landed cost and evidence");
    held.late(section("late", { status: { state: "late", text: "Late by 3 days", sources: [] } }));
    held.landed_cost(section("landed_cost", { landed_cost: null }));
    held.trail(new Response(JSON.stringify({ code: "not_found", message: "" }), { status: 404 }));
    expect(await screen.findByTestId("checks-failed")).toHaveTextContent("Couldn't load evidence");
    expect(screen.queryByTestId("checking")).toBeNull();
    expect(document.querySelector("[data-testid^='section-loading-']")).toBeNull();
  });
});

describe("AnswerCard: the analyst's shape", () => {
  const mail: Source = { system: "Email", handle: "graph-mail://m/1", label: "Email message", open_url: null };
  const shaped: Answer = {
    ...answer,
    outcome: "partial",
    direct_answer: [
      "Yes — PO 106001 is late by 129 days.",
      "- Expected receipt date: 2026-06-25.",
      "- The supplier promised a new date in mail.",
      "- Ordered 2,400 kg.",
      "What I couldn't confirm: the supplier's new ship date.",
    ].join("\n"),
    facts: [
      { text: "Ordered quantity: 2400 kg", sources: [bc], check: "value_matches_record" },
      { text: "Expected receipt date: 2026-06-25", sources: [{ ...bc, handle: "bc://po/106001", label: "PO 106001" }], check: "value_matches_record" },
      { text: "Payment terms: NET30", sources: [mail], check: "lead" },
    ],
    not_found: [{ what: "Supplier new ship date", where_it_would_live: "supplier email" }],
    follow_ups: ["Who should I chase about PO 106001?", "What changed on PO 106001 recently?"],
  };

  it("leads with the verdict, gives each bullet its own fact's evidence, says what's missing once and asks the follow-ups", async () => {
    const onAsk = vi.fn();
    render(<AnswerCard turn={{ id: "t", question: "is po 106001 late", phase: "done", streamed: "", answer: shaped }} onAsk={onAsk} />);
    expect(screen.getByTestId("direct-answer")).toHaveTextContent(/^Yes — PO 106001 is late by 129 days\.$/);
    const bullets = screen.getAllByTestId("answer-bullet");
    expect(bullets).toHaveLength(3);
    // a bullet stating a gated fact's claim carries that fact's chip; one restating none,
    // or a fact in other words ("Ordered 2,400 kg" for "Ordered quantity: 2400 kg"),
    // carries none (WEB-027: no guessed citation)
    expect(within(bullets[0]).getAllByTestId("source-chip")).toHaveLength(1);
    expect(within(bullets[1]).queryAllByTestId("source-chip")).toHaveLength(0);
    expect(within(bullets[2]).queryAllByTestId("source-chip")).toHaveLength(0);
    // a fact no bullet restates is still listed, with its chip and its "not confirmed"
    const list = screen.getByTestId("fact-list");
    expect(list).toHaveTextContent("Payment terms: NET30 (not confirmed)");
    // and so is the fact a bullet only paraphrased: its chips stay on its own claim
    expect(list).toHaveTextContent(/Ordered quantity: 2,?400 kg/);
    expect(list.querySelectorAll("li")).toHaveLength(5);
    // the missing line is the answer's own, said once, never glued to a bullet
    const missing = screen.getByTestId("could-not-confirm");
    expect(missing).toHaveTextContent("Not found: The supplier's new ship date.");
    expect(bullets[2]).not.toHaveTextContent("confirm");
    const asks = within(screen.getByTestId("follow-ups")).getAllByRole("button");
    expect(asks.map((b) => b.textContent)).toEqual(shaped.follow_ups);
    await userEvent.click(asks[1]);
    expect(onAsk).toHaveBeenCalledWith("What changed on PO 106001 recently?");
  });

  it("has no missing line when nothing is missing, composes one from the gaps when the text has none, and no chips without follow-ups", () => {
    const full: Answer = { ...shaped, outcome: "answered", direct_answer: "Yes — PO 106001 is late.\n- Ordered 2,400 kg.", not_found: [], follow_ups: [] };
    const { unmount } = render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: full }} />);
    expect(screen.queryByTestId("could-not-confirm")).toBeNull();
    expect(screen.queryByTestId("follow-ups")).toBeNull();
    unmount();
    const gapsOnly: Answer = { ...full, outcome: "partial", direct_answer: "PO 106001 is open.\n\nWhat I couldn't confirm from a source you can open is listed below.", not_found: shaped.not_found };
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: gapsOnly }} />);
    expect(screen.getByTestId("could-not-confirm")).toHaveTextContent("Not found: Supplier new ship date.");
    expect(screen.getByTestId("answer-card")).not.toHaveTextContent("is listed below");
  });

  it("a bullet never borrows the evidence of a fact whose figure it does not write", () => {
    const facts = shaped.facts!;
    expect(bulletFact("Payment terms are not on the PO.", facts, new Set())).toBeNull();
    expect(bulletFact("Payment terms NET30.", facts, new Set())).toBe(2);
    expect(bulletFact("**Payment terms**: net30", facts, new Set())).toBe(2);
    // each fact lends its chips once
    expect(bulletFact("Payment terms NET30.", facts, new Set([2]))).toBeNull();
  });

  it("the same figures never lend another property's or record's evidence (WEB-027)", () => {
    const src = (h: string): Source => ({ ...bc, handle: h, label: h });
    const qty: Fact = { text: "PO123 quantity: 12", sources: [src("bc://po/123/qty")], check: "passed" };
    const late: Fact = { text: "PO123: 12 days late", sources: [src("bc://po/123/late")], check: "passed" };
    const price: Fact = { text: "PO123 unit price: 12", sources: [src("bc://po/123/price")], check: "passed" };
    const other: Fact = { text: "PO124 quantity: 12", sources: [src("bc://po/124/qty")], check: "passed" };
    const due: Fact = { text: "PO123 due: 2026-12-12", sources: [src("bc://po/123/due")], check: "passed" };
    const facts = [qty, price, late, other, due];
    // a bullet that states a fact's claim exactly cites that fact, and only that one
    expect(bulletFact("PO123: 12 days late.", facts, new Set())).toBe(2);
    expect(bulletFact("PO 123 quantity 12", facts, new Set())).toBe(0);
    expect(bulletFact("PO123 unit price: 12.", facts, new Set())).toBe(1);
    expect(bulletFact("PO124 quantity: 12", facts, new Set())).toBe(3);
    expect(bulletFact("PO123 due 2026-12-12.", facts, new Set())).toBe(4);
    // the same figures across quantity, price, lateness, date and another record, said in
    // other words: no fact's sources are borrowed, the right one included (no guess)
    for (const said of ["PO123 is 12 days late.", "PO123 ordered quantity is 12.", "PO123 costs 12 per unit (price).",
      "PO124 has 12 in quantity.", "PO123 quantity 12 is 12 days late", "PO123: 12.", "12", "PO125 quantity: 12",
      "PO123 quantity: 120", "PO123 due: 2026-12-13", "PO123 due: 12 December"]) {
      expect(bulletFact(said, facts, new Set())).toBeNull();
    }
    // a sign, comparator, bracket or currency is part of the claim
    const fig = (text: string, h: string): Fact => ({ text, sources: [src(h)], check: "passed" });
    const money = [fig("Balance is 1,200 USD", "a"), fig("1,200", "b"), fig("-5 units", "c"), fig("5 days", "d"), fig("100", "e")];
    for (const said of ["Balance is -1,200 USD", "(1,200)", "+5 units", "> 5 days", "€100"]) {
      expect(bulletFact(said, money, new Set())).toBeNull();
    }
    expect(bulletFact("(1,200)", [fig("-1,200", "f")], new Set())).toBe(0);
    expect(bulletFact("Balance is 1,200 USD.", money, new Set())).toBe(0);
    // two facts with the same claim: neither lends its chips
    expect(bulletFact("PO123 quantity 12.", [qty, { ...qty, sources: [src("bc://po/123/dup")] }], new Set())).toBeNull();
  });

  it("shows the general part in its own labelled section: no chip, no fact line, and the cited fact keeps its line", () => {
    // "Is PO 4501 confirmed by the supplier, and how should I chase it?"
    const heading = "General knowledge (not from PLX records)";
    const fact: Fact = { text: "PO 4501 has no supplier confirmation.", sources: [{ ...bc, handle: "bc://po/4501", label: "PO 4501" }], check: "passed" };
    const mixed: Answer = {
      ...answer,
      outcome: "answered",
      direct_answer: [
        "PO 4501 has no supplier confirmation yet.",
        "",
        heading,
        "- If PO 4501 is not confirmed, the supplier should be chased by phone.",
        "- Ask for a written confirmation with a ship date.",
        "- Escalate after a week.",
        "- Keep a note of each call.",
        "- Copy the buyer.",
        "- Check the PO terms.",
      ].join("\n"),
      facts: [fact, { text: "Ordered quantity: 2400 kg", sources: [bc], check: "value_matches_record" }, { text: "Expected receipt date: 2026-06-25", sources: [bc], check: "value_matches_record" }, { text: "Payment terms: NET30", sources: [mail], check: "lead" }, { text: "Buyer: Ana", sources: [bc], check: "passed" }],
      not_found: [],
      follow_ups: [],
    };
    render(<AnswerCard turn={{ id: "t", question: "Is PO 4501 confirmed by the supplier, and how should I chase it?", phase: "done", streamed: "", answer: mixed }} />);
    const general = screen.getByTestId("general-part");
    expect(within(general).getByRole("heading")).toHaveTextContent(heading);
    expect(general).toHaveTextContent("chased by phone");
    expect(within(general).queryAllByTestId("source-chip")).toHaveLength(0);
    expect(screen.queryAllByTestId("answer-bullet")).toHaveLength(0);
    const list = screen.getByTestId("fact-list");
    expect(list).not.toHaveTextContent("chased by phone");
    expect(list).toHaveTextContent("PO 4501 has no supplier confirmation.");
    // the six general lines never push the five cited facts behind "show all"
    expect(within(list).getAllByRole("listitem")).toHaveLength(5);
    expect(screen.getByTestId("direct-answer")).not.toHaveTextContent(heading);
    // words alone never lend a fact's chip
    expect(bulletFact("The supplier has no confirmation for this order yet.", [{ ...fact, text: "The supplier has not sent a confirmation yet." }], new Set())).toBeNull();
  });

  it("follow-up chips do nothing while another question is running", () => {
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: shaped }} />);
    for (const b of within(screen.getByTestId("follow-ups")).getAllByRole("button")) expect(b).toBeDisabled();
  });
});

describe("answer prose", () => {
  it("formats explicit record numbers and dates without changing the wording", async () => {
    const { prose } = await import("./answer-card");
    expect(prose("PO100095: 111 days late. An open purchase order needed by 2026-07-14 has no supplier confirmation")).toBe(
      "PO 100095: 111 days late. An open purchase order needed by 14 Jul 2026 has no supplier confirmation",
    );
    expect(prose("See PO 4809 and SO77120.")).toBe("See PO 4809 and SO 77120.");
  });

  it("preserves uncertainty, missing records and untyped identifiers", async () => {
    const { prose } = await import("./answer-card");
    for (const line of [
      "Oldest: 12345",
      "Longest late: 123456",
      "I can't find that purchase order: 12345",
      "I couldn't find records you can see that answer this.",
      "I found related records but could not confirm an answer from what you can see.",
    ]) expect(prose(line)).toBe(line);
  });
});

describe("a late-order list answer", () => {
  it("reads as a ledger only when every fact is a late-order line", () => {
    const line = (po: string, days: number) => ({ text: `${po}: ${days} days late. An open purchase order needed by 2026-07-14 has no supplier confirmation.`, sources: [] });
    const rows = lateRows([line("PO100095", 114), line("106001", 134), line("PO 100094", 114)]);
    expect(rows?.map((r) => [r.po, r.days, r.unconfirmed])).toEqual([["PO 100095", 114, true], ["PO 106001", 134, true], ["PO 100094", 114, true]]);
    expect(rows?.[0].due).toBe("14 Jul 2026");
    expect(lateRows([line("PO1", 3), line("PO2", 4), { text: "Supplier: DSM", sources: [] }])).toBeNull();
    expect(lateRows([line("PO1", 3)])).toBeNull();
  });
});
