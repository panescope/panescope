// TIFF and HEIC, which no browser draws: the limits, and the checks that run before anything is
// allocated. A file is untrusted: every count, size and offset it declares is bounded here first,
// so a small file cannot make the decoder allocate gigabytes or loop for ever. Pure (tests run it);
// the page's side imports it too, so no decoder code lives here.

/** The largest TIFF or HEIC the viewer reads. */
export const PICTURE_MAX = 50 * 1024 * 1024;
/** Pixels of one decoded page (50 megapixels: a 48 MP phone photo fits). */
export const MAX_PIXELS = 50_000_000;
/** Bytes of one page's decoded samples before conversion to RGBA. */
export const MAX_RAW = 256 * 1024 * 1024;
export const MAX_PAGES = 1000;
/** Values of all TIFF tags together (offset tables of tiled pages are the big ones). */
export const MAX_VALUES = 4_000_000;
/** A TIFF's JPEG tables (tag 347); real ones are a few kilobytes. */
export const TABLES_MAX = 64 * 1024;
/** The canvas is at most this large: a larger page is drawn scaled down. */
export const DRAW_PIXELS = 4096 * 4096;
export const DRAW_SIDE = 8192;
/** A page that takes longer to decode is stopped (the worker is ended). */
export const DECODE_MS = 30_000;

export type Fail =
  | { why: "broken" }
  | { why: "format" } // a valid file in a variant the decoder does not read
  | { why: "pixels"; w: number; h: number }
  | { why: "pages"; n: number }
  | { why: "slow" };

export class PictureError extends Error {
  constructor(readonly fail: Fail) {
    super(fail.why);
  }
}
const broken = (): never => {
  throw new PictureError({ why: "broken" });
};

/** The page's size when drawn: within DRAW_PIXELS and DRAW_SIDE, aspect kept, at least 1 px. */
export function drawSize(w: number, h: number): { w: number; h: number } {
  const s = Math.min(1, DRAW_SIDE / w, DRAW_SIDE / h, Math.sqrt(DRAW_PIXELS / (w * h)));
  return { w: Math.max(1, Math.floor(w * s)), h: Math.max(1, Math.floor(h * s)) };
}

/**
 * TIFF orientation (tag 274, 1–8): the drawn size and the canvas transform that puts a w × h
 * image upright. 1 and unknown values draw as stored.
 */
export function orient(o: number, w: number, h: number): { w: number; h: number; m: [number, number, number, number, number, number] } {
  switch (o) {
    case 2: return { w, h, m: [-1, 0, 0, 1, w, 0] };
    case 3: return { w, h, m: [-1, 0, 0, -1, w, h] };
    case 4: return { w, h, m: [1, 0, 0, -1, 0, h] };
    case 5: return { w: h, h: w, m: [0, 1, 1, 0, 0, 0] };
    case 6: return { w: h, h: w, m: [0, 1, -1, 0, h, 0] };
    case 7: return { w: h, h: w, m: [0, -1, -1, 0, h, w] };
    case 8: return { w: h, h: w, m: [0, -1, 1, 0, 0, w] };
    default: return { w, h, m: [1, 0, 0, 1, 0, 0] };
  }
}

// TIFF value sizes by type (1–13; 13 is IFD, a 4-byte offset).
const TYPE_SIZE = [0, 1, 1, 2, 4, 8, 1, 1, 2, 4, 8, 4, 8, 4];
const COMPRESSIONS = new Set([1, 2, 3, 4, 5, 6, 7, 8, 32946, 32773]);
const PHOTOMETRIC = new Set([0, 1, 2, 3, 4, 5, 6, 8, 32844, 32845]);
const SUB_IFD = new Set([330, 34665, 34853, 61440]);
// Size, layout, compression and colour tags of a page.
const KEY_TAGS = new Set([254, 256, 257, 258, 259, 262, 273, 274, 277, 278, 279, 284, 317, 322, 323, 324, 325, 513, 514]);

export type TiffPage = { offset: number; w: number; h: number; orientation: number; cap: number };
type Tags = Map<number, number[]>;

