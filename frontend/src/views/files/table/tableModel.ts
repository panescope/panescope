// The table's pure logic: the CSV scanner, the delimiter guess, number reading, the sort, the
// filters, the search, the statistics, the pages, and the column colours. The worker
// (table.worker.ts) runs a TableEngine; the text view's colours use fieldSpans and respan.
// No DOM here.

export type Delim = "," | ";" | "\t" | "|";
export const DELIMS: { d: Delim; label: string }[] = [
  { d: ",", label: "Comma" },
  { d: ";", label: "Semicolon" },
  { d: "\t", label: "Tab" },
  { d: "|", label: "Pipe" },
];
export const delimLabel = (d: Delim) => DELIMS.find((x) => x.d === d)!.label;

/** The most rows a table holds; a longer file is shown in part, with a notice. */
export const ROW_CAP = 1_000_000;

const QUOTE = 34;
const LF = 10;
const CR = 13;

/**
 * Walk `text` field by field: `field(start, end, col)` gets each field's raw span (quotes
 * included); `row(next)` ends a record, gets where the next one starts, and returns false to
 * stop. A quote opens a quoted field only at the field's start; inside, `""` is a quote and line
 * breaks are part of the field. Returns whether the text ended inside an open quote. A leading
 * byte order mark is skipped (unless `bom` is false: a slice from inside a text), and the last
 * line break does not start an empty record.
 */
export function scan(text: string, delim: Delim, field: (s: number, e: number, col: number) => void, row: (next: number) => boolean, bom = true): boolean {
  const n = text.length;
  const D = delim.charCodeAt(0);
  let i = bom && text.charCodeAt(0) === 0xfeff ? 1 : 0;
  if (i >= n) return false;
  let start = i;
  let col = 0;
  let q = false;
  while (i < n) {
    const c = text.charCodeAt(i);
    if (q) {
      if (c === QUOTE) {
        if (text.charCodeAt(i + 1) === QUOTE) {
          i += 2;
          continue;
        }
        q = false;
      }
      i++;
    } else if (c === QUOTE && i === start) {
      q = true;
      i++;
    } else if (c === D) {
      field(start, i, col++);
      start = ++i;
    } else if (c === LF || c === CR) {
      field(start, i, col);
      const next = c === CR && text.charCodeAt(i + 1) === LF ? i + 2 : i + 1;
      if (!row(next)) return false;
      start = i = next;
      col = 0;
    } else i++;
  }
  if (q || start < n || col > 0) {
    field(start, n, col);
    row(n);
  }
  return q;
}

/** A raw field's value: the quotes taken off, `""` made one quote, text after the closing quote kept. */
function unquote(text: string, s: number, e: number): string {
  if (text.charCodeAt(s) !== QUOTE) return text.slice(s, e);
  let out = "";
  let i = s + 1;
  while (i < e) {
    const j = text.indexOf('"', i);
    if (j < 0 || j >= e) return out + text.slice(i, e);
    out += text.slice(i, j);
    if (text.charCodeAt(j + 1) === QUOTE && j + 1 < e) {
      out += '"';
      i = j + 2;
    } else return out + text.slice(j + 1, e);
  }
  return out;
}

export type Parsed = { rows: string[][]; width: number; unclosed: boolean; cut: boolean };

const BLANK: string[] = [""];

/**
 * The records of `text`, at most `max` of them (`cut`: more followed). A blank line is a record
 * only in a one-column table (an empty value there); blank lines at the end are never records.
 */
export function parseTable(text: string, delim: Delim, max = Infinity): Parsed {
  let rows: string[][] = [];
  let cur: string[] = [];
  let blank = false;
  let blanks = 0;
  let width = 0;
  let cut = false;
  const unclosed = scan(
    text,
    delim,
    (s, e) => {
      blank = cur.length === 0 && s === e;
      cur.push(unquote(text, s, e));
    },
    (next) => {
      if (blank && cur.length === 1) {
        rows.push(BLANK);
        blanks++;
      } else {
        rows.push(cur);
        if (cur.length > width) width = cur.length;
      }
      cur = [];
      if (rows.length < max) return true;
      cut = /[^\r\n]/.test(text.slice(next, next + 4096));
      return false;
    },
  );
  if (blanks && width > 1) rows = rows.filter((r) => r !== BLANK);
  else while (rows.length && rows[rows.length - 1] === BLANK) rows.pop();
  if (!width && rows.length) width = 1;
  if (blanks && width === 1) rows = rows.map((r) => (r === BLANK ? [""] : r));
  return { rows, width, unclosed, cut };
}

