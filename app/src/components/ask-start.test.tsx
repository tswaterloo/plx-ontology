import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";

vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<object>()),
  getAskChats: vi.fn().mockResolvedValue({
    available: true,
    chats: [
      {
        conversation_id: "chat-rev-1",
        title: "please show me monthly revenue by customer",
        named: false,
        pinned: false,
        questions: 2,
        last_at: new Date(Date.now() - 2 * 3_600_000).toISOString(),
        running: false,
      },
    ],
  }),
}));

import { ASK_SPACES, AskStart, spaceById, SpaceSwitcher, type AskSpaceId } from "./ask-start";
import { AskCommandBar, DEFAULT_OPTIONALITY_STATE } from "./ask-command-bar";

function Harness({ onAsk, draftQuery = "" }: { onAsk: (q: string, objectId?: string) => void; draftQuery?: string }) {
  const [spaceId, setSpaceId] = useState<AskSpaceId>("all");
  return (
    <AskStart onAsk={onAsk} spaceId={spaceId} onSpaceChange={setSpaceId} draftQuery={draftQuery}>
      <div data-testid="composer-slot">
        <AskCommandBar
          value={DEFAULT_OPTIONALITY_STATE}
          onChange={vi.fn()}
          slot="compact"
          scopes={ASK_SPACES}
          scopeId={spaceId}
          onScopeChange={(id) => setSpaceId(id as AskSpaceId)}
        />
      </div>
    </AskStart>
  );
}

describe("De-bloated AskStart and compact Scope dropdown", () => {
  it("keeps the AskStart hero uncluttered (no 6-tab bar) while exposing all 6 Petra spaces in the composer Scope dropdown", async () => {
    const onAsk = vi.fn();
    render(<Harness onAsk={onAsk} />);

    // No noisy 6-button department tab strip above the composer
    expect(screen.queryByTestId("genie-spaces")).toBeNull();
    expect(screen.getByTestId("ask-greeting")).toHaveTextContent("Ask Workbench");

    const scopeBtn = screen.getByTestId("ask-scope-trigger");
    expect(scopeBtn).toHaveTextContent("Scope:All Petra");
    await userEvent.click(scopeBtn);

    const popover = screen.getByTestId("ask-scope-popover");
    for (const space of ASK_SPACES) {
      expect(screen.getByTestId(`space-pill-${space.id}`)).toHaveTextContent(space.label);
    }
    expect(popover.textContent).not.toContain("\u2014");

    await userEvent.click(screen.getByTestId("space-pill-finance"));
    expect(screen.getByTestId("ask-greeting")).toHaveTextContent("Ask Finance");
    expect(screen.getByTestId("space-scope-hint")).toHaveTextContent("General ledger, margins, AR aging, and AP payables");
    expect(screen.getByTestId("ask-starters")).toHaveTextContent("Which customers have overdue AR invoices?");

    await userEvent.click(screen.getByRole("button", { name: "Which customers have overdue AR invoices?" }));
    expect(onAsk).toHaveBeenCalledWith("Which customers have overdue AR invoices?", undefined);

    await userEvent.click(screen.getByTestId("ask-scope-trigger"));
    await userEvent.click(screen.getByTestId("space-pill-quality"));
    expect(screen.getByTestId("ask-starters")).toHaveTextContent("Which open shipments are waiting on a COA?");
    expect(screen.getAllByTestId("ask-starter-card")).toHaveLength(4);
    expect(screen.getAllByTestId("starter-tag").every((el) => el.textContent === "Quality")).toBe(true);
    expect(spaceById("quality").promptPrefix).toContain("Quality");
  });

  it("keeps exported SpaceSwitcher working with Liquid Glass styling for standalone callers", () => {
    const onChange = vi.fn();
    render(<SpaceSwitcher value="all" onChange={onChange} />);
    const switcher = screen.getByTestId("genie-spaces");
    expect(switcher.className).toContain("liquid-glass-pill");
    expect(screen.getByTestId("space-pill-all").className).toContain("liquid-glass-active");
  });

  it("shows live quick-jump matches for recent chats and workflow skills as the user types", async () => {
    const onAsk = vi.fn();
    render(<Harness onAsk={onAsk} draftQuery="revenue" />);

    const strip = await screen.findByTestId("ask-quick-jump");
    expect(strip).toHaveTextContent("/revenue-why");
    // Recent chats load after the (now lazily loaded) strip mounts, so they join the skills a moment later.
    await waitFor(() => expect(strip).toHaveTextContent("Monthly revenue by customer"));

    await userEvent.click(screen.getByRole("button", { name: /\/revenue-why/ }));
    expect(onAsk).toHaveBeenCalledWith(expect.stringContaining("Explain the monthly revenue change"));
  });

  it("prefills composer instead of auto-submitting quick-jump prompts that end with a trailing space", async () => {
    const onAsk = vi.fn();
    const onPrefill = vi.fn();
    render(
      <AskStart onAsk={onAsk} onPrefill={onPrefill} draftQuery="customer">
        <div data-testid="composer-slot" />
      </AskStart>,
    );

    const strip = await screen.findByTestId("ask-quick-jump");
    expect(strip).toHaveTextContent("/customer-brief");
    await userEvent.click(screen.getByRole("button", { name: /\/customer-brief/ }));
    expect(onPrefill).toHaveBeenCalledWith(expect.stringMatching(/for $/));
    expect(onAsk).not.toHaveBeenCalled();
  });
});
