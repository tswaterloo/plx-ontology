import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cleanMessageText,
  cleanSenderName,
  parseMessageParts,
  senderInitials,
  unwrapSafeLink,
} from "./clean-message";
import { CleanMessageBody, readableBody, SourceDocument } from "../source-view";
import { Sheet } from "../ui/sheet";
import { cleanPeekFields, resolveBizPeekTarget, sanitizePeekValue } from "@/app/(w)/shell-sheets";
import { describeLinkedMessage, ObjectView, ThreadRow } from "../object-view";
import { MeetingSheet } from "../meetings/meeting-sheet";
import { TeamDashboard } from "../team/dashboard";
import type { LinkedItem, ObjectPage, SourceView, TeamPerson, TeamView, UpcomingMeeting } from "@/lib/types";
import type { Thread } from "@/lib/record";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  usePathname: () => "/",
  useSearchParams: () => new URLSearchParams(),
}));

afterEach(() => cleanup());

describe("Mail & Teams message sanitizer (clean-message + readableBody)", () => {
  it("strips both complete and server-truncated [cid:...] image markers", () => {
    const raw =
      "Hi team,\n[cid:image001.png@01DA1234.567890AB] Please check lot 4410.\nSignature logo [cid:c86b90ec-cbc4-";
    const cleaned = readableBody(raw);
    expect(cleaned).toContain("Hi team,");
    expect(cleaned).toContain("Please check lot 4410.");
    expect(cleaned).not.toContain("[cid:");
    expect(cleaned).not.toContain("c86b90ec");
  });

  it("unwraps Outlook SafeLinks into real URLs, drops tracking/image SafeLinks, and never emits (link)", () => {
    const goodSafe =
      "https://can01.safelinks.protection.outlook.com/?url=https%3A%2F%2Fportal.blulabs.com%2Forders%2FSO100234&data=05%7C02%7Cabc";
    const imgSafe =
      "https://nam11.safelinks.protection.outlook.com/?url=https%3A%2F%2Fcdn.example.com%2Fbadge.png&data=05";

    expect(unwrapSafeLink(goodSafe)).toEqual({
      url: "https://portal.blulabs.com/orders/SO100234",
      drop: false,
    });
    expect(unwrapSafeLink(imgSafe).drop).toBe(true);

    const raw = `Review the order <${goodSafe}> and ignore badge <${imgSafe}>.`;
    const cleaned = cleanMessageText(raw);
    expect(cleaned).toContain("https://portal.blulabs.com/orders/SO100234");
    expect(cleaned).not.toContain("safelinks.protection.outlook.com");
    expect(cleaned).not.toContain("(link)");
    expect(cleaned).not.toContain("badge.png");
  });

  it("folds quoted reply chains (On ... wrote:, Original Message, Outlook From/Sent/To, > lines)", () => {
    const gmailReply = [
      "Confirmed — shipping Friday morning.",
      "",
      "On Mon, Oct 5, 2026 at 2:30 PM Jane Doe <jane@supplier.com> wrote:",
      "> Can you confirm when PO 106093 ships?",
      "> Thanks!",
    ].join("\n");

    const p1 = parseMessageParts(gmailReply, { isEmail: true });
    expect(p1.main).toBe("Confirmed — shipping Friday morning.");
    expect(p1.quoted).toContain("Can you confirm when PO 106093 ships?");

    const outlookReply = [
      "Approved for release.",
      "",
      "From: Jane Doe <jane@supplier.com>",
      "Sent: Monday, October 5, 2026 2:30 PM",
      "To: Purchasing <purchasing@blulabs.com>",
      "Subject: Re: PO 106093",
      "",
      "Please approve release of batch BC-26323F.",
    ].join("\n");

    const p2 = parseMessageParts(outlookReply, { isEmail: true });
    expect(p2.main).toBe("Approved for release.");
    expect(p2.quoted).toContain("Please approve release of batch BC-26323F.");

    render(<CleanMessageBody text={gmailReply} isEmail />);
    expect(screen.getByTestId("source-text")).toHaveTextContent("Confirmed — shipping Friday morning.");
    expect(screen.queryByTestId("quoted-message-body")).toBeNull();
    fireEvent.click(screen.getByTestId("toggle-quoted-message"));
    expect(screen.getByTestId("quoted-message-body")).toHaveTextContent("Can you confirm when PO 106093 ships?");
  });

  it("folds external-sender banners and confidentiality disclaimers behind a collapsed toggle", () => {
    const raw = [
      "CAUTION: This email originated from outside the organization. Do not click links or open attachments.",
      "",
      "Pallet arrives tomorrow at 09:00.",
      "",
      "CONFIDENTIALITY NOTICE: This email and any attachments are strictly confidential and intended only for the addressee.",
    ].join("\n");

    const parsed = parseMessageParts(raw, { isEmail: true });
    expect(parsed.main).toBe("Pallet arrives tomorrow at 09:00.");
    expect(parsed.disclaimer).toContain("CAUTION: This email originated from outside");
    expect(parsed.disclaimer).toContain("CONFIDENTIALITY NOTICE");

    render(<CleanMessageBody text={raw} isEmail />);
    expect(screen.getByTestId("source-text")).toHaveTextContent("Pallet arrives tomorrow at 09:00.");
    expect(screen.queryByTestId("disclaimer-body")).toBeNull();
    fireEvent.click(screen.getByTestId("toggle-disclaimer"));
    expect(screen.getByTestId("disclaimer-body")).toHaveTextContent("CONFIDENTIALITY NOTICE");
  });

  it("cleans Teams avatars (stripping Team chat parentheticals), renders @mentions & channel pill, and folds AADSTS dumps", () => {
    expect(cleanSenderName("Vince Alton (Team chat)")).toBe("Vince Alton");
    expect(senderInitials("Vince Alton (Team chat)")).toBe("VA");

    const teamsView: SourceView = {
      handle: "graph-teams://chat/m1",
      system: "Teams",
      label: "Teams message",
      kind: "record",
      title: "Login issue",
      text: [
        "Hey @Vince Alton can you check the connector?",
        "",
        "AADSTS50076: Due to a configuration change made by your administrator, you must use multi-factor authentication.",
        "Request Id: 8a12b34c-1111-2222-3333-444455556666",
        "Correlation Id: 9f88e77d-aaaa-bbbb-cccc-ddddeeeeffff",
        "Timestamp: 2026-11-29T14:22:00Z",
      ].join("\n"),
      fields: {
        "row.from": "Maria Hooper (Team chat)",
        "row.channel_name": "IT Support",
        "row.web_url": "https://teams.microsoft.com/l/message/123",
      },
      as_of: "2026-11-29T14:22:00Z",
      text_offset: 0,
      next_offset: null,
      changed_since: false,
      access_label: null,
    };

    render(<SourceDocument view={teamsView} text={teamsView.text!} />);
    expect(screen.getByTestId("teams-avatar")).toHaveTextContent("MH");
    expect(screen.getByTestId("teams-channel-badge")).toHaveTextContent("IT Support");
    expect(screen.getByTestId("teams-mention")).toHaveTextContent("@Vince Alton");
    expect(screen.getByTestId("source-open-external")).toHaveTextContent("Open in Teams");
    expect(screen.getByTestId("source-open-external")).toHaveAttribute("href", "https://teams.microsoft.com/l/message/123");
    // AADSTS error dump folded into Technical details
    expect(screen.getByTestId("source-text")).not.toContainHTML("Correlation Id:");
    const tech = screen.getByTestId("message-technical-block");
    expect(tech).toHaveTextContent("Technical details");
    expect(tech).not.toHaveTextContent("Correlation Id:");
    fireEvent.click(within(tech).getByRole("button"));
    expect(tech).toHaveTextContent("Correlation Id: 9f88e77d-aaaa-bbbb-cccc-ddddeeeeffff");
  });

  it("renders SourceDocument for Email with single channel badge, Outlook link, and thread context", () => {
    const emailView: SourceView = {
      handle: "graph-mail://box/m42",
      system: "Email",
      label: "Email message",
      kind: "record",
      title: "PO 106093 ETA",
      text: "Updated ETA is Thursday.",
      fields: {
        "row.from": "Jane Doe <jane@dsm.com>",
        "row.to": "purchasing@blulabs.com",
        "row.subject": "PO 106093 ETA",
        "row.web_url": "https://outlook.office.com/mail/id/AAk123",
        "row.thread_messages": JSON.stringify([
          { sender: "Dana Price", at: "2026-11-28T10:00:00Z", body: "Following up on PO 106093." },
        ]),
      },
      as_of: "2026-11-29T10:00:00Z",
      text_offset: 0,
      next_offset: null,
      changed_since: false,
      access_label: null,
      // the server's link through the reader's own copy (a stored link alone is never shown)
      external_url: "https://outlook.office.com/mail/id/AAk123",
      external_label: "Open in Outlook",
    };

    render(<SourceDocument view={emailView} text={emailView.text!} />);
    // Single clean channel badge (no redundant "Mail · Email" double label)
    expect(screen.getByTestId("source-channel-badge")).toHaveTextContent(/^Email$/);
    expect(screen.getByTestId("source-open-external")).toHaveTextContent("Open in Outlook");
    expect(screen.getByTestId("source-thread-context")).toHaveTextContent("Dana Price");
    expect(screen.getByTestId("source-thread-context")).toHaveTextContent("Following up on PO 106093.");
  });
});

