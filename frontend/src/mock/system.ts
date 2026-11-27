// Fake System backend for ?mock=1: catalog, Netdata-shaped chart data
// (deterministic waves, so live mode moves), alarms (2 WARNINGs; a CRITICAL with
// ?critical=1 or panescopeMock.setCritical(true)), ~1,300 live processes, and a
// recorded history, and the alarm mutes (kept in memory). Shapes follow api/system.ts exactly.
import type { Alarm, AlarmEvent, AlarmMute, Alarms, Catalog, ChartData, DropCachesResult, HistProc, LiveProc, Series, SwapInfo, SwapProc } from "../api/system";
import { formatBytes } from "../lib/format";

const GiB = 1024 ** 3;
const MiB = 1024 ** 2;
const T0 = Math.floor(Date.now() / 1000);

// ---------------------------------------------------------------- noise

function hash(n: number): number {
  let x = (n | 0) ^ 0x9e3779b9;
  x = Math.imul(x ^ (x >>> 16), 0x85ebca6b);
  x = Math.imul(x ^ (x >>> 13), 0xc2b2ae35);
  x ^= x >>> 16;
  return (x >>> 0) / 2 ** 32;
}
function strSeed(s: string): number {
  let h = 2166136261;
  for (let i = 0; i < s.length; i++) h = Math.imul(h ^ s.charCodeAt(i), 16777619);
  return h >>> 0;
}
/** Smooth-ish deterministic signal in [0, 1] for (seed, t). */
function wave(seed: number, t: number): number {
  const p1 = 600 + (seed % 900);
  const p2 = 3600 * (2 + (seed % 5));
  const p3 = 86400;
  const a = Math.sin((t / p1) * 2 * Math.PI + seed) * 0.25;
  const b = Math.sin((t / p2) * 2 * Math.PI + seed * 1.7) * 0.3;
  const c = Math.sin((t / p3) * 2 * Math.PI - 1.2) * 0.2;
  const bucket = Math.floor(t / 15);
  const n = (hash(seed * 31 + bucket) - 0.5) * 0.18;
  return Math.max(0, Math.min(1, 0.5 + a + b + c + n));
}
let rs = 7;
const rnd = () => {
  rs = (rs * 1664525 + 1013904223) >>> 0;
  return rs / 2 ** 32;
};
const pick = <T,>(a: readonly T[]): T => a[Math.floor(rnd() * a.length)]!;

// ---------------------------------------------------------------- catalog

// The invented machine "demo": 4 × L40S, 384 GiB RAM, three NVMe drives and one
// 16 TB disk. Names, paths and containers agree with projects.ts and storage.ts.
const GPU_UUIDS = [1, 2, 3, 4].map((n) => `00000000-0000-4000-8000-00000000000${n}`);
const CONTAINERS: [string, string][] = [
  ["status-page-web-1", "running"],
  ["status-page-redis-1", "running"],
  ["bob-cuda", "running"],
  ["jupyterhub", "running"],
  ["bob-notebook", "running"],
  ["minio", "running"],
  ["status-page-worker-1", "exited"],
  ["eager_hopper", "exited"],
  ["gitea", "running"],
];
const USERS = ["root", "alice", "bob", "postgres", "jupyter", "netdata", "systemd-resolve"];
const DISKS: [string, string][] = [
  ["disk.nvme0n1", "nvme0n1"],
  ["disk.nvme1n1", "nvme1n1"],
  ["disk.nvme2n1", "nvme2n1"],
  ["disk.sda", "sda"],
];
export const MOUNTS: [string, number, number][] = [
  ["/", 0.96e12, 0.71],
  ["/boot/efi", 1.1e9, 0.006],
  ["/scratch", 3.84e12, 0.58],
  ["/srv/data", 16e12, 0.74],
  ["/mnt/usb", 0.5e12, 0.96],
];
// The USB disk (sda on /mnt/usb) stopped answering 40 minutes ago: Netdata's numbers for it stopped then.
const STOP = T0 - 40 * 60;
const STOPPED = new Set(["disk.sda", "disk_space./mnt/usb"]);
const fresh = (id: string) => (STOPPED.has(id) ? { updated: STOP, stale: true } : { updated: T0, stale: false });
// Drives marked as slow ([storage] slow): Netdata leaves them alone, their row comes from the lane's last
// size probe. [mount, total, used fraction, seconds since the probe, does not answer]
export const LANE: [string, number, number, number, boolean][] = [
  ["/mnt/archive", 8e12, 0.62, 2 * 3600 + 60, true],
  ["/mnt/nas", 12e12, 0.41, 240, false],
];
const IFACES = ["eth0", "eth1"]; // the interfaces Netdata labels "real"; docker0 and bridges are not charted by default

export function mockCatalog(): Catalog {
  const gpu = (u: string, k: string) => `nvidia_smi.gpu_gpu-${u}_${k}`;
  return {
    ts: Math.floor(Date.now() / 1000),
    gpus: GPU_UUIDS.map((u, i) => ({
      index: i,
      uuid: `GPU-${u}`,
      name: "NVIDIA L40S",
      mem_total: 48 * GiB,
      charts: { util: gpu(u, "gpu_utilization"), mem: gpu(u, "frame_buffer_memory_usage"), temp: gpu(u, "temperature"), power: gpu(u, "power_draw") },
    })),
    disks: DISKS.map(([id, label]) => ({ id, label, ...fresh(id) })),
    mounts: [
      ...MOUNTS.map(([m, total, f]) => ({ id: `disk_space.${m}`, mount: m, total, used: Math.round(total * f), avail: Math.round(total * (1 - f)), source: "netdata" as const, ...fresh(`disk_space.${m}`) })),
      ...LANE.map(([m, total, f, ago, silent]) => ({ id: `lane:${m}`, mount: m, total, used: Math.round(total * f), avail: Math.round(total * (1 - f)), source: "lane" as const, updated: T0 - ago, stale: silent })),
    ].sort((a, b) => a.mount.localeCompare(b.mount)),
    ifaces: IFACES.map((n) => ({ id: `net.${n}`, name: n })),
    containers: CONTAINERS.map(([name, state]) => ({
      name,
      state,
      charts:
        state === "running"
          ? { cpu: `cgroup_${name}.cpu`, mem: `cgroup_${name}.mem_usage`, net: `cgroup_${name}.net_eth0`, io: `cgroup_${name}.io` }
          : {},
    })),
    users: USERS.map((name) => ({
      name,
      charts: { cpu: `user.${name}_cpu_utilization`, mem: `user.${name}_mem_usage`, io: `user.${name}_disk_physical_io` },
    })),
    system: { cpu: "system.cpu", load: "system.load", ram: "system.ram", io: "system.io", net: "system.net", mem_available: "mem.available", swap: "mem.swap" },
  };
}

