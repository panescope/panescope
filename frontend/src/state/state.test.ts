import type { Pane, Snapshot } from "../api/types";
import { bytesToB64 } from "../lib/base64";
import { LAYOUT_KEY, loadLayout, moveCard, parseLayout, reconcile, saveLayout, visibleOrder, defaultLayout } from "./layout";
import { emptyModel, modelReducer, parseEvent, routeEvent, statusCounts, type ModelAction } from "./model";
import { PaneStreams } from "./streams";

const enc = new TextEncoder();
const dec = new TextDecoder();

function pane(id: string, extra: Partial<Pane> = {}): Pane {
  return {
    id, target: `s:1.${id.slice(1)}`, session: "s", window_index: 1, pane_index: 1, width: 80, height: 24, active: true,
    title: "", cwd: "/home/alice", pane_pid: 1, dead: false, proc: null, kind: "shell", status: "idle", status_detail: null,
    project: null, branch: null, last_output: null, ...extra,
  };
}

function snap(ids: string[], ts = 1000): Snapshot {
  return {
    ts, control: "ok",
    sessions: [{ id: "$1", name: "s", attached: 1, created: 0, windows: [{ id: "@1", index: 1, name: "w", active: true, zoomed: false, panes: ids.map((i) => pane(i)) }] }],
  };
}

describe("layout store", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    try {
      localStorage.clear();
    } catch {
      /* */
    }
  });

  it("round-trips through localStorage", () => {
    const l = { ...defaultLayout(), order: ["%1", "%2"], pinned: ["%2"], mode: "list" as const, theme: "dark" as const, sizes: { "%1": { span: 2 as const, h: 3 as const } } };
    expect(saveLayout(l)).toBe(true);
    expect(loadLayout()).toEqual(l);
  });

  it("survives storage that throws", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("SecurityError");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("QuotaExceeded");
    });
    expect(loadLayout()).toEqual(defaultLayout());
    expect(saveLayout(defaultLayout())).toBe(false);
  });

  it("parses garbage defensively", () => {
    expect(parseLayout("not json")).toEqual(defaultLayout());
    expect(parseLayout("[1,2]")).toEqual(defaultLayout());
    const l = parseLayout(JSON.stringify({ order: ["%1", "%1", 5], sizes: { "%1": { span: 9, h: 0 }, "%2": "x" }, mode: "weird", theme: "dark" }));
    expect(l.order).toEqual(defaultLayout().order); // not all strings → default
    expect(l.sizes).toEqual({ "%1": { span: 3, h: 1 } });
    expect(l.mode).toBe("grid");
    expect(l.theme).toBe("dark");
    localStorage.setItem(LAYOUT_KEY, JSON.stringify({ order: ["%3", "%3", "%1"] }));
    expect(loadLayout().order).toEqual(["%3", "%1"]);
  });

  it("appends new panes and prunes vanished ones, lazily", () => {
    const l = { ...defaultLayout(), order: ["%2", "%9"], pinned: ["%9"], hidden: ["%9"], sizes: { "%9": { span: 2 as const, h: 2 as const } } };
    expect(reconcile(l, [])).toBe(l); // empty snapshot never prunes
    const r = reconcile(l, ["%1", "%2", "%3"]);
    expect(r.order).toEqual(["%2", "%1", "%3"]);
    expect(r.pinned).toEqual([]);
    expect(r.hidden).toEqual([]);
    expect(r.sizes).toEqual({});
    expect(reconcile(r, ["%1", "%2", "%3"])).toBe(r); // stable
  });

  it("orders visible cards: pinned first, hidden and filtered out", () => {
    const l = { ...defaultLayout(), order: ["%1", "%2", "%3", "%4"], pinned: ["%3"], hidden: ["%2"] };
    const ids = ["%1", "%2", "%3", "%4", "%5"];
    const st = (id: string) => (id === "%4" ? "waiting" : "idle") as Pane["status"];
    expect(visibleOrder(l, ids, st, () => "s")).toEqual(["%3", "%1", "%4", "%5"]);
    expect(visibleOrder({ ...l, statusFilter: ["waiting"] }, ids, st, () => "s")).toEqual(["%4"]);
    expect(visibleOrder({ ...l, sessionFilter: "other" }, ids, st, () => "s")).toEqual([]);
  });

  it("moves cards", () => {
    const l = { ...defaultLayout(), order: ["a", "b", "c", "d"] };
    expect(moveCard(l, "a", "c").order).toEqual(["b", "c", "a", "d"]);
    expect(moveCard(l, "d", "b").order).toEqual(["a", "d", "b", "c"]);
    expect(moveCard(l, "a", "zz")).toBe(l);
  });
});

