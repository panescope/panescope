// One-time carry-over of browser state saved by versions before 0.1: every
// localStorage key `panel.<rest>` moves to `panescope.<rest>`, so a layout,
// pins and drafts survive. main.tsx imports this module first, before any
// module reads storage at load. A new key that already exists wins; the old
// key is removed only once the new key holds a value. Never throws.
const OLD = "panel.";
const NEW = "panescope.";

export function carryOverStorage(s: Storage | null | undefined): number {
  let moved = 0;
  try {
    if (!s) return 0;
    const old: string[] = [];
    for (let i = 0; i < s.length; i++) {
      const k = s.key(i);
      if (k !== null && k.startsWith(OLD)) old.push(k);
    }
    for (const k of old) {
      try {
        const v = s.getItem(k);
        if (v === null) continue;
        const nk = NEW + k.slice(OLD.length);
        if (s.getItem(nk) === null) {
          s.setItem(nk, v);
          moved++;
        }
        s.removeItem(k);
      } catch {
        /* quota or blocked: keep the old key, try again next load */
      }
    }
  } catch {
    /* storage unavailable: nothing to carry over */
  }
  return moved;
}

function localStorageOrNull(): Storage | null {
  try {
    return typeof window === "undefined" ? null : window.localStorage;
  } catch {
    return null;
  }
}

carryOverStorage(localStorageOrNull());
