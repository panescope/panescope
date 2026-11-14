// 409 on save (D52): the file changed on disk since it was loaded. The user's
// text stays in the editor whatever happens here: Reload discards it, Show diff
// compares disk vs mine (lazy merge view), Overwrite anyway saves with force.
import { lazy, Suspense, useState } from "react";
import { AlertTriangle } from "lucide-react";
import { filesApi, fileErrorText, type FileVersion } from "../../api/files";
import { Modal } from "../../components/Modal";
import { useMediaQuery } from "../../hooks/useMediaQuery";
import { formatAge, formatBytes } from "../../lib/format";
import { useShell } from "../../shell";

const DiffView = lazy(() => import("./DiffView"));

export function ConflictDialog({
  path,
  current,
  mine,
  busy,
  onReload,
  onOverwrite,
  onClose,
}: {
  path: string;
  current: FileVersion | null;
  mine: () => string;
  busy: boolean;
  onReload: () => void;
  onOverwrite: () => void;
  onClose: () => void;
}) {
  const { dark } = useShell();
  const wide = useMediaQuery("(min-width: 1024px)");
  const [diff, setDiff] = useState<{ disk: string; mine: string } | { error: string } | "loading" | null>(null);
  const [armed, setArmed] = useState(false);

  const showDiff = async () => {
    setDiff("loading");
    const my = mine();
    if (!current) return setDiff({ disk: "", mine: my });
    try {
      const f = await filesApi.text(path);
      setDiff({ disk: f.content, mine: my });
    } catch (e) {
      setDiff({ error: fileErrorText(e) });
    }
  };

  return (
    <Modal title="Changed on disk" onClose={onClose} wide={!!diff && diff !== "loading" && !("error" in diff)}>
      <div className="space-y-3 text-sm">
        <p className="flex items-start gap-2 rounded-md bg-amber-50 p-2 text-amber-900 dark:bg-amber-950/50 dark:text-amber-200">
          <AlertTriangle size={16} className="mt-0.5 shrink-0" />
          <span>
            <span className="font-mono font-semibold">{path}</span>{" "}
            {current ? (
              <>
                was changed by someone else after you opened it (now {formatBytes(current.size)}, modified {formatAge(Date.now() / 1000 - current.mtime)} ago).
              </>
            ) : (
              <>was deleted or moved after you opened it.</>
            )}{" "}
            Nothing was saved. Your edits are still in the editor.
          </span>
        </p>
        {diff === "loading" && <p className="text-slate-500">Loading the version on disk…</p>}
        {diff && diff !== "loading" && ("error" in diff ? (
          <p className="text-red-600 dark:text-red-400">{diff.error}</p>
        ) : (
          <div className="overflow-hidden rounded-md border border-slate-200 dark:border-slate-700">
            <Suspense fallback={<p className="p-3 text-slate-500">Loading diff…</p>}>
              <DiffView disk={diff.disk} mine={diff.mine} wide={wide} dark={dark} />
            </Suspense>
          </div>
        ))}
        <div className="flex flex-wrap justify-end gap-2 pt-1">
          <button type="button" className="btn" onClick={onClose} data-autofocus>
            Keep editing
          </button>
          {!diff && (
            <button type="button" className="btn" onClick={() => void showDiff()}>
              Show diff
            </button>
          )}
          <button type="button" className="btn-danger-outline" onClick={onReload} disabled={busy}>
            {current ? "Reload (discard mine)" : "Close file (discard mine)"}
          </button>
          {!armed ? (
            <button type="button" className="btn-danger-outline" onClick={() => setArmed(true)} disabled={busy}>
              Overwrite anyway…
            </button>
          ) : (
            <button type="button" className="btn-danger" onClick={onOverwrite} disabled={busy}>
              {busy ? "Saving…" : current ? "Really overwrite the disk version" : "Save as a new file"}
            </button>
          )}
        </div>
      </div>
    </Modal>
  );
}
