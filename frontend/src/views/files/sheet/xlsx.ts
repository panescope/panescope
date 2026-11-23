// The Excel (.xlsx) reader, run in the sheet worker: the zip's directory is read and its sizes
// checked before anything is unpacked, then the workbook, the shared strings, the number formats
// and one sheet at a time. Only the stored values are read (a formula's last result, never the
// formula), each turned into the text Excel shows through its number format (numfmt). Nothing
// else of the file is used: no macros, no links, no styles beyond the number format, no HTML.
// No DOM here.
import { Inflate } from "fflate";
import { format, getFormatFromId, isDateFormat } from "numfmt";
import { Parser } from "saxen";

/** Why a workbook cannot be shown: its zip unpacks past the limit, or it cannot be read. */
export class SheetError extends Error {
  constructor(
    readonly why: "unpacks-too-large" | "broken",
    message: string,
  ) {
    super(message);
  }
}
const broken = (m: string) => new SheetError("broken", m);

export type ZipEntry = { name: string; method: number; flags: number; csize: number; usize: number; offset: number };

const u16 = (b: Uint8Array, i: number) => b[i]! | (b[i + 1]! << 8);
const u32 = (b: Uint8Array, i: number) => (b[i]! | (b[i + 1]! << 8) | (b[i + 2]! << 16) | (b[i + 3]! << 24)) >>> 0;

/**
 * The zip's central directory, from its end record. Refused as broken: no end record, a
 * directory outside the file, ZIP64 (no workbook of 20 MiB needs it), encrypted entries.
 */
export function zipDirectory(b: Uint8Array): ZipEntry[] {
  let end = -1;
  for (let i = b.length - 22; i >= Math.max(0, b.length - 65557); i--)
    if (u32(b, i) === 0x06054b50) {
      end = i;
      break;
    }
  if (end < 0) throw broken("not a zip file");
  const count = u16(b, end + 10);
  const at = u32(b, end + 16);
  if (count === 0xffff || at === 0xffffffff || u32(b, end + 12) === 0xffffffff) throw broken("ZIP64 is not read");
  const out: ZipEntry[] = [];
  let p = at;
  for (let k = 0; k < count; k++) {
    if (p + 46 > b.length || u32(b, p) !== 0x02014b50) throw broken("a broken zip directory");
    const nameLen = u16(b, p + 28);
    const e: ZipEntry = {
      flags: u16(b, p + 8),
      method: u16(b, p + 10),
      csize: u32(b, p + 20),
      usize: u32(b, p + 24),
      offset: u32(b, p + 42),
      name: new TextDecoder().decode(b.subarray(p + 46, p + 46 + nameLen)),
    };
    if (e.csize === 0xffffffff || e.usize === 0xffffffff || e.offset === 0xffffffff) throw broken("ZIP64 is not read");
    if (e.flags & 1) throw broken("an encrypted zip");
    out.push(e);
    p += 46 + nameLen + u16(b, p + 30) + u16(b, p + 32);
  }
  return out;
}

/** Refuse a zip whose directory says it unpacks to more than `max` bytes, before any unpacking. */
export function checkUnpacked(entries: ZipEntry[], max: number): void {
  let sum = 0;
  for (const e of entries) sum += e.usize;
  if (sum > max) throw new SheetError("unpacks-too-large", `unpacks to ${sum} bytes`);
}

/**
 * One entry's bytes, never more than its directory says (a smaller or larger result is broken).
 * Inflated in steps of 4 KiB of input (at most about 4 MiB out each), so a stream that runs past
 * its declared size is stopped there instead of being unpacked whole.
 */
export function unzipEntry(b: Uint8Array, e: ZipEntry): Uint8Array {
  if (e.offset + 30 > b.length || u32(b, e.offset) !== 0x04034b50) throw broken(`a broken zip entry ${e.name}`);
  const start = e.offset + 30 + u16(b, e.offset + 26) + u16(b, e.offset + 28);
  const data = b.subarray(start, start + e.csize);
  if (data.length !== e.csize) throw broken(`a cut-off zip entry ${e.name}`);
  const wrongSize = () => broken(`zip entry ${e.name} is not the size its directory says`);
  if (e.method === 0) {
    if (data.length !== e.usize) throw wrongSize();
    return data;
  }
  if (e.method !== 8) throw broken(`zip method ${e.method} is not read`);
  const out = new Uint8Array(e.usize);
  let n = 0;
  let done = false;
  let over = false;
  const inf = new Inflate((chunk, final) => {
    if (n + chunk.length > out.length) over = true;
    else out.set(chunk, n);
    n += chunk.length;
    if (final) done = true;
  });
  const STEP = 4096;
  try {
    for (let i = 0; i < data.length && !over && !done; i += STEP) inf.push(data.subarray(i, i + STEP), i + STEP >= data.length);
  } catch {
    throw broken(`a broken zip entry ${e.name}`);
  }
  if (over || n !== e.usize) throw wrongSize();
  if (!done) throw broken(`a broken zip entry ${e.name}`);
  return out;
}

