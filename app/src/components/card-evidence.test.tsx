import { render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({ getCardEvidence: vi.fn(), getPieceEvidence: vi.fn() }));
vi.mock("@/lib/api", async (orig) => ({ ...(await orig<object>()), ...api }));

import { CardEvidencePanel } from "./card-evidence";

const got = {
  item_id: "job1:2",
  evidence: [
    {
      handle: "teams-chat://19%3Aa_b%40unq.gbl.spaces/1@x",
      system: "Teams",
      kind: "Teams message",
      title: "Chat with Ricardo",
      who: "Ricardo Savelli Fuzito",
      when: "2026-11-26T16:17:00+00:00",
      excerpt: "Let me know what you two decide and we'll build from there.",
      opened: true,
      open_url: "/source?handle=x",
      external_url: "https://teams.example/l/message/1",
      external_label: "Open in Teams",
      why: "The message this card is about",
      no_link: null,
    },
  ],
  cited: 3,
  not_used: 0,
  repeated: 0,
  not_opened: 2,
};

beforeEach(() => {
  api.getCardEvidence.mockReset();
  api.getPieceEvidence.mockReset();
});

describe("card evidence for a piece of a job", () => {
  it("reads the piece's own evidence and shows who, the exact line and a link that opens", async () => {
    api.getPieceEvidence.mockResolvedValue(got);
    render(<CardEvidencePanel itemId="job1:2" piece={{ jobId: "job1", n: 2 }} />);
    await waitFor(() => expect(screen.getByTestId("card-evidence")).toBeTruthy());
    expect(api.getPieceEvidence).toHaveBeenCalledWith("job1", 2, expect.anything());
    expect(api.getCardEvidence).not.toHaveBeenCalled();
    const text = document.body.textContent ?? "";
    expect(text).toContain("Ricardo Savelli Fuzito");
    expect(text).toContain("Let me know what you two decide");
    expect(screen.getByRole("link", { name: /Open in Teams/ }).getAttribute("href")).toBe("https://teams.example/l/message/1");
    // what could not be opened is said, never dropped
    expect(screen.getByTestId("card-evidence-counts").textContent).toContain("2 cited sources could not be opened");
  });

  it("still reads a card's evidence by its id when no piece is given", async () => {
    api.getCardEvidence.mockResolvedValue({ ...got, item_id: "m1" });
    render(<CardEvidencePanel itemId="m1" />);
    await waitFor(() => expect(screen.getByTestId("card-evidence")).toBeTruthy());
    expect(api.getCardEvidence).toHaveBeenCalledWith("m1", expect.anything());
    expect(api.getPieceEvidence).not.toHaveBeenCalled();
  });
});

describe("card evidence keeps its mechanics to itself", () => {
  it("says nothing of word overlap or repeated copies, and 'open' is only the way into the original", async () => {
    api.getCardEvidence.mockResolvedValue({ ...got, item_id: "m1", repeated: 2, not_used: 3, not_opened: 0 });
    const { unmount } = render(<CardEvidencePanel itemId="m1" />);
    await waitFor(() => expect(screen.getByTestId("card-evidence")).toBeTruthy());
    const text = document.body.textContent ?? "";
    expect(text).not.toMatch(/copies repeat|copy repeats|Shares with this card|too little/);
    expect(screen.queryByTestId("card-evidence-counts")).toBeNull();
    unmount();
    render(<CardEvidencePanel itemId="m1" open />);
    await waitFor(() => expect(screen.getByTestId("card-evidence-open")).toBeTruthy());
    expect(screen.getByRole("link", { name: /Open in Teams/ }).getAttribute("href")).toBe("https://teams.example/l/message/1");
    expect(screen.queryByTestId("evidence-item")).toBeNull();
  });
});
