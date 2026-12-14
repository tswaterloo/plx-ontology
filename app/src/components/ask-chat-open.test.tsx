import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { readFileSync } from "node:fs";
import path from "node:path";
import type { AskChats } from "@/lib/types";

let currentSearch = "";
const searchListeners = new Set<() => void>();
const nativeReplaceState = window.history.replaceState.bind(window.history);

function notifySearchFromHref(nextHref: string) {
  const url = new URL(nextHref, "http://localhost");
  const nextSearch = url.search.replace(/^\?/, "");
  if (nextSearch !== currentSearch) {
    currentSearch = nextSearch;
    for (const fn of [...searchListeners]) fn();
  }
}

function setUrl(nextHref: string) {
  const url = new URL(nextHref, "http://localhost");
  nativeReplaceState(window.history.state, "", `${url.pathname}${url.search}`);
  notifySearchFromHref(`${url.pathname}${url.search}`);
}

let routerReplaceImpl: ((href: string) => void) | null = null;

vi.mock("next/link", () => ({
  default: ({
    href,
    children,
    onClick,
    ...rest
  }: {
    href: string;
    children: React.ReactNode;
    onClick?: React.MouseEventHandler<HTMLAnchorElement>;
  } & React.AnchorHTMLAttributes<HTMLAnchorElement>) => (
    <a
      href={href}
      {...rest}
      onClick={(e) => {
        e.preventDefault();
        onClick?.(e);
        setUrl(href);
      }}
    >
      {children}
    </a>
  ),
}));

vi.mock("next/navigation", async () => {
  const React = await import("react");
  return {
    useRouter: () => ({
      push: (href: string) => setUrl(href),
      replace: (href: string) => (routerReplaceImpl ? routerReplaceImpl(href) : setUrl(href)),
    }),
    useSearchParams: () => {
      const [search, setSearch] = React.useState(currentSearch);
      React.useEffect(() => {
        const sync = () => setSearch(currentSearch);
        searchListeners.add(sync);
        return () => {
          searchListeners.delete(sync);
        };
      }, []);
      return React.useMemo(() => new URLSearchParams(search), [search]);
    },
  };
});

const CHAT_LIST: AskChats = {
  available: true,
  chats: [1, 2, 3, 4, 5, 6, 7].map((n) => ({
    conversation_id: `chat-${n}`,
    title: `Topic ${n} summary`,
    named: true,
    pinned: false,
    questions: 1,
    last_at: new Date(Date.now() - n * 60_000).toISOString(),
    running: false,
  })),
};

let activeChatList: AskChats = CHAT_LIST;

const getWorkThreadMock = vi.fn();
const askStreamMock = vi.fn();

vi.mock("@/components/ask-box", () => ({
  AskBox: ({
    placeholder,
    onSubmit,
  }: {
    placeholder?: string;
    onSubmit?: (question: string, pins?: unknown[], files?: unknown[]) => void;
  }) => (
    <div data-testid="ask-box-stub">
      <span>{placeholder ?? ""}</span>
      <button
        type="button"
        data-testid="ask-box-submit-fresh"
        onClick={() => onSubmit?.("Fresh question from test", [], [])}
      >
        Submit fresh
      </button>
    </div>
  ),
}));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    ask: (...args: unknown[]) => askStreamMock(...args),
    askOptionality: vi.fn(async () => ({
      modes: [],
      commands: [],
      display_formats: [],
      mcp_sources: [],
      departments: [],
      skills: [],
      template_kinds: [],
      measures_count: 0,
    })),
    getAskChats: vi.fn(async () => activeChatList),
    peekAskChats: vi.fn(() => activeChatList),
    prefetchWorkThread: vi.fn(),
    getWorkThread: (...args: unknown[]) => getWorkThreadMock(...args),
    suggest: vi.fn(async () => ({ query: "", source: "fixture", took_ms: 1, suggestions: [] })),
    warmAsk: vi.fn(),
    resetWarmAsk: vi.fn(),
    getHome: vi.fn(async () => ({ items: [], needs: [], recent_questions: [], greeting: "" })),
    me: vi.fn(async () => ({ employee: { name: "Demo", role: "owner", email: "demo@example.com" }, signing_out: false })),
    unreadCount: vi.fn(async () => 0),
  };
});

