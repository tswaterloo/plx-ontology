import { act, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ASK_SKILLS, AskBox, mentionAt, slashAt, SUGGEST_DEBOUNCE_MS } from "./ask-box";
import { DEFAULT_OPTIONALITY_STATE, type AskOptionalityState } from "./ask-command-bar";
import { resetWarmAsk } from "@/lib/api";

const push = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));

const SUGGESTIONS = {
  query: "northbya",
  source: "fixture",
  took_ms: 1,
  suggestions: [
    { object_id: "Customer:northbay", type: "Customer", label: "Northbay Soap Co.", sublabel: "Toronto", match: "fuzzy", score: 0.7, open_url: "/object/Customer/x" },
    { object_id: "SalesOrder:10433", type: "SalesOrder", label: "SO 10433", sublabel: "Northbay", match: "fuzzy", score: 0.6, open_url: "/object/SalesOrder/y" },
  ],
};

let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  push.mockReset();
  vi.useFakeTimers();
  fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => new Response(JSON.stringify(SUGGESTIONS), { status: 200 }));
  vi.stubGlobal("fetch", fetchMock);
  vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => setTimeout(() => cb(0), 0));
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function type(el: HTMLElement, value: string) {
  fireEvent.change(el, { target: { value, selectionStart: value.length } });
}

async function flush() {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(SUGGEST_DEBOUNCE_MS + 10);
  });
}

describe("mentionAt", () => {
  it("is the text after an @ up to the caret, and nothing without one", () => {
    expect(mentionAt("status of @northbya", 19)?.text).toBe("northbya");
    expect(mentionAt("@three ships", 12)?.text).toBe("three ships");
    expect(mentionAt("status of northbya", 18)).toBeNull();
    expect(mentionAt("mail me@x.com now", 17)).toBeNull();
    expect(mentionAt("is @PO-5280 late? northbya", 26)).toBeNull();
    expect(mentionAt("@", 1)?.text).toBe("");
  });
});

describe("AskBox: the last question back with Up (12-09 walk)", () => {
  it("Up in the empty box puts the last question back to change; never over text being written", () => {
    render(<AskBox onSubmit={vi.fn()} recall="Which 5 suppliers did we spend the most with?" />);
    const box = screen.getByRole("combobox", { name: "Ask a question" }) as HTMLTextAreaElement;
    fireEvent.keyDown(box, { key: "ArrowUp" });
    expect(box.value).toBe("Which 5 suppliers did we spend the most with?");
    fireEvent.change(box, { target: { value: "" } });
    type(box, "and last year?");
    fireEvent.keyDown(box, { key: "ArrowUp" });
    expect(box.value).toBe("and last year?");
  });

  it("with nothing asked yet, Up does nothing", () => {
    render(<AskBox onSubmit={vi.fn()} />);
    const box = screen.getByRole("combobox", { name: "Ask a question" }) as HTMLTextAreaElement;
    fireEvent.keyDown(box, { key: "ArrowUp" });
    expect(box.value).toBe("");
  });
});

