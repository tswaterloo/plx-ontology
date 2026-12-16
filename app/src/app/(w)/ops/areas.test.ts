import { describe, expect, it } from "vitest";
import { areaOf, beingDone } from "./areas";

describe("Admin reliability areas and what is being done", () => {
  it.each([
    ["pg_vacuum", "Postgres"],
    ["backup_offbox", "Backups"],
    ["restore_test", "Backups"],
    ["invoice_lines_reconcile", "Data quality"],
    ["unit_failed:host:user:example.service", "Services"],
    ["timer_late:example.timer", "Services"],
    ["ingest_service", "Services"],
    ["disk_forecast:/", "Machine"],
    ["disk_used:host:/data", "Machine"],
    ["pg_follow", "Data freshness"],
    ["search_follow_lag", "Data freshness"],
    ["capture:backup_offbox", "Data freshness"],
    ["unrecognized", "Other"],
  ])("routes %s by check identity", (key, area) => {
    expect(areaOf(key)).toBe(area);
  });

  it("says what is being done from the data, never advice per type", () => {
    // 12-15 owner: every issue showed the same canned line for its area
    expect(beingDone({ known: { owner: "Alex", why: "disk request with IT" } })).toBe("With Alex: disk request with IT");
    expect(beingDone({ paused: { until: "2026-12-16T00:00:00Z", why: "planned move" } })).toBe("Paused: planned move");
    const a = beingDone({});
    expect(a).toBe("Nobody has taken this yet.");
    expect(beingDone({ known: null, paused: null })).toBe(a);
  });
});
