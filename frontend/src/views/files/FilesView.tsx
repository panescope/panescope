// File browser (D48–D56, D62): /files?path=<dir>&file=<rel>&edit=1. Phone: the
// folder list, or the open file full width. Laptop (≥ 1024 px): list on the
// left, viewer/editor on the right. Unsaved edits are guarded (beforeunload +
// in-app navigation confirm).
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { knownRoots, urlRoot } from "../../lib/roots";
import { Eye, EyeOff, FilePlus, FolderPlus, RefreshCw, TerminalSquare, Upload } from "lucide-react";
import { filesApi, type ListResult } from "../../api/files";
import { useMediaQuery } from "../../hooks/useMediaQuery";
import { useTicker } from "../../hooks/useTabVisible";
import { storageGet, storageSet } from "../../lib/storage";
import { navigate, qget, setNavigationGuard, useSearch } from "../../router";
import { page } from "../../api/address";
import { useShell } from "../../shell";
import { usePolled } from "../projects/useProjects";
import { Breadcrumbs } from "../storage/Breadcrumbs";
import { DeleteDialog, NameDialog, type NameSpec } from "./FileDialogs";
import { FileList, type RowAction } from "./FileList";
import { FileViewer } from "./FileViewer";
import { baseName, crumbsOf, filesHref, isDirLike, joinRel, parentOf, relError, sortEntries, visibleEntries } from "./filesModel";
import { NewSessionHere, Toasts, useSessionsLink, useToasts } from "./ui";
import { UploadQueue, useUploads } from "./UploadQueue";
import type { Entry } from "../../api/files";

const HIDDEN_KEY = "panescope.files.hidden";

