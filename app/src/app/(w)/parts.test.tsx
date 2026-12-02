import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AssistJob, AssistPiece } from "@/lib/api";

const mocks = vi.hoisted(() => ({
  openRecord: vi.fn(),
  tell: vi.fn(),
  search: vi.fn(),
  decideAssistPiece: vi.fn(),
  prepareAssistChange: vi.fn(),
  getPrepared: vi.fn(),
  preparedStep: vi.fn(),
  suggest: vi.fn(),
}));

vi.mock("./shell", () => ({
  Avatar: ({ name }: { name: string }) => <span data-testid="avatar-mock">{name}</span>,
  useW: () => ({ openRecord: mocks.openRecord, tell: mocks.tell, search: mocks.search }),
}));

vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  decideAssistPiece: (...a: unknown[]) => mocks.decideAssistPiece(...a),
  prepareAssistChange: (...a: unknown[]) => mocks.prepareAssistChange(...a),
  getPrepared: (...a: unknown[]) => mocks.getPrepared(...a),
  preparedStep: (...a: unknown[]) => mocks.preparedStep(...a),
  suggest: (...a: unknown[]) => mocks.suggest(...a),
}));

import { cleanAvatarName, Inline, Piece, Rich } from "./parts";

function makePiece(overrides: Partial<AssistPiece> = {}): AssistPiece {
  return {
    n: 1,
    title: "Follow up with supplier on PO100109",
    instruction: "Follow up on PO100109",
    status: "prepared",
    why: "",
    message: "",
    summary: "Draft email prepared for your confirmation.",
    reply: "Hi Jordan,\n\nCould you share the delivery date for PO100109?\n\nThanks",
    ask: null,
    proposals: [
      {
        tool: "send_email",
        arguments: {
          system: "Mail",
          change: {
            to: ["jordan@supplier.example"],
            cc: ["ops@company.example"],
            subject: "PO100109 ETA",
            body: "Hi Jordan,\n\nCould you share the delivery date for PO100109?\n\nThanks",
          },
        },
      },
    ],
    todos: [],
    note: "",
    warning: "",
    nothing: "",
    held_back: [],
    reads: [],
    tool_reads: [],
    reads_traced: false,
    records_unread: [],
    unread_reads: [],
    planned_records: [],
    decision: "",
    edited_text: "",
    prepared_ids: {},
    ...overrides,
  };
}

function makeJob(pieces: AssistPiece[]): AssistJob {
  return {
    job_id: "job-1",
    text: "Follow up on PO100109",
    status: "finished",
    reason: "",
    message: "",
    progress: "",
    requested_at: "2026-12-01T10:00:00Z",
    summary: "",
    checklist: [],
    found: "",
    not_found: "",
    nothing: "",
    planned: 1,
    unread: [],
    fallbacks: [],
    plan_reads: [],
    unread_reads: [],
    pieces,
  };
}

