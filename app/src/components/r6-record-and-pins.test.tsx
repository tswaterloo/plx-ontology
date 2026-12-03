import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const nav = vi.hoisted(() => ({ path: "/", search: "" }));
vi.mock("next/navigation", () => ({
  useParams: () => ({}),
  usePathname: () => nav.path,
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(nav.search),
}));

vi.mock("@/components/auth", () => ({
  RequireAuth: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  useAuth: () => ({
    state: {
      status: "signed-in",
      config: { mode: "dev" },
      me: { principal: "emp:owner", display_name: "Alex Owner", auth: "dev", dev_mode: true, owner: true, roles: ["owner", "purchasing"] },
    },
  }),
}));

vi.mock("@/app/(main)/live", () => ({
  useLoad: () => ({ data: null, error: null, busy: false, refresh: vi.fn() }),
}));

vi.mock("@/app/(w)/glass", () => ({
  GLASS_PRESETS: {
    sidebar: { bezel: 20, depth: 24, blur: 10 },
    panel: { bezel: 16, depth: 20, blur: 10 },
    pill: { bezel: 14, depth: 18, blur: 8 },
    bar: { bezel: 14, depth: 16, blur: 8 },
  },
  useGlass: () => () => undefined,
  useLiquidGlide: () => ({ current: null }),
  LiquidGlidePill: () => null,
}));

vi.mock("@/app/(w)/backdrop", () => ({
  Backdrop: () => null,
}));

vi.mock("@/components/desktop-bridge", () => ({
  DesktopBridge: () => null,
}));

vi.mock("@/components/view-as", () => ({
  ViewAsBar: () => null,
  switchTo: vi.fn(),
}));

vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  getSidebar: () => Promise.resolve({ counts: {} }),
  getHomeNeeds: () => Promise.resolve({ items: [] }),
  getAssistJobs: () => Promise.resolve({ jobs: [] }),
  getAutopilotDrafts: () => Promise.resolve({ items: [] }),
  getSuggestions: () => Promise.resolve({ suggestions: [] }),
  getActionStates: () => Promise.resolve({ states: [] }),
  getOpsAlarms: () => Promise.resolve({ configured: false, open: [] }),
  getOpsProblemOpen: () => Promise.resolve(false),
  logSaved: () => Promise.resolve(),
  markShellHydrated: () => undefined,
  afterPageReads: () => Promise.resolve(),
  prefetchRecord: () => undefined,
  prefetchRouteData: () => undefined,
  shouldSkipPrefetch: () => true,
  peekFresh: () => undefined,
  peekSessionFresh: () => undefined,
}));

import { WShell } from "@/app/(w)/shell";
import { SidebarNav } from "./shell";
import { ObjectView } from "./object-view";
import { MeetingSheet } from "./meetings/meeting-sheet";
import { KindSections } from "./record/kind-sections";
import { Property } from "./record/parts";
import { defaultPins, togglePin } from "@/lib/pins";
import { extractMessageRecord, technicalFactsOf } from "@/lib/record";
import { clearSavedFor, setSavedUser } from "@/lib/saved";
import type { ObjectPage, UpcomingMeeting } from "@/lib/types";

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

const fact = (text: string, field = "x") => ({
  text,
  sources: [{ system: "Email" as const, handle: `graph-mail://box/msg@${field}`, label: "Email", fields: { [field]: "v" } }],
  check: "read_from_record",
});

const baseObject = (type: string, label: string, over: Partial<ObjectPage> = {}): ObjectPage =>
  ({
    object_id: `${type}:demo:1`,
    type,
    label,
    summary: "",
    status: { state: "read", text: "Read", sources: [] },
    freshness: {},
    complete: true,
    facts: [],
    related: [],
    linked: [],
    timeline: [],
    ...over,
  }) as unknown as ObjectPage;

beforeEach(() => {
  window.localStorage.clear();
  setSavedUser("employee:r6");
  nav.path = "/";
  nav.search = "";
});

afterEach(() => {
  clearSavedFor("employee:r6");
  vi.unstubAllGlobals();
});

