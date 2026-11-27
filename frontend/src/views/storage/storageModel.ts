// Pure helpers for the Storage view (D45/D46): URL state, sorting, share of
// parent, delta text, mount bar segments, treemap data. Unit-tested.
import type { CompareKey, Mount, NodeKind, ScanState, SlowRound, TreeNode } from "../../api/storage";
import type { QueryPatch } from "../../router";
import { formatAge, formatBytes, sinceText } from "../../lib/format";

// ---------------------------------------------------------------- URL state

export type SortKey = "size" | "growth" | "files" | "name" | "modified";
export type ViewMode = "list" | "treemap";
export type Compare = CompareKey | number;

export const SORTS: { key: SortKey; label: string }[] = [
  { key: "size", label: "Size" },
  { key: "growth", label: "Growth" },
  { key: "files", label: "Files" },
  { key: "name", label: "Name" },
  { key: "modified", label: "Modified" },
];

/** The picker offers these; `prev` and a numeric scan id are accepted from the URL too. */
export const COMPARES: { key: CompareKey; label: string; short: string }[] = [
  { key: "none", label: "No comparison", short: "compare" },
  { key: "1d", label: "vs yesterday", short: "vs 1 d" },
  { key: "7d", label: "vs 7 days ago", short: "vs 7 d" },
  { key: "30d", label: "vs 30 days ago", short: "vs 30 d" },
];

export type StorageState = {
  mount: string | null;
  path: string | null;
  compare: Compare;
  sort: SortKey;
  view: ViewMode;
};

const COMPARE_KEYS: readonly string[] = ["none", "prev", "1d", "7d", "30d"];
const SORT_KEYS: readonly string[] = SORTS.map((s) => s.key);

/** True if `path` is `mount` or below it (the D44 rule, client side). */
export function underMount(path: string, mount: string): boolean {
  if (path === mount) return true;
  if (!path.startsWith("/") || path.includes("//") || path.includes("\0")) return false;
  if (/(^|\/)\.\.?(\/|$)/.test(path)) return false;
  return mount === "/" ? path.length > 1 : path.startsWith(mount + "/");
}

export function parseCompare(v: string | null): Compare {
  if (v && COMPARE_KEYS.includes(v)) return v as CompareKey;
  if (v && /^\d{1,12}$/.test(v)) return Number(v);
  return "none";
}

export function parseStorageQuery(search: string): StorageState {
  const q = new URLSearchParams(search);
  const get = (k: string) => {
    const v = q.get(k);
    return v === null || v === "" ? null : v;
  };
  const mount = get("mount");
  const rawPath = get("path");
  const path = mount && rawPath && underMount(rawPath, mount) ? rawPath : null;
  const sort = get("sort");
  return {
    mount,
    path: path === mount ? null : path,
    compare: parseCompare(get("compare")),
    sort: sort && SORT_KEYS.includes(sort) ? (sort as SortKey) : "size",
    view: get("view") === "treemap" ? "treemap" : "list",
  };
}

/** State → query patch; defaults are removed so URLs stay short. */
export function storageQuery(s: Partial<StorageState>): QueryPatch {
  const out: QueryPatch = {};
  if ("mount" in s) out.mount = s.mount ?? null;
  if ("path" in s) out.path = s.path && s.path !== s.mount ? s.path : null;
  if ("compare" in s) out.compare = s.compare === undefined || s.compare === "none" ? null : String(s.compare);
  if ("sort" in s) out.sort = !s.sort || s.sort === "size" ? null : s.sort;
  if ("view" in s) out.view = !s.view || s.view === "list" ? null : s.view;
  return out;
}

/** The mount to show when the URL names none (or an unknown one). */
export function defaultMount(mounts: Mount[]): string | null {
  return (mounts.find((m) => m.present && m.last_ok) ?? mounts.find((m) => m.present) ?? mounts[0])?.mount ?? null;
}

// ---------------------------------------------------------------- list

const SYNTHETIC: readonly NodeKind[] = ["other_dirs", "small_files", "virtual"];
export const isSynthetic = (n: TreeNode) => SYNTHETIC.includes(n.kind);

/** Can the list/treemap drill into this node (a stored path with kept children)? */
export function isDrillable(n: TreeNode): boolean {
  return (n.kind === "dir" || n.kind === "denied") && n.has_children && n.path !== null;
}

/** Growth used for sorting: a new entry (delta null) grew by its whole size. */
export function growthOf(n: TreeNode): number {
  if (n.delta === undefined) return Number.NEGATIVE_INFINITY;
  if (n.delta === null) return n.size ?? 0;
  return n.delta;
}