const local = (n: string) => n.slice(n.indexOf(":") + 1);
/** The most characters of an attribute read (a longer number format is over FORMAT_MAX anyway). */
const ATTR_MAX = 4096;

/** Walk an XML text: element starts (local name, attributes) and ends, and the text in between. */
function walk(h: { open?: (name: string, a: Record<string, string>) => void; close?: (name: string) => void; text?: (s: string) => void }): Parser {
  const p = new Parser();
  p.on("openTag", (name, attrs, decode, self) => {
    const n = local(name);
    if (h.open) {
      const a = attrs();
      // No attribute the reader uses is longer; a longer one is cut before it is decoded.
      for (const k in a) a[k] = decode(a[k]!.length > ATTR_MAX ? a[k]!.slice(0, ATTR_MAX) : a[k]!);
      h.open(n, a);
    }
    if (self) h.close?.(n);
  });
  p.on("closeTag", (name, _d, self) => !self && h.close?.(local(name)));
  if (h.text) {
    const t = h.text;
    p.on("text", (s, decode) => t(decode(s)));
    p.on("cdata", (s) => t(s));
  }
  p.on("error", (e) => {
    throw broken(`broken XML: ${e.message}`);
  });
  return p;
}

const attr = (a: Record<string, string>, name: string): string | undefined => {
  for (const k in a) if (local(k) === name) return a[k];
  return undefined;
};

export type SheetInfo = { name: string; hidden: boolean };
/**
 * One sheet's cells as text. `raw`: per row, the stored number of each cell whose text differs
 * from it (for sort, filters and statistics); `cut`: rows or cells past the caps were left out;
 * `wide`: the sheet's width when it has more columns than are held.
 */
export type SheetRows = { rows: string[][]; raw: (string[] | undefined)[]; width: number; cut: boolean; wide: number | null };
export type Limits = { unpacked: number; rows: number; cols: number; cells: number; chars: number };

/**
 * Defaults: 200 MiB unpacked; a header and 1 000 000 rows; 200 columns shown (a header row of
 * more takes too long to draw); 10 000 000 cells held; 100 000 000 characters of text made for
 * the sheet (formatted and stored numbers, inline and formula strings; shared strings are read
 * once, each at most CELL_MAX long).
 */
export const LIMITS: Limits = { unpacked: 200 * 1024 * 1024, rows: 1_000_001, cols: 200, cells: 10_000_000, chars: 100_000_000 };

/** The most characters a cell holds, Excel's own limit: a longer text is cut there, with "…". */
export const CELL_MAX = 32767;
/** The most sheets listed (a tab each), and the most characters of a name (Excel's own limit, 31). */
export const SHEETS_MAX = 1000;
export const NAME_MAX = 31;
/** The longest number format Excel takes; a cell with a longer one shows its stored number. */
const FORMAT_MAX = 255;

const NUL = /\0/;
const NULS = /\0/g;
/**
 * The string as one flat piece. V8 keeps a joined string as a tree of its parts, which can take
 * many times the memory of its characters; a regular expression flattens it in place (reading it
 * as a number does in Node but not in Chrome 147: measured there, 100 000 joined strings of 255
 * characters held 489 MB, 27 MB after a test). The test's result decides what is returned (a NUL,
 * which XML does not allow, becomes U+FFFD), so the build cannot drop it as unused: it did drop
 * an earlier `void`-style read.
 */
function flat(s: string): string {
  return NUL.test(s) ? s.replace(NULS, "�") : s;
}
const cap = (s: string): string => (s.length > CELL_MAX ? flat(s.slice(0, CELL_MAX) + "…") : s);
/** A column's index from a cell reference ("B3" → 1); -1 when it has no letters. */
export function colIndex(ref: string): number {
  let n = 0;
  let i = 0;
  for (; i < ref.length; i++) {
    const c = ref.charCodeAt(i) | 32;
    if (c < 97 || c > 122) break;
    n = n * 26 + (c - 96);
  }
  return i ? n - 1 : -1;
}

export class Workbook {
  readonly sheets: SheetInfo[] = [];
  /** How many sheets the workbook has; only the first SHEETS_MAX are in `sheets`. */
  count = 0;
  private readonly targets: string[] = [];
  private readonly files = new Map<string, ZipEntry>();
  private strings: string[] = [];
  private formats: string[] = []; // the number format of each cell style, by its index
  private date1904 = false;

