// Fake projects and files backend for ?mock=1:
// projects (a collection, a hidden entry, dirty / detached / timed-out repos,
// panes, processes, containers, a symlinked entry) and an in-memory file tree
// (text, markdown with images + relative links + a javascript: link, CRLF,
// binary, too large, symlinks inside/outside/broken, .git internals). The file
// webapp/notes/conflict-demo.md changes "on disk" right after every load, so a
// save always gets 409 (conflict dialog). Uploads report progress over ~1.5 s.
import type { Entry, FileVersion, TextFile } from "../api/files";
import type { GitOk, GitSummary, OverrideKind, PaneLink, ProjectDetail, ProjectEntry, ProjectKind, ProjectsList } from "../api/projects";
import type { LiveProc } from "../api/system";
import { languageOf, nameError, relError } from "../views/files/filesModel";

const ROOT = "/home/alice/Projects";
const T0 = Math.floor(Date.now() / 1000);
const H = 3600;
const D = 86400;
const MiB = 1024 * 1024;
const TEXT_MAX = 2 * MiB;

type FNode =
  | { type: "dir"; mtime: number }
  | { type: "file"; mtime: number; content?: string; bin?: number; big?: number; img?: string; mode?: string }
  | { type: "symlink"; mtime: number; target: string; to: string | null; outside?: boolean };

// ------------------------------------------------------------------ images

function pngDataUrl(): string {
  try {
    const c = document.createElement("canvas");
    c.width = 320;
    c.height = 180;
    const g = c.getContext("2d");
    if (!g) return "";
    g.fillStyle = "#0f172a";
    g.fillRect(0, 0, 320, 180);
    g.strokeStyle = "#334155";
    for (let x = 0; x <= 320; x += 40) g.strokeRect(x, 0, 0, 180);
    g.lineWidth = 3;
    const curve = (color: string, k: number, off: number) => {
      g.strokeStyle = color;
      g.beginPath();
      for (let x = 0; x <= 300; x += 5) {
        const y = 165 - off - 130 * Math.exp(-x / k) + 4 * Math.sin(x / 7);
        if (x === 0) g.moveTo(10 + x, y);
        else g.lineTo(10 + x, y);
      }
      g.stroke();
    };
    curve("#38bdf8", 70, 0);
    curve("#f59e0b", 110, 12);
    g.fillStyle = "#e2e8f0";
    g.font = "13px sans-serif";
    g.fillText("train / val loss", 200, 24);
    return c.toDataURL("image/png");
  } catch {
    return "";
  }
}

const ARCH_SVG = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 420 120" width="420" height="120" font-family="sans-serif" font-size="13">
<rect width="420" height="120" fill="#f8fafc"/>
<g fill="#e0f2fe" stroke="#0284c7"><rect x="10" y="40" width="90" height="40" rx="6"/><rect x="165" y="40" width="90" height="40" rx="6"/><rect x="320" y="40" width="90" height="40" rx="6"/></g>
<g fill="#0c4a6e" text-anchor="middle"><text x="55" y="65">images</text><text x="210" y="65">ViT-B/16</text><text x="365" y="65">101 classes</text></g>
<g stroke="#64748b" stroke-width="2" marker-end="url(#a)"><line x1="100" y1="60" x2="160" y2="60"/><line x1="255" y1="60" x2="315" y2="60"/></g>
<defs><marker id="a" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto"><path d="M0 0L10 5L0 10z" fill="#64748b"/></marker></defs>
</svg>`;

// ------------------------------------------------------------------ the tree

const README_FT = `# ml-train

Fine-tuning vision backbones for image classification on **Flowers-102** and **CIFAR-100**.

![Pipeline](docs/arch.svg)

## Results

| backbone | Flowers-102 top-1 | CIFAR-100 top-1 |
|:--|--:|--:|
| ViT-B/16 | 0.912 | 0.874 |
| ConvNeXt-T | 0.897 | 0.861 |

![Loss curve](docs/loss.png)

## Usage

\`\`\`bash
python train.py --config configs/vit_b16.yaml --epochs 50
\`\`\`

- Config: [configs/vit_b16.yaml](configs/vit_b16.yaml)
- Agent notes: [CLAUDE.md](./CLAUDE.md)
- Data lives on a linked disk: [data/](data/)
- Paper: <https://arxiv.org/abs/2010.11929>
- Badge (external, not loaded): ![build](https://img.shields.io/badge/build-passing-green)
- Suspicious link (rendered as text): [click me](javascript:alert(1))
- Raw HTML is shown as text: <img src=x onerror=alert(1)>
- Outside the root (text): [passwd](../../../etc/passwd)
`;

const CLAUDE_FT = `# CLAUDE.md — ml-train

- Keep \`configs/*.yaml\` the single source of hyperparameters; no flags hard-coded in \`train.py\`.
- Log every run to TensorBoard under \`runs/\`; keep only \`best.pt\` and \`last.pt\` per run.
- Run tests with \`pytest -q\` before committing.
- See the [README](README.md) for results.
`;

const TRAIN_PY = `"""Fine-tune a ViT on Flowers-102."""
import argparse
from pathlib import Path

import torch
from torch.utils.data import DataLoader

from data.loader import ImageFolderDataset


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", type=Path, required=True)
    ap.add_argument("--epochs", type=int, default=50)
    args = ap.parse_args()
    ds = ImageFolderDataset(args.config)
    dl = DataLoader(ds, batch_size=64, num_workers=8, shuffle=True)
    model = torch.hub.load("facebookresearch/deit", "deit_base_patch16_224", pretrained=True)
    opt = torch.optim.AdamW(model.parameters(), lr=3e-5, weight_decay=0.05)
    for epoch in range(args.epochs):
        for x, y in dl:
            loss = torch.nn.functional.cross_entropy(model(x.cuda()), y.cuda())
            opt.zero_grad()
            loss.backward()
            opt.step()
        print(f"epoch {epoch}: loss={loss.item():.4f}")


if __name__ == "__main__":
    main()
`;

