// In-browser fake backend for ?mock=1: ~30 panes of mixed kinds/statuses with
// streaming ANSI output and status changes, REST actions, /ws/events and /ws/term.
// Dev/screenshots/perf only; loaded through a dynamic import.
// Several tmux servers: "default" holds the demo; "lab" and "scratch" are small and
// both have a pane %0; "legacy" runs tmux 3.2a and is listed greyed, never watched.
import type { Transport } from "../api/transport";
import type { Instance } from "../api/instance";
import { NAME_RE, type Control, type Pane, type PaneKind, type PaneStatus, type ServerInfo, type Session, type Snapshot } from "../api/types";
import { bytesToB64 } from "../lib/base64";
import { FakeSocket } from "./fakeSocket";
import { createDecisionsMock } from "./decisions";
import { createProjectsMock, projectAt } from "./projects";
import { createStorageMock } from "./storage";
import { createSystemMock, mockDropCaches } from "./system";

const enc = new TextEncoder();
const dec = new TextDecoder();
const HOME = "/home/alice";
const ROOT = `${HOME}/Projects`;
const at = (rel: string) => `${ROOT}/${rel}`;

// Deterministic PRNG (screenshots stay stable-ish).
let seed = 42;
const rnd = () => {
  seed = (seed * 1664525 + 1013904223) >>> 0;
  return seed / 2 ** 32;
};
const pick = <T,>(a: readonly T[]): T => a[Math.floor(rnd() * a.length)]!;

const C = {
  r: "\x1b[0m", b: "\x1b[1m", dim: "\x1b[2m", red: "\x1b[31m", grn: "\x1b[32m", yel: "\x1b[33m", blu: "\x1b[34m",
  mag: "\x1b[35m", cyn: "\x1b[36m", gry: "\x1b[90m", org: "\x1b[38;5;208m", pnk: "\x1b[38;5;211m",
};

type Gen = "shell" | "train" | "server" | "agent" | "watch" | "vim";

type MockPane = Pane & {
  srv: string;
  gen: Gen;
  script: Script;
  history: string;
  tick: number;
  step: number;
  statusSince: number;
  dirty: Set<keyof Pane>;
};

type Win = { id: string; index: number; name: string; panes: MockPane[] };
type Sess = { id: string; name: string; created: number; attached: number; windows: Win[] };

const DEFAULT = "default";
const SERVERS: Omit<ServerInfo, "control">[] = [
  { name: DEFAULT, default: true, running: true, version: "3.8", watchable: true, reason: null },
  { name: "lab", default: false, running: true, version: "3.8", watchable: true, reason: null },
  { name: "legacy", default: false, running: true, version: "3.2a", watchable: false, reason: "tmux 3.2a — not watched, it could crash" },
  { name: "scratch", default: false, running: true, version: "3.8", watchable: true, reason: null },
];
const watchable = (name: string) => SERVERS.some((x) => x.name === name && x.watchable);
/** The key /ws/events uses for a pane: "%N" on the default server, "<server>/%N" elsewhere. */
const keyOf = (srv: string, id: string) => (srv === DEFAULT ? id : `${srv}/${id}`);

let nextPane = 1;
let nextWin = 1;
let nextSess = 1;

// Where filler panes (job-N sessions) sit: every generator only in a project its output is about.
const SHELL_PROJECTS = ["ml-train", "webapp", "status-page", "infra", "teaching/intro-python", "model-zoo", "notes", "survey-paper"];
const AGENT_PROJECTS = ["ml-train", "webapp", "survey-paper"];
const fillerCwd = (g: Gen): string =>
  at(g === "train" ? "ml-train" : g === "server" ? "webapp/backend" : g === "agent" ? pick(AGENT_PROJECTS) : pick(SHELL_PROJECTS));

// `ls` in a shell pane, by cwd (the tree of projects.ts).
const LS: Record<string, string> = {
  "ml-train": "checkpoints/ configs/ data/ docs/ logs/ src/ CLAUDE.md README.md pyproject.toml *run.sh train.py",
  webapp: "backend/ docs/ frontend/ notes/ CLAUDE.md README.md",
  "webapp/backend": "main.py pantry.db",
  "webapp/frontend": "src/ package.json",
  "status-page": "README.md docker-compose.yml main.go",
  infra: "README.md site.yml",
  "teaching/intro-python": "slides/ README.md",
  "model-zoo": "README.md pyproject.toml",
  notes: "2026/ README.md",
  "survey-paper": "sections/ README.md main.tex refs.bib",
};
const relOf = (cwd: string) => (cwd.startsWith(ROOT + "/") ? cwd.slice(ROOT.length + 1) : null);
function ls(p: MockPane): string {
  const names = (LS[relOf(p.cwd) ?? ""] ?? "README.md").split(" ");
  return names.map((n) => (n.endsWith("/") ? `${C.blu}${C.b}${n.slice(0, -1)}${C.r}` : n.startsWith("*") ? `${C.grn}${n.slice(1)}${C.r}` : n)).join("  ") + "\r\n";
}

// `git status -sb`, from the project's git state in projects.ts.
const CHANGES: Record<string, string[]> = {
  "ml-train": ["M. configs/vit_b16.yaml", "A. src/augment.py", "D. notes-old.md", ".M README.md", ".M train.py", "?? configs/vit_b16_mixup.yaml", "?? scripts/"],
  "teaching/intro-python": ["?? slides/week2.md"],
};
function gitStatus(p: MockPane): string {
  const g = relOf(p.cwd) && projectAt(relOf(p.cwd)!)?.git;
  if (!g) return `${C.red}fatal:${C.r} not a git repository (or any of the parent directories): .git\r\n`;
  const ab = [g.ahead ? `ahead ${g.ahead}` : "", g.behind ? `behind ${g.behind}` : ""].filter(Boolean).join(", ");
  let s = g.detached ? `## ${C.red}HEAD (no branch)${C.r}\r\n` : `## ${C.grn}${g.branch}${C.r}${g.upstream ? `...${C.red}${g.upstream}${C.r}` : ""}${ab ? ` [${ab}]` : ""}\r\n`;
  for (const c of CHANGES[p.project?.path.slice(ROOT.length + 1) ?? ""] ?? []) {
    const [x, y] = [c[0] === "." ? " " : c[0]!, c[1] === "." ? " " : c[1]!];
    s += c.startsWith("??") ? `${C.red}??${C.r} ${c.slice(3)}\r\n` : `${C.grn}${x}${C.r}${C.red}${y}${C.r} ${c.slice(3)}\r\n`;
  }
  return s;
}

