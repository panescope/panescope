// Fake Storage backend for ?mock=1:
// eight mounts (one scan running with moving progress, one queued, a cancelled
// last scan, the weekly offsite disk /media/offsite absent and skipped, the USB disk that stopped
// answering and stalled its scan; three drives marked as slow: /mnt/nas in a partial scan,
// /mnt/archive not answering in the middle of one, /mnt/backup not mounted), deep trees with every
// NodeKind (dir, file, other_dirs, small_files, denied, mount, docker virtual, gave_up),
// compare deltas + removed entries, and per-folder trend points.
import type { Mount, Scan, ScanState, SlowInfo, TreeNode, TreeResponse } from "../api/storage";
import { LANE, MOUNTS as SYS_MOUNTS } from "./system";

const GiB = 1024 ** 3;
const T0 = Math.floor(Date.now() / 1000);
const DAY = 86400;

function strSeed(s: string): number {
  let h = 2166136261;
  for (let i = 0; i < s.length; i++) h = Math.imul(h ^ s.charCodeAt(i), 16777619);
  return h >>> 0;
}
/** Deterministic [0, 1) per string. */
const h01 = (s: string) => {
  let x = strSeed(s);
  x = Math.imul(x ^ (x >>> 16), 0x85ebca6b);
  x = Math.imul(x ^ (x >>> 13), 0xc2b2ae35);
  x ^= x >>> 16;
  return (x >>> 0) / 2 ** 32;
};

// ---------------------------------------------------------------- tree specs

type Spec = {
  n: string;
  k?: "d" | "f" | "m" | "x" | "g"; // dir (default), file, mount, denied, gave up (a slow drive's folder that hung)
  s?: number; // file size in GiB (before scaling)
  c?: Spec[];
  od?: [count: number, gib: number, files: number];
  sf?: [count: number, gib: number];
};
const D = (n: string, c: Spec[] = [], extra: Partial<Spec> = {}): Spec => ({ n, c, ...extra });
const F = (n: string, s: number): Spec => ({ n, k: "f", s });
const M = (n: string): Spec => ({ n, k: "m" });
const X = (n: string): Spec => ({ n, k: "x" });
const G = (n: string): Spec => ({ n, k: "g" });

const runs = (n: number, base: number) =>
  Array.from({ length: n }, (_, i) =>
    D(`exp${String(i + 1).padStart(2, "0")}_${["vit_b16", "convnext_t", "vit_b16_mixup"][i % 3]}`, [D("checkpoints", [F("best.pt", base * 0.3), F("last.pt", base * 0.3)], { sf: [20 + i, base * 0.05] }), D("tb", [], { sf: [60, 0.03] })], {
      sf: [8, 0.01],
    }),
  );

// "/" is a 1 TB NVMe drive: the system, alice's home and docker.
const ROOT: Spec = D("/", [
  D("home", [
    D("alice", [
      D("Projects", [
        D("ml-train", [D("runs", runs(7, 5), { od: [12, 2.6, 4100] }), D("checkpoints", [F("best.pt", 0.34), F("last.pt", 0.34)]), D(".git", [], { sf: [1800, 0.6] })], { sf: [160, 0.2] }),
        D("model-zoo", [D("weights", [F("vit_b16_in21k.safetensors", 0.33), F("convnext_t_in1k.pth", 0.11), F("resnet50_a1.pth", 0.1)], { sf: [12, 0.1] })], { sf: [40, 0.01] }),
        D("photo-archive", [D(".git", [D("annex", [], { od: [256, 31, 58_000] })], { sf: [900, 0.4] })], { sf: [60, 0.01] }),
        D("status-page", [D("web", [D("node_modules", [], { od: [380, 0.3, 26000] })], { sf: [40, 0.01] }), D("bin", [F("status-page", 0.02)])], { sf: [120, 0.01] }),
        D("webapp", [D("frontend", [D("node_modules", [], { od: [450, 0.42, 33000] })], { sf: [110, 0.01] }), D("backend", [D(".venv", [], { sf: [6100, 0.31] }), F("pantry.db", 0.02)], { sf: [70, 0.01] })]),
      ], { od: [7, 0.4, 2600] }),
      D(".cache", [D("huggingface", [D("hub", [F("model.safetensors", 1.7)], { od: [21, 9, 400] })]), D("pip", [], { sf: [5200, 2.2] }), D("go-build", [], { sf: [14000, 1.6] })]),
      D("miniforge3", [D("envs", [D("torch", [], { sf: [78000, 12] }), D("tex", [], { sf: [9000, 1.1] })], { od: [2, 3.4, 30000] }), D("pkgs", [], { sf: [41000, 7.8] })]),
      D(".vscode-server", [], { od: [6, 1.9, 22000] }),
      D("Pictures", [], { sf: [640, 2.7] }),
    ], { sf: [60, 0.1] }),
    X("bob"),
    X("jupyter"),
  ]),
  D("var", [
    D("lib", [X("docker"), X("containerd"), X("postgresql"), D("apt", [], { sf: [260, 0.3] }), D("netdata", [], { sf: [90, 1.2] })], { od: [38, 0.6, 2400] }),
    D("log", [D("journal", [], { sf: [44, 2.8] })], { sf: [150, 0.7] }),
    D("cache", [], { sf: [3000, 1.6] }),
  ]),
  D("usr", [D("lib", [D("x86_64-linux-gnu", [], { sf: [8200, 6.1] }), D("python3", [], { sf: [10000, 0.8] })], { od: [160, 2.9, 36000] }), D("local", [D("cuda-12.6", [], { sf: [3400, 8.4] }), D("go", [], { sf: [12000, 0.27] })]), D("share", [], { od: [520, 2.1, 61000] })]),
  D("opt", [X("containerd")]),
  X("root"),
  X("lost+found"),
  D("boot", [M("efi")], { sf: [9, 0.3] }),
  M("scratch"),
  D("srv", [M("data"), D("jupyterhub", [], { sf: [30, 0.01] })]),
  D("mnt", [M("usb")]),
  D("media", [D("offsite")]),
  D("tmp", [F("pip-build.log", 0.01)], { sf: [400, 0.3] }),
]);