const YAML = `model: vit_b16
data:
  root: data/images
  labels: data/labels.parquet
  image_size: 224
train:
  epochs: 50
  batch_size: 64
  lr: 3.0e-5   # AdamW
  amp: true
`;

const AUGMENT_PY = `import torch


def mixup(x, y, alpha: float = 0.2):
    lam = torch.distributions.Beta(alpha, alpha).sample().item()
    idx = torch.randperm(x.size(0), device=x.device)
    return lam * x + (1 - lam) * x[idx], y, y[idx], lam
`;

const CONFLICT_MD = `# Conflict demo

Open this file, press **Edit**, change something and **Save**: the mock
changes the file "on disk" right after every load, so the save gets a 409
and the conflict dialog opens (Reload / Show diff / Overwrite anyway).
`;

// A folder on a drive marked as slow that does not answer, and a second projects root on another such
// drive: the backend gives their names only and answers 503 for anything under them.
const NO_ANSWER_DIR = "nas-share";
const NO_ANSWER_DRIVE = `${ROOT}/${NO_ANSWER_DIR}`;
const SHARED_ROOT = { name: "Shared", path: "/mnt/nas/projects", no_answer: "/mnt/nas" };
const noAnswer = (drive: string) => json(503, { detail: "the drive does not answer", why: "no-answer", drive });

const tree = new Map<string, FNode>();
const dir = (rel: string, age = 2 * D) => tree.set(rel, { type: "dir", mtime: T0 - age });
const file = (rel: string, content: string, age = 3 * H) => tree.set(rel, { type: "file", mtime: T0 - age, content });
const bin = (rel: string, size: number, age = D) => tree.set(rel, { type: "file", mtime: T0 - age, bin: size });
const big = (rel: string, size: number, age = H) => tree.set(rel, { type: "file", mtime: T0 - age, big: size });
const link = (rel: string, target: string, to: string | null, outside = false) => tree.set(rel, { type: "symlink", mtime: T0 - 5 * D, target, to, outside });

