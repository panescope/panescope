// Overview · CPU & load · Memory · GPUs · Disks · Network (D34). Chart ids
// always come from the catalog; nothing here knows a GPU uuid or a disk name.
import { useMemo } from "react";
import type { Catalog } from "../../api/system";
import { formatBytes } from "../../lib/format";
import { Chart } from "./Chart";
import { formatValue, lastValue, latest, ROLE, staleText, sumSeries, toPlot, type Plot, type PlotOpts } from "./chartModel";
import { useCharts, useRange, type ChartsState } from "./data";
import { Grid, Section } from "./Section";
import { Sparkline } from "./Sparkline";

const CPU_OPTS: PlotOpts = { keep: ["user", "system", "iowait"], other: "other", stacked: true };
const RAM_OPTS: PlotOpts = { keep: ["used", "cached", "buffers", "free"], stacked: true };

function plotOf(st: ChartsState, id: string | undefined, opts?: PlotOpts): Plot | null {
  const cd = id ? st.charts[id] : undefined;
  return cd ? toPlot(cd, opts) : null;
}

/** Common props for a Chart bound to a ChartsState. */
function useChartProps(st: ChartsState) {
  const { zoom } = useRange();
  return (id: string | undefined) => ({
    window: st.win,
    loading: st.loading,
    error: (id && st.errors[id]) || (st.error && !(id && st.charts[id]) ? st.error : null),
    onZoom: zoom,
    stale: staleText(id ? st.charts[id] : undefined),
  });
}

// ---------------------------------------------------------------- Overview

function Tile({ label, value, sub, spark, color = 0, max, tone }: { label: string; value: string; sub?: string; spark?: (number | null)[]; color?: number; max?: number; tone?: "warn" | "crit" }) {
  return (
    <div className="flex min-w-0 flex-col rounded-lg border border-slate-200 bg-white p-2.5 dark:border-slate-800 dark:bg-slate-900">
      <div className="truncate text-xs text-slate-500 dark:text-slate-400">{label}</div>
      <div
        className={
          "mt-0.5 text-xl font-semibold tabular-nums leading-tight " +
          (tone === "crit" ? "text-red-600 dark:text-red-400" : tone === "warn" ? "text-amber-600 dark:text-amber-400" : "")
        }
      >
        {value}
      </div>
      {sub && <div className="mt-0.5 truncate text-[11px] text-slate-500 dark:text-slate-400">{sub}</div>}
      {spark && (
        <div className="mt-1.5">
          <Sparkline values={spark} color={color} max={max} fluid height={24} width={120} />
        </div>
      )}
    </div>
  );
}

export function Overview({ cat }: { cat: Catalog }) {
  return (
    <Section id="overview" title="Overview">
      {({ active, width }) => <OverviewBody cat={cat} active={active} width={width} />}
    </Section>
  );
}

