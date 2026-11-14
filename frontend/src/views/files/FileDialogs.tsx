// New folder / new file / rename / delete dialogs (D54, D55). Names are checked
// client-side like the server does (the server re-checks and refuses, never
// rewrites). Delete is permanent: the last path component must be typed.
import { useEffect, useState } from "react";
import { AlertTriangle } from "lucide-react";
import { filesApi, fileErrorText, type Entry } from "../../api/files";
import { projectsApi } from "../../api/projects";
import { Modal } from "../../components/Modal";
import { formatBytes } from "../../lib/format";
import { gitOk } from "../projects/projectsModel";
import { baseName, isDirLike, joinRel, nameError, parentOf } from "./filesModel";

function ErrorLine({ err }: { err: string | null }) {
  if (!err) return null;
  return (
    <p className="mt-2 flex items-start gap-1.5 rounded-md bg-red-50 p-2 text-sm text-red-700 dark:bg-red-950/50 dark:text-red-300" role="alert">
      <AlertTriangle size={16} className="mt-0.5 shrink-0" /> {err}
    </p>
  );
}

export type NameSpec = { kind: "mkdir" | "newfile"; dir: string } | { kind: "rename"; path: string };

/** mkdir / new file / rename. onDone gets the new relative path. */
export function NameDialog({ spec, onClose, onDone }: { spec: NameSpec; onClose: () => void; onDone: (rel: string) => void }) {
  const initial = spec.kind === "rename" ? baseName(spec.path) : "";
  const [name, setName] = useState(initial);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const dir = spec.kind === "rename" ? parentOf(spec.path) : spec.dir;
  const nErr = nameError(name);
  const title = spec.kind === "mkdir" ? "New folder" : spec.kind === "newfile" ? "New file" : `Rename ${initial}`;

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (nErr || (spec.kind === "rename" && name === initial)) return;
    const rel = joinRel(dir, name);
    setBusy(true);
    setErr(null);
    try {
      if (spec.kind === "mkdir") await filesApi.mkdir(rel);
      else if (spec.kind === "rename") await filesApi.rename(spec.path, rel);
      else {
        const r = await filesApi.save(rel, "", null); // base null: must not exist (D52)
        if (!r.ok) throw new Error(`${name} already exists`);
      }
      onDone(rel);
      onClose();
    } catch (x) {
      setErr(fileErrorText(x));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Modal title={title} onClose={onClose}>
      <form onSubmit={submit} className="space-y-3">
        <label className="block">
          <span className="label">{spec.kind === "rename" ? "New name" : "Name"} in {dir ? <span className="font-mono">{dir}/</span> : "the projects root"}</span>
          <input
            className="input w-full font-mono"
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder={spec.kind === "mkdir" ? "e.g. notes" : spec.kind === "newfile" ? "e.g. notes.md" : undefined}
            autoCapitalize="off"
            autoCorrect="off"
            spellCheck={false}
          />
          {name && nErr && <span className="mt-1 block text-xs text-red-600 dark:text-red-400">{nErr}</span>}
        </label>
        <ErrorLine err={err} />
        <div className="flex justify-end gap-2">
          <button type="button" className="btn" onClick={onClose}>
            Cancel
          </button>
          <button type="submit" className="btn-primary" disabled={busy || !!nErr || (spec.kind === "rename" && name === initial)}>
            {busy ? "Working…" : spec.kind === "rename" ? "Rename" : "Create"}
          </button>
        </div>
      </form>
    </Modal>
  );
}

/**
 * Permanent delete (D55): shows what goes (type, size or the number of items
 * directly inside, and for a top-level git repo its uncommitted changes), and the
 * user types the name. The server checks `confirm` = the last component too.
 */
export function DeleteDialog({ dir, entry, onClose, onDone }: { dir: string; entry: Entry; onClose: () => void; onDone: (deleted: string, entries: number) => void }) {
  const rel = joinRel(dir, entry.name);
  const folder = entry.type === "dir"; // a symlink (even to a dir) is unlinked, never descended (D49)
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [inside, setInside] = useState<{ n: number; truncated: boolean } | null>(null);
  const [dirty, setDirty] = useState<string | null>(null);

  useEffect(() => {
    if (!folder) return;
    let stop = false;
    filesApi.list(rel).then(
      (l) => !stop && setInside({ n: l.entries.length, truncated: l.truncated }),
      () => undefined,
    );
    if (dir === "")
      projectsApi.list(true).then(
        (l) => {
          const p = l.entries.find((x) => x.path === rel);
          if (!stop && p && gitOk(p.git) && p.git.dirty) {
            const g = p.git;
            setDirty([g.staged && `${g.staged} staged`, g.modified && `${g.modified} modified`, g.untracked && `${g.untracked} untracked`, g.conflicted && `${g.conflicted} conflicted`].filter(Boolean).join(", "));
          }
        },
        () => undefined,
      );
    return () => {
      stop = true;
    };
  }, [rel, folder, dir]);

  async function del() {
    setBusy(true);
    setErr(null);
    try {
      const r = await filesApi.delete(rel, typed);
      onDone(r.deleted, r.entries);
      onClose();
    } catch (x) {
      setErr(fileErrorText(x));
    } finally {
      setBusy(false);
    }
  }

  const what = folder ? "folder" : entry.type === "symlink" ? "symlink" : "file";
  return (
    <Modal title={`Delete ${what}`} onClose={onClose}>
      <div className="space-y-3 text-sm">
        <p>
          Permanently delete <span className="break-all font-mono font-semibold">{rel}</span>
          {folder ? (
            <>
              {" "}
              and everything inside it
              {inside && (
                <>
                  {" "}
                  ({inside.n}
                  {inside.truncated ? "+" : ""} item{inside.n === 1 ? "" : "s"} directly inside{inside.n ? ", sub-folders counted after deletion" : ""})
                </>
              )}
            </>
          ) : entry.type === "symlink" ? (
            <> (only the link; {isDirLike(entry) ? "the folder it points to" : "its target"} stays)</>
          ) : entry.size != null ? (
            <> ({formatBytes(entry.size)})</>
          ) : null}
          . There is no trash: this cannot be undone.
        </p>
        {dirty && (
          <p className="flex items-start gap-1.5 rounded-md bg-amber-50 p-2 text-amber-900 dark:bg-amber-950/50 dark:text-amber-200">
            <AlertTriangle size={16} className="mt-0.5 shrink-0" /> This git repository has uncommitted changes: {dirty}.
          </p>
        )}
        <label className="block">
          <span className="label">
            Type <span className="font-mono font-semibold">{entry.name}</span> to confirm
          </span>
          <input className="input w-full font-mono" value={typed} onChange={(e) => setTyped(e.target.value)} autoCapitalize="off" autoCorrect="off" spellCheck={false} />
        </label>
        <ErrorLine err={err} />
        <div className="flex justify-end gap-2">
          <button type="button" className="btn" onClick={onClose} data-autofocus>
            Cancel
          </button>
          <button type="button" className="btn-danger" disabled={typed !== entry.name || busy} onClick={() => void del()}>
            {busy ? "Deleting…" : `Delete ${what}`}
          </button>
        </div>
      </div>
    </Modal>
  );
}
