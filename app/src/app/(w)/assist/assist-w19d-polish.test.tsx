// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DecisionOptions } from "@/components/decision-options";
import { ApiError } from "@/lib/errors";
import type { PreparedItem } from "@/lib/api";

const mocks = vi.hoisted(() => ({
  replyFromLine: vi.fn(),
  tell: vi.fn(),
}));

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return {
    ...actual,
    replyFromLine: (...args: unknown[]) => mocks.replyFromLine(...args),
    invalidateAssistCaches: vi.fn(),
  };
});

vi.mock("../shell", () => ({
  Avatar: ({ name }: { name: string }) => <span>{name}</span>,
  Who: ({ name }: { name: string }) => <span>{name}</span>,
  useW: () => ({ tell: mocks.tell, openRecord: vi.fn() }),
}));

vi.mock("@/components/card-evidence", () => ({
  CardEvidencePanel: () => null,
}));

vi.mock("@/components/autopilot/in-place-refine", () => ({
  InPlaceRefineBar: () => null,
}));

vi.mock("@/components/autopilot/pass-to-teammate", () => ({
  HandedBanner: () => null,
  PassToTeammate: () => null,
}));

import { Item } from "../parts";
import { Triage, rowOf } from "./triage";
import type { useAssist } from "../../_core/data";

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function mkYourCallItem(overrides: Partial<PreparedItem> = {}): PreparedItem {
  return {
    item_id: "ap_synth_decision_1",
    sender: "Alex Rivera",
    channel: "teams",
    subject: "Schedule decision",
    message: "Should we ship batch BC-90123 on Tuesday or Thursday?",
    kind: "your_call",
    summary: "Alex asks whether to ship batch BC-90123 Tuesday or Thursday.",
    note: "",
    body: "",
    edited: false,
    to: ["alex@synth.example"],
    cc: [],
    ask: "Confirm the shipment day. Alex's message asks whether batch BC-90123 should go out on Tuesday or Thursday so the carrier booking can be locked in before noon.",
    facts: [],
    todos: [],
    options: [
      { label: "Ship Tuesday", reply: "Let's ship BC-90123 on Tuesday.", why: "Fastest turnaround", risk: null, recommended: true },
      { label: "Ship Thursday", reply: "Let's ship BC-90123 on Thursday.", why: "More buffer", risk: null, recommended: false },
    ],
    decisions: [],
    redo: false,
    links: [],
    created_at: "2026-12-03T10:00:00Z",
    ...overrides,
  };
}

