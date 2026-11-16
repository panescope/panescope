// The server pick (storage, fallback), ids that carry the server, the model and the
// events socket with several servers, grouping under All.
import { api } from "../api/client";
import { setTransport, transport, type SocketLike, type Transport } from "../api/transport";
import { idNum, keyOf, serverQuery, splitKey, type Pane, type ServerInfo, type Snapshot } from "../api/types";
import { bytesToB64 } from "../lib/base64";
import { EventsConnection } from "./connection";
import { defaultLayout, reconcile } from "./layout";
import { emptyModel, modelReducer, routeEvent, type KeyState, type ModelAction } from "./model";
import {
  firstPick, groupByServer, inPick, loadPick, orderServers, PICK_KEY, pickLabel, pickNames, resolvePick, savePick, termHash, termKeyFromHash,
} from "./servers";
import { PaneStreams } from "./streams";

const enc = new TextEncoder();
const dec = new TextDecoder();

const SERVERS: ServerInfo[] = [
  { name: "scratch", default: false, version: "3.8", watchable: true, reason: null, control: null },
  { name: "work", default: true, version: "3.8", watchable: true, reason: null, control: "ok" },
  { name: "legacy", default: false, version: "3.2a", watchable: false, reason: "tmux 3.2a — not watched, it could crash", control: null },
  { name: "lab", default: false, version: "3.8", watchable: true, reason: null, control: "ok" },
];

function pane(id: string, session: string): Pane {
  return {
    id, target: `${session}:1.1`, session, window_index: 1, pane_index: 1, width: 80, height: 24, active: true, title: "",
    cwd: "/home/alice", pane_pid: 1, dead: false, proc: null, kind: "shell", status: "idle", status_detail: null, project: null,
    branch: null, last_output: null,
  };
}

/** Two servers whose sessions, windows and panes share ids ($0, @0, %0). */
function snap(servers: string[], list: ServerInfo[] = SERVERS): Snapshot {
  return {
    ts: 1000, control: "ok", servers: list,
    sessions: servers.map((s) => ({
      id: "$0", server: s, name: "main", attached: 0, created: 0,
      windows: [{ id: "@0", index: 1, name: "w", active: true, zoomed: false, panes: [pane("%0", "main")] }],
    })),
  };
}

afterEach(() => {
  vi.restoreAllMocks();
  try {
    localStorage.clear();
  } catch {
    /* */
  }
});

describe("ids carry the server", () => {
  it("keys are bare on the default server and qualified elsewhere", () => {
    expect(keyOf("%0", "work", "work")).toBe("%0");
    expect(keyOf("%0", "lab", "work")).toBe("lab/%0");
    expect(keyOf("%0", undefined, "work")).toBe("%0");
    expect(keyOf("%0", "lab", null)).toBe("%0"); // an older backend: everything is the default's
    expect(splitKey("lab/%0")).toEqual({ server: "lab", id: "%0" });
    expect(splitKey("%0")).toEqual({ server: null, id: "%0" });
    expect(idNum("lab/%12")).toBe("12");
    expect(idNum("lab/$3")).toBe("3");
    expect(serverQuery("%1")).toBe("");
    expect(serverQuery("lab/%1")).toBe("?server=lab");
    expect(serverQuery("lab/%1", "&")).toBe("&server=lab");
  });

  it("the API calls add ?server= only for another server", async () => {
    const paths: string[] = [];
    const prev = transport();
    setTransport({
      ...prev,
      fetch: async (path) => {
        paths.push(path);
        return new Response("{}", { status: 200, headers: { "content-type": "application/json" } });
      },
    } as Transport);
    try {
      await api.sendKeys("%3", ["Enter"]);
      await api.sendKeys("lab/%3", ["Enter"]);
      await api.capture("lab/%3", 50);
      await api.killSession("lab/$2");
      await api.renameWindow("scratch/@4", "x");
      await api.newSession("n", "/home/alice", "shell");
      await api.newSession("n", "/home/alice", "shell", "lab");
      await api.sessions("lab");
    } finally {
      setTransport(prev);
    }
    expect(paths).toEqual([
      "/api/panes/3/keys",
      "/api/panes/3/keys?server=lab",
      "/api/panes/3/capture?lines=50&server=lab",
      "/api/sessions/2?server=lab",
      "/api/windows/4?server=scratch",
      "/api/sessions",
      "/api/sessions?server=lab",
      "/api/sessions?server=lab",
    ]);
  });

  it("terminal hashes round-trip", () => {
    expect(termHash("%7")).toBe("#term-7");
    expect(termHash("lab/%7")).toBe("#term-lab/7");
    expect(termKeyFromHash("#term-7")).toBe("%7");
    expect(termKeyFromHash("#term-lab/7")).toBe("lab/%7");
    expect(termKeyFromHash("#term-a b/7")).toBeNull();
    expect(termKeyFromHash("#term-")).toBeNull();
  });
});