import AskPage from "@/app/(w)/ask/page";
import { resetThreadStoreForTests } from "@/lib/thread";
import { resetWarmAsk } from "@/lib/api";

function makeWorkThreadResponse(cid: string) {
  return {
    thread: `ask:${cid}`,
    events: [],
    resume: {
      turns: [
        {
          question: `Question for ${cid}`,
          answer: {
            answer_id: `ans-${cid}`,
            conversation_id: cid,
            question: `Question for ${cid}`,
            outcome: "answered",
            latency_ms: 100,
            direct_answer: `Unique answer body for ${cid}.`,
            facts: [],
            not_found: [],
            hidden: { count: 0 },
            conflicts: [],
            freshness: {},
            cited: [],
          },
          withheld: null,
          rechecked: null,
        },
      ],
      active_run: null,
    },
  };
}

describe("Ask sidebar chat-open deterministic switching (Wave 17A)", () => {
  beforeEach(() => {
    resetThreadStoreForTests();
    resetWarmAsk();
    getWorkThreadMock.mockReset();
    askStreamMock.mockReset();
    activeChatList = CHAT_LIST;
    routerReplaceImpl = null;
    currentSearch = "";
    nativeReplaceState(null, "", "/ask");
  });

  it("switches deterministically on every single click across 7 sidebar chats, never reverting ?c= via replaceState", async () => {
    const replaceSpy = vi.spyOn(window.history, "replaceState");
    const resolvers = new Map<string, (val: unknown) => void>();

    getWorkThreadMock.mockImplementation((thread: string, signal?: AbortSignal) => {
      const cid = thread.replace(/^ask:/, "");
      return new Promise((resolve, reject) => {
        const onAbort = () => reject(Object.assign(new Error("aborted"), { name: "AbortError" }));
        signal?.addEventListener("abort", onAbort, { once: true });
        resolvers.set(cid, (val) => {
          signal?.removeEventListener("abort", onAbort);
          resolve(val);
        });
      });
    });

    const user = userEvent.setup();
    render(<AskPage />);

    // Chats rail defaults collapsed behind the Chats toggle so reading canvas stays spacious
    expect(screen.queryByTestId("ask-chats-rail")).toBeNull();
    await user.click(screen.getByTestId("expand-ask-chats"));

    // Wait for sidebar chats to appear
    await screen.findByText("Topic 1 summary");

    // Open chat-1 (uncached): immediately shows resuming skeleton, then loads chat-1
    await user.click(screen.getByRole("link", { name: /Topic 1 summary/ }));
    expect(screen.getByTestId("ask-resuming")).toBeInTheDocument();
    expect(window.location.search).toBe("?c=chat-1");
    await act(async () => {
      resolvers.get("chat-1")?.(makeWorkThreadResponse("chat-1"));
    });
    expect(await screen.findByText("Unique answer body for chat-1.")).toBeInTheDocument();

    // Now click across chats 2, 3, 4, 5, 6, 7 — verifying EVERY click switches cleanly and NEVER reverts to chat-1!
    for (const n of [2, 3, 4, 5, 6, 7]) {
      const cid = `chat-${n}`;
      await user.click(screen.getByRole("link", { name: new RegExp(`Topic ${n} summary`) }));
      expect(window.location.search).toBe(`?c=${cid}`);
      // Old chat MUST NOT linger on screen while the new uncached chat is loading
      expect(screen.getByTestId("ask-resuming")).toBeInTheDocument();
      await act(async () => {
        resolvers.get(cid)?.(makeWorkThreadResponse(cid));
      });
      expect(await screen.findByText(`Unique answer body for ${cid}.`)).toBeInTheDocument();
      expect(window.location.search).toBe(`?c=${cid}`);
    }

    // Now click rapidly back to already-cached chats (chat-1 -> chat-4 -> chat-2 -> chat-7): instant switch with ZERO extra fetches!
    const callsBeforeCached = getWorkThreadMock.mock.calls.length;
    for (const n of [1, 4, 2, 7, 3]) {
      const cid = `chat-${n}`;
      await user.click(screen.getByRole("link", { name: new RegExp(`Topic ${n} summary`) }));
      expect(await screen.findByText(`Unique answer body for ${cid}.`)).toBeInTheDocument();
      expect(window.location.search).toBe(`?c=${cid}`);
    }
    expect(getWorkThreadMock.mock.calls.length).toBe(callsBeforeCached);
    replaceSpy.mockRestore();
  });

  it("aborts slow in-flight fetch when user rapidly clicks another chat and surfaces error + retry cleanly on failure", async () => {
    const signals: Record<string, AbortSignal | undefined> = {};
    let failOnce = true;

    getWorkThreadMock.mockImplementation((thread: string, signal?: AbortSignal) => {
      const cid = thread.replace(/^ask:/, "");
      signals[cid] = signal;
      if (cid === "chat-2") {
        // Never resolves unless aborted
        return new Promise((_resolve, reject) => {
          signal?.addEventListener("abort", () => reject(Object.assign(new Error("aborted"), { name: "AbortError" })), { once: true });
        });
      }
      if (cid === "chat-3" && failOnce) {
        failOnce = false;
        return Promise.reject(new Error("Temporary server hiccup"));
      }
      return Promise.resolve(makeWorkThreadResponse(cid));
    });

    const user = userEvent.setup();
    render(<AskPage />);
    await user.click(screen.getByTestId("expand-ask-chats"));
    await screen.findByText("Topic 1 summary");

    // Load chat-1 first
    await user.click(screen.getByRole("link", { name: /Topic 1 summary/ }));
    expect(await screen.findByText("Unique answer body for chat-1.")).toBeInTheDocument();

    // Rapidly click slow chat-2, then immediately click chat-4 -> chat-2 fetch is aborted and chat-4 loads cleanly
    await user.click(screen.getByRole("link", { name: /Topic 2 summary/ }));
    expect(screen.getByTestId("ask-resuming")).toBeInTheDocument();
    await user.click(screen.getByRole("link", { name: /Topic 4 summary/ }));
    expect(signals["chat-2"]?.aborted).toBe(true);
    expect(await screen.findByText("Unique answer body for chat-4.")).toBeInTheDocument();

    // Click chat-3 which fails first -> shows error notice instead of stale chat-4, then Retry loads chat-3!
    await user.click(screen.getByRole("link", { name: /Topic 3 summary/ }));
    expect(await screen.findByTestId("ask-resume-error")).toHaveTextContent("This conversation couldn't be opened.");
    expect(screen.queryByText("Unique answer body for chat-4.")).toBeNull();
    await user.click(screen.getByRole("button", { name: /try again/i }));
    expect(await screen.findByText("Unique answer body for chat-3.")).toBeInTheDocument();
  });

  it("never ping-pongs URLs when starting a fresh chat, switching away, and switching back (Next.js 16 replaceState sync) and avoids resuming flash on New chat", async () => {
    // Next.js 16 patches window.history.replaceState to notify useSearchParams subscribers synchronously.
    let replaceCalls = 0;
    const replaceSpy = vi.spyOn(window.history, "replaceState").mockImplementation((state, unused, url) => {
      replaceCalls += 1;
      if (replaceCalls > 20) {
        throw new Error(`Infinite replaceState ping-pong loop detected (${replaceCalls} calls)`);
      }
      nativeReplaceState(state, unused, url);
      if (typeof url === "string") {
        notifySearchFromHref(url);
      }
    });

    let freshId = "";
    askStreamMock.mockImplementation(async function* (req: { conversation_id?: string }) {
      freshId = req?.conversation_id || "chat-new";
      activeChatList = {
        available: true,
        chats: [
          {
            conversation_id: freshId,
            title: "Fresh question from test",
            named: true,
            pinned: false,
            questions: 1,
            last_at: new Date().toISOString(),
            running: false,
          },
          ...CHAT_LIST.chats,
        ],
      };
      yield {
        event: "answer",
        data: makeWorkThreadResponse(freshId).resume.turns[0].answer,
      };
    });

    getWorkThreadMock.mockImplementation((thread: string) => {
      const cid = thread.replace(/^ask:/, "");
      return Promise.resolve(makeWorkThreadResponse(cid));
    });

    const user = userEvent.setup();
    render(<AskPage />);
    await user.click(screen.getByTestId("expand-ask-chats"));
    await screen.findByText("Topic 2 summary");

    // 1. Start a fresh chat on /ask (no ?c=) -> Effect 2 stamps ?c=<freshId> and notifies useSearchParams
    await user.click(screen.getByTestId("ask-box-submit-fresh"));
    await waitFor(() => expect(freshId).not.toBe(""));
    expect(await screen.findByText(`Unique answer body for ${freshId}.`)).toBeInTheDocument();
    await waitFor(() => expect(window.location.search).toBe(`?c=${freshId}`));
    const callsAfterStamp = replaceCalls;
    expect(callsAfterStamp).toBe(1);

    // 2. Switch to chat-2
    await user.click(screen.getByRole("link", { name: /Topic 2 summary/ }));
    expect(await screen.findByText("Unique answer body for chat-2.")).toBeInTheDocument();
    expect(window.location.search).toBe("?c=chat-2");
    expect(replaceCalls).toBe(callsAfterStamp);

    // 3. Switch BACK to freshId -> MUST settle cleanly on freshId with ZERO replaceState ping-pong!
    await user.click(screen.getByRole("link", { name: /Fresh question from test/ }));
    expect(await screen.findByText(`Unique answer body for ${freshId}.`)).toBeInTheDocument();
    expect(window.location.search).toBe(`?c=${freshId}`);
    expect(replaceCalls).toBe(callsAfterStamp);

    // 4. Click "New chat" while router.replace("/ask") is deferred -> must NEVER flash ask-resuming
    let finishRouterReplace: (() => void) | null = null;
    routerReplaceImpl = (href: string) => {
      finishRouterReplace = () => setUrl(href);
    };
    const newButtons = screen.getAllByRole("button", { name: /new chat/i });
    await user.click(newButtons[0]);
    expect(screen.queryByTestId("ask-resuming")).toBeNull();
    await act(async () => {
      finishRouterReplace?.();
    });
    expect(window.location.search).toBe("");
    expect(screen.queryByTestId("ask-resuming")).toBeNull();

    // 5. Clicking back into the chat after "New chat" actually loads it again!
    routerReplaceImpl = null;
    await user.click(screen.getByRole("link", { name: /Topic 2 summary/ }));
    expect(await screen.findByText("Unique answer body for chat-2.")).toBeInTheDocument();
    expect(window.location.search).toBe("?c=chat-2");

    replaceSpy.mockRestore();
  });
  it("shows the saved desktop title and keyboard controls without duplicating rail actions", async () => {
    const original = window.matchMedia;
    const media = vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
      ...original(query), matches: query === "(min-width: 1024px)",
    }));
    try {
      getWorkThreadMock.mockImplementation(async () => makeWorkThreadResponse("chat-1"));
      setUrl("/ask?c=chat-1");
      const user = userEvent.setup();
      render(<AskPage />);
      await screen.findByText("Unique answer body for chat-1.");
      const header = within(screen.getByTestId("ask-desktop-header"));
      expect(header.getByRole("heading")).toHaveTextContent("Topic 1 summary");
      expect(header.getByTestId("pin-ask-thread")).toHaveAccessibleName(/sidebar/);
      const toggle = header.getByRole("button", { name: "Show chats" });
      toggle.focus();
      await user.keyboard("{Enter}");
      expect(header.getByRole("button", { name: "Hide chats" })).toHaveAttribute("aria-expanded", "true");
      expect(header.queryByRole("button", { name: "New chat" })).toBeNull();
      await user.keyboard("{Enter}");
      const compose = header.getByRole("button", { name: "New chat" });
      expect(compose.title).toContain("New chat");
      await user.click(compose);
      await waitFor(() => expect(header.getByRole("heading")).toHaveTextContent(/^Ask$/));
      expect(header.queryByTestId("pin-ask-thread")).toBeNull();
    } finally {
      media.mockRestore();
    }
  });

  it("opens numbered sources directly from the answer and returns to the source count", async () => {
    const original = window.matchMedia;
    const media = vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
      ...original(query), matches: query === "(min-width: 1024px)",
    }));
    try {
      const response = makeWorkThreadResponse("chat-1");
      Object.assign(response.resume.turns[0].answer, {
        extras: { why: ["Checked the original record."] },
        evidence: [{ handle: "record://lot/12", system: "File", kind: "Record", title: "Lot 12", opened: true }],
      });
      getWorkThreadMock.mockResolvedValue(response);
      setUrl("/ask?c=chat-1");
      const user = userEvent.setup();
      render(<AskPage />);
      const trigger = await screen.findByRole("button", { name: "1 source" });
      await user.click(trigger);
      const reader = await screen.findByTestId("ask-reader");
      expect(await within(reader).findByRole("tab", { name: /Sources/, selected: true })).toBeVisible();
      await user.keyboard("{Escape}");
      await waitFor(() => expect(trigger).toHaveFocus());
    } finally {
      media.mockRestore();
    }
  });

  it.each(["Back to answer", "Escape"])(
    "opens How I got this in the desktop reader and restores the thread on %s",
    async (closeWith) => {
      const original = window.matchMedia;
      const media = vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
        ...original(query), matches: query === "(min-width: 1024px)",
      }));
      try {
        const response = makeWorkThreadResponse("chat-1");
        const reason = "Both invoices are still open.";
        Object.assign(response.resume.turns[0].answer, { extras: { why: [reason] } });
        getWorkThreadMock.mockResolvedValue(response);
        setUrl("/ask?c=chat-1");
        const user = userEvent.setup();
        render(<AskPage />);
        const answer = await screen.findByText("Unique answer body for chat-1.");
        const thread = screen.getByTestId("ask-thread-workspace");
        const trigger = within(thread).getByTestId("answer-how-open");
        expect(within(screen.getByTestId("ask-desktop-header")).getByRole("heading"))
          .toHaveTextContent("Topic 1 summary");
        expect(thread).not.toHaveAttribute("inert");

        await user.click(trigger);
        const reader = await screen.findByTestId("ask-reader");
        expect(await within(reader).findByTestId("how-why")).toHaveTextContent(reason);
        expect(reader.closest("[inert]")).toBeNull();
        expect(thread).toHaveAttribute("inert");
        expect(thread).toContainElement(answer);
        expect(answer).toBeInTheDocument();
        expect(screen.queryByTestId("ask-side-panel")).toBeNull();
        expect(screen.queryByTestId("side-panel-resize-handle")).toBeNull();

        const back = within(reader).getByRole("button", { name: "Back to answer" });
        if (closeWith === "Escape") {
          back.focus();
          expect(back).toHaveFocus();
          await user.keyboard("{Escape}");
        } else {
          await user.click(back);
        }
        await waitFor(() => expect(screen.queryByTestId("ask-reader")).toBeNull());
        expect(thread).not.toHaveAttribute("inert");
        expect(within(thread).getByText("Unique answer body for chat-1.")).toBe(answer);
        await waitFor(() => expect(trigger).toHaveFocus());
      } finally {
        media.mockRestore();
      }
    },
  );

  it("an open chat offers New chat with the rail folded, by button and by Ctrl+Shift+O (12-05 walk)", async () => {
    getWorkThreadMock.mockImplementation(async (thread: string) => makeWorkThreadResponse(thread.replace(/^ask:/, "")));
    setUrl("/ask?c=chat-1");
    const user = userEvent.setup();
    render(<AskPage />);
    expect(await screen.findByText("Unique answer body for chat-1.")).toBeInTheDocument();
    // the rail is folded: the header still says New chat, in words
    expect(screen.queryByTestId("ask-chats-rail")).toBeNull();
    const btn = screen.getByTestId("ask-header-new-chat");
    expect(btn).toHaveTextContent("New chat");
    expect(btn.className).not.toMatch(/(?:^|\s)md:hidden(?:\s|$)/);   // shown on a desktop too
    await user.click(btn);
    await waitFor(() => expect(window.location.search).toBe(""));
    expect(screen.queryByText("Unique answer body for chat-1.")).toBeNull();
    // and the keys do the same from an open chat
    setUrl("/ask?c=chat-2");
    expect(await screen.findByText("Unique answer body for chat-2.")).toBeInTheDocument();
    await user.keyboard("{Control>}{Shift>}O{/Shift}{/Control}");
    await waitFor(() => expect(window.location.search).toBe(""));
    expect(screen.queryByText("Unique answer body for chat-2.")).toBeNull();
  });

  it("the question, the answer and the follow-up box sit in one column of one width (12-05 owner: off-centre thread)", async () => {
    getWorkThreadMock.mockImplementation(async (thread: string) => makeWorkThreadResponse(thread.replace(/^ask:/, "")));
    setUrl("/ask?c=chat-1");
    render(<AskPage />);
    expect(await screen.findByText("Unique answer body for chat-1.")).toBeInTheDocument();
    const question = screen.getAllByTestId("user-question")[0];
    const thread = question.closest(".ask-column") as HTMLElement;
    const dockFrame = screen.getByTestId("composer-dock").querySelector(".ask-column") as HTMLElement;
    expect(thread).not.toBeNull();
    expect(dockFrame).not.toBeNull();
    // one frame: same left edge and width for the thread and the follow-up box
    const place = (el: HTMLElement) => el.className.split(/\s+/).filter((c) => /^(?:[a-z]+:)?(?:m[lrx]?-|w-|max-w-|p[lrx]-)/.test(c)).sort();
    expect(place(thread)).toContain("max-w-[848px]");
    expect(place(dockFrame)).toEqual(place(thread));
    // the question is not a right-floating bubble of its own width
    expect(question.className).not.toMatch(/max-w-/);
    expect(question.parentElement!.className).not.toMatch(/items-end/);
    // no narrower cap on the answer's prose or on its sources panel than the column itself
    const css = ["src/app/(w)/legacy.css", "src/app/(w)/w.css"].map((f) => readFileSync(path.join(process.cwd(), f), "utf8")).join("\n");
    expect(css).not.toMatch(/simple-answer"\][^{]*\{[^}]*max-width:\s*\d+ch/);
    const answerSrc = readFileSync(path.join(process.cwd(), "src/components/simple-answer.tsx"), "utf8");
    const panel = answerSrc.slice(answerSrc.lastIndexOf("<div", answerSrc.indexOf('data-testid="simple-verification"')), answerSrc.indexOf('data-testid="simple-verification"'));
    expect(panel).not.toMatch(/max-w-\[/);
  });
});
