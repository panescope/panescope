import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { useShell } from "../../shell";
import { buildOption, CHROME, formatValue, lastValue, PALETTE, sumSeries, timeText, valuesAt, type Plot } from "./chartModel";
import { createChart, fromPixel, toPixel, type ECharts } from "./echarts";
import { setHover, useHover } from "./hover";

type Props = {
  title: string;
  plot: Plot | null;
  window: { after: number; before: number };
  loading?: boolean;
  error?: string | null;
  height?: number;
  yMax?: number;
  /** Dashed horizontal reference line (e.g. GPU memory total), base units. */
  refLine?: { value: number; label: string };
  /** Charts in one group share the crosshair. */
  group?: string;
  /** Drag horizontally → (t0, t1) unix seconds. */
  onZoom?: (t0: number, t1: number) => void;
  /** What the title row shows: latest total, latest of a single series, or nothing. */
  headline?: "sum" | "single" | "none";
  compact?: boolean;
  className?: string;
  /** "no data since 14:02": the numbers stopped; shown in place of the latest value. */
  stale?: string | null;
};

const DRAG_MIN_PX = 8;

/**
 * ECharts wrapper: theme from the shell, resize observer, drag-to-zoom, and an
 * HTML crosshair + tooltip synchronized across the group (values first, names
 * after; names are rendered as text, never HTML).
 */
