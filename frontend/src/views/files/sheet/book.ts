// The sheet worker's state: the open workbook and a table engine holding the sheet on show.
// The table's own requests go to the engine as for a CSV (table/protocol.ts).
import { handle, type Book, type Loaded, type Req } from "../table/protocol";
import { TableEngine } from "../table/tableModel";
import { SheetError, Workbook } from "./xlsx";

export function sheetHandler(): (req: Req) => unknown {
  const engine = new TableEngine();
  let book: Workbook | null = null;
  return (req) => {
    if (req.t === "book") {
      book = null;
      try {
        book = new Workbook(new Uint8Array(req.bytes));
        return { ok: true, sheets: book.sheets } satisfies Book;
      } catch (e) {
        const why = e instanceof SheetError ? e.why : "broken";
        return { ok: false, why, text: String((e as Error)?.message ?? e) } satisfies Book;
      }
    }
    if (req.t === "sheet") {
      if (!book) throw new Error("no workbook is open");
      try {
        const s = book.read(req.index);
        engine.loadRows(s.rows, s.cut, s.raw);
        return { binary: false, wide: s.wide } satisfies Loaded;
      } catch {
        engine.loadRows([], false);
        return { binary: false, broken: true } satisfies Loaded;
      }
    }
    return handle(engine, req);
  };
}
