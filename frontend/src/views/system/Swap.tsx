// Swap (GET /api/system/swap): total and used from /proc/meminfo, so it shows without Netdata, and the
// processes that hold swap, largest first. Polled every 5 s while the section is near the viewport and
// the tab is visible. The chart of swap over time is in the Memory section (Netdata's mem.swap).
import { useEffect, useRef, useState } from "react";
import { Box } from "lucide-react";
import { errorText } from "../../api/client";
import { systemApi, type SwapInfo, type SwapProc } from "../../api/system";
import { formatBytes } from "../../lib/format";
import { useTabVisible } from "./data";
import { openProc } from "./HistorySearch";
import { MemoryActionsCard } from "./MemoryActions";
import { Grid, Section } from "./Section";
import { SwapChart } from "./sections";
import { Chip } from "./TopProcesses";

const POLL_MS = 5000;

/** 0.00054 → "0.05%", 0.0123 → "1.2%", 0.87 → "87%". */
export function swapPct(frac: number): string {
  const v = frac * 100;
  if (v === 0) return "0%";
  return v < 1 ? `${v.toFixed(2)}%` : v < 10 ? `${v.toFixed(1)}%` : `${Math.round(v)}%`;
}

/** chart: Netdata's swap chart id from the catalog; without Netdata the section has no chart. */
export function SwapSection({ chart }: { chart?: string }) {
  return (
    <Section id="swap" title="Swap" maxCols={2}>
      {({ active, cols, points }) => <SwapBody active={active} cols={cols} points={points} chart={chart} />}
    </Section>
  );
}

function useSwap(active: boolean): { data: SwapInfo | null; error: string | null } {
  const visible = useTabVisible();
  const [data, setData] = useState<SwapInfo | null>(null);
  const [error, setError] = useState<string | null>(null);
  const seq = useRef(0);
  useEffect(() => {
    if (!active || !visible) return;
    let stop = false;
    const poll = async () => {
      const my = ++seq.current;
      try {
        const r = await systemApi.swap();
        if (stop || my !== seq.current) return;
        setData(r);
        setError(null);
      } catch (e) {
        if (!stop) setError(errorText(e));
      }
    };
    void poll();
    const t = setInterval(() => void poll(), POLL_MS);
    return () => {
      stop = true;
      clearInterval(t);
    };
  }, [active, visible]);
  return { data, error };
}

function SwapBody({ active, cols, points, chart }: { active: boolean; cols: number; points: number; chart?: string }) {
  const { data, error } = useSwap(active);
  return (
    <Grid cols={cols} className="items-start">
      <div className="space-y-3">
        <SwapNumbers data={data} error={error} active={active} />
        <MemoryActionsCard pageCache={data?.page_cache} />
        {chart && data?.total !== 0 && <SwapChart id={chart} active={active} points={points} />}
      </div>
      <SwapTable data={data} error={error} active={active} />
    </Grid>
  );
}

const CARD = "overflow-hidden rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900";

export function SwapNumbers({ data, error, active = true }: { data: SwapInfo | null; error: string | null; active?: boolean }) {
  let body: React.ReactNode;
  if (!data) body = <p className="text-xs text-slate-500">{error ?? (active ? "Loading…" : "")}</p>;
  else if (data.total === null || data.used === null) body = <p className="text-xs text-slate-500">The server cannot read its swap numbers (/proc/meminfo).</p>;
  else if (data.total === 0) body = <p className="text-sm text-slate-600 dark:text-slate-300" data-swap-none>No swap on this machine.</p>;
  else {
    const frac = data.total > 0 ? data.used / data.total : 0;
    const tone = frac >= 0.9 ? "bg-red-500" : frac >= 0.6 ? "bg-amber-500" : "bg-sky-500";
    body = (
      <>
        <div className="flex flex-wrap items-baseline gap-x-2" data-swap-used={data.used} data-swap-total={data.total}>
          <span className="text-xl font-semibold tabular-nums leading-tight">{formatBytes(data.used)}</span>
          <span className="text-sm text-slate-500 dark:text-slate-400">used of {formatBytes(data.total)}</span>
          <span className="ml-auto text-sm tabular-nums text-slate-500 dark:text-slate-400">{swapPct(frac)}</span>
        </div>
        <div className="mt-2 h-2 overflow-hidden rounded-full bg-slate-100 dark:bg-slate-800" role="meter" aria-label="Swap used" aria-valuemin={0} aria-valuemax={data.total} aria-valuenow={data.used}>
          <div className={"h-full " + tone} style={{ width: `${Math.min(100, Math.max(frac > 0 ? 0.5 : 0, frac * 100))}%` }} />
        </div>
        <div className="mt-1.5 text-[11px] text-slate-500 dark:text-slate-400">
          free {formatBytes(data.free)} · also in RAM {formatBytes(data.cached)}
        </div>
        {error && <p className="mt-1 text-[11px] text-red-600 dark:text-red-400">{error}</p>}
      </>
    );
  }
  return (
    <div className={CARD + " p-3"}>
      <h3 className="mb-1.5 text-sm font-semibold">Swap</h3>
      {body}
    </div>
  );
}

