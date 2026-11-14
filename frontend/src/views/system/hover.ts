// Synchronized crosshair across the charts of a group (D34 "tooltips are
// synchronized"): one hovered time per group, published at most once per frame.
import { useSyncExternalStore } from "react";

export type Hover = { t: number; source: string } | null;

const state = new Map<string, Hover>();
const subs = new Map<string, Set<() => void>>();
const pending = new Map<string, Hover>();
let raf = 0;

function flush(): void {
  raf = 0;
  for (const [g, h] of pending) {
    state.set(g, h);
    subs.get(g)?.forEach((fn) => fn());
  }
  pending.clear();
}

export function setHover(group: string, h: Hover): void {
  pending.set(group, h);
  if (typeof requestAnimationFrame === "undefined") flush();
  else if (!raf) raf = requestAnimationFrame(flush);
}

export function getHover(group: string): Hover {
  return state.get(group) ?? null;
}

export function useHover(group: string): Hover {
  return useSyncExternalStore(
    (fn) => {
      let s = subs.get(group);
      if (!s) subs.set(group, (s = new Set()));
      s.add(fn);
      return () => s!.delete(fn);
    },
    () => getHover(group),
    () => null,
  );
}
