import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { setViewingAs } from "@/lib/view-as";
import type { BizPage, SourceView, SuggestResponse } from "@/lib/types";

beforeAll(() => {
  if (typeof globalThis.ResizeObserver === "undefined") {
    globalThis.ResizeObserver = class ResizeObserver {
      observe() {}
      unobserve() {}
      disconnect() {}
    };
  }
  if (!Element.prototype.scrollIntoView) {
    Element.prototype.scrollIntoView = () => {};
  }
});

const navPush = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: navPush }) }));

const FIXTURES: Record<string, SuggestResponse["suggestions"]> = {
  vince: [
    {
      object_id: "Person:staff:vince",
      type: "Person",
      label: "Vince Alton",
      sublabel: "VP Operations · IT",
      match: "exact",
      score: 1,
      open_url: "/object/Person/Person%3Astaff%3Avince",
    },
    {
      object_id: "PurchaseOrder:bc:106001",
      type: "PurchaseOrder",
      label: "PO 106001",
      sublabel: "DSM · BC · Open",
      match: "fuzzy",
      score: 0.4,
      open_url: "/order?kind=purchase_order&h=bc%3A%2F%2F106001",
    },
  ],
  invoice: [
    {
      object_id: "SupplierInvoice:bc:960780",
      type: "SupplierInvoice",
      label: "Invoice 960780",
      sublabel: "Supplier invoice · BC · Open",
      match: "prefix",
      score: 0.9,
      open_url: "/object/SupplierInvoice/SupplierInvoice%3Abc%3A960780",
    },
  ],
  po: [
    {
      object_id: "PurchaseOrder:bc:PO100090",
      type: "PurchaseOrder",
      label: "PO100090",
      sublabel: "Ningbo Passen · BC · Open",
      match: "prefix",
      score: 1,
      open_url: "/order?kind=purchase_order&h=bc%3A%2F%2FPO100090",
    },
    {
      object_id: "PurchaseOrder:portal:PO100090",
      type: "PurchaseOrder",
      label: "PO100090",
      sublabel: "Portal · Closed",
      match: "prefix",
      score: 0.9,
      open_url: "/order?kind=purchase_order&h=api%3A%2F%2Fpublic.app_purchase_order%2FPO100090",
    },
  ],
  "960780": [
    {
      object_id: "SupplierInvoice:bc:960780",
      type: "SupplierInvoice",
      label: "960780",
      sublabel: "BC · Posted",
      match: "exact",
      score: 1,
      open_url: "/object/SupplierInvoice/SupplierInvoice%3Abc%3A960780",
    },
  ],
};

const SOURCE_FIXTURES: Record<string, SourceView> = {
  "sage://AROBL/CUST01|IN00000366": {
    handle: "sage://AROBL/CUST01|IN00000366",
    system: "Sage",
    label: "Sage Open document",
    kind: "record",
    title: "Open document",
    text: null,
    text_offset: 0,
    next_offset: null,
    changed_since: false,
    external_url: null,
    external_label: null,
    fields: {
      Pk: "CUST01 | IN00000366",
      Amtbase1hc: "56728.640",
      Amtbase1tc: "56728.640",
      Amtbase2hc: "0",
      Amtbase2tc: "0",
      Amtbase3hc: "0",
      Amtbase3tc: "0",
      Amtbase4hc: "0",
      Amtbase4tc: "0",
      Amtbase5hc: "0",
      Amtbase5tc: "0",
      Amtdischc: "0",
      Amtdisctc: "0",
      Amtduehc: "64103.360",
      Amtduetc: "64103.360",
      Amtinvhc: "64103.360",
      Amtinvtc: "64103.360",
      Amttax1hc: "7374.720",
      Amttax1tc: "7374.720",
      Dateinvc: "20260415",
      Datedue: "20260515",
      Codecurn: "CAD",
      Swpaid: "0",
      Audtuser: "ADMIN",
      Cntbtch: "142",
      Swjob: "0",
      version_id: "9",
    },
  },
  "sharepoint://drv-1/DOC99": {
    handle: "sharepoint://drv-1/DOC99",
    system: "File",
    label: "SharePoint file",
    kind: "text",
    title: "Q2_Shipment_Summary.pdf",
    text: "Summary of inbound cartons.",
    text_offset: 0,
    next_offset: null,
    changed_since: false,
    external_url: "https://contoso.sharepoint.com/sites/Ops/Q2_Shipment_Summary.pdf",
    external_label: "Open in SharePoint",
    fields: {
      ponumber: "PO100432",
    },
  },
  "bc://co/prod/purchaseOrders/PO100414-self": {
    handle: "bc://co/prod/purchaseOrders/PO100414-self",
    system: "BC",
    label: "BC Purchase order",
    kind: "record",
    title: "PO100414",
    text: null,
    text_offset: 0,
    next_offset: null,
    changed_since: false,
    external_url: null,
    external_label: null,
    fields: { number: "PO100414" },
  },
  "bc://co/prod/purchaseOrders/PO100414-alt": {
    handle: "bc://co/prod/purchaseOrders/PO100414-alt",
    system: "BC",
    label: "BC Purchase order",
    kind: "record",
    title: "PO100414",
    text: null,
    text_offset: 0,
    next_offset: null,
    changed_since: false,
    external_url: null,
    external_label: null,
    fields: { number: "PO100414" },
  },
};

