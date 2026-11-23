import { zlibSync } from "fflate";
import { checkJpeg, drawSize, MAX_PAGES, orient, PictureError, scanTiff, type Fail } from "./rasterModel";
import { decodeTiffPage, inflateCapped } from "./tiffDecode";

type Tag = [tag: number, type: number, values: number[]];
type Page = { w: number; h: number; data: Uint8Array; cmp?: number; tags?: Tag[] };

/** A little-endian TIFF: the pixel blocks first, then one directory per page, chained. */
function tiff(pages: Page[], opt: { loop?: boolean; tamper?: (dv: DataView, ifds: number[]) => void } = {}): Uint8Array {
  const buf = new ArrayBuffer(1 << 20);
  const dv = new DataView(buf);
  const u8 = new Uint8Array(buf);
  dv.setUint16(0, 0x4949);
  dv.setUint16(2, 42, true);
  let at = 8;
  const offs = pages.map((p) => {
    u8.set(p.data, at);
    at += p.data.length;
    return at - p.data.length;
  });
  const ifds: number[] = [];
  const counts: number[] = [];
  pages.forEach((p, i) => {
    at += at & 1;
    const all = new Map<number, Tag>();
    for (const t of [
      [256, 4, [p.w]], [257, 4, [p.h]], [258, 3, [8]], [259, 3, [p.cmp ?? 1]], [262, 3, [1]],
      [273, 4, [offs[i]!]], [277, 3, [1]], [278, 4, [p.h]], [279, 4, [p.data.length]], ...(p.tags ?? []),
    ] as Tag[]) all.set(t[0], t); // a page's own tags replace the defaults
    const tags = [...all.values()].sort((a, b) => a[0] - b[0]);
    const ifd = at;
    ifds.push(ifd);
    counts.push(tags.length);
    if (i) dv.setUint32(ifds[i - 1]! + 2 + counts[i - 1]! * 12, ifd, true);
    dv.setUint16(ifd, tags.length, true);
    let extra = ifd + 2 + tags.length * 12 + 4;
    tags.forEach(([tag, type, v], j) => {
      const e = ifd + 2 + j * 12;
      const size = type === 3 ? 2 : 4;
      dv.setUint16(e, tag, true);
      dv.setUint16(e + 2, type, true);
      dv.setUint32(e + 4, v.length, true);
      let w = e + 8;
      if (v.length * size > 4) {
        dv.setUint32(e + 8, extra, true);
        w = extra;
        extra += v.length * size;
      }
      v.forEach((x, k) => (size === 2 ? dv.setUint16(w + 2 * k, x, true) : dv.setUint32(w + 4 * k, x, true)));
    });
    dv.setUint32(ifd + 2 + tags.length * 12, 0, true);
    at = extra;
  });
  dv.setUint32(4, ifds[0]!, true);
  if (opt.loop) dv.setUint32(ifds[0]! + 2 + counts[0]! * 12, ifds[0]!, true);
  opt.tamper?.(dv, ifds);
  return u8.slice(0, at);
}
const gray = (w: number, h: number) => Uint8Array.from({ length: w * h }, (_, i) => i % 251);
const fails = (f: () => unknown): Fail["why"] | "ok" => {
  try {
    f();
    return "ok";
  } catch (e) {
    expect(e).toBeInstanceOf(PictureError);
    return (e as PictureError).fail.why;
  }
};

