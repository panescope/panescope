import { zlibSync } from "fflate";
import { decodeFax, faxBytesHeld, releaseFax } from "./fax";
import { checkJpeg, drawSize, heifPages, MAX_PAGES, orient, PictureError, scanTiff, type Fail } from "./rasterModel";
import { decodeTiffPage, inflateCapped } from "./tiffDecode";

const CMYK_JPEG =
  "SUkqAHgAAAD/2P/AABQIAAgAEARDEQBNEQBZEQBLEQD/2gAOBEMATQBZAEsAAD8A/Uiufr+f+vlOiiiiv//Z/9j/wAAUCAAIABAEQxEATREAWREASxEA/9oADgRDAE0AWQBLAAA/AP5/6/TCv0wr826KKKK//9kAEQAAAQMAAQAAABAAAAABAQMAAQAAABAAAAACAQMABAAAAEoBAAADAQMAAQAAAAcAAAAGAQMAAQAAAAUAAAAKAQMAAQAAAAEAAAARAQQAAgAAAFIBAAASAQMAAQAAAAEAAAAVAQMAAQAAAAQAAAAWAQMAAQAAAAgAAAAXAQMAAgAAADcAOAAcAQMAAQAAAAEAAAApAQMAAgAAAAAAAQA+AQUAAgAAAHwCAAA/AQUABgAAAIwCAABMAQMAAQAAAAEAAABbAQcAIQEAAFoBAAAAAAAACAAIAAgACAAIAAAAPwAAAP/Y/9sAQwACAQEBAQECAQEBAgICAgIEAwICAgIFBAQDBAYFBgYGBQYGBgcJCAYHCQcGBggLCAkKCgoKCgYICwwLCgwJCgoK/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/9kANxqgAAAAAAIrhwoAAAAgAIXrUQAAAIAAw/WoAAAAAALNzEwAAAAAAc3MTAAAAIAAzcxMAAAAAAKPwvUAAAAAEA==";