// ---------------------------------------------------------------- charts

type Spec = { title: string; units: string; labels: string[]; gen: (t: number) => number[] };

const RAM_TOTAL = 386_500; // MiB

function specFor(id: string): Spec | null {
  const s = strSeed(id);
  const w = (k: number, t: number) => wave(s + k * 7919, t);
  if (id === "system.cpu")
    return {
      title: "Total CPU utilization",
      units: "percentage",
      labels: ["guest_nice", "guest", "steal", "softirq", "irq", "user", "system", "nice", "iowait"],
      gen: (t) => [0, 0, 0, 0.4 + w(1, t) * 0.4, 0.2, 18 + w(2, t) * 30, 4 + w(3, t) * 6, 0.3 * w(4, t), w(5, t) ** 3 * 9],
    };
  if (id === "system.load")
    return { title: "System Load Average", units: "load", labels: ["load1", "load5", "load15"], gen: (t) => [9 + w(1, t) * 22, 11 + w(1, t - 300) * 16, 13 + w(1, t - 900) * 10] };
  if (id === "system.ram")
    return {
      title: "System RAM",
      units: "MiB",
      labels: ["free", "used", "cached", "buffers"],
      gen: (t) => {
        const used = 120_000 + w(1, t) * 90_000;
        const cached = 140_000 + w(2, t) * 30_000;
        const buffers = 3_400 + w(3, t) * 500;
        return [RAM_TOTAL - used - cached - buffers, used, cached, buffers];
      },
    };
  if (id === "mem.available") return { title: "Available RAM for applications", units: "MiB", labels: ["avail"], gen: (t) => [RAM_TOTAL - 120_000 - w(1, t) * 90_000 + 60_000] };
  if (id === "mem.swap") {
    const total = SWAP_TOTAL / MiB;
    return { title: "System Swap", units: "MiB", labels: ["free", "used"], gen: (t) => { const used = swapUsed(t) / MiB; return [total - used, used]; } };
  }
  if (id === "system.io") return { title: "Disk I/O", units: "KiB/s", labels: ["reads", "writes"], gen: (t) => [w(1, t) ** 2 * 180_000, -(w(2, t) ** 2) * 90_000] };
  if (id === "system.net") return { title: "Physical Network Interfaces Aggregated Bandwidth", units: "kilobits/s", labels: ["received", "sent"], gen: (t) => [w(1, t) ** 2 * 400_000, -(w(2, t) ** 3) * 250_000] };
  const ds = /^disk_space\.(\/[\w./-]*)$/.exec(id);
  if (ds) {
    // Netdata's disk_space.<mount>: GiB, avail/used/reserved_for_root; used creeps up over weeks.
    const mt = MOUNTS.find(([m]) => m === ds[1]);
    if (!mt) return null;
    const total = mt[1] / GiB;
    const res = ds[1] === "/" || ds[1] === "/srv/data" ? total * 0.05 : 0;
    return {
      title: `Disk Space Usage (${ds[1]})`,
      units: "GiB",
      labels: ["avail", "used", "reserved_for_root"],
      gen: (t) => {
        const days = (T0 - t) / 86400;
        const used = Math.min(total - res, total * mt[2] * (1 - Math.max(0, days) * 0.004) + Math.sin(t / 86400 + s) * total * 0.006 + w(1, t) * total * 0.002);
        return [Math.max(0, total - res - used), used, res];
      },
    };
  }
  if (id.startsWith("disk.")) return { title: `Disk I/O Bandwidth (${id})`, units: "KiB/s", labels: ["reads", "writes"], gen: (t) => [w(1, t) ** 3 * 120_000, -(w(2, t) ** 3) * 60_000] };
  if (id.startsWith("net.")) {
    const scale = id.includes("eth0") ? 900_000 : 20_000;
    return { title: `Bandwidth (${id})`, units: "kilobits/s", labels: ["received", "sent"], gen: (t) => [w(1, t) ** 2 * scale, -(w(2, t) ** 3) * scale * 0.6] };
  }
  const g = /^nvidia_smi\.gpu_gpu-([0-9a-f-]{36})_(\w+)$/.exec(id);
  if (g) {
    const idx = GPU_UUIDS.indexOf(g[1]!);
    if (idx < 0) return null;
    // GPU 0 trains (alice), 1 is mostly idle, 2 and 3 run bob's containers.
    const busy = (t: number) => (idx === 0 ? 0.55 + w(9, t) * 0.45 : idx === 1 ? w(9, t) ** 4 * 0.5 : 0.3 + w(9, t) * 0.5);
    switch (g[2]) {
      case "gpu_utilization":
        return { title: "GPU utilization", units: "%", labels: ["gpu"], gen: (t) => [Math.min(100, busy(t) * 100)] };
      case "frame_buffer_memory_usage":
        return {
          title: "Frame buffer memory usage",
          units: "B",
          labels: ["free", "used", "reserved"],
          gen: (t) => {
            const used = [24, 3, 14, 11][idx]! * GiB + w(3, t) * 8 * GiB;
            return [48 * GiB - used - 0.5 * GiB, used, 0.5 * GiB];
          },
        };
      case "temperature":
        return { title: "Temperature", units: "Celsius", labels: ["temperature"], gen: (t) => [38 + busy(t) * 34] };
      case "power_draw":
        return { title: "Power draw", units: "Watts", labels: ["power_draw"], gen: (t) => [40 + busy(t) * 200] };
      default:
        return null;
    }
  }
  const cg = /^cgroup_([\w.-]+)\.(cpu|mem_usage|io|net_eth0)$/.exec(id);
  if (cg) {
    if (!CONTAINERS.some(([n, st]) => n === cg[1] && st === "running")) return null;
    const big = cg[1]!.startsWith("bob-") ? 6 : cg[1] === "jupyterhub" || cg[1] === "minio" ? 2 : 1;
    switch (cg[2]) {
      case "cpu":
        return { title: "CPU Usage (100% = 1 core)", units: "percentage", labels: ["user", "system"], gen: (t) => [w(1, t) ** 2 * 120 * big, w(2, t) * 8 * big] };
      case "mem_usage":
        return { title: "Used Memory", units: "MiB", labels: ["ram", "swap"], gen: (t) => [600 * big + w(1, t) * 3000 * big, 0] };
      case "io":
        return { title: "I/O Bandwidth (all disks)", units: "KiB/s", labels: ["read", "write"], gen: (t) => [w(1, t) ** 4 * 30_000 * big, -(w(2, t) ** 4) * 12_000 * big] };
      case "net_eth0":
        return { title: "Bandwidth", units: "kilobits/s", labels: ["received", "sent"], gen: (t) => [w(1, t) ** 3 * 5_000 * big, -(w(2, t) ** 3) * 3_000 * big] };
    }
  }
  const u = /^user\.([a-z_][\w-]*)_(cpu_utilization|mem_usage|disk_physical_io)$/.exec(id);
  if (u && USERS.includes(u[1]!)) {
    const weight: Record<string, number> = { root: 6, alice: 12, bob: 7, postgres: 1.2, jupyter: 2, netdata: 0.8 };
    const k = weight[u[1]!] ?? 0.1;
    switch (u[2]) {
      case "cpu_utilization":
        return { title: "User CPU utilization (100% = 1 core)", units: "percentage", labels: ["user", "system"], gen: (t) => [w(1, t) ** 2 * 150 * k, w(2, t) * 10 * k] };
      case "mem_usage":
        return { title: "User memory RSS usage", units: "MiB", labels: ["rss"], gen: (t) => [200 + (2000 + w(1, t) * 6000) * k] };
      case "disk_physical_io":
        return { title: "User disk physical IO", units: "KiB/s", labels: ["reads", "writes"], gen: (t) => [w(1, t) ** 4 * 8_000 * k, -(w(2, t) ** 4) * 4_000 * k] };
    }
  }
  return null;
}

