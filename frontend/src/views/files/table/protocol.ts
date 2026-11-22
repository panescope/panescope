// The table worker's requests and how an engine answers them (the worker and the page's
// fallback both use this).
import type { Config, Page, Shape, Sort, TableEngine } from "./tableModel";

export type Req =
  | { t: "load"; text?: string; bytes?: ArrayBuffer }
  | { t: "configure"; config: Config }
  | { t: "page"; offset: number; limit: number; sort: Sort }
  | { t: "find"; num: number; sort: Sort };

export type Answer<R extends Req> = R extends { t: "configure" } ? Shape : R extends { t: "page" } ? Page : R extends { t: "find" } ? number : null;

export function handle(engine: TableEngine, req: Req): Shape | Page | number | null {
  switch (req.t) {
    case "load":
      // TextDecoder drops a UTF-8 byte order mark; bytes that are not UTF-8 show as U+FFFD.
      engine.load(req.text ?? new TextDecoder().decode(req.bytes ?? new ArrayBuffer(0)));
      return null;
    case "configure":
      return engine.configure(req.config);
    case "page":
      return engine.page(req.offset, req.limit, req.sort);
    case "find":
      return engine.find(req.num, req.sort);
  }
}
