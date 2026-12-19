// Project page (D58–D60, D62): git summary, recent commits, changed files,
// panes, top processes, containers, README / CLAUDE.md rendered (Edit source
// opens the editor), "New tmux session here". Refreshes every 15 s while visible.
import { useEffect, useState } from "react";
import { vscodeUnavailable } from "./parts";
import { MissingDep } from "../../components/MissingDep";
import { useInstance } from "../../state/instance";
import { ArrowLeft, Code2, FileText, FolderOpen, Pencil, RefreshCw, TerminalSquare } from "lucide-react";
import { codeHref } from "../../api/code";
import { pageMachine } from "../../api/address";
import { NotPassed } from "../../components/Machines";
import { filesApi, fileErrorText, type TextFile } from "../../api/files";
import type { ProjectDetail } from "../../api/projects";
import { formatBytes, formatCpu, tildify } from "../../lib/format";
import { useTicker } from "../../hooks/useTabVisible";
import { linkClick, qget, useSearch } from "../../router";
import { useShell } from "../../shell";
import { absPath, fileHref, filesHref, joinRel, parentOf } from "../files/filesModel";
import { Markdown } from "../files/Markdown";
import { Badge, Card, projectsRoot } from "../files/ui";
import { ContainerChip, EntryBadges, EntryIcon, EntryMenu, GitLine, PaneChip, ProcText } from "./parts";
import { useEntryActions } from "./useEntryActions";
import { ago, changeLabel, docTabs, gitOk, projectHref } from "./projectsModel";
import { useProjectDetail } from "./useProjects";

const COMPOSE = ["docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"];