// /scratch: a fast NVMe drive for shards, caches and throwaway outputs; the running scan is here.
const SCRATCH: Spec = D("/scratch", [
  D("shards", [D("flowers-102", [], { sf: [256, 4.9] }), D("imagenet-1k", [], { sf: [1024, 146] })]),
  D("hf-cache", [D("datasets", [], { od: [26, 210, 640_000] }), D("hub", [], { sf: [140, 55] })]),
  D("tb-logs", [], { od: [190, 18, 52_000] }),
  D("tmp", [D("resize_256", [], { sf: [600_000, 31] })], { sf: [90, 2] }),
  D("exports", [F("vit_b16_flowers102.onnx", 0.33), F("convnext_t_flowers102.onnx", 0.11)]),
]);

// /srv/data: the 16 TB disk: datasets in their public layouts, original archives, photos, nightly dumps.
const DATA: Spec = D("/srv/data", [
  D("datasets", [
    D("imagenet-1k", [D("train", [], { od: [1000, 140, 1_281_167] }), D("val", [], { od: [1000, 6.4, 50_000] })]),
    D("coco-2017", [D("images", [], { od: [3, 25, 163_957] }), D("annotations", [F("instances_train2017.json", 0.45), F("instances_val2017.json", 0.02)])]),
    D("flowers-102", [D("images", [], { od: [102, 0.33, 8_189] }), F("labels.parquet", 0.018), F("meta.json", 0.000001)]),
    D("librispeech", [D("train-clean-360", [], { od: [921, 23, 104_014] }), D("dev-clean", [], { od: [40, 0.34, 2_703] })]),
  ]),
  D("archives", [F("ILSVRC2012_img_train.tar", 138), F("ILSVRC2012_img_val.tar", 6.3), F("train2017.zip", 18), F("flowers-102.tar.gz", 0.33)], { sf: [14, 0.2] }),
  D("photos", [D("2019-2022", [], { od: [130, 610, 182_000] }), D("2023-2026", [], { od: [160, 840, 231_000] })]),
  D("dumps", [F("pantry-2025-03-11.sql.gz", 0.004), F("gitea-2025-03-09.zip", 2.2)], { sf: [40, 0.06] }),
  D("minio", [D("buckets", [], { od: [5, 380, 410_000] })]),
  D("lost+found"),
]);

// /mnt/usb: a USB disk with bob's runs, scanned for two weeks only.
const LAB: Spec = D("/mnt/usb", [D("home", [D("bob", [D("runs", [], { sf: [400, 3.1] }), D("nyu-depth-v2", [F("nyu_depth_v2_labeled.mat", 2.8)], { sf: [1449, 9.6] })], { sf: [90, 0.4] })]), D("data", [F("train.h5", 1.8)], { sf: [12, 0.1] })]);