type Tag = [tag: number, type: number, values: number[]];
type Page = { w: number; h: number; data: Uint8Array; cmp?: number; tags?: Tag[]; drop?: number[] };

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
    for (const d of p.drop ?? []) all.delete(d);
    const tags = [...all.values()].sort((a, b) => a[0] - b[0]);
    const ifd = at;
    ifds.push(ifd);
    counts.push(tags.length);
    if (i) dv.setUint32(ifds[i - 1]! + 2 + counts[i - 1]! * 12, ifd, true);
    dv.setUint16(ifd, tags.length, true);
    let extra = ifd + 2 + tags.length * 12 + 4;
    tags.forEach(([tag, type, v], j) => {
      const e = ifd + 2 + j * 12;
      const size = type === 3 ? 2 : type === 7 ? 1 : 4;
      dv.setUint16(e, tag, true);
      dv.setUint16(e + 2, type, true);
      dv.setUint32(e + 4, v.length, true);
      let w = e + 8;
      if (v.length * size > 4) {
        dv.setUint32(e + 8, extra, true);
        w = extra;
        extra += v.length * size;
      }
      v.forEach((x, k) => (size === 1 ? dv.setUint8(w + k, x) : size === 2 ? dv.setUint16(w + 2 * k, x, true) : dv.setUint32(w + 4 * k, x, true)));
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
    expect(fails(() => checkJpeg(sof(2000, 0)))).toBe("broken"); // height from a DNL marker later: too large, but no size to name
    expect(fails(() => checkJpeg(sof(200, 0)))).toBe("ok");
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

// One 61 × 13 bilevel pattern written by libtiff (tiffcp) and Pillow in every CCITT variant.
const FAX: Record<string, string> = {
  rle: "SUkqAB4BAAAdD4+PjofHx8dD4+PjofHxAB8fHQ+Pj46Hx8fHQ+Pj46EANUOh8fHx0Pj4+Oh8fHx0PjoQNUPj46Hx8fHQ+Pj46Hx8fLg1x0Pj4+Oh8fHx0Pj4+Oh8uDXHx8dD4+PjofHx8dD4+PjofHx8dD4+OB8dD4+PjofHx8dD4+PjofHx8dD4+PjocB8fHx0Pj4+Oh8fHx0Pj4+Oh8fHx0Pj4NUPjofHx8dD4+PjofHx8dD4+PjofHx8dADVD4+PjofHx8dD4+PjofHx8dD4+PjofHQA1x8dD4+PjofHx8dD4+PjofHx8dD4+PjgdD4+PjofHx8dD4+PjofHx8dD4+PjofHAfHx0Pj4+Oh8fHx0Pj4+Oh8fHx0Pj4+AkAAAEDAAEAAAA9AAAAAQEDAAEAAAANAAAAAgEDAAEAAAABAAAAAwEDAAEAAAACAAAABgEDAAEAAAABAAAAEQEEAAEAAAAIAAAAFgEDAAEAAAANAAAAFwEEAAEAAAAWAQAAHAEDAAEAAAABAAAAAAAAAA==",
  g3: "SUkqACwBAAAAEdD4+PjofHx8dD4+PjofHxAAI+PjofHx8dD4+PjofHx8dCAATVDofHx8dD4+PjofHx8dD46EAAmqHx8dD4+PjofHx8dD4+PlwATXHQ+Pj46Hx8fHQ+Pj46Hy4AJrj4+Oh8fHx0Pj4+Oh8fHx0Pj4+Oh8fHABHx0Pj4+Oh8fHx0Pj4+Oh8fHx0Pj4+OhwAR8fHx0Pj4+Oh8fHx0Pj4+Oh8fHx0Pj4AJqh8dD4+PjofHx8dD4+PjofHx8dD4+PjoAE1Q+Pj46Hx8fHQ+Pj46Hx8fHQ+Pj46Hx0ACa4+Oh8fHx0Pj4+Oh8fHx0Pj4+Oh8fHxwAR0Pj4+Oh8fHx0Pj4+Oh8fHx0Pj4+Oh8cAEfHx0Pj4+Oh8fHx0Pj4+Oh8fHx0Pj4+ACgAAAQMAAQAAAD0AAAABAQMAAQAAAA0AAAADAQMAAQAAAAMAAAAGAQMAAQAAAAEAAAARAQQAAQAAAAgAAAASAQMAAQAAAAEAAAAWAQMAAQAAAA0AAAAXAQQAAQAAACQBAAAcAQMAAQAAAAEAAAAkAQQAAQAAAAAAAAAAAAAA",
  g3fill: "SUkqADIBAAAAAR0Pj4+Oh8fHx0Pj4+Oh8fEAAR8fHQ+Pj46Hx8fHQ+Pj46EAATVDofHx8dD4+PjofHx8dD46EAABNUPj46Hx8fHQ+Pj46Hx8fLgAATXHQ+Pj46Hx8fHQ+Pj46Hy4AAE1x8fHQ+Pj46Hx8fHQ+Pj46Hx8fHQ+PjgAAR8dD4+PjofHx8dD4+PjofHx8dD4+PjocAEfHx8dD4+PjofHx8dD4+PjofHx8dD4+AABNUPjofHx8dD4+PjofHx8dD4+PjofHx8dAAE1Q+Pj46Hx8fHQ+Pj46Hx8fHQ+Pj46Hx0AATXHx0Pj4+Oh8fHx0Pj4+Oh8fHx0Pj4+OAABHQ+Pj46Hx8fHQ+Pj46Hx8fHQ+Pj46HxwAR8fHQ+Pj46Hx8fHQ+Pj46Hx8fHQ+Pj4CgAAAQMAAQAAAD0AAAABAQMAAQAAAA0AAAADAQMAAQAAAAMAAAAGAQMAAQAAAAEAAAARAQQAAQAAAAgAAAASAQMAAQAAAAEAAAAWAQMAAQAAAA0AAAAXAQQAAQAAACoBAAAcAQMAAQAAAAEAAAAkAQQAAQAAAAQAAAAAAAAA",
  g32d: "SUkqAAQBAAAAGOh8fHx0Pj4+Oh8fHx0Pj4gAFYTC9hML2EwvYTI6gAzVDofHx8dD4+PjofHx8dD46EAAuwmF7CYXsJhewnABmuOh8fHx0Pj4+Oh8fHx0PlwAXYTC9hML2EwvZHyOiPkfI+R0R8EoAMfHQ+Pj46Hx8fHQ+Pj46Hx8fHQ+Pj46HABdhML2EwvYTC9hML2EwvYAM1Q+Oh8fHx0Pj4+Oh8fHx0Pj4+Oh8fHx0AC+wmF7CYXsJhewmF7CYXwAZrj46Hx8fHQ+Pj46Hx8fHQ+Pj46Hx8fHABP2EwvYTC9hML2EwvYTC8AGPj46Hx8fHQ+Pj46Hx8fHQ+Pj46Hx8fAKAAABAwABAAAAPQAAAAEBAwABAAAADQAAAAMBAwABAAAAAwAAAAYBAwABAAAAAQAAABEBBAABAAAACAAAABIBAwABAAAAAQAAABYBAwABAAAADQAAABcBBAABAAAA/AAAABwBAwABAAAAAQAAACQBBAABAAAAAQAAAAAAAAA=",
  g4: "SUkqAMoAAAAjoj5HyPkdEfI+R8joj5HyPkdEfI/sJhewmF7CYXsJkdUEF7CYXsJhewmF/2EwvYTC9hML2E9hewmF7CYXsJhf2EwvYTC9hML2R8joj5HyPkdEfBK2F7CYXsJhewmF7CYXsJhfYTC9hML2EwvYTC9hML2ggmF7CYXsJhewmF7CYXsJr9hML2EwvYTC9hML2Ewv2EwvYTC9hML2EwvYTC9hO/YTC9hML2EwvYTC9hML7CYXsJhewmF7CYXsJhewmACACAkAAAEDAAEAAAA9AAAAAQEDAAEAAAANAAAAAwEDAAEAAAAEAAAABgEDAAEAAAABAAAAEQEEAAEAAAAIAAAAEgEDAAEAAAABAAAAFgEDAAEAAAANAAAAFwEEAAEAAADCAAAAHAEDAAEAAAABAAAAAAAAAA==",
  g4lsb: "SUkqAMoAAADERXziE5+4iE984hMX8YlPfOIiPvE3ZOgNGXpDht6Qiasg6A0ZekOG3pCh/4YMvSFDb8jQG/KG3pChN2ToDRn6GzL0hgy9IUNv4hMX8YlPfOIiPkht6A0ZekOG3pChN2ToDRn6hgy9IUNvyNAbMvSGDL0FQYbekKE3ZOgNGXpDht6Q9Rsy9IYMvSFDb8jQGzL0GzL0hgy9IUNvyNAbMvSG3G/I0Bsy9IYMvSFDb8jQN2ToDRl6Q4bekKE3ZOgNGQABEAoAAAEDAAEAAAA9AAAAAQEDAAEAAAANAAAAAwEDAAEAAAAEAAAABgEDAAEAAAABAAAACgEDAAEAAAACAAAAEQEEAAEAAAAIAAAAEgEDAAEAAAABAAAAFgEDAAEAAAANAAAAFwEEAAEAAADCAAAAHAEDAAEAAAABAAAAAAAAAA==",
  g4strips: "SUkqAP4AAAAjoj5HyPkdEfI+R8joj5HyPkdEfI/sJhewmF7CYXsJkdUEF7CYXsJhewmF/2EwvYTC9hML2E4AIAImuR0R8j5HyOiPkfI+R0R8j5HyOiP+wmF7CYXsJheyPkdEfI+R8joj4JWwvYTC9hML2EwvYTC9hML7CYXsJhewmF7CYXsJhewAQAQmqI+R0R8j5HyOiPkfI+R0R8j5HyOiPkfI+R0R8j5H1+wmF7CYXsJhewmF7CYX7CYXsJhewmF7CYXsJhewnfsJhewmF7CYXsJhewmF4AIAICPkfI6I+R8j5HRHyPkfI6I+R8j5HRHyPkfI6I+R8KACACAJAAABAwABAAAAPQAAAAEBAwABAAAADQAAAAMBAwABAAAABAAAAAYBAwABAAAAAQAAABEBBAAEAAAAgAEAABIBAwABAAAAAQAAABYBAwABAAAABAAAABcBBAAEAAAAcAEAABwBAwABAAAAAQAAAAAAAAA5AAAASwAAAFAAAAAiAAAACAAAAEEAAACMAAAA3AAAAA==",
};
const faxBlack = (x: number, y: number) => (x * 7 + y * 13) % 11 < 4 || (x > 40 && y < 5);
const b64 = (t: string) => Uint8Array.from(atob(t), (c) => c.charCodeAt(0));

describe("fax pages", () => {
  it("decodes CCITT RLE, Group 3 (1-D, 2-D, fill bits), Group 4 (fill order 2, several strips) as libtiff wrote them", () => {
    for (const [name, text] of Object.entries(FAX)) {
      const b = b64(text);
      const [page] = scanTiff(b);
      const rgba = decodeTiffPage(b.buffer as ArrayBuffer, page!);
      const wrong: string[] = [];
      for (let y = 0; y < 13; y++) for (let x = 0; x < 61; x++) if ((rgba[4 * (y * 61 + x)] === 0) !== faxBlack(x, y)) wrong.push(`${x},${y}`);
      expect(wrong.slice(0, 5), name).toEqual([]);
    }
  });

  it("decodes a large page from zeros, ones or noise quickly, inside the strip's buffer", () => {
    const w = 7071;
    const bpl = Math.ceil(w / 8);
    let seed = 8;
    const noise = Uint8Array.from({ length: 200_000 }, () => (seed = (seed * 1103515245 + 12345) >>> 0) >>> 24);
    for (const src of [new Uint8Array(200_000), new Uint8Array(200_000).fill(0xff), noise]) {
      for (const [cmp, twoD] of [[2, false], [3, false], [3, true], [4, false]] as const) {
        const tgt = new Uint8Array(bpl * w + 1);
        const t = performance.now();
        decodeFax(cmp, src, 0, src.length, tgt, 1, w, w, false, twoD);
        expect(performance.now() - t, `${cmp} ${twoD}`).toBeLessThan(1500);
        expect(tgt[0]).toBe(0); // nothing before the strip
      }
    }
    const small = new Uint8Array(10);
    decodeFax(3, new Uint8Array(1000).fill(0xff), 0, 1000, small, 0, 16, 1000, false, false); // more rows than room
    expect(small.length).toBe(10);
  });

  it("holds no rows once a page is done, so a wide page's rows are not kept", () => {
    decodeFax(4, new Uint8Array(64), 0, 64, new Uint8Array(1 << 16), 0, 400_000, 1, false, false);
    expect(faxBytesHeld()).toBeGreaterThanOrEqual(8 * 400_000);
    releaseFax();
    expect(faxBytesHeld()).toBe(0);
    for (const text of Object.values(FAX)) {
      const b = b64(text);
      decodeTiffPage(b.buffer as ArrayBuffer, scanTiff(b)[0]!);
      expect(faxBytesHeld()).toBe(0);
    }
  });
});

describe("JPEG tables (tag 347)", () => {
  const sof = (w: number, h: number) => [0xff, 0xc0, 0, 17, 8, h >> 8, h & 255, w >> 8, w & 255, 3, 1, 0x11, 0, 2, 0x11, 0, 3, 0x11, 0];
  const strip = Uint8Array.of(0xff, 0xd8, 0xff, 0xda, 0, 12, 3, 1, 0, 2, 0, 3, 0, 0, 63, 0, 0, 0, 0xff, 0xd9);
  const page = (tables: number[], type = 7, n = 1) =>
    tiff([{ w: 64, h: 64, cmp: 7, data: strip, tags: [[258, 3, [8, 8, 8]], [262, 3, [6]], [277, 3, [3]], [278, 4, [Math.ceil(64 / n)]],
      [273, 4, Array(n).fill(8)], [279, 4, Array(n).fill(strip.length)], [347, type, tables]] }]);
  const head = [0xff, 0xd8, 0xff, 0xdb, 0, 3, 0];

  it("checks a frame header in the tables, across the seam, and against the page's size", () => {
    expect(fails(() => scanTiff(page([...head, 0xff, 0xd9])))).toBe("ok");
    expect(fails(() => scanTiff(page([...head, ...sof(64, 64), 0xff, 0xd9])))).toBe("ok");
    expect(fails(() => scanTiff(page([...head, ...sof(20000, 20000), 0xff, 0xd9])))).toBe("pixels");
    expect(fails(() => scanTiff(page([...head, ...sof(65, 64), 0xff, 0xd9])))).toBe("broken"); // past the page
    expect(fails(() => scanTiff(page([...head, ...sof(20000, 20000), 0xff, 0xd9], 7, 8)))).toBe("pixels"); // eight strips
    // The header's first bytes end the tables and the strip, after its SOI, gives the size.
    const cut = [...head, 0xff, 0xc0, 0, 17, 8, 0x4e, 0x20, 0xff, 0xd9, 0];
    const b = page(cut);
    const at = b.findIndex((_, i) => b[i] === 0xff && b[i + 1] === 0xd8 && b[i + 2] === 0xff && b[i + 3] === 0xda);
    b.set([0xff, 0xd8, 0x4e, 0x20, 3], at); // the strip now starts with "SOI, then width 20000, 3 parts"
    expect(fails(() => scanTiff(b))).toBe("pixels");
    expect(fails(() => checkJpeg(Uint8Array.of(0xff, 0xc0, 0, 17, 8, 0xff, 0xff, 0xff)))).toBe("pixels"); // bytes past the end read as 0
  });

  it("refuses tables of another type, twice, or too long", () => {
    expect(fails(() => scanTiff(page([...head, 0xff, 0xd9], 3)))).toBe("format");
    const twice = page([...head, 0xff, 0xd9], 7);
    const dv = new DataView(twice.buffer);
    const ifd = dv.getUint32(4, true);
    for (let i = 0; i < dv.getUint16(ifd, true); i++) if (dv.getUint16(ifd + 2 + 12 * i, true) === 279) dv.setUint16(ifd + 2 + 12 * i, 347, true);
    expect(fails(() => scanTiff(twice))).not.toBe("ok");
    expect(fails(() => scanTiff(page(Array(70_000).fill(0))))).toBe("format");
  });
});

describe("strips and counts as the decoder picks them", () => {
  // A whole JPEG declaring 20 000 × 20 000 pixels, in a 64 × 64 page.
  const big = Uint8Array.of(0xff, 0xd8, 0xff, 0xc0, 0, 17, 8, 0x4e, 0x20, 0x4e, 0x20, 3, 1, 0x11, 0, 2, 0x11, 0, 3, 0x11, 0, 0xff, 0xd9);
  const rgb: Tag[] = [[258, 3, [8, 8, 8]], [262, 3, [2]], [277, 3, [3]]];
  const jpeg = (cmp: number, tags: Tag[], drop: number[] = [], data = big) => tiff([{ w: 64, h: 64, cmp, data, tags: [...rgb, ...tags], drop }]);

  it("takes a strip's count from 325 when 279 is missing, and refuses a page with no counts", () => {
    for (const cmp of [6, 7]) {
      expect(fails(() => scanTiff(jpeg(cmp, [[325, 4, [big.length]]], [279])))).toBe("pixels");
      expect(fails(() => scanTiff(jpeg(cmp, [], [279])))).toBe("broken");
    }
    expect(fails(() => scanTiff(jpeg(7, [[324, 4, [8]]], [273])))).toBe("pixels"); // strip offsets from 324
    // One uncompressed strip: the decoder computes its count.
    const one = tiff([{ w: 2, h: 2, data: gray(2, 2), drop: [279] }]);
    expect(decodeTiffPage(one.buffer as ArrayBuffer, scanTiff(one)[0]!).filter((_, i) => i % 4 === 0)).toEqual(gray(2, 2));
  });

  it("refuses a page that names both strip and tile offsets, or both counts", () => {
    expect(fails(() => scanTiff(tiff([{ w: 2, h: 2, data: gray(2, 2), tags: [[324, 4, [8]]] }])))).toBe("format");
    expect(fails(() => scanTiff(tiff([{ w: 2, h: 2, data: gray(2, 2), tags: [[325, 4, [4]]] }])))).toBe("format");
    expect(fails(() => scanTiff(tiff([{ w: 2, h: 2, data: gray(2, 2), tags: [[50885, 3, [4]]] }])))).toBe("format"); // Canon sRAW
  });

  it("checks what the old-JPEG reader decodes when a strip does not start a JPEG", () => {
    // The strip is 8 zero bytes after the frame; 513 points at no JPEG, so the reader starts at byte 0.
    const data = Uint8Array.from([...big, 0, 0, 0, 0, 0, 0, 0, 0]);
    const at = 8 + big.length;
    expect(fails(() => scanTiff(jpeg(6, [[273, 4, [at]], [279, 4, [8]], [513, 4, [2]], [514, 4, [1]]], [], data)))).toBe("pixels");
    // 513 past the strip finds the JPEG: decoded from there to the strip's end.
    const lead = Uint8Array.from([0, 0, 0, 0, ...big]);
    expect(fails(() => scanTiff(jpeg(6, [[279, 4, [lead.length]], [513, 4, [4]], [514, 4, [1]]], [], lead)))).toBe("pixels");
    expect(fails(() => scanTiff(jpeg(6, [[279, 4, [8]]], [], new Uint8Array(8))))).toBe("ok");
  });
});

describe("CMYK and HEIC page counts", () => {
  it("draws a CMYK JPEG page in its colours, strip by strip", () => {
    // libtiff's JPEG of two 16 × 8 strips, CMYK of rgb(30, 90, 170) above rgb(200, 40, 40) (no Adobe marker).
    const b = Uint8Array.from(atob(CMYK_JPEG), (c) => c.charCodeAt(0));
    const px = decodeTiffPage(b.buffer as ArrayBuffer, scanTiff(b)[0]!);
    const at = (x: number, y: number) => [...px.subarray(4 * (16 * y + x), 4 * (16 * y + x) + 4)];
    for (const [p, want] of [[at(3, 2), [30, 90, 170]], [at(12, 13), [200, 40, 40]]] as const) {
      p.slice(0, 3).forEach((v, i) => expect(Math.abs(v - want[i]!)).toBeLessThan(6));
      expect(p[3]).toBe(255);
    }
  });

  it("converts CMYK without UTIF's colour module (a worker has no window)", () => {
    const b = tiff([{ w: 2, h: 1, data: Uint8Array.of(0, 0, 0, 0, 255, 0, 0, 128), tags: [[258, 3, [8, 8, 8, 8]], [262, 3, [5]], [277, 3, [4]]] }]);
    Object.defineProperty(window, "UDOC", { configurable: true, get: () => { throw new Error("window read"); } });
    try {
      expect([...decodeTiffPage(b.buffer as ArrayBuffer, scanTiff(b)[0]!)]).toEqual([255, 255, 255, 255, 0, 127, 127, 255]);
    } finally {
      delete (window as { UDOC?: unknown }).UDOC;
    }
  });

  it("counts the pages of a HEIC from its boxes", () => {
    const box = (t: string, ...p: number[][]) => {
      const body = p.flat();
      const n = 8 + body.length;
      return [n >>> 24, (n >> 16) & 255, (n >> 8) & 255, n & 255, ...[...t].map((c) => c.charCodeAt(0)), ...body];
    };
    const infe = (id: number, type: string, hidden: boolean) => box("infe", [2, 0, 0, hidden ? 1 : 0, id >> 8, id & 255, 0, 0, ...[...type].map((c) => c.charCodeAt(0)), 0]);
    const heif = (items: number[][]) => Uint8Array.from([...box("ftyp", [..."heic"].map((c) => c.charCodeAt(0))),
      ...box("meta", [0, 0, 0, 0], box("hdlr", Array(21).fill(0)), box("iinf", [0, 0, 0, 0, items.length >> 8, items.length & 255], ...items))]);
    const pics = Array.from({ length: 1001 }, (_, i) => infe(i + 1, "hvc1", false));
    expect(heifPages(heif(pics))).toBe(1001);
    expect(heifPages(heif([infe(1, "grid", false), infe(2, "hvc1", true), infe(3, "Exif", false)]))).toBe(1);
    expect(heifPages(new TextEncoder().encode("not a heif file"))).toBe(null);
  });
});
