"use client";

import { useAuth } from "@/components/auth";
import { cn } from "@/lib/cn";
import { plainServerNote } from "@/lib/format";

/**
 * The cube mark: a block with one corner cut away, rendered in a restrained architectural
 * platinum/obsidian slate palette that adapts cleanly across dark and light themes. Flat
 * polygons on no tile; the same drawing as the favicon and install icons. Sized in em so
 * it follows the wordmark.
 */
export function CubeMark({ className }: { className?: string }) {
  return (
    <svg viewBox="0 0 20.78 24" className={cn("h-[1.2em] w-auto shrink-0", className)} aria-hidden focusable="false" data-testid="cube-mark">
      <polygon points="10.39,12 15.59,15 10.39,18 5.2,15" className="fill-[#64748b] dark:fill-[#f3f4f6]" />
      <polygon points="10.39,12 5.2,15 5.2,9 10.39,6" className="fill-[#111318] dark:fill-[#4b5563]" />
      <polygon points="10.39,12 15.59,15 15.59,9 10.39,6" className="fill-[#334155] dark:fill-[#9ca3af]" />
      <polygon points="10.39,0 20.78,6 15.59,9 10.39,6 5.2,9 0,6" className="fill-[#64748b] dark:fill-[#f3f4f6]" />
      <polygon points="20.78,18 10.39,24 10.39,18 15.59,15 15.59,9 20.78,6" className="fill-[#111318] dark:fill-[#4b5563]" />
      <polygon points="0,18 10.39,24 10.39,18 5.2,15 5.2,9 0,6" className="fill-[#334155] dark:fill-[#9ca3af]" />
    </svg>
  );
}

/**
 * The wordmark: the architectural cube, then PLX/workbench in Geist Mono with the slash
 * in the theme's accent ink (--brand-slash). Every part after the cube carries data-wm="rest",
 * so the collapsed sidebar can show the cube alone. Sizes are in em, so the sign-in page can scale it.
 */
export function Logo({ className }: { className?: string }) {
  return (
    <span className={cn("inline-flex items-center gap-[0.5em] font-mark text-[14px] leading-5 text-foreground", className)}>
      <CubeMark />
      <span data-wm="rest" className="inline-flex items-baseline">
        <span className="font-semibold tracking-[-0.04em]">PLX</span>
        <span className="px-[0.12em] font-medium text-primary" aria-hidden>/</span>
        <span className="text-[0.93em] font-normal tracking-[-0.01em] text-muted-foreground">workbench</span>
      </span>
    </span>
  );
}

type SignInKind = "microsoft" | "access_link" | "demo";

export function useBanner() {
  const { state } = useAuth();
  const me = state.status === "signed-in" ? state.me : null;
  const mode = me?.auth ?? state.config?.mode;
  const said = me ? me.sign_in : state.config?.sign_in;
  const kind: SignInKind =
    said === "microsoft" || said === "access_link" || said === "demo"
      ? said
      : (me ? me.dev_mode || me.auth !== "entra" : !!mode && mode !== "entra")
        ? "demo"
        : "microsoft";
  const dev = kind === "demo" || (kind === "microsoft" && !!me && (me.dev_mode || me.auth !== "entra"));
  return { dev, link: !dev && kind === "access_link" && !!me, me, access: me?.access_label ?? null };
}

/**
 * How this session signed in, said once in the sidebar. A demo (mock or fixture data, or a
 * test identity): "Demo sign-in", with the full-read label under it when the reader holds
 * the grant; the data label (e.g. FIXTURE) is its tooltip and screen-reader text. A console
 * access link says nothing of the link, only the reader's access label. Microsoft sign-in says nothing here.
 */
export function DevBanner({ className, compact }: { className?: string; compact?: boolean }) {
  const { dev, link, me, access } = useBanner();
  if (link) {
    if (!access) return null;
    return (
      <div role="note" className={cn("text-meta text-muted", className)} data-testid="link-banner">
        {access && (
          <span className={compact ? "sr-only" : "block"} data-testid="access-banner">
            <span className="sr-only">. </span>
            {access}
          </span>
        )}
      </div>
    );
  }
  if (!dev) return null;
  const label = plainServerNote(me?.data_label);
  return (
    <div
      role="note"
      title={["Demo sign-in, not Microsoft: not for staff use", label, access].filter(Boolean).join(". ")}
      className={cn("text-meta text-muted", className)}
      data-testid="dev-banner"
    >
      <span className={compact ? "text-faint" : "font-medium text-fg"}>Demo sign-in</span>
      {label && <span className="sr-only">: {label}</span>}
      {access && (
        <span className={compact ? "sr-only" : "block"} data-testid="access-banner">
          <span className="sr-only">. </span>
          {access}
        </span>
      )}
    </div>
  );
}

/** The full-read label under Microsoft sign-in (DEV mode says it in its own line). */
export function AccessBanner({ className }: { className?: string }) {
  const { dev, link, access } = useBanner();
  if (!access || dev || link) return null;
  return (
    <div role="note" className={cn("text-meta text-muted", className)} data-testid="access-banner">
      {access}
    </div>
  );
}
