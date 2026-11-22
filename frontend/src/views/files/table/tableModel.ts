// The table's pure logic: the CSV scanner, the delimiter guess, number reading, the sort, the
// pages, and the column colours. The worker (table.worker.ts) runs a TableEngine; the text
// view's colours use fieldSpans. No DOM here.

export type Delim = "," | ";" | "\t" | "|";
export const DELIMS: { d: Delim; label: string }[] = [
  { d: ",", label: "Comma" },
  { d: ";", label: "Semicolon" },
  { d: "\t", label: "Tab" },
  { d: "|", label: "Pipe" },
];
export const delimLabel = (d: Delim) => DELIMS.find((x) => x.d === d)!.label;

const QUOTE = 34;
const LF = 10;
const CR = 13;

/**
 * Walk `text` field by field: `field(start, end, col)` gets each field's raw span (quotes
 * included); `row()` ends a record and returns false to stop. A quote opens a quoted field only
 * at the field's start; inside, `""` is a quote and line breaks are part of the field. Returns
 * whether the text ended inside an open quote. A leading byte order mark is skipped, and the
 * last line break does not start an empty record.
 */
export function scan(text: string, delim: Delim, field: (s: number, e: number, col: number) => void, row: () => boolean): boolean {
  const n = text.length;
  const D = delim.charCodeAt(0);
  let i = text.charCodeAt(0) === 0xfeff ? 1 : 0;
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
      if (!row()) return false;
      if (c === CR && text.charCodeAt(i + 1) === LF) i++;
      start = ++i;
      col = 0;
    } else i++;
  }
  if (q || start < n || col > 0) {
    field(start, n, col);
    row();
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

export type Parsed = { rows: string[][]; width: number; unclosed: boolean };

/** All records of `text`; a blank line is no record. */
export function parseTable(text: string, delim: Delim): Parsed {
  const rows: string[][] = [];
  let cur: string[] = [];
  let blank = false;
  let width = 0;
  const unclosed = scan(
    text,
    delim,
    (s, e) => {
      blank = cur.length === 0 && s === e;
      cur.push(unquote(text, s, e));
    },
    () => {
      if (!(blank && cur.length === 1)) {
        rows.push(cur);
        if (cur.length > width) width = cur.length;
      }
      cur = [];
      return true;
    },
  );
  return { rows, width, unclosed };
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
export type Config = { delim: Delim | null; header: boolean; fallback: Delim };
export type Shape = { delim: Delim; detected: Delim; width: number; rows: number; header: string[] | null; unclosed: boolean };
export type Page = { offset: number; total: number; rows: string[][]; nums: number[] };

const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });

/** The table's state in the worker: the text, its records, and the current order. */
export class TableEngine {
  private text = "";
  private detected: Delim | null = null;
  private fallback: Delim = ",";
  private parsedFor: Delim | null = null;
  private all: string[][] = [];
  private width = 0;
  private unclosed = false;
  private base = 0; // 1 when the first record is the header
  private orderKey = "";
  private order: Int32Array | null = null;

  load(text: string): void {
    this.text = text;
    this.detected = null;
    this.parsedFor = null;
    this.order = null;
    this.orderKey = "";
  }

  configure(c: Config): Shape {
    if (this.detected === null || c.fallback !== this.fallback) {
      this.fallback = c.fallback;
      this.detected = detectDelimiter(this.text, c.fallback);
    }
    const delim = c.delim ?? this.detected;
    if (delim !== this.parsedFor) {
      const p = parseTable(this.text, delim);
      Object.assign(this, { all: p.rows, width: p.width, unclosed: p.unclosed, parsedFor: delim });
    }
    const base = c.header && this.all.length > 0 ? 1 : 0;
    this.base = base;
    this.orderKey = ""; // a new shape: the sort is made again on the next page
    this.order = null;
    return { delim, detected: this.detected, width: this.width, rows: this.all.length - base, header: base ? this.all[0]! : null, unclosed: this.unclosed };
  }

  private sorted(sort: Sort): Int32Array | null {
    if (!sort) return null;
    const key = `${sort.col}|${sort.dir}`;
    if (key === this.orderKey && this.order) return this.order;
    const n = this.all.length - this.base;
    const vals: string[] = new Array(n);
    const nums = new Float64Array(n);
    for (let i = 0; i < n; i++) {
      const v = this.all[i + this.base]![sort.col] ?? "";
      vals[i] = v;
      const x = v.trim() === "" ? null : parseNumber(v);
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

  page(offset: number, limit: number, sort: Sort): Page {
    const total = this.all.length - this.base;
    const order = this.sorted(sort);
    const rows: string[][] = [];
    const nums: number[] = [];
    for (let p = offset; p < Math.min(total, offset + limit); p++) {
      const i = order ? order[p]! : p;
      rows.push(this.all[i + this.base]!);
      nums.push(i + 1);
    }
    return { offset, total, rows, nums };
  }

  /** The position of row number `num` (1-based, as shown) in the current order, or -1. */
  find(num: number, sort: Sort): number {
    const total = this.all.length - this.base;
    if (!Number.isInteger(num) || num < 1 || num > total) return -1;
    const order = this.sorted(sort);
    return order ? order.indexOf(num - 1) : num - 1;
  }
}

/**
 * The text view's colour spans: [start, end, column] triples, one per non-empty field, quotes
 * included, over the whole text (the editor's 2 MiB at most).
 */
export function fieldSpans(text: string, delim: Delim): Int32Array {
  const out: number[] = [];
  scan(
    text,
    delim,
    (s, e, col) => e > s && out.push(s, e, col),
    () => true,
  );
  return Int32Array.from(out);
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