describe("R6 sidebar pins hygiene & 1-click unpin", () => {
  it("never seeds unsolicited default pins like /team#approvals", () => {
    expect(defaultPins({ owner: true })).toEqual([]);
    expect(defaultPins({ roles: ["purchasing", "customer_service", "finance"] })).toEqual([]);
    expect(defaultPins(null)).toEqual([]);
  });

  it("renders no Pinned section when the user has not pinned anything", () => {
    render(<SidebarNav me={{ owner: true, roles: ["purchasing"] }} late={null} />);
    expect(screen.queryByTestId("nav-pinned")).toBeNull();
  });

  it("shows full tooltip title and 1-click unpin button as a sibling (not nested inside <a>) in SidebarNav", async () => {
    const me = { owner: true, roles: ["purchasing"] };
    const longLabel = "Purchase orders awaiting supplier confirmation this week";
    togglePin({ href: "/records?kind=orders&status=awaiting", label: longLabel }, [], me);

    render(<SidebarNav me={me} late={null} />);
    const pinned = screen.getByTestId("nav-pinned");
    const link = within(pinned).getByRole("link", { name: longLabel });
    expect(link).toHaveAttribute("title", longLabel);

    const unpinBtn = within(pinned).getByRole("button", { name: `Unpin ${longLabel}` });
    expect(unpinBtn).toHaveAttribute("title", "Remove pin");
    expect(link.contains(unpinBtn)).toBe(false);

    await userEvent.click(unpinBtn);
    expect(screen.queryByTestId("nav-pinned")).toBeNull();
  });

  it("shows full tooltip title and 1-click unpin button in live WShell sidebar", async () => {
    const me = { owner: true, roles: ["owner", "purchasing"] };
    const longLabel = "Late cocoa butter purchase orders";
    togglePin({ href: "/records?q=cocoa", label: longLabel }, [], me);

    render(
      <WShell>
        <div>Body</div>
      </WShell>,
    );

    const pinned = await screen.findByTestId("nav-pinned");
    const link = within(pinned).getByRole("link", { name: longLabel });
    expect(link).toHaveAttribute("title", longLabel);

    const unpinBtn = within(pinned).getByRole("button", { name: `Unpin ${longLabel}` });
    expect(link.contains(unpinBtn)).toBe(false);

    await userEvent.click(unpinBtn);
    await waitFor(() => expect(screen.queryByTestId("nav-pinned")).toBeNull());
  });
});

describe("R6 toolbar single Ask CTA (no duplicate Open in Ask + Ask buttons)", () => {
  it("renders a single Open in Ask button on a PurchaseOrder record toolbar", async () => {
    const po = baseObject("PurchaseOrder", "PO100234", {
      facts: [fact("Status: Open", "status"), fact("Vendor name: DSM", "vendor_name")],
    });
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(json(po))));

    render(<ObjectView type="PurchaseOrder" id="PurchaseOrder:demo:1" />);
    expect(await screen.findByTestId("object-title")).toBeInTheDocument();

    const askLinks = screen
      .getAllByRole("link")
      .filter((a) => (a.getAttribute("href") ?? "").startsWith("/ask"));
    expect(askLinks).toHaveLength(1);
    expect(askLinks[0]).toHaveAttribute("data-testid", "record-open-in-ask");
  });

  it("renders only Open in Ask (no duplicate Ask about it) in MeetingSheet footer", () => {
    const meeting = {
      object: { object_id: "CalendarEvent:demo:1", type: "CalendarEvent", label: "Supplier review", open_url: "/object/CalendarEvent/1" },
      start: "2026-11-30T15:00:00Z",
      end: "2026-11-30T15:30:00Z",
      brief_url: "/meetings/brief/CalendarEvent/CalendarEvent:demo:1",
      organizer: { name: "Alex", email: "alex@blulabs.com", role: "organizer", response: "organizer" },
      attendees: [],
      open_items: [],
      private: false,
    } as unknown as UpcomingMeeting;

    render(<MeetingSheet meeting={meeting} now={new Date("2026-11-29T12:00:00Z")} onClose={() => undefined} />);
    expect(screen.getByTestId("meeting-sheet-open-ask")).toHaveTextContent("Open in Ask");
    expect(screen.queryByRole("link", { name: /Ask about it/i })).toBeNull();
  });
});

