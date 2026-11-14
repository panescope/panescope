// Full-terminal geometry helpers (D23): the browser terminal is exactly one pane,
// sized by the bridge (`ready`/`size` frames, Pane.width × Pane.height). It is shown
// scaled to fit the box ("fit") or at a readable font in a scroll container ("pan").

/** Font size (px) at which `cols × rows` cells fit `box`, given the cell size at `refFont`. */
export function fitFont(
  cell: { w: number; h: number },
  refFont: number,
  grid: { cols: number; rows: number },
  box: { w: number; h: number },
  limits = { min: 3, max: 22 },
): number {
  if (cell.w <= 0 || cell.h <= 0 || box.w <= 0 || box.h <= 0) return refFont;
  const k = Math.min(box.w / (cell.w * grid.cols), box.h / (cell.h * grid.rows));
  const f = Math.floor(refFont * k * 10) / 10;
  return Math.max(limits.min, Math.min(limits.max, f));
}

export type TermMode = "auto" | "fit" | "pan";
/** Below this fitted font size, "auto" switches to pan mode (readable font, scroll). */
export const MIN_READABLE_FIT = 8;
/** Pan-mode font: readable on a phone. */
export const PAN_FONT = { phone: 12, desktop: 14 };

export function resolveMode(mode: TermMode, fittedFont: number): "fit" | "pan" {
  if (mode !== "auto") return mode;
  return fittedFont >= MIN_READABLE_FIT ? "fit" : "pan";
}

/** Horizontal scroll that keeps `x` (px) visible with a margin; null = leave it. */
export function followX(scrollLeft: number, viewW: number, contentW: number, x: number, margin = 48): number | null {
  if (contentW <= viewW) return null;
  if (x >= scrollLeft + margin && x <= scrollLeft + viewW - margin) return null;
  const target = Math.round(x - viewW / 2);
  return Math.max(0, Math.min(contentW - viewW, target));
}

/** Limits the backend applies to an explicit window size (bridge.PIN_COLS / PIN_ROWS). */
export const PIN_LIMITS = { cols: [20, 500], rows: [5, 200] } as const;
export const SIZE_PRESETS: { cols: number; rows: number }[] = [
  { cols: 80, rows: 24 },
  { cols: 120, rows: 40 },
  { cols: 200, rows: 50 },
];

export function clampGrid(cols: number, rows: number): { cols: number; rows: number } {
  const c = Math.round(Number.isFinite(cols) ? cols : 80);
  const r = Math.round(Number.isFinite(rows) ? rows : 24);
  return {
    cols: Math.max(PIN_LIMITS.cols[0], Math.min(PIN_LIMITS.cols[1], c)),
    rows: Math.max(PIN_LIMITS.rows[0], Math.min(PIN_LIMITS.rows[1], r)),
  };
}

/**
 * "Fit my screen": how many cols × rows fit `box` at `font` px, given the measured
 * cell size at `cellFont` px (cells scale linearly with the font size).
 */
export function gridFor(
  cell: { w: number; h: number },
  cellFont: number,
  font: number,
  box: { w: number; h: number },
): { cols: number; rows: number } {
  if (cell.w <= 0 || cell.h <= 0 || cellFont <= 0) return clampGrid(80, 24);
  const k = font / cellFont;
  return clampGrid(Math.floor(box.w / (cell.w * k)), Math.floor(box.h / (cell.h * k)));
}