/** Height of the sticky app header (the viewer fills the rest of the screen). */
function useHeaderHeight(): number {
  const [h, setH] = useState(56);
  useEffect(() => {
    const el = document.querySelector("header");
    if (!el) return;
    const ro = new ResizeObserver(() => setH(el.getBoundingClientRect().height));
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return h;
}

export default function FilesView() {
  const { health } = useShell();
  const search = useSearch();
  const dirParam = qget(search, "path") ?? "";
  const file = qget(search, "file");
  const edit = qget(search, "edit") === "1";
  const wide = useMediaQuery("(min-width: 1024px)");
  const headerH = useHeaderHeight();
  const now = useTicker(30_000);
  const [showHidden, setShowHidden] = useState(() => storageGet(HIDDEN_KEY) === "1");
  const pathErr = relError(dirParam) ?? (file !== null ? relError(file) : null);
  const dir = pathErr ? "" : dirParam;
  const listing = usePolled<ListResult>(pathErr ? null : `dir|${dir}`, 30_000, () => filesApi.list(dir));
  const { toasts, push, drop } = useToasts();
  const sessionsLink = useSessionsLink();
  const [nameSpec, setNameSpec] = useState<NameSpec | null>(null);
  const [toDelete, setToDelete] = useState<Entry | null>(null);
  const [sessionRel, setSessionRel] = useState<string | null>(null);
  const [dragOver, setDragOver] = useState(false);
  const uploadInput = useRef<HTMLInputElement>(null);
  const uploads = useUploads(
    useCallback(
      (d: string) => {
        if (d === dir) listing.refresh();
      },
      [dir, listing.refresh],
    ),
  );

  useEffect(() => {
    document.title = `${file ? baseName(file) : dir ? baseName(dir) : "Files"} · Panescope`;
    return () => {
      document.title = "Panescope";
    };
  }, [dir, file]);

  // Leave guard while the editor has unsaved changes (D62).
  const dirty = useRef(false);
  const [dirtyState, setDirtyState] = useState(false);
  const onDirty = useCallback((d: boolean) => {
    dirty.current = d;
    setDirtyState(d);
  }, []);
  useEffect(() => {
    if (!dirtyState || !file) return;
    const before = (e: BeforeUnloadEvent) => {
      e.preventDefault();
      e.returnValue = "";
    };
    window.addEventListener("beforeunload", before);
    setNavigationGuard((url) => {
      if (!dirty.current) return true;
      const u = new URL(url, window.location.href);
      if (u.pathname === page("/files") && u.searchParams.get("file") === file) return true; // same file stays open
      return window.confirm(`Discard unsaved changes to ${baseName(file)}?`);
    });
    return () => {
      window.removeEventListener("beforeunload", before);
      setNavigationGuard(null);
    };
  }, [dirtyState, file]);

  const entries = useMemo(() => sortEntries(visibleEntries(listing.data?.entries ?? [], showHidden)), [listing.data, showHidden]);
  const hiddenCount = (listing.data?.entries.length ?? 0) - visibleEntries(listing.data?.entries ?? [], false).length;
  const openEntry = file && parentOf(file) === dir ? listing.data?.entries.find((e) => joinRel(dir, e.name) === file) ?? null : null;

  const goDir = useCallback((d: string) => navigate(filesHref(search, d, wide ? qget(search, "file") : null, wide && qget(search, "edit") === "1")), [search, wide]);
  const open = (e: Entry) => {
    const rel = joinRel(dir, e.name);
    if (isDirLike(e)) goDir(rel);
    else navigate(filesHref(search, dir, rel));
  };
  const closeFile = useCallback(() => navigate(filesHref(search, dir)), [search, dir]);
  const onDirectory = useCallback((rel: string) => navigate(filesHref(search, rel), { replace: true }), [search]);

  const onAction = (a: RowAction, e: Entry) => {
    const rel = joinRel(dir, e.name);
    if (a === "open") open(e);
    else if (a === "rename") setNameSpec({ kind: "rename", path: rel });
    else if (a === "delete") setToDelete(e);
    else if (a === "session") setSessionRel(rel);
  };

  const toggleHidden = () => {
    setShowHidden(!showHidden);
    storageSet(HIDDEN_KEY, showHidden ? "0" : "1");
  };

  const unreachable = health.state === "unreachable";
  const viewer = file !== null && !pathErr;
  const listPane = (
    <div
      className={"relative flex min-w-0 flex-col bg-white dark:bg-slate-900 " + (wide && viewer ? "border-r border-slate-200 dark:border-slate-800" : "rounded-lg border border-slate-200 dark:border-slate-800")}
      style={wide && viewer ? { height: `calc(100dvh - ${headerH}px)` } : undefined}
      onDragOver={(e) => {
        if (!e.dataTransfer.types.includes("Files")) return;
        e.preventDefault();
        setDragOver(true);
      }}
      onDragLeave={() => setDragOver(false)}
      onDrop={(e) => {
        if (!e.dataTransfer.files.length) return;
        e.preventDefault();
        setDragOver(false);
        uploads.add(dir, e.dataTransfer.files);
      }}
    >
      <div className="space-y-1.5 border-b border-slate-200 px-2 py-2 dark:border-slate-800">
        <div className="px-1">
          <Breadcrumbs crumbs={crumbsOf(dir, urlRoot(search) ?? knownRoots()?.[0]?.name ?? "Projects")} onGo={goDir} />
        </div>
        <div className="flex flex-wrap items-center gap-1">
          <button className="btn h-8 px-2 text-xs" onClick={() => uploadInput.current?.click()} title="Upload files here">
            <Upload size={14} /> Upload
          </button>
          <input
            ref={uploadInput}
            type="file"
            multiple
            hidden
            onChange={(e) => {
              if (e.target.files?.length) uploads.add(dir, e.target.files);
              e.target.value = "";
            }}
          />
          <button className="btn h-8 px-2 text-xs" onClick={() => setNameSpec({ kind: "mkdir", dir })} title="New folder">
            <FolderPlus size={14} /> <span className={wide && viewer ? "hidden" : "hidden sm:inline"}>Folder</span>
          </button>
          <button className="btn h-8 px-2 text-xs" onClick={() => setNameSpec({ kind: "newfile", dir })} title="New file">
            <FilePlus size={14} /> <span className={wide && viewer ? "hidden" : "hidden sm:inline"}>File</span>
          </button>
          <button className="btn h-8 px-2 text-xs" onClick={() => setSessionRel(dir)} title="New tmux session in this folder">
            <TerminalSquare size={14} /> <span className={wide && viewer ? "hidden" : "hidden sm:inline"}>Session here</span>
          </button>
          <div className="ml-auto flex items-center">
            <button
              className={"icon-btn h-8 w-auto gap-1 px-1.5 text-xs " + (showHidden ? "text-amber-600 dark:text-amber-400" : "")}
              onClick={toggleHidden}
              aria-pressed={showHidden}
              title={showHidden ? "Dot files shown — click to hide" : "Show dot files"}
              aria-label="Show dot files"
            >
              {showHidden ? <Eye size={16} /> : <EyeOff size={16} />}
              {hiddenCount > 0 && <span className="tabular-nums">{hiddenCount}</span>}
            </button>
            <button className="icon-btn h-8 w-8" onClick={listing.refresh} title="Refresh" aria-label="Refresh">
              <RefreshCw size={15} className={listing.loading ? "animate-spin" : ""} />
            </button>
          </div>
        </div>
      </div>
      <UploadQueue u={uploads} />
      <div className={"min-h-0 flex-1 " + (wide && viewer ? "overflow-y-auto" : "")}>
        {pathErr ? (
          <p className="px-3 py-10 text-center text-sm text-red-600 dark:text-red-400">Invalid path: {pathErr}</p>
        ) : !listing.data ? (
          <div className="px-3 py-10 text-center text-sm">
            {listing.error ? (
              <>
                <p className="text-red-600 dark:text-red-400">{listing.error}</p>
                {dir && (
                  <button className="btn mt-3 h-8 text-xs" onClick={() => goDir(parentOf(dir))}>
                    Up to {parentOf(dir) || "the projects root"}
                  </button>
                )}
              </>
            ) : (
              <span className="text-slate-500">Loading…</span>
            )}
          </div>
        ) : (
          <>
            {listing.data.real && <p className="border-b border-slate-100 px-3 py-1.5 font-mono text-[11px] text-violet-700 dark:border-slate-800 dark:text-violet-300">→ {listing.data.real}</p>}
            {entries.length === 0 ? (
              <p className="px-3 py-10 text-center text-sm text-slate-500">{hiddenCount ? `Only dot files here (${hiddenCount}).` : "Empty folder."}</p>
            ) : (
              <FileList dir={dir} entries={entries} selected={file} now={now} onOpen={open} onAction={onAction} />
            )}
            {listing.data.truncated && <p className="px-3 py-2 text-xs text-amber-700 dark:text-amber-400">Only the first 5000 entries are listed.</p>}
          </>
        )}
      </div>
      {dragOver && (
        <div className="pointer-events-none absolute inset-0 flex items-center justify-center rounded-lg border-2 border-dashed border-sky-500 bg-sky-50/80 text-sm font-medium text-sky-800 dark:bg-sky-950/70 dark:text-sky-200">
          Drop to upload into {dir || "the projects root"}
        </div>
      )}
    </div>
  );

  return (
    <main className={unreachable ? "opacity-40 grayscale" : ""}>
      {viewer && wide ? (
        <div className="grid grid-cols-[minmax(320px,420px)_minmax(0,1fr)]">
          {listPane}
          <div style={{ height: `calc(100dvh - ${headerH}px)` }} className="min-w-0">
            <FileViewer key={file} rel={file} edit={edit} entry={openEntry} onBack={closeFile} onDirty={onDirty} onSaved={listing.refresh} onDirectory={onDirectory} toast={push} />
          </div>
        </div>
      ) : viewer ? (
        <div style={{ height: `calc(100dvh - ${headerH}px)` }}>
          <FileViewer key={file} rel={file} edit={edit} entry={openEntry} onBack={closeFile} onDirty={onDirty} onSaved={listing.refresh} onDirectory={onDirectory} toast={push} />
        </div>
      ) : (
        <div className="mx-auto max-w-[1100px] px-3 py-3 sm:px-4">{listPane}</div>
      )}

      {nameSpec && (
        <NameDialog
          spec={nameSpec}
          onClose={() => setNameSpec(null)}
          onDone={(rel) => {
            listing.refresh();
            if (nameSpec.kind === "newfile") navigate(filesHref(search, dir, rel, true));
            else if (nameSpec.kind === "rename" && nameSpec.path === file) navigate(filesHref(search, dir, rel), { replace: true });
            else push(nameSpec.kind === "mkdir" ? `Folder ${baseName(rel)} created` : `Renamed to ${baseName(rel)}`, "info");
          }}
        />
      )}
      {toDelete && (
        <DeleteDialog
          dir={dir}
          entry={toDelete}
          onClose={() => setToDelete(null)}
          onDone={(deleted, n) => {
            listing.refresh();
            if (file && (file === deleted || file.startsWith(deleted + "/"))) closeFile();
            push(`Deleted ${baseName(deleted)}${n > 1 ? ` (${n} entries)` : ""}`, "info");
          }}
        />
      )}
      {sessionRel !== null && <NewSessionHere rel={sessionRel} onClose={() => setSessionRel(null)} onCreated={(name, made) => push(`Session ${name} started`, "info", sessionsLink(made))} />}
      <Toasts toasts={toasts} drop={drop} />
    </main>
  );
}