function buildTree() {
  dir("", H);
  // ml-train — dirty repo, panes, a training run.
  dir("ml-train", 20 * 60);
  file("ml-train/README.md", README_FT, 2 * H);
  file("ml-train/CLAUDE.md", CLAUDE_FT, 3 * D);
  file("ml-train/train.py", TRAIN_PY, 40 * 60);
  file("ml-train/pyproject.toml", `[project]\nname = "ml-train"\nversion = "0.3.0"\nrequires-python = ">=3.10"\ndependencies = ["torch>=2.3", "timm", "pyyaml"]\n\n[tool.pytest.ini_options]\naddopts = "-q"\n`, 9 * D);
  file("ml-train/run.sh", `#!/usr/bin/env bash\nset -euo pipefail\n# Train every backbone in turn.\nfor cfg in configs/*.yaml; do\n  echo "== $cfg"\n  python train.py --config "$cfg" --epochs "\${EPOCHS:-50}"\ndone\n`, 4 * D);
  file("ml-train/.env", "CUDA_VISIBLE_DEVICES=0\nOMP_NUM_THREADS=8\n", 30 * D);
  dir("ml-train/configs", 40 * 60);
  file("ml-train/configs/vit_b16.yaml", YAML, 40 * 60);
  file("ml-train/configs/convnext_t.yaml", YAML.replace("vit_b16", "convnext_t"), 6 * D);
  dir("ml-train/src", 40 * 60);
  file("ml-train/src/augment.py", AUGMENT_PY, 40 * 60);
  dir("ml-train/docs", 3 * D);
  tree.set("ml-train/docs/arch.svg", { type: "file", mtime: T0 - 3 * D, content: ARCH_SVG, img: "data:image/svg+xml;charset=utf-8," + encodeURIComponent(ARCH_SVG) });
  tree.set("ml-train/docs/loss.png", { type: "file", mtime: T0 - 3 * D, bin: 14_211, img: pngDataUrl() });
  dir("ml-train/checkpoints", 2 * H);
  bin("ml-train/checkpoints/best.pt", 343 * MiB, 2 * H);
  bin("ml-train/checkpoints/last.pt", 343 * MiB, 20 * 60);
  dir("ml-train/logs", 5 * 60);
  big("ml-train/logs/train.log", 3.4 * MiB, 60);
  file("ml-train/logs/eval.txt", "epoch 49  top1=0.9118  top5=0.9842\n", 5 * 60);
  dir("ml-train/.git", 20 * 60);
  file("ml-train/.git/HEAD", "ref: refs/heads/exp/mixup-cutmix\n", 20 * 60);
  file("ml-train/.git/config", "[core]\n\trepositoryformatversion = 0\n\tbare = false\n[remote \"origin\"]\n\turl = git@git.example.org:alice/ml-train.git\n", 30 * D);
  link("ml-train/data", "/srv/data/datasets/flowers-102", "dir", true);
  dir("ml-train/data/images", 12 * D);
  file("ml-train/data/meta.json", '{"images": 101000, "classes": 101, "split": "official"}\n', 12 * D);
  bin("ml-train/data/labels.parquet", 18 * MiB, 12 * D);
  link("ml-train/latest.pt", "checkpoints/last.pt", "file");
  link("ml-train/old-results", "../results-2025", "missing");
  // webapp — Pantry, a shopping list app: clean repo, the 409 demo, CRLF.
  dir("webapp", 10 * 60);
  file("webapp/README.md", `# webapp\n\nPantry: a shared shopping list and pantry tracker for the flat. FastAPI, React, SQLite.\n\nSee [docs/plan.md](docs/plan.md) and the [conflict demo](notes/conflict-demo.md).\n`, D);
  file("webapp/CLAUDE.md", `# webapp\n\n- API models live in \`backend/app/models.py\`; the TS types in \`frontend/src/api.ts\` follow them.\n- \`pytest\` and \`npm test\` pass before every commit.\n`, 2 * D);
  dir("webapp/notes", H);
  file("webapp/notes/conflict-demo.md", CONFLICT_MD, H);
  file("webapp/notes/windows.txt", "Saved on Windows.\r\nEvery line ends in CRLF.\r\nEditing keeps it that way.\r\n", 9 * D);
  dir("webapp/docs", D);
  file("webapp/docs/plan.md", "# Plan\n\n**Milestone 2: lists work offline and sync when the phone is back.**\n\nBack to the [README](../README.md).\n", D);
  dir("webapp/frontend", 10 * 60);
  file("webapp/frontend/package.json", `{\n  "name": "pantry-frontend",\n  "private": true,\n  "scripts": { "dev": "vite", "build": "vite build", "test": "vitest run" }\n}\n`, 3 * D);
  dir("webapp/frontend/src", 10 * 60);
  file("webapp/frontend/src/App.tsx", `import { ShoppingList } from "./ShoppingList";\n\nexport function App() {\n  return <ShoppingList household="flat-3b" />;\n}\n`, 10 * 60);
  file("webapp/frontend/src/index.css", "@tailwind base;\n\nbody {\n  margin: 0;\n}\n", 4 * D);
  dir("webapp/backend", 2 * H);
  file("webapp/backend/main.py", `from fastapi import FastAPI\n\napp = FastAPI(title="pantry")\n\n\n@app.get("/api/items")\ndef items() -> list[dict]:\n    return [{"name": "oat milk", "qty": 2}]\n`, 2 * H);
  bin("webapp/backend/pantry.db", 21 * MiB, 20 * 60);
  // status-page — behind upstream, a compose stack with two running containers and one exited.
  dir("status-page", 3 * D);
  file("status-page/README.md", "# status-page\n\nUptime checks for the lab's services, served as one static page. Go and Redis, run with docker compose.\n", 8 * D);
  file("status-page/docker-compose.yml", "services:\n  web:\n    image: status-page-web:latest\n    ports: [\"127.0.0.1:8081:8080\"]\n  worker:\n    image: status-page-web:latest\n    command: [\"/app/status-page\", \"check\", \"--once\"]\n  redis:\n    image: redis:7-alpine\n", 20 * D);
  file("status-page/main.go", 'package main\n\nimport "log"\n\nfunc main() {\n\tlog.Fatal(run())\n}\n', 5 * D);
  // teaching — a collection.
  dir("teaching", 6 * D);
  dir("teaching/intro-python", 4 * D);
  file("teaching/intro-python/README.md", "# Intro to Python\n\nWeek 1: variables, loops and lists. [Slides](slides/week1.md)\n", 4 * D);
  dir("teaching/intro-python/slides", 4 * D);
  file("teaching/intro-python/slides/week1.md", "# Week 1\n\n- names and values\n- for and while\n- lists\n", 4 * D);
  dir("teaching/dl-lab", 18 * D);
  file("teaching/dl-lab/README.md", "# Deep learning lab\n\nLab sheets: backprop by hand, a CNN from scratch, transfer learning.\n", 18 * D);
  dir("teaching/tutorial-kit", 35 * D);
  file("teaching/tutorial-kit/README.md", "# tutorial-kit\n\nA Jupyter template every lab sheet starts from.\n", 35 * D);
  dir("teaching/archive-2024", 320 * D);
  file("teaching/archive-2024/readme.txt", "Last year's material, kept for reference.\n", 320 * D);
  // Others.
  dir("model-zoo", 11 * D);
  file("model-zoo/README.md", "# model-zoo\n\nPretrained weights shared by the projects, with a small loader: `from model_zoo import load`.\n", 11 * D);
  file("model-zoo/pyproject.toml", '[project]\nname = "model-zoo"\nversion = "0.1.4"\ndependencies = ["torch", "safetensors"]\n', 11 * D);
  dir("notes", 5 * H);
  file("notes/README.md", "# notes\n\nWeekly notes, one file per week.\n", 30 * D);
  dir("notes/2026", 5 * H);
  file("notes/2026/w46.md", "# Week 46\n\n- mixup run: +0.6 top-1 on Flowers-102\n- status-page: retry checks twice\n", 5 * H);
  dir("infra", 21 * D);
  file("infra/README.md", "# infra\n\nAnsible playbooks for the lab machines: users, CUDA drivers, docker, nightly restic backups to backup-host.\n", 21 * D);
  file("infra/site.yml", "- hosts: lab\n  roles: [users, cuda, docker, restic]\n", 21 * D);
  dir("survey-paper", 9 * H);
  file("survey-paper/README.md", "# survey-paper\n\nA survey of self-supervised pretraining for small image datasets. LaTeX, built with latexmk.\n", 9 * D);
  file("survey-paper/main.tex", "\\documentclass{article}\n\\title{Pretraining for Small Image Datasets: A Survey}\n\\begin{document}\n\\maketitle\n\\input{sections/intro}\n\\input{sections/contrastive}\n\\bibliography{refs}\n\\end{document}\n", 9 * H);
  dir("survey-paper/sections", 9 * H);
  file("survey-paper/sections/intro.tex", "\\section{Introduction}\nLabelled data is scarce for most image tasks outside the big benchmarks.\n", 9 * H);
  file("survey-paper/sections/contrastive.tex", "\\section{Contrastive methods}\nSimCLR~\\cite{chen2020simclr} pulls two views of one image together.\n", 9 * H);
  file("survey-paper/refs.bib", "@article{chen2020simclr,\n  title = {A Simple Framework for Contrastive Learning of Visual Representations},\n  year = {2020}\n}\n", 9 * H);
  dir("photo-archive", 14 * D);
  file("photo-archive/README.md", "# photo-archive\n\nFamily photos under git-annex; the originals live on /srv/data/photos.\n", 60 * D);
  dir("old-site", 400 * D);
  // nas-share: a network share mounted here and marked as slow; it does not answer (only its name is known)
  dir(NO_ANSWER_DIR, 0);
  file("old-site/_config.yml", "title: Alice's notebook\ntheme: minima\n", 400 * D);
  link("datasets", "/srv/data/datasets", "dir", true);
  dir("datasets/coco-2017", 90 * D);
  dir("datasets/flowers-102", 12 * D);
  dir("datasets/imagenet-1k", 200 * D);
  dir("datasets/librispeech", 150 * D);
  dir(".vscode", 2 * D);
  file(".vscode/settings.json", '{\n  "editor.formatOnSave": true\n}\n', 2 * D);
}

