import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { AssistJob } from "@/lib/api";
import type { Answer, AskEvent } from "@/lib/types";

beforeAll(() => {
  if (typeof globalThis.ResizeObserver === "undefined") {
    globalThis.ResizeObserver = class ResizeObserver {
      observe() {}
      unobserve() {}
      disconnect() {}
    };
  }
  if (!Element.prototype.scrollIntoView) {
    Element.prototype.scrollIntoView = () => {};
  }
});

const mockRequestAssistJob = vi.fn();
const mockGetAssistJobs = vi.fn();
const mockPrepareEmailDraft = vi.fn();
const mockGetTeam = vi.fn();
const mockGetAutopilotColleagues = vi.fn();
const mockGetCurrencyAudit = vi.fn();
const mockRouterPush = vi.fn();
const mockPathname = vi.hoisted(() => ({ current: "/" }));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: mockRouterPush }),
  usePathname: () => mockPathname.current,
}));

vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  requestAssistJob: (...a: unknown[]) => mockRequestAssistJob(...a),
  getAssistJobs: (...a: unknown[]) => mockGetAssistJobs(...a),
  prepareEmailDraft: (...a: unknown[]) => mockPrepareEmailDraft(...a),
  getTeam: (...a: unknown[]) => mockGetTeam(...a),
  getAutopilotColleagues: (...a: unknown[]) => mockGetAutopilotColleagues(...a),
  getCurrencyAudit: (...a: unknown[]) => mockGetCurrencyAudit(...a),
}));

import { SearchSheet } from "@/app/(w)/shell-sheets";
import {
  appendDecisionTurn,
  buildAssistJobHref,
  buildBriefRelaySeed,
  buildDecidePrompt,
  buildMailtoHref,
  buildOutlookComposeHref,
  buildRelayDraft,
  buildRelayPrompt,
  buildTeamsChatHref,
  buildTeamsRelayCard,
  compressToTwoLines,
  extractStreamingVerdict,
  filterRelayTeammates,
  formatCurrencyAuditRelayLine,
  formatElapsedSeconds,
  isDecideShortcut,
  normalizeAssistJobStage,
  normalizeRelayTeammates,
  parseDecisionBrief,
  pushLiveTraceStep,
  resolveRouteDecisionContext,
  teammateInitials,
  type DecisionTurn,
} from "./decision-bot";
import { DecisionBotPanel, type AskStreamRunner } from "./decision-bot-panel";

// Minimal mock SpeechRecognition for voice-first tests
class FakeSpeechRecognition {
  static latest: FakeSpeechRecognition | null = null;
  continuous = false;
  interimResults = false;
  lang = "en-US";
  onstart: (() => void) | null = null;
  onresult: ((e: unknown) => void) | null = null;
  onerror: ((e: unknown) => void) | null = null;
  onend: (() => void) | null = null;

  constructor() {
    FakeSpeechRecognition.latest = this;
  }
  start() {
    this.onstart?.();
  }
  stop() {
    this.onend?.();
  }
  abort() {
    this.onend?.();
  }
  emitInterim(transcript: string) {
    this.onresult?.({
      resultIndex: 0,
      results: [{ isFinal: false, length: 1, 0: { transcript, confidence: 0.9 } }],
    });
  }
  emitFinal(transcript: string) {
    this.onresult?.({
      resultIndex: 0,
      results: [{ isFinal: true, length: 1, 0: { transcript, confidence: 0.96 } }],
    });
  }
}

const sampleStructuredAnswer = {
  answer_id: "ans-1",
  conversation_id: "conv-1",
  question: "Should we expedite PO-44102?",
  direct_answer: [
    "Verdict: Expedite PO-44102 by air freight today to protect $48,200 USD ($65,550 CAD at 1.36) in booked Q4 shipments.",
    "Option A: Air-freight 400 units now | Why: Protects $48,200 USD Q4 shipment and avoids line stoppage on PO-44102 | Risk: Adds $1,850 USD freight cost.",
    "Option B: Split shipment (150 air, 250 ocean) | Why: Cuts extra freight to $780 USD while covering 6 days of demand | Risk: Leaves a 4-day buffer gap if ocean slips again.",
    "Option C: Request partial release from secondary supplier | Why: Avoids air premium entirely if local stock clears | Risk: Requires new quality check and 48h confirmation.",
    "Option D: Hold on standard ocean ETA (Dec 18) | Why: Zero added freight spend | Risk: Misses customer commit by 9 days per supplier email.",
    "Why I recommend A: BC shows zero safety stock on SKU-901 and the supplier email confirmed ocean delay to Dec 18.",
  ].join("\n"),
  outcome: "answered",
  latency_ms: 640,
  access_label: null,
  freshness: { as_of: "2026-12-01", stale: false, label: "Fresh" },
  hidden: { count: 0, by_owner: [] },
  evidence: [
    {
      handle: "bc://prod/purchaseOrders/PO-44102",
      system: "BC",
      kind: "Purchase order",
      title: "PO-44102",
      open_url: "/records/po/PO-44102",
      external_url: "https://businesscentral.dynamics.com/?doc=PO-44102",
      external_label: "Open in Business Central",
      when: "2026-11-30",
      who: "Alpha Packaging Co.",
      excerpt: "400 units open, promised date slipped 9 days.",
    },
    {
      handle: "mail://inbox/msg-881",
      system: "Email",
      kind: "Email",
      title: "RE: PO-44102 Vessel Delay Notice",
      open_url: "/source?handle=mail%3A%2F%2Finbox%2Fmsg-881",
      external_url: "https://outlook.office.com/mail/id/msg-881",
      external_label: "Open in Outlook",
      when: "2026-12-01",
      who: "Supplier Ops",
      excerpt: "Ocean vessel rescheduled to Dec 18.",
    },
  ],
  cited: [
    {
      about: "Purchase orders",
      as_of: "2026-12-01",
      columns: ["po_number", "amount_usd"],
      rows: [["PO-44102", "18400"]],
      work: { views: ["biz.purchase_orders"] },
    },
  ],
} as unknown as Answer;