// What an agent pane is doing, by project (several per project: the n-th agent there gets the n-th).
type Script = { ask: string; steps: string[]; run: string; done: string; busy: string[] };
const read = (f: string, n: number) => `${C.grn}●${C.r} Read ${C.b}${f}${C.r} (${n} lines)`;
function update(f: string, adds: number, removes: number, lines: [number, "+" | "-", string][]): string[] {
  return [
    `${C.grn}●${C.r} Update(${C.b}${f}${C.r})`,
    `  ${C.gry}⎿${C.r}  Updated with ${C.grn}${adds} additions${C.r} and ${C.red}${removes} removals${C.r}`,
    ...lines.map(([n, sign, t]) => `     ${C.gry}${String(n).padStart(3)}${C.r} ${sign === "+" ? C.grn : C.red}${sign}${t}${C.r}`),
  ];
}
const SCRIPTS: Record<string, Script[]> = {
  "ml-train": [
    {
      ask: "add mixup and cutmix to the training loop, off by default",
      steps: [read("train.py", 186), ...update("train.py", 21, 4, [
        [88, "-", "        loss = criterion(model(x), y)"],
        [88, "+", "        x, ya, yb, lam = mixup(x, y, cfg.mixup) if cfg.mixup else (x, y, y, 1.0)"],
        [89, "+", "        out = model(x)"],
        [90, "+", "        loss = lam * criterion(out, ya) + (1 - lam) * criterion(out, yb)"],
      ])],
      run: "pytest tests/test_augment.py -x -q",
      done: "Done. Mixup and CutMix are behind `aug.mixup`; tests pass (9 passed).",
      busy: ["Running tests…", "Reading files…", "Thinking…", "Editing src/augment.py…"],
    },
    {
      ask: "add RandAugment to src/augment.py, behind a config flag",
      steps: [read("src/augment.py", 7), ...update("src/augment.py", 12, 0, [
        [2, "+", "from torchvision.transforms import v2"],
        [10, "+", "def randaugment(n: int = 2, m: int = 9):"],
        [11, "+", "    return v2.RandAugment(num_ops=n, magnitude=m)"],
      ])],
      run: "pytest tests/test_augment.py -x -q",
      done: "Done. RandAugment is behind `aug.randaugment`; tests pass (11 passed).",
      busy: ["Running tests…", "Reading configs/vit_b16.yaml…", "Thinking…", "Editing src/augment.py…"],
    },
  ],
  webapp: [
    {
      ask: "make the shopping list work offline and sync when the phone is back",
      steps: [read("frontend/src/App.tsx", 5), ...update("frontend/src/App.tsx", 9, 1, [
        [4, "-", '  return <ShoppingList household="flat-3b" />;'],
        [4, "+", "  return ("],
        [5, "+", "    <SyncProvider queue={offlineQueue}>"],
        [6, "+", '      <ShoppingList household="flat-3b" />'],
      ])],
      run: "npm test -- sync",
      done: "Done. Edits queue while offline and replay on reconnect; tests pass (14 passed).",
      busy: ["Running tests…", "Reading frontend/src/App.tsx…", "Thinking…", "Editing frontend/src/sync.ts…"],
    },
    {
      ask: "add a quantity stepper to each item, with a test",
      steps: [read("backend/main.py", 8), ...update("backend/main.py", 7, 0, [
        [10, "+", '@app.patch("/api/items/{name}")'],
        [11, "+", "def set_qty(name: str, qty: int) -> dict:"],
        [12, "+", '    return {"name": name, "qty": max(0, qty)}'],
      ])],
      run: "pytest -q backend",
      done: "Done. Each item has − and + buttons; tests pass (6 passed).",
      busy: ["Running tests…", "Reading backend/main.py…", "Thinking…", "Editing frontend/src/App.tsx…"],
    },
  ],
  "survey-paper": [
    {
      ask: "check that every \\cite key in section 3 is in refs.bib",
      steps: [read("sections/contrastive.tex", 214), ...update("refs.bib", 1, 1, [
        [1, "-", "@article{chen2020simlcr,"],
        [1, "+", "@article{chen2020simclr,"],
      ])],
      run: "latexmk -pdf main.tex",
      done: "Done. One key was misspelled; all 58 citations resolve and the PDF builds.",
      busy: ["Building the PDF…", "Reading refs.bib…", "Thinking…", "Editing sections/contrastive.tex…"],
    },
    {
      ask: "shorten the intro to one page, keep the three contributions",
      steps: [read("sections/intro.tex", 96), ...update("sections/intro.tex", 4, 11, [
        [2, "-", "Labelled data is scarce for most image tasks outside the big benchmarks, and"],
        [2, "+", "Labelled data is scarce for most image tasks outside the big benchmarks."],
      ])],
      run: "latexmk -pdf main.tex",
      done: "Done. The intro is 0.9 pages; the contributions list is unchanged.",
      busy: ["Building the PDF…", "Reading sections/intro.tex…", "Thinking…", "Editing sections/intro.tex…"],
    },
  ],
};
const NO_SCRIPT: Script = {
  ask: "what is in this folder?",
  steps: [`${C.grn}●${C.r} Bash(${C.b}ls -la${C.r})`],
  run: "ls -la",
  done: "Done. A few files and no README yet.",
  busy: ["Reading files…", "Thinking…"],
};
const scriptCount = new Map<string, number>();
function scriptFor(project: string | null): Script {
  const list = project ? SCRIPTS[project] : undefined;
  if (!list) return NO_SCRIPT;
  const n = scriptCount.get(project!) ?? 0;
  scriptCount.set(project!, n + 1);
  return list[n % list.length]!;
}

function prompt(p: MockPane): string {
  const cwd = p.cwd.replace(HOME, "~");
  return `${C.grn}${C.b}alice@demo${C.r}:${C.blu}${C.b}${cwd}${C.r}${p.branch ? ` ${C.mag}(${p.branch})${C.r}` : ""}$ `;
}