describe("scanTiff and decodeTiffPage", () => {
  it("reads every page and decodes each to RGBA", () => {
    const b = tiff([{ w: 4, h: 3, data: gray(4, 3) }, { w: 2, h: 2, data: Uint8Array.of(0, 50, 100, 255) }]);
    const pages = scanTiff(b);
    expect(pages.map((p) => [p.w, p.h])).toEqual([[4, 3], [2, 2]]);
    const rgba = decodeTiffPage(b.buffer as ArrayBuffer, pages[1]!);
    expect([...rgba]).toEqual([0, 0, 0, 255, 50, 50, 50, 255, 100, 100, 100, 255, 255, 255, 255, 255]);
    expect(decodeTiffPage(b.buffer as ArrayBuffer, pages[0]!).length).toBe(4 * 3 * 4);
  });

  it("inflates a deflate strip, and cuts a strip that unpacks far past its size quickly", () => {
    const ok = tiff([{ w: 4, h: 3, cmp: 8, data: zlibSync(gray(4, 3)) }]);
    expect([...decodeTiffPage(ok.buffer as ArrayBuffer, scanTiff(ok)[0]!)].filter((_, i) => i % 4 === 0)).toEqual([...gray(4, 3)]);
    const bomb = tiff([{ w: 10, h: 10, cmp: 8, data: zlibSync(new Uint8Array(200 << 20)) }]); // 200 MiB of zeros in ~200 KB
    const t = performance.now();
    expect(decodeTiffPage(bomb.buffer as ArrayBuffer, scanTiff(bomb)[0]!).length).toBe(400);
    expect(performance.now() - t).toBeLessThan(500);
  });

  it("refuses huge dimensions, too many pages, loops and values outside the file before decoding", () => {
    expect(fails(() => scanTiff(tiff([{ w: 100_000, h: 100_000, data: gray(1, 1) }])))).toBe("pixels");
    // 49 M pixels, but 64-bit samples × 4 are over MAX_RAW
    expect(fails(() => scanTiff(tiff([{ w: 7000, h: 7000, data: gray(1, 1), tags: [[258, 3, [64]], [277, 3, [4]]] }])))).toBe("pixels");
    const twice = tiff([{ w: 2, h: 2, data: gray(2, 2) }], { tamper: (dv, [ifd]) => dv.setUint16(ifd! + 2 + 1 * 12, 256, true) }); // ImageLength → a second ImageWidth
    expect(fails(() => scanTiff(twice))).toBe("format");
    const many = Array.from({ length: MAX_PAGES + 1 }, () => ({ w: 1, h: 1, data: Uint8Array.of(7) }));
    expect(fails(() => scanTiff(tiff(many)))).toBe("pages");
    expect(scanTiff(tiff(many.slice(0, MAX_PAGES))).length).toBe(MAX_PAGES);
    expect(fails(() => scanTiff(tiff([{ w: 1, h: 1, data: Uint8Array.of(1) }], { loop: true })))).toBe("broken");
    const far = tiff([{ w: 1, h: 1, data: Uint8Array.of(1) }], { tamper: (dv, [ifd]) => dv.setUint32(ifd! + 2 + 5 * 12 + 4, 0x7fffffff, true) }); // StripOffsets count
    expect(fails(() => scanTiff(far))).toBe("broken");
    const strip = tiff([{ w: 1, h: 1, data: Uint8Array.of(1) }], { tamper: (dv, [ifd]) => dv.setUint32(ifd! + 2 + 5 * 12 + 8, 1 << 30, true) });
    expect(fails(() => scanTiff(strip))).toBe("broken");
    expect(fails(() => scanTiff(tiff([{ w: 4, h: 4, data: gray(4, 4), tags: [[322, 3, [60000]], [323, 3, [60000]]] }])))).toBe("broken");
  });

  it("names broken files, BigTIFF and compressions it does not read", () => {
    expect(fails(() => scanTiff(new Uint8Array(0)))).toBe("broken");
    expect(fails(() => scanTiff(new TextEncoder().encode("not a tiff at all")))).toBe("broken");
    expect(fails(() => scanTiff(Uint8Array.of(0x49, 0x49, 43, 0, 8, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)))).toBe("format");
    const b = tiff([{ w: 2, h: 2, data: gray(2, 2) }]);
    expect(fails(() => scanTiff(b.subarray(0, b.length - 20)))).toBe("broken");
    expect(fails(() => scanTiff(tiff([{ w: 2, h: 2, cmp: 34713, data: gray(2, 2) }])))).toBe("format"); // a camera's raw format
    const ascii = tiff([{ w: 2, h: 2, data: gray(2, 2) }], { tamper: (dv, [ifd]) => dv.setUint16(ifd! + 2 + 3 * 12 + 2, 2, true) });
    expect(fails(() => scanTiff(ascii))).toBe("format"); // Compression written as text
  });

  it("checks the frame size a JPEG inside declares", () => {
    const sof = (w: number, h: number) => Uint8Array.of(0xff, 0xd8, 0xff, 0xc0, 0, 17, 8, h >> 8, h & 255, w >> 8, w & 255, 3, 0, 0);
    expect(fails(() => checkJpeg(sof(640, 480)))).toBe("ok");
    expect(fails(() => checkJpeg(sof(65535, 65535)))).toBe("pixels");
    expect(fails(() => checkJpeg(sof(2000, 0)))).toBe("pixels"); // height from a DNL marker later
  });
});

describe("inflateCapped, drawSize, orient", () => {
  it("keeps at most the cap and reads zlib or raw deflate", () => {
    const z = zlibSync(gray(100, 100));
    expect(inflateCapped(z, 1 << 20)).toEqual(gray(100, 100));
    expect(inflateCapped(z, 50).length).toBe(50);
    expect(inflateCapped(z.subarray(0, 40), 1 << 20).length).toBeLessThan(10_000); // cut stream: what came
  });

  it("scales a page down to the canvas limits", () => {
    expect(drawSize(800, 600)).toEqual({ w: 800, h: 600 });
    const d = drawSize(8000, 6000);
    expect(d.w * d.h).toBeLessThanOrEqual(4096 * 4096);
    expect(drawSize(50_000, 10)).toEqual({ w: 8192, h: 1 });
  });

  it("puts a turned page upright", () => {
    expect(orient(1, 4, 2)).toEqual({ w: 4, h: 2, m: [1, 0, 0, 1, 0, 0] });
    expect(orient(6, 4, 2).w).toBe(2);
    expect(orient(99, 4, 2).m).toEqual([1, 0, 0, 1, 0, 0]);
  });
});
