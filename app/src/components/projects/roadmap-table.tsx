"use client";

import * as Dialog from "@radix-ui/react-dialog";
import {
  AlertTriangle,
  ArrowRight,
  ArrowUpRight,
  Bot,
  Check,
  ExternalLink,
  Layers,
  Mail,
  MessageSquare,
  Plus,
  RotateCw,
  Search,
  Send,
  X,
} from "@/lib/icons";
import Link from "next/link";
import { useCallback, useEffect, useMemo, useState } from "react";
import { cn } from "@/lib/cn";
import { plainError } from "@/lib/errors";
import { safeHref } from "@/lib/format";
import {
  addProjectComment,
  claimProject,
  createProject,
  getProjectDetail,
  getProjectLedger,
  getProjectPeople,
  getProjects,
  handoffProject,
  leaseProjectToAgent,
  linkProjectThread,
  patchProject,
  takeUpProject,
  type LeaseStatus,
  type ProjectCreatePayload,
  type ProjectDetail,
  type RecurringSeries,
  type ProjectItem,
  type ProjectLedgerRow,
  type ProjectPerson,
  type ProjectRoadmapResponse,
  type ProjectScope,
  type ProjectScopeFilter,
  type ProjectSource,
  type ProjectStage,
  type ProjectTask,
} from "@/lib/projects-api";

type Tab = "all" | "mine" | "mc" | "planner" | "user" | "pool" | "ledger";

const TABS: readonly { id: Tab; label: string }[] = [
  { id: "all", label: "All" },
  { id: "mine", label: "My Plate" },
  { id: "mc", label: "Mission Control" },
  { id: "planner", label: "Planner" },
  { id: "user", label: "Workbench" },
  { id: "pool", label: "Shared Pool" },
  { id: "ledger", label: "Agent work" },
];

const SOURCE_LABEL: Record<ProjectSource, string> = {
  mc: "Mission Control",
  planner: "Planner",
  user: "Workbench",
};

const STAGE_LABEL: Record<ProjectStage, string> = {
  scoping: "Scoping",
  active: "Active",
  waiting: "Waiting",
  blocked: "Blocked",
  ready_to_ship: "Ready",
  done: "Done",
};

const LEASE_LABEL: Record<LeaseStatus, string> = {
  none: "",
  queued: "Queued",
  running: "Working",
  stopping: "Stopping",
  stopped: "Stopped",
  finished: "Finished",
  failed: "Failed",
  missing: "Status unknown",
};

// guard-ok: display page size for the drawer's task list; "Show all" reaches every task.
const TASKS_SHOWN = 25;
// guard-ok: display page size for the people strip; "Show all" reaches everyone.
const PEOPLE_SHOWN = 8;

function tabQuery(tab: Tab): { scope?: ProjectScopeFilter; source?: ProjectSource } {
  if (tab === "mine") return { scope: "personal" };
  if (tab === "pool") return { scope: "team_pool" };
  if (tab === "mc" || tab === "planner" || tab === "user") return { source: tab };
  return {};
}

function stageClass(stage: ProjectStage): string {
  switch (stage) {
    case "blocked":
      return "bg-[color-mix(in_srgb,var(--w-bad)_11%,white)] text-[var(--w-bad)]";
    case "done":
      return "bg-[color-mix(in_srgb,var(--w-good)_11%,white)] text-[var(--w-good)]";
    case "waiting":
      return "bg-[color-mix(in_srgb,var(--w-warn)_11%,white)] text-[var(--w-warn)]";
    default:
      return "bg-[color-mix(in_srgb,var(--w-blue)_10%,white)] text-[var(--w-blue)]";
  }
}

function initials(name: string): string {
  const parts = name.trim().split(/\s+/).filter(Boolean);
  if (parts.length === 0) return "?";
  if (parts.length === 1) return parts[0].charAt(0).toUpperCase();
  return `${parts[0][0]}${parts[parts.length - 1][0]}`.toUpperCase();
}

function day(iso?: string | null): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const sameYear = d.getFullYear() === new Date().getFullYear();
  return d.toLocaleDateString("en-CA", { month: "short", day: "numeric", ...(sameYear ? {} : { year: "numeric" }) });
}

