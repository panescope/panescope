// The viewer / editor pane (D51–D53, D56, D60, D62). Text opens read-only
// (Edit button → &edit=1), markdown and HTML render with a Rendered / Source toggle
// (HTML with scripts off, and a Run button: html/),
// other kinds open in their own lazy viewer (viewers.ts: images with fit / actual
// size, video and audio on /raw, TIFF and HEIC on a canvas), CSV and TSV open as a table with a Table / Text
// switch (table/), and a file nothing shows (no viewer, too large,
// binary, broken) says why in plain words and offers the download. Saves carry
// base = the loaded version; a 409 opens the ConflictDialog and the user's text
// survives it.
import { lazy, Suspense, useCallback, useEffect, useRef, useState } from "react";
import { AlertTriangle, ArrowLeft, Check, Download, Eye, FileCode2, Maximize, Minimize, Pencil, Save, Table2, WrapText, X } from "lucide-react";
import type { Extension } from "@codemirror/state";
import { ApiError } from "../../api/client";
import { filesApi, fileErrorText, type Entry, type FileVersion, type TextFile } from "../../api/files";
import { formatAge, formatBytes } from "../../lib/format";
import { storageGet, storageSet } from "../../lib/storage";
import { setQuery } from "../../router";
import { useShell } from "../../shell";
import { useInstance } from "../../state/instance";
import { ConflictDialog } from "./ConflictDialog";
import type { EditorHandle } from "./Editor";
import { CannotShowPanel, Info } from "./CannotShow";
import { baseName, fileKind, isTextKind, languageOf, lineEnding, parentOf, RAW_IMAGE_MAX, TEXT_MAX } from "./filesModel";
import { Markdown } from "./Markdown";
import type { Delim } from "./table/tableModel";
import { VIEWERS } from "./viewers";

