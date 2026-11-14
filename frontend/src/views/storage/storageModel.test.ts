import type { Mount, Scan, TreeNode } from "../../api/storage";
import { withQuery } from "../../router";
import {
  defaultMount,
  displayName,
  formatCount,
  formatDelta,
  formatDuration,
  isDrillable,
  mountSegments,
  parseStorageQuery,
  pollMs,
  scanRate,
  shareBase,
  shareOf,
  sortChildren,
  squarify,
  storageQuery,
  treemapData,
  underMount,
} from "./storageModel";

const GiB = 1024 ** 3;
const MiB = 1024 ** 2;

const node = (name: string, kind: TreeNode["kind"], size: number | null, extra: Partial<TreeNode> = {}): TreeNode => ({
  name,
  path: kind === "other_dirs" || kind === "small_files" || kind === "virtual" ? null : `/m/${name}`,
  kind,
  size,
  files: 1,
  dirs: 0,
  mtime: 100,
  has_children: false,
  ...extra,
});

const scan = (over: Partial<Scan> = {}): Scan => ({
  id: 1,
  mount: "/",
  status: "ok",
  reason: null,
  by: "schedule",
  started: 0,
  finished: 10,
  wall_s: 10,
  cpu_s: 1,
  scanned: 400,
  files: 10,
  dirs: 2,
  denied: 0,
  df_used: 1000,
  df_total: 2000,
  docker_total: null,
  unaccounted: null,
  ...over,
});

const mount = (over: Partial<Mount> = {}): Mount => ({
  mount: "/mnt/x",
  slug: "_mnt_x",
  schedule: "daily",
  present: true,
  df: { total: 2000, used: 1000, free: 900 },
  last: null,
  last_ok: scan(),
  scan: { state: "idle" },
  netdata_chart: null,
  ...over,
});

describe("storage URL state", () => {
  it("parses with defaults and rejects junk", () => {
    expect(parseStorageQuery("")).toEqual({ mount: null, path: null, compare: "none", sort: "size", view: "list" });
    expect(parseStorageQuery("?mount=/mnt/sdb&path=/mnt/sdb/datasets&compare=7d&sort=growth&view=treemap")).toEqual({
      mount: "/mnt/sdb",
      path: "/mnt/sdb/datasets",
      compare: "7d",
      sort: "growth",
      view: "treemap",
    });
    expect(parseStorageQuery("?mount=/mnt/sdb&compare=812").compare).toBe(812);
    expect(parseStorageQuery("?mount=/mnt/sdb&compare=2w&sort=evil&view=pie")).toMatchObject({ compare: "none", sort: "size", view: "list" });
    // path must be under the mount
    expect(parseStorageQuery("?mount=/mnt/sdb&path=/mnt/sdc/x").path).toBeNull();
    expect(parseStorageQuery("?mount=/mnt/sdb&path=/mnt/sdbx").path).toBeNull();
    expect(parseStorageQuery("?mount=/mnt/sdb&path=/mnt/sdb/../etc").path).toBeNull();
    expect(parseStorageQuery("?mount=/mnt/sdb&path=/mnt/sdb").path).toBeNull();
    expect(parseStorageQuery("?path=/mnt/sdb/x").path).toBeNull();
    expect(parseStorageQuery("?mount=/&path=/var/lib").path).toBe("/var/lib");
  });

  it("checks paths against the mount like the backend (D44)", () => {
    expect(underMount("/", "/")).toBe(true);
    expect(underMount("/home", "/")).toBe(true);
    expect(underMount("//home", "/")).toBe(false);
    expect(underMount("/mnt/sdb/a/./b", "/mnt/sdb")).toBe(false);
    expect(underMount("/mnt/sdb/a/..", "/mnt/sdb")).toBe(false);
    expect(underMount("/mnt/sdb/a..b", "/mnt/sdb")).toBe(true);
  });

  it("serializes without defaults and round-trips through the query string", () => {
    expect(storageQuery({ mount: "/", path: "/", compare: "none", sort: "size", view: "list" })).toEqual({ mount: "/", path: null, compare: null, sort: null, view: null });
    expect(storageQuery({ sort: "name" })).toEqual({ sort: "name" });
    const cases = [
      { mount: "/mnt/sdb", path: "/mnt/sdb/datasets/flowers-102", compare: "30d" as const, sort: "modified" as const, view: "treemap" as const },
      { mount: "/", path: null, compare: 42, sort: "files" as const, view: "list" as const },
      { mount: "/mnt/usb", path: null, compare: "none" as const, sort: "size" as const, view: "list" as const },
    ];
    for (const c of cases) expect(parseStorageQuery(withQuery("?mock=1&range=1h", storageQuery(c)))).toEqual(c);
    expect(withQuery("?mock=1", storageQuery({ mount: "/mnt/sdb", path: "/mnt/sdb/a b&c" }))).toBe("?mock=1&mount=%2Fmnt%2Fsdb&path=%2Fmnt%2Fsdb%2Fa+b%26c");
  });

  it("picks a default mount: present with a scan first", () => {
    expect(defaultMount([])).toBeNull();
    const a = mount({ mount: "/a", present: false });
    const b = mount({ mount: "/b", last_ok: null });
    const c = mount({ mount: "/c" });
    expect(defaultMount([a, b, c])).toBe("/c");
    expect(defaultMount([a, b])).toBe("/b");
    expect(defaultMount([a])).toBe("/a");
  });
});

