"use client";

import { Check, FolderPlus, Search } from "@/lib/icons";
import { useEffect, useMemo, useState } from "react";
import { plainError } from "@/lib/errors";
import { getProjects, linkProjectThread, type ProjectItem } from "@/lib/projects-api";

/** Link the email open on screen to a project (MC project, Planner plan or Workbench item). The
 *  project's drawer then lists it; its subject is shown only to whoever linked it. */
export function AddToProject({ handle, subject }: { handle: string; subject: string }) {
  const [open, setOpen] = useState(false);
  const [items, setItems] = useState<ProjectItem[] | null>(null);
  const [query, setQuery] = useState("");
  const [done, setDone] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    if (!open || items) return;
    const ctl = new AbortController();
    getProjects({}, ctl.signal)
      .then((r) => setItems(r.items.filter((i) => i.stage !== "done")))
      .catch((e) => !ctl.signal.aborted && setErr(plainError(e)));
    return () => ctl.abort();
  }, [open, items]);

  const shown = useMemo(() => {
    const q = query.trim().toLowerCase();
    return (items ?? []).filter((i) => !q || i.title.toLowerCase().includes(q));
  }, [items, query]);

  const pick = async (item: ProjectItem) => {
    setErr(null);
    try {
      await linkProjectThread(item.id, { handle, subject });
      setDone(item.title);
      setOpen(false);
    } catch (e) {
      setErr(plainError(e));
    }
  };

  return (
    <div className="relative">
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        data-testid="add-to-project"
        className="liquid-glass-surface inline-flex h-8 items-center gap-1.5 rounded-md border border-border/80 px-2.5 text-[12.5px] font-medium text-fg hover:border-border-strong hover:bg-hover"
      >
        {done ? <Check className="size-3.5 text-muted" aria-hidden /> : <FolderPlus className="size-3.5 text-muted" aria-hidden />}
        <span>{done ? `On ${done}` : "Add to project"}</span>
      </button>
      {open && (
        <div className="absolute right-0 top-[calc(100%+4px)] z-50 w-80 rounded-[12px] border border-border bg-bg p-2 shadow-lg" data-testid="add-to-project-menu">
          <div className="relative mb-1.5">
            <Search className="pointer-events-none absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-muted" />
            <input
              type="text"
              autoFocus
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Find a project"
              className="h-8 w-full rounded-[8px] border border-border bg-bg pl-8 pr-2.5 text-[12.5px]"
            />
          </div>
          {err && <p className="px-2 py-1 text-[12px] text-red-600">{err}</p>}
          {!items && !err && <p className="px-2 py-1 text-[12px] text-muted">Reading projects</p>}
          <div className="max-h-64 space-y-0.5 overflow-y-auto">
            {shown.map((i) => (
              <button
                key={i.id}
                type="button"
                onClick={() => void pick(i)}
                className="flex w-full items-center justify-between gap-2 rounded-[8px] px-2.5 py-1.5 text-left text-[12.5px] hover:bg-hover"
              >
                <span className="truncate">{i.title}</span>
                <span className="shrink-0 text-[11px] text-muted">{i.source === "mc" ? "MC" : i.source === "planner" ? "Planner" : "Workbench"}</span>
              </button>
            ))}
            {items && shown.length === 0 && <p className="px-2 py-1 text-[12px] text-muted">No open project by that name.</p>}
          </div>
        </div>
      )}
    </div>
  );
}
