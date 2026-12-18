"use client";

import { useState } from "react";
import { Button } from "@/components/ui/button";
import { ErrorNotice, LoadProblem } from "@/components/ui/notice";
import { Pending } from "@/components/ui/skeleton";
import { StatusBadge } from "@/components/ui/status-badge";
import { useViewingAs } from "@/components/view-as";
import { editWhoDoesWhat, getWhoDoesWhat } from "@/lib/api";
import { cn } from "@/lib/cn";
import { noticeKind, plainError } from "@/lib/errors";
import type { Status } from "@/lib/status";
import type { WhoCell, WhoDoesWhat, WhoEditRequest, WhoRow } from "@/lib/types";
import { useRead } from "@/lib/use-read";

const LETTERS = ["R", "A", "C", "I"] as const;
type Letter = (typeof LETTERS)[number];
// the matrix's own four words (operating/org_raci.py STATUSES)
const STATUSES = ["Stated", "Confirmed", "Proposed", "Open"] as const;
const FIELDS: { value: NonNullable<WhoEditRequest["field"]>; label: string }[] = [
  { value: "r", label: "R (does it)" },
  { value: "a", label: "A (decides)" },
  { value: "c", label: "C (asked)" },
  { value: "i", label: "I (told)" },
  { value: "status", label: "Status" },
  { value: "notes", label: "Notes" },
];

/** The matrix's own status as a quiet mark: confirmed reads settled, open reads as a question. */
export function statusOf(status: string): Status {
  const s = status.trim().toLowerCase();
  if (s === "confirmed") return "ok";
  if (s === "open") return "risk";
  if (s === "stated") return "neutral";
  return "new";
}

function Cell({ cell }: { cell: WhoCell }) {
  if (!cell.text) return <span className="text-faint">not stated</span>;
  return (
    <div className="min-w-0 space-y-0.5">
      <div className="text-fg">{cell.text}</div>
      {cell.people && cell.people.length > 0 ? (
        <div className="text-[12.5px] text-muted" title={cell.people.some((p) => p.why) ? cell.people.map((p) => `${p.name}: ${p.why}${p.by ? ` (${p.by})` : ""}`).join("\n") : undefined}>
          {cell.people.map((p) => p.name).join(", ")}
          {cell.edited ? <span className="text-faint"> · set by a person</span> : null}
        </div>
      ) : (
        <div className={cn("text-[12.5px]", cell.unsettled ? "text-risk" : "text-faint")} title={cell.unknown ?? undefined}>
          {cell.unsettled ? `Unknown: ${cell.unknown}` : "Nobody in the company"}
        </div>
      )}
    </div>
  );
}

