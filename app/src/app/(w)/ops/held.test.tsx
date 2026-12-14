import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { QualitySection, WaitingSection } from "./held";

afterEach(cleanup);

describe("ops waiting and quality sections", () => {
  it("names the person and the exact ask with the dates", () => {
    render(
      <WaitingSection
        items={[{
          key: "unit_failed:sb4ec:system:uat-ops-digest-page.service",
          line: "Failed unit: on sb4ec: uat-ops-digest-page.service (exit-code)",
          opened_at: "2026-12-12T00:51:01Z",
          known: { owner: "Vince", why: "his pager", until: "2026-12-20T05:00:00Z", waiting_on: "Vince", ask: "Check the staging pager." },
        }]}
      />,
    );
    expect(screen.getByText("Waiting on someone (1)")).toBeTruthy();
    expect(screen.getByText("Waiting on Vince: Check the staging pager.")).toBeTruthy();
    expect(screen.getByText(/^Since .* Back with the open issues after /)).toBeTruthy();
  });

  it("shows quality scores with what they measure, and nothing when there are none", () => {
    const { container } = render(<><WaitingSection items={[]} /><QualitySection items={undefined} /></>);
    expect(container.textContent).toBe("");
    render(
      <QualitySection
        items={[{ key: "numbers_check", line: "49 of 64 numbers match the database", opened_at: "2026-12-12T00:51:01Z", measures: "numbers on screen that match the database" }]}
      />,
    );
    expect(screen.getByText("Quality below target (1)")).toBeTruthy();
    expect(screen.getByText("Numbers on screen that match the database")).toBeTruthy();
    expect(screen.getByText(/49 of 64/)).toBeTruthy();
  });
});
