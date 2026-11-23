import { COLUMN_COLOURS, contrast, detectDelimiter, fieldSpans, NO_VIEW, PAGE_CHARS, parseNumber, parseTable, perPage, ROW_CAP, SHOW_MAX, SHOW_SHORT, TableEngine, weight, type Sort, type View } from "./tableModel";

const v = (sort: Sort = null): View => ({ ...NO_VIEW, sort });

const rows = (text: string, d: "," | ";" | "\t" | "|" = ",") => parseTable(text, d).rows;

describe("the CSV parser", () => {
  it("reads plain rows with every line ending, and no extra row for the last line break", () => {
    expect(rows("a,b\n1,2\n")).toEqual([["a", "b"], ["1", "2"]]);
    expect(rows("a,b\r\n1,2\r\n")).toEqual([["a", "b"], ["1", "2"]]);
    expect(rows("a,b\r1,2")).toEqual([["a", "b"], ["1", "2"]]);
  });
  it("reads quoted fields: the delimiter, doubled quotes, line breaks inside", () => {
    expect(rows('"a,b","say ""hi""",c\n')).toEqual([["a,b", 'say "hi"', "c"]]);
    expect(rows('id,note\n1,"two\nlines"\n2,"crlf\r\nhere"\n')).toEqual([["id", "note"], ["1", "two\nlines"], ["2", "crlf\r\nhere"]]);
    expect(rows('"",x\n')).toEqual([["", "x"]]);
    // a quote inside an unquoted field is a plain character; text after a closing quote is kept
    expect(rows('ab"c,"d"e\n')).toEqual([['ab"c', "de"]]);
  });
  it("reads an unclosed quote to the end of the file and says so", () => {
    const t = parseTable('a,"open\nb,c\n', ",");
    expect(t.rows).toEqual([["a", "open\nb,c\n"]]);
    expect(t.unclosed).toBe(true);
    expect(parseTable("a,b\n", ",").unclosed).toBe(false);
  });
  it("reads an empty file, a file of only a byte order mark, and blank lines as no rows", () => {
    expect(rows("")).toEqual([]);
    expect(rows("﻿")).toEqual([]);
    expect(rows("\n\n")).toEqual([]);
    expect(rows("a\n\nb\n")).toEqual([["a"], [""], ["b"]]);
  });
  it("drops a byte order mark", () => {
    expect(rows("﻿name,age\nx,1\n")).toEqual([["name", "age"], ["x", "1"]]);
  });
  it("keeps ragged rows as they are", () => {
    expect(rows("a,b,c\n1\n1,2,3,4\n")).toEqual([["a", "b", "c"], ["1"], ["1", "2", "3", "4"]]);
    expect(parseTable("a,b,c\n1\n1,2,3,4\n", ",").width).toBe(4);
  });
  it("splits on the delimiter it is given", () => {
    expect(rows("a;b,c\n", ";")).toEqual([["a", "b,c"]]);
    expect(rows("a\tb c\n", "\t")).toEqual([["a", "b c"]]);
    expect(rows("a|b\n", "|")).toEqual([["a", "b"]]);
  });
});

describe("the delimiter", () => {
  it("is found from the first lines", () => {
    expect(detectDelimiter("a,b,c\n1,2,3\n", ",")).toBe(",");
    expect(detectDelimiter("a;b;c\n1,5;2,5;3\n", ",")).toBe(";");
    expect(detectDelimiter("a\tb\n1\t2\n", ",")).toBe("\t");
    expect(detectDelimiter("a|b|c\n1|2|3\n", ",")).toBe("|");
  });
  it("is not fooled by delimiters inside quotes", () => {
    expect(detectDelimiter('name;note\nx;"a, b, c, d"\ny;"e, f"\n', ",")).toBe(";");
    expect(detectDelimiter('a,b\n"x;y;z;w",1\n"q;r;s;t",2\n', ";")).toBe(",");
  });
  it("falls back when no candidate splits the lines", () => {
    expect(detectDelimiter("one\ntwo\n", "\t")).toBe("\t");
    expect(detectDelimiter("", ",")).toBe(",");
  });
  it("can be changed by hand, and the engine reports the one it found", () => {
    const e = new TableEngine();
    e.load("a;b;c,d\n1;2;3,4\n");
    expect(e.configure({ delim: null, header: false, fallback: "," })).toMatchObject({ delim: ";", detected: ";", width: 3, rows: 2 });
    expect(e.configure({ delim: ",", header: false, fallback: "," })).toMatchObject({ delim: ",", detected: ";", width: 2 });
    expect(e.page(0, 10, v(null)).rows).toEqual([["a;b;c", "d"], ["1;2;3", "4"]]);
  });
});