/** Stable sort of a node's children; unknown values (denied sizes, …) go last. */
export function sortChildren(children: readonly TreeNode[], key: SortKey): TreeNode[] {
  const num = (v: number | null | undefined) => (v == null || !Number.isFinite(v) ? Number.NEGATIVE_INFINITY : v);
  const folded = (n: TreeNode) => (n.kind === "other_dirs" || n.kind === "small_files" ? 1 : 0);
  const byName = (a: TreeNode, b: TreeNode) => folded(a) - folded(b) || displayName(a).localeCompare(displayName(b), undefined, { numeric: true, sensitivity: "base" });
  const cmp: Record<SortKey, (a: TreeNode, b: TreeNode) => number> = {
    size: (a, b) => num(b.size) - num(a.size),
    growth: (a, b) => growthOf(b) - growthOf(a) || num(b.size) - num(a.size),
    files: (a, b) => num(b.files) - num(a.files),
    name: byName,
    modified: (a, b) => num(b.mtime) - num(a.mtime),
  };
  const f = cmp[key];
  return children
    .map((n, i) => ({ n, i }))
    .sort((a, b) => {
      const r = f(a.n, b.n);
      return Number.isNaN(r) || r === 0 ? a.i - b.i : r;
    })
    .map((x) => x.n);
}

/** What 100 % of a share bar is: the node's size, or the sum of its children when unknown. */
export function shareBase(node: TreeNode): number {
  if (node.size != null && node.size > 0) return node.size;
  return (node.children ?? []).reduce((a, c) => a + (c.size ?? 0), 0);
}

/** Share of the parent, clamped to [0, 1] (docker's estimates can exceed it). */
export function shareOf(child: TreeNode, base: number): number {
  if (child.size == null || !(base > 0)) return 0;
  return Math.max(0, Math.min(1, child.size / base));
}

export type DeltaTone = "up" | "down" | "flat" | "new";
const FLAT_BYTES = 1024 * 1024; // |Δ| < 1 MiB reads as "no change"

/** Delta badge text; null when there is no comparison. */
export function formatDelta(delta: number | null | undefined): { text: string; tone: DeltaTone } | null {
  if (delta === undefined) return null;
  if (delta === null) return { text: "new", tone: "new" };
  if (Math.abs(delta) < FLAT_BYTES) return { text: "±0", tone: "flat" };
  return delta > 0 ? { text: `+${formatBytes(delta)}`, tone: "up" } : { text: `−${formatBytes(-delta)}`, tone: "down" };
}

/** Row label: synthetic rows describe what they fold. */
export function displayName(n: TreeNode): string {
  if (n.kind === "other_dirs") return `${formatCount(n.count ?? 0)} smaller folder${n.count === 1 ? "" : "s"}`;
  if (n.kind === "small_files") return `${formatCount(n.count ?? 0)} small file${n.count === 1 ? "" : "s"}`;
  return n.name;
}

// ---------------------------------------------------------------- numbers

/** 950 → "950", 45_210 → "45.2k", 12_345_678 → "12.3M". */
export function formatCount(n: number | null | undefined): string {
  if (n == null || !Number.isFinite(n)) return "—";
  const a = Math.abs(n);
  if (a < 1000) return String(Math.round(n));
  if (a < 1e6) return `${(n / 1e3).toFixed(a < 1e4 ? 1 : 0).replace(/\.0$/, "")}k`;
  if (a < 1e9) return `${(n / 1e6).toFixed(a < 1e7 ? 2 : 1).replace(/\.?0+$/, "")}M`;
  return `${(n / 1e9).toFixed(1).replace(/\.0$/, "")}G`;
}

/** 42 → "42s", 252 → "4m 12s", 3720 → "1h 2m". */
export function formatDuration(s: number | null | undefined): string {
  if (s == null || !Number.isFinite(s) || s < 0) return "—";
  const t = Math.round(s);
  if (t < 60) return `${t}s`;
  if (t < 3600) return `${Math.floor(t / 60)}m ${t % 60}s`;
  return `${Math.floor(t / 3600)}h ${Math.floor((t % 3600) / 60)}m`;
}

/** Files per second between two progress samples, or the average since start. */
export function scanRate(
  cur: { files: number; at: number; started: number },
  prev: { files: number; at: number } | null,
): number | null {
  if (prev && cur.at - prev.at >= 1.5 && cur.files >= prev.files) return (cur.files - prev.files) / (cur.at - prev.at);
  const dt = cur.at - cur.started;
  return dt > 0 ? cur.files / dt : null;
}

