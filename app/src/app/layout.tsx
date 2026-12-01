import type { Metadata, Viewport } from "next";
import { headers } from "next/headers";
import { AuthProvider } from "@/components/auth";
import { StyleNonce } from "@/components/nonce";
import { ThemeProvider } from "@/components/theme";
import { EARLY_READS_SCRIPT, OS_BOOT_SCRIPT, TICKET_BOOT_SCRIPT } from "@/lib/ticket-boot";
import "@zakisheriff/liquid-glass/styles.css";
import "./globals.css";

export const metadata: Metadata = {
  title: { default: "PLX Workbench", template: "%s · PLX Workbench" },
  description: "Purchase orders, customer orders, suppliers and customers from BC, the Portal, mail, Teams and files.",
  robots: { index: false, follow: false },
  // favicon.ico, icon.svg and apple-icon.png sit beside this file; manifest.ts makes it installable
  applicationName: "PLX Workbench",
  appleWebApp: { capable: true, title: "Workbench", statusBarStyle: "default" },
};

export const viewport: Viewport = {
  width: "device-width",
  initialScale: 1,
  themeColor: "#fbfbfa",
};

export default async function RootLayout({ children }: { children: React.ReactNode }) {
  // Reading the request makes every page render per request, so each gets the
  // proxy's fresh CSP nonce (src/proxy.ts).
  const nonce = (await headers()).get("x-nonce") ?? undefined;
  return (
    <html lang="en-CA" data-theme="light" style={{ colorScheme: "light" }} suppressHydrationWarning>
      <head>
        {/* Signals glisse that glisse/styles.css is already bundled under CSP 'self' (prevents runtime nonceless <style> injection). */}
        <meta id="glisse-styles" />
        {/* Removes an access link's #ticket= before the router records the URL. */}
        <script nonce={nonce} dangerouslySetInnerHTML={{ __html: TICKET_BOOT_SCRIPT }} />
        <script nonce={nonce} dangerouslySetInnerHTML={{ __html: OS_BOOT_SCRIPT }} />
        {/* The sign-in check's reads, started before the app's scripts load (lib/api.ts takeEarly). */}
        <script nonce={nonce} dangerouslySetInnerHTML={{ __html: EARLY_READS_SCRIPT }} />
      </head>
      <body>
        <StyleNonce nonce={nonce} />
        <ThemeProvider nonce={nonce}>
          <AuthProvider>{children}</AuthProvider>
        </ThemeProvider>
      </body>
    </html>
  );
}
