import type { components } from "./openapi";

/** The session's own check of an answer it showed early (operator_api/ask_checking.py). */
export type AnswerChecked = components["schemas"]["AnswerChecked"];

/** The one plain line an answer's check reads as, live ("checking") or as it ended. */
export function checkedLine(checked: Pick<AnswerChecked, "state" | "against" | "why"> | null | undefined, checking?: string | null): string | null {
  const said = (s: string | null | undefined) => (s ?? "").trim().replace(/[.\s]+$/, "");
  if (!checked) return checking && checking.trim() ? `Checking against ${said(checking)}` : null;
  const against = said(checked.against);
  const why = said(checked.why);
  switch (checked.state) {
    case "checked":
      return `Checked against ${against}.`;
    case "corrected":
      return `Corrected after checking against ${against}${why ? `: ${why}` : ""}.`;
    case "doubted":
      return `Checking against ${against} found a problem${why ? `: ${why}` : ""}.`;
    case "unfinished":
      return `Not checked: the check against ${against} did not finish.`;
    default:
      return null;
  }
}
