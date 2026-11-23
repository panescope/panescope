// The Word (.docx) reader, run in the Word worker (docx.worker.ts): no DOM, no library that
// builds one. The zip's directory is checked before anything is unpacked (the Excel reader's
// zip code); then only the parts a page needs are read, the XML through a streaming parser
// (saxen: no entities beyond XML's five, no DOCTYPE, nothing fetched): the relationships, the
// styles (heading levels and lists), the numbering, and the document's body. What it makes is a
// plain tree (docxModel.ts Doc) bounded as it is made: past NODES_MAX nodes, TEXT_MAX of text,
// TAGS_MAX tags, CELLS_MAX cells or COLS_TOTAL columns of table slices it stops, and the page shows what was made with a notice.
// Pictures are PNG, JPEG, GIF or WebP whose size the reader reads from their headers, within
// the picture limits; any other picture shows as "picture not shown". Headers, footers, notes,
// comments, embedded objects and other documents are not read.
import { Parser } from "saxen";
import { checkUnpacked, SheetError, unzipEntry, zipDirectory, type ZipEntry } from "../sheet/xlsx";
import {
  CELLS_MAX,
  COLS_MAX,
  ENTRIES_MAX,
  LINK_MAX,
  NODES_MAX,
  PARA_MAX,
  PICTURE_COUNT_MAX,
  PICTURES_MAX,
  PIXELS_EACH,
  PIXELS_MAX,
  ROW_MAX,
  SLICE_ROWS,
  CHUNK,
  COL_WEIGHT,
  COLS_TOTAL,
  TABLE_DEPTH,
  TAGS_MAX,
  TEXT_MAX,
  UNPACK_MAX,
  weight,
  XML_MAX,
  type Answer,
  type Block,
  type Cell,
  type Doc,
  type Fmt,
  type Inline,
  type Para,
  type Table,
} from "./docxModel";

class Broken extends Error {}
/** Thrown inside the parser's handlers to stop it at a limit; what was made stays. */
const STOP = { stop: true };

type Attrs = Record<string, string>;
type Handlers = { open: (name: string, a: () => Attrs) => void; close: (name: string) => void; text: (s: string) => void };
const local = (n: string) => n.slice(n.indexOf(":") + 1);
const ATTR_MAX = 2048;

/** Walk an XML text with element starts (local name, attributes read only when asked), ends and text. */
function walk(xml: string, h: Handlers, budget: { tags: number }): void {
  const p = new Parser();
  p.on("openTag", (name, attrs, decode, self) => {
    if (++budget.tags > TAGS_MAX) throw STOP;
    const n = local(name);
    h.open(n, () => {
      const out: Attrs = {};
      const a = attrs();
      for (const k in a) out[local(k)] = decode(a[k]!.length > ATTR_MAX ? a[k]!.slice(0, ATTR_MAX) : a[k]!);
      return out;
    });
    if (self) h.close(n);
  });
  p.on("closeTag", (name, _d, self) => !self && h.close(local(name)));
  p.on("text", (s, decode) => h.text(decode(s)));
  p.on("cdata", (s) => h.text(s));
  p.on("error", (e) => {
    throw new Broken(`broken XML: ${e.message}`);
  });
  p.parse(xml);
}

const on = (v: string | undefined) => v === undefined || !/^(0|false|off|none)$/i.test(v);
const num = (v: string | undefined) => {
  const n = v === undefined ? NaN : parseInt(v, 10);
  return Number.isFinite(n) ? n : undefined;
};

/** A path inside the zip from a relationship's target, against the folder of the part that names it. */
function resolve(base: string, target: string): string {
  const parts = (target.startsWith("/") ? target.slice(1) : base + target).split("/");
  const out: string[] = [];
  for (const p of parts) {
    if (p === "..") out.pop();
    else if (p && p !== ".") out.push(p);
  }
  return out.join("/");
}

const u16be = (b: Uint8Array, i: number) => (b[i]! << 8) | b[i + 1]!;
const u32be = (b: Uint8Array, i: number) => ((b[i]! << 24) | (b[i + 1]! << 16) | (b[i + 2]! << 8) | b[i + 3]!) >>> 0;
const u16le = (b: Uint8Array, i: number) => b[i]! | (b[i + 1]! << 8);

