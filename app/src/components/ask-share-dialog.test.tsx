import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({
  getAutopilotColleagues: vi.fn(),
  getAskChatShares: vi.fn(),
  shareAskChat: vi.fn(),
  revokeAskChatShare: vi.fn(),
  getAskChats: vi.fn(),
  getSharedAskChats: vi.fn(),
  updateAskChat: vi.fn(),
}));
vi.mock("@/lib/api", async (orig) => ({ ...(await orig<object>()), ...api }));

import { ApiError } from "@/lib/errors";
import { AskChatList } from "./ask-chats";
import { AskShareDialog } from "./ask-share-dialog";

describe("AskShareDialog & AskChatList Shared with me", () => {
  beforeEach(() => {
    api.getAutopilotColleagues.mockReset().mockResolvedValue({
      people: [
        { key: "k_ben", name: "Ben Buyer", email: "ben@plx.example" },
        { key: "k_carol", name: "Carol Finance", email: "carol@plx.example" },
      ],
    });
    api.getAskChatShares.mockReset().mockResolvedValue({ shares: [] });
    api.shareAskChat.mockReset().mockResolvedValue({
      shares: [
        {
          id: "sh_1",
          conversation_id: "c1",
          recipient_key: "k_ben",
          recipient_email: "ben@plx.example",
          recipient_name: "Ben Buyer",
          note: "Take a look",
          shared_at: new Date().toISOString(),
        },
      ],
    });
    api.revokeAskChatShare.mockReset().mockResolvedValue({ shares: [] });
    api.getAskChats.mockReset().mockResolvedValue({
      available: true,
      chats: [
        {
          conversation_id: "c1",
          title: "Late POs",
          named: true,
          pinned: false,
          questions: 2,
          last_at: new Date().toISOString(),
          running: false,
        },
      ],
    });
    api.getSharedAskChats.mockReset().mockResolvedValue({
      available: true,
      chats: [
        {
          id: "sh_99",
          conversation_id: "c_shared",
          title: "Q4 Freight Audit",
          named: true,
          questions: 3,
          last_at: new Date().toISOString(),
          owner_name: "Ana Ops",
          note: "Please review",
          shared_at: new Date().toISOString(),
        },
      ],
    });
  });

  it("shares a chat with a colleague and revokes access from AskShareDialog", async () => {
    render(<AskShareDialog conversationId="c1" title="Late POs" onClose={() => undefined} />);

    const benOption = await screen.findByTestId("ask-share-colleague-k_ben");
    await userEvent.click(benOption);
    await userEvent.type(screen.getByTestId("ask-share-note-input"), "Take a look");
    await userEvent.click(screen.getByTestId("ask-share-submit"));

    await waitFor(() =>
      expect(api.shareAskChat).toHaveBeenCalledWith("c1", { to: "k_ben", note: "Take a look" }),
    );
    expect(await screen.findByTestId("ask-share-recipients")).toHaveTextContent("Ben Buyer");

    await userEvent.click(screen.getByTestId("ask-share-revoke-k_ben"));
    await waitFor(() => expect(api.revokeAskChatShare).toHaveBeenCalledWith("c1", "k_ben"));
    await waitFor(() => expect(screen.queryByTestId("ask-share-recipients")).toBeNull());
  });

  it("renders Shared with me section and opens AskShareDialog from chat menu", async () => {
    render(<AskChatList current="c1" onNew={() => undefined} />);

    expect(await screen.findByTestId("ask-shared-section")).toBeInTheDocument();
    expect(screen.getByText("Q4 Freight Audit")).toBeInTheDocument();
    expect(screen.getByText("From Ana Ops")).toBeInTheDocument();

    // own chats load on their own timer (setTimeout 0), independent of the shared fetch
    await userEvent.click(await screen.findByLabelText("More for Late POs"));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Share with colleague" }));
    expect(await screen.findByTestId("ask-share-dialog")).toBeInTheDocument();
  });

  it("surfaces colleague fetch errors, shows truncated count note over 12, and clears shared chats when unavailable", async () => {
    api.getAutopilotColleagues.mockRejectedValueOnce(new ApiError(503, "upstream_unavailable"));
    const { unmount } = render(
      <AskShareDialog conversationId="c1" title="Late POs" onClose={() => undefined} />,
    );
    expect(await screen.findByTestId("ask-share-error")).toHaveTextContent(
      "Try again in a few minutes.",
    );
    unmount();

    api.getAutopilotColleagues.mockResolvedValueOnce({
      people: Array.from({ length: 15 }, (_, idx) => ({
        key: `k_${idx}`,
        name: `Colleague ${idx + 1}`,
        email: `c${idx + 1}@plx.example`,
      })),
    });
    const { unmount: unmount2 } = render(
      <AskShareDialog conversationId="c1" title="Late POs" onClose={() => undefined} />,
    );
    expect(await screen.findByTestId("ask-share-colleague-count")).toHaveTextContent(
      "Showing 12 of 15; type to filter",
    );
    unmount2();

    // AskChatList clears shared chats fail-closed when available becomes false
    const { rerender } = render(<AskChatList current="c1" refreshKey={1} onNew={() => undefined} />);
    expect(await screen.findByTestId("ask-shared-section")).toBeInTheDocument();
    api.getSharedAskChats.mockResolvedValueOnce({ available: false, chats: [] });
    rerender(<AskChatList current="c1" refreshKey={2} onNew={() => undefined} />);
    await waitFor(() => expect(screen.queryByTestId("ask-shared-section")).toBeNull());
  });
});