const ALLOWED = [
  /^system\.(cpu|load|ram|io|net|cpu_some_pressure|io_some_pressure|memory_some_pressure)$/,
  /^mem\.(available|swap)$/,
  /^disk\.(sd[a-z]+|nvme\w+|dm-\d+(-\w+)?)$/,
  /^disk_space\.(\/[\w./-]*)$/,
  /^net\.[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}$/, // the backend also requires the chart in Netdata's list
  /^nvidia_smi\.gpu_gpu-[0-9a-f-]{36}_(gpu_utilization|memory_utilization|frame_buffer_memory_usage|temperature|power_draw|clock_freq|pcie_bandwidth_usage)$/,
  /^cgroup_[\w.-]+\.(cpu|mem_usage|io|net_eth0|pids_current)$/,
  /^docker_local\.container_[\w.-]+_state$/,
  /^user\.[a-z_][\w-]*_(cpu_utilization|mem_usage|disk_physical_io)$/,
];

function resolveWindow(after: number, before: number, now: number): [number, number] {
  const a = after <= 0 ? now + after : after;
  const b = before <= 0 ? now + before : before;
  return [a, Math.min(b, now)];
}

function chartData(id: string, spec: Spec, a: number, b: number, points: number): ChartData {
  const span = Math.max(1, b - a);
  const step = Math.max(1, Math.ceil(span / points));
  const start = Math.floor(a / step) * step + step;
  const data: ChartData["data"] = [];
  for (let t = start; t <= b; t += step) {
    // The recorder only "started" 40 days ago in the mock: older ranges come back empty.
    if (t < T0 - 40 * 86400) continue;
    if (STOPPED.has(id) && t > STOP) break; // its numbers stopped arriving
    data.push([t, ...spec.gen(t).map((v) => Math.round(v * 1000) / 1000)]);
  }
  const age = STOPPED.has(id) ? { updated: STOP, stale: true } : { updated: Math.floor(Date.now() / 1000), stale: false };
  return { id, title: `${spec.title} (${id})`, units: spec.units, labels: spec.labels, data, update_every: step, after: data[0]?.[0] ?? a, before: data[data.length - 1]?.[0] ?? b, ...age };
}

// ---------------------------------------------------------------- alarms

let critical = new URLSearchParams(window.location.search).has("critical");

