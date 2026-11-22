// The page's side of the table worker: one request, one answer. Without Worker support (tests),
// the same engine runs on the page's thread behind the same interface. The sheet viewer
// (sheet/) uses the same client with its own worker.
import { handle, type Answer, type Req } from "./protocol";
import { TableEngine } from "./tableModel";

export type TableClient = { ask<R extends Req>(req: R): Promise<Answer<R>>; close(): void };
type Handler = (req: Req) => unknown;

/** A client for a worker made by `spawn`, or for `local()` on this thread where there are no workers. */
export function workerClient(spawn: () => Worker, local: () => Handler | Promise<Handler>): TableClient {
  if (typeof Worker === "undefined") {
    let h: Promise<Handler> | null = null;
    return {
      ask: async (req) => {
        h ??= Promise.resolve(local());
        return (await h)(req) as never;
      },
      close: () => undefined,
    };
  }
  const w = spawn();
  const waiting = new Map<number, { ok: (v: never) => void; bad: (e: Error) => void }>();
  let next = 1;
  w.onmessage = (e: MessageEvent) => {
    const { id, ok, err } = e.data as { id: number; ok?: unknown; err?: string };
    const p = waiting.get(id);
    waiting.delete(id);
    if (err !== undefined) p?.bad(new Error(err));
    else p?.ok(ok as never);
  };
  w.onerror = (e) => {
    for (const p of waiting.values()) p.bad(new Error(e.message || "the table worker failed"));
    waiting.clear();
  };
  return {
    ask: (req) =>
      new Promise((ok, bad) => {
        const id = next++;
        waiting.set(id, { ok: ok as (v: never) => void, bad });
        const bytes = (req.t === "load" || req.t === "book") && req.bytes;
        w.postMessage({ id, req }, bytes ? [bytes] : []);
      }),
    close: () => {
      w.terminate();
      for (const p of waiting.values()) p.bad(new Error("closed"));
      waiting.clear();
    },
  };
}

export function tableClient(): TableClient {
  return workerClient(
    () => new Worker(new URL("./table.worker.ts", import.meta.url), { type: "module" }),
    () => {
      const engine = new TableEngine();
      return (req) => handle(engine, req);
    },
  );
}
