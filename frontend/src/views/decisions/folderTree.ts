// The Decisions page's folder filter: the tree of the folders that have decisions, the remembered
// choice, and the rule that connects folders (the backend's decisions/folders.py; the page leaves the
// rule to the server through ?folder=, the mock applies this copy of it). Folders are text only.
import { tildify } from "../../lib/format";
import { storageGet, storageSet } from "../../lib/storage";

export type FolderRoot = { name: string; path: string };
/** One menu entry, in display order (a parent before its children). */
export type FolderNode = { path: string; label: string; depth: number; project: boolean; count: number };

export const FOLDER_KEY = "panescope.decisions.folder.v1";
const FOLDER_MAX = 1024;

/** `child` lies strictly below `parent`, by whole path parts (`/a/bc` is not below `/a/b`). */
export function isBelow(child: string, parent: string): boolean {
  if (parent === "/") return child !== "/" && child.startsWith("/");
  return child.startsWith(parent + "/");
}

/** From folder `f`, a decision in `g` is shown when g is f, lies below f, or lies above f at or below home. */
export function connected(f: string, g: string | null | undefined, home: string): boolean {
  if (!g) return false;
  if (g === f || isBelow(g, f)) return true;
  return isBelow(f, g) && (g === home || isBelow(g, home));
}

const parts = (p: string) => p.split("/").filter(Boolean);
function byParts(a: string, b: string): number {
  const x = parts(a), y = parts(b);
  for (let i = 0; i < Math.min(x.length, y.length); i++) if (x[i] !== y[i]) return x[i]! < y[i]! ? -1 : 1;
  return x.length - y.length;
}

/** The project a folder belongs to: the first folder below a projects root (null when it is in none). */
export function projectOf(folder: string, roots: FolderRoot[]): string | null {
  for (const r of roots) {
    const root = r.path.replace(/\/+$/, "") || "/";
    if (!isBelow(folder, root)) continue;
    const first = folder.slice(root === "/" ? 1 : root.length + 1).split("/")[0]!;
    return (root === "/" ? "" : root) + "/" + first;
  }
  return null;
}

/**
 * The menu's tree: every folder that has decisions, plus each project's top folder, so a project
 * can be picked as a whole. A node hangs under the nearest node above it; its label is the part
 * below that node, a project's its name, a top node's the path with ~ for home.
 */
export function folderTree(folders: (string | null | undefined)[], roots: FolderRoot[], home: string | null): FolderNode[] {
  const own = folders.filter((f): f is string => typeof f === "string" && f.startsWith("/"));
  const projects = new Set(own.map((f) => projectOf(f, roots)).filter((p): p is string => p !== null));
  const paths = [...new Set([...own, ...projects])].sort(byParts);
  const out: FolderNode[] = [];
  const stack: FolderNode[] = [];
  for (const path of paths) {
    while (stack.length && !isBelow(path, stack[stack.length - 1]!.path)) stack.pop();
    const parent = stack[stack.length - 1];
    const project = projects.has(path);
    const label = project
      ? path.slice(path.lastIndexOf("/") + 1)
      : parent
        ? path.slice(parent.path === "/" ? 1 : parent.path.length + 1)
        : tildify(path, home);
    const node = { path, label, depth: stack.length, project, count: own.filter((f) => f === path || isBelow(f, path)).length };
    out.push(node);
    stack.push(node);
  }
  return out;
}

/** The text a card shows for its folder: ~ for home; "no folder" for one without. */
export function folderText(folder: string | null | undefined, home: string | null): string {
  return folder ? tildify(folder, home) : "no folder";
}

/** The folder this browser picked last; null for "All", or when nothing usable is stored. */
export function storedFolder(): string | null {
  const v = storageGet(FOLDER_KEY);
  if (!v || !v.startsWith("/") || v.length > FOLDER_MAX || /[\u0000-\u001f\u007f]/.test(v)) return null;
  return v;
}

export function storeFolder(folder: string | null): void {
  storageSet(FOLDER_KEY, folder ?? "");
}