describe("storage list", () => {
  const kids = [
    node("b", "dir", 5 * GiB, { delta: 1 * GiB, files: 10, mtime: 300 }),
    node("A", "file", 9 * GiB, { delta: null, files: 1, mtime: 100 }),
    node("lock", "denied", null, { files: null, mtime: null }),
    node("small_files", "small_files", 2 * GiB, { count: 1200, delta: -3 * GiB, files: 1200, mtime: 200 }),
    node("c10", "dir", 5 * GiB, { delta: 0, files: 4, mtime: 50 }),
  ];
  const names = (xs: TreeNode[]) => xs.map((x) => x.name);

  it("sorts by every key, unknown values last, ties stable", () => {
    expect(names(sortChildren(kids, "size"))).toEqual(["A", "b", "c10", "small_files", "lock"]);
    // growth: a new entry grew by its whole size
    expect(names(sortChildren(kids, "growth"))).toEqual(["A", "b", "c10", "small_files", "lock"]);
    expect(names(sortChildren(kids, "files"))).toEqual(["small_files", "b", "c10", "A", "lock"]);
    expect(names(sortChildren(kids, "modified"))).toEqual(["b", "small_files", "A", "c10", "lock"]);
    expect(names(sortChildren(kids, "name"))).toEqual(["A", "b", "c10", "lock", "small_files"]);
    expect(kids[0]!.name).toBe("b"); // input untouched
  });

  it("computes share of parent, clamped, with a fallback base", () => {
    const parent = node("p", "dir", 20 * GiB, { children: kids });
    expect(shareBase(parent)).toBe(20 * GiB);
    expect(shareOf(kids[1]!, shareBase(parent))).toBeCloseTo(0.45);
    expect(shareOf(kids[2]!, shareBase(parent))).toBe(0);
    expect(shareOf(node("big", "virtual", 30 * GiB), 20 * GiB)).toBe(1);
    const docker = node("docker", "denied", null, { children: [node("containers", "virtual", 3), node("images", "virtual", 1)] });
    expect(shareBase(docker)).toBe(4);
    expect(shareOf(kids[0]!, 0)).toBe(0);
  });

  it("formats deltas", () => {
    expect(formatDelta(undefined)).toBeNull();
    expect(formatDelta(null)).toEqual({ text: "new", tone: "new" });
    expect(formatDelta(0)).toEqual({ text: "±0", tone: "flat" });
    expect(formatDelta(512 * 1024)).toEqual({ text: "±0", tone: "flat" });
    expect(formatDelta(1.5 * GiB)).toEqual({ text: "+1.5 GiB", tone: "up" });
    expect(formatDelta(-340 * MiB)).toEqual({ text: "−340 MiB", tone: "down" });
  });

  it("labels synthetic rows and knows what drills", () => {
    expect(displayName(node("x", "other_dirs", 1, { count: 31 }))).toBe("31 smaller folders");
    expect(displayName(node("x", "small_files", 1, { count: 1 }))).toBe("1 small file");
    expect(displayName(node("x", "small_files", 1, { count: 17_900_000 }))).toBe("17.9M small files");
    expect(isDrillable(node("d", "dir", 1, { has_children: true }))).toBe(true);
    expect(isDrillable(node("d", "dir", 1, { has_children: false }))).toBe(false);
    expect(isDrillable(node("docker", "denied", 1, { has_children: true }))).toBe(true);
    expect(isDrillable(node("v", "virtual", 1, { has_children: true }))).toBe(false); // no path: expands inline
    expect(isDrillable(node("m", "mount", 0, { has_children: true }))).toBe(false); // links to the mount instead
  });

  it("formats counts, durations and scan rates", () => {
    expect(formatCount(950)).toBe("950");
    expect(formatCount(4520)).toBe("4.5k");
    expect(formatCount(45_210)).toBe("45k");
    expect(formatCount(1_000_000)).toBe("1M");
    expect(formatCount(12_345_678)).toBe("12.3M");
    expect(formatCount(null)).toBe("—");
    expect(formatDuration(42)).toBe("42s");
    expect(formatDuration(252)).toBe("4m 12s");
    expect(formatDuration(3720)).toBe("1h 2m");
    expect(scanRate({ files: 3000, at: 12, started: 0 }, { files: 1000, at: 10 })).toBe(1000);
    expect(scanRate({ files: 3000, at: 10, started: 0 }, null)).toBe(300);
    expect(scanRate({ files: 3000, at: 10.5, started: 0 }, { files: 2000, at: 10 })).toBeCloseTo(285.7, 1); // too close → average
  });

  it("polls fast only while a scan is queued or running (D41)", () => {
    expect(pollMs(null)).toBe(60_000);
    expect(pollMs([mount()])).toBe(60_000);
    expect(pollMs([mount(), mount({ scan: { state: "queued", position: 1, by: "schedule" } })])).toBe(2_000);
    expect(pollMs([mount({ scan: { state: "running", started: 0, dirs: 0, files: 0, bytes: 0, path: "/", by: "x" } })])).toBe(2_000);
  });
});

