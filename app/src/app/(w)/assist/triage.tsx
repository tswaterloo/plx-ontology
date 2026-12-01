"use client";

// Assist's triage workspace: every queue cleanly searchable, grouped the way you choose
// (record, person, source, kind, age), narrowed by facets and search, as a crisp split-pane list
// or a full-width table, with saved views. Rows work singly or in bulk (done, tomorrow, dismiss,
// hand to Assist) with 1-click Undo and clickable entity chips.
import {
  Bell,
  Check,
  ChevronDown,
  Clock3,
  Filter,
  Lightbulb,
  Loader2,
  Mail,
  MessageSquare,
  MoreHorizontal,
  RotateCcw,
  Search,
  Server,
  Trash2,
  UserRoundCog,
  Workflow,
  X,
} from "@/lib/icons";
import { Dialog, DropdownMenu } from "radix-ui";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  decideAutopilotItem,
  reopenAutopilotItem,
  sendItemFeedback,
  setNeverSender,
  type AssistJob,
  type PreparedItem,
} from "@/lib/api";
import type { ProactiveSuggestion } from "@/lib/types";
import { taskText } from "@/components/autopilot/item-actions";
import { ago, at } from "../../(main)/live";
import {
  itemTitle,
  jobTitle,
  readyCount,
  type ActedItem,
  type ActedStatus,
  type Sel,
  useAssist,
  useMe,
} from "../../_core/data";
import { tomorrowMorningIso } from "../../_core/run";
import { startJob } from "../../_core/search";
import { GlassSelect, LiquidGlidePill, SlideSeg, useGlass } from "../glass";
import { cleanLeadingHandle, formatPersonName } from "@/lib/format";
import { pinToHome } from "@/lib/home-pins";
import { Chip } from "../parts";
import { useW, Who } from "../shell";

export type TRow = {
  s: Sel;
  title: string;
  sub: string;
  who: string | null;
  at: string | null;
  source: "mail" | "teams" | "system" | "assist";
  kind: "reply" | "task" | "your call" | "job" | "running" | "finished" | "suggestion" | "history";
  record: string | null;
  item?: PreparedItem;
  job?: AssistJob;
  suggestion?: ProactiveSuggestion;
  historyStatus?: ActedStatus;
  historyUntil?: string;
  historyLabel?: string;
};

type Group = "none" | "record" | "person" | "source" | "kind" | "age";
type View = { name: string; group: Group; q: string; sources: string[]; ages: string[]; mode: "list" | "table" };

