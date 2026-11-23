// The worker side shared by the TIFF and HEIC workers: "open" takes the file's bytes and answers
// the page count, "page" decodes one page and answers an ImageBitmap at most DRAW_PIXELS large,
// upright. Any failure answers a Fail; the page ends the worker when an answer is late.
import { drawSize, orient, PictureError, type Fail } from "./rasterModel";

export type Decoded = { rgba: Uint8Array | Uint8ClampedArray; w: number; h: number; orientation?: number };
export type Decoder = { open(bytes: ArrayBuffer): number | Promise<number>; page(i: number): Decoded | Promise<Decoded> };
export type Drawn = { bitmap: ImageBitmap; w: number; h: number };

async function toBitmap({ rgba, w, h, orientation = 1 }: Decoded): Promise<Drawn> {
  const up = orient(orientation, w, h);
  const d = drawSize(up.w, up.h);
  const [sw, sh] = orientation >= 5 && orientation <= 8 ? [d.h, d.w] : [d.w, d.h]; // scaled, as stored
  const img = new ImageData(new Uint8ClampedArray(rgba.buffer, rgba.byteOffset, w * h * 4), w, h);
  let bitmap = await createImageBitmap(img, sw !== w || sh !== h ? { resizeWidth: sw, resizeHeight: sh, resizeQuality: "medium" } : {});
  if (orientation >= 2 && orientation <= 8) {
    const t = orient(orientation, sw, sh);
    const c = new OffscreenCanvas(t.w, t.h);
    const ctx = c.getContext("2d")!;
    ctx.setTransform(...t.m);
    ctx.drawImage(bitmap, 0, 0);
    bitmap.close();
    bitmap = c.transferToImageBitmap();
  }
  return { bitmap, w: up.w, h: up.h };
}

export function serve(d: Decoder): void {
  const fail = (e: unknown) => {
    const f: Fail = e instanceof PictureError ? e.fail : { why: "broken" };
    self.postMessage({ fail: f });
  };
  self.addEventListener("unhandledrejection", (e) => fail(e.reason)); // a decoder's own async step
  self.onmessage = async (e: MessageEvent) => {
    const m = e.data as { t: "open"; bytes: ArrayBuffer } | { t: "page"; i: number };
    try {
      if (m.t === "open") self.postMessage({ pages: await d.open(m.bytes) });
      else {
        const r = await toBitmap(await d.page(m.i));
        self.postMessage(r, { transfer: [r.bitmap] });
      }
    } catch (err) {
      fail(err);
    }
  };
}
