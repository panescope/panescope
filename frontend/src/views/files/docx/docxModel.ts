// The Word viewer's limits, the document the reader (read.ts, in the Word worker) sends to the
// page, and the page's side: the document checked again against the same limits and written
// into a page of its own, with its own CSP, for a frame with an empty sandbox. Everything the
// page writes is made here from fixed markup, escaped text, numbers it clamps and colours it
// checks; nothing of the file is written as markup. Drawing stays cheap by construction: every
// paragraph and table slice is small (the reader splits them), and the page is cut into pieces
// the browser lays out only when they come into view (content-visibility), ended by weight
// (text, cells, rows, columns) or by a count of blocks.

/** The largest .docx the viewer reads, and the most its zip may unpack to (all entries). */
export const DOCX_MAX = 20 * 1024 * 1024;
export const UNPACK_MAX = 200 * 1024 * 1024;
/** The XML parts read (document, styles, numbering, relationships) may unpack to this much in all… */
export const XML_MAX = 32 * 1024 * 1024;
/** …and the reader stops after this many tags of them (what is made so far is shown, with a notice). */
export const TAGS_MAX = 4_000_000;
/** The zip may hold this many entries (an ordinary document has a few dozen). */
export const ENTRIES_MAX = 2000;
/**
 * What the reader makes, at most: nodes (paragraphs, pieces of text, pictures, rows, cells),
 * text (weighed: see `weight`), table cells, tables inside tables, columns of a row. Past the
 * first two it stops and the page says only the first part is shown.
 */
export const NODES_MAX = 60_000;
export const TEXT_MAX = 2_000_000;
export const CELLS_MAX = 20_000;
export const TABLE_DEPTH = 3;
export const COLS_MAX = 63;
/** One paragraph weighs at most this much (a longer one goes on in the next), one top-level table row this much. */
export const PARA_MAX = 6_000;
export const ROW_MAX = 24_000;
/** A table goes on in a new slice after this many rows or this much weight; the page lays out pieces of this weight. */
export const SLICE_ROWS = 40;
export const CHUNK = 12_000;
/**
 * Columns: every table slice writes its columns again (a `<col>` each, about 1.3 KB of the frame's
 * memory), so all slices together write at most COLS_TOTAL columns (the reader stops there), and
 * each weighs COL_WEIGHT toward a piece. A piece also ends after PIECE_BLOCKS blocks, whatever
 * they weigh.
 */
export const COLS_TOTAL = 20_000;
export const COL_WEIGHT = 16;
export const PIECE_BLOCKS = 200;
/** Pictures: this many, this many bytes in all, this many pixels each and in all (what the browser decodes). */
export const PICTURE_COUNT_MAX = 200;
export const PICTURES_MAX = 8 * 1024 * 1024;
export const PIXELS_EACH = 16_000_000;
export const PIXELS_MAX = 64_000_000;
/** The largest answer the page reads from the worker: the pictures as base64, and the rest. */
export const ANSWER_BYTES = Math.ceil((PICTURES_MAX * 4) / 3) + 16 * 1024 * 1024;

/** The most characters of a link's address kept (it is shown on hover, and weighs with each piece of its text). */
export const LINK_MAX = 200;
/** A run's look; `a` is an outside link's address, shown on hover only. */
export type Fmt = { b?: 1; i?: 1; u?: 1; s?: 1; sz?: number; c?: string; hl?: string; va?: "sup" | "sub"; a?: string };
/** Text with a look (an index into `fmts`), a picture (an index into `imgs`, its size in px), a line break, a picture not shown. */
export type Inline = { t: string; f?: number } | { img: number; w: number; h: number } | { br: 1 } | { pic: 1 };
export type Para = { k: "p"; r: Inline[]; h?: number; al?: "c" | "r" | "j"; ind?: number; m?: string };
export type Cell = { b: Block[]; sp?: number; vm?: 1 };
export type Table = { k: "t"; cols: number[]; rows: Cell[][] };
/** A paragraph, a table (or a slice of one), a page break. */
export type Block = Para | Table | { k: "pb" };
/** `cut`: the reader stopped at a limit or left something out, so only part of the file is shown. */
export type Doc = { blocks: Block[]; fmts: Fmt[]; imgs: string[]; cut: boolean };
export type Answer = { ok: true; doc: Doc } | { ok: false; why: "unpacks-too-large" | "too-large" | "broken"; what?: string };

