// ChartData (Netdata via the backend) → plot model → ECharts option. Pure, so
// the transforms are unit-tested. One categorical palette for every chart,
// colours fixed per meaning (user/system/iowait, read/write, rx/tx, used/avail)
// in both themes; the dark column is the same hues stepped for the dark surface
// (validated with the dataviz skill's validator against white and slate-900).
import type { ChartData, Series } from "../../api/system";
import { clockTime, formatBytes } from "../../lib/format";

/** A chart, disk or mount row whose numbers stopped arriving: "no data since 14:02"; null while current
 *  (or when an older backend sends no age). */
export function staleText(x: { stale?: boolean; updated?: number | null } | undefined, now = Date.now() / 1000): string | null {
  if (!x?.stale) return null;
  return x.updated ? `no data since ${clockTime(x.updated, now)}` : "no data";
}

export const PALETTE = {
  light: ["#2a78d6", "#eb6834", "#1baf7a", "#eda101", "#e87ba4", "#008300", "#6250d6", "#e34948"],
  dark: ["#3987e5", "#d95926", "#199e70", "#c98500", "#d55181", "#008300", "#9085e9", "#e66767"],
} as const;

/** Slot index (0-based) per series meaning. */
export const ROLE = { blue: 0, orange: 1, aqua: 2, yellow: 3, magenta: 4, green: 5, violet: 6, red: 7 } as const;
export type Role = keyof typeof ROLE;

const NAME_ROLE: Record<string, Role> = {
  // CPU
  user: "blue",
  system: "orange",
  iowait: "yellow",
  other: "violet",
  // directions: in/read/rx = blue, out/write/tx = orange
  read: "blue",
  reads: "blue",
  received: "blue",
  rx: "blue",
  in: "blue",
  write: "orange",
  writes: "orange",
  sent: "orange",
  tx: "orange",
  out: "orange",
  // memory
  used: "blue",
  ram: "blue",
  rss: "blue",
  mem: "blue",
  cached: "violet",
  buffers: "magenta",
  free: "aqua",
  avail: "aqua",
  swap: "orange",
  // load
  load1: "blue",
  load5: "aqua",
  load15: "violet",
};

export function roleOf(name: string, fallbackIdx = 0): number {
  const r = NAME_ROLE[name.toLowerCase()];
  return r ? ROLE[r] : fallbackIdx % 8;
}

export const CHROME = {
  light: { text: "#64748b", strong: "#0f172a", grid: "#e2e8f0", axis: "#cbd5e1", tipBg: "#ffffff", tipBorder: "#e2e8f0", band: "rgba(14,165,233,0.12)", bandBorder: "#0ea5e9" },
  dark: { text: "#94a3b8", strong: "#f1f5f9", grid: "#1e293b", axis: "#334155", tipBg: "#0f172a", tipBorder: "#334155", band: "rgba(56,189,248,0.16)", bandBorder: "#38bdf8" },
} as const;

// ---- units ----

export type UnitKind = "percent" | "bytes" | "bytes/s" | "bits/s" | "load" | "celsius" | "watts" | "raw";
export type Unit = { kind: UnitKind; scale: number };

/** Netdata units → a display kind and the factor to base units (bytes, bits). */
export function unitOf(units: string): Unit {
  const u = units.trim();
  switch (u) {
    case "percentage":
    case "%":
      return { kind: "percent", scale: 1 };
    case "B":
      return { kind: "bytes", scale: 1 };
    case "KiB":
      return { kind: "bytes", scale: 1024 };
    case "MiB":
      return { kind: "bytes", scale: 1024 ** 2 };
    case "GiB":
      return { kind: "bytes", scale: 1024 ** 3 };
    case "KiB/s":
      return { kind: "bytes/s", scale: 1024 };
    case "MiB/s":
      return { kind: "bytes/s", scale: 1024 ** 2 };
    case "kilobits/s":
      return { kind: "bits/s", scale: 1000 };
    case "megabits/s":
      return { kind: "bits/s", scale: 1e6 };
    case "Celsius":
      return { kind: "celsius", scale: 1 };
    case "Watts":
    case "W":
      return { kind: "watts", scale: 1 };
    case "load":
      return { kind: "load", scale: 1 };
    default:
      return { kind: "raw", scale: 1 };
  }
}

