"use client";

import * as Dialog from "@radix-ui/react-dialog";
import { ArrowLeft, X } from "@/lib/icons";
import * as React from "react";
import { createPortal } from "react-dom";
import { cn } from "@/lib/cn";

/* ---------- Cross-tree drawer coordinator (prevents Sheet + RecordSheet double-scrim stacking) ---------- */

interface HostDrawerEntry {
  id: string;
  label: string;
  onDismiss: () => void;
}

const hostDrawers: HostDrawerEntry[] = [];
let externalDrawerActive = false;
const coordListeners = new Set<() => void>();

function notifyCoord() {
  for (const fn of coordListeners) fn();
}

function subscribeCoord(fn: () => void) {
  coordListeners.add(fn);
  return () => {
    coordListeners.delete(fn);
  };
}

/**
 * Register a root drawer (e.g. Sheet or NeedSheet) so that if a shell-level RecordSheet opens
 * from a link inside it, this drawer hides its scrim/panel cleanly instead of stacking two glass
 * drawers on top of each other, and restores immediately if the user clicks Back.
 */
export function useHostDrawer(active: boolean, label: string, onDismiss: () => void): { suspended: boolean } {
  const id = React.useId();
  const dismissRef = React.useRef(onDismiss);
  dismissRef.current = onDismiss;
  const labelRef = React.useRef(label);
  labelRef.current = label;

  React.useEffect(() => {
    if (!active) return;
    const entry: HostDrawerEntry = {
      id,
      get label() {
        return labelRef.current;
      },
      onDismiss: () => dismissRef.current(),
    };
    hostDrawers.push(entry);
    notifyCoord();
    return () => {
      const idx = hostDrawers.findIndex((e) => e.id === id);
      if (idx >= 0) hostDrawers.splice(idx, 1);
      notifyCoord();
    };
  }, [active, id]);

  const suspended = React.useSyncExternalStore(
    subscribeCoord,
    () => active && externalDrawerActive,
    () => false,
  );
  return { suspended };
}

/**
 * Used by shell-level RecordSheet to claim the single right-pane slot cleanly.
 * Returns the suspended host drawer's label (when one exists) and a helper to dismiss all.
 */
export function useExternalDrawerClaim(active: boolean): {
  returnLabel: string | null;
  dismissHostDrawers: () => void;
} {
  React.useLayoutEffect(() => {
    if (!active) return;
    externalDrawerActive = true;
    notifyCoord();
    return () => {
      externalDrawerActive = false;
      notifyCoord();
    };
  }, [active]);

  const returnLabel = React.useSyncExternalStore(
    subscribeCoord,
    () => (active && hostDrawers.length > 0 ? hostDrawers[hostDrawers.length - 1].label : null),
    () => null,
  );

  const dismissHostDrawers = React.useCallback(() => {
    const copy = [...hostDrawers];
    for (const h of copy) h.onDismiss();
  }, []);

  return { returnLabel, dismissHostDrawers };
}

/* ---------- In-tree nested Sheet stack (prevents Sheet-inside-Sheet double scrims) ---------- */

interface StackedEntry {
  id: string;
  onClose: () => void;
}

interface SheetStackCtxValue {
  push: (entry: StackedEntry) => void;
  pop: (id: string) => void;
  topId: string | null;
  slotEl: HTMLDivElement | null;
  dismissRoot: () => void;
}

const SheetStackContext = React.createContext<SheetStackCtxValue | null>(null);

/**
 * A right-hand sheet that floats a little off the window's edge on a desktop and fills the
 * screen on a phone, over a light scrim. Esc and the close button close it and return focus
 * to what opened it. `heading` replaces the drawn title (the accessible name stays `title`);
 * `aside` sits beside the close button; `footer` is pinned under the scrolling body.
 *
 * When rendered inside another open `Sheet`, automatically swaps into the parent sheet's
 * navigation stack with a `← Back` button instead of spawning a second stacked glass drawer.
 */