describe("Wave 19D: Assist 'Use this' custom choice, Decisions precision, and layout polish", () => {
  it("shows internal explanation requests in carryNote without staging them into the outbound reply textarea", async () => {
    mocks.replyFromLine.mockResolvedValueOnce({
      item_id: "ap_synth_decision_1",
      state: "edited",
      decision: { decision: "edit", text: "Here is a brief explanation of the shipment options for BC-90123." },
    });

    render(<Item item={mkYourCallItem()} onStep={vi.fn()} onGone={vi.fn()} hideWhyTrace />);

    const input = screen.getByPlaceholderText("Other: say what you want instead");
    fireEvent.change(input, { target: { value: "Can you read and explain them for me?" } });
    fireEvent.click(screen.getByRole("button", { name: "Use this" }));

    await waitFor(() => {
      expect(mocks.replyFromLine).toHaveBeenCalledWith(
        "ap_synth_decision_1",
        "Can you read and explain them for me?",
      );
    });
    const note = await screen.findByRole("status");
    expect(note.textContent).toContain("Here is a brief explanation of the shipment options for BC-90123.");
    expect(note.className).toContain("whitespace-pre-wrap");
    // Outbound reply box stays untouched so an internal explanation is never accidentally sent externally
    const textarea = screen.getByLabelText("Reply") as HTMLTextAreaElement;
    expect(textarea.value).toBe("");
    expect(screen.queryByText(/wasn't understood/i)).toBeNull();
  });

  it("stages normal 'Use this' reply instructions cleanly into the outbound reply box", async () => {
    mocks.replyFromLine.mockResolvedValueOnce({
      item_id: "ap_synth_decision_1",
      state: "edited",
      decision: { decision: "edit", text: "Hi Alex, let's ship BC-90123 on Tuesday." },
    });

    render(<Item item={mkYourCallItem()} onStep={vi.fn()} onGone={vi.fn()} hideWhyTrace />);

    const input = screen.getByPlaceholderText("Other: say what you want instead");
    fireEvent.change(input, { target: { value: "Tell them Tuesday works" } });
    fireEvent.click(screen.getByRole("button", { name: "Use this" }));

    await waitFor(() => {
      expect(mocks.replyFromLine).toHaveBeenCalledWith(
        "ap_synth_decision_1",
        "Tell them Tuesday works",
      );
    });
    expect(await screen.findByText("Drafted from your choice. Check it, then send.")).toBeTruthy();
    const textarea = screen.getByLabelText("Reply") as HTMLTextAreaElement;
    expect(textarea.value).toBe("Hi Alex, let's ship BC-90123 on Tuesday.");
  });

  it("shows the plain server reason instead of 'That request wasn't understood' on 4xx refusal", async () => {
    mocks.replyFromLine.mockRejectedValueOnce(
      new ApiError(422, "bad_request", undefined, "Say what you want to reply first."),
    );

    render(<Item item={mkYourCallItem()} onStep={vi.fn()} onGone={vi.fn()} hideWhyTrace />);

    const input = screen.getByPlaceholderText("Other: say what you want instead");
    fireEvent.change(input, { target: { value: "Defer until next week" } });
    fireEvent.click(screen.getByRole("button", { name: "Use this" }));

    const note = await screen.findByRole("status");
    expect(note.textContent).toContain("Say what you want to reply first.");
    expect(note.textContent).not.toContain("wasn't understood");
  });

  it("splits long multi-sentence DecisionOptions questions into bold lead + normal-weight body and submits on Enter", () => {
    const onOther = vi.fn();
    render(
      <DecisionOptions
        question="Confirm the shipment day. Alex's message asks whether batch BC-90123 should go out on Tuesday or Thursday so the carrier booking can be locked in before noon."
        options={[{ label: "Ship Tuesday", reply: "Tuesday works." }]}
        onChoose={vi.fn()}
        onOther={onOther}
      />,
    );

    const lead = screen.getByText("Confirm the shipment day.");
    const body = screen.getByText(/Alex's message asks whether batch BC-90123/);
    expect(lead.className).toContain("font-semibold");
    expect(body.className).toContain("font-normal");
    expect(body.className).not.toContain("font-semibold");

    const input = screen.getByPlaceholderText("Other: say what you want instead");
    fireEvent.change(input, { target: { value: "Tell them Wednesday" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onOther).toHaveBeenCalledWith("Tell them Wednesday");
  });

  it("excludes stub-downgraded 'Confirm before sending:' items from Decisions and renders compact 1-line Shortcuts footer", () => {
    const stubCard = mkYourCallItem({
      item_id: "m-stub-only",
      ask: "Confirm before sending: missing detail.",
      options: [],
      decisions: [],
    });
    const realDecision = mkYourCallItem({
      item_id: "m-real-dec",
      ask: "Approve supplier switch?",
    });
    const rows = [
      rowOf({ item: stubCard }, "your call"),
      rowOf({ item: realDecision }, "your call"),
    ];
    const assistStub = {
      recordAction: vi.fn(),
      restore: vi.fn(),
      items: { retry: vi.fn() },
      jobs: { retry: vi.fn() },
    } as unknown as ReturnType<typeof useAssist>;

    render(
      <Triage
        rows={rows}
        a={assistStub}
        compact
        onOpen={vi.fn()}
        cursor={0}
        setCursor={vi.fn()}
        empty="Nothing here."
      />,
    );

    // Decisions pill counts ONLY the real decision (1), NOT the stub-downgraded confirm-before-sending card
    const decisionsBtn = screen.getByRole("button", { name: /Decisions\s+1/i });
    expect(decisionsBtn).toBeTruthy();

    // Compact 1-line footer with "1 of 2" and "? Shortcuts" trigger instead of 3-line wrapped <kbd> wall
    const footer = screen.getByTestId("triage-keys-hint");
    expect(footer.textContent).toContain("1 of 2");
    expect(screen.getByTestId("triage-shortcuts-trigger")).toBeTruthy();
    expect(footer.textContent).not.toContain("hand to Assist");
  });
});
