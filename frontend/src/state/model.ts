// Session/pane model fed by /ws/events (or GET /api/sessions while the socket is down).
// Pure reducer: snapshot replaces, panes merges, control sets. reset/output are
// not model state — they are routed to PaneStreams (see routeEvent).
import type { Control, EventMsg, Pane, Session, Snapshot } from "../api/types";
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
};

export type ModelAction = { type: "event"; msg: EventMsg; now?: number } | { type: "snapshot"; snap: Snapshot; now?: number };

export function fromSnapshot(snap: Snapshot, now: number): Model {
  const panes: Record<string, Pane> = {};
  const paneIds: string[] = [];
  const refs: Record<string, PaneRef> = {};
  for (const s of snap.sessions) {
    for (const w of s.windows) {
      for (const p of w.panes) {
        panes[p.id] = p;
        paneIds.push(p.id);
        refs[p.id] = { sessionId: s.id, sessionName: s.name, windowId: w.id, windowName: w.name };
      }
    }
  }
  return {
    loaded: true,
    ts: snap.ts,
    clockOffset: snap.ts ? snap.ts - now : 0,
    control: snap.control,
    sessions: snap.sessions,
    panes,
    paneIds,
    refs,
  };
}

export function modelReducer(state: Model, action: ModelAction): Model {
  const now = action.now ?? Date.now() / 1000;
  if (action.type === "snapshot") return fromSnapshot(action.snap, now);
  const msg = action.msg;
  switch (msg.t) {
    case "snapshot": {
      const { t: _t, ...snap } = msg;
      return fromSnapshot(snap, now);
    }
    case "panes": {
      let panes: Record<string, Pane> | null = null;
      for (const upd of msg.panes) {
        const cur = (panes ?? state.panes)[upd.id];
        if (!cur) continue; // unknown pane: the next snapshot will bring it
        panes ??= { ...state.panes };
        panes[upd.id] = { ...cur, ...upd };
      }
      return panes ? { ...state, panes } : state;
    }
    case "control":
      return msg.state === state.control ? state : { ...state, control: msg.state };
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

/** Route one event: model changes to dispatch, terminal bytes to streams. */
export function routeEvent(msg: EventMsg, dispatch: (a: ModelAction) => void, streams: PaneStreams): void {
  switch (msg.t) {
    case "reset":
      streams.reset(msg.pane, prepareCapture(b64ToBytes(msg.data), msg.cursor), msg.width, msg.height);
      return;
    case "output":
      streams.output(msg.pane, b64ToBytes(msg.data));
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