describe("Inline & Rich record citation chips", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("keeps zero whitespace between chips and adjacent commas or parentheses and zero outer chip margins", () => {
    const { container } = render(
      <p>
        <Inline text="4 batches on hold (BC-26323F, BC-26317E, BC-26316B, BC-26280B), plus **BC-19094B**, M10 Body Therapy (bulk BC-26292D) next." />
      </p>,
    );

    expect(container.textContent).toBe(
      "4 batches on hold (BC-26323F, BC-26317E, BC-26316B, BC-26280B), plus BC-19094B, M10 Body Therapy (bulk BC-26292D) next.",
    );
    expect(container.textContent).not.toMatch(/\(\s+BC-/);
    expect(container.textContent).not.toMatch(/BC-[A-Z0-9]+\s+[,)]/);

    const buttons = Array.from(container.querySelectorAll<HTMLButtonElement>("button.chip"));
    expect(buttons).toHaveLength(6);
    for (const btn of buttons) {
      expect(btn.style.marginLeft).toBe("0px");
      expect(btn.style.marginRight).toBe("0px");
      const parent = btn.parentElement!;
      expect(parent.tagName).toBe("SPAN");
      expect(parent.className).toContain("whitespace-nowrap");
      expect(parent.className).not.toContain("inline-flex");
      const siblings = Array.from(parent.childNodes);
      const btnIdx = siblings.indexOf(btn);
      const prev = btnIdx > 0 ? siblings[btnIdx - 1].textContent ?? "" : "";
      const next = btnIdx < siblings.length - 1 ? siblings[btnIdx + 1].textContent ?? "" : "";
      expect(prev).not.toMatch(/\s$/);
      expect(next).not.toMatch(/^\s/);
    }
  });

  it("matches PO100109, PO-346, PO 375, AO-26334E, OR1000154282, SO100108, IN1000180904, QT1000012345, and TASK-409", () => {
    const { container } = render(
      <p>
        <Inline text="Check PO100109, PO-346, PO 375, AO-26334E, OR1000154282, SO100108, BC-26280B, IN1000180904, QT1000012345 and TASK-409." />
      </p>,
    );
    const chipBtns = Array.from(container.querySelectorAll<HTMLButtonElement>("button.chip")).map((b) => b.textContent);
    expect(chipBtns).toEqual([
      "PO100109",
      "PO-346",
      "PO 375",
      "AO-26334E",
      "OR1000154282",
      "SO100108",
      "BC-26280B",
      "IN1000180904",
      "QT1000012345",
    ]);
    const taskLink = container.querySelector<HTMLAnchorElement>("a.chip.k-task");
    expect(taskLink?.textContent).toBe("TASK-409");
  });

  it("renders entity codes inside bullet KV keys as clickable chips", () => {
    const { container } = render(
      <Rich text={"- OR1000154282: Waiting on bulk batch BC-26280B\n- PO-346: Supplier ETA Friday"} />,
    );
    const chipBtns = Array.from(container.querySelectorAll<HTMLButtonElement>("button.chip")).map((b) => b.textContent);
    expect(chipBtns).toEqual(["OR1000154282", "BC-26280B", "PO-346"]);
  });

  it("strips parenthetical annotations from Avatar names so Teams labels never yield 'RC'", () => {
    expect(cleanAvatarName("Rishi (Team chat)")).toBe("Rishi");
    expect(cleanAvatarName("Rishi Sharma (Teams)")).toBe("Rishi Sharma");
    expect(cleanAvatarName("Jordan <jordan@example.com>")).toBe("Jordan");
  });
});

