// Pure helpers for the Projects view (D57–D59, D62): sorting, filtering, git
// status text, pane links, the row menu's override choices.
import type { GitOk, GitSummary, OverrideKind, PaneLink, ProjectEntry, ProjectsList } from "../../api/projects";
import { rootParam, urlRoot } from "../../lib/roots";
import { idNum } from "../../api/types";
import { formatAge } from "../../lib/format";
import { stickyQuery, withQuery } from "../../router";
import { page } from "../../api/address";

export function gitOk(g: GitSummary | null | undefined): g is GitOk {
  return !!g && !("error" in g);
}

export type Chip = { text: string; title: string; tone: "warn" | "info" | "bad" | "muted" };

/** Dirty counts as compact chips: "2S" staged, "3M" modified, "1U" untracked, "1C" conflicted. */
export function dirtyChips(g: GitOk): Chip[] {
  const out: Chip[] = [];
  if (g.conflicted) out.push({ text: `${g.conflicted}C`, title: `${g.conflicted} conflicted`, tone: "bad" });
  if (g.staged) out.push({ text: `${g.staged}S`, title: `${g.staged} staged`, tone: "info" });
  if (g.modified) out.push({ text: `${g.modified}M`, title: `${g.modified} modified`, tone: "warn" });
  if (g.untracked) out.push({ text: `${g.untracked}U`, title: `${g.untracked} untracked`, tone: "muted" });
  return out;
}

/** "↑2 ↓1", "↑2", "" (in sync or no upstream). */
export function aheadBehind(g: GitOk): string {
  const a = g.ahead ? `↑${g.ahead}` : "";
  const b = g.behind ? `↓${g.behind}` : "";
  return [a, b].filter(Boolean).join(" ");
}

/** Branch label: name, "detached @abc1234", or "—". */
export function branchLabel(g: GitOk): string {
  if (g.detached) return `detached${g.last_commit ? ` @${g.last_commit.sha.slice(0, 7)}` : ""}`;
  return g.branch ?? "—";
}

/** "2h ago" for a unix timestamp. */
export function ago(ts: number | null | undefined, now: number): string {
  if (ts == null) return "—";
  return `${formatAge(now - ts)} ago`;
}

/** Most recent activity of an entry: newest of the last commit and the dir mtime (children included). */
export function activity(e: ProjectEntry): number {
  let t = e.mtime;
  if (gitOk(e.git) && e.git.last_commit) t = Math.max(t, e.git.last_commit.ts);
  for (const c of e.children ?? []) t = Math.max(t, activity(c));
  return t;
}

export type SortKey = "name" | "recent";

export function sortProjects(entries: ProjectEntry[], key: SortKey): ProjectEntry[] {
  const byName = (a: ProjectEntry, b: ProjectEntry) => a.name.localeCompare(b.name, undefined, { sensitivity: "base" });
  const cmp = key === "recent" ? (a: ProjectEntry, b: ProjectEntry) => activity(b) - activity(a) || byName(a, b) : byName;
  return [...entries].sort(cmp).map((e) => (e.children ? { ...e, children: [...e.children].sort(cmp) } : e));
}

/** Text filter on name/path; a collection stays when a child matches (only the matching children shown). */
export function filterProjects(entries: ProjectEntry[], q: string): ProjectEntry[] {
  const t = q.trim().toLowerCase();
  if (!t) return entries;
  const hit = (e: ProjectEntry) => e.path.toLowerCase().includes(t);
  const out: ProjectEntry[] = [];
  for (const e of entries) {
    if (hit(e)) out.push(e);
    else if (e.children?.some(hit)) out.push({ ...e, children: e.children.filter(hit) });
  }
  return out;
}

/** Find an entry (top level or child) by its relative path. */
export function findEntry(list: ProjectsList | null, rel: string): ProjectEntry | null {
  for (const e of list?.entries ?? []) {
    if (e.path === rel) return e;
    for (const c of e.children ?? []) if (c.path === rel) return c;
  }
  return null;
}

/** Summary line: counts of projects (children included), dirty repos and panes. */
export function summarize(entries: ProjectEntry[]): { projects: number; dirty: number; panes: number; collections: number } {
  let projects = 0;
  let dirty = 0;
  let panes = 0;
  let collections = 0;
  const visit = (e: ProjectEntry) => {
    if (e.kind === "collection") collections++;
    else projects++;
    if (gitOk(e.git) && e.git.dirty) dirty++;
    panes += e.panes.length;
    e.children?.forEach(visit);
  };
  entries.forEach(visit);
  return { projects, dirty, panes, collections };
}

