"use client";

// Answer evidence is read from the response. Desktop uses a full-page reader, compact
// layouts use the existing sheet. Keep raw statements out of the rendered views.

import Link from "next/link";
import { createPortal } from "react-dom";
import { ReaderRecordTitle } from "./reader-record-title";
import { useReaderNavigation } from "./ask-reader";
import { useAskWorkspace } from "@/lib/ask-workspace";
import { isFileHandle, isTextOnlySource, parentEmailHandle } from "./files";
import { SafeBoundary } from "./ui/safe-boundary";
import { lazy, Suspense, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useSourcePages } from "./use-source-pages";
import { getSource, readStatement } from "@/lib/api";
import { ShowWork } from "./query-work";
import { SavedRowFields } from "./query-source";
import { plainError } from "@/lib/errors";
import { fieldLabel, formatDate, formatDateTime, isInternalField, isPlumbingValue, isRawGuid, safeHref } from "@/lib/format";
import { listed } from "@/lib/plain-working";
import { ArrowLeft, ArrowUpRight, Check, ChevronRight, Copy, FileText, Mail, Search, Table2, X } from "@/lib/icons";
import type { Answer, EvidenceItem, SourceView as SourceViewData, StatementRead } from "@/lib/types";
import { colLabel, isHiddenColumn, isIdColumn } from "./answer-format";
import { custody, leftOutLine, noLinkReason, whyLines, type Source } from "./answer-sources";
import { useW } from "@/app/(w)/shell";
import { cleanEvidenceTitle, groupLabelFor, isSavedQueryRow, resolveInternalRecordTarget } from "./evidence-list";
import { cleanMessageText, parseMessageParts } from "./comms/clean-message";
import { DefinitionLines } from "./definition-lines";
import { AskDrafts } from "./ask-drafts";
import type { Cited } from "./ask-answer-helpers";
import { useDesktopShell } from "./use-desktop-shell";
import { useLater } from "@/lib/use-later";

const FilePreview = lazy(() => import("./source-file-preview").then((m) => ({ default: m.SourceFilePreview })));

type Doc = NonNullable<Answer["documents"]>[number];
type EmailDraft = NonNullable<Answer["email_drafts"]>[number];

export type ContextView =
  | { k: "how"; section?: HowSection }
  | { k: "source"; n: number; group?: number[]; figure?: string }
  | { k: "figure"; figure: string; group?: number[] }
  | { k: "read"; ci: number; figure?: string; recordHandle?: string }
  | { k: "email"; i: number }
  | { k: "draft"; i: number }
  | { k: "file"; i: number };

/** The answer and what its panel is opened on. */
export interface AnswerContext {
  answer: Answer;
  /** the sources, numbered as the marks in the answer's text (``orderSources``) */
  sources: Source[];
  /** the steps in words and, per cited result, the step that read it (``stepsOf``) */
  steps: string[];
  stepOf: ReadonlyMap<number, number>;
  /** what was read that no step says, never left out silently (``readNotes``) */
  readNotes?: string[];
  view: ContextView;
  /** opens a drafted email for review before any send (the answer's Draft email) */
  onReviewEmail?: (i: number) => void;
}

const viewNames = (t: Cited) => {
  const views = (t.work?.views ?? []).length > 0 ? t.work!.views : (t.profile?.views ?? []);
  return listed([...new Set(views.map((v) => colLabel(v)).filter(Boolean))]);
};

/** The view's own title, for the panel's header and the phone sheet's. */
export function viewTitle(ctx: Pick<AnswerContext, "answer" | "sources">, v: ContextView): string {
  switch (v.k) {
    case "how": return "How I got this";
    case "source": return `Source ${v.n}`;
    case "figure": return v.figure;
    case "read": return ctx.answer.cited?.[v.ci]?.about ?? "";
    case "email": return ctx.answer.email_drafts?.[v.i]?.subject ?? "";
    case "draft": return ctx.answer.drafts?.[v.i]?.title ?? "";
    case "file": return ctx.answer.documents?.[v.i]?.name ?? "";
  }
}

/** A stable key for a view: the made-item cards say which one the panel has open. */
export const viewKey = (v: ContextView) => JSON.stringify(v);

// ---------------------------------------------------------------- what the answer made

const kb = (n: number) => `${Math.max(1, Math.round((n ?? 0) / 1024))} KB`;
const docType = (d: Doc) => (d.kind || d.name.split(".").pop() || "file").toUpperCase();

/** The emails, drafts and files the answer made, each a card that opens in the panel. */
export function MadeCards({ answer, open, onOpen }: { answer: Answer; open?: string | null; onOpen: (v: ContextView) => void }) {
  const items: { v: ContextView; icon: ReactNode; title: string; sub: string }[] = [
    ...(answer.email_drafts ?? []).map((d, i) => ({
      v: { k: "email", i } as ContextView,
      icon: <Mail aria-hidden />,
      title: d.subject,
      sub: (d.to ?? []).join(", "),
    })),
    ...(answer.drafts ?? []).map((d, i) => ({
      v: { k: "draft", i } as ContextView,
      icon: d.kind === "email" ? <Mail aria-hidden /> : <FileText aria-hidden />,
      title: d.email_subject || d.title,
      sub: d.to ?? "",
    })),
    ...(answer.documents ?? []).map((d, i) => ({
      v: { k: "file", i } as ContextView,
      icon: <FileText aria-hidden />,
      title: d.name,
      sub: `${docType(d)} · ${kb(d.size)}`,
    })),
  ];
  if (items.length === 0) return null;
  return (
    <div className="space-y-2" data-testid="answer-made">
      {items.map((x) => (
        <button key={viewKey(x.v)} type="button" className="ans-made" aria-pressed={open === viewKey(x.v)} onClick={() => onOpen(x.v)} data-testid="answer-made-card">
          <span className="ans-made-ic">{x.icon}</span>
          <span className="min-w-0 flex-1 text-left">
            <span className="block truncate font-semibold text-fg">{x.title}</span>
            <span className="ans-label block truncate text-muted">{x.sub}</span>
          </span>
          <ChevronRight className="size-4 shrink-0 text-faint" strokeWidth={2} aria-hidden />
        </button>
      ))}
    </div>
  );
}

// ---------------------------------------------------------------- chain of custody

function isUnresolvedRecord(item: EvidenceItem) {
  return item.system === "File" && item.handle.startsWith("record://");
}

function readerLabel(item: EvidenceItem) {
  if (!item.external_label) {
    if (isUnresolvedRecord(item)) return "Record";
    if (parentEmailHandle(item.handle)) return "Outlook";
  }
  return groupLabelFor(item);
}

type Step = { n: number; text: string; ci?: number; source?: number };
export type CustodyGroup = { system: string | null; steps: Step[]; reads: number };

/** The answer's reads in order, each under the system its rows came from (the system most of
 * the sources it read are in), then the sources opened outside any read, then the steps no
 * read says (a definition used, a figure worked out, a note read) under no system: an audit
 * trail by system, in the run's own words. */
