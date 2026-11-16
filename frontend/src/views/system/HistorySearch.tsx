// Recorded process history: search (q, user, project, GPU, container, global
// range) → results → ?proc=<id> opens the detail. Filters live in the URL (D35).
import { useEffect, useMemo, useRef, useState } from "react";
import { Search, X } from "lucide-react";
import { errorText } from "../../api/client";
import { systemApi, type Facets, type HistProc, type HistSort } from "../../api/system";
import { formatAge, formatBytes, formatCpu } from "../../lib/format";
import { navigate, qget, setQuery, useSearch, withQuery } from "../../router";
import { useRange } from "./data";
import { apiWindow } from "./range";
import { ProcChips } from "./TopProcesses";

const PAGE = 50;
const SORTS: { key: HistSort; label: string }[] = [
  { key: "cpu", label: "avg CPU" },
  { key: "rss", label: "max RSS" },
  { key: "gpu", label: "max GPU" },
  { key: "last", label: "last seen" },
];

/** Open the process detail (?proc=<id>) as a new history entry, so Back closes it. */
export function openProc(id: number): void {
  const { pathname, search, hash } = window.location;
  navigate(pathname + withQuery(search, { proc: id }) + hash, { state: { panescopeProc: id } });
}

/** Switch the open detail to another process (same history entry). */
export function switchProc(id: number): void {
  const { pathname, search, hash } = window.location;
  navigate(pathname + withQuery(search, { proc: id }) + hash, { replace: true, state: window.history.state });
}

export function closeProc(): void {
  const st = window.history.state as { panescopeProc?: number } | null;
  if (st?.panescopeProc) window.history.back();
  else setQuery({ proc: null });
}

export function HistRow({ p, onOpen }: { p: HistProc; onOpen: (id: number) => void }) {
  const now = Date.now() / 1000;
  return (
    <button className="block w-full px-3 py-1.5 text-left hover:bg-slate-50 dark:hover:bg-slate-800/50" onClick={() => onOpen(p.id)}>
      <div className="flex items-start gap-2">
        <div className="min-w-0 flex-1">
          <div className="flex min-w-0 items-baseline gap-1.5">
            <span className={"h-1.5 w-1.5 shrink-0 self-center rounded-full " + (p.alive ? "bg-emerald-500" : "bg-slate-300 dark:bg-slate-600")} title={p.alive ? "running" : "ended"} />
            <span className="truncate font-mono text-sm font-medium">{p.name}</span>
            <span className="shrink-0 text-[11px] text-slate-500">
              {p.user} · {p.pid} · {p.alive ? "running" : `${formatAge(now - p.last_seen)} ago`}
            </span>
          </div>
          <div className="truncate font-mono text-[11px] text-slate-500 dark:text-slate-400" title={p.cmdline}>
            {p.cmdline}
          </div>
          <div className="mt-0.5">
            <ProcChips container={p.container} pane={p.pane_target} paneServer={p.pane_server ?? null} project={p.project} guessed={p.project_guessed} gpus={p.gpus} />
          </div>
        </div>
        <span className="w-14 shrink-0 text-right text-xs tabular-nums" title={`avg ${formatCpu(p.cpu_avg)} · max ${formatCpu(p.cpu_max)}`}>
          {formatCpu(p.cpu_avg)}
          <span className="block text-[10px] text-slate-500">max {formatCpu(p.cpu_max)}</span>
        </span>
        <span className="w-16 shrink-0 text-right text-xs tabular-nums sm:w-20">{formatBytes(p.rss_max)}</span>
        <span className="hidden w-20 shrink-0 text-right text-xs tabular-nums sm:block">{p.gpu_mem_max ? formatBytes(p.gpu_mem_max) : "—"}</span>
      </div>
    </button>
  );
}

function Select({ label, value, options, onChange, all = "any" }: { label: string; value: string; options: string[]; onChange: (v: string) => void; all?: string }) {
  return (
    <select className="input h-8 min-w-0 px-1.5 py-0 text-xs sm:text-xs" value={value} onChange={(e) => onChange(e.target.value)} aria-label={label}>
      <option value="">
        {label}: {all}
      </option>
      {options.map((o) => (
        <option key={o} value={o}>
          {o}
        </option>
      ))}
      {value && !options.includes(value) && <option value={value}>{value}</option>}
    </select>
  );
}