function mockAlarms(): Alarms {
  const now = Math.floor(Date.now() / 1000);
  const active: Alarm[] = [
    {
      id: 41,
      name: "out_of_disk_space_time",
      chart: "disk_space./mnt/usb",
      status: "WARNING",
      value: "17.2 h",
      info: "Estimated time the disk will run out of space, if the system continues to add data with the rate of the last hour",
      since: now - 3 * 3600 - 640,
    },
    {
      id: 1002,
      name: "system_post_update_reboot_status",
      chart: "system.post_update_reboot_status",
      status: "WARNING",
      value: "1",
      info: "Indicates if a system reboot is required after updates (packages updated that require a reboot)",
      since: now - 26 * 3600,
    },
  ];
  if (critical)
    active.unshift({ id: 1003, name: "ram_in_use", chart: "system.ram", status: "CRITICAL", value: "97.4 %", info: "System memory utilization", since: now - 95 });
  const log: AlarmEvent[] = [
    ...(critical ? [{ unique_id: 9005, name: "ram_in_use", chart: "system.ram", when: now - 95, status: "CRITICAL", old_status: "WARNING", value: "97.4 %", info: "System memory utilization" }] : []),
    { unique_id: 9004, name: "out_of_disk_space_time", chart: "disk_space./mnt/usb", when: now - 3 * 3600 - 640, status: "WARNING", old_status: "CLEAR", value: "17.2 h", info: "Estimated time the disk will run out of space" },
    { unique_id: 9003, name: "10min_cpu_usage", chart: "system.cpu", when: now - 7 * 3600, status: "CLEAR", old_status: "WARNING", value: "61 %", info: "Average CPU utilization over the last 10 minutes" },
    { unique_id: 9002, name: "10min_cpu_usage", chart: "system.cpu", when: now - 7 * 3600 - 1500, status: "WARNING", old_status: "CLEAR", value: "86 %", info: "Average CPU utilization over the last 10 minutes" },
    { unique_id: 9001, name: "gpu_nvidia_smi_gpu_temperature", chart: "nvidia_smi.gpu_gpu-00000000-0000-4000-8000-000000000001_temperature", when: now - 15 * 3600, status: "CLEAR", old_status: "WARNING", value: "71 °C", info: "GPU temperature" },
  ];
  // the instance's mutes laid over the answer, as the backend does
  const live = MUTES.filter((m) => m.until == null || m.until > now);
  const marked = active.map((a) => {
    const m = live.find((x) => x.name === a.name && x.chart === a.chart);
    return { ...a, mute: m ? { until: m.until } : null };
  });
  const loud = marked.filter((a) => !a.mute);
  return {
    ts: now,
    active: marked,
    log,
    counts: { warning: loud.filter((a) => a.status === "WARNING").length, critical: loud.filter((a) => a.status === "CRITICAL").length, muted: marked.length - loud.length },
    mutes: live,
    mutes_warning: null,
  };
}

let MUTES: AlarmMute[] = [];
const MUTE_SECS: Record<string, number> = { "1h": 3600, "8h": 8 * 3600, "1d": 86400 };

function mutesRoute(p: string, b: Record<string, unknown>): { status: number; body: unknown } | null {
  const { name, chart, duration } = b;
  if (p !== "/api/system/alarms/mute" && p !== "/api/system/alarms/unmute") return null;
  if (typeof name !== "string" || !name || typeof chart !== "string" || !chart) return { status: 422, body: { detail: "name and chart" } };
  const now = Math.floor(Date.now() / 1000);
  MUTES = MUTES.filter((m) => !(m.name === name && m.chart === chart) && (m.until == null || m.until > now));
  if (p.endsWith("/mute")) {
    if (duration != null && !(typeof duration === "string" && duration in MUTE_SECS)) return { status: 422, body: { detail: "duration" } };
    MUTES.push({ name, chart, until: duration == null ? null : now + (MUTE_SECS[duration as string] ?? 0), at: now });
  }
  return { status: 200, body: { mutes: MUTES } };
}

// ---------------------------------------------------------------- processes

type ProcSeed = Omit<LiveProc, "cpu" | "rss" | "gpu_mem"> & { base: { cpu: number; rss: number; gpu: number } };

const PROJECTS = ["ml-train", "webapp", "status-page", "model-zoo", "infra", "notes", "survey-paper"];