function compact(v: number, digits = 1): string {
  const a = Math.abs(v);
  if (a >= 1e9) return (v / 1e9).toFixed(digits) + "G";
  if (a >= 1e6) return (v / 1e6).toFixed(digits) + "M";
  if (a >= 1e3) return (v / 1e3).toFixed(digits) + "k";
  if (a >= 100 || a === 0) return Math.round(v).toString();
  return v.toFixed(a >= 10 ? 1 : 2).replace(/\.?0+$/, "") || "0";
}

/** Axis-label bytes: integers above 10 (35.4 MiB → "35 MiB"). */
function shortBytes(v: number): string {
  const t = formatBytes(v);
  const m = /^([\d.]+) (.+)$/.exec(t);
  if (!m) return t;
  const n = Number(m[1]);
  return `${n >= 10 || Number.isInteger(n) ? Math.round(n) : n.toFixed(1)} ${m[2]}`;
}

/** Value in base units → text. `short` drops decimals for axis labels. */
export function formatValue(kind: UnitKind, v: number | null | undefined, short = false): string {
  if (v == null || !Number.isFinite(v)) return "—";
  switch (kind) {
    case "percent":
      return (short || Math.abs(v) >= 10 ? Math.round(v).toString() : v.toFixed(1)) + "%";
    case "bytes":
      return short ? shortBytes(v) : formatBytes(v);
    case "bytes/s":
      return (short ? shortBytes(v) : formatBytes(v)) + "/s";
    case "bits/s":
    {
      const c = compact(v, short ? 0 : 1);
      return /[kMG]$/.test(c) ? `${c.slice(0, -1)} ${c.slice(-1)}b/s` : `${c} b/s`;
    }
    case "celsius":
      return `${Math.round(v)}°C`;
    case "watts":
      return `${Math.round(v)} W`;
    case "load":
      return v.toFixed(short ? 0 : 2);
    default:
      return compact(v);
  }
}

// ---- plot model ----

export type PlotSeries = { name: string; color: number; values: (number | null)[]; dashed?: boolean };
export type Plot = { ts: number[]; series: PlotSeries[]; unit: UnitKind; stacked: boolean; title?: string };

export type PlotOpts = {
  /** Dimensions to keep, in this order (case-insensitive). Others are folded into `other` if given, else dropped. */
  keep?: string[];
  /** Name of a series that sums every dimension not in `keep`. */
  other?: string;
  /** Rename dimensions (after keep/fold). */
  rename?: Record<string, string>;
  /** Stack the series (areas). */
  stacked?: boolean;
  /** Fixed colour slot for every series (single-series charts, e.g. per GPU). */
  color?: number;
};

/**
 * ChartData → Plot: rows sorted oldest first, values scaled to base units,
 * Netdata's negative "out" directions (sent, writes) made positive.
 */
export function toPlot(cd: ChartData, opts: PlotOpts = {}): Plot {
  const unit = unitOf(cd.units);
  const rows = [...cd.data].sort((a, b) => a[0] - b[0]);
  const ts = rows.map((r) => r[0]);
  const col = (i: number) => rows.map((r) => {
    const v = r[i + 1];
    return v == null || !Number.isFinite(v) ? null : Math.abs(v) * unit.scale;
  });
  const lower = cd.labels.map((l) => l.toLowerCase());
  let picked: { name: string; values: (number | null)[] }[];
  if (opts.keep) {
    const keep = opts.keep.map((k) => k.toLowerCase());
    picked = keep.flatMap((k) => {
      const i = lower.indexOf(k);
      return i >= 0 ? [{ name: cd.labels[i]!, values: col(i) }] : [];
    });
    if (opts.other) {
      const rest = lower.map((l, i) => (keep.includes(l) ? -1 : i)).filter((i) => i >= 0);
      if (rest.length) {
        const cols = rest.map(col);
        const values = ts.map((_, j) => {
          let s = 0;
          let any = false;
          for (const c of cols) {
            const v = c[j];
            if (v != null) {
              s += v;
              any = true;
            }
          }
          return any ? s : null;
        });
        picked.push({ name: opts.other, values });
      }
    }
  } else {
    picked = cd.labels.map((name, i) => ({ name, values: col(i) }));
  }
  const series = picked.map((p, i) => {
    const name = opts.rename?.[p.name] ?? p.name;
    return { name, values: p.values, color: opts.color ?? roleOf(p.name, i) };
  });
  return { ts, series, unit: unit.kind, stacked: !!opts.stacked, title: cd.title };
}

