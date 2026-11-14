// API types of the sessions routes, /ws/events and /ws/term.
// The types mirror the backend's responses; change both together.

export type Control = "ok" | "polling";
export type PaneKind = "claude" | "codex" | "agy" | "shell" | "other";
export type PaneStatus = "working" | "waiting" | "idle" | "running" | "exited" | "unknown";

export const STATUSES: PaneStatus[] = ["waiting", "working", "running", "idle", "exited", "unknown"];

export type Snapshot = { ts: number; control: Control; sessions: Session[] };
export type Session = {
  id: string; // "$3"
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
  id: string; // "%7"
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
  | { t: "panes"; panes: (Partial<Pane> & { id: string })[] }
  | { t: "reset"; pane: string; data: string; width: number; height: number; cursor?: Cursor }
  | { t: "output"; pane: string; data: string }
  | { t: "control"; state: Control }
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

/** "%7" → "7", "$3" → "3", "@5" → "5" (URLs carry numbers only, D17). */
export function idNum(id: string): string {
  return id.replace(/^[%$@]/, "");
}
