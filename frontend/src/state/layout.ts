// Per-device layout state (D26): localStorage key panescope.layout.v1. Every storage
// access is wrapped (lib/storage); the app works with storage unavailable.
import { storageGet, storageSet } from "../lib/storage";
import type { PaneStatus } from "../api/types";
import type { TermMode } from "../lib/termGeometry";

export const LAYOUT_KEY = "panescope.layout.v1";

export type Span = 1 | 2 | 3;
export type HeightStep = 1 | 2 | 3 | 4;
export type CardSize = { span: Span; h: HeightStep };
export type Mode = "grid" | "list";
export type Theme = "system" | "light" | "dark";
export type PreviewMode = "auto" | "whole" | "zoom"; // auto: zoom on narrow screens

export type Layout = {
  v: 1;
  order: string[]; // pane ids
  sizes: Record<string, CardSize>;
  pinned: string[];
  hidden: string[];
  mode: Mode;
  theme: Theme;
  statusFilter: PaneStatus[]; // empty = all
  sessionFilter: string | null; // session name
  termMode: TermMode; // full terminal: auto | fit (scale the window into the box) | pan (readable font, scroll)
  termFont: number | null; // pan-mode font size override (px), null = device default
  preview: PreviewMode; // card previews: whole pane scaled, or zoomed to a readable font (cropped)
};

export const DEFAULT_SIZE: CardSize = { span: 1, h: 2 };
/** Preview body heights (px) per height step. */
export const HEIGHT_STEPS: Record<HeightStep, number> = { 1: 150, 2: 230, 3: 340, 4: 500 };

export function defaultLayout(): Layout {
  return { v: 1, order: [], sizes: {}, pinned: [], hidden: [], mode: "grid", theme: "system", statusFilter: [], sessionFilter: null, termMode: "auto", termFont: null, preview: "auto" };
}

const isStrArr = (x: unknown): x is string[] => Array.isArray(x) && x.every((s) => typeof s === "string");
const clampInt = (x: unknown, lo: number, hi: number, d: number): number =>
  typeof x === "number" && Number.isFinite(x) ? Math.min(hi, Math.max(lo, Math.round(x))) : d;

/** Parse persisted JSON defensively; anything malformed falls back to defaults field by field. */
export function parseLayout(raw: string | null): Layout {
  const d = defaultLayout();
  if (!raw) return d;
  let o: Record<string, unknown>;
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return d;
    o = parsed as Record<string, unknown>;
  } catch {
    return d;
  }
  const sizes: Record<string, CardSize> = {};
  if (o.sizes && typeof o.sizes === "object") {
    for (const [k, v] of Object.entries(o.sizes as Record<string, unknown>)) {
      if (v && typeof v === "object") {
        const vv = v as { span?: unknown; h?: unknown };
        sizes[k] = { span: clampInt(vv.span, 1, 3, 1) as Span, h: clampInt(vv.h, 1, 4, 2) as HeightStep };
      }
    }
  }
  return {
    v: 1,
    order: isStrArr(o.order) ? dedupe(o.order) : d.order,
    sizes,
    pinned: isStrArr(o.pinned) ? dedupe(o.pinned) : d.pinned,
    hidden: isStrArr(o.hidden) ? dedupe(o.hidden) : d.hidden,
    mode: o.mode === "list" ? "list" : "grid",
    theme: o.theme === "light" || o.theme === "dark" ? o.theme : "system",
    statusFilter: isStrArr(o.statusFilter) ? (o.statusFilter as PaneStatus[]) : [],
    sessionFilter: typeof o.sessionFilter === "string" ? o.sessionFilter : null,
    termMode: o.termMode === "fit" || o.termMode === "pan" ? o.termMode : "auto",
    preview: o.preview === "whole" || o.preview === "zoom" ? o.preview : "auto",
    termFont: typeof o.termFont === "number" && Number.isFinite(o.termFont) ? Math.min(24, Math.max(6, o.termFont)) : null,
  };
}