describe("the picker", () => {
  it("lists the default first, then the others by name", () => {
    expect(orderServers(SERVERS).map((s) => s.name)).toEqual(["work", "lab", "legacy", "scratch"]);
    expect(pickLabel(null, "work")).toBe("work");
    expect(pickLabel({ kind: "all" }, "work")).toBe("All servers");
    expect(pickLabel({ kind: "all" }, "work", true)).toBe("All"); // a narrow screen
    expect(pickLabel({ kind: "one", name: "lab" }, "work", true)).toBe("lab");
    expect(pickNames(null)).toBeNull();
    expect(pickNames({ kind: "all" })).toBe("all");
    expect(pickNames({ kind: "one", name: "lab" })).toEqual(["lab"]);
  });

  it("keeps the pick in this browser, and survives storage that throws", () => {
    expect(loadPick()).toBeNull();
    savePick({ kind: "one", name: "lab" });
    expect(localStorage.getItem(PICK_KEY)).toBe("lab");
    expect(loadPick()).toEqual({ kind: "one", name: "lab" });
    savePick({ kind: "all" });
    expect(loadPick()).toEqual({ kind: "all" });
    localStorage.setItem(PICK_KEY, "../etc");
    expect(loadPick()).toBeNull();
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("SecurityError");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("QuotaExceeded");
    });
    expect(loadPick()).toBeNull();
    expect(savePick({ kind: "all" })).toBe(false);
  });

  it("saves a pick that comes from a terminal link, so a reload keeps it", () => {
    savePick({ kind: "one", name: "scratch" });
    // A link to a pane of another server (Projects, a process): picked and saved.
    expect(firstPick("#term-lab/3")).toEqual({ pick: { kind: "one", name: "lab" }, unsaved: false });
    expect(localStorage.getItem(PICK_KEY)).toBe("lab");
    expect(loadPick()).toEqual({ kind: "one", name: "lab" }); // the reload
    // A link inside the stored pick, or no link: the stored pick, nothing written.
    expect(firstPick("#term-lab/9")).toEqual({ pick: { kind: "one", name: "lab" }, unsaved: false });
    expect(firstPick("")).toEqual({ pick: { kind: "one", name: "lab" }, unsaved: false });
    // A link to the default server: picked, saved by the view once the default's name is known.
    expect(firstPick("#term-4")).toEqual({ pick: null, unsaved: true });
    expect(localStorage.getItem(PICK_KEY)).toBe("lab");
    // All covers every server: kept.
    savePick({ kind: "all" });
    expect(firstPick("#term-scratch/1")).toEqual({ pick: { kind: "all" }, unsaved: false });
    expect(localStorage.getItem(PICK_KEY)).toBe("*");
    // Nothing stored and a link to the default: nothing to save.
    localStorage.clear();
    expect(firstPick("#term-4")).toEqual({ pick: null, unsaved: false });
  });

  it("falls back to the default with a note when the picked server is gone or greyed", () => {
    expect(resolvePick(null, SERVERS)).toEqual({ pick: null, note: null });
    expect(resolvePick({ kind: "all" }, SERVERS)).toEqual({ pick: { kind: "all" }, note: null });
    expect(resolvePick({ kind: "one", name: "lab" }, SERVERS)).toEqual({ pick: { kind: "one", name: "lab" }, note: null });
    expect(resolvePick({ kind: "one", name: "work" }, SERVERS)).toEqual({ pick: null, note: null });
    const gone = resolvePick({ kind: "one", name: "pscheck" }, SERVERS);
    expect(gone.pick).toBeNull();
    expect(gone.note).toBe("tmux server “pscheck” is no longer there — showing work.");
    const old = resolvePick({ kind: "one", name: "legacy" }, SERVERS);
    expect(old.pick).toBeNull();
    expect(old.note).toContain("cannot be watched (tmux 3.2a");
    // Nothing to check against yet: the stored pick stands.
    expect(resolvePick({ kind: "one", name: "pscheck" }, [])).toEqual({ pick: { kind: "one", name: "pscheck" }, note: null });
  });

  it("decides on the client which keys belong to the pick", () => {
    expect(inPick("%0", null)).toBe(true);
    expect(inPick("lab/%0", null)).toBe(false);
    expect(inPick("%0", { kind: "one", name: "lab" })).toBe(false); // never a default pane while looking elsewhere
    expect(inPick("lab/%0", { kind: "one", name: "lab" })).toBe(true);
    expect(inPick("scratch/%0", { kind: "one", name: "lab" })).toBe(false);
    expect(inPick("scratch/%0", { kind: "all" })).toBe(true);
  });

  it("groups sessions under one heading per server under All", () => {
    const server = (id: string) => splitKey(id).server ?? "work";
    const g = groupByServer(["scratch/%0", "%3", "lab/%1", "%0", "lab/%0", "zzz/%1"], server, SERVERS);
    expect(g).toEqual([
      { server: "work", isDefault: true, ids: ["%3", "%0"] },
      { server: "lab", isDefault: false, ids: ["lab/%1", "lab/%0"] },
      { server: "scratch", isDefault: false, ids: ["scratch/%0"] },
      { server: "zzz", isDefault: false, ids: ["zzz/%1"] },
    ]);
    expect(groupByServer([], server, SERVERS)).toEqual([]);
  });
});

