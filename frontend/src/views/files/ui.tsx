// Small UI pieces shared by the Projects and Files views (one shared chunk).
import { useCallback, useEffect, useRef, useState } from "react";
import { loadRoots, rootOf, urlRoot } from "../../lib/roots";
import { X } from "lucide-react";
import { api } from "../../api/client";
import { NewSessionDialog, type CreatedPane } from "../../components/Dialogs";
import { Modal } from "../../components/Modal";
import { tildify } from "../../lib/format";
import { linkClick, stickyQuery, useSearch } from "../../router";
import { page } from "../../api/address";
import { absPath, baseName, proposeSessionName } from "./filesModel";

export type ToastLink = { label: string; href: string };
export type Toast = { id: number; text: string; tone: "error" | "info"; links?: ToastLink[] };

export function useToasts() {
  const [toasts, setToasts] = useState<Toast[]>([]);
  const next = useRef(1);
  const push = useCallback((text: string, tone: Toast["tone"] = "error", link?: ToastLink | ToastLink[]) => {
    const id = next.current++;
    const links = link === undefined ? undefined : Array.isArray(link) ? link : [link];
    setToasts((t) => [...t.slice(-2), { id, text, tone, links }]);
    setTimeout(() => setToasts((t) => t.filter((x) => x.id !== id)), tone === "error" ? 7000 : links?.length ? 6000 : 3500);
  }, []);
  const drop = useCallback((id: number) => setToasts((t) => t.filter((x) => x.id !== id)), []);
  return { toasts, push, drop };
}

export function Toasts({ toasts, drop }: { toasts: Toast[]; drop: (id: number) => void }) {
  return (
    <div className="pointer-events-none fixed inset-x-0 bottom-3 z-[60] flex flex-col items-center gap-2 px-4">
      {toasts.map((t) => (
        <div
          key={t.id}
          role={t.tone === "error" ? "alert" : "status"}
          className={
            "pointer-events-auto flex max-w-md items-start gap-2 rounded-lg px-3 py-2 text-sm shadow-lg " +
            (t.tone === "error" ? "bg-red-600 text-white" : "bg-slate-900 text-white dark:bg-slate-100 dark:text-slate-900")
          }
        >
          <span className="min-w-0 break-words">{t.text}</span>
          {t.links?.map((l) => (
            <a key={l.href} className="shrink-0 font-semibold underline" href={l.href} onClick={(e) => linkClick(e, l.href)}>
              {l.label}
            </a>
          ))}
          <button className="shrink-0 opacity-80 hover:opacity-100" onClick={() => drop(t.id)} aria-label="Dismiss">
            <X size={16} />
          </button>
        </div>
      ))}
    </div>
  );
}

/** The absolute path of a projects root (null = the first; P19). */
export async function projectsRoot(name?: string | null): Promise<string> {
  const r = rootOf(await loadRoots(), name);
  if (!r) throw new Error(`unknown projects root ${name}`);
  return r.path;
}

/**
 * "New tmux session here" (D61): the Sessions view's dialog and presets with cwd =
 * <root>/<rel> and a proposed name from the folder, numbered on collision.
 * ``root``: the root's name (undefined = the current URL's).
 */
export function NewSessionHere({ rel, root, onClose, onCreated }: { rel: string; root?: string | null; onClose: () => void; onCreated?: (name: string, made: CreatedPane | null) => void }) {
  const [st, setSt] = useState<{ root: string; names: string[] } | { error: string } | null>(null);
  const rootName = root === undefined ? urlRoot() : root;
  useEffect(() => {
    let stop = false;
    Promise.all([projectsRoot(rootName), api.sessions()]).then(
      ([root, snap]) => !stop && setSt({ root, names: snap.sessions.map((s) => s.name) }),
      (e) => !stop && setSt({ error: String((e as Error).message ?? e) }),
    );
    return () => {
      stop = true;
    };
  }, [rootName]);
  if (!st || "error" in st) {
    return (
      <Modal title="New tmux session" onClose={onClose}>
        <p className={"py-4 text-sm " + (st ? "text-red-600 dark:text-red-400" : "text-slate-500")}>{st ? `Could not prepare the dialog: ${st.error}` : "Loading…"}</p>
      </Modal>
    );
  }
  const abs = absPath(st.root, rel);
  return (
    <NewSessionDialog
      initialCwd={tildify(abs)}
      initialName={proposeSessionName(baseName(rel || st.root), st.names)}
      cwdHint="A folder in the projects root (symlinks inside it are fine) or under ~."
      projectPaths={[]}
      existingNames={st.names}
      onClose={onClose}
      onCreated={onCreated}
    />
  );
}

/** The toast's links after a session was created: the Sessions view, and the new session's terminal
 * when the backend named its pane (the hash of paneHref: #term-N, or #term-<server>/N). */
export function sessionLinks(search: string, made: CreatedPane | null): ToastLink[] {
  const sessions = page("/sessions") + stickyQuery(search);
  const links = [{ label: "Open Sessions", href: sessions }];
  if (made) links.push({ label: "Open terminal", href: `${sessions}#term-${made.server ? `${made.server}/` : ""}${made.pane.replace(/^%/, "")}` });
  return links;
}

export function useSessionsLink(): (made: CreatedPane | null) => ToastLink[] {
  const search = useSearch();
  return useCallback((made: CreatedPane | null) => sessionLinks(search, made), [search]);
}

export function Badge({ children, tone = "muted", title }: { children: React.ReactNode; tone?: "warn" | "info" | "bad" | "muted" | "ok" | "violet"; title?: string }) {
  const cls = {
    warn: "bg-amber-100 text-amber-800 dark:bg-amber-900/40 dark:text-amber-300",
    info: "bg-sky-100 text-sky-800 dark:bg-sky-900/40 dark:text-sky-300",
    bad: "bg-red-100 text-red-800 dark:bg-red-950/60 dark:text-red-300",
    muted: "bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-300",
    ok: "bg-emerald-100 text-emerald-800 dark:bg-emerald-900/40 dark:text-emerald-300",
    violet: "bg-violet-100 text-violet-800 dark:bg-violet-900/40 dark:text-violet-300",
  }[tone];
  return (
    <span title={title} className={"inline-flex shrink-0 items-center gap-0.5 whitespace-nowrap rounded px-1 text-[11px] font-medium leading-[18px] tabular-nums " + cls}>
      {children}
    </span>
  );
}

export function Card({ title, children, right, className = "" }: { title?: React.ReactNode; children: React.ReactNode; right?: React.ReactNode; className?: string }) {
  return (
    <section className={"min-w-0 rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900 " + className}>
      {title && (
        <div className="flex items-center gap-2 border-b border-slate-200 px-3 py-2 dark:border-slate-800">
          <h3 className="min-w-0 truncate text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">{title}</h3>
          {right && <div className="ml-auto flex shrink-0 items-center gap-1">{right}</div>}
        </div>
      )}
      {children}
    </section>
  );
}
