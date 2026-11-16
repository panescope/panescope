// Session/pane model fed by /ws/events (or GET /api/sessions while the socket is down).
// Pure reducer: snapshot replaces, panes merges, control sets. reset/output are
// not model state — they are routed to PaneStreams (see routeEvent).
// Every pane, window and session id in the model is a key (api/types keyOf): the bare
// tmux id on the default server, "<server>/<id>" on another, so ids that repeat across
// servers never collide; each pane and session carries its `server`.
import { keyOf, type Control, type EventMsg, type Pane, type ServerInfo, type Session, type Snapshot } from "../api/types";
import { b64ToBytes } from "../lib/base64";
import { prepareCapture } from "../lib/ansi";
import type { PaneStreams } from "./streams";

export type PaneRef = { sessionId: string; sessionName: string; windowId: string; windowName: string };

export type Model = {
  loaded: boolean;
  ts: number; // server time of the last snapshot (unix s)
  clockOffset: number; // server - local, seconds
  control: Control;
  sessions: Session[]; // structure; panes inside are as of the last snapshot
  panes: Record<string, Pane>; // live pane data by id
  paneIds: string[]; // snapshot order (session, window, pane)
  refs: Record<string, PaneRef>;
  servers: ServerInfo[]; // every server the backend found ([]: not known, an older backend)
  defaultServer: string | null; // the default server's name (null: not known)
  picked: string[] | null; // the servers the view looks at (null: all of them)
  controls: Record<string, Control>; // per watched server
};

export const emptyModel: Model = {
  loaded: false,
  ts: 0,
  clockOffset: 0,
  control: "ok",
  sessions: [],
  panes: {},
  paneIds: [],
  refs: {},
  servers: [],
  defaultServer: null,
  picked: null,
  controls: {},
};

export type ModelAction =
  | { type: "event"; msg: EventMsg; now?: number }
  | { type: "snapshot"; snap: Snapshot; now?: number }
  /** The view looks at other servers now (null: all): what is outside the pick leaves the model at once. */
  | { type: "pick"; servers: string[] | null };

/** The default server's name in a snapshot's list (null: an older backend, no list). */
export function defaultOf(servers: ServerInfo[] | undefined): string | null {
  return servers?.find((s) => s.default)?.name ?? null;
}

/** A snapshot's sessions with every id turned into a key and `server` on each session and pane. */
export function keyedSessions(sessions: Session[], defaultName: string | null): Session[] {
  return sessions.map((s) => {
    const server = s.server ?? defaultName ?? undefined;
    const k = (id: string) => keyOf(id, server, defaultName);
    return {
      ...s,
      id: k(s.id),
      server,
      windows: s.windows.map((w) => ({ ...w, id: k(w.id), panes: w.panes.map((p) => ({ ...p, id: k(p.id), server })) })),
    };
  });
}

function controlOf(controls: Record<string, Control>, fallback: Control): Control {
  const v = Object.values(controls);
  if (!v.length) return fallback;
  return v.includes("polling") ? "polling" : "ok";
}

export function fromSnapshot(snap: Snapshot, now: number, picked: string[] | null = null, keep?: Model): Model {
  const known = snap.servers !== undefined;
  const servers = known ? snap.servers! : keep?.servers ?? [];
  const defaultName = defaultOf(servers);
  let sessions = known ? keyedSessions(snap.sessions, defaultName) : keyedSessions(snap.sessions, null);
  const want = picked && new Set(picked);
  if (want && defaultName) sessions = sessions.filter((s) => want.has(s.server ?? defaultName));
  const panes: Record<string, Pane> = {};
  const paneIds: string[] = [];
  const refs: Record<string, PaneRef> = {};
  for (const s of sessions) {
    for (const w of s.windows) {
      for (const p of w.panes) {
        panes[p.id] = p;
        paneIds.push(p.id);
        refs[p.id] = { sessionId: s.id, sessionName: s.name, windowId: w.id, windowName: w.name };
      }
    }
  }
  const controls: Record<string, Control> = {};
  for (const sv of servers) if (sv.control && (!want || want.has(sv.name))) controls[sv.name] = sv.control;
  return {
    loaded: true,
    ts: snap.ts,
    clockOffset: snap.ts ? snap.ts - now : 0,
    control: controlOf(controls, snap.control),
    sessions,
    panes,
    paneIds,
    refs,
    servers,
    defaultServer: defaultName,
    picked,
    controls,
  };
}

