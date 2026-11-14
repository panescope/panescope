// Uploads (D54): several files, one request each, one after another, with
// per-file progress. A 409 (name exists) pauses that item with "Replace?";
// Replace retries it with overwrite=1, Skip drops it.
import { useCallback, useEffect, useRef, useState } from "react";
import { Check, Loader2, RotateCcw, Upload, X } from "lucide-react";
import { filesApi, fileErrorText } from "../../api/files";
import { formatBytes } from "../../lib/format";
import { joinRel, nameError } from "./filesModel";

export type UploadItem = {
  id: number;
  dir: string;
  file: File;
  sent: number;
  state: "queued" | "uploading" | "done" | "conflict" | "error" | "skipped";
  overwrite: boolean;
  error?: string;
};

export function useUploads(onUploaded: (dir: string) => void) {
  const [items, setItems] = useState<UploadItem[]>([]);
  const next = useRef(1);
  const running = useRef(false);
  const cb = useRef(onUploaded);
  cb.current = onUploaded;

  const patch = (id: number, p: Partial<UploadItem>) => setItems((xs) => xs.map((x) => (x.id === id ? { ...x, ...p } : x)));

  const add = useCallback((dir: string, files: FileList | File[]) => {
    const fresh = [...files].map((file) => {
      const bad = nameError(file.name);
      return { id: next.current++, dir, file, sent: 0, state: bad ? "error" : "queued", overwrite: false, error: bad ?? undefined } as UploadItem;
    });
    setItems((xs) => [...xs, ...fresh]);
  }, []);

  // Pump: one upload at a time.
  useEffect(() => {
    if (running.current) return;
    const item = items.find((x) => x.state === "queued");
    if (!item) return;
    running.current = true;
    patch(item.id, { state: "uploading", sent: 0 });
    filesApi
      .upload(item.dir, item.file.name, item.file, { overwrite: item.overwrite, onProgress: (sent) => patch(item.id, { sent }) })
      .then(
        (r) => {
          if (r.ok) {
            patch(item.id, { state: "done", sent: item.file.size });
            cb.current(item.dir);
          } else patch(item.id, { state: "conflict" });
        },
        (e) => patch(item.id, { state: "error", error: fileErrorText(e) }),
      )
      .finally(() => {
        running.current = false;
        setItems((xs) => [...xs]); // re-run the pump
      });
  }, [items]);

  const replace = (id: number) => patch(id, { state: "queued", overwrite: true });
  const retry = (id: number) => patch(id, { state: "queued", error: undefined });
  const skip = (id: number) => patch(id, { state: "skipped" });
  const clear = () => setItems((xs) => xs.filter((x) => x.state === "queued" || x.state === "uploading" || x.state === "conflict"));
  return { items, add, replace, retry, skip, clear };
}

export function UploadQueue({ u }: { u: ReturnType<typeof useUploads> }) {
  if (!u.items.length) return null;
  const active = u.items.filter((x) => x.state === "queued" || x.state === "uploading").length;
  return (
    <div className="border-b border-slate-200 bg-slate-50 dark:border-slate-800 dark:bg-slate-950/40">
      <div className="flex items-center gap-2 px-3 py-1.5 text-xs text-slate-600 dark:text-slate-400">
        <Upload size={13} />
        <span>{active ? `Uploading ${active} file${active === 1 ? "" : "s"}…` : "Uploads"}</span>
        <button className="ml-auto rounded px-1.5 py-0.5 hover:bg-slate-200 dark:hover:bg-slate-800" onClick={u.clear}>
          Clear finished
        </button>
      </div>
      <ul className="max-h-56 overflow-y-auto">
        {u.items.map((x) => {
          const pct = x.file.size ? Math.min(100, Math.round((x.sent / x.file.size) * 100)) : x.state === "done" ? 100 : 0;
          return (
            <li key={x.id} className="px-3 py-1.5 text-sm">
              <div className="flex min-w-0 items-center gap-2">
                {x.state === "uploading" ? (
                  <Loader2 size={14} className="shrink-0 animate-spin text-sky-600" />
                ) : x.state === "done" ? (
                  <Check size={14} className="shrink-0 text-emerald-600" />
                ) : x.state === "error" || x.state === "conflict" ? (
                  <X size={14} className="shrink-0 text-red-600" />
                ) : (
                  <Upload size={14} className="shrink-0 text-slate-400" />
                )}
                <span className="min-w-0 truncate font-mono text-xs" title={joinRel(x.dir, x.file.name)}>
                  {x.file.name}
                </span>
                <span className="ml-auto shrink-0 text-xs tabular-nums text-slate-500">
                  {x.state === "uploading" ? `${pct}% of ${formatBytes(x.file.size)}` : formatBytes(x.file.size)}
                </span>
              </div>
              {x.state === "uploading" && (
                <div className="mt-1 h-1 overflow-hidden rounded-full bg-slate-200 dark:bg-slate-800">
                  <div className="h-full bg-sky-500 transition-[width]" style={{ width: `${pct}%` }} />
                </div>
              )}
              {x.state === "conflict" && (
                <div className="mt-1 flex flex-wrap items-center gap-2 pl-6 text-xs">
                  <span className="text-amber-700 dark:text-amber-400">{x.file.name} already exists here. Replace it?</span>
                  <button className="btn-danger-outline h-7 px-2 text-xs" onClick={() => u.replace(x.id)}>
                    Replace
                  </button>
                  <button className="btn h-7 px-2 text-xs" onClick={() => u.skip(x.id)}>
                    Skip
                  </button>
                </div>
              )}
              {x.state === "error" && (
                <div className="mt-0.5 flex items-center gap-2 pl-6 text-xs text-red-600 dark:text-red-400">
                  <span className="min-w-0 break-words">{x.error}</span>
                  {!nameError(x.file.name) && (
                    <button className="inline-flex shrink-0 items-center gap-1 underline" onClick={() => u.retry(x.id)}>
                      <RotateCcw size={12} /> retry
                    </button>
                  )}
                </div>
              )}
              {x.state === "skipped" && <div className="pl-6 text-xs text-slate-500">skipped</div>}
            </li>
          );
        })}
      </ul>
    </div>
  );
}