function makeMockAsk(answer: Answer): AskStreamRunner {
  return async function* (): AsyncGenerator<AskEvent> {
    yield { event: "status", data: { step: "reading", message: "Checking BC & email..." } } as unknown as AskEvent;
    yield { event: "answer", data: answer } as unknown as AskEvent;
  };
}

beforeEach(() => {
  mockRequestAssistJob.mockReset().mockResolvedValue({
    job_id: "job-771",
    status: "queued",
    progress: "Queued for Assist worker",
    message: "Queued for Assist worker",
    summary: "",
    pieces: [],
  });
  mockGetAssistJobs.mockReset().mockResolvedValue({ jobs: [], status: "ok", reason: "" });
  mockPrepareEmailDraft.mockReset().mockResolvedValue({ id: "draft-1" });
  mockGetTeam.mockReset().mockResolvedValue({ scope: "everyone", state: "ready", people: [] });
  mockGetAutopilotColleagues.mockReset().mockResolvedValue({ people: [] });
  mockGetCurrencyAudit.mockReset().mockResolvedValue({
    year: 2026,
    since: "2026-01-01",
    until: "2026-12-02",
    as_of: "2026-12-02T00:00:00+00:00",
    display_order: ["USD", "CAD", "FUNCTIONAL_CAD"],
    pilot_excluded: true,
    ytd: {
      period: "ytd",
      usd_amount: 180000,
      cad_amount: 270000,
      functional_cad: 495000,
      exchange_rate_applied: 1.25,
      rate_source: "sage_invoice_exchange_rate",
      missing_rate_count: 0,
      missing_rate_usd: 0,
      invoice_count: 43,
      line_count: 162,
      hidden_line_count: 0,
      other_currency_totals: {},
    },
    months: [],
  });
  mockRouterPush.mockReset();
  mockPathname.current = "/";
  FakeSpeechRecognition.latest = null;
  Object.defineProperty(window, "SpeechRecognition", {
    value: FakeSpeechRecognition,
    configurable: true,
    writable: true,
  });
});

afterEach(() => {
  cleanup();
});

describe("Wave 6B Decision Bot pure parsing, Outlook/Teams relay & Assist job helpers", () => {
  it("frames concise A/B/C/D + Other Decide and Relay prompts without forbidden labels", () => {
    const dp = buildDecidePrompt("Should we switch packaging?", "Insights canvas");
    expect(dp).toContain("Option A:");
    expect(dp).toContain("Option B:");
    expect(dp).toContain("Option C:");
    expect(dp).toContain("Option D:");
    expect(dp).toContain("Other / Custom");
    expect(dp).toContain("Why I recommend A:");
    expect(dp).toContain("Active context: Insights canvas");
    expect(dp.toLowerCase()).not.toContain("verified");
    expect(dp.toLowerCase()).not.toContain("trusted");

    const rp = buildRelayPrompt("PO-44102 slipped to Dec 18", "Operations Lead", "teams");
    expect(rp).toContain("2-line Microsoft Teams update");
    expect(rp).toContain("Preview only; do not send");
    expect(rp.toLowerCase()).not.toContain("verified");
  });

  it("parses structured verdict, A/B/C/D with explicit Why & Risk, clickable evidence, and sources checked", () => {
    const brief = parseDecisionBrief(sampleStructuredAnswer, "Should we expedite PO-44102?");
    expect(brief.verdict).toContain("Expedite PO-44102 by air freight today");
    expect(brief.options).toHaveLength(4);
    expect(brief.options.map((o) => o.id)).toEqual(["A", "B", "C", "D"]);
    expect(brief.options[0]).toMatchObject({
      id: "A",
      recommended: true,
    });
    expect(brief.options[0].title).toContain("Air-freight 400 units");
    expect(brief.options[0].why).toContain("Protects $48,200 USD");
    expect(brief.options[0].tradeoff).toContain("$1,850 USD");
    expect(brief.options[0].evidenceIds.length).toBeGreaterThanOrEqual(1);
    expect(brief.options[1].id).toBe("B");
    expect(brief.options[1].why).toContain("$780 USD");
    expect(brief.options[2].id).toBe("C");
    expect(brief.options[3].id).toBe("D");
    expect(brief.options[3].tradeoff).toContain("9 days");
    expect(brief.whyRecommended).toContain("zero safety stock");
    expect(brief.evidence.length).toBeGreaterThanOrEqual(2);
    expect(brief.evidence[0].externalUrl).toContain("businesscentral.dynamics.com");
    expect(brief.evidence[0].openUrl).toBe("/records/po/PO-44102");
    expect(brief.sourcesChecked.join(" ")).toContain("Purchase orders");
  });

  it("builds Outlook Web compose deeplinks, Teams relay cards, and draft-only chat links", () => {
    const lines = compressToTwoLines(
      "Hi team,\nLine 1: PO-44102 ocean ETA moved to Dec 18 (9 days late).\nLine 2: Approve $1,850 USD air freight today to protect shipment.",
    );
    expect(lines[0]).toContain("PO-44102 ocean ETA moved to Dec 18");
    expect(lines[1]).toContain("Approve $1,850 USD air freight");

    const outlookUrl = buildOutlookComposeHref({
      to: "ops@example.com",
      subject: "PO-44102 decision",
      body: "Expedite 400 units today.\nSources:\n- BC · PO-44102: https://businesscentral.dynamics.com/?doc=PO-44102",
    });
    expect(outlookUrl).toMatch(/^https:\/\/outlook\.office\.com\/mail\/deeplink\/compose\?/);
    const parsed = new URL(outlookUrl);
    expect(parsed.searchParams.get("to")).toBe("ops@example.com");
    expect(parsed.searchParams.get("subject")).toBe("PO-44102 decision");
    expect(parsed.searchParams.get("body")).toContain("https://businesscentral.dynamics.com/?doc=PO-44102");

    const teamsCard = buildTeamsRelayCard({
      title: "PO-44102 decision",
      optionLabel: "Option A — Air-freight 400 units now",
      decision: lines[0],
      why: "Protects $48,200 USD Q4 shipment",
      sources: [{ label: "BC · PO-44102", url: "https://businesscentral.dynamics.com/?doc=PO-44102" }],
    });
    expect(teamsCard).toContain("**Decision:**");
    expect(teamsCard).toContain("**Why:** Protects $48,200 USD Q4 shipment");
    expect(teamsCard).toContain("**Sources:**");
    expect(teamsCard).toContain("BC · PO-44102");

    const draft = buildRelayDraft({
      recipient: "Operations Lead",
      recipientEmail: "ops@example.com",
      channel: "outlook",
      subject: "PO-44102 decision",
      rawText: `${lines[0]}\n${lines[1]}`,
      sources: [{ label: "BC · PO-44102", url: "https://businesscentral.dynamics.com/?doc=PO-44102" }],
    });
    expect(draft.outlookHref).toMatch(/^https:\/\/outlook\.office\.com\/mail\/deeplink\/compose\?/);
    expect(draft.mailtoHref).toBe(buildMailtoHref("ops@example.com", "PO-44102 decision", draft.body));
    expect(draft.teamsHref).toContain("https://teams.microsoft.com/l/chat/0/0?");
    expect(draft.teamsHref).toBe(buildTeamsChatHref("ops@example.com", draft.teamsCardMarkdown));

    const brief = parseDecisionBrief(sampleStructuredAnswer, "Should we expedite PO-44102?");
    const seed = buildBriefRelaySeed({
      brief,
      question: "Should we expedite PO-44102?",
      selectedOptionId: "B",
      origin: "https://workbench.local",
    });
    expect(seed.optionLabel).toContain("Option B");
    expect(seed.body).toContain("Split shipment");
    expect(seed.sources[0].url).toBe("https://businesscentral.dynamics.com/?doc=PO-44102");
  });

  it("normalizes Assist job lifecycle stages, Assist links, and elapsed time formatting", () => {
    expect(normalizeAssistJobStage({ status: "queued" })).toBe("queued");
    expect(normalizeAssistJobStage({ status: "running" })).toBe("running");
    expect(
      normalizeAssistJobStage({
        status: "finished",
        pieces: [{ status: "prepared" } as unknown as AssistJob["pieces"][number]],
      }),
    ).toBe("prepared");
    expect(normalizeAssistJobStage({ status: "finished", pieces: [] })).toBe("completed");
    expect(normalizeAssistJobStage({ status: "failed" })).toBe("failed");

    expect(buildAssistJobHref("job-99", "queued")).toBe("/assist?tab=working&job=job-99");
    expect(buildAssistJobHref("job-99", "prepared")).toBe("/assist?tab=ready&job=job-99");
    expect(formatElapsedSeconds(1000, 15000)).toBe("14s");
    expect(formatElapsedSeconds(0, 65000)).toBe("1m 05s");
  });
});

