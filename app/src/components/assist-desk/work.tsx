"use client";

// Assist's Work desk: the queue on the left, the thing being worked on as a sheet in the middle,
// and the conversation with Assist about it on the right. Assist's follow-ups ("Send this to
// Ricardo in Teams?", "Make this change in Business Central?") live in the conversation; each one
// shows exactly what it writes and waits for your confirm. Every action is an existing route.

import { useEffect, useMemo, useState } from "react";
import {
  decideAssistPiece,
  getDisplayText,
  invalidateAssistCaches,
  prepareAssistChange,
  prepareAutopilotJob,
  replyFromLine,
  requestAssistJob,
  type AssistJob,
  type AssistPiece,
  type CardEvidence,
  type DisplayFacts,
  type DisplayText,
  type PreparedItem,
} from "@/lib/api";
import { plainError } from "@/lib/errors";
import { formatPersonName, safeHref } from "@/lib/format";
import { jobTitle } from "@/app/_core/data";
import { useItem } from "@/app/_core/run";
import { useDraftOnOpen } from "@/app/_core/draft-on-open";
import { useLoad } from "@/app/(main)/live";
import { useViewingAs } from "@/components/view-as";
import { PreparedChange } from "@/components/prepared-change";
import { AddToProject } from "@/components/projects/add-to-project";
import { channelWords, firstSentence, itemChoices, itemFollowUps, openPieces, pieceChoices, pieceFollowUps, sentence, systemWords, type Choice, type FollowUp } from "@/components/work-preview/model";
import { FieldsShown, Message, firstMail, useEvidence } from "@/components/work-preview/opened";

export type DeskAssist = {
  ready: AssistJob[];
  working: AssistJob[];
  finished: AssistJob[];
  readyItems: PreparedItem[];
  waitingItems: PreparedItem[];
  add: (j: AssistJob) => void;
  put: (j: AssistJob) => void;
  job: (id?: string | null) => AssistJob | null;
  item: (id?: string | null) => PreparedItem | null;
  loading: boolean;
};

type Row = { key: string; title: string; sub: string };

export function ago(iso: string | null | undefined): string {
  if (!iso) return "";
  const days = Math.floor((Date.now() - new Date(iso).getTime()) / 86_400_000);
  if (!Number.isFinite(days) || days < 0) return "";
  return days === 0 ? "today" : days === 1 ? "yesterday" : `${days} days ago`;
}
const nameOf = (i: PreparedItem) => formatPersonName(i.message_from || i.sender) || "";
const first = (n: string) => n.split(/\s+/)[0] || n;

function itemFacts(i: PreparedItem): DisplayFacts {
  const { question, choices } = itemChoices(i);
  return {
    key: `item:${i.item_id}`,
    kind: i.kind === "your_call" ? "decision" : i.kind === "reply" ? "reply" : i.kind,
    who: nameOf(i) || null,
    channel: channelWords(i.channel),
    at: i.requested_at || i.created_at,
    text: [i.summary, question, i.why, i.subject].filter(Boolean).join(" "),
    said: (i.message || "").slice(0, 1200),
    options: choices.map((c) => ({ label: c.label, reply: c.reply })),
  };
}
function doneFacts(j: AssistJob): DisplayFacts {
  return { key: `job:${j.job_id}`, kind: "finished", at: j.requested_at, text: (j.summary || "").slice(0, 1500), said: (j.text || "").slice(0, 400), options: [] };
}
function jobFacts(j: AssistJob): DisplayFacts {
  const p = openPieces(j)[0];
  return {
    key: `job:${j.job_id}`,
    kind: "decision",
    at: j.requested_at,
    text: [j.summary || j.text, p?.ask?.question, p?.title, p?.why].filter(Boolean).join(" "),
    said: (j.text || "").slice(0, 600),
    options: p ? pieceChoices(p).map((c) => ({ label: c.label, reply: c.reply })) : [],
  };
}