describe("the model with several servers", () => {
  const ev = (msg: ModelAction extends infer A ? (A extends { type: "event"; msg: infer M } ? M : never) : never): ModelAction => ({ type: "event", msg });

  it("keys two servers' %0 apart, with refs and the server on each pane", () => {
    const m = modelReducer(emptyModel, ev({ t: "snapshot", ...snap(["work", "lab"]) }));
    expect(m.paneIds).toEqual(["%0", "lab/%0"]);
    expect(m.defaultServer).toBe("work");
    expect(m.panes["lab/%0"]!.server).toBe("lab");
    expect(m.panes["%0"]!.server).toBe("work");
    expect(m.refs["lab/%0"]).toEqual({ sessionId: "lab/$0", sessionName: "main", windowId: "lab/@0", windowName: "w" });
    expect(m.sessions.map((s) => s.id)).toEqual(["$0", "lab/$0"]);
    expect(m.sessions[1]!.windows[0]!.panes[0]!.id).toBe("lab/%0");
  });

  it("merges deltas into the pane of the right server", () => {
    const m = modelReducer(emptyModel, ev({ t: "snapshot", ...snap(["work", "lab"]) }));
    const m2 = modelReducer(m, ev({ t: "panes", panes: [{ id: "%0", server: "lab", status: "waiting" }] }));
    expect(m2.panes["lab/%0"]!.status).toBe("waiting");
    expect(m2.panes["lab/%0"]!.id).toBe("lab/%0");
    expect(m2.panes["%0"]!.status).toBe("idle");
    const m3 = modelReducer(m2, ev({ t: "panes", panes: [{ id: "%0", server: "work", status: "working" }] }));
    expect(m3.panes["%0"]!.status).toBe("working");
  });

  it("an older backend (no list of servers) keeps bare ids", () => {
    const { servers: _s, ...old } = snap(["work"]);
    const m = modelReducer(emptyModel, ev({ t: "snapshot", ...old }));
    expect(m.paneIds).toEqual(["%0"]);
    expect(m.defaultServer).toBeNull();
    expect(modelReducer(m, ev({ t: "control", state: "polling" })).control).toBe("polling");
  });

  it("a pick drops what lies outside it at once, and later snapshots are kept to it", () => {
    let m = modelReducer(emptyModel, ev({ t: "snapshot", ...snap(["work", "lab"]) }));
    m = modelReducer(m, { type: "pick", servers: ["lab"] });
    expect(m.paneIds).toEqual(["lab/%0"]);
    expect(m.panes["%0"]).toBeUndefined();
    // A snapshot still in flight for the old pick shows nothing of the default server.
    m = modelReducer(m, ev({ t: "snapshot", ...snap(["work", "lab"]) }));
    expect(m.paneIds).toEqual(["lab/%0"]);
    m = modelReducer(m, { type: "pick", servers: null });
    m = modelReducer(m, ev({ t: "snapshot", ...snap(["work", "lab"]) }));
    expect(m.paneIds).toEqual(["%0", "lab/%0"]);
  });

  it("tracks control per watched server", () => {
    let m = modelReducer(emptyModel, { type: "pick", servers: ["lab"] });
    m = modelReducer(m, ev({ t: "snapshot", ...snap(["lab"]) }));
    expect(m.control).toBe("ok");
    expect(modelReducer(m, ev({ t: "control", state: "polling", server: "work" })).control).toBe("ok"); // not looked at
    m = modelReducer(m, ev({ t: "control", state: "polling", server: "lab" }));
    expect(m.control).toBe("polling");
  });

  it("routes output and resets to the pane of the right server", () => {
    const frames: (() => void)[] = [];
    const streams = new PaneStreams((cb) => frames.push(cb));
    const keys: KeyState = { defaultName: null };
    const got: Record<string, string[]> = { "%0": [], "lab/%0": [] };
    for (const k of Object.keys(got)) streams.attach(k, { reset: (b) => got[k]!.push("R:" + dec.decode(b)), write: (b) => got[k]!.push("W:" + dec.decode(b)) });
    const d = () => undefined;
    routeEvent({ t: "snapshot", ...snap(["work", "lab"]) }, d, streams, keys);
    expect(keys.defaultName).toBe("work");
    const b = (s: string) => bytesToB64(enc.encode(s));
    routeEvent({ t: "reset", pane: "%0", server: "lab", data: b("L"), width: 80, height: 1 }, d, streams, keys);
    routeEvent({ t: "reset", pane: "%0", server: "work", data: b("D"), width: 80, height: 1 }, d, streams, keys);
    routeEvent({ t: "output", pane: "%0", server: "lab", data: b("l") }, d, streams, keys);
    while (frames.length) frames.shift()!();
    expect(got["lab/%0"]).toEqual(["R:Ll"]);
    expect(got["%0"]).toEqual(["R:D"]);
  });
});