export default function ProjectPage({ rel, rootName }: { rel: string; rootName: string | null }) {
  const { health } = useShell();
  const search = useSearch();
  const d = useProjectDetail(rel, rootName);
  const now = useTicker(15_000);
  const { onOverride, onNewSession, dialogs } = useEntryActions(() => d.refresh());
  const [root, setRoot] = useState<string | null>(null);
  useEffect(() => {
    projectsRoot(rootName).then(setRoot, () => undefined);
  }, [rootName]);
  useEffect(() => {
    document.title = `${rel.slice(rel.lastIndexOf("/") + 1)} · Projects · Panescope`;
  }, [rel]);

  const back = projectHref(search, null, qget(search, "hidden") === "1");
  const inst = useInstance();
  const noCode = vscodeUnavailable(inst);
  const noGit = !!inst && !inst.features.git.ok;
  const noDocker = !!inst && !inst.features.docker.ok;
  const p = d.data;
  const unreachable = health.state === "unreachable";
  return (
    <main className={"mx-auto max-w-[1400px] space-y-3 px-3 py-3 sm:px-4 " + (unreachable ? "opacity-40 grayscale" : "")}>
      <div className="flex items-start gap-2">
        <a href={back} onClick={(e) => linkClick(e, back)} className="icon-btn -ml-1 shrink-0" aria-label="Back to projects" title="All projects">
          <ArrowLeft size={18} />
        </a>
        <div className="min-w-0 flex-1">
          <div className="flex min-w-0 flex-wrap items-center gap-1.5">
            {p && <EntryIcon e={p} size={18} />}
            <h2 className="min-w-0 truncate text-lg font-semibold">{rel.slice(rel.lastIndexOf("/") + 1)}</h2>
            {p && <EntryBadges e={p} />}
          </div>
          <p className="truncate font-mono text-xs text-slate-500 dark:text-slate-400" title={root ? absPath(root, rel) : rel}>
            {root ? tildify(absPath(root, rel)) : rel}
          </p>
        </div>
        <button className="icon-btn shrink-0" onClick={d.refresh} title="Refresh now" aria-label="Refresh">
          <RefreshCw size={17} className={d.loading ? "animate-spin" : ""} />
        </button>
        {p && <EntryMenu e={p} child={rel.includes("/")} onOverride={onOverride} onNewSession={onNewSession} page />}
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <a className="btn h-9" href={filesHref(search, rel)} onClick={(e) => linkClick(e, filesHref(search, rel))}>
          <FolderOpen size={16} /> Browse files
        </a>
        <button className="btn h-9" onClick={() => onNewSession(rel, rootName ?? "")}>
          <TerminalSquare size={16} /> New <span className="hidden sm:inline">tmux</span> session<span className="hidden sm:inline"> here</span>
        </button>
        {pageMachine() ? (
          <NotPassed what="VS Code" className="hidden md:inline" />
        ) : noCode ? (
          <span className="btn hidden h-9 cursor-not-allowed opacity-50 md:inline-flex" title={`VS Code is not available: ${noCode}`}>
            <Code2 size={16} /> Open in VS Code
          </span>
        ) : root && (
          // D83: desktop only; the backend starts the editor on demand.
          <a className="btn hidden h-9 md:inline-flex" href={codeHref(absPath(root, rel))!} target="_blank" rel="noopener" title="Open this folder in VS Code in a new tab">
            <Code2 size={16} /> Open in VS Code
          </a>
        )}
        {p && p.markers.length > 0 && (
          <span className="hidden min-w-0 truncate text-xs text-slate-500 sm:inline" title="Project markers found">
            {p.markers.join(" · ")}
          </span>
        )}
      </div>

      {!p ? (
        <div className="py-16 text-center text-sm text-slate-500">
          {d.error ? (
            <>
              <p className="text-red-600 dark:text-red-400">{d.status === 404 ? `${rel} is not an entry of the projects list.` : `Could not load: ${d.error}`}</p>
              <a className="btn mt-3 h-8 text-xs" href={filesHref(search, rel)} onClick={(e) => linkClick(e, filesHref(search, rel))}>
                Browse it as a folder
              </a>
            </>
          ) : (
            "Loading…"
          )}
        </div>
      ) : (
        <>
          {d.error && <p className="text-xs text-red-600 dark:text-red-400">Refresh failed: {d.error}</p>}
          {noGit && p.markers.includes(".git") && <MissingDep feature="git" compact />}
          {noDocker && p.markers.some((m) => COMPOSE.includes(m)) && <MissingDep feature="docker" compact />}
          <div className="grid gap-3 lg:grid-cols-2">
            <GitCard p={p} now={now} />
            <div className="space-y-3">
              <Card title={`Panes (${p.panes.length})`}>
                {p.panes.length === 0 ? (
                  <p className="px-3 py-3 text-sm text-slate-500">No tmux panes in this project.</p>
                ) : (
                  <div className="flex flex-wrap gap-1.5 px-3 py-2.5">
                    {p.panes.map((x) => (
                      <PaneChip key={`${x.server ?? ""}/${x.id}`} p={x} />
                    ))}
                  </div>
                )}
              </Card>
              <ProcCard p={p} />
              {p.containers.length > 0 && (
                <Card title={`Containers (${p.containers.length})`}>
                  <ul className="divide-y divide-slate-100 dark:divide-slate-800/70">
                    {p.containers.map((c) => (
                      <li key={c.name} className="flex min-w-0 items-center gap-2 px-3 py-1.5 text-sm">
                        <ContainerChip c={c} />
                        <span className="min-w-0 truncate font-mono text-xs">{c.name}</span>
                        <span className="ml-auto hidden shrink-0 truncate text-xs text-slate-500 sm:inline">{c.image}</span>
                        <span className="shrink-0 text-xs text-slate-500">{c.status}</span>
                      </li>
                    ))}
                  </ul>
                </Card>
              )}
            </div>
          </div>
          <DocsCard p={p} />
        </>
      )}
      {dialogs}
    </main>
  );
}

const COMMITS_SHORT = 5;

