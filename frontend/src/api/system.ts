// Typed client for the System routes (backend/panescope/routers/system.py and procs.py).
// The types mirror the backend's responses; change both together.
import { getJson, postJson } from "./client";
import { fetchAlarms } from "./alarms";
import { addr } from "./address";

export type Catalog = {
  ts: number;
  gpus: {
    index: number;
    uuid: string;
    name: string;
    mem_total: number;
    charts: { util: string; mem: string; temp: string; power: string };
  }[];
  disks: ({ id: string; label: string } & Freshness)[];
  /** source "lane": a drive marked as slow, its sizes from the lane's last probe (id "lane:<mount>"). */
  mounts: ({ id: string; mount: string; total: number; used: number; avail: number; source?: "netdata" | "lane" } & Freshness)[];
  ifaces: { id: string; name: string }[];
  containers: { name: string; state: string; charts: { cpu?: string; mem?: string; net?: string; io?: string } }[];
  users: { name: string; charts: { cpu: string; mem: string; io: string } }[];
  /** swap: only when Netdata has a swap chart (a machine with swap); absent from older backends. */
  system: { cpu: string; load: string; ram: string; io: string; net: string; mem_available: string; swap?: string };
};

export type ChartData = {
  id: string;
  title: string;
  units: string;
  labels: string[];
  data: [number, ...(number | null)[]][];
  update_every: number;
  after: number;
  before: number;
} & Freshness;

/** How old the numbers are (absent from older backends): `updated` the Unix time of the last value (null:
 *  unknown, or never collected when `stale`), `stale` when none came for several collection intervals. */
export type Freshness = { updated?: number | null; stale?: boolean };

export type DataResult = { charts: Record<string, ChartData>; errors: Record<string, string> };

export type Alarm = {
  id: number;
  name: string;
  chart: string;
  status: "WARNING" | "CRITICAL";
  value: string | null;
  info: string;
  since: number;
  /** Muted for the whole instance: until a Unix time, or until unmuted (null). Absent from older backends. */
  mute?: { until: number | null } | null;
};
/** One mute held on the server, by Netdata alarm name and chart (also for an alarm not active now). */
export type AlarmMute = { name: string; chart: string; until: number | null; at: number };
export type AlarmEvent = {
  unique_id: number;
  name: string;
  chart: string;
  when: number;
  status: string;
  old_status: string;
  value: string | null;
  info: string;
};
export type Alarms = {
  ts: number;
  active: Alarm[];
  log: AlarmEvent[];
  /** warning and critical leave muted alarms out; muted counts the active ones that are muted. */
  counts: { warning: number; critical: number; muted?: number };
  mutes?: AlarmMute[];
  /** The server's mutes file is broken: no alarm is muted until it is fixed or the next mute. */
  mutes_warning?: string | null;
};

export type LiveProc = {
  pid: number;
  user: string;
  name: string;
  cmdline: string;
  cpu: number;
  rss: number;
  gpu_mem: number | null;
  gpus: number[];
  start_time: number;
  container: string | null;
  pane: { id: string; target: string; server?: string } | null; // server: not the default one
  project: { name: string; guessed: boolean } | null;
  cwd: string | null;
};
export type ProcSort = "cpu" | "rss" | "gpu";

/** One process that holds swap (VmSwap > 0). proc_id: the recorder's id when it has seen this process. */
export type SwapProc = {
  pid: number;
  user: string;
  name: string;
  cmdline: string;
  swap: number;
  rss: number;
  start_time: number;
  container: string | null;
  proc_id: number | null;
};
/** GET /api/system/swap, from /proc (no Netdata). Totals are null when /proc/meminfo cannot be read;
 * total 0 means no swap at all. unreadable: status files the server could not read (left out). */
export type SwapInfo = {
  ts: number;
  total: number | null;
  used: number | null;
  free: number | null;
  cached: number | null;
  /** The kernel's page cache (Cached in /proc/meminfo); absent from an older backend. */
  page_cache?: number | null;
  procs: SwapProc[];
  unreadable: number;
  limit: number;
  scan_ms: number | null;
};
export type LiveProcs = { ts: number; interval: number; procs: LiveProc[] };

/** POST /api/system/memory/drop-caches: every outcome is a 200 with its result and a plain detail.
 * cached_before/after: the kernel's page cache in bytes (done only); retry_after_s: too_soon only. */
export type DropCachesResult = {
  action: "drop-caches";
  result: "done" | "busy" | "too_soon" | "refused" | "timed_out" | "error" | "off" | "missing";
  detail: string;
  cached_before: number | null;
  cached_after: number | null;
  retry_after_s: number | null;
};

