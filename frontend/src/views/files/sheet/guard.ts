// The page's side of a worker that reads an untrusted file, with its budgets: when the worker
// has an unanswered request and sends nothing for `ms`, or sends an answer larger than `bytes`,
// the page ends the worker and the viewer says it cannot show the file (`onStop`). Answers come
// as UTF-8 JSON in a transferred buffer (serve, below), so the page reads an answer's size before
// it decodes any of it. The worker bounds what it sends by itself; this is the page's own check of
// that. Without Worker support (tests) the reader runs on this thread. Used by the sheet worker
// (guardedClient, the table engine's requests) and the Word worker (docx/).
import type { TableClient } from "../table/client";
import type { Req } from "../table/protocol";

export const WORK_MS = 30_000;
export const ANSWER_MAX = 8 * 1024 * 1024;
/** Why the page ended the worker: no answer in time, or an answer past the size budget. */
export type Stop = "slow" | "large";
export type Limits = { ms: number; bytes: number };
export type Guarded<Q> = { ask: (q: Q) => Promise<unknown>; close: () => void };
type Handler<Q> = (q: Q) => unknown;

/** A statistic that is not a finite number travels as text (JSON has no Infinity). */
export const encodeAnswer = (req: Req, v: unknown): string =>
  JSON.stringify(req.t === "stats" ? Object.fromEntries(Object.entries(v as object).map(([k, x]) => [k, typeof x === "number" && !Number.isFinite(x) ? String(x) : x])) : (v ?? null));
const decodeAnswer = (req: Req, text: string): unknown => {
  const v = JSON.parse(text) as unknown;
  if (req.t !== "stats" || !v || typeof v !== "object") return v;
  return Object.fromEntries(Object.entries(v).map(([k, x]) => [k, typeof x === "string" ? Number(x) : x]));
};

/**
 * An answer's text as UTF-8, or null when it passes `bytes`: never a buffer larger than `bytes`.
 * UTF-8 takes at least one byte per UTF-16 unit and at most three.
 */
export function encodeWithin(text: string, bytes: number): ArrayBuffer | null {
  if (text.length > bytes) return null;
  const enc = new TextEncoder();
  if (text.length * 3 <= bytes) return enc.encode(text).buffer as ArrayBuffer;
  const out = new Uint8Array(bytes);
  const r = enc.encodeInto(text, out);
  return r.read < text.length ? null : out.slice(0, r.written).buffer;
}

/**
 * The worker's side: answer each request `{ id, req }` with `{ id, buf }` (the encoded answer in a
 * transferred buffer), `{ id, large: true }` for an answer past `bytes` (the page ends the worker on
 * it, as on a buffer too large), or `{ id, err }` (a short text).
 */
export function serve<Q>(h: Handler<Q>, encode: (q: Q, v: unknown) => string = (_q, v) => JSON.stringify(v ?? null), bytes: number = ANSWER_MAX): void {
  self.onmessage = (e: MessageEvent) => {
    const { id, req } = e.data as { id: number; req: Q };
    try {
      const buf = encodeWithin(encode(req, h(req)), bytes);
      if (!buf) return self.postMessage({ id, large: true });
      self.postMessage({ id, buf }, { transfer: [buf] });
    } catch (err) {
      self.postMessage({ id, err: String((err as Error)?.message ?? err).slice(0, 200) });
    }
  };
}

export function guarded<Q>(
  spawn: () => Worker,
  local: () => Promise<Handler<Q>>,
  onStop: (why: Stop) => void,
  limits: Limits,
  opts: { transfer?: (q: Q) => Transferable[]; decode?: (q: Q, text: string) => unknown } = {},
): Guarded<Q> {
  if (typeof Worker === "undefined") {
    let h: Promise<Handler<Q>> | null = null;
    return {
      ask: async (q) => {
        h ??= local();
        return (await h)(q);
      },
      close: () => undefined,
    };
  }
  const decode = opts.decode ?? ((_q: Q, text: string) => JSON.parse(text) as unknown);
  const w = spawn();
  const waiting = new Map<number, { q: Q; ok: (v: unknown) => void; bad: (e: Error) => void }>();
  let next = 1;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let dead = false;
  const end = (why: Stop | null, text: string) => {
    if (dead) return;
    dead = true;
    w.terminate();
    if (timer) clearTimeout(timer);
    for (const p of waiting.values()) p.bad(new Error(text));
    waiting.clear();
    if (why) onStop(why);
  };
  // The clock runs while a request is unanswered and starts again with each answer.
  const arm = () => {
    if (timer) clearTimeout(timer);
    timer = waiting.size ? setTimeout(() => end("slow", "the file took too long to read"), limits.ms) : null;
  };
  w.onmessage = (e: MessageEvent) => {
    const { id, buf, err } = (e.data ?? {}) as { id?: number; buf?: unknown; err?: unknown };
    const p = id === undefined ? undefined : waiting.get(id);
    if (!p) return;
    if (typeof err === "string") {
      waiting.delete(id!);
      arm();
      return p.bad(new Error(err.slice(0, 200)));
    }
    if (Object.prototype.toString.call(buf) !== "[object ArrayBuffer]" || (buf as ArrayBuffer).byteLength > limits.bytes) return end("large", "the reader's answer is too large");
    let v: unknown;
    try {
      v = decode(p.q, new TextDecoder().decode(buf as ArrayBuffer));
    } catch {
      return end("large", "the reader's answer could not be read");
    }
    waiting.delete(id!);
    arm();
    p.ok(v);
  };
  w.onerror = (e) => end(null, e.message || "the reader's worker failed");
  return {
    ask: (q) =>
      new Promise((ok, bad) => {
        if (dead) return bad(new Error("the reader's worker was ended"));
        const id = next++;
        waiting.set(id, { q, ok, bad });
        arm();
        w.postMessage({ id, req: q }, opts.transfer?.(q) ?? []);
      }),
    close: () => end(null, "closed"),
  };
}

/** The sheet worker's client: the table engine's requests, a workbook's bytes transferred. */
export function guardedClient(spawn: () => Worker, local: () => Promise<Handler<Req>>, onStop: (why: Stop) => void, limits: Limits = { ms: WORK_MS, bytes: ANSWER_MAX }): TableClient {
  return guarded<Req>(spawn, local, onStop, limits, { transfer: (req) => (req.t === "book" ? [req.bytes] : []), decode: decodeAnswer }) as unknown as TableClient;
}
