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

const guidance: Record<Area, string> = {
  "Data freshness": "Compare the last successful refresh with the latest source update.",
  "Data quality": "Check when the comparison last ran and which records it covered.",
  Services: "Check the current status and the last reported failure time.",
  Postgres: "Compare the database reading with its threshold and recent trend.",
  Machine: "Check the affected resource and whether the pressure is continuing.",
  Backups: "Check whether a backup is running and when the last full set completed.",
  Other: "Review the check details and compare them with the last successful reading.",
};

export function nextStep(key: string): string {
  switch (key) {
    case "pg_vacuum":
      return "Check for long-running vacuum jobs and tables with dead rows overdue for cleanup.";
    case "pg_idle_in_transaction":
      return "Check which transactions are idle and how long they have been open.";
    case "pg_wraparound":
      return "Check the oldest transaction age and whether vacuum is freezing rows.";
    case "backup_offbox":
      return "Check transfer progress and which completed off-site copy last passed a restore test.";
    case "restore_test":
    case "backup_physical_restore":
      return "Check which backup was tested and when a restore last succeeded.";
    case "backup_set_partial":
      return "Compare the reported omissions with the files expected in the nightly set.";
    case "invoice_lines_reconcile":
      return "Check for missing or unpriced lines and currency differences. Compare line revenue with the invoice subtotal.";
    default:
      return guidance[areaOf(key)];
  }
}