function when(iso?: string | null): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleString("en-CA", { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

function plural(n: number, one: string, many = `${one}s`): string {
  return `${n} ${n === 1 ? one : many}`;
}

function ProgressCell({ item }: { item: ProjectItem }) {
  const m = item.measure;
  if (!m || item.progress_pct === null) {
    return (
      <span className="text-[12px] text-[var(--w-ink-3)]" title={item.measure_note}>
        No measure
      </span>
    );
  }
  return (
    <div>
      <div className="flex items-center gap-2">
        <div className="h-1.5 flex-1 overflow-hidden rounded-full bg-[var(--w-well)]">
          <div className="h-full rounded-full bg-[var(--w-blue)]" style={{ width: `${item.progress_pct}%` }} />
        </div>
        <span className="w-9 text-right text-[11.5px] font-medium tabular-nums text-[var(--w-ink-2)]">
          {item.progress_pct}%
        </span>
      </div>
      <div className="mt-0.5 text-[11px] tabular-nums text-[var(--w-ink-3)]">
        {m.done} of {plural(m.total, "task")} done
        {m.closed_7d > 0 ? ` · ${m.closed_7d} this week` : ""}
      </div>
    </div>
  );
}

/** Jesse's strip: movement, blockers by age and who carries the open work, counted from the
 *  tasks of the projects in view. */
function ProgressStrip({ data }: { data: ProjectRoadmapResponse }) {
  const s = data.summary;
  const [allPeople, setAllPeople] = useState(false);
  const people = allPeople ? s.people : s.people.slice(0, PEOPLE_SHOWN);
  const [allSeries, setAllSeries] = useState(false);
  const series = allSeries ? s.recurring : s.recurring.slice(0, PEOPLE_SHOWN);
  const ages = s.overdue_by_age;
  const overdue = ages.under_7d + ages.d7_30 + ages.over_30d;
  return (
    <div className="space-y-3" data-testid="projects-strip">
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-5">
        <div className="card p-3.5">
          <div className="text-[11px] font-medium text-[var(--w-ink-3)]">Projects in view</div>
          <div className="mt-1 text-[22px] font-semibold tabular-nums text-[var(--w-ink)]">{s.active_projects}</div>
          <div className="text-[11px] text-[var(--w-ink-3)]">open of {s.projects}</div>
        </div>
        <div className="card p-3.5" data-testid="strip-week">
          <div className="text-[11px] font-medium text-[var(--w-ink-3)]">Tasks closed, last 7 days</div>
          <div className="mt-1 text-[22px] font-semibold tabular-nums text-[var(--w-good)]">{s.tasks_closed_7d}</div>
          <div className="text-[11px] text-[var(--w-ink-3)]" title={s.tasks_opened_7d_note}>
            {s.tasks_opened_7d === null ? "opened: not recorded" : `${s.tasks_opened_7d} opened (Planner)`}
          </div>
        </div>
        <div className="card p-3.5" data-testid="strip-overdue">
          <div className="text-[11px] font-medium text-[var(--w-ink-3)]">Open tasks past due</div>
          <div className="mt-1 text-[22px] font-semibold tabular-nums text-[var(--w-bad)]">{overdue}</div>
          <div className="text-[11px] text-[var(--w-ink-3)]">
            {ages.under_7d} under a week · {ages.d7_30} 1–4 weeks · {ages.over_30d} over a month
          </div>
        </div>
        <div className="card p-3.5">
          <div className="text-[11px] font-medium text-[var(--w-ink-3)]">Blocked projects</div>
          <div className="mt-1 text-[22px] font-semibold tabular-nums text-[var(--w-warn)]">{s.blocked}</div>
          <div className="text-[11px] text-[var(--w-ink-3)]">
            {s.gates_pending > 0 ? `${plural(s.gates_pending, "approval")} pending in MC` : "past due or waiting on a gate"}
          </div>
        </div>
        <div className="card p-3.5">
          <div className="text-[11px] font-medium text-[var(--w-ink-3)]">Passed to you</div>
          <div className="mt-1 text-[22px] font-semibold tabular-nums text-[var(--w-blue)]">{s.passed_to_me}</div>
          <div className="text-[11px] text-[var(--w-ink-3)]">{plural(s.with_agent_job, "project")} with an Assist job</div>
        </div>
      </div>
      {s.people.length > 0 && (
        <div className="card p-3.5" data-testid="strip-people">
          <div className="mb-2 text-[11px] font-semibold uppercase tracking-wider text-[var(--w-ink-3)]">
            Who carries the open tasks
          </div>
          <div className="grid grid-cols-1 gap-x-6 gap-y-1 sm:grid-cols-2 lg:grid-cols-4">
            {people.map((p) => (
              <div key={p.name} className="text-[12.5px]">
                <div className="flex items-center justify-between gap-2">
                  <span className="truncate text-[var(--w-ink)]">{p.name}</span>
                  <span className="shrink-0 tabular-nums text-[var(--w-ink-3)]">
                    {p.open} open
                    {p.overdue > 0 && <span className="text-[var(--w-bad)]"> · {p.overdue} late</span>}
                    {p.closed_7d > 0 && <span className="text-[var(--w-good)]"> · {p.closed_7d} done</span>}
                  </span>
                </div>
                {p.late_in.length > 0 && (
                  <div className="truncate text-[11px] text-[var(--w-ink-3)]" title={p.late_in.map((l) => `${l.project} ${l.count}`).join(", ")}>
                    late in {p.late_in.map((l) => `${l.project} (${l.count})`).join(", ")}
                  </div>
                )}
              </div>
            ))}
          </div>
          {s.people.length > PEOPLE_SHOWN && (
            <button
              type="button"
              onClick={() => setAllPeople((v) => !v)}
              className="mt-2 text-[12px] font-medium text-[var(--w-ink-3)] hover:text-[var(--w-ink)]"
            >
              {allPeople ? "Show fewer" : `Show all ${s.people.length}`}
            </button>
          )}
        </div>
      )}
      {s.recurring.length > 0 && (
        <div className="card p-3.5" data-testid="strip-recurring">
          <div className="mb-2 text-[11px] font-semibold uppercase tracking-wider text-[var(--w-ink-3)]">
            Recurring schedules ({s.recurring.length})
          </div>
          <div className="mb-1 text-[11.5px] text-[var(--w-ink-3)]">
            Work that repeats on a rhythm. These are not counted as late tasks above.
          </div>
          <RecurringList rows={series} withProject />
          {s.recurring.length > PEOPLE_SHOWN && (
            <button
              type="button"
              onClick={() => setAllSeries((v) => !v)}
              className="mt-2 text-[12px] font-medium text-[var(--w-ink-3)] hover:text-[var(--w-ink)]"
            >
              {allSeries ? "Show fewer" : `Show all ${s.recurring.length}`}
            </button>
          )}
        </div>
      )}
    </div>
  );
}

const SERVICE_LOCAL_EXACT = new Set([
  "accounting", "admin", "cos", "noreply", "no-reply", "donotreply", "do-not-reply",
  "info", "bot", "system", "support", "billing", "helpdesk", "notifications", "notification",
  "alerts", "alert", "sales", "orders", "order", "ordersupport", "shipping", "receiving",
  "warehouse", "purchasing", "purchase-order", "sourcing", "qaqc", "qc-qa", "compliance",
  "security", "printer", "scanner", "fax", "service", "svc", "shared", "postmaster",
  "mailer-daemon", "documents", "invoices", "invoice", "ap", "ar", "edi", "erp", "portal",
  "workbench", "api", "cron", "relay", "backup", "archive", "monitoring", "staging", "uat",
  "dba", "crm", "tracking", "label", "mixing", "compounding",
]);
const SERVICE_LOCAL_PREFIX = /^(?:noreply|no-reply|donotreply|do-not-reply|printer|scanner|bot[-_]|svc[-_]|service[-_]|stage[-_]|staging[-_]|uat[-_]|qaqc)/i;
const SERVICE_LOCAL_SUFFIX = /(?:[-_](?:archive|bot|sync|service|svc|mailbox|shared|noreply))$/i;
const SERVICE_LOCAL_CODE = /^(?:csr\d+|qa\d*|qc\d*|ap\d+|ar\d+)$/i;
const SERVICE_NAME_RE = /^(?:admin\b|accounting\b|cos\b|noreply\b|no-reply\b|donotreply\b|info\b|bot\b|system\b|shared\b|service\b|support\b|billing\b|helpdesk\b|notifications?\b|alerts?\b|printer\b|scanner\b)/i;

/** True when a directory entry looks like a non-human shared or service mailbox. */
export function isServiceAccountPerson(p: Pick<ProjectPerson, "name" | "email">): boolean {
  const email = (p.email ?? "").trim().toLowerCase();
  const local = email.includes("@") ? email.split("@", 1)[0].trim() : "";
  if (local) {
    if (
      SERVICE_LOCAL_EXACT.has(local) ||
      SERVICE_LOCAL_PREFIX.test(local) ||
      SERVICE_LOCAL_SUFFIX.test(local) ||
      SERVICE_LOCAL_CODE.test(local)
    ) {
      return true;
    }
  }
  const name = (p.name ?? "").trim();
  return Boolean(name && SERVICE_NAME_RE.test(name));
}

/** Partition directory entries into human teammates (sorted alphabetically) and shared/service mailboxes. */
export function partitionProjectPeople(people: readonly ProjectPerson[]): {
  humans: ProjectPerson[];
  shared: ProjectPerson[];
} {
  const humans: ProjectPerson[] = [];
  const shared: ProjectPerson[] = [];
  for (const p of people) {
    if (isServiceAccountPerson(p)) shared.push(p);
    else humans.push(p);
  }
  const byName = (a: ProjectPerson, b: ProjectPerson) => a.name.localeCompare(b.name);
  humans.sort(byName);
  shared.sort(byName);
  return { humans, shared };
}

/** Pick one person from the staff directory (no free-text names: the ball goes to a person). */
function PersonPicker({
  people,
  onPick,
  disabled,
  testId,
}: {
  people: ProjectPerson[];
  onPick: (p: ProjectPerson) => void;
  disabled?: boolean;
  testId?: string;
}) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const { humans, shared } = useMemo(() => {
    const q = query.trim().toLowerCase();
    const filtered = q
      ? people.filter((p) => p.name.toLowerCase().includes(q) || p.email.toLowerCase().includes(q))
      : people;
    return partitionProjectPeople(filtered);
  }, [people, query]);
  const renderRow = (p: ProjectPerson) => (
    <button
      key={p.email}
      type="button"
      onClick={() => {
        onPick(p);
        setOpen(false);
        setQuery("");
      }}
      className="flex w-full items-center gap-2 rounded-[8px] px-2.5 py-1.5 text-left text-[12.5px] text-[var(--w-ink)] hover:bg-[var(--w-hover)]"
    >
      <span className="inline-flex size-5 shrink-0 items-center justify-center rounded-full bg-[var(--w-well)] text-[10px] font-semibold text-[var(--w-ink-2)]">
        {initials(p.name)}
      </span>
      <span className="truncate">{p.name}</span>
      <span className="ml-auto truncate text-[11px] text-[var(--w-ink-3)]">{p.email}</span>
    </button>
  );
  return (
    <div className="relative">
      <button
        type="button"
        disabled={disabled}
        data-testid={testId}
        onClick={() => setOpen((o) => !o)}
        className="flex h-9 w-full items-center justify-between gap-2 rounded-[10px] border border-[var(--w-line)] bg-surface px-3 text-left text-[13px] text-[var(--w-ink-3)] hover:border-[var(--w-blue)] disabled:opacity-50"
      >
        <span>Pick a person</span>
        <span className="text-[11px]">▾</span>
      </button>
      {open && (
        <div className="absolute left-0 right-0 top-[calc(100%+4px)] z-50 rounded-[12px] border border-[var(--w-line)] bg-surface p-2 shadow-lg">
          <div className="relative mb-1.5">
            <Search className="pointer-events-none absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-[var(--w-ink-3)]" />
            <input
              type="text"
              autoFocus
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search people"
              className="h-8 w-full rounded-[8px] border border-[var(--w-line)] bg-[var(--w-well)] pl-8 pr-2.5 text-[12.5px] text-[var(--w-ink)] focus:border-[var(--w-blue)] focus:outline-none"
            />
          </div>
          <div className="max-h-56 space-y-0.5 overflow-y-auto" data-testid="person-picker-list">
            {humans.map(renderRow)}
            {shared.length > 0 && (
              <div className={humans.length > 0 ? "mt-1.5 border-t border-[var(--w-line)] pt-1.5" : ""} data-testid="person-picker-shared-group">
                <div className="px-2.5 pb-1 text-[10.5px] font-semibold uppercase tracking-wider text-[var(--w-ink-3)]">
                  Shared / Service
                </div>
                {shared.map(renderRow)}
              </div>
            )}
            {humans.length === 0 && shared.length === 0 && (
              <div className="px-2.5 py-1.5 text-[12px] text-[var(--w-ink-3)]">No one by that name.</div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

function LedgerView({ onOpen }: { onOpen: (id: string) => void }) {
  const [rows, setRows] = useState<ProjectLedgerRow[] | null>(null);
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => {
    const ctl = new AbortController();
    getProjectLedger(ctl.signal)
      .then((r) => setRows(r.jobs))
      .catch((e) => !ctl.signal.aborted && setErr(plainError(e)));
    return () => ctl.abort();
  }, []);
  if (err) return <div className="card p-4 text-[13px] text-[var(--w-bad)]">{err}</div>;
  if (!rows) return <div className="card p-4 text-[13px] text-[var(--w-ink-3)]">Reading agent work</div>;
  return (
    <div className="card overflow-hidden" data-testid="projects-ledger">
      {rows.length === 0 ? (
        <div className="p-6 text-center text-[13px] text-[var(--w-ink-3)]">
          No project has been handed to Assist yet. Open a project and choose Hand to Assist.
        </div>
      ) : (
        <table className="w-full text-left text-[13px]">
          <thead>
            <tr className="border-b border-[var(--w-line)] bg-[var(--w-well)] text-[11px] font-semibold uppercase tracking-wider text-[var(--w-ink-3)]">
              <th className="px-4 py-2.5">Project</th>
              <th className="px-2.5 py-2.5">Status</th>
              <th className="px-2.5 py-2.5">Asked by</th>
              <th className="px-2.5 py-2.5">Job</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-[var(--w-line)]">
            {rows.map((r) => (
              <tr key={`${r.project_id}-${r.at}`} className="align-top">
                <td className="px-4 py-2.5">
                  <button type="button" onClick={() => onOpen(r.project_id)} className="text-left font-medium text-[var(--w-ink)] hover:underline">
                    {r.project_title}
                  </button>
                  <div className="text-[11px] text-[var(--w-ink-3)]">{SOURCE_LABEL[r.source]}</div>
                </td>
                <td className="px-2.5 py-2.5">
                  <span className="font-medium">{LEASE_LABEL[r.status]}</span>
                  {r.progress && <div className="text-[11.5px] text-[var(--w-ink-3)]">{r.progress}</div>}
                  {r.note && <div className="text-[11.5px] text-[var(--w-warn)]">{r.note}</div>}
                </td>
                <td className="px-2.5 py-2.5 text-[var(--w-ink-2)]">
                  {r.by}
                  <div className="text-[11px] text-[var(--w-ink-3)]">{when(r.at)}</div>
                </td>
                <td className="px-2.5 py-2.5">
                  {r.objective && <div className="text-[12px] text-[var(--w-ink-2)]">{r.objective}</div>}
                  {r.inspect_url && (
                    <Link href={r.inspect_url} className="text-[12px] font-medium text-[var(--w-blue)] hover:underline">
                      Open in Assist
                    </Link>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

export function ProjectsRoadmapTable() {
  const [tab, setTab] = useState<Tab>("all");
  const [stageFilter, setStageFilter] = useState<ProjectStage | "">("");
  const [search, setSearch] = useState("");
  const [data, setData] = useState<ProjectRoadmapResponse | null>(null);
  const [people, setPeople] = useState<ProjectPerson[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [createOpen, setCreateOpen] = useState(false);

  useEffect(() => {
    const item = new URLSearchParams(window.location.search).get("item");
    if (item) setSelectedId(item);
    const ctl = new AbortController();
    getProjectPeople(ctl.signal)
      .then((r) => setPeople(r.people))
      .catch((e) => !ctl.signal.aborted && setError(`People could not be read: ${plainError(e)}`));
    return () => ctl.abort();
  }, []);

  const load = useCallback(
    async (signal?: AbortSignal) => {
      if (tab === "ledger") return;
      setLoading(true);
      setError(null);
      try {
        const res = await getProjects({ ...tabQuery(tab), stage: stageFilter, q: search }, signal);
        if (!signal?.aborted) setData(res);
      } catch (err) {
        if (!signal?.aborted) setError(plainError(err));
      } finally {
        if (!signal?.aborted) setLoading(false);
      }
    },
    [tab, stageFilter, search],
  );

  useEffect(() => {
    const ctl = new AbortController();
    const timer = setTimeout(() => void load(ctl.signal), search ? 160 : 0);
    return () => {
      clearTimeout(timer);
      ctl.abort();
    };
  }, [load, search]);

  const items = useMemo(() => data?.items ?? [], [data]);
  const counts = data?.counts;
  const sourceCounts = data?.source_counts ?? {};
  const tabCount = (t: Tab): number | null => {
    if (!counts) return null;
    if (t === "all") return counts.all;
    if (t === "mine") return counts.personal;
    if (t === "pool") return counts.unclaimed_pool;
    if (t === "mc" || t === "planner" || t === "user") return sourceCounts[t] ?? 0;
    return null;
  };
  const partNotes = (data?.parts ?? []).filter((p) => p.note);

  const handleCreate = useCallback(
    async (payload: ProjectCreatePayload) => {
      const created = await createProject(payload);
      setCreateOpen(false);
      await load();
      setSelectedId(created.id);
      setNotice(`Created "${created.title}".`);
    },
    [load],
  );

  return (
    <div className="space-y-4">
      {data && tab !== "ledger" && <ProgressStrip data={data} />}

      {partNotes.length > 0 && tab !== "ledger" && (
        <div className="space-y-1 text-[12px] text-[var(--w-ink-3)]" data-testid="projects-parts">
          {partNotes.map((p) => (
            <div key={p.source} className={cn(p.status !== "ok" && "text-[var(--w-warn)]")}>
              {p.note}
            </div>
          ))}
        </div>
      )}

      <div className="card space-y-3 p-3.5">
        <div className="flex flex-wrap items-center justify-between gap-2.5">
          <div className="inline-flex flex-wrap items-center gap-1 rounded-[10px] border border-[var(--w-line)] bg-[var(--w-well)] p-1" role="tablist" aria-label="Projects">
            {TABS.map((t) => {
              const n = tabCount(t.id);
              return (
                <button
                  key={t.id}
                  type="button"
                  role="tab"
                  aria-selected={tab === t.id}
                  data-testid={`projects-tab-${t.id}`}
                  onClick={() => setTab(t.id)}
                  className={cn(
                    "inline-flex items-center gap-1.5 rounded-[8px] px-2.5 py-1 text-[12.5px] font-medium transition-colors",
                    tab === t.id ? "bg-surface text-[var(--w-ink)] shadow-xs" : "text-[var(--w-ink-2)] hover:text-[var(--w-ink)]",
                  )}
                >
                  <span>{t.label}</span>
                  {n !== null && <span className="text-[11px] text-[var(--w-ink-3)]">{n}</span>}
                </button>
              );
            })}
          </div>
          {tab !== "ledger" && (
            <div className="flex flex-wrap items-center gap-2">
              <div className="relative">
                <Search className="pointer-events-none absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-[var(--w-ink-3)]" />
                <input
                  type="search"
                  value={search}
                  onChange={(e) => setSearch(e.target.value)}
                  placeholder="Filter by project or person"
                  aria-label="Filter projects"
                  className="h-8 w-56 rounded-[8px] border border-[var(--w-line)] bg-surface pl-8 pr-2.5 text-[12.5px] text-[var(--w-ink)] placeholder:text-[var(--w-ink-3)] focus:border-[var(--w-blue)] focus:outline-none"
                />
              </div>
              <select
                aria-label="Filter by stage"
                value={stageFilter}
                onChange={(e) => setStageFilter(e.target.value as ProjectStage | "")}
                className="h-8 rounded-[8px] border border-[var(--w-line)] bg-surface px-2.5 text-[12.5px] text-[var(--w-ink)]"
              >
                <option value="">Any stage</option>
                <option value="active">Active</option>
                <option value="blocked">Blocked</option>
                <option value="done">Done</option>
              </select>
              <button type="button" onClick={() => void load()} className="btn btn-sm" aria-label="Refresh projects">
                <RotateCw className={cn("size-3.5", loading && "animate-spin")} />
              </button>
              <button type="button" onClick={() => setCreateOpen(true)} data-testid="new-project-btn" className="btn btn-primary btn-sm">
                <Plus className="size-3.5" />
                <span>New item</span>
              </button>
            </div>
          )}
        </div>
      </div>

      {notice && (
        <div role="status" data-testid="projects-notice" className="flex items-center justify-between gap-3 rounded-[10px] border border-[color-mix(in_srgb,var(--w-good)_30%,transparent)] bg-[color-mix(in_srgb,var(--w-good)_9%,white)] px-3.5 py-2 text-[12.5px] text-[var(--w-ink)]">
          <span>{notice}</span>
          <button type="button" onClick={() => setNotice(null)} className="text-[var(--w-ink-3)] hover:text-[var(--w-ink)]" aria-label="Dismiss notice">
            <X className="size-3.5" />
          </button>
        </div>
      )}
      {error && (
        <div role="alert" className="rounded-[10px] border border-[color-mix(in_srgb,var(--w-bad)_30%,transparent)] bg-[color-mix(in_srgb,var(--w-bad)_8%,white)] px-3.5 py-2.5 text-[13px] text-[var(--w-bad)]">
          {error}
        </div>
      )}

      {tab === "ledger" ? (
        <LedgerView onOpen={setSelectedId} />
      ) : (
        <div className="card overflow-hidden">
          <div className="overflow-x-auto">
            <table className="w-full table-fixed border-collapse text-left" data-testid="projects-roadmap-table">
              <colgroup>
                <col className="w-[34%]" />
                <col className="w-[18%]" />
                <col className="w-[22%]" />
                <col className="w-[16%]" />
                <col className="w-[10%]" />
              </colgroup>
              <thead>
                <tr className="border-b border-[var(--w-line)] bg-[var(--w-well)] text-[11px] font-semibold uppercase tracking-wider text-[var(--w-ink-3)]">
                  <th className="px-4 py-2.5">Project</th>
                  <th className="px-2.5 py-2.5">Progress</th>
                  <th className="px-2.5 py-2.5">Blockers</th>
                  <th className="px-2.5 py-2.5">Ball with</th>
                  <th className="px-3 py-2.5 text-right">Open</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--w-line)] text-[13px]">
                {loading && items.length === 0 ? (
                  <tr>
                    <td colSpan={5} className="px-4 py-10 text-center text-[var(--w-ink-3)]">Reading Mission Control and Planner</td>
                  </tr>
                ) : items.length === 0 ? (
                  <tr>
                    <td colSpan={5} className="px-4 py-10 text-center text-[var(--w-ink-3)]">Nothing in this view.</td>
                  </tr>
                ) : (
                  items.map((item) => (
                    <tr
                      key={item.id}
                      data-testid={`project-row-${item.id}`}
                      onClick={() => setSelectedId(item.id)}
                      className={cn(
                        "cursor-pointer align-top transition-colors hover:bg-[var(--w-hover)]",
                        selectedId === item.id && "bg-[color-mix(in_srgb,var(--w-blue)_6%,white)]",
                      )}
                    >
                      <td className="px-4 py-3">
                        <div className="flex items-center gap-1.5">
                          {item.passed_to_me && <span className="inline-block size-2 shrink-0 rounded-full bg-[var(--w-blue)]" title="Passed to you" />}
                          <span className="truncate font-medium text-[var(--w-ink)]">{item.title}</span>
                        </div>
                        <div className="mt-1 flex flex-wrap items-center gap-1.5 text-[11px] text-[var(--w-ink-3)]">
                          <span className="rounded bg-[var(--w-well)] px-1.5 py-0.5 font-medium text-[var(--w-ink-2)]">{SOURCE_LABEL[item.source]}</span>
                          <span className={cn("rounded px-1.5 py-0.5 font-medium", stageClass(item.stage))}>{STAGE_LABEL[item.stage]}</span>
                          {item.health === "risk" && <span className="font-medium text-[var(--w-warn)]">At risk in MC</span>}
                          {item.last_activity && <span>Last activity {day(item.last_activity)}</span>}
                          {item.agent_lease.status !== "none" && (
                            <span className="inline-flex items-center gap-0.5 text-[var(--w-ink-2)]">
                              <Bot className="size-3" /> Assist: {LEASE_LABEL[item.agent_lease.status]}
                            </span>
                          )}
                          {item.comments.length > 0 && (
                            <span className="inline-flex items-center gap-0.5">
                              <MessageSquare className="size-3" /> {item.comments.length}
                            </span>
                          )}
                          {item.threads.length > 0 && (
                            <span className="inline-flex items-center gap-0.5">
                              <Mail className="size-3" /> {item.threads.length}
                            </span>
                          )}
                        </div>
                      </td>
                      <td className="px-2.5 py-3">
                        <ProgressCell item={item} />
                      </td>
                      <td className="px-2.5 py-3 text-[12px]">
                        {item.blockers.length === 0 ? (
                          <span className="text-[var(--w-ink-3)]">None recorded</span>
                        ) : (
                          item.blockers.map((b) => (
                            <div key={b.kind} className="flex items-start gap-1 text-[var(--w-ink-2)]">
                              <AlertTriangle className="mt-0.5 size-3 shrink-0 text-[var(--w-warn)]" />
                              <span>
                                {b.label}
                                {b.oldest_days !== null && b.oldest_days > 0 ? ` (oldest ${b.oldest_days} d)` : ""}
                              </span>
                            </div>
                          ))
                        )}
                      </td>
                      <td className="px-2.5 py-3">
                        <div className="truncate font-medium text-[var(--w-ink)]">{item.ball_in_court || item.owner || "—"}</div>
                        {item.collaborators.length > 0 && (
                          <div className="truncate text-[11.5px] text-[var(--w-ink-3)]" title={item.collaborators.join(", ")}>
                            {item.collaborators.join(", ")}
                          </div>
                        )}
                      </td>
                      <td className="px-3 py-3 text-right" onClick={(e) => e.stopPropagation()}>
                        {(() => {
                          const openHref = safeHref(item.open_url);
                          return openHref ? (
                            <a
                              href={openHref}
                              target="_blank"
                              rel="noopener noreferrer"
                              data-testid={`open-in-system-${item.id}`}
                              className="inline-flex items-center gap-1 text-[12px] font-medium text-[var(--w-blue)] hover:underline"
                            >
                              {item.source === "mc" ? "MC" : "Planner"}
                              <ArrowUpRight className="size-3" />
                            </a>
                          ) : (
                            <span className="text-[12px] text-[var(--w-ink-3)]">Here</span>
                          );
                        })()}
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </div>
      )}

      <ProjectDrawer
        projectId={selectedId}
        people={people}
        onClose={() => setSelectedId(null)}
        onChanged={(msg) => {
          if (msg) setNotice(msg);
          void load();
        }}
      />

      {createOpen && <NewItemModal people={people} onClose={() => setCreateOpen(false)} onSubmit={handleCreate} />}
    </div>
  );
}

function seriesWords(r: RecurringSeries): string {
  const bits = [r.cadence];
  bits.push(r.last_done ? `last marked done ${day(r.last_done)}` : "never marked done");
  if (r.next_due) bits.push(`next due ${day(r.next_due)}`);
  if (r.behind > 0) bits.push(`${r.behind} not closed`);
  return bits.filter(Boolean).join(", ");
}

function RecurringList({ rows, withProject }: { rows: (RecurringSeries & { project?: string })[]; withProject?: boolean }) {
  return (
    <ul className="divide-y divide-[var(--w-line)]">
      {rows.map((r, i) => (
        <li key={`${r.title}-${i}`} className="py-1.5 text-[12.5px]">
          <div className="text-[var(--w-ink)]">{r.title}</div>
          <div className="text-[11px] text-[var(--w-ink-3)]">
            {withProject && r.project ? `${r.project} · ` : ""}
            {seriesWords(r)}
            {r.people.length > 0 ? ` · ${r.people.join(", ")}` : ""}
          </div>
        </li>
      ))}
    </ul>
  );
}

function TaskRow({ t }: { t: ProjectTask }) {
  return (
    <li className="flex items-start justify-between gap-3 py-1.5 text-[12.5px]">
      <div className="min-w-0">
        <div className="text-[var(--w-ink)]">{t.title}</div>
        <div className="text-[11px] text-[var(--w-ink-3)]">
          {t.state.replace(/_/g, " ")}
          {t.assignee ? ` · ${t.assignee}` : ""}
          {t.due ? ` · due ${day(t.due)}` : ""}
          {t.overdue && <span className="text-[var(--w-bad)]"> · past due</span>}
          {t.gates_pending > 0 && <span className="text-[var(--w-warn)]"> · approval pending</span>}
          {t.completed_at ? ` · done ${day(t.completed_at)}` : ""}
        </div>
      </div>
      {safeHref(t.open_url) && (
        <a href={safeHref(t.open_url)!} target="_blank" rel="noopener noreferrer" className="shrink-0 text-[var(--w-blue)]" aria-label={`Open ${t.title}`}>
          <ExternalLink className="size-3.5" />
        </a>
      )}
    </li>
  );
}

function ProjectDrawer({
  projectId,
  people,
  onClose,
  onChanged,
}: {
  projectId: string | null;
  people: ProjectPerson[];
  onClose: () => void;
  onChanged: (msg?: string) => void;
}) {
  const [detail, setDetail] = useState<ProjectDetail | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [passTo, setPassTo] = useState<ProjectPerson | null>(null);
  const [passNote, setPassNote] = useState("");
  const [comment, setComment] = useState("");
  const [objective, setObjective] = useState("");
  const [confirming, setConfirming] = useState(false);
  const [allTasks, setAllTasks] = useState(false);

  useEffect(() => {
    setDetail(null);
    setErr(null);
    setPassTo(null);
    setPassNote("");
    setComment("");
    setObjective("");
    setConfirming(false);
    setAllTasks(false);
    if (!projectId) return;
    const ctl = new AbortController();
    getProjectDetail(projectId, ctl.signal)
      .then(setDetail)
      .catch((e) => !ctl.signal.aborted && setErr(plainError(e)));
    return () => ctl.abort();
  }, [projectId]);

  if (!projectId) return null;
  const item = detail?.project ?? null;

  const act = async (fn: () => Promise<ProjectItem>, msg: string) => {
    setSaving(true);
    setErr(null);
    try {
      const updated = await fn();
      setDetail((d) => (d ? { ...d, project: updated } : d));
      onChanged(msg);
    } catch (e) {
      setErr(plainError(e));
    } finally {
      setSaving(false);
    }
  };

  const openTasks = detail?.open_tasks ?? [];
  const shownTasks = allTasks ? openTasks : openTasks.slice(0, TASKS_SHOWN);
  const m = item?.measure;

  return (
    <Dialog.Root open onOpenChange={(o) => !o && onClose()}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-50 bg-[var(--w-scrim)] backdrop-blur-[2px]" />
        <Dialog.Content
          data-dir="w"
          data-testid="project-detail-drawer"
          className="wn fixed inset-y-3 right-3 z-50 flex w-[min(600px,calc(100vw-24px))] flex-col overflow-hidden rounded-[var(--r-sheet)] border border-[var(--w-line)] bg-surface shadow-[var(--w-shadow-sheet)]"
        >
          <div className="flex items-start justify-between gap-3 border-b border-[var(--w-line)] px-5 py-4">
            <div className="min-w-0 flex-1">
              <div className="flex flex-wrap items-center gap-1.5 text-[11px] font-medium text-[var(--w-ink-3)]">
                {item && <span className="rounded bg-[var(--w-well)] px-1.5 py-0.5 text-[var(--w-ink-2)]">{SOURCE_LABEL[item.source]}</span>}
                {item && <span className={cn("rounded px-1.5 py-0.5", stageClass(item.stage))}>{STAGE_LABEL[item.stage]}</span>}
                {item?.owner && <span>Owner {item.owner}</span>}
                {item?.last_activity && <span>· last activity {day(item.last_activity)}</span>}
              </div>
              <Dialog.Title className="mt-1 text-[17px] font-semibold leading-snug text-[var(--w-ink)]">
                {item?.title ?? "Project"}
              </Dialog.Title>
              <Dialog.Description className="sr-only">Where this project stands, its open tasks, and who has the ball.</Dialog.Description>
            </div>
            <Dialog.Close asChild>
              <button type="button" aria-label="Close project" className="inline-flex size-8 shrink-0 items-center justify-center rounded-[8px] text-[var(--w-ink-3)] hover:bg-[var(--w-hover)] hover:text-[var(--w-ink)]">
                <X className="size-4" />
              </button>
            </Dialog.Close>
          </div>

          {item && (
            <div className="flex flex-wrap items-center gap-2 border-b border-[var(--w-line)] bg-[var(--w-well)] px-5 py-2.5">
              {safeHref(item.open_url) && (
                <a href={safeHref(item.open_url)!} target="_blank" rel="noopener noreferrer" className="btn btn-primary btn-sm" data-testid="drawer-open-in-system">
                  <span>{item.open_label}</span>
                  <ArrowUpRight className="size-3.5" />
                </a>
              )}
              {item.passed_to_me && (
                <button type="button" disabled={saving} className="btn btn-sm" data-testid="drawer-take-up" onClick={() => void act(() => takeUpProject(item.id), `You have "${item.title}".`)}>
                  <Check className="size-3.5" />
                  <span>I have it</span>
                </button>
              )}
              {item.pool_status === "unclaimed" && (
                <button type="button" disabled={saving} className="btn btn-sm" onClick={() => void act(() => claimProject(item.id), `Claimed "${item.title}".`)}>
                  <Layers className="size-3.5" />
                  <span>Claim</span>
                </button>
              )}
            </div>
          )}

          <div className="min-h-0 flex-1 space-y-5 overflow-y-auto px-5 py-4 text-[13px]">
            {err && <div role="alert" className="rounded-[8px] bg-[color-mix(in_srgb,var(--w-bad)_8%,white)] px-3 py-2 text-[12.5px] text-[var(--w-bad)]">{err}</div>}
            {!detail && !err && <div className="text-[var(--w-ink-3)]">Reading the project</div>}

            {item && (
              <>
                {m ? (
                  <section data-testid="drawer-measure">
                    <div className="grid grid-cols-3 gap-2 text-center">
                      <div className="rounded-[10px] bg-[var(--w-well)] p-2">
                        <div className="text-[18px] font-semibold tabular-nums">{item.progress_pct ?? "—"}{item.progress_pct !== null && "%"}</div>
                        <div className="text-[11px] text-[var(--w-ink-3)]">{m.done} of {m.total} done</div>
                      </div>
                      <div className="rounded-[10px] bg-[var(--w-well)] p-2">
                        <div className="text-[18px] font-semibold tabular-nums">{m.open}</div>
                        <div className="text-[11px] text-[var(--w-ink-3)]">open · {m.overdue} past due</div>
                      </div>
                      <div className="rounded-[10px] bg-[var(--w-well)] p-2">
                        <div className="text-[18px] font-semibold tabular-nums">{m.closed_7d}</div>
                        <div className="text-[11px] text-[var(--w-ink-3)]">
                          closed this week{m.opened_7d !== null ? ` · ${m.opened_7d} opened` : ""}
                        </div>
                      </div>
                    </div>
                    <p className="mt-1.5 text-[11px] text-[var(--w-ink-3)]">
                      Counted from the tasks in {SOURCE_LABEL[item.source]}
                      {m.cancelled > 0 ? `; ${m.cancelled} cancelled left out` : ""}
                      {m.unknown_state > 0 ? `; ${m.unknown_state} with an unknown state not counted` : ""}.
                    </p>
                  </section>
                ) : (
                  <p className="text-[12.5px] text-[var(--w-ink-3)]">{item.measure_note}</p>
                )}

                {item.blockers.length > 0 && (
                  <section>
                    <h3 className="mb-1 text-[11px] font-semibold uppercase tracking-wider text-[var(--w-ink-3)]">Blockers</h3>
                    {item.blockers.map((b) => (
                      <div key={b.kind} className="flex items-start gap-1.5 text-[12.5px] text-[var(--w-ink-2)]">
                        <AlertTriangle className="mt-0.5 size-3.5 shrink-0 text-[var(--w-warn)]" />
                        <span>{b.label}{b.oldest_days ? `, oldest ${b.oldest_days} days` : ""}</span>
                      </div>
                    ))}
                  </section>
                )}

                {(item.notes || item.workbench_notes) && (
                  <section className="space-y-1 text-[12.5px] text-[var(--w-ink-2)]">
                    {item.notes && <p className="whitespace-pre-wrap">{item.notes}</p>}
                    {item.workbench_notes && <p className="whitespace-pre-wrap">Workbench note: {item.workbench_notes}</p>}
                  </section>
                )}

                {item.source !== "user" && (
                  <section data-testid="drawer-tasks">
                    <h3 className="mb-1 text-[11px] font-semibold uppercase tracking-wider text-[var(--w-ink-3)]">
                      Open tasks ({openTasks.length})
                    </h3>
                    {openTasks.length === 0 ? (
                      <p className="text-[12.5px] text-[var(--w-ink-3)]">No open tasks.</p>
                    ) : (
                      <ul className="divide-y divide-[var(--w-line)]">
                        {shownTasks.map((t) => <TaskRow key={t.id} t={t} />)}
                      </ul>
                    )}
                    {openTasks.length > TASKS_SHOWN && (
                      <button type="button" onClick={() => setAllTasks((v) => !v)} className="mt-1 text-[12px] font-medium text-[var(--w-ink-3)] hover:text-[var(--w-ink)]">
                        {allTasks ? "Show fewer" : `Show all ${openTasks.length}`}
                      </button>
                    )}
                    {(detail?.recurring.length ?? 0) > 0 && (
                      <>
                        <h3 className="mb-1 mt-3 text-[11px] font-semibold uppercase tracking-wider text-[var(--w-ink-3)]" data-testid="drawer-recurring">
                          Recurring schedules ({detail?.recurring.length})
                        </h3>
                        <RecurringList rows={detail?.recurring ?? []} />
                      </>
                    )}
                    {(detail?.done_7d.length ?? 0) > 0 && (
                      <>
                        <h3 className="mb-1 mt-3 text-[11px] font-semibold uppercase tracking-wider text-[var(--w-ink-3)]">
                          Done in the last 7 days ({detail?.done_7d.length})
                        </h3>
                        <ul className="divide-y divide-[var(--w-line)]">
                          {detail?.done_7d.map((t) => <TaskRow key={t.id} t={t} />)}
                        </ul>
                      </>
                    )}
                  </section>
                )}

                <section className="rounded-[12px] border border-[var(--w-line)] p-3.5" data-testid="drawer-ball">
                  <div className="mb-2 flex items-center justify-between text-[11px] font-semibold uppercase tracking-wider text-[var(--w-ink-3)]">
                    <span>Who has the ball</span>
                    <span className="normal-case tracking-normal text-[var(--w-ink)]">{item.ball_in_court || item.owner || "No one yet"}</span>
                  </div>
                  <PersonPicker people={people} disabled={saving} testId="drawer-pass-picker" onPick={setPassTo} />
                  {passTo && (
                    <div className="mt-2 space-y-2">
                      <input
                        type="text"
                        value={passNote}
                        onChange={(e) => setPassNote(e.target.value)}
                        placeholder={`What should ${passTo.name} do next?`}
                        className="h-9 w-full rounded-[10px] border border-[var(--w-line)] bg-surface px-3 text-[12.5px]"
                      />
                      <button
                        type="button"
                        disabled={saving}
                        data-testid="drawer-pass-btn"
                        className="btn btn-primary btn-sm"
                        onClick={() =>
                          void act(
                            () => handoffProject(item.id, { to_email: passTo.email, note: passNote.trim() }),
                            `Passed "${item.title}" to ${passTo.name}. It shows in their Needs-you until they take it up.`,
                          ).then(() => {
                            setPassTo(null);
                            setPassNote("");
                          })
                        }
                      >
                        <ArrowRight className="size-3.5" />
                        <span>Pass to {passTo.name}</span>
                      </button>
                    </div>
                  )}
                  {item.handoff_log.length > 0 && (
                    <ol className="mt-3 space-y-1 text-[12px] text-[var(--w-ink-2)]">
                      {[...item.handoff_log].reverse().map((h, i) => (
                        <li key={`${h.at}-${i}`}>
                          <span className="text-[var(--w-ink-3)]">{when(h.at)}</span> {h.actor} passed to {h.to_owner}
                          {h.note ? `: ${h.note}` : ""}
                        </li>
                      ))}
                    </ol>
                  )}
                </section>

                <section className="rounded-[12px] border border-[var(--w-line)] p-3.5" data-testid="drawer-agent">
                  <h3 className="mb-1 text-[11px] font-semibold uppercase tracking-wider text-[var(--w-ink-3)]">Assist</h3>
                  {item.agent_lease.status !== "none" && (
                    <div className="mb-2 text-[12.5px]">
                      <span className="font-medium">{LEASE_LABEL[item.agent_lease.status]}</span>
                      <span className="text-[var(--w-ink-3)]"> · asked by {item.agent_lease.by} {when(item.agent_lease.at)}</span>
                      {item.agent_lease.progress && <div className="text-[var(--w-ink-2)]">{item.agent_lease.progress}</div>}
                      {item.agent_lease.summary && <div className="text-[var(--w-ink-2)]">{item.agent_lease.summary}</div>}
                      {item.agent_lease.note && <div className="text-[var(--w-warn)]">{item.agent_lease.note}</div>}
                      {item.agent_lease.inspect_url && (
                        <Link href={item.agent_lease.inspect_url} className="font-medium text-[var(--w-blue)] hover:underline">
                          Open the job in Assist
                        </Link>
                      )}
                    </div>
                  )}
                  <textarea
                    value={objective}
                    onChange={(e) => setObjective(e.target.value)}
                    rows={2}
                    placeholder="What should Assist do? (it reads this project's tasks, blockers and linked emails)"
                    className="w-full rounded-[10px] border border-[var(--w-line)] bg-surface px-3 py-2 text-[12.5px]"
                  />
                  {confirming ? (
                    <div className="mt-2 flex flex-wrap items-center gap-2 text-[12px] text-[var(--w-ink-2)]">
                      <span>Assist runs the model for this, at a cost. Start it?</span>
                      <button
                        type="button"
                        disabled={saving}
                        data-testid="drawer-lease-confirm"
                        className="btn btn-primary btn-sm"
                        onClick={() =>
                          void act(() => leaseProjectToAgent(item.id, { objective: objective.trim(), confirmed: true }), `Handed "${item.title}" to Assist.`).then(
                            () => setConfirming(false),
                          )
                        }
                      >
                        Start
                      </button>
                      <button type="button" className="btn btn-sm" onClick={() => setConfirming(false)}>
                        Cancel
                      </button>
                    </div>
                  ) : (
                    <button type="button" disabled={saving} data-testid="drawer-lease-btn" className="btn btn-sm mt-2" onClick={() => setConfirming(true)}>
                      <Bot className="size-3.5" />
                      <span>Hand to Assist</span>
                    </button>
                  )}
                </section>

                <section data-testid="drawer-emails">
                  <h3 className="mb-1 text-[11px] font-semibold uppercase tracking-wider text-[var(--w-ink-3)]">
                    Emails on this project ({item.threads.length})
                  </h3>
                  {item.threads.length === 0 ? (
                    <p className="text-[12px] text-[var(--w-ink-3)]">None yet. Open an email and choose Add to project.</p>
                  ) : (
                    <ul className="space-y-1">
                      {item.threads.map((t, i) => (
                        <li key={t.handle || `${t.added_by}-${t.at}-${i}`} className="flex items-center justify-between gap-2 text-[12.5px]">
                          {t.handle ? (
                            <Link href={`/source?handle=${encodeURIComponent(t.handle)}`} className="min-w-0 truncate text-[var(--w-blue)] hover:underline">
                              {t.subject || "Linked email"}
                            </Link>
                          ) : (
                            <span className="min-w-0 truncate text-[var(--w-ink-2)]">An email linked by {t.added_by}</span>
                          )}
                          <span className="shrink-0 text-[11px] text-[var(--w-ink-3)]">
                            {day(t.at)}
                            {t.mine && (
                              <button
                                type="button"
                                className="ml-2 hover:text-[var(--w-bad)]"
                                onClick={() => void act(() => linkProjectThread(item.id, { handle: t.handle, unlink: true }), "Email unlinked.")}
                              >
                                Unlink
                              </button>
                            )}
                          </span>
                        </li>
                      ))}
                    </ul>
                  )}
                </section>

                {item.source === "user" && (
                  <section>
                    <label className="block">
                      <span className="mb-1 block text-[11px] font-semibold uppercase tracking-wider text-[var(--w-ink-3)]">Stage</span>
                      <select
                        value={item.stage}
                        disabled={saving}
                        onChange={(e) => void act(() => patchProject(item.id, { stage: e.target.value as ProjectStage }), "Stage saved.")}
                        className="h-9 w-full rounded-[10px] border border-[var(--w-line)] bg-surface px-3 text-[13px]"
                      >
                        {(Object.keys(STAGE_LABEL) as ProjectStage[]).map((s) => (
                          <option key={s} value={s}>{STAGE_LABEL[s]}</option>
                        ))}
                      </select>
                    </label>
                  </section>
                )}

                <section data-testid="drawer-comments">
                  <h3 className="mb-1 text-[11px] font-semibold uppercase tracking-wider text-[var(--w-ink-3)]">
                    Comments ({item.comments.length})
                  </h3>
                  <ul className="space-y-2">
                    {item.comments.map((c) => (
                      <li key={c.id} className="text-[12.5px]">
                        <span className="font-medium">{c.author}</span>
                        <span className="text-[11px] text-[var(--w-ink-3)]"> {when(c.at)}</span>
                        <div className="whitespace-pre-wrap text-[var(--w-ink-2)]">{c.body}</div>
                      </li>
                    ))}
                  </ul>
                  <form
                    className="mt-2 flex gap-2"
                    onSubmit={(e) => {
                      e.preventDefault();
                      if (!comment.trim()) return;
                      void act(() => addProjectComment(item.id, { body: comment.trim() }), "").then(() => setComment(""));
                    }}
                  >
                    <input
                      type="text"
                      value={comment}
                      onChange={(e) => setComment(e.target.value)}
                      placeholder="Post an update"
                      className="h-9 flex-1 rounded-[10px] border border-[var(--w-line)] bg-surface px-3 text-[12.5px]"
                    />
                    <button type="submit" disabled={saving || !comment.trim()} className="btn btn-sm">
                      <Send className="size-3.5" />
                      <span>Post</span>
                    </button>
                  </form>
                </section>
              </>
            )}
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

function NewItemModal({
  people,
  onClose,
  onSubmit,
}: {
  people: ProjectPerson[];
  onClose: () => void;
  onSubmit: (payload: ProjectCreatePayload) => Promise<void>;
}) {
  const [title, setTitle] = useState("");
  const [scope, setScope] = useState<ProjectScope>("cross_team");
  const [owner, setOwner] = useState<ProjectPerson | null>(null);
  const [notes, setNotes] = useState("");
  const [due, setDue] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [formErr, setFormErr] = useState<string | null>(null);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!title.trim()) {
      setFormErr("Give it a title.");
      return;
    }
    setSubmitting(true);
    setFormErr(null);
    try {
      await onSubmit({ title: title.trim(), scope, owner: owner?.name, notes: notes.trim(), due_date: due || null });
    } catch (err) {
      setFormErr(plainError(err));
      setSubmitting(false);
    }
  };

  return (
    <Dialog.Root open onOpenChange={(o) => !o && onClose()}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-50 bg-[var(--w-scrim)] backdrop-blur-[2px]" />
        <Dialog.Content
          data-dir="w"
          data-testid="new-project-modal"
          className="wn fixed left-1/2 top-1/2 z-50 w-[min(480px,calc(100vw-24px))] -translate-x-1/2 -translate-y-1/2 rounded-[16px] border border-[var(--w-line)] bg-surface p-5 shadow-xl"
        >
          <div className="flex items-center justify-between gap-2">
            <Dialog.Title className="text-[16px] font-semibold text-[var(--w-ink)]">New Workbench item</Dialog.Title>
            <Dialog.Close asChild>
              <button type="button" aria-label="Close" className="text-[var(--w-ink-3)] hover:text-[var(--w-ink)]">
                <X className="size-4" />
              </button>
            </Dialog.Close>
          </div>
          <Dialog.Description className="mt-0.5 text-[12.5px] text-[var(--w-ink-3)]">
            For work that is not in Mission Control or Planner. It has no progress measure; projects with tasks belong in Mission Control.
          </Dialog.Description>
          <form onSubmit={(e) => void submit(e)} className="mt-4 space-y-3 text-[13px]">
            <label className="block">
              <span className="mb-1 block text-[11.5px] font-medium text-[var(--w-ink-2)]">Title</span>
              <input
                type="text"
                autoFocus
                value={title}
                onChange={(e) => setTitle(e.target.value)}
                data-testid="new-project-title"
                className="h-9 w-full rounded-[10px] border border-[var(--w-line)] bg-surface px-3 text-[13px]"
              />
            </label>
            <label className="block">
              <span className="mb-1 block text-[11.5px] font-medium text-[var(--w-ink-2)]">Who sees it</span>
              <select value={scope} onChange={(e) => setScope(e.target.value as ProjectScope)} className="h-9 w-full rounded-[10px] border border-[var(--w-line)] bg-surface px-3 text-[13px]">
                <option value="cross_team">Everyone (cross-team)</option>
                <option value="company">Everyone (company-wide)</option>
                <option value="team_pool">Shared pool, for anyone to claim</option>
                <option value="personal">Only me</option>
              </select>
            </label>
            <div>
              <span className="mb-1 block text-[11.5px] font-medium text-[var(--w-ink-2)]">Owner {owner ? `: ${owner.name}` : "(you, unless you pick someone)"}</span>
              <PersonPicker people={people} onPick={setOwner} />
            </div>
            <label className="block">
              <span className="mb-1 block text-[11.5px] font-medium text-[var(--w-ink-2)]">Due</span>
              <input type="date" value={due} onChange={(e) => setDue(e.target.value)} className="h-9 w-full rounded-[10px] border border-[var(--w-line)] bg-surface px-3 text-[13px]" />
            </label>
            <label className="block">
              <span className="mb-1 block text-[11.5px] font-medium text-[var(--w-ink-2)]">Notes</span>
              <textarea value={notes} onChange={(e) => setNotes(e.target.value)} rows={3} className="w-full rounded-[10px] border border-[var(--w-line)] bg-surface px-3 py-2 text-[13px]" />
            </label>
            {formErr && <p className="text-[12.5px] text-[var(--w-bad)]">{formErr}</p>}
            <div className="flex justify-end gap-2 pt-1">
              <button type="button" onClick={onClose} className="btn btn-sm">Cancel</button>
              <button type="submit" disabled={submitting} data-testid="new-project-submit" className="btn btn-primary btn-sm">Create</button>
            </div>
          </form>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

export const RoadmapTable = ProjectsRoadmapTable;