export function WorkDesk({ assist, openKey, onOpen }: { assist: DeskAssist; openKey: string | null; onOpen: (k: string) => void }) {
  const needsJobs = useMemo(() => assist.ready.filter((j) => openPieces(j).length > 0), [assist.ready]);
  const needsItems = useMemo(
    () => [...assist.readyItems].sort((a, b) => String(a.requested_at || a.created_at).localeCompare(String(b.requested_at || b.created_at))),
    [assist.readyItems],
  );
  const finishedJobs = useMemo(
    () => assist.finished.filter((j) => j.status === "finished" && openPieces(j).length === 0 && Date.now() - new Date(j.requested_at).getTime() < 4 * 86_400_000).slice(0, 8),
    [assist.finished],
  );
  const facts = useMemo(
    () => [...needsJobs.map(jobFacts), ...needsItems.map(itemFacts), ...assist.waitingItems.map(itemFacts), ...finishedJobs.map(doneFacts)],
    [needsJobs, needsItems, assist.waitingItems, finishedJobs],
  );
  const words = useLoad<Record<string, DisplayText>>(() => getDisplayText(facts), [facts.map((f) => f.key).join("|")]);
  const t = (k: string, fb: string) => words.data?.[k]?.title || fb;

  const needs: Row[] = [
    ...needsJobs.map((j) => ({ key: `job:${j.job_id}`, title: t(`job:${j.job_id}`, "A decision for you"), sub: `Assist · ${ago(j.requested_at)}` })),
    ...needsItems.map((i) => ({ key: `item:${i.item_id}`, title: t(`item:${i.item_id}`, `${nameOf(i) || "A message"}`), sub: [nameOf(i), channelWords(i.channel), ago(i.requested_at || i.created_at)].filter(Boolean).join(" · ") })),
  ];
  const doing: Row[] = assist.working.map((j) => ({ key: `job:${j.job_id}`, title: sentence(jobTitle(j.text, j)).replace(/\.$/, ""), sub: j.progress ? firstSentence(j.progress) : "Working on it" }));
  const done: Row[] = finishedJobs.map((j) => ({ key: `job:${j.job_id}`, title: t(`job:${j.job_id}`, sentence(jobTitle(j.text, j)).replace(/\.$/, "")), sub: `Finished ${ago(j.requested_at)}` }));
  const waiting: Row[] = assist.waitingItems.map((i) => ({ key: `item:${i.item_id}`, title: t(`item:${i.item_id}`, `Waiting on ${nameOf(i) || "a reply"}`), sub: [nameOf(i), ago(i.requested_at || i.created_at)].filter(Boolean).join(" · ") }));

  const current = openKey ?? needs[0]?.key ?? done[0]?.key ?? null;
  const all = [...needs, ...doing, ...done, ...waiting];
  const idx = needs.findIndex((r) => r.key === current);
  useEffect(() => {
    const k = (e: KeyboardEvent) => {
      const el = e.target as HTMLElement | null;
      if (el && (el.tagName === "TEXTAREA" || el.tagName === "INPUT" || el.isContentEditable)) return;
      if (e.key === "j" && idx >= 0 && idx < needs.length - 1) onOpen(needs[idx + 1].key);
      if (e.key === "k" && idx > 0) onOpen(needs[idx - 1].key);
    };
    window.addEventListener("keydown", k);
    return () => window.removeEventListener("keydown", k);
  }, [idx, needs, onOpen]);

  const [kind, ...rest] = (current ?? "").split(":");
  const id = rest.join(":");
  const job = kind === "job" ? assist.job(id) : null;
  const item = kind === "item" ? assist.item(id) : null;
  const shown = current ? words.data?.[current] : undefined;
  const meta = all.find((r) => r.key === current)?.sub ?? "";

  return (
    <div className="grid min-h-[calc(100vh-180px)] grid-cols-1 overflow-hidden rounded-[14px] border border-[var(--w-line)] bg-[var(--desk)] lg:grid-cols-[264px_minmax(0,1fr)_360px]" data-testid="desk-work">
      <nav className="space-y-6 border-b border-[var(--w-line)] p-4 lg:border-b-0 lg:border-r" aria-label="Your queue">
        <Queue title="Needs you" rows={needs} current={current} onOpen={onOpen} empty={assist.loading ? "Reading your work" : "Nothing needs you."} />
        <Queue title="Assist is doing" rows={doing} current={current} onOpen={onOpen} />
        <Queue title="Finished" rows={done} current={current} onOpen={onOpen} />
        <Queue title="Waiting on others" rows={waiting} current={current} onOpen={onOpen} />
      </nav>
      {item ? (
        <ItemDesk key={item.item_id} item={item} words={shown} meta={meta} />
      ) : job ? (
        <JobDesk key={job.job_id} job={job} words={shown} meta={meta} onJob={assist.put} onOpen={onOpen} />
      ) : (
        <div className="col-span-2 p-10 text-[15px] text-[var(--w-ink-2)]">{assist.loading ? "Reading your work" : "Pick something on the left, or give Assist a job."}</div>
      )}
    </div>
  );
}

