// The app's Content-Security-Policy. A fresh nonce per request (src/proxy.ts)
// lets Next.js stamp its own scripts and inline styles; nothing else inline
// may run, and 'strict-dynamic' lets only those trusted scripts load chunks.
// connect-src: the app's own API plus Microsoft sign-in (MSAL token calls).

export const MICROSOFT_LOGIN = "https://login.microsoftonline.com";

export function buildCsp(nonce: string, { dev = false }: { dev?: boolean } = {}): string {
  if (!/^[A-Za-z0-9+/=_-]{16,}$/.test(nonce)) throw new Error("bad nonce");
  return [
    "default-src 'self'",
    // 'unsafe-eval' only in development (React's dev tooling); never in production.
    `script-src 'self' 'nonce-${nonce}' 'strict-dynamic'${dev ? " 'unsafe-eval'" : ""}`,
    `style-src 'self' 'nonce-${nonce}'`,
    // blob: a file the reader opened (fetched with their sign-in, checked by the server) is shown
    // from a blob URL the app made itself: a PDF in a frame, an image (components/files.tsx)
    "img-src 'self' data: blob:",
    "font-src 'self'",
    `connect-src 'self' ${MICROSOFT_LOGIN}`,
    // blob: only: Chrome hands a PDF in a frame to its viewer as plugin content, which object-src
    // governs (a blob frame inherits this policy); blob URLs are made by the app's own scripts
    "object-src blob:",
    // MSAL's silent token renewal runs in a hidden iframe; blob: a PDF the reader opened;
    // 'self': a designed report page (/api/instruct/files/<id>/report.html), served with its
    // own policy (no script, inline styles only) and framed sandboxed without scripts
    `frame-src 'self' ${MICROSOFT_LOGIN} blob:`,
    "frame-ancestors 'none'",
    "base-uri 'self'",
    "form-action 'self'",
  ].join("; ");
}
