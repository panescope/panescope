// Folder listing (D62): dirs first, name / size / modified, symlinks marked with
// their target (and "outside" when they leave the root), per-row menu.
import { Download, File, FileText, Film, Folder, FolderSymlink, Image, Link2, MoreVertical, Music, Pencil, TerminalSquare, Trash2 } from "lucide-react";
import { filesApi, type Entry } from "../../api/files";
import { Menu, MenuItem, MenuSep } from "../../components/Menu";
import { formatAge, formatBytes } from "../../lib/format";
import { fileKind, isDirLike, joinRel } from "./filesModel";
import { Badge } from "./ui";

export type RowAction = "open" | "rename" | "delete" | "session";

function EntryIcon({ e }: { e: Entry }) {
  const p = { size: 16, className: "shrink-0" } as const;
  if (e.type === "symlink") {
    if (e.target_type === "dir") return <FolderSymlink {...p} className="shrink-0 text-sky-600 dark:text-sky-400" />;
    return <Link2 {...p} className={"shrink-0 " + (e.target_type === "missing" ? "text-red-500" : "text-slate-500")} />;
  }
  if (e.type === "dir") return <Folder {...p} className="shrink-0 text-sky-600 dark:text-sky-400" fill="currentColor" fillOpacity={0.15} />;
  if (e.type === "other") return <File {...p} className="shrink-0 text-slate-400" />;
  const k = fileKind(e.name);
  if (k === "image" || k === "tiff" || k === "heic") return <Image {...p} className="shrink-0 text-violet-600 dark:text-violet-400" />;
  if (k === "video" || k === "transcode") return <Film {...p} className="shrink-0 text-rose-600 dark:text-rose-400" />;
  if (k === "audio") return <Music {...p} className="shrink-0 text-amber-600 dark:text-amber-400" />;
  if (k === "markdown") return <FileText {...p} className="shrink-0 text-emerald-600 dark:text-emerald-400" />;
  return <File {...p} className="shrink-0 text-slate-500 dark:text-slate-400" />;
}

type Props = {
  dir: string;
  entries: Entry[];
  selected: string | null;
  now: number;
  onOpen: (e: Entry) => void;
  onAction: (a: RowAction, e: Entry) => void;
};

export function FileList({ dir, entries, selected, now, onOpen, onAction }: Props) {
  return (
    <ul className="divide-y divide-slate-100 dark:divide-slate-800/70" aria-label="Folder contents">
      {entries.map((e) => {
        const rel = joinRel(dir, e.name);
        const dirLike = isDirLike(e);
        const sel = rel === selected;
        const openable = e.type !== "other" && !(e.type === "symlink" && (e.target_type === "missing" || e.target_type === "other"));
        return (
          <li key={e.name} className={"flex items-center gap-1 pr-1 " + (sel ? "bg-sky-50 dark:bg-sky-950/40" : "hover:bg-slate-50 dark:hover:bg-slate-800/40")}>
            <button className="flex min-w-0 flex-1 items-center gap-2 py-2 pl-3 text-left disabled:cursor-default" onClick={() => onOpen(e)} disabled={!openable} title={rel}>
              <EntryIcon e={e} />
              <span className="min-w-0 flex-1">
                <span className="flex min-w-0 items-center gap-1.5">
                  <span className={"min-w-0 truncate text-sm " + (dirLike ? "font-medium" : "font-mono text-[13px]") + (e.hidden ? " text-slate-500 dark:text-slate-400" : "")}>{e.name}</span>
                  {e.outside && (
                    <Badge tone="violet" title="The link leads outside the projects root">
                      outside
                    </Badge>
                  )}
                  {e.target_type === "missing" && <Badge tone="bad">broken</Badge>}
                </span>
                {e.type === "symlink" && e.target && <span className="block truncate font-mono text-[11px] text-slate-500 dark:text-slate-400">→ {e.target}</span>}
              </span>
              <span className="w-[4.5rem] shrink-0 text-right text-xs tabular-nums text-slate-600 dark:text-slate-400">{e.type === "dir" || e.size == null ? "" : formatBytes(e.size)}</span>
              <span className="w-9 shrink-0 text-right text-[11px] tabular-nums text-slate-500" title={new Date(e.mtime * 1000).toLocaleString()}>
                {formatAge(now - e.mtime)}
              </span>
            </button>
            <Menu label={`Actions for ${e.name}`} button={<MoreVertical size={16} />}>
              {(close) => (
                <>
                  {openable && (
                    <MenuItem icon={dirLike ? <Folder size={15} /> : <FileText size={15} />} onClick={() => (close(), onOpen(e))}>
                      Open
                    </MenuItem>
                  )}
                  {!dirLike && openable && (
                    <a role="menuitem" className="flex w-full items-center gap-2 px-3 py-2 text-left hover:bg-slate-100 dark:hover:bg-slate-800" href={filesApi.downloadUrl(rel)} download={e.name} onClick={close}>
                      <span className="inline-flex w-4 justify-center opacity-80">
                        <Download size={15} />
                      </span>
                      Download
                    </a>
                  )}
                  {dirLike && (
                    <MenuItem icon={<TerminalSquare size={15} />} onClick={() => (close(), onAction("session", e))}>
                      New tmux session here
                    </MenuItem>
                  )}
                  <MenuItem icon={<Pencil size={15} />} onClick={() => (close(), onAction("rename", e))}>
                    Rename
                  </MenuItem>
                  <MenuSep />
                  <MenuItem danger icon={<Trash2 size={15} />} onClick={() => (close(), onAction("delete", e))}>
                    Delete…
                  </MenuItem>
                </>
              )}
            </Menu>
          </li>
        );
      })}
    </ul>
  );
}