describe("the header switch", () => {
  it("takes the first row as the header, or not", () => {
    const e = new TableEngine();
    e.load("name,n\nx,1\ny,2\n");
    const on = e.configure({ delim: null, header: true, fallback: "," });
    expect(on.header).toEqual(["name", "n"]);
    expect(on.rows).toBe(2);
    expect(e.page(0, 10, v(null))).toEqual({ offset: 0, total: 2, all: 2, rows: [["x", "1"], ["y", "2"]], nums: [1, 2], cut: [] });
    const off = e.configure({ delim: null, header: false, fallback: "," });
    expect(off.header).toBeNull();
    expect(off.rows).toBe(3);
    expect(e.page(0, 1, v(null)).rows).toEqual([["name", "n"]]);
  });
  it("shortens long cells and a long header in a page, and gives a shortened cell whole on request", () => {
    const long = "L".repeat(300 * 1024);
    const e = new TableEngine();
    e.loadRows([[long, "h"], ...Array.from({ length: 100 }, () => Array.from({ length: 30 }, () => long))], false);
    expect(e.configure({ delim: null, header: true, fallback: "," }).header).toEqual(["L".repeat(SHOW_MAX) + "…", "h"]);
    const p = e.page(0, 100, v(null));
    const lens = p.rows.flat().map((c) => c.length);
    expect(lens.reduce((a, b) => a + b, 0)).toBeLessThan(PAGE_CHARS + 3000 * (SHOW_SHORT + 1) + SHOW_MAX + 1);
    expect(lens[0]).toBe(SHOW_MAX + 1);
    expect(lens[lens.length - 1]).toBe(SHOW_SHORT + 1);
    expect(p.cut.length).toBe(2 * 3000);
    expect(p.cut.slice(0, 4)).toEqual([0, 0, 0, 1]);
    expect(e.cell(p.nums[99]!, 29)).toBe(long);
    expect(e.cell(0, 0)).toBe("");
    expect(e.page(0, 1, { ...NO_VIEW, search: "LLL" }).total).toBe(100); // filters still see the whole text
    // Short cells come as they are, the row itself.
    e.loadRows([["a", "b"]], false);
    e.configure({ delim: null, header: false, fallback: "," });
    expect(e.page(0, 10, v(null))).toMatchObject({ rows: [["a", "b"]], cut: [] });
  });
  it("with a page budget: a wide table gets fewer rows a page, heavy characters count more, names are cut shorter", () => {
    const budget = { cells: 100, chars: 400, short: 4, head: 5, heavy: 4 };
    const e = new TableEngine(ROW_CAP, budget);
    e.loadRows([Array.from({ length: 30 }, (_, c) => `column ${c}`), ...Array.from({ length: 50 }, (_, r) => Array.from({ length: 30 }, (_, c) => `${r}-${c}`))], false);
    const sh = e.configure({ delim: null, header: true, fallback: "," });
    expect(sh.cells).toBe(100);
    expect(sh.header![0]).toBe("colum…");
    expect(perPage(100, 30, sh.cells)).toBe(3);
    expect(e.page(0, 100, v(null)).rows.length).toBe(3);
    expect(e.page(3, 100, v(null)).nums).toEqual([4, 5, 6]);
    expect(perPage(100, 1000, 100)).toBe(1); // at least one row
    expect(perPage(100, 30, 0)).toBe(100); // no budget: as asked
    expect(new TableEngine().configure({ delim: null, header: false, fallback: "," }).cells).toBe(0);
    expect(weight("ab名", 4)).toBe(6);
    expect(weight("ab名", 1)).toBe(3);
    // 40 cells of 30 CJK characters: 120 units each, so the fourth cell on is cut to 4.
    e.loadRows(Array.from({ length: 4 }, () => Array.from({ length: 10 }, () => "名".repeat(30))), false);
    e.configure({ delim: null, header: false, fallback: "," });
    const p = e.page(0, 100, v(null));
    expect(p.rows.flat().map((c) => c.length)).toEqual([30, 30, 30, 30, ...Array.from({ length: 36 }, () => 5)]);
    expect(e.cell(4, 9)).toBe("名".repeat(30));
  });
  it("is safe on an empty file", () => {
    const e = new TableEngine();
    e.load("");
    expect(e.configure({ delim: null, header: true, fallback: "," })).toMatchObject({ rows: 0, width: 0, header: null });
    expect(e.page(0, 100, v(null))).toEqual({ offset: 0, total: 0, all: 0, rows: [], nums: [], cut: [] });
  });
});

