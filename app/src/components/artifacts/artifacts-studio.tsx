"use client";

import {
  ArrowUpRight,
  BarChart3,
  FileCode2,
  FileSpreadsheet,
  FileText,
  FolderPlus,
  FolderUp,
  LayoutGrid,
  List,
  Pin,
  PinOff,
  Presentation,
  Search,
  Sparkles,
  Workflow,
  X,
} from "@/lib/icons";
import dynamic from "next/dynamic";
import Link from "next/link";
import { GlassSelect, SlideSeg, Switch } from "@/app/(w)/glass";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { cleanChatTitle } from "@/lib/chat-format";
import { FormFill } from "@/components/autopilot/form-fill";
import { Button } from "@/components/ui/button";
import { LoadProblem } from "@/components/ui/notice";
import { SafeBoundary } from "@/components/ui/safe-boundary";
import { Toolbar } from "@/components/ui/toolbar";
import {
  getAskChats,
  getAssistJobs,
  getInsights,
  getSharePointFolders,
  peekAskChats,
  peekFresh,
  peekSessionFresh,
  type AssistJob,
  type SharePointFolderInfo,
} from "@/lib/api";
import { cn } from "@/lib/cn";
import { documentPortPayload, portToAsk } from "@/lib/ask-port";
import { plainError } from "@/lib/errors";
import { formatDate } from "@/lib/format";
import { hoverPrefetchProps } from "@/lib/prefetch";
import type { AskChat, InsightInfo, InsightList } from "@/lib/types";
import { BrandSettingsTab, TemplatesSkillsStudio } from "@/components/templates/templates-skills-studio";
import type { TemplateCategoryFilter } from "@/components/templates/studio-types";
import { DeliverableArtwork } from "./deliverable-artwork";

export type ArtifactsPageTab = "deliverables" | "templates" | "brand";