// /media/offsite: a restic repository on a disk that is plugged in once a week.
const OFFSITE: Spec = D("/media/offsite", [
  D("restic", [D("data", [], { od: [256, 1400, 290_000] }), D("index", [], { sf: [210, 0.7] }), D("snapshots", [], { sf: [48, 0.0001] }), F("config", 0.0000001)]),
]);

// /mnt/nas: a network share marked as slow; its last round gave up on two folders.
const NAS: Spec = D("/mnt/nas", [
  D("lab", [D("recordings", [], { od: [340, 2100, 96_000] }), G("cam-07"), D("exports", [], { sf: [800, 40] })]),
  D("shared", [D("papers", [], { sf: [2400, 18] }), D("courses", [], { od: [60, 310, 41_000] })]),
  G("old-backups"),
  D("home", [D("alice", [], { sf: [900, 22] }), D("bob", [], { sf: [700, 14] })]),
]);

// /mnt/archive: a slow archive disk, marked; it stopped answering in the middle of a round.
const ARCHIVE: Spec = D("/mnt/archive", [
  D("projects-2019-2023", [], { od: [210, 2400, 1_200_000] }),
  D("raw", [D("2024", [], { od: [365, 1600, 380_000] })]),
  D("vm-images", [F("lab-template.qcow2", 120), F("build-runner.qcow2", 64)]),
]);

// /mnt/backup: a marked drive that is not mounted now; its tree is from the last time it was.
const BACKUP: Spec = D("/mnt/backup", [D("borg", [D("data", [], { od: [128, 900, 120_000] })])]);

// ---------------------------------------------------------------- build

type Raw = Omit<TreeNode, "children" | "delta" | "has_children"> & { children: Raw[] };

function build(spec: Spec, parent: string | null, scale: number, now: number): Raw {
  const path = parent === null ? spec.n : parent === "/" ? `/${spec.n}` : `${parent}/${spec.n}`;
  const mt = (k: string) => Math.round(now - 3600 - (h01(k) ** 3) * 60 * DAY);
  const k = spec.k ?? "d";
  if (k === "f") return { name: spec.n, path, kind: "file", size: Math.round((spec.s ?? 0) * GiB * scale), files: 1, dirs: 0, mtime: mt(path), children: [] };
  if (k === "x") return { name: spec.n, path, kind: "denied", size: null, files: null, dirs: null, mtime: null, children: [] };
  if (k === "m") return { name: spec.n, path, kind: "mount", size: 0, files: 0, dirs: 0, mtime: mt(path), children: [] };
  if (k === "g") return { name: spec.n, path, kind: "gave_up", size: null, files: null, dirs: null, mtime: null, children: [] };
  const children = (spec.c ?? []).map((c) => build(c, path, scale, now));
  if (spec.od) children.push({ name: "other_dirs", path: null, kind: "other_dirs", size: Math.round(spec.od[1] * GiB * scale), files: spec.od[2], dirs: spec.od[0], mtime: mt(path + "#od"), count: spec.od[0], children: [] });
  if (spec.sf && spec.sf[0] > 0) children.push({ name: "small_files", path: null, kind: "small_files", size: Math.round(spec.sf[1] * GiB * scale), files: spec.sf[0], dirs: 0, mtime: mt(path + "#sf"), count: spec.sf[0], children: [] });
  children.sort((a, b) => (b.size ?? -1) - (a.size ?? -1));
  const size = children.reduce((a, c) => a + (c.size ?? 0), 0) + 4096;
  const files = children.reduce((a, c) => a + (c.files ?? 0), 0);
  const dirs = children.reduce((a, c) => a + (c.kind === "dir" ? 1 + (c.dirs ?? 0) : c.kind === "other_dirs" ? c.dirs ?? 0 : 0), 0);
  const mtime = Math.max(mt(path), ...children.map((c) => c.mtime ?? 0));
  return { name: spec.n, path, kind: "dir", size, files, dirs, mtime, children };
}

function rawSize(spec: Spec): number {
  if (spec.k === "f") return spec.s ?? 0;
  return (spec.c ?? []).reduce((a, c) => a + rawSize(c), 0) + (spec.od?.[1] ?? 0) + (spec.sf?.[1] ?? 0);
}