export const isActive = (s: ScanState) => s.state === "queued" || s.state === "running";

// ---------------------------------------------------------------- drives that halt

export type Notice = { tone: "bad" | "info" | "muted"; title: string; text?: string };

const MARK_HINT = "Mark it as slow ([storage] slow in the config): it is then scanned in small parts and the panel never waits for it.";

/**
 * The card's notice for a drive that halts: "Not mounted" (a marked drive), "Does not answer since …",
 * the hint to mark it, a process stuck on it. Null for a drive that answers.
 */
export function mountNotice(m: Mount, now: number): Notice | null {
  const marked = m.schedule === "slow";
  const since = m.silent_since ?? m.slow?.silent_since ?? null;
  const stuck = marked && m.slow?.stuck ? "A process of an earlier part is still stuck on it; no new part starts until it ends." : "";
  const join = (...t: string[]) => t.filter(Boolean).join(" ") || undefined;
  if (marked && !m.present) return { tone: "muted", title: "Not mounted", text: join(stuck) };
  if (since != null)
    return {
      tone: "bad",
      title: `Does not answer since ${sinceText(since, now)}`,
      text: join(marked ? "The panel does not wait for it. These are its last sizes." : "", m.suggest_slow && !marked ? MARK_HINT : "", stuck),
    };
  if (m.suggest_slow && !marked) return { tone: "info", title: "Its last scan stalled", text: MARK_HINT };
  if (stuck) return { tone: "bad", title: "A process is stuck on this drive", text: stuck };
  return null;
}

/** A marked drive's sizes come from the lane's last probe: how old they are. */
export function sizesAgeText(m: Mount, now: number): string | null {
  const at = m.schedule === "slow" ? m.slow?.sizes_at : null;
  return at != null ? `measured ${formatAge(now - at)} ago` : null;
}

/** "level 3 · 1.2k folders read · 310 left · 2 gave up" */
export function roundText(r: SlowRound): string {
  const parts = [r.level != null ? `level ${r.level}` : "", `${formatCount(r.read)} folder${r.read === 1 ? "" : "s"} read`, `${formatCount(r.left)} left`, r.gave_up ? `${formatCount(r.gave_up)} gave up` : ""];
  return parts.filter(Boolean).join(" · ");
}

const PHASE: Record<string, string> = {
  idle: "",
  pausing: "pause between parts",
  "not answering": "waiting for the drive",
  joining: "putting the tree together",
  waiting: "waiting for its turn",
};
/** What the lane is doing with a marked drive, in plain words. */
export const slowPhase = (state: string) => PHASE[state] ?? state;

/** The folders below `node` (two levels) that the scan gave up on: no size, so no treemap tile. */
export function gaveUpBelow(node: TreeNode): TreeNode[] {
  const kids = node.children ?? [];
  return [...kids, ...kids.flatMap((c) => c.children ?? [])].filter((c) => c.kind === "gave_up");
}

/** D41: poll fast while any scan is queued or running. */
export function pollMs(mounts: Mount[] | null): number {
  return mounts?.some((m) => isActive(m.scan)) ? 2_000 : 60_000;
}

// ---------------------------------------------------------------- mount bar

export type SegmentKey = "scanned" | "docker" | "unaccounted" | "unscanned" | "reserved" | "free";
export type Segment = { key: SegmentKey; bytes: number; frac: number };

export const SEGMENT_LABEL: Record<SegmentKey, string> = {
  scanned: "scanned",
  docker: "docker",
  unaccounted: "unaccounted",
  unscanned: "not scanned",
  reserved: "reserved",
  free: "free",
};

/**
 * The used/total bar (D46): scanned · docker · unaccounted · reserved · free,
 * from the current `df` and the last successful scan. Scanned and docker are
 * clamped so they never exceed what is used now; unaccounted = used − scanned −
 * docker, never below 0 (D43). Without a scan, all of `used` is "not scanned".
 */
export function mountSegments(m: Pick<Mount, "df" | "last_ok">): { segments: Segment[]; used: number; total: number; pct: number } | null {
  const df = m.df;
  if (!df || !(df.total > 0)) return null;
  const total = df.total;
  const used = Math.max(0, Math.min(df.used, total));
  const free = Math.max(0, Math.min(df.free, total - used));
  const reserved = Math.max(0, total - used - free);
  const segs: [SegmentKey, number][] = [];
  if (m.last_ok && m.last_ok.scanned != null) {
    const scanned = Math.min(Math.max(0, m.last_ok.scanned), used);
    const docker = Math.min(Math.max(0, m.last_ok.docker_total ?? 0), used - scanned);
    let unacc = Math.max(0, used - scanned - docker);
    // df moves between the scan and now: a remainder under 0.1 % of used is noise, not a gap.
    const noise = unacc < used * 0.001;
    if (noise) unacc = 0;
    segs.push(["scanned", noise ? used - docker : scanned], ["docker", docker], ["unaccounted", unacc]);
  } else {
    segs.push(["unscanned", used]);
  }
  segs.push(["reserved", reserved], ["free", free]);
  return {
    segments: segs.filter(([, b]) => b > 0).map(([key, bytes]) => ({ key, bytes, frac: bytes / total })),
    used,
    total,
    pct: (used / total) * 100,
  };
}