/** Why a document is not shown: it unpacks past a limit, it passes one of the page's limits, or it cannot be read. */
export class DocxError extends Error {
  constructor(
    readonly why: "unpacks-too-large" | "too-large" | "broken",
    message: string,
    /** For "too-large": which limit, in words for the "cannot show" state. */
    readonly what?: string,
  ) {
    super(message);
  }
}

const HEAVY = /[\p{M}​-‏‪-‮⁠-⁯]/gu;
const ASTRAL = /[\ud800-\udbff]/g;
const WIDE = /[֐-￿]/g;
const count = (s: string, re: RegExp) => s.length - s.replace(re, "").length;
/**
 * What a text costs the frame to read and lay out, roughly (measured in headless Chromium: the frame
 * reads a combining mark about three times slower than a Latin letter, whether shown or not): a
 * character 1, one outside Latin scripts 3, an emoji or other astral character 5 (each half 3,
 * plus 2), a combining mark 7 or 9, a direction or joining control 9.
 */
export function weight(s: string): number {
  if (!/[^\x00-˿]/.test(s)) return s.length; // Latin, below the combining marks
  return s.length + 2 * count(s, WIDE) + 2 * count(s, ASTRAL) + 6 * count(s, HEAVY);
}

// The page's side.

const esc = (s: string) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
const HEX = /^[0-9a-f]{6}$/i;
/** A picture the page may show: an inlined raster image, never a link. */
const DATA_IMAGE = /^data:image\/(png|jpeg|gif|webp);base64,[A-Za-z0-9+/]*={0,2}$/;
const int = (v: unknown, lo: number, hi: number, dflt: number) => (typeof v === "number" && Number.isFinite(v) ? Math.min(hi, Math.max(lo, Math.round(v))) : dflt);
const str = (v: unknown, max: number) => (typeof v === "string" ? v.slice(0, max) : "");

function style(f: Fmt | undefined): string {
  if (!f || typeof f !== "object") return "";
  const s: string[] = [];
  if (f.b) s.push("font-weight:700");
  if (f.i) s.push("font-style:italic");
  if (f.u || f.s) s.push(`text-decoration:${f.u ? "underline" : ""}${f.u && f.s ? " " : ""}${f.s ? "line-through" : ""}`);
  if (f.sz !== undefined) s.push(`font-size:${int(f.sz, 6, 72, 11)}pt`);
  if (typeof f.c === "string" && HEX.test(f.c)) s.push(`color:#${f.c}`);
  if (typeof f.hl === "string" && HEX.test(f.hl)) s.push(`background:#${f.hl}`);
  if (f.va === "sup" || f.va === "sub") s.push(`vertical-align:${f.va === "sup" ? "super" : "sub"};font-size:smaller`);
  return s.join(";");
}

/**
 * The document as the frame's body: sections at page breaks, each cut into pieces of about
 * CHUNK weight that the browser lays out only in view. Checks the document again against the
 * reader's limits (the worker is not trusted either) and throws "too-large" past them.
 */
