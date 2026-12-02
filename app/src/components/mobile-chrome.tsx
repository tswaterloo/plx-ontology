"use client";

import * as Menu from "@radix-ui/react-dropdown-menu";
import { Search } from "@/lib/icons";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { cn } from "@/lib/cn";
import { useAuth } from "./auth";
import { AccessBanner, DevBanner } from "./brand";
import { useCommandPalette } from "./command-palette";
import { useFeedbackDialog } from "./feedback-dialog";

/** True from 1024 px (the sidebar shows); false before mount. */
export function useDesktopShell(): boolean | null {
  const [on, setOn] = useState<boolean | null>(null);
  useEffect(() => {
    const m = window.matchMedia("(min-width: 1024px)");
    const f = () => setOn(m.matches);
    f();
    m.addEventListener("change", f);
    return () => m.removeEventListener("change", f);
  }, []);
  return on;
}

function initialsOf(name: string) {
  return name
    .split(/\s+/)
    .map((p) => p[0])
    .filter(Boolean)
    .slice(0, 2)
    .join("")
    .toUpperCase();
}

export function Avatar({ name, className }: { name: string; className?: string }) {
  return (
    <span
      className={cn(
        "flex size-7 shrink-0 items-center justify-center rounded-full border border-border-strong bg-surface-2 text-[11px] font-semibold text-fg/90",
        className,
      )}
      aria-hidden
    >
      {initialsOf(name) || "?"}
    </span>
  );
}

export function AccountMenuContent({ name, email, onViewAs }: { name: string; email?: string | null; onViewAs?: () => void }) {
  const { signOut } = useAuth();
  const router = useRouter();
  const feedback = useFeedbackDialog();
  const itemClass = "flex cursor-pointer items-center rounded-sm px-2 py-1.5 text-row outline-none data-[highlighted]:bg-hover";
  const labelClass = "px-2 pt-1 pb-1 text-[11px] font-medium tracking-[0.02em] text-faint";
  return (
    <Menu.Portal>
      <Menu.Content side="top" align="start" sideOffset={6} collisionPadding={8} className="z-50 w-64 rounded-lg border border-border-strong bg-raised p-1.5 shadow-pop" data-testid="account-menu">
        <div className="px-2 py-1.5">
          <p className="truncate text-row font-medium">{name}</p>
          {email && <p className="truncate text-meta text-muted">{email}</p>}
        </div>
        <AccessBanner className="px-2 py-1" />
        <DevBanner className="px-2 py-1" />
        <Menu.Separator className="my-1.5 h-px bg-border" />
        <Menu.Group>
          <Menu.Label className={labelClass}>Workspace</Menu.Label>
          <Menu.Item onSelect={() => router.push("/memory")} className={itemClass} data-testid="memory-open">
            Memory
          </Menu.Item>
          <Menu.Item onSelect={() => router.push("/templates")} className={itemClass} data-testid="templates-open">
            Templates
          </Menu.Item>
          <Menu.Item onSelect={() => router.push("/work-log")} className={itemClass} data-testid="work-log-open">
            Work log
          </Menu.Item>
        </Menu.Group>
        <Menu.Separator className="my-1.5 h-px bg-border" />
        <Menu.Group>
          <Menu.Label className={labelClass}>Support &amp; Admin</Menu.Label>
          <Menu.Item onSelect={feedback.open} className={itemClass}>
            Give feedback
          </Menu.Item>
          <Menu.Item onSelect={() => router.push("/feedback")} className={itemClass}>
            Feedback list
          </Menu.Item>
          <Menu.Item onSelect={() => router.push("/help")} className={itemClass} data-testid="help-open">
            Help for your first week
          </Menu.Item>
          {onViewAs && (
            <Menu.Item onSelect={onViewAs} className={itemClass} data-testid="view-as-open">
              View as someone
            </Menu.Item>
          )}
        </Menu.Group>
        <Menu.Separator className="my-1.5 h-px bg-border" />
        <Menu.Item
          onSelect={async () => {
            if (await signOut()) router.replace("/signin");
          }}
          className={itemClass}
        >
          Sign out
        </Menu.Item>
      </Menu.Content>
    </Menu.Portal>
  );
}

/** Phone: the account button; `quiet` (a title bar full of actions) keeps the demo-sign-in word for wider screens and the menu. */
export function MobileAccount({ quiet }: { quiet?: boolean } = {}) {
  const { state } = useAuth();
  const desktop = useDesktopShell();
  if (state.status !== "signed-in") return null;
  const name = state.me.display_name || "Account";
  return (
    <div className="flex items-center gap-1 lg:hidden">
      {desktop === false && <DevBanner compact className={cn("shrink-0 whitespace-nowrap text-[11px] leading-4", quiet && "max-sm:hidden")} />}
      <Menu.Root>
        <Menu.Trigger aria-label={`Account: ${name}`} className="flex size-9 items-center justify-center rounded cursor-pointer">
          <Avatar name={name} className="size-7 text-[11px]" />
        </Menu.Trigger>
        <AccountMenuContent name={name} email={state.me.email} />
      </Menu.Root>
    </div>
  );
}

/** Phone: the search button for a page's title bar. */
export function MobileSearch() {
  const { open } = useCommandPalette();
  return (
    <button type="button" onClick={open} aria-label="Search or ask" className="flex size-9 items-center justify-center rounded text-accent hover:bg-hover lg:hidden cursor-pointer">
      <Search className="size-5" strokeWidth={2} aria-hidden />
    </button>
  );
}