// ------------------------------------------------------------------ helpers

function version(s: string): string {
  let h1 = 0x811c9dc5;
  let h2 = 0x01000193;
  for (let i = 0; i < s.length; i++) {
    const c = s.charCodeAt(i);
    h1 = Math.imul(h1 ^ c, 16777619);
    h2 = Math.imul(h2 ^ c, 2246822519);
  }
  const hex = (n: number) => (n >>> 0).toString(16).padStart(8, "0");
  return (hex(h1) + hex(h2) + hex(h1 ^ h2) + hex(Math.imul(h1, h2))).slice(0, 32);
}

const enc = new TextEncoder();
const byteLen = (s: string) => enc.encode(s).length;

function sizeOf(n: FNode): number | null {
  if (n.type === "dir") return null;
  if (n.type === "symlink") return n.target.length;
  return n.content !== undefined ? byteLen(n.content) : n.bin ?? n.big ?? 0;
}

const parent = (rel: string) => (rel.includes("/") ? rel.slice(0, rel.lastIndexOf("/")) : "");
const base = (rel: string) => rel.slice(rel.lastIndexOf("/") + 1);
const join = (a: string, b: string) => (a ? `${a}/${b}` : b);

/** Follow a symlink at `rel` (targets of the mock are stored as the pointed-to node kinds). */
function resolved(rel: string): FNode | null {
  const n = tree.get(rel);
  if (!n) return null;
  if (n.type !== "symlink") return n;
  if (n.to === "dir") return { type: "dir", mtime: n.mtime };
  if (n.to === "file") {
    const t = tree.get(join(parent(rel), n.target));
    return t ?? null;
  }
  return null;
}
const isDirAt = (rel: string) => resolved(rel)?.type === "dir";

function entryOf(rel: string): Entry {
  const n = tree.get(rel)!;
  const name = base(rel);
  if (rel === NO_ANSWER_DIR) return { name, type: "dir", size: null, mtime: null, mode: "", hidden: false, no_answer: NO_ANSWER_DRIVE };
  const e: Entry = { name, type: n.type, size: sizeOf(n), mtime: n.mtime, mode: n.type === "dir" ? "rwxr-xr-x" : "rw-r--r--", hidden: name.startsWith(".") };
  if (n.type === "symlink") {
    e.target = n.target;
    e.target_type = n.to === "dir" ? "dir" : n.to === "file" ? "file" : "missing";
    e.outside = !!n.outside;
  }
  return e;
}

function children(rel: string): string[] {
  const pre = rel ? rel + "/" : "";
  const out: string[] = [];
  for (const k of tree.keys()) if (k !== rel && k.startsWith(pre) && !k.slice(pre.length).includes("/") && k !== "") out.push(k);
  return out;
}

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

const verOf = (n: Extract<FNode, { type: "file" }>): FileVersion => ({ version: version(n.content ?? String(n.bin ?? n.big)), size: sizeOf(n) ?? 0, mtime: n.mtime });

// ------------------------------------------------------------------ projects

type Spec = {
  path: string;
  git?: Partial<GitOk> | { error: string } | null;
  panes?: PaneLink[];
  procs?: { count: number; cpu: number; rss: number; gpu_mem: number | null } | null;
  containers?: ProjectEntry["containers"];
  guess?: ProjectKind;
  markers?: string[];
};

const pane = (n: number, target: string, kind: string, status: string, rel: string): PaneLink => ({ id: `%${n}`, target, kind, status, cwd: `${ROOT}/${rel}` });

const git = (g: Partial<GitOk>): GitOk => ({
  branch: "main", detached: false, upstream: "origin/main", ahead: 0, behind: 0, staged: 0, modified: 0, untracked: 0, conflicted: 0, dirty: false,
  last_commit: { sha: "4f1c2a9e0b7d3c5a8e6f1b2c3d4e5f6a7b8c9d0e", ts: T0 - 5 * H, author: "Alice Example", subject: "Tweak config" }, ...g,
});

