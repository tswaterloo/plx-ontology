"use client";

// One item opened full width: its status in a sentence, the choices A, B, C, D and Other, the
// draft you can steer, why Assist suggests it with the sources that open, and the follow-up
// writes. Every write goes through its existing route: shown exactly first, prepared, then
// confirmed by the person on the server's own preview. Nothing is sent or written from a read,
// and nothing at all while viewing as someone else.
import Link from "next/link";
import { Fragment, createContext, useContext, useEffect, useMemo, useState } from "react";
import { CardEvidencePanel } from "@/components/card-evidence";
import { PreparedChange } from "@/components/prepared-change";
import { AddToProject } from "@/components/projects/add-to-project";
import { ActionDialog } from "@/components/card-actions";
import {
  changeQuote,
  decideAssistPiece,
  finishQuote,
  getCardEvidence,
  getPieceEvidence,
  invalidateAssistCaches,
  prepareAssistChange,
  prepareAutopilotJob,
  replyFromLine,
  requestAssistJob,
  type AssistJob,
  type AssistPiece,
  type CardEvidence,
  type PreparedItem,
  type QuoteChange,
  type QuoteFinished,
  type QuoteView,
} from "@/lib/api";
import { plainError } from "@/lib/errors";
import { formatPersonName, safeHref } from "@/lib/format";
import type { CardActionOffer, ProactiveSuggestion } from "@/lib/types";
import { useViewingAs } from "@/components/view-as";
import { jobTitle } from "@/app/_core/data";
import { useDraftOnOpen } from "@/app/_core/draft-on-open";
import { useItem } from "@/app/_core/run";
import {
  channelWords,
  dayWords,
  firstSentence,
  itemChoices,
  itemNoticed,
  itemFollowUps,
  openPieces,
  pieceChoices,
  pieceFollowUps,
  sentence,
  type Choice,
  type FollowUp,
} from "./model";

const H2 = "text-[16px] font-semibold text-[var(--w-ink)]";
const SHEET = "rounded-[8px] border border-[var(--w-line)] bg-[var(--w-canvas)]";
const FIELD = "rounded-[6px] border border-[var(--w-line-2)] bg-[var(--w-canvas)] px-3 py-2 text-[14px] leading-6 text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]";

function letter(i: number) {
  return String.fromCharCode(65 + i);
}

/** Inside the workspace the reader column supplies the heading (the written title and why) and
 * there is no "back": the rail is always there. */
export const InWorkspace = createContext<{ title?: string; why?: string; meta?: string } | null>(null);

export function Back({ onBack }: { onBack: () => void }) {
  if (useContext(InWorkspace)) return null;
  return (
    <button type="button" onClick={onBack} className="text-[13px] font-medium text-[var(--w-accent)] hover:underline" data-testid="wp-back">
      Back to your work
    </button>
  );
}

/** The question itself: the last sentence of the note that ends in a question mark. */
function asked(note: string | null): string {
  const parts = (note ?? "").replace(/\s+/g, " ").trim().split(/(?<=[.!?])\s+/);
  return [...parts].reverse().find((x) => x.endsWith("?")) ?? "";
}

/** A, B, C, D plus Other, as one radio list. Choosing fills the draft; nothing is sent. */
function Choices({ question, choices, chosen, onChoose, onOther, readOnly }: {
  question: string | null;
  choices: Choice[];
  chosen: number | null;
  onChoose: (i: number) => void;
  onOther: (text: string) => void;
  readOnly: boolean;
}) {
  const [other, setOther] = useState("");
  if (!choices.length) return null;
  return (
    <section aria-labelledby="wp-choices" className="space-y-3" data-testid="wp-choices">
      <h2 id="wp-choices" className={H2}>{asked(question) || "What do you want to do?"}</h2>
      {question && question.trim() !== asked(question) && (
        <details className="max-w-[80ch] text-[14px] leading-6 text-[var(--w-ink-2)]">
          <summary className="cursor-pointer text-[13px] font-medium text-[var(--w-accent)]">Read Assist&apos;s full note</summary>
          <p className="pt-1.5">{sentence(question)}</p>
        </details>
      )}
      <div role="radiogroup" aria-labelledby="wp-choices" className={`${SHEET} divide-y divide-[var(--w-line)]`}>
        {choices.map((c, i) => (
          <label key={`${i}:${c.label}`} className={`flex cursor-pointer items-start gap-4 px-5 py-3.5 transition-colors hover:bg-[var(--w-hover)] ${chosen === i ? "bg-[var(--w-accent-tint)]" : ""}`} data-testid="wp-choice">
            <input type="radio" name="wp-choice" className="mt-1 size-4 accent-[var(--w-accent)]" checked={chosen === i} onChange={() => onChoose(i)} disabled={readOnly} />
            <span className="w-5 shrink-0 pt-px text-[14px] font-semibold text-[var(--w-ink-2)]">{letter(i)}</span>
            <span className="min-w-0 flex-1 space-y-0.5">
              <span className="block text-[14px] font-medium leading-5 text-[var(--w-ink)]">
                {sentence(c.label)}
                {c.recommended ? <span className="font-normal text-[var(--w-ink-2)]"> Assist recommends this one.</span> : null}
              </span>
              {c.why && <span className="block text-[13px] leading-5 text-[var(--w-ink-2)]">{sentence(c.why)}</span>}
              {c.risk && <span className="block text-[13px] leading-5 text-[var(--w-ink-2)]">Risk: {sentence(c.risk)}</span>}
            </span>
          </label>
        ))}
        <div className="flex items-center gap-4 px-5 py-3">
          <span className="ml-8 w-5 shrink-0 text-[14px] font-semibold text-[var(--w-ink-2)]">{letter(choices.length)}</span>
          <label className="sr-only" htmlFor="wp-other">Other: say what you want instead</label>
          <input id="wp-other" value={other} onChange={(e) => setOther(e.target.value)} disabled={readOnly}
            placeholder="Other: say what you want instead" className="min-w-0 flex-1 bg-transparent text-[14px] text-[var(--w-ink)] outline-none placeholder:text-[var(--w-ink-3)]" />
          <button type="button" className="btn" disabled={readOnly || !other.trim()} onClick={() => { onOther(other.trim()); setOther(""); }}>
            Draft from my words
          </button>
        </div>
      </div>
    </section>
  );
}