/** Sum of all series at each row (null if every value is null). */
export function sumSeries(p: Plot): (number | null)[] {
  return p.ts.map((_, j) => {
    let s = 0;
    let any = false;
    for (const se of p.series) {
      const v = se.values[j];
      if (v != null) {
        s += v;
        any = true;
      }
    }
    return any ? s : null;
  });
}

/** Last non-null value of a column. */
export function lastValue(values: (number | null)[]): number | null {
  for (let i = values.length - 1; i >= 0; i--) {
    const v = values[i];
    if (v != null) return v;
  }
  return null;
}

/** Latest value of one dimension of a ChartData, in base units (abs). */
export function latest(cd: ChartData | undefined, dim?: string): number | null {
  if (!cd) return null;
  const p = toPlot(cd, dim ? { keep: [dim] } : {});
  if (dim) return p.series[0] ? lastValue(p.series[0].values) : null;
  return lastValue(sumSeries(p));
}

// ---- ECharts option ----

export type OptionInput = {
  plot: Plot;
  dark: boolean;
  /** x axis window, unix seconds (all charts share it, so crosshairs line up). */
  window: { after: number; before: number };
  yMax?: number;
  /** Horizontal reference value (e.g. GPU memory total), base units: the y axis reaches it. */
  refValue?: number;
  compact?: boolean;
};

/** Plot → ECharts option (canvas line charts; areas when stacked). No tooltip component: see Chart.tsx. */
export function buildOption({ plot, dark, window: win, yMax, refValue, compact: small }: OptionInput): Record<string, unknown> {
  const pal = dark ? PALETTE.dark : PALETTE.light;
  const ch = dark ? CHROME.dark : CHROME.light;
  const kind = plot.unit;
  const series = plot.series.map((s) => {
    const color = pal[s.color % pal.length]!;
    return {
      type: "line",
      name: s.name,
      data: s.values.map((v, j) => [plot.ts[j]! * 1000, v]),
      showSymbol: false,
      connectNulls: false,
      animation: false,
      silent: true,
      color,
      lineStyle: { width: plot.stacked ? 1 : 2, color, type: s.dashed ? "dashed" : "solid" },
      emphasis: { disabled: true },
      ...(plot.stacked ? { stack: "total", areaStyle: { color, opacity: dark ? 0.55 : 0.6 } } : {}),
    };
  });
  return {
    animation: false,
    backgroundColor: "transparent",
    textStyle: { fontFamily: "ui-sans-serif, system-ui, -apple-system, 'Segoe UI', Roboto, Arial, sans-serif" },
    grid: { left: 10, right: 8, top: 8, bottom: 2, containLabel: true },
    xAxis: {
      type: "time",
      min: win.after * 1000,
      max: win.before * 1000,
      axisLine: { lineStyle: { color: ch.axis } },
      axisTick: { show: false },
      splitLine: { show: false },
      splitNumber: small ? 3 : 4,
      axisLabel: {
        color: ch.text,
        fontSize: 10,
        hideOverlap: true,
        formatter: { year: "{yyyy}", month: "{MM}-{dd}", day: "{MM}-{dd}", hour: "{HH}:{mm}", minute: "{HH}:{mm}", second: "{HH}:{mm}:{ss}", millisecond: "{HH}:{mm}:{ss}" },
      },
    },
    yAxis: {
      type: "value",
      min: 0,
      max: yMax ?? (refValue !== undefined ? (v: { max: number }) => Math.max(v.max, refValue) : undefined),
      splitNumber: small ? 2 : 3,
      ...(yMax === 100 ? { interval: small ? 50 : 25 } : {}),
      axisLabel: { color: ch.text, fontSize: 10, formatter: (v: number) => formatValue(kind, v, true) },
      splitLine: { lineStyle: { color: ch.grid } },
    },
    series,
  };
}

