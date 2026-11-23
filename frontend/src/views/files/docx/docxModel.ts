// The Word viewer's checks and its page, apart from the converter (convert.ts): the zip's
// directory is read and its sizes checked before anything is parsed, every entry is unpacked once
// with its output counted, and the converted document is cleaned to a short list of elements and
// attributes and written into a page of its own, with its own CSP, for a frame with an empty
// sandbox. Nothing here touches the panel's page.

/** The largest .docx the viewer reads, and the most its zip may unpack to (all entries). */
export const DOCX_MAX = 20 * 1024 * 1024;
export const UNPACK_MAX = 200 * 1024 * 1024;
/** Everything in the zip that could be read as XML, whatever its name, may unpack to this much… */
export const XML_MAX = 32 * 1024 * 1024;
/**
 * …and hold at most this many tags ("<"), about 250 pages of an ordinary document. Parsing is one
 * step the page cannot break up: the densest file under this limit pauses it about a quarter second.
 */
export const TAGS_MAX = 100_000;
/** The converter may make this many nodes, and the page may hold this many characters (text, styles, pictures). */
export const NODES_MAX = 80_000;
export const PAGE_MAX = 24 * 1024 * 1024; // about a quarter second for the frame to read
/** Pictures inlined into the page, each counted once: at most this many bytes before encoding, and this many pictures. */
export const PICTURES_MAX = 16 * 1024 * 1024;
export const PICTURE_COUNT_MAX = 500;
/** The zip may hold this many entries (an ordinary document has a few dozen). */
export const ENTRIES_MAX = 2000;

/** Why a document is not shown: it unpacks past a limit, its output would be too large, or it cannot be read. */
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
const broken = (m: string) => new DocxError("broken", m);

export type ZipEntry = { name: string; method: number; flags: number; csize: number; usize: number; offset: number };

const u16 = (b: Uint8Array, i: number) => b[i]! | (b[i + 1]! << 8);
const u32 = (b: Uint8Array, i: number) => (b[i]! | (b[i + 1]! << 8) | (b[i + 2]! << 16) | (b[i + 3]! << 24)) >>> 0;

/**
 * The zip's central directory, from its end record. Refused as broken: no end record, a directory
 * that does not end where the end record starts (the converter's zip reader would then shift every
 * offset and read other bytes than these checks did), ZIP64, encrypted entries, other methods.
 */
export function zipDirectory(b: Uint8Array): ZipEntry[] {
  let end = -1;
  for (let i = b.length - 22; i >= Math.max(0, b.length - 65557); i--)
    if (u32(b, i) === 0x06054b50) {
      end = i;
      break;
    }
  if (end < 0) throw broken("not a zip file");
  const count = u16(b, end + 10);
  const dirSize = u32(b, end + 12);
  const at = u32(b, end + 16);
  if (count === 0xffff || at === 0xffffffff || dirSize === 0xffffffff) throw broken("ZIP64 is not read");
  if (u16(b, end + 8) !== count || u16(b, end + 4) !== 0 || u16(b, end + 6) !== 0) throw broken("a split zip");
  if (at + dirSize !== end) throw broken("the zip directory is not where its end record says");
  if (count > ENTRIES_MAX) throw new DocxError("too-large", `the zip holds ${count} entries`, `more than ${ENTRIES_MAX.toLocaleString("en-US")} parts`);
  const out: ZipEntry[] = [];
  const names = new Set<string>();
  let p = at;
  for (let k = 0; k < count; k++) {
    if (p + 46 > end || u32(b, p) !== 0x02014b50) throw broken("a broken zip directory");
    const nameLen = u16(b, p + 28);
    const e: ZipEntry = {
      flags: u16(b, p + 8),
      method: u16(b, p + 10),
      csize: u32(b, p + 20),
      usize: u32(b, p + 24),
      offset: u32(b, p + 42),
      name: String.fromCharCode(...b.subarray(p + 46, p + 46 + nameLen)),
    };
    // One reading of every name: the converter's zip reader (JSZip) takes the name from the local
    // header, as UTF-8, or from a Unicode-path extra field; so names are plain ASCII, the same in
    // both headers (entryData), unique, and no entry carries that field.
    if (!/^[\x20-\x7e]+$/.test(e.name) || names.has(e.name)) throw broken("a zip entry name that can be read two ways");
    names.add(e.name);
    const extraEnd = p + 46 + nameLen + u16(b, p + 30);
    for (let x = p + 46 + nameLen; x + 4 <= extraEnd; x += 4 + u16(b, x + 2)) if (u16(b, x) === 0x7075) throw broken("a zip entry name that can be read two ways");
    if (e.csize === 0xffffffff || e.usize === 0xffffffff || e.offset === 0xffffffff) throw broken("ZIP64 is not read");
    if (e.flags & 1) throw broken("an encrypted zip");
    if (e.method !== 0 && e.method !== 8) throw broken(`zip method ${e.method} is not read`);
    out.push(e);
    p += 46 + nameLen + u16(b, p + 30) + u16(b, p + 32);
  }
  if (p !== end) throw broken("a broken zip directory");
  return out;
}

