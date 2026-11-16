// Live top table (GET /api/system/processes): polled every 3 s, only while the
// section is near the viewport and the tab is visible.
import { useEffect, useRef, useState } from "react";
import { Box, Folder, TerminalSquare } from "lucide-react";
import { errorText } from "../../api/client";
import { systemApi, type LiveProc, type LiveProcs, type ProcSort } from "../../api/system";
import { formatBytes, formatCpu, tildify } from "../../lib/format";
import { navigate } from "../../router";
import { paneHref } from "../projects/projectsModel";
import { useTabVisible } from "./data";

const POLL_MS = 3000;
const SORTS: { key: ProcSort; label: string }[] = [
  { key: "cpu", label: "CPU" },
  { key: "rss", label: "RSS" },
  { key: "gpu", label: "GPU" },
];

export function Chip({ icon, children, title, subtle }: { icon?: React.ReactNode; children: React.ReactNode; title?: string; subtle?: boolean }) {
  return (
    <span
      title={title}
      className={
        "inline-flex max-w-[12rem] shrink-0 items-center gap-1 truncate rounded px-1.5 py-px text-[11px] " +
        (subtle ? "border border-dashed border-slate-300 text-slate-500 dark:border-slate-700 dark:text-slate-400" : "bg-slate-100 text-slate-700 dark:bg-slate-800 dark:text-slate-300")
      }
    >
      {icon}
      <span className="truncate">{children}</span>
    </span>
  );
}

/** "lab · ai:1.1" for a pane on a tmux server other than the default. */
export function paneLabel(target: string, server?: string | null): string {
  return server ? `${server} · ${target}` : target;
}

export function ProcChips({ container, pane, project, guessed, gpus, paneServer, paneId }: {
  container: string | null; pane: string | null; project: string | null; guessed: boolean; gpus: number[];
  /** The pane's tmux server when not the default one. */
  paneServer?: string | null;
  /** A live pane's id: the chip opens its terminal (on its own server). */
  paneId?: string | null;
}) {
  if (!container && !pane && !project && !gpus.length) return null;
  return (
    <span className="flex min-w-0 flex-wrap gap-1">
      {gpus.map((g) => (
        <span key={g} className="rounded bg-emerald-600/15 px-1.5 py-px text-[11px] font-medium text-emerald-800 dark:text-emerald-300">
          GPU {g}
        </span>
      ))}
      {project && (
        <Chip icon={<Folder size={11} />} subtle={guessed} title={guessed ? `project ${project} (guessed from the command line)` : `project ${project}`}>
          {project}
          {guessed ? "?" : ""}
        </Chip>
      )}
      {container && (
        <Chip icon={<Box size={11} />} title={`container ${container}`}>
          {container}
        </Chip>
      )}
      {pane && !paneId && (
        <Chip icon={<TerminalSquare size={11} />} title={`tmux pane ${paneLabel(pane, paneServer)}`}>
          {paneLabel(pane, paneServer)}
        </Chip>
      )}
      {pane && paneId && (
        // a span, not a link: the row around it is a button
        <span
          className="cursor-pointer hover:opacity-80"
          data-pane-link={paneHref("", paneId, paneServer)}
          onClick={(e) => {
            e.stopPropagation();
            navigate(paneHref(window.location.search, paneId, paneServer));
            window.scrollTo(0, 0);
          }}
        >
          <Chip icon={<TerminalSquare size={11} />} title={`tmux pane ${paneLabel(pane, paneServer)} — open the terminal`}>
            {paneLabel(pane, paneServer)}
          </Chip>
        </span>
      )}
    </span>
  );
}

