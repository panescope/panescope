// The TIFF worker: scanTiff bounds the file, then UTIF decodes the asked page.
import { scanTiff, type TiffPage } from "./rasterModel";
import { serve } from "./rasterWorker";
import { decodeTiffPage } from "./tiffDecode";

let buf: ArrayBuffer | null = null;
let pages: TiffPage[] = [];
serve({
  open(bytes) {
    pages = scanTiff(new Uint8Array(bytes));
    buf = bytes;
    return pages.length;
  },
  page(i) {
    const p = pages[i];
    if (!buf || !p) throw new Error("no such page");
    return { rgba: decodeTiffPage(buf, p), w: p.w, h: p.h, orientation: p.orientation };
  },
});