/** Index of the sample nearest to t in an ascending ts array (-1 if empty). */
export function nearestIndex(ts: number[], t: number): number {
  if (!ts.length) return -1;
  let lo = 0;
  let hi = ts.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (ts[mid]! < t) lo = mid + 1;
    else hi = mid;
  }
  if (lo > 0 && Math.abs(ts[lo - 1]! - t) <= Math.abs(ts[lo]! - t)) return lo - 1;
  return lo;
}

/** Values of every series at the sample nearest to t (null when t is off the data by more than 2 steps). */
export function valuesAt(plot: Plot, t: number): { t: number; rows: { name: string; color: number; value: number | null }[] } | null {
  const i = nearestIndex(plot.ts, t);
  if (i < 0) return null;
  const step = plot.ts.length > 1 ? (plot.ts[plot.ts.length - 1]! - plot.ts[0]!) / (plot.ts.length - 1) : 60;
  if (Math.abs(plot.ts[i]! - t) > Math.max(step * 2, 1)) return null;
  return { t: plot.ts[i]!, rows: plot.series.map((s) => ({ name: s.name, color: s.color, value: s.values[i] ?? null })) };
}

export function timeText(t: number, spanSec: number): string {
  const d = new Date(t * 1000);
  const p = (n: number) => String(n).padStart(2, "0");
  const hm = `${p(d.getHours())}:${p(d.getMinutes())}`;
  return spanSec > 86400 ? `${p(d.getMonth() + 1)}-${p(d.getDate())} ${hm}` : `${hm}:${p(d.getSeconds())}`;
}

// ---- recorder series (process detail) ----

/** Series (recorder) → plots for the four detail charts. Pure. */
export function seriesPlots(s: Series): { cpu: Plot; rss: Plot; gpu: Plot | null; io: Plot | null } {
  const agg = s.resolution === 300;
  const cpu: Plot = {
    ts: s.ts,
    unit: "percent",
    stacked: false,
    series: [
      { name: agg ? "cpu avg" : "cpu", color: ROLE.blue, values: s.cpu },
      ...(agg && s.cpu_max ? [{ name: "cpu max", color: ROLE.violet, values: s.cpu_max, dashed: true }] : []),
    ],
  };
  const rss: Plot = {
    ts: s.ts,
    unit: "bytes",
    stacked: false,
    series: [
      { name: agg ? "rss avg" : "rss", color: ROLE.blue, values: s.rss },
      ...(agg && s.rss_max ? [{ name: "rss max", color: ROLE.violet, values: s.rss_max, dashed: true }] : []),
    ],
  };
  const hasGpu = s.gpu_mem.some((v) => v != null && v > 0);
  const hasIo = s.io_read.some((v) => v != null) || s.io_write.some((v) => v != null);
  return {
    cpu,
    rss,
    gpu: hasGpu ? { ts: s.ts, unit: "bytes", stacked: false, series: [{ name: "gpu mem", color: ROLE.green, values: s.gpu_mem }] } : null,
    io: hasIo
      ? {
          ts: s.ts,
          unit: "bytes/s",
          stacked: false,
          series: [
            { name: "read", color: ROLE.blue, values: s.io_read },
            { name: "write", color: ROLE.orange, values: s.io_write },
          ],
        }
      : null,
  };
}
