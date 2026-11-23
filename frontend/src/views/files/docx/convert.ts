// .docx → the frame's page. The file's zip is checked first (docxModel.ts); docx-preview then
// builds the document in a document of its own (createHTMLDocument: no window, so nothing in it
// loads, runs or fetches), never in the panel's page; its pictures are read from the zip once each
// and inlined; then the nodes are cleaned and written into the frame's page. The converter's output
// is bounded as it is made: past NODES_MAX nodes or PAGE_MAX characters it stops.
import { parseAsync, renderDocument, type HElement } from "docx-preview";
import { checkZip, cleanNodes, DocxError, NODES_MAX, PAGE_MAX, PICTURE_COUNT_MAX, PICTURES_MAX, type ZipEntry } from "./docxModel";

const OPTIONS = {
  className: "docx",
  inWrapper: true,
  breakPages: true,
  ignoreLastRenderedPageBreak: true,
  ignoreFonts: true, // embedded fonts would be blob URLs the frame's CSP refuses anyway
  useBase64URL: true, // pictures as data: URLs, the only kind the frame shows
  renderAltChunks: false, // an embedded HTML or other document
  renderComments: false,
  renderChanges: false,
  experimental: false, // tab stops measured on the panel's page
  debug: false,
};

type Budget = { nodes: number; chars: number };

/** docx-preview's element factory (its "h" option), making nodes in `doc` and counting them. */
function elementFactory(doc: Document, budget: Budget) {
  const spend = (nodes: number, chars: number) => {
    budget.nodes += nodes;
    budget.chars += chars;
    if (budget.nodes > NODES_MAX || budget.chars > PAGE_MAX) throw new DocxError("too-large", "the document makes too many nodes");
  };
  const h = (elem: HElement | Node | string): Node => {
    if (typeof elem === "string") {
      spend(1, elem.length);
      return doc.createTextNode(elem);
    }
    if (elem instanceof Node) return elem;
    const { ns, tagName, className, style, children, ...props } = elem;
    spend(1, 0);
    if (tagName === "#fragment") {
      const f = doc.createDocumentFragment();
      for (const c of children ?? []) f.appendChild(h(c));
      return f;
    }
    if (tagName === "#comment") return doc.createComment("");
    const el = ns ? doc.createElementNS(ns, tagName) : doc.createElement(tagName);
    if (className) el.setAttribute("class", className);
    if (style) {
      if (typeof style === "string") {
        spend(0, style.length);
        el.setAttribute("style", style);
      } else Object.assign((el as HTMLElement).style, style);
    }
    for (const [k, v] of Object.entries(props)) {
      if (v === undefined) continue;
      if (typeof v === "string") spend(0, v.length);
      (el as unknown as Record<string, unknown>)[k] = v;
    }
    for (const c of children ?? []) el.appendChild(h(c));
    return el;
  };
  return h;
}

type Loader = (id: string, part?: unknown) => Promise<string | null>;
type WordDoc = {
  documentPart: unknown;
  numberingPart?: unknown;
  loadDocumentImage: Loader;
  loadNumberingImage: (id: string) => Promise<string | null>;
  getPathById: (part: unknown, id: string) => string | null;
};

/**
 * Read each picture once (the same picture used many times is one string), at most
 * PICTURE_COUNT_MAX of them and PICTURES_MAX bytes in all: the size the zip gives before reading,
 * and what was read after (a path the zip does not name as written is still counted).
 */
function guardPictures(wd: WordDoc, sizes: Map<string, number>, state: { over: boolean }): void {
  const seen = new Map<string, Promise<string | null>>();
  let bytes = 0;
  const over = () => {
    state.over = true;
    return null;
  };
  const once = (path: string | null, load: () => Promise<string | null>): Promise<string | null> => {
    if (!path || state.over) return Promise.resolve(null);
    const had = seen.get(path);
    if (had) return had;
    const known = sizes.get(path) ?? sizes.get(path.replace(/^\//, ""));
    bytes += known ?? 0;
    if (bytes > PICTURES_MAX || seen.size >= PICTURE_COUNT_MAX) return Promise.resolve(over());
    const p = load()
      .catch(() => null)
      .then((url) => {
        if (known == null) bytes += ((url?.length ?? 0) * 3) / 4;
        return bytes > PICTURES_MAX || state.over ? over() : url;
      });
    seen.set(path, p);
    return p;
  };
  const doc = wd.loadDocumentImage.bind(wd);
  const num = wd.loadNumberingImage.bind(wd);
  wd.loadDocumentImage = (id, part) => once(wd.getPathById(part ?? wd.documentPart, id), () => doc(id, part));
  wd.loadNumberingImage = (id) => once(wd.numberingPart ? wd.getPathById(wd.numberingPart, id) : null, () => num(id));
}

/** Let the page breathe between the converter's long steps (parse, build, clean), so no one step adds to another. */
const breathe = () => new Promise((r) => setTimeout(r, 0));

/** The cleaned document for the frame's page (framePage), or a DocxError saying why not. */
export async function convertDocx(bytes: ArrayBuffer): Promise<string> {
  const b = new Uint8Array(bytes);
  const entries: ZipEntry[] = await checkZip(b);
  const sizes = new Map(entries.map((e) => [e.name, e.usize]));
  const doc = document.implementation.createHTMLDocument("");
  const budget: Budget = { nodes: 0, chars: 0 };
  const h = elementFactory(doc, budget);
  let wd: WordDoc;
  try {
    wd = (await parseAsync(bytes, { ...OPTIONS, h })) as WordDoc;
  } catch (e) {
    throw e instanceof DocxError ? e : new DocxError("broken", `not a Word document: ${(e as Error)?.message ?? e}`);
  }
  const pictures = { over: false };
  guardPictures(wd, sizes, pictures);
  await breathe();
  let nodes: Node[];
  try {
    nodes = await renderDocument(wd, { ...OPTIONS, h });
  } catch (e) {
    throw e instanceof DocxError ? e : new DocxError("broken", `cannot convert: ${(e as Error)?.message ?? e}`);
  }
  await breathe();
  if (pictures.over) throw new DocxError("too-large", "its pictures pass the limit", `more than ${PICTURE_COUNT_MAX.toLocaleString("en-US")} pictures or ${PICTURES_MAX / 1048576} MiB of them`);
  return cleanNodes(nodes).html;
}
