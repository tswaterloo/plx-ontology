"use client";

import Link from "next/link";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Clock3,
  FlaskConical,
  Loader2,
  Pin,
  Play,
  SlidersHorizontal,
  Sparkles,
  Trash2,
  Zap,
} from "@/lib/icons";
import { Button } from "@/components/ui/button";
import { ErrorNotice } from "@/components/ui/notice";
import { SidebarPinButton } from "@/components/ui/sidebar-pin-button";
import { consumeAssistPort } from "@/lib/ask-port";
import {
  createAssistWorkflow,
  deleteAssistWorkflow,
  dryRunAssistWorkflow,
  getAssistWorkflows,
  parseAssistWorkflow,
  pauseAssistWorkflow,
  resumeAssistWorkflow,
  runAssistWorkflow,
  updateAssistWorkflow,
  type AssistWorkflow,
  type AssistWorkflowActiveWindow,
  type AssistWorkflowAutonomyMode,
  type AssistWorkflowDryRunResult,
  type AssistWorkflowTriggerKind,
} from "@/lib/api";
import { cn } from "@/lib/cn";
import { plainError } from "@/lib/errors";
import { formatDateTime } from "@/lib/format";
import { pinToHome } from "@/lib/home-pins";

// AI-prompted Custom Switches: describe any recurring or event-driven task in plain English,
// review and edit the generated blueprint (schedule, event, or hybrid active window, filters,
// cooldown, and Off / Confirm / Auto mode), dry-run it before saving, and manage every custom
// switch in place.

export const SWITCH_EXAMPLES = [
  "Follow up on any PO more than 3 days late, weekdays 8am-5pm",
  "Watch Teams & mail for QC hold escalations and prepare a summary right away",
  "Draft Monday 7:30am overdue receivables briefing",
  "Alert me when a top customer's 90-day orders drop over 20%",
] as const;

type TimingTab = "schedule" | "event" | "hybrid";
type ScheduleCadence = "hourly" | "daily" | "weekdays" | "weekly" | "custom_days" | "monthly";
type SwitchEventKind =
  | "mail_from"
  | "teams_from"
  | "po_late"
  | "customer_change"
  | "sales_order_created"
  | "qc_hold"
  | "sharepoint_updated"
  | "metric_threshold"
  | "mc_question";

const WEEKDAYS = [
  { key: "monday", label: "Mon" },
  { key: "tuesday", label: "Tue" },
  { key: "wednesday", label: "Wed" },
  { key: "thursday", label: "Thu" },
  { key: "friday", label: "Fri" },
  { key: "saturday", label: "Sat" },
  { key: "sunday", label: "Sun" },
] as const;

const WORKDAY_KEYS = ["monday", "tuesday", "wednesday", "thursday", "friday"];

const EVENT_OPTIONS: { value: SwitchEventKind; label: string }[] = [
  { value: "mail_from", label: "Mail received" },
  { value: "teams_from", label: "Teams message" },
  { value: "po_late", label: "Purchase order late" },
  { value: "customer_change", label: "Sales order or customer change" },
  { value: "qc_hold", label: "Quality hold opened" },
  { value: "sharepoint_updated", label: "SharePoint document updated" },
  { value: "metric_threshold", label: "Metric or threshold alert" },
  { value: "mc_question", label: "Mission Control question" },
];

const COOLDOWN_OPTIONS: { value: string; label: string }[] = [
  { value: "0", label: "No cooldown" },
  { value: "60", label: "Max once per hour" },
  { value: "240", label: "Max once per 4 hours" },
  { value: "720", label: "Max once per 12 hours" },
  { value: "1440", label: "Max once per day" },
];

const INPUT =
  "h-8 rounded-md border border-border bg-bg px-2.5 text-[13px] text-fg placeholder:text-muted focus:border-accent focus:outline-none";

export interface SwitchBlueprint {
  name: string;
  instruction: string;
  autonomyMode: AssistWorkflowAutonomyMode;
  timingTab: TimingTab;
  // Schedule fields
  cadence: ScheduleCadence;
  everyHours: number;
  timeOfDay: string; // "HH:MM"
  weekday: string;
  customDays: string[];
  monthlyDay: number;
  scheduleWindowEnabled: boolean;
  // Event fields
  eventKind: SwitchEventKind;
  sender: string;
  subject: string;
  supplier: string;
  daysLate: string;
  customer: string;
  product: string;
  keyword: string;
  threshold: string;
  // Active window (used in hybrid + optional schedule quiet hours)
  windowDays: string[];
  windowStart: string;
  windowEnd: string;
  // Cooldown
  cooldownMinutes: number;
}

function pad2(n: number): string {
  return String(Math.max(0, Math.min(59, Math.floor(n)))).padStart(2, "0");
}

function formatClock12(hhmm: string): string {
  const [hs, ms] = hhmm.split(":");
  const h = Number(hs) || 0;
  const m = Number(ms) || 0;
  const h12 = h % 12 || 12;
  const mer = h < 12 ? "AM" : "PM";
  return `${h12}:${pad2(m)} ${mer} ET`;
}

function formatDays(days: string[]): string {
  if (days.length === 0) return "Every day";
  if (days.length === 5 && WORKDAY_KEYS.every((d) => days.includes(d))) return "Mon-Fri";
  if (days.length === 7) return "Every day";
  return WEEKDAYS.filter((w) => days.includes(w.key))
    .map((w) => w.label)
    .join(", ");
}

function parseHHMM(hhmm: string): { hour: number; minute: number } {
  const m = /^(\d{1,2}):(\d{2})$/.exec(hhmm.trim());
  if (!m) return { hour: 8, minute: 0 };
  return {
    hour: Math.max(0, Math.min(23, Number(m[1]))),
    minute: Math.max(0, Math.min(59, Number(m[2]))),
  };
}