const BIZ_FIXTURES: Record<string, BizPage> = {
  "purchase_order::bc://co/prod/purchaseOrders/PO100414-self": {
    kind: "purchase_order",
    title: "PO100414",
    subtitle: "Purchase order",
    facts: [
      { label: "Supplier", value: { text: "Actera Ingredients", hidden: false } },
      { label: "Also numbered", value: { text: "PO100414, po100414", hidden: false } },
      { label: "Status", value: { text: "Open", hidden: false } },
    ],
    sections: [],
    sources: "Sources: BC",
    as_of: null,
    took_ms: 10,
  },
  "purchase_order::bc://co/prod/purchaseOrders/PO100414-alt": {
    kind: "purchase_order",
    title: "PO5482",
    subtitle: "Purchase order",
    facts: [
      { label: "Supplier", value: { text: "Actera Ingredients", hidden: false } },
      { label: "Also numbered", value: { text: "PO100414", hidden: false } },
      { label: "Status", value: { text: "Open", hidden: false } },
    ],
    sections: [],
    sources: "Sources: FileMaker, Portal",
    as_of: null,
    took_ms: 10,
  },
};

vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  suggest: async (q: string): Promise<SuggestResponse> => {
    const key = q.trim().toLowerCase();
    return {
      query: q,
      source: "fixture",
      took_ms: 5,
      suggestions: FIXTURES[key] ?? [],
    };
  },
  getSource: async (handle: string): Promise<SourceView> => {
    const hit = SOURCE_FIXTURES[handle];
    if (!hit) throw new Error(`Missing fixture for ${handle}`);
    return hit;
  },
  bizPage: async (kind: string, key: { h?: string; record?: string }): Promise<BizPage> => {
    const k = `${kind}::${key.h ?? key.record ?? ""}`;
    const hit = BIZ_FIXTURES[k];
    if (!hit) throw new Error(`Missing biz fixture for ${k}`);
    return hit;
  },
  peekPane: () => null,
  peekFresh: () => null,
  searchFiles: async (q: string) =>
    q.trim().toLowerCase() === "coa"
      ? { items: [{ handle: "sharepoint://x/1", name: "COA glycerin.pdf", kind: "sharepoint_file", folder: "Quality", open_url: "/source?handle=sharepoint%3A%2F%2Fx%2F1", original: "file", can_open: true }], total: 12, more: true, next: "n", status: "ok", why: null }
      : { items: [], total: 0, more: false, next: null, status: "ok", why: null },
}));

import { pageHrefFromHandle, RecordSheet, SearchSheet, splitSummaryAndRawFields } from "./shell-sheets";

const DummyIcon = () => <span aria-hidden />;
const NAV = [
  { href: "/", label: "Home", icon: DummyIcon },
  { href: "/insights", label: "Insights", icon: DummyIcon },
  { href: "/meetings", label: "Meetings", icon: DummyIcon },
] as const;

afterEach(() => {
  cleanup();
  navPush.mockClear();
});

