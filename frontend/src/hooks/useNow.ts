import { useSyncExternalStore } from "react";

// One shared 1 s ticker for all "Ns ago" labels.
let now = Date.now();
const subs = new Set<() => void>();
let timer: ReturnType<typeof setInterval> | null = null;

function subscribe(cb: () => void): () => void {
  subs.add(cb);
  if (!timer)
    timer = setInterval(() => {
      now = Date.now();
      for (const s of subs) s();
    }, 1000);
  return () => {
    subs.delete(cb);
    if (subs.size === 0 && timer) {
      clearInterval(timer);
      timer = null;
    }
  };
}

/** Local time in ms, refreshed every second. */
export function useNow(): number {
  return useSyncExternalStore(subscribe, () => now);
}