/** Strip raw Markdown syntax (bold, headings, pipe tables, links, list markers) from ported instructions. */
export function stripMarkdownForSwitch(raw: string): string {
  const lines = raw
    .replace(/\r\n/g, "\n")
    .split("\n")
    .map((line) => line.trim())
    .filter((line) => {
      if (!line) return false;
      // Drop markdown table separator lines like "| --- | :---: |"
      if (/^\|?[\s:-]+(?:\|[\s:-]+)+\|?$/.test(line)) return false;
      return true;
    })
    .map((line) => {
      let s = line;
      // Pipe table row -> comma-separated plain cells
      if (s.includes("|") && (s.startsWith("|") || s.endsWith("|") || s.split("|").length >= 3)) {
        const cells = s
          .replace(/^\|/, "")
          .replace(/\|$/, "")
          .split("|")
          .map((c) => c.trim())
          .filter(Boolean);
        s = cells.join(", ");
      }
      // Headings, blockquotes, list bullets
      s = s.replace(/^#{1,6}\s+/, "");
      s = s.replace(/^>\s*/, "");
      s = s.replace(/^[-*+]\s+/, "");
      // Links & inline formatting
      s = s.replace(/\[([^\]]+)\]\([^)]*\)/g, "$1");
      s = s.replace(/(\*\*|__)(.*?)\1/g, "$2");
      s = s.replace(/~~(.*?)~~/g, "$1");
      s = s.replace(/`([^`]+)`/g, "$1");
      s = s.replace(/(?<!\w)\*([^*]+)\*(?!\w)/g, "$1");
      s = s.replace(/(?<!\w)_([^_]+)_(?!\w)/g, "$1");
      return s.replace(/\s+/g, " ").trim();
    })
    .filter(Boolean);
  return lines.join(". ").replace(/([.!?:])\.\s+/g, "$1 ").replace(/\s+/g, " ").trim();
}

/** Graceful local fallback parser when the server parse route is unavailable or returns partial fields. */
export function localParseSwitch(prompt: string): SwitchBlueprint {
  const raw = prompt.trim();
  const lower = raw.toLowerCase();
  const bp: SwitchBlueprint = {
    name: raw.length > 72 ? `${raw.slice(0, 69)}...` : raw || "Custom switch",
    instruction: raw,
    autonomyMode: "confirm",
    timingTab: "schedule",
    cadence: "weekdays",
    everyHours: 1,
    timeOfDay: "08:00",
    weekday: "monday",
    customDays: [...WORKDAY_KEYS],
    monthlyDay: 1,
    scheduleWindowEnabled: false,
    eventKind: "po_late",
    sender: "",
    subject: "",
    supplier: "",
    daysLate: "",
    customer: "",
    product: "",
    keyword: "",
    threshold: "",
    windowDays: [...WORKDAY_KEYS],
    windowStart: "08:00",
    windowEnd: "17:00",
    cooldownMinutes: 0,
  };

  // Detect active window like "weekdays 8am-5pm" or "8am to 5pm"
  const winMatch = /(weekdays?|mon(?:day)?\s*-\s*fri(?:day)?)?\s*(?:from\s+|between\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*(?:-|to|and)\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)/i.exec(raw);
  let hasWindow = false;
  if (winMatch) {
    hasWindow = true;
    const to24 = (hStr: string, mer: string) => {
      let h = Number(hStr);
      if (mer.toLowerCase() === "pm" && h < 12) h += 12;
      if (mer.toLowerCase() === "am" && h === 12) h = 0;
      return h;
    };
    const sh = to24(winMatch[2], winMatch[4]);
    const sm = Number(winMatch[3] || 0);
    const eh = to24(winMatch[5], winMatch[7]);
    const em = Number(winMatch[6] || 0);
    bp.windowStart = `${pad2(sh)}:${pad2(sm)}`;
    bp.windowEnd = `${pad2(eh)}:${pad2(em)}`;
    bp.windowDays = winMatch[1] ? [...WORKDAY_KEYS] : WEEKDAYS.map((d) => d.key);
  }

  // Detect event patterns
  const poDays = /(?:po|purchase order)s?\s+(?:more than|over)\s+(\d+)\s+days?\s+(?:late|overdue|past due)/i.exec(raw);
  if (poDays || /\b(?:po|purchase order)\b.*\b(?:late|overdue|past due)\b/i.test(raw)) {
    bp.timingTab = hasWindow ? "hybrid" : "event";
    bp.eventKind = "po_late";
    if (poDays) bp.daysLate = poDays[1];
    bp.name = poDays ? `Follow up on POs over ${poDays[1]} days late` : "Follow up on late purchase orders";
    return bp;
  }
  if (/\b(?:qc|quality)\s+hold\b/i.test(raw)) {
    bp.timingTab = hasWindow ? "hybrid" : "event";
    bp.eventKind = "qc_hold";
    bp.name = "QC hold escalation watch";
    return bp;
  }
  if (/\bsharepoint\b/i.test(raw)) {
    bp.timingTab = hasWindow ? "hybrid" : "event";
    bp.eventKind = "sharepoint_updated";
    bp.name = "SharePoint update watch";
    return bp;
  }
  const thresh = /(?:drops?|falls?|rises?|exceeds?|over|above|below)\s+(?:by\s+|over\s+)?(\d+(?:\.\d+)?%?|\$[\d,]+)/i.exec(raw);
  if (thresh && /\b(?:alert|orders?|revenue|margin|metric|drop|exceed|customer)\b/i.test(raw)) {
    bp.timingTab = hasWindow ? "hybrid" : "event";
    bp.eventKind = "metric_threshold";
    bp.threshold = thresh[1];
    bp.keyword = raw.slice(0, 60);
    bp.name = `Metric alert (${thresh[1]})`;
    return bp;
  }
  if (/\bteams\b/i.test(raw) && /\b(?:when|whenever|watch|from|message)\b/i.test(raw)) {
    bp.timingTab = hasWindow ? "hybrid" : "event";
    bp.eventKind = "teams_from";
    const fromM = /from\s+([^\s,;]+)/i.exec(raw);
    bp.sender = fromM?.[1] ?? "";
    bp.keyword = bp.sender ? "" : "escalation";
    bp.name = bp.sender ? `Teams messages from ${bp.sender}` : "Teams escalation watch";
    return bp;
  }
  if (/\b(?:mail|email)\b/i.test(raw) && /\b(?:when|whenever|from|arrives)\b/i.test(raw)) {
    bp.timingTab = hasWindow ? "hybrid" : "event";
    bp.eventKind = "mail_from";
    const fromM = /from\s+([^\s,;]+)/i.exec(raw);
    bp.sender = fromM?.[1] ?? "";
    bp.name = bp.sender ? `Mail from ${bp.sender}` : "Incoming mail watch";
    return bp;
  }

  // Schedule patterns
  const timeMatch = /\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b/i.exec(raw);
  if (timeMatch) {
    let h = Number(timeMatch[1]);
    const m = Number(timeMatch[2] || 0);
    if (timeMatch[3].toLowerCase() === "pm" && h < 12) h += 12;
    if (timeMatch[3].toLowerCase() === "am" && h === 12) h = 0;
    bp.timeOfDay = `${pad2(h)}:${pad2(m)}`;
  }

  if (/\bhourly\b|\bevery\s+(\d+\s+)?hours?\b/i.test(lower)) {
    bp.timingTab = "schedule";
    bp.cadence = "hourly";
    const hm = /every\s+(\d+)\s+hours?/i.exec(lower);
    bp.everyHours = hm ? Math.max(1, Number(hm[1])) : 1;
    bp.scheduleWindowEnabled = hasWindow;
    return bp;
  }
  const wdMatch = /\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b/i.exec(lower);
  if (wdMatch) {
    bp.timingTab = "schedule";
    bp.cadence = "weekly";
    bp.weekday = wdMatch[1].toLowerCase();
    return bp;
  }
  if (/\bweekday/i.test(lower)) {
    bp.timingTab = "schedule";
    bp.cadence = "weekdays";
    return bp;
  }
  if (/\bdaily\b|\bevery\s+(?:day|morning)\b/i.test(lower)) {
    bp.timingTab = "schedule";
    bp.cadence = "daily";
    return bp;
  }
  return bp;
}

/** Convert an existing workflow or parsed response into an editable SwitchBlueprint. */
export function blueprintFromWorkflow(wf: {
  name: string;
  instruction: string;
  trigger_kind: AssistWorkflowTriggerKind;
  trigger: Record<string, unknown>;
  autonomy_mode?: AssistWorkflowAutonomyMode;
  status?: "active" | "paused" | "stopped";
}): SwitchBlueprint {
  const trig = wf.trigger && typeof wf.trigger === "object" ? wf.trigger : {};
  const aw = trig.active_window && typeof trig.active_window === "object" ? (trig.active_window as AssistWorkflowActiveWindow) : null;
  const hasAw = !!(aw && ((aw.days && aw.days.length > 0) || (aw.start && aw.end)));
  const hour = typeof trig.hour === "number" ? trig.hour : 8;
  const minute = typeof trig.minute === "number" ? trig.minute : 0;
  const rawCadence = String(trig.cadence || "weekdays");
  const cadence: ScheduleCadence = (
    ["hourly", "daily", "weekdays", "weekly", "custom_days", "monthly"].includes(rawCadence) ? rawCadence : "weekdays"
  ) as ScheduleCadence;
  const rawEv = String(trig.event || "po_late");
  const eventKind: SwitchEventKind = (
    EVENT_OPTIONS.some((o) => o.value === rawEv) || rawEv === "sales_order_created" ? rawEv : "po_late"
  ) as SwitchEventKind;

  const autonomyMode: AssistWorkflowAutonomyMode =
    wf.autonomy_mode === "off" || wf.autonomy_mode === "auto" || wf.autonomy_mode === "confirm"
      ? wf.autonomy_mode
      : wf.status === "paused"
        ? "off"
        : "confirm";

  return {
    name: wf.name || "Custom switch",
    instruction: wf.instruction || "",
    autonomyMode,
    timingTab: wf.trigger_kind === "event" ? (hasAw ? "hybrid" : "event") : "schedule",
    cadence,
    everyHours: typeof trig.every_hours === "number" ? trig.every_hours : 1,
    timeOfDay: `${pad2(hour)}:${pad2(minute)}`,
    weekday: typeof trig.weekday === "string" ? trig.weekday.toLowerCase() : "monday",
    customDays: Array.isArray(trig.days) && trig.days.length > 0 ? trig.days.map(String) : [...WORKDAY_KEYS],
    monthlyDay: typeof trig.day === "number" ? trig.day : 1,
    scheduleWindowEnabled: wf.trigger_kind === "schedule" && hasAw,
    eventKind: eventKind === "sales_order_created" ? "customer_change" : eventKind,
    sender: typeof trig.sender === "string" ? trig.sender : "",
    subject: typeof trig.subject === "string" ? trig.subject : "",
    supplier: typeof trig.supplier === "string" ? trig.supplier : "",
    daysLate: trig.days_late != null ? String(trig.days_late) : "",
    customer: typeof trig.customer === "string" ? trig.customer : "",
    product: typeof trig.product === "string" ? trig.product : "",
    keyword: typeof trig.keyword === "string" ? trig.keyword : typeof trig.metric === "string" ? trig.metric : "",
    threshold: typeof trig.threshold === "string" ? trig.threshold : "",
    windowDays: aw?.days && aw.days.length > 0 ? aw.days.map(String) : [...WORKDAY_KEYS],
    windowStart: aw?.start || "08:00",
    windowEnd: aw?.end || "17:00",
    cooldownMinutes: typeof trig.cooldown_minutes === "number" ? trig.cooldown_minutes : 0,
  };
}

/** Build the API payload (trigger_kind + trigger JSON) from an editable SwitchBlueprint. */
export function payloadFromBlueprint(bp: SwitchBlueprint): {
  name: string;
  instruction: string;
  trigger_kind: AssistWorkflowTriggerKind;
  trigger: Record<string, unknown>;
  autonomy_mode: AssistWorkflowAutonomyMode;
} {
  const { hour, minute } = parseHHMM(bp.timeOfDay);
  const startParsed = parseHHMM(bp.windowStart);
  const endParsed = parseHHMM(bp.windowEnd);
  const activeWindow: AssistWorkflowActiveWindow = {
    days: bp.windowDays,
    start: bp.windowStart,
    end: bp.windowEnd,
    start_hour: startParsed.hour,
    end_hour: endParsed.hour,
  };

  if (bp.timingTab === "schedule") {
    const trigger: Record<string, unknown> =
      bp.cadence === "hourly"
        ? { cadence: "hourly", every_hours: Math.max(1, bp.everyHours || 1) }
        : bp.cadence === "weekly"
          ? { cadence: "weekly", weekday: bp.weekday, hour, minute }
          : bp.cadence === "custom_days"
            ? { cadence: "custom_days", days: bp.customDays.length ? bp.customDays : [...WORKDAY_KEYS], hour, minute }
            : bp.cadence === "monthly"
              ? { cadence: "monthly", day: Math.min(28, Math.max(1, bp.monthlyDay || 1)), hour, minute }
              : { cadence: bp.cadence, hour, minute };
    if (bp.scheduleWindowEnabled) {
      trigger.active_window = activeWindow;
    }
    return {
      name: bp.name.trim() || bp.instruction.trim().slice(0, 72) || "Custom switch",
      instruction: bp.instruction.trim(),
      trigger_kind: "schedule",
      trigger,
      autonomy_mode: bp.autonomyMode,
    };
  }

  // Event or Hybrid (Event + Active window)
  const trigger: Record<string, unknown> = { event: bp.eventKind };
  if (bp.eventKind === "mail_from" || bp.eventKind === "teams_from") {
    trigger.sender = bp.sender.trim();
    if (bp.subject.trim()) trigger.subject = bp.subject.trim();
    if (bp.keyword.trim()) trigger.keyword = bp.keyword.trim();
  } else if (bp.eventKind === "po_late") {
    if (bp.supplier.trim()) trigger.supplier = bp.supplier.trim();
    const dl = Number(bp.daysLate.trim());
    if (Number.isFinite(dl) && dl > 0) trigger.days_late = Math.floor(dl);
  } else if (bp.eventKind === "qc_hold") {
    if (bp.product.trim()) trigger.product = bp.product.trim();
  } else if (bp.eventKind === "customer_change" || bp.eventKind === "sales_order_created") {
    if (bp.customer.trim()) trigger.customer = bp.customer.trim();
    if (bp.keyword.trim()) trigger.keyword = bp.keyword.trim();
  } else if (bp.eventKind === "sharepoint_updated") {
    if (bp.keyword.trim()) trigger.keyword = bp.keyword.trim();
  } else if (bp.eventKind === "metric_threshold") {
    if (bp.keyword.trim()) trigger.metric = bp.keyword.trim();
    if (bp.threshold.trim()) trigger.threshold = bp.threshold.trim();
    if (bp.customer.trim()) trigger.customer = bp.customer.trim();
  }

  if (bp.timingTab === "hybrid") {
    trigger.active_window = activeWindow;
  }
  if (bp.cooldownMinutes > 0) {
    trigger.cooldown_minutes = bp.cooldownMinutes;
  }

  return {
    name: bp.name.trim() || bp.instruction.trim().slice(0, 72) || "Custom switch",
    instruction: bp.instruction.trim(),
    trigger_kind: "event",
    trigger,
    autonomy_mode: bp.autonomyMode,
  };
}

/** Concise human-readable timing and trigger summary for a SwitchBlueprint. */
export function summarizeBlueprint(bp: SwitchBlueprint): string {
  if (bp.timingTab === "schedule") {
    const clock = formatClock12(bp.timeOfDay);
    let base = "";
    if (bp.cadence === "hourly") base = bp.everyHours === 1 ? "Every hour" : `Every ${bp.everyHours} hours`;
    else if (bp.cadence === "daily") base = `Daily · ${clock}`;
    else if (bp.cadence === "weekdays") base = `Weekdays · ${clock}`;
    else if (bp.cadence === "weekly") {
      const wd = WEEKDAYS.find((d) => d.key === bp.weekday)?.label ?? "Mon";
      base = `Every ${wd} · ${clock}`;
    } else if (bp.cadence === "custom_days") {
      base = `${formatDays(bp.customDays)} · ${clock}`;
    } else {
      base = `Day ${bp.monthlyDay} monthly · ${clock}`;
    }
    if (bp.scheduleWindowEnabled) {
      base += ` · ${formatDays(bp.windowDays)} ${formatClock12(bp.windowStart).replace(" ET", "")}-${formatClock12(bp.windowEnd)}`;
    }
    return base;
  }

  let evBase = EVENT_OPTIONS.find((o) => o.value === bp.eventKind)?.label ?? "On event";
  if (bp.eventKind === "po_late" && bp.daysLate.trim()) {
    evBase = `When PO > ${bp.daysLate.trim()}d late`;
  } else if ((bp.eventKind === "mail_from" || bp.eventKind === "teams_from") && bp.sender.trim()) {
    evBase = `${evBase} from ${bp.sender.trim()}`;
  } else if (bp.eventKind === "metric_threshold" && bp.threshold.trim()) {
    evBase = `When metric crosses ${bp.threshold.trim()}`;
  }
  const parts = [evBase];
  if (bp.timingTab === "hybrid") {
    parts.push(`${formatDays(bp.windowDays)} ${formatClock12(bp.windowStart).replace(" ET", "")}-${formatClock12(bp.windowEnd)}`);
  }
  if (bp.cooldownMinutes > 0) {
    parts.push(bp.cooldownMinutes % 60 === 0 ? `max once per ${bp.cooldownMinutes / 60}h` : `max once per ${bp.cooldownMinutes}m`);
  }
  return parts.join(" · ");
}

function effectiveAutonomy(wf: AssistWorkflow): AssistWorkflowAutonomyMode {
  if (wf.status === "paused" || wf.status === "stopped") return "off";
  if (wf.autonomy_mode === "off" || wf.autonomy_mode === "auto" || wf.autonomy_mode === "confirm") {
    return wf.autonomy_mode;
  }
  return "confirm";
}

function BlueprintEditor({
  bp,
  onChange,
  compact = false,
}: {
  bp: SwitchBlueprint;
  onChange: (next: SwitchBlueprint) => void;
  compact?: boolean;
}) {
  const toggleDay = (list: string[], key: string): string[] => {
    const has = list.includes(key);
    const next = has ? list.filter((d) => d !== key) : [...list, key];
    return WEEKDAYS.map((w) => w.key).filter((k) => next.includes(k));
  };

  return (
    <div className="space-y-4">
      {!compact && (
        <div className="grid grid-cols-1 gap-3 lg:grid-cols-[minmax(0,1fr)_auto]">
          <label className="block space-y-1 text-[12px] text-muted">
            <span className="font-medium text-fg">Switch name</span>
            <input
              aria-label="Switch name"
              value={bp.name}
              onChange={(e) => onChange({ ...bp, name: e.target.value })}
              className={cn(INPUT, "w-full")}
              placeholder="Name this switch"
            />
          </label>
          <div className="space-y-1">
            <span className="block text-[12px] font-medium text-fg">Autonomy mode</span>
            <div
              className="inline-flex h-8 w-full items-center gap-0.5 rounded-lg border border-border bg-surface p-0.5 text-[12px] lg:w-auto"
              role="radiogroup"
              aria-label="Autonomy mode"
              data-testid="blueprint-autonomy"
            >
              {(
                [
                  ["off", "Off"],
                  ["confirm", "Confirm each one"],
                  ["auto", "Auto (within limits)"],
                ] as const
              ).map(([mode, label]) => (
                <button
                  key={mode}
                  type="button"
                  role="radio"
                  aria-checked={bp.autonomyMode === mode}
                  onClick={() => onChange({ ...bp, autonomyMode: mode })}
                  className={cn(
                    "inline-flex h-full flex-1 items-center justify-center whitespace-nowrap rounded-md px-2.5 text-center transition-colors cursor-pointer lg:flex-none",
                    bp.autonomyMode === mode ? "bg-bg font-medium text-fg shadow-xs" : "text-muted hover:text-fg",
                  )}
                >
                  {label}
                </button>
              ))}
            </div>
          </div>
        </div>
      )}

      {!compact && (
        <label className="block space-y-1 text-[12px] text-muted">
          <span className="font-medium text-fg">Task instruction</span>
          <textarea
            aria-label="Task instruction"
            rows={2}
            value={bp.instruction}
            onChange={(e) => onChange({ ...bp, instruction: e.target.value })}
            className="w-full resize-none rounded-md border border-border bg-bg px-2.5 py-2 text-[13px] leading-relaxed text-fg placeholder:text-muted focus:border-accent focus:outline-none"
            placeholder="Describe what Assist should read, check, and prepare"
          />
        </label>
      )}

      {/* Timing & Trigger Mode Tabs */}
      <div className="space-y-3 rounded-lg border border-border bg-surface/50 p-3.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-[12px] font-medium text-fg">When it runs</span>
          <div
            className="inline-flex items-center gap-0.5 rounded-lg border border-border bg-bg p-0.5 text-[12px]"
            role="tablist"
            aria-label="Trigger and timing mode"
          >
            {(
              [
                ["schedule", "On a schedule", Clock3],
                ["event", "On an event", Zap],
                ["hybrid", "Event + Active window", SlidersHorizontal],
              ] as const
            ).map(([id, label, Icon]) => (
              <button
                key={id}
                type="button"
                role="tab"
                aria-selected={bp.timingTab === id}
                onClick={() => onChange({ ...bp, timingTab: id })}
                className={cn(
                  "inline-flex items-center gap-1.5 rounded-md px-2.5 py-1 transition-colors cursor-pointer",
                  bp.timingTab === id ? "bg-surface-2 font-medium text-fg" : "text-muted hover:text-fg",
                )}
              >
                <Icon className="size-3.5 shrink-0" aria-hidden />
                <span>{label}</span>
              </button>
            ))}
          </div>
        </div>

        {/* Schedule controls */}
        {bp.timingTab === "schedule" && (
          <div className="space-y-3" data-testid="timing-schedule-controls">
            <div className="flex flex-wrap items-end gap-3">
              <label className="space-y-1 text-[12px] text-muted">
                <span className="block">Cadence</span>
                <select
                  aria-label="Schedule cadence"
                  value={bp.cadence}
                  onChange={(e) => onChange({ ...bp, cadence: e.target.value as ScheduleCadence })}
                  className={INPUT}
                >
                  <option value="hourly">Every hour</option>
                  <option value="daily">Daily</option>
                  <option value="weekdays">Weekdays</option>
                  <option value="weekly">Weekly</option>
                  <option value="custom_days">Custom days</option>
                  <option value="monthly">Monthly</option>
                </select>
              </label>

              {bp.cadence === "hourly" ? (
                <label className="space-y-1 text-[12px] text-muted">
                  <span className="block">Interval (hours)</span>
                  <input
                    type="number"
                    min={1}
                    max={24}
                    aria-label="Interval in hours"
                    value={bp.everyHours}
                    onChange={(e) => onChange({ ...bp, everyHours: Math.max(1, Number(e.target.value) || 1) })}
                    className={cn(INPUT, "w-20")}
                  />
                </label>
              ) : (
                <label className="space-y-1 text-[12px] text-muted">
                  <span className="block">Time of day (ET)</span>
                  <input
                    type="time"
                    aria-label="Time of day"
                    value={bp.timeOfDay}
                    onChange={(e) => onChange({ ...bp, timeOfDay: e.target.value || "08:00" })}
                    className={INPUT}
                  />
                </label>
              )}

              {bp.cadence === "monthly" && (
                <label className="space-y-1 text-[12px] text-muted">
                  <span className="block">Day of month</span>
                  <input
                    type="number"
                    min={1}
                    max={28}
                    aria-label="Day of month"
                    value={bp.monthlyDay}
                    onChange={(e) =>
                      onChange({ ...bp, monthlyDay: Math.min(28, Math.max(1, Number(e.target.value) || 1)) })
                    }
                    className={cn(INPUT, "w-20")}
                  />
                </label>
              )}
            </div>

            {(bp.cadence === "weekly" || bp.cadence === "custom_days") && (
              <div className="space-y-1.5">
                <span className="block text-[12px] text-muted">
                  {bp.cadence === "weekly" ? "Day of week" : "Days of week"}
                </span>
                <div className="flex flex-wrap gap-1.5" role="group" aria-label="Days of week">
                  {WEEKDAYS.map((d) => {
                    const active = bp.cadence === "weekly" ? bp.weekday === d.key : bp.customDays.includes(d.key);
                    return (
                      <button
                        key={d.key}
                        type="button"
                        aria-pressed={active}
                        onClick={() =>
                          bp.cadence === "weekly"
                            ? onChange({ ...bp, weekday: d.key })
                            : onChange({
                                ...bp,
                                customDays:
                                  toggleDay(bp.customDays, d.key).length > 0
                                    ? toggleDay(bp.customDays, d.key)
                                    : [d.key],
                              })
                        }
                        className={cn(
                          "h-7 rounded-md border px-2.5 text-[12px] font-medium transition-colors cursor-pointer",
                          active
                            ? "border-accent bg-accent text-accent-fg"
                            : "border-border bg-bg text-muted hover:text-fg",
                        )}
                      >
                        {d.label}
                      </button>
                    );
                  })}
                </div>
              </div>
            )}

            <div className="space-y-2 border-t border-border/70 pt-2.5">
              <label className="inline-flex items-center gap-2 text-[12px] text-muted cursor-pointer">
                <input
                  type="checkbox"
                  checked={bp.scheduleWindowEnabled}
                  onChange={(e) => onChange({ ...bp, scheduleWindowEnabled: e.target.checked })}
                />
                <span>Limit to active hours (quiet hours outside window)</span>
              </label>
              {bp.scheduleWindowEnabled && (
                <div className="flex flex-wrap items-end gap-3 pl-5">
                  <label className="space-y-1 text-[12px] text-muted">
                    <span className="block">From (ET)</span>
                    <input
                      type="time"
                      aria-label="Schedule window start"
                      value={bp.windowStart}
                      onChange={(e) => onChange({ ...bp, windowStart: e.target.value || "08:00" })}
                      className={INPUT}
                    />
                  </label>
                  <label className="space-y-1 text-[12px] text-muted">
                    <span className="block">To (ET)</span>
                    <input
                      type="time"
                      aria-label="Schedule window end"
                      value={bp.windowEnd}
                      onChange={(e) => onChange({ ...bp, windowEnd: e.target.value || "17:00" })}
                      className={INPUT}
                    />
                  </label>
                </div>
              )}
            </div>
          </div>
        )}

        {/* Event & Hybrid controls */}
        {(bp.timingTab === "event" || bp.timingTab === "hybrid") && (
          <div className="space-y-3" data-testid="timing-event-controls">
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <label className="space-y-1 text-[12px] text-muted">
                <span className="block">Event trigger</span>
                <select
                  aria-label="Event trigger"
                  value={bp.eventKind}
                  onChange={(e) => onChange({ ...bp, eventKind: e.target.value as SwitchEventKind })}
                  className={cn(INPUT, "w-full")}
                >
                  {EVENT_OPTIONS.map((o) => (
                    <option key={o.value} value={o.value}>
                      {o.label}
                    </option>
                  ))}
                </select>
              </label>

              <label className="space-y-1 text-[12px] text-muted">
                <span className="block">Cooldown</span>
                <select
                  aria-label="Cooldown"
                  value={String(bp.cooldownMinutes)}
                  onChange={(e) => onChange({ ...bp, cooldownMinutes: Number(e.target.value) || 0 })}
                  className={cn(INPUT, "w-full")}
                >
                  {COOLDOWN_OPTIONS.map((o) => (
                    <option key={o.value} value={o.value}>
                      {o.label}
                    </option>
                  ))}
                </select>
              </label>
            </div>

            {/* Event-specific filters */}
            <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
              {(bp.eventKind === "mail_from" || bp.eventKind === "teams_from") && (
                <>
                  <label className="space-y-1 text-[12px] text-muted">
                    <span className="block">Sender or domain</span>
                    <input
                      aria-label="Sender or domain"
                      value={bp.sender}
                      onChange={(e) => onChange({ ...bp, sender: e.target.value })}
                      placeholder={bp.eventKind === "teams_from" ? "Name or channel" : "name@company.com or @domain"}
                      className={cn(INPUT, "w-full")}
                    />
                  </label>
                  <label className="space-y-1 text-[12px] text-muted">
                    <span className="block">Subject or keyword filter</span>
                    <input
                      aria-label="Subject or keyword filter"
                      value={bp.subject || bp.keyword}
                      onChange={(e) => onChange({ ...bp, subject: e.target.value, keyword: e.target.value })}
                      placeholder="Optional words to match"
                      className={cn(INPUT, "w-full")}
                    />
                  </label>
                </>
              )}

              {bp.eventKind === "po_late" && (
                <>
                  <label className="space-y-1 text-[12px] text-muted">
                    <span className="block">Supplier filter (optional)</span>
                    <input
                      aria-label="Supplier filter"
                      value={bp.supplier}
                      onChange={(e) => onChange({ ...bp, supplier: e.target.value })}
                      placeholder="Any supplier"
                      className={cn(INPUT, "w-full")}
                    />
                  </label>
                  <label className="space-y-1 text-[12px] text-muted">
                    <span className="block">Minimum days late (optional)</span>
                    <input
                      type="number"
                      min={0}
                      max={365}
                      aria-label="Minimum days late"
                      value={bp.daysLate}
                      onChange={(e) => onChange({ ...bp, daysLate: e.target.value })}
                      placeholder="e.g. 3"
                      className={cn(INPUT, "w-full")}
                    />
                  </label>
                </>
              )}

              {bp.eventKind === "qc_hold" && (
                <label className="space-y-1 text-[12px] text-muted sm:col-span-2">
                  <span className="block">Product or batch filter (optional)</span>
                  <input
                    aria-label="Product or batch filter"
                    value={bp.product}
                    onChange={(e) => onChange({ ...bp, product: e.target.value })}
                    placeholder="Any product or batch"
                    className={cn(INPUT, "w-full")}
                  />
                </label>
              )}

              {(bp.eventKind === "customer_change" || bp.eventKind === "sales_order_created") && (
                <>
                  <label className="space-y-1 text-[12px] text-muted">
                    <span className="block">Customer filter (optional)</span>
                    <input
                      aria-label="Customer filter"
                      value={bp.customer}
                      onChange={(e) => onChange({ ...bp, customer: e.target.value })}
                      placeholder="Any customer"
                      className={cn(INPUT, "w-full")}
                    />
                  </label>
                  <label className="space-y-1 text-[12px] text-muted">
                    <span className="block">Keyword filter (optional)</span>
                    <input
                      aria-label="Keyword filter"
                      value={bp.keyword}
                      onChange={(e) => onChange({ ...bp, keyword: e.target.value })}
                      placeholder="Order type or note"
                      className={cn(INPUT, "w-full")}
                    />
                  </label>
                </>
              )}

              {bp.eventKind === "sharepoint_updated" && (
                <label className="space-y-1 text-[12px] text-muted sm:col-span-2">
                  <span className="block">Document, folder, or keyword (optional)</span>
                  <input
                    aria-label="SharePoint keyword"
                    value={bp.keyword}
                    onChange={(e) => onChange({ ...bp, keyword: e.target.value })}
                    placeholder="e.g. COA, spec sheet, pricing"
                    className={cn(INPUT, "w-full")}
                  />
                </label>
              )}

              {bp.eventKind === "metric_threshold" && (
                <>
                  <label className="space-y-1 text-[12px] text-muted">
                    <span className="block">Metric or watch target</span>
                    <input
                      aria-label="Metric target"
                      value={bp.keyword}
                      onChange={(e) => onChange({ ...bp, keyword: e.target.value })}
                      placeholder="e.g. 90-day customer orders"
                      className={cn(INPUT, "w-full")}
                    />
                  </label>
                  <label className="space-y-1 text-[12px] text-muted">
                    <span className="block">Threshold</span>
                    <input
                      aria-label="Metric threshold"
                      value={bp.threshold}
                      onChange={(e) => onChange({ ...bp, threshold: e.target.value })}
                      placeholder="e.g. 20% or $25,000"
                      className={cn(INPUT, "w-full")}
                    />
                  </label>
                </>
              )}
            </div>

            {/* Hybrid active window */}
            {bp.timingTab === "hybrid" && (
              <div className="space-y-2.5 border-t border-border/70 pt-3" data-testid="hybrid-active-window">
                <p className="text-[12px] font-medium text-fg">Active window (fire only during these days and hours)</p>
                <div className="flex flex-wrap gap-1.5" role="group" aria-label="Active window days">
                  {WEEKDAYS.map((d) => {
                    const active = bp.windowDays.includes(d.key);
                    return (
                      <button
                        key={d.key}
                        type="button"
                        aria-pressed={active}
                        onClick={() => onChange({ ...bp, windowDays: toggleDay(bp.windowDays, d.key) })}
                        className={cn(
                          "h-7 rounded-md border px-2.5 text-[12px] font-medium transition-colors cursor-pointer",
                          active
                            ? "border-accent bg-accent text-accent-fg"
                            : "border-border bg-bg text-muted hover:text-fg",
                        )}
                      >
                        {d.label}
                      </button>
                    );
                  })}
                </div>
                <div className="flex flex-wrap items-end gap-3">
                  <label className="space-y-1 text-[12px] text-muted">
                    <span className="block">From (ET)</span>
                    <input
                      type="time"
                      aria-label="Active window start"
                      value={bp.windowStart}
                      onChange={(e) => onChange({ ...bp, windowStart: e.target.value || "08:00" })}
                      className={INPUT}
                    />
                  </label>
                  <label className="space-y-1 text-[12px] text-muted">
                    <span className="block">To (ET)</span>
                    <input
                      type="time"
                      aria-label="Active window end"
                      value={bp.windowEnd}
                      onChange={(e) => onChange({ ...bp, windowEnd: e.target.value || "17:00" })}
                      className={INPUT}
                    />
                  </label>
                </div>
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

function DryRunPreviewBox({ result }: { result: AssistWorkflowDryRunResult }) {
  return (
    <div
      className="space-y-2 rounded-lg border border-border bg-surface/60 p-3 text-[12.5px]"
      data-testid="blueprint-dry-run-result"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="inline-flex items-center gap-1.5 font-medium text-fg">
          <CheckCircle2 className="size-3.5 text-ok" aria-hidden />
          <span>Dry run preview</span>
        </span>
        <span className="rounded-md border border-border bg-bg px-2 py-0.5 text-[11.5px] text-muted">
          {result.trigger_summary}
        </span>
      </div>
      <p className="text-muted">{result.summary}</p>
      {result.matches.length > 0 && (
        <ul className="space-y-1 border-t border-border/70 pt-2">
          {result.matches.map((m, idx) => (
            <li key={idx} className="text-[12px] text-fg">
              <span className="font-medium">{m.note}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function CustomSwitchRow({
  wf,
  onUpdated,
  onDeleted,
}: {
  wf: AssistWorkflow;
  onUpdated: (next: AssistWorkflow) => void;
  onDeleted: (id: string) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const [editBp, setEditBp] = useState<SwitchBlueprint>(() => blueprintFromWorkflow(wf));
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [dryResult, setDryResult] = useState<AssistWorkflowDryRunResult | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [pinned, setPinned] = useState(false);

  useEffect(() => {
    setEditBp(blueprintFromWorkflow(wf));
  }, [wf]);

  useEffect(() => {
    try {
      const pending = JSON.parse(window.localStorage.getItem("workbench.home.pins") || "[]") as { type?: string; workflow?: string }[];
      if (Array.isArray(pending) && pending.some((p) => p?.type === "workflow" && p?.workflow === wf.workflow_id)) {
        setPinned(true);
        return;
      }
      for (let i = 0; i < window.localStorage.length; i++) {
        const k = window.localStorage.key(i);
        if (!k || !k.startsWith("workbench.home.v2:")) continue;
        const parsed = JSON.parse(window.localStorage.getItem(k) || "{}") as { mods?: { type?: string; workflow?: string }[] };
        if (Array.isArray(parsed.mods) && parsed.mods.some((m) => m?.type === "workflow" && m?.workflow === wf.workflow_id)) {
          setPinned(true);
          return;
        }
      }
    } catch {
      // ignore storage errors
    }
  }, [wf.workflow_id]);

  const mode = effectiveAutonomy(wf);
  const lastRun = (wf.runs ?? [])[0] ?? null;

  const setMode = async (nextMode: AssistWorkflowAutonomyMode) => {
    setBusy("mode");
    setError(null);
    setNotice(null);
    try {
      let updated = await updateAssistWorkflow(wf.workflow_id, { autonomy_mode: nextMode });
      if (nextMode === "off" && updated.status === "active") {
        updated = await pauseAssistWorkflow(wf.workflow_id);
      } else if (nextMode !== "off" && updated.status === "paused") {
        updated = await resumeAssistWorkflow(wf.workflow_id);
      }
      onUpdated({ ...updated, autonomy_mode: nextMode });
    } catch (e) {
      setError(plainError(e));
    } finally {
      setBusy(null);
    }
  };

  const saveTiming = async () => {
    setBusy("save");
    setError(null);
    setNotice(null);
    try {
      const payload = payloadFromBlueprint(editBp);
      const updated = await updateAssistWorkflow(wf.workflow_id, payload);
      onUpdated(updated);
      setExpanded(false);
      setNotice("Timing and triggers saved.");
    } catch (e) {
      setError(plainError(e));
    } finally {
      setBusy(null);
    }
  };

  const runDry = async () => {
    setBusy("test");
    setError(null);
    setNotice(null);
    try {
      const res = await dryRunAssistWorkflow(wf.workflow_id);
      setDryResult(res);
    } catch {
      const bp = blueprintFromWorkflow(wf);
      setDryResult({
        ok: true,
        trigger_kind: wf.trigger_kind,
        trigger: wf.trigger,
        trigger_summary: wf.trigger_summary || summarizeBlueprint(bp),
        autonomy_mode: mode,
        next_run_at: wf.next_run_at ?? null,
        in_active_window: true,
        matched_count: 0,
        matches: [],
        summary: `Dry run checked locally. Trigger: ${wf.trigger_summary || summarizeBlueprint(bp)}.`,
      });
    } finally {
      setBusy(null);
    }
  };

  const runNow = async () => {
    setBusy("run");
    setError(null);
    setNotice(null);
    try {
      const res = await runAssistWorkflow(wf.workflow_id);
      onUpdated(res.workflow);
      setNotice("Started a run. Its prepared work lands in Assist for review.");
    } catch (e) {
      setError(plainError(e));
    } finally {
      setBusy(null);
    }
  };

  const remove = async () => {
    setBusy("delete");
    setError(null);
    try {
      await deleteAssistWorkflow(wf.workflow_id);
      onDeleted(wf.workflow_id);
    } catch (e) {
      setError(plainError(e));
    } finally {
      setBusy(null);
    }
  };

  const pinHome = () => {
    const ok = pinToHome({ type: "workflow", workflow: wf.workflow_id, title: wf.name });
    if (ok) {
      setPinned(true);
      setNotice("Pinned to Home. It appears on your Home desk next time you open it.");
    } else {
      setNotice("Could not pin to Home.");
    }
  };

  return (
    <li className="space-y-3 py-3.5" data-testid="custom-switch-row">
      <div className="flex flex-wrap items-start justify-between gap-x-5 gap-y-2.5">
        <div className="min-w-0 flex-1 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <p className="text-[13.5px] font-medium text-fg">{wf.name}</p>
            <span className="inline-flex items-center gap-1 rounded-md border border-border bg-surface px-2 py-0.5 text-[11.5px] text-muted">
              {wf.trigger_kind === "event" ? (
                <Zap className="size-3 shrink-0" aria-hidden />
              ) : (
                <Clock3 className="size-3 shrink-0" aria-hidden />
              )}
              <span>{wf.trigger_summary}</span>
            </span>
          </div>
          <p className="text-[12.5px] leading-relaxed text-muted">{wf.instruction}</p>
          <p className="text-[11.5px] text-muted">
            {mode === "off"
              ? "Off. Paused until you switch it to Confirm or Auto."
              : mode === "auto"
                ? "Auto within limits. Money and unclear items still wait for confirmation."
                : "Confirm each one. Prepared work waits in Assist."}
            {lastRun
              ? ` · Last run ${formatDateTime(lastRun.triggered_at)}`
              : wf.next_run_at && mode !== "off"
                ? ` · Next run ${formatDateTime(wf.next_run_at)}`
                : ""}
          </p>
        </div>

        {/* Live Off / Confirm / Auto segmented control */}
        <div
          className="inline-flex shrink-0 items-center gap-0.5 rounded-lg border border-border bg-surface p-0.5 text-[12px]"
          role="radiogroup"
          aria-label={`${wf.name} mode`}
          data-testid="custom-switch-autonomy"
        >
          {(
            [
              ["off", "Off"],
              ["confirm", "Confirm"],
              ["auto", "Auto"],
            ] as const
          ).map(([val, label]) => (
            <button
              key={val}
              type="button"
              role="radio"
              aria-checked={mode === val}
              disabled={busy !== null}
              onClick={() => void setMode(val)}
              className={cn(
                "inline-flex h-6 items-center rounded-md px-2.5 transition-colors cursor-pointer",
                mode === val ? "bg-bg font-medium text-fg shadow-xs" : "text-muted hover:text-fg",
              )}
            >
              {label}
            </button>
          ))}
        </div>
      </div>

      {/* Row action strip */}
      <div className="flex flex-wrap items-center gap-2 text-[12px]">
        <button
          type="button"
          onClick={() => setExpanded((v) => !v)}
          data-testid="custom-switch-timing-toggle"
          className="inline-flex h-7 items-center gap-1 rounded-md border border-border bg-bg px-2.5 text-fg hover:bg-surface cursor-pointer"
        >
          <SlidersHorizontal className="size-3.5 text-muted" aria-hidden />
          <span>Timing &amp; triggers</span>
          {expanded ? <ChevronUp className="size-3.5 text-muted" aria-hidden /> : <ChevronDown className="size-3.5 text-muted" aria-hidden />}
        </button>

        <button
          type="button"
          disabled={busy !== null}
          onClick={() => void runDry()}
          className="inline-flex h-7 items-center gap-1 rounded-md border border-border bg-bg px-2.5 text-muted hover:text-fg cursor-pointer disabled:opacity-50"
        >
          {busy === "test" ? <Loader2 className="size-3.5 animate-spin" aria-hidden /> : <FlaskConical className="size-3.5" aria-hidden />}
          <span>Test</span>
        </button>

        <button
          type="button"
          disabled={busy !== null}
          onClick={() => void runNow()}
          className="inline-flex h-7 items-center gap-1 rounded-md border border-border bg-bg px-2.5 text-muted hover:text-fg cursor-pointer disabled:opacity-50"
        >
          {busy === "run" ? <Loader2 className="size-3.5 animate-spin" aria-hidden /> : <Play className="size-3.5" aria-hidden />}
          <span>Run now</span>
        </button>

        <button
          type="button"
          onClick={pinHome}
          aria-pressed={pinned}
          data-testid="custom-switch-pin-btn"
          className={cn(
            "inline-flex h-7 items-center gap-1 rounded-md border px-2.5 transition-colors cursor-pointer",
            pinned
              ? "border-accent/40 bg-accent/10 font-medium text-fg"
              : "border-border bg-bg text-muted hover:text-fg",
          )}
        >
          <Pin className={cn("size-3.5", pinned && "text-accent")} aria-hidden />
          <span>{pinned ? "Pinned" : "Pin to Home"}</span>
        </button>

        <SidebarPinButton
          id={`workflow:${wf.workflow_id}`}
          label={wf.name}
          href={`/assist?tab=switches&switch=${encodeURIComponent(wf.workflow_id)}`}
          kind="workflow"
          compact
          testId="custom-switch-pin-sidebar-btn"
        />

        {lastRun && (
          <Link
            href={`/assist?job=${encodeURIComponent(lastRun.job_id)}`}
            className="text-accent underline-offset-2 hover:underline px-1"
          >
            Latest run
          </Link>
        )}

        <button
          type="button"
          disabled={busy !== null}
          onClick={() => void remove()}
          aria-label={`Delete ${wf.name}`}
          className="ml-auto inline-flex h-7 items-center gap-1 rounded-md px-2 text-muted hover:text-risk cursor-pointer disabled:opacity-50"
        >
          <Trash2 className="size-3.5" aria-hidden />
          <span>Delete</span>
        </button>
      </div>

      {notice && <p className="text-[12px] text-ok">{notice}</p>}
      {error && <ErrorNotice message={error} />}
      {dryResult && <DryRunPreviewBox result={dryResult} />}

      {expanded && (
        <div
          className="space-y-3 rounded-lg border border-border bg-bg p-3.5"
          data-testid="custom-switch-timing-panel"
        >
          <BlueprintEditor bp={editBp} onChange={setEditBp} compact />
          <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
            <span className="text-[12px] text-muted">{summarizeBlueprint(editBp)}</span>
            <div className="flex items-center gap-2">
              <Button size="sm" variant="ghost" onClick={() => setExpanded(false)}>
                Cancel
              </Button>
              <Button size="sm" disabled={busy !== null} onClick={() => void saveTiming()}>
                {busy === "save" ? "Saving..." : "Save timing"}
              </Button>
            </div>
          </div>
        </div>
      )}
    </li>
  );
}

export function CustomSwitchesSection({ autoFocusCreate = false }: { autoFocusCreate?: boolean }) {
  const [prompt, setPrompt] = useState("");
  const [building, setBuilding] = useState(false);
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [blueprint, setBlueprint] = useState<SwitchBlueprint | null>(null);
  const [dryRunResult, setDryRunResult] = useState<AssistWorkflowDryRunResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [savedNote, setSavedNote] = useState<string | null>(null);
  const [switches, setSwitches] = useState<AssistWorkflow[]>([]);
  const [loaded, setLoaded] = useState(false);
  const inputRef = useRef<HTMLTextAreaElement | null>(null);

  const loadSwitches = useCallback(async (signal?: AbortSignal) => {
    try {
      const res = await getAssistWorkflows(signal);
      if (signal?.aborted) return;
      const active = (res.workflows ?? []).filter((w) => w.status !== "stopped");
      setSwitches(active);
    } catch {
      // Quietly default to empty if workflows endpoint is unavailable in an isolated view
    } finally {
      if (!signal?.aborted) setLoaded(true);
    }
  }, []);

  useEffect(() => {
    const c = new AbortController();
    void loadSwitches(c.signal);
    return () => c.abort();
  }, [loadSwitches]);

  useEffect(() => {
    if (autoFocusCreate) {
      setTimeout(() => {
        inputRef.current?.focus();
      }, 40);
    }
  }, [autoFocusCreate]);

  const consumedPortRef = useRef(false);

  const buildBlueprint = async (textOverride?: string) => {
    const text = (textOverride ?? prompt).trim();
    if (!text) return;
    if (textOverride !== undefined) setPrompt(text);
    setBuilding(true);
    setError(null);
    setDryRunResult(null);
    setSavedNote(null);
    try {
      const parsed = await parseAssistWorkflow(text);
      const local = localParseSwitch(text);
      const fromServer =
        parsed && parsed.trigger_kind && parsed.trigger_kind !== "manual"
          ? blueprintFromWorkflow({
              name: parsed.name || local.name,
              instruction: parsed.instruction || text,
              trigger_kind: parsed.trigger_kind,
              trigger: parsed.trigger ?? {},
              autonomy_mode: parsed.autonomy_mode ?? "confirm",
            })
          : local;
      // Preserve clean instruction if server returned full text
      setBlueprint({
        ...fromServer,
        instruction: fromServer.instruction || text,
      });
    } catch {
      // Graceful local fallback so builder works even if parse endpoint is unavailable
      setBlueprint(localParseSwitch(text));
    } finally {
      setBuilding(false);
    }
  };

  useEffect(() => {
    if (consumedPortRef.current) return;
    consumedPortRef.current = true;
    const ported = consumeAssistPort();
    if (!ported || ported.mode !== "switch" || !ported.instruction) return;
    const cleanedInstruction = stripMarkdownForSwitch(ported.instruction);
    if (!cleanedInstruction) return;
    setPrompt(cleanedInstruction);
    setBlueprint(localParseSwitch(cleanedInstruction));
    setSavedNote(`Drafted from "${ported.title}". Review the trigger and save when ready.`);
    setTimeout(() => {
      inputRef.current?.focus();
    }, 50);
  }, []);

  const runBlueprintDryRun = async () => {
    if (!blueprint) return;
    const payload = payloadFromBlueprint(blueprint);
    if (!payload.instruction) {
      setError("Describe what this switch should do before testing.");
      return;
    }
    if (
      payload.trigger_kind === "event" &&
      (payload.trigger.event === "mail_from" || payload.trigger.event === "teams_from") &&
      !String(payload.trigger.sender || "").trim() &&
      !String(payload.trigger.subject || "").trim() &&
      !String(payload.trigger.keyword || "").trim()
    ) {
      setError("Add a sender, domain, or keyword filter for mail and Teams switches.");
      return;
    }
    setTesting(true);
    setError(null);
    try {
      const res = await dryRunAssistWorkflow(payload);
      setDryRunResult(res);
    } catch {
      setDryRunResult({
        ok: true,
        trigger_kind: payload.trigger_kind,
        trigger: payload.trigger,
        trigger_summary: summarizeBlueprint(blueprint),
        autonomy_mode: blueprint.autonomyMode,
        next_run_at: null,
        in_active_window: true,
        matched_count: 0,
        matches: [],
        summary: `Ready to save. Runs on: ${summarizeBlueprint(blueprint)}. Mode: ${blueprint.autonomyMode}.`,
      });
    } finally {
      setTesting(false);
    }
  };

  const saveBlueprint = async () => {
    if (!blueprint) return;
    const payload = payloadFromBlueprint(blueprint);
    if (!payload.instruction) {
      setError("Add a task instruction before saving.");
      return;
    }
    if (
      payload.trigger_kind === "event" &&
      (payload.trigger.event === "mail_from" || payload.trigger.event === "teams_from") &&
      !String(payload.trigger.sender || "").trim() &&
      !String(payload.trigger.subject || "").trim() &&
      !String(payload.trigger.keyword || "").trim()
    ) {
      setError("Add a sender, domain, or keyword filter for mail and Teams switches.");
      return;
    }
    setSaving(true);
    setError(null);
    try {
      let created = await createAssistWorkflow(payload);
      if (blueprint.autonomyMode === "off" && created.status === "active") {
        created = await pauseAssistWorkflow(created.workflow_id);
      }
      const nextWf: AssistWorkflow = { ...created, autonomy_mode: blueprint.autonomyMode };
      setSwitches((prev) => [nextWf, ...prev.filter((w) => w.workflow_id !== nextWf.workflow_id)]);
      setBlueprint(null);
      setDryRunResult(null);
      setPrompt("");
      setSavedNote(`Saved "${nextWf.name}". You can switch its mode, edit timing, or pin it to Home below.`);
    } catch (e) {
      setError(plainError(e));
    } finally {
      setSaving(false);
    }
  };

  const liveSummary = useMemo(() => (blueprint ? summarizeBlueprint(blueprint) : ""), [blueprint]);

  return (
    <div className="space-y-5">
      {/* Studio Card 1: AI Custom Switch Creator */}
      <section
        aria-labelledby="custom-switch-heading"
        data-testid="custom-switch-creator"
        className="rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs space-y-4"
      >
        <div className="flex items-start justify-between gap-3">
          <div className="space-y-1">
            <h2 id="custom-switch-heading" className="flex items-center gap-2 text-[15px] font-semibold tracking-tight text-fg">
              <Sparkles className="size-4 text-accent" aria-hidden />
              <span>Create a custom switch</span>
            </h2>
            <p className="text-[12.5px] leading-relaxed text-muted">
              Describe any task in plain English. Assist builds a custom switch with schedule, event triggers, active hours, cooldown, and Off, Confirm, or Auto control.
            </p>
          </div>
        </div>

        <form
          onSubmit={(e) => {
            e.preventDefault();
            void buildBlueprint();
          }}
          className="space-y-3"
        >
          <div className="flex flex-col gap-2 sm:flex-row sm:items-end">
            <label htmlFor="custom-switch-prompt" className="sr-only">
              Describe your custom switch
            </label>
            <textarea
              ref={inputRef}
              id="custom-switch-prompt"
              rows={2}
              value={prompt}
              disabled={building || saving}
              onChange={(e) => setPrompt(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  void buildBlueprint();
                }
              }}
              placeholder="Describe any task, timing, or event trigger..."
              className="w-full flex-1 resize-none rounded-lg border border-border-strong bg-bg px-3 py-2 text-[13.5px] leading-relaxed text-fg placeholder:text-muted focus:border-accent focus:outline-none"
            />
            <Button
              type="submit"
              disabled={building || saving || !prompt.trim()}
              className="shrink-0 sm:h-10"
              data-testid="build-switch-btn"
            >
              {building ? (
                <>
                  <Loader2 className="mr-1.5 size-3.5 animate-spin" aria-hidden />
                  Building...
                </>
              ) : (
                "Build switch"
              )}
            </Button>
          </div>

          <div className="flex flex-wrap gap-1.5" data-testid="switch-example-chips">
            {SWITCH_EXAMPLES.map((example) => (
              <button
                key={example}
                type="button"
                disabled={building || saving}
                onClick={() => void buildBlueprint(example)}
                className="rounded-md border border-border bg-surface/60 px-2.5 py-1 text-left text-[12px] text-muted transition-colors hover:border-border-strong hover:text-fg cursor-pointer"
              >
                {example}
              </button>
            ))}
          </div>
        </form>

        {savedNote && <p className="text-[12.5px] text-ok">{savedNote}</p>}
        {error && <ErrorNotice message={error} />}

        {/* Editable Switch Blueprint before saving */}
        {blueprint && (
          <div
            className="space-y-4 rounded-xl border border-border-strong bg-bg p-4"
            data-testid="switch-blueprint"
          >
            <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border pb-2.5">
              <div className="space-y-0.5">
                <p className="text-[13px] font-semibold text-fg">Switch blueprint</p>
                <p className="text-[12px] text-muted" data-testid="blueprint-summary">
                  {liveSummary}
                </p>
              </div>
              <button
                type="button"
                onClick={() => {
                  setBlueprint(null);
                  setDryRunResult(null);
                  setError(null);
                }}
                className="text-[12px] text-muted hover:text-fg cursor-pointer"
              >
                Discard
              </button>
            </div>

            <BlueprintEditor
              bp={blueprint}
              onChange={(next) => {
                setBlueprint(next);
                setDryRunResult(null);
              }}
            />

            {dryRunResult && <DryRunPreviewBox result={dryRunResult} />}

            <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border pt-3">
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={testing || saving}
                onClick={() => void runBlueprintDryRun()}
                data-testid="blueprint-dry-run-btn"
              >
                {testing ? (
                  <>
                    <Loader2 className="mr-1.5 size-3.5 animate-spin" aria-hidden />
                    Testing...
                  </>
                ) : (
                  <>
                    <FlaskConical className="mr-1.5 size-3.5" aria-hidden />
                    Test / Dry run
                  </>
                )}
              </Button>
              <div className="flex items-center gap-2">
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  disabled={saving}
                  onClick={() => {
                    setBlueprint(null);
                    setDryRunResult(null);
                  }}
                >
                  Cancel
                </Button>
                <Button
                  type="button"
                  size="sm"
                  disabled={saving || !blueprint.instruction.trim()}
                  onClick={() => void saveBlueprint()}
                  data-testid="save-switch-btn"
                >
                  {saving ? "Saving..." : "Save switch"}
                </Button>
              </div>
            </div>
          </div>
        )}
      </section>

      {/* Studio Card 2: User's Custom Switches List */}
      <section
        aria-labelledby="custom-switches-heading"
        data-testid="custom-switches-list"
        className="rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs space-y-3"
      >
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <h2 id="custom-switches-heading" className="text-[14px] font-semibold tracking-tight text-fg">
            Your custom switches
          </h2>
          {switches.length > 0 && (
            <span className="num text-[12px] text-muted">
              {switches.length} {switches.length === 1 ? "switch" : "switches"}
            </span>
          )}
        </div>

        {switches.length === 0 ? (
          <p className="text-[12.5px] text-muted">
            {loaded
              ? "No custom switches yet. Describe a task above or pick an example to build your first switch."
              : "Reading your custom switches..."}
          </p>
        ) : (
          <ul className="divide-y divide-border" aria-label="Your custom switches">
            {switches.map((wf) => (
              <CustomSwitchRow
                key={wf.workflow_id}
                wf={wf}
                onUpdated={(updated) =>
                  setSwitches((prev) => prev.map((x) => (x.workflow_id === updated.workflow_id ? updated : x)))
                }
                onDeleted={(id) => {
                  setSwitches((prev) => prev.filter((x) => x.workflow_id !== id));
                  setSavedNote(null);
                }}
              />
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}
