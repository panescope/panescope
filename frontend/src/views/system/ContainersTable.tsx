// Containers and Users: compact tables with sparklines; tapping a row expands
// its charts (D34). Users is where other users' disk I/O shows (D28).
import { useMemo, useState } from "react";
import { ChevronRight } from "lucide-react";
import type { Catalog } from "../../api/system";
import { Chart } from "./Chart";
import { formatValue, lastValue, ROLE, sumSeries, toPlot, type Plot } from "./chartModel";
import { useCharts, useRange, type ChartsState } from "./data";
import { Grid, Section } from "./Section";
import { Sparkline } from "./Sparkline";

// CPU sparklines scale to at least 10 % of one core, so an idle container's
// 0.0x % noise stays a flat line instead of filling the cell.
const SPARK_FLOOR = 10;

type Metric = { label: string; id?: string; unit: "percent" | "bytes" | "bits/s" | "bytes/s"; spark?: boolean; wide?: boolean };
type Row = { key: string; name: string; badge?: React.ReactNode; metrics: Metric[]; expand: { title: string; id?: string }[] };

function totals(st: ChartsState, id: string | undefined): { now: number | null; series: (number | null)[] } {
  const cd = id ? st.charts[id] : undefined;
  if (!cd) return { now: null, series: [] };
  // Containers' mem chart has ram + swap: the RAM line is what matters.
  const p: Plot = toPlot(cd, cd.labels.includes("ram") ? { keep: ["ram"] } : {});
  const s = sumSeries(p);
  return { now: lastValue(s), series: s };
}

function ExpandTable({ rows, st, cols, active, points, sortBy }: { rows: Row[]; st: ChartsState; cols: number; active: boolean; points: number; sortBy: number }) {
  const [open, setOpen] = useState<string | null>(null);
  const sorted = useMemo(
    () => [...rows].sort((a, b) => (totals(st, b.metrics[sortBy]?.id).now ?? -1) - (totals(st, a.metrics[sortBy]?.id).now ?? -1)),
    [rows, st, sortBy],
  );
  const heads = rows[0]?.metrics ?? [];
  return (
    <div className="overflow-hidden rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900">
      <div className="flex items-center gap-2 border-b border-slate-200 px-3 py-1.5 text-[11px] font-medium uppercase tracking-wide text-slate-500 dark:border-slate-800">
        <span className="flex-1">name</span>
        {heads.map((m) => (
          <span key={m.label} className={"text-right " + (m.wide ? "hidden w-20 sm:block" : m.spark ? "w-24 sm:w-40" : "w-16")}>
            {m.label}
          </span>
        ))}
        <span className="w-4" />
      </div>
      {sorted.map((r) => {
        const isOpen = open === r.key;
        return (
          <div key={r.key} className="border-b border-slate-100 last:border-b-0 dark:border-slate-800/70">
            <button
              className="flex w-full items-center gap-2 px-3 py-1.5 text-left hover:bg-slate-50 dark:hover:bg-slate-800/50"
              onClick={() => setOpen(isOpen ? null : r.key)}
              aria-expanded={isOpen}
            >
              <span className="flex min-w-0 flex-1 items-center gap-1.5">
                <span className="truncate font-mono text-xs sm:text-sm">{r.name}</span>
                {r.badge}
              </span>
              {r.metrics.map((m) => {
                const t = totals(st, m.id);
                return m.spark ? (
                  <span key={m.label} className="flex w-24 shrink-0 items-center justify-end gap-1.5 sm:w-40">
                    <span className="hidden sm:block">
                      <Sparkline values={t.series} width={56} height={18} color={ROLE.blue} max={SPARK_FLOOR} />
                    </span>
                    <span className="sm:hidden">
                      <Sparkline values={t.series} width={36} height={18} color={ROLE.blue} max={SPARK_FLOOR} />
                    </span>
                    <span className="w-14 text-right text-xs tabular-nums">{formatValue(m.unit, t.now)}</span>
                  </span>
                ) : (
                  <span key={m.label} className={"shrink-0 text-right text-xs tabular-nums " + (m.wide ? "hidden w-20 sm:block" : "w-16")}>
                    {formatValue(m.unit, t.now)}
                  </span>
                );
              })}
              <ChevronRight size={16} className={"w-4 shrink-0 text-slate-400 transition-transform " + (isOpen ? "rotate-90" : "")} />
            </button>
            {isOpen && <Expanded row={r} cols={cols} active={active} points={points} />}
          </div>
        );
      })}
    </div>
  );
}