describe("RecordSheet field deduplication & BizPage peek scheme resolution", () => {
  it("resolves rich BizPage peek targets across api://, bc://, /object/, /account, and /order", () => {
    expect(resolveBizPeekTarget("Batch:portal.app_batch_record:BC-26323F", null)).toEqual({
      kind: "batch",
      key: { record: "Batch:portal.app_batch_record:BC-26323F" },
    });
    expect(resolveBizPeekTarget("bc://prod/co/customers/C01100", "/account?kind=customer&h=bc%3A%2F%2Fprod%2Fco%2Fcustomers%2FC01100")).toEqual({
      kind: "customer",
      key: { h: "bc://prod/co/customers/C01100" },
    });
    expect(resolveBizPeekTarget("bc://prod/co/vendors/V0042", null)).toEqual({
      kind: "supplier",
      key: { h: "bc://prod/co/vendors/V0042" },
    });
    expect(resolveBizPeekTarget("api://public.app_sales_order/OR1000153737", null)).toEqual({
      kind: "sales_order",
      key: { h: "api://public.app_sales_order/OR1000153737" },
    });
    expect(resolveBizPeekTarget("raw-handle", "/object/Supplier/Supplier%3Abc%3AV0042")).toEqual({
      kind: "supplier",
      key: { record: "Supplier:bc:V0042" },
    });
  });

  it("deduplicates redundant IDs, combines quantity + unit, strips namespace prefixes, and collapses repeated tokens", () => {
    expect(sanitizePeekValue("bc:C01100")).toBe("C01100");
    expect(sanitizePeekValue("portal:BC-19094B")).toBe("BC-19094B");
    expect(sanitizePeekValue("filemaker:1042")).toBe("1042");
    expect(sanitizePeekValue("sage:V009")).toBe("V009");
    expect(sanitizePeekValue("OR1000153737 OR1000153737")).toBe("OR1000153737");

    const cleaned = cleanPeekFields([
      ["Batch code", "portal:BC-26323F"],
      ["Lot number", "BC-26323F"],
      ["Batch number", "BC-26323F"],
      ["Code", "bc:C01100"],
      ["ERP code", "C01100"],
      ["Quantity", "135"],
      ["Quantity unit", "ea"],
      ["Sales order", "OR1000153737 OR1000153737"],
    ]);

    expect(cleaned).toEqual([
      ["Batch code", "BC-26323F"],
      ["Code", "C01100"],
      ["Quantity", "135 ea"],
      ["Sales order", "OR1000153737"],
    ]);
  });
});

