// Terminal cell size at a given font size, measured the way xterm.js (DOM renderer)
// does it: the width of "W" in a 32-char run, the height rounded up to device pixels.
// Verified in Chrome on Windows with Consolas: predicted screen
// sizes matched the rendered .xterm-screen exactly at 13.6, 14, 16 and 18 px. Hinted
// fonts grow in steps (Consolas rows: 14, 16, 17, 19, 22 px), so a linear estimate
// from one size cannot be trusted; measuring each candidate can.

export type Cell = { w: number; h: number };

let span: HTMLSpanElement | null = null;

export function cellSize(fontFamily: string, font: number): Cell {
  if (typeof document === "undefined") return { w: 0, h: 0 };
  if (!span || !span.isConnected) {
    span = document.createElement("span");
    span.setAttribute("aria-hidden", "true");
    span.style.cssText =
      "position:absolute;left:-9999px;top:0;visibility:hidden;white-space:pre;line-height:normal;font-kerning:none;";
    span.textContent = "W".repeat(32);
    document.body.appendChild(span);
  }
  span.style.fontFamily = fontFamily;
  span.style.fontSize = `${font}px`;
  const r = span.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  return { w: r.width / 32, h: Math.ceil(r.height * dpr) / dpr };
}

/**
 * Largest font (0.1 px steps, within [min, max]) whose grid fits `avail`. Cell sizes
 * only grow with the font, so a binary search over the steps is exact. A measurement
 * of 0 (no layout, e.g. jsdom) counts as "does not fit" except at `min`.
 */
export function largestFittingFont(
  measure: (font: number) => Cell,
  grid: { cols: number; rows: number },
  avail: { w: number; h: number },
  min = 3,
  max = 22,
): number {
  const fits = (f: number) => {
    const c = measure(f);
    return c.w > 0 && c.h > 0 && grid.cols * c.w <= avail.w + 0.5 && grid.rows * c.h <= avail.h + 0.5;
  };
  let lo = Math.round(min * 10);
  let hi = Math.round(max * 10);
  if (!fits(lo / 10)) return min;
  while (lo < hi) {
    const mid = Math.ceil((lo + hi) / 2);
    if (fits(mid / 10)) lo = mid;
    else hi = mid - 1;
  }
  return lo / 10;
}

/** Cols × rows that fit `avail` at `font` px (for "Fit my screen"). */
export function gridAt(cell: Cell, avail: { w: number; h: number }): { cols: number; rows: number } | null {
  if (cell.w <= 0 || cell.h <= 0) return null;
  return { cols: Math.floor((avail.w + 0.5) / cell.w), rows: Math.floor((avail.h + 0.5) / cell.h) };
}