describe("Piece inline draft editing, refine-in-place, and dead-end prevention", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("submits inline To, Cc, Subject, and Body edits with decision:'edited' and refines in-place without Ask links", async () => {
    const piece = makePiece();
    const job = makeJob([piece]);
    const updatedJob = makeJob([{ ...piece, decision: "edited" }]);
    mocks.decideAssistPiece.mockResolvedValue(updatedJob);
    mocks.prepareAssistChange.mockResolvedValue({ prepared_id: "pw-1", state: "prepared" });
    mocks.getPrepared.mockResolvedValue({ prepared_id: "pw-1", state: "prepared", live: false, missing: [] });

    const { container } = render(<Piece job={job} piece={piece} onJob={vi.fn()} onStep={vi.fn()} />);

    // Refine chips are in-place buttons, never Ask redirect links
    const refineWrap = screen.getByTestId("piece-refine-chips");
    expect(refineWrap.querySelector('a[href*="/ask"]')).toBeNull();

    fireEvent.change(screen.getByTestId("piece-to-input"), { target: { value: "buyer@supplier.example" } });
    fireEvent.change(screen.getByTestId("piece-subject-input"), { target: { value: "Urgent: PO100109 ETA" } });
    fireEvent.change(screen.getByTestId("piece-body-input"), { target: { value: "Updated body text for PO100109." } });

    expect(screen.getByTestId("piece-edited-badge")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("piece-approve-btn"));

    await waitFor(() => expect(mocks.decideAssistPiece).toHaveBeenCalledTimes(1));
    expect(mocks.decideAssistPiece).toHaveBeenCalledWith("job-1", 1, {
      decision: "edited",
      text: "Updated body text for PO100109.",
      edits: {
        "0": {
          body: "Updated body text for PO100109.",
          subject: "Urgent: PO100109 ETA",
          to: ["buyer@supplier.example"],
        },
      },
    });
    expect(mocks.tell).toHaveBeenCalled();
    expect(container.querySelector('[data-testid="piece-dismiss-btn"]')).toBeInTheDocument();
  });

  it("never traps a prepared piece with missing fields: shows inline missing To input and Cancel/Dismiss button", async () => {
    const piece = makePiece();
    const job = makeJob([piece]);
    mocks.decideAssistPiece.mockResolvedValue(makeJob([{ ...piece, decision: "approved" }]));
    mocks.prepareAssistChange.mockResolvedValue({ prepared_id: "pw-2", state: "prepared" });
    mocks.getPrepared.mockResolvedValue({
      prepared_id: "pw-2",
      state: "prepared",
      live: false,
      missing: ["No recipient email address on record."],
    });
    mocks.preparedStep.mockResolvedValue({ prepared_id: "pw-2", state: "dismissed" });

    render(<Piece job={job} piece={piece} onJob={vi.fn()} onStep={vi.fn()} />);
    fireEvent.click(screen.getByTestId("piece-approve-btn"));

    await screen.findByTestId("piece-missing-fields");
    expect(screen.getByTestId("piece-missing-to-input")).toBeInTheDocument();
    expect(screen.getByTestId("piece-confirm-btn")).toBeDisabled();

    // Cancel / Dismiss MUST remain visible and enabled
    const dismissBtn = screen.getByTestId("piece-dismiss-btn");
    expect(dismissBtn).not.toBeDisabled();
    fireEvent.click(dismissBtn);
    await waitFor(() =>
      expect(mocks.decideAssistPiece).toHaveBeenLastCalledWith("job-1", 1, { decision: "dismissed" }),
    );
  });

  it("renders a clean Summary / Action note card with no empty textarea, Copy text, or Refine chips when body is empty", () => {
    const piece = makePiece({
      title: "Confirmed batch status",
      summary: "Batch BC-26280B is already released; no email needed.",
      reply: "",
      proposals: [],
    });
    const job = makeJob([piece]);

    render(<Piece job={job} piece={piece} onJob={vi.fn()} onStep={vi.fn()} />);

    expect(screen.getByTestId("piece-summary-only")).toBeInTheDocument();
    expect(screen.getByText("Summary / Action note")).toBeInTheDocument();
    expect(screen.queryByTestId("piece-body-input")).toBeNull();
    expect(screen.queryByTestId("piece-copy-btn")).toBeNull();
    expect(screen.queryByTestId("piece-refine-chips")).toBeNull();
  });
});

