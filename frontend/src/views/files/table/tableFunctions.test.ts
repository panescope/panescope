import { decodeTable, handle } from "./protocol";
import { cellTest, fieldSpans, NO_VIEW, parseTable, respan, rowTest, TableEngine, type Delim, type Filter, type FilterOp, type View } from "./tableModel";

// The table's functions: filters, the search, statistics, "go to row" in a view, the row cap,
// partial and binary files, blank lines, and the text view's incremental spans.

const test_ = (op: FilterOp, value = "") => cellTest({ col: 0, op, value });
const hits = (op: FilterOp, value: string, cells: string[]) => cells.filter(test_(op, value)!);

describe("a column filter", () => {
  const cells = ["Apple", "apple pie", "", "  ", "10", "9.5", "1e1", "banana", "-3"];
  it("contains: ignores case; no value means no filter", () => {
    expect(hits("contains", "APP", cells)).toEqual(["Apple", "apple pie"]);
    expect(hits("contains", "1", cells)).toEqual(["10", "1e1"]);
    expect(test_("contains", "")).toBeNull();
    expect(test_("contains", "  ")).toBeNull();
  });
  it("equals: as numbers when the value is a number, else as text ignoring case and outer spaces", () => {
    expect(hits("equals", "10", cells)).toEqual(["10", "1e1"]);
    expect(hits("equals", "apple", cells)).toEqual(["Apple"]);
    expect(hits("equals", " BANANA ", [" banana ", "bananas"])).toEqual([" banana "]);
  });
  it("greater and less than: numbers only when the value is a number", () => {
    expect(hits("gt", "9.5", cells)).toEqual(["10", "1e1"]);
    expect(hits("lt", "0", cells)).toEqual(["-3"]);
    expect(hits("lt", "10", cells)).toEqual(["9.5", "-3"]);
  });
  it("greater and less than a text: natural order, empty cells never match", () => {
    expect(hits("gt", "b", ["a", "B", "c", "", "item 10", "item 9"])).toEqual(["c", "item 10", "item 9"]);
    expect(hits("lt", "item 10", ["item 9", "item 10", "item 11", ""])).toEqual(["item 9"]);
  });
  it("empty and not empty: spaces count as empty; no value needed", () => {
    expect(hits("empty", "", cells)).toEqual(["", "  "]);
    expect(hits("filled", "ignored", cells)).toHaveLength(7);
  });
});

describe("filters and the search over rows", () => {
  it("all filters must match; the search finds any cell, case ignored, missing cells as empty", () => {
    const f: Filter[] = [
      { col: 1, op: "gt", value: "5" },
      { col: 0, op: "contains", value: "a" },
    ];
    const t = rowTest({ filters: f, search: "" })!;
    expect([["ax", "6"], ["ax", "4"], ["bx", "6"], ["a"]].map(t)).toEqual([true, false, false, false]);
    const s = rowTest({ filters: [], search: " ZZ " })!;
    expect([["a", "xzzx"], ["zz"], ["a", "b"]].map(s)).toEqual([true, true, false]);
    expect(rowTest({ filters: [{ col: 0, op: "contains", value: "" }], search: " " })).toBeNull();
    expect(rowTest({ filters: [{ col: 3, op: "empty", value: "" }], search: "" })!(["a"])).toBe(true);
  });

  const e = new TableEngine();
  e.load("name,city,score\nAda,Avalon,10\nBo,Brightwater,3\nCy,Avalon,\nDi,Cobalt Bay,7.5\nEd,avalon,x\n");
  e.configure({ delim: null, header: true, fallback: "," });
  const view = (p: Partial<View>): View => ({ ...NO_VIEW, ...p });

  it("pages through the matching rows with their file row numbers, sorted", () => {
    const v = view({ filters: [{ col: 1, op: "equals", value: "avalon" }], sort: { col: 0, dir: "desc" } });
    expect(e.page(0, 10, v)).toMatchObject({ total: 3, all: 5, nums: [5, 3, 1] });
    expect(e.page(1, 1, v).rows).toEqual([["Cy", "Avalon", ""]]);
    expect(e.page(0, 10, view({ search: "BAY" })).nums).toEqual([4]);
    expect(e.page(0, 10, view({ search: "nothing" }))).toMatchObject({ total: 0, rows: [] });
  });
  it("with a filter on, sorting up, down and off again ends in the file's order", () => {
    const filters: Filter[] = [{ col: 1, op: "equals", value: "avalon" }];
    expect(e.page(0, 10, view({ filters, sort: { col: 0, dir: "asc" } })).nums).toEqual([1, 3, 5]);
    expect(e.page(0, 10, view({ filters, sort: { col: 0, dir: "desc" } })).nums).toEqual([5, 3, 1]);
    expect(e.page(0, 10, view({ filters, sort: null })).nums).toEqual([1, 3, 5]);
  });
  it("goes to a row within the view: -2 when the filter hides it, -1 when there is none", () => {
    const v = view({ filters: [{ col: 2, op: "gt", value: "5" }] });
    expect(e.find(4, v)).toBe(1);
    expect(e.find(2, v)).toBe(-2);
    expect(e.find(9, v)).toBe(-1);
    expect(e.find(4, view({ ...v, sort: { col: 2, dir: "desc" } }))).toBe(1);
  });
});