/**
 * The delimiter from the first lines (64 KiB, 50 records): the candidate that splits them into
 * the same number of fields (more than one) most often, then the one with more fields; ties and
 * no split at all go to `fallback` (tab for .tsv, comma otherwise).
 */
export function detectDelimiter(text: string, fallback: Delim): Delim {
  const sample = text.length > 65536 ? text.slice(0, 65536) : text;
  const cut = sample.length < text.length;
  const order = [fallback, ...DELIMS.map((x) => x.d).filter((d) => d !== fallback)];
  let best: { d: Delim; share: number; fields: number } | null = null;
  for (const d of order) {
    const counts: number[] = [];
    let k = 0;
    scan(
      sample,
      d,
      (_s, _e, col) => (k = col + 1),
      () => (counts.push(k), counts.length < 51),
    );
    if (cut && counts.length > 1) counts.pop(); // the last record may be cut off
    if (!counts.length) continue;
    const freq = new Map<number, number>();
    for (const c of counts) freq.set(c, (freq.get(c) ?? 0) + 1);
    let mode = 0;
    let modeN = 0;
    for (const [c, f] of freq) if (f > modeN || (f === modeN && c > mode)) [mode, modeN] = [c, f];
    if (mode < 2) continue;
    const share = modeN / counts.length;
    if (!best || share > best.share || (share === best.share && mode > best.fields)) best = { d, share, fields: mode };
  }
  return best?.d ?? fallback;
}

const NUM = /^[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?$/;
/** A cell as a number, or null: plain decimal notation only (no thousands separators, no hex). */
export function parseNumber(s: string): number | null {
  const t = s.trim();
  return NUM.test(t) ? Number(t) : null;
}

export type Sort = { col: number; dir: "asc" | "desc" } | null;
export type FilterOp = "contains" | "equals" | "gt" | "lt" | "empty" | "filled";
export const FILTER_OPS: { op: FilterOp; label: string }[] = [
  { op: "contains", label: "contains" },
  { op: "equals", label: "equals" },
  { op: "gt", label: "greater than" },
  { op: "lt", label: "less than" },
  { op: "empty", label: "is empty" },
  { op: "filled", label: "is not empty" },
];
export const needsValue = (op: FilterOp) => op !== "empty" && op !== "filled";
export type Filter = { col: number; op: FilterOp; value: string };
/** What the table shows: its order, the column filters (all must match) and the search. */
export type View = { sort: Sort; filters: Filter[]; search: string };
export const NO_VIEW: View = { sort: null, filters: [], search: "" };
export type Config = { delim: Delim | null; header: boolean; fallback: Delim };
/** `cells`: the engine's PageBudget cells (0: none), so the page knows how many rows a page holds. */
export type Shape = { delim: Delim; detected: Delim; width: number; rows: number; header: string[] | null; unclosed: boolean; cut: boolean; cells: number };
/**
 * `total`: rows in the view; `all`: rows in the table. `cut`: [row in the page, column] pairs of
 * the cells shortened for the page (SHOW_MAX), whose whole text the engine's `cell` gives.
 */
export type Page = { offset: number; total: number; all: number; rows: string[][]; nums: number[]; cut: number[] };

/**
 * The most characters of one cell a page carries, and of all its cells together; past the
 * second, the page's other cells carry SHOW_SHORT. A page stays small to copy to the page's
 * thread and to draw, whatever the file holds.
 */
export const SHOW_MAX = 300;
export const PAGE_CHARS = 250_000;
export const SHOW_SHORT = 40;
/**
 * What one page may carry: `cells` (0: no limit; a wide table then gets fewer rows a page, at
 * least one), `chars` of all its cells before the rest are cut to `short`, and `head`, the most
 * characters of a column's name. `heavy`: what a character from U+0590 on counts toward `chars`
 * (scripts the browser shapes, CJK: several times dearer to draw than Latin, Greek or Cyrillic).
 */
export type PageBudget = { cells: number; chars: number; short: number; head: number; heavy: number };
export const PAGE_BUDGET: PageBudget = { cells: 0, chars: PAGE_CHARS, short: SHOW_SHORT, head: SHOW_MAX, heavy: 1 };
/** What `s` counts toward a page budget's `chars`. */
export function weight(s: string, heavy: number): number {
  if (heavy === 1) return s.length;
  let n = s.length;
  for (let i = 0; i < s.length; i++) if (s.charCodeAt(i) >= 0x590) n += heavy - 1;
  return n;
}
/** The rows a page of `limit` rows holds at `width` columns, with at most `cells` cells (0: any). */
export const perPage = (limit: number, width: number, cells: number) => (cells ? Math.max(1, Math.min(limit, Math.floor(cells / Math.max(1, width)))) : limit);
const shorten = (v: string, max: number) => (v.length > max ? v.slice(0, max) + "…" : v);
export type Stats = { col: number; rows: number; filled: number; empty: number; distinct: number; numbers: number; min: number | null; max: number | null; mean: number | null };

const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });

/**
 * A filter as a test of one cell, or null when it is not complete (no value where one is
 * needed). Contains and equals ignore case; equals, greater and less compare as numbers when the
 * value is a number (a cell that is no number never matches then), else as text in natural order.
 */
export function cellTest(f: Filter): ((v: string) => boolean) | null {
  const t = cellTestRaw(f);
  return t && ((v) => t(v));
}

/** cellTest, with the cell's stored number (an Excel cell) read by the number tests in place of its text. */
function cellTestRaw(f: Filter): ((v: string, raw?: string) => boolean) | null {
  const want = f.value.trim();
  if (f.op === "empty") return (v) => v.trim() === "";
  if (f.op === "filled") return (v) => v.trim() !== "";
  if (!want) return null;
  if (f.op === "contains") {
    const w = f.value.toLowerCase();
    return (v) => v.toLowerCase().includes(w);
  }
  const n = parseNumber(want);
  if (f.op === "equals") {
    if (n !== null) return (v, raw) => parseNumber(raw ?? v) === n;
    const w = want.toLowerCase();
    return (v) => v.trim().toLowerCase() === w;
  }
  const gt = f.op === "gt";
  if (n !== null)
    return (v, raw) => {
      const x = parseNumber(raw ?? v);
      return x !== null && (gt ? x > n : x < n);
    };
  return (v) => {
    const t = v.trim();
    if (!t) return false;
    const c = collator.compare(t, want);
    return gt ? c > 0 : c < 0;
  };
}

/** A row's test for the filters and the search (any cell contains it, case ignored), or null for none. */
export function rowTest(view: Pick<View, "filters" | "search">): ((r: string[]) => boolean) | null {
  const t = rowTestRaw(view);
  return t && ((r) => t(r));
}

/**
 * rowTest, with `raw`: an Excel row's stored numbers where they differ from the text shown
 * ("1,234.50" shown, "1234.5" stored), which the number tests read.
 */
function rowTestRaw(view: Pick<View, "filters" | "search">): ((r: string[], raw?: string[]) => boolean) | null {
  const tests: [number, (v: string, raw?: string) => boolean][] = [];
  for (const f of view.filters) {
    const t = cellTestRaw(f);
    if (t) tests.push([f.col, t]);
  }
  const w = view.search.trim().toLowerCase();
  if (!tests.length && !w) return null;
  return (r, raw) => {
    for (const [c, t] of tests) if (!t(r[c] ?? "", raw?.[c])) return false;
    if (!w) return true;
    for (const v of r) if (v.toLowerCase().includes(w)) return true;
    return false;
  };
}

/** The table's state in the worker: the text, its records, the current order and the current view. */
export class TableEngine {
  private text = "";
  private partial = false;
  private fixed = false; // loadRows: the cells came split
  private raw: (string[] | undefined)[] | null = null; // loadRows: stored numbers, by record
  private detected: Delim | null = null;
  private fallback: Delim = ",";
  private parsedFor: Delim | null = null;
  private all: string[][] = [];
  private width = 0;
  private unclosed = false;
  private cut = false;
  private base = 0; // 1 when the first record is the header
  private n = 0; // data rows
  private orderKey = "";
  private order: Int32Array | null = null;
  private maskKey = "";
  private mask: Uint8Array | null = null;
  private viewKey = "";
  private view: Int32Array | null = null;

