"use client";
// Version history: each editing session (who edited, when) and each named version. Restoring
// puts the item back as it was in one change everyone sees; that change is itself a new
// version, so nothing is lost.
import { useCallback, useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { plainError } from "@/lib/errors";
import { formatDateTime as formatDate } from "@/lib/format";
import { getVersions, nameVersion, type SharedKind, type SharedVersion } from "@/lib/shared/api";
import { restoreVersion } from "@/lib/shared/roots";
import type { SharedConn } from "@/lib/shared/sync";

export function VersionsPanel({ itemId, kind, conn, canEdit }: { itemId: string; kind: SharedKind; conn: SharedConn | null; canEdit: boolean }) {
  const [versions, setVersions] = useState<SharedVersion[]>([]);
  const [label, setLabel] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [next, setNext] = useState<number | null>(null);
  const load = useCallback(() => {
    getVersions(itemId).then((v) => (setVersions(v.versions), setNext(v.next ?? null)), (e) => setError(plainError(e)));
  }, [itemId]);
  const more = () =>
    next !== null && getVersions(itemId, undefined, next).then((v) => (setVersions((old) => [...old, ...v.versions]), setNext(v.next ?? null)), (e) => setError(plainError(e)));
  useEffect(load, [load]);
  const restore = async (seq: number) => {
    if (!conn) return;
    try {
      await restoreVersion(itemId, kind, conn.doc, seq);
      setTimeout(load, 500);
    } catch (e) {
      setError(plainError(e));
    }
  };
  return (
    <div className="space-y-3" data-testid="shared-versions">
      {canEdit && (
        <div className="flex gap-2">
          <input
            value={label}
            onChange={(e) => setLabel(e.target.value)}
            placeholder="Name this version"
            className="h-8 min-w-0 flex-1 rounded-md border border-border-strong bg-bg px-2.5 text-[13px] outline-none"
          />
          <Button size="sm" variant="secondary" disabled={!label.trim()} onClick={() => void nameVersion(itemId, label).then((v) => (setVersions(v.versions), setLabel("")), (e) => setError(plainError(e)))}>
            Save
          </Button>
        </div>
      )}
      <ul className="space-y-1.5">
        {versions.length === 0 && <li className="text-[12.5px] text-muted">No edits yet.</li>}
        {versions.map((v, i) => (
          <li key={`${v.seq}-${v.label ?? ""}-${i}`} className="flex items-center justify-between gap-2 rounded-md border border-border px-3 py-2 text-[12.5px]">
            <span className="min-w-0">
              <span className="block font-medium text-fg">{v.label ?? formatDate(v.at)}</span>
              <span className="block truncate text-[11.5px] text-muted">
                {v.label ? `${formatDate(v.at)} · ` : ""}
                {v.authors.join(", ")}
                {v.updates ? ` · ${v.updates} edit${v.updates === 1 ? "" : "s"}` : ""}
              </span>
            </span>
            {canEdit && conn && i > 0 && (
              <Button size="xs" variant="ghost" onClick={() => void restore(v.seq)}>
                Restore
              </Button>
            )}
          </li>
        ))}
      </ul>
      {next !== null && (
        <Button size="sm" variant="ghost" onClick={() => void more()}>
          Show earlier versions
        </Button>
      )}
      {error && <p className="text-[12px] text-late">{error}</p>}
    </div>
  );
}