// Docker attribution (D43) for "/", decimal sizes as docker reports them.
const GB = 1e9;
const DOCKER = {
  containers: [
    { name: "bob-cuda", image: "lab/cuda-dev:12.6", size: 184 * GB },
    { name: "bob-notebook", image: "lab/cuda-dev:12.6", size: 97 * GB },
    { name: "eager_hopper", image: "ubuntu:24.04", size: 12 * GB },
    { name: "jupyterhub", image: "jupyterhub/jupyterhub:5", size: 3.2 * GB },
    { name: "gitea", image: "gitea/gitea:1.22", size: 0.9 * GB },
    { name: "minio", image: "minio/minio:latest", size: 0.4 * GB },
    { name: "status-page-web-1", image: "status-page-web:latest", size: 0.03 * GB },
    { name: "status-page-worker-1", image: "status-page-web:latest", size: 0.02 * GB },
    { name: "status-page-redis-1", image: "redis:7-alpine", size: 0.01 * GB },
  ],
  images: { count: 23, unique_total: 96 * GB, shared_total: 31 * GB, total_reported: 410 * GB },
  build_cache: { total: 18 * GB, reclaimable: 11 * GB },
};
const DOCKER_TOTAL = DOCKER.containers.reduce((a, c) => a + c.size, 0) + DOCKER.images.unique_total + DOCKER.images.shared_total + DOCKER.build_cache.total;

function dockerChildren(): Raw[] {
  const v = (name: string, size: number, children: Raw[] = []): Raw => ({ name, path: null, kind: "virtual", size: Math.round(size), files: null, dirs: null, mtime: null, children });
  const cs = DOCKER.containers.reduce((a, c) => a + c.size, 0);
  return [
    v("containers", cs, DOCKER.containers.map((c) => v(c.name, c.size))),
    v("images", DOCKER.images.unique_total + DOCKER.images.shared_total, [v(`${DOCKER.images.count} images, unique layers`, DOCKER.images.unique_total), v("shared layers", DOCKER.images.shared_total)]),
    v("build cache", DOCKER.build_cache.total),
  ];
}

// ---------------------------------------------------------------- mounts

type MockMount = {
  mount: string;
  schedule: Mount["schedule"];
  present: boolean;
  spec: Spec;
  scannedFrac: number; // of df used
  docker: boolean;
  tree: Raw | null;
  last: Scan | null;
  last_ok: Scan | null;
  scan: ScanState;
  target?: number; // files at which a running scan finishes
  silent_since?: number | null;
  suggest_slow?: boolean;
  slow?: SlowInfo; // a marked drive: what the lane stored
};

