"use client";

import { useEffect, useRef, useState } from "react";

type Section = { target: HTMLElement; label: string };

const sectionNode = "h2,h3,p[data-standalone-bold]";
const sectionPath = `[data-answer-prose] .ask-prose > :is(${sectionNode})`;

function sections(turn: HTMLElement): Section[] {
  const nodes = turn.querySelectorAll<HTMLElement>(`[data-answer-complete] ${sectionPath}`);
  const items = Array.from(nodes, (target) => {
    // Read the displayed words, including linked figures. Do not copy citations or links.
    const copy = target.cloneNode(true) as HTMLElement;
    copy.querySelectorAll(".ans-cite, [aria-hidden=true]").forEach((el) => el.remove());
    return { target, label: copy.textContent?.trim() ?? "" };
  }).filter(({ label }) => label);
  // Prefer an authored outline. When there isn't one, the reader already
  // styles standalone bold paragraphs as section titles. Keep their order.
  const headings = items.filter(({ target }) => target.tagName !== "P");
  return headings.length >= 2 ? headings : items;
}

/** The existing question action gap stays the same height when a saved card loads. */
export function TurnSections({ onJump }: { onJump: () => void }) {
  const disclosure = useRef<HTMLDetailsElement>(null);
  const summary = useRef<HTMLElement>(null);
  const [items, setItems] = useState<Section[]>([]);
  const [above, setAbove] = useState(false);
  const [open, setOpen] = useState(false);

  useEffect(() => {
    if (!open) return;
    const closeOutside = (event: PointerEvent) => {
      const control = disclosure.current;
      if (control && event.target instanceof Node && !control.contains(event.target)) control.open = false;
    };
    document.addEventListener("pointerdown", closeOutside, true);
    return () => document.removeEventListener("pointerdown", closeOutside, true);
  }, [open]);

  useEffect(() => {
    const control = disclosure.current;
    const turn = control?.closest<HTMLElement>(".ask-turn-enter");
    if (!turn || !control) return;
    const update = () => {
      const next = sections(turn);
      setItems((old) => old.length === next.length && next.every(({ target, label }, i) =>
        old[i]?.target === target && old[i]?.label === label) ? old : next);
      if (next.length < 2) control.open = false;
    };
    update();
    // The dynamic answer card and its final reveal can both arrive after the question.
    const touchesHeading = (change: MutationRecord) => {
      if (control.contains(change.target)) return false;
      if (change.type === "attributes") return true;
      const el = change.target instanceof Element ? change.target : change.target.parentElement;
      if (el?.closest(sectionPath)) return true;
      return [...Array.from(change.addedNodes), ...Array.from(change.removedNodes)].some((node) =>
        node instanceof Element && (node.matches(sectionNode) || node.querySelector(sectionNode)));
    };
    const observer = new MutationObserver((changes) => {
      if (changes.some(touchesHeading)) update();
    });
    observer.observe(turn, {
      childList: true, subtree: true, characterData: true,
      attributes: true, attributeFilter: ["data-answer-complete", "data-standalone-bold"],
    });
    return () => observer.disconnect();
  }, []);

  function jump({ target }: Section) {
    const control = disclosure.current;
    const turn = control?.closest<HTMLElement>(".ask-turn-enter");
    const thread = turn?.closest<HTMLElement>(".ask-thread-scroll");
    if (!control || !turn || !thread || !turn.contains(target)) return;
    onJump();
    control.open = false;
    const top = target.getBoundingClientRect().top - thread.getBoundingClientRect().top;
    const margin = parseFloat(getComputedStyle(turn).scrollMarginTop) || 0;
    if (!target.hasAttribute("tabindex")) {
      target.tabIndex = -1;
      target.addEventListener("blur", () => target.removeAttribute("tabindex"), { once: true });
    }
    target.focus({ preventScroll: true });
    thread.scrollTop = Math.max(0, Math.min(thread.scrollHeight - thread.clientHeight,
      thread.scrollTop + top - margin));
  }

  return (
    <details
      ref={disclosure}
      hidden={items.length < 2}
      className="absolute right-0 top-full z-20 mt-1.5 text-[13px] text-muted print:hidden"
      onToggle={(e) => {
        const control = e.currentTarget;
        setOpen(control.open);
        const thread = control.closest(".ask-thread-scroll");
        if (!thread || !control.open) return;
        const rect = thread.getBoundingClientRect();
        setAbove(control.getBoundingClientRect().top > rect.top + rect.height / 2);
      }}
      onBlur={(e) => {
        if (e.relatedTarget instanceof Node && !e.currentTarget.contains(e.relatedTarget)) {
          e.currentTarget.open = false;
        }
      }}
      onKeyDown={(e) => {
        if (e.key !== "Escape" || !e.currentTarget.open) return;
        e.stopPropagation();
        e.preventDefault();
        e.currentTarget.open = false;
        summary.current?.focus({ preventScroll: true });
      }}
    >
      <summary ref={summary} className="h-6 cursor-pointer rounded-md px-1 leading-6 hover:text-fg focus-visible:text-fg">
        Sections
      </summary>
      {open && (
        <ol className={`absolute right-0 max-h-[35dvh] w-64 max-w-[65vw] overflow-y-auto overscroll-contain rounded-xl border border-border bg-raised p-1 shadow-pop ${above ? "bottom-full" : "top-full"}`}>
          {items.map((item, i) => (
            <li key={i}>
              <button type="button" aria-label={`${i + 1}. ${item.label}`} className={`flex w-full cursor-pointer gap-2 rounded-lg py-2 pr-2 text-left text-fg hover:bg-hover focus-visible:bg-hover ${item.target.tagName === "H3" ? "pl-5" : "pl-2"}`}
                onClick={() => jump(item)}>
                <span className="shrink-0 tabular-nums text-fg">{i + 1}.</span>
                <span className="min-w-0 [overflow-wrap:anywhere]">{item.label}</span>
              </button>
            </li>
          ))}
        </ol>
      )}
    </details>
  );
}
