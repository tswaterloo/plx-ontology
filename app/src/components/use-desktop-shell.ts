"use client";

import { useEffect, useState } from "react";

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
