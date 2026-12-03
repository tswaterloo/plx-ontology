// The work preview's one reading of the live Assist lists (useAssist's de-duplicated queues and
// the person's draft quotes): what Assist moved, as calm sentences, and the one decision it needs.
// Nothing here reads or writes; it only words what the server already said. No sample data.
import type { AssistJob, AssistPiece, PreparedItem, QuoteView } from "@/lib/api";
import type { ProactiveSuggestion } from "@/lib/types";
import { formatPersonName } from "@/lib/format";
import { itemTitle, jobTitle } from "@/app/_core/data";

export type MovedKind = "decision" | "draft" | "change" | "quote" | "todo" | "wait" | "noticed";
export type OpenKey = string; // "job:<id>" | "item:<id>" | "quote:<id>" | "sugg:<id>"

export type Moved = {
  key: OpenKey;
  /** When it is due, if the server set a date (due soonest first, as Assist orders it). */
  due?: string | null;
  kind: MovedKind;
  /** What Assist noticed, one sentence. */
  noticed: string;
  /** What it prepared, one sentence. */
  prepared: string;
  who: string | null;
  when: string | null;
};

export type Choice = { label: string; reply: string; why?: string | null; risk?: string | null; recommended?: boolean };

/** One sentence: trimmed, single-spaced, ends with a stop, never an ellipsis character. */
export function sentence(raw: string | null | undefined): string {
  let s = (raw ?? "").replace(/\s+/g, " ").replace(/…/g, "").trim();
  if (!s) return "";
  // capitalise a plain word only; an identifier (a repo, an order code, an address) keeps its case
  if (/^[a-z]+(?:[\s,.;:!?]|$)/.test(s)) s = s[0].toUpperCase() + s.slice(1);
  return /[.!?][\u201d"')]?$/.test(s) ? s : `${s}.`;
}

/** The first sentence of a longer text (a summary leads with its point). */
export function firstSentence(raw: string | null | undefined): string {
  const s = (raw ?? "").replace(/\s+/g, " ").trim();
  if (!s) return "";
  const cut = s.split(/(?<=[.!?])\s+(?=[A-Z0-9])/)[0] ?? s;
  return sentence(cut);
}

const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

/** The pieces of a job still waiting on the person (prepared, not decided). */
export function openPieces(job: AssistJob): AssistPiece[] {
  return job.pieces.filter((p) => p.status === "prepared" && !p.decision);
}

/** A piece's choices, as the server wrote them. */
export function pieceChoices(piece: AssistPiece): Choice[] {
  return (piece.ask?.options ?? []).filter((o) => (o.label ?? "").trim()).map((o) => ({ label: o.label, reply: o.reply ?? "" }));
}

/** A card's choices: its own options, else the first decision the plan left to the person. */
export function itemChoices(item: PreparedItem): { question: string | null; choices: Choice[] } {
  const own = (item.options ?? []).filter((o) => (o.label ?? "").trim());
  if (own.length) return { question: item.ask?.trim() || null, choices: own.map((o) => ({ ...o, reply: o.reply ?? "" })) };
  const d = (item.decisions ?? []).find((x) => (x.options ?? []).length > 0);
  if (d) return { question: d.question?.trim() || null, choices: d.options.map((o) => ({ ...o, reply: o.reply ?? "" })) };
  return { question: null, choices: [] };
}

const SYSTEM_WORDS: Record<string, string> = {
  bc: "Business Central",
  mc: "Mission Control",
  planner: "Planner",
  calendar: "the calendar",
  sharepoint: "SharePoint",
  portal: "the Portal",
  mail: "Outlook",
  teams: "Teams",
  graph: "Microsoft 365",
  sage: "Sage",
};
export const systemWords = (s: string | null | undefined) => SYSTEM_WORDS[(s ?? "").toLowerCase()] ?? (s || "another system");
export const channelWords = (c: string | null | undefined) => (c === "teams" ? "Teams" : c === "mail" ? "Outlook" : "the Workbench");

function piecePrepared(job: AssistJob, open: AssistPiece[]): string {
  const choices = open.reduce((n, p) => n + pieceChoices(p).length, 0);
  const messages = open.filter((p) => p.proposals.some((q) => ["mail", "teams"].includes((q.arguments.system ?? "").toLowerCase()))).length;
  const changes = open.filter((p) => p.proposals.some((q) => !["mail", "teams"].includes((q.arguments.system ?? "").toLowerCase()))).length;
  const parts: string[] = [];
  if (choices) parts.push(`${plural(choices, "choice")} to pick from`);
  if (messages) parts.push(messages === 1 ? "a message drafted" : `${messages} messages drafted`);
  if (changes) parts.push(changes === 1 ? "a system change prepared" : `${changes} system changes prepared`);
  const rest = open.length - (choices ? 1 : 0) - messages - changes;
  if (!parts.length || rest > 0) parts.push(open.length === 1 ? "a note written" : `${plural(open.length, "part")} ready`);
  return sentence(parts.join(", "));
}

function itemPrepared(item: PreparedItem): string {
  const { choices } = itemChoices(item);
  const body = (item.body ?? "").trim();
  const changes = (item.jobs ?? []).length + (item.prepared_writes ?? []).length;
  const parts: string[] = [];
  if (choices.length) parts.push(`${plural(choices.length, "choice")} to pick from`);
  if (body && !choices.length) return sentence(`Reply drafted: \u201c${quoteLine(body)}\u201d`);
  if (body) parts.push(`a reply drafted for ${channelWords(item.channel)}`);
  if (changes) parts.push(changes === 1 ? "a system change proposed" : `${changes} system changes proposed`);
  if ((item.todos ?? []).length) parts.push(`${plural((item.todos ?? []).length, "step")} to do by hand`);
  if (parts.length) return sentence(parts.join(", "));
  if (item.plan_status === "working") return "Writing the draft now.";
  if (item.matter_kind === "promise") return sentence(`A promise to keep${item.due_at ? `, due ${dayWords(item.due_at)}` : ""}; nothing drafted for it yet`);
  if (item.kind === "todo") return "On the to-do list; nothing drafted for it yet.";
  if (item.channel === "mail" || item.channel === "teams") return "The draft is written when you open it.";
  return "Read and kept on your list.";
}

/** A line of a message as a person would quote it: its first line that says something, whole
 *  when short, else up to its first sentence end (the whole message opens with the item). */
export function quoteLine(message: string | null | undefined): string {
  const line = (message ?? "").split("\n").map((l) => l.trim()).find((l) => l.length > 0) ?? "";
  if (line.length <= 160) return line;
  const cut = line.split(/(?<=[.!?])\s+/)[0] ?? line;
  return cut.length <= 160 ? cut : `${line.slice(0, line.lastIndexOf(" ", 150) > 40 ? line.lastIndexOf(" ", 150) : 150)} (more when you open it)`;
}

/** What Assist noticed on a card: the preparer's summary, else the ask, else who wrote what. */
export function itemNoticed(item: PreparedItem): string {
  if ((item.summary ?? "").trim()) return firstSentence(item.summary);
  if ((item.ask ?? "").trim()) return sentence(item.ask);
  const who = formatPersonName(item.message_from || item.sender);
  const said = quoteLine(item.message);
  if (who && said && (item.kind === "reply" || item.kind === "your_call")) return `${who} wrote in ${channelWords(item.channel)}: \u201c${said}\u201d`;
  return sentence(itemTitle(item));
}

function movedKindOf(item: PreparedItem): MovedKind {
  if (itemChoices(item).choices.length) return "decision";
  if ((item.body ?? "").trim()) return "draft";
  if ((item.jobs ?? []).length || (item.prepared_writes ?? []).length) return "change";
  return "todo";
}

export function quoteSentence(q: QuoteView): { noticed: string; prepared: string } {
  const d = q.draft;
  const h = q.headline ?? {};
  const cust = d.customer?.name || "a customer";
  const product = d.product?.name || "a product";
  const cur = q.figures?.currency || d.customer?.currency || "";
  const price = h.price ? `${cur ? `${cur} ` : ""}${h.price} per ${h.unit || "unit"}` : null;
  const margin = h.margin_pct ? `${h.margin_pct}% margin` : null;
  const qty = h.quantity ? `${h.quantity} ${h.unit || ""}`.trim() : null;
  const prepared = [qty && price ? `${qty} at ${price}` : price, margin].filter(Boolean).join(", ");
  return {
    noticed: sentence(`Quote for ${cust}: ${product}`),
    prepared: prepared ? sentence(`Draft priced: ${prepared}`) : "Draft started; no price yet.",
  };
}

/** Open draft quotes, one group per customer (a customer's quote request is usually several
 *  products at once), in the order the server listed them. */
export function quoteGroups(quotes: QuoteView[]): { customer: string; quotes: QuoteView[] }[] {
  const out = new Map<string, QuoteView[]>();
  for (const q of quotes) {
    if (q.draft.status !== "draft") continue;
    const c = q.draft.customer?.customer_code || q.draft.customer?.name || q.draft.id;
    out.set(c, [...(out.get(c) ?? []), q]);
  }
  return [...out.values()].map((qs) => ({ customer: qs[0].draft.customer?.name || "a customer", quotes: qs }));
}

function quoteGroupSentence(g: { customer: string; quotes: QuoteView[] }): { noticed: string; prepared: string } {
  const pcts = g.quotes.map((q) => Number(q.headline?.margin_pct)).filter((n) => Number.isFinite(n)).sort((a, b) => a - b);
  const losing = g.quotes.filter((q) => q.headline?.making_money === false).length;
  const unpriced = g.quotes.length - pcts.length;
  const parts = [pcts.length ? `priced at ${pcts[0].toFixed(1)}% to ${pcts.at(-1)!.toFixed(1)}% margin` : "not priced yet"];
  parts.push(losing ? `${losing} ${losing === 1 ? "loses" : "lose"} money` : pcts.length === g.quotes.length ? "all make money" : "");
  if (unpriced && pcts.length) parts.push(`${unpriced} not priced yet`);
  return {
    noticed: sentence(`Quote for ${g.customer}: ${g.quotes.length} products drafted`),
    prepared: sentence(parts.filter(Boolean).join("; ")),
  };
}

export type MovedLists = { ready: Moved[]; waiting: Moved[]; noticed: Moved[] };

/** Everything Assist moved, from the queues `useAssist` already de-duplicated, and the person's
 *  open draft quotes. Order: decisions, then drafts and changes, then quotes, then to-dos. */
export function buildMoved(args: {
  readyJobs: AssistJob[];
  readyItems: PreparedItem[];
  waitingItems: PreparedItem[];
  suggestions: ProactiveSuggestion[];
  quotes: QuoteView[];
}): MovedLists {
  const ready: Moved[] = [];
  for (const job of args.readyJobs) {
    const open = openPieces(job);
    if (!open.length) continue;
    const decision = open.some((p) => pieceChoices(p).length > 0);
    ready.push({
      key: `job:${job.job_id}`,
      kind: decision ? "decision" : "draft",
      noticed: firstSentence(job.summary) || sentence(jobTitle(job.text, job)),
      prepared: piecePrepared(job, open),
      who: null,
      when: job.requested_at || null,
    });
  }
  for (const item of args.readyItems) {
    ready.push({
      key: `item:${item.item_id}`,
      kind: movedKindOf(item),
      noticed: itemNoticed(item),
      prepared: itemPrepared(item),
      who: formatPersonName(item.message_from || item.sender) || null,
      when: item.created_at || null,
      due: item.due_at ?? null,
    });
  }
  for (const g of quoteGroups(args.quotes)) {
    const s = g.quotes.length === 1 ? quoteSentence(g.quotes[0]) : quoteGroupSentence(g);
    ready.push({ key: `quote:${g.quotes.map((q) => q.draft.id).join(",")}`, kind: "quote", noticed: s.noticed, prepared: s.prepared, who: null, when: g.quotes.map((q) => q.draft.updated_at ?? "").sort().at(-1) || null });
  }
  const rank: Record<MovedKind, number> = { decision: 0, draft: 1, change: 1, quote: 2, todo: 3, wait: 4, noticed: 5 };
  // decisions first, then drafts and changes, quotes, to-dos; within each, due soonest first, then newest
  ready.sort((a, b) => rank[a.kind] - rank[b.kind] || (a.due ? 0 : 1) - (b.due ? 0 : 1) || (a.due ?? "").localeCompare(b.due ?? "") || (b.when ?? "").localeCompare(a.when ?? ""));

  const waiting: Moved[] = args.waitingItems.map((item) => ({
    key: `item:${item.item_id}`,
    kind: "wait" as const,
    noticed: itemNoticed(item),
    prepared: (item.body ?? "").trim()
      ? "A chase is drafted."
      : item.due_at
        ? sentence(`Due ${dayWords(item.due_at)}; Assist checks for the answer`)
        : "Assist checks for the answer.",
    // who the answer is awaited from: the people the matter went to (never the reader who sent it)
    who: (item.to ?? []).map((t) => formatPersonName(t)).filter(Boolean).join(", ") || null,
    when: item.created_at || null,
  }));

  const noticed: Moved[] = args.suggestions.map((s) => ({
    key: `sugg:${s.id}`,
    kind: "noticed" as const,
    noticed: sentence(s.headline || s.subject?.label || "Something changed in the records"),
    prepared: s.draft
      ? s.draft.audience === "internal" || s.draft.channel === "internal_note"
        ? "An internal note is drafted."
        : sentence(`An email to ${suggestionTo(s)} is drafted`)
      : "Nothing drafted yet.",
    who: null,
    when: null,
  }));
  return { ready, waiting, noticed };
}

function suggestionTo(s: ProactiveSuggestion): string {
  const to = s.draft?.to as { name?: string | null; address?: string | null } | string | string[] | null | undefined;
  if (!to) return "them";
  if (typeof to === "string") return to;
  if (Array.isArray(to)) return to.join(", ") || "them";
  return to.name || to.address || "them";
}

const dayFmt = new Intl.DateTimeFormat("en-CA", { day: "numeric", month: "short", timeZone: "America/Toronto" });
const dateOnlyFmt = new Intl.DateTimeFormat("en-CA", { day: "numeric", month: "short", timeZone: "UTC" });
/** A day as people say it, in Eastern time; a bare date (YYYY-MM-DD) is that calendar day, never shifted. */
export function dayWords(iso: string | null | undefined): string {
  if (!iso) return "";
  if (/^\d{4}-\d{2}-\d{2}$/.test(iso)) {
    const d0 = new Date(`${iso}T00:00:00Z`);
    return Number.isNaN(d0.getTime()) ? "" : dateOnlyFmt.format(d0);
  }
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "" : dayFmt.format(d);
}

/** The one decision the page leads with: the first prepared choice, else the first draft. */
export function topDecision(lists: MovedLists): Moved | null {
  return lists.ready.find((m) => m.kind === "decision") ?? lists.ready.find((m) => m.kind === "draft") ?? lists.ready[0] ?? null;
}

/** The lead paragraph: what Assist did, in counts read from the lists. */
export function leadSentence(lists: MovedLists, who: { you: string; your: string }, working: number): string {
  const r = lists.ready.length;
  const decisions = lists.ready.filter((m) => m.kind === "decision").length;
  const w = lists.waiting.length;
  let s = r
    ? `Assist prepared ${plural(r, "thing")} for ${who.you}` + (decisions === 1 ? ", one of them a decision" : decisions > 1 ? `, ${decisions} of them decisions` : "")
    : `Nothing prepared waits on ${who.you}`;
  const more: string[] = [];
  if (w) more.push(`is tracking ${plural(w, "answer")} still awaited from others`);
  if (working) more.push(`is working on ${plural(working, "job")}`);
  if (more.length) s += `${r ? (decisions ? ", and" : " and") : ". Assist"} ${more.join(" and ")}`;
  return sentence(s);
}

/** What a follow-up write would do, and whether a path exists for it today. */
export type FollowUp = {
  id: string;
  /** Verb + object: "Send this reply to Ricardo in Teams". */
  label: string;
  /** wired: prepared and confirmed in the app on an existing route. not_connected: no write path yet. */
  path: "wired" | "not_connected";
  why?: string;
  system: string;
};

/** The follow-ups a card offers, from its own data only (channel, proposed changes). */
export function itemFollowUps(item: PreparedItem): FollowUp[] {
  const out: FollowUp[] = [];
  const who = formatPersonName(item.message_from || item.sender) || "them";
  if ((item.kind === "reply" || item.kind === "your_call") && (item.channel === "mail" || item.channel === "teams")) {
    out.push({ id: "reply", label: `Send this reply to ${who} in ${channelWords(item.channel)}`, path: "wired", system: item.channel });
  }
  for (const j of item.jobs ?? []) {
    out.push({ id: `job:${j.index}`, label: sentence(`Make this change in ${systemWords(j.system)}: ${j.reason || j.operation}`).replace(/\.$/, ""), path: "wired", system: j.system });
  }
  for (const w of item.prepared_writes ?? []) {
    if (!w.prepared_id) continue;
    out.push({ id: `prepared:${w.prepared_id}`, label: sentence(w.summary || `Make the prepared change in ${systemWords(w.system)}`).replace(/\.$/, ""), path: "wired", system: w.system ?? "" });
  }
  return out;
}

/** The follow-ups a job piece offers: each proposed change, else its reply with no send path yet. */
export function pieceFollowUps(piece: AssistPiece, fromChannel: string | null, text = ""): FollowUp[] {
  const out: FollowUp[] = piece.proposals.map((p, i) => {
    const sys = (p.arguments.system ?? "").toLowerCase();
    const to = ((p.arguments.change as { to?: string[] } | undefined)?.to ?? []).join(", ");
    const label = sys === "mail" ? `Send this email${to ? ` to ${to}` : ""}` : sys === "teams" ? "Post this message in Teams" : sentence(`Make this change in ${systemWords(sys)}: ${p.arguments.reason || p.arguments.operation || ""}`).replace(/\.$/, "");
    return { id: `proposal:${i}`, label, path: "wired" as const, system: sys };
  });
  if (!out.length && (text.trim() || piece.reply || piece.edited_text)) {
    out.push({
      id: "reply-unsent",
      label: fromChannel === "mail" || fromChannel === "teams" ? `Send this reply in ${channelWords(fromChannel)}` : "Send this reply",
      path: "not_connected",
      why: "Assist wrote the text but did not prepare it as a message, so there is nothing to send from here yet. Copy it, or give Assist the job again to prepare the message.",
      system: fromChannel ?? "",
    });
  }
  return out;
}