function OverviewBody({ cat, active, width }: { cat: Catalog; active: boolean; width: number }) {
  const ids = useMemo(
    () => [cat.system.cpu, cat.system.load, cat.system.ram, cat.system.net, ...cat.gpus.flatMap((g) => [g.charts.util, g.charts.mem, g.charts.temp, g.charts.power])],
    [cat],
  );
  const st = useCharts(ids, active, 120);
  const c = st.charts;
  const cpu = c[cat.system.cpu] ? toPlot(c[cat.system.cpu]!, CPU_OPTS) : null;
  const cpuTotal = cpu ? sumSeries(cpu) : [];
  const dimLast = (name: string) => (cpu ? lastValue(cpu.series.find((s) => s.name === name)?.values ?? []) : null);
  const load = c[cat.system.load] ? toPlot(c[cat.system.load]!) : null;
  const ram = c[cat.system.ram] ? toPlot(c[cat.system.ram]!) : null;
  const ramUsed = ram?.series.find((s) => s.name === "used")?.values ?? [];
  const ramTotal = ram ? lastValue(sumSeries(ram)) : null;
  const usedNow = lastValue(ramUsed);
  const net = c[cat.system.net] ? toPlot(c[cat.system.net]!) : null;
  const root = cat.mounts.find((m) => m.mount === "/");
  const rootStale = staleText(root);
  const rootPct = root && root.total && !rootStale ? (root.used / root.total) * 100 : null;
  const tileCols = width >= 1180 ? 7 : width >= 900 ? 4 : width >= 560 ? 3 : 2;
  return (
    <>
      <Grid cols={tileCols}>
        <Tile
          label="CPU"
          value={formatValue("percent", lastValue(cpuTotal))}
          sub={`user ${formatValue("percent", dimLast("user"))} · sys ${formatValue("percent", dimLast("system"))} · io ${formatValue("percent", dimLast("iowait"))}`}
          spark={cpuTotal}
          max={100}
        />
        <Tile
          label="Load (1 min)"
          value={formatValue("load", load ? lastValue(load.series[0]?.values ?? []) : null)}
          sub={load ? `5m ${formatValue("load", lastValue(load.series[1]?.values ?? []))} · 15m ${formatValue("load", lastValue(load.series[2]?.values ?? []))}` : undefined}
          spark={load?.series[0]?.values}
        />
        <Tile
          label="Memory used"
          value={ramTotal && usedNow != null ? formatValue("percent", (usedNow / ramTotal) * 100) : "—"}
          sub={ramTotal ? `${formatBytes(usedNow)} of ${formatBytes(ramTotal)}` : undefined}
          spark={ramUsed}
          max={ramTotal ?? undefined}
        />
        {cat.gpus.map((g) => {
          const util = c[g.charts.util] ? toPlot(c[g.charts.util]!) : null;
          const memUsed = latest(c[g.charts.mem], "used");
          const temp = latest(c[g.charts.temp]);
          const power = latest(c[g.charts.power]);
          const u = util ? lastValue(util.series[0]?.values ?? []) : null;
          return (
            <Tile
              key={g.uuid}
              label={`GPU ${g.index}`}
              value={formatValue("percent", u)}
              sub={`${formatBytes(memUsed)} / ${formatBytes(g.mem_total)} · ${formatValue("celsius", temp)} · ${formatValue("watts", power)}`}
              spark={util?.series[0]?.values}
              color={g.index % 2 ? ROLE.orange : ROLE.blue}
              max={100}
            />
          );
        })}
        <Tile
          label="Root disk"
          value={rootPct != null ? formatValue("percent", rootPct) : "—"}
          sub={rootStale ?? (root ? `${formatBytes(root.avail)} free of ${formatBytes(root.total)}` : "no root mount")}
          tone={rootPct != null && rootPct >= 95 ? "crit" : rootPct != null && rootPct >= 90 ? "warn" : undefined}
        />
        <Tile
          label="Network"
          value={net ? formatValue("bits/s", lastValue(net.series[0]?.values ?? [])) : "—"}
          sub={net ? `rx · tx ${formatValue("bits/s", lastValue(net.series[1]?.values ?? []))}` : undefined}
          spark={net?.series[0]?.values}
        />
      </Grid>
      {st.error && !Object.keys(c).length && <p className="mt-2 text-xs text-red-600 dark:text-red-400">{st.error}</p>}
    </>
  );
}

// ---------------------------------------------------------------- CPU & load

export function CpuSection({ cat }: { cat: Catalog }) {
  return (
    <Section id="cpu" title="CPU & load" maxCols={2}>
      {({ active, cols, points }) => <CpuBody cat={cat} active={active} cols={cols} points={points} />}
    </Section>
  );
}

function CpuBody({ cat, active, cols, points }: { cat: Catalog; active: boolean; cols: number; points: number }) {
  const st = useCharts([cat.system.cpu, cat.system.load], active, points);
  const p = useChartProps(st);
  return (
    <Grid cols={cols}>
      <Chart title="CPU utilization (all cores)" plot={plotOf(st, cat.system.cpu, CPU_OPTS)} yMax={100} headline="sum" height={170} {...p(cat.system.cpu)} />
      <Chart title="Load average" plot={plotOf(st, cat.system.load)} headline="none" height={170} {...p(cat.system.load)} />
    </Grid>
  );
}

// ---------------------------------------------------------------- Memory