describe("event reducer", () => {
  const run = (actions: ModelAction[]) => actions.reduce(modelReducer, emptyModel);

  it("snapshot replaces the model and indexes panes", () => {
    const m = run([{ type: "event", msg: { t: "snapshot", ...snap(["%1", "%2"], 1010) }, now: 1000 }]);
    expect(m.loaded).toBe(true);
    expect(m.paneIds).toEqual(["%1", "%2"]);
    expect(m.refs["%2"]).toEqual({ sessionId: "$1", sessionName: "s", windowId: "@1", windowName: "w" });
    expect(m.clockOffset).toBe(10);
    const m2 = modelReducer(m, { type: "event", msg: { t: "snapshot", ...snap(["%3"]) } });
    expect(m2.paneIds).toEqual(["%3"]);
    expect(m2.panes["%1"]).toBeUndefined();
  });

  it("panes merges changed fields of known panes only", () => {
    const m = run([{ type: "snapshot", snap: snap(["%1", "%2"]) }]);
    const m2 = modelReducer(m, { type: "event", msg: { t: "panes", panes: [{ id: "%1", status: "waiting", status_detail: "permission prompt" }, { id: "%99", status: "idle" }] } });
    expect(m2.panes["%1"]!.status).toBe("waiting");
    expect(m2.panes["%1"]!.width).toBe(80);
    expect(m2.panes["%2"]).toBe(m.panes["%2"]);
    expect(m2.panes["%99"]).toBeUndefined();
    expect(statusCounts(m2)).toEqual({ waiting: 1, idle: 1 });
    const m3 = modelReducer(m, { type: "event", msg: { t: "panes", panes: [{ id: "%99" }] } });
    expect(m3).toBe(m);
  });

  it("control sets the state", () => {
    const m = run([{ type: "snapshot", snap: snap(["%1"]) }]);
    expect(modelReducer(m, { type: "event", msg: { t: "control", state: "polling" } }).control).toBe("polling");
  });

  it("parseEvent rejects garbage", () => {
    expect(parseEvent("{")).toBeNull();
    expect(parseEvent(new ArrayBuffer(2))).toBeNull();
    expect(parseEvent('{"x":1}')).toBeNull();
    expect(parseEvent('{"t":"ping"}')).toEqual({ t: "ping" });
  });

  it("routes reset/output to streams, the rest to dispatch", () => {
    const frames: (() => void)[] = [];
    const streams = new PaneStreams((cb) => frames.push(cb));
    const dispatched: ModelAction[] = [];
    const got: string[] = [];
    streams.attach("%1", { reset: (b) => got.push("R:" + dec.decode(b)), write: (b) => got.push("W:" + dec.decode(b)) });
    routeEvent({ t: "reset", pane: "%1", data: bytesToB64(enc.encode("a\nb\n")), width: 80, height: 2, cursor: { x: 1, y: 1 } }, (a) => dispatched.push(a), streams);
    routeEvent({ t: "output", pane: "%1", data: bytesToB64(enc.encode("x")) }, (a) => dispatched.push(a), streams);
    routeEvent({ t: "output", pane: "%1", data: bytesToB64(enc.encode("y")) }, (a) => dispatched.push(a), streams);
    routeEvent({ t: "ping" }, (a) => dispatched.push(a), streams);
    routeEvent({ t: "control", state: "ok" }, (a) => dispatched.push(a), streams);
    expect(dispatched).toHaveLength(1);
    expect(frames).toHaveLength(1); // batched into one frame
    frames.shift()!();
    // The sink attached before data arrived: it gets the buffered screen once (replay).
    expect(got).toEqual(["R:a\r\nb\x1b[2;2Hxy"]);
    routeEvent({ t: "output", pane: "%1", data: bytesToB64(enc.encode("z")) }, () => undefined, streams);
    frames.shift()!();
    expect(got.at(-1)).toBe("W:z");
  });
});

describe("PaneStreams", () => {
  it("ignores output before a reset, replays to late sinks, drops on overflow", () => {
    const frames: (() => void)[] = [];
    const s = new PaneStreams((cb) => frames.push(cb), 10);
    const flush = () => {
      while (frames.length) frames.shift()!();
    };
    s.output("%1", enc.encode("lost"));
    expect(s.has("%1")).toBe(false);
    s.reset("%1", enc.encode("base"), 80, 24);
    s.output("%1", enc.encode("+1"));
    flush();
    const got: string[] = [];
    const detach = s.attach("%1", { reset: (b) => got.push("R:" + dec.decode(b)), write: (b) => got.push("W:" + dec.decode(b)) });
    flush();
    expect(got).toEqual(["R:base+1"]);
    s.reset("%1", enc.encode("new"));
    s.output("%1", enc.encode("!"));
    flush();
    expect(got.slice(1)).toEqual(["R:new", "W:!"]);
    const over: string[] = [];
    s.onOverflow = (p) => over.push(p);
    s.output("%1", enc.encode("0123456789"));
    expect(over).toEqual(["%1"]);
    expect(s.has("%1")).toBe(false);
    flush();
    expect(got.at(-1)).toBe("W:0123456789"); // the live terminal still gets it
    detach();
    s.reset("%1", enc.encode("q"));
    flush();
    expect(got).toHaveLength(4); // detached sink gets nothing more
    s.drop("%1");
    expect(s.has("%1")).toBe(false);
  });
});