function makeProcs(): ProcSeed[] {
  const out: ProcSeed[] = [];
  let pid = 1200;
  const add = (user: string, name: string, cmdline: string, base: ProcSeed["base"], extra: Partial<ProcSeed> = {}) => {
    pid += 1 + Math.floor(rnd() * 40);
    out.push({
      pid,
      user,
      name,
      cmdline,
      gpus: base.gpu > 0 ? [extra.gpus?.[0] ?? 0] : [],
      start_time: T0 - Math.floor(rnd() * 20 * 86400),
      container: null,
      pane: null,
      project: null,
      cwd: null,
      base,
      ...extra,
    });
  };
  // The heavy, interesting ones.
  add("alice", "python", "python train.py --config configs/vit_b16.yaml --epochs 50 --data /srv/data/datasets/flowers-102", { cpu: 310, rss: 22 * GiB, gpu: 26 * GiB }, {
    gpus: [0],
    pane: { id: "%7", target: "gpu:1.1" },
    project: { name: "ml-train", guessed: false },
    cwd: "/home/alice/Projects/ml-train",
  });
  add("alice", "python", "python eval.py --ckpt runs/exp07/best.pt --split val", { cpu: 95, rss: 9 * GiB, gpu: 6 * GiB }, {
    gpus: [1],
    pane: { id: "%11", target: "gpu:3.1" },
    project: { name: "ml-train", guessed: false },
    cwd: "/home/alice/Projects/ml-train",
  });
  add("bob", "python3", "python3 /workspace/bob/train_depth.py --gpus 2,3 --bs 24", { cpu: 240, rss: 17 * GiB, gpu: 14 * GiB }, {
    gpus: [2],
    container: "bob-cuda",
    project: { name: "depth-estimation", guessed: true },
  });
  add("bob", "python3", "python3 -m jupyter lab --no-browser --port 8890", { cpu: 4, rss: 1.1 * GiB, gpu: 0 }, { container: "bob-notebook" });
  add("root", "dockerd", "/usr/bin/dockerd -H fd:// --containerd=/run/containerd/containerd.sock", { cpu: 3, rss: 210 * MiB, gpu: 0 });
  add("netdata", "netdata", "/usr/sbin/netdata -P /run/netdata/netdata.pid -D", { cpu: 7, rss: 380 * MiB, gpu: 0 });
  add("alice", "claude", "claude", { cpu: 6, rss: 520 * MiB, gpu: 0 }, { pane: { id: "%2", target: "ai:2.1" }, project: { name: "webapp", guessed: false }, cwd: "/home/alice/Projects/webapp" });
  // in a pane of the tmux server "lab": its chip names the server
  add("alice", "python", "python -m model_zoo.verify --all", { cpu: 40, rss: 900 * MiB, gpu: 0 }, { pane: { id: "%1", target: "notebook:1.2", server: "lab" }, project: { name: "model-zoo", guessed: false }, cwd: "/home/alice/Projects/model-zoo" });
  add("alice", "uvicorn", "/home/alice/Projects/webapp/backend/.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8080", { cpu: 1.5, rss: 140 * MiB, gpu: 0 }, {
    project: { name: "webapp", guessed: false },
    cwd: "/home/alice/Projects/webapp/backend",
  });
  add("root", "status-page", "/app/status-page serve --addr :8080 --redis redis:6379", { cpu: 2, rss: 60 * MiB, gpu: 0 }, { container: "status-page-web-1" });
  add("root", "redis-server", "redis-server *:6379", { cpu: 0.8, rss: 40 * MiB, gpu: 0 }, { container: "status-page-redis-1" });
  add("jupyter", "jupyterhub", "/usr/bin/python3 /usr/local/bin/jupyterhub -f /srv/jupyterhub/jupyterhub_config.py", { cpu: 1.1, rss: 310 * MiB, gpu: 0 }, { container: "jupyterhub" });
  add("root", "minio", "minio server /data --console-address :9001", { cpu: 2.4, rss: 450 * MiB, gpu: 0 }, { container: "minio" });
  add("postgres", "postgres", "postgres: 16/main: checkpointer", { cpu: 0.3, rss: 220 * MiB, gpu: 0 });
  const filler: Record<string, [string, string][]> = {
    root: [
      ["containerd-shim", "/usr/bin/containerd-shim-runc-v2 -namespace moby -id"],
      ["sshd", "sshd: /usr/sbin/sshd -D [listener] 0 of 10-100 startups"],
      ["systemd-journal", "/lib/systemd/systemd-journald"],
      ["kworker", "[kworker/u130:2-events_unbound]"],
      ["gitea", "/usr/local/bin/gitea web --config /data/gitea/conf/app.ini"],
      ["cron", "/usr/sbin/cron -f"],
      ["chronyd", "/usr/sbin/chronyd -F 1"],
    ],
    alice: [
      ["zsh", "-zsh"],
      ["tmux: server", "tmux new-session -d -s gpu"],
      ["python", "python -m ipykernel_launcher -f /home/alice/.local/share/jupyter/runtime/kernel.json"],
      ["node", "node /home/alice/.vscode-server/bin/out/server-main.js"],
      ["nvim", "nvim src/augment.py"],
      ["htop", "htop"],
    ],
    bob: [
      ["bash", "/bin/bash"],
      ["python3", "python3 /workspace/bob/prepare_nyu.py --workers 8"],
      ["tensorboard", "tensorboard --logdir /workspace/bob/runs --port 6007"],
    ],
    postgres: [["postgres", "postgres: 16/main: autovacuum launcher"], ["postgres", "postgres: 16/main: walwriter"]],
    jupyter: [["python3", "python3 -m jupyterhub.singleuser --port 47213"]],
    "systemd-resolve": [["systemd-resolve", "/lib/systemd/systemd-resolved"]],
  };
  const counts: [string, number][] = [
    ["root", 930],
    ["alice", 214],
    ["bob", 86],
    ["postgres", 12],
    ["jupyter", 27],
    ["systemd-resolve", 1],
  ];
  for (const [user, n] of counts)
    for (let i = 0; i < n; i++) {
      const [name, cmd] = pick(filler[user]!);
      const project = user === "alice" && rnd() < 0.4 ? pick(PROJECTS) : null;
      add(user, name, cmd + (rnd() < 0.3 ? ` ${Math.floor(rnd() * 1e6).toString(16)}` : ""), { cpu: rnd() < 0.08 ? rnd() * 30 : rnd() * 0.6, rss: (rnd() ** 3) * 2 * GiB + 2 * MiB, gpu: 0 }, {
        container: user === "bob" && rnd() < 0.7 ? pick(["bob-cuda", "bob-notebook"]) : user === "jupyter" ? "jupyterhub" : user === "root" && rnd() < 0.05 ? pick(CONTAINERS.filter(([, st]) => st === "running"))[0] : null,
        project: project ? { name: project, guessed: rnd() < 0.5 } : null,
        cwd: user === "alice" && project ? `/home/alice/Projects/${project}` : null,
      });
    }
  return out;
}

const PROCS = makeProcs();

function liveProcs(sort: string, limit: number, user: string | null): { ts: number; interval: number; procs: LiveProc[] } {
  const now = Date.now() / 1000;
  const list: LiveProc[] = PROCS.filter((p) => !user || p.user === user).map(({ base, ...p }) => {
    const j = wave(p.pid, now);
    return {
      ...p,
      cpu: Math.max(0, base.cpu * (0.6 + j * 0.8)),
      rss: Math.round(base.rss * (0.95 + j * 0.1)),
      gpu_mem: base.gpu ? Math.round(base.gpu * (0.9 + j * 0.2)) : 0,
    };
  });
  const key = sort === "rss" ? (p: LiveProc) => p.rss : sort === "gpu" ? (p: LiveProc) => p.gpu_mem ?? 0 : (p: LiveProc) => p.cpu;
  list.sort((a, b) => key(b) - key(a));
  return { ts: Math.floor(now), interval: 2, procs: list.slice(0, limit) };
}

// ---------------------------------------------------------------- swap