export function HistorySearch({ active, gpuCount }: { active: boolean; gpuCount: number }) {
  const search = useSearch();
  const { range } = useRange();
  const f = {
    q: qget(search, "q") ?? "",
    user: qget(search, "user") ?? "",
    project: qget(search, "project") ?? "",
    gpu: qget(search, "gpu") ?? "",
    container: qget(search, "container") ?? "",
  };
  const [qInput, setQInput] = useState(f.q);
  const [sort, setSort] = useState<HistSort>("cpu");
  const [facets, setFacets] = useState<Facets | null>(null);
  const [res, setRes] = useState<{ total: number; procs: HistProc[] } | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const seq = useRef(0);
  const win = apiWindow(range);
  const winKey = `${win.after}|${win.before}`;

  // Typing → URL after a pause (replace, so history is not flooded).
  useEffect(() => {
    if (qInput === f.q) return;
    const t = setTimeout(() => setQuery({ q: qInput.slice(0, 200) || null }), 400);
    return () => clearTimeout(t);
  }, [qInput]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => setQInput((cur) => (cur === f.q ? cur : f.q)), [f.q]);

  useEffect(() => {
    if (!active) return;
    let stop = false;
    systemApi
      .facets(win)
      .then((r) => !stop && setFacets(r))
      .catch(() => undefined);
    return () => {
      stop = true;
    };
  }, [active, winKey]); // eslint-disable-line react-hooks/exhaustive-deps

  const key = JSON.stringify([f, sort, winKey]);
  const runSearch = (offset: number) => {
    const my = ++seq.current;
    setLoading(true);
    systemApi
      .search({
        q: f.q || undefined,
        user: f.user || undefined,
        project: f.project || undefined,
        gpu: f.gpu || undefined,
        container: f.container || undefined,
        ...win,
        sort,
        limit: PAGE,
        offset,
      })
      .then((r) => {
        if (my !== seq.current) return;
        setRes((prev) => (offset && prev ? { total: r.total, procs: [...prev.procs, ...r.procs] } : r));
        setError(null);
      })
      .catch((e) => my === seq.current && setError(errorText(e)))
      .finally(() => my === seq.current && setLoading(false));
  };
  useEffect(() => {
    if (active) runSearch(0);
  }, [active, key]); // eslint-disable-line react-hooks/exhaustive-deps

  const gpuOpts = useMemo(() => ["any", ...Array.from({ length: gpuCount }, (_, i) => String(i))], [gpuCount]);
  const filtered = !!(f.q || f.user || f.project || f.gpu || f.container);

  return (
    <div className="overflow-hidden rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900">
      <div className="space-y-2 border-b border-slate-200 px-3 py-2 dark:border-slate-800">
        <div className="flex items-center gap-2">
          <h3 className="text-sm font-semibold">History</h3>
          <span className="text-xs text-slate-500">recorded every 30 s · in the selected range</span>
        </div>
        <div className="relative">
          <Search size={14} className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-slate-400" />
          <input
            className="input w-full pl-8 pr-8"
            placeholder="Search command lines…"
            value={qInput}
            maxLength={200}
            onChange={(e) => setQInput(e.target.value)}
            aria-label="Search command lines"
            type="search"
          />
          {qInput && (
            <button className="absolute right-1.5 top-1/2 -translate-y-1/2 rounded p-1 text-slate-400 hover:text-slate-600" onClick={() => setQInput("")} aria-label="Clear search">
              <X size={14} />
            </button>
          )}
        </div>
        <div className="grid grid-cols-2 gap-2 sm:flex sm:flex-wrap">
          <Select label="user" value={f.user} options={facets?.users ?? []} onChange={(v) => setQuery({ user: v || null })} />
          <Select label="project" value={f.project} options={facets?.projects ?? []} onChange={(v) => setQuery({ project: v || null })} />
          <Select label="GPU" value={f.gpu} options={gpuOpts} onChange={(v) => setQuery({ gpu: v || null })} all="no filter" />
          <Select label="container" value={f.container} options={facets?.containers ?? []} onChange={(v) => setQuery({ container: v || null })} />
          <select className="input h-8 min-w-0 px-1.5 py-0 text-xs sm:text-xs" value={sort} onChange={(e) => setSort(e.target.value as HistSort)} aria-label="Sort">
            {SORTS.map((s) => (
              <option key={s.key} value={s.key}>
                sort: {s.label}
              </option>
            ))}
          </select>
          {filtered && (
            <button
              className="inline-flex h-8 items-center justify-center gap-1 rounded-md px-2 text-xs text-sky-700 hover:bg-sky-50 dark:text-sky-400 dark:hover:bg-sky-950"
              onClick={() => {
                setQInput("");
                setQuery({ q: null, user: null, project: null, gpu: null, container: null });
              }}
            >
              <X size={12} /> clear
            </button>
          )}
        </div>
      </div>
      <div className="flex items-center gap-2 border-b border-slate-100 px-3 py-1 text-[11px] font-medium uppercase tracking-wide text-slate-500 dark:border-slate-800">
        <span className="flex-1">{res ? `${res.total.toLocaleString()} process${res.total === 1 ? "" : "es"}` : "process"}</span>
        <span className="w-14 text-right">cpu</span>
        <span className="w-16 text-right sm:w-20">max rss</span>
        <span className="hidden w-20 text-right sm:block">max gpu</span>
      </div>
      {error && <p className="px-3 py-2 text-xs text-red-600 dark:text-red-400">{error}</p>}
      {!res && !error && <p className="px-3 py-6 text-center text-xs text-slate-500">{loading ? "Searching…" : ""}</p>}
      {res && (
        <div className="divide-y divide-slate-100 dark:divide-slate-800/70">
          {res.procs.length === 0 && <p className="px-3 py-6 text-center text-xs text-slate-500">No recorded process matches.</p>}
          {res.procs.map((p) => (
            <HistRow key={p.id} p={p} onOpen={openProc} />
          ))}
          {res.procs.length < res.total && (
            <button className="w-full px-3 py-2 text-center text-xs font-medium text-sky-700 hover:bg-slate-50 dark:text-sky-400 dark:hover:bg-slate-800/50" onClick={() => runSearch(res.procs.length)} disabled={loading}>
              Show more ({(res.total - res.procs.length).toLocaleString()} left)
            </button>
          )}
        </div>
      )}
    </div>
  );
}
