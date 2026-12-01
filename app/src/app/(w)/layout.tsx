import { Inter } from "next/font/google";
import "./legacy.css";
import "./w.css";
import { CompanionBot } from "@/components/companion-bot";
import { WShell } from "./shell";

// SF Pro (the Mac's own face) is first in the stack; Inter stands in where it is missing.
const inter = Inter({ subsets: ["latin"], variable: "--font-w", display: "swap" });

export default function WLayout({ children }: { children: React.ReactNode }) {
  return (
    <div data-dir="w" className={`${inter.variable} w-app`}>
      <WShell fontClass={inter.variable}>{children}</WShell>
      <CompanionBot />
    </div>
  );
}
