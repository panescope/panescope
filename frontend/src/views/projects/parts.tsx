// Pieces shared by the projects list and the project page.
import { useEffect, useState } from "react";
import type { Instance } from "../../api/instance";
import { useInstance } from "../../state/instance";
import { Box, Check, Code2, Folder, FolderGit2, FolderOpen, FolderTree, GitBranch, Library, MoreVertical, TerminalSquare } from "lucide-react";
import { codeHref } from "../../api/code";
import { pageMachine } from "../../api/address";
import { NotPassed } from "../../components/Machines";
import type { ContainerLink, GitSummary, OverrideKind, PaneLink, ProcSummary, ProjectEntry } from "../../api/projects";
import type { PaneStatus } from "../../api/types";
import { Menu, MenuItem, MenuSep } from "../../components/Menu";
import { STATUS_STYLE } from "../../components/StatusChip";
import { formatBytes, formatCpu } from "../../lib/format";
import { linkClick, navigate, useSearch } from "../../router";
import { absPath, filesHref } from "../files/filesModel";
import { knownRoots, loadRoots, rootOf, type Root } from "../../lib/roots";
import { Badge } from "../files/ui";
import { aheadBehind, ago, branchLabel, dirtyChips, gitOk, overrideChoices, paneHref, projectHref } from "./projectsModel";

export function EntryIcon({ e, size = 16 }: { e: Pick<ProjectEntry, "kind" | "git">; size?: number }) {
  if (e.kind === "collection") return <Library size={size} className="shrink-0 text-violet-600 dark:text-violet-400" />;
  if (e.kind === "folder") return <Folder size={size} className="shrink-0 text-slate-400" />;
  if (e.git) return <FolderGit2 size={size} className="shrink-0 text-sky-600 dark:text-sky-400" />;
  return <Folder size={size} className="shrink-0 text-sky-600 dark:text-sky-400" fill="currentColor" fillOpacity={0.15} />;
}

/** Kind / override / hidden / symlink badges next to the name. */
export function EntryBadges({ e }: { e: ProjectEntry }) {
  return (
    <>
      {e.kind === "collection" && <Badge tone="violet">collection{e.children ? ` · ${e.children.length}` : ""}</Badge>}
      {e.kind === "folder" && <Badge>folder</Badge>}
      {e.override && e.override !== "hidden" && <Badge tone="info" title={`Classified as ${e.override} by you (guess: ${e.guess})`}>set</Badge>}
      {e.hidden && <Badge tone="warn">hidden</Badge>}
      {e.symlink && <Badge title="The entry is a symlink">link</Badge>}
      {e.no_answer && <Badge tone="bad" title={`The drive ${e.no_answer} does not answer: only the name is known`}>does not answer</Badge>}
    </>
  );
}

/** branch · ↑1 ↓2 · 3M 1U · last commit age — subject. */
export function GitLine({ git, now, subject = true }: { git: GitSummary | null; now: number; subject?: boolean }) {
  if (!git) return null;
  if (!gitOk(git)) return <span className="text-xs text-red-600 dark:text-red-400">git: {git.error}</span>;
  const ab = aheadBehind(git);
  const chips = dirtyChips(git);
  return (
    <span className="flex min-w-0 items-center gap-1.5 text-xs text-slate-600 dark:text-slate-400">
      <GitBranch size={12} className="shrink-0 text-slate-400" />
      <span className="max-w-[10rem] shrink-0 truncate font-mono" title={git.upstream ? `${branchLabel(git)} → ${git.upstream}` : branchLabel(git)}>
        {branchLabel(git)}
      </span>
      {ab && <span className="shrink-0 font-mono tabular-nums text-sky-700 dark:text-sky-400" title="ahead / behind upstream">{ab}</span>}
      {chips.map((c) => (
        <Badge key={c.text} tone={c.tone} title={c.title}>
          {c.text}
        </Badge>
      ))}
      {!git.dirty && <span className="shrink-0 text-emerald-700 dark:text-emerald-400">clean</span>}
      {git.last_commit && (
        <span className="min-w-0 truncate" title={`${git.last_commit.sha.slice(0, 10)} · ${git.last_commit.author} · ${new Date(git.last_commit.ts * 1000).toLocaleString()}`}>
          · {ago(git.last_commit.ts, now)}
          {subject && <span className="text-slate-500"> — {git.last_commit.subject}</span>}
        </span>
      )}
    </span>
  );
}

export function PaneChip({ p }: { p: PaneLink }) {
  const search = useSearch();
  const href = paneHref(search, p.id, p.server);
  const st = STATUS_STYLE[p.status as PaneStatus] ?? STATUS_STYLE.unknown;
  return (
    <a
      href={href}
      onClick={(e) => {
        e.stopPropagation();
        linkClick(e, href);
      }}
      title={`${p.server ? `tmux server ${p.server} · ` : ""}${p.target} · ${p.kind} · ${p.status} — open the terminal`}
      className={"inline-flex max-w-full shrink-0 items-center gap-1 rounded-full px-2 py-0.5 font-mono text-[11px] leading-4 hover:opacity-80 " + st.cls.replace(/animate-\S+|ring-\S+/g, "")}
    >
      <TerminalSquare size={11} className="shrink-0" />
      <span className="truncate">
        {p.server && <span className="opacity-70">{p.server} · </span>}
        {p.target}
      </span>
      <span className="opacity-70">{p.kind !== "shell" ? p.kind : ""}</span>
    </a>
  );
}

