"use client";

import { useEffect, useState, type ComponentType, type ReactNode } from "react";

export type FastLazyComponent<P extends object> = ComponentType<P> & {
  preload: () => Promise<ComponentType<P>>;
};

/** Share a dynamic import between intent preloads and mounted instances.
 * Render locally without suspending the surrounding page or discarding its state.
 */
export function fastLazy<P extends object>(
  loader: () => Promise<ComponentType<P>>,
  fallback?: () => ReactNode,
): FastLazyComponent<P> {
  let Resolved: ComponentType<P> | null = null;
  let pending: Promise<ComponentType<P>> | null = null;

  const preload = (): Promise<ComponentType<P>> => {
    if (Resolved) return Promise.resolve(Resolved);
    if (!pending) {
      pending = Promise.resolve().then(loader).then(
        (Comp) => {
          Resolved = Comp;
          return Comp;
        },
        (err) => {
          pending = null;
          throw err;
        },
      );
      // Intent handlers can ignore this promise. Callers awaiting it still see the rejection.
      void pending.catch(() => {});
    }
    return pending;
  };

  function FastLazyWrapper(props: P) {
    const [Comp, setComp] = useState<ComponentType<P> | null>(() => Resolved);
    const [failed, setFailed] = useState(false);
    useEffect(() => {
      if (Comp || failed) return;
      let alive = true;
      void preload().then(
        (Loaded) => {
          if (alive) setComp(() => Loaded);
        },
        () => {
          if (alive) setFailed(true);
        },
      );
      return () => {
        alive = false;
      };
    }, [Comp, failed]);

    if (Comp) return <Comp {...props} />;
    if (failed) {
      return (
        <span role="alert" className="text-sm text-muted">
          Couldn&apos;t load this section.{" "}
          <button type="button" className="underline" onClick={() => setFailed(false)}>
            Try again
          </button>
        </span>
      );
    }
    return fallback ? <>{fallback()}</> : null;
  }

  FastLazyWrapper.preload = preload;
  return FastLazyWrapper;
}
