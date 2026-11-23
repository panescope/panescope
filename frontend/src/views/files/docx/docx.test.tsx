import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { setTransport, transport, type Transport } from "../../../api/transport";
import { Shell, type ShellCtx } from "../../../shell";
import { cannotShowText } from "../filesModel";
import { VIEWERS } from "../viewers";
import DocxViewer from "./docx";
import { ANSWER_BYTES, CELLS_MAX, CHUNK, COL_WEIGHT, COLS_MAX, COLS_TOTAL, DOCX_MAX, DocxError, ENTRIES_MAX, FRAME_CSP, framePage, NODES_MAX, PARA_MAX, PICTURE_COUNT_MAX, PIECE_BLOCKS, renderDoc, ROW_MAX, TABLE_DEPTH, TEXT_MAX, UNPACK_MAX, weight, XML_MAX, type Doc, type Page, type Para, type Table } from "./docxModel";
import { FRAMES_MAX, imageInfo, readDocx } from "./read";
import { apngOf, claimSize, docXml, makeDocx, para, picture, PNG, pngChunks, pngOf, relsXml, table, u32, zip } from "./testDocx";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const read = (z: Uint8Array) => readDocx(z.slice().buffer as ArrayBuffer);
const docOf = (z: Uint8Array): Doc => {
  const a = read(z);
  if (!a.ok) throw new Error(`not read: ${a.why} ${a.what ?? ""}`);
  return a.doc;
};
const textOf = (d: Doc) => JSON.stringify(d.blocks).match(/"t":"((?:[^"\\]|\\.)*)"/g)?.map((m) => JSON.parse(m.slice(4)) as string).join("") ?? "";

/** What in the frame's page, parsed again as the frame parses it, could run, submit, navigate or fetch. */
function acting(page: Page): string[] {
  const d = new DOMParser().parseFromString(framePage(page, false), "text/html");
  const out: string[] = [];
  for (const el of d.querySelectorAll("*")) {
    const tag = el.localName.toLowerCase();
    if (["script", "form", "input", "button", "iframe", "object", "embed", "link", "base", "frame", "textarea", "select", "svg", "math"].includes(tag)) out.push(`<${tag}>`);
    if (tag === "meta" && !d.head.contains(el)) out.push("<meta> in the body");
    if (tag === "style" && !d.head.contains(el)) out.push("<style> in the body");
    for (const a of el.attributes) {
      const n = a.name.toLowerCase();
      if (n === "src" && tag === "img" ? !/^data:image\/(png|jpeg|gif|webp);base64,/.test(a.value) : /^on|href$|^(src|action|formaction|srcset|background|poster|data)$/.test(n)) out.push(`${tag}[${n}=${a.value.slice(0, 40)}]`);
    }
  }
  return out;
}