export function renderDoc(doc: Doc): Page {
  let nodes = 0;
  let text = 0;
  let cells = 0;
  let columns = 0;
  const over =(what: string) => new DocxError("too-large", `the document passes the page's ${what} limit`);
  const spend = (n: number, w: number) => {
    nodes += n;
    text += w;
    if (nodes > NODES_MAX + 1000) throw over("node");
    if (text > TEXT_MAX + PARA_MAX) throw over("text");
  };
  const fmts = Array.isArray(doc.fmts) ? doc.fmts : [];
  const imgs = Array.isArray(doc.imgs) ? doc.imgs.slice(0, PICTURE_COUNT_MAX).map((u) => (typeof u === "string" && DATA_IMAGE.test(u) ? u : null)) : [];
  const used = new Set<number>();
  const css = fmts.slice(0, NODES_MAX).map(style);
  const titles = fmts.slice(0, NODES_MAX).map((f) => (f && typeof f.a === "string" ? f.a.slice(0, LINK_MAX) : ""));

  const inline = (x: Inline, out: string[]): number => {
    if (!x || typeof x !== "object") return 0;
    if ("t" in x) {
      const t = str(x.t, PARA_MAX * 2);
      const f = typeof x.f === "number" ? x.f : -1;
      const s = css[f] ?? "";
      const a = titles[f] ?? "";
      const w = weight(t) + a.length;
      spend(1, w);
      out.push(s || a ? `<span${s ? ` style="${s}"` : ""}${a ? ` class="lnk" title="${esc(a)}"` : ""}>${esc(t)}</span>` : esc(t));
      return w;
    }
    spend(1, 1);
    if ("br" in x) out.push("<br>");
    else if ("img" in x && typeof x.img === "number" && imgs[x.img]) {
      // Each picture is written once, in the head (a class with the picture as its background):
      // a picture used a thousand times costs the page one copy.
      const w = int(x.w, 1, 2000, 100);
      const h = int(x.h, 1, 2000, 100);
      used.add(x.img);
      out.push(`<span class="im i${x.img}" style="width:${w}px;aspect-ratio:${w}/${h}"></span>`);
      return 40 + Math.round((w * h) / 2000);
    } else out.push(`<span class="pic">picture not shown</span>`);
    return 1;
  };
  const block = (b: Block, out: string[], depth: number): number => {
    if (!b || typeof b !== "object") return 0;
    if (b.k === "p") {
      const tag = b.h ? `h${int(b.h, 1, 6, 1)}` : "p";
      const st = [b.al === "c" ? "text-align:center" : b.al === "r" ? "text-align:right" : b.al === "j" ? "text-align:justify" : "", b.ind ? `padding-left:${int(b.ind, 0, 400, 0)}px` : ""].filter(Boolean).join(";");
      out.push(`<${tag} class="p"${st ? ` style="${st}"` : ""}>`);
      let w = 0;
      if (b.m) out.push(`<span class="m">${esc(str(b.m, 32))}</span>`);
      for (const x of Array.isArray(b.r) ? b.r : []) w += inline(x, out);
      out.push(`</${tag}>`);
      spend(1, 0);
      return w + 10;
    }
    if (b.k === "t") {
      if (depth >= TABLE_DEPTH) throw over("table depth");
      const cols = (Array.isArray(b.cols) ? b.cols : []).slice(0, COLS_MAX).map((c) => int(c, 8, 2000, 100));
      if ((columns += cols.length) > COLS_TOTAL) throw over("column");
      const width = cols.reduce((a, c) => a + c, 0);
      out.push(`<div class="tw"><table class="tb"${width ? ` style="width:${width}px"` : ""}>`);
      if (cols.length) out.push(`<colgroup>${cols.map((c) => `<col style="width:${c}px">`).join("")}</colgroup>`);
      let w = 20 + cols.length * COL_WEIGHT;
      for (const row of Array.isArray(b.rows) ? b.rows : []) {
        out.push("<tr>");
        spend(1, 0);
        w += 2;
        for (const c of (Array.isArray(row) ? row : []).slice(0, COLS_MAX)) {
          if (++cells > CELLS_MAX) throw over("cell");
          spend(1, 0);
          const sp = int(c?.sp, 1, COLS_MAX, 1);
          out.push(`<td${sp > 1 ? ` colspan="${sp}"` : ""}${c?.vm ? ' class="vm"' : ""}>`);
          for (const x of Array.isArray(c?.b) ? c.b : []) w += block(x, out, depth + 1);
          out.push("</td>");
          w += 4;
        }
        out.push("</tr>");
      }
      out.push("</table></div>");
      return w;
    }
    return 0;
  };

  // Sections at page breaks; pieces of about CHUNK weight inside them.
  const out: string[] = [];
  let piece: string[] = [];
  let pieceWeight = 0;
  let pieceBlocks = 0;
  let open = false;
  const flush = () => {
    if (!piece.length) return;
    // A guess at the piece's height until it is laid out (then the browser keeps the real one).
    out.push(`<div class="ck" style="contain-intrinsic-size:auto ${Math.max(60, Math.round(pieceWeight / 4))}px">`, ...piece, "</div>");
    piece = [];
    pieceWeight = 0;
    pieceBlocks = 0;
  };
  const section = () => {
    flush();
    if (open) out.push("</section>");
    out.push('<section class="docx">');
    open = true;
  };
  section();
  for (const b of Array.isArray(doc.blocks) ? doc.blocks : []) {
    if (b && b.k === "pb") {
      spend(1, 0);
      section();
      continue;
    }
    pieceWeight += block(b, piece, 0);
    if (pieceWeight >= CHUNK || ++pieceBlocks >= PIECE_BLOCKS) flush();
  }
  flush();
  out.push("</section>");
  const pictures = [...used].map((i) => `.i${i}{background-image:url("${imgs[i]}")}`).join("");
  return { body: out.join(""), css: pictures };
}

