"use client";

import { FileViewer, isFileHandle, isTextOnlySource } from "@/components/files";
import { FileViewer as InlineViewer, viewOf } from "@/components/file-viewer/file-viewer";
import { SheetOriginal } from "@/components/sheet-editor/sheet-original";
import type { SourceView } from "@/lib/types";
import { WordOriginal } from "./living-doc/word-original";

/** Render above the captured text. A URL hint may restrict the original, never enable it. */
export function SourceFilePreview({ handle, view, originalParam, reader = false }: {
  handle: string;
  view: SourceView;
  originalParam?: string | null;
  reader?: boolean;
}) {
  if (!isFileHandle(handle) || view.handle !== handle) return null;
  const name = view.title?.trim() || view.label.trim();
  const textOnly = isTextOnlySource(view, originalParam);
  const viewer = (
    <FileViewer
      key={JSON.stringify([handle, textOnly])}
      handle={handle}
      name={name}
      canOpen={textOnly ? false : undefined}
      textBelow
      fitPdfWidth={reader}
      preview={!textOnly && viewOf(name) ? (
        <SheetOriginal handle={handle} name={name}>
          <InlineViewer
            handle={handle}
            name={name}
            reader={reader}
            className="h-[70dvh] min-h-80 flex-none overflow-hidden rounded-lg border border-border"
          />
        </SheetOriginal>
      ) : undefined}
    />
  );
  return textOnly ? viewer : <WordOriginal handle={handle} name={name}>{viewer}</WordOriginal>;
}
