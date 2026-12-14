"use client";

import { ArrowUpRight, Check, Clock3, ListChecks, Loader2, Lock, MapPin, Minus, Video, X } from "@/lib/icons";
import Link from "next/link";
import { useEffect, useState } from "react";
import { deltaText, figureText } from "@/components/brief-view";
import { SourceChips } from "@/components/source-chip";
import { Sheet } from "@/components/ui/sheet";
import { LoadProblem } from "@/components/ui/notice";
import { getMeetingBrief, meetingBriefPath, peekFresh, prefetchMeetingBrief, prefetchRecordHref } from "@/lib/api";
import { meetingPortPayload, portToAsk } from "@/lib/ask-port";
import { cn } from "@/lib/cn";
import { plainError } from "@/lib/errors";
import { formatDate, formatMoney, objectHref, readable, safeHref } from "@/lib/format";
import { hoverPrefetchProps } from "@/lib/prefetch";
import type { Brief, BriefSection, MeetingInvitee, UpcomingMeeting } from "@/lib/types";
import { cleanMeetingAgenda, clock, dayTitle, durationText, endOf, minutes, readablePersonName, relative, startOf, whenOf } from "./calendar";
import { PartyLink } from "./upcoming";

const ROLE: Record<MeetingInvitee["role"], string> = { organizer: "Organizer", required: "Required", optional: "Optional", resource: "Room" };

function personInitials(name: string): string {
  const parts = readablePersonName(name).split(/\s+/).filter(Boolean);
  if (parts.length === 0) return "?";
  if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
  return `${parts[0][0]}${parts[parts.length - 1][0]}`.toUpperCase();
}