describe("DecisionBotPanel interactive modes (A/B/C/D + Other, Live Job Polling, Voice Alt+V, Outlook/Teams Relay)", () => {
  it("Decide mode renders A/B/C/D cards with Why & Risk, Other custom option, clickable evidence, and inline Outlook/Teams relay", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });

    render(<DecisionBotPanel runAsk={makeMockAsk(sampleStructuredAnswer)} />);

    const input = screen.getByTestId("bot-input");
    fireEvent.change(input, { target: { value: "Should we expedite PO-44102?" } });
    fireEvent.click(screen.getByTestId("bot-submit-btn"));

    expect(await screen.findByTestId("bot-decision-brief")).toBeTruthy();
    expect(screen.getByTestId("bot-verdict")).toHaveTextContent("Expedite PO-44102 by air freight today");

    // A / B / C / D cards with explicit Why & Risk
    expect(screen.getByTestId("bot-option-A")).toHaveAttribute("data-recommended", "true");
    expect(screen.getByTestId("bot-option-why-A")).toHaveTextContent("Protects $48,200 USD");
    expect(screen.getByTestId("bot-option-risk-A")).toHaveTextContent("$1,850 USD");
    expect(screen.getByTestId("bot-option-B")).toHaveTextContent("Split shipment");
    expect(screen.getByTestId("bot-option-C")).toHaveTextContent("secondary supplier");
    expect(screen.getByTestId("bot-option-D")).toHaveTextContent("Hold on standard ocean ETA");
    expect(screen.getByTestId("bot-why-recommended")).toHaveTextContent("Why I recommend A:");

    // Evidence links open original external URL AND Workbench /records/... link
    const links = screen.getAllByTestId("bot-evidence-link");
    expect(links.length).toBeGreaterThanOrEqual(2);
    expect(links[0].getAttribute("href")).toBe("https://businesscentral.dynamics.com/?doc=PO-44102");
    const recordLinks = screen.getAllByTestId("bot-evidence-record-link");
    expect(recordLinks[0].getAttribute("href")).toBe("/records/po/PO-44102");

    // Clicking Draft on Option B opens inline editable composer with Option B prefilled
    fireEvent.click(screen.getByTestId("bot-draft-option-B"));
    const bodyEditor = screen.getByTestId("bot-inline-body") as HTMLTextAreaElement;
    expect(bodyEditor.value).toContain("Split shipment");

    // Editing inline body updates Outlook Web compose deeplink dynamically (never auto-sends)
    fireEvent.change(screen.getByTestId("bot-inline-to"), { target: { value: "ops@example.com" } });
    fireEvent.change(bodyEditor, { target: { value: "Approved Option B split shipment on PO-44102." } });
    const outlookHref = screen.getByTestId("bot-brief-outlook").getAttribute("href") ?? "";
    expect(outlookHref).toMatch(/^https:\/\/outlook\.office\.com\/mail\/deeplink\/compose\?/);
    const parsedOutlook = new URL(outlookHref);
    expect(parsedOutlook.searchParams.get("body")).toContain("Approved Option B split shipment on PO-44102.");
    expect(parsedOutlook.searchParams.get("to")).toBe("ops@example.com");

    // Relay to Teams copies clean card & Teams Chat link is prefilled
    fireEvent.click(screen.getByTestId("bot-brief-teams-copy"));
    await waitFor(() =>
      expect(screen.getByTestId("bot-brief-teams-copy")).toHaveTextContent("Copied for Teams"),
    );
    expect(writeText).toHaveBeenCalledTimes(1);
    expect(writeText.mock.calls[0][0]).toContain("**Decision:**");
    expect(screen.getByTestId("bot-brief-teams-link").getAttribute("href")).toContain(
      "https://teams.microsoft.com/l/chat/0/0?",
    );

    // Other / Custom option lets user enter custom direction and draft it
    fireEvent.click(screen.getByTestId("bot-option-other-toggle"));
    fireEvent.change(screen.getByTestId("bot-custom-option-input"), {
      target: { value: "Ask supplier to air-ship 200 units by Thursday" },
    });
    fireEvent.click(screen.getByTestId("bot-draft-option-other"));
    expect((screen.getByTestId("bot-inline-body") as HTMLTextAreaElement).value).toContain(
      "Ask supplier to air-ship 200 units by Thursday",
    );

    // Collapsible Trace / Sources checked drawer
    expect(screen.queryByTestId("bot-trace-body")).toBeNull();
    fireEvent.click(screen.getByTestId("bot-trace-toggle"));
    expect(screen.getByTestId("bot-trace-body")).toHaveTextContent("Purchase orders (1 row)");
  });

  it("launches a real Assist agent from Option A and polls queued -> running -> prepared inside the chat turn card", async () => {
    mockRequestAssistJob.mockResolvedValueOnce({
      job_id: "job-502",
      status: "queued",
      progress: "Waiting for Assist worker",
      message: "Queued in Assist",
      summary: "",
      pieces: [],
    });

    let pollCount = 0;
    mockGetAssistJobs.mockImplementation(async () => {
      pollCount += 1;
      if (pollCount === 1) {
        return {
          status: "ok",
          reason: "",
          jobs: [
            {
              job_id: "job-502",
              status: "running",
              progress: "Checking BC inventory and drafting supplier expedite email",
              message: "Running",
              summary: "",
              pieces: [],
            },
          ],
        };
      }
      return {
        status: "ok",
        reason: "",
        jobs: [
          {
            job_id: "job-502",
            status: "finished",
            progress: "Draft ready",
            message: "Prepared 1 draft for confirmation",
            summary: "Prepared expedite email draft for PO-44102 (not sent).",
            pieces: [{ n: 1, status: "prepared" }],
          },
        ],
      };
    });

    render(
      <DecisionBotPanel
        runAsk={makeMockAsk(sampleStructuredAnswer)}
        jobPollIntervalMs={50}
      />,
    );

    fireEvent.change(screen.getByTestId("bot-input"), { target: { value: "Should we expedite PO-44102?" } });
    fireEvent.click(screen.getByTestId("bot-submit-btn"));
    expect(await screen.findByTestId("bot-decision-brief")).toBeTruthy();

    // Launch Option A directly from the choice card
    fireEvent.click(screen.getByTestId("bot-launch-option-A"));

    await waitFor(() => expect(mockRequestAssistJob).toHaveBeenCalledTimes(1));
    expect(mockRequestAssistJob.mock.calls[0][0]).toContain("Option A:");

    // Initial queued state renders inside the chat turn card
    const jobCard = await screen.findByTestId("bot-turn-job");
    expect(jobCard).toHaveAttribute("data-job-id", "job-502");
    expect(screen.getByTestId("bot-job-stage-job-502")).toHaveTextContent("Queued");
    expect(screen.getByTestId("bot-job-elapsed-job-502")).toHaveTextContent(/\d+s/);

    // Polls into prepared state with direct Open Prepared Draft in Assist link
    await waitFor(
      () => {
        expect(screen.getByTestId("bot-job-stage-job-502")).toHaveTextContent("Prepared");
      },
      { timeout: 2500 },
    );
    expect(jobCard).toHaveAttribute("data-job-stage", "prepared");
    expect(jobCard).toHaveTextContent("Prepared expedite email draft for PO-44102");
    const assistLink = screen.getByTestId("bot-job-assist-link-job-502");
    expect(assistLink).toHaveTextContent("Open Prepared Draft in Assist");
    expect(assistLink.getAttribute("href")).toBe("/assist?tab=ready&job=job-502");
  });

  it("Launch Agent mode delegates tasks into Assist with live status and /assist link", async () => {
    const onLeaseJob = vi.fn().mockResolvedValue({
      ok: true,
      message: "Assist agent launched and running.",
      jobId: "job-909",
      status: "running",
    });

    render(
      <DecisionBotPanel
        initialMode="lease"
        onLeaseJob={onLeaseJob}
        pollAssistJob={vi.fn().mockResolvedValue(null)}
        jobPollIntervalMs={5000}
      />,
    );

    fireEvent.click(screen.getByTestId("bot-lease-preset-chase-po-eta"));
    await waitFor(() => expect(onLeaseJob).toHaveBeenCalledTimes(1));

    const result = await screen.findByTestId("bot-lease-result");
    expect(result).toHaveTextContent("Running");
    expect(result).toHaveTextContent("job-909");
    expect(screen.getByTestId("bot-lease-assist-link").getAttribute("href")).toBe(
      "/assist?tab=working&job=job-909",
    );
  });

  it("Relay mode drafts, copies Brief/Teams cards, and builds Outlook Web compose URLs without auto-sending", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    const onSaveAssistDraft = vi.fn().mockResolvedValue({
      ok: true,
      message: "Saved to Assist drafts for your confirmation (not sent).",
    });

    const relayAnswer = {
      ...sampleStructuredAnswer,
      direct_answer:
        "PO-44102 vessel ETA slipped to Dec 18 (9 days late).\nPlease confirm $1,850 USD air-freight approval today.",
    } as unknown as Answer;

    render(
      <DecisionBotPanel
        initialMode="relay"
        runAsk={makeMockAsk(relayAnswer)}
        onSaveAssistDraft={onSaveAssistDraft}
      />,
    );

    fireEvent.change(screen.getByTestId("bot-input"), { target: { value: "PO-44102 delay update" } });
    fireEvent.click(screen.getByTestId("bot-submit-btn"));

    await waitFor(() =>
      expect((screen.getByTestId("bot-relay-line-1") as HTMLInputElement).value).toContain("PO-44102 vessel ETA slipped"),
    );
    expect((screen.getByTestId("bot-relay-line-2") as HTMLInputElement).value).toContain("$1,850 USD air-freight");
    expect(screen.getByTestId("bot-relay-preview")).toHaveTextContent("Draft preview only; never auto-sent");

    // Copy Brief
    fireEvent.click(screen.getByTestId("bot-relay-copy"));
    await waitFor(() => expect(screen.getByTestId("bot-relay-copy")).toHaveTextContent("Copied"));
    expect(writeText).toHaveBeenCalledTimes(1);

    // Copy Teams card
    fireEvent.click(screen.getByTestId("bot-relay-teams-copy"));
    await waitFor(() =>
      expect(screen.getByTestId("bot-relay-teams-copy")).toHaveTextContent("Copied for Teams"),
    );
    expect(writeText).toHaveBeenCalledTimes(2);
    expect(writeText.mock.calls[1][0]).toContain("**Decision:**");

    // Outlook Web compose deeplink & Teams chat link exist without sending
    expect(screen.getByTestId("bot-relay-outlook").getAttribute("href")).toMatch(
      /^https:\/\/outlook\.office\.com\/mail\/deeplink\/compose\?/,
    );
    expect(screen.getByTestId("bot-relay-teams").getAttribute("href")).toContain(
      "https://teams.microsoft.com/l/chat/0/0?",
    );

    // Save to Assist drafts (confirmation-gated)
    fireEvent.click(screen.getByTestId("bot-relay-assist"));
    await waitFor(() => expect(onSaveAssistDraft).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId("bot-relay-saved")).toHaveTextContent("not sent");
  });

  it("supports Alt+V voice dictation, live interim preview, and optional auto-submit", async () => {
    const runAsk = vi.fn(makeMockAsk(sampleStructuredAnswer));
    render(<DecisionBotPanel runAsk={runAsk} />);

    // Enable hands-free auto-send voice
    fireEvent.click(screen.getByTestId("bot-voice-autosend"));
    expect(screen.getByTestId("bot-voice-autosend")).toHaveAttribute("aria-pressed", "true");

    // Press Alt+V to start mic dictation
    fireEvent.keyDown(window, { key: "v", code: "KeyV", altKey: true });
    expect(FakeSpeechRecognition.latest).not.toBeNull();
    expect(screen.getByTestId("bot-voice-mic")).toHaveAttribute("data-listening", "true");

    act(() => {
      FakeSpeechRecognition.latest!.emitInterim("should we expedite");
    });
    expect(screen.getByTestId("bot-voice-interim")).toHaveTextContent("should we expedite");

    act(() => {
      FakeSpeechRecognition.latest!.emitFinal("Should we expedite PO-44102?");
    });

    await waitFor(() => expect(runAsk).toHaveBeenCalledTimes(1));
    expect(await screen.findByTestId("bot-decision-brief")).toBeTruthy();
  });
});

