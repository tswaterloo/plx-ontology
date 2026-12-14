import { lazy, Suspense } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { AskReader } from "./ask-reader";
import { AnswerContextPanel } from "./answer-context";

const openRecord = vi.hoisted(() => vi.fn());
vi.mock("@/app/(w)/shell", () => ({ useW: () => ({ openRecord }) }));
vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  getSource: vi.fn(async () => ({ custody: [], text: "" })),
}));

it("opens a desktop source record over the reader and keeps its link address", async () => {
  const original = window.matchMedia;
  const media = vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
    ...original(query), matches: query === "(min-width: 1024px)",
  }));
  try {
    const user = userEvent.setup();
    const handle = "api://public.receipt_raw_material/12";
    const page = `/source?handle=${encodeURIComponent(handle)}`;
    const onReturn = vi.fn();
    render(
      <AskReader title="Source" onReturn={onReturn}>
        <AnswerContextPanel openKey="lot" ctx={{
          answer: {
            answer_id: "a1", conversation_id: "c1", question: "Which lot?", outcome: "answered",
            access_label: null, latency_ms: 10, direct_answer: "Lot 12", facts: [], not_found: [], hidden: { count: 0 },
            conflicts: [], freshness: { as_of: "2026-12-01" }, cited: [],
          },
          sources: [{ handle, system: "Portal", kind: "Lot", title: "Lot 12", opened: true, open_url: page }],
          steps: [], stepOf: new Map(), view: { k: "source", n: 1 },
        }} />
      </AskReader>,
    );
    const link = await screen.findByRole("link", { name: "Open the record" });
    expect(link).toHaveAttribute("href", page);
    await user.click(link);
    expect(openRecord).toHaveBeenCalledTimes(1);
    expect(openRecord).toHaveBeenCalledWith(handle, page);
    expect(onReturn).not.toHaveBeenCalled();
  } finally {
    media.mockRestore();
  }
});

describe("Ask reader keyboard navigation", () => {
  it("lets the reader return while its contents are still loading", async () => {
    const user = userEvent.setup();
    const onReturn = vi.fn();
    const Pending = lazy(() => new Promise<{ default: () => null }>(() => {}));
    render(
      <AskReader title="Evidence" onReturn={onReturn}>
        <Suspense fallback={<p>Loading evidence</p>}><Pending /></Suspense>
      </AskReader>,
    );
    expect(screen.getByText("Loading evidence")).toBeVisible();
    const back = screen.getByRole("button", { name: "Back to answer" });
    expect(back).toHaveFocus();
    fireEvent.keyDown(back, { key: "Escape", isComposing: true });
    expect(onReturn).not.toHaveBeenCalled();
    await user.keyboard("{Escape}");
    expect(onReturn).toHaveBeenCalledTimes(1);
  });

  it("keeps Back available after a render failure and accepts Escape from Try again", async () => {
    const user = userEvent.setup();
    const onReturn = vi.fn();
    function Broken(): never {
      throw new Error("Evidence failed to load");
    }
    render(<AskReader title="Evidence" onReturn={onReturn}><Broken /></AskReader>);
    expect(await screen.findByRole("alert")).toBeVisible();
    expect(screen.getByRole("button", { name: "Back to answer" })).toHaveFocus();
    await user.tab();
    expect(screen.getByRole("button", { name: "Try again" })).toHaveFocus();
    await user.keyboard("{Escape}");
    expect(onReturn).toHaveBeenCalledTimes(1);
  });
});
