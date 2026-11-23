// The HEIC worker: libheif (WebAssembly) reads the file's structure, every image's size is checked
// against the limits, and only then is the asked image decoded. libheif turns and mirrors it itself.
import * as glue from "libheif-js/libheif-wasm/libheif.js";
import wasmUrl from "libheif-js/libheif-wasm/libheif.wasm?url";
import { heifPages, MAX_PAGES, MAX_PIXELS, PictureError } from "./rasterModel";
import { serve } from "./rasterWorker";

type Img = {
  get_width(): number;
  get_height(): number;
  is_primary(): boolean;
  display(out: { data: Uint8ClampedArray; width: number; height: number }, done: (r: unknown) => void): void;
};
type Lib = { HeifDecoder: new () => { decode(b: Uint8Array): Img[] } };
const factory = ((glue as { default?: unknown }).default ?? glue) as (m: object) => unknown;

// The wasm file is fetched here and handed over, so its MIME type on the server does not matter.
async function load(): Promise<Lib> {
  const r = await fetch(wasmUrl);
  if (!r.ok) throw new Error(`libheif.wasm: ${r.status}`);
  const wasmBinary = await r.arrayBuffer();
  return new Promise((ok, bad) => {
    const m = { wasmBinary, print: () => undefined, printErr: () => undefined, onAbort: bad, onRuntimeInitialized: () => ok(m as unknown as Lib) };
    factory(m);
  });
}

let images: Img[] = [];
serve({
  async open(bytes) {
    const lib = await load();
    images = new lib.HeifDecoder().decode(new Uint8Array(bytes));
    if (!images.length) {
      // libheif refuses a file of more than its own limit of items: name the many pages then.
      const n = heifPages(new Uint8Array(bytes));
      throw new PictureError(n !== null && n > MAX_PAGES ? { why: "pages", n } : { why: "broken" });
    }
    if (images.length > MAX_PAGES) throw new PictureError({ why: "pages", n: images.length });
    images.sort((a, b) => Number(b.is_primary()) - Number(a.is_primary()));
    for (const im of images) {
      const w = im.get_width();
      const h = im.get_height();
      if (!(w >= 1 && h >= 1)) throw new PictureError({ why: "broken" });
      if (w * h > MAX_PIXELS) throw new PictureError({ why: "pixels", w, h });
    }
    return images.length;
  },
  async page(i) {
    const im = images[i];
    if (!im) throw new Error("no such page");
    const w = im.get_width();
    const h = im.get_height();
    const data = new Uint8ClampedArray(w * h * 4);
    const r = await new Promise((done) => im.display({ data, width: w, height: h }, done));
    if (!r) throw new PictureError({ why: "broken" });
    return { rgba: data, w, h };
  },
});