describe("Wave 4D Grok-Style live trace, route chips, multi-turn follow-up & Cmd+Shift+D", () => {
  it("resolves route-aware chips for /po, /projects, /insights, /assist, and /", () => {
    const po = resolveRouteDecisionContext("/po");
    expect(po.area).toBe("purchasing");
    expect(po.chips).toContain("Which overdue POs risk stopping production?");
    expect(po.chips).toContain("Draft supplier escalation for top late PO");

    const proj = resolveRouteDecisionContext("/projects/q4-rollout");
    expect(proj.area).toBe("projects");
    expect(proj.chips.join(" ")).toMatch(/handoff/i);

    const ins = resolveRouteDecisionContext("/insights");
    expect(ins.area).toBe("insights");
    expect(ins.chips.join(" ")).toMatch(/variance|margin/i);

    const assist = resolveRouteDecisionContext("/assist");
    expect(assist.area).toBe("triage");
    expect(resolveRouteDecisionContext("/").area).toBe("triage");
  });

  it("extracts streaming first-line verdict, accumulates live trace steps, and rolls history up to 3 turns", () => {
    const s1 = pushLiveTraceStep([], { label: "Checking Business Central...", kind: "status" });
    const s2 = pushLiveTraceStep(s1, { label: "Reading Outlook thread...", kind: "tool" });
    const s3 = pushLiveTraceStep(s2, { label: "Checked 4 sources", kind: "sources" });
    expect(s3).toHaveLength(3);
    expect(s3[0].status).toBe("done");
    expect(s3[1].status).toBe("done");
    expect(s3[2]).toMatchObject({ label: "Checked 4 sources", status: "done" });

    const ex = extractStreamingVerdict(
      "Verdict: Air-freight 400 units today ($1,850 USD).\nOption A: Ship air now | Risk: +$1,850 USD",
    );
    expect(ex.verdict).toBe("Air-freight 400 units today ($1,850 USD).");
    expect(ex.rest).toContain("Option A:");

    let history: DecisionTurn[] = [];
    for (let i = 1; i <= 4; i++) {
      history = appendDecisionTurn(history, {
        id: `t-${i}`,
        question: `Question ${i}`,
        verdict: `Verdict ${i}`,
        recommendedId: "A",
        recommendedTitle: `Action ${i}`,
        conversationId: `conv-${i}`,
        at: "10:00",
      });
    }
    expect(history).toHaveLength(3);
    expect(history.map((t) => t.id)).toEqual(["t-2", "t-3", "t-4"]);

    const followUpPrompt = buildDecidePrompt("What if we split the shipment?", "Purchasing (/po)", history);
    expect(followUpPrompt).toContain("Prior decision context");
    expect(followUpPrompt).toContain("Verdict 4");
    expect(followUpPrompt).toContain("Follow-up question: What if we split the shipment?");
  });

  it("renders live tool-activity step chips and instant first-line verdict while streaming", async () => {
    let releaseFinish!: () => void;
    const gate = new Promise<void>((resolve) => {
      releaseFinish = resolve;
    });

    const streamingAsk: AskStreamRunner = async function* () {
      yield { event: "status", data: { step: "reading", message: "Checking Business Central..." } } as unknown as AskEvent;
      yield { event: "tool_call", data: { message: "Reading Outlook thread..." } } as unknown as AskEvent;
      yield {
        event: "sources",
        data: { sources: [{ id: "1" }, { id: "2" }, { id: "3" }, { id: "4" }] },
      } as unknown as AskEvent;
      yield {
        event: "token",
        data: { text: "Verdict: Expedite PO-44102 today to protect $48,200 USD.", whole: false },
      } as unknown as AskEvent;
      await gate;
      yield { event: "answer", data: sampleStructuredAnswer } as unknown as AskEvent;
    };

    render(<DecisionBotPanel runAsk={streamingAsk} />);
    fireEvent.change(screen.getByTestId("bot-input"), { target: { value: "Should we expedite PO-44102?" } });
    fireEvent.click(screen.getByTestId("bot-submit-btn"));

    // Live activity chips AND instant 1-line verdict appear BEFORE the stream finishes
    expect(await screen.findByTestId("bot-live-verdict")).toHaveTextContent(
      "Expedite PO-44102 today to protect $48,200 USD.",
    );
    const stepsEl = screen.getByTestId("bot-live-steps");
    expect(stepsEl).toHaveTextContent("Checking Business Central...");
    expect(stepsEl).toHaveTextContent("Reading Outlook thread...");
    expect(stepsEl).toHaveTextContent("Checked 4 sources");

    await act(async () => {
      releaseFinish();
    });

    expect(await screen.findByTestId("bot-decision-brief")).toBeTruthy();
    expect(screen.queryByTestId("bot-live-verdict")).toBeNull();
  });

  it("auto-detects route-aware quick chips from usePathname across /po, /projects, and /insights", () => {
    mockPathname.current = "/po";
    const { unmount } = render(<DecisionBotPanel runAsk={makeMockAsk(sampleStructuredAnswer)} />);
    expect(screen.getByTestId("bot-route-context")).toHaveAttribute("data-route-area", "purchasing");
    expect(screen.getByTestId("bot-quick-chip-0")).toHaveTextContent("Which overdue POs risk stopping production?");
    expect(screen.getByTestId("bot-quick-chip-1")).toHaveTextContent("Draft supplier escalation for top late PO");
    unmount();

    mockPathname.current = "/projects";
    const r2 = render(<DecisionBotPanel runAsk={makeMockAsk(sampleStructuredAnswer)} />);
    expect(screen.getByTestId("bot-route-context")).toHaveAttribute("data-route-area", "projects");
    expect(screen.getByTestId("bot-quick-chip-0").textContent).toMatch(/handoff/i);
    r2.unmount();

    mockPathname.current = "/insights";
    render(<DecisionBotPanel runAsk={makeMockAsk(sampleStructuredAnswer)} />);
    expect(screen.getByTestId("bot-route-context")).toHaveAttribute("data-route-area", "insights");
    expect(screen.getByTestId("bot-quick-chip-0").textContent).toMatch(/variance|margin/i);
  });

  it("supports multi-turn follow-ups with collapsible prior-turn breadcrumb and carries prior verdict context", async () => {
    const secondAnswer = {
      ...sampleStructuredAnswer,
      answer_id: "ans-2",
      conversation_id: "conv-1",
      direct_answer: [
        "Verdict: Splitting 150 air / 250 ocean cuts freight to $780 USD while covering 6 days of production.",
        "Option A: Approve 150/250 split today | Why: Saves $1,070 USD vs full air | Risk: Requires carrier split coordination.",
        "Option B: Keep full 400-unit air freight | Why: Zero buffer gap | Risk: Higher freight spend.",
        "Option C: Request local secondary stock | Why: Avoids air spend | Risk: 48h QA lead time.",
        "Option D: Wait for Dec 18 ocean vessel | Why: Zero added freight | Risk: Line stoppage risk.",
        "Why I recommend A: Balances immediate line coverage with $1,070 USD freight savings.",
      ].join("\n"),
    } as unknown as Answer;

    const capturedReqs: { question: string; conversation_id?: string | null }[] = [];
    const multiAsk: AskStreamRunner = async function* (req) {
      capturedReqs.push({ question: req.question, conversation_id: req.conversation_id });
      const ans = capturedReqs.length === 1 ? sampleStructuredAnswer : secondAnswer;
      yield { event: "answer", data: ans } as unknown as AskEvent;
    };

    mockPathname.current = "/po";
    render(<DecisionBotPanel runAsk={multiAsk} />);

    // Turn 1
    fireEvent.change(screen.getByTestId("bot-input"), { target: { value: "Should we expedite PO-44102?" } });
    fireEvent.click(screen.getByTestId("bot-submit-btn"));
    expect(await screen.findByTestId("bot-verdict")).toHaveTextContent("Expedite PO-44102 by air freight today");
    expect(screen.queryByTestId("bot-turn-history")).toBeNull();

    // Turn 2 via 1-click follow-up chip
    fireEvent.click(screen.getByTestId("bot-followup-chip-0"));
    await waitFor(() =>
      expect(screen.getByTestId("bot-verdict")).toHaveTextContent("Splitting 150 air / 250 ocean"),
    );

    // Prior-turn breadcrumb appears collapsed, expands on click
    expect(screen.getByTestId("bot-turn-history")).toHaveTextContent("Prior turn (1)");
    expect(screen.queryByTestId("bot-history-list")).toBeNull();
    fireEvent.click(screen.getByTestId("bot-history-toggle"));
    expect(screen.getByTestId("bot-history-list")).toHaveTextContent("Should we expedite PO-44102?");
    expect(screen.getByTestId("bot-history-list")).toHaveTextContent("Expedite PO-44102 by air freight today");

    // Second request carried Turn 1 verdict context and conversation_id
    expect(capturedReqs).toHaveLength(2);
    expect(capturedReqs[1].conversation_id).toBe("conv-1");
    expect(capturedReqs[1].question).toContain("Prior decision context");
    expect(capturedReqs[1].question).toContain("Expedite PO-44102 by air freight today");
    expect(capturedReqs[1].question).toContain("What if we split the shipment?");

    // Reset clears history cleanly
    fireEvent.click(screen.getByTestId("bot-clear-history"));
    expect(screen.queryByTestId("bot-turn-history")).toBeNull();
    expect(screen.queryByTestId("bot-decision-brief")).toBeNull();
  });

  it("detects Cmd+Shift+D / Ctrl+Shift+D and pops SearchSheet directly into Decide mode", () => {
    expect(isDecideShortcut({ metaKey: true, shiftKey: true, key: "D" })).toBe(true);
    expect(isDecideShortcut({ ctrlKey: true, shiftKey: true, key: "d" })).toBe(true);
    expect(isDecideShortcut({ metaKey: true, shiftKey: false, key: "d" })).toBe(false);
    expect(isDecideShortcut({ metaKey: true, shiftKey: true, altKey: true, key: "d" })).toBe(false);

    mockPathname.current = "/po";
    const onOpen = vi.fn();
    const DummyIcon = () => <span aria-hidden />;
    render(
      <SearchSheet
        open
        onOpen={onOpen}
        onRecord={vi.fn()}
        tell={vi.fn()}
        nav={[{ href: "/", label: "Home", icon: DummyIcon }]}
      />,
    );

    // Starts in Find mode
    expect(screen.getByTestId("cmdk-mode-find")).toHaveAttribute("aria-selected", "true");

    // Cmd+Shift+D jumps directly into Decide mode with /po Purchasing chips
    fireEvent.keyDown(window, { key: "D", metaKey: true, shiftKey: true });
    expect(onOpen).toHaveBeenCalledWith(true);
    expect(screen.getByTestId("cmdk-mode-decide")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("decision-bot-panel")).toHaveAttribute("data-mode", "decide");
    expect(screen.getByTestId("bot-route-context")).toHaveAttribute("data-route-area", "purchasing");
  });
});