describe("sorting and paging", () => {
  const e = new TableEngine();
  e.load("name,n\nb,10\na,2\nc,\nd,-1.5\ne,1e3\nf,x\n");
  e.configure({ delim: null, header: true, fallback: "," });
  it("sorts numbers as numbers, text after numbers, empty cells last", () => {
    expect(e.page(0, 10, v({ col: 1, dir: "asc" })).rows.map((r) => r[1])).toEqual(["-1.5", "2", "10", "1e3", "x", ""]);
    expect(e.page(0, 10, v({ col: 1, dir: "desc" })).rows.map((r) => r[1])).toEqual(["x", "1e3", "10", "2", "-1.5", ""]);
  });
  it("sorts text naturally and keeps the original row numbers", () => {
    const p = e.page(0, 10, v({ col: 0, dir: "desc" }));
    expect(p.rows.map((r) => r[0])).toEqual(["f", "e", "d", "c", "b", "a"]);
    expect(p.nums).toEqual([6, 5, 4, 3, 1, 2]);
  });
  it("pages, and finds the page position of a row number in the current order", () => {
    expect(e.page(4, 4, v(null))).toMatchObject({ offset: 4, total: 6, nums: [5, 6] });
    expect(e.page(99, 4, v(null))).toMatchObject({ offset: 99, rows: [] });
    expect(e.find(2, v(null))).toBe(1);
    expect(e.find(2, v({ col: 0, dir: "asc" }))).toBe(0);
    expect(e.find(7, v(null))).toBe(-1);
    expect(e.find(0, v(null))).toBe(-1);
  });
  it("is stable: equal values keep the file's order", () => {
    const s = new TableEngine();
    s.load("k\n1\n1\n0\n1\n");
    s.configure({ delim: null, header: true, fallback: "," });
    expect(s.page(0, 10, v({ col: 0, dir: "asc" })).nums).toEqual([3, 1, 2, 4]);
    expect(s.page(0, 10, v({ col: 0, dir: "desc" })).nums).toEqual([1, 2, 4, 3]);
  });
  it("reads numbers strictly", () => {
    expect([" 42 ", "-0.5", ".5", "+3", "1E-2"].map(parseNumber)).toEqual([42, -0.5, 0.5, 3, 0.01]);
    for (const s of ["", "1,5", "0x10", "1 2", "NaN", "Infinity", "12px"]) expect(parseNumber(s)).toBeNull();
  });
});

describe("the text view's field spans", () => {
  it("gives each field its column, across line breaks inside quotes", () => {
    const text = 'a,"b\nc",d\n1,2\n';
    const s = fieldSpans(text, ",").s;
    const out: [string, number][] = [];
    for (let i = 0; i < s.length; i += 3) out.push([text.slice(s[i]!, s[i + 1]!), s[i + 2]!]);
    expect(out).toEqual([["a", 0], ['"b\nc"', 1], ["d", 2], ["1", 0], ["2", 1]]);
  });
  it("skips empty fields and a byte order mark", () => {
    const s = fieldSpans("﻿x,,y", ",").s;
    expect(Array.from(s)).toEqual([1, 2, 0, 4, 5, 2]);
  });
});

describe("the column colours", () => {
  const LIGHT = ["#ffffff", "#f8fafc", "#f1f5f9"]; // pane, header, the editor's active line
  const DARK = ["#020617", "#0f172a", "#1e293b"]; // editor, pane and active line, header
  it("pass contrast (4.5:1) on every background of both themes", () => {
    for (const c of COLUMN_COLOURS) {
      for (const bg of LIGHT) expect(contrast(c.light, bg), `${c.light} on ${bg}`).toBeGreaterThanOrEqual(4.5);
      for (const bg of DARK) expect(contrast(c.dark, bg), `${c.dark} on ${bg}`).toBeGreaterThanOrEqual(4.5);
    }
  });
  it("are eight different colours in each theme", () => {
    expect(COLUMN_COLOURS.length).toBe(8);
    expect(new Set(COLUMN_COLOURS.map((c) => c.light)).size).toBe(8);
    expect(new Set(COLUMN_COLOURS.map((c) => c.dark)).size).toBe(8);
    expect(contrast("#000000", "#ffffff")).toBeCloseTo(21, 5);
  });
});