const SPECS: Spec[] = [
  {
    path: "ml-train",
    git: { branch: "exp/mixup-cutmix", upstream: "origin/exp/mixup-cutmix", ahead: 2, behind: 0, modified: 2, untracked: 2, staged: 3, dirty: true, last_commit: { sha: "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678", ts: T0 - 40 * 60, author: "Alice Example", subject: "Mixup and CutMix behind a config flag" } },
    panes: [
      pane(7, "gpu:1.1", "other", "running", "ml-train"), pane(1, "ai:1.1", "claude", "waiting", "ml-train"), pane(11, "gpu:3.1", "other", "running", "ml-train"),
      pane(8, "gpu:1.2", "other", "running", "ml-train"), pane(9, "gpu:1.3", "shell", "idle", "ml-train"), pane(10, "gpu:2.1", "shell", "exited", "ml-train"),
      pane(14, "dev:2.1", "other", "running", "ml-train"),
    ],
    procs: { count: 10, cpu: 328.4, rss: 28.2 * 1024 ** 3, gpu_mem: 32.1 * 1024 ** 3 },
    markers: [".git", "README.md", "CLAUDE.md", "pyproject.toml"],
  },
  {
    path: "webapp",
    git: { last_commit: { sha: "a64fed6b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f", ts: T0 - 2 * H, author: "Alice Example", subject: "Plan: offline lists (milestone 2)" } },
    panes: [
      pane(2, "ai:2.1", "claude", "working", "webapp"), pane(4, "ai:3.1", "codex", "idle", "webapp"), pane(13, "dev:1.2", "shell", "idle", "webapp/frontend"),
      pane(3, "ai:2.2", "shell", "idle", "webapp"), pane(12, "dev:1.1", "other", "running", "webapp/backend"),
    ],
    procs: { count: 4, cpu: 6.2, rss: 0.9 * 1024 ** 3, gpu_mem: null },
    markers: [".git", "README.md", "CLAUDE.md"],
  },
  {
    path: "status-page",
    git: { behind: 3, last_commit: { sha: "77aa88bb99cc00dd11ee22ff33aa44bb55cc66dd", ts: T0 - 3 * D, author: "Bob Example", subject: "Retry checks twice before going red" } },
    panes: [pane(15, "dev:3.1", "shell", "unknown", "status-page")],
    procs: { count: 2, cpu: 2.8, rss: 0.1 * 1024 ** 3, gpu_mem: null },
    containers: [
      { name: "status-page-web-1", state: "running", status: "Up 12 days", image: "status-page-web:latest", service: "web" },
      { name: "status-page-redis-1", state: "running", status: "Up 12 days", image: "redis:7-alpine", service: "redis" },
      { name: "status-page-worker-1", state: "exited", status: "Exited (0) 9 minutes ago", image: "status-page-web:latest", service: "worker" },
    ],
    markers: [".git", "README.md", "docker-compose.yml"],
  },
  { path: "teaching", guess: "collection", git: null, procs: { count: 0, cpu: 0, rss: 0, gpu_mem: null } },
  { path: "teaching/intro-python", git: { upstream: null, ahead: null, behind: null, untracked: 1, dirty: true, last_commit: { sha: "0badc0de", ts: T0 - 4 * D, author: "Alice Example", subject: "Week 1 slides" } }, markers: [".git", "README.md"] },
  { path: "teaching/dl-lab", git: null, markers: ["README.md"] },
  { path: "teaching/tutorial-kit", git: { last_commit: { sha: "5eed5eed5eed5eed5eed5eed5eed5eed5eed5eed", ts: T0 - 35 * D, author: "Bob Example", subject: "Pin jupyterlab 4.2" } }, markers: [".git", "README.md"] },
  { path: "teaching/archive-2024", git: null, guess: "folder", markers: [] },
  // a pane on the tmux server "lab": the link names that server
  { path: "model-zoo", git: { last_commit: { sha: "9d8c7b6a5f4e3d2c1b0a9f8e7d6c5b4a3f2e1d0c", ts: T0 - 11 * D, author: "Alice Example", subject: "Add ConvNeXt-T weights" } }, panes: [{ ...pane(1, "notebook:1.2", "shell", "idle", "model-zoo"), server: "lab" }], markers: [".git", "README.md", "pyproject.toml"] },
  { path: "notes", git: { ahead: 1, last_commit: { sha: "e1e2e3e4e5e6e7e8e9e0f1f2f3f4f5f6f7f8f9f0", ts: T0 - 5 * H, author: "Alice Example", subject: "Week 46" } }, markers: [".git", "README.md"] },
  { path: "infra", git: { detached: true, branch: null, upstream: null, ahead: null, behind: null, last_commit: { sha: "c0ffee1234567890abcdef", ts: T0 - 21 * D, author: "Bob Example", subject: "Release v2.3.0" } }, markers: [".git", "README.md"] },
  { path: "survey-paper", git: { branch: "draft", upstream: "origin/draft", ahead: 3, last_commit: { sha: "d1a2f3e4d5c6b7a8d9e0f1a2b3c4d5e6f7a8b9c0", ts: T0 - 9 * H, author: "Alice Example", subject: "Section 3: contrastive methods" } }, panes: [pane(5, "ai:4.1", "agy", "idle", "survey-paper"), pane(6, "ai:4.2", "claude", "waiting", "survey-paper")], markers: [".git", "README.md"] },
  { path: "photo-archive", git: { error: "timeout" }, markers: [".git", "README.md"] },
  { path: "datasets", git: null, guess: "folder", markers: [] },
  { path: "old-site", git: null, guess: "folder", markers: [] },
  { path: NO_ANSWER_DIR, git: null, guess: "folder", markers: [] },
];

const overrides = new Map<string, OverrideKind>([["old-site", "hidden"]]);

function procsFor(s: Spec): ProjectEntry["procs"] {
  return s.procs === undefined ? { count: 0, cpu: 0, rss: 0, gpu_mem: null } : s.procs;
}