/** The draft, editable in place, and one line to tell Assist what to change. */
function Draft({ title, text, onText, steerLabel, onSteer, steering, note, readOnly, placeholder, children }: {
  title: string;
  /** What to say while there is no text yet (a choice fills it). */
  placeholder?: string;
  text: string;
  onText: (t: string) => void;
  steerLabel: string;
  onSteer: ((line: string) => void) | null;
  steering: boolean;
  note: string | null;
  readOnly: boolean;
  children?: React.ReactNode;
}) {
  const [line, setLine] = useState("");
  return (
    <section aria-labelledby="wp-draft" className="space-y-2.5" data-testid="wp-draft">
      <h2 id="wp-draft" className={H2}>{title}</h2>
      {children}
      {!text.trim() && placeholder ? (
        <p className="rounded-[6px] border border-dashed border-[var(--w-line-2)] px-4 py-6 text-[14px] text-[var(--w-ink-3)]" data-testid="wp-draft-empty">{placeholder}</p>
      ) : (
      <textarea value={text} onChange={(e) => onText(e.target.value)} readOnly={readOnly} rows={Math.min(16, Math.max(3, Math.ceil(text.length / 140) + text.split("\n").length))}
        className={`${FIELD} w-full font-[inherit]`} aria-label="Draft text" data-testid="wp-draft-text" />
      )}
      {onSteer && (
        <div className="flex items-center gap-3">
          <label className="sr-only" htmlFor="wp-steer">{steerLabel}</label>
          <input id="wp-steer" value={line} onChange={(e) => setLine(e.target.value)} placeholder={steerLabel} disabled={readOnly || steering}
            className={`${FIELD} h-9 w-full py-0`} onKeyDown={(e) => { if (e.key === "Enter" && line.trim()) { onSteer(line.trim()); setLine(""); } }} data-testid="wp-steer" />
          <button type="button" className="btn shrink-0" disabled={readOnly || steering || !line.trim()} onClick={() => { onSteer(line.trim()); setLine(""); }}>
            {steering ? "Rewriting" : "Rewrite the draft"}
          </button>
        </div>
      )}
      {note && <p className="text-[13px] text-[var(--w-ink-2)]" role="status">{note}</p>}
    </section>
  );
}

/** Why Assist suggests it: the reasoning in prose, the facts, then each source that opens. */
function Why({ lead, facts, evidence, read, unread }: { lead: string; facts: string[]; evidence: { itemId: string; piece?: { jobId: string; n: number } }; read?: string; unread?: string }) {
  return (
    <section aria-labelledby="wp-why" className="space-y-3" data-testid="wp-why">
      <h2 id="wp-why" className={H2}>Why Assist suggests this</h2>
      {lead && <p className="max-w-[80ch] text-[14px] leading-6 text-[var(--w-ink-2)]">{lead}</p>}
      {read && <p className="max-w-[80ch] text-[14px] leading-6 text-[var(--w-ink-2)]"><span className="font-medium text-[var(--w-ink)]">What it read. </span>{read}</p>}
      {unread && <p className="max-w-[80ch] text-[14px] leading-6 text-[var(--w-ink-2)]"><span className="font-medium text-[var(--w-ink)]">What it could not find. </span>{unread}</p>}
      {facts.length > 0 && (
        <ul className="max-w-[80ch] list-disc space-y-1 pl-5 text-[14px] leading-6 text-[var(--w-ink-2)]">
          {facts.map((f, i) => <li key={i}>{sentence(f)}</li>)}
        </ul>
      )}
      <div>
        <h3 className="mb-2 text-[14px] font-medium text-[var(--w-ink)]">Where it comes from</h3>
        <CardEvidencePanel itemId={evidence.itemId} piece={evidence.piece} />
      </div>
    </section>
  );
}