describe("R6 email/message reader card & global Details hygiene", () => {
  it("renders an Email as an executive MessageCard, hides [] and raw GUIDs from primary Details", async () => {
    const mailboxGuid = "63d8d890-05f2-4a46-a29b-9c7990d7b0d7";
    const bodyText =
      "Hi team,\n\nPlease confirm updated pricing for the organic cocoa butter shipment scheduled for Friday morning arrival at Toronto warehouse dock 3. The supplier noted a container inspection window between 09:00 and 11:30.";
    const emailObj = baseObject("Email", "Q4 Cocoa Butter Forecast", {
      facts: [
        fact("Subject: Q4 Cocoa Butter Forecast", "subject"),
        fact("Sender: juliana@blulabs.com", "sender"),
        fact('To addresses: ["ops@blulabs.com", "supply@blulabs.com"]', "to_addresses"),
        fact("Cc addresses: []", "cc_addresses"),
        fact("Sent at: 2026-11-28T14:30:00Z", "sent_at"),
        fact(`Body preview: ${bodyText}`, "body_preview"),
        fact(`Mailbox: ${mailboxGuid}`, "mailbox"),
      ],
    });
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(json(emailObj))));

    const msgView = extractMessageRecord(emailObj);
    expect(msgView?.cc).toEqual([]);
    expect(msgView?.to).toEqual(["ops@blulabs.com", "supply@blulabs.com"]);
    expect(technicalFactsOf(emailObj).map((t) => t.label)).toContain("Mailbox");

    render(<ObjectView type="Email" id="Email:demo:1" />);
    const card = await screen.findByTestId("message-record-card");
    expect(card).toHaveTextContent("juliana@blulabs.com");
    expect(card).toHaveTextContent("ops@blulabs.com, supply@blulabs.com");
    await waitFor(() => expect(card).toHaveTextContent("Please confirm updated pricing"));

    // Empty JSON array literal never rendered anywhere
    expect(document.body.textContent).not.toContain("[]");
    expect(card).not.toHaveTextContent("Cc");

    // Raw GUID never dumped into primary Details; moved to collapsed Technical details
    const summary = screen.getByTestId("summary");
    expect(within(summary).queryByRole("heading", { name: "Details" })).toBeNull();
    const tech = within(summary).getByTestId("technical-details") as HTMLDetailsElement;
    expect(tech.open).toBe(false);
    expect(tech).toHaveTextContent("Mailbox");
    expect(tech).toHaveTextContent(mailboxGuid);
  });

  it("top-aligns Property rows, applies safe anywhere wrapping, and stacks long text full-width", async () => {
    const shipment = baseObject("Shipment", "SH-901", {
      facts: [
        fact("Carrier contact: juliana@blulabs.com", "carrier_contact"),
        fact("Tracking tags: []", "tracking_tags"),
        fact("Metadata: {}", "metadata"),
        fact("External uuid: 63d8d890-05f2-4a46-a29b-9c7990d7b0d7", "external_uuid"),
        fact(
          "Notes: Customs clearance inspection completed.\n\nPallet weights verified across all four cold-chain lots before transfer to main storage.",
          "notes",
        ),
      ],
    });
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(json(shipment))));

    render(<ObjectView type="Shipment" id="Shipment:demo:1" />);
    const summary = await screen.findByTestId("summary");

    // Empty brackets/objects never shown anywhere
    expect(summary).not.toHaveTextContent("[]");
    expect(summary).not.toHaveTextContent("{}");
    expect(summary).not.toHaveTextContent("Tracking tags");
    expect(summary).not.toHaveTextContent("Metadata");

    // Carrier row uses items-start (not items-baseline) and anywhere wrapping
    const carrierValue = within(summary).getByText("juliana@blulabs.com").closest("dd");
    expect(carrierValue?.className).toContain("[overflow-wrap:anywhere]");
    expect(carrierValue?.parentElement?.className).toContain("items-start");
    expect(carrierValue?.parentElement?.className).not.toContain("items-baseline");

    // Notes long text renders stacked full-width (not inside 2-column grid)
    const notesValue = within(summary).getByText(/Customs clearance inspection completed/).closest("dd");
    expect(notesValue?.className).toContain("whitespace-pre-line");
    expect(notesValue?.parentElement?.className).not.toContain("grid-cols-");
  });

  it("strips empty [] and raw GUID rows in KindSections and stacks CalendarEvent agenda", () => {
    const ev = baseObject("CalendarEvent", "Q4 Sourcing Sync", {
      facts: [
        fact("Attendees: []", "attendees"),
        fact("Location: []", "location"),
        fact("Body preview: Review supplier lead times.\nConfirm contingency air freight options for December lots.", "body_preview"),
      ],
    });
    render(<KindSections obj={ev} />);
    const agenda = screen.getByTestId("kind-agenda");
    const dd = agenda.querySelector("dd");
    expect(dd?.className).toContain("whitespace-pre-line");
    expect(dd?.parentElement?.className).not.toContain("grid-cols-");
    expect(screen.getByTestId("kind-sections").textContent).not.toContain("[]");
  });

  it("Property supports explicit top-alignment and stacked prose layout", () => {
    const { container } = render(
      <dl>
        <Property label="Sender">juliana@blulabs.com</Property>
        <Property label="Body preview" stacked>
          {"First paragraph.\n\nSecond paragraph."}
        </Property>
      </dl>,
    );
    const rows = container.querySelectorAll("dl > div");
    expect(rows[0].className).toContain("items-start");
    expect(rows[1].className).not.toContain("grid-cols-");
    expect(rows[1].querySelector("dd")?.className).toContain("whitespace-pre-line");
  });
});