export function custodyGroups(a: Answer, sources: Source[], steps: string[], stepOf: ReadonlyMap<number, number>, label = groupLabelFor): CustodyGroup[] {
  const cited = a.cited ?? [];
  const byRead = new Map<number, Map<string, number>>();
  for (const e of a.evidence ?? []) {
    for (const ci of e.read_in ?? []) {
      const m = byRead.get(ci) ?? new Map<string, number>();
      if (!e.handle.startsWith("sql://")) m.set(label(e), (m.get(label(e)) ?? 0) + 1);
      byRead.set(ci, m);
    }
  }
  const groups = new Map<string | null, Step[]>();
  const put = (system: string | null, step: Omit<Step, "n">) => groups.set(system, [...(groups.get(system) ?? []), { ...step, n: 0 }]);
  const said = new Set<number>();
  cited.forEach((t, ci) => {
    const systems = [...(byRead.get(ci) ?? new Map<string, number>()).entries()].sort((x, y) => y[1] - x[1]).map(([s]) => s);
    const n = stepOf.get(ci);
    if (n) said.add(n);
    put(systems[0] ?? null, { text: readWordsOf(t, n ? steps[n - 1] : ""), ci });
  });
  sources.forEach((s, i) => {
    if ((s.read_in ?? []).length > 0 || !s.opened) return;
    put(label(s), { text: cleanEvidenceTitle(s), source: i + 1 });
  });
  steps.forEach((st, i) => { if (!said.has(i + 1)) put(null, { text: st }); });
  let k = 0;
  const ordered = [...groups.entries()].sort((x, y) => (x[0] === null ? 1 : 0) - (y[0] === null ? 1 : 0));
  return ordered.map(([system, list]) => ({ system, reads: list.length, steps: list.map((st) => ({ ...st, n: ++k })) }));
}

/** A read in the run's words: the session's own (``described``), else its step, else what it
 * read; with how many rows or items it held. */
function readWordsOf(t: Cited, step: string): string {
  if (t.described?.trim()) return t.described.trim();
  if (step) return step;
  // a search kept before its own words were: what it found, by their own titles
  const at = t.columns.indexOf("title");
  const titles = at >= 0 ? [...new Set(t.rows.map((r) => cleanMessageText(r[at] ?? "").trim()).filter(Boolean))] : [];
  return titles.length > 0 ? titles.join(" \u00b7 ") : t.about;
}

/** A read whose rows can be opened in the panel. */
const statementRead = (t: Cited | undefined) => !!t && t.rows.length > 0;

// ---------------------------------------------------------------- figures

/** The sources that hold ``figure``: their backs say it, as the server matched them. */
export function figureSources(sources: Source[], figure: string): number[] {
  const out: number[] = [];
  sources.forEach((s, i) => { if ((s.backs ?? []).some((b) => (b.figures ?? []).includes(figure))) out.push(i + 1); });
  return out;
}

// ---------------------------------------------------------------- the panel

/** One context panel with a back arrow between its views. A new view opened from the answer
 * (a source number, a figure, How I got this, a made item) is pushed on the same history while
 * the panel shows this answer; another answer starts it again. */
export function AnswerContextPanel({ ctx, openKey, onClose, renderFile }: {
  ctx: AnswerContext;
  /** changes each time the answer opens a view (so the same view can be opened again) */
  openKey: string;
  onClose?: () => void;
  renderFile?: (doc: Doc) => ReactNode;
}) {
  type Entry = { view: ContextView; section?: HowSection };
  const entry = (view: ContextView): Entry => ({ view, section: view.k === "how" ? view.section : undefined });
  const [stack, setStack] = useState<{ answer: string; views: Entry[] }>({
    answer: ctx.answer.answer_id, views: [entry(ctx.view)],
  });
  useEffect(() => {
    setStack((cur) => {
      if (cur.answer !== ctx.answer.answer_id) return { answer: ctx.answer.answer_id, views: [entry(ctx.view)] };
      const top = cur.views[cur.views.length - 1];
      return viewKey(top.view) === viewKey(ctx.view) ? cur : { ...cur, views: [...cur.views, entry(ctx.view)] };
    });
  }, [openKey]); // eslint-disable-line react-hooks/exhaustive-deps
  const { view } = stack.views[stack.views.length - 1];
  const select = (next: HowSection) => setStack((cur) => ({
    ...cur, views: [...cur.views.slice(0, -1), { view, section: next }],
  }));
  const depth = stack.views.length;
  const previous = stack.views[depth - 2];
  const navigation = useReaderNavigation();
  const reader = !!navigation;
  // Grouping can reorder reads and split steps with identical wording. The original
  // stepOf still indexes the text, but source references use the displayed numbers.
  const { answer, sources, steps, stepOf } = ctx;
  const groups = useMemo(() => custodyGroups(answer, sources, steps, stepOf, reader ? readerLabel : groupLabelFor),
    [answer, sources, steps, stepOf, reader]);
  const displayedSteps = useMemo(() => {
    const numbers = new Map<number, number>();
    for (const group of groups) {
      for (const step of group.steps) if (step.ci !== undefined) numbers.set(step.ci, step.n);
    }
    return numbers;
  }, [groups]);
  const parent = useRef<HTMLButtonElement>(null);
  const returnFocus = useRef<HTMLElement | null>(null);
  const go = (v: ContextView) => {
    if (reader && view.k === "how" && document.activeElement instanceof HTMLElement) {
      returnFocus.current = document.activeElement;
    }
    setStack((cur) => ({ ...cur, views: [...cur.views, entry(v)] }));
  };
  useLayoutEffect(() => {
    if (!navigation?.trail) return;
    const saved = view.k === "how" ? returnFocus.current : null;
    if (saved) returnFocus.current = null;
    const target = saved?.isConnected ? saved : parent.current ?? navigation.back.current;
    target?.focus({ preventScroll: true });
  }, [depth, navigation?.back, navigation?.trail, view.k]);
  const back = () => setStack((cur) => ({ ...cur, views: cur.views.slice(0, -1) }));
  return (
    <div className="ans-panel flex h-full min-h-0 flex-col" data-testid="answer-context" data-view={view.k}>
      {navigation?.trail && createPortal(
        <>
          {previous && (
            <>
              <span aria-hidden>/</span>
              <button ref={parent} type="button" onClick={back} data-testid="answer-context-back">
                <span className="truncate">{previous.view.k === "how" && previous.section
                  ? sectionNames[previous.section] : viewTitle(ctx, previous.view)}</span>
              </button>
            </>
          )}
          <span aria-hidden>/</span>
          <span aria-current="page" className="truncate">{view.k === "read" ? "Rows" : viewTitle(ctx, view)}</span>
        </>,
        navigation.trail,
      )}
      {!reader && (onClose || stack.views.length > 1) && (
      <div className="flex shrink-0 items-center gap-1 border-b border-border px-3 py-2.5">
        {stack.views.length > 1 && (
          <button type="button" onClick={back} aria-label="Back" title="Back" className="ans-icon-btn" data-testid="answer-context-back">
            <ArrowLeft className="size-4" strokeWidth={2} aria-hidden />
          </button>
        )}
        <h2 className="min-w-0 flex-1 truncate px-1 text-[15px] font-semibold text-fg">{onClose || stack.views.length > 1 ? viewTitle(ctx, view) : ""}</h2>
        {onClose && (
          <button type="button" onClick={onClose} aria-label="Close side panel" title="Close" className="ans-icon-btn" data-testid="close-side-panel">
            <X className="size-4" strokeWidth={2} aria-hidden />
          </button>
        )}
      </div>
      )}
      {/* A drill-down keeps the originating list, its expanded steps and scroll position. */}
      {stack.views.map((entry, i) => entry.view.k === "how" && (reader || i === depth - 1) && (
        <div key={stack.answer + ":" + i} hidden={i !== depth - 1} className="reader-overview min-h-0 flex-1 overflow-y-auto px-5 py-4 md:pt-0">
          {reader && <h1 className="reader-title">{ctx.answer.question}</h1>}
          <HowView ctx={ctx} groups={groups} go={go} section={entry.section} select={select} />
        </div>
      ))}
      {view.k !== "how" && (
      <div className="reader-body min-h-0 flex-1 overflow-y-auto px-5 py-4" key={viewKey(view) + depth}>
        {view.k === "source" && <SourceView key={ctx.sources[view.n - 1]?.handle} ctx={ctx} displayedSteps={displayedSteps} n={view.n} group={view.group} go={go} figure={view.figure} />}
        {view.k === "figure" && <FigureView ctx={ctx} displayedSteps={displayedSteps} group={view.group} figure={view.figure} go={go} />}
        {view.k === "read" && <ReadView key={view.ci} ctx={ctx} ci={view.ci} figure={view.figure} recordHandle={view.recordHandle} />}
        {view.k === "email" && (
          <EmailView
            d={ctx.answer.email_drafts?.[view.i]}
            onReview={ctx.onReviewEmail ? () => {
              // Preparation errors are shown in the thread, outside this reader.
              navigation?.onReturn();
              ctx.onReviewEmail?.(view.i);
            } : undefined}
          />
        )}
        {view.k === "draft" && ctx.answer.drafts?.[view.i] && <AskDrafts drafts={[ctx.answer.drafts[view.i]]} record={null} />}
        {view.k === "file" && ctx.answer.documents?.[view.i] && (renderFile ? renderFile(ctx.answer.documents[view.i]) : <FileFallback doc={ctx.answer.documents[view.i]} />)}
      </div>
      )}
    </div>
  );
}

