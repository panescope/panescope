// The viewer / editor pane (D51–D53, D56, D60, D62). Text opens read-only
// (Edit button → &edit=1), markdown renders with a Rendered / Source toggle,
// raster images preview inline through /api/files/raw, binary or too large →
// info + Download. Saves carry base = the loaded version; a 409 opens the
// ConflictDialog and the user's text survives it.
import { lazy, Suspense, useCallback, useEffect, useRef, useState } from "react";
import { AlertTriangle, ArrowLeft, Check, Download, Eye, FileCode2, Pencil, Save, WrapText, X } from "lucide-react";
import { ApiError } from "../../api/client";
import { filesApi, fileErrorText, type Entry, type FileVersion, type TextFile } from "../../api/files";
import { formatAge, formatBytes } from "../../lib/format";
import { storageGet, storageSet } from "../../lib/storage";
import { setQuery } from "../../router";
import { useShell } from "../../shell";
import { useInstance } from "../../state/instance";
import { ConflictDialog } from "./ConflictDialog";
import type { EditorHandle } from "./Editor";
import { baseName, fileKind, languageOf, lineEnding, parentOf } from "./filesModel";
import { Markdown } from "./Markdown";

const Editor = lazy(() => import("./Editor"));
const WRAP_KEY = "panescope.files.wrap";

type Load = { f: TextFile } | { err: string; status: number } | null;

type Props = {
  rel: string;
  edit: boolean;
  entry: Entry | null;
  onBack: () => void;
  onDirty: (dirty: boolean) => void;
  onSaved: () => void;
  onDirectory: (rel: string) => void;
  toast: (text: string, tone?: "error" | "info") => void;
};

