// The sheet worker: the Excel reader and the table engine, off the page's thread (book.ts).
import { sheetHandler } from "./book";

const h = sheetHandler();
self.onmessage = (e: MessageEvent) => {
  const { id, req } = e.data;
  try {
    self.postMessage({ id, ok: h(req) });
  } catch (err) {
    self.postMessage({ id, err: String((err as Error)?.message ?? err) });
  }
};
