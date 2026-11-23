import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { setTransport, transport, type Transport } from "../../../api/transport";
import { Shell, type ShellCtx } from "../../../shell";
import { cannotShowText } from "../filesModel";
import { VIEWERS } from "../viewers";
import { convertDocx } from "./convert";
import DocxViewer from "./docx";
import { checkDirectory, checkZip, cleanNodes, DocxError, DOCX_MAX, ENTRIES_MAX, FRAME_CSP, framePage, PICTURE_COUNT_MAX, UNPACK_MAX, XML_MAX, zipDirectory } from "./docxModel";
import { claimSize, makeDocx, NS, para, picture, PNG, rawZip, unicodePath } from "./testDocx";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const why = async (p: Promise<unknown>) => {
  try {
    await p;
  } catch (e) {
    if (e instanceof DocxError) return e.why;
    throw e;
  }
  return "ok";
};

/** What in the frame's page, parsed again as the frame parses it, could run, submit, navigate or fetch. */
function acting(body: string): string[] {
  const d = new DOMParser().parseFromString(framePage(body, false), "text/html");
  const out: string[] = [];
  for (const el of d.querySelectorAll("*")) {
    const tag = el.localName.toLowerCase();
    if (["script", "form", "input", "button", "iframe", "object", "embed", "link", "base", "frame", "textarea", "select"].includes(tag)) out.push(`<${tag}>`);
    if (tag === "meta" && !d.head.contains(el)) out.push("<meta> in the body");
    for (const a of el.attributes) {
      const n = a.name.toLowerCase();
      const picture = (n === "src" && tag === "img") || (n === "href" && tag === "image");
      if (picture ? !a.value.startsWith("data:image/") : /^on|href$|^(src|action|formaction|srcset|background|poster|data)$/.test(n)) out.push(`${tag}[${n}=${a.value.slice(0, 40)}]`);
    }
  }
  return out;
}

describe("the zip check before parsing", () => {
  it("passes a real document and reads its directory", async () => {
    const z = await makeDocx(para("Hello"));
    const names = (await checkZip(z)).map((e) => e.name);
    expect(names).toContain("word/document.xml");
  });
  it("refuses a directory that adds up past 200 MiB, before unpacking anything", async () => {
    const z = claimSize(await makeDocx(para("Hello")), "word/document.xml", UNPACK_MAX + 1);
    expect(() => checkDirectory(zipDirectory(z))).toThrow(DocxError);
    expect(await why(checkZip(z))).toBe("unpacks-too-large");
  });
  it("stops an entry that unpacks past the size its directory gives", async () => {
    const z = claimSize(await makeDocx(para("x".repeat(200_000))), "word/document.xml", 1000);
    expect(await why(checkZip(z))).toBe("broken");
  });
  it("refuses XML with more tags than the limit, however densely packed, before parsing", async () => {
    const z = await makeDocx("<w:p/>".repeat(3000));
    expect(await why(checkZip(z, 2000))).toBe("too-large");
    expect(await why(checkZip(z, 4000))).toBe("ok");
  });
  it.each(["word/media/document.png", "word/media/styles.png", "word/embeddings/numbering.bin", "word/media/header1.png", "word/fonts/notes.odttf", "x.ttf"])(
    "counts the tags of XML named like a picture, font or embedded file (%s)",
    async (name) => {
      const JSZip = (await import("jszip")).default;
      const xml = `<?xml version="1.0"?>\n<w:document ${NS}><w:body>${"<w:p/>".repeat(3000)}</w:body></w:document>`;
      for (const bom of ["", "﻿  \n"]) {
        const z = await new JSZip().file(name, bom + xml).generateAsync({ type: "uint8array", compression: "DEFLATE" });
        expect(await why(checkZip(z, 2000))).toBe("too-large");
        const stored = await new JSZip().file(name, bom + xml).generateAsync({ type: "uint8array" });
        expect(await why(checkZip(stored, 2000))).toBe("too-large");
      }
    },
  );
  it("does not count a real picture's bytes as tags, whatever its name", async () => {
    const JSZip = (await import("jszip")).default;
    const pic = Uint8Array.from([...PNG, ...new Uint8Array(5000).fill(60)]);
    const z = await new JSZip().file("word/document.xml", pic).file("word/media/a.png", pic).generateAsync({ type: "uint8array", compression: "DEFLATE" });
    expect(await why(checkZip(z, 2000))).toBe("ok");
  });
  it("refuses XML past its byte limit by content, whatever its name", async () => {
    const JSZip = (await import("jszip")).default;
    const z = await new JSZip().file("word/media/big.png", "<a>" + "x".repeat(XML_MAX)).generateAsync({ type: "uint8array", compression: "DEFLATE" });
    expect(await why(checkZip(z))).toBe("too-large");
  }, 30_000);
  it("refuses names that could be read two ways: a Unicode-path field, a local name unlike the directory's, non-ASCII, twice", async () => {
    const xml = "<w:document/>";
    expect(await why(checkZip(rawZip([{ name: "word/media/x.png", data: xml }])))).toBe("ok");
    expect(await why(checkZip(rawZip([{ name: "word/media/x.png", data: xml, extra: unicodePath("word/document.xml") }])))).toBe("broken");
    expect(await why(checkZip(rawZip([{ name: "word/media/x.png", data: xml, localName: "word/document.xm" }])))).toBe("broken");
    expect(await why(checkZip(rawZip([{ name: "word/media/\xc3\xa9.png", data: xml }])))).toBe("broken");
    expect(await why(checkZip(rawZip([{ name: "a.xml", data: xml }, { name: "a.xml", data: xml }])))).toBe("broken");
  });
  it("refuses a zip of more entries than the limit, before unpacking them", async () => {
    const many = Array.from({ length: ENTRIES_MAX + 1 }, (_, i) => ({ name: `e/${i}`, data: "" }));
    expect(await why(checkZip(rawZip(many.slice(0, ENTRIES_MAX))))).toBe("ok");
    const e = await checkZip(rawZip(many)).catch((x: DocxError) => x);
    expect(e).toBeInstanceOf(DocxError);
    expect((e as DocxError).why).toBe("too-large");
    expect(cannotShowText({ why: "page-too-large", what: (e as DocxError).what }).text).toContain("more than 2,000 parts");
  });
  it("refuses random bytes, a cut-off zip and a directory moved away from its end record", async () => {
    expect(await why(checkZip(crypto.getRandomValues(new Uint8Array(5000))))).toBe("broken");
    const z = await makeDocx(para("Hello"));
    expect(await why(checkZip(z.slice(0, z.length - 30)))).toBe("broken");
    expect(await why(checkZip(Uint8Array.from([...new Uint8Array(64), ...z])))).toBe("broken"); // bytes in front shift every offset
  });
});