const SWAP_TOTAL = 64 * GiB;
/** What the listed processes do not account for (shared and short-lived pages). */
const swapRest = (t: number) => Math.round((0.6 + wave(4242, t) * 0.5) * GiB);

/** The processes that hold swap: some recorded runs (they link to their history) and some filler. */
function swapHolders(t: number): SwapProc[] {
  const recorded = HIST.filter((x) => x.alive).slice(0, 4).map((x, i) => ({
    pid: x.pid, user: x.user, name: x.name, cmdline: x.cmdline, start_time: x.start_time, container: x.container,
    rss: x.rss_max, proc_id: x.id, base: [5.2, 2.1, 0.9, 0.35][i]! * GiB,
  }));
  const filler = PROCS.filter((p) => hash(p.pid) < 0.02 && !p.cmdline.startsWith("[")).slice(0, 40).map(({ base, ...p }) => ({
    pid: p.pid, user: p.user, name: p.name, cmdline: p.cmdline, start_time: p.start_time, container: p.container,
    rss: Math.round(base.rss), proc_id: null, base: hash(p.pid * 7) ** 3 * 300 * MiB + 64 * 1024,
  }));
  return [...recorded, ...filler]
    .map(({ base, ...p }) => ({ ...p, swap: Math.round((base * (0.9 + wave(p.pid, t) * 0.2)) / 4096) * 4096 }))
    .sort((a, b) => b.swap - a.swap);
}

function swapUsed(t: number): number {
  return swapHolders(t).reduce((s, p) => s + p.swap, 0) + swapRest(t);
}

// "Clear RAM cache" in the mock: the first press clears (the page cache drops), the next ones within
// ten minutes are refused as too soon, as the real helper does.
let mockPageCache = 41.3 * GiB;
let mockClearedAt: number | null = null;

export function mockDropCaches(): DropCachesResult {
  const now = Date.now() / 1000;
  const base = { action: "drop-caches" as const, cached_before: null, cached_after: null, retry_after_s: null };
  if (mockClearedAt !== null && now - mockClearedAt < 600) {
    const left = Math.ceil(600 - (now - mockClearedAt));
    return { ...base, result: "too_soon", retry_after_s: left,
      detail: `too soon: the RAM cache was cleared less than a minute ago; it can be cleared again in ${Math.ceil(left / 60)} minutes (at most once every 10 minutes)` };
  }
  const before = Math.round(mockPageCache / 1024) * 1024;
  mockPageCache = 1.2 * GiB;
  mockClearedAt = now;
  const after = Math.round(mockPageCache / 1024) * 1024;
  return { ...base, result: "done", cached_before: before, cached_after: after,
    detail: `RAM cache cleared (${formatBytes(before)} cached before, ${formatBytes(after)} after)` };
}

function mockSwap(): SwapInfo {
  const t = Date.now() / 1000;
  const procs = swapHolders(t);
  const used = procs.reduce((s, p) => s + p.swap, 0) + swapRest(t);
  return { ts: Math.floor(t), total: SWAP_TOTAL, used, free: SWAP_TOTAL - used, cached: 180 * MiB, page_cache: mockPageCache, procs: procs.slice(0, 50), unreadable: 0, limit: 50, scan_ms: 18 };
}

// ---------------------------------------------------------------- history

