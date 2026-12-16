"use client";

import { useEffect } from "react";
import { useRouter } from "next/navigation";
import { SafeBoundary } from "@/components/ui/safe-boundary";
import { Toolbar } from "@/components/ui/toolbar";
import { Library } from "@/components/shared/library";

// The Artifacts page is the library of everything made in Ask and shared (as Claude's own
// artifact gallery: what you created or edited, then what you referenced). It carries no
// templates and no company look (owner 12-14: no house layers). A person's own templates and
// skills, and the company's logo a file may carry, live on the Templates page; an old
// "?tab=templates" or "?tab=brand" link opens them there.

/** A made file as the SharePoint save dialog and Ask's side panel describe it. */
export type ArtifactBadgeType = "Doc" | "Slides" | "Sheet" | "Chart" | "Workflow";
export interface GalleryArtifact {
  id: string;
  title: string;
  subtitle: string;
  subtitleParts: string[];
  type: ArtifactBadgeType;
  date: string | null;
  href: string;
  openLabel: string;
  sourceKind: "chat" | "chart" | "assist";
  pinned?: boolean;
}

/** Where an old Artifacts tab link goes now (null: it stays on the library). */
export function movedTab(search: string, hash: string): string | null {
  let token = "";
  try {
    token = (new URLSearchParams(search).get("tab") ?? "").trim().toLowerCase() || hash.replace(/^#/, "").trim().toLowerCase();
  } catch {
    return null;
  }
  if (token === "brand" || token === "logo" || token === "brand-kit") return "/templates#company-logo";
  if (token === "templates" || token === "templates-skills" || token === "skills") return "/templates";
  return null;
}

export function ArtifactsStudio({ intro }: { intro?: React.ReactNode } = {}) {
  const router = useRouter();
  useEffect(() => {
    const to = movedTab(window.location.search, window.location.hash);
    if (to) router.replace(to);
  }, [router]);

  return (
    <div className="wn flex min-h-0 flex-1 flex-col" data-testid="artifacts-studio">
      <Toolbar heading title="Artifacts" />
      {intro}
      <div className="mx-auto w-full max-w-[1500px] flex-1 px-4 py-6 sm:px-6 lg:px-8">
        <SafeBoundary label="Library">
          <Library />
        </SafeBoundary>
      </div>
    </div>
  );
}
