// The stale-source line's grammar: a system's name is singular ("Portal is 5 hours behind",
// owner 12-11: it read "Portal are"), the plural nouns keep "are".
import { describe, expect, it } from "vitest";
import { buildFreshnessNotice } from "./shell";

const alarms = (open: { key: string }[], checks: { name: string; value: number; unit: string }[]) =>
  ({ configured: true, running: true, open, checks }) as unknown as Parameters<typeof buildFreshnessNotice>[0];

describe("freshness notice grammar", () => {
  it("says a system is behind, and plural sources are behind", () => {
    const one = buildFreshnessNotice(alarms([{ key: "capture:portal" }], [{ name: "capture:portal", value: 300, unit: "min" }]));
    expect(one?.text).toContain("Portal is 5 hours behind");
    const two = buildFreshnessNotice(
      alarms([{ key: "capture:sage" }, { key: "capture:meetings" }],
        [{ name: "capture:sage", value: 120, unit: "min" }, { name: "capture:meetings", value: 180, unit: "min" }]),
    );
    expect(two?.text).toContain("Sage is 2 hours behind");
    expect(two?.text).toContain("Meetings are 3 hours behind");
  });
});