function Part({ id, title, children, testId }: { id?: string; title: string; children: ReactNode; testId: string }) {
  return (
    <section className="border-b border-border py-4 first:pt-0 max-md:first-of-type:pt-0 last:border-0" data-testid={testId}>
      <h3 id={id} tabIndex={id ? -1 : undefined} className="ans-label mb-2 scroll-mt-16 font-semibold text-muted">{title}</h3>
      {children}
    </section>
  );
}

function rowCount(read: Pick<Cited, "rows" | "records">): string {
  const shown = read.rows.length;
  const count = shown.toLocaleString("en-US");
  return shown < read.records
    ? `${count} of ${read.records.toLocaleString("en-US")} rows`
    : `${count} ${shown === 1 ? "row" : "rows"}`;
}

function RowLink({ read, open, desktop }: {
  read: Cited;
  open: () => void;
  desktop: boolean | null;
}) {
  const rows = rowCount(read);
  return (
    <button type="button" className="ans-link ans-row-link" onClick={open}>
      {desktop ? <><Table2 className="size-3.5" aria-hidden />View {rows}</> : "See the rows"}
    </button>
  );
}

function CustodySteps({ steps, answer, go, desktop }: {
  desktop: boolean | null;
  steps: Step[];
  answer: Answer;
  go: (view: ContextView) => void;
}) {
  return (
    <ol className="ans-steps" data-testid="how-custody-steps">
      {steps.map(({ n, text, ci, source }) => (
        <li key={n} className="grid grid-cols-[24px_1fr] gap-2">
          <span className="ans-label text-muted tabular-nums">{n}</span>
          <span>
            {text}
            {ci !== undefined && statementRead(answer.cited?.[ci]) && (
              <RowLink read={answer.cited![ci]} open={() => go({ k: "read", ci })} desktop={desktop} />
            )}
            {source !== undefined && (
              <button type="button" className="ans-link" onClick={() => go({ k: "source", n: source })}>
                <FileText className="hidden size-3.5 lg:block" aria-hidden /> Source {source}
              </button>
            )}
          </span>
        </li>
      ))}
    </ol>
  );
}

const sectionNames = { why: "Why", trail: "Chain of custody", sources: "Sources" };
type HowSection = keyof typeof sectionNames;
type SectionLink = { key: HowSection; label: string; count: number };

function HowTabs({ id, items, active, select }: {
  id: string;
  items: SectionLink[];
  active: HowSection;
  select: (key: HowSection) => void;
}) {
  return (
    <div role="tablist" aria-label="Answer sections" className="ans-tabs">
      {items.map(({ key, label, count }, i) => (
        <button
          type="button" key={key} role="tab" id={id + "-tab-" + key}
          aria-selected={active === key} aria-controls={id + "-pane-" + key}
          tabIndex={active === key ? 0 : -1}
          onClick={() => select(key)}
          onKeyDown={(event) => {
            if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
            const last = items.length - 1;
            const next = {
              ArrowLeft: i === 0 ? last : i - 1, ArrowRight: i === last ? 0 : i + 1,
              Home: 0, End: last,
            }[event.key];
            if (next === undefined) return;
            event.preventDefault();
            select(items[next].key);
            document.getElementById(id + "-tab-" + items[next].key)?.focus();
          }}
        >
          {label}{key === "sources" && count > 0 && <span>{count}</span>}
        </button>
      ))}
    </div>
  );
}