function Queue({ title, rows, current, onOpen, empty }: { title: string; rows: Row[]; current: string | null; onOpen: (k: string) => void; empty?: string }) {
  if (!rows.length && !empty) return null;
  return (
    <section>
      <h2 className="px-2 pb-1.5 text-[12px] font-semibold uppercase tracking-[0.06em] text-[var(--w-ink-3)]">{title}{rows.length ? <span className="pl-1.5 font-normal">{rows.length}</span> : null}</h2>
      {rows.length === 0 ? <p className="px-2 text-[13px] text-[var(--w-ink-3)]">{empty}</p> : (
        <ul className="space-y-px">
          {rows.map((r) => (
            <li key={r.key}>
              <button type="button" onClick={() => onOpen(r.key)} aria-current={r.key === current ? "true" : undefined}
                className={`w-full rounded-[8px] px-2 py-2 text-left transition-colors ${r.key === current ? "bg-white shadow-[0_1px_2px_rgba(20,20,15,0.08)]" : "hover:bg-white/60"}`}>
                <span className="block text-[14px] leading-5 text-[var(--w-ink)]">{r.title}</span>
                {r.sub && <span className="block pt-0.5 text-[12px] leading-4 text-[var(--w-ink-3)]">{r.sub}</span>}
              </button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

// ---- the sheet and the conversation ------------------------------------------------------------

function Sheet({ meta, words, fallback, children }: { meta: string; words: DisplayText | undefined; fallback: string; children: React.ReactNode }) {
  return (
    <article className="min-w-0 overflow-y-auto px-5 py-6 lg:px-8">
      <div className="mx-auto max-w-[680px] space-y-7 rounded-[10px] border border-[var(--w-line)] bg-white px-8 py-8 shadow-[0_1px_3px_rgba(20,20,15,0.06)]">
        <header className="space-y-2">
          {meta && <p className="text-[13px] text-[var(--w-ink-3)]">{meta}</p>}
          <h1 className="text-[24px] font-semibold leading-[1.25] tracking-[-0.01em] text-[var(--w-ink)] [text-wrap:balance]">{words?.title || fallback}</h1>
          {words?.why && <p className="text-[16px] leading-7 text-[var(--w-ink-2)]">{words.why}</p>}
        </header>
        {children}
      </div>
    </article>
  );
}

function Choices({ choices, words, picked, onPick, readOnly }: { choices: Choice[]; words: DisplayText | undefined; picked: number | null; onPick: (i: number) => void; readOnly: boolean }) {
  if (!choices.length) return null;
  return (
    <fieldset className="space-y-2" disabled={readOnly}>
      <legend className="pb-2 text-[13px] font-semibold text-[var(--w-ink)]">Your call</legend>
      {choices.map((c, i) => {
        const w = words?.choices?.[i];
        const on = picked === i;
        return (
          <button key={i} type="button" onClick={() => onPick(i)} aria-pressed={on}
            className={`flex w-full gap-3 rounded-[8px] border px-4 py-3 text-left ${on ? "border-[var(--w-accent)] bg-[color-mix(in_srgb,var(--w-accent)_6%,white)]" : "border-[var(--w-line-2)] hover:border-[var(--w-ink-3)]"}`}>
            <span className={`mt-0.5 grid h-5 w-5 shrink-0 place-items-center rounded-full border text-[11px] font-semibold ${on ? "border-[var(--w-accent)] bg-[var(--w-accent)] text-white" : "border-[var(--w-line-2)] text-[var(--w-ink-3)]"}`}>{String.fromCharCode(65 + i)}</span>
            <span className="space-y-0.5">
              <span className="block text-[15px] leading-6 text-[var(--w-ink)]">{w?.label || c.label}</span>
              {w?.consequence && <span className="block text-[13px] leading-5 text-[var(--w-ink-3)]">{w.consequence}</span>}
            </span>
          </button>
        );
      })}
    </fieldset>
  );
}

function Sources({ ev }: { ev: CardEvidence | null }) {
  const list = (ev?.evidence ?? []).filter((e) => safeHref(e.external_url) || e.open_url).slice(0, 4);
  if (!list.length) return null;
  return (
    <section className="space-y-2 border-t border-[var(--w-line)] pt-5">
      <h2 className="text-[13px] font-semibold text-[var(--w-ink)]">Based on</h2>
      <ul className="space-y-3">
        {list.map((e) => {
          const out = safeHref(e.external_url);
          return (
            <li key={e.handle} className="text-[14px] leading-6">
              <a href={out || e.open_url!} target={out ? "_blank" : undefined} rel={out ? "noopener noreferrer" : undefined} className="font-medium text-[var(--w-accent)] hover:underline">
                {e.who ? `${formatPersonName(e.who)} in ${e.system || "the original"}` : e.title}
              </a>
              {e.when && <span className="text-[var(--w-ink-3)]"> · {ago(e.when)}</span>}
              {e.excerpt && <span className="block text-[var(--w-ink-2)]">{e.excerpt.replace(/…/g, "").trim()}</span>}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

function Paper({ label, value, onChange, readOnly, placeholder }: { label: string; value: string; onChange: (v: string) => void; readOnly: boolean; placeholder?: string }) {
  const rows = Math.min(18, Math.max(5, value.split("\n").reduce((n, l) => n + Math.ceil((l.length || 1) / 76), 0) + 1));
  return (
    <section className="space-y-2">
      <h2 className="text-[13px] font-semibold text-[var(--w-ink)]">{label}</h2>
      <textarea rows={rows} value={value} readOnly={readOnly} placeholder={placeholder} onChange={(e) => onChange(e.target.value)}
        className="w-full resize-y rounded-[6px] border border-transparent bg-[var(--desk)] px-4 py-3 text-[15px] leading-7 text-[var(--w-ink)] outline-none focus:border-[var(--w-line-2)] focus:bg-white" />
    </section>
  );
}

type Said = { who: "assist" | "you"; text: string };

/** The conversation column: what Assist did, your words to it, and its next offers. */
function Thread({ said, did, offers, onSay, busy, readOnly, hint }: { said: Said[]; did?: string[]; offers: React.ReactNode; onSay: (t: string) => void; busy: boolean; readOnly: boolean; hint: string }) {
  const [line, setLine] = useState("");
  return (
    <aside className="flex min-h-0 flex-col border-t border-[var(--w-line)] bg-[color-mix(in_srgb,var(--desk)_55%,white)] lg:border-l lg:border-t-0" aria-label="Talk to Assist about this">
      <div className="flex-1 space-y-5 overflow-y-auto p-5">
        {did && did.length > 0 && (
          <details className="group">
            <summary className="cursor-pointer list-none text-[12px] font-semibold text-[var(--w-ink-3)] hover:text-[var(--w-ink-2)]">What I did, step by step ({did.length})</summary>
            <ol className="list-decimal space-y-1 pl-5 pt-2 text-[13px] leading-5 text-[var(--w-ink-2)]">{did.map((d, i) => <li key={i}>{d}</li>)}</ol>
          </details>
        )}
        {said.map((s, i) => (
          <div key={i} className={s.who === "you" ? "pl-8" : ""}>
            <p className="pb-1 text-[12px] font-semibold text-[var(--w-ink-3)]">{s.who === "assist" ? "Assist" : "You"}</p>
            <p className={`text-[14px] leading-6 ${s.who === "you" ? "rounded-[10px] bg-white px-3 py-2 text-[var(--w-ink)]" : "text-[var(--w-ink)]"}`}>{s.text}</p>
          </div>
        ))}
        {offers}
      </div>
      {!readOnly && (
        <form className="border-t border-[var(--w-line)] p-3" onSubmit={(e) => { e.preventDefault(); if (line.trim()) { onSay(line.trim()); setLine(""); } }}>
          <label htmlFor="desk-say" className="sr-only">Tell Assist what to change</label>
          <textarea id="desk-say" rows={2} value={line} onChange={(e) => setLine(e.target.value)} placeholder={hint}
            onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); if (line.trim()) { onSay(line.trim()); setLine(""); } } }}
            className="w-full resize-none rounded-[10px] border border-[var(--w-line-2)] bg-white px-3 py-2 text-[14px] leading-6 outline-none focus:border-[var(--w-accent)]" />
          <div className="flex justify-end pt-2"><button type="submit" className="btn btn-primary" disabled={busy || !line.trim()}>{busy ? "Working" : "Tell Assist"}</button></div>
        </form>
      )}
    </aside>
  );
}

/** One follow-up Assist offers: the question, what it will write, and the confirm. */
function Offer({ question, children }: { question: string; children: React.ReactNode }) {
  return (
    <div className="space-y-3 rounded-[10px] border border-[var(--w-line)] bg-white p-4">
      <p className="text-[12px] font-semibold text-[var(--w-ink-3)]">Assist</p>
      <p className="text-[14px] font-medium leading-6 text-[var(--w-ink)]">{question}</p>
      {children}
    </div>
  );
}

// ---- a message or a call on your list -------------------------------------------------------------

function ItemDesk({ item, words, meta }: { item: PreparedItem; words: DisplayText | undefined; meta: string }) {
  const readOnly = Boolean(useViewingAs());
  const r = useItem(item, () => undefined, () => invalidateAssistCaches());
  const drafting = useDraftOnOpen(item);
  const { choices } = itemChoices(item);
  const [picked, setPicked] = useState<number | null>(null);
  const [said, setSaid] = useState<Said[]>([]);
  const [busy, setBusy] = useState(false);
  const [prepared, setPrepared] = useState<Record<string, string>>({});
  const [outcome, setOutcome] = useState<string | null>(null);
  const ev = useEvidence(item.item_id);
  const mail = firstMail(ev);
  const who = nameOf(item) || "them";
  const name = first(who);
  const where = channelWords(item.channel);
  const follow = itemFollowUps(item);
  const nEv = ev?.evidence?.length ?? 0;

  const opening = [
    `I read ${name}'s ${item.channel === "mail" ? "email" : "message"} in ${where}${nEv > 1 ? ` and ${nEv - 1} related source${nEv > 2 ? "s" : ""}` : ""}.`,
    r.isReply ? (r.text ? "I wrote a reply on the sheet. Change it there, or tell me what to change." : drafting.state === "preparing" ? "I'm writing a reply now." : drafting.state === "failed" ? "I couldn't write a reply this time. Write it on the sheet, or tell me what to say." : "") : "",
  ].filter(Boolean).join(" ");

  const say = async (line: string) => {
    setSaid((s) => [...s, { who: "you", text: line }]);
    setBusy(true);
    try {
      const out = await replyFromLine(item.item_id, line);
      const written = out.decision?.text ?? "";
      if (written) r.edit(written);
      setSaid((s) => [...s, { who: "assist", text: written ? "Rewrote the reply on the sheet from what you said." : "I couldn't rewrite it from that. Try saying it another way." }]);
    } catch (e) {
      setSaid((s) => [...s, { who: "assist", text: plainError(e) }]);
    } finally {
      setBusy(false);
    }
  };
  const pick = (i: number) => {
    setPicked(i);
    if (choices[i]?.reply) r.edit(choices[i].reply);
  };
  const prepareJob = async (f: FollowUp) => {
    setBusy(true);
    try {
      const p = await prepareAutopilotJob(item.item_id, Number(f.id.split(":")[1]));
      setPrepared((m) => ({ ...m, [f.id]: p.prepared_id }));
    } catch (e) {
      setSaid((s) => [...s, { who: "assist", text: `I couldn't prepare that: ${plainError(e)}` }]);
    } finally {
      setBusy(false);
    }
  };

  const offers = (
    <>
      {follow.map((f) => {
        if (f.id === "reply") {
          if (!r.text.trim() || readOnly) return null;
          return (
            <Offer key={f.id} question={`Send this reply to ${name} in ${where}?`}>
              <p className="text-[13px] text-[var(--w-ink-3)]">It goes from your account, in the same {item.channel === "mail" ? "thread" : "chat"}, exactly as on the sheet.</p>
              {r.error && <p className="text-[13px] text-[var(--late)]">{r.error}</p>}
              <div className="flex flex-wrap gap-2">
                <button type="button" className="btn btn-primary" disabled={!!r.busy} onClick={() => void r.send()}>{r.token ? "Send it now" : "Check it and send"}</button>
                <button type="button" className="btn" disabled={!!r.busy} onClick={() => { void r.later(); setOutcome("Moved to tomorrow."); }}>Tomorrow</button>
              </div>
              {r.token && <p className="text-[13px] text-[var(--w-ink-2)]">The server checked it. Press Send it now to send.</p>}
            </Offer>
          );
        }
        if (f.id.startsWith("prepared:")) return <Offer key={f.id} question={`${f.label}?`}><ul><PreparedChange id={f.id.slice(9)} load /></ul></Offer>;
        const job = (item.jobs ?? []).find((j) => `job:${j.index}` === f.id);
        return (
          <Offer key={f.id} question={`${f.label}?`}>
            {prepared[f.id] ? <ul><PreparedChange id={prepared[f.id]} load /></ul> : (
              <>
                {job && <FieldsShown fields={{ ...(job.target ?? {}), ...(job.change ?? {}) }} />}
                {!readOnly && <button type="button" className="btn btn-primary" disabled={busy} onClick={() => void prepareJob(f)}>Prepare it for my confirm</button>}
              </>
            )}
          </Offer>
        );
      })}
      {!readOnly && !r.isReply && (
        <Offer question="Is this done?">
          <div className="flex flex-wrap gap-2">
            <button type="button" className="btn btn-primary" disabled={!!r.busy} onClick={() => { void r.done(); setOutcome("Marked done."); }}>Mark it done</button>
            <button type="button" className="btn" disabled={!!r.busy} onClick={() => { void r.later(); setOutcome("Moved to tomorrow."); }}>Tomorrow</button>
          </div>
        </Offer>
      )}
      {r.isReply && !readOnly && (
        <p className="text-[13px] text-[var(--w-ink-3)]">
          No reply needed? <button type="button" className="font-medium text-[var(--w-accent)] hover:underline" onClick={() => { void r.done(); setOutcome("Marked done."); }}>Mark it done</button>
        </p>
      )}
      {outcome && <p className="text-[13px] text-[var(--w-ink-2)]">{outcome}</p>}
    </>
  );

  return (
    <>
      <Sheet meta={meta} words={words} fallback={who ? `${who} in ${where}` : "A message"}>
        <Choices choices={choices} words={words} picked={picked} onPick={pick} readOnly={readOnly} />
        {item.message && (
          <section className="space-y-2">
            <h2 className="text-[13px] font-semibold text-[var(--w-ink)]">What {name} wrote</h2>
            <Message text={item.message} />
          </section>
        )}
        {r.isReply && (drafting.state === "preparing" && !r.text
          ? <p className="text-[14px] text-[var(--w-ink-3)]">Writing the reply. It appears here when it&apos;s ready.</p>
          : <Paper label={`Your reply to ${name}`} value={r.text} onChange={r.edit} readOnly={readOnly} placeholder={`Write to ${name} here, or tell Assist what to say.`} />)}
        <Sources ev={ev} />
        {mail && !readOnly && <AddToProject handle={mail.handle} subject={mail.subject} />}
      </Sheet>
      <Thread said={[{ who: "assist", text: opening }, ...said]} offers={offers} onSay={(t) => void say(t)} busy={busy} readOnly={readOnly}
        hint={`Tell Assist what to change, e.g. "shorter, and say we'll decide by Friday"`} />
    </>
  );
}

// ---- a job Assist ran ------------------------------------------------------------------------------

function JobDesk({ job, words, meta, onJob, onOpen }: { job: AssistJob; words: DisplayText | undefined; meta: string; onJob: (j: AssistJob) => void; onOpen: (k: string) => void }) {
  const readOnly = Boolean(useViewingAs());
  const open = openPieces(job);
  const steps = job.pieces;
  const [pn, setPn] = useState<number>(open[0]?.n ?? steps[0]?.n ?? 1);
  const piece: AssistPiece | undefined = steps.find((p) => p.n === pn) ?? steps[0];
  const choices = piece ? pieceChoices(piece) : [];
  const original = piece ? piece.edited_text || piece.reply || ((piece.proposals[0]?.arguments.change as { body?: string } | undefined)?.body ?? "") : "";
  const [text, setText] = useState(original);
  const [picked, setPicked] = useState<number | null>(null);
  const [said, setSaid] = useState<Said[]>([]);
  const [busy, setBusy] = useState(false);
  const [prepared, setPrepared] = useState<Record<string, string>>({});
  useEffect(() => { setText(original); setPicked(null); /* eslint-disable-next-line react-hooks/exhaustive-deps */ }, [job.job_id, pn]);
  const ev = useEvidence(`${job.job_id}:${pn}`, { jobId: job.job_id, n: pn });
  const src = (ev?.evidence ?? []).find((e) => e.who);
  const mail = firstMail(ev);
  const follow = piece ? pieceFollowUps(piece, src?.system?.toLowerCase() === "teams" ? "teams" : null, text) : [];
  const running = job.status === "running" || job.status === "queued";

  const opening = running
    ? `I'm working on this now. ${job.progress ? firstSentence(job.progress) : ""}`
    : [
        `I read ${(ev?.evidence?.length ?? 0) || "the"} source${(ev?.evidence?.length ?? 0) === 1 ? "" : "s"}${src?.who ? `, starting with ${first(formatPersonName(src.who))}'s ${src.system || ""} message` : ""}.`,
        steps.length > 1 ? `There are ${steps.length} steps; ${open.length ? `${open.length} need${open.length === 1 ? "s" : ""} you` : "all are settled"}.` : "",
        choices.length ? "Pick an answer on the sheet and I'll write it up." : "",
      ].filter(Boolean).join(" ");

  const say = async (line: string) => {
    if (!piece) return;
    setSaid((s) => [...s, { who: "you", text: line }]);
    setBusy(true);
    try {
      const j = await requestAssistJob(`${jobTitle(job.text, job)}. Change "${piece.title}": ${line}`, job.from_item ?? null);
      setSaid((s) => [...s, { who: "assist", text: "On it. The new version opens in your queue when it's ready." }]);
      onOpen(`job:${j.job_id}`);
    } catch (e) {
      setSaid((s) => [...s, { who: "assist", text: plainError(e) }]);
    } finally {
      setBusy(false);
    }
  };
  const decide = async (approve: boolean) => {
    if (!piece) return;
    setBusy(true);
    try {
      const edited = text.trim() !== original.trim();
      const j = await decideAssistPiece(job.job_id, piece.n, !approve ? { decision: "dismissed" } : edited ? { decision: "edited", text } : { decision: "approved" });
      onJob(j);
      invalidateAssistCaches();
      setSaid((s) => [...s, { who: "assist", text: approve ? "Saved your answer." : "Set aside." }]);
    } catch (e) {
      setSaid((s) => [...s, { who: "assist", text: plainError(e) }]);
    } finally {
      setBusy(false);
    }
  };
  const prepare = async (f: FollowUp) => {
    if (!piece) return;
    setBusy(true);
    try {
      if (!piece.decision) await decide(true);
      const p = await prepareAssistChange(job.job_id, piece.n, Number(f.id.split(":")[1] ?? 0));
      setPrepared((m) => ({ ...m, [f.id]: p.prepared_id }));
    } catch (e) {
      setSaid((s) => [...s, { who: "assist", text: `I couldn't prepare that: ${plainError(e)}` }]);
    } finally {
      setBusy(false);
    }
  };

  const did = [...(job.checklist ?? []).map((c) => c.text), ...(job.plan_reads ?? [])].filter(Boolean).slice(0, 8);
  const offers = piece && !running && !readOnly ? (
    <>
      {follow.filter((f) => f.path === "wired").map((f) => (
        <Offer key={f.id} question={`${f.label}?`}>
          {prepared[f.id] ? <ul><PreparedChange id={prepared[f.id]} load /></ul> : (
            <>
              <FieldsShown fields={{ ...(piece.proposals[Number(f.id.split(":")[1] ?? 0)]?.arguments.target ?? {}), ...(piece.proposals[Number(f.id.split(":")[1] ?? 0)]?.arguments.change ?? {}) }} />
              <button type="button" className="btn btn-primary" disabled={busy} onClick={() => void prepare(f)}>Prepare it for my confirm</button>
            </>
          )}
        </Offer>
      ))}
      {!piece.decision && (choices.length === 0 || picked !== null) && (
        <Offer question={follow.some((f) => f.path === "wired") ? "Or just keep this answer?" : `Keep this answer${src?.who ? ` and send it to ${first(formatPersonName(src.who))}` : ""}?`}>
          <div className="flex flex-wrap gap-2">
            {follow.some((f) => f.path === "wired") ? (
              <button type="button" className="btn" disabled={busy} onClick={() => void decide(true)}>Keep the answer</button>
            ) : src?.who ? (
              <button type="button" className="btn btn-primary" disabled={busy || !text.trim()} onClick={() => void (async () => {
                await decide(true);
                await say(`Send ${formatPersonName(src.who!)} this in the same ${src.system || ""} conversation, word for word, for my confirm: ${text}`);
              })()}>Keep it and prepare the message</button>
            ) : (
              <button type="button" className="btn btn-primary" disabled={busy} onClick={() => void decide(true)}>Keep the answer</button>
            )}
            <button type="button" className="btn" disabled={busy} onClick={() => void decide(false)}>Not this</button>
          </div>
        </Offer>
      )}
    </>
  ) : null;

  return (
    <>
      <Sheet meta={meta} words={words} fallback={sentence(jobTitle(job.text, job)).replace(/\.$/, "")}>
        {steps.length > 1 && (
          <ol className="space-y-1 border-l-2 border-[var(--w-line)] pl-4">
            {steps.map((p, i) => (
              <li key={p.n}>
                <button type="button" onClick={() => setPn(p.n)} className={`text-left text-[14px] leading-6 ${p.n === pn ? "font-semibold text-[var(--w-ink)]" : "text-[var(--w-ink-2)] hover:text-[var(--w-ink)]"}`}>
                  <span className="text-[var(--w-ink-3)]">{i + 1}. </span>{sentence(p.title).replace(/\.$/, "")}
                  <span className="pl-2 text-[12px] font-normal text-[var(--w-ink-3)]">{p.decision ? "settled" : p.status === "prepared" ? "needs you" : p.status === "nothing" ? "nothing to do" : p.status}</span>
                </button>
              </li>
            ))}
          </ol>
        )}
        {running && <p className="text-[15px] leading-7 text-[var(--w-ink-2)]">{job.progress ? firstSentence(job.progress) : "Assist is working on this."}</p>}
        {piece && !running && (
          <>
            {piece.summary && <p className="text-[15px] leading-7 text-[var(--w-ink-2)]">{sentence(piece.summary)}</p>}
            <Choices choices={choices} words={pn === open[0]?.n ? words : undefined} picked={picked} readOnly={readOnly}
              onPick={(i) => { setPicked(i); if (choices[i].reply) setText(choices[i].reply); }} />
            {(text || !choices.length) && (
              <Paper label={src?.who ? `Your answer to ${first(formatPersonName(src.who))}` : "The draft"} value={text} onChange={setText} readOnly={readOnly}
                placeholder={choices.length ? "Pick an answer above." : "Nothing written for this step."} />
            )}
            {piece.todos.length > 0 && (
              <section className="space-y-1">
                <h2 className="text-[13px] font-semibold text-[var(--w-ink)]">To do by hand</h2>
                <ul className="list-disc space-y-1 pl-5 text-[14px] leading-6 text-[var(--w-ink-2)]">
                  {piece.todos.map((t, i) => <li key={i}>{[t.what, t.record, t.system ? `in ${systemWords(t.system)}` : ""].filter(Boolean).join(" ")}</li>)}
                </ul>
              </section>
            )}
          </>
        )}
        {!running && job.status === "finished" && open.length === 0 && job.summary && (
          <section className="space-y-2">
            <h2 className="text-[13px] font-semibold text-[var(--w-ink)]">What Assist found</h2>
            <p className="whitespace-pre-line text-[15px] leading-7 text-[var(--w-ink)]">{job.summary}</p>
          </section>
        )}
        <Sources ev={ev} />
        {mail && !readOnly && <AddToProject handle={mail.handle} subject={mail.subject} />}
      </Sheet>
      <Thread said={[{ who: "assist", text: opening }, ...said]} did={did} offers={offers} onSay={(t) => void say(t)} busy={busy} readOnly={readOnly}
        hint={`Tell Assist what to change, e.g. "use the shared key for now"`} />
    </>
  );
}