describe("cleaning the converted nodes", () => {
  const doc = () => document.implementation.createHTMLDocument("");
  it("keeps text, tables and inlined pictures and drops scripts, handlers, forms, frames and outside addresses", () => {
    const d = doc();
    const root = d.createElement("div");
    root.innerHTML =
      '<p class="x" onclick="parent.pwned=1" style="color:red">Hello <b>there</b></p><script>parent.pwned=1</script>' +
      '<form action="http://example.invalid/f"><input name="q"></form><iframe srcdoc="<script>parent.pwned=1</script>"></iframe>' +
      '<img src="http://example.invalid/i.png" onerror="parent.pwned=1"><img src="data:image/png;base64,iVBORw0KGgo=">' +
      '<a href="javascript:parent.pwned=1">bad</a><a href="https://example.invalid/page">good</a><a href="#bm">inside</a>' +
      '<table><tr><td colspan="2">cell</td></tr></table><meta http-equiv="refresh" content="0;url=http://example.invalid"><link rel="dns-prefetch" href="//example.invalid">' +
      '<svg onload="parent.pwned=1"><image href="http://example.invalid/i.png"></image><script>parent.pwned=1</script></svg>' +
      "<!-- note --><style>p{color:blue}</style>";
    const style = d.createElement("style");
    style.textContent = "p{font-family:'x</style><img src=x onerror=parent.pwned=1>'}";
    const { html } = cleanNodes([root, style]);
    expect(html).toContain("Hello <b>there</b>");
    expect(html).toContain('<td colspan="2">cell</td>');
    expect(html).toContain('src="data:image/png;base64,iVBORw0KGgo="');
    expect(html).toContain('title="https://example.invalid/page"');
    expect(acting(html)).toEqual([]);
    expect(html).not.toContain("<!--");
    expect(html).toContain("<style>p{color:blue}</style>");
    expect(html).toContain("<style>p{font-family:'x/style>img src=x onerror=parent.pwned=1>'}</style>"); // no "<" left in CSS
    const back = new DOMParser().parseFromString(framePage(html, false), "text/html");
    expect(back.querySelectorAll("script, img[onerror], [onclick], form, iframe").length).toBe(0);
  });
  it("stops past the page's limit", () => {
    const d = doc();
    const p = d.createElement("p");
    p.textContent = "x".repeat(1000);
    expect(() => cleanNodes([p], 999)).toThrow(DocxError);
  });
  it("writes the frame's CSP before anything else", () => {
    const page = framePage("<p>hi</p>", false);
    expect(page.indexOf(`<meta http-equiv="Content-Security-Policy" content="${FRAME_CSP}">`)).toBeLessThan(page.indexOf("<style>"));
    expect(FRAME_CSP).toBe("default-src 'none'; img-src data:; style-src 'unsafe-inline'");
  });
});

