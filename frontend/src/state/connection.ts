// /ws/events client: auto-reconnect with backoff, debounced full-set subscribe.
import { transport, WS_OPEN, type SocketLike } from "../api/transport";
import type { EventMsg } from "../api/types";
import { parseEvent } from "./model";
import type { PaneStreams } from "./streams";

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

  private sendSubscribe(): void {
    const panes = [...this.wanted].sort();
    const json = JSON.stringify({ t: "subscribe", panes });
    if (!this.ws || this.ws.readyState !== WS_OPEN || json === this.sent) return;
    for (const id of this.sentSet) if (!this.wanted.has(id)) this.streams.drop(id);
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
      ws = transport().socket("/ws/events");
    } catch {
      this.scheduleRetry();
      return;
    }
    this.ws = ws;
    ws.onopen = () => {
      this.attempt = 0;
      this.sent = null;
      this.sentSet = new Set();
      this.setState("open");
      this.sendSubscribe();
    };
    ws.onmessage = (ev) => {
      const m = parseEvent(ev.data);
      if (m) this.onMessage(m);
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
