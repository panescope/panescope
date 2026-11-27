// The drill-down list (D46): name, share-of-parent bar, size, delta badge,
// files, last modified. Every NodeKind looks different: folders drill in,
// file leaves, folded "smaller folders" / "small files", denied (lock, no
// access), nested mounts (link to that mount) and docker's virtual rows.
import { useState } from "react";
import { useInstance } from "../../state/instance";
import { Boxes, ChevronRight, CircleSlash, File, Files, Folder, FolderTree, HardDrive, Lock } from "lucide-react";
import type { TreeNode } from "../../api/storage";
import { formatAge, formatBytes } from "../../lib/format";
import { useShell } from "../../shell";
import { PALETTE } from "../system/chartModel";
import { displayName, formatCount, formatDelta, isDrillable, shareBase, shareOf, sortChildren, type SortKey } from "./storageModel";

type Props = {
  node: TreeNode;
  sort: SortKey;
  comparing: boolean;
  mounts: Set<string>;
  now: number;
  onDrill: (path: string) => void;
  onMount: (mount: string) => void;
};

export function DeltaBadge({ delta }: { delta: number | null | undefined }) {
  const d = formatDelta(delta);
  if (!d) return null;
  const cls =
    d.tone === "up"
      ? "bg-amber-100 text-amber-800 dark:bg-amber-900/40 dark:text-amber-300"
      : d.tone === "down"
        ? "bg-emerald-100 text-emerald-800 dark:bg-emerald-900/40 dark:text-emerald-300"
        : d.tone === "new"
          ? "bg-sky-100 text-sky-800 dark:bg-sky-900/40 dark:text-sky-300"
          : "text-slate-400";
  return <span className={"shrink-0 whitespace-nowrap rounded px-1 text-[11px] font-medium tabular-nums " + cls}>{d.text}</span>;
}

function KindIcon({ n }: { n: TreeNode }) {
  const p = { size: 15, className: "shrink-0" } as const;
  switch (n.kind) {
    case "dir":
      return <Folder {...p} className="shrink-0 text-sky-600 dark:text-sky-400" fill="currentColor" fillOpacity={0.15} />;
    case "file":
      return <File {...p} className="shrink-0 text-slate-500 dark:text-slate-400" />;
    case "other_dirs":
      return <FolderTree {...p} className="shrink-0 text-slate-400" />;
    case "small_files":
      return <Files {...p} className="shrink-0 text-slate-400" />;
    case "denied":
      return <Lock {...p} className="shrink-0 text-amber-600 dark:text-amber-400" />;
    case "mount":
      return <HardDrive {...p} className="shrink-0 text-violet-600 dark:text-violet-400" />;
    case "virtual":
      return <Boxes {...p} className="shrink-0 text-violet-600 dark:text-violet-400" />;
    case "gave_up":
      return <CircleSlash {...p} className="shrink-0 text-amber-600 dark:text-amber-400" />;
  }
}

function barStyle(n: TreeNode, dark: boolean): React.CSSProperties {
  const pal = dark ? PALETTE.dark : PALETTE.light;
  const grey = dark ? "#475569" : "#94a3b8";
  switch (n.kind) {
    case "dir":
      return { background: pal[0] };
    case "file":
      return { background: grey };
    case "other_dirs":
    case "small_files":
      return { background: `repeating-linear-gradient(135deg, ${grey} 0 3px, transparent 3px 6px)` };
    case "denied":
      return { background: n.size != null ? pal[6] : pal[3] }; // with docker's numbers: docker violet
    case "virtual":
      return { background: pal[6] };
    default:
      return { background: grey };
  }
}