function makePane(sess: Sess, win: Win, gen: Gen, kind: PaneKind, cwd: string): MockPane {
  const where = relOf(cwd) === null ? null : projectAt(relOf(cwd)!);
  const now = Date.now() / 1000;
  const procName: Record<Gen, string> = { shell: "bash", train: "python", server: "uvicorn", agent: kind, watch: "nvtop", vim: "nvim" };
  const p: MockPane = {
    id: `%${nextPane++}`,
    srv: DEFAULT,
    target: "",
    session: sess.name,
    window_index: win.index,
    pane_index: win.panes.length + 1,
    width: pick([120, 160, 200, 213, 96]),
    height: pick([30, 40, 50, 24]),
    active: win.panes.length === 0,
    title: "demo",
    cwd,
    pane_pid: 10000 + nextPane * 7,
    dead: false,
    proc: {
      pid: 20000 + nextPane * 13,
      name: procName[gen],
      cmdline: gen === "train" ? "python train.py --config configs/vit_b16.yaml --epochs 50" : procName[gen],
      cpu: gen === "train" ? 100 + rnd() * 300 : rnd() * 5,
      rss: (gen === "train" ? 8e9 : gen === "agent" ? 4e8 : 2e7) * (0.5 + rnd()),
      gpu_mem: gen === "train" ? 2e10 * (0.3 + rnd() * 0.7) : null,
    },
    kind,
    status: kind === "shell" ? "idle" : gen === "agent" ? "working" : "running",
    status_detail: null,
    project: where?.project ?? null,
    branch: where?.git?.branch ?? null,
    last_output: now - rnd() * 30,
    gen,
    script: gen === "agent" ? scriptFor(where ? where.project.path.slice(ROOT.length + 1) : null) : NO_SCRIPT,
    history: "",
    tick: 0,
    step: Math.floor(rnd() * 1000),
    statusSince: now - rnd() * 20,
    dirty: new Set(),
  };
  p.target = `${sess.name}:${win.index}.${p.pane_index}`;
  p.history = initialScreen(p);
  return p;
}

function initialScreen(p: MockPane): string {
  switch (p.gen) {
    case "shell":
      return `${prompt(p)}ls\r\n${ls(p)}${prompt(p)}`;
    case "train":
      return `${C.cyn}[2025-03-14 21:00:01]${C.r} Loading dataset Flowers-102 (train=1k, val=1k)\r\n${C.cyn}[2025-03-14 21:00:09]${C.r} Model ViT-B/16, params 86.6M\r\n`;
    case "server":
      return `${C.grn}INFO${C.r}:     Uvicorn running on ${C.b}http://127.0.0.1:8080${C.r} (Press CTRL+C to quit)\r\n`;
    case "agent":
      return agentFrame(p);
    case "watch":
      return watchFrame(p);
    case "vim":
      return vimFrame(p);
  }
}

function agentFrame(p: MockPane): string {
  const name = p.kind === "claude" ? `${C.org}✻ Claude Code${C.r}` : p.kind === "codex" ? `${C.cyn}>_ Codex${C.r}` : `${C.pnk}◆ agy${C.r}`;
  let s = "\x1b[2J\x1b[H";
  s += `${C.gry}╭${"─".repeat(58)}╮${C.r}\r\n`;
  s += `${C.gry}│${C.r} ${name}${" ".repeat(10)}${C.gry}cwd: ${p.cwd.replace(HOME, "~")}${C.r}\r\n`;
  s += `${C.gry}╰${"─".repeat(58)}╯${C.r}\r\n\r\n`;
  s += `${C.b}> ${p.script.ask}${C.r}\r\n\r\n`;
  s += p.script.steps.map((l) => l + "\r\n").join("") + "\r\n";
  if (p.status === "waiting") {
    s += `${C.yel}╭${"─".repeat(58)}╮${C.r}\r\n`;
    s += `${C.yel}│${C.r} ${C.b}Bash command${C.r}\r\n`;
    s += `${C.yel}│${C.r}   ${p.script.run}\r\n`;
    s += `${C.yel}│${C.r} Do you want to proceed?\r\n`;
    s += `${C.yel}│${C.r} ${C.cyn}❯ 1. Yes${C.r}\r\n`;
    s += `${C.yel}│${C.r}   2. Yes, and don't ask again for pytest commands\r\n`;
    s += `${C.yel}│${C.r}   3. No, and tell Claude what to do differently ${C.gry}(esc)${C.r}\r\n`;
    s += `${C.yel}╰${"─".repeat(58)}╯${C.r}`;
  } else if (p.status === "idle") {
    s += `${C.grn}●${C.r} ${p.script.done}\r\n\r\n`;
    s += `${C.gry}╭${"─".repeat(58)}╮${C.r}\r\n${C.gry}│${C.r} > ${C.dim}Try "write a test for…"${C.r}\r\n${C.gry}╰${"─".repeat(58)}╯${C.r}\r\n`;
    s += `  ${C.gry}? for shortcuts${C.r}`;
  } else {
    s += `${C.org}✻${C.r} ${p.script.busy[0]} ${C.gry}(${p.step % 60}s · ↓ 1.2k tokens · esc to interrupt)${C.r}`;
  }
  return s;
}

function watchFrame(p: MockPane): string {
  let s = "\x1b[2J\x1b[H";
  s += `${C.b}Device 0 [NVIDIA L40S]${C.r}  PCIe GEN 4@16x  RX: 1.2 GiB/s  TX: 300 MiB/s\r\n`;
  const util = 40 + Math.floor((Math.sin(p.step / 7) + 1) * 30);
  const bar = (n: number) => `${C.grn}${"|".repeat(Math.floor(n / 3))}${C.r}${" ".repeat(34 - Math.floor(n / 3))}`;
  s += ` GPU ${String(util).padStart(3)}%  [${bar(util)}]\r\n`;
  s += ` MEM  55%  [${bar(55)}] 26.4Gi/48.0Gi\r\n\r\n`;
  s += `${C.b}   PID USER  DEV  TYPE   GPU     GPU MEM   CPU  HOST MEM  Command${C.r}\r\n`;
  s += ` 412233 alice   0  Compute ${String(util).padStart(3)}%  26418MiB  ${C.cyn}287%${C.r}   14.1GiB  python train.py --config configs/vit_b16.yaml\r\n`;
  return s;
}

