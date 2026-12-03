"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useEffect, useState } from "react";
import { useAuth } from "@/components/auth";
import { OnboardingChecklist } from "@/components/onboarding-checklist";
import { RoleGuide } from "@/components/role-guide";
import { Toolbar } from "@/components/ui/toolbar";
import { PageIntro } from "@/components/ui/page-intro";
import { cn } from "@/lib/cn";
import { desktopBridge } from "@/lib/desktop";
import { GUIDES, defaultRoleForViewer, guideFor, guideLabel, roleKey, type GuideRole } from "@/lib/onboarding";

// Help: the first-week guide per role (what the Workbench does for you, how to ask, how
// Assist opt-in works, how to give feedback) with the week-one checklist. The role comes
// from ?role=, else the one this reader picked last time in this browser, else their own role.
/** What a person can tell the Ask to do, one line each, in the words they would type. */
const TELL = [
  "From now on, keep answers short. Memory keeps it; correct or forget it there.",
  "Stop drafting replies to news@supplier.com. Always cc ana@company.com on supplier emails. Assist follows both.",
  "Save a template for chasing a late PO. Use my late PO template for the oldest late PO.",
  "Write a one-page memo of our late POs and email it to Ana as a Word file.",
  "Make that a Word document and save it beside the March price list in SharePoint.",
  "Rewrite this in my style: ...",
];

export default function HelpPage() {
  return (
    <Suspense>
      <Help />
    </Suspense>
  );
}

function Help() {
  const { state } = useAuth();
  const me = state.status === "signed-in" ? state.me : null;
  const principal = me?.principal ?? null;
  const router = useRouter();
  const asked = useSearchParams().get("role");
  const [role, setRole] = useState<GuideRole | null>(null);
  useEffect(() => {
    if (asked && guideFor(asked)) {
      setRole(asked as GuideRole);
      return;
    }
    if (!me || !principal) return;
    try {
      const kept = window.localStorage.getItem(roleKey(principal));
      if (kept && guideFor(kept)) {
        setRole(kept as GuideRole);
        return;
      }
    } catch {
      /* private mode: pick again */
    }
    const inferred = defaultRoleForViewer(me);
    if (inferred) setRole(inferred);
  }, [asked, me, principal]);
  const pick = (r: GuideRole) => {
    setRole(r);
    if (principal) {
      try {
        window.localStorage.setItem(roleKey(principal), r);
      } catch {
        /* private mode */
      }
    }
    router.replace(`/help?role=${r}`, { scroll: false });
  };
  const guide = role ? guideFor(role) : null;
  // the download is offered in the browser only; inside the desktop app it is already installed
  const [inBrowser, setInBrowser] = useState(false);
  useEffect(() => setInBrowser(desktopBridge() === null), []);
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <Toolbar title="Help" heading />
      <PageIntro path="/help" className="mx-auto w-full max-w-[54rem] px-5" />
      <div className="mx-auto w-full max-w-[54rem] space-y-5 overflow-y-auto px-5 py-5">
        <section aria-labelledby="help-role" className="rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs space-y-2.5">
          <h2 id="help-role" className="text-[14px] font-semibold text-fg">
            Your role
          </h2>
          <p className="text-[12.5px] text-muted">Pick the work you do most. You can switch to read another role&apos;s guide at any time.</p>
          <div role="radiogroup" aria-labelledby="help-role" className="flex flex-wrap gap-1.5">
            {GUIDES.map((g) => (
              <button
                key={g.role}
                type="button"
                role="radio"
                aria-checked={role === g.role}
                onClick={() => pick(g.role)}
                className={cn(
                  "h-7 rounded-md border border-border px-2.5 text-[12px] cursor-pointer",
                  role === g.role ? "bg-[color-mix(in_srgb,var(--fg)_8%,transparent)] font-medium text-fg" : "text-muted hover:bg-hover hover:text-fg",
                )}
                data-testid={`help-role-${g.role}`}
              >
                {guideLabel(g.role)}
              </button>
            ))}
          </div>
        </section>
        {principal && (
          <div className="rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs">
            <OnboardingChecklist principal={principal} role={role} />
          </div>
        )}
        <section aria-labelledby="help-tell" className="rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs space-y-2" data-testid="help-tell">
          <h2 id="help-tell" className="text-[14px] font-semibold text-fg">
            Tell it, not only ask it
          </h2>
          <p className="text-[12.5px] text-muted">Type these in the Ask box, in your own words. Nothing is sent or saved anywhere until you confirm it.</p>
          <ul className="divide-y divide-border/60 text-[12.5px] text-fg/90">
            {TELL.map((t) => {
              const prompt = t.endsWith(": ...") ? "" : t;
              return (
                <li key={t} className="flex flex-wrap items-baseline justify-between gap-2 py-2 first:pt-0.5 last:pb-0">
                  <span className="min-w-0 flex-1">{t}</span>
                  <Link
                    href={prompt ? `/ask?q=${encodeURIComponent(prompt)}` : "/ask"}
                    className="shrink-0 text-[12px] font-medium text-accent hover:underline"
                  >
                    Try in Ask
                  </Link>
                </li>
              );
            })}
          </ul>
        </section>
        {inBrowser && (
          <section aria-labelledby="help-desktop" className="rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs space-y-1.5" data-testid="help-desktop">
            <h2 id="help-desktop" className="text-[14px] font-semibold text-fg">
              Desktop app
            </h2>
            <p className="text-[12.5px] text-muted">
              The same Workbench in its own window for Windows and Mac, with notifications when something is waiting on you.{" "}
              <a href="/desktop/" className="text-fg underline underline-offset-2" data-testid="help-desktop-download">
                Download the desktop app
              </a>
              . Ask IT to install it for you if your computer asks whether to trust it.
            </p>
          </section>
        )}
        {guide ? (
          <div className="rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs">
            <RoleGuide guide={guide} />
          </div>
        ) : (
          <p className="rounded-[14px] border border-border/70 bg-bg/95 px-5 py-3.5 text-[12.5px] text-muted shadow-xs" data-testid="help-pick">
            Pick a role above to see what the Workbench does for it.
          </p>
        )}
      </div>
    </div>
  );
}
