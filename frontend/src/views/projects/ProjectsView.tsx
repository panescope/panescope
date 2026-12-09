// Projects view (D57–D59, D62): every top-level entry of the projects root with
// git state, panes (→ /sessions#term-N), processes and containers; collections
// expand into their children; the row menu corrects the classification. The
// project page is the same route with ?p=<rel>.
import { useEffect, useMemo, useState } from "react";
import { ChevronRight, Eye, EyeOff, RefreshCw, Search } from "lucide-react";
import type { OverrideKind, ProjectEntry } from "../../api/projects";
import { storageGet, storageSet } from "../../lib/storage";
import { tildify } from "../../lib/format";
import { useTicker } from "../../hooks/useTabVisible";
import { linkClick, navigate, qget, setQuery, useSearch } from "../../router";
import { useShell } from "../../shell";
import { CodeStatus } from "./CodeStatus";
import { useEntryActions } from "./useEntryActions";
import { ContainerChip, EntryBadges, EntryIcon, EntryMenu, GitLine, PaneChip, ProcText } from "./parts";
import ProjectPage from "./ProjectPage";
import { entryKey, filterProjects, groupByRoot, projectHref, sortProjects, summarize, type SortKey } from "./projectsModel";
import { useProjectsList } from "./useProjects";

const COLLAPSED_KEY = "panescope.projects.collapsed";
const SORT_KEY = "panescope.projects.sort";

function loadCollapsed(): Set<string> {
  try {
    const v = JSON.parse(storageGet(COLLAPSED_KEY) ?? "[]") as unknown;
    return new Set(Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : []);
  } catch {
    return new Set();
  }
}

export default function ProjectsView() {
  const search = useSearch();
  const rel = qget(search, "p");
  useEffect(() => {
    document.title = "Projects · Panescope";
    return () => {
      document.title = "Panescope";
    };
  }, []);
  // An empty ?p= is the list; "" (the root) is not a project entry.
  const root = qget(search, "root");
  return rel !== null ? <ProjectPage key={`${root ?? ""}|${rel}`} rel={rel} rootName={root} /> : <ProjectsList />;
}

function ProjectsList() {
  const { health } = useShell();
  const search = useSearch();
  const hidden = qget(search, "hidden") === "1";
  const list = useProjectsList(hidden);
  const now = useTicker(30_000);
  const [filter, setFilter] = useState("");
  const [sort, setSort] = useState<SortKey>(() => (storageGet(SORT_KEY) === "recent" ? "recent" : "name"));
  const [collapsed, setCollapsed] = useState<Set<string>>(loadCollapsed);
  const { onOverride, onNewSession, dialogs } = useEntryActions(list.set);

  const entries = useMemo(() => sortProjects(filterProjects(list.data?.entries ?? [], filter), sort), [list.data, filter, sort]);
  const sum = useMemo(() => summarize(list.data?.entries ?? []), [list.data]);
  const groups = useMemo(() => groupByRoot(list.data?.roots ?? [], entries), [list.data, entries]);
  const toggle = (path: string) =>
    setCollapsed((s) => {
      const n = new Set(s);
      if (n.has(path)) n.delete(path);
      else n.add(path);
      storageSet(COLLAPSED_KEY, JSON.stringify([...n]));
      return n;
    });

  const unreachable = health.state === "unreachable";
  return (
    <main className={"mx-auto max-w-[1200px] space-y-3 px-3 py-3 sm:px-4 " + (unreachable ? "opacity-40 grayscale" : "")}>
      <div className="flex items-center gap-2">
        <div className="min-w-0 flex-1">
          <h2 className="text-sm font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">Projects</h2>
          {list.data && (
            <p className="truncate text-xs text-slate-500 dark:text-slate-400">
              {groups.length > 1 ? <span>{groups.length} roots</span> : <span className="font-mono">{tildify(list.data.roots?.[0]?.path ?? list.data.root)}</span>} · {sum.projects} projects{sum.collections ? ` · ${sum.collections} collections` : ""} · {sum.dirty} dirty · {sum.panes} panes
            </p>
          )}
        </div>
        <div className="flex shrink-0 items-center gap-1">
          <CodeStatus />
          <button
            className={"icon-btn " + (hidden ? "text-amber-600 dark:text-amber-400" : "")}
            onClick={() => setQuery({ hidden: hidden ? null : 1 })}
            aria-pressed={hidden}
            title={hidden ? "Hidden entries are shown — click to hide them" : "Show hidden entries"}
            aria-label="Show hidden entries"
          >
            {hidden ? <Eye size={18} /> : <EyeOff size={18} />}
          </button>
          <button className="icon-btn" onClick={list.refresh} title="Refresh now" aria-label="Refresh">
            <RefreshCw size={17} className={list.loading ? "animate-spin" : ""} />
          </button>
        </div>
      </div>
      <div className="flex items-center gap-2">
        <label className="relative min-w-0 flex-1">
          <Search size={15} className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-slate-400" />
          <input className="input h-9 w-full pl-8" value={filter} onChange={(e) => setFilter(e.target.value)} placeholder="Filter projects" aria-label="Filter projects" autoCapitalize="off" autoCorrect="off" spellCheck={false} />
        </label>
        <select
          className="input h-9 w-auto py-0 pl-2 pr-7"
          value={sort}
          onChange={(e) => {
            const v = e.target.value as SortKey;
            setSort(v);
            storageSet(SORT_KEY, v);
          }}
          aria-label="Sort"
        >
          <option value="name">Name</option>
          <option value="recent">Recent</option>
        </select>
      </div>

      {!list.data ? (
        <div className="py-20 text-center text-sm text-slate-500">{list.error ? `Could not load projects: ${list.error}` : "Loading…"}</div>
      ) : (
        <>
          {list.error && <p className="text-xs text-red-600 dark:text-red-400">Refresh failed: {list.error}</p>}
          {list.data.roots?.map((r) => r.no_answer && <p key={r.name} className="text-xs text-red-600 dark:text-red-400">{r.name}: the drive {r.no_answer} does not answer, so its projects are not shown.</p>)}
          <div className="divide-y divide-slate-100 overflow-hidden rounded-lg border border-slate-200 bg-white dark:divide-slate-800/70 dark:border-slate-800 dark:bg-slate-900">
            {entries.length === 0 && <div className="px-3 py-10 text-center text-sm text-slate-500">{filter ? "Nothing matches." : "No projects. Each folder in a projects root ([projects] roots in panescope.toml) is listed here; one with git, a README or a build file such as package.json is a project."}</div>}
            {groups.map(({ root, items }) => [
              groups.length > 1 && (
                <div key={`root|${root.name}`} className="flex items-baseline gap-2 bg-slate-50 px-3 py-1.5 text-xs dark:bg-slate-950/40">
                  <span className="font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">{root.name}</span>
                  <span className="truncate font-mono text-slate-500 dark:text-slate-400">{tildify(root.path)}</span>
                </div>
              ),
              ...items.map((e) => {
              const key = entryKey(e);
              const open = e.kind === "collection" && (!!filter || !collapsed.has(key));
              return (
                <div key={key}>
                  <Row e={e} child={false} now={now} expanded={open} onToggle={() => toggle(key)} onOverride={onOverride} onNewSession={onNewSession} />
                  {open && (e.children?.length ?? 0) > 0 && (
                    <div className="divide-y divide-slate-100 border-t border-slate-100 bg-slate-50/70 dark:divide-slate-800/70 dark:border-slate-800/70 dark:bg-slate-950/30">
                      {e.children!.map((c) => (
                        <Row key={c.path} e={c} child now={now} expanded={false} onToggle={() => undefined} onOverride={onOverride} onNewSession={onNewSession} />
                      ))}
                    </div>
                  )}
                  {open && e.children?.length === 0 && <div className="border-t border-slate-100 bg-slate-50/70 py-2 pl-10 text-xs text-slate-500 dark:border-slate-800/70 dark:bg-slate-950/30">No sub-folders.</div>}
                </div>
              );
              }),
            ])}
          </div>
        </>
      )}
      {dialogs}
    </main>
  );
}