describe("mount bar segments", () => {
  const keys = (m: Mount) => mountSegments(m)!.segments.map((s) => [s.key, s.bytes]);

  it("splits used into scanned, docker, unaccounted", () => {
    const m = mount({ df: { total: 2000, used: 1500, free: 400 }, last_ok: scan({ scanned: 400, docker_total: 900 }) });
    expect(keys(m)).toEqual([["scanned", 400], ["docker", 900], ["unaccounted", 200], ["reserved", 100], ["free", 400]]);
    const s = mountSegments(m)!;
    expect(s.pct).toBe(75);
    expect(s.segments.reduce((a, x) => a + x.frac, 0)).toBeCloseTo(1);
  });

  it("clamps docker and scanned to what is used now, never a negative gap", () => {
    // docker reports more than the gap (shared layers, usage shrank since the scan)
    expect(keys(mount({ df: { total: 2000, used: 1000, free: 1000 }, last_ok: scan({ scanned: 400, docker_total: 900 }) }))).toEqual([["scanned", 400], ["docker", 600], ["free", 1000]]);
    // the scan saw more than is used now
    expect(keys(mount({ df: { total: 2000, used: 1000, free: 1000 }, last_ok: scan({ scanned: 1200 }) }))).toEqual([["scanned", 1000], ["free", 1000]]);
  });

  it("handles no scan, absent mounts and odd df values", () => {
    expect(keys(mount({ last_ok: null }))).toEqual([["unscanned", 1000], ["reserved", 100], ["free", 900]]);
    expect(mountSegments(mount({ df: null }))).toBeNull();
    expect(mountSegments(mount({ df: { total: 0, used: 0, free: 0 } }))).toBeNull();
    expect(keys(mount({ df: { total: 100, used: 150, free: 10 }, last_ok: scan({ scanned: 50 }) }))).toEqual([["scanned", 50], ["unaccounted", 50]]);
  });
});