describe("a column's statistics", () => {
  const e = new TableEngine();
  e.load("k,v\na,10\nb,-2\na,\nc,x\nd,4.5\n");
  e.configure({ delim: null, header: true, fallback: "," });
  it("count, empty, distinct, and for the numbers minimum, maximum and mean", () => {
    expect(e.stats(1, NO_VIEW)).toEqual({ col: 1, rows: 5, filled: 4, empty: 1, distinct: 5, numbers: 3, min: -2, max: 10, mean: 12.5 / 3 });
    expect(e.stats(0, NO_VIEW)).toMatchObject({ rows: 5, filled: 5, distinct: 4, numbers: 0, min: null, max: null, mean: null });
  });
  it("cover the rows in the view only", () => {
    expect(e.stats(1, { ...NO_VIEW, filters: [{ col: 0, op: "equals", value: "a" }] })).toMatchObject({ rows: 2, filled: 1, empty: 1, distinct: 2, numbers: 1, mean: 10 });
    expect(e.stats(1, { ...NO_VIEW, search: "zzz" })).toMatchObject({ rows: 0, distinct: 0, numbers: 0, mean: null });
  });
  it("count a missing cell of a ragged row as empty", () => {
    const r = new TableEngine();
    r.load("a,b\n1\n2,3\n");
    r.configure({ delim: null, header: true, fallback: "," });
    expect(r.stats(1, NO_VIEW)).toMatchObject({ rows: 2, empty: 1, numbers: 1, min: 3 });
  });
});

describe("blank lines", () => {
  it("are values in a one-column table, but not at the end", () => {
    expect(parseTable("a\n\nb\n\n\n", ",").rows).toEqual([["a"], [""], ["b"]]);
    expect(parseTable("\nx\n", ",").rows).toEqual([[""], ["x"]]);
  });
  it("are no rows in a wider table", () => {
    expect(parseTable("a,b\n\n1,2\n\n", ",").rows).toEqual([["a", "b"], ["1", "2"]]);
  });
});

