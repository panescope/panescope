// The Sessions view's tmux server pick: which servers this browser looks at, kept in
// localStorage (wrapped, lib/storage). Pure helpers; the view wires them to the events socket.
import { SERVER_RE, splitKey, type ServerInfo } from "../api/types";
import { storageGet, storageSet } from "../lib/storage";

export const PICK_KEY = "panescope.server.v1";
/** The stored value for All. Not a valid server name, so no server can be mistaken for it. */
export const ALL = "*";

/** What the browser looks at: one server by name, or every watchable one. */
export type Pick = { kind: "one"; name: string } | { kind: "all" };

/** The stored pick, or null (nothing stored, unreadable, or garbage: the default server). */
export function loadPick(): Pick | null {
  const v = storageGet(PICK_KEY);
  if (v === ALL) return { kind: "all" };
  return v && SERVER_RE.test(v) ? { kind: "one", name: v } : null;
}

export function savePick(p: Pick): boolean {
  return storageSet(PICK_KEY, p.kind === "all" ? ALL : p.name);
}

export function defaultServer(servers: ServerInfo[]): ServerInfo | null {
  return servers.find((s) => s.default) ?? null;
}

/** The picker's order: the default first, the others by name. */
export function orderServers(servers: ServerInfo[]): ServerInfo[] {
  return [...servers].sort((a, b) => (a.default !== b.default ? (a.default ? -1 : 1) : a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
}

/**
 * The pick to use against the servers the backend lists. Nothing stored → the default. A stored
 * server that is gone or cannot be watched → the default, with a one-line note. An empty list
 * (not known yet, or an older backend) keeps the stored pick: there is nothing to check it against.
 */
export function resolvePick(stored: Pick | null, servers: ServerInfo[]): { pick: Pick | null; note: string | null } {
  if (!stored || stored.kind === "all") return { pick: stored, note: null };
  const def = defaultServer(servers);
  if (!def) return { pick: stored, note: null };
  if (stored.name === def.name) return { pick: null, note: null };
  const s = servers.find((x) => x.name === stored.name);
  if (s?.watchable) return { pick: stored, note: null };
  const why = s ? `cannot be watched${s.reason ? ` (${s.reason})` : ""}` : "is no longer there";
  return { pick: null, note: `tmux server “${stored.name}” ${why} — showing ${def.name}.` };
}

/** The pick a pane key needs (null: the default server). */
export function pickFor(key: string): Pick | null {
  const s = splitKey(key).server;
  return s ? { kind: "one", name: s } : null;
}

/**
 * The Sessions view's first pick: the stored one, unless the URL's hash opens a terminal on a
 * server outside it (a link from Projects or a process). That pick is saved like one made in the
 * picker, so a reload keeps it. ``unsaved``: a link to the default server, which the view saves
 * once the backend names the default (a stored value is a server's name).
 */
export function firstPick(hash: string): { pick: Pick | null; unsaved: boolean } {
  const stored = loadPick();
  const term = termKeyFromHash(hash);
  if (!term || inPick(term, stored) || stored?.kind === "all") return { pick: stored, unsaved: false };
  const p = pickFor(term);
  if (p) savePick(p);
  return { pick: p, unsaved: p === null };
}

/** The `servers` message's names for a pick: null for the default server, ["<name>"] for one, "all" for All. */
export function pickNames(pick: Pick | null): string[] | "all" | null {
  if (!pick) return null;
  return pick.kind === "all" ? "all" : [pick.name];
}

/**
 * Whether a key (pane, window or session; api/types keyOf) belongs to the pick. The client never
 * subscribes to, nor shows, anything outside it (a connection looking only at other servers
 * could still subscribe to a default pane on the backend; the SPA does not).
 */
export function inPick(key: string, pick: Pick | null): boolean {
  const s = splitKey(key).server;
  if (!pick) return s === null;
  if (pick.kind === "all") return true;
  return s === pick.name;
}

/** The picker button's label; ``short`` (a narrow screen) says "All" for All servers. */
export function pickLabel(pick: Pick | null, defaultName: string | null, short = false): string {
  if (!pick) return defaultName ?? "default";
  return pick.kind === "all" ? (short ? "All" : "All servers") : pick.name;
}

/**
 * Under All: the visible ids grouped under one heading per server, in the picker's order; the
 * order inside a group is the visible order. ``serverOf`` gives a pane's server name.
 */
export function groupByServer(ids: string[], serverOf: (id: string) => string, servers: ServerInfo[]): { server: string; isDefault: boolean; ids: string[] }[] {
  const by = new Map<string, string[]>();
  for (const id of ids) {
    const s = serverOf(id);
    let a = by.get(s);
    if (!a) by.set(s, (a = []));
    a.push(id);
  }
  const known = orderServers(servers).map((s) => s.name);
  const names = [...known.filter((n) => by.has(n)), ...[...by.keys()].filter((n) => !known.includes(n)).sort()];
  const def = defaultServer(servers)?.name ?? null;
  return names.map((n) => ({ server: n, isDefault: n === def, ids: by.get(n)! }));
}

/** "#term-7" → "%7"; "#term-lab/7" → "lab/%7"; anything else null. */
export function termKeyFromHash(hash: string): string | null {
  const m = /^#term-(?:([A-Za-z0-9._-]{1,64})\/)?(\d{1,9})$/.exec(hash);
  if (!m) return null;
  return m[1] ? `${m[1]}/%${m[2]}` : `%${m[2]}`;
}

/** The hash that opens a pane's terminal: "#term-7", or "#term-lab/7" on another server. */
export function termHash(key: string): string {
  const { server, id } = splitKey(key);
  const n = id.replace(/^%/, "");
  return server ? `#term-${server}/${n}` : `#term-${n}`;
}
