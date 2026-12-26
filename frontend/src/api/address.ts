// Every address the SPA builds (D3: same origin, relative). On a hub a machine's pages live under
// /m/<name>/…, its API under /m/<name>/api/… and its sockets under /m/<name>/ws/…; the hub's own
// stay where they always were. The machine shown is the one in the page's address when it loaded:
// moving to another machine loads the page again (App), so no state of one machine is ever shown
// for another. An address built anywhere else in src (an API or socket path, a page link, a hub
// path) is refused by address.test.ts.

/** The hub's rule for machine names (backend hub/store.py NAME_RE). */
const NAME = /^[a-z0-9][a-z0-9-]{0,39}$/;
const PREFIX = /^\/m(?:\/([^/]*))?(?=\/|$)/;

export const isMachineName = (name: string): boolean => NAME.test(name);

/** The machine named by a page path ("/m/lab/files" → "lab"), or null for the hub's own pages. */
export function machineOf(pathname: string): string | null {
  const m = PREFIX.exec(pathname);
  return m && NAME.test(m[1] ?? "") ? m[1]! : null;
}

/** A path under /m/ whose name no machine can have ("/m/Prdt/files" → "Prdt", "/m//x" → ""):
 * such a page shows "no machine called …" and never the hub's own pages. null otherwise. */
export function badMachineOf(pathname: string): string | null {
  const m = PREFIX.exec(pathname);
  return m && !NAME.test(m[1] ?? "") ? (m[1] ?? "") : null;
}

/** A page path without its machine prefix ("/m/lab/files" → "/files"). */
export function pagePath(pathname: string): string {
  const m = machineOf(pathname);
  return m ? pathname.slice(3 + m.length) || "/" : pathname;
}

let loaded: string | null | undefined;

/** The machine this page shows (null: the instance that served it). */
export function pageMachine(): string | null {
  if (loaded === undefined) loaded = typeof window === "undefined" ? null : machineOf(window.location.pathname);
  return loaded;
}

/** Tests: read the machine from the address again. */
export function resetPageMachine(): void {
  loaded = undefined;
}

/** Where a machine's addresses start: "" for the instance itself, "/m/<name>" for a machine. */
export function machineBase(machine: string | null = pageMachine()): string {
  return machine ? `/m/${machine}` : "";
}

/** An API or socket path ("/api/…", "/ws/…") of the machine shown, or of `machine` (null: the hub
 * itself) on a hub page that acts on several. A name no machine can have gets no address. */
export function addr(path: string, machine: string | null = pageMachine()): string {
  if (machine !== null && !isMachineName(machine)) throw new Error("not a machine name");
  return machineBase(machine) + path;
}

/** A path of the instance that served the page (the hub), whatever machine is shown: the
 * machine list, who is signed in, sign-in and logout (the login is the hub's). Only the short
 * list of hub paths in address.test.ts may be given to it. */
export function hubAddr(path: string): string {
  return path;
}

/** A page path ("/files?…") of the machine shown. */
export function page(path: string): string {
  return machineBase() + path;
}

/** A browser-storage key for the machine shown; the instance itself keeps the key as it is, so
 * nothing saved before machines existed is lost. */
export function scopedKey(key: string): string {
  const m = pageMachine();
  return m ? `${key}@m/${m}` : key;
}