/** The model without what lies outside ``picked`` (null: keep everything). */
function narrowed(state: Model, picked: string[] | null): Model {
  if (!picked || !state.defaultServer) return { ...state, picked };
  const def = state.defaultServer;
  const want = new Set(picked);
  const sessions = state.sessions.filter((s) => want.has(s.server ?? def));
  if (sessions.length === state.sessions.length) return { ...state, picked };
  const paneIds = state.paneIds.filter((id) => want.has(state.panes[id]?.server ?? def));
  const panes: Record<string, Pane> = {};
  const refs: Record<string, PaneRef> = {};
  for (const id of paneIds) {
    panes[id] = state.panes[id]!;
    refs[id] = state.refs[id]!;
  }
  const controls = Object.fromEntries(Object.entries(state.controls).filter(([n]) => want.has(n)));
  return { ...state, picked, sessions, paneIds, panes, refs, controls, control: controlOf(controls, state.control) };
}

export function modelReducer(state: Model, action: ModelAction): Model {
  const now = ("now" in action ? action.now : undefined) ?? Date.now() / 1000;
  if (action.type === "snapshot") return fromSnapshot(action.snap, now, state.picked, state);
  if (action.type === "pick") return narrowed(state, action.servers);
  const msg = action.msg;
  switch (msg.t) {
    case "snapshot": {
      const { t: _t, ...snap } = msg;
      return fromSnapshot(snap, now, state.picked, state);
    }
    case "panes": {
      let panes: Record<string, Pane> | null = null;
      for (const { server, ...upd } of msg.panes) {
        const id = keyOf(upd.id, server, state.defaultServer);
        const cur = (panes ?? state.panes)[id];
        if (!cur) continue; // unknown pane: the next snapshot will bring it
        panes ??= { ...state.panes };
        panes[id] = { ...cur, ...upd, id };
      }
      return panes ? { ...state, panes } : state;
    }
    case "control": {
      if (!msg.server || !state.defaultServer) return msg.state === state.control ? state : { ...state, control: msg.state };
      if (state.picked && !state.picked.includes(msg.server)) return state; // not a server this view looks at
      if (state.controls[msg.server] === msg.state) return state;
      const controls = { ...state.controls, [msg.server]: msg.state };
      return { ...state, controls, control: controlOf(controls, msg.state) };
    }
    default:
      return state;
  }
}

/** Parse one /ws/events text frame. Returns null for garbage. */
export function parseEvent(data: unknown): EventMsg | null {
  if (typeof data !== "string") return null;
  try {
    const m = JSON.parse(data) as { t?: unknown };
    if (!m || typeof m !== "object" || typeof m.t !== "string") return null;
    return m as EventMsg;
  } catch {
    return null;
  }
}

/** What routeEvent learns from snapshots: the default server's name, to key output by pane. */
export type KeyState = { defaultName: string | null };

/** Route one event: model changes to dispatch, terminal bytes to streams (keyed like the model). */
export function routeEvent(msg: EventMsg, dispatch: (a: ModelAction) => void, streams: PaneStreams, keys: KeyState = { defaultName: null }): void {
  switch (msg.t) {
    case "snapshot":
      if (msg.servers) keys.defaultName = defaultOf(msg.servers);
      dispatch({ type: "event", msg });
      return;
    case "reset":
      streams.reset(keyOf(msg.pane, msg.server, keys.defaultName), prepareCapture(b64ToBytes(msg.data), msg.cursor), msg.width, msg.height);
      return;
    case "output":
      streams.output(keyOf(msg.pane, msg.server, keys.defaultName), b64ToBytes(msg.data));
      return;
    case "ping":
      return;
    default:
      dispatch({ type: "event", msg });
  }
}

export function statusCounts(model: Model): Record<string, number> {
  const c: Record<string, number> = {};
  for (const id of model.paneIds) {
    const p = model.panes[id];
    if (p) c[p.status] = (c[p.status] ?? 0) + 1;
  }
  return c;
}
