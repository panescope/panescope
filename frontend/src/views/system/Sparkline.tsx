import { useShell } from "../../shell";
import { PALETTE } from "./chartModel";

/** Tiny inline SVG line (tables and KPI tiles); not interactive, the value sits next to it.
 * `fit` scales between the data's min and max instead of from 0 (slow drifts, e.g. disk usage). */
export function Sparkline({ values, color = 0, width = 80, height = 22, max, fluid, fit }: { values: (number | null)[]; color?: number; width?: number; height?: number; max?: number; fluid?: boolean; fit?: boolean }) {
  const { dark } = useShell();
  const pts = values.map((v, i) => [i, v] as const).filter((p): p is readonly [number, number] => p[1] != null);
  if (pts.length < 2) return <svg width={fluid ? "100%" : width} height={height} aria-hidden />;
  const n = values.length - 1 || 1;
  const lo = fit ? Math.min(...pts.map((p) => p[1])) : 0;
  const hi = Math.max(max ?? 0, ...pts.map((p) => p[1])) - lo || 1;
  const d = pts
    .map(([i, v], k) => `${k ? "L" : "M"}${((i / n) * (width - 2) + 1).toFixed(1)},${(height - 1.5 - ((v - lo) / hi) * (height - 3)).toFixed(1)}`)
    .join("");
  const c = (dark ? PALETTE.dark : PALETTE.light)[color % 8];
  return (
    <svg width={fluid ? "100%" : width} height={height} viewBox={`0 0 ${width} ${height}`} preserveAspectRatio={fluid ? "none" : undefined} aria-hidden className="block shrink-0">
      <path d={`${d}L${(((pts[pts.length - 1]![0]) / n) * (width - 2) + 1).toFixed(1)},${height - 1}L${((pts[0]![0] / n) * (width - 2) + 1).toFixed(1)},${height - 1}Z`} fill={c} opacity={0.12} />
      <path d={d} fill="none" stroke={c} strokeWidth={1.5} strokeLinejoin="round" strokeLinecap="round" vectorEffect="non-scaling-stroke" />
    </svg>
  );
}