function vimFrame(p: MockPane): string {
  let s = "\x1b[2J\x1b[H";
  const lines = ["import torch", "", "", "def mixup(x, y, alpha: float = 0.2):", "    lam = torch.distributions.Beta(alpha, alpha).sample().item()", "    idx = torch.randperm(x.size(0), device=x.device)", "    return lam * x + (1 - lam) * x[idx], y, y[idx], lam"];
  lines.forEach((l, i) => {
    const hl = l.replace(/\b(import|from|class|def|return|super)\b/g, `${C.mag}$1${C.r}`).replace(/(\d+)/g, `${C.yel}$1${C.r}`);
    s += `${C.gry}${String(i + 1).padStart(3)}${C.r} ${hl}\r\n`;
  });
  for (let i = lines.length; i < p.height - 2; i++) s += `${C.blu}~${C.r}\r\n`;
  s += `\x1b[7m src/augment.py ${" ".repeat(Math.max(0, p.width - 36))} 7,1  All \x1b[0m`;
  return s;
}

/** Next chunk of output for a pane (or "" for none this tick). */
function produce(p: MockPane): string {
  p.tick++;
  p.step++;
  switch (p.gen) {
    case "train": {
      const epoch = Math.floor(p.step / 40) + 1;
      const pct = (p.step % 40) / 40;
      const w = 30;
      const done = Math.floor(pct * w);
      const loss = (1.2 / Math.sqrt(p.step / 10 + 1)).toFixed(4);
      let s = `\r\x1b[KEpoch ${epoch}/50 ${C.grn}${"█".repeat(done)}${C.gry}${"░".repeat(w - done)}${C.r} ${String(Math.round(pct * 100)).padStart(3)}% ${C.cyn}loss=${loss}${C.r} it/s=${(7 + rnd()).toFixed(2)}`;
      if (p.step % 40 === 39) s += `\r\n${C.yel}val${C.r} epoch ${epoch}: top1=${(0.85 + rnd() * 0.08).toFixed(4)} top5=${(0.95 + rnd() * 0.04).toFixed(4)} ${C.grn}✓ saved best${C.r}\r\n`;
      return s;
    }
    case "server": {
      if (rnd() < 0.6) return "";
      const st = pick([200, 200, 200, 304, 404, 500]);
      const col = st >= 500 ? C.red : st >= 400 ? C.yel : C.grn;
      return `${C.grn}INFO${C.r}:     127.0.0.1:${40000 + Math.floor(rnd() * 9999)} - "${pick(["GET", "POST"])} ${pick(["/api/health", "/api/items", "/api/items/oat%20milk", "/api/lists/flat-3b"])} HTTP/1.1" ${col}${st}${C.r}\r\n`;
    }
    case "agent": {
      if (p.status === "working") {
        const spin = "✻✳✢·✶✽"[p.step % 6];
        return `\r\x1b[K${C.org}${spin}${C.r} ${pick(p.script.busy)} ${C.gry}(${p.step % 300}s · ↓ ${(p.step / 10).toFixed(1)}k tokens · esc to interrupt)${C.r}`;
      }
      return "";
    }
    case "watch":
      return p.tick % 5 === 0 ? watchFrame(p) : "";
    case "shell": {
      if (p.status !== "running" && rnd() < 0.985) return "";
      const cmds: [string, string][] = [
        ["git status -sb", gitStatus(p)],
        ["df -h /srv/data", `Filesystem      Size  Used Avail Use% Mounted on\r\n/dev/sda1        15T   11T  3.1T  ${C.yel}74%${C.r} /srv/data\r\n`],
        ["nvidia-smi --query-gpu=utilization.gpu,memory.used --format=csv", `utilization.gpu [%], memory.used [MiB]\r\n91 %, 27012 MiB\r\n4 %, 6450 MiB\r\n58 %, 15233 MiB\r\n47 %, 11890 MiB\r\n`],
        ["ls", ls(p)],
      ];
      const [c, out] = pick(cmds);
      return `${c}\r\n${out}${prompt(p)}`;
    }
    default:
      return "";
  }
}

/** /api/instance of the mock (P25): demo values; ``degraded`` = a host without
 * Netdata, GPU, docker, VS Code and with tmux 3.2a (P24, P26). */
export function mockInstance(degraded: boolean): Instance {
  const off = (detail: string) => ({ ok: false, detail });
  return {
    name: "workstation", hostname: "demo", user: "alice", home: HOME, version: "mock",
    roots: [{ name: "Projects", path: `${HOME}/Projects` }],
    features: degraded
      ? {
          tmux: { ok: false, version: "3.2a", need: "3.8", bin: "/usr/bin/tmux", active: false, detail: "/usr/bin/tmux is tmux 3.2a; tmux >= 3.8 is required (older control mode can crash the tmux server)" },
          netdata: { ...off("no Netdata at http://127.0.0.1:19999 (ConnectError)"), url: "http://127.0.0.1:19999" },
          gpu: { ...off("NVML not available (no NVIDIA GPU or driver)"), count: 0 },
          docker: off("docker is not installed"),
          vscode: { ...off("VS Code CLI not installed (/home/alice/.local/opt/panescope-code/current missing)"), enabled: true },
          git: { ok: true, version: "2.43.0" },
          bwrap: off("bwrap (bubblewrap) not found"),
          libreoffice: off("LibreOffice (soffice) not found"),
          poppler: off("pdftoppm and pdfinfo (poppler) not found in /usr/local/bin, /usr/bin or /bin"),
          ffmpeg: off("ffmpeg and ffprobe not found in /usr/local/bin, /usr/bin or /bin"),
        }
      : {
          tmux: { ok: true, version: "3.8", need: "3.8", bin: "/usr/local/bin/tmux", active: true, detail: null },
          netdata: { ok: true, url: "http://127.0.0.1:19999", version: "v2.0.0" },
          gpu: { ok: true, count: 4, names: ["NVIDIA L40S"] },
          docker: { ok: true, version: "27.0.0" },
          vscode: { ok: true, enabled: true, commit: "1f0e2d3c4b5a69788796a5b4c3d2e1f00f1e2d3c" },
          git: { ok: true, version: "2.43.0" },
          bwrap: { ok: true, bin: "/usr/bin/bwrap" },
          libreoffice: { ok: true, bin: "/usr/lib/libreoffice/program/soffice", formats: [".doc", ".xls"] },
          poppler: { ok: true, bin: "/usr/bin/pdftoppm" },
          ffmpeg: { ok: true, bin: "/usr/bin/ffmpeg" },
        },
    checked: Math.floor(Date.now() / 1000),
    timezone: "Etc/UTC",
    memory_actions: degraded
      ? { state: "missing", detail: "the helper /usr/local/libexec/panescope-memory is not installed (`panescope memory-helper` prints the root commands)", helper: "/usr/local/libexec/panescope-memory", command: "panescope memory-helper" }
      : { state: "ready", detail: "the helper is installed and sudo allows it to clear the RAM cache", helper: "/usr/local/libexec/panescope-memory", command: "panescope memory-helper" },
  };
}

