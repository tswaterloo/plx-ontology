"use client";

import { Suspense, useCallback, useMemo, useState, type CSSProperties } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import Link from "next/link";
import { NotFoundBody } from "@/components/not-found-body";
import { LoadProblem } from "@/components/ui/notice";
import { switchTo, useReaderWords, useViewingAs } from "@/components/view-as";
import { getInsights, getViewAsPeople, requestAssistJob, type AssistJob } from "@/lib/api";
import { ApiError, noticeKind, plainError } from "@/lib/errors";
import { getProjects } from "@/lib/projects-api";
import type { ViewAsPeople } from "@/lib/types";
import { useAssist } from "../../../_core/data";
import { useLoad } from "../../../(main)/live";
import { DriveStrip, driveLines } from "@/components/work-preview/drive";
import { ProjectLedger } from "@/components/work-preview/ledger";
import { WorkDesk } from "@/components/assist-desk/work";
import { WorkflowsDesk } from "@/components/assist-desk/workflows";
import { YourJob } from "@/components/assist-desk/your-job";

// Owner preview of the redesigned Assist and Projects (12-02), in the real shell with live reads.
// The server decides who may see it: the page asks the owner-only view-as list
// (`GET /api/view-as/people`, 403 for anyone else, never sent as the viewed person) and shows
// "not found" when refused. Viewing as someone reads their own lists, read only and audited.

const HERE = "/preview/work";

export default function WorkPreviewPage() {
  return (
    <Suspense>
      <Gate />
    </Suspense>
  );
}

/** The server's word on who may open this page: the owner-only view-as list. */
function Gate() {
  const gate = useLoad<ViewAsPeople | "refused">(
    (s) => getViewAsPeople(s).catch((e) => {
      if (e instanceof ApiError && (e.status === 403 || e.status === 401 || e.status === 404)) return "refused" as const;
      throw e;
    }),
    [],
  );
  if (gate.error) return <div className="px-8 py-6"><LoadProblem message={plainError(gate.error)} busy={noticeKind(gate.error) === "busy"} onRetry={gate.retry} /></div>;
  if (!gate.data) return <p className="px-8 py-6 text-[14px] text-[var(--w-ink-3)]" aria-busy="true">Checking your access</p>;
  if (gate.data === "refused") return <NotFoundBody />;
  return <Work people={gate.data} />;
}

function PersonPicker({ people }: { people: ViewAsPeople }) {
  const viewing = useViewingAs();
  const list = useMemo(() => [...(people.people ?? [])].sort((a, b) => a.name.localeCompare(b.name)), [people]);
  if (!people.available) return null;
  return (
    <label className="flex items-center gap-2 text-[13px] text-[var(--w-ink-2)]">
      <span>Show the work of</span>
      <select
        className="h-8 rounded-[6px] border border-[var(--w-line-2)] bg-[var(--w-canvas)] px-2 text-[13px] text-[var(--w-ink)]"
        value={viewing?.key ?? ""}
        onChange={(e) => {
          const p = list.find((x) => x.key === e.target.value);
          void switchTo(p ? { key: p.key, name: p.name } : null, HERE);
        }}
        data-testid="wp-view-as"
      >
        <option value="">You</option>
        {list.map((p) => <option key={p.key} value={p.key}>{p.name}</option>)}
      </select>
    </label>
  );
}


type Section = "work" | "job" | "workflows" | "projects";
const SECTIONS: [Section, string][] = [["work", "Work"], ["job", "Your job"], ["workflows", "Workflows"], ["projects", "Projects"]];
const DESK = { "--desk": "#f4f2ec" } as CSSProperties;

