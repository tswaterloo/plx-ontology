"use client";

import { Pin, PinOff } from "@/lib/icons";
import { useAuth } from "@/components/auth";
import { useW } from "@/app/(w)/shell";
import { cn } from "@/lib/cn";
import {
  isValidSidebarPinHref,
  SIDEBAR_PINS_MAX,
  useSidebarPins,
  type SidebarPinKind,
} from "@/lib/sidebar-pins";

export function readerKeyFromAuth(me: { principal?: string | null; email?: string | null } | null | undefined): string | null {
  return me?.principal ?? me?.email ?? null;
}

export function SidebarPinButton({
  id,
  label,
  href,
  kind,
  compact = false,
  iconOnly = false,
  className,
  testId,
}: {
  id: string;
  label: string;
  href: string;
  kind: SidebarPinKind;
  compact?: boolean;
  iconOnly?: boolean;
  className?: string;
  testId?: string;
}) {
  const { state } = useAuth();
  const authMe = state.status === "signed-in" ? state.me : null;
  const { tell } = useW();
  const { isPinned, toggle } = useSidebarPins(readerKeyFromAuth(authMe));

  if (!isValidSidebarPinHref(href)) return null;
  const pinned = isPinned(id) || isPinned(href);

  const handleClick = (e: React.MouseEvent<HTMLButtonElement>) => {
    e.stopPropagation();
    const res = toggle({ id, label, href, kind });
    if (res.limitReached) {
      tell({ text: `Sidebar pin limit reached (${SIDEBAR_PINS_MAX}). Unpin an item to add another.` });
      return;
    }
    tell({
      text: res.pinned ? `Pinned "${label}" to sidebar` : `Removed "${label}" from sidebar`,
    });
  };

  return (
    <button
      type="button"
      onClick={handleClick}
      aria-pressed={pinned}
      aria-label={pinned ? `Unpin ${label} from sidebar` : `Pin ${label} to sidebar`}
      title={pinned ? "Unpin from sidebar" : "Pin to sidebar"}
      data-testid={testId}
      className={cn(
        "inline-flex shrink-0 cursor-pointer items-center justify-center gap-1.5 rounded-md border transition-[background-color,border-color,color,transform] duration-150 ease-[cubic-bezier(0.22,1,0.36,1)] active:scale-[0.97] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50",
        iconOnly
          ? compact
            ? "size-7"
            : "size-8"
          : compact
            ? "h-7 px-2 text-[12px] font-medium"
            : "h-8 px-2.5 text-[12.5px] font-medium",
        pinned
          ? "border-accent/40 bg-accent-soft text-accent hover:bg-hover"
          : "border-border bg-bg text-muted hover:border-border-strong hover:bg-hover hover:text-fg",
        className,
      )}
    >
      {pinned ? (
        <PinOff className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
      ) : (
        <Pin className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
      )}
      {!iconOnly && <span>{pinned ? "Pinned" : "Pin to sidebar"}</span>}
    </button>
  );
}