/** By name only, for the directory's early check; the unpacked check (checkEntry) goes by content. */
const isBinaryPart = (name: string) => /(^|\/)(media|embeddings|fonts)\//i.test(name) || /\.(png|jpe?g|gif|bmp|tiff?|emf|wmf|svg|webp|bin|odttf|ttf|otf)$/i.test(name);

/** Refuse a zip whose directory says it unpacks past the limits, before any unpacking. */
export function checkDirectory(entries: ZipEntry[], max = UNPACK_MAX, xmlMax = XML_MAX): void {
  let sum = 0;
  let xml = 0;
  for (const e of entries) {
    sum += e.usize;
    if (!isBinaryPart(e.name)) xml += e.usize;
  }
  if (sum > max) throw new DocxError("unpacks-too-large", `unpacks to ${sum} bytes`);
  if (xml > xmlMax) throw new DocxError("too-large", `its XML unpacks to ${xml} bytes`);
}

/** The entry's stored bytes (after its local header), checked to lie inside the file. */
function entryData(b: Uint8Array, e: ZipEntry): Uint8Array {
  if (e.offset + 30 > b.length || u32(b, e.offset) !== 0x04034b50) throw broken(`a broken zip entry ${e.name}`);
  const nameLen = u16(b, e.offset + 26);
  if (String.fromCharCode(...b.subarray(e.offset + 30, e.offset + 30 + nameLen)) !== e.name) throw broken("a zip entry name that can be read two ways");
  const start = e.offset + 30 + u16(b, e.offset + 26) + u16(b, e.offset + 28);
  const data = b.subarray(start, start + e.csize);
  if (data.length !== e.csize) throw broken(`a cut-off zip entry ${e.name}`);
  return data;
}

/** What the unpacked XML has cost so far, against XML_MAX bytes and the tag limit. */
export type XmlBudget = { bytes: number; tags: number; tagsMax: number };

/**
 * Unpack one entry only to count it: the stream is fed in steps of 4 KiB and stopped as soon as
 * its output passes the size the directory gives, so a lying entry is never unpacked whole. Every
 * entry whose content could be read as XML (it starts with "<", after a byte-order mark and
 * spaces), whatever its name, counts its bytes and tags against the budget, and stops past it: a
 * picture's or font's first byte is never "<", and XML that starts otherwise does not parse.
 */
