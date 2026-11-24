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
export function connected(f: string, g: string | null | undefined, home: string | null): boolean {
  if (!g) return false;
  if (g === f || isBelow(g, f)) return true;
  return home !== null && isBelow(f, g) && (g === home || isBelow(g, home));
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

const goodFolder = (v: unknown): v is string =>
  typeof v === "string" && v.startsWith("/") && v.length <= FOLDER_MAX && !/[\u0000-\u001f\u007f]/.test(v);

/** The folder this browser picked last; null for "All", or when nothing usable is stored. */
export function storedFolder(): string | null {
  const v = storageGet(FOLDER_KEY);
  return goodFolder(v) ? v : null;
}

export function storeFolder(folder: string | null): void {
  storageSet(FOLDER_KEY, folder ?? "");
}

// ------------------------------------------------------------------ machines

/** Where the page looks: one machine (null: this server) and one of its folders (null: all of them). */
export type Place = { machine: string | null; folder: string | null };
export const PLACE_KEY = "panescope.decisions.place.v1";
const MACHINE_RE = /^[a-z0-9][a-z0-9-]{0,39}$/;

/** Another machine's home folder, read from a folder there (the backend's folders.machine_home). */
export function machineHome(folder: string): string | null {
  const p = folder.split("/");
  if (p.length >= 3 && (p[1] === "home" || p[1] === "Users") && p[2]) return p.slice(0, 3).join("/");
  if (p.length >= 4 && /^[A-Za-z]:$/.test(p[1]!) && p[2] === "Users" && p[3]) return p.slice(0, 4).join("/");
  if (p.length >= 2 && p[1] === "root") return "/root";
  return null;
}

/** Whether a list of `place` shows an entry (the backend's folders.shown): machines are kept apart. */
export function inPlace(place: Place | null, d: { folder?: string | null; machine?: string | null }, home: string): boolean {
  if (place === null) return true;
  if ((d.machine ?? null) !== place.machine) return false;
  if (place.folder === null) return true;
  return connected(place.folder, d.folder, place.machine === null ? home : machineHome(place.folder));
}

/** The machines that posted, by name, each with its number of entries; this server is not among them. */
export function machinesOf(entries: { machine?: string | null }[]): { name: string; count: number }[] {
  const n = new Map<string, number>();
  for (const e of entries) if (typeof e.machine === "string" && MACHINE_RE.test(e.machine)) n.set(e.machine, (n.get(e.machine) ?? 0) + 1);
  return [...n.entries()].sort(([a], [b]) => (a < b ? -1 : 1)).map(([name, count]) => ({ name, count }));
}

/** A place as a menu value, and back: "" is All; JSON keeps any folder text intact. */
export const placeValue = (p: Place | null): string => (p === null ? "" : JSON.stringify([p.machine, p.folder]));
export function parsePlace(v: string | null | undefined): Place | null {
  if (!v) return null;
  try {
    const x: unknown = JSON.parse(v);
    if (!Array.isArray(x) || x.length !== 2) return null;
    const [m, f] = x as unknown[];
    if (m !== null && !(typeof m === "string" && MACHINE_RE.test(m))) return null;
    if (f !== null && !goodFolder(f)) return null;
    return { machine: m as string | null, folder: f as string | null };
  } catch {
    return null;
  }
}

/** The place this browser picked last: the stored place, else a folder stored before machines
 * (one of this server's), else null for All. */
export function storedPlace(): Place | null {
  const v = storageGet(PLACE_KEY);
  if (v !== null) return parsePlace(v);
  const f = storedFolder();
  return f === null ? null : { machine: null, folder: f };
}

export function storePlace(p: Place | null): void {
  storageSet(PLACE_KEY, placeValue(p));
}

type Listed = { status: string; folder?: string | null; machine?: string | null };
/** A list narrowed to `place` in the browser (the counts too): for the one place the server has no
 * query for, this server with all its folders. */
export function narrow<L extends { decisions: Listed[]; open: number; flags?: Listed[]; flags_open?: number }>(list: L, place: Place | null, home: string): L {
  if (place === null) return list;
  const decisions = list.decisions.filter((d) => inPlace(place, d, home));
  const flags = (list.flags ?? []).filter((f) => inPlace(place, f, home));
  return { ...list, decisions, flags, open: decisions.filter((d) => d.status === "open").length, flags_open: flags.filter((f) => f.status === "open").length };
}
