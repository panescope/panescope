// Tiny history-API router (D35): path URLs, view state in the query string.
// No library: pushState/replaceState + one "panescope:navigate" event, and a
// useSyncExternalStore subscription to it and to popstate.
import { useCallback, useSyncExternalStore } from "react";
import { machineOf, pagePath } from "./api/address";

export type View = "sessions" | "system" | "storage" | "projects" | "files" | "decisions" | "machines";

/** Path → view (a machine's prefix /m/<name> aside). Unknown paths fall back to Sessions (the web
 * server serves index.html for every path). */
export function viewOf(pathname: string): View {
  const p = pagePath(pathname).replace(/\/+$/, "") || "/";
  if (p === "/system" || p.startsWith("/system/")) return "system";
  if (p === "/storage" || p.startsWith("/storage/")) return "storage";
  if (p === "/projects" || p.startsWith("/projects/")) return "projects";
  if (p === "/files" || p.startsWith("/files/")) return "files";
  if (p === "/decisions" || p.startsWith("/decisions/")) return "decisions";
  if (p === "/machines" && machineOf(pathname) === null) return "machines"; // the hub's alone (App asks if this is one)
  return "sessions";
}

export const VIEW_PATH: Record<View, string> = { sessions: "/sessions", system: "/system", storage: "/storage", projects: "/projects", files: "/files", decisions: "/decisions", machines: "/machines" };

/** The header tab lit for a view: Files lives under Projects (D62). */
export const TAB_OF: Record<View, View> = { sessions: "sessions", system: "system", storage: "storage", projects: "projects", files: "projects", decisions: "decisions", machines: "machines" };

/** Query params that survive switching views (mock mode must survive a reload). */
const STICKY = ["mock"];

export type QueryPatch = Record<string, string | number | null | undefined>;

/**
 * Apply a patch to a query string: null/undefined/"" remove a key, anything else
 * sets it. Returns "" or "?a=b…" (keys in insertion order, stable for tests).
 */
export function withQuery(search: string, patch: QueryPatch): string {
  const q = new URLSearchParams(search);
  for (const [k, v] of Object.entries(patch)) {
    if (v === null || v === undefined || v === "") q.delete(k);
    else q.set(k, String(v));
  }
  const s = q.toString();
  return s ? `?${s}` : "";
}

/** The query string to carry over when switching to another view. */
export function stickyQuery(search: string): string {
  const q = new URLSearchParams(search);
  const out = new URLSearchParams();
  for (const k of STICKY) {
    const v = q.get(k);
    if (v !== null) out.set(k, v);
  }
  const s = out.toString();
  return s ? `?${s}` : "";
}

/** Read a query param as a string (null when absent or empty). */
export function qget(search: string, key: string): string | null {
  const v = new URLSearchParams(search).get(key);
  return v === null || v === "" ? null : v;
}

const EVT = "panescope:navigate";

function emit(): void {
  window.dispatchEvent(new Event(EVT));
}

/**
 * Leave guard (D62 editor): returns false to keep the user on the page (it may
 * ask with confirm()). Checked by navigate() and on Back/Forward (popstate:
 * the move is undone by pushing the previous URL again).
 */
type Guard = (url: string) => boolean;
let guard: Guard | null = null;
const here = () => window.location.pathname + window.location.search + window.location.hash;
let lastUrl = typeof window === "undefined" ? "/" : here();

export function setNavigationGuard(g: Guard | null): void {
  guard = g;
}

if (typeof window !== "undefined") {
  // Capture phase at the window target runs before every other popstate listener.
  window.addEventListener(
    "popstate",
    (e) => {
      const url = here();
      if (guard && url !== lastUrl && !guard(url)) {
        e.stopImmediatePropagation();
        try {
          window.history.pushState(null, "", lastUrl);
        } catch {
          /* ignore */
        }
        return;
      }
      lastUrl = url;
    },
    true,
  );
}

/** Go to a URL (path + optional query/hash). Same-origin only. */
export function navigate(url: string, opts: { replace?: boolean; state?: unknown } = {}): void {
  const cur = here();
  if (url === cur && !opts.replace) return;
  if (guard && url !== cur && !guard(url)) return;
  try {
    if (opts.replace) window.history.replaceState(opts.state ?? null, "", url);
    else window.history.pushState(opts.state ?? null, "", url);
  } catch {
    /* ignore (sandboxed iframes) */
  }
  lastUrl = here();
  emit();
}

/** Patch the current query string (keeps path and hash). */
export function setQuery(patch: QueryPatch, opts: { replace?: boolean } = {}): void {
  const { pathname, search, hash } = window.location;
  navigate(pathname + withQuery(search, patch) + hash, { replace: opts.replace ?? true, state: window.history.state });
}

function subscribe(fn: () => void): () => void {
  window.addEventListener("popstate", fn);
  window.addEventListener(EVT, fn);
  return () => {
    window.removeEventListener("popstate", fn);
    window.removeEventListener(EVT, fn);
  };
}

const getPath = () => window.location.pathname;
const getSearch = () => window.location.search;

export function usePath(): string {
  return useSyncExternalStore(subscribe, getPath, () => "/");
}

export function useSearch(): string {
  return useSyncExternalStore(subscribe, getSearch, () => "");
}

/** One query param, plus a setter that patches the URL (replace by default). */
export function useQueryParam(key: string): [string | null, (v: string | number | null, push?: boolean) => void] {
  const search = useSearch();
  const set = useCallback((v: string | number | null, push = false) => setQuery({ [key]: v }, { replace: !push }), [key]);
  return [qget(search, key), set];
}

/** Click handler for in-app <a href>: plain left clicks navigate without a reload. */
export function linkClick(e: React.MouseEvent<HTMLAnchorElement>, url: string): void {
  if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
  e.preventDefault();
  navigate(url);
  window.scrollTo(0, 0);
}
