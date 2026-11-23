// The page's side of the sheet worker, with its budgets. The workbook is untrusted, so the page
// never waits on the worker without a limit: when the worker has an unanswered request and sends
// nothing for WORK_MS, or sends an answer larger than ANSWER_MAX, the page ends the worker and
// the viewer says it cannot show the file (`onStop`). Answers come as UTF-8 JSON in a transferred
// buffer (sheet.worker.ts), so the page reads an answer's size before it decodes any of it.
// The worker bounds what it sends by itself (xlsx.ts, the table engine's pages); this is the
// page's own check of that. Without Worker support (tests) the reader runs on this thread.
import type { TableClient } from "../table/client";
import type { Req } from "../table/protocol";

export const WORK_MS = 30_000;
export const ANSWER_MAX = 8 * 1024 * 1024;
/** Why the page ended the worker: no answer in time, or an answer past the size budget. */
export type Stop = "slow" | "large";
type Handler = (req: Req) => unknown;

/** A statistic that is not a finite number travels as text (JSON has no Infinity). */
export const encodeAnswer = (req: Req, v: unknown): string =>
  JSON.stringify(req.t === "stats" ? Object.fromEntries(Object.entries(v as object).map(([k, x]) => [k, typeof x === "number" && !Number.isFinite(x) ? String(x) : x])) : (v ?? null));
const decodeAnswer = (req: Req, text: string): unknown => {
  const v = JSON.parse(text) as unknown;
  if (req.t !== "stats" || !v || typeof v !== "object") return v;
  return Object.fromEntries(Object.entries(v).map(([k, x]) => [k, typeof x === "string" ? Number(x) : x]));
};

export function guardedClient(spawn: () => Worker, local: () => Promise<Handler>, onStop: (why: Stop) => void, limits = { ms: WORK_MS, bytes: ANSWER_MAX }): TableClient {
  if (typeof Worker === "undefined") {
    let h: Promise<Handler> | null = null;
    return {
      ask: async (req) => {
        h ??= local();
        return (await h)(req) as never;
      },
      close: () => undefined,
    };
  }
  const w = spawn();
  const waiting = new Map<number, { req: Req; ok: (v: never) => void; bad: (e: Error) => void }>();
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
    timer = waiting.size ? setTimeout(() => end("slow", "the workbook took too long to read"), limits.ms) : null;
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
    if (Object.prototype.toString.call(buf) !== "[object ArrayBuffer]" || (buf as ArrayBuffer).byteLength > limits.bytes) return end("large", "the workbook's answer is too large");
    let v: unknown;
    try {
      v = decodeAnswer(p.req, new TextDecoder().decode(buf as ArrayBuffer));
    } catch {
      return end("large", "the workbook's answer could not be read");
    }
    waiting.delete(id!);
    arm();
    p.ok(v as never);
  };
  w.onerror = (e) => end(null, e.message || "the sheet worker failed");
  return {
    ask: (req) =>
      new Promise((ok, bad) => {
        if (dead) return bad(new Error("the sheet worker was ended"));
        const id = next++;
        waiting.set(id, { req, ok: ok as (v: never) => void, bad });
        arm();
        w.postMessage({ id, req }, req.t === "book" ? [req.bytes] : []);
      }),
    close: () => end(null, "closed"),
  };
}
