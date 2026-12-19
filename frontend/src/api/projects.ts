// Typed client for the project routes (backend/panescope/routers/projects.py).
import { getJson, putJson } from "./client";
import type { LiveProc } from "./system";
import { addr } from "./address";

export type ProjectKind = "project" | "collection" | "folder";
export type LastCommit = { sha: string; ts: number; author: string; subject: string };
export type GitOk = {
  branch: string | null;
  detached: boolean;
  upstream: string | null;
  ahead: number | null;
  behind: number | null;
  staged: number;
  modified: number;
  untracked: number;
  conflicted: number;
  dirty: boolean;
  last_commit: LastCommit | null;
};
export type GitSummary = GitOk | { error: string };
/** ``server``: set only for a pane on a tmux server other than the default. */
export type PaneLink = { id: string; target: string; kind: string; status: string; cwd: string; server?: string };
export type ContainerLink = { name: string; state: string; status: string; image: string; service: string | null };
export type ProcSummary = { count: number; cpu: number; rss: number; gpu_mem: number | null };
export type OverrideKind = "project" | "collection" | "hidden";
export type ProjectEntry = {
  root: string; // name of its projects root (P19)
  path: string; // relative to that root, e.g. "Teaching/ml101"
  name: string; // last component
  kind: ProjectKind;
  guess: ProjectKind; // what the classifier said
  override: OverrideKind | null;
  hidden: boolean;
  symlink: boolean; // the entry itself is a symlink
  mtime: number; // dir mtime
  markers: string[]; // which markers exist (".git", "README.md", …)
  readme: string | null; // relative path of the README to render
  claude_md: string | null; // relative path of CLAUDE.md (or AGENTS.md)
  git: GitSummary | null; // null when not a repo
  panes: PaneLink[];
  procs: ProcSummary | null; // null = recorder/LiveTop unavailable
  containers: ContainerLink[];
  children?: ProjectEntry[]; // collections only
  no_answer?: string; // the drive (marked as slow) that did not answer: the entry is a name only
};
export type ProjectsList = {
  ts: number;
  root: string; // absolute path of the first root
  roots: { name: string; path: string; no_answer?: string }[]; // P19; the first is the default; no_answer: its drive, no entries
  entries: ProjectEntry[]; // every root's entries
};
export type ProjectDetail = ProjectEntry & {
  commits: LastCommit[]; // ≤ 15
  changes: { path: string; status: string }[]; // ≤ 200
  changes_truncated: boolean;
  top_procs: LiveProc[]; // the System view's type, ≤ 10 by CPU
};

export const projectsApi = {
  list: (hidden = false) => getJson<ProjectsList>(addr(`/api/projects?hidden=${hidden ? 1 : 0}`)),
  detail: (path: string, root?: string | null) =>
    getJson<ProjectDetail>(addr("/api/projects/detail?") + new URLSearchParams(root ? { path, root } : { path }).toString()),
  override: (path: string, kind: OverrideKind | "auto", root?: string | null) =>
    putJson<ProjectsList>(addr("/api/projects/override"), root ? { root, path, kind } : { path, kind }),
};