function SwapRow({ p }: { p: SwapProc }) {
  const [open, setOpen] = useState(false);
  const linked = p.proc_id !== null;
  return (
    <button
      className="block w-full px-3 py-1.5 text-left hover:bg-slate-50 dark:hover:bg-slate-800/50"
      onClick={() => (linked ? openProc(p.proc_id!) : setOpen((o) => !o))}
      aria-expanded={linked ? undefined : open}
      title={linked ? "Open the process's history" : undefined}
      data-swap-pid={p.pid}
    >
      <div className="flex items-start gap-2">
        <div className="min-w-0 flex-1">
          <div className="flex min-w-0 items-baseline gap-1.5">
            <span className="truncate font-mono text-sm font-medium">{p.name}</span>
            <span className="shrink-0 text-[11px] text-slate-500">
              {p.user} · {p.pid}
            </span>
          </div>
          <div className={"font-mono text-[11px] text-slate-500 dark:text-slate-400 " + (open ? "whitespace-pre-wrap break-all" : "truncate")} title={p.cmdline}>
            {p.cmdline}
          </div>
          {p.container && (
            <div className="mt-0.5 flex">
              <Chip icon={<Box size={11} />} title={`container ${p.container}`}>
                {p.container}
              </Chip>
            </div>
          )}
        </div>
        <span className="w-16 shrink-0 text-right text-xs tabular-nums sm:w-20">{formatBytes(p.swap)}</span>
        <span className="w-16 shrink-0 text-right text-xs tabular-nums sm:w-20">{formatBytes(p.rss)}</span>
      </div>
    </button>
  );
}

export function SwapTable({ data, error, active = true }: { data: SwapInfo | null; error: string | null; active?: boolean }) {
  const none = data?.total === 0;
  return (
    <div className={CARD}>
      <div className="flex items-center gap-2 border-b border-slate-200 px-3 py-2 dark:border-slate-800">
        <h3 className="mr-auto text-sm font-semibold">Swap by process</h3>
        {data && data.procs.length > 0 && data.procs.length >= data.limit && <span className="text-[11px] text-slate-500">the {data.limit} largest</span>}
      </div>
      <div className="flex items-center gap-2 border-b border-slate-100 px-3 py-1 text-[11px] font-medium uppercase tracking-wide text-slate-500 dark:border-slate-800">
        <span className="flex-1">process</span>
        <span className="w-16 text-right sm:w-20">swap</span>
        <span className="w-16 text-right sm:w-20">rss</span>
      </div>
      {error && <p className="px-3 py-2 text-xs text-red-600 dark:text-red-400">{error}</p>}
      {!data && !error && <p className="px-3 py-6 text-center text-xs text-slate-500">{active ? "Loading…" : ""}</p>}
      {data && (
        <div className="max-h-[32rem] divide-y divide-slate-100 overflow-y-auto dark:divide-slate-800/70">
          {data.procs.length === 0 && <p className="px-3 py-6 text-center text-xs text-slate-500">{none ? "No swap on this machine." : "No process holds swap."}</p>}
          {data.procs.map((p) => (
            <SwapRow key={`${p.pid}-${p.start_time}`} p={p} />
          ))}
        </div>
      )}
      {data && data.unreadable > 0 && (
        <p className="border-t border-slate-100 px-3 py-1.5 text-[11px] text-slate-500 dark:border-slate-800" data-swap-unreadable={data.unreadable}>
          {data.unreadable === 1 ? "1 process could not be read and is not listed." : `${data.unreadable} processes could not be read and are not listed.`}
        </p>
      )}
    </div>
  );
}