/**
 * A picture's kind and size from its own header, as the browser will decode it; null for any
 * other kind, a size of 0, a JPEG with a second frame header, an animated WebP, or a GIF or an
 * animated PNG of more than FRAMES_MAX frames (GIF frames larger than the screen count with their
 * own size). `frames` counts toward the pixel limits: the browser may keep each frame decoded.
 */
export const FRAMES_MAX = 100;
export function imageInfo(b: Uint8Array): { mime: string; w: number; h: number; frames: number } | null {
  const n = b.length;
  if (n >= 24 && u32be(b, 0) === 0x89504e47 && u32be(b, 4) === 0x0d0a1a0a && u32be(b, 12) === 0x49484452) {
    // An animated PNG says its frame count in an acTL chunk, and each frame has an fcTL chunk: the
    // whole file is walked and the larger count is taken (an acTL may lie, come twice or come late).
    let frames = 1;
    let fctl = 0;
    for (let i = 8; i + 8 <= n; ) {
      const len = u32be(b, i);
      const type = u32be(b, i + 4);
      if (type === 0x49454e44) break; // "IEND"
      if (type === 0x6163544c) {
        // "acTL"
        if (len < 8 || i + 12 > n) return null;
        const said = u32be(b, i + 8);
        if (said < 1) return null;
        frames = Math.max(frames, said);
      } else if (type === 0x6663544c) fctl++; // "fcTL"
      if (Math.max(frames, fctl) > FRAMES_MAX) return null;
      i += 12 + len;
    }
    return { mime: "image/png", w: u32be(b, 16), h: u32be(b, 20), frames: Math.max(frames, fctl) };
  }
  if (n >= 4 && b[0] === 0xff && b[1] === 0xd8) {
    let found: { w: number; h: number } | null = null;
    for (let i = 2; i + 4 <= n; ) {
      if (b[i] !== 0xff) return null;
      const m = b[i + 1]!;
      if (m === 0xff) {
        i++;
        continue;
      }
      if (m === 0xd8 || m === 0x01 || (m >= 0xd0 && m <= 0xd7)) {
        i += 2;
        continue;
      }
      if (m === 0xda || m === 0xd9) break;
      if (m >= 0xc0 && m <= 0xcf && m !== 0xc4 && m !== 0xc8 && m !== 0xcc) {
        if (found || i + 9 > n) return null;
        found = { h: u16be(b, i + 5), w: u16be(b, i + 7) };
      }
      i += 2 + u16be(b, i + 2);
    }
    return found && { mime: "image/jpeg", ...found, frames: 1 };
  }
  if (n >= 13 && b[0] === 0x47 && b[1] === 0x49 && b[2] === 0x46 && b[3] === 0x38) {
    let w = u16le(b, 6);
    let h = u16le(b, 8);
    let i = 13 + (b[10]! & 0x80 ? 3 << ((b[10]! & 7) + 1) : 0);
    let frames = 0;
    const blocks = () => {
      while (i < n && b[i] !== 0) i += b[i]! + 1;
      i++;
    };
    while (i < n) {
      const t = b[i]!;
      if (t === 0x3b) break;
      if (t === 0x21) {
        i += 2;
        blocks();
      } else if (t === 0x2c) {
        if (i + 10 > n || ++frames > FRAMES_MAX) return null;
        w = Math.max(w, u16le(b, i + 1) + u16le(b, i + 5));
        h = Math.max(h, u16le(b, i + 3) + u16le(b, i + 7));
        const f = b[i + 9]!;
        i += 10 + (f & 0x80 ? 3 << ((f & 7) + 1) : 0) + 1;
        blocks();
      } else return null;
    }
    return { mime: "image/gif", w, h, frames: Math.max(1, frames) };
  }
  if (n >= 30 && u32be(b, 0) === 0x52494646 && u32be(b, 8) === 0x57454250) {
    const kind = u32be(b, 12);
    if (kind === 0x56503820) return { mime: "image/webp", w: u16le(b, 26) & 0x3fff, h: u16le(b, 28) & 0x3fff, frames: 1 }; // "VP8 "
    if (kind === 0x5650384c) {
      const bits = (b[21]! | (b[22]! << 8) | (b[23]! << 16) | (b[24]! << 24)) >>> 0; // "VP8L"
      return { mime: "image/webp", w: (bits & 0x3fff) + 1, h: ((bits >>> 14) & 0x3fff) + 1, frames: 1 };
    }
    if (kind === 0x56503858 && !(b[20]! & 0x02)) return { mime: "image/webp", w: 1 + (b[24]! | (b[25]! << 8) | (b[26]! << 16)), h: 1 + (b[27]! | (b[28]! << 8) | (b[29]! << 16)), frames: 1 }; // "VP8X", not animated
  }
  return null;
}

