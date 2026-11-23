// Tests only: small invented .docx files, built with fflate, and a way to make a zip's directory lie.
import { strToU8, zipSync, type Zippable } from "fflate";

const W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture" xmlns:wp="http://schemas.openxmlformats.org/drawingml/2004/wordprocessingDrawing" xmlns:v="urn:schemas-microsoft-com:vml" xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"';
export const NS = W;

/** A 1×1 PNG. */
export const PNG = Uint8Array.from(atob("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="), (c) => c.charCodeAt(0));
/** A PNG header that claims this size (the browser would decode w × h pixels). */
export function pngOf(w: number, h: number): Uint8Array {
  const b = PNG.slice();
  new DataView(b.buffer).setUint32(16, w);
  new DataView(b.buffer).setUint32(20, h);
  return b;
}

/** An animated PNG header of this size that says it has `frames` frames (an acTL chunk before the image data). */
export function apngOf(w: number, h: number, frames: number): Uint8Array {
  const b = pngOf(w, h);
  const actl = new Uint8Array(20);
  const dv = new DataView(actl.buffer);
  dv.setUint32(0, 8);
  actl.set([0x61, 0x63, 0x54, 0x4c], 4); // "acTL"
  dv.setUint32(8, frames);
  return Uint8Array.from([...b.slice(0, 33), ...actl, ...b.slice(33)]); // after IHDR (8 + 25 bytes)
}

/** A PNG of this size whose chunks after IHDR are these, then IEND (the reader does not check CRCs). */
export function pngChunks(w: number, h: number, chunks: [string, Uint8Array][]): Uint8Array {
  const out: number[] = [...pngOf(w, h).slice(0, 33)]; // the signature and IHDR
  for (const [type, data] of [...chunks, ["IEND", new Uint8Array(0)] as [string, Uint8Array]]) {
    out.push(...u32(data.length).slice(0, 4), ...[...type].map((c) => c.charCodeAt(0)), ...data, 0, 0, 0, 0);
  }
  return Uint8Array.from(out);
}
/** A big-endian number in the first four of eight bytes (an acTL's frame count, then its play count). */
export function u32(v: number): Uint8Array {
  const b = new Uint8Array(8);
  new DataView(b.buffer).setUint32(0, v);
  return b;
}

export const para =(text: string, rpr = "", ppr = "") => `<w:p>${ppr ? `<w:pPr>${ppr}</w:pPr>` : ""}<w:r>${rpr ? `<w:rPr>${rpr}</w:rPr>` : ""}<w:t xml:space="preserve">${text}</w:t></w:r></w:p>`;
export const picture = (rel: string, how: "embed" | "link" = "embed") =>
  `<w:p><w:r><w:drawing><wp:inline><wp:extent cx="952500" cy="952500"/><wp:docPr id="1" name="p"/><a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture"><pic:pic><pic:nvPicPr><pic:cNvPr id="1" name="p"/><pic:cNvPicPr/></pic:nvPicPr><pic:blipFill><a:blip r:${how}="${rel}"/></pic:blipFill><pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="952500" cy="952500"/></a:xfrm></pic:spPr></pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>`;
export const table = (rows: string[][], grid = "") => `<w:tbl>${grid ? `<w:tblGrid>${grid}</w:tblGrid>` : ""}${rows.map((r) => `<w:tr>${r.map((c) => `<w:tc>${c.startsWith("<") ? c : para(c)}</w:tc>`).join("")}</w:tr>`).join("")}</w:tbl>`;

export type Rel = { id: string; type: string; target: string; external?: boolean };
const REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/";
export const relsXml = (rels: Rel[]) =>
  `<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">${rels
    .map((r) => `<Relationship Id="${r.id}" Type="${REL}${r.type}" Target="${r.target}"${r.external ? ' TargetMode="External"' : ""}/>`)
    .join("")}</Relationships>`;
export const docXml = (body: string, extra = "") =>
  `<?xml version="1.0" encoding="UTF-8"?><w:document ${W}${extra}><w:body>${body}<w:sectPr><w:pgSz w:w="12240" w:h="15840"/></w:sectPr></w:body></w:document>`;

/** A zip of these parts, deflated unless `stored`. */
export function zip(parts: Record<string, string | Uint8Array>, stored = false): Uint8Array {
  const z: Zippable = {};
  for (const [k, v] of Object.entries(parts)) z[k] = [typeof v === "string" ? strToU8(v) : v, { level: stored ? 0 : 6 }];
  return zipSync(z);
}

/** A .docx with this body, these relationships of the document part, and these other parts. */
export function makeDocx(body: string, rels: Rel[] = [], parts: Record<string, string | Uint8Array> = {}, stored = false): Uint8Array {
  return zip(
    {
      "[Content_Types].xml": `<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/></Types>`,
      "_rels/.rels": `<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId0" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/><Relationship Id="rId1" Type="${REL}officeDocument" Target="word/document.xml"/></Relationships>`,
      "word/_rels/document.xml.rels": relsXml(rels),
      "word/document.xml": docXml(body),
      ...parts,
    },
    stored,
  );
}

/** Make the central directory (and the local header) of entry `name` claim `usize` unpacked bytes. */
export function claimSize(z: Uint8Array, name: string, usize: number): Uint8Array {
  const b = z.slice();
  const dv = new DataView(b.buffer);
  const enc = new TextEncoder().encode(name);
  for (let p = 0; p + 46 < b.length; p++) {
    const sig = dv.getUint32(p, true);
    const head = sig === 0x02014b50 ? 46 : sig === 0x04034b50 ? 30 : 0;
    if (!head) continue;
    const nameLen = dv.getUint16(p + (head === 46 ? 28 : 26), true);
    if (nameLen !== enc.length || !enc.every((c, i) => b[p + head + i] === c)) continue;
    dv.setUint32(p + (head === 46 ? 24 : 22), usize, true);
  }
  return b;
}
