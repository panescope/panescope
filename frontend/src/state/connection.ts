// /ws/events client: auto-reconnect with backoff, debounced full-set subscribe, and the
// tmux servers it looks at ({"t": "servers"}, sent at once and again on every reconnect).
// The socket counts as open, and the backoff starts over, only once a frame arrives: a hub accepts
// the socket of a machine it refuses (offline, update needed) and closes it at once, and such a
// socket must back off as it does when the backend itself is down.
import { transport, WS_OPEN, type SocketLike } from "../api/transport";
import type { EventMsg } from "../api/types";
import { defaultOf, parseEvent } from "./model";
import type { PaneStreams } from "./streams";
import { addr } from "../api/address";

export type SocketState = "connecting" | "open" | "closed";

export class EventsConnection {
  private ws: SocketLike | null = null;
  private stopped = true;
  private attempt = 0;
  private retryTimer: ReturnType<typeof setTimeout> | null = null;
  private subTimer: ReturnType<typeof setTimeout> | null = null;
  private wanted = new Set<string>();
  private sent: string | null = null; // JSON of the last subscribe sent on this socket
  private sentSet = new Set<string>();
  private servers: string[] | "all" | null = null; // null: the default server only
  private allow: (key: string) => boolean = () => true;
  private sentServers = false; // this socket was told about servers (so going back to the default needs a message)
  private skipSnapshot = false; // the snapshot sent on connect is the default server's: not the answer to our pick
  private defaultName: string | null = null;
  private live = false; // this socket delivered a frame
  state: SocketState = "closed";
  nextRetryAt = 0;

  constructor(
    private onMessage: (m: EventMsg) => void,
    private onState: (s: SocketState) => void,
    private streams: PaneStreams,
    private debounceMs = 150,
  ) {}

  start(): void {
    if (!this.stopped) return;
    this.stopped = false;
    this.open();
  }

  stop(): void {
    this.stopped = true;
    if (this.retryTimer) clearTimeout(this.retryTimer);
    if (this.subTimer) clearTimeout(this.subTimer);
    this.retryTimer = this.subTimer = null;
    const ws = this.ws;
    this.ws = null;
    if (ws) {
      ws.onclose = ws.onmessage = ws.onerror = ws.onopen = null;
      try {
        ws.close(1000);
      } catch {
        /* ignore */
      }
    }
    this.setState("closed");
  }

  /** Skip the backoff wait (e.g. health just came back). */
  reconnectNow(): void {
    if (this.stopped || this.state !== "closed") return;
    if (this.retryTimer) clearTimeout(this.retryTimer);
    this.retryTimer = null;
    this.attempt = 0;
    this.open();
  }

  /** Full set of panes whose output we want (visible cards). Debounced. */
  setSubscriptions(ids: Iterable<string>): void {
    this.wanted = new Set(ids);
    if (this.subTimer) clearTimeout(this.subTimer);
    this.subTimer = setTimeout(() => {
      this.subTimer = null;
      this.sendSubscribe();
    }, this.debounceMs);
  }

  /**
   * The servers to look at (null: the default only) and which keys belong to them: the
   * subscription never names a pane outside the pick, whatever is still mounted.
   */
  setServers(names: string[] | "all" | null, allow: (key: string) => boolean): void {
    const same = JSON.stringify(names) === JSON.stringify(this.servers);
    this.servers = names;
    this.allow = allow;
    if (!same) this.sendServers(false);
    this.sendSubscribe();
  }

  private sendServers(onOpen: boolean): void {
    if (!this.ws || this.ws.readyState !== WS_OPEN) return;
    let names = this.servers;
    if (names === null) {
      if (onOpen || !this.sentServers) return; // a fresh socket looks at the default server already
      if (!this.defaultName) return;
      names = [this.defaultName];
    }
    try {
      this.ws.send(JSON.stringify({ t: "servers", names }));
      this.sentServers = true;
      if (onOpen) this.skipSnapshot = true;
    } catch {
      /* socket closing; onclose handles it */
    }
  }

  private sendSubscribe(): void {
    const panes = [...this.wanted].filter((k) => this.allow(k)).sort();
    const json = JSON.stringify({ t: "subscribe", panes });
    if (!this.ws || this.ws.readyState !== WS_OPEN || json === this.sent) return;
    const keep = new Set(panes);
    for (const id of this.sentSet) if (!keep.has(id)) this.streams.drop(id);
    try {
      this.ws.send(json);
      this.sent = json;
      this.sentSet = new Set(panes);
    } catch {
      /* socket closing; onclose handles it */
    }
  }

  private setState(s: SocketState): void {
    if (this.state === s) return;
    this.state = s;
    this.onState(s);
  }

  private open(): void {
    this.setState("connecting");
    let ws: SocketLike;
    try {
      ws = transport().socket(addr("/ws/events"));
    } catch {
      this.scheduleRetry();
      return;
    }
    this.ws = ws;
    this.live = false;
    ws.onopen = () => {
      this.sent = null;
      this.sentSet = new Set();
      this.sentServers = false;
      this.skipSnapshot = false;
      this.sendServers(true);
      this.sendSubscribe();
    };
    ws.onmessage = (ev) => {
      if (!this.live) {
        this.live = true;
        this.attempt = 0;
        this.setState("open");
      }
      const m = parseEvent(ev.data);
      if (!m) return;
      if (m.t === "snapshot" && m.servers) {
        this.defaultName = defaultOf(m.servers);
        if (this.skipSnapshot) {
          // The connect-time snapshot answers for the default server; the answer to our
          // `servers` message follows. Pass it through only when that is what we asked for.
          this.skipSnapshot = false;
          const s = this.servers;
          if (!(Array.isArray(s) && s.length === 1 && s[0] === this.defaultName)) return;
        }
      }
      this.onMessage(m);
    };
    ws.onerror = () => {
      /* onclose follows */
    };
    ws.onclose = () => {
      if (this.ws !== ws) return;
      this.ws = null;
      this.streams.clear();
      this.sent = null;
      this.sentSet = new Set();
      this.setState("closed");
      this.scheduleRetry();
    };
  }

  private scheduleRetry(): void {
    if (this.stopped) return;
    const base = Math.min(15000, 1000 * 2 ** this.attempt);
    const delay = base * (0.75 + Math.random() * 0.5);
    this.attempt++;
    this.nextRetryAt = Date.now() + delay;
    this.retryTimer = setTimeout(() => {
      this.retryTimer = null;
      if (!this.stopped) this.open();
    }, delay);
  }
}