function HowView({ ctx, groups, go, section, select }: {
  groups: CustodyGroup[];
  ctx: AnswerContext;
  go: (v: ContextView) => void;
  section?: HowSection;
  select: (key: HowSection) => void;
}) {
  const workspace = useAskWorkspace();
  const desktop = useDesktopShell() && workspace;
  const a = ctx.answer;
  const why = a.extras?.why ?? [];
  const edge = [
    ...(a.extras?.assumptions ?? []),
    ...(a.inspect?.coverage ? [a.inspect.coverage] : []),
    ...(a.checked?.why ? [a.checked.why] : []),
    ...(a.check?.disagrees ?? []),
    ...(a.inspect?.not_stated ?? []),
    ...(a.extras?.also_found ?? []),
  ];
  const reader = useReaderNavigation();
  const systemLabel = reader ? readerLabel : groupLabelFor;
  const left = leftOutLine(a.sources_left_out);
  const searchable = !!reader && desktop && ctx.sources.length > 0;
  const [query, setQuery] = useState("");
  const search = useRef<HTMLInputElement>(null);
  const clear = () => {
    setQuery("");
    search.current?.focus();
  };
  // Number and describe the whole list first. Details may refer to an earlier citation.
  const labels = useMemo(() => {
    const details = whyLines(ctx.sources);
    const rows = ctx.sources.map((source, i) => {
      const date = when(source);
      const system = systemLabel(source);
      const byline = date ? `${system} · ${date}` : system;
      const title = sourceTitle(source);
      const detail = details[i];
      const n = i + 1;
      // Search the same public descriptions as before. Never print the field
      // dump as a subtitle, or use row contents as the title of a calculation.
      const read = searchable ? linkedResult(source, a.cited) : null;
      const description = read?.described?.trim();
      const heading = description || title;
      const label = read && description ? rowCount(read) : byline;
      const text = [n, title, byline, detail, description, label].join(" ").toLowerCase();
      const visible = [n, heading, label].join(" ").toLowerCase();
      return { n, handle: source.handle, heading, label, detail, text, visible };
    });
    if (searchable) {
      // Resolve collisions before filtering so search never changes a source's title.
      const byHeading = new Map<string, number[]>();
      rows.forEach(({ heading }, i) => {
        const key = heading.trim().replace(/\s+/g, " ").toLowerCase();
        if (!byHeading.has(key)) byHeading.set(key, []);
        byHeading.get(key)!.push(i);
      });
      for (const indices of byHeading.values()) {
        if (indices.length < 2) continue;
        const hints = distinctRecordFields(indices.map((i) => ctx.sources[i]));
        hints.forEach((hint, j) => {
          const row = rows[indices[j]];
          row.heading += ` · ${hint}`;
          row.visible += " " + hint.toLowerCase();
          row.text += " " + hint.toLowerCase();
        });
      }
    }
    return rows;
  }, [ctx.sources, a.cited, searchable, systemLabel]);
  const needle = searchable ? query.trim().toLowerCase() : "";
  const matches = needle ? labels.filter((item) => item.text.includes(needle)) : labels;
  const id = useId();
  const hasAssumptions = edge.length > 0 || (a.definitions?.length ?? 0) > 0;
  const trailCount = groups.reduce((sum, group) => sum + group.steps.length, 0) + (ctx.readNotes?.length ?? 0);
  const index: SectionLink[] = ([
    { key: "why", label: sectionNames.why, count: why.length, show: why.length > 0 || hasAssumptions },
    { key: "trail", label: sectionNames.trail, count: trailCount, show: trailCount > 0 },
    { key: "sources", label: sectionNames.sources, count: ctx.sources.length, show: ctx.sources.length > 0 || left },
  ] as const).filter((item) => item.show);
  const active = index.find((item) => item.key === section)?.key ?? index[0]?.key;
  const tabs = desktop && index.length > 1 && active;
  const pane = (key: HowSection, children: ReactNode) => {
    if (!tabs) return children;
    if (!index.some((item) => item.key === key)) return null;
    return (
      <div role="tabpanel" id={id + "-pane-" + key} aria-labelledby={id + "-tab-" + key}
        hidden={active !== key} tabIndex={0} className="ans-pane">
        {children}
      </div>
    );
  };
  return (
    <div
      className="text-[15px] leading-[1.55]" data-testid="answer-how"
      onKeyDown={(event) => {
        if (event.key !== "Escape" || event.defaultPrevented || event.nativeEvent.isComposing) return;
        if (!searchable || !query || active !== "sources") return;
        event.preventDefault();
        clear();
      }}
    >
      {tabs ? <HowTabs id={id} items={index} active={tabs} select={select} /> : index.length > 1 && (
        <nav aria-label="Answer sections" className="sticky top-0 z-10 hidden h-11 items-center gap-3 overflow-x-auto border-b border-border bg-[var(--w-panel,var(--bg))] md:flex">
          {index.map(({ key, label, count }) => (
            <a
              key={key}
              href={`#${id}-${key}`}
              className="ans-link inline-flex shrink-0 items-center gap-1 rounded-md py-1 font-medium focus-visible:outline-offset-[-2px]"
              onClick={(event) => {
                // Keep the answer panel's Back stack and the page URL unchanged.
                event.preventDefault();
                const heading = document.getElementById(id + "-" + key);
                heading?.focus({ preventScroll: true });
                heading?.scrollIntoView({ block: "start" });
              }}
            >
              {label}{count > 0 && <span className="ans-num tabular-nums">{count}</span>}
            </a>
          ))}
        </nav>
      )}
      {pane("why", <>
        {why.length > 0 && (
          <Part id={id + "-why"} title="Why this answer" testId="how-why">
            <ul className="space-y-1.5">{why.map((w, i) => <li key={i}>{w}</li>)}</ul>
          </Part>
        )}
        {hasAssumptions && (
          <Part id={why.length ? undefined : id + "-why"} title="Assumptions and edge cases" testId="how-assumptions">
            <ul className="list-disc space-y-1.5 pl-5">{edge.map((x, i) => <li key={i}>{x}</li>)}</ul>
            <DefinitionLines definitions={a.definitions ?? []} testId="how-definitions" />
          </Part>
        )}
      </>)}
      {pane("trail", <>
        {(groups.length > 0 || (ctx.readNotes ?? []).length > 0) && (
          <Part id={id + "-trail"} title="Chain of custody" testId="how-custody">
            {groups.map((group, i) => {
              const list = <CustodySteps desktop={desktop} steps={group.steps} answer={a} go={go} />;
              if (group.system === null && (!desktop || groups.length === 1)) return <div key="other-steps">{list}</div>;
              return (
                <details key={`system:${group.system}`} className="group" open={!!desktop && i === 0} data-testid="how-custody-group">
                  <summary className="flex cursor-pointer list-none items-center gap-2 py-3 [&::-webkit-details-marker]:hidden">
                    <ChevronRight className="size-3.5 shrink-0 text-muted transition-transform group-open:rotate-90" strokeWidth={2} aria-hidden />
                    <span className="min-w-0 flex-1 font-medium text-fg">{group.system ?? "Other steps"}</span>
                    <span className="ans-label shrink-0 text-muted tabular-nums">
                      {group.reads} {desktop ? (group.reads === 1 ? "step" : "steps") : (group.reads === 1 ? "read" : "reads")}
                    </span>
                  </summary>
                  {list}
                </details>
              );
            })}
            {(ctx.readNotes ?? []).length > 0 && (
              <ul className="mt-2 space-y-1 px-3" data-testid="simple-coverage">{(ctx.readNotes ?? []).map((x, i) => <li key={i}>{x}</li>)}</ul>
            )}
            {a.freshness?.as_of && <p className="ans-label mt-2 text-muted">As of {formatDateTime(a.freshness.as_of)}</p>}
          </Part>
        )}
      </>)}
      {pane("sources", <>
        {(ctx.sources.length > 0 || left) && (
          <Part id={id + "-sources"} title="Sources" testId="how-sources">
            {searchable && (
              <div className="reader-source-find">
                <Search aria-hidden className="size-4" />
                <input
                  type="search" ref={search} aria-label="Search sources" placeholder="Search sources"
                  value={query} onChange={(event) => setQuery(event.currentTarget.value)}
                />
                {query && (
                  <button type="button" aria-label="Clear source search" onClick={clear}>
                    <X aria-hidden className="size-4" />
                  </button>
                )}
              </div>
            )}
            {needle && !matches.length && <p className="reader-source-empty" role="status">No matching sources.</p>}
            <ol className="space-y-0.5">
              {matches.map(({ n, handle, heading, label, detail, visible }) => (
                <li key={`${handle}-${n}`}>
                  <button type="button" onClick={() => go({ k: "source", n })} className={searchable ? "ans-src reader-source" : "ans-src"} data-testid="how-source" data-n={n}>
                    <span className="ans-num">{n}</span>
                    {searchable ? <>
                      <span className="reader-source-title">
                        {heading}
                        {needle && !visible.includes(needle) && <span className="block ans-label">Match in source details</span>}
                      </span>
                      <span className="ans-label">{label}</span>
                      <ChevronRight className="size-4" aria-hidden />
                    </> : (
                      <span className="min-w-0 text-left">
                        <span className="block font-medium leading-snug text-fg">{heading}</span>
                        <span className="ans-label block text-muted">{label}</span>
                        <span className="ans-label mt-0.5 block text-muted">{detail}</span>
                      </span>
                    )}
                  </button>
                </li>
              ))}
            </ol>
            {left && <p className="ans-label mt-2 text-muted" data-testid="answer-sources-left-out">{left}</p>}
          </Part>
        )}
      </>)}
    </div>
  );
}

/** A mail's or file's own date; a record's "when" is often the time it was read: not said. */
function when(s: EvidenceItem): string {
  return s.when && (s.system === "Email" || s.system === "Teams" || s.system === "File") ? formatDate(s.when, { short: true }) : "";
}

function sourceTitle(s: EvidenceItem): string {
  const t = cleanEvidenceTitle(s);
  return s.system === "Email" ? t.replace(/^(?:(?:RE|FW|Fwd):\s*|\[External\]\s*)+/gi, "") : t;
}

/** Match both the read index and the result handle. Equal row counts are not identity. */
function linkedResult(s: Source, cited: Answer["cited"]) {
  if (!s.handle.startsWith("sql://")) return null;
  const indices = [...new Set(s.read_in ?? [])];
  const read = indices.length === 1 ? cited?.[indices[0]] : undefined;
  return read?.result === s.handle ? read : null;
}