  constructor(
    private readonly bytes: Uint8Array,
    private readonly limits: Limits = LIMITS,
  ) {
    const dir = zipDirectory(bytes);
    checkUnpacked(dir, limits.unpacked);
    for (const e of dir) this.files.set(e.name.toLowerCase(), e);
    const main = this.rels("", "_rels/.rels").find((r) => r.type.endsWith("/officeDocument"))?.target ?? "xl/workbook.xml";
    const base = main.slice(0, main.lastIndexOf("/") + 1);
    const rels = this.rels(base, base + "_rels/" + main.slice(base.length) + ".rels");
    const byId = new Map(rels.map((r) => [r.id, r.target]));
    const book = this.text(main, true)!;
    walk({
      open: (n, a) => {
        if (n === "workbookPr") this.date1904 = /^(1|true)$/i.test(a.date1904 ?? "");
        else if (n === "sheet" && this.count++ < SHEETS_MAX) {
          const name = a.name || `Sheet ${this.count}`;
          this.sheets.push({ name: name.length > NAME_MAX ? name.slice(0, NAME_MAX) + "…" : name, hidden: a.state === "hidden" || a.state === "veryHidden" });
          this.targets.push(byId.get(attr(a, "id") ?? "") ?? "");
        }
      },
    }).parse(book);
    if (!this.sheets.length) throw broken("a workbook without sheets");
    const shared = rels.find((r) => r.type.endsWith("/sharedStrings"))?.target;
    if (shared) this.readStrings(this.text(shared));
    const styles = rels.find((r) => r.type.endsWith("/styles"))?.target;
    if (styles) this.readStyles(this.text(styles));
  }

  /** An entry as text (null when it is missing and not `needed`). */
  private text(path: string, needed = false): string | null {
    const e = this.files.get(path.toLowerCase());
    if (!e) {
      if (needed) throw broken(`no ${path} in the workbook`);
      return null;
    }
    return new TextDecoder().decode(unzipEntry(this.bytes, e));
  }

  /** A relationships part; targets resolved against `base` (the folder of the part they belong to). */
  private rels(base: string, path: string): { id: string; type: string; target: string }[] {
    const xml = this.text(path);
    const out: { id: string; type: string; target: string }[] = [];
    if (xml === null) return out;
    walk({
      open: (n, a) => {
        if (n !== "Relationship" || a.TargetMode === "External" || !a.Target) return;
        const parts = (a.Target.startsWith("/") ? a.Target.slice(1) : base + a.Target).split("/");
        const norm: string[] = [];
        for (const s of parts) s === ".." ? norm.pop() : s && s !== "." && norm.push(s);
        out.push({ id: a.Id ?? "", type: a.Type ?? "", target: norm.join("/") });
      },
    }).parse(xml);
    return out;
  }

  private readStrings(xml: string | null): void {
    if (xml === null) return;
    const out: string[] = [];
    let cur = "";
    let inT = false;
    let ph = 0; // inside a phonetic run (rPh), which Excel does not show
    walk({
      open: (n) => {
        if (n === "si") cur = "";
        else if (n === "t") inT = true;
        else if (n === "rPh") ph++;
      },
      close: (n) => {
        if (n === "si") out.push(flat(cap(cur))); // a string in runs is joined from its parts
        else if (n === "t") inT = false;
        else if (n === "rPh") ph--;
      },
      text: (s) => {
        if (inT && !ph && cur.length <= CELL_MAX) cur += s.length > CELL_MAX ? s.slice(0, CELL_MAX + 1) : s;
      },
    }).parse(xml);
    this.strings = out;
  }

  private readStyles(xml: string | null): void {
    if (xml === null) return;
    const custom = new Map<number, string>();
    const ids: number[] = [];
    let inXfs = false;
    walk({
      open: (n, a) => {
        if (n === "numFmt" && a.formatCode !== undefined) custom.set(Number(a.numFmtId), a.formatCode);
        else if (n === "cellXfs") inXfs = true;
        else if (n === "xf" && inXfs) ids.push(Number(a.numFmtId ?? 0));
      },
      close: (n) => n === "cellXfs" && (inXfs = false),
    }).parse(xml);
    this.formats = ids.map((id) => {
      const code = custom.get(id) ?? (Number.isInteger(id) ? getFormatFromId(id) : "");
      return code || "General";
    });
  }

