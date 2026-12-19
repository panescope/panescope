// The events socket's backoff (state/connection.ts): a socket the hub accepts and closes at once
// (a machine offline or needing an update) backs off as the backend being down does.
import { setTransport, transport, type SocketLike, type Transport } from "../api/transport";
import { EventsConnection, type SocketState } from "./connection";
import { PaneStreams } from "./streams";

class Sock implements SocketLike {
  readyState = 0;
  binaryType: BinaryType = "blob";
  onopen: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  onclose: ((ev: CloseEvent) => void) | null = null;
  onerror: ((ev: Event) => void) | null = null;
  send() {}
  close() {
    this.readyState = 3;
  }
  open() {
    this.readyState = 1;
    this.onopen?.(new Event("open"));
  }
  closed(code: number, reason = "") {
    this.readyState = 3;
    this.onclose?.(new CloseEvent("close", { code, reason }));
  }
  push(o: unknown) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(o) }));
  }
}

let prev: Transport;
let socks: Sock[];
/** What each new socket does as soon as it is made. */
let behave: (s: Sock) => void;

beforeEach(() => {
  vi.useFakeTimers();
  vi.spyOn(Math, "random").mockReturnValue(0.5); // no jitter: the delays are 1, 2, 4, 8, 15, 15 s …
  socks = [];
  behave = () => undefined;
  prev = transport();
  setTransport({
    ...prev,
    socket: () => {
      const s = new Sock();
      socks.push(s);
      queueMicrotask(() => behave(s));
      return s;
    },
  } as Transport);
});
afterEach(() => {
  setTransport(prev);
  vi.restoreAllMocks();
  vi.useRealTimers();
});

const refused = (s: Sock) => {
  s.open();
  s.closed(4503, "offline");
};
const snapshot = { t: "snapshot", sessions: [], windows: [], panes: [], control: "polling" };

async function run(ms: number) {
  await vi.advanceTimersByTimeAsync(ms);
}

describe("the events socket's backoff", () => {
  it("a socket accepted and closed at once with 4503 backs off to 15 s and is never open", async () => {
    const states: SocketState[] = [];
    behave = refused;
    const c = new EventsConnection(() => undefined, (s) => states.push(s), new PaneStreams(() => undefined), 0);
    c.start();
    try {
      await run(60_000);
      // At 0, 1, 3, 7, 15, 30, 45 and 60 s: 8 sockets in a minute, not one a second.
      expect(socks.length).toBe(8);
      expect(states).not.toContain("open");
      await run(60_000);
      expect(socks.length).toBe(12); // one every 15 s from then on
    } finally {
      c.stop();
    }
  });

  it("starts over once a socket delivers a frame, and reconnects at once after a dropped live socket", async () => {
    const states: SocketState[] = [];
    behave = refused;
    const c = new EventsConnection(() => undefined, (s) => states.push(s), new PaneStreams(() => undefined), 0);
    c.start();
    try {
      await run(31_000); // sockets at 0, 1, 3, 7, 15, 30 s
      expect(socks.length).toBe(6);
      behave = (s) => {
        s.open();
        s.push(snapshot);
      };
      await run(15_000); // the machine is back: the next try opens and delivers
      expect(socks.length).toBe(7);
      expect(states.at(-1)).toBe("open");
      socks.at(-1)!.closed(1001);
      behave = refused;
      await run(1_000); // the backoff started over: 1 s, not 15 s
      expect(socks.length).toBe(8);
    } finally {
      c.stop();
    }
  });
});
