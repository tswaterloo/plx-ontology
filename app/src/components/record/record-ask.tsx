"use client";

// "Ask about this" at the foot of a record page. It sits inside the record's own content
// column (never centred across the page, never under the side panel), so its left edge and
// width are the record's (12-06 owner: the box was centred while the record was not). A
// question goes to Ask with this record (or document) as its scope, as the page's port says.

import { useRouter } from "next/navigation";
import { AskBox } from "@/components/ask-box";
import { portToAsk, type AskPortInput } from "@/lib/ask-port";

export function RecordAsk({
  placeholder,
  port,
  href,
}: {
  placeholder: string;
  /** what Ask is told about this record, with the question to run */
  port: (question: string) => AskPortInput;
  /** the Ask address for the question */
  href: (question: string) => string;
}) {
  const router = useRouter();
  return (
    <section aria-label="Ask about this" data-testid="record-ask" className="mt-10 w-full border-t border-border/70 pt-6">
      <AskBox
        size="md"
        placeholder={placeholder}
        onSubmit={(question) => {
          portToAsk(port(question));
          router.push(href(question));
        }}
      />
    </section>
  );
}