/**
 * Walk a TIFF's directories and check them against the limits before any pixel is decoded: the
 * byte order and magic, every directory and value inside the file, no directory read twice
 * (a loop), sub-directories at most 4 deep, at most MAX_PAGES pages and MAX_VALUES values, each
 * page within MAX_PIXELS and MAX_RAW, its strips or tiles inside the file, a compression and a
 * colour model the decoder reads, and a JPEG inside no larger than the limit.
 * Returns the pages (top-level directories that hold an image, reduced copies left out).
 */
export function scanTiff(b: Uint8Array): TiffPage[] {
  if (b.length < 8) broken();
  const le = b[0] === 0x49 && b[1] === 0x49;
  if (!le && !(b[0] === 0x4d && b[1] === 0x4d)) broken();
  const dv = new DataView(b.buffer, b.byteOffset, b.byteLength);
  const u16 = (o: number) => (o + 2 <= b.length ? dv.getUint16(o, le) : broken());
  const u32 = (o: number) => (o + 4 <= b.length ? dv.getUint32(o, le) : broken());
  if (u16(2) !== 42) throw new PictureError({ why: u16(2) === 43 ? "format" : "broken" }); // 43: BigTIFF
  const seen = new Set<number>();
  let values = 0;
  let entries = 0;

  const readIfd = (off: number, depth: number): Tags => {
    if (depth > 4 || seen.has(off) || off < 8) broken();
    seen.add(off);
    const n = u16(off);
    if (off + 2 + n * 12 + 4 > b.length) broken();
    entries += n; // overlapping directories cannot multiply the work
    if (entries > MAX_VALUES) broken();
    const tags: Tags = new Map();
    for (let i = 0; i < n; i++) {
      const e = off + 2 + i * 12;
      const tag = u16(e);
      const type = u16(e + 2);
      const count = u32(e + 4);
      const size = TYPE_SIZE[type];
      if (!size) continue; // the decoder skips unknown types too
      const at = count * size > 4 ? u32(e + 8) : e + 8;
      if (at + count * size > b.length) broken();
      // DNG private data; Canon sRAW (50885 makes the decoder's buffer three times the page).
      if (tag === 50740 || tag === 50885) throw new PictureError({ why: "format" });
      if (depth === 0 && tag === 347) {
        // JPEGTables: read as bytes only for these types; the decoder joins it to every strip.
        if ((type !== 1 && type !== 7) || tags.has(tag) || count > TABLES_MAX) throw new PictureError({ why: "format" });
        tags.set(tag, [at, count]);
        continue;
      }
      if (depth === 0 && KEY_TAGS.has(tag)) {
        // The decoder reads these whatever their type: only SHORT or LONG, once, is read alike here.
        if ((type !== 3 && type !== 4) || tags.has(tag)) throw new PictureError({ why: "format" });
      }
      if (type !== 1 && type !== 7) {
        values += count;
        if (values > MAX_VALUES) broken();
      }
      if (type === 3 || type === 4 || type === 13) {
        const v: number[] = [];
        for (let j = 0; j < Math.min(count, 4); j++) v.push(type === 3 ? u16(at + 2 * j) : u32(at + 4 * j));
        tags.set(tag, v);
        if (SUB_IFD.has(tag)) for (let j = 0; j < count; j++) readIfd(type === 3 ? u16(at + 2 * j) : u32(at + 4 * j), depth + 1);
      } else if (SUB_IFD.has(tag)) broken();
    }
    return tags;
  };

  // The offset and count tables (strips or tiles) of one page, read in full and checked, as the
  // decoder picks them: tiles from 324/325; strips from 273/279, else 324 or 325. A page that holds
  // both of a pair is refused (the decoder's old-JPEG reader prefers 324 even for strips). Counts
  // are needed, except for one uncompressed strip, whose count the decoder computes.
  const ranges = (off: number, tiled: boolean, cmp: number): [number, number][] => {
    const find = (t: number) => {
      const n = u16(off);
      for (let i = 0; i < n; i++) {
        const e = off + 2 + i * 12;
        if (u16(e) !== t) continue;
        const type = u16(e + 2);
        const count = u32(e + 4);
        if (type !== 3 && type !== 4) broken();
        const size = TYPE_SIZE[type]!;
        const at = count * size > 4 ? u32(e + 8) : e + 8;
        return Array.from({ length: count }, (_, j) => (type === 3 ? u16(at + 2 * j) : u32(at + 4 * j)));
      }
      return null;
    };
    const [o273, c279, o324, c325] = [find(273), find(279), find(324), find(325)];
    if ((o273 && o324) || (c279 && c325)) throw new PictureError({ why: "format" });
    const offs = tiled ? o324 : (o273 ?? o324);
    const cnts = tiled ? c325 : (c279 ?? c325);
    if (!offs || !offs.length) broken();
    if (!cnts && !(cmp === 1 && offs!.length === 1 && !tiled)) broken();
    if (cnts && cnts.length < offs!.length) broken();
    return offs!.map((o, i) => {
      const c = cnts ? cnts[i]! : 0;
      if (o + c > b.length) broken();
      return [o, c];
    });
  };

  const pages: (TiffPage & { reduced: boolean })[] = [];
  let next = u32(4);
  while (next) {
    const off = next;
    const t = readIfd(off, 0);
    next = u32(off + 2 + u16(off) * 12);
    const w = t.get(256)?.[0];
    const h = t.get(257)?.[0];
    if (w === undefined || h === undefined) continue;
    if (pages.length >= MAX_PAGES) throw new PictureError({ why: "pages", n: pages.length + 1 });
    if (!w || !h) broken();
    if (w * h > MAX_PIXELS) throw new PictureError({ why: "pixels", w, h });
    const cmp = t.get(259)?.[0] ?? 1;
    const pho = t.get(262)?.[0] ?? 2;
    if (!COMPRESSIONS.has(cmp) || !PHOTOMETRIC.has(pho)) throw new PictureError({ why: "format" });
    const spp = t.get(277)?.[0] ?? 1;
    const bps = t.get(258)?.[0] ?? 1;
    if (spp < 1 || spp > 16 || bps < 1 || bps > 64) throw new PictureError({ why: "format" });
    const bpl = Math.ceil((w * bps * spp) / 8);
    if (h * bpl > MAX_RAW) throw new PictureError({ why: "pixels", w, h });
    const tw = t.get(322)?.[0];
    const th = t.get(323)?.[0];
    let cap: number;
    let parts: [number, number][];
    if (tw !== undefined || th !== undefined) {
      if (!tw || !th || tw * th > MAX_PIXELS || Math.ceil((tw * th * bps * spp) / 8) > MAX_RAW) broken();
      cap = Math.ceil((tw! * th! * bps * spp) / 8);
      parts = ranges(off, true, cmp);
      if (parts.length > Math.ceil(w / tw!) * Math.ceil(h / th!) * spp) broken();
    } else {
      const rps = Math.min(t.get(278)?.[0] ?? h, h) || h;
      cap = bpl * rps;
      parts = ranges(off, false, cmp);
      if (parts.length > Math.ceil(h / rps) * spp) broken();
    }
    if (cmp === 6 || cmp === 7) {
      // A frame may declare at most the page (or one tile, which can reach past the page's edge).
      const most = Math.max(w * h, tw && th ? tw * th : 0);
      const tab = cmp === 7 ? t.get(347) : undefined;
      // As the decoder joins them: the tables up to their EOI (never their last byte), then each
      // strip without its SOI. The tables alone are scanned once, then only the seam and the strip.
      let pre: Uint8Array = new Uint8Array(0);
      if (tab) {
        const [ta, tn] = tab as [number, number];
        let k = 0;
        while (k < tn - 1 && !(b[ta + k] === 0xff && b[ta + k + 1] === 0xd9)) k++;
        pre = b.subarray(ta, ta + k);
      }
      const jif = t.get(513)?.[0];
      parts.forEach(([o, c], i) => {
        if (cmp === 6) {
          // The old-JPEG reader decodes from the strip, or (one strip that does not start a JPEG,
          // tag 513 set) from 513's value past it when a JPEG starts there, else from the file's start.
          let s = o;
          if (parts.length === 1 && !(b[o] === 0xff && b[o + 1] === 0xd8) && jif !== undefined)
            s = b[o + jif] === 0xff && b[o + jif + 1] === 0xd8 ? o + jif : 0;
          if (s <= o + c) checkJpeg(b.subarray(s, o + c), undefined, 0, most);
          return;
        }
        const s = b.subarray(o, o + c);
        checkJpeg(pre, tab && s[0] === 0xff && s[1] === 0xd8 ? s.subarray(2) : s, i ? Math.max(0, pre.length - 9) : 0, most);
      });
      if (jif !== undefined) checkJpeg(b.subarray(jif, Math.min(b.length, jif + (t.get(514)?.[0] ?? b.length))), undefined, 0, most);
    }
    pages.push({ offset: off, w, h, orientation: t.get(274)?.[0] ?? 1, cap, reduced: ((t.get(254)?.[0] ?? 0) & 1) === 1 });
  }
  const full = pages.filter((p) => !p.reduced);
  const out = (full.length ? full : pages).map(({ reduced: _, ...p }) => p);
  if (!out.length) broken();
  return out;
}

