"use client";

import { TriangleAlert } from "@/lib/icons";
import Link from "next/link";
import { useEffect, useState } from "react";
import { useAuth } from "@/components/auth";
import { isOpsReader } from "@/components/shell-access";
import { getOpsAlarms, type OpsAlarms } from "@/lib/api";
import { ApiError } from "@/lib/errors";
import { eastern } from "@/lib/format";
import { afterReady } from "@/lib/ready";

const SOURCE_WORDS: Record<string, string> = {
  mail: "Mail", teams: "Teams", bc: "Business Central", portal: "Portal", sage: "Sage", fm: "FileMaker",
  mc: "Mission Control", meetings: "Meetings", sharepoint: "SharePoint files", sharepoint_lists: "SharePoint lists",
};
// the names that take "are" (plural nouns); every system name is singular ("Portal is ...")
const PLURAL_SOURCE = new Set(["meetings", "sharepoint", "sharepoint_lists"]);

function behindDuration(hours: number): string {
  if (hours < 1) {
    const m = Math.max(1, Math.round(hours * 60));
    return `${m} min`;
  }
  if (hours < 48) {
    const h = Math.round(hours);
    return `${h} ${h === 1 ? "hour" : "hours"}`;
  }
  const d = Math.round(hours / 24);
  return `${d} days`;
}

/** Distinguish actual source-capture staleness from general delta/serving refresh lag so
 *  a delta_last_cycle or served_lag delay is never mislabeled as "Mail is 35 minutes behind"
 *  when Mail capture itself is up to date. */
export function buildFreshnessNotice(alarms: OpsAlarms | null): { text: string; calm: boolean } | null {
  if (!alarms || !alarms.configured) return null;
  const checks = new Map((alarms.checks ?? []).map((c) => [c.name, c]));
  const hoursOf = (key: string): number | null => {
    const c = checks.get(key);
    if (!c || typeof c.value !== "number") return null;
    return c.unit === "h" ? c.value : c.unit === "min" ? c.value / 60 : null;
  };
  const captureBehind = new Map<string, number>();
  const noteCapture = (source: string, hours: number) => captureBehind.set(source, Math.max(captureBehind.get(source) ?? 0, hours));
  let refreshLag = false;
  let maxRefreshHours = 0;
  let alerts = false;
  let search = false;
  for (const i of alarms.open ?? []) {
    const [kind, source] = i.key.split(":");
    if ((kind === "capture_newest" || kind === "capture") && source && SOURCE_WORDS[source]) {
      noteCapture(source, hoursOf(i.key) ?? 0);
    } else if (kind === "capture_failing" && source && SOURCE_WORDS[source]) {
      noteCapture(source, Number.POSITIVE_INFINITY);
    } else if (kind === "delta_last_cycle" || kind === "served_lag") {
      refreshLag = true;
      const h = hoursOf(i.key);
      if (h !== null && h > maxRefreshHours) maxRefreshHours = h;
    } else if (kind === "proactive_last_pass" || kind === "proactive_detectors" || /^unit:plx-proactive/.test(i.key)) {
      alerts = true;
    } else if (kind === "search_follow_lag" || kind === "search_follow_last_pass") {
      search = true;
    }
  }
  const parts: string[] = [];
  const sources = [...captureBehind.entries()];
  if (sources.length > 2) {
    const names = sources.map(([s]) => SOURCE_WORDS[s]);
    parts.push(`${names.slice(0, -1).join(", ")} and ${names[names.length - 1]} are behind`);
  } else {
    for (const [s, h] of sources) {
      const name = SOURCE_WORDS[s];
      const verb = PLURAL_SOURCE.has(s) ? "are" : "is";
      parts.push(h === Number.POSITIVE_INFINITY ? `${name} ${verb} not updating` : h > 0 ? `${name} ${verb} ${behindDuration(h)} behind` : `${name} ${verb} behind`);
    }
  }
  if (refreshLag) {
    parts.push(
      maxRefreshHours > 0
        ? `Data refresh is catching up (${behindDuration(maxRefreshHours)} behind)`
        : "Data refresh is catching up",
    );
  }
  if (alerts) parts.push("Alerts show the last check's findings; new ones follow when the check runs again");
  if (search) parts.push("Search is still indexing the newest items; it catches up on its own");
  const m = alarms.maintenance;
  if (parts.length === 0 && m?.state === "in_window") {
    return { text: `Planned maintenance until ${eastern(m.until)}: alerts and updates are paused.`, calm: true };
  }
  if (m?.state === "overrun") parts.unshift("Maintenance is taking longer than planned");
  if (parts.length === 0) return null;
  const urgent = sources.length > 0 || m?.state === "overrun";
  return { text: `${parts.join(". ")}.`, calm: !urgent };
}

export function ShellAdminAlarm() {
  const { state } = useAuth();
  const owner = state.status === "signed-in" && isOpsReader(state.me);
  const [alarms, setAlarms] = useState<OpsAlarms | null>(null);
  useEffect(() => {
    if (!owner) return;
    let live = true;
    const ctl = new AbortController();
    let id: ReturnType<typeof setInterval> | undefined;
    const load = () =>
      getOpsAlarms(ctl.signal, true).then(
        (a) => { if (live) setAlarms(a); },
        (e) => { if (live && e instanceof ApiError && (e.status === 401 || e.status === 403)) clearInterval(id); },
      );
    const cancel = afterReady(() => {
      load();
      id = setInterval(load, 60_000);
    });
    return () => {
      live = false;
      ctl.abort();
      cancel();
      clearInterval(id);
    };
  }, [owner]);
  const notice = owner ? buildFreshnessNotice(alarms) : null;
  if (!notice) return null;
  return (
    <Link
      href="/ops"
      prefetch={false}
      role={notice.calm ? "status" : "alert"}
      data-tone={notice.calm ? "calm" : "urgent"}
      title="Details on the Admin page"
      className="flex shrink-0 items-center gap-2 border-b border-border px-5 py-1.5 text-[12px] leading-4 text-fg hover:underline"
      data-testid="ops-alarm-banner"
    >
      <TriangleAlert className={`size-3 shrink-0 ${notice.calm ? "text-amber-600" : "text-late"}`} strokeWidth={2} aria-hidden />
      <span className="min-w-0 truncate">{notice.text}</span>
    </Link>
  );
}
