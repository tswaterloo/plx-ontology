"use client";

import { fastLazy } from "@/lib/fast-lazy";
import { usePathname } from "next/navigation";

/** Whether this reader holds a team grant (a declared full-read grant or the owner): Team approvals. */
export function hasTeamGrant(me: { access_label?: string | null; feedback_admin?: boolean } | null | undefined): boolean {
  return !!(me && (me.access_label || me.feedback_admin));
}

/** Whether this reader sees the reliability alarms and /ops: the owner and the Team readers
 * (the server decides; /api/ops/status answers 403 to anyone else). */
export function isOpsReader(me: { ops_reader?: boolean } | null | undefined): boolean {
  return !!me?.ops_reader;
}

const LazyAdminAlarm = fastLazy(() => import("./shell").then((m) => m.AdminAlarm));

const ADMIN_PATHS = ["/ops", "/data-health", "/feedback", "/notes", "/trust"];

/** The reliability line, loaded on demand only on Admin screens so non-admin routes never bundle the legacy shell. */
export function AdminAlarm() {
  const path = usePathname() ?? "/";
  const isAdmin = ADMIN_PATHS.some((p) => path === p || path.startsWith(`${p}/`));
  return isAdmin ? <LazyAdminAlarm /> : null;
}