function EditRow({ row, onDone }: { row: WhoRow; onDone: () => void }) {
  const [field, setField] = useState<NonNullable<WhoEditRequest["field"]>>("r");
  const current = field === "status" ? row.status : field === "notes" ? row.notes : row[field.toUpperCase() as Letter].text;
  const [value, setValue] = useState(current);
  const [source, setSource] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const pick = (f: NonNullable<WhoEditRequest["field"]>) => {
    setField(f);
    setValue(f === "status" ? row.status : f === "notes" ? row.notes : row[f.toUpperCase() as Letter].text);
  };
  const save = async () => {
    setBusy(true);
    setError(null);
    try {
      await editWhoDoesWhat({ row_key: row.key, field, value, source });
      onDone();
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="space-y-2 rounded-md border border-border/80 bg-surface p-3" data-testid="who-edit">
      <div className="flex flex-wrap items-end gap-2 text-[12.5px]">
        <label className="space-y-1">
          <span className="block text-muted">Change</span>
          <select className="h-8 rounded-md border border-border bg-bg px-2 text-[13px]" value={field} onChange={(e) => pick(e.target.value as NonNullable<WhoEditRequest["field"]>)}>
            {FIELDS.map((f) => (
              <option key={f.value} value={f.value}>{f.label}</option>
            ))}
          </select>
        </label>
        <label className="min-w-[220px] flex-1 space-y-1">
          <span className="block text-muted">To</span>
          {field === "status" ? (
            <select className="h-8 w-full rounded-md border border-border bg-bg px-2 text-[13px]" value={value} onChange={(e) => setValue(e.target.value)}>
              {STATUSES.map((st) => (
                <option key={st} value={st}>{st}</option>
              ))}
            </select>
          ) : (
            <input className="h-8 w-full rounded-md border border-border bg-bg px-2 text-[13px]" value={value} maxLength={field === "notes" ? 2000 : 500} onChange={(e) => setValue(e.target.value)} />
          )}
        </label>
        <label className="min-w-[220px] flex-1 space-y-1">
          <span className="block text-muted">Source (who said so, where)</span>
          <input className="h-8 w-full rounded-md border border-border bg-bg px-2 text-[13px]" value={source} maxLength={500} placeholder="Luis, 16 Dec call" onChange={(e) => setSource(e.target.value)} />
        </label>
        <Button size="sm" onClick={save} loading={busy} disabled={!source.trim() || value.trim() === current.trim()}>
          Keep edit
        </Button>
      </div>
      <p className="text-[12px] text-muted">Kept under your name with its source; the earlier value stays in the history.</p>
      {error ? <ErrorNotice message={plainError(error)} /> : null}
    </div>
  );
}

/** One activity as every staff member reads it (``level`` summary, owner 12-17): who does it,
 *  who decides, and its status. */
function SummaryActivity({ row }: { row: WhoRow }) {
  return (
    <tr className="align-top transition-colors duration-150 hover:bg-row-on" data-testid="who-row">
      <td className="py-2.5 pr-3">
        <div className="font-medium text-fg">{row.action}</div>
        <div className="text-[12px] text-muted">{row.screen}</div>
      </td>
      <td className="px-3 py-2.5"><Cell cell={row.R} /></td>
      <td className="px-3 py-2.5"><Cell cell={row.A} /></td>
      <td className="px-3 py-2.5">
        <StatusBadge dot status={statusOf(row.status)} label={row.status || "No status"} />
      </td>
    </tr>
  );
}

function Activity({ row, canEdit, onEdited }: { row: WhoRow; canEdit: boolean; onEdited: () => void }) {
  const [editing, setEditing] = useState(false);
  const kept = (row.edits ?? []).filter((e) => e.applied);
  return (
    <>
      <tr className="align-top transition-colors duration-150 hover:bg-row-on" data-testid="who-row">
        <td className="py-2.5 pr-3">
          <div className="font-medium text-fg">{row.action}</div>
          <div className="text-[12px] text-muted">{row.screen}</div>
        </td>
        {LETTERS.map((l) => (
          <td key={l} className="px-3 py-2.5">
            <Cell cell={row[l]} />
          </td>
        ))}
        <td className="px-3 py-2.5">
          <StatusBadge dot status={statusOf(row.status)} label={row.status || "No status"} />
          {kept.length > 0 ? <div className="text-[12px] text-faint">edited {kept.length}x</div> : null}
        </td>
        <td className="py-2.5 pl-3 text-[12.5px] text-muted">
          <div>{row.source}</div>
          {row.notes ? <div className="text-faint">{row.notes}</div> : null}
          {canEdit ? (
            <button type="button" className="mt-1 text-accent hover:underline" onClick={() => setEditing((v) => !v)}>
              {editing ? "Close" : "Edit"}
            </button>
          ) : null}
        </td>
      </tr>
      {editing ? (
        <tr>
          <td colSpan={7} className="pb-3">
            <EditRow row={row} onDone={() => { setEditing(false); onEdited(); }} />
          </td>
        </tr>
      ) : null}
    </>
  );
}

export function WhoDoesWhatTables({ data, canEdit, onEdited }: { data: WhoDoesWhat; canEdit: boolean; onEdited: () => void }) {
  const [open, setOpen] = useState<string | null>(null);
  if (data.state !== "ready") {
    return <p className="py-2 text-[13.5px] text-muted">{data.said ?? "The RACI matrix is not loaded on this server."}</p>;
  }
  const questions = data.questions ?? [];
  const summary = data.level === "summary";
  return (
    <div className="space-y-5" data-testid="who-does-what">
      {summary ? (
        <p className="text-[13px] text-muted">
          Who does each activity and who decides it, from {data.document} as of {data.as_of}.
        </p>
      ) : (
        <p className="text-[13px] text-muted">
          {data.document}, as of {data.as_of} (version {data.version}, loaded by {data.loaded_by}). R does it, A decides, C is asked before, I is told after. People are matched to each role from the org chart and the directory; hover a name for why.
        </p>
      )}
      {questions.length > 0 ? (
        <details className="rounded-md border border-border/80 p-3" data-testid="who-questions">
          <summary className="cursor-pointer text-[13.5px] font-medium text-fg">
            {questions.length} questions for the matrix&apos;s author
          </summary>
          <ul className="mt-2 divide-y divide-border/70 text-[13px]">
            {questions.map((q) => (
              <li key={q.key} className="py-2">
                <span className="text-fg">{q.area} / {q.screen} / {q.action}</span>
                <span className="text-muted"> — {q.why}</span>
                {q.notes ? <div className="text-[12.5px] text-faint">{q.notes}</div> : null}
              </li>
            ))}
          </ul>
        </details>
      ) : null}
      <div className="space-y-2">
        {(data.areas ?? []).map((a) => {
          const shown = open === a.area;
          const rows = a.rows ?? [];
          const unsettled = rows.filter((r) => r.status.trim().toLowerCase() === "open").length;
          return (
            <section key={a.area} className="border-b border-border/70 pb-2">
              <button type="button" className="flex w-full items-baseline justify-between gap-3 py-2 text-left" onClick={() => setOpen(shown ? null : a.area)} aria-expanded={shown}>
                <span className="text-[14px] font-semibold text-fg">{a.area}</span>
                <span className="text-[12.5px] text-muted">
                  {rows.length} activities{unsettled ? ` · ${unsettled} open` : ""}
                </span>
              </button>
              {shown ? (
                <div className="overflow-x-auto">
                  <table className="w-full border-collapse text-[13px]">
                    <thead className="border-b border-border/80 text-left text-[12px] text-muted">
                      {summary ? (
                        <tr>
                          <th scope="col" className="py-2 pr-3 font-medium">Activity</th>
                          <th scope="col" className="px-3 py-2 font-medium">Does it</th>
                          <th scope="col" className="px-3 py-2 font-medium">Decides</th>
                          <th scope="col" className="px-3 py-2 font-medium">Status</th>
                        </tr>
                      ) : (
                      <tr>
                        <th scope="col" className="py-2 pr-3 font-medium">Activity</th>
                        {LETTERS.map((l) => (
                          <th key={l} scope="col" className="px-3 py-2 font-medium">{l}</th>
                        ))}
                        <th scope="col" className="px-3 py-2 font-medium">Status</th>
                        <th scope="col" className="py-2 pl-3 font-medium">Source</th>
                      </tr>
                      )}
                    </thead>
                    <tbody className="divide-y divide-border/70">
                      {rows.map((r) => summary
                        ? <SummaryActivity key={r.key} row={r} />
                        : <Activity key={r.key} row={r} canEdit={canEdit} onEdited={onEdited} />)}
                    </tbody>
                  </table>
                </div>
              ) : null}
            </section>
          );
        })}
      </div>
    </div>
  );
}

/** Team: who does what, as the company's RACI matrix says, with the people in each role. */
export function WhoDoesWhatSection() {
  const viewingAs = useViewingAs();
  const read = useRead<WhoDoesWhat>("/api/team/who-does-what", (s) => getWhoDoesWhat(s), true);
  if (read.error) return <LoadProblem message={plainError(read.error)} busy={noticeKind(read.error) === "busy"} onRetry={read.retry} />;
  if (!read.data) return <Pending label="Reading the RACI matrix" />;
  return <WhoDoesWhatTables data={read.data} canEdit={!viewingAs && !!read.data.can_edit} onEdited={read.retry} />;
}
