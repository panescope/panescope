import { useMemo, useState } from "react";
import { AlertTriangle } from "lucide-react";
import { api, errorText } from "../api/client";
import { NAME_RE, PRESETS, type Preset, type ServerInfo } from "../api/types";
import { useInstance } from "../state/instance";
import { tildify } from "../lib/format";
import { DirField } from "./DirField";
import { Modal } from "./Modal";

export type DialogSpec =
  | { kind: "new"; cwd?: string }
  | { kind: "rename"; target: "session" | "window"; id: string; name: string }
  | { kind: "kill"; target: "session" | "window" | "pane"; id: string; label: string; confirmName?: string };

/** The pane a new session starts with, and its tmux server (null: the default one). */
export type CreatedPane = { pane: string; server: string | null };

export function nameError(name: string): string | null {
  if (!name) return "Name is required";
  if (!NAME_RE.test(name)) return "Letters, digits, . _ - only (max 64)";
  if (name.startsWith("panescope-")) return "Names starting with panescope- are reserved";
  return null;
}

/** "~/x" → "<home>/x" with the instance's home (P9). Home unknown: "~" stays, the backend expands it.
 *  Trailing slashes go in every form: a completed folder ends in "/", and a path inside a projects
 *  root is checked as typed (D61), where "proj/" is refused. */
export function expandHome(p: string, home: string | null): string {
  const t = p.trim().replace(/\/+$/, "");
  const h = home ? home.replace(/\/+$/, "") || "/" : null;
  if (h && t === "~") return h;
  if (h && t.startsWith("~/")) return (h === "/" ? "" : h) + t.slice(1);
  return t || "/";
}

function useAction() {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  async function run(fn: () => Promise<unknown>): Promise<boolean> {
    setBusy(true);
    setErr(null);
    try {
      await fn();
      return true;
    } catch (e) {
      setErr(errorText(e));
      return false;
    } finally {
      setBusy(false);
    }
  }
  return { busy, err, run, setErr };
}

function ErrorLine({ err }: { err: string | null }) {
  if (!err) return null;
  return (
    <p className="mt-2 flex items-start gap-1.5 rounded-md bg-red-50 p-2 text-sm text-red-700 dark:bg-red-950/50 dark:text-red-300" role="alert">
      <AlertTriangle size={16} className="mt-0.5 shrink-0" /> {err}
    </p>
  );
}

export function NewSessionDialog({
  initialCwd,
  initialName,
  cwdHint,
  projectPaths,
  existingNames,
  namesByServer,
  server = null,
  servers,
  onClose,
  onCreated,
}: {
  initialCwd?: string;
  /** Proposed, editable name ("New tmux session here", D61). */
  initialName?: string;
  /** Replaces the "Must exist under ~" hint (D61: the projects root is accepted too). */
  cwdHint?: string;
  projectPaths: string[];
  existingNames: string[];
  /** Session names per tmux server, for the name check when the server field changes it. */
  namesByServer?: Record<string, string[]>;
  /** The tmux server the session goes to (null: the default one, no parameter). */
  server?: string | null;
  /** Under All: the servers to choose from, the default first; shows the server field. */
  servers?: ServerInfo[];
  onClose: () => void;
  /** After the create: the name, and the new pane with its server (null: the default) when the backend gave it. */
  onCreated?: (name: string, made: CreatedPane | null) => void;
}) {
  const instance = useInstance();
  const home = instance?.home ?? null;
  const root = instance?.roots[0]?.path;
  const [name, setName] = useState(initialName ?? "");
  const [cwd, setCwd] = useState(initialCwd ?? (root ? tildify(root, home) + "/" : "~/"));
  const [preset, setPreset] = useState<Preset>("shell");
  const [onServer, setOnServer] = useState<string>(() => server ?? servers?.[0]?.name ?? "");
  const { busy, err, run } = useAction();
  const chosen = servers ? servers.find((s) => s.name === onServer) ?? null : null;
  const target = servers ? (chosen && !chosen.default ? chosen.name : null) : server;
  const taken = servers && namesByServer ? namesByServer[onServer] ?? [] : existingNames;
  const nErr = name ? nameError(name) ?? (taken.includes(name) ? "A session with this name exists" : null) : null;
  const suggestions = useMemo(
    () => [...new Set(projectPaths)].sort().map((p) => tildify(p, home)),
    [projectPaths, home],
  );

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (nameError(name)) return;
    let made: CreatedPane | null = null;
    const create = async () => {
      const r = await api.newSession(name, expandHome(cwd, home), preset, target);
      if (r.pane) made = { pane: r.pane, server: target };
    };
    if (await run(create)) {
      onCreated?.(name, made);
      onClose();
    }
  }

  return (
    <Modal title={server && !servers ? `New tmux session on ${server}` : "New tmux session"} onClose={onClose}>
      <form onSubmit={submit} className="space-y-3">
        {servers && (
          <label className="block">
            <span className="label">tmux server</span>
            <select className="input w-full font-mono" value={onServer} onChange={(e) => setOnServer(e.target.value)}>
              {servers.map((s) => (
                <option key={s.name} value={s.name}>
                  {s.default ? `${s.name} (default)` : s.name}
                </option>
              ))}
            </select>
          </label>
        )}
        <label className="block">
          <span className="label">Name</span>
          <input className="input w-full font-mono" value={name} onChange={(e) => setName(e.target.value)} placeholder="e.g. exp-42" autoCapitalize="off" autoCorrect="off" spellCheck={false} />
          {nErr && <span className="mt-1 block text-xs text-red-600 dark:text-red-400">{nErr}</span>}
        </label>
        <div>
          <label className="label" htmlFor="panescope-new-cwd">
            Working directory
          </label>
          <DirField inputId="panescope-new-cwd" value={cwd} onChange={setCwd} empty={suggestions} />
          <span className="mt-1 block text-xs text-slate-500">{cwdHint ?? `Must exist under ${home ?? "your home directory"}.`}</span>
        </div>
        <fieldset>
          <legend className="label">Start with</legend>
          <div className="grid grid-cols-4 gap-1.5">
            {PRESETS.map((p) => (
              <button
                key={p}
                type="button"
                onClick={() => setPreset(p)}
                aria-pressed={preset === p}
                className={
                  "rounded-md border px-2 py-2 font-mono text-sm " +
                  (preset === p
                    ? "border-sky-500 bg-sky-50 text-sky-800 dark:bg-sky-900/40 dark:text-sky-200"
                    : "border-slate-300 hover:bg-slate-50 dark:border-slate-700 dark:hover:bg-slate-800")
                }
              >
                {p}
              </button>
            ))}
          </div>
        </fieldset>
        <ErrorLine err={err} />
        <div className="flex justify-end gap-2 pt-1">
          <button type="button" className="btn" onClick={onClose}>
            Cancel
          </button>
          <button type="submit" className="btn-primary" disabled={busy || !!nameError(name) || !!nErr}>
            {busy ? "Creating…" : "Create"}
          </button>
        </div>
      </form>
    </Modal>
  );
}

