"use client";

import { ArrowUpRight, Check, CircleAlert, Copy, ExternalLink, FileSearch, Mail, MessageSquare, Pencil, RotateCcw, Send, ShieldCheck, Sparkles } from "@/lib/icons";
import Link from "next/link";
import { Fragment, useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { decideAssistPiece, invalidateAssistCaches, replyFromLine, suggest, type AssistJob, type AssistPiece, type AssistPremise, type DecisionOption, type PreparedItem } from "@/lib/api";
import { DecisionOptions } from "@/components/decision-options";
import { CardEvidencePanel } from "@/components/card-evidence";
import { plainError, userMessage } from "@/lib/errors";
import { assistItemPortPayload, portToAsk } from "@/lib/ask-port";
import { humanizeIsoTimestamps, safeHref } from "@/lib/format";
import type { PreparedWrite } from "@/lib/types";
import { onViewingAs, viewingAs } from "@/lib/view-as";
import { at, money, plain } from "../(main)/live";
import { itemTitle, jobTitle, type Series, type Step } from "../_core/data";
import { MC_TASKS, PORTAL, quickRef, refText, spSearch, withSearch, type RecordRef } from "../_core/records";
import { usePiece, useItem, type ItemDecisionMeta } from "../_core/run";
import { DraftUse, draftUseOf } from "@/components/autopilot/draft-use";
import { GlassBoxTrace, classifyGlassBoxSourceKind, type GlassBoxAlternative, type GlassBoxSource } from "@/components/autopilot/glass-box-trace";
import { InPlaceRefineBar } from "@/components/autopilot/in-place-refine";
import {
  MalleableDraftEditor,
  computeMalleableDraftTotals,
  extractStructuredDraftFromItem,
  extractStructuredDraftFromPiece,
  serializeMalleableDraftToChange,
  type MalleableDraftModel,
} from "@/components/autopilot/malleable-draft-editor";
import { PreparedOutputs, TodoSteps } from "@/components/autopilot/todo";
import { HandedBanner, PassToTeammate } from "@/components/autopilot/pass-to-teammate";
import { markDraftDirty } from "@/lib/unsaved-draft";
import type { Entry } from "../_core/trail";
import { Avatar, useW } from "./shell";

/* ---------- record numbers in text become chips that open the record ---------- */
export const ENTITY = /\b(BC-\d{5}[A-Z]?|AO-\d{5}[A-Z]?|OR\d{10}|QT\d{10}|SO[- ]?\d{5,7}|IN\d{10}|PO[- ]?\d{3,7}|TASK-\d{2,7})\b/g;
const kindOf = (id: string) =>
  id.startsWith("BC-")
    ? "batch"
    : /^(OR|QT|SO|AO-)/.test(id)
      ? "order"
      : id.startsWith("IN")
        ? "invoice"
        : /^PO(?:[- ]?\d)/.test(id)
          ? "po"
          : id.startsWith("TASK-")
            ? "task"
            : "other";
const KIND_WORD: Record<string, string> = { batch: "Batch", order: "Order", invoice: "Invoice", po: "Purchase order", task: "Task", other: "Record" };

/** Strip parenthetical annotations and angle-bracket emails so Avatar never computes initials from "(Team chat)" -> "RC". */
export function cleanAvatarName(name: string): string {
  const stripped = name
    .replace(/\s*\([^)]*\)\s*/g, " ")
    .replace(/\s*<[^>]*>\s*/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  return stripped || name.trim();
}

export function Chip({ id, large, tightLeft, tightRight }: { id: string; large?: boolean; tightLeft?: boolean; tightRight?: boolean }) {
  const { openRecord } = useW();
  const [busy, setBusy] = useState(false);
  const k = kindOf(id);
  const cls = `chip k-${k}${large ? " chip-lg" : ""}`;
  // Override w.css's `.chip` outer margin (`0 2px`) and wide `0 7px` padding on inline chips so
  // record citations sit flush against commas/parens (`[BC-26323F],`, `([BC-26280B])`) with a crisp
  // edge on both white cards and `.well` panels.
  const style: CSSProperties | undefined = large
    ? tightLeft || tightRight
      ? {
          ...(tightLeft ? { marginLeft: 0 } : {}),
          ...(tightRight ? { marginRight: 0 } : {}),
        }
      : undefined
    : {
        marginLeft: 0,
        marginRight: 0,
        paddingLeft: tightLeft ? 4 : 5,
        paddingRight: tightRight ? 4 : 5,
        height: 22,
        gap: 4,
        verticalAlign: "baseline",
        background: "var(--w-canvas)",
        boxShadow: "inset 0 0 0 1px var(--w-line-2)",
      };
  if (k === "task") {
    const taskHref = safeHref(MC_TASKS + encodeURIComponent(id));
    if (!taskHref) return <span className={cls} style={style}><i />{id}</span>;
    return <a href={taskHref} target="_blank" rel="noreferrer" title={`Open ${id} in Mission Control`} className={cls} style={style}><i />{id}</a>;
  }
  return (
    <button type="button" title={`${KIND_WORD[k]} ${id}: open the record`} disabled={busy} className={cls} style={style}
      onClick={async () => { setBusy(true); try { const r = await suggest(id, undefined, 3); const hit = r.suggestions.find((s) => s.match === "exact") ?? r.suggestions[0]; if (hit) openRecord(hit.object_id, hit.open_url); } finally { setBusy(false); } }}>
      <i />{id}
    </button>
  );
}

/** Text with record numbers as chips and **bold** kept as weight, never as asterisks.
 *  Opening/closing punctuation sticks directly to the chip inside a non-breaking inline span
 *  with zero intervening space so commas and parentheses never detach or orphan onto new lines. */
export function Inline({ text }: { text: string }) {
  const cleanText = humanizeIsoTimestamps(text);
  const parts: React.ReactNode[] = [];
  let last = 0;
  for (const m of cleanText.matchAll(ENTITY)) {
    let start = m.index!;
    let end = start + m[0].length;
    // Strip markdown bold wrappers directly hugging the entity token (e.g. "**BC-19094B**,")
    if (start >= last + 2 && cleanText.slice(start - 2, start) === "**" && cleanText.slice(end, end + 2) === "**") {
      start -= 2;
      end += 2;
    }
    let leadPunct = "";
    const before = cleanText.slice(last, start);
    const openMatch = /([(\[])\s*$/.exec(before);
    if (openMatch) {
      leadPunct = openMatch[1];
      start -= openMatch[0].length;
    }
    if (start > last) parts.push(bolded(cleanText.slice(last, start), parts.length));
    const after = cleanText.slice(end);
    const punctMatch = /^\s*([,.;:!?)\]]+)/.exec(after);
    const trailPunct = punctMatch ? punctMatch[1] : "";
    const chip = <Chip id={m[0]} tightLeft={Boolean(leadPunct)} tightRight={Boolean(trailPunct)} />;
    if (leadPunct || trailPunct) {
      parts.push(
        <span key={`c${m.index}`} className="inline whitespace-nowrap">
          {leadPunct}
          {chip}
          {trailPunct}
        </span>,
      );
    } else {
      parts.push(<Fragment key={`c${m.index}`}>{chip}</Fragment>);
    }
    last = punctMatch ? end + punctMatch[0].length : end;
  }
  if (last < cleanText.length) parts.push(bolded(cleanText.slice(last), parts.length));
  return <>{parts}</>;
}
const bolded = (s: string, k: number) => {
  const bits = s.split(/\*\*(.+?)\*\*/g);
  return <Fragment key={`t${k}`}>{bits.map((b, i) => (i % 2 ? <strong key={i} className="font-semibold">{b}</strong> : b))}</Fragment>;
};

const KV = /^([A-Z][A-Za-z0-9 ,'/()&.-]{1,34}):\s+(.+)$/;
/** A model's plain-text output read as structure: numbered sections become headed blocks, dashes
 *  become lists, "Label: value" runs become a property grid, record numbers become chips. */
export function Rich({ text, className = "" }: { text: string; className?: string }) {
  const blocks = text.replace(/\r/g, "").split(/\n{2,}/).map((b) => b.split("\n").map((l) => l.trimEnd()).filter((l) => l.trim()));
  const list = (lines: string[], key: string) => (
    <ul key={key} className="space-y-1.5">
      {lines.map((l, i) => {
        const t = l.replace(/^\s*[-•*]\s+/, "");
        const kv = /^([^:]{2,32}):\s+(.+)$/.exec(t);
        return <li key={i} className="grid grid-cols-[14px_1fr] gap-2"><span aria-hidden className="mt-[10px] size-[5px] rounded-full bg-[var(--w-ink-3)]" /><span>{kv ? <><span className="font-semibold"><Inline text={kv[1]} />:</span> <Inline text={kv[2]} /></> : <Inline text={t} />}</span></li>;
      })}
    </ul>
  );
  // lines that mix plain sentences with dash items: consecutive dash lines become one list
  const mixed = (lines: string[], key: string) => {
    const out: React.ReactNode[] = []; let run: string[] = [];
    const flush = () => { if (run.length) { out.push(list(run, `${key}l${out.length}`)); run = []; } };
    lines.forEach((l, i) => { if (/^\s*[-•*]\s+/.test(l)) run.push(l); else { flush(); out.push(<p key={`${key}p${i}`}><Inline text={l} /></p>); } });
    flush();
    return out;
  };
  return (
    <div className={`t-read space-y-4 ${className}`}>
      {blocks.map((lines, bi) => {
        if (!lines.length) return null;
        if (lines.every((l) => /^\s*[-•*]\s+/.test(l))) return list(lines, `b${bi}`);
        const sec = /^(\d+)[).]\s+(.+)$/.exec(lines[0]);
        if (sec) {
          const cut = sec[2].search(/:\s/);
          const head = cut > 0 && cut < 90 ? sec[2].slice(0, cut) : sec[2];
          const lead = cut > 0 && cut < 90 ? sec[2].slice(cut + 1).trim() : "";
          const rest = (lead ? [lead] : []).concat(lines.slice(1));
          return (
            <section key={bi} className="well px-4 py-3.5">
              <h4 className="font-semibold"><span className="num mr-1.5 text-[var(--w-ink-3)]">{sec[1]}.</span><Inline text={head} /></h4>
              {rest.length > 0 && <div className="mt-2 space-y-2">{mixed(rest, `s${bi}`)}</div>}
            </section>
          );
        }
        if (lines.length >= 2 && lines.every((l) => KV.test(l))) {
          return (
            <dl key={bi} className="grid grid-cols-[minmax(120px,auto)_1fr] gap-x-5 gap-y-1.5">
              {lines.map((l, i) => { const m = KV.exec(l)!; return <Fragment key={i}><dt className="text-[var(--w-ink-3)]"><Inline text={m[1]} /></dt><dd><Inline text={m[2]} /></dd></Fragment>; })}
            </dl>
          );
        }
        if (lines.some((l) => /^\s*[-•*]\s+/.test(l))) return <div key={bi} className="space-y-2">{mixed(lines, `m${bi}`)}</div>;
        return <p key={bi} className="whitespace-pre-line"><Inline text={lines.join("\n")} /></p>;
      })}
    </div>
  );
}

/* ---------- a smooth, quiet curve for one measure ---------- */
const mon = (m: string, long = false) => new Intl.DateTimeFormat("en-CA", { month: long ? "long" : "short", timeZone: "UTC" }).format(new Date(`${m}-01T00:00:00Z`));
const fmt = (s: Series, v: number) => (s.unit === "CAD" ? money(v) : new Intl.NumberFormat("en-CA").format(v));
/** Monotone cubic interpolation (Fritsch and Carlson): smooth through every point, never overshooting. */
export function smooth(p: [number, number][]): string {
  if (p.length < 2) return "";
  const n = p.length, d: number[] = [], m: number[] = [];
  for (let i = 0; i < n - 1; i++) {
    const dx = p[i + 1][0] - p[i][0];
    d.push(dx === 0 ? 0 : (p[i + 1][1] - p[i][1]) / dx);
  }
  m[0] = d[0]; m[n - 1] = d[n - 2];
  for (let i = 1; i < n - 1; i++) m[i] = d[i - 1] * d[i] <= 0 ? 0 : (d[i - 1] + d[i]) / 2;
  for (let i = 0; i < n - 1; i++) {
    if (d[i] === 0) { m[i] = 0; m[i + 1] = 0; continue; }
    const a = m[i] / d[i], b = m[i + 1] / d[i], h = a * a + b * b;
    if (h > 9) { const t = 3 / Math.sqrt(h); m[i] = t * a * d[i]; m[i + 1] = t * b * d[i]; }
  }
  let s = `M${p[0][0].toFixed(1)},${p[0][1].toFixed(1)}`;
  for (let i = 0; i < n - 1; i++) {
    const dx = (p[i + 1][0] - p[i][0]) / 3;
    s += ` C${(p[i][0] + dx).toFixed(1)},${(p[i][1] + m[i] * dx).toFixed(1)} ${(p[i + 1][0] - dx).toFixed(1)},${(p[i + 1][1] - m[i + 1] * dx).toFixed(1)} ${p[i + 1][0].toFixed(1)},${p[i + 1][1].toFixed(1)}`;
  }
  return s;
}
export function Curve({ s, height = 132 }: { s: Series; height?: number }) {
  const [w, setW] = useState(0);
  const [hover, setHover] = useState<number | null>(null);
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => { const el = box.current; if (!el) return; const ro = new ResizeObserver(([e]) => setW(e.contentRect.width)); ro.observe(el); return () => ro.disconnect(); }, []);
  const pts = s.points, last = pts.length - 1, pad = 8;
  const max = Math.max(...pts.map((p) => p.value)) * 1.15 || 1;
  const X = (i: number) => pad + (i / Math.max(1, last)) * (w - pad * 2);
  const Y = (v: number) => height - 6 - (v / max) * (height - 12);
  const done = pts.filter((p) => !p.partial).map((p, i) => [X(i), Y(p.value)] as [number, number]);
  const line = smooth(done);
  const i = hover ?? last, p = pts[i];
  const id = `wfill${s.id}`;
  return (
    <figure>
      <div ref={box} className="relative"
        onPointerMove={(e) => { const r = box.current!.getBoundingClientRect(); setHover(Math.max(0, Math.min(last, Math.round(((e.clientX - r.left - pad) / (r.width - pad * 2)) * last)))); }}
        onPointerLeave={() => setHover(null)}>
        {w > 0 && (
          <svg width={w} height={height} aria-hidden className="block overflow-visible">
            <defs><linearGradient id={id} x1="0" x2="0" y1="0" y2="1"><stop offset="0%" stopColor="var(--w-chart-fill-top)" /><stop offset="100%" stopColor="var(--w-chart-fill-bottom)" /></linearGradient></defs>
            {done.length > 1 && <path d={`${line} L${done[done.length - 1][0]},${height} L${done[0][0]},${height} Z`} fill={`url(#${id})`} />}
            <path d={line} fill="none" stroke="var(--w-chart)" strokeWidth="2.25" strokeLinecap="round" />
            {pts[last]?.partial && done.length > 0 && <path d={`M${done[done.length - 1][0]},${done[done.length - 1][1]} L${X(last)},${Y(pts[last].value)}`} fill="none" stroke="var(--w-chart)" strokeWidth="2.25" strokeDasharray="1 6" strokeLinecap="round" />}
            {hover !== null && <line x1={X(i)} x2={X(i)} y1="0" y2={height} stroke="var(--w-line-2)" />}
            {p && <circle cx={X(i)} cy={Y(p.value)} r="5" fill="var(--w-canvas)" stroke="var(--w-chart)" strokeWidth="2.25" />}
          </svg>
        )}
      </div>
      <div className="mt-2 flex items-baseline justify-between text-[13px] text-[var(--w-ink-3)]">
        <span>{pts[0] ? mon(pts[0].month, true) : ""}</span>
        <span className="text-[var(--w-ink)]">{p ? <><span className="num font-semibold">{fmt(s, p.value)}</span> in {mon(p.month, true)}{p.partial ? " so far" : ""}</> : ""}</span>
        <span>{pts[last] ? mon(pts[last].month, true) : ""}</span>
      </div>
      <figcaption className="sr-only">{s.title}: {pts.map((q) => `${mon(q.month, true)} ${fmt(s, q.value)}`).join(", ")}</figcaption>
    </figure>
  );
}

/* ---------- chain of custody ---------- */
const NODE: Record<string, [typeof Check, string]> = {
  asked: [MessageSquare, "g-slate"], received: [Mail, "g-slate"], planned: [FileSearch, "g-blue"], found: [ShieldCheck, "g-green"],
  missing: [CircleAlert, "g-red"], prepared: [Check, "g-teal"], memory: [Sparkles, "g-plum"], linked: [FileSearch, "g-slate"], draft: [Mail, "g-teal"], session: [Check, "g-slate"],
};
const INITIAL_TRAIL_SOURCES = 4;

/** Extract a short timestamp from a Teams message handle when its message ID is a 13-digit epoch ms. */
function teamsHandleStamp(handle: string): string | null {
  if (!/^teams(?:-chat|-channel)?:\/\//i.test(handle)) return null;
  const m = /\/(1[6-9]\d{11})(?:[@/?#]|$)/.exec(handle);
  if (!m) return null;
  const ms = Number(m[1]);
  if (!Number.isFinite(ms)) return null;
  return at(new Date(ms).toISOString());
}

/** Resolve a readable RecordRef synchronously from its handle without eager GET /api/source fetches on mount. */
function staticRef(h: string): RecordRef {
  const q = quickRef(h);
  let id = q.id;
  if (!id) {
    if (h.startsWith("sharepoint://") && !/^sharepoint:\/\/r\.[a-z0-9]+$/i.test(h)) {
      let tail = "";
      try {
        tail = decodeURIComponent(h.split(/[?#]/)[0].split("/").pop() ?? "").trim();
      } catch {
        tail = (h.split(/[?#]/)[0].split("/").pop() ?? "").trim();
      }
      if (tail && !/^[0-9a-f]{8}-[0-9a-f]{4}-/i.test(tail) && !/^c[a-z0-9]{16,}$/i.test(tail)) {
        id = tail;
      }
    } else {
      const hit = /\b(BC-\d{5}[A-Z]?|AO-\d{5}[A-Z]?|OR\d{10}|QT\d{10}|SO[- ]?\d{5,7}|IN\d{10}|PO[- ]?\d{3,7}|TASK-\d{2,7})\b/.exec(h);
      if (hit) id = hit[1];
    }
  }
  return { ...q, id, ready: true };
}

/** Clean redundant prefixes ("Message Teams message from person" -> "Teams chat · person") for Chain of Custody rows. */
function cleanTrailLabel(r: RecordRef): string {
  if (r.failed) return `${r.kind ? r.kind[0].toUpperCase() + r.kind.slice(1) : "Record"}`;
  let label = refText(r);
  const teamsFrom = /^(?:Message\s+)?Teams\s+(?:chat\s+)?message\s+from\s+(.+)$/i.exec(label);
  if (teamsFrom) {
    label = `Teams chat · ${teamsFrom[1].trim()}`;
  } else if (/^Message\s+Teams\s+(?:chat|message)\b/i.test(label)) {
    label = label.replace(/^Message\s+/i, "");
  } else if (/^Email\s+Email\s+/i.test(label)) {
    label = label.replace(/^Email\s+/i, "");
  }
  const stamp = teamsHandleStamp(r.handle);
  return stamp && !label.includes(stamp) ? `${label} · ${stamp}` : label;
}

function RecordLine({ r, labelOverride, onOpen }: { r: RecordRef; labelOverride?: string; onOpen: () => void }) {
  const inApp = !r.via && !r.failed && !["Mission Control", "Query", "Directory"].includes(r.system);
  const label = labelOverride ?? cleanTrailLabel(r);
  return (
    <li className="row flex h-11 items-center gap-3 px-2">
      <span className={`glyph glyph-sm ${r.system === "Portal" ? "g-amber" : r.system === "Business Central" ? "g-blue" : r.system === "Sage" ? "g-green" : r.system === "SharePoint" ? "g-teal" : r.system === "Mission Control" ? "g-plum" : "g-slate"}`}><FileSearch /></span>
      {inApp ? <button type="button" onClick={onOpen} title={label} className="min-w-0 flex-1 truncate text-left text-[15px] font-medium">{label}</button>
        : <span title={label} className="min-w-0 flex-1 truncate text-left text-[15px] font-medium">{label}</span>}
      {r.failed && <span className="badge g-slate shrink-0">Unavailable</span>}
      {safeHref(r.href) ? <a href={safeHref(r.href)!} target="_blank" rel="noreferrer" title={`Open in ${r.system}${r.via ? " search" : ""}`} className="inline-flex h-7 shrink-0 items-center gap-1 rounded-[7px] px-2 text-[13px] font-semibold text-[var(--w-accent)] hover:bg-[var(--w-accent-tint)]">{r.system}<ExternalLink className="size-3.5" /></a>
          : <span className="inline-flex h-7 shrink-0 items-center px-2 text-[13px] text-[var(--w-ink-3)]">{r.system}</span>}
    </li>
  );
}
export function Trail({ entries }: { entries: Entry[] }) {
  const { openRecord } = useW();
  const [expandedEntries, setExpandedEntries] = useState<Record<string, boolean>>({});
  return (
    <ol className="space-y-1">
      {entries.map((e, n) => {
        const [I, tone] = NODE[e.kind] ?? NODE.session;
        const recs = e.records ?? [];
        const isExpanded = Boolean(expandedEntries[e.key]);
        const visibleCount = isExpanded ? Math.min(recs.length, 14) : Math.min(recs.length, INITIAL_TRAIL_SOURCES);
        const hiddenCount = Math.min(recs.length, 14) - visibleCount;
        return (
          <li key={e.key} className="relative grid grid-cols-[32px_1fr] gap-x-4 pb-5">
            {n < entries.length - 1 && <span aria-hidden className="absolute top-9 bottom-0 left-[15.5px] w-px bg-[var(--w-line)]" />}
            <span className={`glyph ${e.tone === "refused" ? "g-red" : tone}`}><I /></span>
            <div className="min-w-0 pt-1">
              <p className="flex items-baseline justify-between gap-3">
                {e.href && safeHref(e.href) ? (
                  safeHref(e.href)!.startsWith("/") ? (
                    <Link href={safeHref(e.href)!} className="inline-flex items-center gap-1 text-[15px] font-semibold text-[var(--w-accent)] hover:underline">
                      <span>{e.title}</span>
                      <ArrowUpRight className="size-3.5 shrink-0" aria-hidden />
                    </Link>
                  ) : (
                    <a
                      href={safeHref(e.href)!}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex items-center gap-1 text-[15px] font-semibold text-[var(--w-accent)] hover:underline"
                    >
                      <span>{externalOpenLabel(safeHref(e.href)!, e.title)}</span>
                      <ExternalLink className="size-3.5 shrink-0" aria-hidden />
                    </a>
                  )
                ) : (
                  <span className="text-[15px] font-semibold">{e.kind === "planned" ? `Planned: ${e.title}` : e.title}</span>
                )}
                {e.when && <span className="t-meta shrink-0">{at(e.when)}</span>}
              </p>
              {e.detail && <div className="mt-1 text-[15px] leading-[23px] text-[var(--w-ink-2)]"><Rich text={stripInternalIds(e.detail)} className="!text-[15px] !leading-[23px] !text-[var(--w-ink-2)]" /></div>}
              {(e.reads ?? []).length > 0 && (
                <ul className="mt-2 space-y-1.5">
                  {(e.reads ?? []).map((r, i) => (
                    <li key={i} className="text-[15px]">
                      <span className="font-medium text-[var(--w-ink-2)]">{r.label}</span>{r.failed && <span className="badge ml-2 g-red">Failed</span>}
                      {r.legs.map((l, j) => <p key={j} className="text-[14px] text-[var(--w-ink-3)]">{l.part}{l.sources.length ? `: ${l.sources.join(", ")}` : ""}</p>)}
                      {r.sql && <details className="mt-1"><summary className="text-[14px] font-semibold text-[var(--w-accent)]">Show the query</summary><pre className="mt-1.5 max-h-48 overflow-auto rounded-[10px] bg-[var(--w-well)] p-3 font-mono text-[13px] leading-5 whitespace-pre-wrap text-[var(--w-ink-2)]">{r.sql}</pre></details>}
                    </li>
                  ))}
                </ul>
              )}
              {recs.length > 0 && (() => {
                const resolved = recs
                  .slice(0, visibleCount)
                  .map((h) => ({ h, r: withSearch(staticRef(h), e.queries) }))
                  .filter((x): x is { h: string; r: RecordRef } => Boolean(x.r));
                const baseLabels = resolved.map((x) => cleanTrailLabel(x.r));
                const totals = new Map<string, number>();
                for (const lbl of baseLabels) totals.set(lbl, (totals.get(lbl) ?? 0) + 1);
                const seen = new Map<string, number>();
                return (
                <ul className="-mx-2 mt-2">
                  {resolved.map(({ h, r }, idx) => {
                    const base = baseLabels[idx];
                    const total = totals.get(base) ?? 1;
                    const nth = (seen.get(base) ?? 0) + 1;
                    seen.set(base, nth);
                    const unit = r.system === "Teams" ? "Message" : r.system === "Mail" ? "Email" : "Item";
                    const labelOverride = total > 1 ? `${base} · ${unit} ${nth}` : base;
                    return <RecordLine key={h} r={r} labelOverride={labelOverride} onOpen={() => openRecord(h)} />;
                  })}
                  {hiddenCount > 0 && (
                    <li className="px-2 pt-1.5">
                      <button
                        type="button"
                        onClick={() => setExpandedEntries((cur) => ({ ...cur, [e.key]: true }))}
                        className="text-[13.5px] font-semibold text-[var(--w-accent)] hover:underline cursor-pointer"
                      >
                        Show all {Math.min(recs.length, 14)} sources
                      </button>
                    </li>
                  )}
                  {isExpanded && recs.length > 14 && <li className="t-meta px-2 pt-1">{recs.length - 14} more records read</li>}
                </ul>
                );
              })()}
            </div>
          </li>
        );
      })}
    </ol>
  );
}

/* ---------- external source labels & blocked-write detection ---------- */
export function externalOpenLabel(href: string, fallback?: string): string {
  const cleanFallback = (fallback ?? "").trim();
  if (/^open\s+in\s+/i.test(cleanFallback)) return cleanFallback;
  const low = href.toLowerCase();
  if (low.includes("outlook.office") || low.includes("outlook.live") || low.startsWith("mailto:")) return "Open in Outlook";
  if (low.includes("teams.microsoft.com")) return "Open in Teams";
  if (low.includes("sharepoint.com")) return "Open in SharePoint";
  if (low.includes("businesscentral.dynamics.com")) return "Open in Business Central";
  if (low.includes("mc.plxcustomer.io")) return "Open in Mission Control";
  if (low.includes("plxcustomer.io")) return "Open in Portal";
  return cleanFallback || "Open source";
}

const BLOCKED_SIGNIN_RE =
  /requires?\s+(?:human\s+)?sign[- ]?in|sign\s+in\s+(?:to|in)\s+|must\s+be\s+(?:done|approved|completed|submitted)\s+in|cannot\s+(?:be\s+)?execut(?:e|ed)\s+directly|no\s+direct\s+write|manual\s+approval\s+required|human\s+sign[- ]?in/i;

function extractExternalFromTextAndRecords(
  systemHint: string,
  textBlob: string,
  recordHandles: string[],
  directUrl?: string | null,
): { label: string; href: string } | null {
  const safeDirect = safeHref(directUrl);
  if (safeDirect && /^https?:\/\//i.test(safeDirect)) {
    return { label: externalOpenLabel(safeDirect), href: safeDirect };
  }
  const taskMatch = /\b(TASK-\d{2,7})\b/i.exec(`${textBlob} ${recordHandles.join(" ")}`);
  const lowSys = systemHint.toLowerCase();
  if (taskMatch || /\b(?:mc|mission[\s_-]*control)\b/i.test(lowSys) || /mission\s+control/i.test(textBlob)) {
    const id = taskMatch ? taskMatch[1].toUpperCase() : "";
    return {
      label: "Open in Mission Control",
      href: id ? `${MC_TASKS}${id}` : MC_TASKS.replace(/\/+$/, ""),
    };
  }
  if (/\bportal\b/i.test(lowSys) || /\bportal\b/i.test(textBlob)) {
    const recMatch = /\b(BC-\d{5}[A-Z]?|OR\d{10}|PO[- ]?\d{3,7}|SO[- ]?\d{5,7})\b/i.exec(textBlob);
    return {
      label: "Open in Portal",
      href: recMatch ? `${PORTAL}/mrp/orders?q=${encodeURIComponent(recMatch[1])}` : PORTAL,
    };
  }
  if (/sharepoint/i.test(lowSys) || /sharepoint/i.test(textBlob)) {
    return { label: "Open in SharePoint", href: spSearch(textBlob.slice(0, 60).trim() || "document") };
  }
  for (const h of recordHandles) {
    const q = quickRef(h);
    if (q.href) return { label: externalOpenLabel(q.href, `Open in ${q.system}`), href: q.href };
  }
  return null;
}

export type BlockedExternalAction = { label: string; href: string; reason: string };

/** Detect when a Piece cannot be executed directly here because the target external system requires human sign-in. */
export function resolveBlockedExternalAction(
  piece: AssistPiece,
  prepared: PreparedWrite | null,
): BlockedExternalAction | null {
  const proposal = piece.proposals?.[0];
  const propSys = String(proposal?.arguments?.system ?? "");
  const propTarget = (proposal?.arguments?.target ?? {}) as Record<string, unknown>;
  const propUrl = typeof propTarget.url === "string" ? propTarget.url : typeof propTarget.web_url === "string" ? propTarget.web_url : null;
  const missingText = (prepared?.missing ?? []).join(" ");
  const reasonBlob = [prepared?.reason ?? "", missingText, piece.warning ?? "", piece.note ?? "", piece.summary ?? ""].join(" ");
  const todoSystems = (piece.todos ?? []).map((t) => `${t.system ?? ""} ${t.record ?? ""} ${t.what ?? ""}`).join(" ");
  const allHandles = [...(piece.planned_records ?? []), ...(piece.reads ?? [])];

  const hasSignInBlock = BLOCKED_SIGNIN_RE.test(reasonBlob);
  const isManualOnlyTodo =
    (piece.proposals ?? []).length === 0 &&
    !(piece.edited_text || piece.reply || "").trim() &&
    (piece.ask?.options ?? []).length === 0 &&
    (piece.todos ?? []).length > 0;

  if (!hasSignInBlock && !isManualOnlyTodo) return null;

  const target = extractExternalFromTextAndRecords(
    `${propSys} ${todoSystems}`,
    `${piece.title} ${reasonBlob} ${todoSystems}`,
    allHandles,
    propUrl,
  );
  if (!target) return null;

  const reason = hasSignInBlock
    ? plain(missingText || prepared?.reason || piece.warning || piece.note || "This action requires signing into the external system directly.")
    : `This step must be completed directly in ${target.label.replace(/^Open in /i, "")}.`;
  return { ...target, reason };
}

/** Detect when a non-reply PreparedItem requires signing into an external system (e.g. Mission Control). */
export function resolveItemExternalAction(item: PreparedItem): BlockedExternalAction | null {
  if (item.kind === "reply" || item.kind === "your_call") return null;
  const extLinks = (item.links ?? [])
    .map((l) => ({ label: l.label, href: safeHref(l.href) }))
    .filter((l): l is { label: string; href: string } => Boolean(l.href && /^https?:\/\//i.test(l.href)));
  const blob = `${item.subject ?? ""} ${item.summary ?? ""} ${item.ask ?? ""} ${item.note ?? ""} ${(item.todos ?? []).map((t) => `${t.system} ${t.record} ${t.what}`).join(" ")}`;
  const hasSignInBlock = BLOCKED_SIGNIN_RE.test(blob);
  const mcLink = extLinks.find((l) => l.href.toLowerCase().includes("mc.plxcustomer.io"));
  if (mcLink) {
    return {
      label: externalOpenLabel(mcLink.href, mcLink.label),
      href: mcLink.href,
      reason: hasSignInBlock
        ? plain(item.note || item.ask || "Requires sign-in in Mission Control to approve or complete.")
        : "Complete or approve directly in Mission Control, then mark done here.",
    };
  }
  const taskMatch = /\b(TASK-\d{2,7})\b/i.exec(blob);
  if (taskMatch || hasSignInBlock) {
    const ext = extractExternalFromTextAndRecords(
      item.channel === "system" ? "mc" : "",
      blob,
      [],
      extLinks[0]?.href ?? null,
    );
    if (ext) {
      return {
        ...ext,
        reason: hasSignInBlock
          ? plain(item.note || item.ask || `Requires sign-in in ${ext.label.replace(/^Open in /i, "")}.`)
          : `Complete directly in ${ext.label.replace(/^Open in /i, "")}, then mark done here.`,
      };
    }
  }
  return null;
}

/* ---------- a prepared piece: inline-editable message/email or summary note, then real steps ---------- */
function splitRecipients(raw: string): string[] {
  return raw
    .split(/[;,\n]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

function normalizePieceSummary(summary: string | null | undefined): string {
  const s = (summary ?? "").trim();
  if (!s) return "";
  return s
    .replace(/(^|[.!?]\s+)prepared for your confirm\.?/gi, "$1Ready for your confirmation.")
    .replace(/\bprepared for your confirm\.?/gi, "ready for your confirmation.")
    .replace(/([a-z0-9]\s+)Ready for your confirmation/g, "$1ready for your confirmation")
    .replace(/\bwaits for your confirm\.?/gi, "waits for your confirmation.")
    .replace(/\bfor your confirm\b\.?/gi, "for your confirmation.");
}

function resolvePieceRecipients(
  piece: AssistPiece,
  change: Record<string, unknown>,
  proposalArgs: Record<string, unknown> | undefined,
  isTeams: boolean,
): string[] {
  const list: string[] = [];
  const add = (val: unknown) => {
    if (Array.isArray(val)) {
      for (const item of val) add(item);
      return;
    }
    if (typeof val === "string") {
      const cleaned = val.trim();
      if (cleaned && !list.includes(cleaned)) list.push(cleaned);
    }
  };
  add(change.to);
  add(change.recipients);
  add(change.recipient);
  add(change.channel);
  add(change.chat_name);
  add(change.chat);
  add(change.target);
  add(proposalArgs?.to);
  add(proposalArgs?.recipient);
  add(proposalArgs?.target);
  if (list.length > 0) return list;

  // Fallback: extract clean recipient/channel from piece title (e.g. "Reply to Rishi in team chat").
  const title = (piece.title ?? "").trim();
  const teamsMatch = /(?:reply|message|respond)\s+to\s+([^,(]+?)(?:\s+in\s+(team\s+chat|teams|[^,(]+))?$/i.exec(title);
  if (teamsMatch) {
    const who = teamsMatch[1].trim();
    const where = teamsMatch[2]?.trim();
    if (who) return [where ? `${who} (${where[0].toUpperCase() + where.slice(1)})` : isTeams ? `${who} (Teams)` : who];
  }
  const emailMatch = /(?:email|send\s+to|write\s+to)\s+([^,(]+?)(?:\s+about\b|$)/i.exec(title);
  if (emailMatch && emailMatch[1].trim()) {
    return [emailMatch[1].trim()];
  }
  return [];
}

const INTERNAL_OPAQUE_ID_RE = /^(?:apg|pw|evt|itm|run|act|req|trk|job|chk|msg)_[a-z0-9]{6,}$|^[a-f0-9]{16,}$/i;
const INLINE_INTERNAL_ID_RE = /\b(?:apg|pw|evt|itm|run|act|req|trk)_[a-z0-9]{6,}\b/gi;

/** Remove raw internal IDs (e.g. `apg_861c65b5005ebf4f`) and raw ISO timestamps from user-facing copy. */
export function stripInternalIds(text: string): string {
  return humanizeIsoTimestamps(text)
    .replace(INLINE_INTERNAL_ID_RE, "")
    .replace(/\(\s*\)/g, "")
    .replace(/,\s*,+/g, ",")
    .replace(/:\s*([.;,]|$)/g, "$1")
    .replace(/\s{2,}/g, " ")
    .trim();
}

/** Humanize a list of unread record names, omitting raw internal opaque IDs. */
function humanizeUnreadRecords(records: string[]): { readable: string[]; hiddenCount: number } {
  const readable: string[] = [];
  let hiddenCount = 0;
  for (const raw of records) {
    const clean = (raw ?? "").trim();
    if (!clean) continue;
    if (INTERNAL_OPAQUE_ID_RE.test(clean)) {
      hiddenCount += 1;
      continue;
    }
    const stripped = stripInternalIds(clean);
    if (!stripped) {
      hiddenCount += 1;
      continue;
    }
    if (!readable.includes(stripped)) readable.push(stripped);
  }
  return { readable, hiddenCount };
}

export type PieceGlassBoxData = {
  sources: GlassBoxSource[];
  extraSourceCount: number;
  totalSources: number;
  rationale: string[];
  alternatives: GlassBoxAlternative[];
  gaps: string[];
  evidenceHandles: string[];
  whyText: string;
};

/** Build Glass-Box verification trace data for one AssistPiece (shared by inline Piece and /assist Why & Sources tab). */
export function buildPieceGlassBox(
  job: AssistJob,
  piece: AssistPiece,
  openRecord: (handle: string) => void,
  structuredTotals?: ReturnType<typeof computeMalleableDraftTotals> | null,
): PieceGlassBoxData {
  const seen = new Set<string>();
  const evidenceHandles: string[] = [];
  for (const h of [...(piece.planned_records ?? []), ...(piece.reads ?? [])]) {
    const cleanH = (h ?? "").trim();
    if (!cleanH || seen.has(cleanH) || INTERNAL_OPAQUE_ID_RE.test(cleanH)) continue;
    seen.add(cleanH);
    evidenceHandles.push(cleanH);
  }
  const evidenceQueries = (piece.tool_reads ?? [])
    .filter((tr) => tr.tool === "plx.search")
    .map((tr) => String((tr.arguments as { query?: unknown } | undefined)?.query ?? ""))
    .filter(Boolean);

  const proposalArgs = piece.proposals?.[0]?.arguments as Record<string, unknown> | undefined;
  const directWhy = stripInternalIds((piece.why ?? "").trim());
  const propReason = typeof proposalArgs?.reason === "string" ? stripInternalIds(proposalArgs.reason.trim()) : "";
  const whyText = directWhy || propReason;
  const cleanSummary = stripInternalIds(normalizePieceSummary(piece.summary));

  const resolvedRefs = evidenceHandles
    .slice(0, 6)
    .map((h) => ({ h, ref: withSearch(staticRef(h), evidenceQueries) }))
    .filter((x): x is { h: string; ref: RecordRef } => Boolean(x.ref));

  const baseLabels = resolvedRefs.map(({ ref }) => {
    let lbl = cleanTrailLabel(ref);
    if (/^Record\s+(TASK-\d{2,7})\b/i.test(lbl)) {
      lbl = lbl.replace(/^Record\s+/i, "");
    }
    return stripInternalIds(lbl) || ref.system || "Record";
  });
  const labelTotals = new Map<string, number>();
  for (const lbl of baseLabels) labelTotals.set(lbl, (labelTotals.get(lbl) ?? 0) + 1);
  const labelSeen = new Map<string, number>();

  const sources: GlassBoxSource[] = resolvedRefs.map(({ h, ref }, idx) => {
    const base = baseLabels[idx];
    const total = labelTotals.get(base) ?? 1;
    const nth = (labelSeen.get(base) ?? 0) + 1;
    labelSeen.set(base, nth);
    const unit = ref.system === "Teams" ? "Message" : ref.system === "Mail" ? "Email" : "Item";
    const label = total > 1 ? `${base} · ${unit} ${nth}` : base;
    const extHref = safeHref(ref.href);
    const inApp = !ref.via && !ref.failed && !["Mission Control", "Query", "Directory"].includes(ref.system);
    const kindLabel = /\bTASK-\d{2,7}\b/i.test(label)
      ? "Mission Control"
      : classifyGlassBoxSourceKind(label, extHref ?? h, ref.system);
    return {
      key: h,
      label,
      kindLabel,
      extHref,
      extLabel: extHref ? externalOpenLabel(extHref, `Open in ${ref.system}`) : undefined,
      onInspect: inApp ? () => openRecord(h) : undefined,
    };
  });

  const rationale: string[] = [];
  if (whyText) rationale.push(whyText);
  if (propReason && propReason !== whyText) rationale.push(propReason);
  if (cleanSummary && !rationale.includes(cleanSummary) && rationale.length === 0) {
    rationale.push(cleanSummary);
  }

  const alternatives: GlassBoxAlternative[] = [];
  for (const opt of piece.ask?.options ?? []) {
    const lbl = (opt.label ?? "").trim();
    if (!lbl) continue;
    alternatives.push({ label: lbl, status: "considered", detail: opt.reply ? opt.reply.slice(0, 110) : undefined });
  }
  for (const hb of piece.held_back ?? []) {
    alternatives.push({
      label: `Message to ${(hb.to ?? []).join(", ") || "recipient"}`,
      status: "held_back",
      detail: hb.why ? stripInternalIds(plain(hb.why)) : "Held back by outbound verification rules.",
    });
  }
  if ((piece.nothing ?? "").trim()) {
    alternatives.push({ label: "No-action check", status: "ruled_out", detail: stripInternalIds(piece.nothing.trim()) });
  }

  const resolvedTotals =
    structuredTotals !== undefined
      ? structuredTotals
      : (() => {
          const ext = extractStructuredDraftFromPiece(piece);
          return ext ? computeMalleableDraftTotals(ext.model) : null;
        })();

  const gaps: string[] = [];
  const unreadInfo = humanizeUnreadRecords(piece.records_unread ?? []);
  if (unreadInfo.readable.length > 0) {
    const extra =
      unreadInfo.hiddenCount > 0
        ? ` (+${unreadInfo.hiddenCount} additional ${unreadInfo.hiddenCount === 1 ? "record" : "records"})`
        : "";
    gaps.push(`Referenced but unread: ${unreadInfo.readable.join(", ")}${extra}. Verify directly before relying on it.`);
  } else if (unreadInfo.hiddenCount > 0) {
    gaps.push(
      `${unreadInfo.hiddenCount} referenced ${unreadInfo.hiddenCount === 1 ? "record was" : "records were"} not read during preparation. Verify directly before relying on this draft.`,
    );
  }
  for (const ur of piece.unread_reads ?? []) {
    const cleanWhy = stripInternalIds(ur.why?.trim() ?? "");
    if (cleanWhy) gaps.push(`Some source records were skipped due to ${cleanWhy}.`);
  }
  if (piece.premise?.status === "unchecked") {
    const reason = piece.premise.reason ? stripInternalIds(plain(piece.premise.reason)) : "";
    gaps.push(`Source records could not be re-verified${reason ? `: ${reason}` : ""}.`);
  }
  if (piece.premise?.status === "changed") {
    gaps.push("One or more underlying records changed since this draft was prepared.");
  }
  const cleanWarning = stripInternalIds((piece.warning ?? "").trim());
  if (cleanWarning) {
    gaps.push(cleanWarning);
  }
  const cleanNotFound = stripInternalIds((job.not_found ?? "").trim());
  if (cleanNotFound) {
    gaps.push(`Not found during search: ${cleanNotFound}`);
  }
  if (resolvedTotals?.isNegativeMargin) {
    gaps.push("Preliminary draft has a negative gross margin. Review cost, price, and FX before confirming.");
  } else if (resolvedTotals?.isThinMargin) {
    gaps.push("Preliminary draft margin is below 20%. Verify pricing before confirming.");
  }
  if (resolvedTotals?.fxUnattributed) {
    gaps.push("FX rate source or date is unattributed on this preliminary draft.");
  }

  const extraSourceCount = Math.max(0, evidenceHandles.length - 6);
  return {
    sources,
    extraSourceCount,
    totalSources: sources.length + extraSourceCount,
    rationale,
    alternatives,
    gaps: Array.from(new Set(gaps)),
    evidenceHandles,
    whyText,
  };
}

export function Piece({
  job,
  piece,
  onStep,
  onJob,
  onShowTrail,
  hideWhyTrace = false,
}: {
  job: AssistJob;
  piece: AssistPiece;
  onStep: (s: Step) => void;
  onJob: (j: AssistJob) => void;
  onShowTrail?: () => void;
  hideWhyTrace?: boolean;
}) {
  const { tell, openRecord } = useW();
  const r = usePiece(job, piece, onStep, onJob, tell);
  const [readOnly, setReadOnly] = useState(false);
  useEffect(() => {
    setReadOnly(Boolean(viewingAs()));
    return onViewingAs(() => setReadOnly(Boolean(viewingAs())));
  }, []);
  const readOnlyTip = readOnly ? "Read-only while viewing as someone else" : undefined;

  const systems = Array.from(new Set((piece.proposals ?? []).map((p) => p.arguments?.system).filter((s): s is string => Boolean(s))));
  const proposalArgs = r.proposal?.arguments as Record<string, unknown> | undefined;
  const changeAny = r.change as Record<string, unknown>;
  const isTeams =
    systems.some((s) => /teams/i.test(s)) ||
    /\b(?:teams?|team\s+chat)\b/i.test(
      `${piece.title ?? ""} ${piece.summary ?? ""} ${String(proposalArgs?.kind ?? "")} ${String(proposalArgs?.action ?? "")} ${String(r.proposal?.tool ?? "")}`,
    );
  const resolvedTo = resolvePieceRecipients(piece, changeAny, proposalArgs, isTeams);
  const initialTo = resolvedTo.join(", ");
  const initialCc = (r.change.cc ?? []).join(", ");
  const initialSubject = r.change.subject ?? "";
  const initialBody = r.text;

  const [copied, setCopied] = useState(false);
  const [previewMode, setPreviewMode] = useState(false);
  const [draftTo, setDraftTo] = useState(initialTo);
  const [draftCc, setDraftCc] = useState(initialCc);
  const [draftSubject, setDraftSubject] = useState(initialSubject);
  const [draftText, setDraftText] = useState(initialBody);
  const [prevBeforeRefine, setPrevBeforeRefine] = useState<string | null>(null);
  const [customNote, setCustomNote] = useState("");
  const [showCustomNote, setShowCustomNote] = useState(false);

  const initialStructured = useMemo(() => extractStructuredDraftFromPiece(piece), [piece]);
  const [structuredModel, setStructuredModel] = useState<MalleableDraftModel | null>(() => initialStructured?.model ?? null);
  const [structuredDirty, setStructuredDirty] = useState(false);
  const [savingStructured, setSavingStructured] = useState(false);
  const [structuredError, setStructuredError] = useState<string | null>(null);
  const structuredTotals = useMemo(
    () => (structuredModel ? computeMalleableDraftTotals(structuredModel) : null),
    [structuredModel],
  );

  const pieceGlassBox = useMemo(
    () => buildPieceGlassBox(job, piece, openRecord, structuredTotals),
    [job, piece, openRecord, structuredTotals],
  );
  const {
    evidenceHandles,
    whyText,
    sources: glassBoxSources,
    extraSourceCount: glassBoxExtraCount,
    rationale: glassBoxRationale,
    alternatives: glassBoxAlternatives,
    gaps: glassBoxGaps,
  } = pieceGlassBox;
  const blockedExternal = useMemo(
    () => resolveBlockedExternalAction(piece, r.prepared),
    [piece, r.prepared],
  );

  useEffect(() => {
    setDraftTo(initialTo);
    setDraftCc(initialCc);
    setDraftSubject(initialSubject);
    setDraftText(initialBody);
    setPreviewMode(false);
    setPrevBeforeRefine(null);
    setCustomNote("");
    setShowCustomNote(false);
    setStructuredModel(initialStructured?.model ?? null);
    setStructuredDirty(false);
    setStructuredError(null);
  }, [initialTo, initialCc, initialSubject, initialBody, initialStructured, job.job_id, piece.n]);

  // Re-checks each piece against the records it cites: an outdated piece is not
  // approved as it stands (the server refuses its prepare, 409); what changed is shown
  const outdated = piece.status === "outdated" || piece.premise?.status === "changed";
  const pending = !piece.decision && !r.prepared && !outdated;
  const hasMissing = (r.prepared?.missing ?? []).length > 0;
  const hasOutboundDraft = r.isEmail || initialBody.trim().length > 0 || draftText.trim().length > 0;
  const cleanSummary = normalizePieceSummary(piece.summary);
  const isDirty =
    draftText !== initialBody ||
    draftSubject !== initialSubject ||
    draftTo.trim() !== initialTo.trim() ||
    draftCc.trim() !== initialCc.trim() ||
    structuredDirty;

  const currentEdits = () => ({
    body: draftText,
    subject: draftSubject,
    to: splitRecipients(draftTo),
    cc: splitRecipients(draftCc),
  });

  const handleApprovePiece = async () => {
    setStructuredError(null);
    if (structuredModel && structuredDirty && initialStructured) {
      setSavingStructured(true);
      try {
        const serialized = serializeMalleableDraftToChange(structuredModel);
        const updatedJob = await decideAssistPiece(job.job_id, piece.n, {
          decision: "edited",
          text: draftText || cleanSummary || piece.title,
          edits: { [String(initialStructured.proposalIndex)]: serialized },
        });
        onJob(updatedJob);
        setStructuredDirty(false);
      } catch (e) {
        setStructuredError(plainError(e));
        setSavingStructured(false);
        return;
      } finally {
        setSavingStructured(false);
      }
    }
    await r.approve(hasOutboundDraft ? currentEdits() : undefined);
  };

  const dirtyKey = `piece:${job.job_id}:${piece.n}`;
  const unsaved = isDirty && pending && !readOnly;
  useEffect(() => {
    markDraftDirty(dirtyKey, unsaved);
    return () => markDraftDirty(dirtyKey, false);
  }, [dirtyKey, unsaved]);

  const askOptions = (piece.ask?.options ?? []).filter((o) => (o.reply ?? "").trim() || (o.label ?? "").trim());
  const pickOption = (reply: string, label: string) => {
    setPrevBeforeRefine(draftText);
    setDraftText(reply);
    setPreviewMode(false);
    tell({ text: `Using "${label}" as the draft. Edit it, then approve.` });
  };

  const copyDraft = () => {
    if (!draftText.trim()) return;
    void navigator.clipboard?.writeText(draftText);
    setCopied(true);
    tell({ text: `Copied draft: ${piece.title}` });
    setTimeout(() => setCopied(false), 1500);
  };

  const applyCustomNote = () => {
    const note = customNote.trim();
    if (!note) return;
    setPrevBeforeRefine(draftText);
    setDraftText((cur) => (cur.trim() ? `${cur.trim()}\n\n${note}` : note));
    setCustomNote("");
    setShowCustomNote(false);
    setPreviewMode(false);
    tell({ text: "Added note to draft" });
  };

  const canDismiss =
    pending ||
    (outdated && !piece.decision) ||
    r.prepared?.state === "prepared" ||
    (piece.decision !== "dismissed" && r.prepared?.state !== "confirmed" && hasMissing);

  const badgeLabel =
    piece.decision === "edited"
      ? "Edited"
      : piece.decision === "approved"
        ? r.prepared?.state === "confirmed"
          ? "Sent"
          : "Prepared"
        : piece.decision
          ? piece.decision[0].toUpperCase() + piece.decision.slice(1)
          : outdated
            ? "Out of date"
            : "Waiting for you";
  const badgeTone =
    piece.decision === "approved" || piece.decision === "edited"
      ? hasMissing
        ? "g-red"
        : "g-green"
      : piece.decision
        ? "g-slate"
        : "g-amber";

  const showInlineEditor = pending && !previewMode && !readOnly;
  const displayRecipients = splitRecipients(draftTo);

  const unreadInfo = useMemo(() => humanizeUnreadRecords(piece.records_unread ?? []), [piece.records_unread]);
  const cleanWarning = useMemo(() => stripInternalIds((piece.warning ?? "").trim()), [piece.warning]);
  const cleanNote = useMemo(() => stripInternalIds((piece.note ?? "").trim()), [piece.note]);
  const padX = hideWhyTrace ? "mx-4" : "mx-5";

  return (
    <article className="card overflow-clip" aria-label={piece.title} data-testid={`assist-piece-${piece.n}`}>
      <header className={`flex items-center gap-2.5 ${hideWhyTrace ? "px-4 pt-3 pb-2.5" : "px-5 pt-4 pb-3"}`}>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
            <h3 className="t-sec">{piece.title}</h3>
            {/* the system it goes through, in plain words, only when the title does not already say it */}
            {systems.filter((sys) => !piece.title.toLowerCase().includes(sys.toLowerCase())).length > 0 && (
              <span className="t-meta" data-testid="piece-systems">
                {`via ${systems.filter((sys) => !piece.title.toLowerCase().includes(sys.toLowerCase())).map((sys) => sys.charAt(0).toUpperCase() + sys.slice(1)).join(", ")}`}
              </span>
            )}
            {isDirty && pending && (
              <span className="rounded-md bg-[var(--w-accent-tint)] px-2 py-0.5 text-[11px] font-semibold text-[var(--w-accent)]" data-testid="piece-edited-badge">
                Edited
              </span>
            )}
          </div>
          {cleanSummary && hasOutboundDraft && (
            <p className="t-meta">{cleanSummary}</p>
          )}
        </div>
        {/* a piece still waiting on you says nothing about it (its Approve button is the ask); a
            decided or outdated one says where it stands */}
        {(piece.decision || outdated) && <span className={`badge ${badgeTone}`}>{badgeLabel}</span>}
      </header>

      {outdated && <PremiseChanged premise={piece.premise ?? null} />}
      {!outdated && piece.premise?.status === "unchecked" && (
        <p className={`${padX} mb-2.5 rounded-[10px] bg-[var(--w-well)] px-3 py-2 text-[13.5px] text-[var(--w-ink-2)]`} data-testid="piece-premise-unchecked">
          Its records could not be checked again{piece.premise.reason ? `: ${stripInternalIds(plain(piece.premise.reason))}` : ""}. Check them before you approve.
        </p>
      )}
      {(piece.prepared_missing ?? []).length > 0 && !piece.decision && (
        <p className={`${padX} mb-2.5 rounded-[10px] bg-[var(--w-well)] px-3 py-2 text-[13.5px] text-[var(--w-ink-2)]`} data-testid="piece-prepared-missing">
          The change prepared earlier is not on this server any more. Approving prepares it again for you to check.
        </p>
      )}
      {cleanWarning && (
        <p className={`${padX} mb-2.5 rounded-[10px] bg-[var(--w-amber-tint)] px-3 py-2 text-[13.5px] text-[var(--w-ink-2)]`} data-testid="piece-warning">
          <CircleAlert className="mr-1.5 inline size-4 align-[-3px] text-[var(--w-amber)]" aria-hidden />
          {cleanWarning}
        </p>
      )}

      {!hideWhyTrace && (
        <GlassBoxTrace
          className="mx-5 mb-3"
          testId="piece-why-evidence"
          trailTestId="piece-open-trail"
          sourcesTestId="piece-source-links"
          sources={glassBoxSources}
          extraSourceCount={glassBoxExtraCount}
          rationale={glassBoxRationale}
          alternatives={glassBoxAlternatives}
          gaps={glassBoxGaps}
          renderInline={(t) => <Inline text={t} />}
          onShowTrail={onShowTrail}
        />
      )}

      {structuredModel && (
        <div className={`${padX} mb-2.5`}>
          <MalleableDraftEditor
            model={structuredModel}
            readOnly={readOnly || !pending}
            onChange={(nextModel) => {
              setStructuredModel(nextModel);
              setStructuredDirty(true);
            }}
          />
        </div>
      )}

      {(piece.ask?.question?.trim() || askOptions.length > 0) && (
        <section className={`${padX} border-t border-[var(--w-line)] ${hideWhyTrace ? "py-2.5" : "py-4"}`} data-testid="piece-ask">
          <div className="mb-2 flex flex-wrap items-start justify-between gap-2">
            {piece.ask?.question?.trim() ? (
              <div className="min-w-0 flex-1 space-y-1">
                {(() => {
                  const q = piece.ask.question.trim();
                  if (q.length <= 110) {
                    return (
                      <p className="text-[14px] font-semibold leading-[20px] text-[var(--w-ink)]">
                        <Inline text={q} />
                      </p>
                    );
                  }
                  const m = q.match(/^(.{20,120}?[.?!])\s+([\s\S]+)$/);
                  if (m) {
                    return (
                      <>
                        <p className="text-[14px] font-semibold leading-[20px] text-[var(--w-ink)]">
                          <Inline text={m[1].trim()} />
                        </p>
                        <p className="text-[14px] font-normal leading-relaxed text-[var(--w-ink)]/90">
                          <Inline text={m[2].trim()} />
                        </p>
                      </>
                    );
                  }
                  return (
                    <p className="text-[14px] font-normal leading-relaxed text-[var(--w-ink)]/90">
                      <Inline text={q} />
                    </p>
                  );
                })()}
              </div>
            ) : (
              <p className="t-meta font-semibold text-[var(--w-ink-2)]">Options</p>
            )}
            {askOptions.length > 1 && pending && !readOnly && (
              <span className="t-meta">Swap option below to update the draft</span>
            )}
          </div>
          {askOptions.length > 0 && (
            <ul className="space-y-2" aria-label="Options to choose from">
              {askOptions.map((o, i) => (
                <li key={i} className={`well ${hideWhyTrace ? "px-3 py-2" : "px-4 py-3"}`} data-testid="piece-ask-option">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <p className="text-[14px] font-semibold text-[var(--w-ink)]">{o.label || `Option ${i + 1}`}</p>
                    {pending && !readOnly && (o.reply ?? "").trim() && (
                      <button
                        type="button"
                        className="btn btn-sm"
                        aria-pressed={draftText === o.reply}
                        onClick={() => pickOption(o.reply, o.label || `Option ${i + 1}`)}
                      >
                        {draftText === o.reply ? "In the draft" : "Use this reply"}
                      </button>
                    )}
                  </div>
                  {(o.reply ?? "").trim() && (
                    <div className="mt-1.5">
                      <Rich text={o.reply} className="!text-[13.5px]" />
                    </div>
                  )}
                </li>
              ))}
            </ul>
          )}
        </section>
      )}

      {!hasOutboundDraft ? (
        <div className={`${padX} space-y-2.5 border-t border-[var(--w-line)] ${hideWhyTrace ? "py-3" : "py-4"}`} data-testid="piece-summary-only">
          <div className="well px-3.5 py-2.5">
            <p className="t-meta mb-1 font-semibold text-[var(--w-ink-2)]">Summary / Action note</p>
            <Rich text={cleanSummary || piece.title} />
          </div>
          {pending && structuredModel && !readOnly && (
            <InPlaceRefineBar
              itemId={`${job.job_id}:${piece.n}`}
              kind="piece"
              title={piece.title}
              contextSummary={[cleanSummary, whyText].filter(Boolean).join(" ")}
              facts={evidenceHandles}
              readOnly={readOnly}
              current={{
                body: draftText || cleanSummary,
                subject: draftSubject || piece.title,
                to: splitRecipients(draftTo),
                cc: splitRecipients(draftCc),
                fxRate: structuredModel.fxRate,
                fxSource: structuredModel.fxSource,
                fxDate: structuredModel.fxDate,
                lines: structuredModel.lines.map((l) => ({
                  item: l.item,
                  packaging_note: l.packagingNote,
                  quantity: l.quantity,
                  unit_cost_cad: l.unitCostCad,
                  unit_price: l.unitPrice,
                  currency: l.priceCurrency,
                })),
              }}
              onApply={(next) => {
                if (next.body && next.body !== cleanSummary) setDraftText(next.body);
                const updatedLines = next.lines?.length
                  ? structuredModel.lines.map((l, idx) => {
                      const patch = next.lines?.[idx];
                      if (!patch) return l;
                      return {
                        ...l,
                        item: typeof patch.item === "string" && patch.item.trim() ? patch.item : l.item,
                        packagingNote:
                          typeof patch.packaging_note === "string" ? patch.packaging_note : l.packagingNote,
                        quantity: typeof patch.quantity === "number" ? patch.quantity : l.quantity,
                        unitCostCad: typeof patch.unit_cost_cad === "number" ? patch.unit_cost_cad : l.unitCostCad,
                        unitPrice: typeof patch.unit_price === "number" ? patch.unit_price : l.unitPrice,
                      };
                    })
                  : structuredModel.lines;
                setStructuredModel({
                  ...structuredModel,
                  lines: updatedLines,
                  fxRate:
                    typeof next.fxRate === "number" && next.fxRate > 0 ? next.fxRate : structuredModel.fxRate,
                  fxSource: next.fxSource !== undefined ? next.fxSource : structuredModel.fxSource,
                  fxDate: next.fxDate !== undefined ? next.fxDate : structuredModel.fxDate,
                });
                setStructuredDirty(true);
              }}
            />
          )}
        </div>
      ) : (
        <>
          {(r.isEmail || displayRecipients.length > 0 || draftSubject || draftCc) && (
            <dl className={`${padX} grid grid-cols-[68px_1fr] items-center gap-x-2.5 gap-y-1.5 border-t border-[var(--w-line)] ${hideWhyTrace ? "py-2" : "py-3"} text-[14px]`}>
              <dt className="text-[var(--w-ink-3)]">{isTeams ? "Channel" : "To"}</dt>
              <dd className="min-w-0">
                {showInlineEditor && !isTeams ? (
                  <div className="flex items-center gap-2">
                    {displayRecipients[0] && <Avatar name={cleanAvatarName(displayRecipients[0])} size={24} />}
                    <input
                      type="text"
                      value={draftTo}
                      onChange={(e) => setDraftTo(e.target.value)}
                      placeholder="Add recipient email"
                      aria-label="To"
                      data-testid="piece-to-input"
                      className="h-8 min-w-0 flex-1 rounded-[8px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2.5 text-[14px] text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
                    />
                  </div>
                ) : displayRecipients.length > 0 ? (
                  <div className="flex flex-wrap gap-2">
                    {displayRecipients.map((a) => (
                      <span key={a} className="inline-flex items-center gap-2">
                        <Avatar name={cleanAvatarName(a)} size={24} />
                        {a}
                      </span>
                    ))}
                  </div>
                ) : isTeams ? (
                  <span className="text-[var(--w-ink-2)]">Direct Teams chat</span>
                ) : (
                  <span className="text-[var(--w-ink-3)]">No recipient yet</span>
                )}
              </dd>

              {(!isTeams && (showInlineEditor || draftCc.trim().length > 0)) && (
                <>
                  <dt className="text-[var(--w-ink-3)]">Cc</dt>
                  <dd className="min-w-0">
                    {showInlineEditor ? (
                      <input
                        type="text"
                        value={draftCc}
                        onChange={(e) => setDraftCc(e.target.value)}
                        placeholder="Optional CC emails"
                        aria-label="Cc"
                        data-testid="piece-cc-input"
                        className="h-8 w-full rounded-[8px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2.5 text-[14px] text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
                      />
                    ) : (
                      <span>{draftCc}</span>
                    )}
                  </dd>
                </>
              )}

              {(!isTeams && (showInlineEditor || draftSubject.trim().length > 0)) && (
                <>
                  <dt className="text-[var(--w-ink-3)]">Subject</dt>
                  <dd className="min-w-0">
                    {showInlineEditor ? (
                      <input
                        type="text"
                        value={draftSubject}
                        onChange={(e) => setDraftSubject(e.target.value)}
                        placeholder="Subject"
                        aria-label="Subject"
                        data-testid="piece-subject-input"
                        className="h-8 w-full rounded-[8px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2.5 text-[14px] font-semibold text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
                      />
                    ) : (
                      <span className="font-semibold">{draftSubject}</span>
                    )}
                  </dd>
                </>
              )}
            </dl>
          )}

          <div className={`${padX} border-t border-[var(--w-line)] ${hideWhyTrace ? "py-2.5" : "py-4"}`}>
            {showInlineEditor ? (
              <div className="space-y-1.5">
                <label htmlFor={`piece-edit-${job.job_id}-${piece.n}`} className="sr-only">
                  Edit prepared draft
                </label>
                <textarea
                  id={`piece-edit-${job.job_id}-${piece.n}`}
                  data-testid="piece-body-input"
                  value={draftText}
                  onChange={(e) => setDraftText(e.target.value)}
                  rows={
                    hideWhyTrace
                      ? Math.max(4, Math.min(7, draftText.split("\n").length + 1))
                      : Math.max(5, Math.min(14, draftText.split("\n").length + 1))
                  }
                  placeholder="Write or adjust the message before approving..."
                  className="t-read block w-full resize-y rounded-[10px] border border-[var(--w-line-2)] bg-[var(--w-canvas)] p-2.5 outline-none focus:border-[var(--w-accent)]"
                />
                {isDirty && (
                  <div className="flex items-center justify-end gap-2">
                    <button
                      type="button"
                      className="btn btn-quiet btn-sm"
                      onClick={() => {
                        setDraftTo(initialTo);
                        setDraftCc(initialCc);
                        setDraftSubject(initialSubject);
                        setDraftText(initialBody);
                        setPrevBeforeRefine(null);
                        setStructuredModel(initialStructured?.model ?? null);
                        setStructuredDirty(false);
                      }}
                    >
                      Reset edits
                    </button>
                  </div>
                )}
              </div>
            ) : (
              <Rich text={draftText} />
            )}
          </div>

          {pending && (hasOutboundDraft || Boolean(structuredModel)) && !readOnly && (
            <div className={`${padX} mb-2.5 space-y-1.5`} data-testid="piece-refine-chips">
              <InPlaceRefineBar
                itemId={`${job.job_id}:${piece.n}`}
                kind="piece"
                title={piece.title}
                contextSummary={[cleanSummary, whyText].filter(Boolean).join(" ")}
                facts={evidenceHandles}
                readOnly={readOnly}
                current={{
                  body: draftText,
                  subject: draftSubject,
                  to: splitRecipients(draftTo),
                  cc: splitRecipients(draftCc),
                  fxRate: structuredModel?.fxRate ?? null,
                  fxSource: structuredModel?.fxSource ?? "",
                  fxDate: structuredModel?.fxDate ?? "",
                  lines: structuredModel
                    ? structuredModel.lines.map((l) => ({
                        item: l.item,
                        packaging_note: l.packagingNote,
                        quantity: l.quantity,
                        unit_cost_cad: l.unitCostCad,
                        unit_price: l.unitPrice,
                        currency: l.priceCurrency,
                      }))
                    : undefined,
                }}
                onApply={(next) => {
                  setPrevBeforeRefine(draftText);
                  setDraftText(next.body);
                  setDraftSubject(next.subject);
                  setDraftTo(next.to.join(", "));
                  setDraftCc(next.cc.join(", "));
                  setPreviewMode(false);
                  if (structuredModel) {
                    const updatedLines = next.lines?.length
                      ? structuredModel.lines.map((l, idx) => {
                          const patch = next.lines?.[idx];
                          if (!patch) return l;
                          return {
                            ...l,
                            item: typeof patch.item === "string" && patch.item.trim() ? patch.item : l.item,
                            packagingNote:
                              typeof patch.packaging_note === "string" ? patch.packaging_note : l.packagingNote,
                            quantity: typeof patch.quantity === "number" ? patch.quantity : l.quantity,
                            unitCostCad: typeof patch.unit_cost_cad === "number" ? patch.unit_cost_cad : l.unitCostCad,
                            unitPrice: typeof patch.unit_price === "number" ? patch.unit_price : l.unitPrice,
                          };
                        })
                      : structuredModel.lines;
                    const fxRateNext =
                      typeof next.fxRate === "number" && next.fxRate > 0 ? next.fxRate : structuredModel.fxRate;
                    const fxSourceNext = next.fxSource !== undefined ? next.fxSource : structuredModel.fxSource;
                    const fxDateNext = next.fxDate !== undefined ? next.fxDate : structuredModel.fxDate;
                    setStructuredModel({
                      ...structuredModel,
                      lines: updatedLines,
                      fxRate: fxRateNext,
                      fxSource: fxSourceNext,
                      fxDate: fxDateNext,
                    });
                    setStructuredDirty(true);
                  }
                }}
              />
              <div className="flex flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  onClick={() => setShowCustomNote((v) => !v)}
                  className="rounded-md border border-[var(--w-line)] bg-[var(--w-well)]/70 px-2.5 py-0.5 text-[12px] font-medium text-[var(--w-ink-2)] transition-colors hover:border-[var(--w-accent)] hover:text-[var(--w-ink)] cursor-pointer"
                >
                  + Add line
                </button>
                {prevBeforeRefine !== null && (
                  <button
                    type="button"
                    onClick={() => {
                      setDraftText(prevBeforeRefine);
                      setPrevBeforeRefine(null);
                    }}
                    className="rounded-md px-2 py-0.5 text-[12px] font-semibold text-[var(--w-accent)] hover:underline cursor-pointer"
                  >
                    Undo
                  </button>
                )}
              </div>
              {showCustomNote && (
                <div className="flex items-center gap-2">
                  <input
                    type="text"
                    value={customNote}
                    onChange={(e) => setCustomNote(e.target.value)}
                    onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); applyCustomNote(); } }}
                    placeholder="Add a quick line or instruction to append..."
                    aria-label="Add a line to the draft"
                    className="h-8 flex-1 rounded-[8px] border border-[var(--w-line-2)] bg-[var(--w-canvas)] px-2.5 text-[13px] outline-none focus:border-[var(--w-accent)]"
                  />
                  <button type="button" className="btn btn-sm" onClick={applyCustomNote} disabled={!customNote.trim()}>
                    Apply
                  </button>
                </div>
              )}
            </div>
          )}
        </>
      )}

      {(piece.held_back ?? []).length > 0 && (
        <ul className={`${padX} mb-2.5 space-y-1 text-[13.5px] text-[var(--w-ink-2)]`} data-testid="piece-held-back">
          {(piece.held_back ?? []).map((h, i) => (
            <li key={i}>
              A message to {(h.to ?? []).join(", ") || "someone"} was held back{h.why ? `: ${stripInternalIds(plain(h.why))}` : ""}. Write it yourself if it should go.
            </li>
          ))}
        </ul>
      )}

      {(piece.todos ?? []).length > 0 && (
        <div className={`${padX} mb-2.5`} data-testid="piece-todos">
          <TodoSteps todos={(piece.todos ?? []).map((t) => ({ system: t.system ?? "", record: t.record ?? "", what: t.what ?? "" }))} />
        </div>
      )}

      {cleanNote && <p className={`${padX} mb-2.5 t-meta`} data-testid="piece-note">{cleanNote}</p>}

      {!hideWhyTrace && (unreadInfo.readable.length > 0 || unreadInfo.hiddenCount > 0) && (
        <p className="mx-5 mb-3 text-[14px] text-[var(--w-ink-2)]" data-testid="piece-records-unread">
          {unreadInfo.readable.length > 0
            ? `The plan named ${unreadInfo.readable.join(", ")}, but nothing read for this piece shows ${unreadInfo.readable.length === 1 ? "it" : "them"}. Check before relying on it.`
            : `${unreadInfo.hiddenCount} referenced ${unreadInfo.hiddenCount === 1 ? "record was" : "records were"} not read for this piece. Check before relying on it.`}
        </p>
      )}

      {r.prepared && (
        <div className="mx-3 mb-3 space-y-2.5 rounded-[11px] bg-[var(--w-well)] px-4 py-3" data-testid="piece-prepared-box">
          <div className="flex flex-wrap items-center gap-2">
            <span className={`badge ${r.prepared.live ? "g-green" : "g-amber"}`}>{r.prepared.live ? "Runs for real" : "Dry run on this copy"}</span>
            {hasMissing && <span className="badge g-red">Needs details to send</span>}
            {r.prepared.expires && <span className="t-meta">Ready until {at(r.prepared.expires)}</span>}
          </div>
          <p className="text-[14.5px] text-[var(--w-ink-2)]">
            {hasMissing
              ? (r.prepared.missing ?? []).map(plain).join(" ")
              : r.prepared.live
                ? isTeams
                  ? "Confirming posts this reply in Teams."
                  : "Confirming sends it from your mailbox."
                : "Confirming records it; nothing leaves the building."}
          </p>
          {hasMissing && !readOnly && (
            <div className="space-y-2 border-t border-[var(--w-line)] pt-2.5" data-testid="piece-missing-fields">
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                <label className="space-y-1 text-[12.5px] text-[var(--w-ink-2)]">
                  <span className="font-medium">{isTeams ? "Channel / recipient" : "Recipient email (To)"}</span>
                  <input
                    type="text"
                    value={draftTo}
                    onChange={(e) => setDraftTo(e.target.value)}
                    placeholder={isTeams ? "Channel or person" : "name@company.com"}
                    data-testid="piece-missing-to-input"
                    className="h-8 w-full rounded-[8px] border border-[var(--w-line-2)] bg-[var(--w-canvas)] px-2.5 text-[13.5px] text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
                  />
                </label>
                {!isTeams && (
                  <label className="space-y-1 text-[12.5px] text-[var(--w-ink-2)]">
                    <span className="font-medium">Subject</span>
                    <input
                      type="text"
                      value={draftSubject}
                      onChange={(e) => setDraftSubject(e.target.value)}
                      placeholder="Email subject"
                      className="h-8 w-full rounded-[8px] border border-[var(--w-line-2)] bg-[var(--w-canvas)] px-2.5 text-[13.5px] text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
                    />
                  </label>
                )}
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  className="btn btn-sm"
                  disabled={!!r.busy}
                  onClick={() => void r.reprepareWithEdits(currentEdits())}
                >
                  {r.busy === "Update" ? "Updating..." : "Save & re-prepare"}
                </button>
              </div>
            </div>
          )}
        </div>
      )}

      {blockedExternal && (pending || hasMissing) && (
        <p
          className="mx-5 mb-3 rounded-[10px] border border-[var(--w-line)] bg-[var(--w-well)] px-3.5 py-2.5 text-[13.5px] text-[var(--w-ink-2)]"
          data-testid="piece-blocked-write-note"
        >
          {blockedExternal.reason}
        </p>
      )}

      {(r.error || structuredError) && (
        <p role="alert" className="mx-5 mb-2 rounded-[10px] bg-[var(--w-red-tint)] px-3 py-2 text-[15px] font-medium text-[var(--w-red)]">
          {structuredError || r.error}
        </p>
      )}

      <footer
        data-testid="piece-action-bar"
        className={`flex flex-wrap items-center gap-2 border-t border-border px-5 py-3 ${
          pending || r.prepared?.state === "prepared"
            ? "sticky bottom-0 z-10 bg-surface"
            : ""
        }`}
      >
        {blockedExternal && safeHref(blockedExternal.href) && (pending || hasMissing) ? (
          <>
            <a
              href={safeHref(blockedExternal.href)!}
              target="_blank"
              rel="noopener noreferrer"
              className="btn btn-primary inline-flex items-center gap-1.5"
              data-testid="piece-open-external"
            >
              <span>{blockedExternal.label}</span>
              <ExternalLink className="size-3.5" aria-hidden />
            </a>
            {pending && (
              <button
                type="button"
                className="btn"
                onClick={() => void handleApprovePiece()}
                disabled={readOnly || !!r.busy || savingStructured}
                title={readOnlyTip ?? "Mark completed once done in the external system"}
                data-testid="piece-mark-done-btn"
              >
                <Check className="size-4" />
                {r.busy === "Approve" || savingStructured ? "Saving..." : "Mark done"}
              </button>
            )}
          </>
        ) : !hasOutboundDraft && Boolean(piece.ask?.question?.trim()) && askOptions.length === 0 ? (
          pending && (
            <Link
              href="/ask?port=1"
              className="btn btn-primary inline-flex items-center gap-1.5"
              data-testid="piece-answer-in-ask-btn"
              onClick={() => {
                portToAsk(
                  assistItemPortPayload(
                    {
                      id: `${job.job_id}:${piece.n}`,
                      title: piece.title || jobTitle(job.text, job),
                      kind: "Assist question",
                      status: badgeLabel,
                      when: job.requested_at ? at(job.requested_at) : undefined,
                      summary: [piece.ask?.question?.trim(), cleanSummary, whyText ? `Why: ${whyText}` : ""].filter(Boolean).join("\n\n"),
                    },
                    {
                      isJob: true,
                      backHref: `/assist?job=${encodeURIComponent(job.job_id)}`,
                      prefillPrompt: `Answer "${piece.ask?.question?.trim()}" and draft the follow-up for "${piece.title || jobTitle(job.text, job)}".`,
                    },
                  ),
                );
              }}
            >
              <Sparkles className="size-3.5" aria-hidden />
              Answer in Ask
            </Link>
          )
        ) : (
          <>
            {pending && (
              <button
                type="button"
                className="btn btn-primary"
                onClick={() => void handleApprovePiece()}
                disabled={readOnly || !!r.busy || savingStructured}
                title={readOnlyTip}
                data-testid="piece-approve-btn"
              >
                {r.isEmail ? <Send className="size-4" /> : <Check className="size-4" />}
                {r.busy === "Approve" || savingStructured
                  ? "Preparing..."
                  : isDirty
                    ? r.isEmail
                      ? "Save & prepare"
                      : "Save & approve"
                    : r.isEmail
                      ? "Approve and prepare"
                      : "Approve"}
              </button>
            )}
            {r.prepared?.state === "prepared" && (
              <button
                type="button"
                className="btn btn-primary"
                onClick={r.confirm}
                disabled={readOnly || !!r.busy || hasMissing}
                title={hasMissing ? "Fill missing fields above before confirming, or dismiss." : readOnlyTip}
                data-testid="piece-confirm-btn"
              >
                <Send className="size-4" />
                {r.busy === "Confirm" ? "Sending..." : r.prepared.live ? "Confirm and send" : "Confirm the dry run"}
              </button>
            )}
          </>
        )}
        {r.canRetry && (
          <button type="button" className="btn" onClick={r.retry} disabled={readOnly || !!r.busy} title={readOnlyTip}>
            <RotateCcw className="size-4" />
            {r.busy === "Retry" ? "Preparing..." : "Try again"}
          </button>
        )}
        {r.prepared?.state === "confirmed" && (r.prepared.undo ?? []).length > 0 && (
          <button type="button" className="btn" onClick={r.undo} disabled={readOnly || !!r.busy} title={readOnlyTip}>
            <RotateCcw className="size-4" />
            Undo
          </button>
        )}
        {pending && hasOutboundDraft && !readOnly && (
          <button
            type="button"
            className="btn btn-quiet"
            onClick={() => setPreviewMode((v) => !v)}
            data-testid="piece-edit-toggle"
          >
            <Pencil className="size-4" />
            {previewMode ? "Edit inline" : "Preview"}
          </button>
        )}
        {draftText.trim().length > 0 && (
          <button type="button" className="btn btn-quiet" onClick={copyDraft} data-testid="piece-copy-btn">
            {copied ? <Check className="size-4" /> : <Copy className="size-4" />}
            {copied ? "Copied" : "Copy text"}
          </button>
        )}
        <Link
          href="/ask?port=1"
          data-testid="piece-refine-in-ask"
          onClick={() => {
            const draftHeader = [
              draftTo.trim() ? `To: ${draftTo.trim()}` : "",
              draftCc.trim() ? `Cc: ${draftCc.trim()}` : "",
              draftSubject.trim() ? `Subject: ${draftSubject.trim()}` : "",
            ]
              .filter(Boolean)
              .join("\n");
            const fullDraft = [draftHeader, draftText.trim()].filter(Boolean).join("\n\n");
            const summaryLines = [
              cleanSummary,
              whyText ? `Why: ${whyText}` : "",
              evidenceHandles.length > 0 ? `Sources: ${evidenceHandles.slice(0, 6).join(", ")}` : "",
            ].filter(Boolean);
            portToAsk(
              assistItemPortPayload(
                {
                  id: `${job.job_id}:${piece.n}`,
                  title: piece.title || jobTitle(job.text, job),
                  kind: isTeams ? "Teams draft" : r.isEmail ? "Email draft" : "Assist step",
                  status: badgeLabel,
                  when: job.requested_at ? at(job.requested_at) : undefined,
                  who: draftTo.trim() || undefined,
                  summary: summaryLines.join("\n\n"),
                  draft: fullDraft || undefined,
                },
                {
                  isJob: true,
                  backHref: `/assist?job=${encodeURIComponent(job.job_id)}`,
                  prefillPrompt: `Refine "${piece.title || jobTitle(job.text, job)}": verify the numbers/dates against live records and suggest any edits before I approve.`,
                },
              ),
            );
          }}
          className="btn btn-quiet inline-flex items-center gap-1"
          title="Refine this draft and verify evidence in Ask"
        >
          <Sparkles className="size-3.5" aria-hidden />
          <span>Open full thread in Ask</span>
        </Link>
        {canDismiss && (
          <button
            type="button"
            className="btn btn-quiet ml-auto"
            onClick={r.dismiss}
            disabled={readOnly || !!r.busy}
            title={readOnlyTip}
            data-testid="piece-dismiss-btn"
          >
            {r.busy === "Dismiss" ? "Dismissing..." : r.prepared ? "Cancel / Dismiss" : "Not needed"}
          </button>
        )}
      </footer>
    </article>
  );
}

/** What moved under a piece or item since it was prepared (its premise changed). */
export function PremiseChanged({ premise }: { premise: AssistPremise | null }) {
  const changed = premise?.changed ?? [];
  return (
    <div className="mx-5 mb-3 rounded-[10px] bg-[var(--w-amber-tint)] px-3 py-2.5 text-[14px] text-[var(--w-ink)]" role="status" data-testid="piece-outdated">
      <p className="font-semibold">Out of date: a record this was prepared from has changed since.</p>
      {changed.length > 0 && (
        <ul className="mt-1.5 space-y-1">
          {changed.map((c) => (
            <li key={c.record_id}>
              <span className="font-medium">{c.label || c.record_id}</span>
              {c.changed_at ? `, changed ${at(c.changed_at)}` : ""}
              {(c.fields ?? []).length > 0 && ": "}
              {(c.fields ?? [])
                .map((f) => (f.shown === false ? `${f.name} changed` : `${f.name} ${f.before ?? "empty"} to ${f.after ?? "empty"}`))
                .join("; ")}
            </li>
          ))}
        </ul>
      )}
      <p className="mt-1.5 text-[13px] text-[var(--w-ink-2)]">Not ready to approve as it stands. Give Assist the job again, or mark it not needed.</p>
    </div>
  );
}

/** Who wrote an item's quoted message (optional until the
 *  generated types carry them). Your own words never read as theirs.*/
function cleanWriterName(raw: string, fallbackPerson?: string | null): string {
  const s = raw.trim();
  if (!s) return "";
  if (!s.includes("@")) return s;
  const person = (fallbackPerson ?? "").trim();
  if (person && !person.includes("@") && !/^from a system$/i.test(person) && !/^system$/i.test(person)) {
    return person;
  }
  const local = s.split("@", 1)[0].replace(/[._-]+/g, " ").trim();
  if (!local) return s;
  return local.replace(/\b\w/g, (c) => c.toUpperCase());
}

type ItemAttribution = { message_from?: string | null; message_mine?: boolean | null; person?: string | null; who?: string | null; state?: string | null; premise?: AssistPremise | null };
export function messageHeading(item: PreparedItem): string {
  const a = item as unknown as ItemAttribution;
  if (!item.message) return "What it asks";
  if (a.message_mine === true) return "What you wrote";
  const who = cleanWriterName(a.message_from ?? "", a.person ?? a.who);
  return who ? `What ${who} wrote` : "What they wrote";
}

export type ItemGlassBoxData = {
  sources: GlassBoxSource[];
  totalSources: number;
  rationale: string[];
  alternatives: GlassBoxAlternative[];
  gaps: string[];
  safeLinks: { label: string; href: string; external: boolean }[];
  draftUse: ReturnType<typeof draftUseOf>;
};

/** Build Glass-Box verification trace data for one PreparedItem (shared by inline Item and /assist Why & Sources tab). */
export function buildItemGlassBox(
  item: PreparedItem,
  structuredItemTotals?: ReturnType<typeof computeMalleableDraftTotals> | null,
): ItemGlassBoxData {
  const seen = new Set<string>();
  const safeLinks: { label: string; href: string; external: boolean }[] = [];
  for (const l of item.links ?? []) {
    const dest = safeHref(l.href);
    if (!dest || seen.has(dest)) continue;
    seen.add(dest);
    const external = /^https?:\/\//i.test(dest);
    safeLinks.push({
      label: external ? externalOpenLabel(dest, l.label) : l.label,
      href: dest,
      external,
    });
  }

  const itemAttr = item as unknown as ItemAttribution;
  const sources: GlassBoxSource[] = [];
  for (const l of safeLinks) {
    sources.push({
      key: l.href,
      label: stripInternalIds(l.label) || l.label,
      kindLabel: classifyGlassBoxSourceKind(l.label, l.href),
      extHref: l.external ? l.href : null,
      extLabel: l.external ? l.label : undefined,
      appHref: !l.external ? l.href : null,
    });
  }
  for (const doc of item.prepared_documents ?? []) {
    const lbl = stripInternalIds((doc.name || doc.summary || "Prepared file").trim()) || "Prepared file";
    const href = doc.download_url || (doc.file_id ? `/api/instruct/files/${encodeURIComponent(doc.file_id)}` : null);
    sources.push({
      key: `doc:${doc.file_id || lbl}`,
      label: lbl,
      kindLabel: classifyGlassBoxSourceKind(lbl, href),
      appHref: href,
    });
  }

  const rationale: string[] = [];
  const whyText = stripInternalIds((item.why ?? "").trim());
  if (whyText) rationale.push(whyText);
  const askText = stripInternalIds((item.ask ?? "").trim());
  if (askText && askText !== (item.summary ?? "").trim()) rationale.push(askText);
  for (const f of item.facts ?? []) {
    const cleanF = stripInternalIds(f.trim());
    if (cleanF) rationale.push(cleanF);
  }
  const noteText = stripInternalIds((item.note ?? "").trim());
  if (noteText) rationale.push(noteText);

  const alternatives: GlassBoxAlternative[] = (item.options ?? [])
    .filter((o) => (o.label ?? "").trim())
    .map((o) => ({
      label: o.label.trim(),
      status: "considered" as const,
      detail: o.reply ? o.reply.slice(0, 110) : undefined,
    }));

  const resolvedTotals =
    structuredItemTotals !== undefined
      ? structuredItemTotals
      : (() => {
          const ext = extractStructuredDraftFromItem(item);
          return ext ? computeMalleableDraftTotals(ext) : null;
        })();

  const gaps: string[] = [];
  if (itemAttr.state === "unverified") {
    gaps.push("Underlying source state is marked unverified. Check the linked record before sending.");
  }
  if (itemAttr.state === "outdated" || itemAttr.premise?.status === "changed") {
    gaps.push("A cited record changed after this draft was prepared.");
  }
  if (itemAttr.premise?.status === "unchecked") {
    const reason = itemAttr.premise.reason ? stripInternalIds(plain(itemAttr.premise.reason)) : "";
    gaps.push(`Records could not be re-checked${reason ? `: ${reason}` : ""}.`);
  }
  if (item.plan_status === "failed") {
    gaps.push(stripInternalIds(item.plan_reason?.trim() || "") || "Draft generation did not finish cleanly; review before acting.");
  }
  if (resolvedTotals?.isNegativeMargin) {
    gaps.push("Preliminary draft has a negative gross margin.");
  } else if (resolvedTotals?.isThinMargin) {
    gaps.push("Preliminary draft margin is below 20%.");
  }
  if (resolvedTotals?.fxUnattributed) {
    gaps.push("FX rate source or date is unattributed.");
  }

  return {
    sources,
    totalSources: sources.length,
    rationale,
    alternatives,
    gaps: Array.from(new Set(gaps)),
    safeLinks,
    draftUse: draftUseOf(item),
  };
}

/* ---------- a message or task Assist found ---------- */
export function Item({
  item,
  onStep,
  onGone,
  onShowTrail,
  hideWhyTrace = false,
}: {
  item: PreparedItem;
  onStep: (s: Step) => void;
  onGone: (id: string, what: string, meta?: ItemDecisionMeta) => void;
  onShowTrail?: () => void;
  hideWhyTrace?: boolean;
}) {
  const { tell } = useW();
  const itemDirtyKey = `item:${item.item_id}`;
  // a decided item leaves the list: its reply is no longer an unsaved draft
  const r = useItem(item, onStep, (id, what, meta) => {
    markDraftDirty(itemDirtyKey, false);
    onGone(id, what, meta);
  });
  const [readOnly, setReadOnly] = useState(false);
  const [copied, setCopied] = useState(false);
  const [localHandedTo, setLocalHandedTo] = useState<string | null>(null);
  const itemUnsaved = r.isReply && !readOnly && r.text !== (item.body ?? "");
  useEffect(() => {
    markDraftDirty(itemDirtyKey, itemUnsaved);
    return () => markDraftDirty(itemDirtyKey, false);
  }, [itemDirtyKey, itemUnsaved]);
  useEffect(() => {
    setReadOnly(Boolean(viewingAs()));
    return onViewingAs(() => setReadOnly(Boolean(viewingAs())));
  }, []);
  useEffect(() => {
    setLocalHandedTo(null);
  }, [item.item_id]);
  const readOnlyTip = readOnly ? "Read-only while viewing as someone else" : undefined;
  // a choice carried forward: the reply or change is drafted from it, for you to confirm
  const [carrying, setCarrying] = useState(false);
  const [carryNote, setCarryNote] = useState<string | null>(null);
  const isInternalExplanationAsk = (s: string) =>
    /\b(?:read\s+and\s+explain|explain\s+(?:them|this|it|that|these)|summarize|summarise|break\s+(?:this|it|them)\s+down|tell\s+me\s+(?:about|what))\b/i.test(s) ||
    (/^(?:can\s+you|could\s+you|would\s+you|what\s+does|what\s+are)\b/i.test(s) && /\b(?:for\s+me|to\s+me|explain|summarize|mean)\b/i.test(s));
  const carry = async (line: string) => {
    const trimmed = line.trim().slice(0, 950);
    if (!trimmed) return;
    setCarrying(true);
    setCarryNote(null);
    try {
      const out = await replyFromLine(item.item_id, trimmed);
      const written = (out.decision?.text ?? "").trim();
      invalidateAssistCaches();
      if (written && r.isReply && !isInternalExplanationAsk(trimmed)) {
        r.edit(written);
        setCarryNote("Drafted from your choice. Check it, then send.");
      } else if (written) {
        setCarryNote(written);
      } else {
        setCarryNote("Drafting from your choice. The draft shows here when it is ready; nothing is sent until you confirm it.");
      }
      tell({ text: `Drafting from your choice: ${itemTitle(item)}` });
    } catch (e) {
      setCarryNote(`Could not carry that choice forward: ${userMessage(e)}`);
    } finally {
      setCarrying(false);
    }
  };
  const chooseReplyOption = (o: DecisionOption) => {
    if ((o.reply ?? "").trim()) r.edit(o.reply ?? "");
    else void carry(`My answer: ${o.label}`);
  };

  const externalAction = useMemo(() => resolveItemExternalAction(item), [item]);
  const initialStructuredItem = useMemo(() => extractStructuredDraftFromItem(item), [item]);
  const [structuredItemModel, setStructuredItemModel] = useState<MalleableDraftModel | null>(() => initialStructuredItem);
  useEffect(() => {
    setStructuredItemModel(initialStructuredItem);
  }, [initialStructuredItem, item.item_id]);
  const structuredItemTotals = useMemo(
    () => (structuredItemModel ? computeMalleableDraftTotals(structuredItemModel) : null),
    [structuredItemModel],
  );
  const itemAttr = item as unknown as ItemAttribution;
  const itemGlassBox = useMemo(
    () => buildItemGlassBox(item, structuredItemTotals),
    [item, structuredItemTotals],
  );
  const {
    sources: itemGlassBoxSources,
    rationale: itemGlassBoxRationale,
    alternatives: itemGlassBoxAlternatives,
    gaps: itemGlassBoxGaps,
    safeLinks,
    draftUse,
  } = itemGlassBox;
  const cleanTitle = itemTitle(item);
  const copyReply = () => {
    if (!r.text.trim()) return;
    void navigator.clipboard?.writeText(r.text);
    setCopied(true);
    tell({ text: `Copied draft: ${cleanTitle}` });
    setTimeout(() => setCopied(false), 1500);
  };
  const portItemToAsk = () => {
    const factLines = (item.facts ?? []).slice(0, 8).map((f) => `- ${f}`).join("\n");
    const linkLines = safeLinks.slice(0, 6).map((l) => `- ${l.label}: ${l.href}`).join("\n");
    portToAsk(
      assistItemPortPayload(
        {
          id: item.item_id,
          title: cleanTitle,
          kind: item.category_label || item.kind,
          status: item.state || undefined,
          when: at(item.created_at),
          who: item.sender || undefined,
          summary: [item.ask, item.summary || item.message, factLines, linkLines].filter(Boolean).join("\n\n"),
          draft: r.text || item.body || undefined,
        },
        {
          isJob: false,
          backHref: `/assist?item=${encodeURIComponent(item.item_id)}`,
          prefillPrompt: `Refine "${cleanTitle}": verify the facts and dates against live records and adjust the draft before I send.`,
        },
      ),
    );
  };

  const rawContext = (item.message || item.summary || "").trim();
  const normCmp = (s: string) => s.toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
  const titleCmp = normCmp(itemTitle(item));
  const ctxCmp = normCmp(rawContext);
  const showContextBox = Boolean(rawContext) && ctxCmp !== titleCmp && !(titleCmp && ctxCmp.length >= 12 && titleCmp.includes(ctxCmp));

  return (
    <div className={hideWhyTrace ? "space-y-3.5" : "space-y-5"}>
      <HandedBanner handedFrom={item.handed_from} handedTo={localHandedTo ?? item.handed_to} />
      {itemAttr.state === "outdated" && (
        <div className="-mx-5"><PremiseChanged premise={itemAttr.premise ?? null} /></div>
      )}
      {showContextBox && (
        <section className={`well ${hideWhyTrace ? "px-3.5 py-2.5" : "px-5 py-4"}`}>
          <p className="t-meta" data-testid="item-message-heading">{messageHeading(item)}</p>
          <div className="mt-1.5">
            <Rich text={rawContext} />
          </div>
        </section>
      )}
      {hideWhyTrace && (
        <section className="space-y-1.5 px-0.5" data-testid="item-why-top">
          {item.why && (
            <p className="text-[13.5px] leading-[20px] text-[var(--w-ink-2)]">
              <span className="font-semibold text-[var(--w-ink)]">Why: </span>
              {stripInternalIds(item.why)}
            </p>
          )}
          <CardEvidencePanel itemId={item.item_id} top={2} />
        </section>
      )}
      {!hideWhyTrace && (
        <GlassBoxTrace
          testId="item-why-evidence"
          trailTestId="item-open-trail"
          sourcesTestId="item-source-links"
          sources={itemGlassBoxSources}
          rationale={itemGlassBoxRationale}
          alternatives={itemGlassBoxAlternatives}
          gaps={itemGlassBoxGaps}
          renderInline={(t) => <Inline text={t} />}
          onShowTrail={onShowTrail}
          footerSlot={<DraftUse use={draftUse} />}
          sourcesSlot={<CardEvidencePanel itemId={item.item_id} />}
        />
      )}
      {structuredItemModel && (
        <MalleableDraftEditor
          model={structuredItemModel}
          readOnly={readOnly}
          onChange={(nextModel) => {
            setStructuredItemModel(nextModel);
          }}
        />
      )}
      <PreparedOutputs item={item} />
      <TodoSteps todos={item.todos ?? []} />
      {r.isReply ? (
        <section className="card overflow-clip">
          <div className={`space-y-1 ${hideWhyTrace ? "px-4 pt-3" : "px-5 pt-4"}`}>
            <p className="flex flex-wrap items-center gap-2 text-[14.5px]">
              <span className="text-[var(--w-ink-3)]">Reply to</span>
              {(item.to.length ? item.to : [item.sender]).filter(Boolean).map((a) => (
                <span key={a} className="inline-flex items-center gap-1.5 font-medium">
                  <Avatar name={cleanAvatarName(a)} size={24} />
                  {a}
                </span>
              ))}
            </p>
            {(item.cc ?? []).length > 0 && (
              <p className="text-[13px] text-[var(--w-ink-3)]">
                Cc: <span className="text-[var(--w-ink-2)]">{item.cc.join(", ")}</span>
              </p>
            )}
          </div>
          {(item.options ?? []).length > 0 && (
            <div className={`space-y-1.5 ${hideWhyTrace ? "px-4 pt-3 pb-1" : "px-5 pt-4 pb-1"}`}>
              <DecisionOptions
                question={item.kind === "your_call" ? item.ask : null}
                options={item.options ?? []}
                chosenReply={r.text}
                onChoose={chooseReplyOption}
                onOther={(text) => void carry(text)}
                busy={carrying || !!r.busy}
                readOnly={readOnly}
                readOnlyTip={readOnlyTip}
                testId="item-options"
              />
              {carryNote && <p className="whitespace-pre-wrap text-[12.5px] leading-relaxed text-[var(--w-ink-2)]" role="status">{carryNote}</p>}
            </div>
          )}
          <label htmlFor={`wr-${item.item_id}`} className="sr-only">Reply</label>
          <textarea
            id={`wr-${item.item_id}`}
            name="reply"
            value={r.text}
            onChange={(e) => r.edit(e.target.value)}
            rows={hideWhyTrace ? 5 : 6}
            placeholder={item.plan_status === "stale" ? "Writing the reply from everything they shared. It shows here when it is ready." : "Write the reply..."}
            className={`t-read block w-full resize-y bg-transparent outline-none placeholder:text-[var(--w-ink-3)] ${hideWhyTrace ? "px-4 py-3" : "px-5 py-4"}`}
          />
          {!readOnly && (
            <div className={hideWhyTrace ? "mx-4 mb-2.5" : "mx-5 mb-3"}>
              <InPlaceRefineBar
                itemId={item.item_id}
                kind="item"
                title={cleanTitle}
                contextSummary={[item.ask, item.summary].filter(Boolean).join(" ")}
                facts={item.facts ?? []}
                readOnly={readOnly}
                current={{
                  body: r.text,
                  subject: item.subject ?? "",
                  to: item.to ?? [],
                  cc: item.cc ?? [],
                }}
                onApply={(next) => {
                  r.edit(next.body);
                }}
              />
            </div>
          )}
          {r.error && <p role="alert" className="mx-5 mb-2 rounded-[10px] bg-[var(--w-red-tint)] px-3 py-2 text-[15px] font-medium text-[var(--w-red)]">{r.error}</p>}
          <footer data-testid="item-action-bar" className="sticky bottom-0 z-10 flex flex-wrap items-center gap-2 border-t border-border bg-surface px-4 py-2.5">
            <button type="button" className="btn btn-primary" disabled={readOnly || !r.text.trim() || !!r.busy} title={readOnlyTip} onClick={r.send}><Send className="size-4" />{r.busy ? "Working..." : r.token ? "Confirm and send" : "Approve and send"}</button>
            <button type="button" className="btn" disabled={readOnly || !!r.busy} title={readOnlyTip} onClick={r.later}>Tomorrow</button>
            <PassToTeammate
              itemId={item.item_id}
              readOnly={readOnly}
              readOnlyTip={readOnlyTip}
              onPassed={(toName, note) => setLocalHandedTo(note ? `${toName} (${note})` : toName)}
              onTell={(text) => tell({ text })}
            />
            {r.text.trim().length > 0 && (
              <button type="button" className="btn btn-quiet" onClick={copyReply} data-testid="item-copy-btn">
                {copied ? <Check className="size-4" /> : <Copy className="size-4" />}
                {copied ? "Copied" : "Copy"}
              </button>
            )}
            <Link
              href="/ask?port=1"
              onClick={portItemToAsk}
              data-testid="item-refine-in-ask"
              className="btn btn-quiet inline-flex items-center gap-1"
              title="Open full thread in Ask"
            >
              <Sparkles className="size-3.5" aria-hidden />
              <span>Ask</span>
            </Link>
            <button type="button" className="btn btn-quiet ml-auto" disabled={readOnly || !!r.busy} title={readOnlyTip} onClick={r.drop}>Not needed</button>
          </footer>
        </section>
      ) : (
        <div className="space-y-3">
          {(item.decisions ?? []).map((d, di) => (
            <DecisionOptions
              key={`${item.item_id}:decision:${di}`}
              question={d.question}
              options={d.options}
              onChoose={(o) => void carry(`${d.question} My decision: ${o.label}`)}
              onOther={(text) => void carry(`${d.question} My decision: ${text}`)}
              busy={carrying}
              readOnly={readOnly}
              readOnlyTip={readOnlyTip}
              testId={di === 0 ? "item-decision" : `item-decision-${di}`}
            />
          ))}
          {carryNote && (item.decisions ?? []).length > 0 && (
            <p className="whitespace-pre-wrap text-[12.5px] leading-relaxed text-[var(--w-ink-2)]" role="status">{carryNote}</p>
          )}
          {externalAction && (
            <p className="rounded-[10px] border border-[var(--w-line)] bg-[var(--w-well)] px-3.5 py-2.5 text-[13.5px] text-[var(--w-ink-2)]" data-testid="item-blocked-write-note">
              {externalAction.reason}
            </p>
          )}
          <div data-testid="item-task-action-bar" className="sticky bottom-0 z-10 -mx-5 flex flex-wrap items-center gap-2 border-t border-border bg-surface px-5 py-2.5">
            {r.error && <p role="alert" className="w-full rounded-[10px] bg-[var(--w-red-tint)] px-3 py-2 text-[15px] font-medium text-[var(--w-red)]">{r.error}</p>}
            {externalAction && safeHref(externalAction.href) && (
              <a
                href={safeHref(externalAction.href)!}
                target="_blank"
                rel="noopener noreferrer"
                className="btn btn-primary inline-flex items-center gap-1.5"
                data-testid="item-open-external"
              >
                <span>{externalAction.label}</span>
                <ExternalLink className="size-3.5" aria-hidden />
              </a>
            )}
            <button type="button" className={externalAction ? "btn" : "btn btn-primary"} disabled={readOnly || !!r.busy} title={readOnlyTip} onClick={r.done}><Check className="size-4" />Mark done</button>
            <button type="button" className="btn" disabled={readOnly || !!r.busy} title={readOnlyTip} onClick={r.later}>Tomorrow</button>
            <PassToTeammate
              itemId={item.item_id}
              readOnly={readOnly}
              readOnlyTip={readOnlyTip}
              onPassed={(toName, note) => setLocalHandedTo(note ? `${toName} (${note})` : toName)}
              onTell={(text) => tell({ text })}
            />
            <Link
              href="/ask?port=1"
              onClick={portItemToAsk}
              data-testid="item-refine-in-ask"
              className="btn btn-quiet inline-flex items-center gap-1"
              title="Open full thread in Ask"
            >
              <Sparkles className="size-3.5" aria-hidden />
              <span>Ask</span>
            </Link>
            <button type="button" className="btn btn-quiet ml-auto" disabled={readOnly || !!r.busy} title={readOnlyTip} onClick={r.drop}>Not mine</button>
          </div>
        </div>
      )}
    </div>
  );
}