function Work({ people }: { people: ViewAsPeople }) {
  const router = useRouter();
  const params = useSearchParams();
  const openKey = params.get("open");
  const section: Section = (["job", "workflows", "projects"].includes(params.get("view") ?? "") ? params.get("view") : "work") as Section;
  const viewing = useViewingAs();
  const words = useReaderWords();
  const scope = viewing?.key ?? "me";
  const assist = useAssist();
  const insights = useLoad((s) => getInsights(s), [scope]);
  const projects = useLoad((s) => getProjects({}, s), [scope]);
  const go = useCallback((view: Section, open?: string) => {
    const q = new URLSearchParams();
    if (view !== "work") q.set("view", view);
    if (open) q.set("open", open);
    router.push(`${HERE}${q.toString() ? `?${q}` : ""}`);
  }, [router]);
  const loading = assist.jobs.loading || assist.items.loading;
  const readError = assist.jobs.error || assist.items.error;

  return (
    <div className="mx-auto max-w-[1480px] space-y-5 px-4 pb-16 pt-5 sm:px-6" style={DESK} data-testid="assist-desk">
      <header className="flex flex-wrap items-center gap-x-8 gap-y-3">
        <h1 className="text-[22px] font-semibold tracking-[-0.015em] text-[var(--w-ink)]">{viewing ? `Assist for ${viewing.name}` : "Assist"}</h1>
        <nav className="flex gap-1" aria-label="Assist">
          {SECTIONS.map(([v, label]) => (
            <button key={v} type="button" onClick={() => go(v)} aria-current={section === v ? "page" : undefined}
              className={`rounded-[8px] px-3 py-1.5 text-[14px] ${section === v ? "bg-[var(--desk)] font-semibold text-[var(--w-ink)]" : "text-[var(--w-ink-2)] hover:text-[var(--w-ink)]"}`}>{label}</button>
          ))}
          <Link href="/assist?tab=memory" className="rounded-[8px] px-3 py-1.5 text-[14px] text-[var(--w-ink-2)] hover:text-[var(--w-ink)]">Memory</Link>
          <Link href="/assist?tab=log" className="rounded-[8px] px-3 py-1.5 text-[14px] text-[var(--w-ink-2)] hover:text-[var(--w-ink)]">Log</Link>
        </nav>
        <div className="ml-auto"><PersonPicker people={people} /></div>
      </header>
      <JobBox readOnly={Boolean(viewing)} onStarted={(j) => { assist.add(j); go("work", `job:${j.job_id}`); }} />
      {readError ? (
        <LoadProblem message={plainError(readError)} busy={noticeKind(readError) === "busy"} onRetry={() => { assist.jobs.retry(); assist.items.retry(); }} />
      ) : section === "work" ? (
        <WorkDesk
          assist={{ ready: assist.ready, working: assist.working, finished: assist.finished, readyItems: assist.readyItems, waitingItems: assist.waitingItems, add: assist.add, put: assist.put, job: assist.job, item: assist.item, loading }}
          openKey={openKey}
          onOpen={(k) => go("work", k)}
        />
      ) : section === "job" ? (
        <YourJob />
      ) : section === "workflows" ? (
        <WorkflowsDesk onJob={(id) => go("work", `job:${id}`)} />
      ) : (
        <div className="space-y-10">
          <DriveStrip lines={driveLines({ who: words, insights: insights.data, finished: assist.finished, waiting: assist.waitingItems, projects: projects.data, now: Date.now() })} who={words.you} />
          <ProjectLedger data={projects.data} error={projects.error ? plainError(projects.error) : null} onRetry={projects.retry} />
        </div>
      )}
    </div>
  );
}

/** Any job in words: a quote, a PO change, a document, a message. Assist plans and reads; anything
 * that writes to a system comes back for your confirm. */
function JobBox({ readOnly, onStarted }: { readOnly: boolean; onStarted: (j: AssistJob) => void }) {
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  if (readOnly) return null;
  return (
    <form className="relative flex-1" onSubmit={(e) => {
      e.preventDefault();
      if (!text.trim()) return;
      setBusy(true);
      setError(null);
      requestAssistJob(text.trim()).then((j) => { setText(""); onStarted(j); }, (err) => setError(plainError(err))).finally(() => setBusy(false));
    }}>
      <label htmlFor="desk-job" className="sr-only">Give Assist a job</label>
      <input id="desk-job" value={text} onChange={(e) => setText(e.target.value)} disabled={busy}
        placeholder={busy ? "Starting" : "Give Assist any job: write a quote, update a PO in the Portal, chase a supplier, draft a document, book a meeting"}
        className="h-12 w-full rounded-[12px] border border-[var(--w-line-2)] bg-white px-5 text-[15px] shadow-[0_1px_2px_rgba(20,20,15,0.05)] outline-none focus:border-[var(--w-accent)]" />
      {error && <p className="absolute pt-1 text-[12px] text-[var(--late)]">{error}</p>}
    </form>
  );
}