function entryFor(s: Spec): ProjectEntry {
  const ov = overrides.get(s.path) ?? null;
  const guess = s.guess ?? "project";
  const kind: ProjectKind = ov === "project" || ov === "collection" ? ov : guess;
  const has = (f: string) => tree.has(join(s.path, f));
  const g: GitSummary | null = s.git === null || s.git === undefined ? null : "error" in s.git ? (s.git as { error: string }) : git(s.git as Partial<GitOk>);
  const e: ProjectEntry = {
    root: "Projects",
    path: s.path,
    name: base(s.path),
    kind,
    guess,
    override: ov,
    hidden: ov === "hidden",
    symlink: tree.get(s.path)?.type === "symlink",
    mtime: tree.get(s.path)?.mtime ?? T0,
    markers: s.markers ?? [],
    readme: has("README.md") ? join(s.path, "README.md") : null,
    claude_md: has("CLAUDE.md") ? join(s.path, "CLAUDE.md") : null,
    git: g,
    panes: s.panes ?? [],
    procs: procsFor(s),
    containers: s.containers ?? [],
  };
  if (s.path === NO_ANSWER_DIR) Object.assign(e, { mtime: 0, symlink: false, no_answer: NO_ANSWER_DRIVE });
  if (kind === "collection") {
    e.children = children(s.path)
      .filter((c) => isDirAt(c) && !base(c).startsWith("."))
      .map((c) => SPECS.find((x) => x.path === c) ?? { path: c, git: null, guess: "folder" as ProjectKind })
      .map((c) => {
        const ch = entryFor(c);
        return ch.kind === "collection" ? { ...ch, kind: ch.guess === "collection" ? "folder" : ch.guess } : ch;
      })
      .filter((c) => c.override !== "hidden");
  }
  return e;
}

function list(hidden: boolean): ProjectsList {
  const entries = SPECS.filter((s) => !s.path.includes("/") && tree.has(s.path))
    .map(entryFor)
    .filter((e) => hidden || !e.hidden);
  return { ts: Date.now() / 1000, root: ROOT, roots: [{ name: "Projects", path: ROOT }, SHARED_ROOT], entries };
}

function detail(rel: string): ProjectDetail | null {
  const s = SPECS.find((x) => x.path === rel) ?? (tree.has(rel) && isDirAt(rel) && list(true).entries.some((e) => e.path === rel || e.children?.some((c) => c.path === rel)) ? { path: rel, git: null, guess: "folder" as ProjectKind } : null);
  if (!s) return null;
  const e = entryFor(s);
  const subjects = ["Mixup and CutMix behind a config flag", "Fix the eval batch size", "Read images from tar shards", "Add a ConvNeXt-T config", "Per-class accuracy in the eval log", "Bump timm", "Fixed seeds for the splits", "README: results table", "Mixed precision", "Split the data module", "Val-only eval script", "Cosine schedule with warmup", "Cleanup", "First training script", "Initial commit"];
  const commits = gitOkLocal(e.git)
    ? subjects.map((subject, i) => ({ sha: version(subject + i).slice(0, 40).padEnd(40, "0"), ts: (e.git as GitOk).last_commit!.ts - i * 7 * H - i * i * 600, author: i % 4 === 3 ? "Bob Example" : "Alice Example", subject }))
    : [];
  const changes =
    gitOkLocal(e.git) && e.git.dirty
      ? rel === "ml-train"
        ? [
            { path: "train.py", status: ".M" },
            { path: "configs/vit_b16.yaml", status: "M." },
            { path: "README.md", status: ".M" },
            { path: "src/augment.py", status: "A." },
            { path: "notes-old.md", status: "D." },
            { path: "scripts/", status: "??" },
            { path: "configs/vit_b16_mixup.yaml", status: "??" },
          ]
        : [{ path: "slides/week2.md", status: "??" }]
      : [];
  const top: LiveProc[] =
    rel === "ml-train"
      ? [
          { pid: 412233, user: "alice", name: "python", cmdline: "python train.py --config configs/vit_b16.yaml --epochs 50 --data /srv/data/datasets/flowers-102", cpu: 287.1, rss: 14.1 * 1024 ** 3, gpu_mem: 25.8 * 1024 ** 3, gpus: [0], start_time: T0 - 3 * H, container: null, pane: { id: "%7", target: "gpu:1.1" }, project: { name: "ml-train", guessed: false }, cwd: `${ROOT}/ml-train` },
          ...Array.from({ length: 6 }, (_, i) => ({ pid: 412240 + i, user: "alice", name: "pt_data_worker", cmdline: `python train.py (DataLoader worker ${i})`, cpu: 4.2 - i * 0.4, rss: 0.6 * 1024 ** 3, gpu_mem: null, gpus: [], start_time: T0 - 3 * H, container: null, pane: null, project: { name: "ml-train", guessed: false }, cwd: `${ROOT}/ml-train` })),
          { pid: 413870, user: "alice", name: "python", cmdline: "python eval.py --ckpt runs/exp07/best.pt --split val", cpu: 22.6, rss: 9.2 * 1024 ** 3, gpu_mem: 6.3 * 1024 ** 3, gpus: [1], start_time: T0 - 40 * 60, container: null, pane: { id: "%11", target: "gpu:3.1" }, project: { name: "ml-train", guessed: false }, cwd: `${ROOT}/ml-train` },
          { pid: 398812, user: "alice", name: "claude", cmdline: "claude", cpu: 1.4, rss: 0.4 * 1024 ** 3, gpu_mem: null, gpus: [], start_time: T0 - 6 * H, container: null, pane: { id: "%1", target: "ai:1.1" }, project: { name: "ml-train", guessed: false }, cwd: `${ROOT}/ml-train` },
          { pid: 377001, user: "alice", name: "tensorboard", cmdline: "tensorboard --logdir runs --port 6006", cpu: 0.8, rss: 0.9 * 1024 ** 3, gpu_mem: null, gpus: [], start_time: T0 - 2 * D, container: null, pane: null, project: { name: "ml-train", guessed: true }, cwd: `${ROOT}/ml-train` },
        ]
      : rel === "webapp"
        ? [
            { pid: 2201, user: "alice", name: "uvicorn", cmdline: "uvicorn app.main:app --host 127.0.0.1 --port 8080", cpu: 2.1, rss: 0.21 * 1024 ** 3, gpu_mem: null, gpus: [], start_time: T0 - 2 * D, container: null, pane: { id: "%12", target: "dev:1.1" }, project: { name: "webapp", guessed: false }, cwd: `${ROOT}/webapp/backend` },
            { pid: 2290, user: "alice", name: "node", cmdline: "node node_modules/.bin/vite --port 5173", cpu: 1.7, rss: 0.33 * 1024 ** 3, gpu_mem: null, gpus: [], start_time: T0 - H, container: null, pane: { id: "%13", target: "dev:1.2" }, project: { name: "webapp", guessed: false }, cwd: `${ROOT}/webapp/frontend` },
          ]
        : [];
  return { ...e, commits, changes, changes_truncated: false, top_procs: top };
}

