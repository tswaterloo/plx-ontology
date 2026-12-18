import localFont from "next/font/local";
import "./legacy.css";
import "./w.css";
import { WShell } from "./shell";

// SF Pro (the Mac's own face) and Segoe UI Variable come first in the stack (w.css); Inter stands
// in where they are missing. The same Inter variable face Google served, from the app's own
// package (no build-time fetch from Google); not preloaded, so a Mac or Windows screen that
// never draws it never downloads it.
const inter = localFont({
  src: "../../../node_modules/@fontsource-variable/inter/files/inter-latin-wght-normal.woff2",
  weight: "100 900",
  style: "normal",
  variable: "--font-w",
  display: "swap",
  preload: false,
});

export default function WLayout({ children }: { children: React.ReactNode }) {
  return (
    <div data-dir="w" className={`${inter.variable} w-app`}>
      <WShell fontClass={inter.variable}>{children}</WShell>
    </div>
  );
}
