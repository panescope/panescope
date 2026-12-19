// Typed client for the Storage routes (backend/panescope/routers/storage.py).
// The types mirror the backend's responses; change both together.
import { getJson, postJson } from "./client";
import { qs } from "./system";
import { addr } from "./address";

export type ScanState =
  | { state: "idle" }
  | { state: "queued"; position: number; by: string /* "schedule" | identity */ }
  | { state: "running"; started: number; dirs: number; files: number; bytes: number; path: string; by: string };

export type Mount = {
  mount: string;
  slug: string;
  schedule: "daily" | "weekly" | "slow"; // slow: marked in [storage] slow, scanned in parts by its own lane
  present: boolean; // mounted (mountinfo) now
  df: { total: number; used: number; free: number } | null; // statvfs (a slow drive: its last probe), null if absent
  last: Scan | null; // last scan of any status
  last_ok: Scan | null; // last successful scan
  scan: ScanState; // a slow drive's round is "running" between its parts too
  netdata_chart: string | null; // "disk_space./mnt/sdb" if in the catalog
  /** Since when the drive does not answer (null while it answers); absent from older backends. */
  silent_since?: number | null;
  /** The card suggests marking the drive as slow (it does not answer, or its last scan stalled). */
  suggest_slow?: boolean;
  /** What the slow-drive lane stored, for a marked drive only (null otherwise). */
  slow?: SlowInfo | null;
};

/** A partial scan in progress: the depth being read (0 = the mount), folders read, left, given up. */
export type SlowRound = { started: number; level: number | null; read: number; left: number; gave_up: number; parts: number };

export type SlowInfo = {
  /** reading | joining | pausing | waiting | not answering | not mounted | idle */
  state: string;
  answered: number | null;
  silent_since: number | null;
  sizes_at: number | null; // when `df` was measured
  next_round: number | null; // when no round is in progress
  next_at: number | null;
  hung_in_row: number;
  stuck: boolean; // a process from an earlier part or probe is still stuck on the drive
  outcome: string | null;
  outcome_at: number | null;
  round: SlowRound | null;
};

export type ScanStatus = "ok" | "failed" | "cancelled" | "skipped" | "running";

export type Scan = {
  id: number;
  mount: string;
  status: ScanStatus;
  reason: string | null; // skipped/failed reason
  by: string; // "schedule" | "startup" | identity
  started: number;
  finished: number | null;
  wall_s: number | null;
  cpu_s: number | null;
  scanned: number | null;
  files: number | null;
  dirs: number | null;
  denied: number | null; // unreadable dirs
  df_used: number | null;
  df_total: number | null;
  docker_total: number | null;
  unaccounted: number | null;
};

/** gave_up: a slow drive's folder whose read hung; size unknown. */
export type NodeKind = "dir" | "file" | "other_dirs" | "small_files" | "denied" | "mount" | "virtual" | "gave_up";

export type TreeNode = {
  name: string;
  path: string | null; // null for synthetic rows (other_dirs, small_files, virtual)
  kind: NodeKind;
  size: number | null; // null for denied without docker info
  files: number | null;
  dirs: number | null;
  mtime: number | null;
  count?: number; // other_dirs / small_files: how many folded
  delta?: number | null; // only with compare; null = new
  has_children: boolean; // dir with kept children (drillable)
  children?: TreeNode[]; // present up to `depth`, sorted by size desc
};

export type TreeResponse = {
  mount: string;
  scan: Scan;
  compare: Scan | null;
  node: TreeNode; // the requested path, children to `depth`
  removed: { name: string; size: number }[]; // only with compare
  crumbs: { name: string; path: string }[]; // mount root … node
};

export type MountsResponse = { ts: number; mounts: Mount[]; queue: string[] };
export type TrendPoint = { ts: number; size: number; files: number };
export type TrendResponse = { path: string; points: TrendPoint[] };

/** `compare=` values the API accepts (a numeric scan id is also allowed). */
export type CompareKey = "none" | "prev" | "1d" | "7d" | "30d";

export type TreeQuery = {
  mount: string;
  path?: string;
  scan?: "latest" | number;
  compare?: CompareKey | number;
  depth?: 1 | 2;
};

export const storageApi = {
  mounts: () => getJson<MountsResponse>(addr("/api/storage/mounts")),
  tree: (q: TreeQuery) =>
    getJson<TreeResponse>(
      addr("/api/storage/tree") + qs({ mount: q.mount, path: q.path, scan: q.scan, compare: q.compare === "none" ? undefined : q.compare, depth: q.depth }),
    ),
  trend: (q: { mount: string; path: string; after?: number; before?: number }) =>
    getJson<TrendResponse>(addr("/api/storage/trend") + qs({ mount: q.mount, path: q.path, after: q.after, before: q.before })),
  scans: (q: { mount: string; limit?: number }) => getJson<{ scans: Scan[] }>(addr("/api/storage/scans") + qs({ mount: q.mount, limit: q.limit })),
  scan: (mount: string) => postJson<{ queued: true; position: number }>(addr("/api/storage/scan"), { mount }),
  cancel: (mount: string) => postJson<{ cancelled: true }>(addr("/api/storage/scan/cancel"), { mount }),
};