export function createMockTransport({ panes: target = 30, degraded = false }: { panes?: number; degraded?: boolean } = {}): Transport {
  const sessions: Sess[] = []; // the default server's
  const others: Record<string, Sess[]> = { lab: [], scratch: [] }; // the other watchable servers'
  const counters: Record<string, { pane: number; win: number; sess: number }> = { lab: { pane: 0, win: 0, sess: 0 }, scratch: { pane: 0, win: 0, sess: 0 } };
  const sessionsOf = (srv: string): Sess[] | undefined => (srv === DEFAULT ? sessions : others[srv]);
  let control: Control = "ok";
  let down = false;
  type EvConn = { ws: FakeSocket; subs: Set<string>; pendingOut: Map<string, string>; servers: string[] };
  const eventSockets = new Set<EvConn>();
  const termSockets = new Set<{ ws: FakeSocket; pane: MockPane }>();

  // Each pane: generator, kind, cwd. The named sessions sit where projects.ts links them.
  function addSession(name: string, wins: [string, [Gen, PaneKind, string][]][], attached = 0, srv = DEFAULT): Sess {
    const c = counters[srv];
    const s: Sess = { id: `$${c ? c.sess++ : nextSess++}`, name, created: Date.now() / 1000 - rnd() * 86400 * 3, attached, windows: [] };
    sessionsOf(srv)!.push(s);
    wins.forEach(([wname, panes], i) => {
      const w: Win = { id: `@${c ? c.win++ : nextWin++}`, index: i + 1, name: wname, panes: [] };
      s.windows.push(w);
      for (const [g, k, cwd] of panes) {
        const p = makePane(s, w, g, k, cwd);
        if (c) {
          p.id = `%${c.pane++}`;
          p.srv = srv;
        }
        w.panes.push(p);
      }
    });
    return s;
  }

  addSession("ai", [
    ["ml", [["agent", "claude", at("ml-train")]]],
    ["pantry", [["agent", "claude", at("webapp")], ["shell", "shell", at("webapp")]]],
    ["codex", [["agent", "codex", at("webapp")]]],
    ["paper", [["agent", "agy", at("survey-paper")], ["agent", "claude", at("survey-paper")]]],
  ], 1);
  addSession("gpu", [
    ["mixup", [["train", "other", at("ml-train")], ["watch", "other", at("ml-train")], ["shell", "shell", at("ml-train")]]],
    ["shards", [["shell", "shell", at("ml-train")]]],
    ["eval", [["train", "other", at("ml-train")]]],
  ], 1);
  addSession("dev", [
    ["pantry", [["server", "other", at("webapp/backend")], ["shell", "shell", at("webapp/frontend")]]],
    ["augment", [["vim", "other", at("ml-train")]]],
    ["status", [["shell", "shell", at("status-page")]]],
  ]);
  let extra = 0;
  while (sessions.reduce((n, s) => n + s.windows.reduce((m, w) => m + w.panes.length, 0), 0) < target) {
    extra++;
    const kinds: [Gen, PaneKind][] = [["shell", "shell"], ["agent", pick(["claude", "codex", "agy"] as const)], ["train", "other"], ["server", "other"]];
    const placed = (): [Gen, PaneKind, string] => {
      const [g, k] = pick(kinds);
      return [g, k, fillerCwd(g)];
    };
    addSession(`job-${extra}`, [[`w${extra}`, [placed(), placed()]], ["shell", [["shell", "shell", fillerCwd("shell")]]]]);
  }
  // The other servers: small, and both start at %0 (ids repeat across tmux servers).
  addSession("notebook", [["explore", [["shell", "shell", at("ml-train")], ["shell", "shell", at("model-zoo")]]], ["sync", [["shell", "shell", at("notes")]]]], 0, "lab");
  addSession("tmp", [["build", [["shell", "shell", at("infra")]]]], 0, "scratch");
  // Seed some states.
  const panesOf = (ss: Sess[]) => ss.flatMap((s) => s.windows.flatMap((w) => w.panes));
  const all = () => panesOf(sessions); // the default server's
  const everywhere = () => [...all(), ...Object.values(others).flatMap(panesOf)];
  {
    const ps = all();
    // The states projects.ts shows for the linked panes.
    const byId = (id: string) => ps.find((p) => p.id === id);
    for (const [id, st, detail] of [["%1", "waiting", "permission prompt"], ["%4", "idle", null], ["%5", "idle", null], ["%6", "waiting", "choice menu"]] as const) {
      const p = byId(id);
      if (p) setStatus(p, st, detail);
    }
    const gone = byId("%10"); // gpu:2.1, the shard build that finished
    if (gone) {
      gone.dead = true;
      gone.status = "exited";
      gone.proc = null;
    }
    const odd = byId("%15");
    if (odd) odd.status = "unknown";
  }

  function setStatus(p: MockPane, st: PaneStatus, detail: string | null) {
    p.status = st;
    p.status_detail = detail;
    p.statusSince = Date.now() / 1000;
    p.dirty.add("status");
    p.dirty.add("status_detail");
    if (p.gen === "agent") emit(p, agentFrame(p));
  }

  function findPane(num: string, srv = DEFAULT): MockPane | undefined {
    return panesOf(sessionsOf(srv) ?? []).find((p) => p.id === `%${num}`);
  }

  const serverList = (): ServerInfo[] => SERVERS.map((x) => ({ ...x, control: x.watchable ? control : null }));

  /** The default server's snapshot (as before: no list of servers; panescopeMock.snapshot). */
  function snapshot(srv = DEFAULT): Snapshot {
    const strip = (p: MockPane): Pane => {
      const { gen: _g, history: _h, tick: _t, step: _s, statusSince: _ss, dirty: _d, srv: _v, script: _sc, ...rest } = p;
      return { ...rest } as Pane;
    };
    const ss: Session[] = (sessionsOf(srv) ?? []).map((s) => ({
      id: s.id,
      name: s.name,
      attached: s.attached,
      created: s.created,
      windows: s.windows.map((w, i) => ({
        id: w.id,
        index: w.index,
        name: w.name,
        active: i === 0,
        zoomed: false,
        panes: w.panes.map(strip),
      })),
    }));
    return { ts: Date.now() / 1000, control, sessions: ss };
  }

  /** What the backend sends: the sessions of ``names``, each with its server, and every server found. */
  function snapshotOf(names: string[]): Snapshot {
    return {
      ts: Date.now() / 1000, control, servers: serverList(),
      sessions: names.flatMap((n) => snapshot(n).sessions.map((x) => ({ ...x, server: n }))),
    };
  }

  const pushSnapshot = () => {
    for (const c of eventSockets) c.ws.push(JSON.stringify({ t: "snapshot", ...snapshotOf(c.servers) }));
  };

  function emit(p: MockPane, data: string) {
    if (!data) return;
    p.history += data;
    if (p.history.length > 48000) {
      const cut = p.history.indexOf("\n", p.history.length - 32000);
      p.history = p.history.slice(cut + 1);
    }
    p.last_output = Date.now() / 1000;
    p.dirty.add("last_output");
    const key = keyOf(p.srv, p.id);
    for (const c of eventSockets) if (c.subs.has(key)) c.pendingOut.set(key, (c.pendingOut.get(key) ?? "") + data);
    const bytes = enc.encode(data);
    for (const t of termSockets) if (t.pane === p) t.ws.push(bytes);
  }

  function resetMsg(p: MockPane) {
    // Agent/watch/vim panes redraw from scratch; history from the last clear is enough.
    const i = p.history.lastIndexOf("\x1b[2J");
    const data = i >= 0 ? p.history.slice(i) : p.history;
    return { t: "reset", pane: p.id, server: p.srv, data: bytesToB64(enc.encode(data)), width: p.width, height: p.height };
  }

  // Output producers + coalesced delivery every 100 ms.
  setInterval(() => {
    if (down) return;
    for (const p of everywhere()) if (!p.dead) emit(p, produce(p));
    for (const c of eventSockets) {
      for (const [key, data] of c.pendingOut) {
        const i = key.lastIndexOf("/");
        const [server, pane] = i < 0 ? [DEFAULT, key] : [key.slice(0, i), key.slice(i + 1)];
        c.ws.push(JSON.stringify({ t: "output", pane, server, data: bytesToB64(enc.encode(data)) }));
      }
      c.pendingOut.clear();
    }
  }, 100);

  // Resources + status changes, ≤1 "panes" message per second.
  setInterval(() => {
    if (down) return;
    const now = Date.now() / 1000;
    for (const p of everywhere()) {
      if (p.dead) continue;
      if (p.proc) {
        p.proc = { ...p.proc, cpu: Math.max(0, p.proc.cpu + (rnd() - 0.5) * (p.gen === "train" ? 40 : 3)), rss: Math.max(1e6, p.proc.rss * (0.98 + rnd() * 0.04)) };
        p.dirty.add("proc");
      }
      if (p.gen === "agent" && now - p.statusSince > 8 + rnd() * 25) {
        const next: Record<string, [PaneStatus, string | null]> = {
          working: rnd() < 0.5 ? ["waiting", pick(["permission prompt", "choice menu", "y/n question"])] : ["idle", null],
          waiting: ["working", null],
          idle: ["working", null],
        };
        const n = next[p.status];
        if (n) setStatus(p, n[0], n[1]);
      }
      if (p.gen === "shell" && p.status !== "unknown" && now - p.statusSince > 15 + rnd() * 30) {
        setStatus(p, p.status === "idle" ? "running" : "idle", null);
        if (p.proc) p.proc = { ...p.proc, name: p.status === "running" ? pick(["make", "rsync", "pytest"]) : "bash" };
      }
    }
    const upd = everywhere()
      .filter((p) => p.dirty.size)
      .map((p) => {
        const o: Record<string, unknown> = { id: p.id, server: p.srv };
        for (const k of p.dirty) o[k] = p[k];
        p.dirty.clear();
        return o;
      });
    for (const c of eventSockets) {
      const mine = upd.filter((o) => c.servers.includes(o.server as string));
      if (mine.length) c.ws.push(JSON.stringify({ t: "panes", panes: mine }));
    }
  }, 1000);

  function json(status: number, body: unknown): Response {
    return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
  }
  // ~/Projects/nas-share is a drive marked as slow that does not answer (as in the projects mock)
  const SLOW_DRIVE = `${HOME}/Projects/nas-share`;
  const onSlowDrive = (p: string) => p === SLOW_DRIVE || p.startsWith(SLOW_DRIVE + "/");
  const noAnswer = () => json(503, { detail: "the drive does not answer", why: "no-answer", drive: SLOW_DRIVE });

  const system = createSystemMock();
  const storage = createStorageMock();
  const projects = createProjectsMock();
  const decisions = createDecisionsMock();

  async function handle(method: string, path: string, body: unknown): Promise<Response> {
    await new Promise((r) => setTimeout(r, 60 + rnd() * 80));
    if (down) return new Response("<html>502 Bad Gateway</html>", { status: 502, headers: { "content-type": "text/html" } });
    const url = new URL(path, "http://mock");
    const p = url.pathname;
    let m: RegExpExecArray | null;
    const b = (body ?? {}) as Record<string, unknown>;
    // ?server= on the sessions routes: a listed, watchable server, else 404 without repeating it.
    const srv = url.searchParams.get("server") ?? DEFAULT;
    const tmuxRoute = p === "/api/sessions" || p.startsWith("/api/sessions/") || p.startsWith("/api/panes/") || p.startsWith("/api/windows/");
    if (tmuxRoute && !degraded && (!watchable(srv) || !sessionsOf(srv))) return json(404, { detail: "unknown tmux server" });
    const sessions = sessionsOf(srv) ?? [];
    const nameErr = (n: unknown) =>
      typeof n !== "string" || !NAME_RE.test(n) ? json(422, { detail: "invalid name" }) : n.startsWith("panescope-") ? json(403, { detail: "names starting with panescope- are reserved" }) : sessions.some((s) => s.name === n) ? json(409, { detail: `session ${n} exists` }) : null;

    if (method === "GET" && p === "/api/instance") return json(200, mockInstance(degraded));
    if (degraded && ["/api/system/catalog", "/api/system/data", "/api/system/alarms"].includes(p))
      return json(503, { detail: "netdata unreachable" });
    if (degraded && (p === "/api/sessions" || p.startsWith("/api/panes/") || p.startsWith("/api/windows/"))) {
      const t = mockInstance(true).features.tmux;
      return json(503, { detail: { code: "tmux_unsupported", message: t.detail, version: t.version, need: t.need, bin: t.bin } });
    }
    if (method === "GET" && p.startsWith("/api/system/")) {
      const r = system.handle(url);
      if (r) return r;
    }
    if (method === "POST" && p === "/api/system/memory/drop-caches") {
      return degraded ? json(200, { action: "drop-caches", result: "missing", detail: "the helper is not installed", cached_before: null, cached_after: null, retry_after_s: null }) : json(200, mockDropCaches());
    }
    if (method === "POST" && p.startsWith("/api/system/alarms/")) {
      const r = system.mutes(p, b);
      if (r) return r;
    }
    if (p.startsWith("/api/storage/")) {
      const r = storage.handle(method, url, b);
      if (r) return r;
    }
    if (p === "/api/projects" || p.startsWith("/api/projects/") || p.startsWith("/api/files/")) {
      const r = projects.handle(method, url, b);
      if (r) return r;
    }
    if (p === "/api/decisions" || p.startsWith("/api/decisions/")) {
      const r = decisions.handle(method, url, b);
      if (r) return r;
    }
    if (method === "GET" && p === "/api/code/status")
      return json(200, { running: true, since: Math.floor(Date.now() / 1000) - 600, connections: 0, idle_s: 1500, folders: ["/home/alice/Projects/webapp"], rss: 1.8e9, commit: "1f0e2d3c4b5a69788796a5b4c3d2e1f00f1e2d3c", idle_stop_s: 7200 });
    if (method === "POST" && p === "/api/code/stop") return json(200, { stopped: true });
    if (method === "GET" && p === "/api/health") return json(200, { ok: true, host: "demo", uptime_s: 1234.5, version: "mock" });
    if (method === "GET" && p === "/api/whoami") return json(200, { email: "mock@example.com", via: "google", mode: "proxy" });
    if (method === "GET" && p === "/api/sessions") return json(200, snapshotOf([srv]));
    if (method === "GET" && p === "/api/sessions/dirs") {
      // the new-session dialog's folders: a small invented tree under the home folder
      const tree: Record<string, string[]> = { "": ["Projects", "data", "notes"], "/Projects": ["api", "nas-share", "notebooks", "webapp"], "/Projects/webapp": ["src", "tests"] };
      const t = url.searchParams.get("path") ?? "";
      const cut = t.lastIndexOf("/") + 1;
      const [base, start] = [t.slice(0, cut), t.slice(cut)];
      const key = base.replace(/^~/, HOME).replace(/\/+$/, "");
      if (onSlowDrive(key)) return noAnswer();
      const names = key === HOME || key.startsWith(HOME + "/") ? tree[key.slice(HOME.length)] ?? [] : [];
      return json(200, { dirs: names.filter((n) => n.startsWith(start)).map((n) => base + n) });
    }
    if (method === "GET" && (m = /^\/api\/panes\/(\d+)\/capture$/.exec(p))) {
      const pane = findPane(m[1]!, srv);
      if (!pane) return json(404, { detail: "unknown pane" });
      return json(200, { pane: pane.id, data: pane.history, width: pane.width, height: pane.height, cursor: { x: 0, y: 0 } });
    }
    if (method === "POST" && (m = /^\/api\/panes\/(\d+)\/keys$/.exec(p))) {
      const pane = findPane(m[1]!, srv);
      if (!pane) return json(404, { detail: "unknown pane" });
      if (typeof b.text === "string") {
        emit(pane, b.text + (b.enter ? `\r\n${C.gry}(mock) received ${b.text.length} chars${C.r}\r\n` : ""));
      } else if (Array.isArray(b.keys)) {
        const k = String(b.keys[0]);
        if (pane.status === "waiting" && ["y", "1", "2", "Enter", "n", "3", "Escape"].includes(k)) setStatus(pane, k === "n" || k === "3" || k === "Escape" ? "idle" : "working", null);
        else emit(pane, `${C.gry}[${k}]${C.r}`);
      } else return json(422, { detail: "text or keys required" });
      return json(200, { ok: true });
    }
    if (method === "POST" && p === "/api/sessions") {
      const e = nameErr(b.name);
      if (e) return e;
      if (typeof b.cwd !== "string" || !(b.cwd === HOME || b.cwd.startsWith(HOME + "/"))) return json(422, { detail: [{ loc: ["body", "cwd"], msg: "must be under /home/alice" }] });
      if (onSlowDrive(b.cwd)) return noAnswer();
      const preset = String(b.preset ?? "shell");
      const kind = (preset === "shell" ? "shell" : preset) as PaneKind;
      const s = addSession(String(b.name), [[preset, [[preset === "shell" ? "shell" : "agent", kind, b.cwd]]]], 0, srv);
      for (const pane of s.windows[0]!.panes) if (preset !== "shell") setStatus(pane, "idle", null);
      pushSnapshot();
      return json(201, { session: { ...snapshot(srv).sessions.find((x) => x.id === s.id), server: srv }, pane: s.windows[0]!.panes[0]!.id });
    }
    if (method === "PATCH" && (m = /^\/api\/sessions\/(\d+)$/.exec(p))) {
      const s = sessions.find((x) => x.id === `$${m![1]}`);
      if (!s) return json(404, { detail: "unknown session" });
      const e = nameErr(b.name);
      if (e) return e;
      s.name = String(b.name);
      for (const w of s.windows) for (const pane of w.panes) {
        pane.session = s.name;
        pane.target = `${s.name}:${w.index}.${pane.pane_index}`;
      }
      pushSnapshot();
      return json(200, { ok: true });
    }
    if (method === "PATCH" && (m = /^\/api\/windows\/(\d+)$/.exec(p))) {
      const w = sessions.flatMap((s) => s.windows).find((x) => x.id === `@${m![1]}`);
      if (!w) return json(404, { detail: "unknown window" });
      if (typeof b.name !== "string" || !NAME_RE.test(b.name)) return json(422, { detail: "invalid name" });
      w.name = b.name;
      pushSnapshot();
      return json(200, { ok: true });
    }
    if (method === "DELETE" && (m = /^\/api\/(sessions|windows|panes)\/(\d+)$/.exec(p))) {
      const [, what, n] = m;
      if (what === "sessions") {
        const i = sessions.findIndex((s) => s.id === `$${n}`);
        if (i < 0) return json(404, { detail: "unknown session" });
        sessions.splice(i, 1);
      } else {
        let found = false;
        for (const s of sessions) {
          if (what === "windows") {
            const i = s.windows.findIndex((w) => w.id === `@${n}`);
            if (i >= 0) {
              s.windows.splice(i, 1);
              found = true;
            }
          } else
            for (const w of s.windows) {
              const i = w.panes.findIndex((x) => x.id === `%${n}`);
              if (i >= 0) {
                w.panes.splice(i, 1);
                found = true;
              }
            }
          s.windows = s.windows.filter((w) => w.panes.length);
        }
        for (let i = sessions.length - 1; i >= 0; i--) if (!sessions[i]!.windows.length) sessions.splice(i, 1);
        if (!found) return json(404, { detail: "not found" });
      }
      for (const t of [...termSockets]) if (!everywhere().includes(t.pane)) {
        t.ws.push(JSON.stringify({ t: "exit", reason: "pane gone" }));
        t.ws.serverClose(1000);
      }
      pushSnapshot();
      return json(200, { ok: true });
    }
    return json(404, { detail: "Not Found" });
  }

  function eventsSocket(): FakeSocket {
    const ws = new FakeSocket();
    const conn: EvConn = { ws, subs: new Set<string>(), pendingOut: new Map<string, string>(), servers: [DEFAULT] };
    setTimeout(() => {
      if (down) return ws.serverClose(1006);
      eventSockets.add(conn);
      ws.open();
      ws.push(JSON.stringify({ t: "snapshot", ...snapshotOf(conn.servers) }));
    }, 120);
    ws.onServerClose = () => eventSockets.delete(conn);
    const paneOf = (key: string): MockPane | undefined => {
      const i = key.indexOf("/");
      const [srv, id] = i < 0 ? [DEFAULT, key] : [key.slice(0, i), key.slice(i + 1)];
      if (srv !== DEFAULT && !conn.servers.includes(srv)) return undefined; // as the backend: only servers it looks at
      return panesOf(sessionsOf(srv) ?? []).find((p) => p.id === id);
    };
    ws.onClientSend = (d) => {
      if (typeof d !== "string") return;
      const msg = JSON.parse(d) as { t: string; panes?: string[]; names?: string[] | "all" };
      if (msg.t === "servers") {
        const want = msg.names === "all" ? SERVERS.map((x) => x.name) : Array.isArray(msg.names) ? msg.names : [];
        conn.servers = SERVERS.map((x) => x.name).filter((n) => want.includes(n) && watchable(n));
        for (const k of [...conn.subs]) if (!paneOf(k)) conn.subs.delete(k);
        setTimeout(() => ws.push(JSON.stringify({ t: "snapshot", ...snapshotOf(conn.servers) })), 40);
        return;
      }
      if (msg.t !== "subscribe" || !Array.isArray(msg.panes)) return;
      const next = new Set(msg.panes.filter((k) => paneOf(k)));
      for (const id of next)
        if (!conn.subs.has(id)) {
          const pane = paneOf(id);
          if (pane) setTimeout(() => ws.push(JSON.stringify(resetMsg(pane))), 30);
        }
      for (const id of conn.subs) if (!next.has(id)) conn.pendingOut.delete(id);
      conn.subs = next;
    };
    return ws;
  }

  function termSocket(path: string): FakeSocket {
    const ws = new FakeSocket();
    const m = /^\/ws\/term\/(\d+)/.exec(path);
    const srv = new URL(path, "http://mock").searchParams.get("server") ?? DEFAULT;
    const pane = m && watchable(srv) ? findPane(m[1]!, srv) : undefined;
    setTimeout(() => {
      if (down) return ws.serverClose(1006);
      if (!pane) {
        ws.open();
        return ws.serverClose(4404, "unknown pane");
      }
      if (termSockets.size >= 8) {
        ws.open();
        return ws.serverClose(4403, "limit");
      }
      const entry = { ws, pane };
      termSockets.add(entry);
      ws.onServerClose = () => termSockets.delete(entry);
      ws.open();
      ws.push(JSON.stringify({ t: "ready", session: "panescope-0123456789ab", pane: pane.id }));
      const i = pane.history.lastIndexOf("\x1b[2J");
      ws.push(enc.encode("\x1b[2J\x1b[H" + (i >= 0 ? pane.history.slice(i) : pane.history)));
    }, 150);
    ws.onClientSend = (d) => {
      if (!pane || typeof d === "string") return; // resize frames ignored
      const s = dec.decode(d);
      if (pane.gen === "shell") {
        const out = s.replace(/\r/g, `\r\n${C.gry}(mock shell)${C.r}\r\n${prompt(pane)}`).replace(/\x7f/g, "\b \b");
        emit(pane, out);
      } else emit(pane, s.replace(/\r/g, "\r\n"));
    };
    return ws;
  }

  // Console helpers for screenshots / state checks.
  (window as unknown as { panescopeMock: unknown }).panescopeMock = {
    setDown(v: boolean) {
      down = v;
      if (v) for (const c of [...eventSockets]) c.ws.serverClose(1006);
    },
    setCritical(v: boolean) {
      system.setCritical(v);
    },
    touchFile(rel: string) {
      return projects.touch(rel);
    },
    setControl(c: Control) {
      control = c;
      for (const conn of eventSockets) for (const server of conn.servers) conn.ws.push(JSON.stringify({ t: "control", state: c, server }));
    },
    snapshot,
  };

  return {
    mock: true,
    async fetch(path, init) {
      const body = init?.body ? JSON.parse(String(init.body)) : undefined;
      return handle((init?.method ?? "GET").toUpperCase(), path, body);
    },
    async upload(path, body, onProgress) {
      await new Promise((r) => setTimeout(r, 80));
      if (down) return new Response("<html>502 Bad Gateway</html>", { status: 502, headers: { "content-type": "text/html" } });
      return projects.upload(path, body, onProgress);
    },
    fileUrl: (path) => projects.fileUrl(path),
    socket(path) {
      if (path.startsWith("/ws/events")) return eventsSocket();
      if (path.startsWith("/ws/term/")) return termSocket(path);
      const ws = new FakeSocket();
      setTimeout(() => ws.serverClose(1006), 10);
      return ws;
    },
  };
}