function GitCard({ p, now }: { p: ProjectDetail; now: number }) {
  const search = useSearch();
  const [allCommits, setAllCommits] = useState(false);
  const commits = allCommits ? p.commits : p.commits.slice(0, COMMITS_SHORT);
  if (!p.git) return <Card title="Git"><p className="px-3 py-3 text-sm text-slate-500">Not a git repository.</p></Card>;
  const g = p.git;
  return (
    <Card title="Git">
      <div className="space-y-1 px-3 py-2.5">
        <GitLine git={g} now={now} subject={false} />
        {gitOk(g) && (
          <p className="text-xs text-slate-500 dark:text-slate-400">
            {g.upstream ? (
              <>
                tracking <span className="font-mono">{g.upstream}</span>
                {g.ahead === 0 && g.behind === 0 ? " · in sync" : ""}
              </>
            ) : (
              "no upstream"
            )}
          </p>
        )}
      </div>
      {p.commits.length > 0 && (
        <div className="border-t border-slate-200 dark:border-slate-800">
          <h4 className="px-3 pt-2 text-[11px] font-semibold uppercase tracking-wide text-slate-500">Recent commits</h4>
          <ul className="py-1">
            {commits.map((c) => (
              <li key={c.sha} className="flex min-w-0 items-baseline gap-2 px-3 py-1 text-sm" title={`${c.sha}\n${c.author} · ${new Date(c.ts * 1000).toLocaleString()}`}>
                <span className="shrink-0 font-mono text-xs text-sky-700 dark:text-sky-400">{c.sha.slice(0, 7)}</span>
                <span className="min-w-0 flex-1 truncate">{c.subject}</span>
                <span className="hidden shrink-0 text-xs text-slate-500 sm:inline">{c.author}</span>
                <span className="w-14 shrink-0 text-right text-xs tabular-nums text-slate-500">{ago(c.ts, now)}</span>
              </li>
            ))}
          </ul>
          {p.commits.length > COMMITS_SHORT && (
            <button className="mb-1.5 ml-3 text-xs text-sky-700 hover:underline dark:text-sky-400" onClick={() => setAllCommits(!allCommits)}>
              {allCommits ? "Show fewer" : `Show all ${p.commits.length}`}
            </button>
          )}
        </div>
      )}
      {p.changes.length > 0 && (
        <div className="border-t border-slate-200 dark:border-slate-800">
          <h4 className="px-3 pt-2 text-[11px] font-semibold uppercase tracking-wide text-slate-500">
            Changed files ({p.changes.length}
            {p.changes_truncated ? "+" : ""})
          </h4>
          <ul className="max-h-80 overflow-y-auto py-1">
            {p.changes.map((c) => {
              const l = changeLabel(c.status);
              const fileRel = joinRel(p.path, c.path.replace(/\/$/, ""));
              const isDir = c.path.endsWith("/");
              const href = isDir ? filesHref(search, fileRel) : fileHref(search, fileRel);
              return (
                <li key={c.path} className="flex min-w-0 items-center gap-2 px-3 py-0.5 text-sm">
                  <span className="w-[4.5rem] shrink-0">
                    <Badge tone={l.tone} title={c.status}>
                      {l.text}
                    </Badge>
                  </span>
                  {l.text === "deleted" ? (
                    <span className="min-w-0 truncate font-mono text-xs text-slate-500 line-through">{c.path}</span>
                  ) : (
                    <a className="min-w-0 truncate font-mono text-xs text-sky-700 hover:underline dark:text-sky-400" href={href} onClick={(e) => linkClick(e, href)}>
                      {c.path}
                    </a>
                  )}
                </li>
              );
            })}
          </ul>
          {p.changes_truncated && <p className="px-3 pb-2 text-xs text-slate-500">Only the first {p.changes.length} are listed.</p>}
        </div>
      )}
    </Card>
  );
}

