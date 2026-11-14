// ECharts, tree-shaken (D36): the line chart, the grid and the canvas renderer.
// Tooltip and markLine are allowed by D36 but cost ~45 kB and would push the
// chunk past its 450 kB budget, so the crosshair/tooltip (synced across charts)
// and the reference line are a small HTML layer in Chart.tsx instead.
import { init, use, type ECharts } from "echarts/core";
import { LineChart } from "echarts/charts";
import { GridComponent } from "echarts/components";
import { CanvasRenderer } from "echarts/renderers";

use([LineChart, GridComponent, CanvasRenderer]);

export function createChart(el: HTMLElement): ECharts {
  return init(el, null, { renderer: "canvas" });
}

/** Pixel ↔ value conversion that never throws. ECharts throws from
 * convertTo/FromPixel until the chart has an option with axes (still loading,
 * or no data in the range); callers get null instead. Chart.tsx calls toPixel
 * during render (the shared crosshair), where a throw used to blank the page
 * (hovering one chart while another was still loading). */
export function hasAxes(c: ECharts | null): c is ECharts {
  if (!c || c.isDisposed()) return false;
  const o = c.getOption() as { xAxis?: unknown[] } | undefined;
  return !!o && Array.isArray(o.xAxis) && o.xAxis.length > 0;
}

export function toPixel(c: ECharts | null, finder: { xAxisIndex: number } | { yAxisIndex: number }, v: number): number | null {
  if (!hasAxes(c)) return null;
  try {
    const px = c.convertToPixel(finder, v) as unknown as number;
    return Number.isFinite(px) ? px : null;
  } catch {
    return null;
  }
}

export function fromPixel(c: ECharts | null, finder: { xAxisIndex: number }, px: number): number | null {
  if (!hasAxes(c)) return null;
  try {
    const v = c.convertFromPixel(finder, px) as unknown as number;
    return Number.isFinite(v) ? v : null;
  } catch {
    return null;
  }
}

export type { ECharts };