export async function checkEntry(b: Uint8Array, e: ZipEntry, budget: XmlBudget = { bytes: 0, tags: 0, tagsMax: TAGS_MAX }): Promise<void> {
  const data = entryData(b, e);
  const wrong = () => broken(`zip entry ${e.name} is not the size its directory says`);
  let kind: "unknown" | "xml" | "binary" = "unknown";
  let bom = 0; // bytes of a byte-order mark seen
  const take = (c: Uint8Array) => {
    for (let i = 0; kind === "unknown" && i < c.length; i++) {
      const x = c[i]!;
      if (bom < 3 && x === [0xef, 0xbb, 0xbf][bom]) bom++;
      else if (x === 60) kind = "xml";
      else if (x !== 32 && x !== 9 && x !== 10 && x !== 13) kind = "binary";
    }
    if (kind === "binary") return;
    budget.bytes += c.length;
    for (let k = c.indexOf(60); k !== -1; k = c.indexOf(60, k + 1)) budget.tags++;
    if (budget.bytes > XML_MAX) throw new DocxError("too-large", `its XML unpacks past ${XML_MAX} bytes`);
    if (budget.tags > budget.tagsMax) throw new DocxError("too-large", `its XML holds more than ${budget.tagsMax} tags`);
  };
  if (e.method === 0) {
    if (data.length !== e.usize) throw wrong();
    return take(data);
  }
  const STEP = 4096;
  let i = 0;
  const input = new ReadableStream<Uint8Array>(
    {
      pull(c) {
        if (i >= data.length) return c.close();
        c.enqueue(data.slice(i, i + STEP));
        i += STEP;
      },
    },
    { highWaterMark: 0 },
  );
  const reader = input.pipeThrough(new DecompressionStream("deflate-raw") as unknown as ReadableWritablePair<Uint8Array, Uint8Array>).getReader();
  let n = 0;
  try {
    for (;;) {
      const r = await reader.read();
      if (r.done) break;
      n += r.value.length;
      if (n > e.usize) throw wrong();
      take(r.value);
    }
  } catch (err) {
    void reader.cancel().catch(() => undefined);
    if (err instanceof DocxError) throw err;
    throw broken(`a broken zip entry ${e.name}`);
  }
  if (n !== e.usize) throw wrong();
}

/**
 * The whole check before the converter sees the file: the directory, its sizes and names, every
 * entry's real size, and the bytes and tags of everything that could be read as XML (what parsing
 * costs, however densely the bytes pack them).
 */
export async function checkZip(b: Uint8Array, tagsMax = TAGS_MAX): Promise<ZipEntry[]> {
  const entries = zipDirectory(b);
  checkDirectory(entries);
  const budget: XmlBudget = { bytes: 0, tags: 0, tagsMax };
  for (const e of entries) await checkEntry(b, e, budget);
  return entries;
}

// The page: only these elements and attributes are kept; any other element goes with its content.
const HTML_TAGS = new Set(
  "div section article header footer main p span a br wbr b i u s em strong small sub sup del ins mark ol ul li table thead tbody tfoot tr td th col colgroup caption h1 h2 h3 h4 h5 h6 img style".split(" "),
);
const SVG_TAGS = new Set(["svg", "g", "rect", "ellipse", "line", "image", "foreignobject"]);
const MATH_TAGS = new Set("math mi mn mo ms mtext mspace mrow mfrac msqrt mroot msub msup msubsup munder mover munderover mtable mtr mtd mstyle".split(" "));
const ATTRS = new Set(
  "class style colspan rowspan span width height title lang dir align valign x y x1 y1 x2 y2 cx cy rx ry fill stroke stroke-width transform viewbox preserveaspectratio".split(" "),
);
const NS_SVG = "http://www.w3.org/2000/svg";
const NS_MATH = "http://www.w3.org/1998/Math/MathML";
/** A picture the page may show: an inlined raster or vector image, never a link. */
const DATA_IMAGE = /^data:image\/[a-z0-9.+-]+;base64,[a-z0-9+/=\s]*$/i;

function allowed(el: Element): boolean {
  const tag = el.localName.toLowerCase();
  if (el.namespaceURI === NS_SVG) return SVG_TAGS.has(tag);
  if (el.namespaceURI === NS_MATH) return MATH_TAGS.has(tag);
  return HTML_TAGS.has(tag);
}