function ProcCard({ p }: { p: ProjectDetail }) {
  const me = useInstance()?.user ?? null;
  return (
    <Card title="Processes" right={<ProcText procs={p.procs} />}>
      {p.procs === null ? (
        <p className="px-3 py-3 text-sm text-slate-500">Process data unavailable (recorder off).</p>
      ) : p.top_procs.length === 0 ? (
        <p className="px-3 py-3 text-sm text-slate-500">No processes running here.</p>
      ) : (
        <table className="w-full table-fixed text-sm">
          <thead>
            <tr className="text-left text-[11px] uppercase tracking-wide text-slate-500">
              <th className="w-16 px-3 py-1 font-medium">pid</th>
              <th className="px-1 py-1 font-medium">command</th>
              <th className="w-14 px-1 py-1 text-right font-medium">cpu</th>
              <th className="w-20 px-1 py-1 text-right font-medium">rss</th>
              <th className="hidden w-24 px-3 py-1 text-right font-medium sm:table-cell">gpu</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100 dark:divide-slate-800/70">
            {p.top_procs.map((x) => (
              <tr key={x.pid} title={`${x.user} · ${x.cmdline}`}>
                <td className="px-3 py-1 font-mono text-xs tabular-nums text-slate-500">{x.pid}</td>
                <td className="truncate px-1 py-1 font-mono text-xs">
                  {x.cmdline || x.name}
                  {x.user !== me && <span className="ml-1 text-slate-500">({x.user})</span>}
                </td>
                <td className="px-1 py-1 text-right text-xs tabular-nums">{formatCpu(x.cpu)}</td>
                <td className="px-1 py-1 text-right text-xs tabular-nums">{formatBytes(x.rss)}</td>
                <td className="hidden px-3 py-1 text-right text-xs tabular-nums sm:table-cell">{x.gpu_mem ? formatBytes(x.gpu_mem) : "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </Card>
  );
}

/** README / CLAUDE.md tabs (D60), rendered; README.rst and plain README as text. */
function DocsCard({ p }: { p: ProjectDetail }) {
  const search = useSearch();
  const tabs = docTabs(p);
  const [key, setKey] = useState<string | null>(tabs[0]?.key ?? null);
  const tab = tabs.find((t) => t.key === key) ?? tabs[0] ?? null;
  const [file, setFile] = useState<{ path: string; f: TextFile | null; err: string | null } | null>(null);
  const path = tab?.path ?? null;
  // Re-fetch when the doc changes on disk (the detail refresh brings a new mtime).
  const stamp = p.mtime;
  useEffect(() => {
    if (!path) return;
    let stop = false;
    filesApi.text(path).then(
      (f) => !stop && setFile({ path, f, err: null }),
      (e) => !stop && setFile({ path, f: null, err: fileErrorText(e) }),
    );
    return () => {
      stop = true;
    };
  }, [path, stamp]);
  if (!tab) return null;
  const cur = file?.path === tab.path ? file : null;
  const md = /\.(md|markdown)$/i.test(tab.path);
  const edit = fileHref(search, tab.path, true);
  return (
    <Card
      title={
        <span className="flex items-center gap-1" role="tablist">
          {tabs.map((t) => (
            <button
              key={t.key}
              role="tab"
              aria-selected={t.key === tab.key}
              onClick={() => setKey(t.key)}
              className={
                "inline-flex items-center gap-1 rounded px-2 py-0.5 normal-case tracking-normal " +
                (t.key === tab.key ? "bg-slate-900 text-white dark:bg-slate-100 dark:text-slate-900" : "hover:bg-slate-100 dark:hover:bg-slate-800")
              }
            >
              <FileText size={12} /> {t.label}
            </button>
          ))}
        </span>
      }
      right={
        <a className="btn h-7 px-2 text-xs" href={edit} onClick={(e) => linkClick(e, edit)} title={`Edit ${tab.path}`}>
          <Pencil size={13} /> Edit source
        </a>
      }
    >
      {!cur ? (
        <p className="p-3 text-sm text-slate-500">Loading…</p>
      ) : cur.err ? (
        <p className="p-3 text-sm text-red-600 dark:text-red-400">{cur.err}</p>
      ) : md ? (
        <Markdown source={cur.f!.content} baseDir={parentOf(tab.path)} />
      ) : (
        <pre className="overflow-x-auto whitespace-pre-wrap break-words p-3 font-mono text-[13px]">{cur.f!.content}</pre>
      )}
    </Card>
  );
}