/**
 * A JPEG inside a TIFF, read as the bytes of `a` followed by `b` from `from` on (bytes past the end
 * read as 0, as the decoder reads them): every frame header (SOF) declares at most `most` pixels (a
 * height of 0, set later by a DNL marker, counts as the largest) and 4 components. Past MAX_PIXELS
 * the image is too large; past only `most` (the page) the file is broken.
 */
export function checkJpeg(a: Uint8Array, b: Uint8Array = new Uint8Array(0), from = 0, most = MAX_PIXELS): void {
  const n = a.length + b.length;
  const at = (i: number) => (i < a.length ? a[i]! : (b[i - a.length] ?? 0));
  for (let i = from; i + 1 < n; i++) {
    if (at(i) !== 0xff) continue;
    const m = at(i + 1);
    if (m < 0xc0 || m > 0xcf || m === 0xc4 || m === 0xc8 || m === 0xcc) continue;
    const h = (at(i + 5) << 8) | at(i + 6);
    const w = (at(i + 7) << 8) | at(i + 8);
    const px = w * (h || 65535);
    if (px > MAX_PIXELS) throw new PictureError(h ? { why: "pixels", w, h } : { why: "broken" }); // h 0: no size to name
    if (px > most || at(i + 9) > 4) broken();
  }
}

