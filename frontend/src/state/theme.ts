// Theme is owned by the shell (every view shows the toggle) but stays persisted
// in the `theme` field of panescope.layout.v1, as the Sessions view had it (index.html reads it
// before first paint). The Sessions view's useLayout mirrors this value into its
// layout state, so its own (debounced) saves never revert a toggle made here.
import { useSyncExternalStore } from "react";
import { sharedGet as storageGet, sharedSet as storageSet } from "../lib/storage"; // the theme is one per browser, every machine
import type { Theme } from "./layout";

const KEY = "panescope.layout.v1";
export const NEXT_THEME: Record<Theme, Theme> = { system: "light", light: "dark", dark: "system" };

function readTheme(): Theme {
  try {
    const o = JSON.parse(storageGet(KEY) ?? "{}") as { theme?: unknown } | null;
    return o && (o.theme === "light" || o.theme === "dark") ? o.theme : "system";
  } catch {
    return "system";
  }
}

let current: Theme | null = null;
const subs = new Set<() => void>();

export function getTheme(): Theme {
  if (current === null) current = readTheme();
  return current;
}

export function setTheme(t: Theme): void {
  current = t;
  let o: Record<string, unknown> = {};
  try {
    const parsed: unknown = JSON.parse(storageGet(KEY) ?? "{}");
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) o = parsed as Record<string, unknown>;
  } catch {
    /* start fresh */
  }
  storageSet(KEY, JSON.stringify({ ...o, v: 1, theme: t }));
  for (const fn of subs) fn();
}

function subscribe(fn: () => void): () => void {
  subs.add(fn);
  return () => subs.delete(fn);
}

export function useThemeChoice(): Theme {
  return useSyncExternalStore(subscribe, getTheme, getTheme);
}