export function RenameDialog({ spec, onClose }: { spec: Extract<DialogSpec, { kind: "rename" }>; onClose: () => void }) {
  const [name, setName] = useState(spec.name);
  const { busy, err, run } = useAction();
  const nErr = nameError(name);
  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (nErr || name === spec.name) return;
    const ok = await run(() => (spec.target === "session" ? api.renameSession(spec.id, name) : api.renameWindow(spec.id, name)));
    if (ok) onClose();
  }
  return (
    <Modal title={`Rename ${spec.target}`} onClose={onClose}>
      <form onSubmit={submit} className="space-y-3">
        <label className="block">
          <span className="label">New name for “{spec.name}”</span>
          <input className="input w-full font-mono" value={name} onChange={(e) => setName(e.target.value)} autoCapitalize="off" autoCorrect="off" spellCheck={false} />
          {name && nErr && <span className="mt-1 block text-xs text-red-600 dark:text-red-400">{nErr}</span>}
        </label>
        <ErrorLine err={err} />
        <div className="flex justify-end gap-2">
          <button type="button" className="btn" onClick={onClose}>
            Cancel
          </button>
          <button type="submit" className="btn-primary" disabled={busy || !!nErr || name === spec.name}>
            Rename
          </button>
        </div>
      </form>
    </Modal>
  );
}

/** Kill with explicit confirmation: sessions need the name typed; windows/panes a 2-step button. */
export function KillDialog({ spec, onClose }: { spec: Extract<DialogSpec, { kind: "kill" }>; onClose: () => void }) {
  const [typed, setTyped] = useState("");
  const [armed, setArmed] = useState(false);
  const { busy, err, run } = useAction();
  const needType = !!spec.confirmName;
  const ready = needType ? typed === spec.confirmName : armed;

  async function kill() {
    const fn = spec.target === "session" ? api.killSession : spec.target === "window" ? api.killWindow : api.killPane;
    if (await run(() => fn(spec.id))) onClose();
  }

  return (
    <Modal title={`Kill ${spec.target}`} onClose={onClose}>
      <div className="space-y-3">
        <p className="text-sm">
          This kills the {spec.target} <span className="font-mono font-semibold">{spec.label}</span>
          {spec.target !== "pane" && " and every process in it"}. It cannot be undone.
        </p>
        {needType ? (
          <label className="block">
            <span className="label">
              Type <span className="font-mono font-semibold">{spec.confirmName}</span> to confirm
            </span>
            <input className="input w-full font-mono" value={typed} onChange={(e) => setTyped(e.target.value)} autoCapitalize="off" autoCorrect="off" spellCheck={false} />
          </label>
        ) : null}
        <ErrorLine err={err} />
        <div className="flex justify-end gap-2">
          <button type="button" className="btn" onClick={onClose} data-autofocus>
            Cancel
          </button>
          {!needType && !armed ? (
            <button type="button" className="btn-danger-outline" onClick={() => setArmed(true)}>
              Kill {spec.target}…
            </button>
          ) : (
            <button type="button" className="btn-danger" disabled={!ready || busy} onClick={() => void kill()}>
              {busy ? "Killing…" : `Really kill ${spec.target}`}
            </button>
          )}
        </div>
      </div>
    </Modal>
  );
}
