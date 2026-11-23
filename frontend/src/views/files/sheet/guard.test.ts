import { encodeAnswer, encodeWithin, guardedClient, serve, type Stop } from "./guard";
import type { Req } from "../table/protocol";

// A stand-in worker: the test answers each request itself, as the sheet worker would.
class FakeWorker {
  onmessage: ((e: MessageEvent) => void) | null = null;
  onerror: ((e: ErrorEvent) => void) | null = null;
  sent: { id: number; req: Req }[] = [];
  ended = false;
  postMessage(m: { id: number; req: Req }) {
    this.sent.push(m);
  }
  terminate() {
    this.ended = true;
  }
  reply(id: number, v: unknown, req: Req) {
    const buf = new TextEncoder().encode(encodeAnswer(req, v)).buffer;
    this.onmessage?.({ data: { id, buf } } as MessageEvent);
  }
}

describe("the sheet worker's guard", () => {
  const g = globalThis as { Worker?: unknown };
  let saved: unknown;
  let w: FakeWorker;
  let stops: Stop[];
  const client = (limits = { ms: 1000, bytes: 1000 }) =>
    guardedClient(
      () => (w = new FakeWorker()) as unknown as Worker,
      () => Promise.reject(new Error("not used")),
      (why) => stops.push(why),
      limits,
    );
  beforeEach(() => {
    saved = g.Worker;
    g.Worker = FakeWorker;
    stops = [];
    vi.useFakeTimers();
  });
  afterEach(() => {
    g.Worker = saved;
    vi.useRealTimers();
  });
  const req: Req = { t: "find", num: 3, view: { sort: null, filters: [], search: "" } };

  it("reads an answer within its budgets, a statistic that is not finite included", async () => {
    const c = client();
    const a = c.ask(req);
    w.reply(1, 2, req);
    expect(await a).toBe(2);
    const sreq: Req = { t: "stats", col: 0, view: req.view };
    const s = c.ask(sreq);
    w.reply(2, { col: 0, rows: 2, filled: 2, empty: 0, distinct: 1, numbers: 2, min: 1e308, max: 1e308, mean: Infinity }, sreq);
    expect(await s).toMatchObject({ min: 1e308, mean: Infinity });
    expect(stops).toEqual([]);
    expect(w.ended).toBe(false);
  });

  it("ends the worker on an answer past the size budget, before reading it", async () => {
    const c = client();
    const a = c.ask(req);
    w.reply(1, "x".repeat(2000), req);
    await expect(a).rejects.toThrow();
    expect(stops).toEqual(["large"]);
    expect(w.ended).toBe(true);
    await expect(c.ask(req)).rejects.toThrow(); // and asks nothing more of it
    expect(w.sent.length).toBe(1);
  });

  it("ends the worker when an unanswered request gets no answer in time; each answer starts the clock again", async () => {
    const c = client();
    const a = c.ask(req);
    vi.advanceTimersByTime(900);
    w.reply(1, 1, req);
    await a;
    const b = c.ask(req);
    const late = c.ask(req);
    vi.advanceTimersByTime(900);
    w.reply(2, 1, req);
    await b;
    expect(stops).toEqual([]);
    vi.advanceTimersByTime(1000);
    await expect(late).rejects.toThrow();
    expect(stops).toEqual(["slow"]);
    expect(w.ended).toBe(true);
  });

  it("an idle worker is never ended; an error answer is a short text; close ends it without a stop", async () => {
    const c = client();
    vi.advanceTimersByTime(60_000);
    const a = c.ask(req);
    w.onmessage?.({ data: { id: 1, err: "E".repeat(5000) } } as MessageEvent);
    await expect(a).rejects.toThrow(/^E{200}$/);
    c.close();
    expect(w.ended).toBe(true);
    expect(stops).toEqual([]);
  });

  it("a too-large mark from the worker ends it as large", async () => {
    const c = client();
    const a = c.ask(req);
    w.onmessage?.({ data: { id: 1, large: true } } as MessageEvent);
    await expect(a).rejects.toThrow();
    expect(stops).toEqual(["large"]);
    expect(w.ended).toBe(true);
  });
});

describe("the worker's side of the guard", () => {
  it("encodes an answer within its limit and refuses one past it without a buffer larger than the limit", () => {
    const dec = (b: ArrayBuffer | null) => (b ? new TextDecoder().decode(b) : null);
    expect(dec(encodeWithin("abc", 10))).toBe("abc");
    expect(dec(encodeWithin("é".repeat(5), 10))).toBe("é".repeat(5)); // 10 bytes: just within
    expect(encodeWithin("é".repeat(6), 10)).toBeNull(); // 12 bytes
    expect(encodeWithin("x".repeat(11), 10)).toBeNull(); // past it by length, never encoded
    expect(encodeWithin("€".repeat(3), 9)?.byteLength).toBe(9);
  });

  it("sends an answer past its limit as too large, so the page ends the worker", () => {
    const s = self as unknown as { onmessage: ((e: MessageEvent) => void) | null; postMessage: (m: unknown, o?: unknown) => void };
    const saved = { on: s.onmessage, post: s.postMessage };
    const sent: unknown[] = [];
    s.postMessage = (m) => sent.push(m);
    try {
      serve<number>((n) => "x".repeat(n), undefined, 100);
      s.onmessage!({ data: { id: 1, req: 10 } } as MessageEvent);
      s.onmessage!({ data: { id: 2, req: 1000 } } as MessageEvent);
    } finally {
      s.onmessage = saved.on;
      s.postMessage = saved.post;
    }
    expect((sent[0] as { buf: ArrayBuffer }).buf.byteLength).toBe(12);
    expect(sent[1]).toEqual({ id: 2, large: true });
  });
});