const HIST: HistProc[] = (() => {
  const out: HistProc[] = [];
  let id = 1;
  const templates: { user: string; name: string; cmd: string; key: string; project: string | null; guessed: boolean; container: string | null; pane: string | null; gpus: number[]; cpu: number; rss: number; gpu: number | null; io: boolean; dur: number }[] = [
    { user: "alice", name: "python", cmd: "python train.py --config configs/vit_b16.yaml --epochs 50", key: "python train.py --config configs/vit_b16.yaml --epochs 50", project: "ml-train", guessed: false, container: null, pane: "gpu:1.1", gpus: [0], cpu: 300, rss: 22 * GiB, gpu: 26 * GiB, io: true, dur: 14 * 3600 },
    { user: "alice", name: "python", cmd: "python eval.py --ckpt runs/exp07/best.pt --split val", key: "python eval.py --ckpt runs/exp07/best.pt --split val", project: "ml-train", guessed: false, container: null, pane: "gpu:3.1", gpus: [1], cpu: 95, rss: 9 * GiB, gpu: 6 * GiB, io: true, dur: 40 * 60 },
    { user: "alice", name: "python", cmd: "python scripts/build_shards.py --dataset flowers-102 --out /scratch/shards --workers 48", key: "python scripts/build_shards.py --dataset flowers-102 --out /scratch/shards --workers 48", project: "ml-train", guessed: false, container: null, pane: "gpu:2.1", gpus: [], cpu: 3600, rss: 31 * GiB, gpu: null, io: true, dur: 5 * 3600 },
    { user: "bob", name: "python3", cmd: "python3 /workspace/bob/train_depth.py --gpus 2,3 --bs 24", key: "python3 /workspace/bob/train_depth.py --gpus 2,3 --bs 24", project: "depth-estimation", guessed: true, container: "bob-cuda", pane: null, gpus: [2, 3], cpu: 240, rss: 17 * GiB, gpu: 14 * GiB, io: false, dur: 30 * 3600 },
    { user: "bob", name: "python3", cmd: "python3 /workspace/bob/prepare_nyu.py --workers 8", key: "python3 /workspace/bob/prepare_nyu.py --workers 8", project: "depth-estimation", guessed: true, container: "bob-notebook", pane: null, gpus: [], cpu: 780, rss: 6 * GiB, gpu: null, io: true, dur: 2 * 3600 },
    { user: "root", name: "status-page", cmd: "/app/status-page serve --addr :8080 --redis redis:6379", key: "/app/status-page serve --addr :8080 --redis redis:6379", project: null, guessed: false, container: "status-page-web-1", pane: null, gpus: [], cpu: 2, rss: 60 * MiB, gpu: null, io: false, dur: 12 * 86400 },
    { user: "root", name: "dockerd", cmd: "/usr/bin/dockerd -H fd://", key: "/usr/bin/dockerd -H fd://", project: null, guessed: false, container: null, pane: null, gpus: [], cpu: 9, rss: 210 * MiB, gpu: null, io: false, dur: 20 * 86400 },
    { user: "alice", name: "node", cmd: "node node_modules/.bin/vite --port 5173", key: "node node_modules/.bin/vite --port 5173", project: "webapp", guessed: false, container: null, pane: "dev:1.2", gpus: [], cpu: 25, rss: 1.1 * GiB, gpu: null, io: true, dur: 3 * 3600 },
    { user: "root", name: "restic", cmd: "restic backup /home /srv/data/photos --repo sftp:backup-host:/srv/restic/demo", key: "restic backup /home /srv/data/photos --repo sftp:backup-host:/srv/restic/demo", project: null, guessed: false, container: null, pane: null, gpus: [], cpu: 140, rss: 900 * MiB, gpu: null, io: true, dur: 90 * 60 },
    { user: "jupyter", name: "python3", cmd: "python3 -m jupyterhub.singleuser --port 47213", key: "python3 -m jupyterhub.singleuser --port 47213", project: null, guessed: false, container: "jupyterhub", pane: null, gpus: [1], cpu: 30, rss: 3 * GiB, gpu: 2 * GiB, io: false, dur: 6 * 3600 },
  ];
  for (const tp of templates) {
    const runs = tp.dur > 86400 ? 2 : 3 + Math.floor(rnd() * 12);
    for (let r = 0; r < runs; r++) {
      const end = T0 - Math.floor(r * (tp.dur * 1.3 + rnd() * 2 * 86400));
      const alive = r === 0 && rnd() < 0.6;
      const start = end - tp.dur * (0.5 + rnd());
      out.push({
        id: id++,
        pid: 2000 + Math.floor(rnd() * 3_000_000),
        user: tp.user,
        name: tp.name,
        cmdline: tp.cmd,
        cmd_key: tp.key,
        start_time: Math.floor(start),
        first_seen: Math.floor(start) + 15,
        last_seen: alive ? T0 : Math.floor(end),
        alive,
        cwd: tp.user === "alice" && tp.project ? `/home/alice/Projects/${tp.project}` : null,
        container: tp.container,
        pane_target: tp.pane,
        project: tp.project,
        project_guessed: tp.guessed,
        gpus: tp.gpus,
        cpu_avg: tp.cpu * (0.6 + rnd() * 0.3),
        cpu_max: tp.cpu * (1 + rnd() * 0.3),
        rss_max: Math.round(tp.rss * (0.8 + rnd() * 0.4)),
        gpu_mem_max: tp.gpu ? Math.round(tp.gpu * (0.8 + rnd() * 0.3)) : tp.gpus.length ? 0 : null,
        io_read: tp.io ? Math.round(rnd() * 400 * GiB) : null,
        io_write: tp.io ? Math.round(rnd() * 40 * GiB) : null,
        samples: Math.floor(tp.dur / 30),
      });
    }
  }
  // Light background noise so search results page.
  for (let i = 0; i < 260; i++) {
    const user = pick(["root", "alice", "alice", "bob", "postgres"]);
    const project = user === "alice" ? pick(PROJECTS) : null;
    const name = pick(["python", "node", "zsh", "make", "go", "rsync", "latexmk", "pytest"]);
    const cmd = `${name} ${pick(["build", "run", "sync", "test", "serve", "-c"])} ${pick(["all", "data/", "src/", "--fast", "-j16"])}`;
    const end = T0 - Math.floor(rnd() * 25 * 86400);
    const dur = 60 + rnd() * 3 * 3600;
    out.push({
      id: id++,
      pid: 2000 + Math.floor(rnd() * 3_000_000),
      user,
      name,
      cmdline: cmd,
      cmd_key: cmd,
      start_time: Math.floor(end - dur),
      first_seen: Math.floor(end - dur),
      last_seen: Math.floor(end),
      alive: false,
      cwd: project ? `/home/alice/Projects/${project}` : null,
      container: user === "bob" ? pick(["bob-cuda", "bob-notebook"]) : null,
      pane_target: null,
      project,
      project_guessed: rnd() < 0.3,
      gpus: [],
      cpu_avg: 10 + rnd() * 90,
      cpu_max: 50 + rnd() * 200,
      rss_max: Math.round(rnd() * 4 * GiB),
      gpu_mem_max: null,
      io_read: user === "alice" ? Math.round(rnd() * 10 * GiB) : null,
      io_write: user === "alice" ? Math.round(rnd() * GiB) : null,
      samples: Math.floor(dur / 30),
    });
  }
  return out;
})();

function overlaps(p: HistProc, a: number, b: number): boolean {
  return p.last_seen >= a && p.first_seen <= b;
}

function histWindow(url: URL, now: number): [number, number] {
  const after = url.searchParams.has("after") ? Number(url.searchParams.get("after")) : -86400;
  const before = url.searchParams.has("before") ? Number(url.searchParams.get("before")) : 0;
  return resolveWindow(after, before, now);
}

