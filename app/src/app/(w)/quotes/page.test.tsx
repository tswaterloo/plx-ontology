import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, GENERIC_ERROR } from "@/lib/errors";
import { setViewingAs } from "@/lib/view-as";
import {
  formatUnitCost,
  type QuoteChangeResponse,
  type QuoteFinishResponse,
  type QuoteListResponse,
  type QuoteStartResponse,
  type QuoteViewResponse,
} from "@/components/quotes/quotes-types";

const navState = vi.hoisted(() => ({ search: "" }));

vi.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams(navState.search),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), prefetch: vi.fn() }),
  usePathname: () => "/quotes",
}));

vi.mock("@/components/auth", () => ({
  useAuth: () => ({
    state: {
      status: "signed-in",
      me: { principal: "employee:quotes-test", display_name: "Ana", owner: false, roles: ["sales"] },
    },
  }),
}));

vi.mock("@/components/mobile-chrome", () => ({
  MobileAccount: () => null,
  MobileSearch: () => null,
}));

vi.mock("@/components/prepared-change", () => ({
  PreparedChange: ({ id }: { id: string }) => (
    <li data-testid={`prepared-card-${id}`}>Prepared card {id}</li>
  ),
}));

const apiMocks = vi.hoisted(() => ({
  listQuotes: vi.fn<() => Promise<QuoteListResponse>>(),
  getQuote: vi.fn<(id: string) => Promise<QuoteViewResponse>>(),
  startQuote: vi.fn<() => Promise<QuoteStartResponse>>(),
  changeQuote: vi.fn<() => Promise<QuoteChangeResponse>>(),
  finishQuote: vi.fn<() => Promise<QuoteFinishResponse>>(),
}));

vi.mock("@/components/quotes/quotes-api", async (orig) => {
  const actual = await orig<typeof import("@/components/quotes/quotes-api")>();
  return {
    ...actual,
    listQuotes: () => apiMocks.listQuotes(),
    getQuote: (id: string) => apiMocks.getQuote(id),
    startQuote: (...args: unknown[]) => (apiMocks.startQuote as (...a: unknown[]) => Promise<QuoteStartResponse>)(...args),
    changeQuote: (...args: unknown[]) => (apiMocks.changeQuote as (...a: unknown[]) => Promise<QuoteChangeResponse>)(...args),
    finishQuote: (...args: unknown[]) => (apiMocks.finishQuote as (...a: unknown[]) => Promise<QuoteFinishResponse>)(...args),
  };
});

import QuotesPage from "./page";

