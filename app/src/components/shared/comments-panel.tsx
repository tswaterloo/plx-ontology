"use client";
// Comments on a shared item. Typing @ offers colleagues; each one mentioned who can open the
// item gets a notice in the app; anyone mentioned who can't is named back, not notified.
import { useCallback, useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { getAutopilotColleagues } from "@/lib/api";
import { plainError } from "@/lib/errors";
import { formatDateTime as formatDate } from "@/lib/format";
import { addComment, editComment, getComments, type SharedComment } from "@/lib/shared/api";
import type { ViewAsPeople } from "@/lib/types";
import { Avatar } from "./person";

type Person = NonNullable<ViewAsPeople["people"]>[number];

export function mentionQuery(text: string, caret: number): string | null {
  const m = /(^|\s)@([^\s@]{0,40})$/.exec(text.slice(0, caret));
  return m ? m[2] : null;
}

function quoteOf(anchor?: string | null): string {
  if (!anchor) return "";
  try {
    return String((JSON.parse(anchor) as { quote?: string }).quote ?? "");
  } catch {
    return anchor;
  }
}

export function CommentsPanel({
  itemId,
  canComment,
  draftAnchor,
  onAnchorUsed,
  refreshKey,
}: {
  itemId: string;
  canComment: boolean;
  draftAnchor: { quote: string; rel?: unknown } | null;
  onAnchorUsed: () => void;
  refreshKey?: number;
}) {
  const [comments, setComments] = useState<SharedComment[]>([]);
  const [people, setPeople] = useState<Person[]>([]);
  const [text, setText] = useState("");
  const [caret, setCaret] = useState(0);
  const [mentions, setMentions] = useState<Person[]>([]);
  const [notShared, setNotShared] = useState<string[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const load = useCallback(() => {
    getComments(itemId).then((c) => setComments(c.comments), (e) => setError(plainError(e)));
  }, [itemId]);
  useEffect(() => {
    load();
    const t = setInterval(load, 5000);
    return () => clearInterval(t);
  }, [load, refreshKey]);
  useEffect(() => {
    if (canComment) getAutopilotColleagues().then((p) => setPeople(p.people ?? []), () => setPeople([]));
  }, [canComment]);
  const q = mentionQuery(text, caret);
  const suggest = useMemo(
    () => (q === null ? [] : people.filter((p) => p.name.toLowerCase().includes(q.toLowerCase())).slice(0, 8)),
    [q, people],
  );
  const pickMention = (p: Person) => {
    const before = text.slice(0, caret).replace(/@([^\s@]*)$/, `@${p.name} `);
    setText(before + text.slice(caret));
    setCaret(before.length);
    setMentions((m) => (m.some((x) => x.key === p.key) ? m : [...m, p]));
  };
  const post = async () => {
    setBusy(true);
    setError(null);
    try {
      const used = mentions.filter((p) => text.includes(`@${p.name}`)).map((p) => p.key);
      const got = await addComment(itemId, { body: text, mentions: used, anchor: draftAnchor ? JSON.stringify(draftAnchor) : undefined });
      setComments(got.comments);
      setNotShared(got.not_shared);
      setText("");
      setMentions([]);
      onAnchorUsed();
    } catch (e) {
      setError(plainError(e));
    } finally {
      setBusy(false);
    }
  };
  const resolve = async (c: SharedComment) => {
    try {
      setComments((await editComment(itemId, c.id, { resolved: !c.resolved_at })).comments);
    } catch (e) {
      setError(plainError(e));
    }
  };

  return (
    <div className="space-y-3" data-testid="shared-comments">
      <ul className="space-y-2">
        {comments.length === 0 && <li className="py-2 text-[13px] text-muted">No comments yet. Select text in the item to comment on it, or write below.</li>}
        {comments.map((c) => (
          <li key={c.id} className={`rounded-xl border border-border bg-bg px-3.5 py-3 ${c.resolved_at ? "opacity-60" : ""}`} data-testid="shared-comment">
            <div className="flex items-center gap-2">
              <Avatar name={c.author_name} size={24} />
              <span className="min-w-0 flex-1 truncate text-[13px] font-medium text-fg">{c.author_name}</span>
              <span className="shrink-0 text-[11.5px] text-faint">{formatDate(c.created_at)}</span>
            </div>
            {quoteOf(c.anchor) && <p className="mt-1 border-l-2 border-border-strong pl-2 text-[12px] italic text-muted">{quoteOf(c.anchor)}</p>}
            <p className="mt-1 whitespace-pre-wrap text-[13px] text-fg">{c.body}</p>
            {canComment && (
              <button type="button" onClick={() => void resolve(c)} className="mt-1 text-[11.5px] text-muted hover:text-fg">
                {c.resolved_at ? "Reopen" : "Resolve"}
              </button>
            )}
          </li>
        ))}
      </ul>
      {canComment && (
        <div className="relative space-y-2">
          {draftAnchor?.quote && <p className="border-l-2 border-accent pl-2 text-[12px] italic text-muted">{draftAnchor.quote}</p>}
          <textarea
            value={text}
            onChange={(e) => {
              setText(e.target.value);
              setCaret(e.target.selectionStart);
            }}
            onSelect={(e) => setCaret((e.target as HTMLTextAreaElement).selectionStart)}
            placeholder="Comment, or @ to mention someone"
            rows={3}
            data-testid="shared-comment-input"
            className="w-full resize-y rounded-xl border border-border-strong bg-bg px-2.5 py-2 text-[13px] text-fg outline-none placeholder:text-faint focus:border-accent/60"
          />
          {suggest.length > 0 && (
            <ul className="absolute z-10 w-64 rounded-lg border border-border bg-bg p-1 shadow-[0_12px_32px_-8px_rgb(0_0_0/0.22)]" role="listbox" data-testid="shared-mention-list">
              {suggest.map((p) => (
                <li key={p.key}>
                  <button type="button" onMouseDown={(e) => e.preventDefault()} onClick={() => pickMention(p)} className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-[13px] hover:bg-hover">
                    <Avatar name={p.name} size={20} />
                    {p.name}
                  </button>
                </li>
              ))}
            </ul>
          )}
          <div className="flex justify-end">
            <Button size="sm" disabled={busy || !text.trim()} onClick={() => void post()} data-testid="shared-comment-post">
              Comment
            </Button>
          </div>
        </div>
      )}
      {notShared.length > 0 && (
        <p className="text-[12px] text-muted" data-testid="shared-comment-not-shared">
          {notShared.join(", ")} can&apos;t open this item, so {notShared.length === 1 ? "wasn't" : "weren't"} notified. Share it with them first.
        </p>
      )}
      {error && <p className="text-[12px] text-late">{error}</p>}
    </div>
  );
}
