"use client";

import { BookMarked, Eye, FileText, HelpCircle, History, LogOut, MessageSquareWarning } from "@/lib/icons";
import { useCallback, useEffect, useLayoutEffect, useRef } from "react";
import { createPortal } from "react-dom";
import type { ViewingAs } from "@/lib/view-as";
import { GLASS_PRESETS, useGlass } from "./glass";

export function AccountMenuPopup({
  anchorRef,
  va,
  isOwner,
  onClose,
  onNavigate,
  onViewAs,
  onFeedback,
  onSignOut,
}: {
  anchorRef: React.RefObject<HTMLButtonElement | null>;
  va: ViewingAs | null;
  isOwner: boolean;
  onClose: (restoreFocus?: boolean) => void;
  onNavigate: (href: string) => void;
  onViewAs: () => void;
  onFeedback: () => void;
  onSignOut: () => void;
}) {
  const menuGlass = useGlass<HTMLDivElement>(GLASS_PRESETS.panel);
  const menuElRef = useRef<HTMLDivElement | null>(null);
  const setRef = useCallback(
    (el: HTMLDivElement | null) => {
      menuElRef.current = el;
      menuGlass(el);
    },
    [menuGlass],
  );

  useLayoutEffect(() => {
    const anchor = anchorRef.current;
    const menu = menuElRef.current;
    if (!anchor || !menu) return;
    const place = () => {
      const r = anchor.getBoundingClientRect();
      const left = Math.max(8, Math.min(r.left, window.innerWidth - 246));
      const bottom = Math.max(8, window.innerHeight - r.top + 8);
      menu.style.left = `${left.toFixed(1)}px`;
      menu.style.bottom = `${bottom.toFixed(1)}px`;
    };
    place();
    window.addEventListener("resize", place, { passive: true });
    window.addEventListener("scroll", place, { passive: true, capture: true });
    return () => {
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
    };
  }, [anchorRef]);

  useEffect(() => {
    const menu = menuElRef.current;
    menu?.querySelector<HTMLButtonElement>('[role="menuitem"]')?.focus();
    const onPointerDown = (e: PointerEvent) => {
      const t = e.target as Node;
      if (!menuElRef.current?.contains(t) && !anchorRef.current?.contains(t)) {
        onClose(false);
      }
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        onClose(true);
        return;
      }
      const items = [...(menuElRef.current?.querySelectorAll<HTMLButtonElement>('[role="menuitem"]') ?? [])];
      if (!items.length) return;
      const idx = items.indexOf(document.activeElement as HTMLButtonElement);
      if (e.key === "ArrowDown") {
        e.preventDefault();
        items[(idx + 1) % items.length]?.focus();
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        items[(idx - 1 + items.length) % items.length]?.focus();
      } else if (e.key === "Home") {
        e.preventDefault();
        items[0]?.focus();
      } else if (e.key === "End") {
        e.preventDefault();
        items[items.length - 1]?.focus();
      }
    };
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [anchorRef, onClose]);

  const itemCls =
    "flex h-9 w-full cursor-pointer items-center gap-2.5 rounded-[9px] px-2.5 text-left text-[15px] outline-none hover:bg-[var(--w-select)] focus-visible:bg-[var(--w-select)]";

  const content = (
    <div
      ref={setRef}
      role="menu"
      aria-label="Account and settings"
      data-dir="w"
      className="wn glass menu fixed z-[65] min-w-[230px] rounded-[14px] p-1.5 shadow-[var(--w-shadow-2)]"
    >
      {(
        [
          ["/assist?tab=memory", "Memory", BookMarked],
          ["/templates", "Templates", FileText],
          ["/assist?tab=log", "What it did", History],
          ["/help", "Help", HelpCircle],
        ] as const
      )
        .filter(([href]) => !va || href === "/help")
        .map(([href, label, I]) => (
          <button key={href} type="button" role="menuitem" onClick={() => onNavigate(href)} className={itemCls}>
            <I className="size-4 text-[var(--w-ink-2)]" />
            {label}
          </button>
        ))}
      {isOwner && (
        <button type="button" role="menuitem" onClick={onViewAs} className={itemCls}>
          <Eye className="size-4 text-[var(--w-ink-2)]" />
          View as someone
        </button>
      )}
      <button type="button" role="menuitem" onClick={onFeedback} className={itemCls}>
        <MessageSquareWarning className="size-4 text-[var(--w-ink-2)]" />
        Give feedback
      </button>
      <div role="separator" className="my-1 h-px bg-[var(--w-line)]" />
      <button type="button" role="menuitem" onClick={onSignOut} className={itemCls}>
        <LogOut className="size-4 text-[var(--w-ink-2)]" />
        Sign out
      </button>
    </div>
  );
  return typeof document !== "undefined" ? createPortal(content, document.body) : null;
}