describe("SearchSheet Cmd+K re-query stability & duplicate order subtitles", () => {
  it("rapidly re-querying Vince -> invoice -> PO -> 960780 in one mounted sheet never throws and shows system/status subtitles", async () => {
    const onOpen = vi.fn();
    const onRecord = vi.fn();
    const tell = vi.fn();

    render(
      <SearchSheet open onOpen={onOpen} onRecord={onRecord} tell={tell} nav={NAV} />,
    );

    const input = await screen.findByRole("combobox", { name: "Search or ask" });

    // 1. Type "Vince" -> mounts People + Records groups
    await userEvent.type(input, "Vince");
    expect(await screen.findByText("Vince Alton")).toBeInTheDocument();
    expect(screen.getByText("VP Operations · IT")).toBeInTheDocument();

    // 2. Replace with "invoice" -> unmounts People group, keeps Records group (previously crashed cmdk Set.forEach)
    await userEvent.clear(input);
    await userEvent.type(input, "invoice");
    expect(await screen.findByText("Invoice 960780")).toBeInTheDocument();
    expect(screen.getByText("BC · Open")).toBeInTheDocument();

    // 3. Replace with "PO" -> duplicate PO100090 rows display BC · Open vs Portal · Closed
    await userEvent.clear(input);
    await userEvent.type(input, "PO");
    await waitFor(() => expect(screen.getAllByText("PO100090")).toHaveLength(2));
    expect(screen.getByText("Ningbo Passen · BC · Open")).toBeInTheDocument();
    expect(screen.getByText("Portal · Closed")).toBeInTheDocument();

    // 4. Replace with "960780" -> swaps Records again with zero crash
    await userEvent.clear(input);
    await userEvent.type(input, "960780");
    expect(await screen.findByText("BC · Posted")).toBeInTheDocument();

    // 5. Switch to slash command and back to nav query
    await userEvent.clear(input);
    await userEvent.type(input, "/po");
    expect(screen.queryByText("Go to")).toBeNull();

    await userEvent.clear(input);
    await userEvent.type(input, "Meet");
    expect(screen.getByText("Meetings")).toBeInTheDocument();
    expect(screen.queryByText("Insights")).toBeNull();
  });

  it("defaults Enter selection to the first matching record instead of Ask", async () => {
    const onOpen = vi.fn();
    const onRecord = vi.fn();
    const tell = vi.fn();

    render(
      <SearchSheet open onOpen={onOpen} onRecord={onRecord} tell={tell} nav={NAV} />,
    );

    const input = await screen.findByRole("combobox", { name: "Search or ask" });
    await userEvent.type(input, "960780");
    expect(await screen.findByText("BC · Posted")).toBeInTheDocument();

    await userEvent.keyboard("{Enter}");
    await waitFor(() => {
      expect(onRecord).toHaveBeenCalledWith(
        "SupplierInvoice:bc:960780",
        "/object/SupplierInvoice/SupplierInvoice%3Abc%3A960780",
      );
    });
    expect(navPush).not.toHaveBeenCalledWith(expect.stringContaining("/ask?q="));
  });

  it("offers no record list to browse (owner 12-02): search finds records, files and people", async () => {
    render(<SearchSheet open onOpen={vi.fn()} onRecord={vi.fn()} tell={vi.fn()} nav={NAV} />);
    await screen.findByRole("combobox", { name: "Search or ask" });
    for (const gone of ["Browse all records", "Browse records", "Orders", "Customers", "Suppliers", "Products", "Files", "Projects"]) {
      expect(screen.queryByText(gone), gone).toBeNull();
    }
  });

  it("opens with the search text an old list address carried, auto-focuses the input, and uses plain-English mode tabs", async () => {
    const onRecord = vi.fn();
    render(<SearchSheet open onOpen={vi.fn()} onRecord={onRecord} tell={vi.fn()} nav={NAV} initialQuery="960780" />);
    const input = await screen.findByRole("combobox", { name: "Search or ask" });
    expect((input as HTMLInputElement).value).toBe("960780");
    await waitFor(() => expect(document.activeElement).toBe(input));

    const strip = screen.getByTestId("cmdk-mode-strip");
    expect(strip).toHaveTextContent("Find");
    expect(strip).toHaveTextContent("Decide");
    expect(strip).toHaveTextContent("Delegate");
    expect(strip).toHaveTextContent("Draft message");
    expect(strip).not.toHaveTextContent("Lease Agent");
    expect(strip).not.toHaveTextContent("Relay");

    expect(await screen.findByText("BC · Posted")).toBeInTheDocument();
    await userEvent.keyboard("{Enter}");
    await waitFor(() => {
      expect(onRecord).toHaveBeenCalledWith(
        "SupplierInvoice:bc:960780",
        "/object/SupplierInvoice/SupplierInvoice%3Abc%3A960780",
      );
    });
  });
});