/** The follow-ups: each says what it writes; one opens at a time with exactly what it will write. */
function FollowUps({ items, open, onOpen, readOnly, empty, children }: {
  items: FollowUp[];
  empty?: string;
  open: string | null;
  onOpen: (id: string | null) => void;
  readOnly: boolean;
  children: (f: FollowUp) => React.ReactNode;
}) {
  return (
    <section aria-labelledby="wp-next" className="space-y-2.5" data-testid="wp-next">
      <h2 id="wp-next" className={H2}>Then: what Assist can do next</h2>
      {readOnly && <p className="text-[13px] text-[var(--w-ink-2)]">Read only while you view as someone else: nothing can be prepared, sent or written.</p>}
      {items.length === 0 ? (
        <p className="text-[14px] text-[var(--w-ink-2)]">{empty ?? "Nothing here needs a message or a system change. Mark it done in Assist when it is."}</p>
      ) : (
        <ul className={`${SHEET} divide-y divide-[var(--w-line)]`}>
          {items.map((f) => (
            <li key={f.id} className="px-5 py-3.5" data-testid="wp-followup">
              <div className="flex items-start gap-4">
                <div className="min-w-0 flex-1">
                  <p className="text-[14px] font-medium leading-5 text-[var(--w-ink)]">{f.label}</p>
                  <p className="mt-0.5 text-[13px] leading-5 text-[var(--w-ink-2)]">
                    {f.path === "wired" ? "You see exactly what it writes, then confirm." : <>Prepared, not yet connected. {f.why}</>}
                  </p>
                </div>
                {f.path === "wired" && !readOnly && (
                  <button type="button" className="btn shrink-0" onClick={() => onOpen(open === f.id ? null : f.id)} aria-expanded={open === f.id}>
                    {open === f.id ? "Close" : "Review"}
                  </button>
                )}
              </div>
              {open === f.id && <div className="mt-3 border-t border-[var(--w-line)] pt-3">{children(f)}</div>}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

/** Exactly what a message will carry, as the person will send it. */
export function MessageShown({ channel, to, cc, subject, body }: { channel: string; to: string[]; cc?: string[]; subject?: string | null; body: string }) {
  return (
    <dl className="grid grid-cols-[96px_1fr] gap-x-4 gap-y-1.5 text-[14px] leading-6" data-testid="wp-will-write">
      <dt className="text-[var(--w-ink-3)]">Where</dt><dd className="text-[var(--w-ink)]">{channel}</dd>
      <dt className="text-[var(--w-ink-3)]">To</dt><dd className="text-[var(--w-ink)]">{to.length ? to.join(", ") : "The conversation it answers"}</dd>
      {cc && cc.length > 0 && (<><dt className="text-[var(--w-ink-3)]">Cc</dt><dd className="text-[var(--w-ink)]">{cc.join(", ")}</dd></>)}
      {subject ? (<><dt className="text-[var(--w-ink-3)]">Subject</dt><dd className="text-[var(--w-ink)]">{subject}</dd></>) : null}
      <dt className="text-[var(--w-ink-3)]">Text</dt><dd className="whitespace-pre-wrap text-[var(--w-ink)]">{body || "(empty: write or choose a draft first)"}</dd>
    </dl>
  );
}

/** Every field a system change sends, as the proposal holds it (the server's preview follows). */
export function FieldsShown({ fields }: { fields: Record<string, unknown> }) {
  const rows = Object.entries(fields).filter(([, v]) => v !== null && v !== undefined && v !== "");
  return (
    <dl className="grid grid-cols-[160px_1fr] gap-x-4 gap-y-1 text-[14px]" data-testid="wp-will-write">
      {rows.map(([k, v]) => (
        <Fragment key={k}>
          <dt className="text-[var(--w-ink-3)]">{k.replace(/_/g, " ")}</dt>
          <dd className="whitespace-pre-wrap text-[var(--w-ink)]">{typeof v === "string" ? v : JSON.stringify(v)}</dd>
        </Fragment>
      ))}
    </dl>
  );
}

function Status({ h1, meta, children }: { h1: string; meta: string; children?: React.ReactNode }) {
  const ws = useContext(InWorkspace);
  const title = ws?.title || h1;
  return (
    <header className="space-y-2">
      {ws?.meta && <p className="text-[13px] text-[var(--w-ink-3)]">{ws.meta}</p>}
      <h1 className="max-w-[72ch] text-[24px] font-semibold leading-8 tracking-[-0.01em] text-[var(--w-ink)] [text-wrap:balance]" data-testid="wp-status">{title}</h1>
      {ws?.why && <p className="max-w-[72ch] text-[16px] leading-7 text-[var(--w-ink-2)]">{ws.why}</p>}
      {meta && !ws?.meta && <p className="text-[13px] text-[var(--w-ink-3)]">{meta}</p>}
      {children}
    </header>
  );
}

export function useEvidence(itemId: string, piece?: { jobId: string; n: number }): CardEvidence | null {
  const [got, setGot] = useState<CardEvidence | null>(null);
  const key = piece ? `${piece.jobId}:${piece.n}` : itemId;
  useEffect(() => {
    const ctl = new AbortController();
    setGot(null);
    (piece ? getPieceEvidence(piece.jobId, piece.n, ctl.signal) : getCardEvidence(itemId, ctl.signal)).then((e) => !ctl.signal.aborted && setGot(e), () => undefined);
    return () => ctl.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);
  return got;
}

/** The first email among the sources: the one an "Add to project" links. */
export function firstMail(ev: CardEvidence | null): { handle: string; subject: string } | null {
  const e = (ev?.evidence ?? []).find((x) => (x.handle ?? "").startsWith("graph-mail://"));
  return e ? { handle: e.handle, subject: e.title ?? "" } : null;
}

// ---- A job Assist ran: its open pieces ----------------------------------------------------

export function JobOpened({ job, fromChannel, onBack, onOpen, onJob }: {
  job: AssistJob;
  fromChannel: string | null;
  onBack: () => void;
  onOpen: (key: string) => void;
  onJob: (j: AssistJob) => void;
}) {
  const viewing = useViewingAs();
  const readOnly = Boolean(viewing);
  const open = openPieces(job);
  const pieces = open.length ? open : job.pieces;
  const [pn, setPn] = useState(pieces[0]?.n ?? 1);
  const piece: AssistPiece | undefined = pieces.find((p) => p.n === pn) ?? pieces[0];
  const choices = piece ? pieceChoices(piece) : [];
  const proposalBody = (piece?.proposals[0]?.arguments.change as { body?: string } | undefined)?.body ?? "";
  const original = piece ? piece.edited_text || piece.reply || proposalBody || "" : "";
  const [text, setText] = useState(original);
  const [chosen, setChosen] = useState<number | null>(null);
  const [next, setNext] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [prepared, setPrepared] = useState<Record<string, string>>({});
  useEffect(() => {
    setText(original);
    setChosen(null);
    setNext(null);
    setNote(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [job.job_id, pn]);
  const ev = useEvidence(`${job.job_id}:${pn}`, { jobId: job.job_id, n: pn });
  const mail = firstMail(ev);
  if (!piece) {
    return (
      <div className="space-y-6">
        <Back onBack={onBack} />
        <Status h1={firstSentence(job.summary) || sentence(jobTitle(job.text, job))} meta={job.status === "running" || job.status === "queued" ? "Assist is working on this now." : ""} />
        {job.progress && <p className="text-[14px] text-[var(--w-ink-2)]">{sentence(job.progress)}</p>}
      </div>
    );
  }
  const follow = pieceFollowUps(piece, fromChannel, text);
  const steer = async (line: string) => {
    setBusy(true);
    setNote(null);
    try {
      const j = await requestAssistJob(`${jobTitle(job.text, job)}. Change the draft "${piece.title}": ${line}`, job.from_item ?? null);
      setNote("Assist is writing a new version from your words. It opens here when it is ready.");
      onOpen(`job:${j.job_id}`);
    } catch (e) {
      setNote(`Could not start the rewrite: ${plainError(e)}`);
    } finally {
      setBusy(false);
    }
  };
  const prepare = async (f: FollowUp) => {
    const idx = Number(f.id.split(":")[1] ?? 0);
    setBusy(true);
    setNote(null);
    try {
      const edited = text.trim() !== original.trim();
      const j = await decideAssistPiece(job.job_id, piece.n, edited ? { decision: "edited", text } : { decision: "approved" });
      onJob(j);
      const p = await prepareAssistChange(job.job_id, piece.n, idx);
      setPrepared((m) => ({ ...m, [f.id]: p.prepared_id }));
    } catch (e) {
      setNote(`Could not prepare it: ${plainError(e)}`);
    } finally {
      setBusy(false);
    }
  };
  const meta = [`Assist ran this ${dayWords(job.requested_at)}`, pieces.length > 1 ? `part ${pieces.indexOf(piece) + 1} of ${pieces.length}` : ""].filter(Boolean).join(", ");
  return (
    <div className="space-y-8" data-testid="wp-opened">
      <Back onBack={onBack} />
      <Status h1={firstSentence(job.summary) || sentence(piece.title)} meta={meta}>
        {pieces.length > 1 && (
          <nav aria-label="Parts" className="flex flex-wrap gap-x-5 gap-y-1 pt-1 text-[14px]">
            {pieces.map((p) => (
              <button key={p.n} type="button" onClick={() => setPn(p.n)} aria-current={p.n === piece.n ? "true" : undefined}
                className={p.n === piece.n ? "font-medium text-[var(--w-ink)] underline decoration-[var(--w-accent)] decoration-2 underline-offset-[6px]" : "text-[var(--w-ink-2)] hover:text-[var(--w-ink)]"}>
                {sentence(p.title).replace(/\.$/, "")}
              </button>
            ))}
          </nav>
        )}
        {piece.summary && <p className="max-w-[80ch] pt-2 text-[16px] leading-7 text-[var(--w-ink-2)]" data-testid="wp-part-status">{sentence(piece.summary)}</p>}
      </Status>
      <Choices question={piece.ask?.question ?? null} choices={choices} chosen={chosen} readOnly={readOnly}
        onChoose={(i) => { setChosen(i); if (choices[i].reply) setText(choices[i].reply); setNext(follow[0]?.id ?? null); }}
        onOther={(t) => void steer(`My answer: ${t}`)} />
      <Draft title={choices.length ? "The draft for your choice" : "The draft"} text={text} onText={setText} readOnly={readOnly}
        placeholder={choices.length ? `Choose ${choices.map((_, i) => letter(i)).join(" or ")} above and its draft appears here.` : undefined}
        steerLabel="Tell Assist what to change, for example: shorter, and copy Vince" onSteer={(l) => void steer(l)} steering={busy} note={note} />
      <Why lead={sentence(piece.why)} facts={[]} read={sentence(job.found)} unread={sentence(job.not_found)} evidence={{ itemId: `${job.job_id}:${piece.n}`, piece: { jobId: job.job_id, n: piece.n } }} />
      {mail && !readOnly && <AddToProject handle={mail.handle} subject={mail.subject} />}
      <FollowUps items={follow} open={next} onOpen={setNext} readOnly={readOnly}
        empty={choices.length ? "Choose an answer above; what can be sent or written follows from it." : "Assist prepared no message and no system change for this part."}>
        {(f) => {
          const p = piece.proposals[Number(f.id.split(":")[1] ?? 0)];
          const ch = (p?.arguments.change ?? {}) as { to?: string[]; cc?: string[]; subject?: string; body?: string };
          const sys = (p?.arguments.system ?? "").toLowerCase();
          if (prepared[f.id]) return <ul><PreparedChange id={prepared[f.id]} load /></ul>;
          return (
            <div className="space-y-3">
              <p className="text-[13px] text-[var(--w-ink-2)]">This is what it will write. Preparing it reads the system again as you; you confirm on the server's own preview.</p>
              {sys === "mail" || sys === "teams" ? (
                <MessageShown channel={channelWords(sys)} to={ch.to ?? []} cc={ch.cc} subject={ch.subject} body={text} />
              ) : (
                <FieldsShown fields={{ ...(p?.arguments.target ?? {}), ...(p?.arguments.change ?? {}) }} />
              )}
              <button type="button" className="btn btn-primary" disabled={busy} onClick={() => void prepare(f)}>Prepare it for my confirm</button>
            </div>
          );
        }}
      </FollowUps>
    </div>
  );
}

/** The message as it came, its first lines shown and the rest one click away. */
/** A link as people say it: the site it is on, not the address. */
function siteName(url: string): string {
  try {
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return "a link";
  }
}

export function Message({ text }: { text: string }) {
  const lines = text.split("\n");
  const [all, setAll] = useState(lines.length <= 4 && text.length <= 600);
  const shown = all ? text : lines.slice(0, 2).join("\n");
  return (
    <div className="max-w-[80ch] space-y-1">
      <blockquote className="border-l-2 border-[var(--w-line-2)] pl-4 text-[15px] leading-7 whitespace-pre-wrap text-[var(--w-ink-2)]">
        {shown.replace(/<(https?:\/\/[^>\s]+)>/g, "$1").split(/(https?:\/\/[^\s<>]+)/g).map((t, i) => /^https?:\/\//.test(t)
          ? <a key={i} href={safeHref(t) ?? "#"} target="_blank" rel="noopener noreferrer" className="text-[var(--w-accent)] hover:underline">{siteName(t)}</a>
          : <Fragment key={i}>{t}</Fragment>)}
      </blockquote>
      {!all && <button type="button" className="pl-4 text-[13px] font-medium text-[var(--w-accent)] hover:underline" onClick={() => setAll(true)}>Show the whole message</button>}
    </div>
  );
}

// ---- A card on the person's list (a message, a to-do, a matter) ---------------------------

export function ItemOpened({ item, onBack, onGone }: { item: PreparedItem; onBack: () => void; onGone: () => void }) {
  const viewing = useViewingAs();
  const readOnly = Boolean(viewing);
  const r = useItem(item, () => undefined, () => onGone());
  const drafting = useDraftOnOpen(item);
  const { question, choices } = itemChoices(item);
  const [chosen, setChosen] = useState<number | null>(null);
  const [next, setNext] = useState<string | null>(null);
  const [steering, setSteering] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const [prepared, setPrepared] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const ev = useEvidence(item.item_id);
  const mail = firstMail(ev);
  const follow = itemFollowUps(item);
  const who = formatPersonName(item.message_from || item.sender);
  const steer = async (line: string) => {
    setSteering(true);
    setNote(null);
    try {
      const out = await replyFromLine(item.item_id, line);
      const written = out.decision?.text ?? "";
      invalidateAssistCaches();
      if (written) {
        r.edit(written);
        setNote("Rewritten from your words. Check it before you send.");
      } else {
        setNote("Assist is rewriting the draft from your words; it shows here when it is ready.");
      }
    } catch (e) {
      setNote(`Could not rewrite it: ${plainError(e)}`);
    } finally {
      setSteering(false);
    }
  };
  const prepareJob = async (f: FollowUp) => {
    setBusy(true);
    try {
      const p = await prepareAutopilotJob(item.item_id, Number(f.id.split(":")[1]));
      setPrepared((m) => ({ ...m, [f.id]: p.prepared_id }));
    } catch (e) {
      setNote(`Could not prepare it: ${plainError(e)}`);
    } finally {
      setBusy(false);
    }
  };
  const hasDraft = r.isReply || r.text.trim().length > 0;
  const meta = [[who && `From ${who}`, item.channel !== "system" ? `in ${channelWords(item.channel)}` : ""].filter(Boolean).join(" "), dayWords(item.created_at)].filter(Boolean).join(", ");
  return (
    <div className="space-y-8" data-testid="wp-opened">
      <Back onBack={onBack} />
      <Status h1={itemNoticed(item)} meta={meta}>
        <div className="flex flex-wrap items-center gap-3 pt-1">
          <CardEvidencePanel itemId={item.item_id} open />
          {mail && !readOnly && <AddToProject handle={mail.handle} subject={mail.subject} />}
        </div>
      </Status>
      {item.message && <Message text={item.message} />}
      <Choices question={question} choices={choices} chosen={chosen} readOnly={readOnly}
        onChoose={(i) => {
          setChosen(i);
          const reply = choices[i].reply.trim();
          if (reply) r.edit(choices[i].reply);
          else void steer(`My answer: ${choices[i].label}`);
          setNext(follow[0]?.id ?? null);
        }}
        onOther={(t) => void steer(`My answer: ${t}`)} />
      {hasDraft ? (
        <Draft title={choices.length ? "The draft for your choice" : "The draft"} text={r.text} onText={r.edit} readOnly={readOnly}
          placeholder={choices.length ? `Choose ${choices.map((_, i) => letter(i)).join(" or ")} above and its draft appears here.` : undefined}
          steerLabel="Tell Assist what to change, for example: warmer, and ask for the ETA"
          onSteer={item.redo || item.kind === "your_call" || /^[0-9a-f]{24}$/.test(item.item_id) ? (l) => void steer(l) : null}
          steering={steering} note={note ?? (drafting.state === "preparing" ? `Writing the draft from the conversation (${drafting.elapsed} s).` : drafting.note)} />
      ) : drafting.state !== "idle" ? (
        <p className="text-[14px] text-[var(--w-ink-2)]" role="status">{drafting.state === "preparing" ? `Writing the draft from the conversation (${drafting.elapsed} s).` : drafting.note}</p>
      ) : null}
      {(item.todos ?? []).length > 0 && (
        <section className="space-y-2">
          <h2 className={H2}>Steps to do by hand</h2>
          <ul className="list-disc space-y-1 pl-5 text-[14px] leading-6 text-[var(--w-ink-2)]">
            {(item.todos ?? []).map((t, i) => <li key={i}>{sentence(`${t.what}${t.record ? ` (${t.record}, ${t.system})` : ""}`)}</li>)}
          </ul>
        </section>
      )}
      <Why lead={sentence(item.why) || ((item.body ?? "").trim() && !(item.facts ?? []).length ? "Assist wrote this reply from the message above and the conversation it belongs to." : "")} facts={item.facts ?? []} evidence={{ itemId: item.item_id }} />
      <FollowUps items={follow} open={next} onOpen={setNext} readOnly={readOnly}>
        {(f) => {
          if (f.id === "reply") {
            return (
              <div className="space-y-3">
                <p className="text-[13px] text-[var(--w-ink-2)]">This is exactly what goes out, from your own account. Nothing is sent until you press the button.</p>
                <MessageShown channel={channelWords(item.channel)} to={item.to.length ? item.to : who ? [`The ${channelWords(item.channel)} conversation with ${who}`] : []} cc={item.cc} subject={item.channel === "mail" ? item.subject : null} body={r.text} />
                {r.error && <p className="text-[13px] text-[var(--w-red)]" role="alert">{r.error}</p>}
                <button type="button" className="btn btn-primary" disabled={!!r.busy || !r.text.trim()} onClick={() => void r.send()} data-testid="wp-send">
                  {r.token ? "Confirm and send now" : `Send the reply in ${channelWords(item.channel)}`}
                </button>
                {r.token && <p className="text-[13px] text-[var(--w-ink-2)]">The server checked the reply. Press once more to send it.</p>}
              </div>
            );
          }
          if (f.id.startsWith("prepared:")) return <ul><PreparedChange id={f.id.slice(9)} load /></ul>;
          if (prepared[f.id]) return <ul><PreparedChange id={prepared[f.id]} load /></ul>;
          const j = (item.jobs ?? []).find((x) => `job:${x.index}` === f.id);
          return (
            <div className="space-y-3">
              <p className="text-[13px] text-[var(--w-ink-2)]">This is what it will write. Preparing it reads the system again as you; you confirm on the server&apos;s own preview.</p>
              <FieldsShown fields={{ ...(j?.target ?? {}), ...(j?.change ?? {}) }} />
              <button type="button" className="btn btn-primary" disabled={busy} onClick={() => void prepareJob(f)}>Prepare it for my confirm</button>
            </div>
          );
        }}
      </FollowUps>
    </div>
  );
}

// ---- A draft quote: steer it with the quote's own changes ---------------------------------

const money = (v: string | null | undefined, cur: string) => {
  if (v == null || v === "") return "not stated";
  const n = Number(v);
  if (!Number.isFinite(n)) return v;
  return `${cur} ${n.toLocaleString("en-CA", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
};

/** A customer's draft quotes: one product open at a time, the others one click away. */
export function QuoteGroupOpened({ group, onBack }: { group: QuoteView[]; onBack: () => void }) {
  const [at, setAt] = useState(group[0].draft.id);
  const cur = group.find((q) => q.draft.id === at) ?? group[0];
  const nav = group.length > 1 ? (
    <nav aria-label="Products" className="flex flex-wrap gap-x-5 gap-y-1 pt-1 text-[14px]">
      {group.map((q) => (
        <button key={q.draft.id} type="button" onClick={() => setAt(q.draft.id)} aria-current={q.draft.id === cur.draft.id ? "true" : undefined}
          className={q.draft.id === cur.draft.id ? "font-medium text-[var(--w-ink)] underline decoration-[var(--w-accent)] decoration-2 underline-offset-[6px]" : "text-[var(--w-ink-2)] hover:text-[var(--w-ink)]"}>
          {q.draft.product?.name || q.draft.id}
        </button>
      ))}
    </nav>
  ) : null;
  return <QuoteOpened key={cur.draft.id} initial={cur} onBack={onBack} nav={nav} />;
}

export function QuoteOpened({ initial, onBack, nav }: { initial: QuoteView; onBack: () => void; nav?: React.ReactNode }) {
  const viewing = useViewingAs();
  const readOnly = Boolean(viewing);
  const [q, setQ] = useState<QuoteView>(initial);
  const [said, setSaid] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [next, setNext] = useState<string | null>(null);
  const [margin, setMargin] = useState("");
  const [to, setTo] = useState(q.draft.customer?.email ?? "");
  const [done, setDone] = useState<QuoteFinished | null>(null);
  const [allWhy, setAllWhy] = useState(false);
  const d = q.draft;
  const f = q.figures;
  const cur = f.currency || "";
  const sel = f.options.find((o) => o.id === f.selected) ?? f.options[0];
  const tier = sel?.tiers[0];
  const variants = (d.evidence?.variants_available ?? []).filter((v) => v.item_code && !f.options.some((o) => o.item_code === v.item_code));
  const rates = [d.fx, ...(d.fx_other ?? [])].filter((x): x is NonNullable<typeof x> => Boolean(x && x.basis));

  const apply = async (changes: QuoteChange[]) => {
    setBusy(true);
    setErr(null);
    try {
      const got = await changeQuote(d.id, changes);
      const ch = (got.change ?? {}) as { said?: string[]; before?: { margin_pct?: string }; after?: { margin_pct?: string } };
      const moved = ch.before?.margin_pct !== ch.after?.margin_pct && ch.after?.margin_pct ? ` Margin ${ch.before?.margin_pct ?? "not stated"}% before, ${ch.after.margin_pct}% now.` : " The margin did not move.";
      setSaid(`${(ch.said ?? []).join(" ")}${moved}`.trim());
      setQ(got);
    } catch (e) {
      setErr(plainError(e));
    } finally {
      setBusy(false);
    }
  };
  const finish = async () => {
    setBusy(true);
    setErr(null);
    try {
      setDone(await finishQuote(d.id, to.trim() ? { to: [to.trim()] } : {}));
    } catch (e) {
      setErr(plainError(e));
    } finally {
      setBusy(false);
    }
  };
  const product = d.product?.name || "the product";
  const h1 = tier
    ? sentence(`${d.customer?.name}: ${tier.quantity} ${sel.unit} of ${product} at ${money(tier.price, cur)} per ${sel.unit} makes ${tier.margin_pct}% margin`)
    : sentence(`Quote for ${d.customer?.name}: ${product}`);
  const follow: FollowUp[] = [
    { id: "bc", label: `Create the quote in Business Central and draft the email to ${d.customer?.name}`, path: "wired", system: "bc" },
    { id: "sage", label: "Enter the quote in Sage", path: "not_connected", why: "Sage has no write path from the Workbench; finishing the quote lists the lines to key in.", system: "sage" },
  ];
  const askHref = `/ask?q=${encodeURIComponent(`Change my draft quote ${d.id} for ${d.customer?.name} (${d.product?.name}): `)}`;
  return (
    <div className="space-y-8" data-testid="wp-opened">
      <Back onBack={onBack} />
      <Status h1={h1} meta={`Draft quote, version ${d.version}, last changed ${dayWords(d.updated_at) || d.updated_at || ""}`}>{nav}</Status>

      <section aria-labelledby="wp-qopts" className="space-y-3">
        <h2 id="wp-qopts" className={H2}>Which option do you want to quote?</h2>
        <div role="radiogroup" aria-labelledby="wp-qopts" className={`${SHEET} divide-y divide-[var(--w-line)]`}>
          {f.options.map((o, i) => {
            const t = o.tiers[0];
            return (
              <label key={o.id} className={`flex cursor-pointer items-start gap-4 px-5 py-3.5 hover:bg-[var(--w-hover)] ${o.id === f.selected ? "bg-[var(--w-accent-tint)]" : ""}`}>
                <input type="radio" name="wp-qopt" className="mt-1 size-4 accent-[var(--w-accent)]" checked={o.id === f.selected} disabled={readOnly || busy}
                  onChange={() => void apply([{ op: "select_option", option: o.id }])} />
                <span className="w-5 shrink-0 pt-px text-[14px] font-semibold text-[var(--w-ink-2)]">{letter(i)}</span>
                <span className="min-w-0 flex-1">
                  <span className="block text-[14px] font-medium text-[var(--w-ink)]">{o.label}</span>
                  <span className="block text-[13px] text-[var(--w-ink-2)]">
                    {t ? `Costs ${money(o.unit_cost_cad, "CAD")} per ${o.unit}; at ${money(t.price, cur)} the margin is ${t.margin_pct}%${t.making_money === false ? ", which loses money" : ""}.` : "No price yet."}
                    {o.gaps.length > 0 && ` Missing: ${o.gaps.join("; ")}.`}
                  </span>
                </span>
                {f.options.length > 1 && o.id !== f.selected && !readOnly && (
                  <button type="button" className="btn btn-quiet shrink-0" disabled={busy} onClick={(e) => { e.preventDefault(); void apply([{ op: "drop_option", option: o.id }]); }}>Drop it</button>
                )}
              </label>
            );
          })}
          {variants.map((v, i) => (
            <div key={v.item_code} className="flex items-center gap-4 px-5 py-3">
              <span className="ml-8 w-5 shrink-0 text-[14px] font-semibold text-[var(--w-ink-3)]">{letter(f.options.length + i)}</span>
              <span className="min-w-0 flex-1 text-[14px] text-[var(--w-ink-2)]">{v.name || v.item_code}, filled from the same bulk.</span>
              <button type="button" className="btn shrink-0" disabled={readOnly || busy} onClick={() => void apply([{ op: "add_option", item_code: v.item_code }])}>Add as an option</button>
            </div>
          ))}
        </div>
      </section>

      <section aria-labelledby="wp-qsteer" className="space-y-3" data-testid="wp-quote-steer">
        <h2 id="wp-qsteer" className={H2}>Change the quote</h2>
        <div className="flex flex-wrap items-center gap-3 text-[14px]">
          <label htmlFor="wp-margin" className="text-[var(--w-ink-2)]">Target margin</label>
          <input id="wp-margin" inputMode="decimal" value={margin} onChange={(e) => setMargin(e.target.value)} placeholder={String(d.target_margin_pct ?? "")}
            className={`${FIELD} h-9 w-24 py-0 tabular-nums`} disabled={readOnly || busy} />
          <span className="text-[var(--w-ink-3)]">%</span>
          <button type="button" className="btn" disabled={readOnly || busy || !margin.trim() || !Number.isFinite(Number(margin))} onClick={() => void apply([{ op: "set_margin", pct: Number(margin) }])}>Price at this margin</button>
        </div>
        {d.fx?.rate && (
          <p className="text-[14px] text-[var(--w-ink-2)]">
            Exchange rate {d.fx.rate} CAD per USD, from {d.fx.label}.
            {rates.filter((r) => r.basis !== d.fx?.basis).map((r) => (
              <button key={r.basis} type="button" disabled={readOnly || busy} onClick={() => void apply([{ op: "set_fx", basis: r.basis }])}
                className="ml-2 font-medium text-[var(--w-accent)] hover:underline disabled:text-[var(--w-ink-3)]">
                Use {r.rate} instead ({r.label})
              </button>
            ))}
          </p>
        )}
        <p className="text-[13px] text-[var(--w-ink-2)]">
          Anything else, in your own words: <Link href={askHref} className="font-medium text-[var(--w-accent)] hover:underline">tell Assist in Ask</Link>, which changes this same draft.
        </p>
        {said && <p className="text-[14px] text-[var(--w-ink)]" role="status" data-testid="wp-quote-said">{said}</p>}
        {err && <p className="text-[13px] text-[var(--w-red)]" role="alert">{err}</p>}
      </section>

      {sel && (
        <section aria-labelledby="wp-qfig" className="space-y-2.5">
          <h2 id="wp-qfig" className={H2}>Are we making money?</h2>
          <table className={`${SHEET} w-full border-separate border-spacing-0 overflow-hidden text-[14px]`} data-testid="wp-quote-figures">
            <thead>
              <tr className="text-left text-[13px] text-[var(--w-ink-3)]">
                {["Quantity", "Price", "Revenue", "Cost", "Margin", "Margin %"].map((h, i) => <th key={h} className={`border-b border-[var(--w-line)] px-4 py-2 font-normal ${i ? "text-right" : ""}`}>{h}</th>)}
              </tr>
            </thead>
            <tbody>
              {sel.tiers.map((t) => (
                <tr key={t.quantity} className="tabular-nums">
                  <td className="px-4 py-2.5">{t.quantity} {sel.unit}</td>
                  <td className="px-4 py-2.5 text-right">{money(t.price, cur)}</td>
                  <td className="px-4 py-2.5 text-right">{money(t.revenue_cad, "CAD")}<span className="block text-[13px] text-[var(--w-ink-3)]">{money(t.revenue_usd, "USD")}</span></td>
                  <td className="px-4 py-2.5 text-right">{money(t.cost_cad, "CAD")}<span className="block text-[13px] text-[var(--w-ink-3)]">{money(t.cost_usd, "USD")}</span></td>
                  <td className="px-4 py-2.5 text-right">{money(t.margin_cad, "CAD")}<span className="block text-[13px] text-[var(--w-ink-3)]">{money(t.margin_usd, "USD")}</span></td>
                  <td className={`px-4 py-2.5 text-right font-medium ${t.making_money === false ? "text-[var(--w-red)]" : ""}`}>{t.margin_pct}%{t.making_money === false ? " (a loss)" : ""}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {(tier?.at_other_rates ?? []).map((o, i) => (
            <p key={i} className="text-[13px] text-[var(--w-ink-2)]">At {o.rate} CAD per USD ({o.label}) the margin is {o.margin_pct}%, {money(o.margin_cad, "CAD")}.</p>
          ))}
          {tier?.price_basis && <p className="text-[13px] text-[var(--w-ink-2)]">Priced {tier.price_basis}{tier.source?.handle ? <> (<Link className="text-[var(--w-accent)] hover:underline" href={`/source?handle=${encodeURIComponent(tier.source.handle)}`}>open the invoice</Link>)</> : null}.</p>}
        </section>
      )}

      <section aria-labelledby="wp-qwhy" className="space-y-2.5" data-testid="wp-why">
        <h2 id="wp-qwhy" className={H2}>How Assist priced it</h2>
        <ul className="max-w-[90ch] list-disc space-y-1 pl-5 text-[14px] leading-6 text-[var(--w-ink-2)]">
          {(allWhy ? d.assumptions : d.assumptions.slice(0, 2)).map((a, i) => <li key={i}>{a}</li>)}
        </ul>
        {d.assumptions.length > 2 && (
          <button type="button" className="text-[13px] font-medium text-[var(--w-accent)] hover:underline" onClick={() => setAllWhy((x) => !x)}>
            {allWhy ? "Show fewer" : `Show all ${d.assumptions.length} things it assumed`}
          </button>
        )}
        {f.recommendation?.why?.length ? <p className="text-[14px] text-[var(--w-ink-2)]">{f.recommendation.why.join(" ")}</p> : null}
      </section>

      <FollowUps items={follow} open={next} onOpen={setNext} readOnly={readOnly}>
        {() =>
          done ? (
            <div className="space-y-3" data-testid="wp-quote-finished">
              <p className="text-[14px] text-[var(--w-ink)]">{done.record}</p>
              <ul className="space-y-3">
                {done.bc?.prepared_id ? <PreparedChange id={done.bc.prepared_id} load /> : <li className="text-[14px] text-[var(--w-ink-2)]">Business Central: {done.bc?.why}</li>}
                {done.email?.prepared_id ? <PreparedChange id={done.email.prepared_id} load /> : <li className="text-[14px] text-[var(--w-ink-2)]">Email: {done.email?.why}</li>}
              </ul>
            </div>
          ) : (
            <div className="space-y-3">
              <p className="text-[13px] text-[var(--w-ink-2)]">This is what it will prepare. Nothing is written or sent until you confirm each one on its own preview.</p>
              <dl className="grid grid-cols-[160px_1fr] gap-x-4 gap-y-1.5 text-[14px] leading-6" data-testid="wp-will-write">
                <dt className="text-[var(--w-ink-3)]">Business Central</dt>
                <dd className="text-[var(--w-ink)]">A sales quote for {d.customer?.name}{d.customer?.customer_code ? ` (${d.customer.customer_code})` : ""}: {tier ? `${tier.quantity} ${sel.unit} of ${sel.item_code ?? product} at ${money(tier.price, cur)}` : "no price yet"}.</dd>
                <dt className="text-[var(--w-ink-3)]">Quote document</dt>
                <dd className="text-[var(--w-ink)]">A PDF in the PLX quote layout, attached to the email.</dd>
                <dt className="text-[var(--w-ink-3)]">Email to</dt>
                <dd>
                  <input value={to} onChange={(e) => setTo(e.target.value)} placeholder="None on record: type one" className={`${FIELD} h-9 w-full max-w-[420px] py-0`} aria-label="Customer email" />
                </dd>
                <dt className="text-[var(--w-ink-3)]">Sage</dt>
                <dd className="text-[var(--w-ink)]">The lines to key in by hand (Sage cannot be written from here).</dd>
              </dl>
              <p className="text-[13px] text-[var(--w-ink-2)]">Preparing finishes this draft: later changes start a new draft.</p>
              <button type="button" className="btn btn-primary" disabled={busy || readOnly} onClick={() => void finish()} data-testid="wp-quote-prepare">Prepare the quote for my confirm</button>
            </div>
          )
        }
      </FollowUps>
    </div>
  );
}

// ---- Something Assist noticed in the records, with a drafted message ------------------------

export function SuggestionOpened({ s, onBack, onDone }: { s: ProactiveSuggestion; onBack: () => void; onDone: () => void }) {
  const viewing = useViewingAs();
  const readOnly = Boolean(viewing);
  const [offer, setOffer] = useState<CardActionOffer | null>(null);
  const send = useMemo(() => (s.actions ?? []).find((o) => o.kind === "send_email" || o.kind === "reply_in_thread") ?? null, [s.actions]);
  const to = s.draft?.to as { name?: string | null; address?: string | null } | null | undefined;
  return (
    <div className="space-y-8" data-testid="wp-opened">
      <Back onBack={onBack} />
      <Status h1={sentence(s.headline)} meta={s.subject?.label ? `About ${s.subject.label}` : ""}>
        {safeHref(s.subject?.open_url) && <Link href={safeHref(s.subject?.open_url)!} className="text-[13px] font-medium text-[var(--w-accent)] hover:underline">Open the record</Link>}
      </Status>
      {s.draft && (
        <section className="space-y-2.5" data-testid="wp-draft">
          <h2 className={H2}>The draft</h2>
          <MessageShown channel={s.draft.channel === "internal_note" ? "An internal note" : "Outlook"} to={to?.address ? [to.name ? `${to.name} <${to.address}>` : to.address] : []} subject={s.draft.subject} body={s.draft.body ?? ""} />
        </section>
      )}
      <section className="space-y-3" data-testid="wp-why">
        <h2 className={H2}>Why Assist suggests this</h2>
        <ul className="max-w-[80ch] list-disc space-y-1 pl-5 text-[14px] leading-6 text-[var(--w-ink-2)]">
          {(s.reasoning ?? []).map((x, i) => {
            const srcHref = safeHref(x.source?.open_url);
            return (
              <li key={i}>{sentence(x.text)}{srcHref ? <> <a className="text-[var(--w-accent)] hover:underline" href={srcHref} target="_blank" rel="noopener noreferrer">Open the source</a></> : null}</li>
            );
          })}
        </ul>
        {(s.missing ?? []).length > 0 && <p className="text-[13px] text-[var(--w-ink-2)]">Not known: {(s.missing ?? []).join(" ")}</p>}
      </section>
      <section className="space-y-2.5" data-testid="wp-next">
        <h2 className={H2}>Then: what Assist can do next</h2>
        {send && !readOnly ? (
          <button type="button" className="btn btn-primary" onClick={() => setOffer(send)}>Review and send the email</button>
        ) : (
          <p className="text-[14px] text-[var(--w-ink-2)]">{readOnly ? "Read only while you view as someone else." : "No message can be sent from this one."}</p>
        )}
      </section>
      {offer && <ActionDialog card={s} offer={offer} onClose={() => setOffer(null)} onDone={() => { setOffer(null); onDone(); }} />}
    </div>
  );
}