export function ProcText({ procs }: { procs: ProcSummary | null }) {
  const user = useInstance()?.user;
  if (!procs || procs.count === 0) return null;
  return (
    <span className="whitespace-nowrap text-[11px] tabular-nums text-slate-600 dark:text-slate-400" title={`Processes running in this project (${user ? user + "'s" : "the panel user's"} and recorder-attributed)`}>
      {procs.count} proc{procs.count === 1 ? "" : "s"} · {formatCpu(procs.cpu)} · {formatBytes(procs.rss)}
      {procs.gpu_mem ? ` · GPU ${formatBytes(procs.gpu_mem)}` : ""}
    </span>
  );
}

export function ContainerChip({ c }: { c: ContainerLink }) {
  const tone = c.state === "running" ? "ok" : c.state === "restarting" || c.state === "paused" ? "warn" : "muted";
  return (
    <Badge tone={tone} title={`${c.image} · ${c.status}`}>
      <Box size={11} className="shrink-0" />
      <span className="font-mono">{c.service ?? c.name}</span> {c.state}
    </Badge>
  );
}

/** The projects roots ``{name, path}`` (cached after the first list call; P19). */
export function useRoots(): Root[] | null {
  const [roots, setRoots] = useState<Root[] | null>(knownRoots);
  useEffect(() => {
    let live = true;
    loadRoots().then((r) => live && setRoots(r), () => undefined);
    return () => {
      live = false;
    };
  }, []);
  return roots;
}

/** Why "Open in VS Code" cannot work (P24), or null when it can / is unknown yet. */
export function vscodeUnavailable(inst: Instance | null): string | null {
  const f = inst?.features.vscode;
  if (!f || f.ok) return null;
  return f.detail ?? (f.enabled === false ? "turned off in panescope.toml" : "not installed");
}

/** Row menu: open / browse / new session / VS Code (desktop, D83), then the D57 override choices. */
export function EntryMenu({
  e,
  child,
  onOverride,
  onNewSession,
  page,
}: {
  e: ProjectEntry;
  child: boolean;
  onOverride: (e: ProjectEntry, kind: OverrideKind | "auto") => void;
  onNewSession: (rel: string, root: string) => void;
  page?: boolean;
}) {
  const search = useSearch();
  const root = rootOf(useRoots(), e.root)?.path ?? null;
  const noCode = vscodeUnavailable(useInstance());
  return (
    <Menu label={`Actions for ${e.name}`} button={<MoreVertical size={16} />}>
      {(close) => (
        <>
          {!page && (
            <MenuItem icon={<FolderTree size={15} />} onClick={() => (close(), navigate(projectHref(search, e.path, false, e.root)))}>
              Open project page
            </MenuItem>
          )}
          <MenuItem icon={<FolderOpen size={15} />} onClick={() => (close(), navigate(filesHref(search, e.path, null, false, e.root)))}>
            Browse files
          </MenuItem>
          <MenuItem icon={<TerminalSquare size={15} />} onClick={() => (close(), onNewSession(e.path, e.root))}>
            New tmux session here
          </MenuItem>
          {pageMachine() ? (
            <div role="menuitem" aria-disabled className="hidden w-full px-3 py-2 md:block">
              <NotPassed what="VS Code" />
            </div>
          ) : noCode ? (
            <div role="menuitem" aria-disabled className="hidden w-full cursor-not-allowed items-center gap-2 px-3 py-2 text-left opacity-50 md:flex" title={`VS Code is not available: ${noCode}`}>
              <span className="inline-flex w-4 justify-center opacity-80">
                <Code2 size={15} />
              </span>
              Open in VS Code
            </div>
          ) : root && (
            <a
              role="menuitem"
              href={codeHref(absPath(root, e.path))!}
              target="_blank"
              rel="noopener"
              onClick={close}
              className="hidden w-full items-center gap-2 px-3 py-2 text-left hover:bg-slate-100 md:flex dark:hover:bg-slate-800"
            >
              <span className="inline-flex w-4 justify-center opacity-80">
                <Code2 size={15} />
              </span>
              Open in VS Code
            </a>
          )}
          <MenuSep />
          <div className="px-3 pb-0.5 pt-1 text-[11px] font-semibold uppercase tracking-wide text-slate-500">Classification</div>
          {overrideChoices(e, child).map((c) => (
            <MenuItem key={c.kind} icon={c.current ? <Check size={15} /> : null} onClick={() => (close(), c.current || onOverride(e, c.kind))}>
              {c.label}
            </MenuItem>
          ))}
        </>
      )}
    </Menu>
  );
}
