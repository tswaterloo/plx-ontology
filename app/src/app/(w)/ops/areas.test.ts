import { describe, expect, it } from "vitest";
import { areaOf, nextStep } from "./areas";

describe("Admin check guidance", () => {
  it("covers both overdue tables and long-running vacuum workers", () => {
    expect(areaOf("pg_vacuum")).toBe("Postgres");
    expect(nextStep("pg_vacuum")).toMatch(/long-running vacuum.*dead rows/);
    expect(nextStep("pg_idle_in_transaction")).toContain("idle");
    expect(nextStep("pg_connections")).not.toContain("idle");
  });

  it("distinguishes a running transfer from a completed and tested copy", () => {
    for (const key of ["backup", "backup_capture", "backup_set_partial", "backup_offbox",
      "backup_physical", "backup_physical_restore", "restore_test"]) {
      expect(areaOf(key)).toBe("Backups");
      expect(nextStep(key)).not.toMatch(/run again|run the backup|restart|retry/i);
    }
    expect(nextStep("backup")).toContain("running");
    expect(nextStep("backup_offbox")).toMatch(/progress.*completed.*restore test/);
    expect(nextStep("backup_physical_restore")).toBe(nextStep("restore_test"));
  });

  it("points to invoice reconciliation without asserting a cause", () => {
    expect(areaOf("invoice_lines_reconcile")).toBe("Data quality");
    expect(nextStep("invoice_lines_reconcile")).toMatch(/missing or unpriced.*currency.*subtotal/);
    expect(nextStep("numbers_check")).not.toContain("invoice");
  });

  it.each([
    ["unit_failed:host:user:example.service", "Services"],
    ["timer_late:example.timer", "Services"],
    ["ingest_service", "Services"],
    ["disk_forecast:/", "Machine"],
    ["disk_used:host:/data", "Machine"],
    ["pg_follow", "Data freshness"],
    ["search_follow_lag", "Data freshness"],
    ["pg_upkeep_blocked:example", "Postgres"],
    ["capture:backup_offbox", "Data freshness"],
    ["unrecognized", "Other"],
  ])("routes %s by check identity and suggests observation only", (key, area) => {
    expect(areaOf(key)).toBe(area);
    expect(nextStep(key)).not.toMatch(/restart|stop the|close the|free disk|Ask IT/i);
  });
});