function Expanded({ row, cols, active, points }: { row: Row; cols: number; active: boolean; points: number }) {
  const ids = row.expand.flatMap((e) => (e.id ? [e.id] : []));
  const st = useCharts(ids, active, points);
  const { zoom } = useRange();
  return (
    <div className="bg-slate-50 p-2 dark:bg-slate-950/40">
      <Grid cols={Math.min(cols, 2)}>
        {row.expand.map((e) =>
          e.id ? (
            <Chart
              key={e.id}
              title={e.title}
              plot={st.charts[e.id] ? toPlot(st.charts[e.id]!, { rename: { received: "rx", sent: "tx" } }) : null}
              window={st.win}
              loading={st.loading}
              error={st.errors[e.id] ?? (st.charts[e.id] ? null : st.error)}
              onZoom={zoom}
              headline={st.charts[e.id]?.labels.length === 1 ? "single" : "sum"}
              height={130}
            />
          ) : null,
        )}
      </Grid>
    </div>
  );
}

function StateBadge({ state }: { state: string }) {
  if (state === "running") return <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-emerald-500" title="running" aria-label="running" />;
  const cls =
    state === "running"
      ? "bg-emerald-600/15 text-emerald-700 dark:text-emerald-300"
      : state === "restarting" || state === "paused"
        ? "bg-amber-400/20 text-amber-800 dark:text-amber-300"
        : "bg-slate-200 text-slate-600 dark:bg-slate-800 dark:text-slate-400";
  return <span className={"shrink-0 rounded px-1 text-[10px] font-medium " + cls}>{state}</span>;
}

export function ContainersSection({ cat }: { cat: Catalog }) {
  if (!cat.containers.length) return null;
  return (
    <Section id="containers" title={`Containers (${cat.containers.length})`} maxCols={2}>
      {({ active, cols, points }) => <ContainersBody cat={cat} active={active} cols={cols} points={points} />}
    </Section>
  );
}

function ContainersBody({ cat, active, cols, points }: { cat: Catalog; active: boolean; cols: number; points: number }) {
  const ids = useMemo(() => cat.containers.flatMap((c) => [c.charts.cpu, c.charts.mem, c.charts.net].filter((x): x is string => !!x)), [cat]);
  const st = useCharts(ids, active, 60);
  const rows: Row[] = cat.containers.map((c) => ({
    key: c.name,
    name: c.name,
    badge: <StateBadge state={c.state} />,
    metrics: [
      { label: "cpu", id: c.charts.cpu, unit: "percent", spark: true },
      { label: "mem", id: c.charts.mem, unit: "bytes" },
      { label: "net", id: c.charts.net, unit: "bits/s", wide: true },
    ],
    expand: [
      { title: "CPU (100% = 1 core)", id: c.charts.cpu },
      { title: "Memory", id: c.charts.mem },
      { title: "Network", id: c.charts.net },
      { title: "Disk I/O", id: c.charts.io },
    ],
  }));
  return <ExpandTable rows={rows} st={st} cols={cols} active={active} points={points} sortBy={0} />;
}

export function UsersSection({ cat }: { cat: Catalog }) {
  if (!cat.users.length) return null;
  return (
    <Section id="users" title={`Users (${cat.users.length})`} maxCols={2}>
      {({ active, cols, points }) => <UsersBody cat={cat} active={active} cols={cols} points={points} />}
    </Section>
  );
}

function UsersBody({ cat, active, cols, points }: { cat: Catalog; active: boolean; cols: number; points: number }) {
  const ids = useMemo(() => cat.users.flatMap((u) => [u.charts.cpu, u.charts.mem, u.charts.io]), [cat]);
  const st = useCharts(ids, active, 60);
  const rows: Row[] = cat.users.map((u) => ({
    key: u.name,
    name: u.name,
    metrics: [
      { label: "cpu", id: u.charts.cpu, unit: "percent", spark: true },
      { label: "mem", id: u.charts.mem, unit: "bytes" },
      { label: "disk i/o", id: u.charts.io, unit: "bytes/s", wide: true },
    ],
    expand: [
      { title: "CPU (100% = 1 core)", id: u.charts.cpu },
      { title: "Memory (RSS)", id: u.charts.mem },
      { title: "Disk physical I/O", id: u.charts.io },
    ],
  }));
  return <ExpandTable rows={rows} st={st} cols={cols} active={active} points={points} sortBy={0} />;
}
