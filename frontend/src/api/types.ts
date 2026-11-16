// API types of the sessions routes, /ws/events and /ws/term.
// The types mirror the backend's responses; change both together.

export type Control = "ok" | "polling";
export type PaneKind = "claude" | "codex" | "agy" | "shell" | "other";
export type PaneStatus = "working" | "waiting" | "idle" | "running" | "exited" | "unknown";

export const STATUSES: PaneStatus[] = ["waiting", "working", "running", "idle", "exited", "unknown"];

/** One tmux server the backend found. Not watchable: greyed, never attached to. */
export type ServerInfo = {
  name: string;
  default: boolean;
  running?: boolean;
  version: string | null;
  watchable: boolean;
  reason: string | null;
  control?: Control | null; // its watcher's state; null: nobody watches it
};

export type Snapshot = { ts: number; control: Control; sessions: Session[]; servers?: ServerInfo[] };
export type Session = {
  id: string; // "$3" (in the SPA's model: "<server>/$3" for a server other than the default)
  server?: string; // the tmux server it lives on
  name: string;
  attached: number;
  created: number;
  windows: Window[];
};
export type Window = {
  id: string; // "@5"
  index: number;
  name: string;
  active: boolean;
  zoomed: boolean;
  panes: Pane[];
};
export type Proc = {
  pid: number;
  name: string;
  cmdline: string;
  cpu: number; // % of one core, subtree
  rss: number; // bytes, subtree
  gpu_mem: number | null; // bytes
};
export type Pane = {
  id: string; // "%7" (in the SPA's model: "<server>/%7" for a server other than the default)
  server?: string; // set by the SPA's model: the tmux server's name
  target: string; // "webapp:1.1" (display only)
  session: string;
  window_index: number;
  pane_index: number;
  width: number;
  height: number;
  active: boolean;
  title: string;
  cwd: string;
  pane_pid: number;
  dead: boolean;
  proc: Proc | null;
  kind: PaneKind;
  status: PaneStatus;
  status_detail: string | null;
  project: { name: string; path: string } | null;
  branch: string | null;
  last_output: number | null; // unix seconds
};

export type Cursor = { x: number; y: number };

// /ws/events server → client
export type EventMsg =
  | ({ t: "snapshot" } & Snapshot)
  | { t: "panes"; panes: (Partial<Pane> & { id: string; server?: string })[] }
  | { t: "reset"; pane: string; server?: string; data: string; width: number; height: number; cursor?: Cursor }
  | { t: "output"; pane: string; server?: string; data: string }
  | { t: "control"; state: Control; server?: string }
  | { t: "ping" };

// /ws/term server → client text frames
// D23: the terminal is exactly one pane; `ready` (before any bytes) carries its
// cols/rows and `size` follows every resize (incl. zoom of that pane).
export type TermMsg =
  | { t: "ready"; session: string; pane: string; cols: number; rows: number }
  | { t: "size"; cols: number; rows: number }
  | { t: "exit"; reason: string }
  // Explicit window size (set_size / auto_size): held while this terminal is open.
  | { t: "pinned"; cols: number | null; rows: number | null }
  | { t: "error"; msg: string };

export type Health = { ok: boolean; host: string; uptime_s?: number; version?: string };

export type Preset = "shell" | "claude" | "codex" | "agy";
export const PRESETS: Preset[] = ["shell", "claude", "codex", "agy"];

// Named keys allow-list (D24).
export const NAMED_KEYS = [
  "Enter", "Escape", "Tab", "BTab", "BSpace", "Up", "Down", "Left", "Right", "Home", "End",
  "PageUp", "PageDown", "C-c", "C-d", "C-z", "C-l", "C-a", "C-e", "C-u", "C-r", "C-j", "y", "n", "1", "2", "3",
] as const;
export type NamedKey = (typeof NAMED_KEYS)[number];

export const NAME_RE = /^[A-Za-z0-9._-]{1,64}$/;

export const SERVER_RE = /^[A-Za-z0-9._-]{1,64}$/;

/** "%7" → "7", "$3" → "3", "@5" → "5", "lab/%7" → "7" (URLs carry numbers only, D17). */
export function idNum(id: string): string {
  return splitKey(id).id.replace(/^[%$@]/, "");
}

/**
 * The SPA's key of a tmux id (pane, window or session): the bare id on the default server,
 * "<server>/<id>" on any other, the form /ws/events subscribes with. ``defaultName`` null: the
 * default is not known (an older backend), so every id is the default server's.
 */
export function keyOf(id: string, server: string | null | undefined, defaultName: string | null): string {
  return !server || defaultName === null || server === defaultName ? id : `${server}/${id}`;
}

/** A key's server (null: the default one) and its bare tmux id. */
export function splitKey(key: string): { server: string | null; id: string } {
  const i = key.lastIndexOf("/");
  return i < 0 ? { server: null, id: key } : { server: key.slice(0, i), id: key.slice(i + 1) };
}

/** "?server=<name>" for a key on a server other than the default, else "" (the request as before). */
export function serverQuery(key: string, sep: "?" | "&" = "?"): string {
  const s = splitKey(key).server;
  return s ? `${sep}server=${encodeURIComponent(s)}` : "";
}