describe("Piece shows everything the job prepared (walk 12-01 P0-1)", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("renders the model's answer options and puts the chosen one in the draft", async () => {
    const piece = makePiece({
      title: "Answer Ricardo on the BC sync changes",
      summary: "Two ways to answer.",
      reply: "",
      proposals: [],
      ask: {
        question: "How should we answer Ricardo?",
        options: [
          { label: "Answer now", reply: "Answer Ricardo now: 1A and 2A are fine." },
          { label: "Check with Vince first", reply: "Let me check with Vince and come back today." },
        ],
      },
    });
    const job = makeJob([piece]);
    mocks.decideAssistPiece.mockResolvedValue(makeJob([{ ...piece, decision: "edited" }]));
    render(<Piece job={job} piece={piece} onJob={vi.fn()} onStep={vi.fn()} />);

    expect(screen.getByText("How should we answer Ricardo?")).toBeInTheDocument();
    expect(screen.getAllByTestId("piece-ask-option")).toHaveLength(2);
    expect(screen.getByText("Answer Ricardo now: 1A and 2A are fine.")).toBeInTheDocument();

    fireEvent.click(screen.getAllByRole("button", { name: "Use this reply" })[1]);
    const body = screen.getByTestId("piece-body-input") as HTMLTextAreaElement;
    expect(body.value).toBe("Let me check with Vince and come back today.");

    fireEvent.click(screen.getByTestId("piece-approve-btn"));
    await waitFor(() =>
      expect(mocks.decideAssistPiece).toHaveBeenCalledWith("job-1", 1, {
        decision: "edited",
        text: "Let me check with Vince and come back today.",
      }),
    );
  });

  it("renders warning, held-back messages, to-dos and records the plan named but never read", () => {
    const piece = makePiece({
      warning: "The batches may already be released.",
      held_back: [{ to: ["ar@threeships.example"], why: "it names another party's record" }],
      todos: [{ system: "BC", record: "PO100109", what: "Ask whether this PO is test data" }],
      records_unread: ["BC-26323F"],
    });
    render(<Piece job={makeJob([piece])} piece={piece} onJob={vi.fn()} onStep={vi.fn()} />);
    expect(screen.getByTestId("piece-warning")).toHaveTextContent("The batches may already be released.");
    expect(screen.getByTestId("piece-held-back")).toHaveTextContent("ar@threeships.example");
    expect(screen.getByTestId("piece-todos")).toHaveTextContent("Ask whether this PO is test data");
    expect(screen.getByTestId("piece-records-unread")).toHaveTextContent("BC-26323F");
  });

  it("offers no text-rewriting chips that guess at meaning", () => {
    const piece = makePiece();
    render(<Piece job={makeJob([piece])} piece={piece} onJob={vi.fn()} onStep={vi.fn()} />);
    for (const label of ["Shorter", "More direct", "Bullet points"]) {
      expect(screen.queryByRole("button", { name: label })).toBeNull();
    }
  });

  it("asks before an edited draft is left, and lets it go once the person agrees", async () => {
    const { hasUnsavedDraft, leaveDraftOk } = await import("@/lib/unsaved-draft");
    const piece = makePiece();
    render(<Piece job={makeJob([piece])} piece={piece} onJob={vi.fn()} onStep={vi.fn()} />);
    expect(hasUnsavedDraft()).toBe(false);
    expect(leaveDraftOk(() => { throw new Error("must not ask when nothing is edited"); })).toBe(true);

    fireEvent.change(screen.getByTestId("piece-body-input"), { target: { value: "My own words." } });
    expect(hasUnsavedDraft()).toBe(true);
    const ask = vi.fn(() => false);
    expect(leaveDraftOk(ask)).toBe(false);
    expect(ask).toHaveBeenCalledTimes(1);
    expect(hasUnsavedDraft()).toBe(true);
    expect(leaveDraftOk(() => true)).toBe(true);
    expect(hasUnsavedDraft()).toBe(false);
  });
});

describe("Assist lane fields (12-02): outdated pieces, prepared_missing, attribution", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("an outdated piece says what changed, offers Not needed, and cannot be approved", () => {
    const piece = makePiece({
      status: "outdated",
      premise: { status: "changed", changed: [{ record_id: "Batch:x", label: "BC-26323F", fields: [{ name: "Quality status", before: "On hold", after: "Released" }] }] },
    });
    render(<Piece job={makeJob([piece])} piece={piece} onJob={vi.fn()} onStep={vi.fn()} />);
    expect(screen.getByTestId("piece-outdated")).toHaveTextContent("BC-26323F");
    expect(screen.getByTestId("piece-outdated")).toHaveTextContent("Quality status On hold to Released");
    expect(screen.queryByTestId("piece-approve-btn")).toBeNull();
    expect(screen.getByTestId("piece-dismiss-btn")).toBeInTheDocument();
  });

  it("says when the prepared change is no longer on the server", () => {
    const piece = makePiece({ prepared_missing: ["pw_c844"] });
    render(<Piece job={makeJob([piece])} piece={piece} onJob={vi.fn()} onStep={vi.fn()} />);
    expect(screen.getByTestId("piece-prepared-missing")).toBeInTheDocument();
  });

  it("your own quoted words read as yours, a named writer by name", async () => {
    const { messageHeading } = await import("./parts");
    const base = { message: "whats the address of your place?" } as unknown as import("@/lib/api").PreparedItem;
    expect(messageHeading({ ...base, message_mine: true } as never)).toBe("What you wrote");
    expect(messageHeading({ ...base, message_from: "Stephen" } as never)).toBe("What Stephen wrote");
    expect(messageHeading({ ...base, message_from: "alex@company.example", person: "Alex" } as never)).toBe("What Alex wrote");
    expect(messageHeading({ ...base, message_from: "sam.lee@company.example" } as never)).toBe("What Sam Lee wrote");
    expect(messageHeading(base)).toBe("What they wrote");
    expect(messageHeading({ ...base, message: "" } as never)).toBe("What it asks");
  });
});