  constructor(
    private readonly cap = ROW_CAP,
    private readonly budget: PageBudget = PAGE_BUDGET,
  ) {}

  /** `partial`: the text is the start of a longer file (its last record may be cut off). */
  load(text: string, partial = false): void {
    this.text = text;
    this.partial = partial;
    this.fixed = false;
    this.raw = null;
    this.detected = null;
    this.parsedFor = null;
    this.reset();
  }

  /**
   * Cells already split (an Excel sheet): no delimiter, no parsing. `cut`: rows were left out.
   * `raw`: per row, the stored numbers where they differ from the text shown, for sort, filters
   * and statistics.
   */
  loadRows(rows: string[][], cut: boolean, raw: (string[] | undefined)[] | null = null): void {
    this.load("");
    this.raw = raw;
    this.fixed = true;
    this.detected = this.parsedFor = ",";
    let width = 0;
    for (const r of rows) if (r.length > width) width = r.length;
    Object.assign(this, { all: rows, width, unclosed: false, cut });
  }

  private reset(): void {
    this.order = this.mask = this.view = null;
    this.orderKey = this.maskKey = this.viewKey = "";
  }

  configure(c: Config): Shape {
    if (!this.fixed && (this.detected === null || c.fallback !== this.fallback)) {
      this.fallback = c.fallback;
      this.detected = detectDelimiter(this.text, c.fallback);
    }
    const delim = this.fixed ? this.parsedFor! : c.delim ?? this.detected!;
    if (delim !== this.parsedFor) {
      const p = parseTable(this.text, delim, this.cap + 1);
      // The end of a partial file inside a quoted field: that record is cut off, not unclosed.
      if (this.partial && p.unclosed) p.rows.pop();
      Object.assign(this, { all: p.rows, width: p.width, unclosed: p.unclosed && !this.partial, cut: p.cut, parsedFor: delim });
    }
    const base = c.header && this.all.length > 0 ? 1 : 0;
    this.base = base;
    this.n = Math.min(this.cap, this.all.length - base);
    this.reset(); // a new shape: order and view are made again on the next page
    const header = base ? this.all[0]!.map((v) => shorten(v, this.budget.head)) : null;
    return { delim, detected: this.detected!, width: this.width, rows: this.n, header, unclosed: this.unclosed, cut: this.cut || this.all.length - base > this.cap, cells: this.budget.cells };
  }

  private row(i: number): string[] {
    return this.all[i + this.base]!;
  }

  /** A data row's stored numbers (an Excel sheet), if any differ from the text shown. */
  private rawRow(i: number): string[] | undefined {
    return this.raw?.[i + this.base];
  }

  private sorted(sort: Sort): Int32Array | null {
    if (!sort) return null;
    const key = `${sort.col}|${sort.dir}`;
    if (key === this.orderKey && this.order) return this.order;
    const n = this.n;
    const vals: string[] = new Array(n);
    const nums = new Float64Array(n);
    for (let i = 0; i < n; i++) {
      const v = this.row(i)[sort.col] ?? "";
      vals[i] = v;
      const x = v.trim() === "" ? null : parseNumber(this.rawRow(i)?.[sort.col] ?? v);
      nums[i] = x === null ? NaN : x;
    }
    // Rank: 0 a number, 1 text, 2 empty (always last).
    const rank = (i: number) => (!Number.isNaN(nums[i]!) ? 0 : vals[i]!.trim() === "" ? 2 : 1);
    const sign = sort.dir === "asc" ? 1 : -1;
    const idx = Array.from({ length: n }, (_, i) => i);
    idx.sort((a, b) => {
      const ra = rank(a);
      const rb = rank(b);
      if (ra === 2 || rb === 2) return ra === rb ? a - b : ra === 2 ? 1 : -1;
      let c = 0;
      if (ra !== rb) c = ra - rb;
      else if (ra === 0) c = nums[a]! - nums[b]!;
      else c = collator.compare(vals[a]!, vals[b]!);
      return c !== 0 ? c * sign : a - b;
    });
    this.order = Int32Array.from(idx);
    this.orderKey = key;
    return this.order;
  }

  private passing(v: View): Uint8Array | null {
    const key = JSON.stringify([v.filters, v.search]);
    if (key === this.maskKey) return this.mask;
    const test = rowTestRaw(v);
    let mask: Uint8Array | null = null;
    if (test) {
      mask = new Uint8Array(this.n);
      for (let i = 0; i < this.n; i++) mask[i] = test(this.row(i), this.rawRow(i)) ? 1 : 0;
    }
    this.mask = mask;
    this.maskKey = key;
    return mask;
  }