function dedupe(a: string[]): string[] {
  return [...new Set(a)];
}

export function loadLayout(): Layout {
  return parseLayout(storageGet(LAYOUT_KEY));
}

export function saveLayout(l: Layout): boolean {
  return storageSet(LAYOUT_KEY, JSON.stringify(l));
}

/**
 * Reconcile with the live pane ids: new panes are appended (in snapshot order),
 * vanished panes are pruned from order/sizes/pinned/hidden. Lazy: an empty id list
 * (no snapshot yet, or a transient empty one) never prunes. Ids outside ``inScope`` (panes
 * of a tmux server the view does not look at now) are kept as they are. Returns the
 * same object if nothing changed.
 */
export function reconcile(l: Layout, ids: string[], inScope: (id: string) => boolean = () => true): Layout {
  if (ids.length === 0) return l;
  const live = new Set(ids);
  for (const id of [...l.order, ...l.pinned, ...l.hidden, ...Object.keys(l.sizes)]) if (!inScope(id)) live.add(id);
  const known = new Set(l.order);
  const order = l.order.filter((id) => live.has(id));
  for (const id of ids) if (!known.has(id)) order.push(id);
  const keep = (a: string[]) => a.filter((id) => live.has(id));
  const pinned = keep(l.pinned);
  const hidden = keep(l.hidden);
  let sizesChanged = false;
  const sizes: Record<string, CardSize> = {};
  for (const [k, v] of Object.entries(l.sizes)) {
    if (live.has(k)) sizes[k] = v;
    else sizesChanged = true;
  }
  const same =
    !sizesChanged &&
    order.length === l.order.length &&
    order.every((id, i) => id === l.order[i]) &&
    pinned.length === l.pinned.length &&
    hidden.length === l.hidden.length;
  return same ? l : { ...l, order, pinned, hidden, sizes };
}

/** Visible card order: layout order, hidden removed, filters applied, pinned first (stable). */
export function visibleOrder(
  l: Layout,
  ids: string[],
  statusOf: (id: string) => PaneStatus | undefined,
  sessionOf: (id: string) => string | undefined,
): string[] {
  const live = new Set(ids);
  const hidden = new Set(l.hidden);
  const pinned = new Set(l.pinned);
  const seen = new Set<string>();
  const all: string[] = [];
  for (const id of [...l.order, ...ids]) {
    if (seen.has(id) || !live.has(id)) continue;
    seen.add(id);
    all.push(id);
  }
  const sf = new Set(l.statusFilter);
  const shown = all.filter((id) => {
    if (hidden.has(id)) return false;
    if (sf.size && !sf.has(statusOf(id) ?? "unknown")) return false;
    if (l.sessionFilter && sessionOf(id) !== l.sessionFilter) return false;
    return true;
  });
  return [...shown.filter((id) => pinned.has(id)), ...shown.filter((id) => !pinned.has(id))];
}

/** Move `active` to where `over` is in the full order. */
export function moveCard(l: Layout, active: string, over: string): Layout {
  if (active === over) return l;
  const order = l.order.filter((id) => id !== active);
  const from = l.order.indexOf(active);
  const to = order.indexOf(over);
  if (from < 0 || to < 0) return l;
  // Dropping onto a card that was after us → insert after it; before → before it.
  const overIdxOrig = l.order.indexOf(over);
  order.splice(from < overIdxOrig ? to + 1 : to, 0, active);
  return { ...l, order };
}

export function toggleIn(a: string[], id: string): string[] {
  return a.includes(id) ? a.filter((x) => x !== id) : [...a, id];
}

export function sizeOf(l: Layout, id: string): CardSize {
  return l.sizes[id] ?? DEFAULT_SIZE;
}

/** Effective preview zoom: explicit choice, or zoomed on narrow (phone) screens. */
export function previewZoom(mode: PreviewMode, viewportWidth: number): boolean {
  return mode === "zoom" || (mode === "auto" && viewportWidth > 0 && viewportWidth < 768);
}