function makeDraftView(over?: Partial<QuoteViewResponse>): QuoteViewResponse {
  return {
    status: "ok",
    draft: {
      id: "qd_0123456789abcdef",
      version: 1,
      status: "draft",
      created_at: "2026-12-03",
      updated_at: "2026-12-03",
      customer: {
        name: "Harbor Naturals",
        customer_code: "HARB01",
        currency: "CAD",
        email: "buyer@harbor.example",
        contact_person: "Sam",
      },
      product: {
        item_code: "ZZ-100",
        name: "Zed Wash Gallons",
        selling_unit: "CS",
        kg_per_unit: "15.2000",
      },
      quote_currency: "CAD",
      fx: { rate: "1.3800", basis: "bc_rate_table", label: "BC exchange rate", as_of: "2026-12-01" },
      fx_other: [{ rate: "1.3750", basis: "sage_posted", label: "Sage posted rate", as_of: "2026-11-30" }],
      target_margin_pct: "30",
      margin_basis: "default quoting margin",
      tiers: ["100", "400"],
      prices: {},
      fixed_costs: [],
      options: [
        {
          id: "A",
          label: "Zed Wash Gallons (as last made)",
          product: {
            item_code: "ZZ-100",
            fm_code: "FM-ZZ-1G",
            name: "Zed Wash Gallons",
            selling_unit: "CS",
            each_per_unit: "4",
            each_basis: "Sage units: 1 CS = 4 EA",
          },
          bom: { order: "MO-4410", status: "Realized", date: "2026-11-12" },
          lines: [
            {
              key: "fill",
              role: "fill",
              item_code: "BULK-ZZ",
              name: "Zed Bulk Base",
              qty_per_each: "3.8",
              cost_cad_per_each: "2.500000",
              price_label: "FileMaker standard cost less packaging",
            },
            {
              key: "PKG-GAL",
              role: "packaging",
              item_code: "PKG-GAL",
              name: "1G HDPE Jug",
              qty_per_each: "1",
              unit_price: "1.0725",
              currency: "CAD",
              cost_cad_per_each: "1.072500",
              price_label: "price per each FileMaker carried on order MO-4410",
            },
          ],
          gaps: [],
        },
        {
          id: "B",
          label: "Zed Wash 500ml",
          product: {
            item_code: "ZZ-100-500",
            fm_code: "FM-ZZ-500",
            name: "Zed Wash 500ml",
            selling_unit: "CS",
            each_per_unit: "12",
            each_basis: "Sage units: 1 CS = 12 EA",
          },
          bom: { order: "MO-4390", status: "Realized", date: "2026-11-01" },
          lines: [
            {
              key: "fill",
              role: "fill",
              item_code: "BULK-ZZ",
              name: "Zed Bulk Base",
              qty_per_each: "0.5",
              cost_cad_per_each: "0.330000",
              price_label: "Bulk fill cost",
            },
          ],
          gaps: [],
        },
      ],
      selected: "A",
      notes: [],
      assumptions: ["Target margin 30%: default quoting margin."],
      history: [],
      evidence: {},
      finish: null,
    },
    figures: {
      currency: "CAD",
      rate: "1.3800",
      selected: "A",
      fixed_cad_per_order: "0.00",
      options: [
        {
          id: "A",
          label: "Zed Wash Gallons (as last made)",
          unit: "CS",
          item_code: "ZZ-100",
          unit_cost_cad: "14.2900",
          kg_per_unit: "15.2000",
          cost_cad_per_kg: "0.9401",
          gaps: [],
          tiers: [
            {
              quantity: "100",
              price: "20.41",
              price_basis: "30% target margin",
              unit_cost_cad: "14.2900",
              revenue_cad: "2041.00",
              cost_cad: "1429.00",
              margin_cad: "612.00",
              margin_pct: "30.0",
              making_money: true,
              revenue_usd: "1478.99",
              margin_usd: "443.48",
            },
            {
              quantity: "400",
              price: "20.41",
              price_basis: "30% target margin",
              unit_cost_cad: "14.2900",
              revenue_cad: "8164.00",
              cost_cad: "5716.00",
              margin_cad: "2448.00",
              margin_pct: "30.0",
              making_money: true,
              revenue_usd: "5915.94",
              margin_usd: "1773.91",
            },
          ],
        },
        {
          id: "B",
          label: "Zed Wash 500ml",
          unit: "CS",
          item_code: "ZZ-100-500",
          unit_cost_cad: "16.5000",
          kg_per_unit: "6.0000",
          cost_cad_per_kg: "2.7500",
          gaps: [],
          tiers: [
            {
              quantity: "100",
              price: "23.57",
              price_basis: "30% target margin",
              unit_cost_cad: "16.5000",
              revenue_cad: "2357.00",
              cost_cad: "1650.00",
              margin_cad: "707.00",
              margin_pct: "30.0",
              making_money: true,
            },
          ],
        },
      ],
      recommendation: {
        option: "A",
        why: ["Option A costs CA$0.9401 per kg of product, the lowest of the options."],
      },
    },
    headline: {
      option: "A",
      quantity: "100",
      unit: "CS",
      price: "20.41",
      margin_cad: "612.00",
      margin_usd: "443.48",
      margin_pct: "30.0",
      making_money: true,
    },
    ...over,
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  navState.search = "";
  setViewingAs(null);
});

afterEach(() => {
  cleanup();
  setViewingAs(null);
});

