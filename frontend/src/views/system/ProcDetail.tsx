// Process detail (?proc=<id>, survives reload): CPU / RSS / GPU / I/O over the
// process's own lifetime (the backend's default when no range is sent — a run
// found in a 7-day search must not open on the page's 15-minute window),
// identity, and "all runs of this command" over the last year.
import { useEffect, useMemo, useState } from "react";
import { X } from "lucide-react";
import { errorText } from "../../api/client";
import { systemApi, type HistProc, type Series } from "../../api/system";
import { formatAge, formatBytes, formatCpu, tildify } from "../../lib/format";
import { Chart } from "./Chart";
import { seriesPlots } from "./chartModel";
import { useRange } from "./data";
import { absWindow } from "./range";
import { closeProc, HistRow, switchProc } from "./HistorySearch";
import { paneLabel, ProcChips } from "./TopProcesses";

function Info({ k, children }: { k: string; children: React.ReactNode }) {
  return (
    <div className="flex min-w-0 gap-2 py-0.5 text-xs">
      <span className="w-20 shrink-0 text-slate-500">{k}</span>
      <span className="min-w-0 flex-1 break-all font-mono">{children}</span>
    </div>
  );
}

export function ProcDetail({ id }: { id: number }) {
  const { range } = useRange();
  // Zoom is local to the detail (the page range is not used here).
  const [pz, setPz] = useState<{ after: number; before: number } | null>(null);
  const zoom = (t0: number, t1: number) => setPz({ after: t0, before: t1 });
  const [data, setData] = useState<{ proc: HistProc; series: Series } | null>(null);
  const [runs, setRuns] = useState<HistProc[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const RUNS_WINDOW = { after: -365 * 86400, before: 0 };

  useEffect(() => {
    let stop = false;
    setError(null);
    setPz(null);
    systemApi
      .proc(id, {})
      .then((r) => !stop && setData(r))
      .catch((e) => !stop && setError(errorText(e)));
    return () => {
      stop = true;
    };
  }, [id]);

  const cmdKey = data?.proc.id === id ? data.proc.cmd_key : null;
  useEffect(() => {
    if (!cmdKey) return;
    let stop = false;
    systemApi
      .runs({ cmd_key: cmdKey, ...RUNS_WINDOW, limit: 50 })
      .then((r) => !stop && setRuns(r.runs))
      .catch(() => !stop && setRuns([]));
    return () => {
      stop = true;
    };
  }, [cmdKey]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && closeProc();
    window.addEventListener("keydown", onKey);
    document.body.style.overflow = "hidden";
    return () => {
      window.removeEventListener("keydown", onKey);
      document.body.style.overflow = "";
    };
  }, []);

  const p = data?.proc.id === id ? data.proc : null;
  const plots = useMemo(() => (p && data ? seriesPlots(data.series) : null), [p, data]);
  const now = Date.now() / 1000;
  const chartWin = useMemo(() => {
    const w = absWindow(range, now);
    if (pz) return pz;
    if (!p) return w;
    const after = p.first_seen - 60;
    const before = p.alive ? now : p.last_seen + 60;
    return before > after ? { after, before } : w;
  }, [p, pz, range, Math.floor(now / 30)]); // eslint-disable-line react-hooks/exhaustive-deps

  return (
    <div className="fixed inset-0 z-50 flex items-stretch justify-center bg-black/50 sm:items-center sm:p-4" onMouseDown={(e) => e.target === e.currentTarget && closeProc()}>
      <div role="dialog" aria-modal="true" aria-label="Process detail" className="flex max-h-[100dvh] w-full flex-col overflow-hidden bg-slate-50 shadow-2xl dark:bg-slate-950 sm:max-h-[92dvh] sm:max-w-5xl sm:rounded-2xl sm:border sm:border-slate-200 sm:dark:border-slate-800">
        <div className="flex items-start gap-2 border-b border-slate-200 bg-white px-3 py-2 dark:border-slate-800 dark:bg-slate-900">
          <div className="min-w-0 flex-1">
            <div className="flex items-baseline gap-2">
              <span className="truncate font-mono text-base font-semibold">{p?.name ?? `process #${id}`}</span>
              {p && (
                <span className="shrink-0 text-xs text-slate-500">
                  {p.user} · pid {p.pid} · {p.alive ? <span className="text-emerald-600 dark:text-emerald-400">running</span> : `ended ${formatAge(now - p.last_seen)} ago`}
                </span>
              )}
            </div>
            {p && <div className="mt-0.5 line-clamp-2 break-all font-mono text-[11px] text-slate-500 dark:text-slate-400">{p.cmdline}</div>}
          </div>
          <button className="icon-btn shrink-0" onClick={closeProc} aria-label="Close">
            <X size={18} />
          </button>
        </div>
        <div className="min-h-0 flex-1 overflow-y-auto p-3 pb-[max(0.75rem,env(safe-area-inset-bottom))]">
          {error && <p className="mb-2 text-sm text-red-600 dark:text-red-400">{error}</p>}
          {!p && !error && <p className="py-10 text-center text-sm text-slate-500">Loading…</p>}
          {p && plots && data && (
            <div className="space-y-3">
              <div className="flex items-center gap-2 text-xs text-slate-500">
                <span>{pz ? "Zoomed" : p.alive ? "Whole lifetime so far" : "Whole lifetime"}</span>
                {pz && (
                  <button className="rounded border border-slate-300 px-2 py-0.5 hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800" onClick={() => setPz(null)}>
                    Reset zoom
                  </button>
                )}
              </div>
              <div className="grid gap-3 sm:grid-cols-2">
                <Chart group="proc" title={`CPU (% of one core) · avg ${formatCpu(p.cpu_avg)} · max ${formatCpu(p.cpu_max)}`} plot={plots.cpu} window={chartWin} onZoom={zoom} headline="none" />
                <Chart group="proc" title={`RSS · max ${formatBytes(p.rss_max)}`} plot={plots.rss} window={chartWin} onZoom={zoom} headline="none" />
                {plots.gpu && <Chart group="proc" title={`GPU memory · max ${formatBytes(p.gpu_mem_max)}`} plot={plots.gpu} window={chartWin} onZoom={zoom} headline="none" />}
                {plots.io ? (
                  <Chart group="proc" title="Disk I/O" plot={plots.io} window={chartWin} onZoom={zoom} headline="none" />
                ) : (
                  <div className="flex items-center justify-center rounded-lg border border-dashed border-slate-300 p-4 text-center text-xs text-slate-500 dark:border-slate-700">
                    Disk I/O is not readable for other users' processes.
                  </div>
                )}
              </div>
              <div className="text-[11px] text-slate-500">
                {data.series.resolution === 30 ? "Raw 30 s samples" : "5-minute aggregates (avg, dashed = max)"} · {p.samples.toLocaleString()} samples in range
              </div>
              <div className="rounded-lg border border-slate-200 bg-white p-3 dark:border-slate-800 dark:bg-slate-900">
                <Info k="started">{new Date(p.start_time * 1000).toLocaleString()}</Info>
                <Info k="seen">
                  {new Date(p.first_seen * 1000).toLocaleString()} → {p.alive ? "now" : new Date(p.last_seen * 1000).toLocaleString()}
                </Info>
                <Info k="cwd">{p.cwd ? tildify(p.cwd) : <span className="text-slate-400">not readable</span>}</Info>
                <Info k="project">{p.project ? `${p.project}${p.project_guessed ? " (guessed from the command line)" : ""}` : "—"}</Info>
                {p.container && <Info k="container">{p.container}</Info>}
                {p.pane_target && <Info k="tmux pane">{paneLabel(p.pane_target, p.pane_server)}</Info>}
                {p.gpus.length > 0 && <Info k="GPUs">{p.gpus.join(", ")}</Info>}
                <Info k="I/O total">{p.io_read == null ? "not readable" : `read ${formatBytes(p.io_read)} · write ${formatBytes(p.io_write)}`}</Info>
                <div className="mt-1.5">
                  <ProcChips container={p.container} pane={p.pane_target} paneServer={p.pane_server ?? null} project={p.project} guessed={p.project_guessed} gpus={p.gpus} />
                </div>
              </div>
              <div className="overflow-hidden rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900">
                <div className="border-b border-slate-200 px-3 py-2 dark:border-slate-800">
                  <h3 className="text-sm font-semibold">All runs of this command{runs ? ` (${runs.length})` : ""}</h3>
                  <p className="truncate font-mono text-[11px] text-slate-500" title={p.cmd_key}>
                    {p.cmd_key}
                  </p>
                </div>
                {!runs ? (
                  <p className="px-3 py-4 text-center text-xs text-slate-500">Loading…</p>
                ) : runs.length === 0 ? (
                  <p className="px-3 py-4 text-center text-xs text-slate-500">No other runs in range.</p>
                ) : (
                  <div className="divide-y divide-slate-100 dark:divide-slate-800/70">
                    {runs.map((r) => (
                      <div key={r.id} className={r.id === id ? "bg-sky-50 dark:bg-sky-950/40" : ""}>
                        <HistRow p={r} onOpen={switchProc} />
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