  /**
   * A stored number as Excel shows it with the style's number format; the stored text when that
   * fails, when the format is longer than Excel takes, or when its result is longer than that.
   */
  private number(v: string, style: number): string {
    const code = this.formats[style] ?? "General";
    const general = /^general$/i.test(code);
    if (general && /^-?\d{1,11}$/.test(v)) return v; // the common case, as Excel shows it
    const x = Number(v);
    if (v.trim() === "" || !Number.isFinite(x) || code.length > FORMAT_MAX) return v;
    try {
      const out = format(general ? "General" : code, this.date1904 && isDateFormat(code) ? x + 1462 : x);
      // (V8 joins strings under 13 characters flat.)
      return out.length > FORMAT_MAX + 400 ? v : out.length < 13 ? out : flat(out);
    } catch {
      return v;
    }
  }

  /** Sheet `index`'s cells as text, from its first used row and column. */
  read(index: number): SheetRows {
    const target = this.targets[index];
    if (target === undefined) throw broken("no such sheet");
    const xml = target ? this.text(target) : null;
    if (xml === null) return { rows: [], raw: [], width: 0, cut: false, wide: null }; // a chart sheet, or a missing part
    const L = this.limits;
    const rows: (string[] | undefined)[] = [];
    const raws: (string[] | undefined)[] = []; // stored numbers that differ from the text shown
    let first = -1;
    let last = -1;
    let minCol = Infinity;
    let maxCol = -1;
    let held = 0;
    let chars = 0; // text made for this sheet (L.chars)
    let cut = false;
    let r = -1; // the current row (0-based)
    let c = -1; // the current cell's column
    let t = "";
    let s = 0;
    let val: string | null = null;
    let parts = 0; // text pieces joined into val
    let inV = false;
    let inIs = false;
    let inT = false;
    let ph = 0;
    const p: Parser = walk({
      open: (n, a) => {
        if (n === "row") {
          const rn = Number(a.r);
          r = Number.isInteger(rn) && rn > 0 ? rn - 1 : r + 1;
          c = -1;
        } else if (n === "c") {
          const ci = a.r ? colIndex(a.r) : -1;
          c = ci >= 0 ? ci : c + 1;
          t = a.t ?? "";
          s = Number(a.s ?? 0) || 0;
          val = null;
          parts = 0;
        } else if (n === "v") {
          inV = true;
          val = "";
        } else if (n === "is") {
          inIs = true;
          val = "";
        } else if (n === "t") inT = true;
        else if (n === "rPh") ph++;
      },
      close: (n) => {
        if (n === "v") inV = false;
        else if (n === "is") inIs = false;
        else if (n === "t") inT = false;
        else if (n === "rPh") ph--;
        else if (n === "c" && val !== null && r >= 0 && c >= 0 && c < 16384) {
          const num = t === "" || t === "n";
          const v = parts > 1 ? flat(cap(val)) : cap(val); // an inline string in runs is joined from its parts
          const text = t === "s" ? this.strings[Number(v)] ?? "" : t === "b" ? (v.trim() === "1" ? "TRUE" : "FALSE") : num ? this.number(v, s) : v;
          if (text === "") return;
          if (t !== "s" && t !== "b") chars += text.length + (num && text !== v ? v.length : 0);
          if (first < 0) first = r;
          if (r - first >= L.rows) {
            cut = true;
            p.stop();
            return;
          }
          const row = (rows[r] ??= []);
          if (c >= row.length) held += c + 1 - row.length;
          if (held > L.cells || chars > L.chars) {
            cut = true;
            p.stop();
            return;
          }
          row[c] = text;
          if (num && text !== v.trim()) {
            (raws[r] ??= [])[c] = v.trim();
            held++;
          }
          if (r > last) last = r;
          if (c < minCol) minCol = c;
          if (c > maxCol) maxCol = c;
        }
      },
      text: (x) => {
        if ((inV || (inIs && inT && !ph)) && val !== null && val.length <= CELL_MAX) {
          val += x.length > CELL_MAX ? x.slice(0, CELL_MAX + 1) : x;
          parts++;
        }
      },
    });
    p.parse(xml);
    if (first < 0) return { rows: [], raw: [], width: 0, cut, wide: null };
    const full = maxCol - minCol + 1;
    const width = Math.min(full, L.cols);
    const out: string[][] = [];
    const raw: (string[] | undefined)[] = [];
    for (let i = first; i <= last; i++) {
      const row = rows[i];
      const n = row ? Math.min(width, row.length - minCol) : 0;
      const o: string[] = new Array(Math.max(0, n));
      for (let k = 0; k < n; k++) o[k] = row![minCol + k] ?? "";
      out.push(o);
      const rr = raws[i];
      raw.push(rr ? rr.slice(minCol, minCol + width) : undefined);
    }
    return { rows: out, raw, width, cut, wide: full > width ? full : null };
  }
}
