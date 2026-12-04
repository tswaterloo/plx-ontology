import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { LearningHealthCard, type LearningHealthData } from "./learning-health-card";

afterEach(() => {
  cleanup();
});

describe("LearningHealthCard", () => {
  it("renders anticipation rate, action & recipient match, shadow-mode promotion gate, and mined routines honestly", () => {
    const sample: LearningHealthData = {
      status: "ok",
      scope: "company",
      can_view_company: true,
      schema_version: "assist.nightly_score.v1",
      as_of: "2026-12-02T05:00:00+00:00",
      window_days: 7,
      metrics: {
        kind_matched: 117,
        kind_total: 212,
        kind_score: "117 of 212",
        recipient_matched: 12,
        recipient_total: 25,
        recipient_score: "12 of 25",
        real_acts: 2664,
        anticipated_acts: 198,
        anticipation_score: "198 of 2664",
        anticipation_rate: 0.0743,
        accepted_unchanged: 0,
        edited: 0,
        rejected: 0,
        judged_total: 0,
        accept_unchanged_rate: null,
        promotion_eligible: false,
      },
      promotion_gate: {
        min_judged: 15,
        min_accept_rate: 0.9,
        judged_total: 0,
        accept_unchanged_rate: null,
        eligible: false,
        mode: "shadow",
      },
      routines: {
        available: true,
        total_candidates: 42,
        promoted_count: 3,
        chain_count: 28,
        clock_count: 14,
      },
      not_measured_reasons: [],
    };

    const onScopeChange = vi.fn();
    render(<LearningHealthCard data={sample} onScopeChange={onScopeChange} />);

    const card = screen.getByTestId("learning-health-card");
    expect(card).toHaveAttribute("data-status", "ok");
    expect(card.className).toContain("bg-surface");
    expect(card.className).not.toContain("bg-gradient");

    // Exact honest metrics
    expect(screen.getByTestId("learning-health-anticipation")).toHaveTextContent("198 of 2,664 — 7.4%");
    expect(screen.getByTestId("learning-health-action-match")).toHaveTextContent("117 of 212");
    expect(screen.getByTestId("learning-health-recipient-match")).toHaveTextContent("12 of 25");
    expect(screen.getByTestId("learning-health-promotion")).toHaveTextContent("0 judged — shadow mode");
    expect(screen.getByTestId("learning-health-promotion")).toHaveTextContent(">= 15 judged & >= 90% accept-unchanged");
    expect(screen.getByTestId("learning-health-routines")).toHaveTextContent("42 candidates · 3 promoted");
    expect(screen.getByTestId("learning-health-routines")).toHaveTextContent("28 chain · 14 clock");

    // Formatted as-of date (no raw YYYY-MM-DD ISO date leak)
    expect(card.textContent).not.toContain("2026-12-02");
    expect(card.textContent).toContain("Dec 2026");

    // Zero forbidden labels
    const text = card.textContent?.toLowerCase() ?? "";
    expect(text).not.toContain("verified");
    expect(text).not.toContain("trusted");

    // Scope switcher works for full-access readers
    fireEvent.click(screen.getByTestId("learning-health-scope-me"));
    expect(onScopeChange).toHaveBeenCalledWith("me");
  });

  it("shows honest eligible promotion gate state when >= 15 judged and >= 90% unchanged", () => {
    const eligibleSample: LearningHealthData = {
      status: "ok",
      scope: "me",
      can_view_company: false,
      window_days: 7,
      metrics: {
        kind_matched: 18,
        kind_total: 20,
        recipient_matched: 11,
        recipient_total: 12,
        real_acts: 80,
        anticipated_acts: 24,
        anticipation_rate: 0.3,
        accepted_unchanged: 17,
        edited: 1,
        rejected: 0,
        judged_total: 18,
        accept_unchanged_rate: 0.9444,
        promotion_eligible: true,
      },
      promotion_gate: {
        min_judged: 15,
        min_accept_rate: 0.9,
        judged_total: 18,
        accept_unchanged_rate: 0.9444,
        eligible: true,
        mode: "eligible",
      },
      routines: {
        available: true,
        total_candidates: 6,
        promoted_count: 2,
        chain_count: 4,
        clock_count: 2,
      },
    };

    render(<LearningHealthCard data={eligibleSample} />);
    expect(screen.getByTestId("learning-health-promotion")).toHaveTextContent("18 judged · 94.4% unchanged — eligible");
    expect(screen.queryByTestId("learning-health-scope-company")).toBeNull();
  });

  it("renders honest 'Not measured yet' state when snapshot is missing or status is not_measured", () => {
    render(
      <LearningHealthCard
        data={{
          status: "not_measured",
          scope: "me",
          can_view_company: false,
          not_measured_reasons: ["nightly_score_missing"],
          routines: { available: false, total_candidates: 0, promoted_count: 0, chain_count: 0, clock_count: 0 },
        }}
      />,
    );

    const card = screen.getByTestId("learning-health-card");
    expect(card).toHaveAttribute("data-status", "not_measured");
    expect(screen.getByTestId("learning-health-not-measured")).toHaveTextContent("Not measured yet");
    expect(card).toHaveTextContent("Nightly score snapshot has not run yet.");
  });
});