const slugOf = (m: string) => (m === "/" ? "root" : m.replace(/\//g, "_"));
let nextScanId = 900;

function dfOf(m: MockMount): Mount["df"] {
  if (!m.present) return null;
  const l = LANE.find(([x]) => x === m.mount);
  if (l) return { total: l[1], used: Math.round(l[1] * l[2]), free: Math.round(l[1] * (1 - l[2])) }; // the lane's last probe
  if (m.silent_since) return null; // statvfs does not answer
  const s = SYS_MOUNTS.find(([x]) => x === m.mount);
  const total = s ? s[1] : 2e12;
  const frac = s ? s[2] : 0.5;
  const reserved = m.mount === "/" ? total * 0.05 : 0;
  const used = Math.round(total * frac - reserved);
  return { total: Math.round(total), used, free: Math.round(total - used - reserved) };
}

function scanOf(m: MockMount, over: Partial<Scan> & { started: number }): Scan {
  const df = dfOf(m);
  const scanned = m.tree?.size ?? null;
  const dockerTotal = m.docker ? Math.round(DOCKER_TOTAL) : null;
  return {
    id: nextScanId++,
    mount: m.mount,
    status: "ok",
    reason: null,
    by: "schedule",
    finished: over.started + 400,
    wall_s: 400,
    cpu_s: 61,
    scanned,
    files: m.tree?.files ?? null,
    dirs: m.tree?.dirs ?? null,
    denied: m.docker ? 64 : 0,
    df_used: df?.used ?? null,
    df_total: df?.total ?? null,
    docker_total: dockerTotal,
    unaccounted: df && scanned != null ? Math.max(0, df.used - scanned - (dockerTotal ?? 0)) : null,
    ...over,
  };
}

function makeMount(mount: string, spec: Spec, opts: Partial<MockMount> & { scannedFrac: number }): MockMount {
  const m: MockMount = { mount, schedule: "daily", present: true, spec, docker: false, tree: null, last: null, last_ok: null, scan: { state: "idle" }, ...opts };
  const df = dfOf(m) ?? { used: 1.6e12, total: 2e12, free: 0.4e12 };
  m.tree = build(spec, null, (df.used * m.scannedFrac) / GiB / rawSize(spec), T0);
  return m;
}

function createMounts(): MockMount[] {
  const at4 = (daysAgo: number) => {
    const d = new Date();
    d.setHours(4, 0, 0, 0);
    return Math.floor(d.getTime() / 1000) - daysAgo * DAY - (d.getTime() / 1000 > T0 ? DAY : 0);
  };
  const root = makeMount("/", ROOT, { scannedFrac: 0.3, docker: true });
  const scratch = makeMount("/scratch", SCRATCH, { scannedFrac: 0.996 });
  const data = makeMount("/srv/data", DATA, { scannedFrac: 0.994 });
  const lab = makeMount("/mnt/usb", LAB, { scannedFrac: 0.99 });
  const offsite = makeMount("/media/offsite", OFFSITE, { scannedFrac: 1, schedule: "weekly", present: false });
  // offsite: no df while absent; its tree is from the last week it was attached.
  offsite.tree = build(OFFSITE, null, 1, T0 - 14 * DAY);

  lab.last_ok = lab.last = scanOf(lab, { started: at4(0), wall_s: 6.3, cpu_s: 2.2, finished: at4(0) + 6 });
  data.last_ok = scanOf(data, { started: at4(1) + 10, wall_s: 610, cpu_s: 48, finished: at4(1) + 620 });
  data.last = scanOf(data, { started: T0 - 5 * 3600, status: "cancelled", by: "mock@example.com", finished: T0 - 5 * 3600 + 40, wall_s: 40, cpu_s: 7, reason: "cancelled by mock@example.com", scanned: null, files: null, dirs: null, unaccounted: null });
  scratch.last_ok = scratch.last = scanOf(scratch, { started: at4(1) + 700, wall_s: 260, cpu_s: 14, finished: at4(1) + 960 });
  root.last_ok = root.last = scanOf(root, { started: at4(0) + 120, wall_s: 880, cpu_s: 110, finished: at4(0) + 1000 });
  const offsiteOk = scanOf(offsite, { started: at4(14), wall_s: 2700, cpu_s: 19, finished: at4(14) + 2700 });
  offsite.last_ok = offsiteOk;
  offsite.last = scanOf(offsite, { started: at4(0), status: "skipped", reason: "absent: /media/offsite is not a mount point", finished: at4(0), wall_s: 0, cpu_s: 0, scanned: null, files: null, dirs: null, df_used: null, df_total: null, unaccounted: null });

  // /mnt/usb stopped answering 40 minutes ago, and its nightly scan stalled on it.
  lab.silent_since = T0 - 40 * 60;
  lab.suggest_slow = true;
  lab.last = scanOf(lab, { started: at4(0), status: "failed", reason: "stalled: no progress for 10 minutes", finished: at4(0) + 640, wall_s: 640, cpu_s: 1, scanned: null, files: null, dirs: null, unaccounted: null });

  // The drives marked as slow, each in its own state.
  const lane = (over: Partial<SlowInfo>): SlowInfo => ({ state: "idle", answered: T0 - 30, silent_since: null, sizes_at: T0 - 240, next_round: null, next_at: null, hung_in_row: 0, stuck: false, outcome: null, outcome_at: null, round: null, ...over });
  const nas = makeMount("/mnt/nas", NAS, { scannedFrac: 0.97, schedule: "slow" });
  nas.last_ok = nas.last = scanOf(nas, { started: T0 - 26 * 3600, finished: T0 - 23 * 3600, wall_s: 3 * 3600, cpu_s: 210, reason: "gave up on 2 folders" });
  nas.slow = lane({ state: "reading", round: { started: T0 - 1500, level: 3, read: 1204, left: 310, gave_up: 0, parts: 41 } });
  nas.scan = { state: "running", started: T0 - 1500, dirs: 1204, files: 0, bytes: 0, path: "/mnt/nas/lab/recordings", by: "schedule" };
  const archive = makeMount("/mnt/archive", ARCHIVE, { scannedFrac: 0.99, schedule: "slow", silent_since: T0 - 2 * 3600 });
  archive.last_ok = archive.last = scanOf(archive, { started: at4(2), wall_s: 5400, cpu_s: 300, finished: at4(2) + 5400 });
  archive.slow = lane({ state: "not answering", answered: T0 - 2 * 3600 - 60, silent_since: T0 - 2 * 3600, sizes_at: T0 - 2 * 3600 - 60, hung_in_row: 1, outcome: "gave up on /mnt/archive/raw/2023", outcome_at: T0 - 2 * 3600, round: { started: T0 - 3 * 3600, level: 2, read: 380, left: 1900, gave_up: 1, parts: 12 } });
  archive.scan = { state: "running", started: T0 - 3 * 3600, dirs: 380, files: 0, bytes: 0, path: "/mnt/archive/raw", by: "schedule" };
  const backup = makeMount("/mnt/backup", BACKUP, { scannedFrac: 1, schedule: "slow", present: false });
  backup.tree = build(BACKUP, null, 1, T0 - 9 * DAY);
  backup.last_ok = backup.last = scanOf(backup, { started: T0 - 9 * DAY, wall_s: 7200, cpu_s: 90, finished: T0 - 9 * DAY + 7200 });
  backup.slow = lane({ state: "not mounted", answered: null, sizes_at: null, next_round: T0 + 20 * 3600 });

  // A running manual rescan of /scratch with moving progress, "/" queued after it.
  scratch.scan = { state: "running", started: T0 - 95, dirs: 3100, files: 820_000, bytes: Math.round(0.4e12), path: "/scratch/hf-cache/datasets/librispeech/train-clean-360/shard_00412.arrow", by: "mock@example.com" };
  scratch.target = scratch.tree!.files! + 4000;
  root.scan = { state: "queued", position: 1, by: "schedule" };
  return [root, scratch, data, lab, offsite, nas, archive, backup];
}

// ---------------------------------------------------------------- tree API

function findRaw(r: Raw, path: string): Raw | null {
  if (r.path === path) return r;
  for (const c of r.children) {
    if (c.path && (path === c.path || path.startsWith(c.path === "/" ? "/" : c.path + "/"))) {
      const f = findRaw(c, path);
      if (f) return f;
    }
  }
  return null;
}

const COMPARE_DAYS: Record<string, number> = { prev: 1, "1d": 1, "7d": 7, "30d": 30 };

function growth(key: string, days: number): number {
  // Fraction of today's size that is new since `days` ago; a few shrink.
  const g = h01(key + "g");
  return (g < 0.15 ? -0.08 : g * 0.12) * Math.min(1, days / 30) * (days < 2 ? 0.4 : 1);
}

function out(r: Raw, depth: number, days: number | null, docker: boolean): TreeNode {
  let children = r.children;
  if (docker && r.kind === "denied" && r.path === "/var/lib/docker") children = dockerChildren();
  const node: TreeNode = {
    name: r.name,
    path: r.path,
    kind: r.kind,
    size: r.kind === "denied" && docker && r.path === "/var/lib/docker" ? Math.round(DOCKER_TOTAL) : r.size,
    files: r.files,
    dirs: r.dirs,
    mtime: r.mtime,
    has_children: children.length > 0 && (r.kind === "dir" || r.kind === "denied" || r.kind === "virtual"),
  };
  if (r.count !== undefined) node.count = r.count;
  if (depth > 0 && children.length) {
    node.children = children.map((c) => {
      const n = out(c, depth - 1, days, docker);
      if (days !== null) {
        const key = (c.path ?? `${r.path}#${c.name}`) + days;
        const fresh = c.kind !== "denied" && c.kind !== "mount" && c.path !== null && h01(key + "new") < (days <= 1 ? 0.04 : 0.12);
        n.delta = c.size == null ? 0 : fresh ? null : Math.round(c.size * growth(key, days));
      }
      return n;
    });
  }
  return node;
}

function removedFor(path: string, days: number): { name: string; size: number }[] {
  const n = Math.floor(h01(path + "rm" + days) * (days <= 1 ? 2 : 5));
  return Array.from({ length: n }, (_, i) => ({
    name: ["ckpt_epoch_0" + (i + 3) + ".pt", "tmp_export_" + (i + 1), "tb-old", "resize_224", ".ipynb_checkpoints"][i % 5]!,
    size: Math.round((0.4 + h01(path + i) * 30) * GiB),
  })).sort((a, b) => b.size - a.size);
}

function crumbs(mount: string, path: string): { name: string; path: string }[] {
  const out = [{ name: mount, path: mount }];
  if (path === mount) return out;
  const rest = path.slice(mount === "/" ? 1 : mount.length + 1).split("/");
  let p = mount;
  for (const seg of rest) {
    p = p === "/" ? `/${seg}` : `${p}/${seg}`;
    out.push({ name: seg, path: p });
  }
  return out;
}

// ---------------------------------------------------------------- router

export function createStorageMock() {
  const mounts = createMounts();
  const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
  let lastTick = Date.now() / 1000;

  // Advance the running scan (and start queued ones) on every request.
  function tick(): void {
    const now = Date.now() / 1000;
    const dt = Math.min(10, now - lastTick);
    lastTick = now;
    const run = mounts.find((m) => m.scan.state === "running" && m.schedule !== "slow");
    if (run && run.scan.state === "running") {
      const s = run.scan;
      const rate = 26_000 + 14_000 * Math.sin(now / 7);
      s.files += Math.round(rate * dt);
      s.dirs += Math.round((rate / 180) * dt);
      s.bytes += Math.round(rate * dt * 2.4e6);
      const leaf = ["images", "cache", "files", "logs"][Math.floor(now / 3) % 4];
      s.path = `${run.mount === "/" ? "" : run.mount}/${(run.tree?.children[Math.floor(now / 5) % Math.max(1, run.tree.children.length)]?.name ?? "x")}/${leaf}/file_${String(Math.floor(now * 7) % 100000).padStart(5, "0")}`;
      if (s.files >= (run.target ?? 0)) {
        const sc = scanOf(run, { started: Math.round(s.started), by: s.by, finished: Math.round(now), wall_s: Math.round(now - s.started) });
        run.last = run.last_ok = sc;
        run.scan = { state: "idle" };
      }
    }
    // the slow drive in its round: parts with a pause between them, the list of folders shrinking
    for (const m of mounts) {
      const r = m.slow?.round;
      if (!r || m.slow!.state === "not answering") continue;
      const k = Math.floor((now - T0) / 10);
      m.slow!.state = k % 3 === 2 ? "pausing" : "reading";
      r.read = 1204 + Math.floor((now - T0) / 2);
      r.left = Math.max(12, 310 - Math.floor((now - T0) / 3));
      r.level = r.left > 120 ? 3 : 4;
      r.gave_up = now - T0 > 40 ? 1 : 0;
      if (m.scan.state === "running") m.scan.dirs = r.read;
    }
    if (!mounts.some((m) => m.scan.state === "running" && m.schedule !== "slow")) {
      const q = mounts.filter((m) => m.scan.state === "queued" && m.schedule !== "slow").sort((a, b) => (a.scan as { position: number }).position - (b.scan as { position: number }).position);
      const next = q[0];
      if (next && next.scan.state === "queued") {
        next.target = (next.tree?.files ?? 1_000_000) * 0.25 + 1_500_000;
        next.scan = { state: "running", started: now, dirs: 0, files: 0, bytes: 0, path: next.mount, by: next.scan.by };
        q.slice(1).forEach((m, i) => {
          if (m.scan.state === "queued") m.scan = { ...m.scan, position: i + 1 };
        });
      }
    }
  }

  function apiMount(m: MockMount): Mount {
    return {
      mount: m.mount, slug: slugOf(m.mount), schedule: m.schedule, present: m.present, df: dfOf(m), last: m.last, last_ok: m.last_ok, scan: m.scan,
      netdata_chart: SYS_MOUNTS.some(([x]) => x === m.mount) ? `disk_space.${m.mount}` : null,
      silent_since: m.silent_since ?? null, suggest_slow: !!m.suggest_slow, slow: m.slow ?? null,
    };
  }

  return {
    handle(method: string, url: URL, body: Record<string, unknown>): Response | null {
      const p = url.pathname;
      if (!p.startsWith("/api/storage/")) return null;
      tick();
      const sp = (k: string) => url.searchParams.get(k);
      const find = (mt: unknown) => mounts.find((m) => m.mount === mt);
      if (method === "GET" && p === "/api/storage/mounts") {
        const queue = mounts.filter((m) => m.scan.state === "queued").sort((a, b) => (a.scan as { position: number }).position - (b.scan as { position: number }).position).map((m) => m.mount);
        return json(200, { ts: Math.floor(Date.now() / 1000), mounts: mounts.map(apiMount), queue });
      }
      if (method === "GET" && p === "/api/storage/tree") {
        const m = find(sp("mount"));
        if (!m) return json(422, { detail: "unknown mount" });
        if (!m.tree || !m.last_ok) return json(404, { detail: "no successful scan yet" });
        const path = sp("path") || m.mount;
        const raw = findRaw(m.tree, path);
        if (!raw || raw.path === null) return json(404, { detail: `path not in the scan: ${path}` });
        const cmp = sp("compare") ?? "none";
        let days = cmp === "none" ? null : COMPARE_DAYS[cmp] ?? (/^\d+$/.test(cmp) ? 3 : null);
        let compare: Scan | null = null;
        if (days !== null) {
          const age = (T0 - m.last_ok.started) / DAY;
          // The lab mount has only two weeks of scans: 30 d → no comparison scan.
          if (m.mount === "/mnt/usb" && days > 14) days = null;
          else if (m.schedule === "weekly" && days < 7) days = null;
          else compare = { ...m.last_ok, id: m.last_ok.id - days * 7, started: m.last_ok.started - days * DAY, finished: (m.last_ok.finished ?? m.last_ok.started) - days * DAY, scanned: Math.round((m.last_ok.scanned ?? 0) * (1 - 0.05 * Math.min(1, (days + age) / 30))) };
        }
        const depth = sp("depth") === "1" ? 1 : 2;
        const node = out(raw, depth, compare ? days : null, m.docker);
        const res: TreeResponse = { mount: m.mount, scan: m.last_ok, compare, node, removed: compare && days !== null ? removedFor(path, days) : [], crumbs: crumbs(m.mount, path) };
        return json(200, res);
      }
      if (method === "GET" && p === "/api/storage/trend") {
        const m = find(sp("mount"));
        if (!m) return json(422, { detail: "unknown mount" });
        const path = sp("path") || m.mount;
        const raw = m.tree ? findRaw(m.tree, path) : null;
        const depth = path === m.mount ? 0 : path.slice(m.mount === "/" ? 1 : m.mount.length + 1).split("/").length;
        if (!raw || raw.size == null || depth > 4 || raw.size < 128 * 1024 ** 2) return json(200, { path, points: [] });
        const n = m.schedule === "weekly" ? 20 : 120;
        const step = m.schedule === "weekly" ? 7 * DAY : DAY;
        const end = m.last_ok?.started ?? T0;
        const g = growth(path, 30);
        const points = Array.from({ length: n }, (_, i) => {
          const back = n - 1 - i;
          const f = 1 - g * (back / 120) * 0.8 + Math.sin(i / 3 + h01(path) * 6) * 0.01;
          return { ts: end - back * step, size: Math.max(0, Math.round(raw.size! * f)), files: Math.round((raw.files ?? 0) * f) };
        });
        return json(200, { path, points });
      }
      if (method === "GET" && p === "/api/storage/scans") {
        const m = find(sp("mount"));
        if (!m) return json(422, { detail: "unknown mount" });
        return json(200, { scans: [m.last, m.last_ok].filter((s, i, a): s is Scan => !!s && a.indexOf(s) === i) });
      }
      if (method === "POST" && p === "/api/storage/scan") {
        const m = find(body.mount);
        if (!m) return json(422, { detail: [{ loc: ["body", "mount"], msg: "unknown mount" }] });
        if (m.scan.state !== "idle") return json(409, { detail: `${m.mount} is already ${m.scan.state}` });
        if (!m.present) return json(409, { detail: `${m.mount} is not attached` });
        if (m.slow?.round) return json(409, { detail: `${m.mount} is already running` });
        const position = mounts.filter((x) => x.scan.state !== "idle").length;
        m.scan = { state: "queued", position, by: "mock@example.com" };
        tick();
        return json(202, { queued: true, position });
      }
      if (method === "POST" && p === "/api/storage/scan/cancel") {
        const m = find(body.mount);
        if (!m) return json(422, { detail: [{ loc: ["body", "mount"], msg: "unknown mount" }] });
        if (m.scan.state === "idle") return json(409, { detail: `nothing to cancel on ${m.mount}` });
        const s = m.scan;
        if (s.state === "running") {
          const now = Math.floor(Date.now() / 1000);
          m.last = { ...scanOf(m, { started: Math.round(s.started) }), status: "cancelled", reason: "cancelled by mock@example.com", by: s.by, finished: now, wall_s: now - s.started, scanned: null, files: null, dirs: null, unaccounted: null };
        }
        m.scan = { state: "idle" };
        mounts
          .filter((x) => x.scan.state === "queued")
          .sort((a, b) => (a.scan as { position: number }).position - (b.scan as { position: number }).position)
          .forEach((x, i) => {
            if (x.scan.state === "queued") x.scan = { ...x.scan, position: i + 1 };
          });
        tick();
        return json(200, { cancelled: true });
      }
      return json(404, { detail: "Not Found" });
    },
  };
}
