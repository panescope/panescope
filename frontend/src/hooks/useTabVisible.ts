import { useEffect, useState } from "react";

const visibleNow = () => typeof document === "undefined" || document.visibilityState !== "hidden";

/** Re-render on visibilitychange; true while the browser tab is visible (polling pauses when hidden). */
export function useTabVisible(): boolean {
  const [v, setV] = useState(visibleNow);
  useEffect(() => {
    const fn = () => setV(visibleNow());
    document.addEventListener("visibilitychange", fn);
    return () => document.removeEventListener("visibilitychange", fn);
  }, []);
  return v;
}

/** Re-render every `ms` (ages). */
export function useTicker(ms: number): number {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now() / 1000), ms);
    return () => clearInterval(t);
  }, [ms]);
  return now;
}