/** The project a pane whose cwd is `${ROOT}/${rel}` belongs to, with its git state, from SPECS
 * (the deepest project entry above it; collections and plain folders are not projects).
 * The session mock places its panes with this, so both views agree. */
export function projectAt(rel: string): { project: { name: string; path: string }; git: GitOk | null } | null {
  const s = SPECS.filter((x) => (rel === x.path || rel.startsWith(x.path + "/")) && (x.guess ?? "project") === "project")
    .sort((a, b) => b.path.length - a.path.length)[0];
  if (!s) return null;
  const g = s.git && !("error" in s.git) ? git(s.git as Partial<GitOk>) : null;
  return { project: { name: base(s.path), path: `${ROOT}/${s.path}` }, git: g };
}

/** The pane links of every project entry (the mock's test checks them against the sessions). */
export function paneLinks(): { path: string; panes: PaneLink[] }[] {
  return SPECS.filter((s) => s.panes?.length).map((s) => ({ path: s.path, panes: s.panes! }));
}

function gitOkLocal(g: GitSummary | null): g is GitOk {
  return !!g && !("error" in g);
}

// ------------------------------------------------------------------ the handler

export function createProjectsMock() {
  buildTree();
  let blobUrls = new Map<string, string>();

  const bad = (rel: string | null) => (rel === null ? "path required" : relError(rel));
  const gitWrite = (rel: string) => rel.split("/").includes(".git");

  function text(rel: string): Response {
    const n = tree.get(rel);
    if (!n) return json(404, { detail: "not found" });
    const r = resolved(rel);
    if (!r) return json(404, { detail: "broken symlink" });
    if (r.type === "dir") return json(422, { detail: "is a directory" });
    if (r.type !== "file") return json(415, { detail: "not a regular file" });
    if (r.big !== undefined || (r.bin ?? 0) > TEXT_MAX) return json(413, { detail: `larger than ${TEXT_MAX} bytes` });
    if (r.content === undefined || r.img?.startsWith("data:image/png")) return json(415, { detail: "binary file" });
    const out: TextFile = { ...verOf(r), path: rel, content: r.content, real: n.type === "symlink" ? `${ROOT}/${join(parent(rel), n.target)}` : null, writable: !gitWrite(rel), language: languageOf(base(rel)) };
    // The 409 demo: an "agent" rewrites the file right after every load.
    if (rel === "webapp/notes/conflict-demo.md")
      setTimeout(() => {
        r.content = (r.content ?? "") + `\n<!-- edited on disk by an agent at ${new Date().toLocaleTimeString()} -->\n`;
        r.mtime = Date.now() / 1000;
      }, 50);
    return json(200, out);
  }

  function save(b: Record<string, unknown>): Response {
    const rel = typeof b.path === "string" ? b.path : null;
    const e = bad(rel);
    if (e || !rel) return json(422, { detail: e });
    if (gitWrite(rel)) return json(403, { detail: "git internals are read-only" });
    if (typeof b.content !== "string") return json(422, { detail: "content required" });
    if (byteLen(b.content) > TEXT_MAX) return json(413, { detail: `larger than ${TEXT_MAX} bytes` });
    if (!isDirAt(parent(rel))) return json(404, { detail: "parent folder missing" });
    const n = tree.get(rel);
    const target = n?.type === "symlink" ? join(parent(rel), n.target) : rel;
    const cur = tree.get(target);
    if (cur && cur.type !== "file") return json(422, { detail: "not a regular file" });
    const curV = cur && cur.type === "file" ? verOf(cur) : null;
    if (!b.force) {
      if (b.base === null && curV) return json(409, { detail: "changed", current: curV });
      if (b.base !== null && (!curV || curV.version !== b.base)) return json(409, { detail: "changed", current: curV });
    }
    const node: FNode = { type: "file", mtime: Date.now() / 1000, content: b.content };
    tree.set(target, node);
    return json(200, verOf(node));
  }

  return {
    handle(method: string, url: URL, b: Record<string, unknown>): Response | null {
      const p = url.pathname;
      const sp = (k: string) => url.searchParams.get(k);
      if (method === "GET" && p === "/api/projects") return json(200, list(sp("hidden") === "1"));
      if (method === "GET" && p === "/api/projects/detail") {
        const d = detail(sp("path") ?? "");
        return d ? json(200, d) : json(404, { detail: "not a project entry" });
      }
      if (method === "PUT" && p === "/api/projects/override") {
        const rel = String(b.path ?? "");
        const kind = String(b.kind ?? "");
        if (!SPECS.some((s) => s.path === rel) && !tree.has(rel)) return json(404, { detail: "unknown entry" });
        if (rel.includes("/") && kind === "collection") return json(422, { detail: "collections do not nest" });
        if (kind === "auto") overrides.delete(rel);
        else if (kind === "project" || kind === "collection" || kind === "hidden") overrides.set(rel, kind);
        else return json(422, { detail: "bad kind" });
        if (!SPECS.some((s) => s.path === rel)) SPECS.push({ path: rel, git: null, guess: "folder" });
        return json(200, list(false));
      }
      if (!p.startsWith("/api/files/")) return null;
      const rel = sp("path");
      if (sp("root") === SHARED_ROOT.name) return noAnswer(SHARED_ROOT.no_answer);
      const on = (r: unknown) => typeof r === "string" && (r === NO_ANSWER_DIR || r.startsWith(NO_ANSWER_DIR + "/"));
      if ([rel, sp("dir"), b.path, b.from, b.to].some(on)) return noAnswer(NO_ANSWER_DRIVE);
      if (method === "GET" && p === "/api/files/list") {
        const e = bad(rel);
        if (e) return json(422, { detail: e });
        if (!tree.has(rel!)) return json(404, { detail: "not found" });
        if (!isDirAt(rel!)) return json(422, { detail: "not a directory" });
        const n = tree.get(rel!)!;
        return json(200, { path: rel, real: n.type === "symlink" ? n.target : null, entries: children(rel!).map(entryOf), truncated: false });
      }
      if (method === "GET" && p === "/api/files/stat") {
        const e = bad(rel);
        if (e) return json(422, { detail: e });
        return tree.has(rel!) ? json(200, { ...entryOf(rel!), path: rel }) : json(404, { detail: "not found" });
      }
      if (method === "GET" && p === "/api/files/text") {
        const e = bad(rel);
        return e ? json(422, { detail: e }) : text(rel!);
      }
      if (method === "PUT" && p === "/api/files/text") return save(b);
      if (method === "POST" && p === "/api/files/mkdir") {
        const r = String(b.path ?? "");
        const e = relError(r) ?? nameError(base(r));
        if (e) return json(422, { detail: e });
        if (gitWrite(r)) return json(403, { detail: "git internals are read-only" });
        if (!isDirAt(parent(r))) return json(404, { detail: "parent folder missing" });
        if (tree.has(r)) return json(409, { detail: "exists" });
        dir(r, 0);
        return json(201, { path: r });
      }
      if (method === "POST" && p === "/api/files/rename") {
        const from = String(b.from ?? "");
        const to = String(b.to ?? "");
        const e = relError(from) ?? relError(to) ?? (from === "" || to === "" ? "the root cannot be renamed" : null);
        if (e) return json(422, { detail: e });
        if (!tree.has(from)) return json(404, { detail: "not found" });
        if (tree.has(to)) return json(409, { detail: "target exists" });
        if (!isDirAt(parent(to))) return json(404, { detail: "target folder missing" });
        for (const k of [...tree.keys()])
          if (k === from || k.startsWith(from + "/")) {
            tree.set(to + k.slice(from.length), tree.get(k)!);
            tree.delete(k);
          }
        return json(200, { path: to });
      }
      if (method === "POST" && p === "/api/files/delete") {
        const r = String(b.path ?? "");
        const e = relError(r);
        if (e) return json(422, { detail: e });
        if (r === "") return json(403, { detail: "the root cannot be deleted" });
        if (b.confirm !== base(r)) return json(422, { detail: "confirm must equal the last path component" });
        if (!tree.has(r)) return json(404, { detail: "not found" });
        let n = 0;
        const isLink = tree.get(r)!.type === "symlink";
        for (const k of [...tree.keys()])
          if (k === r || (!isLink && k.startsWith(r + "/"))) {
            tree.delete(k);
            n++;
          }
        return json(200, { deleted: r, entries: n });
      }
      return json(404, { detail: "Not Found" });
    },

    /** XHR stand-in: progress over ~1.5 s, then the D54 rules. */
    upload(path: string, body: Blob, onProgress: (sent: number, total: number) => void): Promise<Response> {
      const url = new URL(path, "http://mock");
      const d = url.searchParams.get("dir") ?? "";
      const name = url.searchParams.get("name") ?? "";
      const rel = join(d, name);
      return new Promise((resolve) => {
        const e = relError(d) ?? nameError(name);
        if (e) return resolve(json(422, { detail: e }));
        if (!isDirAt(d)) return resolve(json(404, { detail: "folder missing" }));
        if (tree.has(rel) && url.searchParams.get("overwrite") !== "1") return resolve(json(409, { detail: "exists" }));
        if (tree.get(rel)?.type === "dir") return resolve(json(409, { detail: "a folder has that name" }));
        let step = 0;
        const t = setInterval(async () => {
          step++;
          onProgress(Math.min(body.size, Math.round((body.size * step) / 10)), body.size);
          if (step < 10) return;
          clearInterval(t);
          const small = body.size <= 256 * 1024;
          const txt = small ? await body.text() : "";
          const node: FNode = small && !txt.includes("\u0000") ? { type: "file", mtime: Date.now() / 1000, content: txt } : { type: "file", mtime: Date.now() / 1000, bin: body.size };
          tree.set(rel, node);
          resolve(json(201, { ...verOf(node), path: rel }));
        }, 150);
      });
    },

    /** <img>/<a download> URLs for /api/files/raw|download: data or blob URLs from memory. */
    fileUrl(path: string): string {
      const url = new URL(path, "http://mock");
      const rel = url.searchParams.get("path") ?? "";
      const n = resolved(rel);
      if (!n || n.type !== "file") return "data:,missing";
      if (url.pathname === "/api/files/raw") return n.img ?? "data:,not-an-image";
      const key = `${rel}|${n.mtime}`;
      let u = blobUrls.get(key);
      if (!u) {
        u = URL.createObjectURL(new Blob([n.content ?? `(mock) ${n.bin ?? n.big} bytes of binary data`], { type: "application/octet-stream" }));
        if (blobUrls.size > 50) blobUrls = new Map();
        blobUrls.set(key, u);
      }
      return u;
    },

    /** Console helper: change a file "on disk" (panescopeMock.touchFile("webapp/README.md")). */
    touch(rel: string): boolean {
      const n = tree.get(rel);
      if (!n || n.type !== "file" || n.content === undefined) return false;
      n.content += `\n(changed on disk at ${new Date().toLocaleTimeString()})\n`;
      n.mtime = Date.now() / 1000;
      return true;
    },
  };
}