function procSeries(p: HistProc, a: number, b: number): Series {
  const lo = Math.max(a, p.first_seen);
  const hi = Math.min(b, p.last_seen);
  const raw = b - a <= 3 * 86400 && a >= T0 - 30 * 86400;
  const step = raw ? 30 : 300;
  const s: Series = { resolution: raw ? 30 : 300, ts: [], cpu: [], rss: [], gpu_mem: [], io_read: [], io_write: [] };
  if (!raw) {
    s.cpu_max = [];
    s.rss_max = [];
  }
  // Keep ≤ ~2000 points in the mock.
  const stride = Math.max(step, Math.ceil((hi - lo) / 2000 / step) * step);
  for (let t = Math.ceil(lo / step) * step; t <= hi; t += stride) {
    const w = wave(p.id, t);
    s.ts.push(t);
    s.cpu.push(p.cpu_avg * (0.5 + w));
    s.rss.push(Math.round(p.rss_max * (0.7 + w * 0.3)));
    s.gpu_mem.push(p.gpu_mem_max == null ? null : Math.round(p.gpu_mem_max * (0.85 + w * 0.15)));
    s.io_read.push(p.io_read == null ? null : w ** 3 * 200 * MiB);
    s.io_write.push(p.io_write == null ? null : w ** 4 * 30 * MiB);
    if (!raw) {
      s.cpu_max!.push(p.cpu_max * (0.8 + w * 0.2));
      s.rss_max!.push(Math.round(p.rss_max * (0.85 + w * 0.15)));
    }
  }
  return s;
}

// ---------------------------------------------------------------- router

export function createSystemMock() {
  const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
  return {
    setCritical(v: boolean) {
      critical = v;
    },
    mutes(p: string, b: Record<string, unknown>): Response | null {
      const r = mutesRoute(p, b);
      return r ? json(r.status, r.body) : null;
    },
    handle(url: URL): Response | null {
      const p = url.pathname;
      const now = Math.floor(Date.now() / 1000);
      if (!p.startsWith("/api/system/")) return null;
      if (p === "/api/system/catalog") return json(200, mockCatalog());
      if (p === "/api/system/alarms") return json(200, mockAlarms());
      if (p === "/api/system/data") {
        const ids = (url.searchParams.get("charts") ?? "").split(",").filter(Boolean);
        const points = Number(url.searchParams.get("points") ?? 300);
        const after = Number(url.searchParams.get("after") ?? -900);
        const before = Number(url.searchParams.get("before") ?? 0);
        if (!ids.length || ids.length > 40) return json(422, { detail: "charts: 1…40 ids" });
        if (!Number.isInteger(points) || points < 1 || points > 600) return json(422, { detail: "points: 1…600" });
        if (ids.some((id) => !ALLOWED.some((re) => re.test(id)))) return json(422, { detail: "chart not allowed" });
        const [a, b] = resolveWindow(after, before, now);
        const charts: Record<string, ChartData> = {};
        const errors: Record<string, string> = {};
        for (const id of ids) {
          const spec = specFor(id);
          if (spec) charts[id] = chartData(id, spec, a, b, points);
          else errors[id] = "chart not found";
        }
        return json(200, { charts, errors });
      }
      if (p === "/api/system/processes") {
        const limit = Math.max(1, Math.min(200, Number(url.searchParams.get("limit") ?? 50)));
        return json(200, liveProcs(url.searchParams.get("sort") ?? "cpu", limit, url.searchParams.get("user") || null));
      }
      if (p === "/api/system/swap") return json(200, mockSwap());
      if (p === "/api/system/history/facets") {
        const [a, b] = histWindow(url, now);
        const inR = HIST.filter((x) => overlaps(x, a, b));
        const uniq = (xs: (string | null)[]) => [...new Set(xs.filter((x): x is string => !!x))].sort();
        return json(200, { users: uniq(inR.map((x) => x.user)), projects: uniq(inR.map((x) => x.project)), containers: uniq(inR.map((x) => x.container)) });
      }
      if (p === "/api/system/history/search") {
        const [a, b] = histWindow(url, now);
        const q = (url.searchParams.get("q") ?? "").toLowerCase();
        const sp = (k: string) => url.searchParams.get(k) || null;
        const gpu = sp("gpu");
        let rows = HIST.filter(
          (x) =>
            overlaps(x, a, b) &&
            (!q || x.cmdline.toLowerCase().includes(q)) &&
            (!sp("user") || x.user === sp("user")) &&
            (!sp("project") || x.project === sp("project")) &&
            (!sp("container") || x.container === sp("container")) &&
            (!gpu || (gpu === "any" ? x.gpus.length > 0 : x.gpus.includes(Number(gpu)))),
        );
        const sort = sp("sort") ?? "cpu";
        const key = sort === "rss" ? (x: HistProc) => x.rss_max : sort === "gpu" ? (x: HistProc) => x.gpu_mem_max ?? -1 : sort === "last" ? (x: HistProc) => x.last_seen : (x: HistProc) => x.cpu_avg;
        rows = [...rows].sort((x, y) => key(y) - key(x));
        const limit = Math.min(200, Number(sp("limit") ?? 50));
        const offset = Number(sp("offset") ?? 0);
        return json(200, { total: rows.length, procs: rows.slice(offset, offset + limit) });
      }
      let m: RegExpExecArray | null;
      if ((m = /^\/api\/system\/history\/proc\/(\d+)$/.exec(p))) {
        const proc = HIST.find((x) => x.id === Number(m![1]));
        if (!proc) return json(404, { detail: "unknown process" });
        const [a, b] = histWindow(url, now);
        return json(200, { proc, series: procSeries(proc, a, b) });
      }
      if (p === "/api/system/history/runs") {
        const key = url.searchParams.get("cmd_key") ?? "";
        const [a, b] = histWindow(url, now);
        const runs = HIST.filter((x) => x.cmd_key === key && overlaps(x, a, b)).sort((x, y) => y.start_time - x.start_time);
        return json(200, { runs: runs.slice(0, Number(url.searchParams.get("limit") ?? 50)) });
      }
      if (p === "/api/system/recorder")
        return json(200, {
          enabled: true,
          db_path: "/home/alice/.local/state/panescope/recorder.sqlite",
          db_bytes: 212 * MiB,
          cap_bytes: 2 * GiB,
          oldest_raw: T0 - 30 * 86400,
          oldest_agg: T0 - 40 * 86400,
          last_sample: now - 12,
          last_duration_ms: 44,
          rows_raw: 4_812_331,
          rows_agg: 391_022,
          procs: HIST.length,
        });
      return json(404, { detail: "Not Found" });
    },
  };
}
