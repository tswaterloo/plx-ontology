import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { SafeBoundary } from "./safe-boundary";
import { ago, at, clock, money } from "@/app/(main)/live";
import { foldMeetings } from "@/app/_core/data";
import { readableFields } from "@/app/_core/records";
import type { SourceView } from "@/lib/types";

function Boom({ fail }: { fail: boolean }) {
  if (fail) throw new Error("kaboom");
  return <div>Healthy child</div>;
}

describe("SafeBoundary & formatter crash-proofing", () => {
  it("catches render crashes, shows retry fallback, and recovers on retry", () => {
    const errSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    let shouldFail = true;
    function ToggleBoom() {
      return <Boom fail={shouldFail} />;
    }
    render(
      <SafeBoundary label="Metric tile">
        <ToggleBoom />
      </SafeBoundary>,
    );
    expect(screen.getByTestId("safe-boundary-fallback")).toHaveTextContent("Metric tile couldn't be displayed right now.");
    shouldFail = false;
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(screen.getByText("Healthy child")).toBeInTheDocument();
    errSpy.mockRestore();
  });

  it("guards date and currency formatters against RangeError and NaN", () => {
    expect(at("not-a-date")).toBe("");
    expect(clock("invalid")).toBe("");
    expect(ago("invalid")).toBe("");
    expect(ago("invalid")).not.toContain("NaN");
    expect(money("not-a-number")).toBe("not-a-number");
    expect(() => money(1234, "INVALID_CUR")).not.toThrow();
    expect(() => foldMeetings([{ start: "bad-date", end: "bad-date", object: { label: "Standup" } }])).not.toThrow();
    const view = { system: "BC", fields: { createdAt: "2026-99-99T99:99:99Z", dayOnly: "2026-99-99T00:00:00Z" } } as unknown as SourceView;
    expect(() => readableFields(view)).not.toThrow();
  });
});