describe("Wave 7A Real Teammate Email Picker & Currency Audit Relay", () => {
  it("normalizes, deduplicates, and filters colleagues + team directory entries with real emails", () => {
    expect(teammateInitials("Maya Patel")).toBe("MP");
    expect(teammateInitials("ops.lead@example.com")).toBe("OL");

    const merged = normalizeRelayTeammates(
      [
        {
          key: "c1",
          name: "Maya Patel",
          email: "maya.patel@example.com",
          role: "purchasing_lead",
          department: "Purchasing",
        },
        {
          key: "c2",
          name: "Jordan Lee",
          email: "jordan.lee@example.com",
          role: "finance_controller",
          department: "Finance",
        },
      ],
      [
        {
          key: "t1",
          name: "Maya Patel",
          team: "PUR",
          roles: ["purchasing"],
          shared: false,
        },
        {
          key: "t2",
          name: "Shared Orders Inbox",
          team: "CS",
          roles: ["customer_service"],
          shared: true,
        },
      ],
    );

    expect(merged).toHaveLength(2);
    expect(merged.map((m) => m.email)).toEqual(["jordan.lee@example.com", "maya.patel@example.com"]);
    expect(filterRelayTeammates(merged, "purchasing")).toHaveLength(1);
    expect(filterRelayTeammates(merged, "jordan.lee@")).toHaveLength(1);

    const line = formatCurrencyAuditRelayLine({
      year: 2026,
      ytd: {
        usd_amount: 180000,
        cad_amount: 270000,
        functional_cad: 495000,
        exchange_rate_applied: 1.25,
      },
    });
    expect(line).toContain("USD $180,000.00 | CAD $270,000.00 | Functional CAD $495,000.00 (FX 1.2500)");
  });

  it("lazily fetches real teammates on Relay open, populates real email pill & Outlook compose to=<email>", async () => {
    mockGetAutopilotColleagues.mockResolvedValueOnce({
      people: [
        {
          key: "col-1",
          name: "Maya Patel",
          email: "maya.patel@example.com",
          role: "Purchasing Lead",
          department: "Purchasing",
        },
        {
          key: "col-2",
          name: "Jordan Lee",
          email: "jordan.lee@example.com",
          role: "Finance Controller",
          department: "Finance",
        },
      ],
    });
    mockGetTeam.mockResolvedValueOnce({
      scope: "everyone",
      state: "ready",
      people: [
        { key: "tm-1", name: "Maya Patel", team: "Purchasing", roles: ["purchasing"], shared: false },
      ],
    });

    render(<DecisionBotPanel initialMode="decide" runAsk={makeMockAsk(sampleStructuredAnswer)} />);

    // Lazy: does NOT fetch team/colleagues while on Decide tab
    expect(mockGetTeam).not.toHaveBeenCalled();
    expect(mockGetAutopilotColleagues).not.toHaveBeenCalled();

    // Switch to Relay tab -> lazily fetches colleagues & team
    fireEvent.click(screen.getByTestId("bot-mode-relay"));
    await waitFor(() => expect(mockGetTeam).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(mockGetAutopilotColleagues).toHaveBeenCalledTimes(1));

    // Focus To input and search by department/name
    const recipientInput = screen.getByTestId("bot-relay-recipient");
    fireEvent.focus(recipientInput);
    const menu = await screen.findByTestId("bot-relay-teammate-menu");
    expect(menu.className).toContain("bg-surface");
    expect(menu).toHaveTextContent("Maya Patel");
    expect(menu).toHaveTextContent("maya.patel@example.com");

    fireEvent.change(recipientInput, { target: { value: "maya" } });
    fireEvent.keyDown(recipientInput, { key: "Enter" });

    // Clean recipient pill renders with initials + name + real email
    const pill = await screen.findByTestId("bot-relay-recipient-pill");
    expect(pill).toHaveTextContent("Maya Patel");
    expect(pill).toHaveTextContent("maya.patel@example.com");

    // Outlook Web compose deeplink carries the real teammate email in ?to=
    fireEvent.change(screen.getByTestId("bot-relay-subject"), { target: { value: "PO-44102 ETA check" } });
    fireEvent.change(screen.getByTestId("bot-relay-line-1"), { target: { value: "PO-44102 slipped 9 days." } });
    const outlookHref = screen.getByTestId("bot-relay-outlook").getAttribute("href") ?? "";
    const parsedOutlook = new URL(outlookHref);
    expect(parsedOutlook.origin + parsedOutlook.pathname).toBe(
      "https://outlook.office.com/mail/deeplink/compose",
    );
    expect(parsedOutlook.searchParams.get("to")).toBe("maya.patel@example.com");
    expect(parsedOutlook.searchParams.get("subject")).toBe("PO-44102 ETA check");

    const teamsHref = screen.getByTestId("bot-relay-teams").getAttribute("href") ?? "";
    expect(new URL(teamsHref).searchParams.get("users")).toBe("maya.patel@example.com");

    // Include Currency Audit button pulls YTD USD | CAD | Functional CAD into the draft
    fireEvent.click(screen.getByTestId("bot-relay-currency-audit"));
    await waitFor(() => expect(mockGetCurrencyAudit).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect((screen.getByTestId("bot-relay-line-2") as HTMLInputElement).value).toContain(
        "Functional CAD $495,000.00",
      ),
    );

    // Clearing the recipient pill resets To cleanly
    fireEvent.click(screen.getByTestId("bot-relay-recipient-clear"));
    expect(screen.queryByTestId("bot-relay-recipient-pill")).toBeNull();
  });

  it("fails soft to manual external email entry when /api/team and colleagues are restricted (403)", async () => {
    mockGetTeam.mockRejectedValueOnce(new Error("403 forbidden"));
    mockGetAutopilotColleagues.mockRejectedValueOnce(new Error("403 forbidden"));

    render(<DecisionBotPanel initialMode="relay" runAsk={makeMockAsk(sampleStructuredAnswer)} />);

    await waitFor(() => expect(mockGetTeam).toHaveBeenCalledTimes(1));
    // No error banner shown on fail-soft
    expect(screen.queryByTestId("bot-error")).toBeNull();

    // User types external supplier email manually -> Outlook deeplink uses it seamlessly
    fireEvent.change(screen.getByTestId("bot-relay-recipient"), {
      target: { value: "orders@supplier-partner.example" },
    });
    const outlookHref = screen.getByTestId("bot-relay-outlook").getAttribute("href") ?? "";
    expect(new URL(outlookHref).searchParams.get("to")).toBe("orders@supplier-partner.example");
  });

  it("guards external evidence links with safeHref so javascript: URLs never render as anchors", async () => {
    const hostileAnswer = {
      ...sampleStructuredAnswer,
      evidence: [
        {
          handle: "portal://order/PO-44102",
          system: "Portal",
          kind: "Purchase order",
          title: "PO 44102 hostile link",
          excerpt: "External ERP link",
          external_url: "javascript:alert(1)",
        },
        {
          handle: "",
          system: "Portal",
          kind: "Purchase order",
          title: "PO 44103 safe link",
          excerpt: "Safe HTTPS link with hostile open_url",
          external_url: "https://portal.example.com/po/44103",
          open_url: "javascript:alert(2)",
        },
        {
          handle: "portal://order/PO-44104",
          system: "Portal",
          kind: "Purchase order",
          title: "PO 44104 both safe",
          excerpt: "Safe HTTPS link with safe open_url",
          external_url: "https://portal.example.com/po/44104",
          open_url: "/records/po/44104",
        },
      ],
    } as unknown as Answer;
    const { container } = render(
      <DecisionBotPanel runAsk={makeMockAsk(hostileAnswer)} />,
    );

    fireEvent.change(screen.getByTestId("bot-input"), { target: { value: "Decide PO 44102" } });
    fireEvent.click(screen.getByTestId("bot-submit-btn"));

    await screen.findByTestId("bot-decision-brief");
    const anchors = Array.from(container.querySelectorAll("a"));
    for (const a of anchors) {
      expect(a.getAttribute("href") ?? "").not.toMatch(/^\s*javascript:/i);
    }
    expect(anchors.some((a) => a.getAttribute("href") === "https://portal.example.com/po/44103")).toBe(true);
    const recordLinks = screen.getAllByTestId("bot-evidence-record-link");
    expect(recordLinks).toHaveLength(1);
    expect(recordLinks[0].getAttribute("href")).toBe("/records/po/44104");
    expect(container.textContent).toContain("PO 44102 hostile link");
  });
});