function base64(b: Uint8Array): string {
  let s = "";
  for (let i = 0; i < b.length; i += 0x8000) s += String.fromCharCode(...b.subarray(i, i + 0x8000));
  return btoa(s);
}

type Rel = { target: string; external: boolean; type: string };
type Level = { fmt: string; text: string; start: number };
const ROMAN: [number, string][] = [[1000, "m"], [900, "cm"], [500, "d"], [400, "cd"], [100, "c"], [90, "xc"], [50, "l"], [40, "xl"], [10, "x"], [9, "ix"], [5, "v"], [4, "iv"], [1, "i"]];
function counter(n: number, fmt: string): string {
  if (/roman/i.test(fmt) && n > 0 && n < 4000) {
    let s = "";
    for (const [v, r] of ROMAN) for (; n >= v; n -= v) s += r;
    return fmt.startsWith("upper") ? s.toUpperCase() : s;
  }
  if (/letter/i.test(fmt) && n > 0) {
    const s = String.fromCharCode(96 + (((n - 1) % 26) + 1)).repeat(Math.min(10, Math.floor((n - 1) / 26) + 1));
    return fmt.startsWith("upper") ? s.toUpperCase() : s;
  }
  return String(n);
}

/** Read a .docx into a bounded document, or say why not. */
export function readDocx(bytes: ArrayBuffer): Answer {
  try {
    return { ok: true, doc: read(new Uint8Array(bytes)) };
  } catch (e) {
    if (e instanceof SheetError) return { ok: false, why: e.why === "unpacks-too-large" ? "unpacks-too-large" : "broken" };
    if (e instanceof TooLarge) return { ok: false, why: "too-large", what: e.what };
    if (e === STOP) return { ok: false, why: "too-large", what: `more than ${TAGS_MAX.toLocaleString("en-US")} tags of markup` }; // in the styles or numbering, before the body
    return { ok: false, why: "broken" };
  }
}
class TooLarge extends Error {
  constructor(readonly what: string) {
    super(what);
  }
}