export function FileViewer({ rel, edit, entry, onBack, onDirty, onSaved, onDirectory, toast }: Props) {
  const { dark } = useShell();
  const owner = useInstance()?.user ?? "the panel's user";
  const name = baseName(rel);
  const kind = fileKind(name);
  const [load, setLoad] = useState<Load>(null);
  const [n, setN] = useState(0); // reload counter (remounts the editor)
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveErr, setSaveErr] = useState<string | null>(null);
  const [conflict, setConflict] = useState<{ current: FileVersion | null } | null>(null);
  const [mdMode, setMdMode] = useState<"rendered" | "source">("rendered");
  const [wrap, setWrap] = useState(() => storageGet(WRAP_KEY) !== "0");
  const [imgFailed, setImgFailed] = useState(false);
  const ed = useRef<EditorHandle>(null);

  const markDirty = useCallback(
    (d: boolean) => {
      setDirty(d);
      onDirty(d);
    },
    [onDirty],
  );

  useEffect(() => {
    if (kind === "image") return;
    let stop = false;
    setLoad(null);
    filesApi.text(rel).then(
      (f) => !stop && setLoad({ f }),
      (e) => {
        if (stop) return;
        const status = e instanceof ApiError ? e.status : 0;
        if (status === 422 && /director/i.test(e.message)) onDirectory(rel);
        setLoad({ err: fileErrorText(e), status });
      },
    );
    return () => {
      stop = true;
    };
  }, [rel, kind, n, onDirectory]);

  // Leaving the viewer (another file, unmount) clears the dirty flag upstream.
  useEffect(() => () => onDirty(false), [onDirty]);

  const f = load && "f" in load ? load.f : null;
  const editable = !!f && f.writable;
  const editing = edit && editable;
  const eol = f ? lineEnding(f.content) : "lf";

  const save = useCallback(
    async (force = false) => {
      if (!f || !ed.current || saving) return;
      const text = ed.current.getText();
      setSaving(true);
      setSaveErr(null);
      try {
        const r = await filesApi.save(rel, text, f.version, force);
        if (r.ok) {
          setLoad({ f: { ...f, ...r.version, content: text } });
          ed.current?.markSaved(text);
          setConflict(null);
          toast(`Saved ${name}`, "info");
          onSaved();
        } else setConflict({ current: r.current });
      } catch (e) {
        setSaveErr(fileErrorText(e));
      } finally {
        setSaving(false);
      }
    },
    [f, rel, saving, name, toast, onSaved],
  );

  // Ctrl/Cmd-S anywhere on the page while editing (not only inside the editor):
  // never the browser's "Save page".
  const saveRef = useRef(save);
  saveRef.current = save;
  useEffect(() => {
    if (!editing) return;
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === "s") {
        e.preventDefault();
        if (!(e.target as Element | null)?.closest?.(".cm-editor")) void saveRef.current();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [editing]);

  const reload = () => {
    setConflict(null);
    markDirty(false);
    setN((x) => x + 1);
  };

  const setEdit = (on: boolean) => {
    if (!on && dirty && !window.confirm(`Discard unsaved changes to ${name}?`)) return;
    if (!on && dirty) reload();
    setQuery({ edit: on ? 1 : null });
  };

  const download = (
    <a className="btn h-8 px-2 text-xs" href={filesApi.downloadUrl(rel)} download={name} title="Download">
      <Download size={14} /> <span className="hidden sm:inline">Download</span>
    </a>
  );

  const size = f?.size ?? entry?.size ?? null;
  const mtime = f?.mtime ?? entry?.mtime ?? null;
  const showEditor = !!f && (kind !== "markdown" || editing || mdMode === "source");

  return (
    <div className="flex h-full min-h-0 flex-col bg-white dark:bg-slate-900">
      <div className="flex min-w-0 items-center gap-1 border-b border-slate-200 px-2 py-1.5 dark:border-slate-800">
        <button className="icon-btn shrink-0" onClick={onBack} aria-label="Close file" title="Back to the folder">
          <ArrowLeft size={18} />
        </button>
        <div className="min-w-0 flex-1">
          <div className="flex min-w-0 items-center gap-1.5">
            <span className="min-w-0 truncate font-mono text-sm font-semibold" title={rel}>
              {name}
            </span>
            {dirty && <span className="h-2 w-2 shrink-0 rounded-full bg-amber-500" title="Unsaved changes" aria-label="Unsaved changes" />}
          </div>
          <div className="truncate text-[11px] text-slate-500 dark:text-slate-400">
            {size != null && formatBytes(size)}
            {mtime != null && ` · modified ${formatAge(Date.now() / 1000 - mtime)} ago`}
            {f?.real && <> · → <span className="font-mono">{f.real}</span></>}
            {f && !f.writable && " · read-only"}
            {f && eol !== "lf" && ` · ${eol === "crlf" ? "CRLF" : "mixed line endings"}`}
          </div>
        </div>
        {f && kind === "markdown" && !editing && (
          <div className="inline-flex shrink-0 rounded-md border border-slate-300 p-0.5 dark:border-slate-700" role="group" aria-label="Markdown view">
            {(["rendered", "source"] as const).map((m) => (
              <button
                key={m}
                className={"inline-flex h-7 items-center gap-1 rounded px-1.5 text-xs " + (mdMode === m ? "bg-slate-900 text-white dark:bg-slate-100 dark:text-slate-900" : "text-slate-600 dark:text-slate-300")}
                onClick={() => setMdMode(m)}
                aria-pressed={mdMode === m}
                title={m === "rendered" ? "Rendered" : "Source"}
              >
                {m === "rendered" ? <Eye size={13} /> : <FileCode2 size={13} />}
                <span className="hidden sm:inline">{m === "rendered" ? "Rendered" : "Source"}</span>
              </button>
            ))}
          </div>
        )}
        {showEditor && (
          <button
            className={"icon-btn h-8 w-8 shrink-0 " + (wrap ? "text-sky-600 dark:text-sky-400" : "")}
            onClick={() => {
              setWrap(!wrap);
              storageSet(WRAP_KEY, wrap ? "0" : "1");
            }}
            aria-pressed={wrap}
            title={wrap ? "Soft wrap on" : "Soft wrap off"}
            aria-label="Soft wrap"
          >
            <WrapText size={16} />
          </button>
        )}
        {f && !editing && (
          <button className="btn h-8 shrink-0 px-2 text-xs" onClick={() => setEdit(true)} disabled={!editable} title={editable ? "Edit" : `Read-only: git internals or not owned by ${owner}`}>
            <Pencil size={14} /> <span className="hidden sm:inline">Edit</span>
          </button>
        )}
        {editing && (
          <>
            <button className="btn h-8 shrink-0 px-2 text-xs" onClick={() => setEdit(false)} title="Back to read-only view">
              {dirty ? <X size={14} /> : <Check size={14} />} <span className="hidden sm:inline">{dirty ? "Cancel" : "Done"}</span>
            </button>
            <button className="btn-primary h-8 shrink-0 px-2 text-xs" onClick={() => void save()} disabled={saving || !dirty} title="Save (Ctrl/Cmd-S)">
              <Save size={14} /> {saving ? "Saving…" : "Save"}
            </button>
          </>
        )}
        {(!editing || !f) && <span className="shrink-0">{download}</span>}
      </div>

      {saveErr && (
        <div className="flex items-start gap-2 border-b border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700 dark:border-red-900 dark:bg-red-950/50 dark:text-red-300" role="alert">
          <AlertTriangle size={16} className="mt-0.5 shrink-0" />
          <span className="min-w-0 flex-1 break-words">Not saved — {saveErr}</span>
          <button onClick={() => setSaveErr(null)} aria-label="Dismiss">
            <X size={16} />
          </button>
        </div>
      )}
      {editing && eol === "mixed" && (
        <div className="border-b border-amber-200 bg-amber-50 px-3 py-1.5 text-xs text-amber-900 dark:border-amber-900 dark:bg-amber-950/40 dark:text-amber-200">
          This file mixes line endings; saving writes them all as LF.
        </div>
      )}

      <div className="min-h-0 flex-1 overflow-auto">
        {kind === "image" ? (
          imgFailed ? (
            <Info title="No preview" text="This image cannot be previewed (unsupported type or larger than 20 MiB)." action={download} />
          ) : (
            <div className="flex min-h-full items-center justify-center bg-[length:16px_16px] p-3 [background-image:linear-gradient(45deg,rgba(148,163,184,.15)_25%,transparent_25%,transparent_75%,rgba(148,163,184,.15)_75%),linear-gradient(45deg,rgba(148,163,184,.15)_25%,transparent_25%,transparent_75%,rgba(148,163,184,.15)_75%)] [background-position:0_0,8px_8px]">
              <img src={filesApi.rawUrl(rel)} alt={name} className="max-h-full max-w-full object-contain" onError={() => setImgFailed(true)} />
            </div>
          )
        ) : !load ? (
          <p className="p-4 text-sm text-slate-500">Loading…</p>
        ) : "err" in load ? (
          load.status === 413 ? (
            <Info title="Too large to view" text={`Files over 2 MiB open as downloads only${size != null ? ` (this one is ${formatBytes(size)})` : ""}.`} action={download} />
          ) : load.status === 415 ? (
            <Info title="Binary file" text="Not UTF-8 text — it can be downloaded." action={download} />
          ) : (
            <Info title="Cannot open" text={load.err} tone="bad" />
          )
        ) : showEditor ? (
          <Suspense fallback={<p className="p-4 text-sm text-slate-500">Loading editor…</p>}>
            <Editor
              key={`${rel}|${n}`}
              ref={ed}
              doc={load.f.content}
              lang={languageOf(name)}
              eol={eol}
              readOnly={!editing}
              wrap={wrap}
              dark={dark}
              onDirty={markDirty}
              onSave={() => void save()}
            />
          </Suspense>
        ) : (
          <Markdown source={load.f.content} baseDir={parentOf(rel)} />
        )}
      </div>

      {conflict && (
        <ConflictDialog
          path={rel}
          current={conflict.current}
          mine={() => ed.current?.getText() ?? ""}
          busy={saving}
          onReload={() => (conflict.current ? reload() : (markDirty(false), setConflict(null), onBack()))}
          onOverwrite={() => void save(true)}
          onClose={() => setConflict(null)}
        />
      )}
    </div>
  );
}

function Info({ title, text, action, tone }: { title: string; text: string; action?: React.ReactNode; tone?: "bad" }) {
  return (
    <div className="flex flex-col items-center gap-2 px-4 py-14 text-center">
      <p className={"text-sm font-semibold " + (tone === "bad" ? "text-red-600 dark:text-red-400" : "")}>{title}</p>
      <p className="max-w-sm text-sm text-slate-500 dark:text-slate-400">{text}</p>
      {action}
    </div>
  );
}