export type HistProc = {
  id: number;
  pid: number;
  user: string;
  name: string;
  cmdline: string;
  cmd_key: string;
  start_time: number;
  first_seen: number;
  last_seen: number;
  alive: boolean;
  cwd: string | null;
  container: string | null;
  pane_target: string | null;
  pane_server?: string; // the pane's tmux server, when not the default one
  project: string | null;
  project_guessed: boolean;
  gpus: number[];
  cpu_avg: number;
  cpu_max: number;
  rss_max: number;
  gpu_mem_max: number | null;
  io_read: number | null;
  io_write: number | null;
  samples: number;
};
export type Series = {
  resolution: 30 | 300;
  ts: number[];
  cpu: number[];
  rss: number[];
  gpu_mem: (number | null)[];
  io_read: (number | null)[];
  io_write: (number | null)[];
  cpu_max?: number[];
  rss_max?: number[];
};
export type HistSort = "cpu" | "rss" | "gpu" | "last";
export type HistQuery = {
  q?: string;
  user?: string;
  project?: string;
  gpu?: "0" | "1" | "any" | string;
  container?: string;
  after?: number;
  before?: number;
  sort?: HistSort;
  limit?: number;
  offset?: number;
};
export type Facets = { users: string[]; projects: string[]; containers: string[] };
export type RecorderStatus = {
  enabled: boolean;
  db_path: string;
  db_bytes: number;
  cap_bytes: number;
  oldest_raw: number | null;
  oldest_agg: number | null;
  last_sample: number | null;
  last_duration_ms: number | null;
  rows_raw: number;
  rows_agg: number;
  procs: number;
};

export const MAX_CHARTS_PER_REQUEST = 40;
export const MAX_POINTS = 600;

/** Build "?a=1&b=2" from defined, non-empty values only. */
export function qs(params: Record<string, string | number | undefined | null>): string {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null && v !== "") q.set(k, String(v));
  const s = q.toString();
  return s ? `?${s}` : "";
}

export type DataParams = { after: number; before: number; points: number; group?: "average" | "max" };

export const systemApi = {
  catalog: () => getJson<Catalog>(addr("/api/system/catalog")),
  data: (charts: string[], p: DataParams) =>
    getJson<DataResult>(
      addr("/api/system/data") +
        qs({
          charts: charts.slice(0, MAX_CHARTS_PER_REQUEST).join(","),
          after: Math.round(p.after),
          before: Math.round(p.before),
          points: Math.max(1, Math.min(MAX_POINTS, Math.round(p.points))),
          group: p.group,
        }),
    ),
  alarms: fetchAlarms,
  processes: (p: { sort?: ProcSort; limit?: number; user?: string }) =>
    getJson<LiveProcs>(addr("/api/system/processes") + qs({ sort: p.sort, limit: p.limit, user: p.user })),
  swap: () => getJson<SwapInfo>(addr("/api/system/swap")),
  dropCaches: () => postJson<DropCachesResult>(addr("/api/system/memory/drop-caches"), {}),
  search: (p: HistQuery) => getJson<{ total: number; procs: HistProc[] }>(addr("/api/system/history/search") + qs(p)),
  proc: (id: number, p: { after?: number; before?: number }) =>
    getJson<{ proc: HistProc; series: Series }>(addr(`/api/system/history/proc/${Math.trunc(id)}`) + qs(p)),
  runs: (p: { cmd_key: string; after?: number; before?: number; limit?: number }) =>
    getJson<{ runs: HistProc[] }>(addr("/api/system/history/runs") + qs(p)),
  facets: (p: { after?: number; before?: number }) => getJson<Facets>(addr("/api/system/history/facets") + qs(p)),
  recorder: () => getJson<RecorderStatus>(addr("/api/system/recorder")),
};

/** Split chart ids into request-sized batches (D32: ≤ 40 per request). */
export function chunkIds(ids: string[], size = MAX_CHARTS_PER_REQUEST): string[][] {
  const uniq = [...new Set(ids)];
  const out: string[][] = [];
  for (let i = 0; i < uniq.length; i += size) out.push(uniq.slice(i, i + size));
  return out;
}

/** Fetch any number of charts in ≤ 40-id batches and merge the results. */
export async function fetchCharts(ids: string[], p: DataParams): Promise<DataResult> {
  const parts = await Promise.all(chunkIds(ids).map((b) => systemApi.data(b, p)));
  const out: DataResult = { charts: {}, errors: {} };
  for (const r of parts) {
    Object.assign(out.charts, r.charts);
    Object.assign(out.errors, r.errors);
  }
  return out;
}
