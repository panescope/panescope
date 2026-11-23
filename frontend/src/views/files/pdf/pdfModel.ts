// Pure helpers of the PDF viewer. The server reads the PDF and draws each page as a picture
// (backend files/pdf.py: poppler in the sandbox); the page only lays out slots and shows pictures.
// Every page gets a slot of the first page's shape, so where a page sits is plain arithmetic for
// any page count, and the scroll area holds one band of pages at a time (browsers clip an element
// past about 17 to 33 million pixels).

/** The largest PDF the server reads (pdf.INPUT_MAX); a larger one gets the download. */
export const PDF_MAX = 200 * 1024 * 1024;
/** The picture sizes the server draws (the longer side in pixels; pdf.SIZES). */
export const SIZES = [400, 600, 800, 1000, 1200, 1600, 2000, 2400, 3200] as const;

export const GAP = 12; // px between pages
export const PAD = 8; // px around the pages
/** The tallest the scroll area is made. */
export const BAND_PX = 4_000_000;
/** The most pages that hold a picture at once. */
export const MAX_MOUNTED = 24;
/** The most picture requests in flight at once (the server draws two pages at a time). */
export const IN_FLIGHT = 2;

/** A slot's width in CSS pixels stays within these, and its height under MAX_SLOT_H. */
export const MIN_SLOT_W = 120;
export const MAX_SLOT_W = 4000;
export const MAX_SLOT_H = 8000;

export type PdfInfo = { pages: number; width: number; height: number };

/** The first page's shape (height / width) as slots use it: within 1:5 and 5:1, US Letter for nonsense. */
export function slotAspect(i: Pick<PdfInfo, "width" | "height">): number {
  const a = i.height / i.width;
  if (!Number.isFinite(a) || !(a > 0)) return 792 / 612;
  return Math.min(5, Math.max(0.2, a));
}

/** A slot width kept within its limits for a page shape `aspect`. */
export function clampWidth(w: number, aspect: number): number {
  const max = Math.max(MIN_SLOT_W, Math.min(MAX_SLOT_W, MAX_SLOT_H / aspect));
  return Number.isFinite(w) ? Math.round(Math.min(max, Math.max(MIN_SLOT_W, w))) : MIN_SLOT_W;
}

/** The slot width that fills a pane `paneWidth` px wide. */
export function fitWidth(paneWidth: number, aspect: number): number {
  return clampWidth(paneWidth - 2 * PAD, aspect);
}

const STEP = 1.25;
/** One zoom step in or out from width `w`. */
export function zoomStep(w: number, dir: 1 | -1, aspect: number): number {
  return clampWidth(dir > 0 ? w * STEP : w / STEP, aspect);
}

/** The zoom as a percentage of the page's own size (1 pt = 4/3 CSS px), for the toolbar. */
export function zoomPercent(w: number, pageWidthPt: number): number {
  const pt = Math.min(14_400, Math.max(72, Number.isFinite(pageWidthPt) ? pageWidthPt : 612));
  return Math.round((w / (pt * (4 / 3))) * 100);
}

/** The picture size to ask for: the next size up from the slot's longer side in device pixels. */
export function pictureSize(slotW: number, slotH: number, dpr: number): number {
  const want = Math.max(slotW, slotH) * (dpr > 0 && Number.isFinite(dpr) ? Math.min(dpr, 4) : 1);
  return SIZES.find((s) => s >= want) ?? SIZES[SIZES.length - 1]!;
}

/** The page a "go to page" input names, within 1..count, or null for anything else. */
export function parsePage(text: string, count: number): number | null {
  const t = text.trim();
  if (!/^\d{1,9}$/.test(t)) return null;
  const n = Number(t);
  return n >= 1 && n <= count ? n : null;
}

/**
 * Where pages sit: every page is `step` px (slot plus gap) below the one before it. A band is the
 * pages [start, end] laid out in the scroll area, at most `size` of them.
 */