/**
 * Clean the converter's nodes in place and count them: elements outside the lists go with their
 * content, comments go, attributes outside the list go, a picture keeps only an inlined image,
 * a link keeps its text and shows its address on hover, and CSS text loses every "<" (it is
 * written raw into the page). Throws "too-large" past the page's limit.
 */
export function cleanNodes(nodes: Node[], max = PAGE_MAX): { html: string; chars: number } {
  let chars = 0;
  const count = (n: number) => {
    chars += n;
    if (chars > max) throw new DocxError("too-large", `the page passes ${max} characters`);
  };
  const clean = (n: Node): boolean => {
    if (n.nodeType === 3) {
      count((n as Text).data.length);
      return true;
    }
    if (n.nodeType !== 1) return false;
    const el = n as Element;
    if (!allowed(el)) return false;
    const tag = el.localName.toLowerCase();
    let src: string | null = null;
    if (tag === "img") src = el.getAttribute("src");
    if (tag === "image") src = el.getAttribute("href") ?? el.getAttributeNS("http://www.w3.org/1999/xlink", "href");
    const link = tag === "a" ? el.getAttribute("href") : null;
    for (const a of [...el.attributes]) {
      if (!ATTRS.has(a.name.toLowerCase()) || a.prefix) el.removeAttributeNode(a);
      else count(a.name.length + a.value.length + 4);
    }
    if (src != null && DATA_IMAGE.test(src)) {
      el.setAttribute(tag === "img" ? "src" : "href", src);
      count(src.length + 8);
    }
    if (link && /^(https?:|mailto:)/i.test(link.trim())) {
      el.setAttribute("title", link.trim().slice(0, 2000));
      el.setAttribute("class", (el.getAttribute("class") ?? "") + " docx-link");
    }
    if (tag === "style") {
      const css = (el.textContent ?? "").replace(/</g, "");
      count(css.length);
      el.textContent = css;
      return true;
    }
    for (const c of [...el.childNodes]) if (!clean(c)) el.removeChild(c);
    return true;
  };
  const parts: string[] = [];
  for (const n of nodes) {
    if (!clean(n)) continue;
    parts.push(n.nodeType === 1 ? (n as Element).outerHTML : escapeText((n as Text).data));
  }
  return { html: parts.join(""), chars };
}

const escapeText = (s: string) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/ /g, "&nbsp;");

/** The frame's own CSP: inlined pictures and styles only, nothing fetched, nothing run. */
export const FRAME_CSP = "default-src 'none'; img-src data:; style-src 'unsafe-inline'";

/** The page for the frame: its CSP first, then the panel's few rules (phone width, links) and the cleaned document. */
export function framePage(body: string, dark: boolean): string {
  return (
    `<!doctype html><html><head><meta charset="utf-8">` +
    `<meta http-equiv="Content-Security-Policy" content="${FRAME_CSP}">` +
    `<meta http-equiv="x-dns-prefetch-control" content="off"><meta name="referrer" content="no-referrer">` +
    `<meta name="viewport" content="width=device-width, initial-scale=1">` +
    `<style>html,body{margin:0;padding:0}body{background:${dark ? "#1e293b" : "#e2e8f0"}}` +
    `.docx-wrapper{background:transparent!important;padding:24px!important}` +
    `.docx a.docx-link{color:#0369a1;text-decoration:underline;cursor:help}img{max-width:100%}` +
    `@media (max-width:700px){.docx-wrapper{padding:8px!important;align-items:stretch!important}` +
    `.docx-wrapper>section.docx{width:auto!important;min-height:0!important;padding:16px!important;margin-bottom:8px!important;overflow-x:auto}` +
    `.docx div{max-width:100%!important;height:auto!important}.docx img{height:auto!important}}</style></head><body>${body}</body></html>`
  );
}