// ---------------------------------------------------------------- treemap

export type TreemapDatum = {
  name: string;
  value: number;
  path: string | null;
  drill: string | null; // where a tap goes
  kind: NodeKind;
  colorIdx: number;
  children?: TreemapDatum[];
};

/**
 * Two levels of the current folder for the treemap. Nodes without a size
 * (denied, no docker info) or of size 0 are left out. A tap on a tile drills
 * into it, or into its level-1 parent when the tile itself is not drillable.
 */
export function treemapData(node: TreeNode): TreemapDatum[] {
  const kids = (node.children ?? []).filter((c) => (c.size ?? 0) > 0);
  return kids.map((c, i) => {
    const drill = isDrillable(c) ? c.path : null;
    const sub = (c.children ?? []).filter((g) => (g.size ?? 0) > 0);
    const d: TreemapDatum = { name: displayName(c), value: c.size!, path: c.path, drill, kind: c.kind, colorIdx: i % 8 };
    if (sub.length) {
      d.children = sub.map((g) => ({
        name: displayName(g),
        value: g.size!,
        path: g.path,
        drill: isDrillable(g) ? g.path : drill,
        kind: g.kind,
        colorIdx: i % 8,
      }));
      // Children may not add up to the parent (docker estimates, rounding): keep the parent's area.
      const sum = sub.reduce((a, g) => a + g.size!, 0);
      if (sum < c.size!) d.children.push({ name: "", value: c.size! - sum, path: null, drill, kind: "other_dirs", colorIdx: i % 8 });
    }
    return d;
  });
}

export type Rect = { x: number; y: number; w: number; h: number };

/**
 * Squarified treemap layout (Bruls, Huizing, van Wijk 2000): values (any
 * order) → one rect per value, same order, tiling `r` exactly. Values ≤ 0 get
 * an empty rect.
 */
export function squarify(values: readonly number[], r: Rect): Rect[] {
  const out: Rect[] = values.map(() => ({ x: r.x, y: r.y, w: 0, h: 0 }));
  const idx = values.map((_, i) => i).filter((i) => values[i]! > 0).sort((a, b) => values[b]! - values[a]!);
  const total = idx.reduce((a, i) => a + values[i]!, 0);
  if (!(total > 0) || r.w <= 0 || r.h <= 0) return out;
  const scale = (r.w * r.h) / total;
  let { x, y, w, h } = r;
  const worst = (row: number[], s: number) => {
    let sum = 0;
    let mx = 0;
    let mn = Infinity;
    for (const a of row) {
      sum += a;
      mx = Math.max(mx, a);
      mn = Math.min(mn, a);
    }
    return Math.max((s * s * mx) / (sum * sum), (sum * sum) / (s * s * mn));
  };
  const place = (row: number[], ids: number[]) => {
    const sum = row.reduce((a, b) => a + b, 0);
    if (w >= h) {
      // column on the left, full height
      const cw = h > 0 ? sum / h : 0;
      let cy = y;
      row.forEach((a, k) => {
        const ch = cw > 0 ? a / cw : 0;
        out[ids[k]!] = { x, y: cy, w: cw, h: ch };
        cy += ch;
      });
      x += cw;
      w -= cw;
    } else {
      const rh = w > 0 ? sum / w : 0;
      let cx = x;
      row.forEach((a, k) => {
        const cw = rh > 0 ? a / rh : 0;
        out[ids[k]!] = { x: cx, y, w: cw, h: rh };
        cx += cw;
      });
      y += rh;
      h -= rh;
    }
  };
  let row: number[] = [];
  let ids: number[] = [];
  for (const i of idx) {
    const a = values[i]! * scale;
    const s = Math.min(w, h);
    if (row.length === 0 || worst([...row, a], s) <= worst(row, s)) {
      row.push(a);
      ids.push(i);
    } else {
      place(row, ids);
      row = [a];
      ids = [i];
    }
  }
  if (row.length) place(row, ids);
  return out;
}