/**
 * The images a HEIC shows as pages (picture items that are not hidden: tiles, thumbnails and alpha
 * planes are hidden), counted from its boxes; null when they cannot be read. Only names a file the
 * decoder refused (it stops at its own item limit).
 */
export function heifPages(b: Uint8Array): number | null {
  const dv = new DataView(b.buffer, b.byteOffset, b.byteLength);
  const kind = (o: number) => String.fromCharCode(b[o]!, b[o + 1]!, b[o + 2]!, b[o + 3]!);
  // The boxes between s and e, as [type, start of content, end]; a box of size 0 or 1 (to the end,
  // 64-bit) or past its parent ends the list.
  const boxes = (s: number, e: number): [string, number, number][] => {
    const out: [string, number, number][] = [];
    while (s + 8 <= e) {
      const size = dv.getUint32(s);
      if (size < 8 || s + size > e) break;
      out.push([kind(s + 4), s + 8, s + size]);
      s += size;
    }
    return out;
  };
  const meta = boxes(0, b.length).find((x) => x[0] === "meta");
  const iinf = meta && boxes(meta[1] + 4, meta[2]).find((x) => x[0] === "iinf");
  if (!iinf || iinf[1] >= iinf[2]) return null;
  let n = 0;
  for (const [t, s, e] of boxes(iinf[1] + (b[iinf[1]] === 0 ? 6 : 8), iinf[2])) {
    const v = b[s]!;
    if (t !== "infe" || v < 2 || e - s < (v === 2 ? 12 : 14)) continue;
    const pic = ["hvc1", "av01", "grid", "iden", "iovl", "jpeg", "unci"].includes(kind(s + (v === 2 ? 8 : 10)));
    if (pic && !(b[s + 3]! & 1)) n++;
  }
  return n;
}