export type OverrideChoice = { kind: OverrideKind | "auto"; label: string; current: boolean };

/**
 * Row menu choices (D57): top level → project / collection / hidden / automatic;
 * a collection's child → project / hidden / automatic (collections do not nest).
 */
export function overrideChoices(e: ProjectEntry, child: boolean): OverrideChoice[] {
  const kinds: (OverrideKind | "auto")[] = child ? ["project", "hidden", "auto"] : ["project", "collection", "hidden", "auto"];
  const label: Record<string, string> = {
    project: "Show as project",
    collection: "Show as collection",
    hidden: "Hide",
    auto: `Automatic (${e.guess})`,
  };
  return kinds.map((k) => ({ kind: k, label: label[k]!, current: k === "auto" ? e.override === null : e.override === k }));
}

/** The full-terminal link for a pane: /sessions#term-N, or #term-<server>/N on another tmux server (mock mode survives). */
export function paneHref(search: string, paneId: string, server?: string | null): string {
  return `${page("/sessions")}${stickyQuery(search)}#term-${server ? `${server}/` : ""}${idNum(paneId)}`;
}

/** The list (rel null: every root) or a project page; ``root`` = the entry's root name
 * (undefined: keep the current URL's), the default root is left out (P19). */
export function projectHref(search: string, rel: string | null, hidden = false, root?: string | null): string {
  const r = rel === null ? null : root === undefined ? urlRoot(search) : rootParam(root);
  return page("/projects") + withQuery(stickyQuery(search), { p: rel, root: r, hidden: hidden ? 1 : null });
}

/** Panes grouped by status for a compact summary ("2 waiting · 1 working"). */
export function paneCounts(panes: PaneLink[]): { status: string; n: number }[] {
  const m = new Map<string, number>();
  for (const p of panes) m.set(p.status, (m.get(p.status) ?? 0) + 1);
  const order = ["waiting", "working", "running", "idle", "exited", "unknown"];
  return [...m.entries()].map(([status, n]) => ({ status, n })).sort((a, b) => (order.indexOf(a.status) + 99) % 99 - (order.indexOf(b.status) + 99) % 99);
}

/** The project page's doc tabs (D60): README first, then CLAUDE.md / AGENTS.md. */
export function docTabs(e: Pick<ProjectEntry, "readme" | "claude_md">): { key: "readme" | "claude"; label: string; path: string }[] {
  const out: { key: "readme" | "claude"; label: string; path: string }[] = [];
  if (e.readme) out.push({ key: "readme", label: e.readme.slice(e.readme.lastIndexOf("/") + 1), path: e.readme });
  if (e.claude_md) out.push({ key: "claude", label: e.claude_md.slice(e.claude_md.lastIndexOf("/") + 1), path: e.claude_md });
  return out;
}

/** git status letters → a short word for the changed-files list. */
export function changeLabel(status: string): { text: string; tone: Chip["tone"] } {
  const s = status.trim();
  if (s === "??" || s === "?") return { text: "new", tone: "muted" };
  if (s.includes("U")) return { text: "conflict", tone: "bad" };
  if (s.includes("D")) return { text: "deleted", tone: "bad" };
  if (s.includes("A")) return { text: "added", tone: "info" };
  if (s.includes("R")) return { text: "renamed", tone: "info" };
  if (s.includes("M")) return { text: "modified", tone: "warn" };
  return { text: s || "changed", tone: "muted" };
}

/** A stable key for an entry across roots (P19): the default root keeps its bare
 * relative path (so stored UI state like collapsed collections survives). */
export function entryKey(e: Pick<ProjectEntry, "root" | "path">): string {
  return rootParam(e.root) ? `${e.root}:${e.path}` : e.path;
}

/** Entries (already sorted/filtered) grouped by root, in the roots' order; entries of an
 * unknown root (none expected) go last under their own name. */
export function groupByRoot(roots: { name: string; path: string }[], entries: ProjectEntry[]): { root: { name: string; path: string }; items: ProjectEntry[] }[] {
  const out = roots.map((root) => ({ root, items: [] as ProjectEntry[] }));
  for (const e of entries) {
    let g = out.find((x) => x.root.name === e.root);
    if (!g) {
      g = { root: { name: e.root, path: "" }, items: [] };
      out.push(g);
    }
    g.items.push(e);
  }
  return out.filter((g) => g.items.length > 0);
}
