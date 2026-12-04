import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AskChats } from "@/lib/types";

const api = vi.hoisted(() => ({ getAskChats: vi.fn(), updateAskChat: vi.fn(), getWorkThread: vi.fn() }));
vi.mock("@/lib/api", async (orig) => ({ ...(await orig<object>()), ...api }));

import { resetSessionCaches } from "@/lib/session-cache";
import { AskChatList, cleanChatTitle, compactAge } from "./ask-chats";

const hoursAgo = (h: number) => new Date(Date.now() - h * 3_600_000).toISOString();
const LIST: AskChats = {
  available: true,
  chats: [
    { conversation_id: "c2", title: "PO 90412 chase", named: true, pinned: true, questions: 3, last_at: hoursAgo(30), running: false },
    { conversation_id: "c1", title: "Which orders are late?", named: false, pinned: false, questions: 1, last_at: new Date(Date.now() - 60_000).toISOString(), running: false },
  ],
};

describe("Ask's chats list", () => {
  beforeEach(() => {
    resetSessionCaches("person");
    api.getAskChats.mockReset().mockResolvedValue(LIST);
    api.updateAskChat.mockReset();
    api.getWorkThread.mockReset();
  });

  it("lists pinned then recent with crisp sentence-case topic titles, each opening its chat, the open one marked", async () => {
    render(<AskChatList current="c1" onNew={() => undefined} />);
    const links = await screen.findAllByRole("link");
    expect(links.map((a) => [a.textContent?.replace(/\d+\s?\w+ ago|\d+m|\d+h|\d+d|now/g, "").trim(), a.getAttribute("href")])).toEqual([
      [expect.stringContaining("PO 90412 chase"), "/ask?c=c2"],
      [expect.stringContaining("Late orders"), "/ask?c=c1"],
    ]);
    expect(screen.getByText("Pinned")).toBeInTheDocument();
    expect(links[1]).toHaveAttribute("aria-current", "page");
  });

  it("searches names and questions on the server, and says when nothing matches", async () => {
    render(<AskChatList onNew={() => undefined} />);
    await screen.findByText("PO 90412 chase");
    api.getAskChats.mockResolvedValueOnce({ available: true, chats: [] });
    await userEvent.type(screen.getByLabelText("Search chats"), "croda");
    await waitFor(() => expect(api.getAskChats).toHaveBeenLastCalledWith("croda", expect.anything()));
    expect(await screen.findByText("No chat matches that.")).toBeInTheDocument();
  });

  it("deletes only after the person confirms, and starts a new chat when the open one goes", async () => {
    const onNew = vi.fn();
    api.updateAskChat.mockResolvedValue({ available: true, chats: [LIST.chats[0]] });
    render(<AskChatList current="c1" onNew={onNew} />);
    await screen.findByText("Late orders");
    await userEvent.click(screen.getByLabelText("More for Late orders"));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Delete" }));
    expect(api.updateAskChat).not.toHaveBeenCalled();
    expect(screen.getByText(/Your work log keeps the record/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Delete" }));
    expect(api.updateAskChat).toHaveBeenCalledWith("c1", { deleted: true });
    await waitFor(() => expect(screen.queryByText("Late orders")).toBeNull());
    expect(onNew).toHaveBeenCalled();
  });

  it("renames in place and pins from the menu", async () => {
    api.updateAskChat.mockResolvedValue(LIST);
    render(<AskChatList onNew={() => undefined} />);
    await screen.findByText("Late orders");
    await userEvent.click(screen.getByLabelText("More for Late orders"));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Rename" }));
    const box = screen.getByLabelText("Chat name");
    await userEvent.clear(box);
    await userEvent.type(box, "Late orders{Enter}");
    expect(api.updateAskChat).toHaveBeenCalledWith("c1", { name: "Late orders" });
    await userEvent.click(screen.getByLabelText("More for PO 90412 chase"));
    await act(async () => userEvent.click(await screen.findByRole("menuitem", { name: "Unpin" })));
    expect(api.updateAskChat).toHaveBeenCalledWith("c2", { pinned: false });
  });

  it("puts time in group headers and keeps clean relative age in the right column (never bare message counts)", async () => {
    render(<AskChatList onNew={() => undefined} />);
    await screen.findByText("Late orders");
    expect(screen.getByRole("region", { name: "Today" })).toHaveTextContent("Late orders");
    expect(screen.queryByText(/ago$/)).toBeNull();
    // Both rows render a crisp relative timestamp in the right column
    const ages = screen.getAllByTestId("chat-row-age");
    expect(ages).toHaveLength(2);
    for (const el of ages) {
      expect(el.textContent).toMatch(/^(?:now|\d+[mhdw]|\d+mo)$/);
    }
  });

  it("folds repeated questions into one row while STILL showing the relative timestamp in the right column", async () => {
    const again = [1, 2, 3].map((n) => ({
      conversation_id: `r${n}`,
      title: "Which open sales orders are late?",
      named: false,
      pinned: false,
      questions: 1,
      last_at: hoursAgo(n),
      running: false,
    }));
    api.getAskChats.mockResolvedValue({ available: true, chats: again });
    render(<AskChatList onNew={() => undefined} />);
    await screen.findByText("Open sales orders");
    expect(screen.getAllByRole("link")).toHaveLength(1);
    // Relative age is STILL rendered in the right column instead of a bare "3"
    expect(screen.getByTestId("chat-row-age")).toHaveTextContent("1h");
    await userEvent.click(screen.getByRole("button", { name: /Asked 3 times/ }));
    expect(screen.getAllByRole("link").map((a) => a.getAttribute("href"))).toEqual(["/ask?c=r1", "/ask?c=r2", "/ask?c=r3"]);
  });

  it("reaches every chat of a long list with no cap or show-more wall", async () => {
    const many = Array.from({ length: 150 }, (_, n) => ({
      conversation_id: `m${n}`,
      title: `Question ${n}`,
      named: false,
      pinned: false,
      questions: 1,
      last_at: hoursAgo(n / 10),
      running: false,
    }));
    api.getAskChats.mockResolvedValue({ available: true, chats: many });
    render(<AskChatList onNew={() => undefined} />);
    await screen.findByText("Question 0");
    // no IntersectionObserver in this environment: the whole list is drawn
    await waitFor(() => expect(screen.getAllByRole("link")).toHaveLength(150));
    expect(screen.queryByText(/Show 30 more|Show all/)).toBeNull();
  });

  it("shows a crisp spinner icon (zero colored status dots) on a chat that is actively running", async () => {
    api.getAskChats.mockResolvedValue({
      available: true,
      chats: [
        { conversation_id: "c_run", title: "Soapbox shipments", named: false, pinned: false, questions: 1, last_at: hoursAgo(0), running: true },
        LIST.chats[1],
      ],
    });
    render(<AskChatList current="c_run" onNew={() => undefined} />);
    await screen.findByText("Soapbox shipments");
    const indicators = screen.getAllByTestId("chat-running-indicator");
    expect(indicators).toHaveLength(1);
    expect(indicators[0]).toHaveAttribute("aria-label", "Working on an answer");
    expect(screen.queryByTestId("chat-running-dot")).toBeNull();
  });

  it("transforms raw conversational prompts into normal sentence-case topic titles while preserving acronyms", () => {
    expect(cleanChatTitle("What do I have to do this today")).toBe("Today's priorities");
    expect(cleanChatTitle("Anything that needs attention right now?")).toBe("Items needing attention");
    expect(cleanChatTitle("Chart and give me all info about azelis")).toBe("Azelis overview");
    expect(cleanChatTitle("Prepare me a document for our Q3 review")).toBe("Q3 review document");
    expect(cleanChatTitle("Whats going on with azelis right now")).toBe("Azelis status");
    expect(cleanChatTitle("Plot monthly revenue for 2026")).toBe("Monthly revenue 2026");
    expect(cleanChatTitle("Bar chart of our monthly sales")).toBe("Monthly sales chart");
    expect(cleanChatTitle("Which open sales orders are shipping late?")).toBe("Open sales orders");
    expect(cleanChatTitle("What did we invoice in USD last month?")).toBe("USD invoicing");
    expect(cleanChatTitle("Which supplier has the most overdue orders?")).toBe("Top supplier comparison");
    expect(cleanChatTitle("Our top 5 overdue purchase orders")).toBe("Top 5 overdue POs");
    expect(cleanChatTitle("Remember that I want amounts in USD")).toBe("Amounts in USD");
    expect(cleanChatTitle("Focus on Finance (general ledger): please show me overdue AR invoices")).toBe("Overdue AR invoices");
    expect(cleanChatTitle("can you list late POs by supplier")).toBe("Late POs by supplier");
    expect(cleanChatTitle("BOL and COA status for SKU 104 YTD ETA")).toBe("BOL and COA status for SKU 104 YTD");
    expect(cleanChatTitle("please keep exact", true)).toBe("please keep exact");
    expect(cleanChatTitle("No any other teamas messages? and why can you tell me why stuff was onyl ca")).toBe("Teamas messages");
    expect(cleanChatTitle("Can you figure out internal company culture score (create one)...")).toBe("Internal company culture score");

    const longClean = cleanChatTitle("Can you please show me all open purchase orders from Croda and explain why they are delayed");
    expect(longClean.length).toBeLessThanOrEqual(36);
    expect(longClean).not.toMatch(/\b(?:and|or|the|for|of|to|why|with|about)$/i);
    expect(longClean).toContain("Croda");

    // Proper nouns keep their capitalization and "Which of ..." / clause questions never mangle into broken fragments
    expect(cleanChatTitle("Which of Ross Pennino's open POs")).toBe("Ross Pennino's open POs");
    expect(cleanChatTitle("Which of Ross Pennino's open POs are late?")).toBe("Ross Pennino's open POs");
    expect(cleanChatTitle("Of Ross Pennino's open POs")).toBe("Ross Pennino's open POs");
    expect(cleanChatTitle("Of Ross Pennino's open POs", true)).toBe("Of Ross Pennino's open POs");
    expect(cleanChatTitle("Which customers owe us the most?")).toBe("Which customers owe us");
    expect(cleanChatTitle("Check Sage AP for Robertet and Sidia")).toBe("Sage AP for Robertet and Sidia");
    expect(cleanChatTitle("Follow up with Stephen about Stork")).toBe("Follow up with Stephen about Stork");

    const now = new Date("2026-11-26T12:00:00Z");
    expect(compactAge("2026-11-26T10:00:00Z", now)).toBe("2h");
    expect(compactAge("2026-11-23T12:00:00Z", now)).toBe("3d");
    expect(compactAge("2026-11-19T12:00:00Z", now)).toBe("1w");
  });

  it("renders a loading skeleton before chats arrive, stratifies into Pinned / Today / Yesterday / Previous 7 days / Previous 30 days / Older newest-first, and highlights active row", async () => {
    let resolveChats!: (v: AskChats) => void;
    api.getAskChats.mockImplementationOnce(() => new Promise<AskChats>((r) => { resolveChats = r; }));
    render(<AskChatList current="today-1" onNew={() => undefined} />);
    expect(screen.getByTestId("ask-chats-skeleton")).toBeInTheDocument();
    await waitFor(() => expect(api.getAskChats).toHaveBeenCalledTimes(1));

    const now = new Date();
    const daysAgo = (d: number, hour = 12) => new Date(now.getFullYear(), now.getMonth(), now.getDate() - d, hour, 0, 0).toISOString();
    const bucketed: AskChats = {
      available: true,
      chats: [
        // Deliberately unsorted to verify newest-first sorting within groups.
        { conversation_id: "old-1", title: "Q1 archive", named: false, pinned: false, questions: 1, last_at: daysAgo(45), running: false },
        { conversation_id: "month-1", title: "Monthly AR summary", named: false, pinned: false, questions: 1, last_at: daysAgo(18), running: false },
        { conversation_id: "week-1", title: "can you check last week margins", named: false, pinned: false, questions: 1, last_at: daysAgo(4), running: false },
        { conversation_id: "yest-1", title: "Yesterday supplier check", named: false, pinned: false, questions: 1, last_at: daysAgo(1), running: false },
        { conversation_id: "today-older", title: "Morning queue", named: false, pinned: false, questions: 1, last_at: daysAgo(0, 8), running: false },
        { conversation_id: "today-1", title: "Focus on Purchasing: please show me today PO check", named: false, pinned: false, questions: 1, last_at: daysAgo(0, 14), running: false },
        { conversation_id: "pin-1", title: "Pinned revenue", named: true, pinned: true, questions: 2, last_at: daysAgo(15), running: false },
      ],
    };
    await act(async () => {
      resolveChats(bucketed);
    });

    expect(await screen.findByRole("region", { name: "Pinned" })).toHaveTextContent("Pinned revenue");
    const todayRegion = screen.getByRole("region", { name: "Today" });
    expect(todayRegion).toHaveTextContent("Today PO check");
    expect(todayRegion.textContent?.indexOf("Today PO check")).toBeLessThan(todayRegion.textContent?.indexOf("Morning queue") ?? -1);
    expect(screen.getByRole("region", { name: "Yesterday" })).toHaveTextContent("Yesterday supplier check");
    expect(screen.getByRole("region", { name: "Previous 7 days" })).toHaveTextContent("Last week margins");
    expect(screen.getByRole("region", { name: "Previous 30 days" })).toHaveTextContent("Monthly AR summary");
    expect(screen.getByRole("region", { name: "Older" })).toHaveTextContent("Q1 archive");
    expect(screen.getAllByTestId("chat-row-age").length).toBeGreaterThanOrEqual(7);

    // Active row uses crisp bg-row-on highlight with high-contrast text-fg
    const activeRow = screen.getByText("Today PO check").closest("li");
    expect(activeRow?.className).toContain("bg-row-on");
    expect(activeRow?.className).toContain("font-medium");

    // Pin and Delete live cleanly inside the More menu (no redundant inline destructive hover button)
    expect(screen.queryByLabelText("Delete Last week margins")).toBeNull();
    api.updateAskChat.mockResolvedValue(bucketed);
    await userEvent.click(screen.getByLabelText("More for Today PO check"));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Pin" }));
    expect(api.updateAskChat).toHaveBeenCalledWith("today-1", { pinned: true });
    await userEvent.click(screen.getByLabelText("More for Last week margins"));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Delete" }));
    expect(screen.getByRole("group", { name: "Delete this chat" })).toBeInTheDocument();
  });

  it("immediately clears the sidebar spinner when a live chat finishes even if the server still reports running: true", async () => {
    const staleRunning: AskChats = {
      available: true,
      chats: [
        { conversation_id: "c_live", title: "How many open POs?", named: false, pinned: false, questions: 1, last_at: hoursAgo(0), running: true },
      ],
    };
    api.getAskChats.mockResolvedValue(staleRunning);
    const { rerender } = render(
      <AskChatList
        current="c_live"
        liveChats={[{ conversation_id: "c_live", title: "How many open POs?", named: false, pinned: false, questions: 1, last_at: hoursAgo(0), running: true }]}
        onNew={() => undefined}
      />,
    );
    await screen.findByText("How many open POs");
    expect(screen.getByTestId("chat-running-indicator")).toBeInTheDocument();

    rerender(
      <AskChatList
        current="c_live"
        liveChats={[{ conversation_id: "c_live", title: "How many open POs?", named: false, pinned: false, questions: 1, last_at: hoursAgo(0), running: false }]}
        onNew={() => undefined}
      />,
    );
    expect(screen.queryByTestId("chat-running-indicator")).toBeNull();
  });

  it("switches cleanly between Chats and Files tabs and opens generated files right into the Ask side panel", async () => {
    const onOpenFile = vi.fn();
    render(
      <AskChatList
        onNew={() => undefined}
        onOpenFile={onOpenFile}
        sessionFiles={[
          {
            id: "f_0123456789abcdef01234567",
            name: "Q4_Supplier_Ledger.xlsx",
            kind: "xlsx",
            size: 24576,
            downloadUrl: "/api/instruct/files/f_0123456789abcdef01234567",
            date: new Date().toISOString(),
          },
        ]}
      />,
    );
    await screen.findByText("Late orders");

    const filesTab = screen.getByTestId("ask-drawer-tab-files");
    await userEvent.click(filesTab);
    expect(filesTab).toHaveAttribute("aria-selected", "true");
    const fileRow = await screen.findByText("Q4_Supplier_Ledger.xlsx");
    await userEvent.click(fileRow);
    expect(onOpenFile).toHaveBeenCalledTimes(1);
    expect(onOpenFile.mock.calls[0][0]).toMatchObject({
      kind: "document",
      title: "Q4_Supplier_Ledger.xlsx",
    });
  });

  it("clears module-level SESSION_CHATS and SESSION_FINISHED on session reset so View-As or logout never leaks prior user chats", async () => {
    api.getAskChats.mockResolvedValueOnce({ available: true, chats: [] });
    const { unmount } = render(
      <AskChatList
        current="c_prior_secret"
        liveChats={[
          {
            conversation_id: "c_prior_secret",
            title: "Prior User Confidential Title",
            named: true,
            pinned: false,
            questions: 1,
            last_at: hoursAgo(0),
            running: false,
          },
        ]}
        onNew={() => undefined}
      />,
    );
    await screen.findByText("Prior User Confidential Title");
    unmount();

    // Reset session caches (as happens on View-As switch or logout)
    resetSessionCaches("person");

    // Next user sees ONLY their own server chats (zero leakage from SESSION_CHATS)
    api.getAskChats.mockResolvedValueOnce({
      available: true,
      chats: [
        {
          conversation_id: "c_next_user",
          title: "Next User Chat",
          named: true,
          pinned: false,
          questions: 1,
          last_at: hoursAgo(0),
          running: true,
        },
      ],
    });
    render(<AskChatList onNew={() => undefined} />);
    await screen.findByText("Next User Chat");
    expect(screen.queryByText("Prior User Confidential Title")).toBeNull();
    // And SESSION_FINISHED was cleared so a chat with running: true still shows its indicator cleanly
    expect(screen.getByTestId("chat-running-indicator")).toBeInTheDocument();
  });

  it("updates the Files tab immediately when SESSION_FILES resolves a deliverable chat and ignores stale/unmounted getWorkThread completions", async () => {
    const deliverableList: AskChats = {
      available: true,
      chats: [
        {
          conversation_id: "c_doc_1",
          title: "Build Robertet AP reconciliation spreadsheet",
          named: false,
          pinned: false,
          questions: 1,
          last_at: hoursAgo(1),
          running: false,
        },
        {
          conversation_id: "c_doc_2",
          title: "Create Stork freight report",
          named: false,
          pinned: false,
          questions: 1,
          last_at: hoursAgo(2),
          running: false,
        },
      ],
    };
    api.getAskChats.mockResolvedValue(deliverableList);
    api.getWorkThread.mockResolvedValueOnce({
      resume: {
        turns: [
          {
            answer: {
              documents: [
                {
                  name: "Robertet_AP_2026.xlsx",
                  kind: "xlsx",
                  size: 8192,
                  download_url: "/api/instruct/files/f_aaaaaaaaaaaaaaaaaaaaaaaa",
                },
              ],
            },
          },
        ],
      },
    });

    const onOpenFile = vi.fn();
    const onOpenChat = vi.fn();
    const { unmount } = render(
      <AskChatList onNew={() => undefined} onOpenFile={onOpenFile} onOpenChat={onOpenChat} />,
    );
    await screen.findByText(/Robertet AP reconciliation/i);

    await userEvent.click(screen.getByTestId("ask-drawer-tab-files"));
    const firstRow = await screen.findByTestId("ask-file-row-chat:c_doc_1");
    await userEvent.click(firstRow);

    // Files tab immediately re-renders with the resolved real filename from SESSION_FILES
    expect(await screen.findByText("Robertet_AP_2026.xlsx")).toBeInTheDocument();
    expect(onOpenFile).toHaveBeenCalledWith(
      expect.objectContaining({ title: "Robertet_AP_2026.xlsx" }),
    );

    // Unmounting while a second getWorkThread is in-flight safely ignores the late resolution
    let resolveLate!: (v: unknown) => void;
    api.getWorkThread.mockImplementationOnce(
      () => new Promise((r) => { resolveLate = r; }),
    );
    await userEvent.click(screen.getByTestId("ask-file-row-chat:c_doc_2"));
    unmount();

    await act(async () => {
      resolveLate({
        resume: {
          turns: [
            {
              answer: {
                documents: [
                  {
                    name: "Stork_Freight_Late.xlsx",
                    kind: "xlsx",
                    size: 4096,
                    download_url: "/api/instruct/files/f_bbbbbbbbbbbbbbbbbbbbbbbb",
                  },
                ],
              },
            },
          ],
        },
      });
    });
    expect(onOpenFile).toHaveBeenCalledTimes(1);
    expect(onOpenChat).not.toHaveBeenCalled();
  });

  it("preserves standalone pronoun 'I', keeps durations like '30d' lowercase, and preserves acronyms and SharePoint in sentence-case titles", () => {
    expect(cleanChatTitle("Can I check 30d PO4837 in BC")).toBe("Can I check 30d PO4837 in BC");
    expect(cleanChatTitle("PO-00215 SharePoint USD CAD QC BOL")).toBe("PO-00215 SharePoint USD CAD QC BOL");
    expect(cleanChatTitle("COA YTD ETA SKU 7d 24h 30-day")).toBe("COA YTD ETA SKU 7d 24h 30-day");
    expect(cleanChatTitle("I'm checking sharepoint files")).toBe("I'm checking SharePoint files");
  });
});
