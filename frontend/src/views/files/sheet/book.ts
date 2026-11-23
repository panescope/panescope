// The sheet worker's state: the open workbook and a table engine holding the sheet on show.
// The table's own requests go to the engine as for a CSV (table/protocol.ts).
import { handle, type Book, type Loaded, type Req } from "../table/protocol";
import { ROW_CAP, TableEngine, type PageBudget } from "../table/tableModel";
import { SheetError, Workbook } from "./xlsx";

/**
 * A sheet's page: a workbook is untrusted and its page is drawn on the page's thread, so a page
 * holds at most 4 000 cells and about 48 000 characters of Latin text, a quarter of that of CJK
 * (past that a cell shows 4), and a column's name at most 40 characters; the whole cell stays in
 * the worker for copy.
 */
export const SHEET_PAGE: PageBudget = { cells: 4000, chars: 48_000, short: 4, head: 40, heavy: 4 };

export function sheetHandler(): (req: Req) => unknown {
  const engine = new TableEngine(ROW_CAP, SHEET_PAGE);
  let book: Workbook | null = null;
  return (req) => {
    if (req.t === "book") {
      book = null;
      try {
        book = new Workbook(new Uint8Array(req.bytes));
        return { ok: true, sheets: book.sheets, count: book.count } satisfies Book;
      } catch (e) {
        const why = e instanceof SheetError ? e.why : "broken";
        // (A message can carry a zip entry's name, of any length.)
        return { ok: false, why, text: String((e as Error)?.message ?? e).slice(0, 200) } satisfies Book;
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