export function Chart({
  title,
  plot,
  window: win,
  loading,
  error,
  height = 150,
  yMax,
  refLine,
  group = "sys",
  onZoom,
  headline = "single",
  compact,
  className = "",
  stale,
}: Props) {
  const { dark } = useShell();
  const myId = useId();
  const host = useRef<HTMLDivElement>(null);
  const wrap = useRef<HTMLDivElement>(null);
  const band = useRef<HTMLDivElement>(null);
  const chart = useRef<ECharts | null>(null);
  const zoomRef = useRef(onZoom);
  zoomRef.current = onZoom;
  const [refY, setRefY] = useState<number | null>(null);
  const [size, setSize] = useState(0); // bump on resize so pixel positions are recomputed
  const hover = useHover(group);

  useLayoutEffect(() => {
    const el = host.current;
    if (!el) return;
    const c = createChart(el);
    chart.current = c;
    const ro = new ResizeObserver(() => {
      c.resize();
      setSize((n) => n + 1);
    });
    ro.observe(el);
    return () => {
      ro.disconnect();
      c.dispose();
      chart.current = null;
    };
  }, []);

  useEffect(() => {
    const c = chart.current;
    if (!c || !plot) return;
    c.setOption(buildOption({ plot, dark, window: win, yMax, refValue: refLine?.value, compact }), { replaceMerge: ["series"] });
    setRefY(refLine ? toPixel(c, { yAxisIndex: 0 }, refLine.value) : null);
  }, [plot, dark, win.after, win.before, yMax, refLine?.value, compact, size]);

  // Pointer layer: hover → shared crosshair; horizontal drag → zoom. touch-action:
  // pan-y keeps vertical page scrolling on phones; a tap pins the crosshair.
  useEffect(() => {
    const el = wrap.current;
    const bandEl = band.current;
    if (!el || !bandEl) return;
    let start: { x: number; y: number; id: number } | null = null;
    let dragging = false;
    const rel = (e: PointerEvent) => e.clientX - el.getBoundingClientRect().left;
    const toT = (px: number): number | null => {
      const v = fromPixel(chart.current, { xAxisIndex: 0 }, px);
      return v === null ? null : v / 1000;
    };
    const hoverAt = (e: PointerEvent) => {
      const t = toT(rel(e));
      setHover(group, t === null ? null : { t, source: myId });
    };
    const down = (e: PointerEvent) => {
      if (e.pointerType === "mouse" && e.button !== 0) return;
      start = { x: rel(e), y: e.clientY, id: e.pointerId };
      dragging = false;
    };
    const move = (e: PointerEvent) => {
      if (!start || e.pointerId !== start.id) {
        if (e.pointerType !== "touch") hoverAt(e);
        return;
      }
      const x = rel(e);
      const dx = x - start.x;
      if (!dragging) {
        if (Math.abs(dx) < DRAG_MIN_PX) {
          if (e.pointerType !== "touch") hoverAt(e);
          return;
        }
        if (Math.abs(e.clientY - start.y) > Math.abs(dx) || !zoomRef.current) {
          start = null;
          return;
        }
        dragging = true;
        setHover(group, null);
        try {
          el.setPointerCapture(e.pointerId);
        } catch {
          /* ignore */
        }
      }
      const w = el.clientWidth;
      const a = Math.max(0, Math.min(start.x, x));
      const b = Math.min(w, Math.max(start.x, x));
      bandEl.style.display = "block";
      bandEl.style.left = `${a}px`;
      bandEl.style.width = `${b - a}px`;
    };
    const end = (e: PointerEvent) => {
      if (!start || e.pointerId !== start.id) return;
      const x0 = start.x;
      start = null;
      bandEl.style.display = "none";
      if (!dragging) {
        hoverAt(e); // tap/click pins the crosshair here
        return;
      }
      dragging = false;
      const t0 = toT(x0);
      const t1 = toT(rel(e));
      if (t0 !== null && t1 !== null && zoomRef.current) zoomRef.current(t0, t1);
    };
    const cancel = () => {
      start = null;
      dragging = false;
      bandEl.style.display = "none";
    };
    const leave = (e: PointerEvent) => {
      if (e.pointerType !== "touch" && !dragging) setHover(group, null);
    };
    // A touch outside every chart clears a pinned crosshair.
    const outside = (e: PointerEvent) => {
      if (e.pointerType === "touch" && !(e.target as Element | null)?.closest?.("[data-chart]")) setHover(group, null);
    };
    el.addEventListener("pointerdown", down);
    el.addEventListener("pointermove", move);
    el.addEventListener("pointerup", end);
    el.addEventListener("pointercancel", cancel);
    el.addEventListener("pointerleave", leave);
    document.addEventListener("pointerdown", outside, true);
    return () => {
      el.removeEventListener("pointerdown", down);
      el.removeEventListener("pointermove", move);
      el.removeEventListener("pointerup", end);
      el.removeEventListener("pointercancel", cancel);
      el.removeEventListener("pointerleave", leave);
      document.removeEventListener("pointerdown", outside, true);
    };
  }, [group, myId]);

  const pal = dark ? PALETTE.dark : PALETTE.light;
  const ch = dark ? CHROME.dark : CHROME.light;
  const at = plot && hover ? valuesAt(plot, hover.t) : null;
  const atPx = at ? toPixel(chart.current, { xAxisIndex: 0 }, at.t * 1000) : null;
  const inside = atPx != null && Number.isFinite(atPx) && atPx >= 0 && atPx <= (wrap.current?.clientWidth ?? 0);
  const mine = hover?.source === myId;

  let head: string | null = null;
  if (plot && headline !== "none") {
    if (at && inside) {
      const vals = at.rows.map((r) => r.value).filter((v): v is number => v != null);
      head = headline === "sum" ? formatValue(plot.unit, vals.length ? vals.reduce((a, b) => a + b, 0) : null) : at.rows.length === 1 ? formatValue(plot.unit, at.rows[0]!.value) : null;
    } else {
      const v = headline === "sum" ? lastValue(sumSeries(plot)) : plot.series.length === 1 ? lastValue(plot.series[0]!.values) : null;
      head = v == null ? null : formatValue(plot.unit, v);
    }
  }
  const empty = plot && plot.ts.length === 0;
  const wrapW = wrap.current?.clientWidth ?? 0;

  return (
    <div data-chart className={"min-w-0 rounded-lg border border-slate-200 bg-white p-2 dark:border-slate-800 dark:bg-slate-900 " + className}>
      <div className="mb-1 flex min-w-0 items-baseline gap-2 px-0.5">
        <h4 className="min-w-0 flex-1 truncate text-xs font-medium text-slate-600 dark:text-slate-300" title={title}>
          {title}
        </h4>
        {stale && !(at && inside) ? (
          <span className="shrink-0 truncate text-xs font-medium text-amber-700 dark:text-amber-400" title="Netdata sends no new numbers for this chart">
            {stale}
          </span>
        ) : (
          head != null && <span className={"shrink-0 text-sm font-semibold tabular-nums " + (at && inside ? "text-sky-700 dark:text-sky-300" : "")}>{head}</span>
        )}
      </div>
      {plot && plot.series.length > 1 && (
        <div className="mb-0.5 flex flex-wrap gap-x-2.5 gap-y-0.5 px-0.5 text-[11px] text-slate-500 dark:text-slate-400">
          {plot.series.map((s) => (
            <span key={s.name} className="inline-flex items-center gap-1">
              <span
                className="inline-block"
                style={
                  plot.stacked
                    ? { width: 8, height: 8, borderRadius: 2, background: pal[s.color % 8] }
                    : { width: 10, height: 0, borderTop: `2px ${s.dashed ? "dashed" : "solid"} ${pal[s.color % 8]}` }
                }
              />
              {s.name}
            </span>
          ))}
        </div>
      )}
      <div ref={wrap} className="relative select-none" style={{ height, touchAction: "pan-y" }}>
        <div ref={host} className="absolute inset-0" />
        {refLine && refY != null && Number.isFinite(refY) && (
          <div className="pointer-events-none absolute right-1.5" style={{ top: refY - 1, left: 28, borderTop: `1px dashed ${ch.text}` }}>
            <span className="absolute -top-3.5 right-0 text-[10px]" style={{ color: ch.text }}>
              {refLine.label}
            </span>
          </div>
        )}
        {inside && <div className="pointer-events-none absolute inset-y-0 w-px" style={{ left: atPx!, background: ch.text, opacity: 0.7 }} />}
        {mine && inside && at && (
          <div
            className="pointer-events-none absolute top-1 z-10 min-w-[7rem] rounded-md border px-2 py-1 text-xs shadow-lg"
            style={{
              background: ch.tipBg,
              borderColor: ch.tipBorder,
              color: ch.strong,
              ...(atPx! > wrapW / 2 ? { right: wrapW - atPx! + 8 } : { left: atPx! + 8 }),
            }}
          >
            <div className="mb-0.5 text-[11px]" style={{ color: ch.text }}>
              {timeText(at.t, win.before - win.after)}
            </div>
            {at.rows.map((r) => (
              <div key={r.name} className="flex items-center gap-1.5 whitespace-nowrap leading-snug">
                <span className="inline-block" style={{ width: 10, height: 2, background: pal[r.color % 8] }} />
                <b className="tabular-nums">{formatValue(plot!.unit, r.value)}</b>
                <span style={{ color: ch.text }}>{r.name}</span>
              </div>
            ))}
          </div>
        )}
        <div ref={band} className="pointer-events-none absolute inset-y-0 hidden" style={{ background: ch.band, borderLeft: `1px solid ${ch.bandBorder}`, borderRight: `1px solid ${ch.bandBorder}` }} />
        {(!plot || empty || error) && (
          <div className="pointer-events-none absolute inset-0 flex items-center justify-center px-2 text-center text-xs text-slate-400">
            {error ? error : !plot ? (loading ? "Loading…" : "") : "No data in this range"}
          </div>
        )}
      </div>
    </div>
  );
}