  /** The data rows in the view, in order; null: all of them in the file's order. */
  private rows(v: View): Int32Array | null {
    const order = this.sorted(v.sort);
    const mask = this.passing(v);
    if (!mask) return order;
    // The sort itself, not the cached order's key: with no sort the order cache keeps its old key.
    const key = `${order ? this.orderKey : ""}#${this.maskKey}`;
    if (key === this.viewKey && this.view) return this.view;
    const out = new Int32Array(this.n);
    let k = 0;
    for (let p = 0; p < this.n; p++) {
      const i = order ? order[p]! : p;
      if (mask[i]) out[k++] = i;
    }
    this.view = out.slice(0, k);
    this.viewKey = key;
    return this.view;
  }

  page(offset: number, limit: number, v: View = NO_VIEW): Page {
    const idx = this.rows(v);
    const total = idx ? idx.length : this.n;
    const rows: string[][] = [];
    const nums: number[] = [];
    const cut: number[] = [];
    let chars = 0;
    const b = this.budget;
    const per = perPage(limit, this.width, b.cells);
    for (let p = offset; p < Math.min(total, offset + per); p++) {
      const i = idx ? idx[p]! : p;
      let row = this.row(i);
      for (let c = 0; c < row.length; c++) {
        const v = row[c] ?? "";
        const max = chars > b.chars ? b.short : SHOW_MAX;
        if (v.length > max) {
          if (row === this.row(i)) row = row.slice();
          row[c] = shorten(v, max);
          cut.push(rows.length, c);
        }
        chars += weight(row[c] ?? "", b.heavy);
      }
      rows.push(row);
      nums.push(i + 1);
    }
    return { offset, total, all: this.n, rows, nums, cut };
  }

  /** The whole text of data row `num` (1-based, as shown), column `col`: a cell a page shortened. */
  cell(num: number, col: number): string {
    if (!Number.isInteger(num) || num < 1 || num > this.n) return "";
    return this.row(num - 1)[col] ?? "";
  }

  /** The position of row number `num` (1-based, as shown) in the view: -1 no such row, -2 not in the view. */
  find(num: number, v: View = NO_VIEW): number {
    if (!Number.isInteger(num) || num < 1 || num > this.n) return -1;
    const idx = this.rows(v);
    if (!idx) return num - 1;
    const pos = idx.indexOf(num - 1);
    return pos < 0 ? -2 : pos;
  }

  /** One column's statistics over the rows in the view. */
  stats(col: number, v: View = NO_VIEW): Stats {
    const idx = this.rows(v);
    const total = idx ? idx.length : this.n;
    const seen = new Set<string>();
    let empty = 0;
    let numbers = 0;
    let sum = 0;
    let min = Infinity;
    let max = -Infinity;
    for (let p = 0; p < total; p++) {
      const i = idx ? idx[p]! : p;
      const cell = this.row(i)[col] ?? "";
      seen.add(cell);
      if (cell.trim() === "") {
        empty++;
        continue;
      }
      const x = parseNumber(this.rawRow(i)?.[col] ?? cell);
      if (x === null) continue;
      numbers++;
      sum += x;
      if (x < min) min = x;
      if (x > max) max = x;
    }
    const any = numbers > 0;
    return { col, rows: total, filled: total - empty, empty, distinct: seen.size, numbers, min: any ? min : null, max: any ? max : null, mean: any ? sum / numbers : null };
  }
}

/**
 * The text view's colour spans: `s` holds [start, end, column] triples, one per non-empty field,
 * quotes included; `recs` the start of every record (the first is 0), so an edit can be
 * scanned again from the record it touches (respan).
 */
export type Spans = { s: Int32Array; recs: Int32Array };

export function fieldSpans(text: string, delim: Delim): Spans {
  const s: number[] = [];
  const recs: number[] = [0];
  const n = text.length;
  scan(
    text,
    delim,
    (a, e, col) => e > a && s.push(a, e, col),
    (next) => (next < n && recs.push(next), true),
  );
  return { s: Int32Array.from(s), recs: Int32Array.from(recs) };
}

