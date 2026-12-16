// Use check identifiers from operating/ops_alarms*, never incident prose.
export const AREAS = ["Data freshness", "Data quality", "Services", "Postgres", "Machine", "Backups", "Other"] as const;
export type Area = (typeof AREAS)[number];

export function areaOf(key: string): Area {
  const k = String(key ?? "");
  if (k === "invoice_lines_reconcile" || k === "numbers_check" || k === "source_coverage") return "Data quality";
  if (k === "backup" || k.startsWith("backup_") || k === "restore_test") return "Backups";
  if (k.startsWith("unit:") || k.startsWith("units:") || k.startsWith("unit_failed:") ||
      k.startsWith("units_seen:") || k.startsWith("units_unread:") || k.startsWith("timer_") ||
      k === "ingest_start" || k === "ingest_service" || k.startsWith("jobq_")) return "Services";
  if (k === "capture" || k.startsWith("capture:") || k.startsWith("capture_") || k.startsWith("delta_") ||
      k === "pg_follow" || k.endsWith("_last_pass") || k === "search_follow_lag") return "Data freshness";
  if (k.startsWith("pg_")) return "Postgres";
  if (k.startsWith("disk_") || k.startsWith("memory_") || k === "load_high" || k === "mounts") return "Machine";
  return "Other";
}

/** What is being done about an open problem, from the data only: who has it (the known-alarms
 *  file) or that it is paused, else that nobody has it yet. Never advice per type (12-15 owner:
 *  one canned line per area said nothing about the problem in front of them). */
export function beingDone(i: { known?: { owner: string; why: string; until?: string } | null; paused?: { until: string; why: string } | null }): string {
  if (i.known?.owner) return `With ${i.known.owner}${i.known.why ? `: ${i.known.why}` : ""}`;
  if (i.paused) return `Paused${i.paused.why ? `: ${i.paused.why}` : ""}`;
  return "Nobody has taken this yet.";
}
