import { useEffect, useRef, useState } from "react";
import { getSource } from "@/lib/api";
import { plainError } from "@/lib/errors";
import type { SourceView } from "@/lib/types";

// Source text offsets count Python characters, not UTF-16 code units. Check
// each slice once, without scanning the whole accumulated document again.
function contiguous(page: SourceView, offset: number) {
  if (page.text_offset !== offset || typeof page.text !== "string" || !page.text || page.query) return false;
  if (page.next_offset == null) return true;
  const end = offset + Array.from(page.text).length;
  return Number.isSafeInteger(page.next_offset) && page.next_offset === end;
}

type Pages = { first: SourceView; text: string; next: number | null };

// Keep the first view for title, fields, custody and citations. Only the
// accumulated text and continuation belong to the paginated response.
export function useSourcePages(handle: string, first: SourceView | null) {
  const [pages, setPages] = useState<Pages | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [more, setMore] = useState(false);
  const pending = useRef<AbortController | null>(null);
  useEffect(() => {
    setPages(null);
    setErr(null);
    setMore(false);
    return () => {
      pending.current?.abort();
      pending.current = null;
    };
  }, [handle, first]);

  const current = pages && pages.first === first ? pages : null;
  const text = current ? current.text : first?.text ?? "";
  const next = current ? current.next : first?.next_offset ?? null;
  async function loadMore() {
    if (!first || next == null || pending.current) return;
    const ctl = new AbortController();
    pending.current = ctl;
    setMore(true);
    setErr(null);
    try {
      if (!current && !contiguous(first, 0)) throw new Error();
      const page = await getSource(handle, next, ctl.signal);
      if (ctl.signal.aborted) return;
      if (!first.handle || page.handle !== first.handle || page.system !== first.system ||
          page.changed_since !== first.changed_since || (page.as_of ?? null) !== (first.as_of ?? null) ||
          !contiguous(page, next)) throw new Error();
      setPages({ first, text: text + page.text, next: page.next_offset ?? null });
    } catch (error) {
      if (!ctl.signal.aborted) setErr(plainError(error));
    } finally {
      if (pending.current === ctl) {
        pending.current = null;
        setMore(false);
      }
    }
  }
  return { text, next, err, more, loadMore };
}