function ProcRow({ p }: { p: LiveProc }) {
  const [open, setOpen] = useState(false);
  return (
    <button className="block w-full px-3 py-1.5 text-left hover:bg-slate-50 dark:hover:bg-slate-800/50" onClick={() => setOpen((o) => !o)} aria-expanded={open}>
      <div className="flex items-start gap-2">
        <div className="min-w-0 flex-1">
          <div className="flex min-w-0 items-baseline gap-1.5">
            <span className="truncate font-mono text-sm font-medium">{p.name}</span>
            <span className="shrink-0 text-[11px] text-slate-500">
              {p.user} · {p.pid}
            </span>
          </div>
          <div className={"font-mono text-[11px] text-slate-500 dark:text-slate-400 " + (open ? "whitespace-pre-wrap break-all" : "truncate")} title={p.cmdline}>
            {p.cmdline}
          </div>
          {open && p.cwd && <div className="truncate font-mono text-[11px] text-slate-500">cwd {tildify(p.cwd)}</div>}
          <div className="mt-0.5">
            <ProcChips container={p.container} pane={p.pane?.target ?? null} paneId={p.pane?.id ?? null} paneServer={p.pane?.server ?? null} project={p.project?.name ?? null} guessed={!!p.project?.guessed} gpus={p.gpus} />
          </div>
        </div>
        <span className="w-12 shrink-0 text-right text-xs tabular-nums sm:w-14">{formatCpu(p.cpu)}</span>
        <span className="w-16 shrink-0 text-right text-xs tabular-nums sm:w-20">{formatBytes(p.rss)}</span>
        <span className="hidden w-20 shrink-0 text-right text-xs tabular-nums sm:block">{p.gpu_mem ? formatBytes(p.gpu_mem) : p.gpu_mem === null ? "n/a" : "—"}</span>
      </div>
    </button>
  );
}

export function TopProcesses({ active, users }: { active: boolean; users: string[] }) {
  const visible = useTabVisible();
  const [sort, setSort] = useState<ProcSort>("cpu");
  const [user, setUser] = useState("");
  const [data, setData] = useState<LiveProcs | null>(null);
  const [error, setError] = useState<string | null>(null);
  const seq = useRef(0);

  useEffect(() => {
    if (!active || !visible) return;
    let stop = false;
    const poll = async () => {
      const my = ++seq.current;
      try {
        const r = await systemApi.processes({ sort, limit: 50, user: user || undefined });
        if (stop || my !== seq.current) return;
        setData(r);
        setError(null);
      } catch (e) {
        if (!stop) setError(errorText(e));
      }
    };
    void poll();
    const t = setInterval(() => void poll(), POLL_MS);
    return () => {
      stop = true;
      clearInterval(t);
    };
  }, [active, visible, sort, user]);

  return (
    <div className="overflow-hidden rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900">
      <div className="flex flex-wrap items-center gap-2 border-b border-slate-200 px-3 py-2 dark:border-slate-800">
        <h3 className="mr-auto text-sm font-semibold">Live top</h3>
        <div className="inline-flex rounded-md border border-slate-300 p-0.5 dark:border-slate-700" role="group" aria-label="Sort by">
          {SORTS.map((s) => (
            <button
              key={s.key}
              className={"rounded px-2 py-0.5 text-xs " + (sort === s.key ? "bg-sky-600 font-medium text-white" : "text-slate-600 dark:text-slate-300")}
              aria-pressed={sort === s.key}
              onClick={() => setSort(s.key)}
            >
              {s.label}
            </button>
          ))}
        </div>
        <select className="input h-7 px-1.5 py-0 text-xs sm:text-xs" value={user} onChange={(e) => setUser(e.target.value)} aria-label="Filter by user">
          <option value="">all users</option>
          {users.map((u) => (
            <option key={u} value={u}>
              {u}
            </option>
          ))}
        </select>
      </div>
      <div className="flex items-center gap-2 border-b border-slate-100 px-3 py-1 text-[11px] font-medium uppercase tracking-wide text-slate-500 dark:border-slate-800">
        <span className="flex-1">process</span>
        <span className="w-12 text-right sm:w-14">cpu</span>
        <span className="w-16 text-right sm:w-20">rss</span>
        <span className="hidden w-20 text-right sm:block">gpu mem</span>
      </div>
      {error && <p className="px-3 py-2 text-xs text-red-600 dark:text-red-400">{error}</p>}
      {!data && !error && <p className="px-3 py-6 text-center text-xs text-slate-500">{active ? "Loading…" : ""}</p>}
      {data && (
        <div className="max-h-[32rem] divide-y divide-slate-100 overflow-y-auto dark:divide-slate-800/70">
          {data.procs.length === 0 && <p className="px-3 py-6 text-center text-xs text-slate-500">No processes.</p>}
          {data.procs.map((p) => (
            <ProcRow key={`${p.pid}-${p.start_time}`} p={p} />
          ))}
        </div>
      )}
    </div>
  );
}