function Response({ r }: { r: MeetingInvitee["response"] }) {
  if (r === "organizer") {
    return (
      <span className="inline-flex items-center gap-1.5 text-[12px] font-medium text-ok">
        <Check className="size-3 shrink-0" strokeWidth={2.2} aria-hidden />
        Host
      </span>
    );
  }
  if (r === "accepted") {
    return (
      <span className="inline-flex items-center gap-1.5 text-[12px] font-medium text-ok">
        <Check className="size-3 shrink-0" strokeWidth={2.2} aria-hidden />
        Accepted
      </span>
    );
  }
  if (r === "declined") {
    return (
      <span className="inline-flex items-center gap-1.5 text-[12px] font-medium text-late">
        <X className="size-3 shrink-0" strokeWidth={2.2} aria-hidden />
        Declined
      </span>
    );
  }
  if (r === "tentativelyaccepted") {
    return (
      <span className="inline-flex items-center gap-1.5 text-[12px] font-medium text-risk">
        <Clock3 className="size-3 shrink-0" strokeWidth={2} aria-hidden />
        Tentative
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1.5 text-[12px] font-medium text-muted">
      <Minus className="size-3 shrink-0" strokeWidth={2} aria-hidden />
      No reply
    </span>
  );
}

function H({ children, count }: { children: React.ReactNode; count?: number }) {
  return (
    <h3 className="mb-2 flex items-baseline gap-2 text-[12.5px] font-semibold text-fg">
      {children}
      {count != null && <span className="num font-normal text-muted">{count}</span>}
    </h3>
  );
}

export function MeetingSheet({ meeting: m, now, onClose }: { meeting: UpcomingMeeting | null; now: Date; onClose: () => void }) {
  const [loadedBrief, setLoadedBrief] = useState<Brief | null>(null);
  const s = m ? startOf(m) : null;
  const e = m ? endOf(m) : null;
  const title = m ? (m.private ? "Private event" : m.object.label) : "Meeting";
  const people = m ? [m.organizer, ...(m.attendees ?? [])].filter((p): p is MeetingInvitee => !!p) : [];
  const accepted = people.filter((p) => p.role === "organizer" || p.response === "accepted" || p.response === "organizer").length;
  const agendaLines = m ? cleanMeetingAgenda(m.agenda) : [];
  const canJoin = !!(m && m.join_url && whenOf(m, now) !== "past");
  const buildPort = (extra?: { autoSubmit?: boolean; matchQuery?: string; prefillPrompt?: string }) =>
    meetingPortPayload(
      {
        object: m!.object,
        when: s ? `${dayTitle(s, now)} ${clock(s)}` : undefined,
        organizer: m!.organizer ?? null,
        attendees: m!.attendees ?? [],
        agenda: agendaLines.length > 0 ? agendaLines.join("\n") : m!.agenda ?? null,
        open_items: m!.open_items ?? [],
      },
      loadedBrief,
      {
        backHref: "/meetings",
        prefillPrompt: extra?.prefillPrompt ?? `Prepare a meeting brief for "${title}" with key context, open items, and risks. Keep it structured so we can add sections in chat.`,
        autoSubmit: extra?.autoSubmit ?? true,
        ...extra,
      },
    );
  return (
    <Sheet
      open={!!m}
      onOpenChange={(o) => !o && onClose()}
      title={title}
      heading={<span className="text-muted">Meeting</span>}
      className="sm:w-[min(680px,calc(100vw-16px))]"
      footer={
        m && !m.private ? (
          <div className="flex flex-wrap items-center gap-2">
            <Link
              prefetch={false}
              href="/ask?port=1"
              onClick={() => portToAsk(buildPort())}
              data-testid="meeting-sheet-open-ask"
              className="inline-flex h-8 items-center gap-1.5 rounded-md bg-fg px-3 text-[12.5px] font-medium text-bg transition-[opacity,transform] duration-150 hover:opacity-90 active:scale-[0.98]"
            >
              <span>Open in Ask</span>
              <ArrowUpRight className="size-3.5" strokeWidth={1.9} aria-hidden />
            </Link>
            {canJoin ? (
              <a
                href={safeHref(m.join_url) ?? undefined}
                target="_blank"
                rel="noreferrer"
                className="inline-flex h-8 items-center gap-1.5 rounded-md border border-border px-3 text-[12.5px] font-medium text-fg transition-[background-color,opacity,transform] duration-150 hover:bg-hover active:scale-[0.98]"
              >
                <Video className="size-3.5" strokeWidth={1.85} aria-hidden />
                Join in Teams
              </a>
            ) : null}
          </div>
        ) : undefined
      }
    >
      {m && (
        <div className="plx-panel-animate space-y-6 pb-4 text-[13.5px]" data-testid="meeting-sheet">
          <div className="space-y-1.5">
            <h2 className="flex items-center gap-2 text-[17px] leading-[23px] font-semibold tracking-[-0.015em] text-fg" data-testid="meeting-sheet-title">
              {m.private && <Lock className="size-4 shrink-0 text-muted" strokeWidth={1.8} aria-hidden />}
              <span className="min-w-0 break-words">{title}</span>
            </h2>
            <p className="num text-[14px] font-medium text-fg">
              {s ? dayTitle(s, now) : "Time not read"}
              {s && !m.all_day && ` · ${clock(s)}${e ? ` - ${clock(e)}` : ""}`}
              {m.all_day && " · all day"}
              {durationText(minutes(m)) && <span className="font-normal text-muted">{` · ${durationText(minutes(m))}`}</span>}
              {relative(m, now) && <span className={cn("ml-1 font-medium", whenOf(m, now) === "now" ? "text-accent" : "text-live")}> · {relative(m, now)}</span>}
            </p>
            {(m.location || m.online) && (
              <p className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[13px]">
                {m.location && (
                  <span className="inline-flex items-center gap-1.5 text-fg">
                    <MapPin className="size-3.5 text-muted" strokeWidth={1.8} aria-hidden />
                    {m.location}
                  </span>
                )}
                {m.online &&
                  (m.join_url ? (
                    <a href={safeHref(m.join_url) ?? undefined} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1.5 font-medium text-accent hover:underline">
                      <Video className="size-3.5" strokeWidth={1.8} aria-hidden />
                      Teams meeting
                    </a>
                  ) : (
                    <span className="inline-flex items-center gap-1.5 text-muted">
                      <Video className="size-3.5" strokeWidth={1.8} aria-hidden />
                      {/teams/i.test(m.location ?? "") ? "No join link on invite" : "Online, no join link on invite"}
                    </span>
                  ))}
              </p>
            )}
            <SourceChips sources={oneFieldEach(m.sources)} max={3} />
          </div>

          {m.private ? (
            <p className="border-t border-border pt-5 text-muted">A private or confidential event: only its time is shown.</p>
          ) : (
            <>
              {(m.parties ?? []).length > 0 && (
                <div className="border-t border-border pt-5">
                  <H>About</H>
                  <p className="flex flex-wrap gap-x-4 gap-y-1">
                    {(m.parties ?? []).map((p) => (
                      <PartyLink key={p.object_id} p={p} />
                    ))}
                  </p>
                </div>
              )}

              <div className="border-t border-border pt-5">
                <H>
                  {people.length > 0 ? (
                    <>
                      {people.length} {people.length === 1 ? "person" : "people"}
                      <span className="font-normal text-muted"> · {accepted} accepted</span>
                    </>
                  ) : (
                    "People"
                  )}
                </H>
                {m.people_withheld ? (
                  <p className="text-muted">Not shown right now. Try again in a few minutes.</p>
                ) : people.length === 0 ? (
                  <p className="text-muted">No attendee on the invitation.</p>
                ) : (
                  <table className="w-full text-left" data-testid="meeting-people">
                    <tbody className="divide-y divide-border">
                      {people.map((p) => {
                        const display = readablePersonName(p.name || p.address || "");
                        return (
                          <tr key={`${p.role}-${p.address ?? p.name}`} className="transition-colors duration-150 hover:bg-row-on">
                            <td className="py-2 pr-3">
                              <div className="flex items-center gap-2.5">
                                <span
                                  aria-hidden
                                  className="inline-flex size-7 shrink-0 items-center justify-center rounded-[8px] border border-border bg-surface text-[11px] font-semibold text-muted"
                                >
                                  {personInitials(p.name || p.address || "")}
                                </span>
                                <div className="min-w-0">
                                  {!p.outside && p.role !== "resource" && display ? (
                                    <Link
                                      prefetch={false}
                                      href={`/team?person=${encodeURIComponent(display)}`}
                                      onClick={onClose}
                                      className="block truncate font-medium text-fg hover:text-accent hover:underline"
                                      title={`Open ${display} on Team`}
                                    >
                                      {display}
                                    </Link>
                                  ) : (
                                    <span className="block truncate font-medium text-fg">{display}</span>
                                  )}
                                  {p.address && (
                                    <span className="block truncate text-[12px] text-muted">{p.address}</span>
                                  )}
                                </div>
                              </div>
                            </td>
                            <td className="py-2 pr-3 text-[12.5px] whitespace-nowrap text-muted">
                              {ROLE[p.role]}
                              {p.outside && <span className="ml-1.5 text-fg">· outside</span>}
                            </td>
                            <td className="py-2 text-right whitespace-nowrap">
                              <Response r={p.role === "organizer" ? "organizer" : p.response} />
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                )}
              </div>

              {agendaLines.length > 0 && (
                <div className="border-t border-border pt-5">
                  <H>Agenda</H>
                  <p className="whitespace-pre-line leading-[22px] text-fg" data-testid="meeting-agenda">{agendaLines.join("\n")}</p>
                </div>
              )}

              {(m.open_items ?? []).length > 0 && (
                <div className="border-t border-border pt-5">
                  <H count={(m.open_items ?? []).length}>Open from earlier meetings</H>
                  <ul className="divide-y divide-border" data-testid="meeting-open-items">
                    {(m.open_items ?? []).map((i) => (
                      <li key={i.label} className="flex items-baseline justify-between gap-3 py-2 transition-colors duration-150 hover:bg-row-on">
                        <span className="min-w-0 text-fg">
                          <ListChecks className="mr-1.5 inline size-3.5 text-risk" strokeWidth={1.8} aria-hidden />
                          {i.label.replace(/^Action item: /, "")}
                          {i.detail && <span className="block pl-5 text-[12.5px] text-muted">{i.detail}</span>}
                        </span>
                        <span className="flex shrink-0 items-center gap-2 text-[12.5px] text-muted">
                          {i.date && <span className="num">{formatDate(i.date, { short: true })}</span>}
                          <SourceChips sources={i.sources} max={1} />
                        </span>
                      </li>
                    ))}
                  </ul>
                </div>
              )}

              <PrepPack meeting={m} onOpenInAsk={() => portToAsk(buildPort())} onBriefLoaded={setLoadedBrief} />
            </>
          )}
        </div>
      )}
    </Sheet>
  );
}

const PACK_TIMEOUT_MS = 8_000;

function PrepPack({
  meeting,
  onOpenInAsk,
  onBriefLoaded,
}: {
  meeting: UpcomingMeeting;
  onOpenInAsk: () => void;
  onBriefLoaded?: (brief: Brief | null) => void;
}) {
  const peekCachedBrief = (): Brief | null => {
    const path = meetingBriefPath?.(meeting.object.type, meeting.object.object_id);
    return path ? (peekFresh?.<Brief>(path) ?? null) : null;
  };
  const [requested, setRequested] = useState<boolean>(() => Boolean(peekCachedBrief()));
  const [brief, setBrief] = useState<Brief | null>(() => peekCachedBrief());
  const [error, setError] = useState<string | null>(null);
  const [timedOut, setTimedOut] = useState(false);
  const [round, setRound] = useState(0);
  useEffect(() => {
    const cached = peekCachedBrief();
    setRequested(Boolean(cached));
    setBrief(cached);
    setError(null);
    setTimedOut(false);
    onBriefLoaded?.(cached);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [meeting.object.type, meeting.object.object_id, onBriefLoaded]);

  useEffect(() => {
    if (!requested) return;
    const cached = round === 0 ? peekCachedBrief() : null;
    if (cached) {
      setBrief(cached);
      onBriefLoaded?.(cached);
      setError(null);
      setTimedOut(false);
      return;
    }
    const ctl = new AbortController();
    let didTimeout = false;
    setBrief(null);
    onBriefLoaded?.(null);
    setError(null);
    setTimedOut(false);
    const timer = setTimeout(() => {
      didTimeout = true;
      ctl.abort();
      setTimedOut(true);
      setError("The static summary pack took too long to load. Open in Ask for an instant live brief, or try again.");
    }, PACK_TIMEOUT_MS);
    getMeetingBrief(meeting.object.type, meeting.object.object_id, ctl.signal).then(
      (b) => {
        clearTimeout(timer);
        if (ctl.signal.aborted) return;
        setBrief(b);
        onBriefLoaded?.(b);
      },
      (e) => {
        clearTimeout(timer);
        if (didTimeout || ctl.signal.aborted) return;
        setError(`Static summary pack not read: ${plainError(e)}`);
      },
    );
    return () => {
      clearTimeout(timer);
      ctl.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [requested, meeting.object.type, meeting.object.object_id, onBriefLoaded, round]);

  return (
    <div className="space-y-4 border-t border-border pt-5" data-testid="meeting-prep">
      <div className="rounded-xl border border-border bg-surface p-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="min-w-0 flex-1 space-y-1">
            <p className="text-[13.5px] font-semibold text-fg">Prepare brief in Ask</p>
            <p className="text-[12.5px] leading-[18px] text-muted">
              Open this meeting in Ask to build a live brief in chat, ask follow-up questions, and add custom sections on the spot.
            </p>
          </div>
          <Link
            prefetch={false}
            href="/ask?port=1"
            onClick={onOpenInAsk}
            data-testid="meeting-prep-open-ask"
            className="inline-flex h-8 shrink-0 items-center gap-1.5 rounded-md border border-border bg-bg px-3 text-[12.5px] font-medium text-fg transition-[background-color,border-color,transform] duration-150 hover:border-border-strong hover:bg-hover active:scale-[0.98]"
          >
            <span>Build live brief</span>
            <ArrowUpRight className="size-3.5" strokeWidth={1.9} aria-hidden />
          </Link>
        </div>
        {!requested && (
          <button
            type="button"
            onClick={() => setRequested(true)}
            {...hoverPrefetchProps(`meeting-brief:${meeting.object.type}:${meeting.object.object_id}`, () =>
              prefetchMeetingBrief?.(meeting.object.type, meeting.object.object_id),
            )}
            className="mt-3 text-[12px] font-medium text-muted underline-offset-2 hover:text-fg hover:underline cursor-pointer"
          >
            Or load static summary pack here
          </button>
        )}
      </div>

      {requested && error ? (
        <LoadProblem message={error} busy={timedOut} onRetry={() => setRound((n) => n + 1)} />
      ) : null}
      {requested && !error && !brief ? (
        <div className="flex items-center justify-between gap-3 rounded-lg border border-border/70 bg-surface/60 px-3.5 py-2.5 text-[12.5px] text-muted" role="status">
          <span className="inline-flex items-center gap-2">
            <Loader2 className="size-3.5 shrink-0 animate-spin text-muted" aria-hidden />
            Reading static summary pack...
          </span>
          <button
            type="button"
            onClick={() => setRequested(false)}
            className="text-[12px] font-medium text-muted hover:text-fg hover:underline cursor-pointer"
          >
            Cancel
          </button>
        </div>
      ) : null}
      {brief ? (() => {
        const shown = brief.sections.filter((s) => (s.rows ?? []).length > 0 || (s.figures ?? []).length > 0);
        const quiet = brief.sections.filter((s) => !shown.includes(s) && s.state !== "finance_marked");
        return (
          <div className="space-y-5">
            {shown.map((s) => (
              <PrepSection key={s.key} s={s} />
            ))}
            {quiet.length > 0 && (
              <p className="text-[12.5px] text-muted">
                Nothing on {quiet.map((s) => s.title.toLowerCase()).join(", ")}
                {quiet.some((s) => s.state === "partial" || s.state === "unread" || s.state === "blocked") ? " (some not fully read)" : ""}.
              </p>
            )}
          </div>
        );
      })() : null}
    </div>
  );
}

export function PrepSection({ s }: { s: BriefSection }) {
  return (
    <div>
      <H count={(s.rows ?? []).length + (s.more ?? 0)}>{s.title}</H>
      {(s.figures ?? []).length > 0 && (
        <dl className="divide-y divide-border" data-testid="prep-figures">
          {(s.figures ?? []).map((f, i) => {
            const delta = deltaText(f);
            const missing = f.value == null;
            return (
              <div key={`${f.label}-${i}`} className="flex items-baseline justify-between gap-3 py-2">
                <dt className="min-w-0 text-[13.5px] text-fg">
                  {f.label}
                  {f.note && <span className="block text-[12.5px] text-muted">{f.note}</span>}
                </dt>
                <dd className={missing ? "text-[12.5px] text-muted" : "num text-[13.5px] font-medium text-fg"}>
                  {figureText(f)}
                  {delta && <span className="block text-right text-[12px] font-normal text-muted">{delta}</span>}
                </dd>
              </div>
            );
          })}
        </dl>
      )}
      {(s.rows ?? []).length > 0 && (
        <ul className="divide-y divide-border">
          {(s.rows ?? []).map((r, i) => {
            const href = r.object ? safeHref(r.object.open_url) ?? objectHref(r.object.type, r.object.object_id) : null;
            return (
              <li key={`${r.label}-${i}`} className="flex items-baseline justify-between gap-3 py-2 transition-colors duration-150 hover:bg-row-on">
                <span className="min-w-0">
                  {href ? (
                    <Link
                      prefetch={false}
                      href={href}
                      {...hoverPrefetchProps(`prep-rec:${href}`, () => prefetchRecordHref?.(href))}
                      className="font-medium text-fg hover:text-accent hover:underline"
                    >
                      {readable(r.label)}
                    </Link>
                  ) : (
                    <span className={s.key === "talking_points" ? "text-fg" : "font-medium text-fg"}>{readable(r.label)}</span>
                  )}
                  {(r.who || r.detail) && (
                    <span className="block text-[12.5px] text-muted">
                      {r.who}
                      {r.who && r.detail ? " · " : ""}
                      {r.detail && readable(r.detail)}
                    </span>
                  )}
                </span>
                <span className="flex shrink-0 items-center gap-2 text-[12.5px] text-muted">
                  {r.amount && <span className="num font-medium text-fg">{formatMoney(r.amount.amount, r.amount.currency)}</span>}
                  {r.date && <span className="num">{formatDate(r.date, { short: true })}</span>}
                  <SourceChips sources={r.sources} max={1} />
                </span>
              </li>
            );
          })}
        </ul>
      )}
      {(s.more ?? 0) > 0 && <p className="mt-1.5 text-[12.5px] text-muted">{s.more} more in the full prep.</p>}
    </div>
  );
}

function oneFieldEach<T extends { handle: string }>(sources: T[] | null | undefined): T[] {
  const seen = new Set<string>();
  return (sources ?? []).filter((s) => {
    const record = s.handle.split("#")[0];
    if (seen.has(record)) return false;
    seen.add(record);
    return true;
  });
}