function OpenLinks({ s, hasRows = false, children }: { s: EvidenceItem; hasRows?: boolean; children?: ReactNode }) {
  const inApp = s.can_open === false ? null : safeHref(s.open_url);
  const ext = s.can_open === false ? null : safeHref(s.external_url);
  const sql = s.handle.startsWith("sql://");
  const why = noLinkReason(s);
  const reader = useReaderNavigation();
  const { openRecord } = useW();
  const message = s.system === "Email" || s.system === "Teams";
  const messageLabel = reader && s.system === "Teams" ? "Open the message" : "Open the email";
  const file = s.system === "File" && !(reader && isUnresolvedRecord(s));
  const record = reader && !sql && !message && !file && inApp
    ? resolveInternalRecordTarget(s, inApp, null) ??
      (inApp.startsWith("/source?") && s.handle ? { handle: s.handle, page: inApp } : null)
    : null;
  return (
    <div className="mt-4 flex flex-wrap items-center gap-x-4 gap-y-1.5">
      {children}
      {inApp && (
        <Link
          className="ans-open"
          href={inApp}
          data-testid="answer-source-open"
          onClick={record ? (event) => {
            // Keep the original URL for new tabs and modified clicks.
            if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
            event.preventDefault();
            openRecord(record.handle, record.page);
          } : undefined}
        >
          {isSavedQueryRow(s) ? "Open saved row" : sql ? (hasRows ? "Open full result" : "See the rows") : message ? messageLabel : file ? "Open the file" : "Open the record"}
          {record && <ChevronRight aria-hidden className="size-4" />}
        </Link>
      )}
      {ext && <a className="ans-open" href={ext} target="_blank" rel="noreferrer" data-testid="answer-source-system">{s.external_label ?? `Open in ${reader ? readerLabel(s) : groupLabelFor(s)}`}<ArrowUpRight className="size-3.5" strokeWidth={2} aria-hidden /></a>}
      {!ext && why && (reader && (record || (sql && inApp)) ? (
        <details className="reader-link-info">
          <summary><ChevronRight aria-hidden className="size-4" />{sql ? "About this result" : "About this record"}</summary>
          <p data-testid="answer-source-no-link">{why}</p>
        </details>
      ) : <span className="ans-label text-muted" data-testid="answer-source-no-link">{why}</span>)}
    </div>
  );
}

/** The fields of a record the answer used, in plain words. */
function usedFields(s: Source) {
  return (s.facts ?? [])
    .filter((f) => f.column !== "snippet" && f.value && !isInternalField(f.column))
    .map((f) => ({
      column: f.column, phrase: f.phrase, value: f.value,
      label: f.phrase ? f.phrase.charAt(0).toUpperCase() + f.phrase.slice(1) : f.label || fieldLabel(f.column),
    }));
}

/** A single comparable field from the record reader, preferring record numbers.
 * No free text, identifiers from URLs, or guesses when a field is missing or repeated. */