export function MemorySection({ cat }: { cat: Catalog }) {
  return (
    <Section id="memory" title="Memory" maxCols={2}>
      {({ active, cols, points }) => <MemoryBody cat={cat} active={active} cols={cols} points={points} />}
    </Section>
  );
}

function MemoryBody({ cat, active, cols, points }: { cat: Catalog; active: boolean; cols: number; points: number }) {
  const st = useCharts([cat.system.ram, cat.system.mem_available], active, points);
  const p = useChartProps(st);
  return (
    <Grid cols={cols}>
      <Chart title="RAM" plot={plotOf(st, cat.system.ram, RAM_OPTS)} headline="none" height={170} {...p(cat.system.ram)} />
      <Chart title="Available for applications" plot={plotOf(st, cat.system.mem_available, { rename: { avail: "available" } })} height={170} {...p(cat.system.mem_available)} />
    </Grid>
  );
}

// Used only: with a large, mostly free swap area a stacked free band would flatten "used" to a line.
const SWAP_OPTS: PlotOpts = { keep: ["used"] };

/** Swap over time (Netdata's mem.swap), shown in the Swap section when the catalog names the chart. */
export function SwapChart({ id, active, points }: { id: string; active: boolean; points: number }) {
  const st = useCharts([id], active, points);
  const p = useChartProps(st);
  return <Chart title="Swap used over time" plot={plotOf(st, id, SWAP_OPTS)} height={170} {...p(id)} />;
}

// ---------------------------------------------------------------- GPUs

export function GpuSection({ cat }: { cat: Catalog }) {
  if (!cat.gpus.length) return null;
  return (
    <Section id="gpus" title="GPUs" maxCols={2}>
      {({ active, cols, points }) => <GpuBody cat={cat} active={active} cols={cols} points={points} />}
    </Section>
  );
}

function GpuBody({ cat, active, cols, points }: { cat: Catalog; active: boolean; cols: number; points: number }) {
  const ids = useMemo(() => cat.gpus.flatMap((g) => [g.charts.util, g.charts.mem, g.charts.temp, g.charts.power]), [cat]);
  // Each GPU card holds a 2×2 grid of small charts → half a column per chart.
  const st = useCharts(ids, active, Math.max(50, Math.min(600, Math.floor(points / 2 / 50) * 50)));
  const p = useChartProps(st);
  return (
    <Grid cols={Math.min(cols, cat.gpus.length)}>
      {cat.gpus.map((g) => {
        const color = g.index % 2 ? ROLE.orange : ROLE.blue;
        return (
          <div key={g.uuid} className="min-w-0 rounded-xl border border-slate-200 bg-slate-50 p-2 dark:border-slate-800 dark:bg-slate-950/40">
            <div className="mb-2 flex items-baseline gap-2 px-1">
              <span className="font-semibold">GPU {g.index}</span>
              <span className="truncate text-xs text-slate-500">{g.name}</span>
            </div>
            <div className="grid grid-cols-2 gap-2">
              <Chart compact title="Utilization" plot={plotOf(st, g.charts.util, { color })} yMax={100} height={100} {...p(g.charts.util)} />
              <Chart
                compact
                title="Memory used"
                plot={plotOf(st, g.charts.mem, { keep: ["used"], color })}
                refLine={{ value: g.mem_total, label: formatBytes(g.mem_total) }}
                height={100}
                {...p(g.charts.mem)}
              />
              <Chart compact title="Temperature" plot={plotOf(st, g.charts.temp, { color })} height={100} {...p(g.charts.temp)} />
              <Chart compact title="Power" plot={plotOf(st, g.charts.power, { color })} height={100} {...p(g.charts.power)} />
            </div>
          </div>
        );
      })}
    </Grid>
  );
}

// ---------------------------------------------------------------- Disks

export function DisksSection({ cat }: { cat: Catalog }) {
  return (
    <Section id="disks" title="Disks">
      {({ active, cols, points }) => <DisksBody cat={cat} active={active} cols={cols} points={points} />}
    </Section>
  );
}

