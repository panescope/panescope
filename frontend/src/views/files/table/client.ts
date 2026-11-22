// The page's side of the table worker: one request, one answer. Without Worker support (tests),
// the same engine runs on the page's thread behind the same interface.
import { handle, type Answer, type Req } from "./protocol";
import { TableEngine } from "./tableModel";

export type TableClient = { ask<R extends Req>(req: R): Promise<Answer<R>>; close(): void };

export function tableClient(): TableClient {
  if (typeof Worker === "undefined") {
    const engine = new TableEngine();
    return { ask: async (req) => handle(engine, req) as never, close: () => undefined };
  }
  const w = new Worker(new URL("./table.worker.ts", import.meta.url), { type: "module" });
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
        w.postMessage({ id, req }, req.t === "load" && req.bytes ? [req.bytes] : []);
      }),
    close: () => {
      w.terminate();
      for (const p of waiting.values()) p.bad(new Error("closed"));
      waiting.clear();
    },
  };
}
