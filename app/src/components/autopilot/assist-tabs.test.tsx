import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { forgetKeptReads } from "@/lib/use-read";

vi.mock("@/components/view-as", () => ({
  useViewingAs: () => false,
}));

vi.mock("@/components/memory-people", () => ({
  MemoryPeopleSection: () => <div data-testid="memory-people-mock" />,
}));

const mocks = vi.hoisted(() => ({
  getMemory: vi.fn(),
  saveMemory: vi.fn(),
  forgetMemory: vi.fn(),
}));

vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  getMemory: (...args: unknown[]) => mocks.getMemory(...args),
  saveMemory: (...args: unknown[]) => mocks.saveMemory(...args),
  forgetMemory: (...args: unknown[]) => mocks.forgetMemory(...args),
}));

import { AssistMemoryView } from "@/components/autopilot/memory-tab";

afterEach(() => {
  cleanup();
  forgetKeptReads();
  vi.clearAllMocks();
});

describe("Assist Memory tab", () => {
  it("renders persistent memory with add, filter, and remove actions", async () => {
    mocks.getMemory.mockResolvedValue({
      available: true,
      items: [
        {
          id: 1,
          kind: "instruction",
          text: "Always sign off with Thanks, Jordan",
          source: "you",
          at: "2026-11-25T10:00:00Z",
          records: [],
        },
        {
          id: 2,
          kind: "preference",
          text: "Use metric units for batch weights",
          source: "assist",
          at: "2026-11-24T10:00:00Z",
          records: [],
        },
      ],
    });
    mocks.saveMemory.mockResolvedValue({ id: 3, kind: "instruction", text: "Always cc buying@petrasoap.com" });
    mocks.forgetMemory.mockResolvedValue(undefined);

    const { container } = render(<AssistMemoryView />);

    await waitFor(() => expect(screen.getAllByTestId("assist-memory-row")).toHaveLength(2));
    expect(screen.getByTestId("assist-memory-view")).toHaveTextContent("What Assist remembers");

    fireEvent.change(screen.getByTestId("assist-memory-input"), {
      target: { value: "Always cc buying@petrasoap.com" },
    });
    fireEvent.click(screen.getByTestId("assist-memory-save"));
    await waitFor(() =>
      expect(mocks.saveMemory).toHaveBeenCalledWith(
        { kind: "instruction", text: "Always cc buying@petrasoap.com" },
        undefined,
      ),
    );

    fireEvent.click(screen.getAllByTestId("assist-memory-remove")[0]);
    await waitFor(() => expect(mocks.forgetMemory).toHaveBeenCalledWith(1));
    expect(container.textContent).not.toContain("\u2014");
  });

  it("retries GET /api/memory when Try again is clicked on unavailable memory", async () => {
    mocks.getMemory
      .mockResolvedValueOnce({ available: false, items: [] })
      .mockResolvedValueOnce({
        available: true,
        items: [{ id: 9, kind: "instruction", text: "Keep replies concise", source: "you", at: "2026-11-25T10:00:00Z", records: [] }],
      });

    render(<AssistMemoryView />);
    await screen.findByText(/Memory cannot be read right now/i);
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(mocks.getMemory).toHaveBeenCalledTimes(2));
    await screen.findByText("Keep replies concise");
  });

  it("counts only pinned writing-style presets instead of unrelated memory items", async () => {
    mocks.getMemory.mockResolvedValue({
      available: true,
      items: [
        { id: 1, kind: "instruction", text: "Always cc buying@petrasoap.com on supplier replies", source: "you", at: "2026-11-24T10:00:00Z", records: [] },
        { id: 2, kind: "instruction", text: "Flag brief delays on packaging runs", source: "learn", at: "2026-11-24T10:00:00Z", records: [] },
      ],
    });
    const { unmount } = render(<AssistMemoryView />);
    await waitFor(() => expect(screen.getAllByTestId("assist-memory-row")).toHaveLength(2));
    expect(screen.getByTestId("writing-style-count")).toHaveTextContent("0 of 4 presets pinned");
    unmount();

    mocks.getMemory.mockResolvedValue({
      available: true,
      items: [
        { id: 3, kind: "instruction", text: "Keep internal replies brief (2-3 lines), direct, and action-first.", source: "you", at: "2026-11-24T10:00:00Z", records: [] },
      ],
    });
    render(<AssistMemoryView />);
    await waitFor(() => expect(screen.getByTestId("writing-style-count")).toHaveTextContent("1 of 4 presets pinned"));
  });
});
