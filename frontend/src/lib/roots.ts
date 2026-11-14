// Projects roots (P19): the backend has one or more named roots; the first is the
// default and never appears in URLs. Other roots travel as ?root=<name> in Projects
// and Files URLs, and every Files API call sends the root of the current URL.
import { projectsApi } from "../api/projects";
import { qget } from "../router";

export type Root = { name: string; path: string };

let cache: Root[] | null = null;
let pending: Promise<Root[]> | null = null;

export function rememberRoots(roots: Root[] | undefined, fallbackPath?: string): void {
  if (roots && roots.length) cache = roots;
  else if (fallbackPath) cache = [{ name: "", path: fallbackPath }];
}

/** The roots, from the last projects list (fetched once if none was loaded yet). */
export function loadRoots(): Promise<Root[]> {
  if (cache) return Promise.resolve(cache);
  pending ??= projectsApi.list().then(
    (l) => {
      rememberRoots(l.roots, l.root);
      pending = null;
      return cache!;
    },
    (e) => {
      pending = null;
      throw e;
    },
  );
  return pending;
}

export function knownRoots(): Root[] | null {
  return cache;
}

/** The root named in the URL (null = the default root). */
export function urlRoot(search: string = typeof window === "undefined" ? "" : window.location.search): string | null {
  return qget(search, "root");
}

/** The value for a ?root= param: null for the default (first) root. */
export function rootParam(name: string | null | undefined): string | null {
  if (!name) return null;
  if (cache && cache[0]?.name === name) return null;
  return name;
}

/** A root by name (null = the first); null while the roots are not known or for an unknown name. */
export function rootOf(roots: Root[] | null, name: string | null | undefined): Root | null {
  if (!roots || roots.length === 0) return null;
  return name ? (roots.find((r) => r.name === name) ?? null) : roots[0]!;
}

/** Test hook. */
export function _resetRoots(): void {
  cache = null;
  pending = null;
}