/** The frame's body, and the rules that hold its pictures (each picture once, checked base64 only). */
export type Page = { body: string; css: string };

/** The frame's own CSP: inlined pictures and styles only, nothing fetched, nothing run. */
export const FRAME_CSP = "default-src 'none'; img-src data:; style-src 'unsafe-inline'";

/** The page for the frame: its CSP first, then the panel's few rules (the page's look, phone width) and the document. */
export function framePage({ body, css }: Page, dark: boolean): string {
  return (
    `<!doctype html><html><head><meta charset="utf-8">` +
    `<meta http-equiv="Content-Security-Policy" content="${FRAME_CSP}">` +
    `<meta http-equiv="x-dns-prefetch-control" content="off"><meta name="referrer" content="no-referrer">` +
    `<meta name="viewport" content="width=device-width, initial-scale=1">` +
    `<style>html,body{margin:0;padding:0}body{background:${dark ? "#1e293b" : "#e2e8f0"};padding:16px 8px}` +
    `section.docx{box-sizing:border-box;background:#fff;color:#111;max-width:816px;margin:0 auto 16px;padding:72px 96px;` +
    `box-shadow:0 1px 3px rgba(0,0,0,.25);font:11pt/1.4 Calibri,Carlito,"Segoe UI",Arial,sans-serif;overflow-wrap:anywhere}` +
    `.ck{content-visibility:auto}.p{margin:0 0 8px;white-space:pre-wrap;tab-size:4;min-height:1em}.m{display:inline-block;min-width:1.6em;padding-right:.4em}` +
    `h1.p{font-size:20pt}h2.p{font-size:16pt}h3.p{font-size:14pt}h4.p,h5.p,h6.p{font-size:12pt}h1.p,h2.p,h3.p{color:#1f3864}` +
    `.lnk{color:#0369a1;text-decoration:underline;cursor:help}` +
    `.im{display:inline-block;max-width:100%;vertical-align:bottom;background:center/contain no-repeat}` +
    `.pic{display:inline-block;padding:2px 6px;border:1px dashed #94a3b8;color:#64748b;font-size:9pt}` +
    `.tw{overflow-x:auto;margin:0 0 8px}table.tb{border-collapse:collapse;table-layout:fixed}` +
    `.tb td{border:1px solid #9ca3af;padding:3px 6px;vertical-align:top}.tb td.vm{border-top-color:transparent}.tb .p{margin:0}` +
    `@media (max-width:700px){body{padding:8px 4px}section.docx{padding:16px}}${css}</style></head><body>${body}</body></html>`
  );
}