describe("AskBox autocomplete", () => {
  it("debounces: fast typing makes one request, for the latest word", async () => {
    render(<AskBox onSubmit={vi.fn()} />);
    const box = screen.getByRole("combobox", { name: "Ask a question" });
    for (const v of ["@n", "@no", "@nor", "@nort", "@northbya"]) type(box, v);
    await flush();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toBe("/api/suggest?q=northbya&limit=8");
    expect(screen.getByRole("option", { name: /Northbay Soap Co\./ })).toBeInTheDocument();
    expect(box).toHaveAttribute("aria-expanded", "true");
  });

  it("does not look up one-character words", async () => {
    render(<AskBox onSubmit={vi.fn()} />);
    type(screen.getByRole("combobox"), "@a");
    await flush();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("aborts a slower earlier lookup so stale results never show", async () => {
    const signals: AbortSignal[] = [];
    fetchMock.mockImplementation(async (_u: string, init?: RequestInit) => {
      signals.push(init!.signal!);
      return new Response(JSON.stringify(SUGGESTIONS), { status: 200 });
    });
    render(<AskBox onSubmit={vi.fn()} />);
    const box = screen.getByRole("combobox");
    type(box, "@north");
    await flush();
    type(box, "@northb");
    expect(signals[0]?.aborted).toBe(true);
  });

  it("opens no list and looks nothing up while typing without an @", async () => {
    render(<AskBox onSubmit={vi.fn()} />);
    const box = screen.getByRole("combobox");
    type(box, "plot a chart of northbay sales by month");
    await flush();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(screen.queryByRole("option")).toBeNull();
    expect(box).toHaveAttribute("aria-expanded", "false");
  });

  it("a pick (click or Enter) inserts the record and never navigates; the open icon is the only way to the record", async () => {
    render(<AskBox onSubmit={vi.fn()} />);
    const box = screen.getByRole("combobox") as HTMLTextAreaElement;
    type(box, "show @northbya");
    await flush();
    fireEvent.mouseDown(screen.getByRole("option", { name: /SO 10433/ }));
    expect(push).not.toHaveBeenCalled();
    expect(box.value).toBe("show SO 10433 ");
    type(box, "and @northbyaa");
    await flush();
    fireEvent.keyDown(box, { key: "ArrowDown" });
    fireEvent.keyDown(box, { key: "Enter" });
    expect(push).not.toHaveBeenCalled();
    expect(box.value).toBe("and Northbay Soap Co. ");
    type(box, "@northbyab");
    await flush();
    fireEvent.mouseDown(screen.getAllByTestId("open-record")[1]);
    expect(push).toHaveBeenCalledTimes(1);
    expect(push).toHaveBeenCalledWith("/object/SalesOrder/y");
  });

  it("keeps an unsent question for the tab and clears it on send", () => {
    sessionStorage.clear();
    const onSubmit = vi.fn();
    const { unmount } = render(<AskBox onSubmit={onSubmit} draftKey="t.draft" />);
    type(screen.getByRole("combobox"), "plot sales by month");
    unmount();
    render(<AskBox onSubmit={onSubmit} draftKey="t.draft" />);
    const box = screen.getByRole("combobox") as HTMLTextAreaElement;
    expect(box.value).toBe("plot sales by month");
    fireEvent.keyDown(box, { key: "Enter" });
    expect(sessionStorage.getItem("t.draft")).toBeNull();
  });

  // 12-15: an edited question stayed in the box for every later chat, New chat included
  it("keeps each chat's unsent question to that chat: another chat opens with its own or an empty box", () => {
    sessionStorage.clear();
    const { rerender } = render(<AskBox onSubmit={vi.fn()} draftKey="t.draft:a" />);
    type(screen.getByRole("combobox"), "make me a quote for Westside");
    const box = () => (screen.getByRole("combobox") as HTMLTextAreaElement).value;
    rerender(<AskBox onSubmit={vi.fn()} draftKey="t.draft:new:1" />);
    expect(box()).toBe("");
    expect(sessionStorage.getItem("t.draft:new:1")).toBeNull();
    type(screen.getByRole("combobox"), "late POs");
    rerender(<AskBox onSubmit={vi.fn()} draftKey="t.draft:a" />);
    expect(box()).toBe("make me a quote for Westside");
    rerender(<AskBox onSubmit={vi.fn()} draftKey="t.draft:new:1" />);
    expect(box()).toBe("late POs");
  });

  it("works when storage throws", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("off");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("full");
    });
    render(<AskBox onSubmit={vi.fn()} draftKey="t.draft" />);
    type(screen.getByRole("combobox"), "hello");
    expect((screen.getByRole("combobox") as HTMLTextAreaElement).value).toBe("hello");
    vi.restoreAllMocks();
  });

  it("says nothing when a word names no record (a question is not a record search), and opens the list above a box at the bottom", async () => {
    fetchMock.mockImplementation(async () => new Response(JSON.stringify({ ...SUGGESTIONS, suggestions: [] }), { status: 200 }));
    render(<AskBox onSubmit={vi.fn()} dropUp />);
    type(screen.getByRole("combobox"), "you can see the notes from last time probably in @my email");
    await flush();
    expect(screen.queryByText(/No record is named/)).toBeNull();
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.getByTestId("suggestions").className).toContain("bottom-full");
  });

  it("a question typed while an answer is being written waits, shows as next, and is asked when the answer ends", async () => {
    fetchMock.mockImplementation(async () => new Response(JSON.stringify({ ...SUGGESTIONS, suggestions: [] }), { status: 200 }));
    const onSubmit = vi.fn();
    const onStop = vi.fn();
    const { rerender } = render(<AskBox onSubmit={onSubmit} busy onStop={onStop} />);
    const box = screen.getByRole("combobox") as HTMLTextAreaElement;
    expect(screen.getByRole("button", { name: "Stop" })).toBeInTheDocument();
    type(box, "and the one before that?");
    fireEvent.keyDown(box, { key: "Enter" });
    expect(onSubmit).not.toHaveBeenCalled();
    expect(box.value).toBe("");
    expect(screen.getByTestId("ask-queued").textContent).toContain("and the one before that?");
    rerender(<AskBox onSubmit={onSubmit} busy={false} onStop={onStop} />);
    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit.mock.calls[0][0]).toBe("and the one before that?");
    expect(screen.queryByTestId("ask-queued")).toBeNull();
  });

  it("a waiting question can be cancelled", async () => {
    const onSubmit = vi.fn();
    const { rerender } = render(<AskBox onSubmit={onSubmit} busy onStop={vi.fn()} />);
    const box = screen.getByRole("combobox") as HTMLTextAreaElement;
    type(box, "never mind");
    fireEvent.keyDown(box, { key: "Enter" });
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    rerender(<AskBox onSubmit={onSubmit} busy={false} onStop={vi.fn()} />);
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("picks with the keyboard (Tab), inserts the label and sends it as a pinned entity", async () => {
    const onSubmit = vi.fn();
    render(<AskBox onSubmit={onSubmit} />);
    const box = screen.getByRole("combobox") as HTMLTextAreaElement;
    type(box, "why is @northbya");
    await flush();
    fireEvent.keyDown(box, { key: "ArrowDown" });
    expect(box.getAttribute("aria-activedescendant")).toBeTruthy();
    fireEvent.keyDown(box, { key: "Tab" });
    expect(box.value).toBe("why is Northbay Soap Co. ");
    expect(fetchMock).toHaveBeenCalledTimes(1);
    type(box, "why is Northbay Soap Co. late");
    fireEvent.keyDown(box, { key: "Enter" });
    expect(onSubmit).toHaveBeenCalledWith("why is Northbay Soap Co. late", [
      { object_id: "Customer:northbay", type: "Customer", label: "Northbay Soap Co." },
    ], []);
  });

  it("drops a pin whose name was edited out of the question", async () => {
    const onSubmit = vi.fn();
    render(<AskBox onSubmit={onSubmit} />);
    const box = screen.getByRole("combobox");
    type(box, "@northbya");
    await flush();
    fireEvent.keyDown(box, { key: "ArrowDown" });
    fireEvent.keyDown(box, { key: "Tab" });
    type(box, "something else");
    fireEvent.keyDown(box, { key: "Enter" });
    expect(onSubmit).toHaveBeenCalledWith("something else", [], []);
  });

  it("Escape closes the list and Enter then submits", async () => {
    const onSubmit = vi.fn();
    render(<AskBox onSubmit={onSubmit} />);
    const box = screen.getByRole("combobox");
    type(box, "@northbya");
    await flush();
    fireEvent.keyDown(box, { key: "Escape" });
    expect(box).toHaveAttribute("aria-expanded", "false");
    fireEvent.keyDown(box, { key: "Enter" });
    expect(onSubmit).toHaveBeenCalledWith("@northbya", [], []);
  });

  it("a failed lookup shows no list and no error text", async () => {
    fetchMock.mockImplementation(async () => new Response('{"detail":"boom"}', { status: 500 }));
    const { container } = render(<AskBox onSubmit={vi.fn()} />);
    type(screen.getByRole("combobox"), "@northbya");
    await flush();
    expect(screen.queryByRole("option")).toBeNull();
    expect(container.textContent).not.toContain("boom");
  });

  it("never submits an empty question", () => {
    const onSubmit = vi.fn();
    render(<AskBox onSubmit={onSubmit} />);
    const box = screen.getByRole("combobox");
    type(box, "   ");
    fireEvent.keyDown(box, { key: "Enter" });
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("asks with the deeper read only when Deep research is on", () => {
    const onSubmit = vi.fn();
    render(<AskBox onSubmit={onSubmit} deepable />);
    const box = screen.getByRole("combobox");
    type(box, "first");
    fireEvent.keyDown(box, { key: "Enter" });
    expect(onSubmit).toHaveBeenLastCalledWith("first", [], []);
    fireEvent.click(screen.getByRole("switch", { name: /Deep research/ }));
    type(box, "second");
    fireEvent.keyDown(box, { key: "Enter" });
    expect(onSubmit).toHaveBeenLastCalledWith("second", [], [], { deep: true });
  });

  it("turns Deep research off after a send, so each deep question needs a fresh click", () => {
    const onSubmit = vi.fn();
    render(<AskBox onSubmit={onSubmit} deepable />);
    const box = screen.getByRole("combobox");
    fireEvent.click(screen.getByRole("switch", { name: /Deep research/ }));
    type(box, "deep one");
    fireEvent.keyDown(box, { key: "Enter" });
    expect(screen.getByRole("switch")).toHaveAttribute("aria-checked", "false");
    type(box, "plain one");
    fireEvent.keyDown(box, { key: "Enter" });
    expect(onSubmit).toHaveBeenLastCalledWith("plain one", [], []);
  });

  it("sends a queued deep question once, with deep", () => {
    const onSubmit = vi.fn();
    const { rerender } = render(<AskBox onSubmit={onSubmit} deepable busy onStop={vi.fn()} />);
    const box = screen.getByRole("combobox");
    fireEvent.click(screen.getByRole("switch"));
    type(box, "later");
    fireEvent.keyDown(box, { key: "Enter" });
    expect(onSubmit).not.toHaveBeenCalled();
    rerender(<AskBox onSubmit={onSubmit} deepable busy={false} onStop={vi.fn()} />);
    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit).toHaveBeenCalledWith("later", [], [], { deep: true });
  });

  it("warms a session on focus and throttles repeated focus events", async () => {
    resetWarmAsk();
    render(<AskBox onSubmit={vi.fn()} />);
    const box = screen.getByRole("combobox");
    fireEvent.focus(box);
    fireEvent.blur(box);
    fireEvent.focus(box);
    await act(async () => {
      await Promise.resolve();
    });
    const warmCalls = fetchMock.mock.calls.filter(([url]) => url === "/api/ask/warm");
    expect(warmCalls).toHaveLength(1);
    expect(warmCalls[0][1]?.method).toBe("POST");
  });

  it("stops retrying /api/ask/warm for the session after a 403 refusal", async () => {
    resetWarmAsk();
    fetchMock.mockImplementation(async (url: string) =>
      url === "/api/ask/warm"
        ? new Response(JSON.stringify({ error: { code: "canary_route_refused" } }), { status: 403 })
        : new Response(JSON.stringify(SUGGESTIONS), { status: 200 }),
    );
    render(<AskBox onSubmit={vi.fn()} />);
    const box = screen.getByRole("combobox");
    fireEvent.focus(box);
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    // Advance past the 30s cooldown and focus again: must NOT fire a second 403 request.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(35_000);
    });
    fireEvent.blur(box);
    fireEvent.focus(box);
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    const warmCalls = fetchMock.mock.calls.filter(([url]) => url === "/api/ask/warm");
    expect(warmCalls).toHaveLength(1);
  });

  it("shows Queue and Steer now controls while busy, dispatches onQueue on Enter and onSteer on Cmd+Enter or click", () => {
    const onSubmit = vi.fn();
    const onQueue = vi.fn();
    const onSteer = vi.fn();
    const onStop = vi.fn();
    render(<AskBox onSubmit={onSubmit} onQueue={onQueue} onSteer={onSteer} onStop={onStop} busy attachable />);

    const box = screen.getByRole("combobox") as HTMLTextAreaElement;
    // Composer and attach stay enabled while busy
    expect(box).not.toBeDisabled();
    expect(screen.getByLabelText("Attach files or images")).not.toBeDisabled();

    type(box, "break that down by vendor");
    expect(screen.getByTestId("ask-queue-btn")).toBeInTheDocument();
    expect(screen.getByTestId("ask-steer-btn")).toBeInTheDocument();

    // Default Enter queues
    fireEvent.keyDown(box, { key: "Enter" });
    expect(onQueue).toHaveBeenCalledWith("break that down by vendor", [], []);
    expect(onSubmit).not.toHaveBeenCalled();
    expect(box.value).toBe("");

    // Cmd+Enter steers immediately
    type(box, "actually check CAD only");
    fireEvent.keyDown(box, { key: "Enter", metaKey: true });
    expect(onSteer).toHaveBeenCalledWith("actually check CAD only", [], []);
    expect(box.value).toBe("");

    // Clicking Steer now button also steers immediately
    type(box, "focus on late POs");
    fireEvent.click(screen.getByTestId("ask-steer-btn"));
    expect(onSteer).toHaveBeenLastCalledWith("focus on late POs", [], []);
  });

  it("phrases alert-condition starters naturally in ask-start", async () => {
    const { riskStarter } = await import("./ask-start");
    expect(riskStarter({ label: "Batch on quality hold", kind: "batch_qc_hold" })).toBe("Which open orders are affected by a batch on quality hold?");
    expect(riskStarter({ label: "Price below cost", kind: "customer_price_below_cost" })).toBe("What needs attention for price below cost?");
    expect(riskStarter({ label: "SO 10433", kind: "order" })).toBe("What is putting SO 10433 at risk?");
  });

  it("renders an Apple Liquid Glass floating composer without the old read-only dot badge and with shortcut hints", () => {
    const { rerender } = render(<AskBox onSubmit={vi.fn()} attachable deepable spaceLabel="Finance" />);
    const form = screen.getByTestId("ask-composer-form");
    expect(form.className).toContain("rounded-2xl");
    expect(form.className).toContain("liquid-glass-surface");
    expect(form.className).toContain("focus-within:border-fg/30");
    expect(form.className).not.toContain("border-accent");
    expect(screen.queryByTestId("composer-space-badge")).toBeNull();
    expect(screen.getByRole("combobox")).toHaveAttribute("placeholder", "Ask a question, @ for customers, POs or orders");
    expect(screen.getByTestId("composer-shortcut-hint")).toHaveTextContent("Enter to send");

    rerender(<AskBox onSubmit={vi.fn()} attachable deepable spaceLabel="Finance" busy onStop={vi.fn()} />);
    expect(screen.getByTestId("composer-shortcut-hint")).toHaveTextContent(/(?:Cmd\+Enter|⌘\s*↵|Ctrl\s*↵) to steer/);
  });

  it("opens no / skills menu when / is typed (owner 12-02: prompt prefixes over the same Ask)", () => {
    render(<AskBox onSubmit={vi.fn()} attachable deepable />);
    const box = screen.getByRole("combobox") as HTMLTextAreaElement;
    type(box, "/qc");
    expect(screen.getByTestId("skills-menu")).toHaveAttribute("hidden");
    expect(screen.queryByTestId("skills-menu-btn")).toBeNull();
    expect(box.value).toBe("/qc");
  });

  it("wires de-bloated AskCommandBar cleanly into AskBox when optionality props are supplied", () => {
    const states: AskOptionalityState[] = [];
    const scopeChanges: string[] = [];
    function Controlled() {
      const [opt, setOpt] = useState<AskOptionalityState>(DEFAULT_OPTIONALITY_STATE);
      const [scopeId, setScopeId] = useState("all");
      return (
        <AskBox
          onSubmit={vi.fn()}
          attachable
          deepable
          optionality={opt}
          onOptionalityChange={(next) => {
            states.push(next);
            setOpt(next);
          }}
          scopes={[
            { id: "all", label: "All Petra", hint: "Across Petra" },
            { id: "finance", label: "Finance", hint: "Margins and AR" },
          ]}
          scopeId={scopeId}
          onScopeChange={(next) => {
            scopeChanges.push(next);
            setScopeId(next);
          }}
        />
      );
    }
    const { container } = render(<Controlled />);

    expect(screen.getByTestId("ask-command-bar-slot")).toBeInTheDocument();
    expect(screen.queryByTestId("skills-menu-btn")).toBeNull();
    expect(container.innerHTML).not.toContain("rounded-full");

    // De-bloated footer shows compact Tools, Scope, and Mode pills without inline Commands/Playbooks/Sources/Format buttons
    expect(screen.getByTestId("ask-tools-trigger")).toBeInTheDocument();
    expect(screen.getByTestId("ask-scope-trigger")).toHaveTextContent("Scope:All Petra");
    expect(screen.getByTestId("ask-mode-trigger")).toHaveTextContent("Auto");
    expect(screen.queryByTestId("slash-menu-trigger")).toBeNull();

    // Switching department scope from the single Scope dropdown pill
    fireEvent.click(screen.getByTestId("ask-scope-trigger"));
    fireEvent.click(screen.getByTestId("space-pill-finance"));
    expect(scopeChanges).toEqual(["finance"]);
    expect(screen.getByTestId("ask-scope-trigger")).toHaveTextContent("Scope:Finance");

    const box = screen.getByRole("combobox") as HTMLTextAreaElement;
    type(box, "/br");
    expect(screen.queryByTestId("slash-command-popover")).toBeNull();
    expect(screen.getByTestId("skills-menu")).toHaveAttribute("hidden");

    // Redundant bottom Deep research switch is hidden when AskCommandBar owns modes
    expect(screen.queryByTestId("deep-toggle")).toBeNull();
    fireEvent.click(screen.getByTestId("ask-mode-trigger"));
    fireEvent.click(screen.getByTestId("ask-mode-auto"));
    expect(states[states.length - 1]?.mode).toBe("auto");
  });
  it("keeps follow-up suggestions in the interactive row for pointer selection and dismissal", async () => {
    vi.stubGlobal("cancelAnimationFrame", clearTimeout);
    render(<AskBox size="md" inlineComposer dropUp onSubmit={vi.fn()}
      optionality={DEFAULT_OPTIONALITY_STATE} onOptionalityChange={vi.fn()} />);
    const box = screen.getByRole("combobox");
    type(box, "/");
    expect(screen.getByTestId("skills-menu")).not.toBeVisible();
    type(box, "@northbya");
    await flush();
    const list = screen.getByTestId("suggestions");
    expect(list).toBeVisible();
    expect(list.closest(".ask-composer-row")).toContainElement(box);
    fireEvent.blur(box);
    await act(async () => { await vi.advanceTimersByTimeAsync(150); });
    expect(list).not.toBeVisible();
    type(box, "@north");
    await flush();
    fireEvent.mouseDown(screen.getByRole("option", { name: /Northbay Soap/ }));
    expect(list).not.toBeVisible();
    expect((box as HTMLTextAreaElement).value).toContain("Northbay Soap");
  });

  it.each(["lg", "md"] as const)("attaches the live glass surface to the inline %s composer", (size) => {
    vi.stubGlobal("cancelAnimationFrame", clearTimeout);
    const { rerender } = render(<AskBox size={size} inlineComposer onSubmit={vi.fn()}
      optionality={DEFAULT_OPTIONALITY_STATE} onOptionalityChange={vi.fn()} />);
    const form = screen.getByTestId("ask-composer-form");
    expect(form).toHaveAttribute("data-inline-composer");
    expect(form).toHaveClass("liquid-glass-surface", "rounded-2xl");
    expect(form).toHaveAttribute("data-liquid-glass");
    expect(form).toHaveAttribute("data-lg-surface", "1");
    rerender(<AskBox size="sm" onSubmit={vi.fn()} />);
    expect(form).not.toHaveAttribute("data-inline-composer");
    expect(form).not.toHaveAttribute("data-liquid-glass");
  });

  it("keeps the desktop field between Tools and Scope and exposes a chosen mode", () => {
    function Desktop() {
      const [opt, setOpt] = useState<AskOptionalityState>(DEFAULT_OPTIONALITY_STATE);
      return <AskBox inlineComposer attachable onSubmit={vi.fn()} placeholder="Ask a follow-up"
        optionality={opt} onOptionalityChange={setOpt}
        scopes={[{ id: "all", label: "All Petra", hint: "All departments" }]} onScopeChange={vi.fn()} />;
    }
    // Match the timeout-backed animation frame in this suite when switching modes.
    vi.stubGlobal("cancelAnimationFrame", clearTimeout);
    const { unmount } = render(<Desktop />);
    const field = screen.getByRole("combobox");
    const tools = screen.getByRole("button", { name: "Tools and options" });
    const scope = screen.getByRole("button", { name: "Scope: All Petra" });
    expect(field).toHaveAttribute("rows", "1");
    expect(tools.nextElementSibling).toBe(field);
    expect(field.nextElementSibling).toBe(scope);
    expect(scope.textContent).toBe("All Petra");
    expect(screen.queryByTestId("ask-mode-trigger")).toBeNull();
    fireEvent.click(tools);
    expect(screen.getByTestId("tools-attach-btn")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: /Response mode Auto/ }));
    fireEvent.click(screen.getByTestId("ask-mode-deep"));
    expect(screen.getByTestId("ask-mode-trigger")).toBeVisible();
    fireEvent.click(screen.getByTestId("ask-mode-trigger"));
    fireEvent.click(screen.getByTestId("ask-mode-auto"));
    expect(screen.queryByTestId("ask-mode-trigger")).toBeNull();
    expect(screen.getByTestId("ask-voice-mic")).toBeVisible();
    type(field, "First line\nSecond line");
    expect(screen.getByRole("button", { name: "Ask" })).toBeEnabled();
    unmount();
  });

});