function MountRow({ m }: { m: Catalog["mounts"][number] }) {
  const stale = staleText(m);
  const pct = m.total ? (m.used / m.total) * 100 : 0;
  // numbers that stopped are shown grey, the latest value as "no data since …", never as current
  const tone = stale ? "bg-slate-400 dark:bg-slate-600" : pct >= 95 ? "bg-red-600" : pct >= 90 ? "bg-amber-500" : "bg-sky-600 dark:bg-sky-500";
  const lane = m.source === "lane";
  return (
    <div className="min-w-0 py-1.5">
      <div className="flex items-baseline gap-2 text-sm">
        <span className="min-w-0 flex-1 truncate font-mono text-xs" title={lane ? `${m.mount}: a slow drive, sizes from its own probe` : m.mount}>
          {m.mount}
          {lane && <span className="ml-1.5 rounded bg-slate-100 px-1 font-sans text-[10px] text-slate-500 dark:bg-slate-800 dark:text-slate-400">slow</span>}
        </span>
        {stale ? (
          <span className="shrink-0 text-xs font-medium text-amber-700 dark:text-amber-400">{stale}</span>
        ) : (
          <span className="shrink-0 text-xs tabular-nums text-slate-500">
            {formatBytes(m.avail)} free / {formatBytes(m.total)}
          </span>
        )}
        <span className={"w-10 shrink-0 text-right text-xs font-semibold tabular-nums " + (stale ? "text-slate-400" : pct >= 90 ? "text-amber-700 dark:text-amber-400" : "")}>{m.total ? `${Math.round(pct)}%` : "—"}</span>
      </div>
      <div className="mt-1 h-1.5 overflow-hidden rounded-full bg-slate-200 dark:bg-slate-800" role="meter" aria-valuenow={Math.round(pct)} aria-valuemin={0} aria-valuemax={100} aria-label={`${m.mount} used${stale ? `, ${stale}` : ""}`}>
        <div className={"h-full rounded-full " + tone} style={{ width: `${Math.min(100, pct)}%` }} />
      </div>
    </div>
  );
}

function DisksBody({ cat, active, cols, points }: { cat: Catalog; active: boolean; cols: number; points: number }) {
  const ids = useMemo(() => [cat.system.io, ...cat.disks.map((d) => d.id)], [cat]);
  const st = useCharts(ids, active, points);
  const p = useChartProps(st);
  return (
    <div className="space-y-3">
      {cat.mounts.length > 0 && (
        <div className="rounded-lg border border-slate-200 bg-white px-3 py-1 dark:border-slate-800 dark:bg-slate-900">
          <div className="grid gap-x-6" style={{ gridTemplateColumns: `repeat(${Math.min(cols, 2)}, minmax(0, 1fr))` }}>
            {cat.mounts.map((m) => (
              <MountRow key={m.id} m={m} />
            ))}
          </div>
        </div>
      )}
      <Grid cols={cols}>
        <Chart title="All disks · I/O" plot={plotOf(st, cat.system.io)} headline="sum" {...p(cat.system.io)} />
        {cat.disks.map((d) => (
          <Chart key={d.id} title={`${d.label} · I/O`} plot={plotOf(st, d.id)} headline="sum" {...p(d.id)} />
        ))}
      </Grid>
    </div>
  );
}

// ---------------------------------------------------------------- Network

export function NetworkSection({ cat }: { cat: Catalog }) {
  return (
    <Section id="network" title="Network">
      {({ active, cols, points }) => <NetworkBody cat={cat} active={active} cols={cols} points={points} />}
    </Section>
  );
}

function NetworkBody({ cat, active, cols, points }: { cat: Catalog; active: boolean; cols: number; points: number }) {
  const ids = useMemo(() => [cat.system.net, ...cat.ifaces.map((i) => i.id)], [cat]);
  const st = useCharts(ids, active, points);
  const p = useChartProps(st);
  const rename = { received: "rx", sent: "tx" };
  return (
    <Grid cols={cols}>
      <Chart title="Physical interfaces" plot={plotOf(st, cat.system.net, { rename })} headline="none" {...p(cat.system.net)} />
      {cat.ifaces.map((i) => (
        <Chart key={i.id} title={i.name} plot={plotOf(st, i.id, { rename })} headline="none" {...p(i.id)} />
      ))}
    </Grid>
  );
}


