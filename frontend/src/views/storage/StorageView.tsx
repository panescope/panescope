// Storage view (D46): mount cards on top, the drill-down of the selected
// mount below (breadcrumbs, compare, sort, list + treemap, folder trend).
// All view state lives in the URL: ?mount=&path=&compare=&sort=&view=.
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useInstance } from "../../state/instance";
import { LayoutDashboard, List, Trash2, X } from "lucide-react";
import { errorText } from "../../api/client";
import { storageApi, type Mount, type TreeNode, type TreeResponse } from "../../api/storage";
import { useMediaQuery } from "../../hooks/useMediaQuery";
import { formatAge, formatBytes } from "../../lib/format";
import { setQuery, useSearch } from "../../router";
import { useShell } from "../../shell";
import { Breadcrumbs } from "./Breadcrumbs";
import { DrillList } from "./DrillList";
import { FolderTrend } from "./FolderTrend";
import { MountCard } from "./MountCard";
import Treemap from "./Treemap";
import { COMPARES, defaultMount, formatCount, gaveUpBelow, parseStorageQuery, SORTS, storageQuery, type Compare, type SortKey, type StorageState } from "./storageModel";
import { useMounts, useTree, useTrend, useUsageSparks } from "./useStorage";


type Toast = { id: number; text: string; tone: "error" | "info" };

function useToasts() {
  const [toasts, setToasts] = useState<Toast[]>([]);
  const next = useRef(1);
  const push = useCallback((text: string, tone: Toast["tone"] = "error") => {
    const id = next.current++;
    setToasts((t) => [...t.slice(-2), { id, text, tone }]);
    setTimeout(() => setToasts((t) => t.filter((x) => x.id !== id)), tone === "error" ? 6000 : 3000);
  }, []);
  const drop = useCallback((id: number) => setToasts((t) => t.filter((x) => x.id !== id)), []);
  return { toasts, push, drop };
}

/** Re-render every second (ages, scan durations). */
function useSecond(): number {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => clearInterval(t);
  }, []);
  return now;
}

const dateTime = (ts: number) => new Date(ts * 1000).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });

export default function StorageView() {
  const { health, narrow } = useShell();
  const search = useSearch();
  const st = useMemo(() => parseStorageQuery(search), [search]);
  const mounts = useMounts();
  const list = mounts.data?.mounts ?? null;
  const sparks = useUsageSparks(list);
  const now = useSecond();
  const wide = useMediaQuery("(min-width: 1024px)");
  const { toasts, push, drop } = useToasts();
  const [busy, setBusy] = useState<Set<string>>(new Set());

  useEffect(() => {
    document.title = "Storage · Panescope";
    return () => {
      document.title = "Panescope";
    };
  }, []);

  // Unknown or missing ?mount= → the default mount (replace, so Back still works).
  const known = list?.some((m) => m.mount === st.mount) ?? false;
  useEffect(() => {
    if (!list || known) return;
    const d = defaultMount(list);
    if (d) setQuery(storageQuery({ mount: d, path: null }), { replace: true });
  }, [list, known]);

  const mount: Mount | null = (known && list?.find((m) => m.mount === st.mount)) || null;
  const scanId = mount?.last_ok?.id ?? null;
  const tree = useTree(mount?.mount ?? null, st.path, st.compare, scanId);
  const trend = useTrend(mount?.mount ?? null, st.path, scanId);

  const update = useCallback((patch: Partial<StorageState>, push = false) => setQuery(storageQuery(patch), { replace: !push }), []);
  const go = useCallback(
    (path: string) => {
      update({ mount: st.mount, path }, true);
      window.scrollTo({ top: Math.min(window.scrollY, document.getElementById("browse")?.offsetTop ?? 0) });
    },
    [update, st.mount],
  );
  const selectMount = useCallback((m: string) => {
    update({ mount: m, path: null }, true);
  }, [update]);
  const openMount = useCallback(
    (m: string) => {
      update({ mount: m, path: null }, true);
      requestAnimationFrame(() => document.getElementById("browse")?.scrollIntoView({ block: "start" }));
    },
    [update],
  );

  const act = useCallback(
    async (m: Mount, kind: "scan" | "cancel") => {
      setBusy((s) => new Set(s).add(m.mount));
      try {
        if (kind === "scan") {
          const r = await storageApi.scan(m.mount);
          push(`${m.mount}: rescan queued${r.position > 1 ? ` (#${r.position})` : ""}`, "info");
        } else {
          await storageApi.cancel(m.mount);
          push(`${m.mount}: scan cancelled`, "info");
        }
      } catch (e) {
        const status = (e as { status?: number }).status;
        push(status === 503 ? `${m.mount}: scheduler is disabled on the backend (PANESCOPE_STORAGE=0)` : `${m.mount}: ${errorText(e)}`);
      } finally {
        setBusy((s) => {
          const n = new Set(s);
          n.delete(m.mount);
          return n;
        });
        mounts.refresh();
      }
    },
    [push, mounts],
  );

  const unreachable = health.state === "unreachable";
  return (
    <main className={"mx-auto max-w-[1920px] space-y-4 px-4 py-3 " + (unreachable ? "opacity-40 grayscale" : "")}>
      {!list ? (
        <div className="py-20 text-center text-sm text-slate-500">{mounts.error ? `Could not load storage: ${mounts.error}` : "Loading…"}</div>
      ) : (
        <>
          <section aria-label="Mounts">
            <div className="mb-2 flex items-center gap-2">
              <h2 className="text-sm font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">Mounts</h2>
              {mounts.error && <span className="truncate text-xs text-red-600 dark:text-red-400">refresh failed: {mounts.error}</span>}
            </div>
            <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
              {list.map((m) => (
                <MountCard
                  key={m.mount}
                  m={m}
                  selected={m.mount === mount?.mount}
                  compact={narrow && m.mount !== mount?.mount}
                  spark={m.netdata_chart ? sparks[m.netdata_chart] : undefined}
                  now={now}
                  busy={busy.has(m.mount)}
                  onSelect={() => selectMount(m.mount)}
                  onRescan={() => void act(m, "scan")}
                  onCancel={() => void act(m, "cancel")}
                />
              ))}
            </div>
          </section>
          {mount && (
            <Browse
              mount={mount}
              st={st}
              tree={tree}
              trend={trend}
              wide={wide}
              now={now}
              mounts={new Set(list.map((m) => m.mount))}
              onGo={go}
              onMount={openMount}
              update={update}
            />
          )}
        </>
      )}
      <div className="pointer-events-none fixed inset-x-0 bottom-3 z-50 flex flex-col items-center gap-2 px-4">
        {toasts.map((t) => (
          <div
            key={t.id}
            role={t.tone === "error" ? "alert" : "status"}
            className={
              "pointer-events-auto flex max-w-md items-start gap-2 rounded-lg px-3 py-2 text-sm shadow-lg " +
              (t.tone === "error" ? "bg-red-600 text-white" : "bg-slate-900 text-white dark:bg-slate-100 dark:text-slate-900")
            }
          >
            <span className="min-w-0 break-words">{t.text}</span>
            <button className="shrink-0 opacity-80 hover:opacity-100" onClick={() => drop(t.id)} aria-label="Dismiss">
              <X size={16} />
            </button>
          </div>
        ))}
      </div>
    </main>
  );
}

/** Folders the scan gave up on have no size, so no tile: they are named under the treemap. */
function GaveUpNote({ node }: { node: TreeNode }) {
  const g = gaveUpBelow(node);
  if (!g.length) return null;
  return (
    <p className="mt-1 text-[11px] text-amber-700 dark:text-amber-400">
      Not drawn, size unknown (the drive did not answer): {g.map((n) => <span key={n.path ?? n.name} className="mr-1.5 font-mono" title={n.path ?? undefined}>{n.name}</span>)}
    </p>
  );
}

type BrowseProps = {
  mount: Mount;
  st: StorageState;
  tree: ReturnType<typeof useTree>;
  trend: ReturnType<typeof useTrend>;
  wide: boolean;
  now: number;
  mounts: Set<string>;
  onGo: (path: string) => void;
  onMount: (mount: string) => void;
  update: (patch: Partial<StorageState>, push?: boolean) => void;
};

function Browse({ mount, st, tree, trend, wide, now, mounts, onGo, onMount, update }: BrowseProps) {
  const user = useInstance()?.user ?? "the panel's user";
  const r: TreeResponse | null = tree.data;
  const comparing = st.compare !== "none";
  const showTree = wide || st.view === "treemap";
  const showList = wide || st.view === "list";
  const [showRemoved, setShowRemoved] = useState(false);
  const node = r?.node ?? null;
  const virtualHere = node?.children?.some((c) => c.kind === "virtual") ?? false;

  if (!mount.last_ok) {
    return (
      <section id="browse" className="scroll-mt-16 rounded-lg border border-slate-200 bg-white px-3 py-10 text-center text-sm text-slate-500 dark:border-slate-800 dark:bg-slate-900">
        {mount.mount} has no successful scan yet{mount.scan.state !== "idle" ? ` — the scan is ${mount.scan.state}.` : ". Press Rescan to start one."}
      </section>
    );
  }

  const controls = (
    <div className="flex flex-wrap items-center gap-1.5">
      <select
        className="input h-8 w-auto py-0 pl-2 pr-7 text-xs sm:text-xs"
        value={typeof st.compare === "number" ? "none" : st.compare}
        onChange={(e) => update({ compare: e.target.value as Compare })}
        aria-label="Compare with an older scan"
      >
        {COMPARES.map((c) => (
          <option key={c.key} value={c.key}>
            {c.label}
          </option>
        ))}
        {st.compare === "prev" && <option value="prev">vs previous scan</option>}
      </select>
      <select className="input h-8 w-auto py-0 pl-2 pr-7 text-xs sm:text-xs" value={st.sort} onChange={(e) => update({ sort: e.target.value as SortKey })} aria-label="Sort by">
        {SORTS.map((s) => (
          <option key={s.key} value={s.key}>
            Sort: {s.label}
          </option>
        ))}
      </select>
      {!wide && (
        <div className="inline-flex rounded-md border border-slate-300 p-0.5 dark:border-slate-700" role="group" aria-label="View">
          {(["list", "treemap"] as const).map((v) => {
            const Icon = v === "list" ? List : LayoutDashboard;
            const on = st.view === v;
            return (
              <button
                key={v}
                className={"inline-flex h-7 items-center gap-1 rounded px-2 text-xs " + (on ? "bg-slate-900 text-white dark:bg-slate-100 dark:text-slate-900" : "text-slate-600 dark:text-slate-300")}
                onClick={() => update({ view: v })}
                aria-pressed={on}
              >
                <Icon size={13} /> {v === "list" ? "List" : "Treemap"}
              </button>
            );
          })}
        </div>
      )}
    </div>
  );

  return (
    <section id="browse" className="scroll-mt-16 space-y-2" aria-label={`Browse ${mount.mount}`}>
      <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
        <h2 className="text-sm font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">Browse</h2>
        <span className="text-xs text-slate-500 dark:text-slate-400">
          scan of {dateTime(r?.scan.started ?? mount.last_ok.started)} ({formatAge(now - (r?.scan.finished ?? mount.last_ok.finished ?? mount.last_ok.started))} ago)
          {r?.compare && <> · vs {dateTime(r.compare.started)}</>}
        </span>
        <div className="ml-auto">{controls}</div>
      </div>

      <div className="rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900">
        <div className="space-y-2 border-b border-slate-200 px-3 py-2 dark:border-slate-800">
          <Breadcrumbs crumbs={r?.crumbs ?? [{ name: mount.mount, path: mount.mount }]} onGo={onGo} />
          {node && (
            <div className="flex flex-wrap items-baseline gap-x-3 gap-y-0.5 text-xs text-slate-500 dark:text-slate-400">
              <span className="text-base font-semibold tabular-nums text-slate-900 dark:text-slate-100">{formatBytes(node.size)}</span>
              {node.files != null && <span className="tabular-nums">{formatCount(node.files)} files</span>}
              {node.dirs != null && <span className="tabular-nums">{formatCount(node.dirs)} folders</span>}
              {node.mtime != null && <span>changed {formatAge(now - node.mtime)} ago</span>}
            </div>
          )}
          {comparing && r && !r.compare && (
            <p className="text-xs text-amber-700 dark:text-amber-400">No scan old enough to compare with ({COMPARES.find((c) => c.key === st.compare)?.label ?? `scan ${st.compare}`}).</p>
          )}
          {virtualHere && <p className="text-xs text-violet-700 dark:text-violet-300">Not readable as {user}; the rows below are sizes reported by docker (estimates, shared image layers counted once).</p>}
          <FolderTrend points={trend.data?.points ?? null} loading={trend.loading} error={trend.error} />
        </div>

        {tree.error ? (
          <div className="px-3 py-8 text-center text-sm">
            <p className="text-red-600 dark:text-red-400">{tree.error}</p>
            {tree.status === 404 && st.path && (
              <button className="btn mt-3 h-8 text-xs" onClick={() => onGo(mount.mount)}>
                Go to {mount.mount}
              </button>
            )}
          </div>
        ) : !node ? (
          <div className="px-3 py-10 text-center text-sm text-slate-500">Loading…</div>
        ) : (
          <div className={wide ? "grid grid-cols-[minmax(0,11fr)_minmax(0,9fr)] gap-0" : ""}>
            {showList && (
              <div className={"min-w-0 transition-opacity " + (tree.loading ? "opacity-60" : "")}>
                <DrillList node={node} sort={st.sort} comparing={comparing && !!r?.compare} mounts={mounts} now={now} onDrill={onGo} onMount={onMount} />
              </div>
            )}
            {showTree && (
              <div className={"min-w-0 p-2 " + (wide ? "border-l border-slate-200 dark:border-slate-800" : "")}>
                <div className={wide ? "sticky top-16" : ""}>
                  <Treemap node={node} onDrill={onGo} height={wide ? 560 : 440} />
                  <GaveUpNote node={node} />
                </div>
              </div>
            )}
          </div>
        )}
      </div>

      {comparing && r?.compare && r.removed.length > 0 && (
        <div className="rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900">
          <button className="flex w-full items-center gap-2 px-3 py-2 text-left text-sm" onClick={() => setShowRemoved((v) => !v)} aria-expanded={showRemoved}>
            <Trash2 size={14} className="text-slate-400" />
            <span className="font-medium">
              Removed since {dateTime(r.compare.started)} ({r.removed.length})
            </span>
            <span className="ml-auto shrink-0 whitespace-nowrap text-xs tabular-nums text-slate-500">−{formatBytes(r.removed.reduce((a, x) => a + x.size, 0))}</span>
          </button>
          {showRemoved && (
            <ul className="divide-y divide-slate-100 border-t border-slate-200 dark:divide-slate-800/70 dark:border-slate-800">
              {r.removed.map((x) => (
                <li key={x.name} className="flex items-center gap-2 px-3 py-1.5 text-sm">
                  <span className="min-w-0 truncate text-slate-500 line-through dark:text-slate-400">{x.name}</span>
                  <span className="ml-auto shrink-0 tabular-nums text-slate-500">{formatBytes(x.size)}</span>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </section>
  );
}
