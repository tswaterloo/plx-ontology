"use client";

import { usePathname } from "next/navigation";
import { useEffect, useState } from "react";

export const ALERTS_HREF = "/?show=alerts";
export const LATE_HREF = "/?show=late";

/** The location's #fragment, kept current as it changes (a sub-place like /team#workload). */
export function useHash(): string {
  const [hash, setHash] = useState("");
  const path = usePathname();
  useEffect(() => {
    const read = () => setHash(window.location.hash);
    read();
    window.addEventListener("hashchange", read);
    return () => window.removeEventListener("hashchange", read);
  }, [path]);
  return hash;
}
