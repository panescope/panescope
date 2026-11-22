// The table's worker: parsing and sorting stay off the page's thread. Messages are routed to a
// TableEngine (tableModel.ts) through protocol.ts.
import { handle, type Req } from "./protocol";
import { TableEngine } from "./tableModel";

const engine = new TableEngine();
self.onmessage = (e: MessageEvent) => {
  const { id, req } = e.data as { id: number; req: Req };
  try {
    self.postMessage({ id, ok: handle(engine, req) });
  } catch (err) {
    self.postMessage({ id, err: String((err as Error)?.message ?? err) });
  }
};
