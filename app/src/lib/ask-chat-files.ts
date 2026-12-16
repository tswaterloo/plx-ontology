// The files made in one Ask chat, as the side panel lists them ("N files in this chat"): newest
// first, each file once. A file a later answer shows as an earlier version of its own (its
// `versions`) is that file, not another one: it is reached through the version switcher, never
// listed beside it (12-15: an edited page was listed twice).
import type { AskDrawerFile } from "@/components/ask-chats";
import type { Answer } from "@/lib/types";

export function chatFiles(
  turns: readonly { answer?: Pick<Answer, "documents"> | null }[],
  conversationId: string | null,
  date: string,
): AskDrawerFile[] {
  const out: AskDrawerFile[] = [];
  const seen = new Set<string>();
  for (let i = turns.length - 1; i >= 0; i--) {
    for (const doc of turns[i]?.answer?.documents ?? []) {
      if (!doc.download_url || seen.has(doc.download_url)) continue;
      seen.add(doc.download_url);
      for (const v of doc.versions ?? []) if (v.download_url) seen.add(v.download_url);
      out.push({
        id: doc.download_url,
        name: doc.name,
        kind: doc.kind,
        size: doc.size,
        downloadUrl: doc.download_url,
        artifactUrl: doc.artifact_url ?? null,
        date,
        conversationId,
      });
    }
  }
  return out;
}