function Row({ n, base, depth, p, expanded, onToggle }: { n: TreeNode; base: number; depth: number; p: Props; expanded: boolean; onToggle: () => void }) {
  const user = useInstance()?.user ?? "the panel's user";
  const { dark } = useShell();
  const drill = isDrillable(n);
  const mountLink = n.kind === "mount" && n.path && p.mounts.has(n.path) ? n.path : null;
  const expandable = n.kind === "virtual" && (n.children?.length ?? 0) > 0;
  const share = shareOf(n, base);
  const synthetic = n.kind === "other_dirs" || n.kind === "small_files";
  const act = drill ? () => p.onDrill(n.path!) : mountLink ? () => p.onMount(mountLink) : expandable ? onToggle : undefined;

  const badge =
    n.kind === "gave_up" ? (
      <span className="shrink-0 rounded bg-amber-100 px-1 text-[10px] font-medium text-amber-800 dark:bg-amber-900/40 dark:text-amber-300">gave up</span>
    ) : n.kind === "denied" ? (
      <span className="shrink-0 rounded bg-amber-100 px-1 text-[10px] font-medium text-amber-800 dark:bg-amber-900/40 dark:text-amber-300">no access</span>
    ) : n.kind === "mount" ? (
      <span className="shrink-0 rounded bg-violet-100 px-1 text-[10px] font-medium text-violet-800 dark:bg-violet-900/40 dark:text-violet-300">
        {mountLink ? "mount" : "other fs"}
      </span>
    ) : n.kind === "virtual" ? (
      <span className="shrink-0 whitespace-nowrap rounded bg-violet-100 px-1 text-[10px] font-medium text-violet-800 dark:bg-violet-900/40 dark:text-violet-300" title="Size reported by docker (estimate)">
        <span className="sm:hidden">docker</span>
        <span className="hidden sm:inline">reported by docker</span>
      </span>
    ) : null;

  const sizeText = n.size == null ? "—" : n.kind === "mount" ? "" : formatBytes(n.size);
  const body = (
    <>
      <div className="flex min-w-0 items-center gap-1.5">
        <KindIcon n={n} />
        <span
          className={
            "min-w-0 truncate text-sm " +
            (synthetic ? "italic text-slate-500 dark:text-slate-400" : n.kind === "file" ? "font-mono text-[13px]" : n.kind === "denied" ? "text-slate-600 dark:text-slate-300" : "font-medium")
          }
          title={n.path ?? displayName(n)}
        >
          {displayName(n)}
        </span>
        {badge}
        <span className="ml-auto flex shrink-0 items-center gap-1.5 pl-1">
          {p.comparing && n.kind !== "mount" && n.size != null && <DeltaBadge delta={n.delta} />}
          <span className="w-[4.5rem] text-right text-sm font-semibold tabular-nums">{sizeText}</span>
          <span className="flex w-4 justify-center">
            {(drill || mountLink) && <ChevronRight size={15} className="text-slate-400" />}
            {expandable && <ChevronRight size={15} className={"text-slate-400 transition-transform " + (expanded ? "rotate-90" : "")} />}
          </span>
        </span>
      </div>
      <div className="mt-1 flex min-w-0 items-center gap-2 pl-[21px] pr-[22px]">
        <div className="h-1.5 min-w-0 flex-1 overflow-hidden rounded-full bg-slate-100 dark:bg-slate-800">
          {share > 0 && <div className="h-full rounded-full" style={{ width: `${Math.max(share * 100, 0.8)}%`, ...barStyle(n, dark) }} />}
        </div>
        <span className="w-9 shrink-0 text-right text-[11px] tabular-nums text-slate-500 dark:text-slate-400">{n.size != null && n.kind !== "mount" ? `${share >= 0.095 ? Math.round(share * 100) : (share * 100).toFixed(1)}%` : ""}</span>
        <span className="hidden w-24 shrink-0 text-right text-[11px] tabular-nums text-slate-500 dark:text-slate-400 sm:block">
          {n.files != null && n.kind !== "file" && n.kind !== "mount" ? `${formatCount(n.files)} files` : ""}
        </span>
        <span className="w-10 shrink-0 text-right text-[11px] tabular-nums text-slate-500 dark:text-slate-400" title={n.mtime ? `newest change ${new Date(n.mtime * 1000).toLocaleString()}` : undefined}>
          {n.mtime && n.kind !== "mount" ? formatAge(p.now - n.mtime) : ""}
        </span>
      </div>
      {n.kind === "gave_up" && <div className="mt-0.5 pl-[21px] text-[11px] text-slate-500 dark:text-slate-400">The drive did not answer while this folder was read: size unknown. It is tried again at the next scan.</div>}
      {n.kind === "denied" && n.size == null && <div className="mt-0.5 pl-[21px] text-[11px] text-slate-500 dark:text-slate-400">Unreadable as {user}: size unknown (part of “unaccounted”).</div>}
    </>
  );
  const cls = "block w-full py-2 pr-2 text-left " + (act ? "hover:bg-slate-50 dark:hover:bg-slate-800/50" : "");
  return (
    <div style={{ paddingLeft: 8 + depth * 18 }} className={depth ? "bg-slate-50/60 dark:bg-slate-900/40" : ""}>
      {act ? (
        <button className={cls} onClick={act} aria-expanded={expandable ? expanded : undefined}>
          {body}
        </button>
      ) : (
        <div className={cls}>{body}</div>
      )}
    </div>
  );
}

export function DrillList(p: Props) {
  const [open, setOpen] = useState<Set<string>>(new Set());
  const kids = sortChildren(p.node.children ?? [], p.sort);
  const base = shareBase(p.node);
  if (!kids.length) return <div className="px-3 py-8 text-center text-sm text-slate-500">Nothing kept below this folder (everything here is smaller than 32 MiB).</div>;
  const toggle = (k: string) =>
    setOpen((s) => {
      const n = new Set(s);
      if (n.has(k)) n.delete(k);
      else n.add(k);
      return n;
    });
  return (
    <div className="divide-y divide-slate-100 dark:divide-slate-800/70">
      {kids.map((n, i) => {
        const key = n.path ?? `${n.kind}:${n.name}:${i}`;
        const isOpen = open.has(key);
        return (
          <div key={key}>
            <Row n={n} base={base} depth={0} p={p} expanded={isOpen} onToggle={() => toggle(key)} />
            {isOpen &&
              sortChildren(n.children ?? [], p.sort).map((c, j) => (
                <Row key={`${key}/${c.name}:${j}`} n={c} base={shareBase(n)} depth={1} p={p} expanded={false} onToggle={() => undefined} />
              ))}
          </div>
        );
      })}
    </div>
  );
}