const Editor = lazy(() => import("./Editor"));
// CSV / TSV: the table (its own chunk "table") and the text view's column colours.
const TableViewer = lazy(() => import("./table/table"));
const HtmlViewer = lazy(() => import("./html/html"));
type TableCfg = { delim: Delim | null; header: boolean };
const WRAP_KEY = "panescope.files.wrap";
const FIT_KEY = "panescope.files.imagefit";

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
  const [fit, setFit] = useState(() => storageGet(FIT_KEY) !== "0");
  const [viewFailed, setViewFailed] = useState(false);
  const onViewFail = useCallback(() => setViewFailed(true), []);
  const ed = useRef<EditorHandle>(null);
  const textKind = isTextKind(kind);
  const Viewer = VIEWERS[kind];
  // CSV / TSV: Table or Text, the delimiter and header choices (shared by both), the found delimiter.
  const [tableMode, setTableMode] = useState<"table" | "text">("table");
  const [tcfg, setTcfg] = useState<TableCfg>({ delim: null, header: true });
  const [detected, setDetected] = useState<Delim | null>(null);
  const [rainbow, setRainbow] = useState<Extension | undefined>(undefined);
  const fallback: Delim = /\.tsv$/i.test(name) ? "\t" : ",";
  useEffect(() => {
    setTableMode("table");
    setTcfg({ delim: null, header: true });
    setDetected(null);
    setRainbow(undefined);
  }, [rel]);

  const markDirty = useCallback(
    (d: boolean) => {
      setDirty(d);
      onDirty(d);
    },
    [onDirty],
  );

  useEffect(() => {
    if (!textKind) return;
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
  }, [rel, textKind, n, onDirectory]);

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

  // The header's button (label from sm up) and the "cannot show" state's (always labelled).
  const downloadLink = (labelled: boolean) => (
    <a className="btn h-8 px-2 text-xs" href={filesApi.downloadUrl(rel)} download={name} title="Download">
      <Download size={14} /> <span className={labelled ? "" : "hidden sm:inline"}>Download</span>
    </a>
  );
  const download = downloadLink(true);

  const size = f?.size ?? entry?.size ?? null;
  const mtime = f?.mtime ?? entry?.mtime ?? null;
  const isTable = kind === "table";
  const textTooLarge = !!load && "err" in load && load.status === 413;
  const tableView = isTable && !editing && tableMode === "table" && !!load && (!!f || textTooLarge);
  const isDoc = kind === "markdown" || kind === "html";
  const showEditor = !!f && (isDoc ? editing || mdMode === "source" : !tableView);
  const htmlView = kind === "html" && !editing && !!load && (f ? mdMode === "rendered" : textTooLarge || ("err" in load && load.status === 415));
  const textOff = textTooLarge ? `Text view: files up to ${formatBytes(TEXT_MAX)} only${size != null ? ` (this one is ${formatBytes(size)})` : ""}.` : null;
  const rainbowDelim = tcfg.delim ?? detected;
  useEffect(() => {
    if (!isTable || !showEditor) return;
    let stop = false;
    Promise.all([import("./table/table"), import("./table/rainbow")]).then(
      ([t, r]) => !stop && setRainbow(r.rainbowText(t, rainbowDelim, fallback, dark)),
      () => undefined, // plain text if the chunk fails to load
    );
    return () => {
      stop = true;
    };
  }, [isTable, showEditor, rainbowDelim, fallback, dark]);
  const imageTooLarge = kind === "image" && size != null && size > RAW_IMAGE_MAX;
  const showFit = ((kind === "image" && !imageTooLarge) || kind === "tiff" || kind === "heic") && !viewFailed;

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
        {f && isDoc && !editing && (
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
        {isTable && !editing && (f || textTooLarge) && !viewFailed && (
          <div className="inline-flex shrink-0 rounded-md border border-slate-300 p-0.5 dark:border-slate-700" role="group" aria-label="Table view">
            {(["table", "text"] as const).map((m) => {
              const off = m === "text" && textTooLarge;
              const on = tableMode === m;
              return (
                <button
                  key={m}
                  className={"inline-flex h-7 items-center gap-1 rounded px-1.5 text-xs disabled:cursor-not-allowed disabled:opacity-40 " + (on ? "bg-slate-900 text-white dark:bg-slate-100 dark:text-slate-900" : "text-slate-600 dark:text-slate-300")}
                  onClick={() => setTableMode(m)}
                  aria-pressed={on}
                  aria-label={m === "table" ? "Table" : "Text"}
                  disabled={off}
                  title={off ? textOff ?? undefined : m === "table" ? "Table" : "Text"}
                >
                  {m === "table" ? <Table2 size={13} /> : <FileCode2 size={13} />}
                  <span className="hidden sm:inline">{m === "table" ? "Table" : "Text"}</span>
                </button>
              );
            })}
          </div>
        )}
        {showFit && (
          <button
            className="btn h-8 shrink-0 px-2 text-xs"
            onClick={() => {
              setFit(!fit);
              storageSet(FIT_KEY, fit ? "0" : "1");
            }}
            aria-pressed={!fit}
            title={fit ? "Fitted to the pane: show the actual size" : "Actual size: fit to the pane"}
            aria-label={fit ? "Show the actual size" : "Fit to the pane"}
          >
            {fit ? <Maximize size={14} /> : <Minimize size={14} />} <span className="hidden sm:inline">{fit ? "Actual size" : "Fit"}</span>
          </button>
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
        {(!editing || !f) && <span className="shrink-0">{downloadLink(false)}</span>}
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
        {!textKind ? (
          imageTooLarge ? (
            <CannotShowPanel c={{ why: "too-large", limit: RAW_IMAGE_MAX, size }} download={download} />
          ) : Viewer ? (
            <Suspense fallback={<p className="p-4 text-sm text-slate-500">Loading viewer…</p>}>
              <Viewer rel={rel} name={name} size={size} download={download} fit={fit} onFail={onViewFail} />
            </Suspense>
          ) : (
            <CannotShowPanel c={{ why: "kind", name }} download={download} />
          )
        ) : !load ? (
          <p className="p-4 text-sm text-slate-500">Loading…</p>
        ) : tableView ? (
          <Suspense key="table" fallback={<p className="p-4 text-sm text-slate-500">Loading table…</p>}>
            <TableViewer
              rel={rel}
              text={f ? f.content : null}
              dark={dark}
              download={download}
              delim={tcfg.delim}
              header={tcfg.header}
              fallback={fallback}
              onConfig={setTcfg}
              onDetected={setDetected}
              note={textOff}
              onFail={onViewFail}
            />
          </Suspense>
        ) : htmlView ? (
          <Suspense key="html" fallback={<p className="p-4 text-sm text-slate-500">Loading viewer…</p>}>
            <HtmlViewer rel={rel} name={name} text={f ? f.content : null} why={f ? null : textTooLarge ? "too-large" : "binary"} size={size} download={download} />
          </Suspense>
        ) : "err" in load ? (
          load.status === 413 ? (
            <CannotShowPanel c={{ why: "too-large", limit: TEXT_MAX, size }} download={download} />
          ) : load.status === 415 ? (
            <CannotShowPanel c={{ why: "binary" }} download={download} />
          ) : (
            <Info title="Cannot open" text={load.err} tone="bad" />
          )
        ) : showEditor ? (
          <Suspense key="editor" fallback={<p className="p-4 text-sm text-slate-500">Loading editor…</p>}>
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
              extra={isTable ? rainbow : undefined}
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
