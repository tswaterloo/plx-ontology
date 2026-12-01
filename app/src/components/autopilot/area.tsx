"use client";

import { useEffect, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { CustomSwitchesSection } from "@/components/autopilot/custom-switch-builder";
import { EveryoneView } from "@/components/autopilot/prepared";
import { DraftsPanel } from "@/components/autopilot/opt-in";
import { TeamsConnect } from "@/components/autopilot/teams-connect";
import { ErrorNotice } from "@/components/ui/notice";
import type { AutopilotArea as Area } from "@/lib/types";

// The Switches tab of Assist (route /autopilot and /assist?show=switches): AI-prompted
// custom switches on top (with full schedule, event, active window, cooldown, and Off /
// Confirm / Auto controls), followed by built-in defaults and admin visibility.
// Nothing is sent until you confirm it (unless Auto is switched on within your limits).

export function AutopilotView({ area: initial }: { area: Area; onReload?: () => void }) {
  const [area, setArea] = useState(initial);
  useEffect(() => { if (initial?.switches) setArea(initial); }, [initial]);
  const applyArea = (next: Area) => { if (next?.switches) setArea(next); };
  const params = useSearchParams();
  const router = useRouter();
  const linked = params.get("item");
  const autoFocusCreate = params.get("create") === "1";
  useEffect(() => {
    if (params.get("tab") === "audit") router.replace("/assist?show=log");
    else if (linked) router.replace(`/?item=${encodeURIComponent(linked)}`);
  }, [params, router, linked]);
  const admin = area.owner || area.drafts_switched_on != null;
  return (
    <div className="mx-auto w-full max-w-[820px] space-y-5 pb-10" data-testid="autopilot">
      {area.switches?.global_off && <ErrorNotice tone="notice" message="Every autopilot write is switched off. A confirm is recorded and nothing is sent." />}
      {area.switches?.autopilot_off && <ErrorNotice tone="notice" message="The autopilot is switched off on this server: nothing new is prepared." />}
      <CustomSwitchesSection autoFocusCreate={autoFocusCreate} />
      <section aria-labelledby="ap-builtin-defaults" className="rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs space-y-5">
        <div className="space-y-0.5">
          <h2 id="ap-builtin-defaults" className="text-[14px] font-semibold tracking-tight text-fg">
            Built-in defaults
          </h2>
          <p className="text-[12px] text-muted">
            Standard company-wide switches for routine mail, Teams, and order follow-ups.
          </p>
        </div>
        <DraftsPanel area={area} onArea={applyArea} />
        <TeamsConnect />
      </section>
      {admin && (
        <section aria-labelledby="ap-everyone" className="rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs space-y-4">
          <h2 id="ap-everyone" className="text-[15px] font-semibold tracking-tight text-fg">
            Everyone
          </h2>
          <EveryoneView area={area} />
        </section>
      )}
    </div>
  );
}
