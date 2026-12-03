"use client";

import { Fragment, useState, type CSSProperties } from "react";
import { suggest, type AssistPremise, type PreparedItem } from "@/lib/api";
import { MC_TASKS } from "../_core/records";
import { useW } from "./shell";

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

const KIND_WORD: Record<string, string> = {
  batch: "Batch",
  order: "Order",
  invoice: "Invoice",
  po: "Purchase order",
  task: "Task",
  other: "Record",
};

export function Chip({ id, large, tightLeft, tightRight }: { id: string; large?: boolean; tightLeft?: boolean; tightRight?: boolean }) {
  const { openRecord } = useW();
  const [busy, setBusy] = useState(false);
  const k = kindOf(id);
  const cls = `chip k-${k}${large ? " chip-lg" : ""}`;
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
    return (
      <a href={MC_TASKS + id} target="_blank" rel="noreferrer" title={`Open ${id} in Mission Control`} className={cls} style={style}>
        <i />
        {id}
      </a>
    );
  }
  return (
    <button
      type="button"
      title={`${KIND_WORD[k]} ${id}: open the record`}
      disabled={busy}
      className={cls}
      style={style}
      onClick={async () => {
        setBusy(true);
        try {
          const r = await suggest(id, undefined, 3);
          const hit = r.suggestions.find((s) => s.match === "exact") ?? r.suggestions[0];
          if (hit) openRecord(hit.object_id, hit.open_url);
        } finally {
          setBusy(false);
        }
      }}
    >
      <i />
      {id}
    </button>
  );
}

const bolded = (s: string, k: number) => {
  const bits = s.split(/\*\*(.+?)\*\*/g);
  return <Fragment key={`t${k}`}>{bits.map((b, i) => (i % 2 ? <strong key={i} className="font-semibold">{b}</strong> : b))}</Fragment>;
};

export function Inline({ text }: { text: string }) {
  const parts: React.ReactNode[] = [];
  let last = 0;
  for (const m of text.matchAll(ENTITY)) {
    let start = m.index!;
    let end = start + m[0].length;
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

const KV = /^([A-Z][A-Za-z0-9 ,'/()&.-]{1,34}):\s+(.+)$/;

export function Rich({ text, className = "" }: { text: string; className?: string }) {
  const blocks = text.replace(/\r/g, "").split(/\n{2,}/).map((b) => b.split("\n").map((l) => l.trimEnd()).filter((l) => l.trim()));
  const list = (lines: string[], key: string) => (
    <ul key={key} className="space-y-1.5">
      {lines.map((l, i) => {
        const t = l.replace(/^\s*[-•*]\s+/, "");
        const kv = /^([^:]{2,32}):\s+(.+)$/.exec(t);
        return (
          <li key={i} className="grid grid-cols-[14px_1fr] gap-2">
            <span aria-hidden className="mt-[10px] size-[5px] rounded-full bg-[var(--w-ink-3)]" />
            <span>{kv ? <><span className="font-semibold"><Inline text={kv[1]} />:</span> <Inline text={kv[2]} /></> : <Inline text={t} />}</span>
          </li>
        );
      })}
    </ul>
  );
  const mixed = (lines: string[], key: string) => {
    const out: React.ReactNode[] = [];
    let run: string[] = [];
    const flush = () => {
      if (run.length) {
        out.push(list(run, `${key}l${out.length}`));
        run = [];
      }
    };
    lines.forEach((l, i) => {
      if (/^\s*[-•*]\s+/.test(l)) run.push(l);
      else {
        flush();
        out.push(<p key={`${key}p${i}`}><Inline text={l} /></p>);
      }
    });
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
              {lines.map((l, i) => {
                const m = KV.exec(l)!;
                return (
                  <Fragment key={i}>
                    <dt className="text-[var(--w-ink-3)]"><Inline text={m[1]} /></dt>
                    <dd><Inline text={m[2]} /></dd>
                  </Fragment>
                );
              })}
            </dl>
          );
        }
        if (lines.some((l) => /^\s*[-•*]\s+/.test(l))) return <div key={bi} className="space-y-2">{mixed(lines, `m${bi}`)}</div>;
        return <p key={bi} className="whitespace-pre-line"><Inline text={lines.join("\n")} /></p>;
      })}
    </div>
  );
}

/** Monotone cubic interpolation (Fritsch and Carlson): smooth through every point, never overshooting. */
export function smooth(p: [number, number][]): string {
  if (p.length < 2) return "";
  const n = p.length;
  const d: number[] = [];
  const m: number[] = [];
  for (let i = 0; i < n - 1; i++) {
    const dx = p[i + 1][0] - p[i][0];
    d.push(dx === 0 ? 0 : (p[i + 1][1] - p[i][1]) / dx);
  }
  m[0] = d[0];
  m[n - 1] = d[n - 2];
  for (let i = 1; i < n - 1; i++) m[i] = d[i - 1] * d[i] <= 0 ? 0 : (d[i - 1] + d[i]) / 2;
  for (let i = 0; i < n - 1; i++) {
    if (d[i] === 0) {
      m[i] = 0;
      m[i + 1] = 0;
      continue;
    }
    const a = m[i] / d[i];
    const b = m[i + 1] / d[i];
    const h = a * a + b * b;
    if (h > 9) {
      const t = 3 / Math.sqrt(h);
      m[i] = t * a * d[i];
      m[i + 1] = t * b * d[i];
    }
  }
  let s = `M${p[0][0].toFixed(1)},${p[0][1].toFixed(1)}`;
  for (let i = 0; i < n - 1; i++) {
    const dx = (p[i + 1][0] - p[i][0]) / 3;
    s += ` C${(p[i][0] + dx).toFixed(1)},${(p[i][1] + m[i] * dx).toFixed(1)} ${(p[i + 1][0] - dx).toFixed(1)},${(p[i + 1][1] - m[i + 1] * dx).toFixed(1)} ${p[i + 1][0].toFixed(1)},${p[i + 1][1].toFixed(1)}`;
  }
  return s;
}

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

type ItemAttribution = {
  message_from?: string | null;
  message_mine?: boolean | null;
  person?: string | null;
  who?: string | null;
  state?: string | null;
  premise?: AssistPremise | null;
};

export function messageHeading(item: PreparedItem): string {
  const a = item as unknown as ItemAttribution;
  if (!item.message) return "What it asks";
  if (a.message_mine === true) return "What you wrote";
  const who = cleanWriterName(a.message_from ?? "", a.person ?? a.who);
  return who ? `What ${who} wrote` : "What they wrote";
}
