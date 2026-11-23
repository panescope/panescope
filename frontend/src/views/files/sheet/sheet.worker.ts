// The sheet worker: the Excel reader and the table engine, off the page's thread (book.ts). Each
// answer goes back as UTF-8 JSON in a transferred buffer, so the page can check its size before
// reading it (guard.ts); an error as a short text.
import { encodeAnswer } from "./guard";
import { sheetHandler } from "./book";

const h = sheetHandler();
const enc = new TextEncoder();
self.onmessage = (e: MessageEvent) => {
  const { id, req } = e.data;
  try {
    const buf = enc.encode(encodeAnswer(req, h(req))).buffer;
    self.postMessage({ id, buf }, { transfer: [buf] });
  } catch (err) {
    self.postMessage({ id, err: String((err as Error)?.message ?? err).slice(0, 200) });
  }
};
