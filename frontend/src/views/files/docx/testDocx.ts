// Tests only: small invented .docx files, built with JSZip, and a way to make a zip's directory lie.
import JSZip from "jszip";

const W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture" xmlns:wp="http://schemas.openxmlformats.org/drawingml/2004/wordprocessingDrawing" xmlns:v="urn:schemas-microsoft-com:vml"';

/** A 1×1 PNG. */
export const PNG = Uint8Array.from(atob("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="), (c) => c.charCodeAt(0));

export const para = (text: string, rpr = "") => `<w:p><w:r>${rpr ? `<w:rPr>${rpr}</w:rPr>` : ""}<w:t xml:space="preserve">${text}</w:t></w:r></w:p>`;
export const picture = (rel: string, how: "embed" | "link" = "embed") =>
  `<w:p><w:r><w:drawing><wp:inline><wp:extent cx="952500" cy="952500"/><wp:docPr id="1" name="p"/><a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture"><pic:pic><pic:nvPicPr><pic:cNvPr id="1" name="p"/><pic:cNvPicPr/></pic:nvPicPr><pic:blipFill><a:blip r:${how}="${rel}"/></pic:blipFill><pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="952500" cy="952500"/></a:xfrm></pic:spPr></pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>`;

export type Rel = { id: string; type: string; target: string; external?: boolean };
const REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/";

/** A .docx with this body, these relationships of the document part, and these other parts. */
export async function makeDocx(body: string, rels: Rel[] = [], parts: Record<string, string | Uint8Array> = {}, extra = ""): Promise<Uint8Array> {
  const z = new JSZip();
  z.file(
    "[Content_Types].xml",
    `<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Default Extension="png" ContentType="image/png"/><Default Extension="html" ContentType="text/html"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>`,
  );
  z.file("_rels/.rels", `<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="${REL}officeDocument" Target="word/document.xml"/></Relationships>`);
  z.file(
    "word/_rels/document.xml.rels",
    `<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">${rels
      .map((r) => `<Relationship Id="${r.id}" Type="${REL}${r.type}" Target="${r.target}"${r.external ? ' TargetMode="External"' : ""}/>`)
      .join("")}</Relationships>`,
  );
  z.file("word/document.xml", `<?xml version="1.0" encoding="UTF-8"?><w:document ${W}${extra}><w:body>${body}<w:sectPr><w:pgSz w:w="12240" w:h="15840"/><w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440" w:header="720" w:footer="720"/></w:sectPr></w:body></w:document>`);
  for (const [name, data] of Object.entries(parts)) z.file(name, data);
  return z.generateAsync({ type: "uint8array", compression: "DEFLATE" });
}

export const NS = W;

/** Make the central directory (and the local header) of entry `name` claim `usize` unpacked bytes. */
export function claimSize(zip: Uint8Array, name: string, usize: number): Uint8Array {
  const b = zip.slice();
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