describe("convertDocx", () => {
  it("shows text, a table and an inlined picture, and leaves out what a document carries to act or fetch", async () => {
    const body =
      para("Quarterly notes") +
      para("&lt;script&gt;parent.pwned=1&lt;/script&gt; &lt;img src=x onerror=parent.pwned=1&gt;", '<w:rFonts w:ascii="x&lt;/style&gt;&lt;img src=http://example.invalid/f onerror=parent.pwned=1&gt;"/>') +
      `<w:tbl><w:tr><w:tc><w:p><w:r><w:t>north</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>42</w:t></w:r></w:p></w:tc></w:tr></w:tbl>` +
      picture("rIdImg") +
      picture("rIdExt", "link") +
      `<w:p><w:hyperlink r:id="rIdJs"><w:r><w:t>run me</w:t></w:r></w:hyperlink><w:hyperlink r:id="rIdWeb"><w:r><w:t>web</w:t></w:r></w:hyperlink></w:p>` +
      `<w:altChunk r:id="rIdHtml"/>` +
      `<w:p><w:r><w:fldChar w:fldCharType="begin"><w:ffData><w:name w:val="Text1"/><w:textInput/></w:ffData></w:fldChar></w:r><w:r><w:instrText>FORMTEXT</w:instrText></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>`;
    const z = await makeDocx(
      body,
      [
        { id: "rIdImg", type: "image", target: "media/dot.png" },
        { id: "rIdExt", type: "image", target: "http://example.invalid/tracker.png", external: true },
        { id: "rIdJs", type: "hyperlink", target: "javascript:parent.pwned=1", external: true },
        { id: "rIdWeb", type: "hyperlink", target: "https://example.invalid/", external: true },
        { id: "rIdHtml", type: "aFChunk", target: "chunk.html" },
      ],
      { "word/media/dot.png": PNG, "word/chunk.html": "<html><body><script>parent.pwned=1</script><img src=http://example.invalid/a.png></body></html>" },
    );
    const html = await convertDocx(z.buffer as ArrayBuffer);
    expect(html).toContain("Quarterly notes");
    expect(html).toContain("north");
    expect(html).toContain("&lt;script&gt;parent.pwned=1&lt;/script&gt;"); // as text
    expect(html).toMatch(/<img[^>]+src="data:image\/png;base64,/);
    expect(acting(html)).toEqual([]);
    expect(html).not.toContain("javascript:");
    expect(html).toContain('title="https://example.invalid/"');
    expect((globalThis as { pwned?: unknown }).pwned).toBeUndefined();
  });
  it("refuses a file that is not a Word document, and one that is not a zip", async () => {
    const notWord = await makeDocx(para("x"));
    expect(await why(convertDocx(crypto.getRandomValues(new Uint8Array(3000)).buffer as ArrayBuffer))).toBe("broken");
    const JSZip = (await import("jszip")).default;
    const other = await new JSZip().file("a.txt", "hello").generateAsync({ type: "uint8array" });
    expect(await why(convertDocx(other.buffer as ArrayBuffer))).toBe("broken");
    expect(await why(convertDocx(notWord.buffer as ArrayBuffer))).toBe("ok");
  });
  it("stops a document whose header repeats on many pages past the node limit, instead of building it", async () => {
    const pages = Array.from({ length: 300 }, (_, i) => para(`page ${i}`) + '<w:p><w:r><w:br w:type="page"/></w:r></w:p>').join("");
    const header = `<?xml version="1.0" encoding="UTF-8"?><w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">${Array.from({ length: 2000 }, () => para("head")).join("")}</w:hdr>`;
    const z = await makeDocx(pages, [{ id: "rIdH", type: "header", target: "header1.xml" }], { "word/header1.xml": header });
    // the section points at the header
    const JSZip = (await import("jszip")).default;
    const zip = await JSZip.loadAsync(z);
    const xml = (await zip.file("word/document.xml")!.async("string")).replace("<w:sectPr>", '<w:sectPr><w:headerReference w:type="default" r:id="rIdH"/>');
    zip.file("word/document.xml", xml);
    const z2 = await zip.generateAsync({ type: "uint8array", compression: "DEFLATE" });
    const t0 = performance.now();
    expect(await why(convertDocx(z2.buffer as ArrayBuffer))).toBe("too-large");
    expect(performance.now() - t0).toBeLessThan(20_000);
  }, 30_000);
  it("refuses more distinct pictures than the limit, and says so", async () => {
    const n = PICTURE_COUNT_MAX + 1;
    const rels = Array.from({ length: n }, (_, i) => ({ id: `r${i}`, type: "image", target: `media/p${i}.png` }));
    const parts = Object.fromEntries(rels.map((_, i) => [`word/media/p${i}.png`, Uint8Array.from([...PNG, i & 0xff, i >> 8])]));
    const z = await makeDocx(rels.map((r) => picture(r.id)).join(""), rels, parts);
    const e = await convertDocx(z.buffer as ArrayBuffer).catch((x: DocxError) => x);
    expect(e).toBeInstanceOf(DocxError);
    expect((e as DocxError).why).toBe("too-large");
    expect(cannotShowText({ why: "page-too-large", what: (e as DocxError).what }).text).toContain(`more than ${PICTURE_COUNT_MAX} pictures`);
    const fewer = await makeDocx(rels.slice(0, 50).map((r) => picture(r.id)).join(""), rels.slice(0, 50), parts);
    expect(await why(convertDocx(fewer.buffer as ArrayBuffer))).toBe("ok");
  }, 60_000);
  it("reads a picture used many times once", async () => {
    const z = await makeDocx(Array.from({ length: 50 }, () => picture("rIdImg")).join(""), [{ id: "rIdImg", type: "image", target: "media/dot.png" }], { "word/media/dot.png": PNG });
    const read = vi.spyOn(FileReader.prototype, "readAsDataURL");
    const html = await convertDocx(z.buffer as ArrayBuffer);
    expect(html.match(/data:image\/png/g)?.length).toBe(50);
    expect(read).toHaveBeenCalledTimes(1);
    read.mockRestore();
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
    const z = await makeDocx(para("Hello from Word"));
    reply = () => new Response(z, { status: 206, headers: { "content-range": `bytes 0-${z.length - 1}/${z.length}` } });
    await show(z.length);
    await vi.waitFor(() => expect(host.querySelector("iframe")).not.toBeNull(), { timeout: 5000 });
    const f = host.querySelector("iframe")!;
    expect(f.getAttribute("sandbox")).toBe("");
    expect(f.hasAttribute("src")).toBe(false);
    const page = f.getAttribute("srcdoc")!;
    expect(page).toContain(FRAME_CSP);
    expect(page).toContain("Hello from Word");
    expect(calls).toEqual(["/api/files/download?path=notes%2Freport.docx"]);
  });
  it("says a file over 20 MiB is too large without reading it", async () => {
    reply = () => new Response("");
    const failed = await show(DOCX_MAX + 1);
    expect(state()).toContain("Too large to show");
    expect(state()).toContain("Files over 20 MiB");
    expect(host.querySelector("a[download]")).not.toBeNull();
    expect(failed).toHaveBeenCalled();
    expect(calls).toEqual([]);
  });
  it("says a broken file cannot be shown, with the download", async () => {
    const junk = crypto.getRandomValues(new Uint8Array(4000));
    reply = () => new Response(junk, { status: 206, headers: { "content-range": `bytes 0-3999/4000` } });
    await show(4000);
    await vi.waitFor(() => expect(state()).toContain("Cannot show this file"));
    expect(host.querySelector("a[download]")).not.toBeNull();
  });
  it("says a file that unpacks past 200 MiB is too large", async () => {
    const z = claimSize(await makeDocx(para("x")), "word/document.xml", UNPACK_MAX + 1);
    reply = () => new Response(z, { status: 206, headers: { "content-range": `bytes 0-${z.length - 1}/${z.length}` } });
    await show(z.length);
    await vi.waitFor(() => expect(state()).toContain("unpacks to more than 200 MiB"));
  });
  it("has plain words for each reason", () => {
    expect(cannotShowText({ why: "page-too-large" }).title).toBe("Too large to show");
    expect(cannotShowText({ why: "broken-file" }).title).toBe("Cannot show this file");
  });
});