describe("layout across servers", () => {
  it("does not prune the layout of a server the view does not look at", () => {
    const l = { ...defaultLayout(), order: ["%1", "lab/%0", "%2"], pinned: ["%2"], sizes: { "%1": { span: 2 as const, h: 2 as const } } };
    const lab = (id: string) => inPick(id, { kind: "one", name: "lab" });
    const r = reconcile(l, ["lab/%0", "lab/%1"], lab);
    expect(r.order).toEqual(["%1", "lab/%0", "%2", "lab/%1"]);
    expect(r.pinned).toEqual(["%2"]);
    expect(r.sizes).toEqual(l.sizes);
    // Back on the default: lab's entries stay, the default's vanished ones go.
    const r2 = reconcile(r, ["%1"], (id) => inPick(id, null));
    expect(r2.order).toEqual(["%1", "lab/%0", "lab/%1"]);
    expect(r2.pinned).toEqual([]);
  });
});

describe("the events socket and the pick", () => {
  class Sock implements SocketLike {
    readyState = 0;
    binaryType: BinaryType = "blob";
    onopen: ((ev: Event) => void) | null = null;
    onmessage: ((ev: MessageEvent) => void) | null = null;
    onclose: ((ev: CloseEvent) => void) | null = null;
    onerror: ((ev: Event) => void) | null = null;
    sent: unknown[] = [];
    send(d: string | ArrayBufferLike | ArrayBufferView) {
      this.sent.push(JSON.parse(String(d)));
    }
    close() {
      this.readyState = 3;
    }
    open() {
      this.readyState = 1;
      this.onopen?.(new Event("open"));
    }
    push(o: unknown) {
      this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(o) }));
    }
  }

  function setup() {
    const socks: Sock[] = [];
    const prev = transport();
    setTransport({ ...prev, socket: () => (socks.push(new Sock()), socks.at(-1)!) } as Transport);
    const got: string[] = [];
    const c = new EventsConnection((m) => got.push(m.t === "snapshot" ? `snapshot:${m.sessions.map((s) => s.server).join(",")}` : m.t), () => undefined, new PaneStreams(() => undefined), 0);
    return { socks, got, c, restore: () => setTransport(prev) };
  }

  it("names the servers on connect, skips the connect-time default snapshot, and never subscribes outside the pick", () => {
    vi.useFakeTimers();
    const { socks, got, c, restore } = setup();
    try {
      c.setServers(["lab"], (k) => inPick(k, { kind: "one", name: "lab" }));
      c.start();
      const ws = socks[0]!;
      ws.open();
      expect(ws.sent[0]).toEqual({ t: "servers", names: ["lab"] });
      ws.push({ t: "snapshot", ...snap(["work"]) }); // sent by the server before it read ours
      ws.push({ t: "snapshot", ...snap(["lab"]) });
      expect(got).toEqual(["snapshot:lab"]);
      c.setSubscriptions(["%0", "lab/%0"]);
      vi.runAllTimers();
      expect(ws.sent.at(-1)).toEqual({ t: "subscribe", panes: ["lab/%0"] });
      // Back to the default: the socket says so by name (it looked elsewhere before).
      c.setServers(null, (k) => inPick(k, null));
      expect(ws.sent.at(-2)).toEqual({ t: "servers", names: ["work"] });
      expect(ws.sent.at(-1)).toEqual({ t: "subscribe", panes: ["%0"] });
    } finally {
      c.stop();
      restore();
      vi.useRealTimers();
    }
  });

  it("the default pick on a fresh socket sends no servers message, as before", () => {
    const { socks, got, c, restore } = setup();
    try {
      c.start();
      socks[0]!.open();
      socks[0]!.push({ t: "snapshot", ...snap(["work"]) });
      expect(socks[0]!.sent.filter((m) => (m as { t: string }).t === "servers")).toEqual([]);
      expect(got).toEqual(["snapshot:work"]);
    } finally {
      c.stop();
      restore();
    }
  });
});