export function Sheet({
  open,
  onOpenChange,
  title,
  heading,
  icon,
  aside,
  description,
  footer,
  children,
  className,
  bodyClassName,
  trigger,
  onBack,
  backLabel = "Back",
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: string;
  heading?: React.ReactNode;
  icon?: React.ReactNode;
  aside?: React.ReactNode;
  description?: string;
  footer?: React.ReactNode;
  children: React.ReactNode;
  className?: string;
  bodyClassName?: string;
  trigger?: React.ReactNode;
  onBack?: () => void;
  backLabel?: string;
}) {
  const parentStack = React.useContext(SheetStackContext);
  const myId = React.useId();

  // If rendered inside an already-open parent Sheet, register onto its stack instead of opening a second Dialog.
  // Depend ONLY on stable `push`/`pop` callbacks (not the whole `parentStack` object) to avoid cleanup loops.
  const parentPush = parentStack?.push;
  const parentPop = parentStack?.pop;
  const closeSelfRef = React.useRef(() => onOpenChange(false));
  closeSelfRef.current = () => onOpenChange(false);

  React.useLayoutEffect(() => {
    if (!parentPush || !parentPop || !open) return;
    parentPush({ id: myId, onClose: () => closeSelfRef.current() });
    return () => parentPop(myId);
  }, [parentPush, parentPop, open, myId]);

  // Root-level state (only active when not nested inside another Sheet)
  const [stack, setStack] = React.useState<StackedEntry[]>([]);
  const [slotEl, setSlotEl] = React.useState<HTMLDivElement | null>(null);

  const push = React.useCallback((entry: StackedEntry) => {
    setStack((prev) => (prev.some((e) => e.id === entry.id) ? prev : [...prev, entry]));
  }, []);
  const pop = React.useCallback((id: string) => {
    setStack((prev) => prev.filter((e) => e.id !== id));
  }, []);

  const dismissRoot = React.useCallback(() => {
    setStack((prev) => {
      for (const e of prev) e.onClose();
      return [];
    });
    onOpenChange(false);
  }, [onOpenChange]);

  const { suspended } = useHostDrawer(Boolean(!parentStack && open), title, dismissRoot);

  // what opened the drawer gets focus back when it closes (a chip, a step, a source line)
  const opener = React.useRef<HTMLElement | null>(null);
  if (!parentStack && open && !opener.current && typeof document !== "undefined") {
    opener.current = document.activeElement as HTMLElement | null;
  }
  React.useEffect(() => {
    if (open) return;
    const t = setTimeout(() => {
      opener.current = null;
    }, 0);
    return () => clearTimeout(t);
  }, [open]);

  const stackCtx = React.useMemo<SheetStackCtxValue>(
    () => ({
      push,
      pop,
      topId: stack.length > 0 ? stack[stack.length - 1].id : null,
      slotEl,
      dismissRoot,
    }),
    [push, pop, stack, slotEl, dismissRoot],
  );

  // Nested Sheet path: render into the parent Sheet's slot with a Back button (zero double scrims!)
  if (parentStack) {
    if (!open || !parentStack.slotEl || parentStack.topId !== myId) return null;
    const handleNestedBack = () => {
      if (onBack) onBack();
      else onOpenChange(false);
    };
    return createPortal(
      <SheetStackContext.Provider value={parentStack}>
        <div className="flex min-h-0 flex-1 flex-col">
          <div className="flex h-[52px] shrink-0 items-center gap-2 border-b border-border pr-2.5 pl-3">
            <button
              type="button"
              onClick={handleNestedBack}
              aria-label={backLabel}
              title={backLabel}
              data-testid="sheet-back"
              className="inline-flex h-8 shrink-0 items-center gap-1 rounded-lg px-2 text-[12.5px] font-medium text-muted transition-colors hover:bg-hover hover:text-fg focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50 cursor-pointer"
            >
              <ArrowLeft className="size-4" strokeWidth={1.9} aria-hidden />
              <span>{backLabel}</span>
            </button>
            <span className="h-4 w-px shrink-0 bg-border" aria-hidden />
            {icon}
            <div className="min-w-0 flex-1 truncate text-[13px] font-medium" title={title}>
              {heading !== undefined ? heading : title}
            </div>
            {aside && <div className="flex shrink-0 items-center gap-0.5">{aside}</div>}
            <button
              type="button"
              onClick={parentStack.dismissRoot}
              aria-label="Close"
              title="Close (Esc)"
              className="flex size-8 shrink-0 items-center justify-center rounded-lg text-muted transition-colors hover:bg-hover hover:text-fg focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50 active:scale-[0.98] cursor-pointer"
            >
              <X className="size-[18px]" strokeWidth={1.8} aria-hidden />
            </button>
          </div>
          <div
            data-sheet-body=""
            className={cn(
              "min-h-0 flex-1 overflow-y-auto overscroll-contain px-5 pt-4 pb-[max(24px,env(safe-area-inset-bottom))]",
              bodyClassName,
            )}
          >
            {children}
          </div>
          {footer && (
            <div className="shrink-0 border-t border-border bg-raised px-5 py-3 pb-[max(12px,env(safe-area-inset-bottom))]">
              {footer}
            </div>
          )}
        </div>
      </SheetStackContext.Provider>,
      parentStack.slotEl,
    );
  }

  const hasChild = stack.length > 0;
  const effectiveOpen = open && !suspended;

  return (
    <Dialog.Root
      open={effectiveOpen}
      onOpenChange={(next) => {
        if (!next) {
          // Closing root dialog cleanly dismisses any stacked children too
          setStack((prev) => {
            for (const e of prev) e.onClose();
            return [];
          });
        }
        onOpenChange(next);
      }}
    >
      {trigger && <Dialog.Trigger asChild>{trigger}</Dialog.Trigger>}
      <Dialog.Portal container={typeof document !== "undefined" ? document.body : undefined}>
        <Dialog.Overlay className="w-scrim fixed inset-0 z-50 bg-[rgba(15,23,42,0.28)] backdrop-blur-[2px] animate-fade-in" />
        <Dialog.Content
          data-dir="w"
          className={cn(
            "fixed inset-0 z-50 flex h-[100dvh] max-h-[100dvh] flex-col overflow-clip bg-raised/95 backdrop-blur-xl shadow-pop animate-fade-in focus:outline-none",
            "sm:inset-y-auto sm:top-2 sm:right-2 sm:left-auto sm:h-auto sm:min-h-[260px] sm:max-h-[calc(100dvh-16px)] sm:w-[min(540px,calc(100vw-16px))] sm:rounded-[16px] sm:border sm:border-border-strong",
            className,
          )}
          data-testid="evidence-drawer"
          onCloseAutoFocus={(e) => {
            const el = opener.current;
            opener.current = null;
            if (el && el !== document.body && document.contains(el)) {
              e.preventDefault();
              el.focus();
            }
          }}
        >
          <SheetStackContext.Provider value={stackCtx}>
            <div className={cn("flex h-[52px] shrink-0 items-center gap-2 border-b border-border pr-2.5", onBack ? "pl-3" : "pl-5", hasChild && "hidden")}>
              {onBack && (
                <>
                  <button
                    type="button"
                    onClick={onBack}
                    aria-label={backLabel}
                    title={backLabel}
                    data-testid="sheet-back"
                    className="inline-flex h-8 shrink-0 items-center gap-1 rounded-lg px-2 text-[12.5px] font-medium text-muted transition-colors hover:bg-hover hover:text-fg focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50 cursor-pointer"
                  >
                    <ArrowLeft className="size-4" strokeWidth={1.9} aria-hidden />
                    <span>{backLabel}</span>
                  </button>
                  <span className="h-4 w-px shrink-0 bg-border" aria-hidden />
                </>
              )}
              {icon}
              <Dialog.Title className={cn("min-w-0 flex-1 truncate text-[13px] font-medium", heading !== undefined && "sr-only")} title={heading === undefined ? title : undefined}>{title}</Dialog.Title>
              {heading !== undefined && <div className="min-w-0 flex-1 truncate text-[13px] font-medium" aria-hidden title={title}>{heading}</div>}
              {aside && <div className="flex shrink-0 items-center gap-0.5">{aside}</div>}
              <Dialog.Close
                aria-label="Close"
                title="Close (Esc)"
                className="flex size-8 shrink-0 items-center justify-center rounded-lg text-muted transition-colors hover:bg-hover hover:text-fg focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50 active:scale-[0.98] cursor-pointer"
              >
                <X className="size-[18px]" strokeWidth={1.8} aria-hidden />
              </Dialog.Close>
            </div>
            <Dialog.Description className="sr-only">{description ?? title}</Dialog.Description>
            <div
              data-sheet-body=""
              className={cn(
                "min-h-0 flex-1 overflow-y-auto overscroll-contain px-5 pt-4 pb-[max(24px,env(safe-area-inset-bottom))]",
                bodyClassName,
                hasChild && "hidden",
              )}
            >
              {children}
            </div>
            {footer && (
              <div className={cn("shrink-0 border-t border-border bg-raised px-5 py-3 pb-[max(12px,env(safe-area-inset-bottom))]", hasChild && "hidden")}>
                {footer}
              </div>
            )}
            <div ref={setSlotEl} className={cn("min-h-0 flex-1 flex-col", hasChild ? "flex" : "hidden")} />
          </SheetStackContext.Provider>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
