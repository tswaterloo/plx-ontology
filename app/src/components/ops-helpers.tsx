"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useAuth } from "@/components/auth";
import { isOpsReader } from "@/components/shell-access";
import { cn } from "@/lib/cn";
import { SYSTEM_LABEL } from "@/lib/format";
import { aheadProps } from "@/lib/route-reads";
import type { OpsCheck } from "@/lib/api";

const SOURCE_ALIAS: Record<string, string> = {
  mail: "Mail",
  email: "Mail",
  teams: "Teams",
  bc: "Business Central",
  portal: "Customer Portal",
  filemaker: "FileMaker",
  sage: "Sage",
  sharepoint: "SharePoint",
  sharepoint_lists: "SharePoint lists",
  meetings: "Meetings",
  mc: "Mission Control",
  calendar: "Calendar",
  planner: "Planner",
};

export const sourceName = (s: string) =>
  s === "File"
    ? "Files"
    : s === "Email"
      ? "Mail"
      : (SYSTEM_LABEL as Record<string, string>)[s] ?? SOURCE_ALIAS[String(s ?? "").toLowerCase()] ?? s;

const OPS_LABEL: Record<string, string> = {
  delta_last_cycle: "Last update cycle",
  delta_cycle_runtime: "Running update cycle",
  pg_follow: "Postgres copy",
  proactive_last_pass: "Proactive alerts",
  truth_contradicted_share: "Alerts contradicted",
  ai_watcher_last_run: "AI watcher",
  api_page_p95: "Page time (p95)",
  api_reachable: "API",
  ingest_start: "Update restarts",
  config_keys_ignored: "Ignored settings",
  search_follow_last_pass: "Search index",
  capture_undecided_list: "Mail addresses the directory can't place",
  autopilot_reply_latency: "Assist reply time",
  autopilot_fast_waiting: "Assist fast feed",
  autopilot_fast_restarts: "Assist fast feed restart loop",
  autopilot_settle_errors: "Assist items not checked for done",
};

const CAPTURE_LABEL: Record<string, string> = {
  bc: "Business Central",
  mail: "Mail",
  mc: "Mission Control",
  meetings: "Meetings",
  portal: "Customer Portal",
  sharepoint: "SharePoint files",
  sharepoint_lists: "SharePoint lists",
  teams: "Teams",
  sage: "Sage",
  filemaker: "FileMaker",
  calendar: "Calendar",
  planner: "Planner",
};

/** "Last update cycle", "SharePoint lists capture"; an unknown name in words, never its raw id. */
export function opsLabel(name: string) {
  const words = (s: string) => {
    const w = s.replace(/[_:-]+/g, " ").trim();
    return w ? w[0].toUpperCase() + w.slice(1) : s;
  };
  if (name.startsWith("capture:")) {
    const sys = name.slice(8);
    return `${CAPTURE_LABEL[sys] ?? words(sys)} capture`;
  }
  return OPS_LABEL[name] ?? words(name);
}

const UNIT_WORDS: Record<string, string> = {
  "autopilot-fast-serve": "Assist fast feed",
  "ts-petra": "Petra tailnet node",
  "ts-petra-http-proxy": "Petra tailnet web proxy",
  "ts-petra-socks-proxy": "Petra tailnet socks proxy",
  "ts-petra-netns": "Petra tailnet network",
  "search-follow": "Search index refresh",
  "scoreboard": "Nightly Ask scoreboard",
  "suite": "Nightly test run",
  "rishi-push": "Product repo update",
  "restore-test": "Backup restore test",
};

export function opsLine(key: string, line: string): string {
  const unit = /^(?:plx-)?([a-z0-9-]+)\.(timer|service|path|socket)(?: \((?:system|user)\))?: (.*)$/i.exec(line);
  if (key.startsWith("unit:") && unit) {
    const job = UNIT_WORDS[unit[1]] ?? unit[1].replace(/-/g, " ");
    const kind = unit[2] === "timer" ? "schedule" : unit[2] === "service" ? "job" : unit[2];
    return `${job[0].toUpperCase()}${job.slice(1)} ${kind}: ${unit[3]}`.replace(/\bAutopilot\b/g, "Assist");
  }
  const lead = /^([a-z0-9]+(?:[_:][a-z0-9/.-]+)+): (.*)$/.exec(line);
  if (lead && (lead[1] === key || key.startsWith(lead[1]))) return `${opsLabel(lead[1])}: ${lead[2]}`.replace(/\bAutopilot\b/g, "Assist");
  return line.replace(/\bAutopilot\b/g, "Assist");
}

function minutes(m: number): string {
  if (m < 120) return `${Math.round(m)} min`;
  if (m < 36 * 60) return `${Math.round(m / 60)} h`;
  return `${Math.round(m / 1440)} days`;
}

export function opsValue(c: OpsCheck) {
  if (c.value === null || typeof c.value === "boolean") return c.detail || "unknown";
  if (c.unit === "share") return `${Math.round(c.value * 100)}% (target ${Math.round(c.target * 100)}%)`;
  if (c.unit === "min") return `${minutes(c.value)} (target ${minutes(c.target)})`;
  return `${c.value} ${c.unit} (target ${c.target})`;
}

const ADMIN_TABS = [
  { href: "/ops", label: "Reliability", ops: true, admin: false },
  { href: "/data-health", label: "Data health", ops: true, admin: false },
  { href: "/feedback", label: "Feedback triage", ops: false, admin: true },
  { href: "/notes", label: "Notes", ops: false, admin: false, owner: true },
] as const;

/** Lightweight Admin section tabs (Reliability, Data health, Feedback triage, Notes) without pulling the legacy shell. */
export function AdminSectionTabs({ className }: { className?: string }) {
  const { state } = useAuth();
  const me = state.status === "signed-in" ? state.me : null;
  const path = usePathname() ?? "";
  const children = ADMIN_TABS.filter((t) => ("owner" in t ? !!me?.owner : t.ops ? isOpsReader(me) : t.admin ? !!me?.feedback_admin : true));
  if (children.length < 2) return null;
  return (
    <nav
      aria-label="Admin"
      className={cn(
        "flex h-9 shrink-0 items-stretch gap-5 overflow-x-auto border-b border-border bg-bg px-4 [scrollbar-width:none] lg:px-5 [&::-webkit-scrollbar]:hidden",
        className,
      )}
      data-testid="section-tabs-admin"
    >
      {children.map((c) => {
        const on = path === c.href || path.startsWith(`${c.href}/`);
        return (
          <Link
            key={c.href}
            href={c.href}
            {...aheadProps(c.href)}
            aria-current={on ? "page" : undefined}
            className={cn(
              "relative flex shrink-0 items-center whitespace-nowrap text-[13px] transition-colors",
              on ? "font-medium text-fg after:absolute after:inset-x-0 after:bottom-0 after:h-[2px] after:bg-fg" : "text-muted hover:text-fg",
            )}
          >
            {c.label}
          </Link>
        );
      })}
    </nav>
  );
}