function distinctRecordFields(sources: Source[]): string[] {
  const hidden = /(?:^|[._ ])(?:handle|excerpt|snippet)$/i;
  const fields = sources.map((s) => {
    const values = new Map<string, string | null>();
    if (s.handle.startsWith("sql://") || s.system === "Query" || s.system === "Email" ||
        s.system === "Teams" || (s.system === "File" && !isUnresolvedRecord(s))) return values;
    for (const { column, phrase, label, value } of usedFields(s)) {
      if (values.has(label)) {
        values.set(label, null);
        continue;
      }
      // Keep the whole field short enough for an inline title, never truncate an ID.
      const readable = !phrase && !hidden.test(column) && !hidden.test(label) && !isInternalField(label)
        && label.length + value.length <= 32 && /^[\p{L}][\p{L}\p{N} #().%-]*$/u.test(label)
        && /\d/.test(value) && /^[\p{L}\p{N}.,%+−-]+$/u.test(value)
        && !isRawGuid(value) && !isPlumbingValue(value)
        && ![label, value].some((part) => part === s.handle || part === s.excerpt);
      values.set(label, readable ? value : null);
    }
    return values;
  });
  const labels = [...fields[0].keys()].sort((a, b) => Number(isIdColumn(b)) - Number(isIdColumn(a)));
  for (const label of labels) {
    const values = fields.map((row) => row.get(label));
    if (values.every(Boolean) && new Set(values.map((v) => v?.toLowerCase())).size === sources.length) {
      return values.map((value) => `${label} ${value}`);
    }
  }
  return [];
}

/** A message or file's own words, read through the reader's door, with the cited passage lit. */
/** Where ``needle`` sits in ``hay``, spacing and case aside; null when it does not. */
function locate(hay: string, needle: string): [number, number] | null {
  const words = needle.split(/\s+/).filter(Boolean).map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  if (words.length === 0) return null;
  const m = new RegExp(words.join("\\s+"), "i").exec(hay);
  return m ? [m.index, m.index + m[0].length] : null;
}

function Lit({ text, at }: { text: string; at: [number, number] | null }) {
  if (!at) return <>{text}</>;
  return <>{text.slice(0, at[0])}<mark data-testid="answer-source-cited">{text.slice(at[0], at[1])}</mark>{text.slice(at[1])}</>;
}

/** A message or file's own words as a person reads them (the mail plumbing the app's message
 * view strips: inline-image refs, SafeLinks wrappers, repeated addresses; the quoted chain,
 * signature and disclaimers folded), read through the reader's door, with the passage the
 * answer used lit. A passage that is only the subject is not lit. */
function SourceText({ s, first }: { s: Source; first: SourceViewData | null }) {
  const { text, next, err, more, loadMore } = useSourcePages(s.handle, first);
  const [open, setOpen] = useState(false);
  const raw = cleanMessageText((s.excerpt ?? "").replace(/^["\u201c]|["\u201d]$/g, "")).trim();
  const excerpt = raw && !locate(cleanMessageText(s.title ?? ""), raw) ? raw : "";
  const parts = useMemo(() => (!first ? null : parseMessageParts(text, { isEmail: s.system === "Email", isTeams: s.system === "Teams" })), [first, text, s.system]);
  if (!parts) return excerpt ? <blockquote className="ans-quote"><mark data-testid="answer-source-cited">{excerpt}</mark></blockquote> : null;
  const rest = [parts.quoted, parts.signature, parts.disclaimer, parts.technical].filter((x) => x.trim()).join("\n\n");
  const inMain = excerpt ? locate(parts.main, excerpt) : null;
  const inRest = excerpt && !inMain ? locate(rest, excerpt) : null;
  const showRest = open || !!inRest;
  return (
    <div data-testid="answer-source-text">
      <div className="ans-mail-text"><Lit text={parts.main} at={inMain} /></div>
      {rest && showRest && <div className="ans-mail-text mt-3 text-muted"><Lit text={rest} at={inRest} /></div>}
      {excerpt && !inMain && !inRest && <blockquote className="ans-quote mt-3"><mark data-testid="answer-source-cited">{excerpt}</mark></blockquote>}
      {err && <p className="ans-label text-risk">{err}</p>}
      {((rest && !showRest) || next != null) && (
        <button type="button" className="ans-link mt-2" disabled={more} onClick={() => (rest && !showRest ? setOpen(true) : loadMore())}>Show more</button>
      )}
    </div>
  );
}

/** The source as its system and Workbench hold it on record (``custody``, read when opened
 * through the reader's door) and, for a message or file, its own words. */
function useSourceView(s: Source | undefined, inlineRow = false): { view: SourceViewData | null; err: string | null } {
  const [view, setView] = useState<SourceViewData | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const handle = s && s.can_open !== false && (!s.handle.startsWith("sql://")
    || (inlineRow && isSavedQueryRow(s) && safeHref(s.open_url))) ? s.handle : null;
  useEffect(() => {
    setView(null);
    setErr(null);
    if (!handle) return;
    const ctl = new AbortController();
    getSource(handle, 0, ctl.signal).then((next) => {
      if (ctl.signal.aborted) return;
      if (inlineRow && (next.handle !== handle || !next.query)) setErr("The saved row isn’t available.");
      else if (!next.handle || next.handle === handle) setView(next);
    }).catch((e) => { if (!ctl.signal.aborted) setErr(plainError(e)); });
    return () => ctl.abort();
  }, [handle, inlineRow]);
  // React renders the new source once before its effect has cleared the old result.
  if (inlineRow && (!handle || view?.handle !== handle)) return { view: null, err };
  return { view, err };
}

/** The original stays on demand. Captured text and the source link remain available
 * when an original cannot be opened, or its viewer fails to load. */
function previewOriginal(source: Source, view: SourceViewData) {
  const href = safeHref(source.open_url);
  const original = href?.startsWith("/source?") ? new URL(href, window.location.origin).searchParams.get("original") : null;
  return view.handle === source.handle && !isTextOnlySource(view, original) ? { original } : null;
}

function ReaderFile({ source, view, original, open, toggle }: {
  source: Source;
  view: SourceViewData;
  original: string | null;
  open: boolean;
  toggle: () => void;
}) {
  return (
    <div className="reader-file" data-expanded={open}>
      <button type="button" className="ans-open" aria-expanded={open} onClick={toggle}>
        {open ? "Hide preview" : "Preview file"}
      </button>
      {open && (
        <SafeBoundary label="File preview">
          <Suspense fallback={<p role="status">Opening preview</p>}>
            <FilePreview handle={source.handle} view={view} originalParam={original} reader />
          </Suspense>
        </SafeBoundary>
      )}
    </div>
  );
}

function SourceView({ ctx, displayedSteps, n, group, go, figure }: {
  ctx: AnswerContext;
  displayedSteps: ReadonlyMap<number, number>;
  n: number;
  group?: number[];
  figure?: string;
  go: (v: ContextView) => void;
}) {
  const workspace = useAskWorkspace();
  const desktop = useDesktopShell() && workspace;
  const s = ctx.sources[n - 1];
  const reader = useReaderNavigation();
  const saved = !!reader && !!s && isSavedQueryRow(s);
  const { view: held, err } = useSourceView(s, saved);
  const [preview, setPreview] = useState(false);
  if (!s) return null;
  const sql = s.handle.startsWith("sql://");
  // Saved rows may use File as a fallback. Their handle still identifies a record.
  const fallbackRecord = !!reader && isUnresolvedRecord(s);
  const text = !sql && !fallbackRecord && (s.system === "Email" || s.system === "Teams" || s.system === "File");
  const attachment = reader && held && isFileHandle(s.handle) ? previewOriginal(s, held) : null;
  const read = linkedResult(s, ctx.answer.cited);
  const calculation = read && read.rows.length > 0
    && read.columns.some((col, i) => !isHiddenColumn(col, read.rows, i)) ? read : null;
  const fields = calculation || saved ? [] : usedFields(s);
  // the reads that worked it out (a statement's); a search that found it is the source itself
  const reads = [...new Set(s.read_in ?? [])].filter((ci) => {
    const t = ctx.answer.cited?.[ci];
    if (!t || (sql && t !== read)) return false;
    return figure ? true : statementRead(t) && !!(t.query || t.work);
  });
  const others = !s.thread ? (s.records ?? []).slice(1) : [];
  const who = s.who && (s.system === "Email" || s.system === "Teams") ? s.who : null;
  const record = !!reader && !text && !sql;
  // A file without a separate read already carries its date in the custody line.
  const calculationIndex = reader && calculation && reads.length === 1 ? reads[0] : null;
  const showOriginFirst = record || calculationIndex !== null || (!!reader && isFileHandle(s.handle) && !s.read_in?.length && !who && !s.no_link);
  const origin = custody(s, ctx.answer.cited ?? [], displayedSteps, viewNames, reader ? readerLabel : groupLabelFor);
  const provenance = (
    <p className="ans-label mt-3 text-muted" data-testid="answer-source-custody">
      {calculationIndex !== null ? [groupLabelFor(s), origin].filter(Boolean).join(" · ") : origin}
    </p>
  );
  const links = (
    <OpenLinks s={s} hasRows={reads.length > 0 || !!calculation}>
      {calculationIndex !== null && (
        <button type="button" className="ans-open cursor-pointer" onClick={() => go({ k: "read", ci: calculationIndex, figure })}>
          View calculation details
        </button>
      )}
    </OpenLinks>
  );
  const focused = figure && !text && fields.length
    ? matchingCells(fields.map((f) => f.label), [fields.map((f) => f.value)], figure) : null;
  const facts = !text && fields.length > 0 ? (
    <dl className="ans-fields" data-testid="answer-source-fields">
      {fields.map((f, i) => <div key={i}><dt>{f.label}</dt><dd className={focused && focused.hit(f.value, i) ? "is-hit" : undefined}>{f.value}</dd></div>)}
    </dl>
  ) : null;
  return (
    <div className="text-[15px] leading-[1.55]" data-testid="answer-source-view">
      {(group ?? []).length > 1 && (
        <div className="mb-3 flex flex-wrap gap-1.5" data-testid="answer-source-group">
          {group!.map((m) => (
            <button key={m} type="button" className="ans-num" aria-pressed={m === n} aria-label={`Source ${m}`} onClick={() => m !== n && go({ k: "source", n: m, group })}>{m}</button>
          ))}
        </div>
      )}
      {saved ? (
        <header>
          <p className="flex items-center gap-2 text-[16px] leading-6 text-fg">
            <Table2 aria-hidden className="size-[17px] text-[var(--w-blue)]" />{s.kind}
          </p>
          <h3 className="mt-1.5 text-[26px] font-semibold leading-snug tracking-[-0.02em] text-fg [overflow-wrap:anywhere]">
            {s.title?.startsWith(s.kind + " · ") ? s.title.slice(s.kind.length + 3) : s.title}
          </h3>
          {s.can_open === false || !safeHref(s.open_url)
            ? <p data-testid="answer-source-no-link" className="mt-5 text-base">{noLinkReason(s) ?? "The saved row isn’t available."}</p>
            : err ? <p role="status" className="mt-5 text-risk">{err}</p>
            : held?.query ? <SavedRowFields query={held.query} />
            : <p role="status" className="mt-5">Loading saved row</p>}
        </header>
      ) : record ? (
        <header className="record-summary">
          <div className="record-identity">
            <h3><ReaderRecordTitle title={sourceTitle(s)} /></h3>
            {links}
          </div>
          {facts}
          {provenance}
        </header>
      ) : (
        <>
          {showOriginFirst ? provenance : <p className="ans-label text-muted"><span className="ans-num mr-1.5">{n}</span>{reader ? readerLabel(s) : groupLabelFor(s)}{when(s) ? ` \u00b7 ${when(s)}` : ""}{who ? ` \u00b7 ${who}` : ""}</p>}
          <h3 className="mt-1.5 text-[16px] font-semibold leading-snug text-fg">
            {sql ? s.title : sourceTitle(s)}
          </h3>
        </>
      )}
      {calculationIndex !== null && calculation && (
        <p className="mt-3">{readWordsOf(calculation, stepText(ctx, calculationIndex))}</p>
      )}
      {attachment && held && (
        <ReaderFile source={s} view={held} original={attachment.original} open={preview} toggle={() => setPreview((v) => !v)} />
      )}
      <div className="mt-3">
        {text && (err ? <p className="ans-label text-risk">{err}</p> : attachment && (held?.text || s.excerpt) ? (
          <details className="reader-extract">
            <summary><ChevronRight aria-hidden className="size-4" />Text from the file</summary>
            <SourceText s={s} first={held} />
          </details>
        ) : <SourceText s={s} first={held} />)}
        {calculation && <><ReadCoverage t={calculation} /><Rows t={calculation} source figure={figure} /></>}
        {!record && facts}
        {fallbackRecord && (held?.text || s.excerpt) ? (
          <details className="reader-extract">
            <summary><ChevronRight aria-hidden className="size-4" />Original record text</summary>
            <SourceText s={s} first={held} />
          </details>
        ) : !text && !saved && !calculation && fields.length === 0 && s.excerpt && <p className="ans-mail-text">{s.excerpt}</p>}
      </div>
      {calculationIndex === null && desktop && reads.length > 0 && <h4 className="mt-6 font-medium text-fg">How it was used</h4>}
      {calculationIndex === null && reads.map((ci) => {
        const t = ctx.answer.cited![ci];
        const visible = t.rows.length > 0 && t.columns.some((col, i) => !isHiddenColumn(col, t.rows, i));
        return (
          <div key={ci} className="mt-3">
            <p>{readWordsOf(t, stepText(ctx, ci))}</p>
            {figure && <ReadCoverage t={t} />}
            {visible && s.can_open !== false && (
              <RowLink read={t} open={() => go({ k: "read", ci, figure, recordHandle: figure && !sql ? s.handle : undefined })} desktop={desktop} />
            )}
          </div>
        );
      })}
      {desktop && (held?.custody ?? []).length > 0 && <h4 className="mt-6 font-medium text-fg">Record history</h4>}
      {!showOriginFirst && (!saved || reads.length > 0) && provenance}
      {(held?.custody ?? []).length > 0 && (
        <ol className="ans-label mt-1.5 space-y-0.5 border-l-2 border-border pl-3 text-muted" data-testid="answer-source-trail">
          {(held?.custody ?? []).map((l, i) => <li key={i}>{l}</li>)}
        </ol>
      )}
      {others.length > 0 && (
        <p className="ans-label mt-2 text-muted">
          {others.map((r, j) => {
            const href = safeHref(r.open_url);
            return <span key={j}>{j > 0 && " \u00b7 "}{href ? <Link href={href} className="ans-link">{cleanEvidenceTitle(r)}</Link> : cleanEvidenceTitle(r)}</span>;
          })}
        </p>
      )}
      {!record && !saved && links}
    </div>
  );
}

const stepText = (ctx: AnswerContext, ci: number) => {
  const n = ctx.stepOf.get(ci);
  return n ? ctx.steps[n - 1] ?? "" : "";
};

/** Match evidence within a read already attached to this answer. Compare decimal
 * text exactly, without rounding large values or reformatting source cells. */
function decimalKey(value: string): string | undefined {
  const match = /^([-−]?)(0|[1-9]\d*|[1-9]\d{0,2}(?:,\d{3})+)(?:\.(\d+))?$/.exec(value);
  if (!match) return;
  const whole = match[2].replaceAll(",", "");
  const fraction = (match[3] ?? "").replace(/0+$/, "");
  return (match[1] ? "-" : "") + whole + (fraction ? "." + fraction : "");
}

function matchingCells(columns: string[], rows: Cited["rows"], figure?: string) {
  const visible = columns.map((c, j) => !isHiddenColumn(c, rows, j));
  // A search can repeat an attachment handle in its citation column. Keep
  // human citations and single-column reads, and omit redundant file keys.
  if (columns.some((c, j) => visible[j] && c.trim().toLowerCase() !== "citation")) {
    columns.forEach((c, j) => {
      if (c.trim().toLowerCase() !== "citation") return;
      const values = rows.map((r) => String(r[j] ?? "").trim()).filter(Boolean);
      if (values.length && values.every(isFileHandle)) visible[j] = false;
    });
  }
  const shown = figure?.trim();
  const number = shown ? decimalKey(shown) : undefined;
  const numeric = columns.map((label, j) => number !== undefined && visible[j] && !isIdColumn(label));
  const hit = (value: string | null, j: number) => {
    if (!shown || !visible[j] || value == null || (number !== undefined && !numeric[j])) return false;
    const cell = String(value).trim();
    return cell === shown || (numeric[j] && decimalKey(cell) === number);
  };
  return { visible, hit };
}

type RowData = Pick<Cited, "columns" | "rows"> & { result?: string | null; records?: number; truncated?: boolean };

/** A read may include many records. Only a matching handle identifies this record.
 * Keep the original precision even when the answer rounded its figure. */
function recordRows(t: RowData, handle: string) {
  const names = t.columns.map((c) => c.trim().toLowerCase());
  const keys = names.flatMap((name, i) => name === "handle" ? [i] : []);
  if (keys.length !== 1 || !handle) return [];
  // Search hits prefer citation to handle. A SQL result uses handle instead.
  // Older saved reads can lack the result ID that distinguishes them. When the
  // two disagree, show all rows without assigning any one of them to the record.
  if (!t.result?.startsWith("sql://")) {
    const citations = names.flatMap((name, i) => name === "citation" ? [i] : []);
    if (citations.length > 1 || (citations.length && t.rows.some((r) => {
      const citation = String(r[citations[0]] ?? "").trim();
      return !!citation && citation !== String(r[keys[0]] ?? "").trim();
    }))) return [];
  }
  // Match operating.record_handles.record_key. An address, change key or
  // #fragment remains part of the record. Prefer the cited capture if present.
  const key = (h: string) => h.replace(/^([^#]*)@[0-9a-f]{16}-[1-9][0-9]*(#|$)/, "$1$2");
  const id = key(handle);
  if (!id) return [];
  const exact = t.rows.filter((r) => r[keys[0]] === handle);
  if (exact.length) return exact;
  const related = t.rows.filter((r) => key(String(r[keys[0]] ?? "")) === id);
  // A different capture is useful only when there is one possible version.
  return new Set(related.map((r) => r[keys[0]])).size === 1 ? related : [];
}

function Rows({ t, figure, recordHandle, source = false }: {
  t: RowData; figure?: string; recordHandle?: string; source?: boolean;
}) {
  const [all, setAll] = useState(false);
  const own = recordHandle !== undefined ? new Set(recordRows(t, recordHandle)) : null;
  const { visible: keep, hit } = matchingCells(t.columns, t.rows, figure);
  const head = t.columns.filter((_, j) => keep[j]);
  const partial = t.truncated || (t.records !== undefined && t.rows.length < t.records);
  const focused = own ? Array.from(own) : figure ? t.rows.filter((row) => row.some(hit)) : [];
  const rows = all || !focused.length ? t.rows : focused;
  if (!keep.some(Boolean)) return null;
  return (
    <div>
      <div className={source ? "ans-rows max-h-[48dvh] overflow-y-auto rounded-lg border border-border px-2 [&_th]:sticky [&_th]:top-0 [&_th]:bg-bg" : "ans-rows"}>
        <table>
          <thead><tr>{head.map((h, j) => <th key={j}>{colLabel(h)}</th>)}</tr></thead>
          <tbody>
            {rows.map((r, i) => (
              <tr key={i}>{r.map((c, j) => {
                if (!keep[j]) return null;
                const matched = (!own || own.has(r)) && hit(c, j);
                return <td key={j} className={matched ? "is-hit" : undefined}>{matched ? <mark>{c}</mark> : c ?? ""}</td>;
              })}</tr>
            ))}
          </tbody>
        </table>
      </div>
      {rows.length < t.rows.length && (
        <button type="button" className="ans-link mt-1.5" onClick={() => setAll(true)} data-testid="answer-rows-all">
          {partial ? "Show " : "Show all "}{t.rows.length.toLocaleString("en-US")}{partial ? " saved rows" : " rows"}
        </button>
      )}
    </div>
  );
}

/** Keep the server's coverage note beside a partial result in either view. */
function ReadCoverage({ t }: { t: Cited }) {
  if (t.rows.length >= t.records) return null;
  return <p className="ans-label mt-1 text-muted" data-testid="source-coverage-note">{t.profile?.coverage_note || `${rowCount(t)} saved`}</p>;
}

/** A read: its own words, its conditions in words, its rows; an ops reader may change its
 * filters and read it again as themself (``ShowWork``, never the statement for staff). */
function ReadView({ ctx, ci, figure, recordHandle }: {
  ctx: AnswerContext; ci: number; figure?: string; recordHandle?: string;
}) {
  const t = ctx.answer.cited?.[ci];
  const [again, setAgain] = useState<StatementRead | null>(null);
  if (!t) return null;
  const said = t.work?.said ?? [];
  return (
    <div className="text-[15px] leading-[1.55]" data-testid="answer-read-view">
      <p>{readWordsOf(t, stepText(ctx, ci))}</p>
      {said.length > 0 && <ul className="ans-label mt-1.5 list-disc pl-5 text-muted">{said.map((x, i) => <li key={i}>{x}</li>)}</ul>}
      {(again?.as_of ?? t.as_of) && <p className="ans-label mt-1 text-muted">{formatDateTime(again?.as_of ?? t.as_of)}</p>}
      {t.query && t.work && (
        <div className="mt-2">
          <ShowWork work={t.work} testId="simple-work" read={async (edits) => setAgain(await readStatement(t.query ?? "", edits))} onReset={() => setAgain(null)} />
        </div>
      )}
      {!again && <ReadCoverage t={t} />}
      {again && (again.truncated || (again.total_rows ?? 0) > again.rows.length) && (
        <p className="ans-label mt-1" data-testid="source-coverage-note">
          {again.total_rows != null && again.total_rows > again.rows.length
            ? rowCount({ rows: again.rows, records: again.total_rows }) : "Partial result"}
        </p>
      )}
      <div className="mt-3">
        {again ? <Rows key="rerun" t={{ ...again, records: again.total_rows ?? undefined }} />
          : <Rows key="original" t={t} figure={figure} recordHandle={recordHandle} />}
      </div>
    </div>
  );
}

/** The source, row and record keep their existing permissions and original links.
 * A figure with one unambiguous source has no source-choice step on desktop. */
function DesktopFigure({ ctx, ns, displayedSteps, figure, go }: {
  ctx: AnswerContext;
  ns: number[];
  displayedSteps: ReadonlyMap<number, number>;
  figure: string;
  go: (v: ContextView) => void;
}) {
  const source = ns.length === 1 ? ctx.sources[ns[0] - 1] : undefined;
  const direct = source && source.can_open !== false && !isSavedQueryRow(source)
    && (source.handle.startsWith("sql://") ? !!linkedResult(source, ctx.answer.cited)
      : source.system !== "Email" && source.system !== "Teams" && source.system !== "File");
  if (direct) {
    return <SourceView ctx={ctx} displayedSteps={displayedSteps} n={ns[0]} go={go} figure={figure} />;
  }
  return (
    <section className="reader-figure" aria-label="Sources for this figure">
      <h1>{figure}</h1>
      {ns.map((n) => {
        const s = ctx.sources[n - 1];
        const read = linkedResult(s, ctx.answer.cited);
        const ci = s.read_in?.[0];
        const fields = !s.handle.startsWith("sql://") ? usedFields(s) : [];
        const title = read && ci !== undefined ? readWordsOf(read, stepText(ctx, ci))
          : s.handle.startsWith("sql://") ? s.title : sourceTitle(s);
        return (
          <section key={n} className="reader-figure-entry">
            <button type="button" onClick={() => go({ k: "source", n, figure })}>
              <span>
                <span className="reader-figure-meta">Source {n} · {readerLabel(s)}</span>
                <span className="reader-figure-name">{title}</span>
              </span>
              <ChevronRight aria-hidden className="size-5" />
            </button>
            {fields.length > 0 && (
              <dl className="ans-fields mt-3">
                {fields.map((f, i) => <div key={i}><dt>{f.label}</dt><dd>{f.value}</dd></div>)}
              </dl>
            )}
            {read && s.can_open !== false && (
              <>
                <ReadCoverage t={read} />
                {read.rows.length > 0 && <Rows t={read} figure={figure} source />}
              </>
            )}
          </section>
        );
      })}
    </section>
  );
}

function FigureView({ ctx, figure, group, go, displayedSteps }: {
  ctx: AnswerContext;
  figure: string;
  group?: number[];
  go: (v: ContextView) => void;
  displayedSteps: ReadonlyMap<number, number>;
}) {
  const reader = useReaderNavigation();
  const all = figureSources(ctx.sources, figure);
  const ns = group?.length && group.every((n) => all.includes(n)) ? group : all;
  const worked = [...(ctx.answer.inspect?.worked_out ?? []), ...(ctx.answer.working ?? [])].filter((w) => w.includes(figure));
  return (
    <div className="space-y-5 text-[15px] leading-[1.55]" data-testid="answer-figure-view">
      {worked.length > 0 && <ul className="space-y-1">{worked.map((w, i) => <li key={i}>{w}</li>)}</ul>}
      {reader ? <DesktopFigure ctx={ctx} ns={ns} displayedSteps={displayedSteps} figure={figure} go={go} /> : ns.map((n) => {
        const s = ctx.sources[n - 1];
        const reads = [...new Set(s.read_in ?? [])].filter((ci) => ctx.answer.cited?.[ci]
          && (!s.handle.startsWith("sql://") || linkedResult(s, ctx.answer.cited) === ctx.answer.cited[ci]));
        return (
          <div key={n} className="border-t border-border pt-4 first:border-0 first:pt-0">
            <button type="button" onClick={() => go({ k: "source", n })} className="ans-src -mx-2">
              <span className="ans-num">{n}</span>
              <span className="min-w-0 text-left">
                <span className="block font-medium leading-snug text-fg">{s.handle.startsWith("sql://") ? s.title : sourceTitle(s)}</span>
                <span className="ans-label block text-muted">{groupLabelFor(s)}</span>
              </span>
            </button>
            {usedFields(s).length > 0 && <p className="mt-1">{usedFields(s).map((f) => `${f.label} ${f.value}`).join(" \u00b7 ")}</p>}
            {reads.map((ci) => {
              const t = ctx.answer.cited![ci];
              return (
                <div key={ci} className="mt-2">
                  <p>{readWordsOf(t, stepText(ctx, ci))}</p>
                  <ReadCoverage t={t} />
                  {t.rows.length > 0 && s.can_open !== false && <div className="mt-2">
                    <Rows t={t} figure={figure} recordHandle={s.handle.startsWith("sql://") ? undefined : s.handle} />
                  </div>}
                </div>
              );
            })}
          </div>
        );
      })}
    </div>
  );
}

function EmailView({ d, onReview }: { d?: EmailDraft; onReview?: () => void }) {
  const later = useLater();
  const [copied, setCopied] = useState(false);
  if (!d) return null;
  const copy = async () => {
    try {
      await navigator.clipboard?.writeText(`${d.subject}\n\n${d.body}`);
      setCopied(true);
      later(() => setCopied(false), 1600);
    } catch {
      setCopied(false);
    }
  };
  return (
    <div data-testid="answer-email-view">
      <dl className="ans-mail-h">
        <dt>To</dt><dd>{(d.to ?? []).join(", ")}</dd>
        {(d.cc ?? []).length > 0 && <><dt>Cc</dt><dd>{(d.cc ?? []).join(", ")}</dd></>}
        <dt>Subject</dt><dd className="font-semibold">{d.subject}</dd>
      </dl>
      <div className="ans-mail-text mt-3">{d.body}</div>
      <div className="mt-4 flex flex-wrap items-center gap-2">
        {onReview && <button type="button" className="btn btn-primary btn-sm" onClick={onReview} data-testid="answer-email-review">Review and send</button>}
        <button type="button" className="btn btn-sm" onClick={() => void copy()}>{copied ? <Check className="size-3.5" strokeWidth={2} aria-hidden /> : <Copy className="size-3.5" strokeWidth={2} aria-hidden />}{copied ? "Copied" : "Copy"}</button>
      </div>
    </div>
  );
}

function FileFallback({ doc }: { doc: Doc }) {
  const href = safeHref(doc.download_url);
  return (
    <div>
      <p className="font-semibold">{doc.name}</p>
      <p className="ans-label text-muted">{docType(doc)} · {kb(doc.size)}</p>
      {href && <a className="btn btn-sm mt-3" href={href} download={doc.name}>Download</a>}
    </div>
  );
}
