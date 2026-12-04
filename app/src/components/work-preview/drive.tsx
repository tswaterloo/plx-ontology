"use client";

// What the person drives: learned from the records they act on (the server's home fit), the
// progress Assist and their projects made, and what blocks them. Words and counts only from the
// live reads; a figure is never shown here that its own page could say better (money measures
// need their currencies kept apart, so they are linked, not summed).
import Link from "next/link";
import { useState } from "react";
import type { AssistJob, PreparedItem } from "@/lib/api";
import { safeHref } from "@/lib/format";
import type { ProjectItem, ProjectRoadmapResponse } from "@/lib/projects-api";
import type { InsightList } from "@/lib/types";
import { dayWords, sentence } from "./model";

const WEEK_MS = 7 * 24 * 3600 * 1000;

/** English plural of a record kind's name ("batch" -> "batches", "assembly order" -> "assembly orders"). */
export function plural(word: string): string {
  if (/(?:s|x|z|ch|sh)$/i.test(word)) return `${word}es`;
  if (/[^aeiou]y$/i.test(word)) return `${word.slice(0, -1)}ies`;
  return `${word}s`;
}

export type DriveLines = { work: string; progress: string; blockers: { key: string; text: string; href: string | null }[]; measures: { id: string; name: string }[] };

/** The strip's lines from the live reads; `now` is passed so the week is testable. */
export function driveLines(args: {
  who: { You: string; you: string };
  insights: InsightList | null;
  finished: AssistJob[];
  waiting: PreparedItem[];
  projects: ProjectRoadmapResponse | null;
  now: number;
}): DriveLines {
  const fit = args.insights?.home ?? null;
  let work: string;
  if (!fit || fit.basis === "unread") work = "What you work on could not be read just now.";
  else if (fit.basis === "company") work = sentence(`${args.who.You === "You" ? "You see" : `${args.who.You} sees`} the company view: every part of the business is open to ${args.who.you}`);
  else if (fit.basis === "none" || !fit.work?.length) work = sentence(`No records ${args.who.you} acted on in the last ${fit.window_days} days, so nothing is learned yet`);
  else {
    // most records first: the counts are what the sentence says, so they set the order
    const [first, ...rest] = [...fit.work].sort((a, b) => b.records - a.records);
    const tail = rest.map((w) => `${plural(w.name)} (${w.records})`);
    work = sentence(
      `${args.who.You === "You" ? "You work" : `${args.who.You} works`} mostly on ${plural(first.name)}: ${first.records} in the last ${fit.window_days} days` +
        (tail.length ? `, then ${tail.length > 1 ? `${tail.slice(0, -1).join(", ")} and ${tail.at(-1)}` : tail[0]}` : ""),
    );
  }

  const week = args.finished.filter((j) => j.status === "finished" && args.now - new Date(j.requested_at).getTime() < WEEK_MS).length;
  const oldestWait = args.waiting.map((w) => w.created_at).filter(Boolean).sort()[0] ?? null;
  const mine = (args.projects?.items ?? []).filter((p) => p.stage !== "done" && (p.mine || p.ball_mine));
  const closed = mine.reduce((n, p) => n + (p.measure?.closed_7d ?? 0), 0);
  const blocked = mine.filter((p) => p.blockers.length > 0);
  const parts: string[] = [];
  parts.push(week ? `Assist finished ${week} ${week === 1 ? "job" : "jobs"} this week` : "Assist finished no job this week");
  if (args.waiting.length) parts.push(`${args.waiting.length} ${args.waiting.length === 1 ? "answer is" : "answers are"} awaited${oldestWait ? `, the oldest since ${dayWords(oldestWait)}` : ""}`);
  if (args.projects) parts.push(mine.length ? `${mine.length} open ${mine.length === 1 ? "project" : "projects"} with ${args.who.you}: ${closed} tasks closed in the last 7 days, ${blocked.length} blocked` : `no open project names ${args.who.you}`);
  const progress = sentence(parts.join("; "));

  const blockers = blocked.map((p: ProjectItem) => ({ key: p.id, text: sentence(`${p.title}: ${p.blockers.map((b) => b.label).join("; ")}`), href: safeHref(p.open_url) }));
  const catalog = new Map((args.insights?.items ?? []).map((i) => [i.id, i]));
  const measures = (fit?.measures ?? []).map((id) => ({ id, name: catalog.get(id)?.measure?.name ?? catalog.get(id)?.title ?? "" })).filter((m) => m.name);
  return { work, progress, blockers, measures };
}

export function DriveStrip({ lines, who = "you" }: { lines: DriveLines; who?: string }) {
  const [all, setAll] = useState(false);
  const shown = all ? lines.blockers : lines.blockers.slice(0, 3);
  return (
    <section aria-labelledby="wp-drive" className="space-y-2" data-testid="wp-drive">
      <h2 id="wp-drive" className="text-[16px] font-semibold text-[var(--w-ink)]">{who === "you" ? "What you drive" : `What ${who} drives`}</h2>
      <div className="space-y-2 rounded-[8px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-5 py-4 text-[14px] leading-6 text-[var(--w-ink-2)]">
        <p>{lines.work}</p>
        <p>{lines.progress}</p>
        {lines.blockers.length > 0 && (
          <div>
            <p className="font-medium text-[var(--w-ink)]">Blocked</p>
            <ul className="space-y-0.5">
              {shown.map((b) => {
                const href = safeHref(b.href);
                return (
                  <li key={b.key}>
                    {b.text}{" "}
                    {href && <a href={href} {...(href.startsWith("/") ? {} : { target: "_blank", rel: "noopener noreferrer" })} className="text-[var(--w-accent)] hover:underline">Open it</a>}
                  </li>
                );
              })}
            </ul>
            {lines.blockers.length > 3 && (
              <button type="button" className="text-[13px] font-medium text-[var(--w-accent)] hover:underline" onClick={() => setAll((a) => !a)}>
                {all ? "Show fewer" : `Show all ${lines.blockers.length}`}
              </button>
            )}
          </div>
        )}
        {lines.measures.length > 0 && (
          <p>
            Measures picked from this work:{" "}
            {lines.measures.map((m, i) => (
              <span key={m.id}>
                <Link href={`/insights?i=${encodeURIComponent(m.id)}`} className="text-[var(--w-accent)] hover:underline">{m.name}</Link>
                {i < lines.measures.length - 1 ? ", " : "."}
              </span>
            ))}
          </p>
        )}
      </div>
    </section>
  );
}