describe("Quotes Workspace (/quotes)", () => {
  it("renders empty state with New quote CTA and Draft in Ask link when no quotes exist", async () => {
    apiMocks.listQuotes.mockResolvedValue({ status: "ok", total: 0, items: [] });

    render(<QuotesPage />);

    const empty = await screen.findByTestId("quotes-empty-state");
    expect(empty).toHaveTextContent("No draft quotes yet");
    expect(within(empty).getByTestId("quotes-empty-new-btn")).toHaveTextContent("New quote");
    const askLink = within(empty).getByTestId("quotes-empty-ask-link");
    expect(askLink).toHaveAttribute("href", expect.stringContaining("/ask?q="));

    await userEvent.click(within(empty).getByTestId("quotes-empty-new-btn"));
    expect(await screen.findByTestId("quote-create-form")).toBeInTheDocument();
  });

  it("renders draft & finished quotes list with filter tabs, totals, and loads quote detail", async () => {
    const view = makeDraftView();
    apiMocks.listQuotes.mockResolvedValue({
      status: "ok",
      total: 2,
      items: [
        {
          id: "qd_0123456789abcdef",
          customer: "Harbor Naturals",
          product: "Zed Wash Gallons",
          status: "draft",
          version: 1,
          updated_at: "2026-12-03",
          headline: {
            option: "A",
            quantity: "100",
            unit: "CS",
            price: "20.41",
            margin_cad: "612.00",
            margin_pct: "30.0",
            making_money: true,
          },
        },
        {
          id: "qd_fedcba9876543210",
          customer: "Bayside Botanicals",
          product: "Citrus Foam Soap",
          status: "finished",
          version: 3,
          updated_at: "2026-12-02",
          headline: {
            option: "A",
            quantity: "250",
            unit: "CS",
            price: "18.00",
            margin_cad: "1500.00",
            margin_pct: "33.3",
            making_money: true,
          },
        },
      ],
    });
    apiMocks.getQuote.mockResolvedValue(view);

    render(<QuotesPage />);

    const rail = await screen.findByTestId("quotes-list-rail");
    expect(within(rail).getByText("Harbor Naturals")).toBeInTheDocument();
    expect(within(rail).getByText("Bayside Botanicals")).toBeInTheDocument();
    // Uncached list row must NOT fabricate "CAD" before its draft currency is loaded
    const baysideRow = within(rail).getByTestId("quote-row-qd_fedcba9876543210");
    expect(baysideRow).toHaveTextContent("$4,500.00");
    expect(baysideRow).not.toHaveTextContent("$4,500.00 CAD");
    expect(within(rail).getByText(/33\.3%/)).toBeInTheDocument();

    // Detail renders for first quote
    const detail = await screen.findByTestId("quote-detail");
    expect(within(detail).getByTestId("kpi-price")).toHaveTextContent("$20.41 CAD");
    expect(within(detail).getByTestId("kpi-total")).toHaveTextContent("$2,041.00 CAD");
    expect(within(detail).getByTestId("kpi-margin")).toHaveTextContent("30.0%");
    expect(within(detail).getByTestId("quote-cost-table")).toHaveTextContent("1G HDPE Jug");

    // Status filtering works
    await userEvent.click(screen.getByTestId("quotes-filter-finished"));
    expect(within(rail).queryByText("Harbor Naturals")).toBeNull();
    expect(within(rail).getByText("Bayside Botanicals")).toBeInTheDocument();

    await userEvent.click(screen.getByTestId("quotes-filter-draft"));
    expect(within(rail).getByText("Harbor Naturals")).toBeInTheDocument();
    expect(within(rail).queryByText("Bayside Botanicals")).toBeNull();
  });

  it("creates a quote with inline validation, handles candidate disambiguation, and opens the new draft", async () => {
    const created = makeDraftView();
    apiMocks.listQuotes.mockResolvedValue({ status: "ok", total: 0, items: [] });
    apiMocks.startQuote
      .mockResolvedValueOnce({
        status: "ask",
        which: "customer",
        why: "Two customers match that name.",
        candidates: [
          { name: "Harbor Naturals", customer_code: "HARB01", currency: "CAD" },
          { name: "Harbor East", customer_code: "HARB02", currency: "USD" },
        ],
      })
      .mockResolvedValueOnce(created);

    render(<QuotesPage />);
    await userEvent.click(await screen.findByTestId("quotes-empty-new-btn"));

    // Empty submit triggers inline validation without calling API
    await userEvent.click(screen.getByTestId("quote-create-submit"));
    expect(await screen.findByText("Enter a customer name or code.")).toBeInTheDocument();
    expect(apiMocks.startQuote).not.toHaveBeenCalled();

    // Fill fields and submit -> disambiguation returned
    const form = screen.getByTestId("quote-create-form");
    await userEvent.type(within(form).getByLabelText(/Customer/i), "Harbor");
    await userEvent.type(within(form).getByLabelText(/Product or item code/i), "ZZ-100");
    await userEvent.type(within(form).getByLabelText(/Quantity or tiers/i), "100, 400");
    await userEvent.click(screen.getByTestId("quote-create-submit"));

    const picker = await screen.findByTestId("quote-disambiguate");
    expect(within(picker).getByText("Harbor Naturals")).toBeInTheDocument();

    // Click candidate -> resubmits with exact code and opens quote detail
    await userEvent.click(within(picker).getByRole("button", { name: /Harbor Naturals/i }));
    await waitFor(() => {
      expect(apiMocks.startQuote).toHaveBeenLastCalledWith({
        customer: "HARB01",
        product: "ZZ-100",
        tiers: [100, 400],
      });
    });

    expect(await screen.findByTestId("quote-detail")).toBeInTheDocument();
    expect(screen.getByTestId("kpi-price")).toHaveTextContent("$20.41 CAD");
  });

  it("applies live margin changes and renders the What moved before -> after diff banner", async () => {
    const initial = makeDraftView();
    const updated = makeDraftView();
    updated.draft.version = 2;
    updated.draft.target_margin_pct = "35";
    updated.figures.options[0].tiers[0].price = "21.98";
    updated.figures.options[0].tiers[0].revenue_cad = "2198.00";
    updated.figures.options[0].tiers[0].margin_cad = "769.00";
    updated.figures.options[0].tiers[0].margin_pct = "35.0";
    updated.headline = {
      ...updated.headline,
      price: "21.98",
      margin_cad: "769.00",
      margin_pct: "35.0",
    };

    apiMocks.listQuotes.mockResolvedValue({
      status: "ok",
      total: 1,
      items: [
        {
          id: initial.draft.id,
          customer: "Harbor Naturals",
          product: "Zed Wash Gallons",
          status: "draft",
          version: 1,
          updated_at: "2026-12-03",
          headline: initial.headline,
        },
      ],
    });
    apiMocks.getQuote.mockResolvedValue(initial);
    apiMocks.changeQuote.mockResolvedValue({
      ...updated,
      change: {
        version: 2,
        at: "2026-12-03",
        by: "employee:quotes-test",
        ops: [{ op: "set_margin", pct: 35 }],
        said: ["Target margin 35%."],
        moved: [
          { what: "option A at 100: price", before: "20.41", after: "21.98" },
          { what: "option A at 100: margin_pct", before: "30.0", after: "35.0" },
        ],
        before: initial.headline,
        after: updated.headline,
      },
    });

    render(<QuotesPage />);
    await screen.findByTestId("quote-detail");

    const marginInput = screen.getByLabelText(/Target margin/i);
    await userEvent.clear(marginInput);
    await userEvent.type(marginInput, "35");
    await userEvent.click(screen.getByTestId("quote-apply-margin"));

    await waitFor(() => {
      expect(apiMocks.changeQuote).toHaveBeenCalledWith("qd_0123456789abcdef", [
        { op: "set_margin", pct: 35 },
      ]);
    });

    const moved = await screen.findByTestId("quote-what-moved");
    expect(moved).toHaveTextContent("Updated to v2: Target margin 35%.");
    expect(moved).toHaveTextContent("30.0%");
    expect(moved).toHaveTextContent("35.0%");
    expect(moved).toHaveTextContent("$2,041.00 CAD");
    expect(moved).toHaveTextContent("$2,198.00 CAD");
    expect(screen.getByTestId("kpi-margin")).toHaveTextContent("35.0%");
  });

  it("finishes a quote, renders safe PDF link, prepared Email & BC cards, and copies Sage lines", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    const initial = makeDraftView();
    apiMocks.listQuotes.mockResolvedValue({
      status: "ok",
      total: 1,
      items: [
        {
          id: initial.draft.id,
          customer: "Harbor Naturals",
          product: "Zed Wash Gallons",
          status: "draft",
          version: 1,
          updated_at: "2026-12-03",
          headline: initial.headline,
        },
      ],
    });
    apiMocks.getQuote.mockResolvedValue(initial);
    apiMocks.finishQuote.mockResolvedValue({
      status: "ok",
      draft_id: initial.draft.id,
      quote_number: "Q_03122026.CDEF",
      valid_until: "2027-01-02",
      document: {
        made: true,
        file_id: "file_abc",
        name: "Customer Quote Q_03122026.CDEF.pdf",
        kind: "pdf",
        size: 24576,
        download_url: "/api/instruct/files/file_abc",
        page_url: "/api/instruct/files/file_abc/report.html",
        pdf_url: "/api/instruct/files/file_abc/report.pdf",
      },
      email: {
        prepared: true,
        prepared_id: "pw_email_1",
        confirm: "Confirm in two steps on its card; nothing is sent until then.",
        draft: {
          to: ["buyer@harbor.example"],
          cc: [],
          subject: "Quote Q_03122026.CDEF — Zed Wash Gallons",
          body: "Hi Sam,\n\nPlease find your quote attached.",
        },
      },
      bc: {
        prepared: true,
        prepared_id: "pw_bc_1",
        confirm: "Confirm in two steps on its card; nothing is written until then.",
      },
      sage: {
        system: "sage",
        document: "O/E quote",
        customer_number: "HARB01",
        reference: "Q_03122026.CDEF",
        expiration_date: "2027-01-02",
        currency: "CAD",
        lines: [
          { item_number: "ZZ-100", quantity: "100", unit: "CS", unit_price: "20.41" },
          { item_number: "ZZ-100", quantity: "400", unit: "CS", unit_price: "20.41" },
        ],
        note: "Key these lines into a Sage O/E quote.",
      },
      record: "Quote kept as finished with lines to key into Sage.",
    });

    render(<QuotesPage />);
    await screen.findByTestId("quote-detail");

    expect(screen.getByTestId("quote-finish-reassurance")).toHaveTextContent(
      "nothing is sent or written to Business Central until you confirm",
    );

    await userEvent.click(screen.getByTestId("quote-finish-submit"));

    await waitFor(() => {
      expect(apiMocks.finishQuote).toHaveBeenCalledWith("qd_0123456789abcdef", {
        to: ["buyer@harbor.example"],
        bc_customer: "",
      });
    });

    const out = await screen.findByTestId("quote-finish-output");
    const pdfLink = within(out).getByTestId("quote-pdf-download");
    expect(pdfLink).toHaveAttribute("href", "/api/instruct/files/file_abc");
    // 12-06: the finish designs the quotation page; the person can open the page itself
    expect(within(out).getByTestId("quote-page-open")).toHaveAttribute(
      "href", "/api/instruct/files/file_abc/report.html");
    expect(within(out).getByTestId("prepared-card-pw_email_1")).toBeInTheDocument();
    expect(within(out).getByTestId("prepared-card-pw_bc_1")).toBeInTheDocument();
    expect(within(out).getByTestId("quote-finish-sage")).toHaveTextContent("Q_03122026.CDEF");

    await userEvent.click(within(out).getByTestId("quote-copy-sage"));
    expect(writeText).toHaveBeenCalledWith(expect.stringContaining("ZZ-100\t100\tCS\t20.41"));
    expect(within(out).getByTestId("quote-copy-sage")).toHaveTextContent("Copied Sage lines");
  });

  it("rejects unsafe javascript: PDF URLs and shows clean user-facing errors without leaking raw runtime error messages", async () => {
    const initial = makeDraftView();
    initial.draft.status = "finished";
    initial.draft.finish = {
      quote_number: "Q_SAFE",
      valid_until: "2027-01-02",
      document: {
        made: true,
        name: "bad.pdf",
        download_url: "javascript:alert(1)",
        content: "# Quote fallback text",
      },
      email: { prepared: false, why: "No email address on file." },
      bc: { prepared: false, why: "Business Central holds no customer record." },
      sage: {
        reference: "Q_SAFE",
        expiration_date: "2027-01-02",
        currency: "CAD",
        lines: [{ item_number: "ZZ-100", quantity: "100", unit: "CS", unit_price: "20.41" }],
      },
      record: "Finished locally.",
    };

    apiMocks.listQuotes.mockResolvedValue({
      status: "ok",
      total: 1,
      items: [
        {
          id: initial.draft.id,
          customer: "Harbor Naturals",
          product: "Zed Wash Gallons",
          status: "finished",
          version: 1,
          updated_at: "2026-12-03",
          headline: initial.headline,
        },
      ],
    });
    apiMocks.getQuote.mockResolvedValue(initial);

    render(<QuotesPage />);
    const out = await screen.findByTestId("quote-finish-output");
    expect(within(out).queryByTestId("quote-pdf-download")).toBeNull();
    expect(within(out).getByText("# Quote fallback text")).toBeInTheDocument();
    expect(within(out).getByText("No email address on file.")).toBeInTheDocument();
    expect(within(out).getByText("Business Central holds no customer record.")).toBeInTheDocument();

    cleanup();

    // 503 UserFacing error shows clean detail; raw Error never leaks raw stack/message
    apiMocks.listQuotes.mockRejectedValueOnce(
      new ApiError(503, "not_ready", undefined, "Your access to the business records is not decided yet; try again in a moment."),
    );
    render(<QuotesPage />);
    expect(
      await screen.findByText("Your access to the business records is not decided yet; try again in a moment."),
    ).toBeInTheDocument();

    cleanup();

    apiMocks.listQuotes.mockRejectedValueOnce(new Error("SECRET_INTERNAL_STACK_TRACE_XYZ"));
    render(<QuotesPage />);
    expect(await screen.findByText(GENERIC_ERROR)).toBeInTheDocument();
    expect(screen.queryByText(/SECRET_INTERNAL_STACK_TRACE_XYZ/)).toBeNull();
  });

  it("P0-1: resets finish email, BC customer, and detail editor inputs when switching between drafts", async () => {
    const draftA = makeDraftView();
    draftA.draft.id = "qd_aaaaaaaaaaaaaaaa";
    draftA.draft.customer = {
      name: "Harbor Alpha",
      customer_code: "HALP01",
      currency: "CAD",
      email: "buyerA@a.example",
    };

    const draftB = makeDraftView();
    draftB.draft.id = "qd_bbbbbbbbbbbbbbbb";
    draftB.draft.customer = {
      name: "Harbor Beta",
      customer_code: "HBET02",
      currency: "USD",
      email: "buyerB@b.example",
    };
    draftB.draft.quote_currency = "USD";
    draftB.figures.currency = "USD";

    apiMocks.listQuotes.mockResolvedValue({
      status: "ok",
      total: 2,
      items: [
        {
          id: draftA.draft.id,
          customer: "Harbor Alpha",
          product: "Zed Wash Gallons",
          status: "draft",
          version: 1,
          updated_at: "2026-12-03",
          headline: draftA.headline,
        },
        {
          id: draftB.draft.id,
          customer: "Harbor Beta",
          product: "Zed Wash Gallons",
          status: "draft",
          version: 1,
          updated_at: "2026-12-02",
          headline: draftB.headline,
        },
      ],
    });
    apiMocks.getQuote.mockImplementation(async (id: string) =>
      id === draftB.draft.id ? draftB : draftA,
    );

    render(<QuotesPage />);
    await screen.findByTestId("quote-detail");

    const finishFormA = screen.getByTestId("quote-finish-form");
    const emailInputA = within(finishFormA).getByLabelText(/Recipient emails/i) as HTMLInputElement;
    const bcInputA = within(finishFormA).getByLabelText(/Business Central customer/i) as HTMLInputElement;
    const costLabelA = screen.getByLabelText("Fixed cost label") as HTMLInputElement;

    expect(emailInputA.value).toBe("buyerA@a.example");
    await userEvent.type(bcInputA, "BC-CUST-A");
    await userEvent.type(costLabelA, "Rush freight");
    expect(bcInputA.value).toBe("BC-CUST-A");
    expect(costLabelA.value).toBe("Rush freight");

    // Switch to Draft B -> all form inputs must reset to Draft B's own defaults
    await userEvent.click(screen.getByTestId(`quote-row-${draftB.draft.id}`));
    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "Harbor Beta" })).toBeInTheDocument();
    });

    const finishFormB = screen.getByTestId("quote-finish-form");
    expect((within(finishFormB).getByLabelText(/Recipient emails/i) as HTMLInputElement).value).toBe(
      "buyerB@b.example",
    );
    expect((within(finishFormB).getByLabelText(/Business Central customer/i) as HTMLInputElement).value).toBe("");
    expect((screen.getByLabelText("Fixed cost label") as HTMLInputElement).value).toBe("");
  });

  it("P0-2: empty margin or empty custom component price shows validation and never submits 0", async () => {
    const view = makeDraftView();
    apiMocks.listQuotes.mockResolvedValue({
      status: "ok",
      total: 1,
      items: [
        {
          id: view.draft.id,
          customer: "Harbor Naturals",
          product: "Zed Wash Gallons",
          status: "draft",
          version: 1,
          updated_at: "2026-12-03",
          headline: view.headline,
        },
      ],
    });
    apiMocks.getQuote.mockResolvedValue(view);

    render(<QuotesPage />);
    await screen.findByTestId("quote-detail");

    // 1. Empty margin input must NOT submit 0
    const marginInput = screen.getByLabelText(/Target margin/i);
    await userEvent.clear(marginInput);
    await userEvent.click(screen.getByTestId("quote-apply-margin"));
    expect(await screen.findByText("Target margin must be between 0% and 99.9%.")).toBeInTheDocument();
    expect(apiMocks.changeQuote).not.toHaveBeenCalled();

    // 2. Empty custom unit price in ComponentRepriceRow must NOT submit 0
    await userEvent.click(screen.getByRole("button", { name: "Reprice" }));
    const costTable = screen.getByTestId("quote-cost-table");
    const unitPriceInput = within(costTable).getByLabelText(/Unit price/i);
    await userEvent.clear(unitPriceInput);
    await userEvent.click(within(costTable).getByRole("button", { name: "Apply" }));
    expect(await within(costTable).findByText("Enter a valid unit price (0 or higher).")).toBeInTheDocument();
    expect(apiMocks.changeQuote).not.toHaveBeenCalled();
  });

  it("P1-1 & P1-4: shows before->after currency accurately on CAD->USD switch and supports person fx_other rate", async () => {
    const initial = makeDraftView();
    initial.draft.fx_other = [
      { rate: "1.4125", basis: "person", label: "the rate you gave", as_of: "2026-12-03" },
    ];
    const usdView = makeDraftView();
    usdView.draft.version = 2;
    usdView.draft.quote_currency = "USD";
    usdView.figures.currency = "USD";
    usdView.figures.options[0].tiers[0].price = "14.79";
    usdView.headline = { ...usdView.headline, price: "14.79" };

    apiMocks.listQuotes.mockResolvedValue({
      status: "ok",
      total: 1,
      items: [
        {
          id: initial.draft.id,
          customer: "Harbor Naturals",
          product: "Zed Wash Gallons",
          status: "draft",
          version: 1,
          updated_at: "2026-12-03",
          headline: initial.headline,
        },
      ],
    });
    apiMocks.getQuote.mockResolvedValue(initial);
    apiMocks.changeQuote
      .mockResolvedValueOnce({
        ...usdView,
        change: {
          version: 2,
          at: "2026-12-03",
          by: "employee:quotes-test",
          ops: [{ op: "set_currency", currency: "USD" }],
          said: ["Quoting in USD."],
          moved: [
            { what: "currency", before: "CAD", after: "USD" },
            { what: "option A at 100: price", before: "20.41", after: "14.79" },
          ],
          before: initial.headline,
          after: usdView.headline,
        },
      })
      .mockResolvedValueOnce({
        ...usdView,
        draft: { ...usdView.draft, version: 3 },
        change: {
          version: 3,
          at: "2026-12-03",
          by: "employee:quotes-test",
          ops: [{ op: "set_fx", basis: "person", rate: 1.4125 }],
          said: ["Exchange rate 1.4125 CAD per USD (the rate you gave)."],
          moved: [{ what: "rate", before: "1.3800", after: "1.4125" }],
          before: usdView.headline,
          after: usdView.headline,
        },
      });

    render(<QuotesPage />);
    await screen.findByTestId("quote-detail");

    // Switch CAD -> USD and verify What moved displays CAD -> USD (not USD -> USD)
    await userEvent.click(screen.getByTestId("quote-currency-USD"));
    const moved = await screen.findByTestId("quote-what-moved");
    expect(moved).toHaveTextContent("$20.41 CAD");
    expect(moved).toHaveTextContent("$14.79 USD");
    expect(moved).toHaveTextContent("$2,041.00 CAD");
    expect(moved).toHaveTextContent("$1,479.00 USD");

    // Open Edit FX and click the saved "person" fx_other rate button
    usdView.draft.fx_other = initial.draft.fx_other;
    await userEvent.click(screen.getByRole("button", { name: "Edit FX" }));
    await userEvent.click(screen.getByRole("button", { name: /Use the rate you gave \(1\.4125\)/i }));
    await waitFor(() => {
      expect(apiMocks.changeQuote).toHaveBeenLastCalledWith(initial.draft.id, [
        { op: "set_fx", basis: "person", rate: 1.4125 },
      ]);
    });
  });

  it("P1-2: quotesFetch fails closed with 403 view_as_refused and makes zero fetch calls during View-As", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    setViewingAs({ key: "0123456789abcdef0123", name: "Alex" });
    try {
      const actualApi = await vi.importActual<typeof import("@/components/quotes/quotes-api")>(
        "@/components/quotes/quotes-api",
      );
      await expect(actualApi.listQuotes()).rejects.toMatchObject({
        status: 403,
        code: "view_as_refused",
      });
      expect(fetchSpy).not.toHaveBeenCalled();
    } finally {
      fetchSpy.mockRestore();
      setViewingAs(null);
    }
  });

  it("P1-3: guards against stale detail races, stuck detailLoading, and ?id= snap-back on Refresh", async () => {
    navState.search = "id=qd_aaaaaaaaaaaaaaaa";
    const draftA = makeDraftView();
    draftA.draft.id = "qd_aaaaaaaaaaaaaaaa";
    draftA.draft.customer = { name: "Harbor Alpha", customer_code: "HALP01", currency: "CAD" };

    const draftB = makeDraftView();
    draftB.draft.id = "qd_bbbbbbbbbbbbbbbb";
    draftB.draft.customer = { name: "Harbor Beta", customer_code: "HBET02", currency: "CAD" };

    const slowB: { reject: ((err: unknown) => void) | null } = { reject: null };
    let resolveFastB = false;

    apiMocks.listQuotes.mockResolvedValue({
      status: "ok",
      total: 2,
      items: [
        {
          id: draftA.draft.id,
          customer: "Harbor Alpha",
          product: "Zed Wash Gallons",
          status: "draft",
          version: 1,
          updated_at: "2026-12-03",
          headline: draftA.headline,
        },
        {
          id: draftB.draft.id,
          customer: "Harbor Beta",
          product: "Zed Wash Gallons",
          status: "draft",
          version: 1,
          updated_at: "2026-12-02",
          headline: draftB.headline,
        },
      ],
    });

    apiMocks.getQuote.mockImplementation((id: string) => {
      if (id === draftA.draft.id) return Promise.resolve(draftA);
      if (resolveFastB) return Promise.resolve(draftB);
      return new Promise<QuoteViewResponse>((_resolve, reject) => {
        slowB.reject = reject;
      });
    });

    render(<QuotesPage />);
    expect(await screen.findByRole("heading", { name: "Harbor Alpha" })).toBeInTheDocument();

    // Click uncached Draft B (slow in-flight), then immediately click back to cached Draft A
    await userEvent.click(screen.getByTestId(`quote-row-${draftB.draft.id}`));
    expect(screen.getByTestId("quote-detail-loading")).toBeInTheDocument();

    await userEvent.click(screen.getByTestId(`quote-row-${draftA.draft.id}`));
    expect(await screen.findByRole("heading", { name: "Harbor Alpha" })).toBeInTheDocument();
    expect(screen.queryByTestId("quote-detail-loading")).toBeNull();

    // Even if the older Draft B request fails later, it must NOT overwrite Draft A or display an error
    slowB.reject?.(new ApiError(503, "read_failed", undefined, "Stale Draft B error"));
    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "Harbor Alpha" })).toBeInTheDocument();
    });
    expect(screen.queryByText("Stale Draft B error")).toBeNull();

    // Now load Draft B cleanly and click Refresh -> must stay on Draft B (NOT snap back to ?id=qd_A)
    resolveFastB = true;
    await userEvent.click(screen.getByTestId(`quote-row-${draftB.draft.id}`));
    expect(await screen.findByRole("heading", { name: "Harbor Beta" })).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Refresh quotes" }));
    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "Harbor Beta" })).toBeInTheDocument();
    });
  });

  it("P1-5 & Nits: preserves user inputs on API error, formats negative unit cost, handles empty ask candidates, and avoids stray % in history", async () => {
    expect(formatUnitCost("-12.3400", "CAD")).toBe("-$12.34 CAD");

    const view = makeDraftView();
    view.draft.history = [
      {
        version: 2,
        at: "2026-12-03",
        by: "employee:quotes-test",
        ops: [{ op: "note", text: "Test" }],
        said: ["Noted: Test"],
        moved: [],
        before: { margin_pct: null, price: null },
        after: { margin_pct: null, price: null },
      },
    ];
    apiMocks.listQuotes.mockResolvedValue({
      status: "ok",
      total: 1,
      items: [
        {
          id: view.draft.id,
          customer: "Harbor Naturals",
          product: "Zed Wash Gallons",
          status: "draft",
          version: 2,
          updated_at: "2026-12-03",
          headline: view.headline,
        },
      ],
    });
    apiMocks.getQuote.mockResolvedValue(view);
    apiMocks.changeQuote.mockRejectedValue(new ApiError(422, "bad_amount", undefined, "Cost rejected by server."));

    render(<QuotesPage />);
    await screen.findByTestId("quote-detail");

    // History line with null margin_pct must NOT render "—%"
    expect(screen.getByText(/Margin — → —/)).toBeInTheDocument();
    expect(screen.queryByText(/—%/)).toBeNull();

    // Failed add_cost preserves label & amount inputs
    const labelInput = screen.getByLabelText("Fixed cost label") as HTMLInputElement;
    const amountInput = screen.getByLabelText("Fixed cost amount") as HTMLInputElement;
    await userEvent.type(labelInput, "Cold freight");
    await userEvent.type(amountInput, "275");
    await userEvent.click(screen.getByTestId("quote-add-cost"));
    expect(await screen.findByText("Cost rejected by server.")).toBeInTheDocument();
    expect(labelInput.value).toBe("Cold freight");
    expect(amountInput.value).toBe("275");

    // Failed note preserves note input
    const noteInput = screen.getByLabelText("Customer quote note") as HTMLInputElement;
    await userEvent.type(noteInput, "FOB Concord");
    await userEvent.click(screen.getByRole("button", { name: "Add note" }));
    expect(noteInput.value).toBe("FOB Concord");

    // Empty ask candidates shows "No matching customer found"
    apiMocks.startQuote.mockResolvedValueOnce({
      status: "ask",
      which: "customer",
      why: "No customer matched that text.",
      candidates: [],
    });
    await userEvent.click(screen.getByTestId("quotes-new-btn"));
    const form = screen.getByTestId("quote-create-form");
    await userEvent.type(within(form).getByLabelText(/Customer/i), "Nobody");
    await userEvent.type(within(form).getByLabelText(/Product or item code/i), "ZZ-100");
    await userEvent.type(within(form).getByLabelText(/Quantity or tiers/i), "100");
    await userEvent.click(screen.getByTestId("quote-create-submit"));

    const emptyAsk = await screen.findByTestId("quote-disambiguate");
    expect(emptyAsk).toHaveTextContent("No matching customer found");
    expect(emptyAsk).not.toHaveTextContent("Select the exact customer to quote");
  });
});
