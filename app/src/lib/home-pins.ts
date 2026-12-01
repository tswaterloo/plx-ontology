// Pins to Home from anywhere in the app (an Ask answer, an Insights chart or view, a measure, an
// Assist view, a workflow): kept in this browser until Home next opens, which adds each one to the
// person's own layout as a module. Nothing is sent anywhere by pinning itself.
export type HomePin = { type: "kpi" | "insight" | "assist-view" | "workflow"; insight?: string; view?: Record<string, unknown>; workflow?: string; title: string };

const KEY = "workbench.home.pins";

export function pinToHome(pin: HomePin): boolean {
  try {
    const cur = JSON.parse(localStorage.getItem(KEY) || "[]") as HomePin[];
    const same = (p: HomePin) => p.type === pin.type && p.insight === pin.insight && p.workflow === pin.workflow && JSON.stringify(p.view ?? null) === JSON.stringify(pin.view ?? null);
    if (!cur.some(same)) cur.push(pin);
    localStorage.setItem(KEY, JSON.stringify(cur.slice(-30)));
    return true;
  } catch {
    return false;
  }
}

/** Takes the waiting pins (Home calls this once it has the person's layout). */
export function takeHomePins(): HomePin[] {
  try {
    const cur = JSON.parse(localStorage.getItem(KEY) || "[]") as HomePin[];
    localStorage.removeItem(KEY);
    return Array.isArray(cur) ? cur.filter((p) => p && typeof p.title === "string") : [];
  } catch {
    return [];
  }
}