describe("RecordSheet reading view", () => {
  it.each([
    { fromAsk: true, desktop: true, reader: true },
    { fromAsk: true, desktop: false, reader: false },
    { fromAsk: false, desktop: true, reader: false },
  ])("fromAsk=$fromAsk desktop=$desktop", async ({ fromAsk, desktop, reader }) => {
    const onClose = vi.fn();
    vi.stubGlobal("matchMedia", (query: string) => ({
      matches: desktop && query === "(min-width: 1024px)",
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }));
    try {
      render(<RecordSheet fromAsk={fromAsk} handle="sage://AROBL/CUST01|IN00000366" onClose={onClose} />);
      const dialog = await screen.findByTestId("record-sheet");
      const back = within(dialog).queryByRole("button", { name: "Back to Ask" });
      if (reader) {
        expect(dialog).not.toHaveClass("sheet");
        expect(back).toBeInTheDocument();
        const system = within(dialog).getByTestId("record-sheet-system");
        expect(system).toHaveTextContent("Sage 300 · On premises");
        expect(within(system).getByTestId("record-onprem-badge")).toBeInTheDocument();
        expect(within(dialog).getByTestId("record-copy-ref")).toBeInTheDocument();
        await userEvent.click(back!);
        expect(onClose).toHaveBeenCalledTimes(1);
      } else {
        expect(dialog).toHaveClass("sheet");
        expect(back).toBeNull();
      }
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

describe("RecordSheet Sage 300 executive cleanup & always-clickable exact links", () => {
  it("renders a real executive title, plain-English formatted fields, collapsed raw ERP noise, and 1-click actions for Sage 300 AROBL", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    render(<RecordSheet handle="sage://AROBL/CUST01|IN00000366" onClose={vi.fn()} />);

    // 1. Real executive title (NEVER "Open document")
    const title = await screen.findByTestId("record-sheet-title");
    await waitFor(() => {
      expect(title).toHaveTextContent("Invoice IN00000366 · CUST01");
    });
    expect(title).not.toHaveTextContent("Open document");

    // 2. Primary summary fields show plain-English labels, formatted currency, and ISO dates at top
    const summary = await screen.findByTestId("record-summary-fields");
    expect(summary).toHaveTextContent("Invoice #");
    expect(summary).toHaveTextContent("IN00000366");
    expect(summary).toHaveTextContent("Customer code");
    expect(summary).toHaveTextContent("CUST01");
    expect(summary).toHaveTextContent("Invoice total");
    expect(summary).toHaveTextContent("Amount due");
    expect(summary).toHaveTextContent("Subtotal");
    expect(summary).toHaveTextContent("Tax");
    expect(summary).toHaveTextContent("$64,103.36");
    expect(summary).toHaveTextContent("$56,728.64");
    expect(summary).toHaveTextContent("$7,374.72");
    expect(summary).toHaveTextContent("2026-04-15");
    expect(summary).toHaveTextContent("2026-05-15");
    expect(summary).toHaveTextContent("Paid");
    expect(summary).toHaveTextContent("No");

    // Raw composite Record key (Pk) is extracted into Invoice # / Customer code and tucked in raw ERP fields
    const labels = Array.from(summary.querySelectorAll("dt")).map((el) => el.textContent);
    expect(labels[0]).toBe("Invoice #");
    expect(labels).not.toContain("Record key");
    expect(summary).not.toHaveTextContent("CUST01 | IN00000366");

    // 3. Zero-value secondary buckets (Amtbase2..5, Amtdisc) & internal audit/flag columns are hidden by default
    expect(summary).not.toHaveTextContent(/Amtbase2hc/i);
    expect(summary).not.toHaveTextContent(/Amtbase5tc/i);
    expect(summary).not.toHaveTextContent(/Amtdischc/i);
    expect(summary).not.toHaveTextContent(/Audtuser/i);
    expect(summary).not.toHaveTextContent(/Cntbtch/i);
    expect(summary).not.toHaveTextContent(/Swjob/i);

    const rawDetails = screen.getByTestId("record-raw-fields");
    expect(rawDetails).not.toHaveAttribute("open");
    expect(rawDetails).toHaveTextContent(/All raw ERP fields \(\d+\)/);
    expect(screen.queryByText("Amtbase2hc")).toBeNull();

    // Expanding All raw ERP fields reveals the suppressed columns cleanly
    await userEvent.click(within(rawDetails).getByText(/All raw ERP fields/i));
    expect(rawDetails).toHaveAttribute("open");
    expect(within(rawDetails).getByText("Pk")).toBeInTheDocument();
    expect(within(rawDetails).getByText("Amtbase2hc")).toBeInTheDocument();
    expect(within(rawDetails).getByText("Audtuser")).toBeInTheDocument();

    // 4. Always-clickable action bar: Open full record + Copy ref + On-prem Sage 300 badge
    const openFull = screen.getByTestId("record-open-full");
    expect(openFull).toHaveTextContent("Open full record");
    expect(openFull).toHaveAttribute("href", "/source?handle=sage%3A%2F%2FAROBL%2FCUST01%7CIN00000366");

    const onPremBadge = screen.getByTestId("record-onprem-badge");
    expect(onPremBadge).toHaveTextContent("On-prem Sage 300 · Ref IN00000366");
    expect(screen.queryByTestId("record-open-external")).toBeNull();

    const copyBtn = screen.getByTestId("record-copy-ref");
    expect(copyBtn).toHaveTextContent("Copy ref");
    await userEvent.click(copyBtn);
    expect(writeText).toHaveBeenCalledWith("IN00000366");
    expect(copyBtn).toHaveTextContent("Copied!");
  });

  it("renders primary Open in <System> external link alongside Open full record when external_url exists", async () => {
    render(<RecordSheet handle="sharepoint://drv-1/DOC99" onClose={vi.fn()} />);

    const ext = await screen.findByTestId("record-open-external");
    expect(ext).toHaveTextContent("Open in SharePoint");
    expect(ext).toHaveAttribute("href", "https://contoso.sharepoint.com/sites/Ops/Q2_Shipment_Summary.pdf");

    const openFull = screen.getByTestId("record-open-full");
    expect(openFull).toHaveAttribute("href", "/po/PO100432");
    expect(screen.queryByTestId("record-onprem-badge")).toBeNull();
  });

  it("keeps distinct HC/TC rows when currencies differ and resolves exact routes for every handle type", () => {
    const split = splitSummaryAndRawFields([
      ["Idinvc", "IN00009911"],
      ["Namcust", "Northline Labs"],
      ["Codecurn", "USD"],
      ["Amtinvhc", "13650.000"],
      ["Amtinvtc", "10000.000"],
      ["Amtbase2hc", "0.000"],
      ["Swpaid", "1"],
    ]);

    expect(split.summary).toContainEqual(["Invoice #", "IN00009911"]);
    expect(split.summary).toContainEqual(["Customer", "Northline Labs"]);
    expect(split.summary).toContainEqual(["Paid", "Yes"]);
    expect(split.summary).toContainEqual(["Invoice total (CAD / functional)", "CAD $13,650.00"]);
    expect(split.summary).toContainEqual(["Invoice total (doc currency)", "USD $10,000.00"]);
    expect(split.raw).toContainEqual(["Amtbase2hc", "0.000"]);

    expect(pageHrefFromHandle("sage://AROBL/CUST01|IN00000366")).toBe("/source?handle=sage%3A%2F%2FAROBL%2FCUST01%7CIN00000366");
    expect(pageHrefFromHandle("filemaker://orders/PO100109")).toBe("/po/PO100109");
    expect(pageHrefFromHandle("api://sage.oe_order_header/OR1000152752")).toBe("/source?handle=api%3A%2F%2Fsage.oe_order_header%2FOR1000152752");
    expect(pageHrefFromHandle("sage://AROBL/opaque-row-7")).toBe("/source?handle=sage%3A%2F%2FAROBL%2Fopaque-row-7");
  });

  it("displays Invoice total prominently in summary for Sage 300 APOBL rows using amtinvchc/amtinvctc", () => {
    const split = splitSummaryAndRawFields(
      [
        ["idinvc", "5099056"],
        ["idvend", "ROBE11"],
        ["codecurn", "USD"],
        ["amtinvchc", "3781.50"],
        ["amtinvctc", "2775.00"],
        ["amtduehc", "0"],
        ["amtduetc", "0"],
        ["swpaid", "1"],
      ],
      { system: "Sage", handle: "sage://APOBL/ROBE11|5099056" },
    );

    expect(split.summary).toContainEqual(["Invoice #", "5099056"]);
    expect(split.summary).toContainEqual(["Supplier code", "ROBE11"]);
    expect(split.summary).toContainEqual(["Paid", "Yes"]);
    expect(split.summary).toContainEqual(["Invoice total (CAD / functional)", "CAD $3,781.50"]);
    expect(split.summary).toContainEqual(["Invoice total (doc currency)", "USD $2,775.00"]);
    expect(split.summary).toContainEqual(["Amount due", "USD $0.00"]);
    expect(split.raw.map(([k]) => k)).not.toContain("amtinvchc");
    expect(split.raw.map(([k]) => k)).not.toContain("amtinvctc");
  });

  it("lists matching files beside records, each opening on its own, with no All-files list page", async () => {
    render(<SearchSheet open onOpen={vi.fn()} onRecord={vi.fn()} tell={vi.fn()} nav={NAV} />);
    const input = await screen.findByRole("combobox", { name: "Search or ask" });
    await userEvent.type(input, "COA");
    expect(await screen.findByText("COA glycerin.pdf")).toBeInTheDocument();
    expect(screen.getByText("SharePoint Quality")).toBeInTheDocument();
    expect(screen.queryByText(/All files/)).toBeNull();
    expect(screen.queryByText(/named like/)).toBeNull();
  });

  it.each([
    { amount: null, expected: "No price on record" },
    { amount: "0.00", expected: "0.00 USD" },
    { amount: "1234.56", expected: "1,234.56 USD" },
  ])("preserves the PO Total fact and its supplied value ($expected)", async ({ amount, expected }) => {
    const handle = "bc://co/prod/purchaseOrders/PO100414-self";
    const key = `purchase_order::${handle}`;
    const page = BIZ_FIXTURES[key];
    const value = amount === null
      ? { text: expected, hidden: false }
      : { money: { amount, currency: "USD" }, hidden: false };
    BIZ_FIXTURES[key] = { ...page, facts: [...page.facts, { label: "Total", value }] };
    try {
      render(<RecordSheet handle={handle} onClose={vi.fn()} />);
      const peek = within(await screen.findByTestId("order-peek"));
      expect(peek.getByText("Total").nextElementSibling).toHaveTextContent(expected);
      expect(peek.queryByText("Invoice total")).toBeNull();
    } finally {
      BIZ_FIXTURES[key] = page;
    }
  });

  it("hides Also numbered in RecordSheet when the alias repeats the primary PO header", async () => {
    render(<RecordSheet handle="bc://co/prod/purchaseOrders/PO100414-self" onClose={vi.fn()} />);
    const title = await screen.findByTestId("record-sheet-title");
    await waitFor(() => expect(title).toHaveTextContent("PO100414"));
    const peek = await screen.findByTestId("order-peek");
    expect(peek).toHaveTextContent("Actera Ingredients");
    expect(within(peek).queryByText("Also numbered")).toBeNull();
  });

  it("replaces self-alias in RecordSheet with the genuine alternate number when header and BizPage titles differ", async () => {
    render(<RecordSheet handle="bc://co/prod/purchaseOrders/PO100414-alt" onClose={vi.fn()} />);
    const title = await screen.findByTestId("record-sheet-title");
    await waitFor(() => expect(title).toHaveTextContent("PO100414"));
    const peek = await screen.findByTestId("order-peek");
    expect(within(peek).getByText("Also numbered")).toBeInTheDocument();
    expect(within(peek).getByText("PO5482")).toBeInTheDocument();
    expect(within(peek).queryByText("PO100414")).toBeNull();
  });

  it("surfaces Quotes & Pricing, Quality Holds & Batches, and Meetings & Briefs in Cmd+K Browse Records, and hides Quotes/Quality/Artifacts in View-As", async () => {
    render(<SearchSheet open onOpen={vi.fn()} onRecord={vi.fn()} tell={vi.fn()} nav={NAV} />);
    expect(await screen.findByText("Quotes & Pricing")).toBeInTheDocument();
    expect(screen.getByText("Quality Holds & Batches")).toBeInTheDocument();
    expect(screen.getByText("Deliverables & Form Fill")).toBeInTheDocument();
    expect(screen.getByText("Meetings & Briefs")).toBeInTheDocument();

    const input = await screen.findByRole("combobox", { name: "Search or ask" });
    await userEvent.type(input, "qc");
    expect(await screen.findByText("Quality Holds & Batches")).toBeInTheDocument();
    cleanup();

    // During View-As, /quotes, /quality and /artifacts are filtered out of Cmd+K Browse Records while /meetings stays
    setViewingAs({ key: "0123456789abcdef0123", name: "Vince" });
    try {
      render(<SearchSheet open onOpen={vi.fn()} onRecord={vi.fn()} tell={vi.fn()} nav={NAV} />);
      expect(await screen.findByText("Meetings & Briefs")).toBeInTheDocument();
      expect(screen.queryByText("Quotes & Pricing")).toBeNull();
      expect(screen.queryByText("Quality Holds & Batches")).toBeNull();
      expect(screen.queryByText("Deliverables & Form Fill")).toBeNull();
    } finally {
      setViewingAs(null);
    }
  });
});
