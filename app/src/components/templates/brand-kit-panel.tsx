"use client";

import { Building2, Check, Loader2 } from "@/lib/icons";
import { useEffect, useRef, useState } from "react";
import { refusal } from "@/components/templates";
import { cn } from "@/lib/cn";
import { onViewingAs, viewingAs } from "@/lib/view-as";
import { deleteBrandLogo, saveBrandKit } from "./studio-api";
import {
  BRAND_ACCENT_PRESETS,
  isSafeLogoDataUrl,
  isValidHexColor,
  validateAndReadLogoFile,
  type BrandKit,
} from "./studio-types";

export interface BrandKitPanelProps {
  kit: BrandKit | null;
  loading?: boolean;
  onUpdated: (next: BrandKit) => void;
}

/** Workspace Settings style Brand & Logo configuration (hairline rows, zero card clutter). */
export function BrandKitPanel({ kit, loading = false, onUpdated }: BrandKitPanelProps) {
  const [companyName, setCompanyName] = useState(kit?.company_name ?? "");
  const [headerText, setHeaderText] = useState(kit?.header_text ?? "");
  const [footerText, setFooterText] = useState(kit?.footer_text ?? "");
  const [accentColor, setAccentColor] = useState(kit?.accent_color ?? "#0f172a");
  const [logoDataUrl, setLogoDataUrl] = useState<string | null>(kit?.logo_data_url ?? null);
  const [logoFilename, setLogoFilename] = useState<string | null>(kit?.logo_filename ?? null);
  const [logoSizeBytes, setLogoSizeBytes] = useState<number>(kit?.logo_size_bytes ?? 0);
  const [logoTouched, setLogoTouched] = useState(false);

  const [inViewAs, setInViewAs] = useState(() => Boolean(viewingAs()));
  const [saving, setSaving] = useState(false);
  const [removingLogo, setRemovingLogo] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [savedNotice, setSavedNotice] = useState(false);

  const fileInputRef = useRef<HTMLInputElement>(null);
  const mountedRef = useRef(true);
  const logoSeqRef = useRef(0);
  const busyRef = useRef(false);
  const skipFormSyncRef = useRef(false);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      logoSeqRef.current += 1;
    };
  }, []);

  useEffect(() => onViewingAs(() => setInViewAs(Boolean(viewingAs()))), []);

  useEffect(() => {
    if (!kit) return;
    logoSeqRef.current += 1;
    setLogoDataUrl(kit.logo_data_url ?? null);
    setLogoFilename(kit.logo_filename ?? null);
    setLogoSizeBytes(kit.logo_size_bytes ?? 0);
    setLogoTouched(false);
    if (skipFormSyncRef.current) {
      skipFormSyncRef.current = false;
      return;
    }
    setCompanyName(kit.company_name ?? "");
    setHeaderText(kit.header_text ?? "");
    setFooterText(kit.footer_text ?? "");
    setAccentColor(kit.accent_color || "#0f172a");
  }, [kit]);

  // Fail closed while loading, in View-As, or when server did not grant edit permission.
  const canEdit = Boolean(!loading && !inViewAs && kit?.can_edit);
  const isBusy = saving || removingLogo;
  const safeLogoSrc = isSafeLogoDataUrl(logoDataUrl) ? logoDataUrl.trim() : null;
  const effectiveAccent = isValidHexColor(accentColor) ? accentColor : "#0f172a";
  const displayCompany = companyName.trim() || "Your Company";
  const displayHeader = headerText.trim() || "Commercial Operations · Quality & Supply";
  const displayFooter = footerText.trim() || "Confidential, prepared for recipient review";

  const handleLogoSelected = async (file: File | null | undefined) => {
    if (!file || !canEdit || busyRef.current) return;
    const seq = ++logoSeqRef.current;
    setError(null);
    setSavedNotice(false);
    try {
      const result = await validateAndReadLogoFile(file);
      if (!mountedRef.current || seq !== logoSeqRef.current) return;
      if (!result.ok) {
        setError(result.error);
        return;
      }
      setLogoDataUrl(result.dataUrl);
      setLogoFilename(result.filename);
      setLogoSizeBytes(result.sizeBytes);
      setLogoTouched(true);
    } catch (err) {
      if (!mountedRef.current || seq !== logoSeqRef.current) return;
      setError(refusal(err));
    }
  };

  const handleRemoveLogo = async () => {
    if (!canEdit || busyRef.current) return;
    setError(null);
    setSavedNotice(false);
    logoSeqRef.current += 1;
    if (!kit?.logo_data_url) {
      setLogoDataUrl(null);
      setLogoFilename(null);
      setLogoSizeBytes(0);
      setLogoTouched(true);
      return;
    }
    busyRef.current = true;
    setRemovingLogo(true);
    try {
      const updated = await deleteBrandLogo();
      if (!mountedRef.current) return;
      // Preserve any unsaved text/accent edits when clearing only the logo.
      setLogoDataUrl(updated.logo_data_url ?? null);
      setLogoFilename(updated.logo_filename ?? null);
      setLogoSizeBytes(updated.logo_size_bytes ?? 0);
      setLogoTouched(false);
      skipFormSyncRef.current = true;
      onUpdated(updated);
      setSavedNotice(true);
    } catch (err) {
      if (mountedRef.current) setError(refusal(err));
    } finally {
      busyRef.current = false;
      if (mountedRef.current) setRemovingLogo(false);
    }
  };

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!canEdit || busyRef.current) return;
    setError(null);
    setSavedNotice(false);
    if (!isValidHexColor(accentColor)) {
      setError("Accent color must be a 6-digit hex code such as #0f172a.");
      return;
    }
    busyRef.current = true;
    setSaving(true);
    try {
      const updated = await saveBrandKit({
        company_name: companyName.trim(),
        header_text: headerText.trim(),
        footer_text: footerText.trim(),
        accent_color: accentColor.trim().toLowerCase(),
        ...(logoTouched
          ? { logo_data_url: logoDataUrl ?? "", logo_filename: logoFilename ?? null }
          : {}),
      });
      if (!mountedRef.current) return;
      onUpdated(updated);
      setLogoTouched(false);
      setSavedNotice(true);
    } catch (err) {
      if (mountedRef.current) setError(refusal(err));
    } finally {
      busyRef.current = false;
      if (mountedRef.current) setSaving(false);
    }
  };

  const inputClass =
    "h-9 w-full rounded-md border border-border bg-bg px-3 text-[13px] text-fg placeholder:text-faint transition-colors focus:border-fg focus:outline-none disabled:opacity-60";

  return (
    <section
      aria-labelledby="brand-kit-heading"
      data-testid="brand-kit-panel"
      className="max-w-[820px]"
    >
      <div className="pb-5">
        <h2
          id="brand-kit-heading"
          className="text-[18px] font-semibold tracking-[-0.02em] text-fg"
        >
          Brand &amp; Logo
        </h2>
        <p className="mt-1 text-[13px] leading-5 text-muted">
          {loading
            ? "Loading workspace brand settings..."
            : "Configure the company logo, letterhead text, and accent color applied across generated documents and templates."}
        </p>
      </div>

      <form
        onSubmit={handleSave}
        data-testid="brand-kit-form"
        className="divide-y divide-border border-t border-border"
      >
        {/* Row 1: Company Logo */}
        <div className="grid grid-cols-1 gap-4 py-5 sm:grid-cols-[220px_minmax(0,1fr)] sm:items-start">
          <div>
            <p className="text-[13px] font-medium text-fg">Company logo</p>
            <p className="mt-0.5 text-[12px] leading-[1.45] text-muted">
              PNG, JPEG, WEBP, or clean SVG up to 512 KB.
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-4">
            <div className="flex size-14 shrink-0 items-center justify-center overflow-hidden rounded-md border border-border bg-surface">
              {safeLogoSrc ? (
                <img
                  src={safeLogoSrc}
                  alt={displayCompany}
                  className="max-h-11 max-w-11 object-contain"
                  data-testid="brand-kit-thumb"
                />
              ) : (
                <Building2 className="size-5 text-faint" aria-hidden />
              )}
            </div>
            <div className="min-w-0 flex-1 space-y-1.5">
              <div className="flex flex-wrap items-center gap-2">
                <input
                  ref={fileInputRef}
                  type="file"
                  accept=".png,.jpg,.jpeg,.webp,.svg,image/png,image/jpeg,image/webp,image/svg+xml"
                  className="sr-only"
                  disabled={!canEdit || isBusy}
                  data-testid="brand-logo-input"
                  onChange={(e) => {
                    void handleLogoSelected(e.target.files?.[0]);
                    e.target.value = "";
                  }}
                />
                <button
                  type="button"
                  disabled={!canEdit || isBusy}
                  onClick={() => fileInputRef.current?.click()}
                  data-testid="brand-logo-upload-btn"
                  className="inline-flex h-8 cursor-pointer items-center rounded-md border border-border bg-bg px-3 text-[12.5px] font-medium text-fg transition-colors hover:border-border-strong hover:bg-hover disabled:cursor-not-allowed disabled:opacity-50"
                >
                  {safeLogoSrc ? "Replace logo" : "Upload logo"}
                </button>
                {safeLogoSrc && (
                  <button
                    type="button"
                    disabled={!canEdit || isBusy}
                    onClick={handleRemoveLogo}
                    aria-label="Remove company logo"
                    data-testid="brand-logo-remove-btn"
                    className="inline-flex h-8 cursor-pointer items-center px-2 text-[12.5px] text-muted transition-colors hover:text-late disabled:cursor-not-allowed disabled:opacity-50"
                  >
                    {removingLogo ? "Removing..." : "Remove"}
                  </button>
                )}
              </div>
              <p className="truncate font-mono text-[11.5px] text-faint">
                {logoFilename && safeLogoSrc
                  ? `${logoFilename}${logoSizeBytes > 0 ? ` · ${Math.max(1, Math.round(logoSizeBytes / 1024))} KB` : ""}`
                  : "No logo uploaded"}
              </p>
            </div>
          </div>
        </div>

        {/* Row 2: Company Name */}
        <div className="grid grid-cols-1 gap-4 py-5 sm:grid-cols-[220px_minmax(0,1fr)] sm:items-center">
          <div>
            <label htmlFor="brand-company-name" className="text-[13px] font-medium text-fg">
              Company name
            </label>
            <p className="mt-0.5 text-[12px] text-muted">Shown in document headers and exports.</p>
          </div>
          <input
            id="brand-company-name"
            type="text"
            value={companyName}
            onChange={(e) => {
              setCompanyName(e.target.value);
              setSavedNotice(false);
            }}
            disabled={!canEdit}
            maxLength={120}
            placeholder="Northstar Manufacturing Inc."
            data-testid="brand-company-name"
            className={inputClass}
          />
        </div>

        {/* Row 3: Document Header */}
        <div className="grid grid-cols-1 gap-4 py-5 sm:grid-cols-[220px_minmax(0,1fr)] sm:items-center">
          <div>
            <label htmlFor="brand-header-text" className="text-[13px] font-medium text-fg">
              Document header
            </label>
            <p className="mt-0.5 text-[12px] text-muted">Tagline, department, or address line.</p>
          </div>
          <input
            id="brand-header-text"
            type="text"
            value={headerText}
            onChange={(e) => {
              setHeaderText(e.target.value);
              setSavedNotice(false);
            }}
            disabled={!canEdit}
            maxLength={240}
            placeholder="Commercial Operations · ISO Quality Certified"
            data-testid="brand-header-text"
            className={inputClass}
          />
        </div>

        {/* Row 4: Document Footer */}
        <div className="grid grid-cols-1 gap-4 py-5 sm:grid-cols-[220px_minmax(0,1fr)] sm:items-center">
          <div>
            <label htmlFor="brand-footer-text" className="text-[13px] font-medium text-fg">
              Document footer
            </label>
            <p className="mt-0.5 text-[12px] text-muted">Standard confidentiality or validity line.</p>
          </div>
          <input
            id="brand-footer-text"
            type="text"
            value={footerText}
            onChange={(e) => {
              setFooterText(e.target.value);
              setSavedNotice(false);
            }}
            disabled={!canEdit}
            maxLength={240}
            placeholder="Confidential, prices valid 30 days from quote date"
            data-testid="brand-footer-text"
            className={inputClass}
          />
        </div>

        {/* Row 5: Brand Accent Color */}
        <div className="grid grid-cols-1 gap-4 py-5 sm:grid-cols-[220px_minmax(0,1fr)] sm:items-start">
          <div>
            <label htmlFor="brand-accent-input" className="text-[13px] font-medium text-fg">
              Accent color
            </label>
            <p className="mt-0.5 text-[12px] text-muted">Used for subtle header rules and titles.</p>
          </div>
          <div className="space-y-3">
            <div className="flex items-center gap-2.5">
              <input
                type="color"
                value={effectiveAccent}
                disabled={!canEdit}
                onChange={(e) => {
                  setAccentColor(e.target.value);
                  setSavedNotice(false);
                }}
                aria-label="Pick brand accent color"
                className="h-9 w-9 shrink-0 cursor-pointer rounded-md border border-border bg-bg p-0.5 disabled:cursor-not-allowed disabled:opacity-60"
              />
              <input
                id="brand-accent-input"
                type="text"
                value={accentColor}
                disabled={!canEdit}
                onChange={(e) => {
                  setAccentColor(e.target.value);
                  setSavedNotice(false);
                }}
                maxLength={7}
                placeholder="#0f172a"
                data-testid="brand-accent-input"
                className={cn(inputClass, "max-w-[140px] font-mono")}
              />
              <span
                className="font-mono text-[11.5px] text-faint"
                data-testid="brand-kit-accent-badge"
              >
                {effectiveAccent}
              </span>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              {BRAND_ACCENT_PRESETS.map((preset) => {
                const selected = effectiveAccent.toLowerCase() === preset.hex;
                return (
                  <button
                    key={preset.hex}
                    type="button"
                    disabled={!canEdit}
                    onClick={() => {
                      setAccentColor(preset.hex);
                      setSavedNotice(false);
                    }}
                    title={`${preset.label} (${preset.hex})`}
                    aria-label={`Select ${preset.label}`}
                    className={cn(
                      "inline-flex h-7 cursor-pointer items-center gap-1.5 rounded-md border px-2 text-[11.5px] transition-colors disabled:cursor-not-allowed disabled:opacity-50",
                      selected
                        ? "border-fg text-fg font-medium"
                        : "border-border text-muted hover:border-border-strong hover:text-fg",
                    )}
                  >
                    <span
                      className="size-2.5 rounded-full"
                      style={{ backgroundColor: preset.hex }}
                      aria-hidden
                    />
                    <span>{preset.label}</span>
                  </button>
                );
              })}
            </div>
          </div>
        </div>

        {/* Row 6: Letterhead Preview */}
        <div className="grid grid-cols-1 gap-4 py-5 sm:grid-cols-[220px_minmax(0,1fr)] sm:items-start">
          <div>
            <p className="text-[13px] font-medium text-fg">Letterhead preview</p>
            <p className="mt-0.5 text-[12px] leading-[1.45] text-muted">
              Live header and footer layout for exported deliverables.
            </p>
          </div>
          <div
            data-testid="brand-kit-preview-card"
            className="overflow-hidden rounded-md border border-border bg-bg"
          >
            <div className="h-[3px] w-full" style={{ backgroundColor: effectiveAccent }} />
            <div className="space-y-4 p-5">
              <div className="flex items-start justify-between gap-4 border-b border-border pb-3.5">
                <div className="flex min-w-0 items-center gap-3">
                  <div className="flex size-9 shrink-0 items-center justify-center overflow-hidden rounded border border-border bg-surface">
                    {safeLogoSrc ? (
                      <img
                        src={safeLogoSrc}
                        alt={displayCompany}
                        className="max-h-7 max-w-7 object-contain"
                      />
                    ) : (
                      <span
                        className="text-[11px] font-semibold tracking-tight"
                        style={{ color: effectiveAccent }}
                      >
                        {displayCompany.slice(0, 2).toUpperCase()}
                      </span>
                    )}
                  </div>
                  <div className="min-w-0">
                    <p className="truncate text-[13.5px] font-semibold text-fg">{displayCompany}</p>
                    <p className="truncate text-[11.5px] text-muted">{displayHeader}</p>
                  </div>
                </div>
                <span className="shrink-0 font-mono text-[11px] text-muted">Q-2026-01</span>
              </div>

              <div className="space-y-2 py-1">
                <div className="h-2.5 w-40 rounded-sm bg-surface-2" />
                <div className="h-2 w-full rounded-sm bg-surface-2/70" />
                <div className="h-2 w-5/6 rounded-sm bg-surface-2/70" />
              </div>

              <div className="border-t border-border pt-2.5 text-[11px] text-faint">
                {displayFooter}
              </div>
            </div>
          </div>
        </div>

        {/* Action Row */}
        <div className="space-y-3 py-5">
          {error && (
            <p
              role="alert"
              data-testid="brand-kit-error"
              className="rounded-md border border-late/30 bg-late-soft px-3 py-2 text-[12.5px] text-late"
            >
              {error}
            </p>
          )}
          <div className="flex flex-wrap items-center gap-3">
            <button
              type="submit"
              disabled={!canEdit || isBusy}
              data-testid="brand-kit-save"
              className="inline-flex h-8 cursor-pointer items-center gap-2 rounded-md bg-fg px-3.5 text-[13px] font-medium text-bg transition-opacity hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {saving && <Loader2 className="size-3.5 animate-spin" aria-hidden />}
              <span>{saving ? "Saving..." : "Save changes"}</span>
            </button>
            {savedNotice && (
              <span
                role="status"
                data-testid="brand-kit-saved"
                className="inline-flex items-center gap-1 text-[12.5px] font-medium text-ok"
              >
                <Check className="size-3.5" aria-hidden />
                <span>Saved</span>
              </span>
            )}
            {!loading && kit && !canEdit && (
              <span className="text-[12px] text-muted" data-testid="brand-kit-readonly-note">
                {inViewAs
                  ? "Read-only while viewing as someone else."
                  : "Only workspace owners or admins can edit company brand settings."}
              </span>
            )}
          </div>
        </div>
      </form>
    </section>
  );
}
