import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { SourceView } from "@/lib/types";
import { GENERIC_ERROR } from "@/lib/errors";
import { SourceLoader } from "./source-view";
import { AnswerContextPanel } from "./answer-context";
import { AskReader } from "./ask-reader";

const get = vi.hoisted(() => vi.fn());
vi.mock("@/lib/api", async (orig) => ({ ...(await orig<object>()), getSource: get, peekFresh: () => null }));

const a = "original://nr-0123456789ab#page=1";
const b = "original://nr-0123456789ab#page=2";
function page(handle: string, text: string, offset = 0, next: number | null = null): SourceView {
  return { handle, system: "File", kind: "text", label: "File", title: "Notes",
    text, text_offset: offset, next_offset: next, changed_since: false, as_of: "2026-12-01" };
}

function reader(handle: string) {
  return (
    <AskReader onReturn={vi.fn()}>
      <AnswerContextPanel openKey={handle} ctx={{
        answer: {
          answer_id: "a1", conversation_id: "c1", question: "Which file?", outcome: "answered",
          access_label: null, latency_ms: 5, direct_answer: "Notes", facts: [], not_found: [], hidden: { count: 0 },
          conflicts: [], freshness: { as_of: "2026-12-01" }, cited: [],
        },
        sources: [{ handle, title: "Notes", kind: "File", system: "File", opened: true, excerpt: "Second" }],
        steps: [], stepOf: new Map(), view: { k: "source", n: 1 },
      }} />
    </AskReader>
  );
}

beforeEach(() => { get.mockReset(); });

describe.each([
  { name: "source loader", show: (handle: string) => <SourceLoader handle={handle} />, id: "source-text" },
  { name: "Ask evidence", show: reader, id: "answer-source-text" },
])("$name", ({ show, id }) => {
  it("aborts a pending page on a file switch and ignores late success even when the API ignores abort", async () => {
    const user = userEvent.setup();
    let resolve!: (page: SourceView) => void;
    get.mockResolvedValueOnce(page(a, "First", 0, 5))
      .mockImplementationOnce(() => new Promise<SourceView>((done) => { resolve = done; }))
      .mockResolvedValueOnce(page(b, "Second"));
    const { rerender } = render(show(a));
    await user.click(await screen.findByRole("button", { name: "Show more" }));
    const signal = get.mock.calls[1][2] as AbortSignal;
    expect(screen.getByRole("button", { name: /^(Loading|Show more)$/ })).toBeDisabled();
    rerender(show(b));
    expect(signal.aborted).toBe(true);
    expect(await screen.findByTestId(id)).toHaveTextContent("Second");
    await act(async () => resolve(page(a, "stale", 5)));
    expect(screen.getByTestId(id)).toHaveTextContent(/^Second$/);
    expect(screen.queryByText(GENERIC_ERROR)).toBeNull();
  });

  it("rejects conflicting pages and retries the same code-point offset without losing the first page", async () => {
    const user = userEvent.setup();
    const invalid = [
      { handle: b }, { text_offset: 1 }, { changed_since: true }, { as_of: "2026-12-02" },
      { next_offset: 2 }, { next_offset: 99 }, { text: "" },
    ];
    get.mockResolvedValueOnce(page(a, "A😀", 0, 2));
    for (const delta of invalid) get.mockResolvedValueOnce({ ...page(a, "wrong", 2), ...delta });
    get.mockResolvedValueOnce(page(a, " Second", 2, 9)).mockResolvedValueOnce(page(a, " end", 9));
    render(show(a));
    for (let i = 0; i < invalid.length; i++) {
      await user.click(await screen.findByRole("button", { name: "Show more" }));
      expect(await screen.findByText(GENERIC_ERROR)).toBeVisible();
      expect(screen.getByTestId(id)).toHaveTextContent("A😀");
      expect(screen.getByTestId(id)).not.toHaveTextContent("wrong");
    }
    await user.click(screen.getByRole("button", { name: "Show more" }));
    expect(screen.queryByText(GENERIC_ERROR)).toBeNull();
    await user.click(screen.getByRole("button", { name: "Show more" }));
    expect(screen.getByTestId(id)).toHaveTextContent("A😀 Second end");
    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
    expect(get.mock.calls.map((call) => call[1])).toEqual([0, ...invalid.map(() => 2), 2, 9]);
    if (id === "answer-source-text") expect(screen.getByTestId("answer-source-cited")).toHaveTextContent("Second");
  });
});

it("ignores a late first-page retry after switching handles, including its parent callback", async () => {
  const user = userEvent.setup();
  let resolve!: (page: SourceView) => void;
  const onView = vi.fn();
  const second = page(b, "Second");
  get.mockRejectedValueOnce(new Error())
    .mockImplementationOnce(() => new Promise<SourceView>((done) => { resolve = done; }))
    .mockResolvedValueOnce(second);
  const { rerender } = render(<SourceLoader handle={a} onView={onView} />);
  await user.click(await screen.findByRole("button", { name: "Try again" }));
  const signal = get.mock.calls[1][2] as AbortSignal;
  rerender(<SourceLoader handle={b} onView={onView} />);
  expect(signal.aborted).toBe(true);
  expect(await screen.findByTestId("source-text")).toHaveTextContent("Second");
  await act(async () => resolve(page(a, "stale")));
  expect(onView).toHaveBeenCalledTimes(1);
  expect(onView).toHaveBeenCalledWith(second);
});

it("retains initial metadata and matches the cited passage across a continuation", async () => {
  const user = userEvent.setup();
  const first = page(a, "First", 0, 5);
  get.mockResolvedValueOnce(first).mockResolvedValueOnce({ ...page(a, " sentence", 5), title: null });
  const onView = vi.fn();
  render(<SourceLoader handle={a} quote="First sentence" onView={onView}
    actions={(view) => <span data-testid="initial-title">{view.title}</span>} />);
  await user.click(await screen.findByRole("button", { name: "Show more" }));
  expect(screen.getByTestId("initial-title")).toHaveTextContent("Notes");
  expect(screen.getByTestId("cited-passage")).toHaveTextContent("Cited passage");
  expect(onView).toHaveBeenCalledTimes(1);
  expect(onView).toHaveBeenCalledWith(first);
});
