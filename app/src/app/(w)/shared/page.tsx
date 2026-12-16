"use client";
// Shared items live in the one library on Artifacts ("Shared with me"); this address opens it.
import { useEffect } from "react";
import { Toolbar } from "@/components/ui/toolbar";
import { PageIntro } from "@/components/ui/page-intro";

export default function SharedGalleryPage() {
  useEffect(() => {
    window.location.replace("/artifacts?view=shared");
  }, []);
  return (
    <main className="w-full" data-testid="shared-gallery">
      <Toolbar heading title="Shared" pin={false} />
      <PageIntro path="/shared" />
    </main>
  );
}
