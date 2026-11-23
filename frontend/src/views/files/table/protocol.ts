// The table worker's requests and how an engine answers them (the worker and the page's
// fallback both use this).
import type { Config, Page, Shape, Stats, TableEngine, View } from "./tableModel";

/** `broken` (a sheet): it could not be read; `wide`: a sheet's width when only its first columns are held. */
export type Loaded = { binary: boolean; broken?: boolean; wide?: number | null };
/** An Excel workbook opened in the sheet worker (sheet/), or why it cannot be shown. `count`: all its sheets (only the first ones are listed). */
export type Book = { ok: true; sheets: { name: string; hidden: boolean }[]; count: number } |{ ok: false; why: "unpacks-too-large" | "broken"; text: string };

export type Req =
  | { t: "load"; text?: string; bytes?: ArrayBuffer; partial?: boolean }
  | { t: "book"; bytes: ArrayBuffer } // the sheet worker only
  | { t: "sheet"; index: number } // the sheet worker only: load that sheet into the table
  | { t: "configure"; config: Config }
  | { t: "page"; offset: number; limit: number; view: View }
  | { t: "find"; num: number; view: View }
  | { t: "cell"; num: number; col: number } // a shortened cell's whole text
  | { t: "stats"; col: number; view: View };

export type Answer<R extends Req> = R extends { t: "load" } | { t: "sheet" }
  ? Loaded
  : R extends { t: "book" }
    ? Book
  : R extends { t: "configure" }
    ? Shape
    : R extends { t: "page" }
      ? Page
      : R extends { t: "find" }
        ? number
        : R extends { t: "cell" }
          ? string
        : R extends { t: "stats" }
          ? Stats
          : never;

/**
 * The bytes of a file as text, or null when it is binary as the text route judges it (D51: a NUL
 * in the first 8 KiB, or not UTF-8). `partial`: the start of a longer file, cut after its last
 * line break, so a character or a record cut in two is dropped.
 */
export function decodeTable(buf: ArrayBuffer, partial: boolean): string | null {
  let b = new Uint8Array(buf);
  if (b.subarray(0, 8192).includes(0)) return null;
  if (partial) {
    const k = Math.max(b.lastIndexOf(10), b.lastIndexOf(13));
    if (k >= 0) b = b.subarray(0, k + 1);
  }
  try {
    // A UTF-8 byte order mark is dropped; `stream` keeps a character cut at the end out of it.
    return new TextDecoder("utf-8", { fatal: true }).decode(b, { stream: partial });
  } catch {
    return null;
  }
}

export function handle(engine: TableEngine, req: Req): Loaded | Shape | Page | Stats | number | string {
  switch (req.t) {
    case "load": {
      const text = req.text ?? decodeTable(req.bytes ?? new ArrayBuffer(0), !!req.partial);
      if (text === null) {
        engine.load("");
        return { binary: true };
      }
      engine.load(text, !!req.partial);
      return { binary: false };
    }
    case "configure":
      return engine.configure(req.config);
    case "page":
      return engine.page(req.offset, req.limit, req.view);
    case "find":
      return engine.find(req.num, req.view);
    case "stats":
      return engine.stats(req.col, req.view);
    case "cell":
      return engine.cell(req.num, req.col);
    case "book":
    case "sheet":
      throw new Error("a workbook is read in the sheet worker");
  }
}
