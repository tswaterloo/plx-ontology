"use client";

import { useEffect, useMemo, useState } from "react";
import { Check, Code2, Copy, Download, Eye, Maximize2, Workflow, X } from "@/lib/icons";
import { sanitizeSvg } from "@/lib/sanitize-svg";
import { useLater } from "@/lib/use-later";

const TOOLBAR_BTN =
  "inline-flex h-7 items-center gap-1.5 rounded-lg border border-transparent px-2 py-1 text-[12px] font-medium text-muted transition-colors hover:border-border hover:bg-surface-2 hover:text-fg cursor-pointer disabled:opacity-50";

function safeFilename(title: string | null, ext: string): string {
  const base = (title || "diagram")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 60);
  return `${base || "diagram"}.${ext}`;
}

function triggerDownload(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function copyString(text: string): Promise<boolean> {
  try {
    if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fall through to execCommand fallback.
  }
  try {
    const el = document.createElement("textarea");
    el.value = text;
    el.setAttribute("readonly", "");
    el.style.position = "absolute";
    el.style.left = "-9999px";
    document.body.appendChild(el);
    el.select();
    const ok = document.execCommand("copy");
    el.remove();
    return ok;
  } catch {
    return false;
  }
}

export function AskDiagramCard({
  lang,
  source,
}: {
  lang: "svg" | "mermaid";
  source: string;
}) {
  const later = useLater();
  const [showSource, setShowSource] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [copied, setCopied] = useState(false);
  const [exportingPng, setExportingPng] = useState(false);

  const sanitized = useMemo(
    () => (lang === "svg" ? sanitizeSvg(source) : null),
    [lang, source],
  );

  useEffect(() => {
    if (!expanded) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setExpanded(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [expanded]);

  const handleCopy = async () => {
    if (await copyString(source)) {
      setCopied(true);
      later(() => setCopied(false), 1800);
    }
  };

  // Fallback card for mermaid (no mermaid bundle dependency) or invalid/empty SVG.
  if (!sanitized) {
    const label = lang === "mermaid" ? "Mermaid diagram" : "SVG source";
    const ext = lang === "mermaid" ? "mmd" : "txt";
    return (
      <figure
        data-testid="diagram-fallback-code"
        className="min-w-0 max-w-full overflow-hidden rounded-xl border border-border/80 bg-[var(--w-canvas,var(--bg))] shadow-2xs"
      >
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/70 bg-surface/50 px-3 py-1.5">
          <div className="flex items-center gap-1.5 text-[12px] font-medium text-muted">
            <Workflow className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
            <span>{label}</span>
          </div>
          <div className="flex items-center gap-1">
            <button
              type="button"
              onClick={() => void handleCopy()}
              className={TOOLBAR_BTN}
              data-testid="diagram-copy-source"
            >
              {copied ? (
                <Check className="size-3.5 shrink-0 text-ok" strokeWidth={2.2} aria-hidden />
              ) : (
                <Copy className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
              )}
              <span>{copied ? "Copied" : "Copy"}</span>
            </button>
            <button
              type="button"
              onClick={() =>
                triggerDownload(
                  new Blob([source], { type: "text/plain;charset=utf-8" }),
                  safeFilename(label, ext),
                )
              }
              className={TOOLBAR_BTN}
              data-testid="diagram-download-source"
            >
              <Download className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
              <span>Download</span>
            </button>
          </div>
        </div>
        <pre className="max-w-full overflow-x-auto p-3.5 font-mono text-[12.5px] leading-[1.5] text-fg whitespace-pre">
          <code>{source}</code>
        </pre>
      </figure>
    );
  }

  const title = sanitized.title || "Diagram";

  const handleDownloadSvg = () => {
    const blob = new Blob([sanitized.svg], { type: "image/svg+xml;charset=utf-8" });
    triggerDownload(blob, safeFilename(sanitized.title, "svg"));
  };

  const handleDownloadPng = () => {
    if (exportingPng) return;
    setExportingPng(true);
    try {
      const MAX_EDGE = 4096;
      const MAX_PIXELS = 16_000_000;
      const baseW = Math.max(1, sanitized.width);
      const baseH = Math.max(1, sanitized.height);
      const scale = Math.min(
        2,
        MAX_EDGE / Math.max(baseW, baseH),
        Math.sqrt(MAX_PIXELS / (baseW * baseH)),
      );
      const outW = Math.max(1, Math.round(baseW * scale));
      const outH = Math.max(1, Math.round(baseH * scale));
      const svgBlob = new Blob([sanitized.svg], { type: "image/svg+xml;charset=utf-8" });
      const url = URL.createObjectURL(svgBlob);
      const img = new Image();
      img.onload = () => {
        try {
          const canvas = document.createElement("canvas");
          canvas.width = outW;
          canvas.height = outH;
          const ctx = canvas.getContext("2d");
          if (ctx) {
            ctx.fillStyle = "#ffffff";
            ctx.fillRect(0, 0, canvas.width, canvas.height);
            ctx.drawImage(img, 0, 0, outW, outH);
            canvas.toBlob((pngBlob) => {
              if (pngBlob) triggerDownload(pngBlob, safeFilename(sanitized.title, "png"));
              URL.revokeObjectURL(url);
              setExportingPng(false);
            }, "image/png");
            return;
          }
        } catch {
          // Ignore canvas errors in headless environments.
        }
        URL.revokeObjectURL(url);
        setExportingPng(false);
      };
      img.onerror = () => {
        URL.revokeObjectURL(url);
        setExportingPng(false);
      };
      img.src = url;
    } catch {
      setExportingPng(false);
    }
  };

  return (
    <>
      <figure
        data-testid="ask-diagram-card"
        className="min-w-0 max-w-full overflow-hidden rounded-xl border border-border/80 bg-[var(--w-canvas,var(--bg))] shadow-2xs"
      >
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/70 bg-surface/45 px-3 py-1.5">
          <div className="flex min-w-0 items-center gap-2">
            <Workflow className="size-3.5 shrink-0 text-muted" strokeWidth={2} aria-hidden />
            <figcaption className="truncate text-[12.5px] font-medium text-fg">
              {title}
            </figcaption>
            <span className="rounded border border-border/70 bg-bg px-1.5 py-0.5 font-mono text-[10px] font-medium uppercase text-muted">
              SVG
            </span>
          </div>
          <div className="flex flex-wrap items-center gap-1">
            <button
              type="button"
              onClick={handleDownloadSvg}
              className={TOOLBAR_BTN}
              data-testid="diagram-download-svg"
              title="Download SVG"
            >
              <Download className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
              <span>SVG</span>
            </button>
            <button
              type="button"
              onClick={handleDownloadPng}
              disabled={exportingPng}
              className={TOOLBAR_BTN}
              data-testid="diagram-download-png"
              title="Download PNG"
            >
              <Download className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
              <span>{exportingPng ? "PNG..." : "PNG"}</span>
            </button>
            <button
              type="button"
              onClick={() => setExpanded(true)}
              className={TOOLBAR_BTN}
              data-testid="diagram-expand"
              title="Expand diagram"
            >
              <Maximize2 className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
              <span>Expand</span>
            </button>
            <button
              type="button"
              onClick={() => setShowSource((v) => !v)}
              className={TOOLBAR_BTN}
              data-testid="diagram-toggle-source"
              aria-pressed={showSource}
              title={showSource ? "Show diagram" : "Show source"}
            >
              {showSource ? (
                <Eye className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
              ) : (
                <Code2 className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
              )}
              <span>{showSource ? "Diagram" : "Source"}</span>
            </button>
          </div>
        </div>

        {showSource ? (
          <div className="relative" data-testid="diagram-source-view">
            <div className="flex justify-end border-b border-border/60 bg-surface/25 px-3 py-1">
              <button
                type="button"
                onClick={() => void handleCopy()}
                className={TOOLBAR_BTN}
                data-testid="diagram-copy-source"
              >
                {copied ? (
                  <Check className="size-3.5 shrink-0 text-ok" strokeWidth={2.2} aria-hidden />
                ) : (
                  <Copy className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                )}
                <span>{copied ? "Copied" : "Copy source"}</span>
              </button>
            </div>
            <pre className="max-h-[420px] max-w-full overflow-auto p-3.5 font-mono text-[12px] leading-[1.5] text-fg whitespace-pre">
              <code>{source}</code>
            </pre>
          </div>
        ) : (
          <div
            data-testid="diagram-svg-canvas"
            className="overflow-x-auto bg-[var(--w-canvas,var(--bg))] p-4"
            // Safe: strictly sanitized via DOM allowlist in sanitizeSvg().
            dangerouslySetInnerHTML={{ __html: sanitized.svg }}
          />
        )}
      </figure>

      {expanded && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label={title}
          data-testid="diagram-fullscreen-modal"
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4 backdrop-blur-xs sm:p-8"
          onClick={() => setExpanded(false)}
        >
          <div
            className="flex max-h-[92vh] w-full max-w-[1280px] flex-col overflow-hidden rounded-2xl border border-border bg-[var(--w-canvas,var(--bg))] shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between gap-2 border-b border-border/80 bg-surface/60 px-4 py-2.5">
              <div className="flex min-w-0 items-center gap-2">
                <Workflow className="size-4 shrink-0 text-muted" strokeWidth={2} aria-hidden />
                <span className="truncate text-[13.5px] font-semibold text-fg">{title}</span>
              </div>
              <div className="flex items-center gap-1">
                <button
                  type="button"
                  onClick={handleDownloadSvg}
                  className={TOOLBAR_BTN}
                >
                  <Download className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                  <span>SVG</span>
                </button>
                <button
                  type="button"
                  onClick={handleDownloadPng}
                  disabled={exportingPng}
                  className={TOOLBAR_BTN}
                >
                  <Download className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                  <span>{exportingPng ? "PNG..." : "PNG"}</span>
                </button>
                <button
                  type="button"
                  onClick={() => setExpanded(false)}
                  className={TOOLBAR_BTN}
                  data-testid="diagram-modal-close"
                  aria-label="Close diagram"
                >
                  <X className="size-4 shrink-0" strokeWidth={2} aria-hidden />
                </button>
              </div>
            </div>
            <div
              className="min-h-0 flex-1 overflow-auto p-6"
              // Safe: strictly sanitized via DOM allowlist in sanitizeSvg().
              dangerouslySetInnerHTML={{ __html: sanitized.svg }}
            />
          </div>
        </div>
      )}
    </>
  );
}