describe("treemap", () => {
  it("lays out a squarified treemap that tiles the rect", () => {
    const vals = [6, 6, 4, 3, 2, 2, 1];
    const r = squarify(vals, { x: 0, y: 0, w: 6, h: 4 });
    expect(r).toHaveLength(vals.length);
    const area = r.reduce((a, x) => a + x.w * x.h, 0);
    expect(area).toBeCloseTo(24);
    r.forEach((x, i) => expect(x.w * x.h).toBeCloseTo(vals[i]!));
    for (const x of r) {
      expect(x.x).toBeGreaterThanOrEqual(-1e-9);
      expect(x.y).toBeGreaterThanOrEqual(-1e-9);
      expect(x.x + x.w).toBeLessThanOrEqual(6 + 1e-9);
      expect(x.y + x.h).toBeLessThanOrEqual(4 + 1e-9);
    }
    // the classic example's first row: two 6s side by side in a 3-wide column
    expect(r[0]).toMatchObject({ x: 0, y: 0, w: 3, h: 2 });
    expect(squarify([0, 5, -1], { x: 0, y: 0, w: 10, h: 10 }).map((x) => x.w * x.h)).toEqual([0, 100, 0]);
    expect(squarify([], { x: 0, y: 0, w: 10, h: 10 })).toEqual([]);
  });

  it("builds two levels, skips unknown sizes, drills to the nearest folder", () => {
    const tree = node("root", "dir", 100, {
      children: [
        node("a", "dir", 60, { has_children: true, children: [node("a1", "dir", 30, { path: "/m/a/a1", has_children: true }), node("a2", "file", 20, { path: "/m/a/a2" })] }),
        node("lock", "denied", null),
        node("small_files", "small_files", 40, { count: 9 }),
      ],
    });
    const d = treemapData(tree);
    expect(d.map((x) => x.name)).toEqual(["a", "9 small files"]);
    expect(d[0]!.drill).toBe("/m/a");
    expect(d[0]!.children!.map((c) => [c.name, c.value, c.drill])).toEqual([
      ["a1", 30, "/m/a/a1"],
      ["a2", 20, "/m/a"],
      ["", 10, "/m/a"], // filler keeps the parent's area
    ]);
    expect(d[1]!.drill).toBeNull();
  });
});

import { trimSpark } from "./MountCard";
describe("trimSpark", () => {
  it("drops leading nulls and labels the real span", () => {
    const v = [...Array(81).fill(null), ...Array(9).fill(1)];
    expect(trimSpark(v)).toEqual({ values: Array(9).fill(1), label: "3 d" });
    expect(trimSpark(Array(90).fill(2))?.label).toBe("30 d");
    expect(trimSpark([...Array(89).fill(null), 5])?.label).toBe("8 h");
    expect(trimSpark(Array(5).fill(null))).toBeNull();
    expect(trimSpark(undefined)).toBeNull();
  });
});

describe("mountSegments noise", () => {
  it("folds a remainder under 0.1 % of used into scanned", () => {
    const G = 2 ** 30;
    const scan = { scanned: 697 * G, docker_total: null } as never;
    const r = mountSegments({ df: { total: 1700 * G, used: 697 * G + 24 * 1024, free: 900 * G }, last_ok: scan })!;
    expect(r.segments.map((s) => s.key)).toEqual(["scanned", "reserved", "free"]);
    const r2 = mountSegments({ df: { total: 1700 * G, used: 800 * G, free: 800 * G }, last_ok: scan })!;
    expect(r2.segments.find((s) => s.key === "unaccounted")?.bytes).toBe(103 * G);
  });
});
