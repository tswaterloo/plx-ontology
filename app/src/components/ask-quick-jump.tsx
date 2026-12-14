"use client";

import { ArrowRight, MessageSquare, Terminal } from "@/lib/icons";
import Link from "next/link";
import { useEffect, useMemo, useRef, useState } from "react";
import { ASK_SKILLS, type AskSkill } from "@/components/ask-box";
import { compactAge, sentenceChatTitle } from "@/lib/chat-format";
import { getAskChats } from "@/lib/api";
import type { AskChat } from "@/lib/types";

type QuickMatch =
  | { kind: "chat"; id: string; title: string; age: string; href: string }
  | { kind: "skill"; skill: AskSkill };

export function AskQuickJump({
  draftQuery,
  onAsk,
  onPrefill,
}: {
  draftQuery: string;
  onAsk: (q: string, objectId?: string) => void;
  onPrefill?: (prompt: string) => void;
}) {
  const [recentChats, setRecentChats] = useState<AskChat[]>([]);
  const chatsLoadedRef = useRef(false);

  const wantsQuickJump = draftQuery.trim().length >= 2 && !draftQuery.trim().startsWith("@");
  useEffect(() => {
    if (!wantsQuickJump || chatsLoadedRef.current) return;
    chatsLoadedRef.current = true;
    let live = true;
    getAskChats("")
      .then((res) => {
        if (live && res.available) setRecentChats(res.chats.slice(0, 30));
      })
      .catch(() => {
        chatsLoadedRef.current = false;
      });
    return () => {
      live = false;
    };
  }, [wantsQuickJump]);

  const quickMatches = useMemo<QuickMatch[]>(() => {
    const q = draftQuery.trim().toLowerCase();
    if (q.length < 2 || q.startsWith("@")) return [];
    const normalized = q.startsWith("/") ? q.slice(1) : q;
    const out: QuickMatch[] = [];
    const matchedSkills = ASK_SKILLS.filter(
      (s) =>
        s.command.toLowerCase().includes(q) ||
        (normalized.length > 0 && (s.label.toLowerCase().includes(normalized) || s.description.toLowerCase().includes(normalized))),
    ).slice(0, 3);
    for (const skill of matchedSkills) out.push({ kind: "skill", skill });

    if (!q.startsWith("/")) {
      const seenTitles = new Set<string>();
      for (const c of recentChats) {
        const title = sentenceChatTitle(c.title, c.named);
        const key = title.toLowerCase();
        if (seenTitles.has(key) || !key.includes(q)) continue;
        seenTitles.add(key);
        out.push({
          kind: "chat",
          id: c.conversation_id,
          title,
          age: compactAge(c.last_at),
          href: `/ask?c=${encodeURIComponent(c.conversation_id)}`,
        });
        if (out.length >= 5) break;
      }
    }
    return out.slice(0, 5);
  }, [draftQuery, recentChats]);

  if (quickMatches.length === 0) return null;

  return (
    <section
      aria-label="Quick matches"
      data-testid="ask-quick-jump"
      className="mt-3 rounded-xl border border-border bg-surface/85 py-1.5 plx-panel-animate"
    >
      <p className="px-3 pb-1 text-[11px] font-semibold tracking-[0.02em] text-faint">
        Matching skills and recent chats
      </p>
      <ul className="divide-y divide-border/50">
        {quickMatches.map((m) =>
          m.kind === "skill" ? (
            <li key={`skill-${m.skill.id}`}>
              <button
                type="button"
                onClick={() => {
                  if (/\s$/.test(m.skill.prompt) && onPrefill) {
                    onPrefill(m.skill.prompt);
                  } else {
                    onAsk(m.skill.prompt);
                  }
                }}
                className="group flex w-full items-center gap-2.5 px-3 py-2 text-left text-[13px] transition-colors hover:bg-hover cursor-pointer"
              >
                <Terminal className="size-3.5 shrink-0 text-accent" strokeWidth={2} aria-hidden />
                <span className="shrink-0 font-mono text-[12px] font-medium text-accent">{m.skill.command}</span>
                <span className="min-w-0 flex-1 truncate text-muted group-hover:text-fg">{m.skill.description}</span>
                <ArrowRight className="size-3.5 shrink-0 text-faint opacity-0 transition-opacity group-hover:opacity-100" strokeWidth={2} aria-hidden />
              </button>
            </li>
          ) : (
            <li key={`chat-${m.id}`}>
              <Link
                prefetch={false}
                href={m.href}
                className="group flex w-full items-center gap-2.5 px-3 py-2 text-left text-[13px] transition-colors hover:bg-hover"
              >
                <MessageSquare className="size-3.5 shrink-0 text-muted" strokeWidth={2} aria-hidden />
                <span className="min-w-0 flex-1 truncate font-medium text-fg">{m.title}</span>
                {m.age && <span className="shrink-0 text-[11px] text-faint tabular-nums">{m.age}</span>}
              </Link>
            </li>
          ),
        )}
      </ul>
    </section>
  );
}