/** The first index in the ascending `a` (stride `k`) whose value is >= x. */
function lowerBound(a: Int32Array, x: number, k = 1): number {
  let lo = 0;
  let hi = a.length / k;
  while (lo < hi) {
    const m = (lo + hi) >> 1;
    if (a[m * k]! < x) lo = m + 1;
    else hi = m;
  }
  return lo;
}

/**
 * The spans after an edit, without scanning the whole text again: from the last record start
 * before the edit (`from`, where old and new text begin to differ) until a record start at or
 * after `to` (where the new text, `delta` longer than the old, is the same again) that was also
 * one before; the rest is the old spans moved by `delta`. `read(a, b)` gives the new text's
 * slice and `len` its length. The result equals fieldSpans of the new text.
 */
export function respan(old: Spans, len: number, read: (a: number, b: number) => string, delim: Delim, from: number, to: number, delta: number): Spans {
  const ri = Math.max(0, lowerBound(old.recs, from) - 1);
  const r = old.recs[ri] ?? 0;
  for (let win = Math.max(65536, (to - r) * 2 + 4096); ; win *= 4) {
    const end = Math.min(len, r + win);
    const text = read(r, end);
    const whole = end === len;
    const ns: number[] = [];
    const nr: number[] = [];
    let sync = -1;
    scan(
      text,
      delim,
      (a, e, col) => e > a && ns.push(a + r, e + r, col),
      (next) => {
        if (!whole && next >= text.length) return false; // a line break may continue past the slice
        const p = next + r;
        if (p >= len) return true;
        if (p >= to) {
          const k = lowerBound(old.recs, p - delta);
          if (old.recs[k] === p - delta) {
            sync = k;
            return false;
          }
        }
        nr.push(p);
        return true;
      },
      r === 0,
    );
    if (sync < 0 && !whole) continue;
    const keep = lowerBound(old.s, r, 3) * 3;
    const tailS = sync < 0 ? new Int32Array(0) : old.s.subarray(lowerBound(old.s, old.recs[sync]!, 3) * 3);
    const tailR = sync < 0 ? new Int32Array(0) : old.recs.subarray(sync);
    const s = new Int32Array(keep + ns.length + tailS.length);
    s.set(old.s.subarray(0, keep));
    s.set(ns, keep);
    for (let i = 0; i < tailS.length; i += 3) {
      const o = keep + ns.length + i;
      s[o] = tailS[i]! + delta;
      s[o + 1] = tailS[i + 1]! + delta;
      s[o + 2] = tailS[i + 2]!;
    }
    const recs = new Int32Array(ri + 1 + nr.length + tailR.length);
    recs.set(old.recs.subarray(0, ri + 1));
    recs.set(nr, ri + 1);
    for (let i = 0; i < tailR.length; i++) recs[ri + 1 + nr.length + i] = tailR[i]! + delta;
    return { s, recs };
  }
}

/**
 * Eight column colours, one per column in turn: Tailwind's 700/800 shades on the light theme,
 * the 300 shades on the dark one; each passes 4.5:1 on the pane, the header and the editor's
 * backgrounds (tableModel.test.ts).
 */
export const COLUMN_COLOURS: { light: string; dark: string }[] = [
  { light: "#1d4ed8", dark: "#93c5fd" }, // blue
  { light: "#047857", dark: "#6ee7b7" }, // emerald
  { light: "#b45309", dark: "#fcd34d" }, // amber
  { light: "#a21caf", dark: "#f0abfc" }, // fuchsia
  { light: "#0e7490", dark: "#67e8f9" }, // cyan
  { light: "#b91c1c", dark: "#fca5a5" }, // red
  { light: "#6d28d9", dark: "#c4b5fd" }, // violet
  { light: "#4d7c0f", dark: "#bef264" }, // lime
];
export const columnColour = (col: number, dark: boolean) => {
  const c = COLUMN_COLOURS[col % COLUMN_COLOURS.length]!;
  return dark ? c.dark : c.light;
};

/** WCAG contrast ratio of two #rrggbb colours. */
export function contrast(a: string, b: string): number {
  const lum = (hex: string) => {
    const ch = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255).map((v) => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
    return 0.2126 * ch[0]! + 0.7152 * ch[1]! + 0.0722 * ch[2]!;
  };
  const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p);
  return (x! + 0.05) / (y! + 0.05);
}