describe("reading a .docx in the worker", () => {
  it("reads text, headings, lists, a table, a link's address and a picture", () => {
    const styles = `<?xml version="1.0"?><w:styles ${"xmlns:w=\"http://schemas.openxmlformats.org/wordprocessingml/2006/main\""}><w:style w:styleId="H1"><w:name w:val="heading 1"/></w:style></w:styles>`;
    const numbering = `<?xml version="1.0"?><w:numbering xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:abstractNum w:abstractNumId="7"><w:lvl w:ilvl="0"><w:start w:val="3"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1."/></w:lvl></w:abstractNum><w:num w:numId="2"><w:abstractNumId w:val="7"/></w:num></w:numbering>`;
    const item = (t: string) => para(t, "", '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="2"/></w:numPr>');
    const z = makeDocx(
      para("Report", "", '<w:pStyle w:val="H1"/>') +
        para("bold red", '<w:b/><w:color w:val="C00000"/><w:sz w:val="28"/>') +
        item("first") +
        item("second") +
        table([["north", "42"]], '<w:gridCol w:w="3000"/><w:gridCol w:w="1500"/>') +
        `<w:p><w:hyperlink r:id="rW"><w:r><w:t>web</w:t></w:r></w:hyperlink></w:p>` +
        picture("rImg"),
      [
        { id: "rS", type: "styles", target: "styles.xml" },
        { id: "rN", type: "numbering", target: "numbering.xml" },
        { id: "rW", type: "hyperlink", target: "https://example.invalid/", external: true },
        { id: "rImg", type: "image", target: "media/dot.png" },
      ],
      { "word/styles.xml": styles, "word/numbering.xml": numbering, "word/media/dot.png": PNG },
    );
    const d = docOf(z);
    expect(d.cut).toBe(false);
    const [h, b, i1, i2, t, l, pic] = d.blocks as [Para, Para, Para, Para, Table, Para, Para];
    expect(h).toMatchObject({ h: 1, r: [{ t: "Report" }] });
    expect(d.fmts[(b.r[0] as { f: number }).f]).toEqual({ b: 1, c: "c00000", sz: 14 });
    expect([i1.m, i2.m]).toEqual(["3.", "4."]);
    expect(t).toMatchObject({ k: "t", cols: [200, 100], rows: [[{ b: [{ r: [{ t: "north" }] }] }, { b: [{ r: [{ t: "42" }] }] }]] });
    expect(d.fmts[(l.r[0] as { f: number }).f]).toEqual({ a: "https://example.invalid/" });
    expect(pic.r[0]).toEqual({ img: 0, w: 100, h: 100 });
    expect(d.imgs[0]).toMatch(/^data:image\/png;base64,iVBOR/);
  });

  it("refuses a zip that unpacks past 200 MiB before unpacking, a lying entry, random bytes and a zip without a document", () => {
    expect(read(claimSize(makeDocx(para("x")), "word/document.xml", UNPACK_MAX + 1))).toEqual({ ok: false, why: "unpacks-too-large" });
    expect(read(claimSize(makeDocx(para("x".repeat(200_000))), "word/document.xml", 1000))).toEqual({ ok: false, why: "broken" });
    expect(read(crypto.getRandomValues(new Uint8Array(3000)))).toEqual({ ok: false, why: "broken" });
    expect(read(zip({ "a.txt": "hello" }))).toEqual({ ok: false, why: "broken" });
  });

  it("refuses too many parts, and more XML than the limit by size, whatever the parts are named", () => {
    const many = Object.fromEntries(Array.from({ length: ENTRIES_MAX + 1 }, (_, i) => [`e/${i}`, ""]));
    const a = read(zip({ "word/document.xml": docXml(para("x")), ...many }));
    expect(a).toMatchObject({ ok: false, why: "too-large" });
    expect(cannotShowText({ why: "page-too-large", what: (a as { what: string }).what }).text).toContain("more than 2,000 parts");
    // the styles named like a picture are read as the styles, and counted
    const big = "<w:b/>".repeat(Math.ceil(XML_MAX / 6));
    const z = zip({ "_rels/.rels": relsXml([{ id: "r", type: "officeDocument", target: "word/media/doc.png" }]), "word/media/doc.png": docXml(para("x")), "word/media/_rels/doc.png.rels": relsXml([{ id: "s", type: "styles", target: "../fonts/s.odttf" }]), "word/fonts/s.odttf": `<w:styles>${big}</w:styles>` });
    expect(read(z)).toMatchObject({ ok: false, why: "too-large" });
  }, 30_000);

  it("never runs or expands what XML could carry: a DOCTYPE with entities stays text-free", () => {
    const evil = `<?xml version="1.0"?><!DOCTYPE d [<!ENTITY a "AAAAAAAAAA"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]><w:document ${"xmlns:w=\"http://schemas.openxmlformats.org/wordprocessingml/2006/main\""}><w:body><w:p><w:r><w:t>&b;&b;&lt;x&gt;</w:t></w:r></w:p></w:body></w:document>`;
    const a = read(zip({ "word/document.xml": evil }));
    if (a.ok) expect(textOf(a.doc)).not.toContain("AAAA");
  });

  it("stops at the node limit and says only part is shown", () => {
    const d = docOf(makeDocx("<w:p/>".repeat(NODES_MAX + 10)));
    expect(d.cut).toBe(true);
    expect(d.blocks.length).toBeLessThanOrEqual(NODES_MAX);
  });

  it("stops at the text limit, splits a long paragraph and never cuts an emoji in two", () => {
    const d = docOf(makeDocx(para("x".repeat(TEXT_MAX + 50_000))));
    expect(d.cut).toBe(true);
    expect(d.blocks.length).toBeGreaterThan(TEXT_MAX / PARA_MAX - 2);
    for (const b of d.blocks) expect(weight(textOf({ ...d, blocks: [b] }))).toBeLessThanOrEqual(PARA_MAX);
    const e = docOf(makeDocx(para("😀".repeat(PARA_MAX))));
    for (const b of e.blocks) expect(/^(?:😀)+$/.test(textOf({ ...e, blocks: [b] }))).toBe(true);
    // combining marks weigh more
    expect(weight("é")).toBe(1);
    expect(weight("é")).toBe(8);
    expect(weight("مر")).toBe(6);
  });

  it("flattens tables nested deeper than the limit, slices long tables, caps columns and cells", () => {
    let t = para("core");
    for (let i = 0; i < TABLE_DEPTH + 3; i++) t = table([[t, "side"]]);
    const d = docOf(makeDocx(t));
    let depth = 0;
    let b: unknown = d.blocks[0];
    while (b && (b as Table).k === "t") {
      depth++;
      b = (b as Table).rows[0]![0]!.b.find((x) => x.k === "t");
    }
    expect(depth).toBe(TABLE_DEPTH);
    expect(textOf(d)).toContain("core");
    expect(renderDoc(d).body).toContain("core");

    const long = docOf(makeDocx(table(Array.from({ length: 100 }, (_, i) => [`r${i}`, "x"]))));
    expect(long.blocks.length).toBe(3); // slices of 40 rows
    const wide = docOf(makeDocx(table([Array.from({ length: 100 }, (_, i) => `c${i}`)])));
    expect((wide.blocks[0] as Table).rows[0]!.length).toBe(63);
    expect(wide.cut).toBe(true);
    const cells = docOf(makeDocx(table(Array.from({ length: CELLS_MAX / 10 + 5 }, () => Array<string>(10).fill("<w:p/>")))));
    expect(cells.cut).toBe(true);
  });

  it("shows a one-column table as its text, and keeps a cell's text out of the body when its row is full", () => {
    const one = docOf(makeDocx(table([["only"]], '<w:gridCol w:w="9000"/>')));
    expect(one.blocks).toEqual([{ k: "p", r: [{ t: "only" }] }]);
    const heavy = docOf(makeDocx(table([[Array.from({ length: 10 }, () => para("y".repeat(5000))).join(""), "b"]])));
    expect(heavy.cut).toBe(true);
    expect(heavy.blocks.length).toBe(1);
  });

  it("reads each picture once, refuses kinds the page does not draw, and keeps to the picture limits", () => {
    const one = makeDocx(picture("r") + picture("r"), [{ id: "r", type: "image", target: "media/a.png" }], { "word/media/a.png": PNG });
    expect(docOf(one).imgs.length).toBe(1);
    const svg = makeDocx(picture("r"), [{ id: "r", type: "image", target: "media/a.svg" }], { "word/media/a.svg": "<svg onload='x()'/>" });
    expect(docOf(svg).blocks[0]).toEqual({ k: "p", r: [{ pic: 1 }] });
    const huge = makeDocx(picture("r"), [{ id: "r", type: "image", target: "media/a.png" }], { "word/media/a.png": pngOf(20_000, 20_000) });
    expect(docOf(huge).imgs).toEqual([]);
    const ext = makeDocx(picture("r", "link"), [{ id: "r", type: "image", target: "http://example.invalid/t.png", external: true }]);
    expect(docOf(ext).imgs).toEqual([]);
    const n = PICTURE_COUNT_MAX + 5;
    const rels = Array.from({ length: n }, (_, i) => ({ id: `r${i}`, type: "image", target: `media/p${i}.png` }));
    const many = docOf(makeDocx(rels.map((r) => picture(r.id)).join(""), rels, Object.fromEntries(rels.map((_, i) => [`word/media/p${i}.png`, PNG]))));
    expect(many.imgs.length).toBe(PICTURE_COUNT_MAX);
    expect(many.cut).toBe(true);
  });

  it("reads picture sizes from their headers", () => {
    expect(imageInfo(pngOf(30, 40))).toEqual({ mime: "image/png", w: 30, h: 40, frames: 1 });
    const jpeg = Uint8Array.from([0xff, 0xd8, 0xff, 0xe0, 0, 4, 0, 0, 0xff, 0xc0, 0, 11, 8, 0, 50, 0, 60, 1, 1, 0x11, 0, 0xff, 0xda]);
    expect(imageInfo(jpeg)).toEqual({ mime: "image/jpeg", w: 60, h: 50, frames: 1 });
    const twoFrames = Uint8Array.from([...jpeg.slice(0, -2), 0xff, 0xc2, 0, 11, 8, 0x40, 0, 0x40, 0, 1, 1, 0x11, 0, 0xff, 0xda]);
    expect(imageInfo(twoFrames)).toBeNull();
    const gif = Uint8Array.from([0x47, 0x49, 0x46, 0x38, 0x39, 0x61, 10, 0, 10, 0, 0, 0, 0, 0x2c, 0, 0, 0, 0, 0x10, 0x27, 0x10, 0x27, 0, 2, 0, 0x3b]);
    expect(imageInfo(gif)).toEqual({ mime: "image/gif", w: 10000, h: 10000, frames: 1 }); // a frame past the screen counts with its size
    expect(imageInfo(new TextEncoder().encode("<svg/>"))).toBeNull();
  });

  it("counts an animated picture's frames toward the pixel limits, and refuses one of too many frames", () => {
    expect(imageInfo(apngOf(30, 40, 7))).toEqual({ mime: "image/png", w: 30, h: 40, frames: 7 });
    expect(imageInfo(apngOf(30, 40, FRAMES_MAX + 1))).toBeNull();
    expect(imageInfo(apngOf(30, 40, 0))).toBeNull();
    const frame = [0x2c, 0, 0, 0, 0, 10, 0, 10, 0, 0, 2, 0];
    const gif = (n: number) => Uint8Array.from([0x47, 0x49, 0x46, 0x38, 0x39, 0x61, 10, 0, 10, 0, 0, 0, 0, ...Array.from({ length: n }, () => frame).flat(), 0x3b]);
    expect(imageInfo(gif(3))).toMatchObject({ w: 10, h: 10, frames: 3 });
    expect(imageInfo(gif(FRAMES_MAX + 1))).toBeNull();
    // 2000 × 2000 is 4 M pixels: one frame shows, 50 frames (200 M) pass the limit for one picture
    const docOfPic = (b: Uint8Array) => docOf(makeDocx(picture("r"), [{ id: "r", type: "image", target: "media/a.png" }], { "word/media/a.png": b }));
    expect(docOfPic(apngOf(2000, 2000, 1)).imgs.length).toBe(1);
    expect(docOfPic(apngOf(2000, 2000, 50)).imgs).toEqual([]);
  });

  it("counts an animated PNG's frames by its frame chunks too, so a lying, doubled or late acTL passes nothing", () => {
    const fctl = (n: number): [string, Uint8Array][] => Array.from({ length: n }, () => ["fcTL", new Uint8Array(26)]);
    const idat: [string, Uint8Array] = ["IDAT", new Uint8Array(16)];
    expect(imageInfo(pngChunks(30, 40, [["acTL", u32(1)], ...fctl(7), idat]))).toMatchObject({ frames: 7 });
    expect(imageInfo(pngChunks(30, 40, [["acTL", u32(1)], idat, ...fctl(FRAMES_MAX + 1)]))).toBeNull();
    expect(imageInfo(pngChunks(30, 40, [idat, ["acTL", u32(40)], ...fctl(1)]))).toMatchObject({ frames: 40 }); // after IDAT
    expect(imageInfo(pngChunks(30, 40, [["acTL", u32(1)], ["acTL", u32(40)], idat]))).toMatchObject({ frames: 40 }); // two
    expect(imageInfo(pngChunks(30, 40, [idat, ["acTL", u32(FRAMES_MAX + 1)]]))).toBeNull();
    expect(imageInfo(pngChunks(30, 40, [idat]))).toMatchObject({ frames: 1 });
  });

  it("counts the columns every table slice writes: they weigh, and all slices together stop at COLS_TOTAL", () => {
    const grid = '<w:gridCol w:w="30000"/>'.repeat(COLS_MAX);
    const d = docOf(makeDocx(`<w:tbl><w:tblGrid>${grid}</w:tblGrid><w:tr/></w:tbl>`.repeat(1000)));
    expect(d.cut).toBe(true);
    const written = d.blocks.reduce((n, b) => n + (b.k === "t" ? b.cols.length : 0), 0);
    expect(written).toBeLessThanOrEqual(COLS_TOTAL);
    expect(written).toBeGreaterThan(COLS_TOTAL - COLS_MAX);
    const page = renderDoc(d);
    expect(page.body.match(/<col /g)!.length).toBe(written);
    // pieces end by the columns' weight: none holds more than a CHUNK's worth of columns
    for (const ck of page.body.split('<div class="ck"').slice(1)) expect(ck.match(/<col /g)?.length ?? 0).toBeLessThanOrEqual(CHUNK / COL_WEIGHT + COLS_MAX);
    // one long table: its slices repeat the columns and stop there too
    const long = docOf(makeDocx(`<w:tbl><w:tblGrid>${grid}</w:tblGrid>${"<w:tr/>".repeat(40_000)}</w:tbl>`));
    expect(long.blocks.reduce((n, b) => n + (b.k === "t" ? b.cols.length : 0), 0)).toBeLessThanOrEqual(COLS_TOTAL);
    // inside one top-level row, nested slices' columns weigh toward the row's limit
    const inner = `<w:tbl><w:tblGrid>${grid}</w:tblGrid><w:tr><w:tc><w:p/></w:tc></w:tr></w:tbl>`;
    const row = docOf(makeDocx(`<w:tbl><w:tblGrid><w:gridCol/><w:gridCol/></w:tblGrid><w:tr><w:tc>${inner.repeat(300)}</w:tc><w:tc><w:p/></w:tc></w:tr></w:tbl>`));
    expect(row.cut).toBe(true);
    expect(JSON.stringify(row).match(/"cols":\[\d/g)!.length).toBeLessThanOrEqual(ROW_MAX / (COL_WEIGHT * COLS_MAX) + 2);
    // a grid after the first row adds no columns to a slice already counted
    const late = docOf(makeDocx(`<w:tbl><w:tr/><w:tblGrid>${grid}</w:tblGrid></w:tbl>`.repeat(20_000)));
    expect(late.blocks.reduce((n, b) => n + (b.k === "t" ? b.cols.length : 0), 0)).toBe(0);
    expect(() => renderDoc(late)).not.toThrow();
  }, 30_000);

  it("finds where a paragraph goes in constant time, however many flattened tables are open", () => {
    const g = "<w:tblGrid><w:gridCol/><w:gridCol/></w:tblGrid>";
    const n = 100_000;
    const deep = "<w:tbl>".repeat(n) + para("deep") + "</w:tbl>".repeat(n);
    const xml = `<w:tbl>${g}<w:tr><w:tc><w:tbl>${g}<w:tr><w:tc><w:tbl>${g}<w:tr><w:tc>${deep}</w:tc><w:tc/></w:tr></w:tbl></w:tc></w:tr></w:tbl></w:tc></w:tr></w:tbl>${para("after")}`;
    const t0 = performance.now();
    const d = docOf(makeDocx(xml));
    expect(performance.now() - t0).toBeLessThan(3000); // a scan of the stack per table took minutes
    const third = ((d.blocks[0] as Table).rows[0]![0]!.b[0] as Table).rows[0]![0]!.b[0] as Table;
    expect(JSON.stringify(third.rows[0]![0]!.b)).toContain("deep");
    expect(textOf({ ...d, blocks: d.blocks.slice(1) })).toBe("after");
  }, 30_000);

  it("counts each new look of the text, so a row left out or a run of looks cannot grow the answer", () => {
    // a full top-level row, then runs of new looks inside a link
    const looks = (n: number) => Array.from({ length: n }, (_, i) => `<w:r><w:rPr><w:color w:val="${i.toString(16).padStart(6, "0")}"/></w:rPr><w:t>a</w:t></w:r>`).join("");
    const link = (s: string) => `<w:p><w:hyperlink r:id="rW">${s}</w:hyperlink></w:p>`;
    const rels = [{ id: "rW", type: "hyperlink", target: `https://example.invalid/${"x".repeat(250)}`, external: true }];
    const row = docOf(makeDocx(table([[para("y".repeat(30_000)) + link(looks(5000)), "b"]], '<w:gridCol w:w="3000"/><w:gridCol w:w="3000"/>'), rels));
    expect(row.cut).toBe(true);
    expect(row.fmts.length).toBeLessThan(ROW_MAX / 400); // each new look weighs its key and the address (5000 before)
    // outside a table, each new look is a node that weighs its own text: the reader stops at a limit
    const body = docOf(makeDocx(link(looks(NODES_MAX)), rels));
    expect(body.cut).toBe(true);
    expect(body.fmts.length).toBeLessThan(NODES_MAX / 2);
    expect(JSON.stringify(body).length).toBeLessThan(ANSWER_BYTES);
  }, 30_000);
});

describe("the page's side", () => {
  const p = (t: string, f?: number): Para => ({ k: "p", r: [f === undefined ? { t } : { t, f }] });
  it("writes text as text and keeps only checked looks, a checked picture and a link's address on hover", () => {
    const doc: Doc = {
      blocks: [
        p('<script>parent.pwned=1</script><img src=x onerror="parent.pwned=1">', 0),
        { k: "p", r: [{ img: 0, w: 50, h: 50 }, { img: 1, w: 5, h: 5 }] },
        p("link", 1),
        { k: "t", cols: [100], rows: [[{ b: [p("cell")], sp: 2 }]] },
        { k: "pb" },
        p("after"),
      ],
      fmts: [{ c: "ff0000;background:url(http://example.invalid/x)", sz: 9999, b: 1 }, { a: 'https://example.invalid/" onmouseover="parent.pwned=1' }],
      imgs: ["data:image/png;base64,iVBORw0KGgo=", "http://example.invalid/t.png"],
      cut: false,
    };
    const page = renderDoc(doc);
    const html = page.body;
    expect(html).toContain("&lt;script&gt;parent.pwned=1&lt;/script&gt;");
    expect(html).toContain("font-size:72pt");
    expect(html).not.toContain("example.invalid/x");
    expect(html).toContain('title="https://example.invalid/&quot; onmouseover=&quot;parent.pwned=1"');
    expect(html.match(/class="im /g)?.length).toBe(1);
    expect(page.css).toBe('.i0{background-image:url("data:image/png;base64,iVBORw0KGgo=")}');
    expect(html.match(/<section class="docx">/g)?.length).toBe(2);
    expect(html).toContain('colspan="2"');
    expect(acting(page)).toEqual([]);
  });
  it("writes a picture used many times once", () => {
    const page = renderDoc({ blocks: [{ k: "p", r: Array.from({ length: 500 }, () => ({ img: 0, w: 10, h: 10 })) }], fmts: [], imgs: ["data:image/png;base64,iVBORw0KGgo="], cut: false });
    expect(page.body.match(/class="im i0"/g)?.length).toBe(500);
    expect(framePage(page, false).match(/data:image/g)?.length).toBe(1);
  });
  it("refuses a document past its limits even if the worker sent one", () => {
    const many: Doc = { blocks: Array.from({ length: NODES_MAX + 2000 }, () => p("x")), fmts: [], imgs: [], cut: false };
    expect(() => renderDoc(many)).toThrow(DocxError);
    let t: Table = { k: "t", cols: [], rows: [[{ b: [p("x")] }]] };
    for (let i = 0; i < TABLE_DEPTH; i++) t = { k: "t", cols: [], rows: [[{ b: [t] }]] };
    expect(() => renderDoc({ blocks: [t], fmts: [], imgs: [], cut: false })).toThrow(DocxError);
    // columns: every slice's count, past COLS_TOTAL in all (20 000 empty tables of 63 columns crashed a 2 GB tab)
    const slice = (): Table => ({ k: "t", cols: Array<number>(COLS_MAX).fill(100), rows: [[]] });
    const cols = (n: number): Doc => ({ blocks: Array.from({ length: n }, slice), fmts: [], imgs: [], cut: false });
    expect(() => renderDoc(cols(Math.floor(COLS_TOTAL / COLS_MAX)))).not.toThrow();
    expect(() => renderDoc(cols(Math.floor(COLS_TOTAL / COLS_MAX) + 1))).toThrow(DocxError);
    expect(() => renderDoc(cols(20_000))).toThrow(DocxError);
  });
  it("cuts the page into pieces the browser lays out only in view", () => {
    const html = renderDoc({ blocks: Array.from({ length: 200 }, () => p("y".repeat(1000))), fmts: [], imgs: [], cut: false });
    expect(html.body.match(/<div class="ck"/g)!.length).toBeGreaterThan(10);
    expect(framePage(html, false)).toContain(".ck{content-visibility:auto}");
    // a piece also ends by count, whatever its blocks weigh, and by the weight of columns
    const empty = renderDoc({ blocks: Array.from({ length: 10 * PIECE_BLOCKS }, () => ({ k: "p", r: [] }) as Para), fmts: [], imgs: [], cut: false });
    expect(empty.body.match(/<div class="ck"/g)!.length).toBe(10);
    const tables = renderDoc({ blocks: Array.from({ length: 100 }, (): Table => ({ k: "t", cols: Array<number>(COLS_MAX).fill(100), rows: [] })), fmts: [], imgs: [], cut: false });
    expect(tables.body.match(/<div class="ck"/g)!.length).toBeGreaterThanOrEqual(Math.floor((100 * COLS_MAX * COL_WEIGHT) / CHUNK));
  });
  it("writes the frame's CSP before anything else", () => {
    const page = framePage({ body: "<p>hi</p>", css: "" }, false);
    expect(page.indexOf(`<meta http-equiv="Content-Security-Policy" content="${FRAME_CSP}">`)).toBeLessThan(page.indexOf("<style>"));
    expect(FRAME_CSP).toBe("default-src 'none'; img-src data:; style-src 'unsafe-inline'");
  });
  it("a document carrying a script, handlers, a form, an embedded page and outside pictures shows none of them acting", () => {
    const body =
      para("&lt;script&gt;parent.pwned=1&lt;/script&gt;", '<w:rFonts w:ascii="x&lt;/style&gt;&lt;img src=http://example.invalid/f onerror=parent.pwned=1&gt;"/>') +
      picture("rExt", "link") +
      picture("rExt") +
      `<w:p><w:hyperlink r:id="rJs"><w:r><w:t>run me</w:t></w:r></w:hyperlink></w:p><w:altChunk r:id="rHtml"/>` +
      `<w:p><w:r><w:fldChar w:fldCharType="begin"><w:ffData><w:textInput/></w:ffData></w:fldChar></w:r><w:r><w:instrText>FORMTEXT</w:instrText></w:r><w:r><w:t>field</w:t></w:r></w:p>` +
      `<mc:AlternateContent><mc:Choice Requires="x"><w:p><w:r><w:t>choice</w:t></w:r></w:p></mc:Choice><mc:Fallback><w:p><w:r><w:t>fallback</w:t></w:r></w:p></mc:Fallback></mc:AlternateContent>`;
    const z = makeDocx(
      body,
      [
        { id: "rExt", type: "image", target: "http://example.invalid/tracker.png", external: true },
        { id: "rJs", type: "hyperlink", target: "javascript:parent.pwned=1", external: true },
        { id: "rHtml", type: "aFChunk", target: "chunk.html" },
      ],
      { "word/chunk.html": "<script>parent.pwned=1</script>" },
    );
    const d = docOf(z);
    const page = renderDoc(d);
    const html = page.body + page.css;
    expect(textOf(d)).toContain("<script>parent.pwned=1</script>");
    expect(textOf(d)).toContain("choice");
    expect(textOf(d)).not.toContain("fallback");
    expect(textOf(d)).not.toContain("FORMTEXT");
    expect(html).not.toContain("javascript:");
    expect(html).not.toContain("example.invalid");
    expect(acting(page)).toEqual([]);
    expect((globalThis as { pwned?: unknown }).pwned).toBeUndefined();
  });
});

describe("the Word viewer", () => {
  const shell = { dark: false, narrow: false, health: { recheck: () => undefined }, slots: { actions: null, toolbar: null } } as unknown as ShellCtx;
  let host: HTMLDivElement;
  let root: Root;
  let prev: Transport;
  let calls: string[];
  let reply: () => Response;
  beforeEach(() => {
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    prev = transport();
    calls = [];
    setTransport({ ...prev, fetch: async (p: string) => (calls.push(p), reply()) } as Transport);
  });
  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    setTransport(prev);
  });
  const serve = (z: Uint8Array) => () => new Response(z.slice(), { status: 206, headers: { "content-range": `bytes 0-${z.length - 1}/${z.length}` } });
  const show = async (size: number | null) => {
    const failed = vi.fn();
    await act(async () => {
      root.render(
        <Shell.Provider value={shell}>
          <DocxViewer rel="notes/report.docx" name="report.docx" size={size} download={<a download href="/api/files/download?path=notes%2Freport.docx">Download</a>} fit onFail={failed} />
        </Shell.Provider>,
      );
    });
    return failed;
  };
  const state = () => host.querySelector("[data-viewer-state]")?.textContent ?? "";

  it("is the lazy viewer for .docx", () => {
    expect(VIEWERS.docx).toBeDefined();
  });
  it("shows the document in a frame built from a string, with an empty sandbox and its own CSP", async () => {
    const z = makeDocx(para("Hello from Word"));
    reply = serve(z);
    await show(z.length);
    await vi.waitFor(() => expect(host.querySelector("iframe")).not.toBeNull(), { timeout: 5000 });
    const f = host.querySelector("iframe")!;
    expect(f.getAttribute("sandbox")).toBe("");
    expect(f.hasAttribute("src")).toBe(false);
    const page = f.getAttribute("srcdoc")!;
    expect(page).toContain(FRAME_CSP);
    expect(page).toContain("Hello from Word");
    expect(host.querySelector("[data-docx-cut]")).toBeNull();
    expect(calls).toEqual(["/api/files/download?path=notes%2Freport.docx"]);
  });
  it("says when only part of a document is shown, with the download", async () => {
    const z = makeDocx("<w:p/>".repeat(NODES_MAX + 10));
    reply = serve(z);
    await show(z.length);
    await vi.waitFor(() => expect(host.querySelector("[data-docx-cut]")).not.toBeNull(), { timeout: 10_000 });
    expect(host.querySelector("[data-docx-cut] a[download]")).not.toBeNull();
  });
  it("says a file over 20 MiB is too large without reading it", async () => {
    reply = () => new Response("");
    const failed = await show(DOCX_MAX + 1);
    expect(state()).toContain("Files over 20 MiB");
    expect(host.querySelector("a[download]")).not.toBeNull();
    expect(failed).toHaveBeenCalled();
    expect(calls).toEqual([]);
  });
  it("says a broken file cannot be shown, and one that unpacks past 200 MiB is too large", async () => {
    reply = serve(crypto.getRandomValues(new Uint8Array(4000)));
    await show(4000);
    await vi.waitFor(() => expect(state()).toContain("Cannot show this file"));
    expect(host.querySelector("a[download]")).not.toBeNull();
    act(() => root.unmount());
    root = createRoot(host);
    const z = claimSize(makeDocx(para("x")), "word/document.xml", UNPACK_MAX + 1);
    reply = serve(z);
    await show(z.length);
    await vi.waitFor(() => expect(state()).toContain("unpacks to more than 200 MiB"));
  });
});
