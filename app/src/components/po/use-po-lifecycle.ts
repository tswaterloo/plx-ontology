"use client";

import { useCallback, useEffect, useState } from "react";
import { readPath } from "@/lib/api";
import { plainError } from "@/lib/errors";
import type { LifecyclePo, PoLifecycle } from "@/lib/po-lifecycle";

export interface PoLifecycleIdentity {
  handle?: string | null;
  supplier?: string | null;
  system?: string | null;
  /** a record id (a record page's own): only the PO whose business row it was read into */
  record?: string | null;
}

export function usePoLifecycle(
  poNumber: string | null,
  own?: (po: LifecyclePo) => boolean,
  identity?: PoLifecycleIdentity,
): { data: PoLifecycle | null; error: string | null; retry: () => void } {
  const [data, setData] = useState<PoLifecycle | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [n, setN] = useState(0);
  const idHandle = identity?.handle ?? null;
  const idSupplier = identity?.supplier ?? null;
  const idSystem = identity?.system ?? null;
  const idRecord = identity?.record ?? null;
  useEffect(() => {
    if (!poNumber) return;
    const ctl = new AbortController();
    setError(null);
    const params = new URLSearchParams({ po: poNumber });
    if (idHandle) params.set("handle", idHandle);
    if (idSupplier) params.set("supplier", idSupplier);
    if (idSystem) params.set("system", idSystem);
    if (idRecord) params.set("record", idRecord);
    readPath<PoLifecycle>(`/api/po/lifecycle?${params.toString()}`, ctl.signal)
      .then((d) => {
        if (ctl.signal.aborted) return;
        if (!d || !Array.isArray(d.items) || !d.items.every((p) => Array.isArray(p?.steps) && Array.isArray(p?.updates)))
          setError("The lifecycle came back in a form this page cannot read.");
        else setData(own ? { ...d, items: d.items.filter(own) } : d);
      })
      .catch((e) => !ctl.signal.aborted && setError(plainError(e)));
    return () => ctl.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps -- `own` is read when the answer lands
  }, [poNumber, idHandle, idSupplier, idSystem, idRecord, n]);
  return { data, error, retry: useCallback(() => setN((x) => x + 1), []) };
}