describe("ThreadRow clean display (no Undated repeated-subject rows, no generic Teams labels)", () => {
  it("renders sender, clean snippet, and fallback sent_at timestamp instead of Undated repeated subjects", () => {
    const items: LinkedItem[] = [
      {
        kind: "email",
        label: "Re: EUROF11 shipment",
        at: null,
        source: {
          system: "Email",
          handle: "graph-mail://box/m1",
          label: "Email message",
          quote: "Hi [cid:abc-123- ETA is now Friday.",
          fields: {
            "row.from": "Jane Doe <jane@eurof11.com>",
            "row.sent_at": "2026-11-28T15:30:00Z",
          },
        },
      },
      {
        kind: "email",
        label: "Re: EUROF11 shipment",
        at: null,
        source: {
          system: "Email",
          handle: "graph-mail://box/m2",
          label: "Email message",
          fields: {
            "row.from": "Dana Price <dana@blulabs.com>",
            "row.created_at": "2026-11-27T11:00:00Z",
            "row.body_preview": "Could you share the revised delivery window?",
          },
        },
      },
    ];

    const meta = describeLinkedMessage(items[0]);
    expect(meta.sender).toBe("Jane Doe");
    expect(meta.snippet).toBe("Hi ETA is now Friday.");
    expect(meta.formattedTime).toBeTruthy();

    const thread: Thread = {
      subject: "EUROF11 shipment",
      count: 2,
      latest: null,
      kind: "email",
      items,
    };

    render(<ul><ThreadRow t={thread} /></ul>);
    fireEvent.click(screen.getByRole("button"));
    const childRows = screen.getAllByTestId("thread-child-row");
    expect(childRows).toHaveLength(2);
    expect(childRows[0]).toHaveTextContent("Jane Doe");
    expect(childRows[0]).toHaveTextContent("Hi ETA is now Friday.");
    expect(childRows[0].textContent).not.toContain("Undated");
    expect(childRows[0].textContent).not.toContain("Re: EUROF11 shipment");
    expect(childRows[1]).toHaveTextContent("Dana Price");
    expect(childRows[1]).toHaveTextContent("Could you share the revised delivery window?");
  });

  it("replaces generic 'Teams message naming this PO' with sender + channel + quoted snippet", () => {
    const item: LinkedItem = {
      kind: "teams",
      label: "Teams message naming this PO",
      at: "2026-11-28T14:00:00Z",
      source: {
        system: "Teams",
        handle: "graph-teams://chat/t1",
        label: "Teams message",
        quote: "PO 106093 customs cleared this morning",
        fields: {
          "row.from": "Vince Alton (Team chat)",
          "row.channel_name": "Purchasing Ops",
        },
      },
    };
    const thread: Thread = {
      subject: "Teams message naming this PO",
      count: 1,
      latest: "2026-11-28T14:00:00Z",
      kind: "teams",
      items: [item],
    };

    render(<ul><ThreadRow t={thread} /></ul>);
    const row = screen.getByTestId("thread-row");
    expect(row).not.toHaveTextContent("Teams message naming this PO");
    expect(row).toHaveTextContent("Vince Alton in Purchasing Ops");
    expect(row).toHaveTextContent("PO 106093 customs cleared this morning");
  });
});

