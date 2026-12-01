"use client";

import { Check, CircleAlert, Copy, ExternalLink, FileSearch, Mail, MessageSquare, Pencil, RotateCcw, Send, ShieldCheck, Sparkles, UserRound } from "@/lib/icons";
import { Fragment, useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { suggest, type AssistJob, type AssistPiece, type PreparedItem } from "@/lib/api";
import { onViewingAs, viewingAs } from "@/lib/view-as";
import { at, money, plain } from "../(main)/live";
import type { Series, Step } from "../_core/data";
import { MC_TASKS, quickRef, refText, useRefs, withSearch, type RecordRef } from "../_core/records";
import { usePiece, useItem, type ItemDecisionMeta } from "../_core/run";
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
  if (k === "task") return <a href={MC_TASKS + id} target="_blank" rel="noreferrer" title={`Open ${id} in Mission Control`} className={cls} style={style}><i />{id}</a>;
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
  const parts: React.ReactNode[] = [];
  let last = 0;
  for (const m of text.matchAll(ENTITY)) {
    let start = m.index!;
    let end = start + m[0].length;
    // Strip markdown bold wrappers directly hugging the entity token (e.g. "**BC-19094B**,")
    if (start >= last + 2 && text.slice(start - 2, start) === "**" && text.slice(end, end + 2) === "**") {
      start -= 2;
      end += 2;
    }
    let leadPunct = "";
    const before = text.slice(last, start);
    const openMatch = /([(\[])\s*$/.exec(before);
    if (openMatch) {
      leadPunct = openMatch[1];
      start -= openMatch[0].length;
    }
    if (start > last) parts.push(bolded(text.slice(last, start), parts.length));
    const after = text.slice(end);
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
  if (last < text.length) parts.push(bolded(text.slice(last), parts.length));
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
  for (let i = 0; i < n - 1; i++) d.push((p[i + 1][1] - p[i][1]) / (p[i + 1][0] - p[i][0]));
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

/** Clean redundant prefixes ("Message Teams message from Rishi" -> "Teams chat · Rishi") for Chain of Custody rows. */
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
        : <span title={label} className="min-w-0 flex-1 truncate text-[15px] font-medium">{label}</span>}
      {r.failed && <span className="badge g-slate shrink-0">Unavailable</span>}
      {r.href ? <a href={r.href} target="_blank" rel="noreferrer" title={`Open in ${r.system}${r.via ? " search" : ""}`} className="inline-flex h-7 shrink-0 items-center gap-1 rounded-[7px] px-2 text-[13px] font-semibold text-[var(--w-accent)] hover:bg-[var(--w-accent-tint)]">{r.system}<ExternalLink className="size-3.5" /></a>
          : <span className="inline-flex h-7 shrink-0 items-center px-2 text-[13px] text-[var(--w-ink-3)]">{r.system}</span>}
    </li>
  );
}
export function Trail({ entries }: { entries: Entry[] }) {
  const { openRecord } = useW();
  const [expandedEntries, setExpandedEntries] = useState<Record<string, boolean>>({});
  const fetchedHandles = useMemo(
    () =>
      entries.flatMap((e) => {
        const recs = e.records ?? [];
        const limit = expandedEntries[e.key] ? 14 : INITIAL_TRAIL_SOURCES;
        return recs.slice(0, limit);
      }),
    [entries, expandedEntries],
  );
  const refs = useRefs(fetchedHandles);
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
              <p className="flex items-baseline justify-between gap-3"><span className="text-[15px] font-semibold">{e.kind === "planned" ? `Planned: ${e.title}` : e.title}</span>{e.when && <span className="t-meta shrink-0">{at(e.when)}</span>}</p>
              {e.detail && <div className="mt-1 text-[15px] leading-[23px] text-[var(--w-ink-2)]"><Rich text={e.detail} className="!text-[15px] !leading-[23px] !text-[var(--w-ink-2)]" /></div>}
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
                  .map((h) => ({ h, r: withSearch(refs[h] ?? quickRef(h), e.queries) }))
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

/* ---------- a prepared piece: inline-editable message/email or summary note, then real steps ---------- */
type RefineMode = "shorter" | "direct" | "bullets";

const PIECE_REFINE_CHIPS: { mode: RefineMode; label: string }[] = [
  { mode: "shorter", label: "Shorter" },
  { mode: "direct", label: "More direct" },
  { mode: "bullets", label: "Bullet points" },
];

/** In-place local draft refinement so clicking Refine NEVER abandons Assist or destroys user edits. */
export function refineDraftInPlace(text: string, mode: RefineMode): string {
  const raw = text.replace(/\r/g, "").trim();
  if (!raw) return raw;
  if (mode === "shorter") {
    const lines = raw
      .split(/\n+/)
      .map((l) => l.trim())
      .filter(Boolean)
      .filter((l) => !/^(hope you(?:'re| are) doing well|i hope this email finds you|just following up to check in|please let me know if you have any questions)/i.test(l));
    const kept = lines.slice(0, 4);
    return kept.join("\n\n");
  }
  if (mode === "direct") {
    const stripped = raw
      .replace(/^(hi|hello|hey|dear)\s+[^,\n]+,\s*/i, "")
      .replace(/\b(just wanted to|I was wondering if you could|would you mind|if possible,?\s*)/gi, "")
      .replace(/\bplease let me know if you have any questions\.?/gi, "")
      .replace(/\n{3,}/g, "\n\n")
      .trim();
    return stripped ? stripped[0].toUpperCase() + stripped.slice(1) : raw;
  }
  // bullets
  const lines = raw.split(/\n+/).map((l) => l.trim()).filter(Boolean);
  if (lines.length === 1) {
    const sentences = lines[0].split(/(?<=[.!?])\s+/).map((s) => s.trim()).filter(Boolean);
    if (sentences.length > 1) return sentences.map((s) => (s.startsWith("- ") ? s : `- ${s}`)).join("\n");
  }
  return lines
    .map((l, idx) => {
      if (idx === 0 && /^(hi|hello|hey|dear)\b/i.test(l)) return l;
      if (/^(thanks|thank you|best|regards|cheers)\b/i.test(l)) return l;
      return /^[-•*]\s+/.test(l) ? l : `- ${l}`;
    })
    .join("\n");
}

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

export function Piece({ job, piece, onStep, onJob }: { job: AssistJob; piece: AssistPiece; onStep: (s: Step) => void; onJob: (j: AssistJob) => void }) {
  const { tell } = useW();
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

  useEffect(() => {
    setDraftTo(initialTo);
    setDraftCc(initialCc);
    setDraftSubject(initialSubject);
    setDraftText(initialBody);
    setPreviewMode(false);
    setPrevBeforeRefine(null);
    setCustomNote("");
    setShowCustomNote(false);
  }, [initialTo, initialCc, initialSubject, initialBody, job.job_id, piece.n]);

  const pending = !piece.decision && !r.prepared;
  const hasMissing = (r.prepared?.missing ?? []).length > 0;
  const hasOutboundDraft = r.isEmail || initialBody.trim().length > 0 || draftText.trim().length > 0;
  const cleanSummary = normalizePieceSummary(piece.summary);
  const isDirty =
    draftText !== initialBody ||
    draftSubject !== initialSubject ||
    draftTo.trim() !== initialTo.trim() ||
    draftCc.trim() !== initialCc.trim();

  const currentEdits = () => ({
    body: draftText,
    subject: draftSubject,
    to: splitRecipients(draftTo),
    cc: splitRecipients(draftCc),
  });

  const copyDraft = () => {
    if (!draftText.trim()) return;
    void navigator.clipboard?.writeText(draftText);
    setCopied(true);
    tell({ text: `Copied draft: ${piece.title}` });
    setTimeout(() => setCopied(false), 1500);
  };

  const applyRefine = (mode: RefineMode, label: string) => {
    const next = refineDraftInPlace(draftText, mode);
    if (next !== draftText) {
      setPrevBeforeRefine(draftText);
      setDraftText(next);
      setPreviewMode(false);
      tell({ text: `Refined draft (${label})` });
    }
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

  return (
    <article className="card overflow-clip" aria-label={piece.title} data-testid={`assist-piece-${piece.n}`}>
      <header className="flex items-center gap-3 px-5 pt-4 pb-3">
        <span className="glyph g-teal">{isTeams ? <MessageSquare /> : r.isEmail ? <Mail /> : <Check />}</span>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-1.5">
            <h3 className="t-sec">{piece.title}</h3>
            {systems.map((sys) => (
              <span key={sys} className="rounded-md border border-[var(--w-line)] bg-[var(--w-well)] px-2 py-0.5 text-[11px] font-medium uppercase tracking-wide text-[var(--w-ink-2)]">{sys}</span>
            ))}
            {isDirty && pending && (
              <span className="rounded-md bg-[var(--w-accent-tint)] px-2 py-0.5 text-[11px] font-semibold text-[var(--w-accent)]" data-testid="piece-edited-badge">
                Edited
              </span>
            )}
          </div>
          {cleanSummary && hasOutboundDraft && <p className="t-meta">{cleanSummary}</p>}
        </div>
        <span className={`badge ${badgeTone}`}>{badgeLabel}</span>
      </header>

      {!hasOutboundDraft ? (
        <div className="mx-5 border-t border-[var(--w-line)] py-4" data-testid="piece-summary-only">
          <div className="well px-4 py-3.5">
            <p className="t-meta mb-1.5 font-semibold text-[var(--w-ink-2)]">Summary / Action note</p>
            <Rich text={cleanSummary || piece.title} />
          </div>
        </div>
      ) : (
        <>
          {(r.isEmail || displayRecipients.length > 0 || draftSubject || draftCc) && (
            <dl className="mx-5 grid grid-cols-[76px_1fr] items-center gap-x-3 gap-y-2 border-t border-[var(--w-line)] py-3 text-[14.5px]">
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

          <div className="mx-5 border-t border-[var(--w-line)] py-4">
            {showInlineEditor ? (
              <div className="space-y-2">
                <label htmlFor={`piece-edit-${job.job_id}-${piece.n}`} className="sr-only">
                  Edit prepared draft
                </label>
                <textarea
                  id={`piece-edit-${job.job_id}-${piece.n}`}
                  data-testid="piece-body-input"
                  value={draftText}
                  onChange={(e) => setDraftText(e.target.value)}
                  rows={Math.max(5, Math.min(14, draftText.split("\n").length + 1))}
                  placeholder="Write or adjust the message before approving..."
                  className="t-read block w-full resize-y rounded-[10px] border border-[var(--w-line-2)] bg-[var(--w-canvas)] p-3 outline-none focus:border-[var(--w-accent)]"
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

          {pending && draftText.trim().length > 0 && !readOnly && (
            <div className="mx-5 mb-3 space-y-2" data-testid="piece-refine-chips">
              <div className="flex flex-wrap items-center gap-1.5">
                <span className="text-[11.5px] font-medium text-[var(--w-ink-3)]">Refine in place:</span>
                {PIECE_REFINE_CHIPS.map((chip) => (
                  <button
                    key={chip.mode}
                    type="button"
                    onClick={() => applyRefine(chip.mode, chip.label)}
                    className="rounded-md border border-[var(--w-line)] bg-[var(--w-well)]/70 px-2.5 py-0.5 text-[12px] font-medium text-[var(--w-ink-2)] transition-colors hover:border-[var(--w-accent)] hover:text-[var(--w-ink)] cursor-pointer"
                  >
                    {chip.label}
                  </button>
                ))}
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
                    Undo refine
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

      {r.error && <p role="alert" className="mx-5 mb-2 rounded-[10px] bg-[var(--w-red-tint)] px-3 py-2 text-[15px] font-medium text-[var(--w-red)]">{r.error}</p>}

      <footer
        className={`flex flex-wrap items-center gap-2 border-t border-[var(--w-line)] px-5 py-3 ${
          pending || r.prepared?.state === "prepared"
            ? "sticky bottom-0 z-10 bg-[var(--w-canvas)]/95 backdrop-blur-sm"
            : ""
        }`}
      >
        {pending && (
          <button
            type="button"
            className="btn btn-primary"
            onClick={() => void r.approve(hasOutboundDraft ? currentEdits() : undefined)}
            disabled={readOnly || !!r.busy}
            title={readOnlyTip}
            data-testid="piece-approve-btn"
          >
            {r.isEmail ? <Send className="size-4" /> : <Check className="size-4" />}
            {r.busy === "Approve"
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

/* ---------- a message or task Assist found ---------- */
export function Item({
  item,
  onStep,
  onGone,
}: {
  item: PreparedItem;
  onStep: (s: Step) => void;
  onGone: (id: string, what: string, meta?: ItemDecisionMeta) => void;
}) {
  const r = useItem(item, onStep, onGone);
  const [readOnly, setReadOnly] = useState(false);
  useEffect(() => {
    setReadOnly(Boolean(viewingAs()));
    return onViewingAs(() => setReadOnly(Boolean(viewingAs())));
  }, []);
  const readOnlyTip = readOnly ? "Read-only while viewing as someone else" : undefined;
  return (
    <div className="space-y-5">
      {(item.message || item.summary) && (
        <section className="well px-5 py-4">
          <p className="t-meta">{item.message ? "What they wrote" : "What it asks"}</p>
          <div className="mt-1.5"><Rich text={item.message || item.summary || ""} /></div>
        </section>
      )}
      {item.facts?.length > 0 && <ul className="space-y-1.5 text-[15px] text-[var(--w-ink-2)]">{item.facts.map((f, i) => <li key={i} className="flex gap-2"><UserRound className="mt-1 size-4 shrink-0 text-[var(--w-ink-3)]" /><Inline text={f} /></li>)}</ul>}
      {r.isReply ? (
        <section className="card overflow-clip">
          <p className="flex flex-wrap items-center gap-2 px-5 pt-4 text-[15px]"><span className="text-[var(--w-ink-3)]">Reply to</span>{(item.to.length ? item.to : [item.sender]).map((a) => <span key={a} className="inline-flex items-center gap-1.5 font-medium"><Avatar name={cleanAvatarName(a)} size={24} />{a}</span>)}</p>
          {(item.options ?? []).length > 0 && (
            <div className="px-5 pt-3">
              <div role="radiogroup" aria-label="Choose a reply" className="seg">
                {(item.options ?? []).map((o) => <button key={o.label} type="button" role="radio" aria-checked={r.text === o.reply} aria-selected={r.text === o.reply} onClick={() => r.edit(o.reply)}>{o.label}</button>)}
              </div>
            </div>
          )}
          <label htmlFor={`wr-${item.item_id}`} className="sr-only">Reply</label>
          <textarea id={`wr-${item.item_id}`} name="reply" value={r.text} onChange={(e) => r.edit(e.target.value)} rows={6} placeholder="Write the reply..." className="t-read block w-full resize-y bg-transparent px-5 py-4 outline-none placeholder:text-[var(--w-ink-3)]" />
          {r.error && <p role="alert" className="mx-5 mb-2 rounded-[10px] bg-[var(--w-red-tint)] px-3 py-2 text-[15px] font-medium text-[var(--w-red)]">{r.error}</p>}
          <footer className="sticky bottom-0 z-10 flex flex-wrap items-center gap-2 border-t border-[var(--w-line)] bg-[var(--w-canvas)]/95 px-5 py-3 backdrop-blur-sm">
            <button type="button" className="btn btn-primary" disabled={readOnly || !r.text.trim() || !!r.busy} title={readOnlyTip} onClick={r.send}><Send className="size-4" />{r.busy ? "Working..." : r.token ? "Confirm and send" : "Approve and send"}</button>
            <button type="button" className="btn" disabled={readOnly || !!r.busy} title={readOnlyTip} onClick={r.later}>Tomorrow</button>
            <button type="button" className="btn btn-quiet ml-auto" disabled={readOnly || !!r.busy} title={readOnlyTip} onClick={r.drop}>Not needed</button>
          </footer>
        </section>
      ) : (
        <div className="flex flex-wrap items-center gap-2">
          {r.error && <p role="alert" className="w-full rounded-[10px] bg-[var(--w-red-tint)] px-3 py-2 text-[15px] font-medium text-[var(--w-red)]">{r.error}</p>}
          <button type="button" className="btn btn-primary" disabled={readOnly || !!r.busy} title={readOnlyTip} onClick={r.done}><Check className="size-4" />Mark done</button>
          <button type="button" className="btn" disabled={readOnly || !!r.busy} title={readOnlyTip} onClick={r.later}>Tomorrow</button>
          <button type="button" className="btn btn-quiet" disabled={readOnly || !!r.busy} title={readOnlyTip} onClick={r.drop}>Not mine</button>
        </div>
      )}
    </div>
  );
}
