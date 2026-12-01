"use client";

import { ThemeProvider as NextThemes } from "next-themes";
import { useEffect } from "react";

export function ThemeProvider({ children, nonce }: { children: React.ReactNode; nonce?: string }) {
  useEffect(() => {
    const root = document.documentElement;
    root.classList.remove("dark");
    root.style.colorScheme = "light";
    try {
      if (localStorage.getItem("theme") !== "light") {
        localStorage.setItem("theme", "light");
      }
    } catch {
      /* private browsing */
    }
  }, []);
  return (
    <NextThemes attribute="class" forcedTheme="light" defaultTheme="light" enableSystem={false} disableTransitionOnChange nonce={nonce}>
      {children}
    </NextThemes>
  );
}

export function ThemeToggle(_props: { className?: string }) {
  return null;
}