describe("Unified Sheet drawer stacking & MeetingSheet single title", () => {
  it("stacks nested Sheet views inside the parent drawer with a Back button instead of spawning a second dialog", () => {
    const onChildClose = vi.fn();
    render(
      <Sheet open onOpenChange={() => {}} title="Parent Drawer">
        <div>Parent body</div>
        <Sheet open onOpenChange={(o) => !o && onChildClose()} title="Child Evidence">
          <div>Child body</div>
        </Sheet>
      </Sheet>,
    );

    // Only ONE dialog / drawer container exists in the DOM (zero drawer-on-drawer stacking!)
    expect(screen.getAllByTestId("evidence-drawer")).toHaveLength(1);
    expect(screen.getByText("Child body")).toBeInTheDocument();
    const backBtn = screen.getByTestId("sheet-back");
    fireEvent.click(backBtn);
    expect(onChildClose).toHaveBeenCalledTimes(1);
  });

  it("renders Private event title once in MeetingSheet (no duplicate header + body title)", () => {
    const priv = {
      object: { object_id: "CalendarEvent:demo:2", type: "CalendarEvent", label: "Secret", open_url: "/object/CalendarEvent/2" },
      start: "2026-11-30T15:00:00Z",
      end: "2026-11-30T15:30:00Z",
      brief_url: "/meetings/brief/CalendarEvent/2",
      organizer: null,
      attendees: [],
      open_items: [],
      private: true,
    } as unknown as UpcomingMeeting;

    render(<MeetingSheet meeting={priv} now={new Date("2026-11-29T12:00:00Z")} onClose={() => undefined} />);
    const sheet = screen.getByTestId("meeting-sheet");
    expect(within(sheet).getAllByText("Private event")).toHaveLength(1);
  });

  it("deduplicates History vs Conversations on record pages so an email thread never appears twice", async () => {
    const emailThread: LinkedItem = {
      kind: "email",
      label: "PO 106093 delivery update",
      at: "2026-11-28T10:00:00Z",
      source: {
        system: "Email",
        handle: "graph-mail://box/m-dup-1",
        label: "Email message",
        fields: { "row.from": "Jane Doe <jane@dsm.com>", "row.sent_at": "2026-11-28T10:00:00Z" },
      },
    };
    const page = {
      object_id: "SalesOrder:demo:SO-1",
      type: "SalesOrder",
      label: "SO-1",
      summary: "",
      status: { state: "read", text: "Open", sources: [] },
      freshness: {},
      complete: true,
      facts: [],
      related: [],
      linked: [emailThread],
      timeline: [
        { at: "2026-11-20T09:00:00Z", system: "BC", title: "Order created" },
        { at: "2026-11-28T10:00:00Z", system: "Email", title: "PO 106093 delivery update" },
      ],
    } as unknown as ObjectPage;

    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify(page), { status: 200, headers: { "Content-Type": "application/json" } })),
    );

    render(<ObjectView type="SalesOrder" id="SalesOrder:demo:SO-1" />);
    const linked = await screen.findByTestId("linked");
    expect(linked).toHaveTextContent("Conversations (Mail & Teams)");
    expect(linked).toHaveTextContent("PO 106093 delivery update");

    const history = screen.getByTestId("history");
    expect(history).toHaveTextContent("Order created");
    expect(history).not.toHaveTextContent("PO 106093 delivery update");
    vi.unstubAllGlobals();
  });

  it("renders Team Person drawer without duplicate visible name heading and its own open counts (no fixed Planner read)", async () => {
    const vince = {
      key: "emp:vince",
      name: "Vince Alton",
      self: false,
      team: "Operations",
      roles: ["VP Operations"],
      d7: { mail_sent: 10 },
      d28: { mail_sent: 40 },
      awaiting_reply: 3,
      tasks: 1,
      alerts: 2,
      alerts_closed: 5,
      replies_28: 12,
      trend: Array(28).fill(1),
      hours: Array(24).fill(0),
    } as TeamPerson;
    const teamView: TeamView = {
      scope: "everyone",
      state: "ready",
      as_of: "2026-11-29T08:00:00Z",
      window_to: "2026-11-29",
      note: "",
      coverage: [],
      people: [vince],
    };

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string | URL) => {
        const s = String(url);
        if (s.includes("planner_open")) {
          return new Response(
            JSON.stringify({
              columns: ["person", "department", "open_tasks", "overdue"],
              rows: [["Vince Alton", "Operations", "6", "1"]],
              people: ["emp:vince"],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        return new Response(
          JSON.stringify({ person: vince, items: [], withheld: 0, truncated: false, timeline: [], partners: [] }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }),
    );

    render(<TeamDashboard data={teamView} />);
    await screen.findByTestId("team-row");
    fireEvent.click(screen.getByTestId("team-row"));
    const drawer = await screen.findByTestId("evidence-drawer");
    // Top bar shows "Team member" (not a second visible "Vince Alton" heading); visible name appears once in hero header
    expect(drawer).toHaveTextContent("Team member");
    const visibleNameNodes = within(drawer)
      .getAllByText("Vince Alton")
      .filter((el) => !el.className.includes("sr-only"));
    expect(visibleNameNodes).toHaveLength(1);
    // the row's own counts (owner 12-09: the fixed planner_open built-in is not read): 1 task, 2 alerts
    expect(drawer).toHaveTextContent("Open tasks 1");
    expect(drawer).toHaveTextContent("Other alerts 2");
    expect(vi.mocked(fetch).mock.calls.some(([u]) => String(u).includes("planner_open"))).toBe(false);
    vi.unstubAllGlobals();
  });
});
