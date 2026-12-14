/**
 * Next.js server startup instrumentation.
 *
 * Once the production server listens, it renders each of the build's own static app routes
 * once (three at a time), so the first person after a deploy or restart does not pay the
 * route's cold module load and JIT. The routes come from the build's route manifest, never a
 * list kept here; dynamic routes (a `[segment]`) are not guessed at.
 */
import { readFile } from "node:fs/promises";
import path from "node:path";

async function staticRoutes(): Promise<string[]> {
  try {
    const raw = await readFile(path.join(process.cwd(), ".next", "app-path-routes-manifest.json"), "utf8");
    const routes = new Set(Object.values(JSON.parse(raw) as Record<string, string>));
    return [...routes].filter((r) => r.startsWith("/") && !r.includes("[") && !r.startsWith("/api") && !r.startsWith("/_")).sort();
  } catch {
    return [];   // no manifest (dev, tests): nothing is warmed
  }
}

export async function register(): Promise<void> {
  if (
    process.env.NEXT_RUNTIME !== "nodejs" ||
    process.env.NODE_ENV !== "production" ||
    process.env.NEXT_PHASE === "phase-production-build"
  ) {
    return;
  }

  const port = process.env.PORT || "3000";
  const origin = `http://127.0.0.1:${port}`;
  const timer = setTimeout(() => {
    void (async () => {
      const routes = await staticRoutes();
      for (let i = 0; i < routes.length; i += 3) {
        await Promise.all(
          routes.slice(i, i + 3).map(async (route) => {
            try {
              const res = await fetch(`${origin}${route}`, {
                method: "GET",
                headers: { "x-plx-warmup": "1" },
                signal: AbortSignal.timeout(2500),
              });
              await res.body?.cancel();
            } catch {
              // best effort: a warm-up never affects the server's health
            }
          }),
        );
      }
    })();
  }, 100);
  timer.unref();
}