describe("the row cap and partial files", () => {
  it("keeps the first rows and says it was cut", () => {
    const e = new TableEngine(3);
    e.load("h\n1\n2\n3\n4\n5\n");
    expect(e.configure({ delim: null, header: true, fallback: "," })).toMatchObject({ rows: 3, cut: true });
    expect(e.page(0, 10, NO_VIEW).rows).toEqual([["1"], ["2"], ["3"]]);
    expect(e.configure({ delim: null, header: false, fallback: "," })).toMatchObject({ rows: 3, cut: true });
    const whole = new TableEngine(3);
    whole.load("h\n1\n2\n3\n\n");
    expect(whole.configure({ delim: null, header: true, fallback: "," })).toMatchObject({ rows: 3, cut: false });
  });
  it("cuts a partial file after its last line break, a character cut in two included", () => {
    const enc = new TextEncoder();
    const bytes = enc.encode("a,b\n1,é\n2,ü").slice(0, -1); // the last character's second byte is missing
    expect(decodeTable(bytes.buffer, true)).toBe("a,b\n1,é\n");
    expect(decodeTable(enc.encode("x,yé").slice(0, -1).buffer, true)).toBe("x,y");
  });
  it("drops a record cut off inside a quote instead of calling it unclosed", () => {
    const e = new TableEngine();
    e.load('a,b\n1,"two\nlines"\n2,"cut\n', true);
    expect(e.configure({ delim: null, header: true, fallback: "," })).toMatchObject({ rows: 1, unclosed: false });
    const whole = new TableEngine();
    whole.load('a,b\n1,"open\n');
    expect(whole.configure({ delim: null, header: true, fallback: "," })).toMatchObject({ unclosed: true });
  });
  it("reads a binary or non-UTF-8 file as binary", () => {
    const e = new TableEngine();
    expect(handle(e, { t: "load", bytes: new Uint8Array([97, 44, 98, 10, 0, 1]).buffer })).toEqual({ binary: true });
    expect(handle(e, { t: "load", bytes: new Uint8Array([97, 44, 0xe9, 10]).buffer })).toEqual({ binary: true });
    expect(handle(e, { t: "load", bytes: new TextEncoder().encode("﻿a,é\n").buffer })).toEqual({ binary: false });
    expect(e.configure({ delim: null, header: false, fallback: "," }).rows).toBe(1);
    expect(e.page(0, 1, NO_VIEW).rows).toEqual([["a", "é"]]);
  });
});

describe("the text view's spans after an edit", () => {
  // Random edits on random CSV text: respan must equal a full scan of the new text.
  let seed = 12345;
  const rnd = (n: number) => ((seed = (seed * 1103515245 + 12345) % 2147483648), seed % n);
  const ALPH = ['"', ",", ";", "\n", "\r", "\r\n", "a", "b", "1", " ", '""', "﻿"];
  const pick = (k: number) => Array.from({ length: k }, () => ALPH[rnd(ALPH.length)]).join("");
  it("equals a full scan, for any edit", () => {
    for (let round = 0; round < 3000; round++) {
      const delim: Delim = round % 2 ? "," : ";";
      const old = pick(rnd(60));
      const from = rnd(old.length + 1);
      const toA = from + rnd(Math.min(6, old.length - from) + 1);
      const ins = pick(rnd(5));
      const next = old.slice(0, from) + ins + old.slice(toA);
      const got = respan(fieldSpans(old, delim), next.length, (a, b) => next.slice(a, b), delim, from, from + ins.length, next.length - old.length);
      const want = fieldSpans(next, delim);
      expect({ s: Array.from(got.s), recs: Array.from(got.recs) }, JSON.stringify({ old, next })).toEqual({ s: Array.from(want.s), recs: Array.from(want.recs) });
    }
  });
  it("reads only near the edit in a long text", () => {
    const text = "id,name\n" + Array.from({ length: 50_000 }, (_, i) => `${i},item ${i}`).join("\n") + "\n";
    const at = text.indexOf("25000,");
    const next = text.slice(0, at) + "x" + text.slice(at);
    let read = 0;
    const got = respan(fieldSpans(text, ","), next.length, (a, b) => ((read += b - a), next.slice(a, b)), ",", at, at + 1, 1);
    expect(read).toBeLessThan(70_000);
    expect(Array.from(got.s)).toEqual(Array.from(fieldSpans(next, ",").s));
  });
});
