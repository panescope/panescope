// Global time range of the System view (D34/D35): a preset (Live 15m default,
// 1h … 30d) plus an optional absolute window (custom range or drag-to-zoom).
// Pure functions; the URL is the source of truth (?range=1h, ?after=&before=).
import type { QueryPatch } from "../../router";

export const PRESETS = [
  { key: "15m", label: "Live 15m", short: "15m", secs: 900 },
  { key: "1h", label: "Last 1 hour", short: "1h", secs: 3600 },
  { key: "6h", label: "Last 6 hours", short: "6h", secs: 6 * 3600 },
  { key: "24h", label: "Last 24 hours", short: "24h", secs: 86400 },
  { key: "7d", label: "Last 7 days", short: "7d", secs: 7 * 86400 },
  { key: "30d", label: "Last 30 days", short: "30d", secs: 30 * 86400 },
] as const;
export type PresetKey = (typeof PRESETS)[number]["key"];
export const DEFAULT_PRESET: PresetKey = "15m";

/** D32: absolute timestamps must be ≥ 2020-01-01; relative windows ≤ 400 days. */
export const MIN_ABS = 1577836800;
export const MAX_REL = 34560000;
/** Smallest window a zoom may produce (seconds). */
export const MIN_SPAN = 60;

export type Range = { preset: PresetKey; abs: { after: number; before: number } | null };
export type Window = { after: number; before: number };

export function presetOf(key: string | null | undefined): (typeof PRESETS)[number] {
  return PRESETS.find((p) => p.key === key) ?? PRESETS[0];
}

function int(s: string | null): number | null {
  if (s === null || !/^\d{1,12}$/.test(s)) return null;
  return Number(s);
}

/** Query string → Range. Invalid values fall back to the default, never throw. */
export function parseRange(search: string): Range {
  const q = new URLSearchParams(search);
  const preset = presetOf(q.get("range")).key;
  const after = int(q.get("after"));
  const before = int(q.get("before"));
  const abs = after !== null && before !== null && after >= MIN_ABS && before > after ? { after, before } : null;
  return { preset, abs };
}

/** Range → query patch (default preset and absent window are removed from the URL). */
export function rangeQuery(r: Range): QueryPatch {
  return {
    range: r.preset === DEFAULT_PRESET ? null : r.preset,
    after: r.abs ? Math.floor(r.abs.after) : null,
    before: r.abs ? Math.ceil(r.abs.before) : null,
  };
}

export const isLive = (r: Range): boolean => r.abs === null;

/** Parameters for the API: relative (-secs, 0) for presets, unix seconds for a window. */
export function apiWindow(r: Range): Window {
  if (r.abs) return { after: r.abs.after, before: r.abs.before };
  return { after: -presetOf(r.preset).secs, before: 0 };
}

/** The window in unix seconds as of `now` (for chart x axes). */
export function absWindow(r: Range, now: number): Window {
  if (r.abs) return r.abs;
  return { after: now - presetOf(r.preset).secs, before: now };
}

export function spanSeconds(r: Range): number {
  return r.abs ? r.abs.before - r.abs.after : presetOf(r.preset).secs;
}

/**
 * Drag-to-zoom: two x positions (unix seconds, any order) → an absolute window,
 * clamped to [MIN_ABS, now] and at least MIN_SPAN wide. Keeps the preset so
 * "Reset" goes back to it.
 */
export function zoomTo(r: Range, t0: number, t1: number, now: number): Range {
  let a = Math.min(t0, t1);
  let b = Math.max(t0, t1);
  const floor = Math.max(MIN_ABS, now - MAX_REL);
  b = Math.max(Math.min(b, now), floor);
  a = Math.max(a, floor);
  if (b - a < MIN_SPAN) {
    const mid = (a + b) / 2;
    a = mid - MIN_SPAN / 2;
    b = mid + MIN_SPAN / 2;
    if (b > now) {
      a -= b - now;
      b = now;
    }
    if (a < floor) {
      b += floor - a;
      a = floor;
    }
  }
  return { preset: r.preset, abs: { after: Math.floor(a), before: Math.ceil(b) } };
}

export const resetZoom = (r: Range): Range => ({ preset: r.preset, abs: null });

/** points = min(chart width in px, 600), quantized to 50 px so small resizes do not refetch. */
export function pointsFor(widthPx: number): number {
  if (!Number.isFinite(widthPx) || widthPx <= 0) return 300;
  const q = Math.max(50, Math.floor(widthPx / 50) * 50);
  return Math.min(600, q);
}

/** Short human label for the current range. */
export function rangeLabel(r: Range, fmt: (t: number) => string = defaultFmt): string {
  if (!r.abs) return presetOf(r.preset).label;
  const a = fmt(r.abs.after);
  const b = fmt(r.abs.before);
  // Same day: "11-08 10:01–10:07".
  if (a.slice(0, 6) === b.slice(0, 6)) return `${a}–${b.slice(6)}`;
  return `${a} – ${b}`;
}

function defaultFmt(t: number): string {
  const d = new Date(t * 1000);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

/** <input type="datetime-local"> value ↔ unix seconds (local time). */
export function toLocalInput(t: number): string {
  const d = new Date(t * 1000);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`;
}

export function fromLocalInput(s: string): number | null {
  if (!s) return null;
  const t = new Date(s).getTime();
  return Number.isFinite(t) ? Math.floor(t / 1000) : null;
}

/**
 * Live refetch period: every 5 s (D34), but never more often than one new point
 * appears (a 7-day window at 600 points gains a point every ~17 minutes).
 */
export function refreshMs(r: Range, points: number): number {
  return Math.max(5000, Math.round((spanSeconds(r) / Math.max(1, points)) * 1000));
}