export class Layout {
  readonly step: number;
  readonly size: number;
  constructor(
    readonly count: number,
    readonly slotH: number,
    gap = GAP,
    bandPx = BAND_PX,
  ) {
    this.step = Math.max(1, slotH + gap);
    this.size = Math.max(8, Math.floor(bandPx / this.step));
  }
  /** The last page of a band starting at `start`. */
  end(start: number): number {
    return Math.min(this.count, start + this.size - 1);
  }
  /** The band start that puts page p in the band's middle (the whole document when it fits). */
  bandAround(p: number): number {
    if (this.count <= this.size) return 1;
    const s = p - Math.floor(this.size / 2);
    return Math.min(Math.max(1, s), this.count - this.size + 1);
  }
  /** The band to use for page p: `start` while p is well inside it, else one around p. */
  keep(start: number, p: number): number {
    const e = this.end(start);
    if (p < start || p > e) return this.bandAround(p);
    const margin = Math.floor(this.size / 4);
    if ((start > 1 && p - start < margin) || (e < this.count && e - p < margin)) return this.bandAround(p);
    return start;
  }
  /** The band's height in px (no gap after its last page). */
  height(start: number): number {
    return (this.end(start) - start + 1) * this.step - (this.step - this.slotH);
  }
  /** The top of page n in a band starting at `start`. */
  top(start: number, n: number): number {
    return (n - start) * this.step;
  }
  /** The page at y px into a band starting at `start`. */
  at(start: number, y: number): number {
    return Math.min(this.end(start), Math.max(start, start + Math.floor(y / this.step)));
  }
  /**
   * The pages that hold a picture: those within half a view above and below the view [y, y + h),
   * at most `max`, the ones in view first.
   */
  window(start: number, y: number, h: number, max = MAX_MOUNTED): [number, number] {
    const lo = this.at(start, y - h / 2);
    const hi = this.at(start, y + h * 1.5);
    if (hi - lo + 1 <= max) return [lo, hi];
    const v0 = this.at(start, y);
    const v1 = this.at(start, y + h);
    if (v1 - v0 + 1 >= max) return [v0, v0 + max - 1];
    const first = Math.max(lo, v0 - Math.floor((max - (v1 - v0 + 1)) / 2));
    return [first, Math.min(hi, first + max - 1)];
  }
}

/**
 * The page the toolbar names for a view [y, y + h) of a band: the one at the view's middle, or, when
 * pages are shorter than the view, the one at its top (so a jump to a page names that page); the
 * first at the very top of the document, the last at its very end.
 */
export function currentPage(L: Layout, start: number, y: number, h: number, atTop: boolean, atEnd: boolean): number {
  if (start === 1 && atTop) return 1;
  if (L.end(start) === L.count && atEnd) return L.count;
  return L.at(start, y + Math.min(h / 2, L.step / 2));
}

/**
 * At most `max` jobs at once; the newest waiting job starts first (after a fast scroll, the pages in
 * view come before the ones scrolled past). A job whose signal is aborted before it starts never runs.
 */
export class Limiter {
  private running = 0;
  private waiting: { run: () => void; signal: AbortSignal }[] = [];
  constructor(readonly max = IN_FLIGHT) {}
  run<T>(job: () => Promise<T>, signal: AbortSignal): Promise<T> {
    return new Promise<T>((resolve, reject) => {
      const start = () => {
        this.running++;
        job()
          .then(resolve, reject)
          .finally(() => {
            this.running--;
            this.next();
          });
      };
      if (signal.aborted) return reject(new DOMException("aborted", "AbortError"));
      const entry = { run: start, signal };
      signal.addEventListener("abort", () => {
        const i = this.waiting.indexOf(entry);
        if (i >= 0) {
          this.waiting.splice(i, 1);
          reject(new DOMException("aborted", "AbortError"));
        }
      });
      this.waiting.push(entry);
      this.next();
    });
  }
  private next() {
    while (this.running < this.max && this.waiting.length) {
      const e = this.waiting.pop()!;
      if (!e.signal.aborted) e.run();
    }
  }
  get size(): { running: number; waiting: number } {
    return { running: this.running, waiting: this.waiting.length };
  }
}

export type PdfWhy = "missing" | "busy" | "slow" | "memory" | "broken" | "encrypted" | "too-large" | "kind" | "page" | "size";

/** Plain words for a document that cannot be shown (the page always offers the download). */
export function pdfFailText(why: PdfWhy, limit?: number): { title: string; text: string } {
  const then = " Download it to open it on your device.";
  switch (why) {
    case "encrypted":
      return { title: "Protected PDF", text: `This PDF is protected with a password, so the panel cannot show it.${then}` };
    case "slow":
      return { title: "Cannot show this PDF", text: `Reading it took too long, so the server stopped.${then}` };
    case "memory":
      return { title: "Cannot show this PDF", text: `Reading it needed more memory than the server allows.${then}` };
    case "busy":
      return { title: "Busy drawing pages", text: "The server is drawing other pages. Try again in a minute, or download this file." };
    case "too-large":
      return { title: "Too large to show", text: `PDFs over ${(limit ?? PDF_MAX) / 1048576} MiB open as downloads only.` };
    case "kind":
      return { title: "No preview for this file", text: `The panel shows files named .pdf as PDFs.${then}` };
    default:
      return { title: "Cannot show this PDF", text: `The server could not read it: the file may be broken, or not a PDF.${then}` };
  }
}

/** Short words for one page that could not be drawn (shown in its slot). */
export function pageFailText(why: PdfWhy): string {
  switch (why) {
    case "slow":
      return "This page took too long to draw.";
    case "memory":
      return "This page needs more memory to draw than the server allows.";
    case "busy":
      return "The server is busy; this page was not drawn.";
    case "missing":
      return "The server can no longer draw pages.";
    default:
      return "This page could not be drawn.";
  }
}