type RowProps = {
  e: ProjectEntry;
  child: boolean;
  now: number;
  expanded: boolean;
  onToggle: () => void;
  onOverride: (e: ProjectEntry, kind: OverrideKind | "auto") => void;
  onNewSession: (rel: string, root: string) => void;
};

function Row({ e, child, now, expanded, onToggle, onOverride, onNewSession }: RowProps) {
  const search = useSearch();
  const href = projectHref(search, e.path, false, e.root);
  const collection = e.kind === "collection";
  const extras = e.panes.length > 0 || (e.procs && e.procs.count > 0) || e.containers.length > 0;
  return (
    <div
      className={"flex cursor-pointer items-start gap-1 py-2 pr-1 hover:bg-slate-50 dark:hover:bg-slate-800/40 " + (child ? "pl-7 sm:pl-9" : "pl-2 sm:pl-3") + (e.hidden ? " opacity-60" : "")}
      onClick={(ev) => {
        if ((ev.target as Element).closest("a,button,[role=menu]")) return;
        if (collection) onToggle();
        else navigate(href);
      }}
    >
      {collection ? (
        <button className="-ml-1 mt-0.5 rounded p-0.5 text-slate-400 hover:bg-slate-200 dark:hover:bg-slate-700" onClick={onToggle} aria-expanded={expanded} aria-label={expanded ? `Collapse ${e.name}` : `Expand ${e.name}`}>
          <ChevronRight size={16} className={"transition-transform " + (expanded ? "rotate-90" : "")} />
        </button>
      ) : null}
      <div className="mt-0.5">
        <EntryIcon e={e} />
      </div>
      <div className="min-w-0 flex-1 space-y-1 pl-1">
        <div className="flex min-w-0 items-center gap-1.5">
          <a href={href} onClick={(ev) => linkClick(ev, href)} className="min-w-0 truncate font-medium hover:underline">
            {e.name}
          </a>
          <EntryBadges e={e} />
        </div>
        {e.git && (
          <div className="min-w-0">
            <GitLine git={e.git} now={now} />
          </div>
        )}
        {extras && (
          <div className="flex min-w-0 flex-wrap items-center gap-1">
            {e.panes.map((p) => (
              <PaneChip key={`${p.server ?? ""}/${p.id}`} p={p} />
            ))}
            <ProcText procs={e.procs} />
            {e.containers.map((c) => (
              <ContainerChip key={c.name} c={c} />
            ))}
          </div>
        )}
      </div>
      <EntryMenu e={e} child={child} onOverride={onOverride} onNewSession={onNewSession} />
    </div>
  );
}
