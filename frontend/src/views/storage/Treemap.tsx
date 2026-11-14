// Treemap of the viewed folder, 2 levels (D46). A small squarified layout
// (storageModel.squarify) drawn as positioned HTML tiles instead of ECharts'
// TreemapChart: that one adds 106 kB of its own modules (plus 7 kB to the
// shared ECharts chunk, then at 447 of 450 kB), which cannot fit the 120 kB
// Storage chunk budget; this way /storage fetches no ECharts at all.
// A tap on a tile drills in; hovering names the tile in the line below.
import { useMemo, useState } from "react";
import type { TreeNode } from "../../api/storage";
import { formatBytes } from "../../lib/format";
import { useShell } from "../../shell";
import { PALETTE } from "../system/chartModel";
import { useWidth } from "../system/data";
import { shareBase, squarify, treemapData, type Rect, type TreemapDatum } from "./storageModel";

type Props = { node: TreeNode; onDrill: (path: string) => void; height: number };

/** Mix a #rrggbb colour towards another (t = 0 → a, 1 → b). */
function mix(a: string, b: string, t: number): string {
  const p = (s: string) => [1, 3, 5].map((i) => parseInt(s.slice(i, i + 2), 16));
  const x = p(a);
  const y = p(b);
  return "#" + x.map((v, i) => Math.round(v + (y[i]! - v) * t).toString(16).padStart(2, "0")).join("");
}

/** Relative luminance of #rrggbb (WCAG), to pick dark text on light tiles. */
function luminance(c: string): number {
  const [r, g, b] = [1, 3, 5].map((i) => {
    const v = parseInt(c.slice(i, i + 2), 16) / 255;
    return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r! + 0.7152 * g! + 0.0722 * b!;
}

const isFolded = (d: TreemapDatum) => d.kind === "other_dirs" || d.kind === "small_files";

function colorFor(d: TreemapDatum, dark: boolean): string {
  const pal = dark ? PALETTE.dark : PALETTE.light;
  if (isFolded(d)) return dark ? "#475569" : "#94a3b8";
  if (d.kind === "virtual" || d.kind === "denied") return pal[6];
  if (d.kind === "file") return dark ? "#64748b" : "#7c8ba1";
  // Blue, aqua, yellow, magenta, green, orange: no red (reads as an error), violet = docker.
  const order = [0, 2, 3, 4, 5, 1];
  return pal[order[d.colorIdx % order.length]!]!;
}

const HEADER = 18; // level-1 name strip when its children are drawn inside
const GAP = 2;

type Tile = { d: TreemapDatum; r: Rect; color: string; level: 1 | 2; header: boolean };

function layout(data: TreemapDatum[], w: number, h: number, dark: boolean): Tile[] {
  const bg = dark ? "#0f172a" : "#ffffff";
  const tiles: Tile[] = [];
  const rects = squarify(
    data.map((d) => d.value),
    { x: 0, y: 0, w, h },
  );
  data.forEach((d, i) => {
    const r = rects[i]!;
    if (r.w < 1 || r.h < 1) return;
    const color = colorFor(d, dark);
    const kids = d.children ?? [];
    const nested = kids.length > 0 && r.w > 48 && r.h > HEADER + 24;
    tiles.push({ d, r, color, level: 1, header: nested });
    if (!nested) return;
    const inner = { x: r.x + GAP, y: r.y + HEADER, w: r.w - 2 * GAP, h: r.h - HEADER - GAP };
    const sub = squarify(
      kids.map((k) => k.value),
      inner,
    );
    kids.forEach((k, j) => {
      const s = sub[j]!;
      if (s.w < 1 || s.h < 1) return;
      const c = k.name === "" ? mix(color, bg, 0.7) : isFolded(k) ? mix(color, bg, 0.5) : mix(color, bg, 0.1 + (j % 4) * 0.1);
      tiles.push({ d: k, r: s, color: c, level: 2, header: false });
    });
  });
  return tiles;
}

export default function Treemap({ node, onDrill, height }: Props) {
  const { dark } = useShell();
  const [ref, width] = useWidth<HTMLDivElement>();
  const [hover, setHover] = useState<TreemapDatum | null>(null);
  const data = useMemo(() => treemapData(node), [node]);
  const tiles = useMemo(() => (width > 0 ? layout(data, width, height, dark) : []), [data, width, height, dark]);
  const base = shareBase(node);

  return (
    <div className="min-w-0">
      <div ref={ref} className="relative w-full overflow-hidden rounded-md" style={{ height }} role="group" aria-label={`Treemap of ${node.path ?? node.name}`} onMouseLeave={() => setHover(null)}>
        {tiles.map((t, i) => {
          const { r, d } = t;
          const label = d.name !== "" && r.w >= 36 && r.h >= (t.header ? HEADER : 16);
          const twoLines = !t.header && r.h >= 32 && r.w >= 44;
          const darkText = luminance(t.color) > 0.42;
          return (
            <div
              key={i}
              onClick={d.drill ? () => onDrill(d.drill!) : undefined}
              onMouseEnter={() => setHover(d.name ? d : null)}
              role={d.drill ? "button" : undefined}
              tabIndex={d.drill && t.level === 1 ? 0 : undefined}
              onKeyDown={d.drill ? (e) => (e.key === "Enter" || e.key === " ") && (e.preventDefault(), onDrill(d.drill!)) : undefined}
              title={d.name ? `${d.name} · ${formatBytes(d.value)}` : undefined}
              className={"absolute overflow-hidden " + (d.drill ? "cursor-pointer hover:brightness-110" : "")}
              style={{
                left: r.x,
                top: r.y,
                width: Math.max(0, r.w - (t.level === 1 ? GAP : 1)),
                height: Math.max(0, r.h - (t.level === 1 ? GAP : 1)),
                background: t.color,
                color: darkText ? "#0f172a" : "#ffffff",
                borderRadius: t.level === 1 ? 3 : 1,
                outline: hover === d ? "2px solid rgba(255,255,255,0.85)" : undefined,
                outlineOffset: -2,
              }}
            >
              {label && (
                <div className="pointer-events-none px-1 pt-0.5 text-[11px] leading-[14px]" style={t.header ? { height: HEADER, display: "flex", gap: 6, alignItems: "center", paddingTop: 0 } : undefined}>
                  <div className={"truncate " + (t.level === 1 ? "font-semibold" : "")} style={t.header ? { minWidth: 0 } : undefined}>
                    {d.name}
                  </div>
                  {(t.header || twoLines) && <div className={"shrink-0 truncate tabular-nums " + (t.header ? "opacity-90" : "opacity-85")}>{formatBytes(d.value)}</div>}
                </div>
              )}
            </div>
          );
        })}
        {width > 0 && !tiles.length && <div className="flex h-full items-center justify-center text-xs text-slate-500">Nothing to draw here</div>}
      </div>
      <div className="mt-1 h-4 truncate text-[11px] text-slate-500 dark:text-slate-400">
        {hover ? (
          <>
            <b className="font-medium text-slate-700 dark:text-slate-200">{hover.name}</b> · {formatBytes(hover.value)}
            {base > 0 && ` · ${((hover.value / base) * 100).toFixed(1)}% of this folder`}
            {hover.drill ? " · click to open" : ""}
          </>
        ) : (
          "Tap a tile to open that folder"
        )}
      </div>
    </div>
  );
}
