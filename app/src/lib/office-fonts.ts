/**
 * The fonts an Office file names, drawn in a browser that may not have them: the one place
 * the app decides how a workbook's (or document's) font is shown.
 *
 * Who decides: the file names its font and it is used whenever this computer has it. Where
 * it does not, the open font made to the same measurements (metric-compatible: every
 * letter the same width, so columns, wrapping and row heights come out as in Excel) is
 * drawn in its place, the substitution office suites and spreadsheet viewers make
 * (Calibri: Carlito; Cambria: Caladea; Arial and Helvetica: Arimo, Liberation Sans' twin;
 * Times New Roman: Tinos; Courier New: Cousine). A font with no such twin (Aptos, Segoe UI,
 * a brand font) is drawn in Arimo (Arial's measurements, the same on every computer), then
 * the computer's sans-serif: never the browser's serif default.
 *
 * How: each Office name with a twin is itself a font face of the page (office-fonts.css,
 * generated): the computer's own font when it has it (local()), else the twin's files. So a
 * cell keeps its font's own name (the grid's font menu shows "Calibri", a save writes
 * "Calibri") and still draws in the right shape everywhere. A font with no twin is named
 * with its fallbacks ("Aptos", Arimo, sans-serif).
 *
 * The open fonts (SIL Open Font License) ship in the app's own bundle (@fontsource), so the
 * page's font policy (`font-src 'self'`) holds and no font is fetched from elsewhere; a
 * face is only downloaded when something is drawn in it.
 */
// each Office font name as a face: the computer's own font, else its open twin (generated)
import "./office-fonts.css";
// the open font drawn for a font with no twin
import "@fontsource/arimo/400.css";
import "@fontsource/arimo/400-italic.css";
import "@fontsource/arimo/700.css";
import "@fontsource/arimo/700-italic.css";

/** Office's font -> the bundled open font with its measurements. */
export const OFFICE_TWINS: Record<string, string> = {
  "Calibri": "Carlito",
  "Cambria": "Caladea",
  "Arial": "Arimo",
  "Helvetica": "Arimo",
  "Helvetica Neue": "Arimo",
  "Times New Roman": "Tinos",
  "Times": "Tinos",
  "Courier New": "Cousine",
  "Courier": "Cousine",
};
const BY_LOWER = new Map(Object.entries(OFFICE_TWINS).map(([k, v]) => [k.toLowerCase(), v]));

/** The family drawn when a file names no font (Excel's own default before Aptos). */
export const OFFICE_DEFAULT_FONT = "Calibri";

function quoted(name: string): string {
  return `"${name.replace(/["\\]/g, "")}"`;
}

/** The bundled font drawn when a font has no twin. */
const SANS = "Arimo";

/** The bundled twin of a font the file names (null: it has none). */
export function officeFontTwin(name: string | null | undefined): string | null {
  return BY_LOWER.get((name ?? "").trim().toLowerCase()) ?? null;
}

/** A CSS font-family for the font a file names: its own name when it is one of the page's
 * Office faces (its own font or its twin, `office-fonts.css`), else its name, Arimo and a
 * sans-serif (module doc). */
export function officeFontFamily(name: string | null | undefined): string {
  const own = (name ?? "").replace(/["\\]/g, "").trim() || OFFICE_DEFAULT_FONT;
  if (officeFontTwin(own)) return own;
  return [quoted(own), SANS, "sans-serif"].join(", ");
}

/** The face a font the file names is drawn in: its own Office face, else Arimo. */
function face(name: string): string {
  return officeFontTwin(name) ? quoted(name) : SANS;
}

/** The bundled faces a canvas will draw `fonts` in, loaded before it draws (a canvas does not
 * redraw when a font arrives later, as a page does). `text`: the characters drawn, so the
 * faces covering them (Latin, Greek, Cyrillic) are the ones fetched. Resolves once loaded;
 * a face that could not be loaded is said in the console and the grid draws in the
 * sans-serif fallback. */
export async function loadOfficeFonts(fonts: { family: string | null | undefined; bold?: boolean; italic?: boolean }[], text = ""): Promise<void> {
  if (typeof document === "undefined" || !document.fonts?.load) return;
  const sample = text || "AaBb0123";
  const wanted = new Set<string>();
  for (const f of fonts) {
    wanted.add(`${f.italic ? "italic" : "normal"} ${f.bold ? 700 : 400} 16px ${face((f.family ?? "").trim() || OFFICE_DEFAULT_FONT)}`);
  }
  const got = await Promise.allSettled([...wanted].map((font) => document.fonts.load(font, sample)));
  got.forEach((r, i) => {
    if (r.status === "rejected") console.warn(`The workbook's font ${[...wanted][i]} could not be loaded; drawn in a sans-serif instead.`, r.reason);
  });
}