function read(b: Uint8Array): Doc {
  const entries = zipDirectory(b);
  if (entries.length > ENTRIES_MAX) throw new TooLarge(`more than ${ENTRIES_MAX.toLocaleString("en-US")} parts`);
  checkUnpacked(entries, UNPACK_MAX);
  const files = new Map<string, ZipEntry>();
  for (const e of entries) files.set(e.name, e);
  const budget = { tags: 0, xml: 0 };
  const xmlOf = (name: string): string | null => {
    const e = files.get(name);
    if (!e) return null;
    budget.xml += e.usize;
    if (budget.xml > XML_MAX) throw new TooLarge(`more than ${XML_MAX / 1048576} MiB of text and markup`);
    return new TextDecoder().decode(unzipEntry(b, e));
  };
  const relsOf = (part: string): Map<string, Rel> => {
    const at = part.lastIndexOf("/") + 1;
    const xml = xmlOf(`${part.slice(0, at)}_rels/${part.slice(at)}.rels`);
    const out = new Map<string, Rel>();
    if (xml === null) return out;
    const open = (n: string, a: () => Attrs) => {
      if (n !== "Relationship") return;
      const x = a();
      if (x.Id && x.Target) out.set(x.Id, { target: x.Target, external: /^external$/i.test(x.TargetMode ?? ""), type: (x.Type ?? "").slice((x.Type ?? "").lastIndexOf("/") + 1) });
    };
    walk(xml, { open, close: () => undefined, text: () => undefined }, budget);
    return out;
  };
  const root = [...relsOf("").values()].find((r) => !r.external && r.type === "officeDocument");
  const main = root ? resolve("", root.target) : "word/document.xml";
  if (!files.has(main)) throw new Broken("no document part");
  const base = main.slice(0, main.lastIndexOf("/") + 1);
  const rels = relsOf(main);
  /** The part a relationship of this type names (styles, numbering), read by content whatever its name. */
  const partOf = (type: string): string | null => {
    for (const r of rels.values()) if (!r.external && r.type === type) return xmlOf(resolve(base, r.target));
    return null;
  };

  // Styles: heading levels (from the style's name) and lists set by a style.
  const styles = new Map<string, { h?: number; numId?: string; ilvl?: number }>();
  const stylesXml = partOf("styles");
  if (stylesXml !== null) {
    let cur: { h?: number; numId?: string; ilvl?: number } | null = null;
    walk(
      stylesXml,
      {
        open: (n, a) => {
          if (n === "style") {
            const id = a().styleId;
            cur = id ? {} : null;
            if (id) styles.set(id, cur!);
          } else if (cur && n === "name") {
            const v = (a().val ?? "").toLowerCase();
            const m = /^heading ([1-6])$/.exec(v);
            if (m) cur.h = Number(m[1]);
            else if (v === "title") cur.h = 1;
            else if (v === "subtitle") cur.h = 2;
          } else if (cur && n === "numId") cur.numId = a().val;
          else if (cur && n === "ilvl") cur.ilvl = num(a().val);
        },
        close: (n) => n === "style" && (cur = null),
        text: () => undefined,
      },
      budget,
    );
  }

  // Numbering: each list's levels (format, text, start), and its counters as the body goes.
  const abstract = new Map<string, Level[]>();
  const nums = new Map<string, string>();
  const numXml = partOf("numbering");
  if (numXml !== null) {
    let abs: Level[] | null = null;
    let lvl: Level | null = null;
    let numId: string | null = null;
    walk(
      numXml,
      {
        open: (n, a) => {
          if (n === "abstractNum") abstract.set(a().abstractNumId ?? "", (abs = []));
          else if (abs && n === "lvl") {
            const i = num(a().ilvl) ?? 0;
            lvl = { fmt: "decimal", text: "", start: 1 };
            if (i >= 0 && i < 9) abs[i] = lvl;
          } else if (lvl && n === "numFmt") lvl.fmt = a().val ?? "decimal";
          else if (lvl && n === "lvlText") lvl.text = (a().val ?? "").slice(0, 32);
          else if (lvl && n === "start") lvl.start = Math.max(0, Math.min(1e6, num(a().val) ?? 1));
          else if (n === "num") numId = a().numId ?? null;
          else if (numId !== null && n === "abstractNumId") nums.set(numId, a().val ?? "");
        },
        close: (n) => {
          if (n === "abstractNum") abs = null;
          else if (n === "lvl") lvl = null;
          else if (n === "num") numId = null;
        },
        text: () => undefined,
      },
      budget,
    );
  }
  const counters = new Map<string, number[]>();
  const marker = (numId: string, ilvl: number): string => {
    const levels = abstract.get(nums.get(numId) ?? "");
    const lv = levels?.[ilvl];
    if (!levels || !lv || lv.fmt === "none") return "";
    const c = counters.get(numId) ?? Array<number>(9).fill(0);
    counters.set(numId, c);
    c[ilvl] = (c[ilvl] || (lv.start || 1) - 1) + 1;
    for (let i = ilvl + 1; i < 9; i++) c[i] = 0;
    if (lv.fmt === "bullet") return /^[\x21-\x7e -ɏ‐-⯿]$/.test(lv.text) ? lv.text : "•";
    return lv.text.replace(/%([1-9])/g, (_, k: string) => {
      const i = Number(k) - 1;
      return counter(c[i] || levels[i]?.start || 1, levels[i]?.fmt ?? "decimal");
    });
  };

  // Pictures: read once each, within the limits.
  const imgs: string[] = [];
  const seen = new Map<string, number>();
  let picBytes = 0;
  let pixels = 0;
  let cut = false;
  const picture = (rid: string | undefined): number => {
    const r = rid ? rels.get(rid) : undefined;
    if (!r || r.external) return -1;
    const path = resolve(base, r.target);
    const had = seen.get(path);
    if (had !== undefined) return had;
    seen.set(path, -1);
    const e = files.get(path);
    if (!e) return -1;
    if (imgs.length >= PICTURE_COUNT_MAX || picBytes + e.usize > PICTURES_MAX) {
      cut = true;
      return -1;
    }
    picBytes += e.usize; // every picture read counts, shown or not
    let data: Uint8Array;
    try {
      data = unzipEntry(b, e);
    } catch {
      return -1;
    }
    const info = imageInfo(data);
    const px = info ? info.w * info.h * info.frames : 0;
    if (!info || !px || px > PIXELS_EACH) return -1;
    if (pixels + px > PIXELS_MAX) {
      cut = true;
      return -1;
    }
    pixels += px;
    imgs.push(`data:${info.mime};base64,${base64(data)}`);
    seen.set(path, imgs.length - 1);
    return imgs.length - 1;
  };

  // The body.
  const body: Block[] = [];
  const fmts: Fmt[] = [];
  const fmtIds = new Map<string, number>();
  let nodes = 0;
  let text = 0;
  let cells = 0;
  let columns = 0; // written by all table slices together (each slice writes its columns again)
  /**
   * An open table; `up` is the innermost drawn table at or below it on the stack (itself, if drawn).
   * `opened`: its first slice is written (its columns counted), so later grid columns are ignored.
   */
  type Tbl = { t: Table | null; row: Cell[] | null; cell: Cell | null; rows: number; w: number; top: boolean; into: Block[]; up: Tbl | null; opened: boolean };
  const tables: Tbl[] = [];
  const innermost = (): Tbl | null => tables[tables.length - 1]?.up ?? null;
  let live = 0; // tables on the stack drawn as tables (not flattened)
  const depth = () => live;
  let topT: Tbl | null = null; // the open top-level table: at most one, the outermost drawn one
  let rowWeight = 0; // of the open top-level row
  const topRow = () => !!(topT?.t && topT.row);
  /** Count what is made; false when the open top-level row is full (then it is left out). */
  const spend = (n: number, w: number): boolean => {
    if (topRow()) {
      if (rowWeight + w > ROW_MAX) {
        cut = true;
        return false;
      }
      rowWeight += w + n;
    }
    nodes += n;
    text += w;
    if (nodes > NODES_MAX || text > TEXT_MAX) {
      cut = true;
      throw STOP;
    }
    return true;
  };
  /** Where a paragraph goes: the open cell, else the body; inside a table but outside a cell (a row or cell left out), nowhere. */
  const target = (): Block[] => {
    const t = innermost();
    return t ? (t.cell ? t.cell.b : []) : body;
  };

  let para: Para | null = null;
  let paraW = 0;
  let nested = 0; // paragraphs inside a paragraph (a text box)
  let props: { style?: string; al?: Para["al"]; ind?: number; numId?: string; ilvl?: number; brk?: boolean } = {};
  let fmt: Fmt = {};
  const link: string[] = [];
  let skip = 0; // the depth of a part left out, while inside it
  let ext: { w: number; h: number } | null = null;
  const stack: string[] = [];

  /** The current look, not yet kept: it is kept (and counted) only with a piece of text that uses it. */
  const look = (): { f: Fmt; key: string } | null => {
    const f: Fmt = { ...fmt };
    const a = link[link.length - 1];
    if (a) f.a = a;
    const key = JSON.stringify(f);
    return key === "{}" ? null : { f, key };
  };
  const startPara = (cont?: Para) => {
    para = { k: "p", r: [] };
    if (cont) {
      if (cont.h) para.h = cont.h;
      if (cont.al) para.al = cont.al;
      if (cont.ind) para.ind = cont.ind;
    }
    paraW = 0;
  };
  const endPara = (): Para | null => {
    const p = para;
    if (!p) return null;
    para = null;
    if (spend(1, 10 + (p.m?.length ?? 0))) target().push(p);
    return p;
  };
  const addInline = (x: Inline, w: number) => {
    if (!para) return;
    if (paraW + w > PARA_MAX && para.r.length) startPara(endPara() ?? undefined);
    if (!spend(1, w)) return;
    para!.r.push(x);
    paraW += w;
  };
  const addText = (s: string) => {
    if (!para || !s) return;
    const lk = look();
    while (s) {
      const room = PARA_MAX - paraW;
      if (room < 64) {
        startPara(endPara() ?? undefined);
        continue;
      }
      let piece = s.length * 1 > room ? s.slice(0, room) : s;
      while (weight(piece) > room && piece.length > 1) piece = piece.slice(0, Math.ceil(piece.length / 2));
      if (/[\ud800-\udbff]$/.test(piece) && piece.length < s.length) piece = piece.slice(0, -1) || s.slice(0, 2);
      s = s.slice(piece.length);
      const w = weight(piece);
      let f = lk ? fmtIds.get(lk.key) : undefined;
      const fresh = !!lk && f === undefined;
      const last = para!.r[para!.r.length - 1];
      if (!fresh && last && "t" in last && last.f === f) {
        if (!spend(0, w)) return;
        last.t += piece;
      } else {
        // A link's address is written with each piece of its text (on hover): it weighs too; a
        // new look is one more node, weighing its own text, and is kept only once it is spent.
        if (!spend(fresh ? 2 : 1, w + (lk?.f.a?.length ?? 0) + (fresh ? lk!.key.length : 0))) return;
        if (fresh) {
          f = fmts.length;
          fmts.push(lk!.f);
          fmtIds.set(lk!.key, f);
        }
        para!.r.push(f === undefined ? { t: piece } : { t: piece, f });
      }
      paraW += w;
    }
  };
  const pageBreak = () => {
    if (target() !== body) return;
    const p = para;
    if (p) endPara();
    if (spend(1, 0)) body.push({ k: "pb" });
    if (p) startPara(p);
  };

  const SKIP = new Set(["Fallback", "delText", "instrText", "del", "moveFrom", "sdtPr", "pPrChange", "rPrChange", "tblPrChange", "trPrChange", "tcPrChange", "sectPrChange", "numberingChange", "footnoteReference", "endnoteReference", "commentReference"]);
  const parent = () => stack[stack.length - 2];
  const doc = xmlOf(main);
  if (doc === null) throw new Broken("no document part");
  try {
    walk(
      doc,
      {
        open: (n, a) => {
          stack.push(n);
          if (skip) return;
          if (SKIP.has(n) || (n === "rPr" && parent() === "pPr")) {
            skip = stack.length;
            return;
          }
          switch (n) {
            case "p":
              if (para) {
                nested++;
                if (para.r.length) addInline({ br: 1 }, 1);
              } else {
                startPara();
                props = {};
              }
              return;
            case "pStyle":
              if (parent() === "pPr") props.style = a().val;
              return;
            case "jc": {
              if (parent() !== "pPr") return;
              const v = a().val ?? "";
              props.al = v === "center" ? "c" : v === "right" || v === "end" ? "r" : v === "both" || v === "distribute" ? "j" : undefined;
              return;
            }
            case "ind":
              if (parent() === "pPr") props.ind = Math.max(0, Math.min(400, Math.round((num(a().left ?? a().start) ?? 0) / 15)));
              return;
            case "numId":
              if (parent() === "numPr") props.numId = a().val;
              return;
            case "ilvl":
              if (parent() === "numPr") props.ilvl = num(a().val);
              return;
            case "sectPr":
              if (parent() === "pPr") props.brk = true;
              return;
            case "type":
              if (parent() === "sectPr" && stack[stack.length - 3] === "pPr" && a().val === "continuous") props.brk = false;
              return;
            case "r":
              fmt = {};
              return;
            case "b":
            case "i":
              if (parent() === "rPr" && on(a().val)) fmt[n as "b" | "i"] = 1;
              else if (parent() === "rPr") delete fmt[n as "b" | "i"];
              return;
            case "u":
              if (parent() === "rPr" && on(a().val)) fmt.u = 1;
              return;
            case "strike":
            case "dstrike":
              if (parent() === "rPr" && on(a().val)) fmt.s = 1;
              return;
            case "sz":
              if (parent() === "rPr") {
                const v = num(a().val);
                if (v) fmt.sz = Math.max(6, Math.min(72, Math.round(v / 2)));
              }
              return;
            case "color":
              if (parent() === "rPr") {
                const v = a().val ?? "";
                if (/^[0-9a-f]{6}$/i.test(v)) fmt.c = v.toLowerCase();
              }
              return;
            case "highlight":
              if (parent() === "rPr") {
                const v = HIGHLIGHT[a().val ?? ""];
                if (v) fmt.hl = v;
              }
              return;
            case "vertAlign":
              if (parent() === "rPr") {
                const v = a().val;
                if (v === "superscript") fmt.va = "sup";
                else if (v === "subscript") fmt.va = "sub";
              }
              return;
            case "tab":
              if (parent() === "r") addText("\t");
              return;
            case "br":
              if (parent() !== "r") return;
              if (a().type === "page") pageBreak();
              else addInline({ br: 1 }, 1);
              return;
            case "cr":
              addInline({ br: 1 }, 1);
              return;
            case "noBreakHyphen":
              addText("‑");
              return;
            case "softHyphen":
              addText("­");
              return;
            case "hyperlink": {
              const x = a();
              const r = x.id ? rels.get(x.id) : undefined;
              link.push(r?.external && /^(https?:|mailto:)/i.test(r.target.trim()) ? r.target.trim().slice(0, LINK_MAX) : "");
              return;
            }
            case "extent":
            case "ext": {
              if (n === "ext" && parent() !== "xfrm") return;
              const x = a();
              const cx = num(x.cx);
              const cy = num(x.cy);
              if (cx && cy && (n === "extent" || !ext)) ext = { w: cx / 9525, h: cy / 9525 };
              return;
            }
            case "shape": {
              const st = a().style ?? "";
              const w = /(?:^|;)\s*width:\s*([\d.]+)pt/.exec(st);
              const h = /(?:^|;)\s*height:\s*([\d.]+)pt/.exec(st);
              ext = w && h ? { w: (Number(w[1]) * 4) / 3, h: (Number(h[1]) * 4) / 3 } : null;
              return;
            }
            case "blip":
            case "imagedata": {
              const x = a();
              const i = picture(n === "blip" ? x.embed : x.id);
              if (i < 0) return addInline({ pic: 1 }, 20);
              const w = Math.max(1, Math.min(2000, Math.round(ext?.w ?? 200)));
              const h = Math.max(1, Math.min(2000, Math.round(ext?.h ?? 150)));
              addInline({ img: i, w, h }, 40 + Math.round((w * h) / 2000));
              return;
            }
            case "tbl": {
              const flat = !!para || depth() >= TABLE_DEPTH;
              const t: Tbl = { t: flat ? null : { k: "t", cols: [], rows: [] }, row: null, cell: null, rows: 0, w: 0, top: !flat && depth() === 0, into: target(), up: null, opened: false };
              t.up = t.t ? t : innermost();
              tables.push(t);
              if (t.t) live++;
              if (t.top) topT = t;
              return;
            }
            case "gridCol": {
              const t = tables[tables.length - 1];
              // A grid after the first row would add columns to slices already counted: ignored.
              if (t?.t && !t.opened && parent() === "tblGrid" && t.t.cols.length < COLS_MAX) t.t.cols.push(Math.max(8, Math.min(2000, Math.round((num(a().w) ?? 1500) / 15))));
              return;
            }
            case "tr": {
              const t = tables[tables.length - 1];
              if (!t?.t) return;
              // A table of one column is a frame around text: its text is shown as text.
              if (t.top && !t.rows && t.t.cols.length === 1) {
                t.t = null;
                t.up = tables[tables.length - 2]?.up ?? null; // t is the top of the stack
                t.top = false;
                live--;
                topT = null;
                return;
              }
              if (!t.rows || t.t.rows.length >= SLICE_ROWS || (t.top && t.w >= CHUNK)) {
                if (t.t.rows.length) t.t = { k: "t", cols: t.t.cols, rows: [] };
                // Each slice writes its columns again: they weigh (also toward a full top-level row) and count toward COLS_TOTAL.
                if (columns + t.t.cols.length > COLS_TOTAL) {
                  cut = true;
                  throw STOP;
                }
                if (!spend(1, t.t.cols.length * COL_WEIGHT)) return;
                columns += t.t.cols.length;
                t.opened = true;
                t.into.push(t.t);
                t.w = 0;
              }
              t.row = [];
              if (t.top) rowWeight = 0;
              if (!spend(1, 0)) {
                t.row = null;
                return;
              }
              t.t.rows.push(t.row);
              t.rows++;
              return;
            }
            case "tc": {
              const t = tables[tables.length - 1];
              if (!t?.t || !t.row) return;
              if (t.row.length >= COLS_MAX || !spend(1, 4)) {
                cut = true;
                skip = stack.length;
                return;
              }
              if (++cells > CELLS_MAX) {
                cut = true;
                throw STOP;
              }
              t.cell = { b: [] };
              t.row.push(t.cell);
              return;
            }
            case "gridSpan": {
              const t = tables[tables.length - 1];
              const v = num(a().val);
              if (t?.cell && v && v > 1) t.cell.sp = Math.min(COLS_MAX, v);
              return;
            }
            case "vMerge": {
              const t = tables[tables.length - 1];
              const v = a().val;
              if (t?.cell && (v === undefined || v === "continue")) t.cell.vm = 1;
              return;
            }
          }
        },
        close: (n) => {
          if (skip) {
            if (stack.length === skip) skip = 0;
            stack.pop();
            return;
          }
          stack.pop();
          switch (n) {
            case "p": {
              if (nested) {
                nested--;
                return;
              }
              const p = para;
              if (!p) return;
              const st = props.style ? styles.get(props.style) : undefined;
              if (st?.h) p.h = st.h;
              if (props.al) p.al = props.al;
              const numId = props.numId ?? st?.numId;
              const ilvl = Math.max(0, Math.min(8, props.ilvl ?? st?.ilvl ?? 0));
              if (numId && numId !== "0") {
                const m = marker(numId, ilvl);
                if (m) p.m = m;
                p.ind = props.ind ?? 24 * (ilvl + 1);
              } else if (props.ind) p.ind = props.ind;
              const brk = props.brk;
              endPara();
              if (brk) pageBreak();
              return;
            }
            case "r":
              fmt = {};
              return;
            case "hyperlink":
              link.pop();
              return;
            case "drawing":
            case "pict":
              ext = null;
              return;
            case "tbl": {
              const t = tables.pop();
              if (t?.t) live--;
              if (t === topT) topT = null;
              return;
            }
            case "tr": {
              const t = tables[tables.length - 1];
              if (t?.t && t.row) {
                if (t.top) t.w += rowWeight;
                t.row = null;
              }
              return;
            }
            case "tc": {
              const t = tables[tables.length - 1];
              if (t?.t) t.cell = null;
              return;
            }
          }
        },
        text: (s) => {
          if (!skip && stack[stack.length - 1] === "t") addText(s);
        },
      },
      budget,
    );
    if (para) endPara();
  } catch (e) {
    if (e !== STOP) throw e;
    cut = true; // a limit stopped the reader: the rest is not shown
  }
  return { blocks: body, fmts, imgs, cut };
}

/** Word's highlight colours. */
const HIGHLIGHT: Record<string, string> = {
  yellow: "ffff00", green: "00ff00", cyan: "00ffff", magenta: "ff00ff", blue: "0000ff", red: "ff0000", darkBlue: "000080", darkCyan: "008080",
  darkGreen: "008000", darkMagenta: "800080", darkRed: "800000", darkYellow: "808000", darkGray: "808080", lightGray: "c0c0c0", black: "000000", white: "ffffff",
};