function readTabFromLocation(): { tab: ArtifactsPageTab; templateCategory: TemplateCategoryFilter } {
  if (typeof window === "undefined") return { tab: "deliverables", templateCategory: "all" };
  try {
    const params = new URLSearchParams(window.location.search);
    const rawTab = (params.get("tab") ?? "").trim().toLowerCase();
    const rawHash = window.location.hash.replace(/^#/, "").trim().toLowerCase();
    const token = rawTab || rawHash;
    if (token === "brand" || token === "logo" || token === "brand-kit") {
      return { tab: "brand", templateCategory: "all" };
    }
    if (token === "skills") {
      return { tab: "templates", templateCategory: "skills" };
    }
    if (token === "templates" || token === "templates-skills") {
      return { tab: "templates", templateCategory: "all" };
    }
  } catch {
    // ignore malformed URL
  }
  return { tab: "deliverables", templateCategory: "all" };
}

import { fastLazy } from "@/lib/fast-lazy";
const SharePointUploadPopover = fastLazy(() =>
  import("./sharepoint-upload-popover").then((m) => m.SharePointUploadPopover),
);
const loadSharePointUploadPopover = () => SharePointUploadPopover.preload();

export type ArtifactFormatFilter = "all" | "Sheet" | "Doc" | "Slides" | "Chart" | "Workflow";
export type ArtifactViewMode = "grid" | "list";
export type ArtifactBadgeType = "Doc" | "Slides" | "Sheet" | "Chart" | "Workflow";
export type StudioFormatId = "sheets" | "docs" | "slides" | "charts" | "custom";
export type PetraDomain = "Finance" | "Purchasing" | "Operations" | "Quality" | "Sales";

export interface StudioFormatOption {
  id: StudioFormatId;
  title: string;
  extension: string;
  label: string;
  shortLabel: string;
  subtitle: string;
  badgeType: ArtifactBadgeType;
  defaultDomain: PetraDomain;
  promptPrefix: string;
  placeholder: string;
}

export interface GalleryArtifact {
  id: string;
  title: string;
  subtitle: string;
  subtitleParts: string[];
  type: ArtifactBadgeType;
  date: string | null;
  href: string;
  openLabel: string;
  sourceKind: "chat" | "chart" | "assist";
  domain?: PetraDomain;
  pinned?: boolean;
}

export interface SharePointOption {
  enabled: boolean;
  folder: string;
  createIfMissing?: boolean;
}

export const PETRA_DOMAINS: readonly PetraDomain[] = [
  "Operations",
  "Purchasing",
  "Finance",
  "Quality",
  "Sales",
] as const;

export const PAGE_SIZE = 12;
export const PINNED_IDS_KEY = "plx.artifacts.pinned-ids.v1";

const FALLBACK_SHAREPOINT_FOLDERS: SharePointFolderInfo[] = [
  { path: "Shared Documents/Operations", label: "Operations", drive_id: "", parent_id: "", site: "Company Library", file_count: 0, source: "default" },
  { path: "Shared Documents/Finance", label: "Finance", drive_id: "", parent_id: "", site: "Company Library", file_count: 0, source: "default" },
  { path: "Shared Documents/Purchasing", label: "Purchasing", drive_id: "", parent_id: "", site: "Company Library", file_count: 0, source: "default" },
  { path: "Shared Documents/Quality", label: "Quality", drive_id: "", parent_id: "", site: "Company Library", file_count: 0, source: "default" },
  { path: "Shared Documents/Sales", label: "Sales", drive_id: "", parent_id: "", site: "Company Library", file_count: 0, source: "default" },
];

export const STUDIO_FORMATS: readonly StudioFormatOption[] = [
  {
    id: "sheets",
    title: "Excel Workbook",
    extension: ".xlsx",
    label: "Excel (.xlsx)",
    shortLabel: "Excel",
    subtitle: "Financial model, tracker, or variance workbook with formulas",
    badgeType: "Sheet",
    defaultDomain: "Purchasing",
    promptPrefix: "Build an Excel spreadsheet (.xlsx) with formulas for ",
    placeholder: "Open PO landed cost tracker by supplier with variance formulas",
  },
  {
    id: "docs",
    title: "Word Brief / SOP",
    extension: ".docx",
    label: "Word (.docx)",
    shortLabel: "Word",
    subtitle: "Executive brief, supplier memo, or structured SOP",
    badgeType: "Doc",
    defaultDomain: "Quality",
    promptPrefix: "Create a formatted Word document (.docx) for ",
    placeholder: "Q4 supplier quality brief covering late deliveries and QC holds",
  },
  {
    id: "slides",
    title: "Slide Deck",
    extension: ".pptx",
    label: "Slides (.pptx)",
    shortLabel: "Slides",
    subtitle: "16:9 executive deck with KPI summary and takeaways",
    badgeType: "Slides",
    defaultDomain: "Operations",
    promptPrefix: "Create a PowerPoint presentation (.pptx) summarizing ",
    placeholder: "Monthly operations review deck with top late POs and margin trend",
  },
  {
    id: "charts",
    title: "Live Chart",
    extension: "Chart",
    label: "Chart",
    shortLabel: "Chart",
    subtitle: "Interactive trend breakdown from live company records",
    badgeType: "Chart",
    defaultDomain: "Finance",
    promptPrefix: "Create an interactive chart and breakdown of ",
    placeholder: "Late purchase orders by supplier over the last 90 days",
  },
  {
    id: "custom",
    title: "PO & Quotes",
    extension: ".docx",
    label: "PO / Quote",
    shortLabel: "PO / Quote",
    subtitle: "Commercial quote, PO draft, CSV export, or any custom file",
    badgeType: "Doc",
    defaultDomain: "Sales",
    promptPrefix: "Create a structured deliverable for ",
    placeholder: "Customer quote with SKU quantities, unit pricing, lead times, and delivery terms",
  },
] as const;

const STARTER_PROMPTS: readonly { label: string; format: StudioFormatId; domain: PetraDomain; prompt: string }[] = [
  {
    label: "Open PO landed cost tracker (.xlsx)",
    format: "sheets",
    domain: "Purchasing",
    prompt: "Open PO landed cost tracker grouped by supplier with unit cost, freight, and late-day flags",
  },
  {
    label: "Q4 supplier quality & QC hold brief (.docx)",
    format: "docs",
    domain: "Quality",
    prompt: "Supplier quality brief summarizing active QC holds, impacted batches, and corrective actions",
  },
  {
    label: "Monthly operations review deck (.pptx)",
    format: "slides",
    domain: "Operations",
    prompt: "Monthly operations review deck covering on-time delivery, open backlog, and key escalations",
  },
  {
    label: "Customer quote or purchase order draft",
    format: "custom",
    domain: "Sales",
    prompt: "Structured customer quote with SKU quantities, unit pricing, lead times, and delivery terms",
  },
];

const DELIVERABLE_CHAT_PATTERN =
  /\.(xlsx|docx|pptx|pdf|csv)\b|\b(workbook|spreadsheet|excel|powerpoint|slide\s*deck|slides|presentation|report|brief|memo|sop|purchase\s+order|po\s+draft|customer\s+quote|quote\s+for|tracker|chart|breakdown|export)\b/i;

const RAW_TEST_PROMPT_PATTERN =
  /^(?:send\s+(?:a\s+one-line|an?)\s+(?:test\s+)?email\b|one\s+short\s+two-line\s+email\b|smoke\s+test|canary\s+test|test\s+prompt)\b|\btest\s+email\s+to\s+\S+@\S+/i;

const NON_DELIVERABLE_CHAT_PATTERN =
  /^about\s+the\s+insights?\s+chart\b/i;

/** Returns true only when an Ask conversation title indicates a real generated deliverable/file/chart. */
export function isDeliverableChat(chat: Pick<AskChat, "title">): boolean {
  const title = (chat.title ?? "").trim();
  if (!title) return false;
  if (RAW_TEST_PROMPT_PATTERN.test(title)) return false;
  if (NON_DELIVERABLE_CHAT_PATTERN.test(title)) return false;
  return DELIVERABLE_CHAT_PATTERN.test(title);
}

export function inferChatArtifactType(title: string): ArtifactBadgeType {
  const lower = title.toLowerCase();
  if (/\b(pptx|slides?|deck|presentation)\b/.test(lower)) return "Slides";
  if (/\b(xlsx|excel|sheet|spreadsheet|tracker|model|margin|landed cost|workbook|csv)\b/.test(lower)) return "Sheet";
  if (/\b(chart|graph|trend|breakdown|plot|monthly revenue)\b/.test(lower)) return "Chart";
  if (/\b(workflow|schedule|recurring|assist)\b/.test(lower)) return "Workflow";
  return "Doc";
}

export function buildCreationPrompt(
  format: Pick<StudioFormatOption, "promptPrefix" | "placeholder">,
  description: string,
  domain: PetraDomain,
  sharepoint?: SharePointOption,
): string {
  const clean = description.trim() || format.placeholder;
  const base = `${format.promptPrefix}${clean} (${domain} team)`;
  if (sharepoint?.enabled) {
    const folder = sharepoint.folder.trim() || `Shared Documents/${domain}`;
    const createClause =
      sharepoint.createIfMissing === false
        ? ""
        : " (create the folder first if it does not exist)";
    return `${base}. Prepare a SharePoint upload draft for folder "${folder}"${createClause}.`;
  }
  return base;
}

function stripDanglingDelimiters(text: string): string {
  let out = text.trim();
  const quoteCount = (out.match(/"/g) ?? []).length;
  if (quoteCount % 2 === 1) {
    out = out.replace(/\s*\(\s*"[^"]*$/, "").replace(/"[^"]*$/, "").trim() || out.replace(/"/g, "").trim();
  }
  const openParens = (out.match(/\(/g) ?? []).length;
  const closeParens = (out.match(/\)/g) ?? []).length;
  if (openParens > closeParens) {
    out = out.replace(/\s*\([^()]*$/, "").trim() || out.replace(/\(/g, "").trim();
  }
  return out.replace(/[,;:\-]+$/, "").trim();
}

function capDeliverableTitle(text: string, maxChars = 76): string {
  const clean = stripDanglingDelimiters(text);
  if (clean.length <= maxChars) return clean;
  // Prefer a clean first sentence when it fits comfortably in the card title
  const sent = clean.search(/[.!?]\s+/);
  if (sent >= 24 && sent <= maxChars) {
    return stripDanglingDelimiters(clean.slice(0, sent));
  }
  const slice = clean.slice(0, maxChars);
  const cut = slice.lastIndexOf(" ");
  let clipped = (cut >= 32 ? slice.slice(0, cut) : slice).replace(/["'“”.,;:\-?!]+$/, "").trim();
  clipped = stripDanglingDelimiters(clipped);
  // Trim trailing dangling prepositions/articles/bare record prefixes
  const words = clipped.split(/\s+/).filter(Boolean);
  while (
    words.length > 2 &&
    /^(?:for|on|of|with|to|about|from|by|in|at|the|a|an|and|or|po|so|lot|batch)$/i.test(words[words.length - 1])
  ) {
    words.pop();
  }
  return words.join(" ").replace(/[,;:\-]+$/, "").trim() || clipped;
}

/** Clean deliverable titles so raw questions ending in "?" or long Assist job summaries read as crisp card titles. */
export function formatDeliverableTitle(raw: string, keepQuestion = false): string {
  const collapsed = raw.replace(/\s+/g, " ").trim();
  if (!collapsed) return "Untitled deliverable";
  const base = keepQuestion ? collapsed : collapsed.replace(/\?+$/, "").trim() || collapsed;
  return capDeliverableTitle(base, 84);
}

const STUDIO_PROMPT_PREFIX_RE =
  /^(?:Build an Excel spreadsheet \(\.xlsx\) with formulas for |Create a formatted Word document \(\.docx\) for |Create a PowerPoint presentation \(\.pptx\) summarizing |Create an interactive chart and breakdown of |Create a structured deliverable for )/i;

const MEETING_BRIEF_PROMPT_RE =
  /^prepare\s+a\s+meeting\s+brief\s+for\s+["'“”]?([^"'“”\n]+?)["'“”]?(?:\s*\([^)]*\))?(?:\s+(?:with|covering|about|including|for)\b.*)?$/i;

const CHART_REF_PROMPT_RE =
  /^(?:for|about)\s+the\s+(?:insights?\s+)?chart\s+["'“”]([^"'“”]+)["'“”]/i;

const DANGLING_CLEAN_TAIL_RE =
  /\b(?:for|on|of|with|to|about|from|by|in|at|the|a|an|and|or|po|so|lot|batch|order|invoice)$/i;

/** Clean a deliverable Ask chat title without chopping mid-quote or mid-record-id; prefer explicit filenames when present. */
export function formatDeliverableChatTitle(raw: string, named: boolean): string {
  const collapsed = (raw || "").replace(/\s+/g, " ").trim();
  if (!collapsed) return "Untitled deliverable";
  if (named) {
    const base = collapsed.replace(/^["'“”]+|["'“”]+$/g, "").trim() || collapsed;
    return stripDanglingDelimiters(base);
  }
  // Meeting brief prompts ("Prepare a meeting brief for \"Acme\" with key context...") -> "Meeting Brief: Acme"
  const briefMatch = MEETING_BRIEF_PROMPT_RE.exec(collapsed);
  if (briefMatch) {
    const subject = stripDanglingDelimiters(briefMatch[1]).replace(/["'“”]/g, "").trim();
    if (subject) return capDeliverableTitle(`Meeting Brief: ${subject}`, 72);
  }
  // Chart follow-up prompts ("For the chart \"Late Sales Orders\"...") -> "Late Sales Orders"
  const chartMatch = CHART_REF_PROMPT_RE.exec(collapsed);
  if (chartMatch) {
    const chartName = chartMatch[1].trim();
    if (chartName) return capDeliverableTitle(chartName, 72);
  }
  // If an explicit filename (e.g. Q4_Margin_Review.xlsx) is embedded in a long prompt, surface it cleanly
  const fileMatch = /\b([A-Za-z0-9][A-Za-z0-9._-]{2,64}\.(?:xlsx|docx|pptx|pdf|csv))\b/i.exec(collapsed);
  if (fileMatch && collapsed.length > 60) {
    return fileMatch[1].trim();
  }
  // If the chat came from our creation studio prompt, strip boilerplate wrapper and keep clean full title
  if (STUDIO_PROMPT_PREFIX_RE.test(collapsed)) {
    let body = collapsed
      .replace(STUDIO_PROMPT_PREFIX_RE, "")
      .replace(/\.\s*Prepare a SharePoint upload draft.*$/i, "")
      .replace(/\s*\((?:Operations|Purchasing|Finance|Quality|Sales)\s+team\)\s*$/i, "")
      .replace(/^["'“”]+|["'“”]+$/g, "")
      .trim();
    if (body) {
      body = capDeliverableTitle(body, 84);
      return body.charAt(0).toUpperCase() + body.slice(1);
    }
  }
  const cleaned = stripDanglingDelimiters(cleanChatTitle(collapsed, false));
  // cleanChatTitle caps at 36 chars for the narrow sidebar; if that sliced off an identifier (e.g. "... on PO")
  // or left a dangling preposition (e.g. "... Brief for"), build a wider card-friendly title from the source text.
  if (DANGLING_CLEAN_TAIL_RE.test(cleaned) && collapsed.length > cleaned.length) {
    const stripped = collapsed
      .replace(/^(?:what'?s|what\s+is)\s+(?:the\s+)?/i, "")
      .replace(/^(?:please\s+|can\s+you\s+|could\s+you\s+)/i, "")
      .replace(/\?+$/, "")
      .trim();
    const wider = capDeliverableTitle(stripped, 72);
    if (wider) return wider.charAt(0).toUpperCase() + wider.slice(1);
  }
  return cleaned;
}

function readPinnedIds(): Set<string> {
  if (typeof window === "undefined") return new Set();
  try {
    const raw = window.localStorage.getItem(PINNED_IDS_KEY);
    if (!raw) return new Set();
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? new Set(parsed.filter((v): v is string => typeof v === "string")) : new Set();
  } catch {
    return new Set();
  }
}

function writeLocalStorage(key: string, value: unknown): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(key, JSON.stringify(value));
  } catch {
    // storage quota or restricted browsing context
  }
}

function FormatIcon({ id, className }: { id: StudioFormatId; className?: string }) {
  switch (id) {
    case "docs":
      return <FileText className={className} strokeWidth={1.8} aria-hidden />;
    case "slides":
      return <Presentation className={className} strokeWidth={1.8} aria-hidden />;
    case "sheets":
      return <FileSpreadsheet className={className} strokeWidth={1.8} aria-hidden />;
    case "charts":
      return <BarChart3 className={className} strokeWidth={1.8} aria-hidden />;
    case "custom":
      return <FileCode2 className={className} strokeWidth={1.8} aria-hidden />;
  }
}

function ArtifactTypeIcon({ type, className }: { type: ArtifactBadgeType; className?: string }) {
  switch (type) {
    case "Doc":
      return <FileText className={className} strokeWidth={1.8} aria-hidden />;
    case "Slides":
      return <Presentation className={className} strokeWidth={1.8} aria-hidden />;
    case "Sheet":
      return <FileSpreadsheet className={className} strokeWidth={1.8} aria-hidden />;
    case "Chart":
      return <BarChart3 className={className} strokeWidth={1.8} aria-hidden />;
    case "Workflow":
      return <Workflow className={className} strokeWidth={1.8} aria-hidden />;
  }
}

/** Miniature geometric header preview strip for each deliverable card on the 3-column visual shelf. */
function DeliverableShelfPreview({ type }: { type: ArtifactBadgeType }) {
  switch (type) {
    case "Sheet":
      return (
        <svg viewBox="0 0 320 76" fill="none" className="h-full w-full" aria-hidden="true">
          <rect x="16" y="12" width="288" height="56" rx="4" fill="currentColor" fillOpacity="0.03" stroke="currentColor" strokeOpacity="0.10" />
          <rect x="16" y="12" width="288" height="14" rx="4" fill="currentColor" fillOpacity="0.06" />
          <line x1="16" y1="26" x2="304" y2="26" stroke="currentColor" strokeOpacity="0.10" />
          <line x1="16" y1="40" x2="304" y2="40" stroke="currentColor" strokeOpacity="0.06" />
          <line x1="16" y1="54" x2="304" y2="54" stroke="currentColor" strokeOpacity="0.06" />
          <line x1="112" y1="12" x2="112" y2="68" stroke="currentColor" strokeOpacity="0.07" />
          <line x1="184" y1="12" x2="184" y2="68" stroke="currentColor" strokeOpacity="0.07" />
          <line x1="248" y1="12" x2="248" y2="68" stroke="currentColor" strokeOpacity="0.07" />
          <rect x="26" y="17" width="44" height="4" rx="1.5" fill="currentColor" fillOpacity="0.32" />
          <rect x="122" y="17" width="34" height="4" rx="1.5" fill="currentColor" fillOpacity="0.24" />
          <rect x="194" y="17" width="38" height="4" rx="1.5" fill="currentColor" fillOpacity="0.24" />
          <rect x="26" y="31" width="60" height="3.5" rx="1.5" fill="currentColor" fillOpacity="0.22" />
          <rect x="122" y="31" width="40" height="3.5" rx="1.5" fill="currentColor" fillOpacity="0.16" />
          <rect x="26" y="45" width="52" height="3.5" rx="1.5" fill="currentColor" fillOpacity="0.18" />
          <rect x="194" y="45" width="36" height="3.5" rx="1.5" fill="currentColor" fillOpacity="0.16" />
          <rect x="249" y="54.5" width="54" height="13" fill="var(--ok)" fillOpacity="0.16" />
          <rect x="258" y="59" width="34" height="4" rx="1.5" fill="var(--ok)" fillOpacity="0.85" />
          <rect x="26" y="59" width="38" height="4" rx="1.5" fill="currentColor" fillOpacity="0.35" />
        </svg>
      );
    case "Slides":
      return (
        <svg viewBox="0 0 320 76" fill="none" className="h-full w-full" aria-hidden="true">
          <rect x="34" y="14" width="252" height="54" rx="4" fill="currentColor" fillOpacity="0.02" stroke="currentColor" strokeOpacity="0.07" />
          <rect x="24" y="10" width="272" height="56" rx="4" fill="currentColor" fillOpacity="0.035" stroke="currentColor" strokeOpacity="0.12" />
          <rect x="36" y="18" width="92" height="4.5" rx="1.5" fill="currentColor" fillOpacity="0.45" />
          <rect x="256" y="18" width="28" height="4" rx="1.5" fill="currentColor" fillOpacity="0.18" />
          <line x1="36" y1="28" x2="284" y2="28" stroke="currentColor" strokeOpacity="0.08" />
          <rect x="36" y="34" width="76" height="24" rx="3" fill="currentColor" fillOpacity="0.04" stroke="currentColor" strokeOpacity="0.08" />
          <rect x="44" y="41" width="28" height="3" rx="1.5" fill="currentColor" fillOpacity="0.22" />
          <rect x="44" y="48" width="44" height="5" rx="1.5" fill="var(--risk)" fillOpacity="0.75" />
          <rect x="120" y="34" width="76" height="24" rx="3" fill="currentColor" fillOpacity="0.04" stroke="currentColor" strokeOpacity="0.08" />
          <rect x="128" y="41" width="32" height="3" rx="1.5" fill="currentColor" fillOpacity="0.22" />
          <rect x="128" y="48" width="48" height="5" rx="1.5" fill="currentColor" fillOpacity="0.40" />
          <rect x="204" y="34" width="80" height="24" rx="3" fill="currentColor" fillOpacity="0.04" stroke="currentColor" strokeOpacity="0.08" />
          <rect x="212" y="47" width="10" height="7" rx="1" fill="currentColor" fillOpacity="0.20" />
          <rect x="226" y="43" width="10" height="11" rx="1" fill="currentColor" fillOpacity="0.28" />
          <rect x="240" y="39" width="10" height="15" rx="1" fill="var(--accent)" fillOpacity="0.75" />
          <rect x="254" y="42" width="10" height="12" rx="1" fill="currentColor" fillOpacity="0.25" />
        </svg>
      );
    case "Chart":
      return (
        <svg viewBox="0 0 320 76" fill="none" className="h-full w-full" aria-hidden="true">
          <line x1="20" y1="20" x2="300" y2="20" stroke="currentColor" strokeOpacity="0.06" strokeDasharray="2 3" />
          <line x1="20" y1="38" x2="300" y2="38" stroke="currentColor" strokeOpacity="0.06" strokeDasharray="2 3" />
          <line x1="20" y1="58" x2="300" y2="58" stroke="currentColor" strokeOpacity="0.12" />
          <rect x="34" y="42" width="22" height="16" rx="2" fill="currentColor" fillOpacity="0.14" />
          <rect x="70" y="34" width="22" height="24" rx="2" fill="currentColor" fillOpacity="0.18" />
          <rect x="106" y="38" width="22" height="20" rx="2" fill="currentColor" fillOpacity="0.18" />
          <rect x="142" y="28" width="22" height="30" rx="2" fill="currentColor" fillOpacity="0.24" />
          <rect x="178" y="24" width="22" height="34" rx="2" fill="var(--accent)" fillOpacity="0.55" />
          <rect x="214" y="18" width="22" height="40" rx="2" fill="var(--accent)" fillOpacity="0.80" />
          <rect x="250" y="22" width="22" height="36" rx="2" fill="var(--accent)" fillOpacity="0.65" />
          <path d="M 45 38 L 81 30 L 117 34 L 153 24 L 189 20 L 225 14 L 261 17" stroke="var(--ok)" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" />
          <circle cx="225" cy="14" r="2.6" fill="var(--ok)" />
        </svg>
      );
    case "Workflow":
      return (
        <svg viewBox="0 0 320 76" fill="none" className="h-full w-full" aria-hidden="true">
          <line x1="88" y1="38" x2="128" y2="38" stroke="currentColor" strokeOpacity="0.22" strokeWidth="1.2" />
          <line x1="192" y1="38" x2="232" y2="38" stroke="currentColor" strokeOpacity="0.22" strokeWidth="1.2" />
          <rect x="24" y="24" width="64" height="28" rx="4" fill="currentColor" fillOpacity="0.04" stroke="currentColor" strokeOpacity="0.14" />
          <rect x="34" y="33" width="32" height="3.5" rx="1.5" fill="currentColor" fillOpacity="0.35" />
          <rect x="34" y="40" width="44" height="3" rx="1.5" fill="currentColor" fillOpacity="0.18" />
          <rect x="128" y="24" width="64" height="28" rx="4" fill="var(--accent)" fillOpacity="0.10" stroke="var(--accent)" strokeOpacity="0.45" />
          <rect x="138" y="33" width="38" height="3.5" rx="1.5" fill="var(--accent)" fillOpacity="0.85" />
          <rect x="138" y="40" width="28" height="3" rx="1.5" fill="currentColor" fillOpacity="0.25" />
          <rect x="232" y="24" width="64" height="28" rx="4" fill="var(--ok)" fillOpacity="0.08" stroke="var(--ok)" strokeOpacity="0.38" />
          <rect x="242" y="33" width="36" height="3.5" rx="1.5" fill="var(--ok)" fillOpacity="0.85" />
          <rect x="242" y="40" width="40" height="3" rx="1.5" fill="currentColor" fillOpacity="0.22" />
        </svg>
      );
    case "Doc":
    default:
      return (
        <svg viewBox="0 0 320 76" fill="none" className="h-full w-full" aria-hidden="true">
          <rect x="36" y="10" width="248" height="58" rx="4" fill="currentColor" fillOpacity="0.03" stroke="currentColor" strokeOpacity="0.10" />
          <rect x="52" y="18" width="110" height="5" rx="1.5" fill="currentColor" fillOpacity="0.42" />
          <rect x="52" y="27" width="76" height="3" rx="1.5" fill="currentColor" fillOpacity="0.20" />
          <rect x="52" y="36" width="216" height="12" rx="2.5" fill="currentColor" fillOpacity="0.04" />
          <rect x="52" y="36" width="2.5" height="12" rx="1" fill="var(--accent)" fillOpacity="0.80" />
          <rect x="61" y="40.5" width="138" height="3" rx="1.5" fill="currentColor" fillOpacity="0.28" />
          <rect x="52" y="54" width="194" height="3" rx="1.5" fill="currentColor" fillOpacity="0.16" />
          <rect x="52" y="61" width="152" height="3" rx="1.5" fill="currentColor" fillOpacity="0.14" />
        </svg>
      );
  }
}

export function ArtifactsStudio({ intro }: { intro?: React.ReactNode } = {}) {
  const router = useRouter();
  const promptInputRef = useRef<HTMLTextAreaElement>(null);

  const cachedChats = peekAskChats?.()?.chats ?? null;
  const cachedCharts =
    (peekFresh?.<InsightList>("/api/insights") ?? peekSessionFresh?.<InsightList>("/api/insights"))?.items ?? null;
  const cachedJobs =
    (peekFresh?.<{ jobs?: AssistJob[] }>("/api/assist/jobs") ??
      peekSessionFresh?.<{ jobs?: AssistJob[] }>("/api/assist/jobs"))?.jobs ?? null;
  const cachedFolders = peekFresh?.<{ folders?: SharePointFolderInfo[] }>("/api/sharepoint/folders")?.folders;
  const hasCachedInitial = useRef(Boolean(cachedChats || cachedCharts || cachedJobs));

  const [formatFilter, setFormatFilter] = useState<ArtifactFormatFilter>("all");
  const [view, setView] = useState<ArtifactViewMode>("grid");
  const [query, setQuery] = useState("");
  const [includeAskThreads, setIncludeAskThreads] = useState(false);
  const [visibleLimit, setVisibleLimit] = useState(PAGE_SIZE);
  const [loading, setLoading] = useState(() => !hasCachedInitial.current);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [reloadRound, setReloadRound] = useState(0);

  const [chats, setChats] = useState<AskChat[]>(() => cachedChats ?? []);
  const [charts, setCharts] = useState<InsightInfo[]>(() => cachedCharts ?? []);
  const [jobs, setJobs] = useState<AssistJob[]>(() => cachedJobs ?? []);
  const [spFolders, setSpFolders] = useState<SharePointFolderInfo[]>(() =>
    Array.isArray(cachedFolders) && cachedFolders.length > 0 ? cachedFolders : FALLBACK_SHAREPOINT_FOLDERS,
  );
  const [pinnedIds, setPinnedIds] = useState<Set<string>>(() => new Set());
  const [uploadTarget, setUploadTarget] = useState<GalleryArtifact | null>(null);

  // Prompt-first studio composer state
  const [selectedFormatId, setSelectedFormatId] = useState<StudioFormatId>("sheets");
  const [promptText, setPromptText] = useState("");
  const [domain, setDomain] = useState<PetraDomain>("Operations");
  const [domainTouched, setDomainTouched] = useState(false);
  const [sharePointEnabled, setSharePointEnabled] = useState(false);
  const [sharePointFolder, setSharePointFolder] = useState("Shared Documents/Operations");
  const [sharePointCreateFolder, setSharePointCreateFolder] = useState(true);

  const selectedFormat = useMemo(
    () => STUDIO_FORMATS.find((f) => f.id === selectedFormatId) ?? STUDIO_FORMATS[0],
    [selectedFormatId],
  );

  const [activeTab, setActiveTab] = useState<ArtifactsPageTab>("deliverables");
  const [templateInitialCategory, setTemplateInitialCategory] =
    useState<TemplateCategoryFilter>("all");
  const syncedTabRef = useRef<ArtifactsPageTab | null>(null);
  const fetchedRoundRef = useRef<number | null>(null);

  useEffect(() => {
    const syncFromUrl = () => {
      const next = readTabFromLocation();
      syncedTabRef.current = next.tab;
      setActiveTab(next.tab);
      setTemplateInitialCategory(next.templateCategory);
    };
    syncFromUrl();
    window.addEventListener("popstate", syncFromUrl);
    window.addEventListener("hashchange", syncFromUrl);
    return () => {
      window.removeEventListener("popstate", syncFromUrl);
      window.removeEventListener("hashchange", syncFromUrl);
    };
  }, []);

  useEffect(() => {
    setPinnedIds(readPinnedIds());
  }, []);

  useEffect(() => {
    setVisibleLimit(PAGE_SIZE);
  }, [formatFilter, query, includeAskThreads]);

  useEffect(() => {
    const effectiveTab = syncedTabRef.current ?? readTabFromLocation().tab;
    if (effectiveTab !== "deliverables") return;
    if (fetchedRoundRef.current === reloadRound) return;
    const ctl = new AbortController();
    if (!hasCachedInitial.current || reloadRound > 0) setLoading(true);
    setLoadError(null);
    // Load SharePoint folders independently so a slow SharePoint discovery query never blocks
    // initial gallery paint / LCP.
    getSharePointFolders(ctl.signal)
      .then((spRes) => {
        if (!ctl.signal.aborted && Array.isArray(spRes?.folders) && spRes.folders.length > 0) {
          setSpFolders(spRes.folders);
        }
      })
      .catch(() => undefined);
    Promise.allSettled([
      getAskChats(undefined, ctl.signal),
      getInsights(ctl.signal),
      getAssistJobs(ctl.signal),
    ])
      .then(([chatsRes, insightsRes, jobsRes]) => {
        if (ctl.signal.aborted) return;
        fetchedRoundRef.current = reloadRound;
        const allFailed =
          chatsRes.status === "rejected" &&
          insightsRes.status === "rejected" &&
          jobsRes.status === "rejected";
        if (allFailed) {
          setLoadError(plainError(chatsRes.reason));
          return;
        }
        if (chatsRes.status === "fulfilled" && Array.isArray(chatsRes.value?.chats)) {
          setChats(chatsRes.value.chats);
        }
        if (insightsRes.status === "fulfilled" && Array.isArray(insightsRes.value?.items)) {
          setCharts(insightsRes.value.items);
        }
        if (jobsRes.status === "fulfilled" && Array.isArray(jobsRes.value?.jobs)) {
          setJobs(jobsRes.value.jobs);
        }
      })
      .finally(() => {
        if (!ctl.signal.aborted) setLoading(false);
      });
    return () => ctl.abort();
  }, [activeTab, reloadRound]);

  const togglePin = useCallback((id: string) => {
    setPinnedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      writeLocalStorage(PINNED_IDS_KEY, Array.from(next));
      return next;
    });
  }, []);

  const selectFormatCard = useCallback(
    (fmt: StudioFormatOption, focusComposer = false) => {
      setSelectedFormatId(fmt.id);
      if (!domainTouched) {
        setDomain(fmt.defaultDomain);
        if (sharePointFolder.startsWith("Shared Documents/")) {
          setSharePointFolder(`Shared Documents/${fmt.defaultDomain}`);
        }
      }
      if (focusComposer) {
        promptInputRef.current?.focus();
      }
    },
    [domainTouched, sharePointFolder],
  );

  const submitCreate = useCallback(
    (e: React.FormEvent) => {
      e.preventDefault();
      const raw = promptText.trim();
      if (!raw) {
        promptInputRef.current?.focus();
        return;
      }
      const prompt = buildCreationPrompt(
        selectedFormat,
        raw,
        domain,
        sharePointEnabled
          ? { enabled: true, folder: sharePointFolder, createIfMissing: sharePointCreateFolder }
          : undefined,
      );
      const href = `/ask?q=${encodeURIComponent(prompt)}`;
      setPromptText("");
      router.push(href);
    },
    [domain, promptText, router, selectedFormat, sharePointCreateFolder, sharePointEnabled, sharePointFolder],
  );

  const hiddenThreadCount = useMemo(
    () => chats.filter((c) => !isDeliverableChat(c)).length,
    [chats],
  );

  const allArtifacts = useMemo<GalleryArtifact[]>(() => {
    const items: GalleryArtifact[] = [];

    // 1. Saved/pinned Insights charts ONLY (never dump unsaved catalog templates)
    for (const info of charts) {
      if (!info.saved) continue;
      const id = `chart:${info.id}`;
      const rawTitle =
        (info as InsightInfo & { title?: string }).title ||
        info.page_title ||
        info.question ||
        info.about ||
        info.id;
      const title = formatDeliverableTitle(rawTitle);
      const subtitleParts =
        info.about && info.about !== rawTitle && info.about !== title
          ? [info.about]
          : info.group
            ? [info.group, "Saved chart"]
            : ["Saved chart"];
      items.push({
        id,
        title,
        subtitle: subtitleParts.join(" "),
        subtitleParts,
        type: "Chart",
        date: info.last_run || null,
        href: `/insights#insight-${encodeURIComponent(info.id)}`,
        openLabel: "Open chart",
        sourceKind: "chart",
        pinned: pinnedIds.has(id),
      });
    }

    // 2. Assist jobs ONLY if they produced real prepared deliverables/pieces (filter out internal test-email jobs)
    for (const job of jobs) {
      const preparedCount = (job.pieces ?? []).filter((p) => p.status === "prepared").length;
      if (preparedCount === 0) continue;
      const rawJobTitle = (job.summary || job.text || "").trim();
      if (RAW_TEST_PROMPT_PATTERN.test(rawJobTitle) || RAW_TEST_PROMPT_PATTERN.test((job.text || "").trim())) {
        continue;
      }
      const id = `assist:${job.job_id}`;
      const subtitleText = `${preparedCount} prepared ${preparedCount === 1 ? "deliverable" : "deliverables"}`;
      items.push({
        id,
        title: formatDeliverableTitle(rawJobTitle || "Assist deliverable"),
        subtitle: subtitleText,
        subtitleParts: [subtitleText],
        type: "Workflow",
        date: job.requested_at || null,
        href: `/assist?job=${encodeURIComponent(job.job_id)}`,
        openLabel: "Open in Assist",
        sourceKind: "assist",
        pinned: pinnedIds.has(id),
      });
    }

    // 3. Ask chats ONLY when they represent real files/reports/charts, unless user opts into all threads
    // Deduplicate repeated deliverable titles (e.g. multiple runs of the same memo prompt) keeping newest/pinned first.
    const sortedChats = [...chats].sort((a, b) => {
      if (Boolean(a.pinned) !== Boolean(b.pinned)) return a.pinned ? -1 : 1;
      const ta = a.last_at ? Date.parse(a.last_at) || 0 : 0;
      const tb = b.last_at ? Date.parse(b.last_at) || 0 : 0;
      return tb - ta;
    });
    const seenChatTitles = new Set<string>();
    for (const chat of sortedChats) {
      const isRealDeliverable = isDeliverableChat(chat);
      if (!isRealDeliverable && !includeAskThreads) continue;
      const id = `chat:${chat.conversation_id}`;
      const cleanTitle = formatDeliverableChatTitle(chat.title || "Untitled thread", Boolean(chat.named));
      const artType = inferChatArtifactType(chat.title || "");
      const dedupeKey = `${artType}\0${cleanTitle.toLowerCase().replace(/[^a-z0-9]+/g, " ").trim()}`;
      if (!includeAskThreads && !chat.pinned && !pinnedIds.has(id) && seenChatTitles.has(dedupeKey)) {
        continue;
      }
      seenChatTitles.add(dedupeKey);
      const qCount = typeof chat.questions === "number" && Number.isFinite(chat.questions) ? chat.questions : 1;
      const subtitleParts = [
        isRealDeliverable ? "Generated in Ask" : "Ask thread",
        `${qCount} ${qCount === 1 ? "turn" : "turns"}`,
      ];
      items.push({
        id,
        title: cleanTitle,
        subtitle: subtitleParts.join(" "),
        subtitleParts,
        type: artType,
        date: chat.last_at || null,
        href: `/ask?c=${encodeURIComponent(chat.conversation_id)}`,
        openLabel: "Open in Ask",
        sourceKind: "chat",
        pinned: Boolean(chat.pinned) || pinnedIds.has(id),
      });
    }

    return items.sort((a, b) => {
      if (Boolean(a.pinned) !== Boolean(b.pinned)) return a.pinned ? -1 : 1;
      const ta = a.date ? Date.parse(a.date) || 0 : 0;
      const tb = b.date ? Date.parse(b.date) || 0 : 0;
      return tb - ta;
    });
  }, [charts, chats, includeAskThreads, jobs, pinnedIds]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return allArtifacts.filter((item) => {
      if (formatFilter !== "all" && item.type !== formatFilter) return false;
      if (!q) return true;
      return (
        item.title.toLowerCase().includes(q) ||
        item.subtitle.toLowerCase().includes(q) ||
        item.type.toLowerCase().includes(q) ||
        (item.domain?.toLowerCase().includes(q) ?? false)
      );
    });
  }, [allArtifacts, formatFilter, query]);

  const [studioMode, setStudioMode] = useState<"create" | "form">("create");

  const switchPageTab = useCallback((next: ArtifactsPageTab) => {
    syncedTabRef.current = next;
    setActiveTab(next);
    if (next === "templates") {
      setTemplateInitialCategory("all");
    }
    if (typeof window !== "undefined") {
      try {
        const url = new URL(window.location.href);
        if (next === "deliverables") {
          url.searchParams.delete("tab");
        } else {
          url.searchParams.set("tab", next);
        }
        url.hash = "";
        window.history.replaceState(null, "", `${url.pathname}${url.search}`);
      } catch {
        // ignore restricted history environments
      }
    }
  }, []);

  const paged = useMemo(() => filtered.slice(0, visibleLimit), [filtered, visibleLimit]);
  const remaining = Math.max(0, filtered.length - paged.length);

  const formatFilters: { id: ArtifactFormatFilter; label: string }[] = [
    { id: "all", label: "All" },
    { id: "Sheet", label: "Sheets" },
    { id: "Doc", label: "Docs" },
    { id: "Slides", label: "Slides" },
    { id: "Chart", label: "Charts" },
    { id: "Workflow", label: "Workflows" },
  ];

  const pageTabs: readonly { id: ArtifactsPageTab; label: string }[] = [
    { id: "deliverables", label: "Deliverables" },
    { id: "templates", label: "Templates" },
    { id: "brand", label: "Brand & Logo" },
  ];

  return (
    <div className="wn flex min-h-0 flex-1 flex-col" data-testid="artifacts-studio">
      <Toolbar heading title="Deliverables" />
      {intro}

      {/* Minimal Enterprise Underline Tab Switcher */}
      <div className="border-b border-border">
        <div
          className="mx-auto flex w-full max-w-[1160px] items-center gap-6 px-4 sm:px-6 lg:px-8"
          role="tablist"
          aria-label="Deliverables workspace sections"
          data-testid="artifacts-page-tabs"
        >
          {pageTabs.map((tab) => {
            const active = activeTab === tab.id;
            return (
              <button
                key={tab.id}
                type="button"
                role="tab"
                aria-selected={active}
                data-testid={`artifacts-tab-${tab.id}`}
                onClick={() => switchPageTab(tab.id)}
                className={cn(
                  "relative -mb-px cursor-pointer py-3 text-[13.5px] transition-colors",
                  active
                    ? "font-medium text-fg after:absolute after:inset-x-0 after:bottom-0 after:h-[2px] after:bg-fg"
                    : "text-muted hover:text-fg",
                )}
              >
                {tab.label}
              </button>
            );
          })}
        </div>
      </div>

      <div className="mx-auto w-full max-w-[1160px] flex-1 space-y-7 px-4 py-6 sm:px-6 lg:px-8">
        {activeTab === "templates" ? (
          <SafeBoundary label="Templates & Skills">
            <TemplatesSkillsStudio initialCategory={templateInitialCategory} />
          </SafeBoundary>
        ) : activeTab === "brand" ? (
          <SafeBoundary label="Brand & Logo">
            <BrandSettingsTab />
          </SafeBoundary>
        ) : (
          <>
        {/* Editorial Visual Showcase + Prompt-First "Create a deliverable" Studio */}
        <section
          aria-labelledby="create-deliverable-heading"
          data-testid="create-deliverable-studio"
          className="card space-y-4 p-5 sm:p-6"
        >
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex flex-wrap items-baseline gap-3">
              <h2
                id="create-deliverable-heading"
                className="text-[18px] font-semibold tracking-[-0.02em] text-[var(--w-ink)]"
              >
                {studioMode === "form" ? "Fill a form" : "Create a deliverable"}
              </h2>
              <span className="text-[13px] text-[var(--w-ink-3)]">
                {studioMode === "form"
                  ? "Auto-fill a Word, Excel, or PDF form from a single verified record"
                  : "Pick a format or describe any custom workbook, brief, deck, quote, or export"}
              </span>
            </div>
            <SlideSeg
              small
              label="Studio mode"
              value={studioMode}
              onChange={setStudioMode}
              options={[
                ["create", "Create deliverable"],
                ["form", "Fill a form"],
              ] as const}
            />
          </div>

          {studioMode === "form" ? (
            <div
              className="plx-panel-animate rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs [&>section]:border-t-0 [&>section]:pt-0 [&_[data-testid='form-fill']>div:first-child]:hidden"
              data-testid="artifacts-form-fill-panel"
            >
              <SafeBoundary label="Fill a form">
                <FormFill />
              </SafeBoundary>
            </div>
          ) : (
            <>

          {/* 5 Bespoke Document Preview Cards */}
          <div
            role="radiogroup"
            aria-label="Deliverable format showcase"
            data-testid="deliverable-showcase"
            className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-5"
          >
            {STUDIO_FORMATS.map((fmt) => {
              const active = fmt.id === selectedFormatId;
              return (
                <button
                  key={fmt.id}
                  type="button"
                  role="radio"
                  aria-checked={active}
                  data-selected={active ? "true" : "false"}
                  data-testid={`showcase-card-${fmt.id}`}
                  onClick={() => selectFormatCard(fmt, true)}
                  className={cn(
                    "group relative flex cursor-pointer flex-col overflow-hidden rounded-xl border text-left transition-[border-color,background-color,box-shadow] duration-150",
                    "bg-bg text-fg",
                    active
                      ? "border-accent shadow-sm ring-1 ring-accent/30"
                      : "border-border/80 hover:border-border-strong hover:shadow-sm",
                  )}
                >
                  <div className="aspect-[220/124] w-full overflow-hidden border-b border-border/70 bg-bg-subtle p-1.5">
                    <div className="h-full w-full transition-opacity duration-200 group-hover:opacity-95">
                      <DeliverableArtwork id={fmt.id} active={active} />
                    </div>
                  </div>

                  <div className="flex flex-1 flex-col justify-between gap-1 px-3 py-2.5">
                    <div className="flex items-center justify-between gap-1.5">
                      <span className="truncate text-[13px] font-semibold tracking-[-0.01em] text-fg">
                        {fmt.title}
                      </span>
                      <span className="shrink-0 rounded bg-surface-2 px-1.5 py-0.5 font-mono text-[10px] font-medium text-muted">
                        {fmt.extension}
                      </span>
                    </div>
                    <p className="line-clamp-3 text-[12px] leading-[1.45] text-muted">
                      {fmt.subtitle}
                    </p>
                  </div>
                </button>
              );
            })}
          </div>

          {/* Sleek Elevated Studio Dock: 5 preview cards above own format selection */}
          <form
            onSubmit={submitCreate}
            data-testid="studio-composer-dock"
            className="rounded-xl border border-border/80 bg-surface p-4 shadow-sm transition-colors duration-150 focus-within:border-border-strong"
          >
            <label htmlFor="artifact-prompt-input" className="sr-only">
              Describe what you want to create
            </label>
            <textarea
              ref={promptInputRef}
              id="artifact-prompt-input"
              rows={3}
              value={promptText}
              onChange={(e) => setPromptText(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && (e.metaKey || e.ctrlKey) && promptText.trim()) {
                  e.preventDefault();
                  submitCreate(e);
                }
              }}
              placeholder={selectedFormat.placeholder}
              data-testid="artifact-prompt-input"
              className="w-full resize-none bg-transparent text-[14.5px] leading-[1.6] text-fg placeholder:text-faint focus:outline-none"
            />

            {/* Single Clean Bottom Toolbar: Active format indicator + Domain + SharePoint + Create */}
            <div className="mt-3 flex flex-wrap items-center justify-between gap-3 border-t border-border/70 pt-3">
              <div
                className="inline-flex items-center gap-2 text-[12.5px] text-muted"
                data-testid="studio-active-format"
              >
                <FormatIcon id={selectedFormat.id} className="size-3.5 text-fg" />
                <span className="font-medium text-fg">{selectedFormat.title}</span>
                <span className="font-mono text-[11px] text-faint">{selectedFormat.extension}</span>
              </div>

              <div className="flex flex-wrap items-center gap-2">
                <GlassSelect
                  label="Team domain"
                  testId="artifact-domain-select"
                  value={domain}
                  options={PETRA_DOMAINS.map((d) => [d, d] as const)}
                  onChange={(next) => {
                    setDomain(next);
                    setDomainTouched(true);
                    if (sharePointFolder.startsWith("Shared Documents/")) {
                      setSharePointFolder(`Shared Documents/${next}`);
                    }
                  }}
                />

                <label
                  data-testid="artifact-sharepoint-toggle"
                  className="inline-flex h-8 cursor-pointer items-center gap-2 rounded-lg px-2 text-[12px] font-medium text-muted hover:text-fg"
                >
                  <FolderUp className="size-3.5" aria-hidden />
                  <span>Save to SharePoint</span>
                  <Switch
                    checked={sharePointEnabled}
                    onCheckedChange={(next) => setSharePointEnabled(next)}
                    aria-label="Save to SharePoint"
                  />
                </label>

                <Button
                  type="submit"
                  variant="primary"
                  size="md"
                  disabled={!promptText.trim()}
                  data-testid="artifact-create-submit"
                >
                  <span>Create</span>
                  <ArrowUpRight className="size-3.5" aria-hidden />
                </Button>
              </div>
            </div>

            {sharePointEnabled && (
              <div className="mt-3 space-y-2.5 border-t border-border/70 pt-3 text-[12.5px]">
                <div className="flex flex-wrap items-center gap-2">
                  <label htmlFor="artifact-sp-folder" className="shrink-0 font-medium text-muted">
                    SharePoint folder
                  </label>
                  <input
                    id="artifact-sp-folder"
                    list="artifact-sp-folder-list"
                    type="text"
                    value={sharePointFolder}
                    onChange={(e) => setSharePointFolder(e.target.value)}
                    placeholder="Shared Documents/Operations"
                    data-testid="artifact-sharepoint-folder"
                    className="h-8 min-w-[220px] flex-1 rounded-md border border-border-strong bg-bg px-2.5 font-mono text-[12px] text-fg placeholder:text-faint focus:border-accent/60 focus:outline-none"
                  />
                  <datalist id="artifact-sp-folder-list">
                    {spFolders.map((f) => (
                      <option key={f.path} value={f.path} />
                    ))}
                  </datalist>
                  <label className="inline-flex cursor-pointer items-center gap-1.5 text-[12px] text-muted select-none hover:text-fg">
                    <input
                      type="checkbox"
                      checked={sharePointCreateFolder}
                      onChange={(e) => setSharePointCreateFolder(e.target.checked)}
                      data-testid="artifact-sharepoint-create-folder"
                      className="size-3.5 cursor-pointer rounded border-border-strong accent-[var(--accent)]"
                    />
                    <FolderPlus className="size-3.5" aria-hidden />
                    <span>Create if missing</span>
                  </label>
                </div>

                {spFolders.length > 0 && (
                  <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11.5px]" data-testid="artifact-sp-folder-chips">
                    <span className="text-faint">Known folders:</span>
                    {spFolders.slice(0, 6).map((f) => {
                      const active = f.path.toLowerCase() === sharePointFolder.trim().toLowerCase();
                      return (
                        <button
                          key={f.path}
                          type="button"
                          onClick={() => setSharePointFolder(f.path)}
                          className={cn(
                            "cursor-pointer font-mono text-[11.5px] underline-offset-4 transition-colors duration-150",
                            active
                              ? "font-medium text-fg underline"
                              : "text-muted hover:text-fg hover:underline",
                          )}
                        >
                          {f.path}
                        </button>
                      );
                    })}
                  </div>
                )}
              </div>
            )}
          </form>

          {/* Clean quick-start prompt bar on crisp studio card */}
          <div
            className="flex flex-wrap items-center gap-x-4 gap-y-1.5 rounded-[12px] border border-border/70 bg-bg/90 px-4 py-2.5 text-[12.5px] shadow-xs"
            data-testid="studio-starter-links"
          >
            <span className="text-[12px] font-medium text-faint">Quick start:</span>
            {STARTER_PROMPTS.map((starter) => (
              <button
                key={starter.label}
                type="button"
                onClick={() => {
                  setSelectedFormatId(starter.format);
                  setDomain(starter.domain);
                  setDomainTouched(true);
                  setPromptText(starter.prompt);
                  if (sharePointFolder.startsWith("Shared Documents/")) {
                    setSharePointFolder(`Shared Documents/${starter.domain}`);
                  }
                  promptInputRef.current?.focus();
                }}
                className="cursor-pointer text-left text-[12.5px] text-muted underline-offset-4 transition-colors duration-150 hover:text-fg hover:underline"
              >
                {starter.label}
              </button>
            ))}
          </div>
            </>
          )}
        </section>

        {/* Deliverables Gallery */}
        <section
          aria-labelledby="gallery-heading"
          data-testid="artifacts-gallery"
          className="card space-y-4 p-5 sm:p-6"
        >
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex flex-wrap items-baseline gap-2.5">
              <h2 id="gallery-heading" className="text-[15px] font-semibold tracking-[-0.01em] text-fg">
                Deliverables
              </h2>
              {!loading && (
                <span className="num text-[12px] text-faint" data-testid="artifacts-count">
                  Showing {paged.length} of {filtered.length} {filtered.length === 1 ? "item" : "items"}
                </span>
              )}
            </div>

            <div className="flex flex-wrap items-center gap-2">
              {hiddenThreadCount > 0 && (
                <label className="inline-flex cursor-pointer items-center gap-1.5 text-[12px] text-muted select-none hover:text-fg">
                  <input
                    type="checkbox"
                    checked={includeAskThreads}
                    onChange={(e) => setIncludeAskThreads(e.target.checked)}
                    data-testid="artifacts-include-threads"
                    className="size-3.5 cursor-pointer rounded border-border-strong accent-[var(--accent)]"
                  />
                  <span>Include Ask threads ({hiddenThreadCount})</span>
                </label>
              )}

              <div className="relative w-52 sm:w-60">
                <Search
                  className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-faint"
                  strokeWidth={2}
                  aria-hidden
                />
                <input
                  type="search"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  placeholder="Search deliverables"
                  aria-label="Search deliverables"
                  data-testid="artifacts-search"
                  className="h-8 w-full rounded-md border border-border bg-surface pr-7 pl-8 text-[12.5px] text-fg placeholder:text-faint focus:border-border-strong focus:outline-none"
                />
                {query && (
                  <button
                    type="button"
                    onClick={() => setQuery("")}
                    aria-label="Clear search"
                    className="absolute top-1/2 right-1.5 flex size-5 -translate-y-1/2 items-center justify-center rounded text-muted hover:bg-hover hover:text-fg cursor-pointer"
                  >
                    <X className="size-3.5" aria-hidden />
                  </button>
                )}
              </div>

              <div
                className="inline-flex items-center rounded-md border border-border bg-surface p-0.5"
                role="group"
                aria-label="View mode"
              >
                <button
                  type="button"
                  aria-pressed={view === "grid"}
                  aria-label="Grid view"
                  onClick={() => setView("grid")}
                  data-testid="artifacts-view-grid"
                  className={cn(
                    "inline-flex size-7 items-center justify-center rounded-sm transition-colors cursor-pointer",
                    view === "grid" ? "bg-surface-2 text-fg" : "text-muted hover:text-fg",
                  )}
                >
                  <LayoutGrid className="size-3.5" strokeWidth={2} aria-hidden />
                </button>
                <button
                  type="button"
                  aria-pressed={view === "list"}
                  aria-label="List view"
                  onClick={() => setView("list")}
                  data-testid="artifacts-view-list"
                  className={cn(
                    "inline-flex size-7 items-center justify-center rounded-sm transition-colors cursor-pointer",
                    view === "list" ? "bg-surface-2 text-fg" : "text-muted hover:text-fg",
                  )}
                >
                  <List className="size-3.5" strokeWidth={2} aria-hidden />
                </button>
              </div>
            </div>
          </div>

          {/* Glisse Liquid Glass format filter */}
          <div className="flex flex-wrap items-center justify-between gap-2" data-testid="artifacts-format-filter">
            <SlideSeg
              small
              label="Filter by format"
              value={formatFilter}
              onChange={setFormatFilter}
              options={formatFilters.map((f) => [f.id, f.label] as const)}
            />
          </div>

          {loadError && !loading && (
            <div className="mb-3" data-testid="artifacts-error">
              <LoadProblem message={loadError} onRetry={() => setReloadRound((n) => n + 1)} />
            </div>
          )}

          {loading ? (
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3" aria-busy="true" data-testid="artifacts-loading">
              {[0, 1, 2, 3, 4, 5].map((idx) => (
                <div key={idx} className="overflow-hidden rounded-xl border border-border/80 bg-surface">
                  <div className="h-[76px] border-b border-border/60 bg-bg-subtle p-3">
                    <div className="h-full w-full rounded bg-surface-2/60 skeleton-shimmer" />
                  </div>
                  <div className="space-y-2.5 p-4">
                    <div className="h-3 w-16 rounded bg-surface-2 skeleton-shimmer" />
                    <div className="h-4 w-3/4 rounded bg-surface-2 skeleton-shimmer" />
                    <div className="h-3 w-1/2 rounded bg-surface-2 skeleton-shimmer" />
                  </div>
                </div>
              ))}
            </div>
          ) : filtered.length === 0 ? (
            <div
              className="flex flex-col items-center justify-center rounded-[14px] border border-border/70 bg-bg/95 px-6 py-12 text-center shadow-xs"
              data-testid="artifacts-empty"
            >
              <Sparkles className="mb-2.5 size-4 text-muted" strokeWidth={1.8} aria-hidden />
              <p className="text-[14px] font-medium text-fg">
                {query.trim() ? `No deliverables match "${query.trim()}"` : "No deliverables saved here yet"}
              </p>
              <p className="mt-1 max-w-[44ch] text-[13px] text-muted">
                {query.trim() || formatFilter !== "all"
                  ? "Clear the search or switch format filters to browse everything available."
                  : "Pick a format card or describe an Excel tracker, Word brief, slide deck, or quote above to generate your first deliverable."}
              </p>
              {(query.trim() || formatFilter !== "all") && (
                <div className="mt-4">
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={() => {
                      setQuery("");
                      setFormatFilter("all");
                    }}
                  >
                    Clear filters
                  </Button>
                </div>
              )}
            </div>
          ) : view === "grid" ? (
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3" data-testid="artifacts-grid">
              {paged.map((item) => (
                <article
                  key={item.id}
                  data-testid="artifact-card"
                  className="group flex flex-col overflow-hidden rounded-[14px] border border-border/70 bg-bg/95 shadow-xs transition-[border-color,box-shadow,transform] duration-150 hover:border-border-strong hover:shadow-sm"
                >
                  {/* Visual Format Preview Header Strip */}
                  <div className="relative h-[76px] w-full overflow-hidden border-b border-border/70 bg-bg-subtle text-fg">
                    <DeliverableShelfPreview type={item.type} />
                    <button
                      type="button"
                      onClick={() => togglePin(item.id)}
                      aria-label={item.pinned ? `Unpin ${item.title}` : `Pin ${item.title}`}
                      title={item.pinned ? "Unpin" : "Pin"}
                      className={cn(
                        "absolute top-2 right-2 flex size-6 items-center justify-center rounded-md border border-transparent transition-colors duration-150 cursor-pointer",
                        item.pinned
                          ? "bg-surface/90 text-fg border-border/80 hover:bg-hover"
                          : "text-faint opacity-75 hover:bg-surface/80 hover:text-fg hover:opacity-100",
                      )}
                    >
                      {item.pinned ? <PinOff className="size-3.5" aria-hidden /> : <Pin className="size-3.5" aria-hidden />}
                    </button>
                  </div>

                  {/* Card Body + 1-Click SharePoint & Open Footer */}
                  <div className="flex flex-1 flex-col justify-between gap-3.5 p-4">
                    <div className="space-y-1.5">
                      <div className="flex items-center justify-between gap-2 text-[11.5px]">
                        <span className="inline-flex items-center gap-1.5 font-medium text-muted">
                          <ArtifactTypeIcon type={item.type} className="size-3.5 text-muted" />
                          <span>{item.type}</span>
                        </span>
                        <span className="num text-faint">
                          {item.date ? formatDate(item.date, { short: true }) : "Saved"}
                        </span>
                      </div>

                      <h3 className="line-clamp-2 text-[14.5px] leading-[1.38] font-semibold tracking-[-0.015em] text-fg">
                        {item.title}
                      </h3>

                      {item.subtitleParts.length > 0 && (
                        <p className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[12px] leading-[18px] text-muted">
                          {item.subtitleParts.map((part, idx) => (
                            <span key={`${part}-${idx}`} className="inline-flex items-center gap-2">
                              {idx > 0 && <span className="h-2.5 w-px bg-border-strong" aria-hidden />}
                              <span>{part}</span>
                            </span>
                          ))}
                        </p>
                      )}
                    </div>

                    <div className="flex items-center justify-between gap-2 border-t border-border/70 pt-2.5">
                      <button
                        type="button"
                        onClick={() => setUploadTarget(item)}
                        {...hoverPrefetchProps("artifacts:sp-popover", () => {
                          void loadSharePointUploadPopover();
                        })}
                        data-testid="artifact-save-sharepoint"
                        aria-label={`Save ${item.title} to SharePoint`}
                        title="Save to SharePoint"
                        className="inline-flex h-7 cursor-pointer items-center gap-1.5 rounded-md border border-border px-2.5 text-[12px] font-medium text-muted transition-colors duration-150 hover:border-border-strong hover:bg-surface-2 hover:text-fg"
                      >
                        <FolderUp className="size-3.5" aria-hidden />
                        <span>SharePoint</span>
                      </button>

                      <div className="flex items-center gap-1">
                        <Link
                          href="/ask?port=1"
                          onClick={() =>
                            portToAsk(
                              documentPortPayload({
                                title: item.title,
                                kind: item.type,
                                subtitle: item.subtitleParts.join(" · "),
                                backHref: "/artifacts",
                                excerpt: item.subtitleParts.join(" · ") || undefined,
                                metadata: [
                                  { label: "Format", value: item.type },
                                  ...(item.date ? [{ label: "Date", value: formatDate(item.date, { short: true }) }] : []),
                                ],
                              }),
                            )
                          }
                          data-testid="artifact-open-in-ask"
                          aria-label={`Ask about ${item.title}`}
                          title="Open in Ask"
                          className="inline-flex h-7 items-center gap-1 rounded-md px-2 text-[12px] font-medium text-muted transition-colors duration-150 hover:bg-surface-2 hover:text-fg"
                        >
                          <span>Ask</span>
                        </Link>
                        <Link
                          href={item.href}
                          aria-label={`${item.openLabel}: ${item.title}`}
                          className="inline-flex h-7 items-center gap-1 rounded-md px-2.5 text-[12px] font-medium text-fg transition-colors duration-150 hover:bg-surface-2"
                        >
                          <span>Open</span>
                          <ArrowUpRight className="size-3.5 text-muted" aria-hidden />
                        </Link>
                      </div>
                    </div>
                  </div>
                </article>
              ))}
            </div>
          ) : (
            <div
              className="plx-panel-animate divide-y divide-border overflow-hidden rounded-[14px] border border-border/70 bg-bg/95 shadow-xs"
              data-testid="artifacts-list"
            >
              {paged.map((item) => (
                <div
                  key={item.id}
                  data-testid="artifact-row"
                  className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-3 px-4 py-3 transition-colors duration-150 hover:bg-row-on sm:grid-cols-[minmax(0,1fr)_72px_auto] md:grid-cols-[minmax(0,1fr)_72px_72px_104px_28px_184px]"
                >
                  <div className="flex min-w-0 items-center gap-3">
                    <ArtifactTypeIcon type={item.type} className="size-4 shrink-0 text-muted" />
                    <div className="min-w-0 flex-1">
                      <p className="line-clamp-1 text-[13.5px] font-medium text-fg" title={item.title}>{item.title}</p>
                      {item.subtitleParts.length > 0 && (
                        <p className="flex flex-wrap items-center gap-x-2.5 gap-y-0.5 text-[12px] text-muted">
                          {item.subtitleParts.map((part, idx) => (
                            <span key={`${part}-${idx}`}>{part}</span>
                          ))}
                        </p>
                      )}
                    </div>
                  </div>
                  <span className="hidden truncate text-[12px] font-medium text-muted sm:block">
                    {item.type}
                  </span>
                  <span className="num hidden truncate text-right text-[12px] text-faint md:block">
                    {item.date ? formatDate(item.date, { short: true }) : "Saved"}
                  </span>
                  <button
                    type="button"
                    onClick={() => setUploadTarget(item)}
                    {...hoverPrefetchProps("artifacts:sp-popover", () => {
                      void loadSharePointUploadPopover();
                    })}
                    data-testid="artifact-save-sharepoint"
                    aria-label={`Save ${item.title} to SharePoint`}
                    title="Save to SharePoint"
                    className="hidden h-7 cursor-pointer items-center justify-center gap-1 rounded-md border border-border px-2 text-[11.5px] font-medium text-muted transition-colors hover:border-border-strong hover:bg-surface-2 hover:text-fg md:inline-flex"
                  >
                    <FolderUp className="size-3 shrink-0" aria-hidden />
                    <span>SharePoint</span>
                  </button>
                  <button
                    type="button"
                    onClick={() => togglePin(item.id)}
                    aria-label={item.pinned ? `Unpin ${item.title}` : `Pin ${item.title}`}
                    title={item.pinned ? "Unpin" : "Pin"}
                    className="hidden size-7 items-center justify-center rounded-md text-muted hover:bg-surface-2 hover:text-fg cursor-pointer md:inline-flex"
                  >
                    {item.pinned ? <PinOff className="size-3.5" aria-hidden /> : <Pin className="size-3.5" aria-hidden />}
                  </button>
                  <div className="flex items-center justify-end gap-1 whitespace-nowrap">
                    <button
                      type="button"
                      onClick={() => setUploadTarget(item)}
                      aria-label={`Save ${item.title} to SharePoint`}
                      title="Save to SharePoint"
                      className="inline-flex size-7 cursor-pointer items-center justify-center rounded-md border border-border text-muted transition-colors hover:border-border-strong hover:bg-surface-2 hover:text-fg md:hidden"
                    >
                      <FolderUp className="size-3" aria-hidden />
                    </button>
                    <button
                      type="button"
                      onClick={() => togglePin(item.id)}
                      aria-label={item.pinned ? `Unpin ${item.title}` : `Pin ${item.title}`}
                      title={item.pinned ? "Unpin" : "Pin"}
                      className="inline-flex size-7 items-center justify-center rounded-md text-muted hover:bg-surface-2 hover:text-fg cursor-pointer md:hidden"
                    >
                      {item.pinned ? <PinOff className="size-3.5" aria-hidden /> : <Pin className="size-3.5" aria-hidden />}
                    </button>
                    {item.sourceKind !== "chat" && (
                      <Link
                        href="/ask?port=1"
                        onClick={() =>
                          portToAsk(
                            documentPortPayload({
                              title: item.title,
                              kind: item.type,
                              subtitle: item.subtitleParts.join(" · "),
                              backHref: "/artifacts",
                              excerpt: item.subtitleParts.join(" · ") || undefined,
                              metadata: [
                                { label: "Format", value: item.type },
                                ...(item.date ? [{ label: "Date", value: formatDate(item.date, { short: true }) }] : []),
                              ],
                            }),
                          )
                        }
                        data-testid="artifact-open-in-ask"
                        aria-label={`Ask about ${item.title}`}
                        title="Open in Ask"
                        className="inline-flex h-7 shrink-0 items-center gap-1 rounded-md px-2 text-[12px] font-medium text-muted transition-colors hover:bg-surface-2 hover:text-fg"
                      >
                        <span>Ask</span>
                      </Link>
                    )}
                    <Link
                      href={item.href}
                      className="inline-flex h-7 shrink-0 items-center gap-1 rounded-md px-2 text-[12px] font-medium text-fg transition-colors hover:bg-surface-2"
                    >
                      <span>{item.openLabel}</span>
                      <ArrowUpRight className="size-3 text-muted" aria-hidden />
                    </Link>
                  </div>
                </div>
              ))}
            </div>
          )}

          {remaining > 0 && !loading && (
            <div className="flex justify-center pt-2">
              <Button
                type="button"
                variant="secondary"
                size="md"
                onClick={() => setVisibleLimit((n) => n + PAGE_SIZE)}
                data-testid="artifacts-show-more"
              >
                Show more ({remaining} remaining)
              </Button>
            </div>
          )}
        </section>
          </>
        )}
      </div>

      {uploadTarget && (
        <SharePointUploadPopover
          artifact={uploadTarget}
          folders={spFolders}
          onClose={() => setUploadTarget(null)}
        />
      )}
    </div>
  );
}
