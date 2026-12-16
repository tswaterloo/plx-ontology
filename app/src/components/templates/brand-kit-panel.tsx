"use client";

import { Building2, Check, Loader2 } from "@/lib/icons";
import { useEffect, useRef, useState } from "react";
import { refusal } from "@/components/templates";
import { onViewingAs, viewingAs } from "@/lib/view-as";
import { deleteBrandLogo, saveBrandKit } from "./studio-api";
import { isSafeLogoDataUrl, validateAndReadLogoFile, type BrandKit } from "./studio-types";

export interface BrandKitPanelProps {
  kit: BrandKit | null;
  loading?: boolean;
  onUpdated: (next: BrandKit) => void;
}

/** Workspace Settings style Brand & Logo configuration (hairline rows, zero card clutter). */
export function BrandKitPanel({ kit, loading = false, onUpdated }: BrandKitPanelProps) {
  const [companyName, setCompanyName] = useState(kit?.company_name ?? "");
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
  }, [kit]);

  // Fail closed while loading, in View-As, or when server did not grant edit permission.
  const canEdit = Boolean(!loading && !inViewAs && kit?.can_edit);
  const isBusy = saving || removingLogo;
  const safeLogoSrc = isSafeLogoDataUrl(logoDataUrl) ? logoDataUrl.trim() : null;
  const displayCompany = companyName.trim() || "Company logo";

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
      // Preserve an unsaved name edit when clearing only the logo.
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
    busyRef.current = true;
    setSaving(true);
    try {
      const updated = await saveBrandKit({
        company_name: companyName.trim(),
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
          className="text-[15px] font-semibold text-fg"
        >
          Company logo
        </h2>
        <p className="mt-1 text-[13px] leading-5 text-muted">
          {loading
            ? "Loading workspace brand settings..."
            : "The company's own logo and name. Ask may use the logo in a file it makes when it fits; how a file looks is up to the file."}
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
            <p className="mt-0.5 text-[12px] text-muted">How the company is named.</p>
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
