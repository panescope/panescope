// One TIFF page to RGBA with UTIF (utif2), after scanTiff has bounded the file. UTIF inflates a
// deflate strip whole with pako; here that strip is inflated into at most its own size instead
// (inflateCapped) and handed back to UTIF as uncompressed bytes, so its after-steps (byte order,
// predictor) run unchanged. Fax strips go to decodeFax, and CMYK is converted here (UTIF's own
// conversion reads `window`, which a worker lacks). Runs in the TIFF worker.
import { Inflate } from "fflate";
import * as utif from "utif2";
import { decodeFax, releaseFax } from "./fax";
import { PictureError, type TiffPage } from "./rasterModel";

type Ifd = Record<string, unknown> & { data?: Uint8Array; width?: number; height?: number };
type Decompress = (img: Ifd, ifds: Ifd[], data: Uint8Array, off: number, len: number, cmpr: number, tgt: Uint8Array, toff: number, ...rest: unknown[]) => void;
type Internals = {
  _binLE: unknown;
  _binBE: unknown;
  _readIFD(bin: unknown, data: Uint8Array, offset: number, ifds: Ifd[], depth: number, prm: { parseMN: boolean; debug: boolean }): void;
  decode: { _decompress: Decompress };
  decodeImage(buf: ArrayBuffer, img: Ifd, ifds: Ifd[]): void;
  toRGBA8(img: Ifd): Uint8Array;
  JpegDecoder: { prototype: Jpeg };
};
type JpegOpts = { width: number; height: number; forceRGB: boolean; isSourcePDF: boolean };
type Jpeg = { parse(b: Uint8Array, o?: unknown): void; getData(o: JpegOpts): Uint8Array; adobe?: boolean };
// CommonJS: the object is the default export once bundled, the namespace itself elsewhere.
const U = ((utif as { default?: unknown }).default ?? utif) as Internals;

// A CMYK page's JPEG strips: UTIF asks its JPEG reader for RGB, and that reader inverts every
// four-part JPEG outside a PDF (right only for Adobe's inverted CMYK, with its APP14 marker). On
// such a page the reader gives CMYK instead, inverted only with that marker, so the strips keep
// four samples a pixel at the places UTIF puts them, and cmyk() converts the page.
let cmykPage = false;
const J = U.JpegDecoder.prototype;
const parse = J.parse;
const getData = J.getData;
J.parse = function (b, ...rest) {
  this.adobe = false;
  for (let i = 0; i + 8 < b.length && !this.adobe; i++)
    this.adobe = b[i] === 0xff && b[i + 1] === 0xee && String.fromCharCode(b[i + 4]!, b[i + 5]!, b[i + 6]!, b[i + 7]!, b[i + 8]!) === "Adobe";
  return parse.call(this, b, ...rest);
};
J.getData = function (o) {
  return getData.call(this, cmykPage ? { ...o, forceRGB: false, isSourcePDF: !this.adobe } : o);
};

/**
 * Inflate a zlib (or raw deflate) stream into at most `cap` bytes; stops as soon as the output
 * would pass it (a stream that unpacks to more is cut, never held whole). 4 KiB in per step, so
 * no step makes more than about 4 MiB.
 */
export function inflateCapped(src: Uint8Array, cap: number): Uint8Array {
  const out = new Uint8Array(cap);
  let n = 0;
  let full = false;
  const zlib = src.length >= 2 && (src[0]! & 0x0f) === 8 && ((src[0]! << 8) | src[1]!) % 31 === 0;
  const inf = new Inflate((chunk) => {
    const k = Math.min(chunk.length, cap - n);
    out.set(chunk.subarray(0, k), n);
    n += k;
    if (k < chunk.length) full = true;
  });
  const body = zlib ? src.subarray(2) : src;
  for (let i = 0; i < body.length && !full; i += 4096) {
    try {
      inf.push(body.subarray(i, i + 4096), i + 4096 >= body.length);
    } catch {
      break; // a broken stream keeps what it gave so far, as UTIF's own decoders do
    }
  }
  return out.subarray(0, n);
}

let stripCap = 0;
const plain = U.decode._decompress;
U.decode._decompress = function (img, ifds, data, off, len, cmpr, tgt, toff, ...rest) {
  if (cmpr === 2 || cmpr === 3 || cmpr === 4) {
    const [fo, w, h] = rest as number[];
    const t4 = (img.t292 as number[] | undefined)?.[0] ?? 0;
    return decodeFax(cmpr, data, off, len, tgt, toff, w!, h!, fo === 2, cmpr === 3 && (t4 & 1) === 1);
  }
  if (cmpr !== 8 && cmpr !== 32946) return plain.call(this, img, ifds, data, off, len, cmpr, tgt, toff, ...rest);
  const raw = inflateCapped(data.subarray(off, off + len), Math.max(0, Math.min(stripCap, tgt.length - toff)));
  return plain.call(this, img, ifds, raw, 0, raw.length, 1, tgt, toff, ...rest);
};

/** Decode one page found by scanTiff: RGBA, page.w × page.h. */
export function decodeTiffPage(buf: ArrayBuffer, page: TiffPage): Uint8Array {
  const data = new Uint8Array(buf);
  const list: Ifd[] = [];
  U._readIFD(data[0] === 0x49 ? U._binLE : U._binBE, data, page.offset, list, 0, { parseMN: false, debug: false });
  const ifd = list[0];
  if (!ifd) throw new PictureError({ why: "broken" });
  delete ifd.t271; // the camera maker steers UTIF to its raw-camera decoders
  stripCap = page.cap;
  const isCmyk = (ifd.t262 as number[] | undefined)?.[0] === 5;
  const cmp = (ifd.t259 as number[] | undefined)?.[0];
  // A JPEG gives four parts a pixel, so a fifth (alpha) would shift every pixel after the first.
  if (isCmyk && (cmp === 6 || cmp === 7) && (ifd.t277 as number[] | undefined)?.[0] !== 4) throw new PictureError({ why: "format" });
  cmykPage = isCmyk;
  try {
    U.decodeImage(buf, ifd, list);
  } finally {
    cmykPage = false;
    releaseFax(); // a wide fax page's rows are not held past it
  }
  if (!ifd.data || ifd.width !== page.w || ifd.height !== page.h) throw new PictureError({ why: "broken" });
  const rgba = isCmyk ? cmyk(ifd) : U.toRGBA8(ifd);
  if (rgba.length !== page.w * page.h * 4) throw new PictureError({ why: "broken" });
  return rgba;
}

/** 8-bit CMYK (a fifth sample is alpha) to RGBA, as UTIF converts it without a colour module. */
export function cmyk(ifd: Ifd): Uint8Array {
  const n = ifd.width! * ifd.height!;
  const spp = (ifd.t277 as number[] | undefined)?.[0] ?? 4;
  const d = ifd.data!;
  if (spp < 4 || ((ifd.t258 as number[] | undefined)?.[0] ?? 8) !== 8 || d.length < n * spp) throw new PictureError({ why: "format" });
  const out = new Uint8Array(n * 4);
  for (let i = 0; i < n; i++) {
    const s = i * spp;
    const k = (255 - d[s + 3]!) / 255;
    out[4 * i] = Math.round((255 - d[s]!) * k);
    out[4 * i + 1] = Math.round((255 - d[s + 1]!) * k);
    out[4 * i + 2] = Math.round((255 - d[s + 2]!) * k);
    out[4 * i + 3] = spp > 4 ? d[s + 4]! : 255;
  }
  return out;
}