const RECORD = /\b(BC-\d{5}[A-Z]?|AO-\d{5}[A-Z]?|OR\d{10}|QT\d{10}|SO[- ]?\d{5,7}|IN\d{10}|PO[- ]?\d{3,7}|TASK-\d{2,7}|PR #\d{2,6})\b/i;
const SOURCE_LABEL: Record<TRow["source"], string> = { mail: "Email", teams: "Teams", system: "Systems", assist: "Assist" };
const AGE = (iso: string | null) => {
  if (!iso) return "Older";
  const h = (Date.now() - new Date(iso).getTime()) / 36e5;
  return h < 24 ? "Today" : h < 24 * 7 ? "This week" : "Older";
};
const AGES = ["Today", "This week", "Older"];

function rowKindLabel(r: TRow): string {
  if (r.job) return "Job";
  if (r.suggestion) return "Draft";
  if (r.kind === "task") return "Task";
  if (r.kind === "your call") return "Decision";
  if (r.kind === "history") return r.historyStatus === "snoozed" ? "Snoozed" : r.historyStatus === "dismissed" ? "Dismissed" : "Completed";
  return "Message";
}

function compactTableAge(iso: string | null): string {
  if (!iso) return "-";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return ago(iso);
  const s = Math.max(0, Math.round((Date.now() - d.getTime()) / 1000));
  if (s < 60) return "now";
  const m = Math.round(s / 60);
  if (m < 60) return `${m}m ago`;
  const h = Math.round(m / 60);
  if (h < 24) return `${h}h ago`;
  const days = Math.round(h / 24);
  if (days < 7) return `${days}d ago`;
  if (days < 35) return `${Math.max(1, Math.round(days / 7))}w ago`;
  return `${Math.max(1, Math.round(days / 30))}mo ago`;
}

function rowStatusLabel(r: TRow): { label: string; tone: string } {
  if (r.kind === "history" && r.historyStatus) {
    if (r.historyStatus === "snoozed") return { label: "Snoozed", tone: "k-task" };
    if (r.historyStatus === "dismissed") return { label: "Dismissed", tone: "g-slate" };
    return { label: "Completed", tone: "k-finished" };
  }
  if (r.suggestion) return { label: "Ready draft", tone: "k-job" };
  if (r.job) {
    const s = (r.job.status ?? "").toLowerCase();
    if (r.kind === "running" || s === "queued" || s === "running" || s === "working" || s === "in_progress") {
      return { label: "Working", tone: "k-running" };
    }
    if (s === "failed" || s === "error") {
      return { label: "Failed", tone: "k-yourcall" };
    }
    if (s === "cancelled" || s === "canceled" || s === "stopped") {
      return { label: "Stopped", tone: "g-slate" };
    }
    if (r.kind === "finished" || readyCount(r.job) === 0) {
      return { label: "Completed", tone: "k-finished" };
    }
    return { label: "Ready", tone: "k-job" };
  }
  if (r.kind === "your call") return { label: "Your call", tone: "k-yourcall" };
  if (r.kind === "reply" && (r.item?.body ?? "").trim().length > 0) return { label: "Ready draft", tone: "k-job" };
  return { label: "Open", tone: "k-reply" };
}

/** A queue entry as the triage view needs it, from an item, job, suggestion, or acted-on history entry. */
export function rowOf(
  x: { item?: PreparedItem; job?: AssistJob; suggestion?: ProactiveSuggestion; acted?: ActedItem },
  kind: TRow["kind"],
): TRow {
  if (x.acted) {
    const { item: i, status, at: actedAt, until, label } = x.acted;
    const rawTitle = i.kind === "todo" ? i.summary || itemTitle(i) : itemTitle(i);
    const title = cleanLeadingHandle(rawTitle);
    const sub =
      status === "snoozed" && until
        ? `Snoozed until ${at(until)}`
        : label || (status === "dismissed" ? "Dismissed" : "Completed");
    return {
      s: { kind: "item", id: i.item_id },
      title,
      sub,
      who: i.sender || null,
      at: actedAt,
      source: i.channel === "teams" ? "teams" : i.channel === "system" ? "system" : "mail",
      kind: "history",
      record: RECORD.exec(`${i.subject ?? ""} ${i.summary ?? ""} ${title}`)?.[1]?.toUpperCase() ?? null,
      item: i,
      historyStatus: status,
      historyUntil: until,
      historyLabel: label,
    };
  }
  if (x.suggestion) {
    const s = x.suggestion;
    const title = (s.headline || s.subject?.label || "Suggested follow-up").replace(/\s{2,}/g, " ").trim();
    const to = s.draft?.to as { name?: string | null; address?: string | null } | string | string[] | null | undefined;
    const who =
      typeof to === "string"
        ? to
        : Array.isArray(to)
          ? to[0] ?? null
          : to?.name || to?.address || null;
    const sub = s.draft?.subject || s.action?.text || "Draft ready to review";
    const rec = RECORD.exec(`${title} ${s.subject?.label ?? ""} ${s.subject?.object_id ?? ""}`)?.[1]?.toUpperCase() ?? null;
    return {
      s: { kind: "suggestion", id: s.id },
      title,
      sub,
      who,
      at: null,
      source: "assist",
      kind: "suggestion",
      record: rec,
      suggestion: s,
    };
  }
  if (x.job) {
    const j = x.job;
    const rc = readyCount(j);
    const recCount = j.pieces.reduce((n, p) => n + p.planned_records.length, 0);
    const sub =
      kind === "running"
        ? j.progress || "Starting"
        : kind === "finished"
          ? j.status === "failed"
            ? "Did not finish"
            : "Completed"
          : `${rc} of ${j.pieces.length} ready for approval${recCount ? `, ${recCount} records read` : ""}`;
    return {
      s: { kind: "job", id: j.job_id },
      title: jobTitle(j.text),
      sub,
      who: null,
      at: j.requested_at,
      source: "assist",
      kind,
      record: RECORD.exec(`${j.text} ${j.summary ?? ""}`)?.[1]?.toUpperCase() ?? null,
      job: j,
    };
  }
  const i = x.item!;
  const rawTitle = i.kind === "todo" ? i.summary || itemTitle(i) : itemTitle(i);
  const title = cleanLeadingHandle(rawTitle);
  const rawSub =
    i.kind === "todo"
      ? i.ask || (i.channel === "teams" ? "From Teams" : i.channel === "system" ? "From a system" : "From email")
      : i.ask && i.subject
        ? i.ask
        : i.channel === "teams"
          ? "In Teams"
          : "By email";
  const sub = cleanLeadingHandle(rawSub, i.sender);
  return {
    s: { kind: "item", id: i.item_id },
    title,
    sub,
    who: i.sender || null,
    at: i.created_at,
    source: i.channel === "teams" ? "teams" : i.channel === "system" ? "system" : "mail",
    kind,
    record: RECORD.exec(`${i.subject ?? ""} ${i.summary ?? ""} ${title}`)?.[1]?.toUpperCase() ?? null,
    item: i,
  };
}

const keyOf = (r: TRow, g: Group) =>
  g === "record"
    ? r.record ?? "No record named"
    : g === "person"
      ? formatPersonName(r.who) || "No sender"
      : g === "source"
        ? SOURCE_LABEL[r.source]
        : g === "kind"
          ? rowKindLabel(r)
          : g === "age"
            ? AGE(r.at)
            : "All";

function useViews(who: string) {
  const key = `workbench.assist.views:${who || "me"}`;
  const [views, setViews] = useState<View[]>([]);
  useEffect(() => {
    try {
      const s = localStorage.getItem(key);
      if (s) setViews(JSON.parse(s));
    } catch {
      /* none kept */
    }
  }, [key]);
  const save = (v: View[]) => {
    setViews(v);
    try {
      localStorage.setItem(key, JSON.stringify(v.slice(0, 20)));
    } catch {
      /* not kept */
    }
  };
  return {
    views,
    add: (v: View) => save([...views.filter((x) => x.name !== v.name), v]),
    remove: (name: string) => save(views.filter((x) => x.name !== name)),
  };
}

export function Triage({
  rows,
  a,
  onOpen,
  cursor,
  setCursor,
  empty,
  onOrder,
  compact = false,
  selectedKey = null,
  onReopen,
}: {
  rows: TRow[];
  a: ReturnType<typeof useAssist>;
  onOpen: (r: TRow) => void;
  cursor: number;
  setCursor: (n: number) => void;
  empty: string;
  onOrder?: (order: TRow[]) => void;
  compact?: boolean;
  selectedKey?: string | null;
  onReopen?: (r: TRow) => Promise<void> | void;
}) {
  const { tell } = useW();
  const me = useMe();
  const saved = useViews(me.who);
  const [q, setQ] = useState("");
  const [group, setGroup] = useState<Group>("none");
  const [sources, setSources] = useState<string[]>([]);
  const [ages, setAges] = useState<string[]>([]);
  const [mode, setMode] = useState<"list" | "table">("list");
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const [more, setMore] = useState<Record<string, number>>({});
  const [busy, setBusy] = useState(false);
  const [savingView, setSavingView] = useState(false);
  const [viewName, setViewName] = useState("");
  const list = useRef<HTMLDivElement | null>(null);
  const bar = useGlass<HTMLDivElement>({ bezel: 14, depth: 22, blur: 8 });

  const effectiveMode: "list" | "table" = compact ? "list" : mode;

  const shown = useMemo(() => {
    const w = q.trim().toLowerCase();
    return rows.filter(
      (r) =>
        (!w || `${r.title} ${r.sub} ${r.who ?? ""} ${r.record ?? ""}`.toLowerCase().includes(w)) &&
        (!sources.length || sources.includes(r.source)) &&
        (!ages.length || ages.includes(AGE(r.at))),
    );
  }, [rows, q, sources, ages]);

  const counts = useMemo(() => {
    const c: Record<string, number> = {};
    for (const r of rows) {
      c[`s:${r.source}`] = (c[`s:${r.source}`] ?? 0) + 1;
      c[`a:${AGE(r.at)}`] = (c[`a:${AGE(r.at)}`] ?? 0) + 1;
    }
    return c;
  }, [rows]);

  const groups = useMemo(() => {
    const m = new Map<string, TRow[]>();
    for (const r of shown) {
      const k = keyOf(r, group);
      m.set(k, [...(m.get(k) ?? []), r]);
    }
    const out = [...m.entries()];
    if (group === "age") out.sort((x, y) => AGES.indexOf(x[0]) - AGES.indexOf(y[0]));
    else if (group !== "none") out.sort((x, y) => (x[0].startsWith("No ") ? 1 : 0) - (y[0].startsWith("No ") ? 1 : 0) || y[1].length - x[1].length);
    return out;
  }, [shown, group]);

  const visible = useMemo(() => groups.flatMap(([k, rs]) => rs.slice(0, more[k] ?? (group === "none" ? 80 : 12))), [groups, more, group]);

  const orderKey = visible.map((r) => `${r.s.kind}:${r.s.id}`).join("|");
  useEffect(() => {
    onOrder?.(visible);
  }, [orderKey]); // eslint-disable-line react-hooks/exhaustive-deps

  const items = (ids: Iterable<string>) =>
    [...ids].map((id) => rows.find((r) => r.s.id === id)).filter((r): r is TRow => !!r && !!r.item && r.kind !== "history");

  /** One action on many items: records to History, fires rich toast with 1-click Undo, rolls back on server refusal. */
  const act = useCallback(
    async (rs: TRow[], what: "done" | "tomorrow" | "dismiss" | "assist") => {
      const its = rs.filter((r) => r.item && r.kind !== "history");
      if (!its.length) return;
      setBusy(true);
      if (what === "assist") {
        let lastJobId: string | undefined;
        for (const r of its) {
          const res = await startJob(taskText(r.item!));
          if (!res.ok) {
            tell({ text: res.message });
            break;
          }
          if (res.id) lastJobId = res.id;
        }
        a.jobs.retry();
        tell({
          text: its.length === 1 ? `Handed to Assist: ${its[0].title}` : `${its.length} items handed to Assist`,
          ...(lastJobId ? { action: { label: "View job", href: `/assist?job=${encodeURIComponent(lastJobId)}` } } : {}),
        });
        setBusy(false);
        return;
      }

      const until = what === "tomorrow" ? tomorrowMorningIso() : undefined;
      const historyStatus: ActedStatus = what === "done" ? "completed" : what === "tomorrow" ? "snoozed" : "dismissed";
      const label = what === "done" ? "Marked done" : what === "tomorrow" ? "Snoozed until tomorrow 8 AM" : "Dismissed";

      its.forEach((r) => a.recordAction(r.item!, historyStatus, label, until));
      setPicked(new Set());
      const succeeded: TRow[] = [];
      let failed = 0;
      await Promise.all(
        its.map(async (r) => {
          try {
            if (what === "done") await decideAutopilotItem(r.s.id, { decision: "accept" });
            else if (what === "tomorrow") await decideAutopilotItem(r.s.id, { decision: "snooze", until });
            else await decideAutopilotItem(r.s.id, { decision: "reject" });
            succeeded.push(r);
          } catch {
            failed++;
            a.restore(r.s.id);
          }
        }),
      );

      const word = what === "done" ? "Marked done" : what === "tomorrow" ? "Moved to tomorrow" : "Dismissed";
      const undo =
        succeeded.length > 0
          ? async () => {
              await Promise.all(succeeded.map((r) => reopenAutopilotItem(r.s.id, "undo").catch(() => undefined)));
              succeeded.forEach((r) => a.restore(r.s.id));
              a.items.retry();
            }
          : undefined;
      tell({
        text: failed
          ? `${word}: ${its.length - failed} of ${its.length}. ${failed} could not be changed and returned to your list.`
          : its.length === 1
            ? `${word}: ${its[0].title} — in History`
            : `${word}: ${its.length} items — in History`,
        undo,
      });
      setBusy(false);
    },
    [a, tell],
  );

  /** Feedback that teaches Assist what not to surface. */
  const teach = useCallback(
    async (r: TRow, how: "not_task" | "never_sender") => {
      if (!r.item) return;
      a.recordAction(r.item, "dismissed", how === "never_sender" ? "Hidden sender" : "Marked not a task");
      try {
        if (how === "never_sender" && r.item.sender) await setNeverSender(r.item.sender, true);
        else {
          await decideAutopilotItem(r.s.id, { decision: "reject" });
          await sendItemFeedback({
            item_id: r.s.id,
            item_kind: "suggestion",
            event_type: `prepared_${r.item.kind}`,
            verdict: "wrong",
            note: "Not a task",
            ...(r.item.subject && r.item.subject.length <= 300 ? { label: r.item.subject } : {}),
          });
        }
        tell({
          text:
            how === "never_sender"
              ? `Nothing more from ${r.item.sender} will be surfaced`
              : `Noted "${r.title}" is not a task — moved to History.`,
          undo:
            how === "not_task"
              ? async () => {
                  await reopenAutopilotItem(r.s.id, "undo").catch(() => undefined);
                  a.restore(r.s.id);
                }
              : undefined,
        });
      } catch {
        a.restore(r.s.id);
        tell({ text: "That could not be saved. The item is back in the list." });
      }
    },
    [a, tell],
  );

  const flat = visible;
  const activeRow = flat[cursor] ?? null;

  useEffect(() => {
    const k = (e: KeyboardEvent) => {
      if ((e.target as HTMLElement)?.closest("input,textarea,select,[role=dialog],[role=menu]") || e.metaKey || e.ctrlKey || e.altKey) return;
      const r = flat[cursor];
      const key = e.key.toLowerCase();
      if (key === "j" || e.key === "ArrowDown") {
        e.preventDefault();
        const next = Math.min(flat.length - 1, cursor + 1);
        setCursor(next);
        if (compact && flat[next]) onOpen(flat[next]);
      } else if (key === "k" || e.key === "ArrowUp") {
        e.preventDefault();
        const prev = Math.max(0, cursor - 1);
        setCursor(prev);
        if (compact && flat[prev]) onOpen(flat[prev]);
      } else if (key === "x" && r && r.item && r.kind !== "history") {
        e.preventDefault();
        setPicked((p) => {
          const n = new Set(p);
          if (n.has(r.s.id)) n.delete(r.s.id);
          else n.add(r.s.id);
          return n;
        });
      } else if (key === "e" && r) {
        const targets = picked.size ? items(picked) : r.item && r.kind !== "history" ? [r] : [];
        if (targets.length) {
          e.preventDefault();
          void act(targets, "done");
        }
      } else if (key === "h" && r) {
        const targets = picked.size ? items(picked) : r.item && r.kind !== "history" ? [r] : [];
        if (targets.length) {
          e.preventDefault();
          void act(targets, "tomorrow");
        }
      } else if (key === "a" && r) {
        const targets = picked.size ? items(picked) : r.item && r.kind !== "history" ? [r] : [];
        if (targets.length) {
          e.preventDefault();
          void act(targets, "assist");
        }
      } else if (e.key === "Enter" && r) {
        e.preventDefault();
        onOpen(r);
      } else if (e.key === "Escape" && picked.size) {
        setPicked(new Set());
      }
    };
    window.addEventListener("keydown", k);
    return () => window.removeEventListener("keydown", k);
  });

  useEffect(() => {
    list.current?.querySelector<HTMLElement>(`[data-i="${cursor}"]`)?.scrollIntoView?.({ block: "nearest" });
  }, [cursor]);

  const toggle = (id: string) =>
    setPicked((p) => {
      const n = new Set(p);
      if (n.has(id)) n.delete(id);
      else n.add(id);
      return n;
    });
  const facet = (v: string, on: string[], set: (x: string[]) => void) => set(on.includes(v) ? on.filter((x) => x !== v) : [...on, v]);
  const view: View = { name: "", group, q, sources, ages, mode: effectiveMode };
  const apply = (v: View) => {
    setGroup(v.group);
    setQ(v.q);
    setSources(v.sources);
    setAges(v.ages);
    setMode(v.mode);
  };
  const selectedItems = items(picked);
  const hasSelectable = shown.some((r) => Boolean(r.item) && r.kind !== "history");
  const tableGridCols = hasSelectable
    ? "!grid-cols-[24px_minmax(140px,1fr)_76px_74px_82px_54px_76px_64px_124px] xl:!grid-cols-[26px_minmax(220px,1fr)_108px_86px_100px_70px_86px_74px_138px]"
    : "!grid-cols-[minmax(160px,1fr)_76px_74px_86px_54px_78px_66px] xl:!grid-cols-[minmax(260px,1fr)_110px_88px_104px_72px_88px_78px]";
  let idx = -1;

  return (
    <div className="triage">
      <div className={`flex flex-wrap items-center gap-2 border-b border-[var(--w-line)] pb-2.5 ${compact ? "mt-1 pt-1" : "mt-3 pt-1.5"}`}>
        <label className={`triage-search !min-w-[140px] !flex-1 ${compact ? "!max-w-none" : "!max-w-[280px]"}`}>
          <Search className="size-4 shrink-0 text-[var(--w-ink-3)]" />
          <span className="sr-only">Search this queue</span>
          <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search titles, people, records..." />
        </label>
        {!compact && (
          <div className="triage-group shrink-0 flex items-center gap-2">
            <span>Group by</span>
            <GlassSelect
              label="Group by"
              value={group}
              onChange={(v) => setGroup(v as Group)}
              options={[
                ["none", "Nothing"],
                ["record", "Record (PO, batch, task)"],
                ["person", "Person"],
                ["source", "Source"],
                ["kind", "Kind"],
                ["age", "Age"],
              ] as const}
            />
          </div>
        )}
        <DropdownMenu.Root>
          <DropdownMenu.Trigger asChild>
            <button type="button" className={`btn btn-sm shrink-0 ${sources.length + ages.length ? "on" : ""}`}>
              <Filter className="size-4" />
              Filter{sources.length + ages.length ? <span className="num opacity-70">{sources.length + ages.length}</span> : null}
            </button>
          </DropdownMenu.Trigger>
          <DropdownMenu.Portal>
            <DropdownMenu.Content data-dir="w" align="start" sideOffset={6} className="wn glass menu z-50 min-w-[220px] rounded-[14px] p-1.5">
              <DropdownMenu.Label className="px-2.5 pt-1.5 pb-1 text-[12px] font-semibold text-[var(--w-ink-3)]">Source</DropdownMenu.Label>
              {(["mail", "teams", "system", "assist"] as const)
                .filter((s2) => counts[`s:${s2}`])
                .map((s2) => (
                  <DropdownMenu.CheckboxItem
                    key={s2}
                    checked={sources.includes(s2)}
                    onCheckedChange={() => facet(s2, sources, setSources)}
                    onSelect={(e) => e.preventDefault()}
                    className="flex h-9 cursor-pointer items-center gap-2.5 rounded-[9px] px-2.5 text-[14.5px] outline-none data-[highlighted]:bg-[var(--w-select)]"
                  >
                    <span className="grid size-4 place-items-center">{sources.includes(s2) && <Check className="size-3.5" />}</span>
                    {s2 === "mail" ? <Mail className="size-3.5" /> : s2 === "teams" ? <MessageSquare className="size-3.5" /> : s2 === "system" ? <Server className="size-3.5" /> : <Workflow className="size-3.5" />}
                    <span className="flex-1">{SOURCE_LABEL[s2]}</span>
                    <span className="num text-[var(--w-ink-3)]">{counts[`s:${s2}`]}</span>
                  </DropdownMenu.CheckboxItem>
                ))}
              <DropdownMenu.Separator className="my-1 h-px bg-[var(--w-line)]" />
              <DropdownMenu.Label className="px-2.5 pt-1 pb-1 text-[12px] font-semibold text-[var(--w-ink-3)]">Age</DropdownMenu.Label>
              {AGES.filter((g) => counts[`a:${g}`]).map((g) => (
                <DropdownMenu.CheckboxItem
                  key={g}
                  checked={ages.includes(g)}
                  onCheckedChange={() => facet(g, ages, setAges)}
                  onSelect={(e) => e.preventDefault()}
                  className="flex h-9 cursor-pointer items-center gap-2.5 rounded-[9px] px-2.5 text-[14.5px] outline-none data-[highlighted]:bg-[var(--w-select)]"
                >
                  <span className="grid size-4 place-items-center">{ages.includes(g) && <Check className="size-3.5" />}</span>
                  <span className="flex-1">{g}</span>
                  <span className="num text-[var(--w-ink-3)]">{counts[`a:${g}`]}</span>
                </DropdownMenu.CheckboxItem>
              ))}
            </DropdownMenu.Content>
          </DropdownMenu.Portal>
        </DropdownMenu.Root>
        {!compact && (
          <div className="ml-auto flex shrink-0 items-center gap-2">
            <SlideSeg small label="Show as" value={mode} onChange={setMode} options={[["list", "List"], ["table", "Table"]] as const} />
            <DropdownMenu.Root>
              <DropdownMenu.Trigger asChild>
                <button type="button" className="btn btn-sm shrink-0">
                  Views
                  <ChevronDown className="size-4" />
                </button>
              </DropdownMenu.Trigger>
              <DropdownMenu.Portal>
                <DropdownMenu.Content data-dir="w" align="end" sideOffset={6} className="wn glass menu z-50 min-w-[240px] rounded-[14px] p-1.5">
                  {saved.views.length === 0 && <p className="px-2.5 py-2 text-[14px] text-[var(--w-ink-3)]">No saved views yet.</p>}
                  {saved.views.map((v) => (
                    <DropdownMenu.Item
                      key={v.name}
                      onSelect={() => apply(v)}
                      className="flex h-9 cursor-pointer items-center justify-between gap-2 rounded-[9px] px-2.5 text-[15px] outline-none data-[highlighted]:bg-[var(--w-select)]"
                    >
                      <span className="truncate">{v.name}</span>
                      <button
                        type="button"
                        aria-label={`Delete view ${v.name}`}
                        className="text-[var(--w-ink-3)] hover:text-[var(--w-red)]"
                        onClick={(e) => {
                          e.stopPropagation();
                          saved.remove(v.name);
                        }}
                      >
                        <X className="size-4" />
                      </button>
                    </DropdownMenu.Item>
                  ))}
                  <DropdownMenu.Separator className="my-1 h-px bg-[var(--w-line)]" />
                  <DropdownMenu.Item
                    onSelect={() => {
                      const title =
                        [group !== "none" ? `By ${group}` : null, ...sources.map((s) => SOURCE_LABEL[s as TRow["source"]]), ...ages, q ? `“${q}”` : null]
                          .filter(Boolean)
                          .join(", ") || "Assist tasks";
                      if (pinToHome({ type: "assist-view", view: { q, sources, ages, group }, title })) {
                        tell({ text: "Pinned. This view shows on your Home." });
                      }
                    }}
                    className="flex h-9 cursor-pointer items-center rounded-[9px] px-2.5 text-[15px] outline-none data-[highlighted]:bg-[var(--w-select)]"
                  >
                    Pin this view to Home
                  </DropdownMenu.Item>
                  <DropdownMenu.Item
                    onSelect={() => {
                      const suggested =
                        [group !== "none" ? `By ${group}` : null, ...sources.map((s) => SOURCE_LABEL[s as TRow["source"]]), ...ages, q ? `"${q}"` : null]
                          .filter(Boolean)
                          .join(", ") || "My view";
                      setViewName(suggested);
                      setSavingView(true);
                    }}
                    className="flex h-9 cursor-pointer items-center rounded-[9px] px-2.5 text-[15px] font-semibold text-[var(--w-accent)] outline-none data-[highlighted]:bg-[var(--w-select)]"
                  >
                    Save this view
                  </DropdownMenu.Item>
                </DropdownMenu.Content>
              </DropdownMenu.Portal>
            </DropdownMenu.Root>
          </div>
        )}
      </div>

      {shown.length === 0 ? (
        <p className="t-read mt-8 text-[var(--w-ink-2)]">{rows.length ? "Nothing matches these filters." : empty}</p>
      ) : (
        <div ref={list} data-lg-glide-host="" className={`card relative mt-3 ${effectiveMode === "table" ? "triage-table overflow-x-auto" : "[overflow:clip]"}`}>
          <LiquidGlidePill
            containerRef={list}
            itemSelector="li[data-i]"
            activeSelector='li[data-i][aria-current="true"]'
            axis="vertical"
            variant="row"
            hoverFollow
            fadeWhenIdle={false}
            stiffness={520}
            damping={38}
            activeKey={`${selectedKey ?? cursor}|${shown.length}|${effectiveMode}|${compact ? "1" : "0"}`}
          />
          {effectiveMode === "table" && (
            <div className={`tri-head ${tableGridCols} min-w-0`} role="row">
              {hasSelectable && <span />}
              <span>Title</span>
              <span>From</span>
              <span>Source</span>
              <span>Record</span>
              <span>Kind</span>
              <span>Status</span>
              <span className="whitespace-nowrap text-right">Age</span>
              {hasSelectable && <span />}
            </div>
          )}
          {groups.map(([k, rs]) => {
            const cap = more[k] ?? (group === "none" ? 80 : 12);
            const ids = rs.filter((r) => r.item && r.kind !== "history").map((r) => r.s.id);
            const all = ids.length > 0 && ids.every((id) => picked.has(id));
            return (
              <section key={k} aria-label={k}>
                {group !== "none" && (
                  <div className="tri-group">
                    {ids.length > 0 && (
                      <input
                        type="checkbox"
                        className="check"
                        aria-label={`Select all in ${k}`}
                        checked={all}
                        onChange={() =>
                          setPicked((p) => {
                            const n = new Set(p);
                            ids.forEach((id) => (all ? n.delete(id) : n.add(id)));
                            return n;
                          })
                        }
                      />
                    )}
                    <h3>{k}</h3>
                    <span className="num">{rs.length}</span>
                  </div>
                )}
                <ul className={compact ? "divide-y divide-[var(--w-line)]/70" : ""}>
                  {rs.slice(0, cap).map((r) => {
                    idx++;
                    const i = idx;
                    const rowKey = `${r.s.kind}:${r.s.id}`;
                    const isSelected = selectedKey ? selectedKey === rowKey : i === cursor;
                    return (
                      <TriRow
                        key={rowKey}
                        r={r}
                        i={i}
                        on={isSelected}
                        mode={effectiveMode}
                        compact={compact}
                        hasSelectable={hasSelectable}
                        tableGridCols={tableGridCols}
                        picked={picked.has(r.s.id)}
                        onPick={() => toggle(r.s.id)}
                        onHover={() => setCursor(i)}
                        onOpen={() => {
                          setCursor(i);
                          onOpen(r);
                        }}
                        act={act}
                        teach={teach}
                        onReopen={onReopen}
                        busy={busy}
                      />
                    );
                  })}
                </ul>
                {rs.length > cap && (
                  <button
                    type="button"
                    className="tri-more"
                    onClick={() => setMore((m) => ({ ...m, [k]: cap + (group === "none" ? 200 : 40) }))}
                  >
                    Show {Math.min(rs.length - cap, group === "none" ? 200 : 40)} more of {rs.length - cap}
                  </button>
                )}
              </section>
            );
          })}
        </div>
      )}

      {shown.length > 0 && (
        <p className="keys-hint mt-3" data-testid="triage-keys-hint">
          <kbd>J</kbd>
          <kbd>K</kbd> move
          {activeRow?.item && activeRow.kind !== "history" && (
            <>
              <kbd>X</kbd> select <kbd>E</kbd> done <kbd>H</kbd> tomorrow <kbd>A</kbd> hand to Assist
            </>
          )}
          <kbd>Return</kbd> open
          {picked.size > 0 && (
            <>
              <kbd>Esc</kbd> clear
            </>
          )}
          {activeRow && (
            <span className="ml-auto text-[12px] text-[var(--w-ink-3)]">
              Active: <strong className="font-medium text-[var(--w-ink-2)]">{(() => { const si = selectedKey ? flat.findIndex((r) => `${r.s.kind}:${r.s.id}` === selectedKey) : -1; return (si >= 0 ? si : Math.min(cursor, Math.max(0, flat.length - 1))) + 1; })()} of {flat.length}</strong>
            </span>
          )}
        </p>
      )}

      <Dialog.Root open={savingView} onOpenChange={setSavingView}>
        <Dialog.Portal>
          <Dialog.Overlay className="fixed inset-0 z-50 bg-[var(--w-scrim)]" />
          <Dialog.Content
            data-dir="w"
            className="wn glass fixed top-1/2 left-1/2 z-50 w-[400px] max-w-[calc(100%-32px)] -translate-x-1/2 -translate-y-1/2 rounded-[var(--r-sheet)] p-5 shadow-[var(--w-shadow-2)]"
          >
            <Dialog.Title className="text-[16px] font-semibold text-[var(--w-ink)]">Save view</Dialog.Title>
            <Dialog.Description className="mt-1 text-[13px] text-[var(--w-ink-2)]">
              Name this filter and grouping to return to it in one click.
            </Dialog.Description>
            <form
              className="mt-3.5 space-y-3"
              onSubmit={(e) => {
                e.preventDefault();
                const cleaned = viewName.trim().slice(0, 60);
                if (!cleaned) return;
                saved.add({ ...view, name: cleaned });
                tell({ text: `View "${cleaned}" saved` });
                setSavingView(false);
              }}
            >
              <input
                autoFocus
                value={viewName}
                onChange={(e) => setViewName(e.target.value)}
                placeholder="View name"
                aria-label="View name"
                maxLength={60}
                className="h-9 w-full rounded-[10px] border border-[var(--w-line-2)] bg-[var(--w-canvas)] px-3 text-[14px] text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
              />
              <div className="flex items-center justify-end gap-2">
                <button type="button" className="btn btn-quiet btn-sm" onClick={() => setSavingView(false)}>
                  Cancel
                </button>
                <button type="submit" disabled={!viewName.trim()} className="btn btn-primary btn-sm">
                  Save view
                </button>
              </div>
            </form>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>

      {picked.size > 0 &&
        (() => {
          const bulkBar = (
            <div ref={bar} className="bulk-bar glass" role="toolbar" aria-label="Selected items">
              <span className="pl-2 text-[15px] font-semibold num">{picked.size} selected</span>
              <button type="button" className="btn btn-sm" disabled={busy} onClick={() => void act(selectedItems, "done")}>
                <Check className="size-4" />
                Done
              </button>
              <button type="button" className="btn btn-sm" disabled={busy} onClick={() => void act(selectedItems, "tomorrow")}>
                <Clock3 className="size-4" />
                Tomorrow
              </button>
              <button type="button" className="btn btn-sm" disabled={busy} onClick={() => void act(selectedItems, "dismiss")}>
                <Trash2 className="size-4" />
                Dismiss
              </button>
              <button type="button" className="btn btn-sm" disabled={busy} onClick={() => void act(selectedItems, "assist")}>
                <Workflow className="size-4" />
                Hand to Assist
              </button>
              <button type="button" className="btn btn-quiet btn-sm" onClick={() => setPicked(new Set())}>
                Clear
              </button>
            </div>
          );
          return typeof document !== "undefined" ? createPortal(<div data-dir="w">{bulkBar}</div>, document.body) : bulkBar;
        })()}
    </div>
  );
}

function TriRow({
  r,
  i,
  on,
  mode,
  compact,
  hasSelectable,
  tableGridCols,
  picked,
  onPick,
  onHover,
  onOpen,
  act,
  teach,
  onReopen,
  busy,
}: {
  r: TRow;
  i: number;
  on: boolean;
  mode: "list" | "table";
  compact: boolean;
  hasSelectable: boolean;
  tableGridCols: string;
  picked: boolean;
  onPick: () => void;
  onHover: () => void;
  onOpen: () => void;
  act: (rs: TRow[], what: "done" | "tomorrow" | "dismiss" | "assist") => Promise<void>;
  teach: (r: TRow, how: "not_task" | "never_sender") => Promise<void>;
  onReopen?: (r: TRow) => Promise<void> | void;
  busy: boolean;
}) {
  const isActionableItem = Boolean(r.item) && r.kind !== "history";
  const lead = r.who ? (
    <Who name={r.who} channel={r.source} />
  ) : r.suggestion ? (
    <span className="glyph glyph-sm g-teal">
      <Lightbulb />
    </span>
  ) : (
    <span className={`glyph glyph-sm ${r.kind === "running" ? "g-amber" : "t-assist"}`}>
      {r.kind === "running" ? <Loader2 className="animate-spin" /> : <Workflow />}
    </span>
  );
  const src =
    r.source === "teams" ? (
      <MessageSquare className="size-3.5 shrink-0" />
    ) : r.source === "mail" ? (
      <Mail className="size-3.5 shrink-0" />
    ) : r.source === "system" ? (
      <Server className="size-3.5 shrink-0" />
    ) : (
      <Workflow className="size-3.5 shrink-0" />
    );
  const actBtnCls = mode === "table" ? "btn btn-quiet btn-sm !px-1.5" : "btn btn-quiet btn-sm !px-2";
  const actions = isActionableItem && !compact && (
    <span className={`reveal tri-actions ${mode === "table" ? "!pl-1" : ""}`}>
      <button type="button" className={actBtnCls} title="Done (E)" aria-label={`Done: ${r.title}`} disabled={busy} onClick={() => void act([r], "done")}>
        <Check className="size-4" />
      </button>
      <button type="button" className={actBtnCls} title="Tomorrow (H)" aria-label={`Tomorrow: ${r.title}`} disabled={busy} onClick={() => void act([r], "tomorrow")}>
        <Clock3 className="size-4" />
      </button>
      <button type="button" className={actBtnCls} title="Hand to Assist (A)" aria-label={`Hand to Assist: ${r.title}`} disabled={busy} onClick={() => void act([r], "assist")}>
        <Workflow className="size-4" />
      </button>
      <DropdownMenu.Root>
        <DropdownMenu.Trigger asChild>
          <button type="button" className={actBtnCls} aria-label={`More for ${r.title}`} title="Teach Assist">
            <MoreHorizontal className="size-4" />
          </button>
        </DropdownMenu.Trigger>
        <DropdownMenu.Portal>
          <DropdownMenu.Content data-dir="w" align="end" sideOffset={6} className="wn glass menu z-50 min-w-[250px] rounded-[14px] p-1.5">
            <DropdownMenu.Item onSelect={() => void teach(r, "not_task")} className="tri-mi">
              <Bell className="size-4" />
              Not a task
            </DropdownMenu.Item>
            {r.item?.sender && (
              <DropdownMenu.Item onSelect={() => void teach(r, "never_sender")} className="tri-mi">
                <X className="size-4" />
                Don&apos;t surface items from {formatPersonName(r.item.sender)}
              </DropdownMenu.Item>
            )}
            <DropdownMenu.Item onSelect={() => void act([r], "dismiss")} className="tri-mi">
              <Trash2 className="size-4" />
              Dismiss
            </DropdownMenu.Item>
            <DropdownMenu.Item onSelect={onOpen} className="tri-mi">
              <UserRoundCog className="size-4" />
              Change owner or tone...
            </DropdownMenu.Item>
          </DropdownMenu.Content>
        </DropdownMenu.Portal>
      </DropdownMenu.Root>
    </span>
  );

  const whoLabel = r.who ? formatPersonName(r.who) : null;
  const kindWord = rowKindLabel(r);
  const statusInfo = rowStatusLabel(r);
  const jobRecCount = r.job ? r.job.pieces.reduce((n, p) => n + p.planned_records.length, 0) : 0;

  if (mode === "table") {
    return (
      <li className={`row tri-trow ${tableGridCols} min-w-0`} data-i={i} aria-current={on ? "true" : undefined} onMouseEnter={onHover}>
        {hasSelectable && (
          <span>
            {isActionableItem && <input type="checkbox" className="check" checked={picked} onChange={onPick} aria-label={`Select ${r.title}`} />}
          </span>
        )}
        <button type="button" onClick={onOpen} className="row-title min-w-0 text-left" title={r.title}>
          {r.title}
        </button>
        <span className="truncate text-[var(--w-ink-2)]">{whoLabel ?? (r.job ? "You" : "System")}</span>
        <span className="flex items-center gap-1.5 truncate whitespace-nowrap text-[var(--w-ink-2)]">
          {src}
          {SOURCE_LABEL[r.source]}
        </span>
        <span className="truncate whitespace-nowrap" onClick={(e) => e.stopPropagation()}>
          {r.record ? (
            <Chip id={r.record} />
          ) : jobRecCount > 0 ? (
            <span className="num text-[13px] text-[var(--w-ink-3)]">
              {jobRecCount} {jobRecCount === 1 ? "record" : "records"}
            </span>
          ) : (
            <span className="text-[var(--w-ink-3)]">-</span>
          )}
        </span>
        <span className="truncate whitespace-nowrap text-[13px] text-[var(--w-ink-2)]">{kindWord}</span>
        <span className="whitespace-nowrap">
          <span className={`pill ${statusInfo.tone}`}>{statusInfo.label}</span>
        </span>
        <span className="num whitespace-nowrap text-right text-[var(--w-ink-3)]" title={ago(r.at)}>
          {compactTableAge(r.at)}
        </span>
        {hasSelectable && <span className="relative">{actions}</span>}
      </li>
    );
  }

  if (compact) {
    return (
      <li
        className={`flex items-start gap-2.5 px-3 py-2.5 transition-colors ${
          on ? "bg-[var(--w-select)]" : "hover:bg-[var(--w-hover)]"
        }`}
        data-i={i}
        aria-current={on ? "true" : undefined}
        onMouseEnter={onHover}
      >
        {hasSelectable && (
          <span className="mt-1 shrink-0">
            {isActionableItem && <input type="checkbox" className="check" checked={picked} onChange={onPick} aria-label={`Select ${r.title}`} />}
          </span>
        )}
        <div className="mt-0.5 shrink-0">{lead}</div>
        <div className="min-w-0 flex-1">
          <button type="button" onClick={onOpen} className="block w-full text-left cursor-pointer">
            <span title={r.title} className="block line-clamp-2 text-[14px] leading-[19px] font-semibold text-[var(--w-ink)]">
              {r.title}
            </span>
            <span className="mt-0.5 flex items-center gap-1.5 text-[12.5px] text-[var(--w-ink-3)]">
              {whoLabel && <span className="truncate font-medium text-[var(--w-ink-2)]">{whoLabel}</span>}
              {src}
              <span className="truncate">{r.sub}</span>
            </span>
          </button>
          <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
            <span className={`pill !h-5 !px-1.5 !text-[11px] ${statusInfo.tone}`}>{statusInfo.label}</span>
            {r.record && (
              <span onClick={(e) => e.stopPropagation()}>
                <Chip id={r.record} />
              </span>
            )}
            {r.at && <span className="t-meta num ml-auto !text-[11.5px]">{compactTableAge(r.at)}</span>}
            {r.kind === "history" && onReopen && (
              <button
                type="button"
                className="btn btn-quiet btn-sm !h-6 !px-2 !text-[11.5px]"
                onClick={(e) => {
                  e.stopPropagation();
                  void onReopen(r);
                }}
              >
                <RotateCcw className="size-3" />
                {r.historyStatus === "snoozed" ? "Un-snooze" : "Reopen"}
              </button>
            )}
          </div>
        </div>
      </li>
    );
  }

  return (
    <li className="row tri-row" data-i={i} aria-current={on ? "true" : undefined} onMouseEnter={onHover}>
      {hasSelectable && (
        <span className="tri-check">
          {isActionableItem && <input type="checkbox" className="check" checked={picked} onChange={onPick} aria-label={`Select ${r.title}`} />}
        </span>
      )}
      {lead}
      <button type="button" onClick={onOpen} className="min-w-0 flex-1 text-left">
        <span title={r.title} className="row-title">
          {r.title}
        </span>
        <span className="row-sub flex items-center gap-1.5">
          {whoLabel && <span className="mr-0.5 text-[var(--w-ink-2)]">{whoLabel}</span>}
          {src}
          <span className="truncate">{r.sub}</span>
        </span>
      </button>
      {r.record && (
        <span className="shrink-0" onClick={(e) => e.stopPropagation()}>
          <Chip id={r.record} />
        </span>
      )}
      {r.kind === "history" && onReopen && (
        <button
          type="button"
          className="btn btn-sm shrink-0"
          onClick={(e) => {
            e.stopPropagation();
            void onReopen(r);
          }}
        >
          <RotateCcw className="size-3.5" />
          {r.historyStatus === "snoozed" ? "Un-snooze" : "Reopen"}
        </button>
      )}
      <span className={`${isActionableItem ? "age " : ""}t-meta num shrink-0`}>{ago(r.at)}</span>
      {actions}
    </li>
  );
}
