"""Headless check of the Word (.docx) viewer: a document shows as a readable page in a frame built
from a string with an empty sandbox and its own CSP; a document carrying a script, event handlers,
a form field, an embedded HTML part and outside pictures and links shows none of them acting and
causes no request; a zip that unpacks past 200 MiB, a file over 20 MiB and a broken file end in
"cannot show" with the download; the "docx" chunk loads only for a .docx. run.sh drives it (third
argument "docx").

    docx.py samples ROOTS_DIR                     invented files under ROOTS_DIR/{projects,other}
    docx.py run BASE_URL DEV_ENV OUT_DIR ROOTS_DIR

Both the Projects file explorer and the Files view, at 1440 and 390 px. Screenshots go to OUT_DIR;
exit 1 on any failed line.
"""
import asyncio
import os
import pathlib
import shutil
import struct
import sys
import zipfile
import zlib

results: list[tuple[bool, str]] = []
DIR = "projects/demo-media/docs"
W = ('xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
     'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
     'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
     'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture" '
     'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2004/wordprocessingDrawing"')
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
TRAP = "http://127.0.0.1:9/"  # nothing listens there; any request to it is a failure


def png(w: int, h: int) -> bytes:
    """An RGB gradient, made with zlib."""
    rows = b"".join(b"\0" + b"".join(bytes((x * 255 // w, y * 255 // h, 160)) for x in range(w)) for y in range(h))

    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def para(text: str, style: str = "", rpr: str = "") -> str:
    ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    return f'<w:p>{ppr}<w:r>{f"<w:rPr>{rpr}</w:rPr>" if rpr else ""}<w:t xml:space="preserve">{text}</w:t></w:r></w:p>'


def picture(rel: str, how: str = "embed") -> str:
    return ('<w:p><w:r><w:drawing><wp:inline><wp:extent cx="3810000" cy="1905000"/><wp:docPr id="1" name="p"/><a:graphic>'
            '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture"><pic:pic><pic:nvPicPr><pic:cNvPr id="1" name="p"/>'
            f'<pic:cNvPicPr/></pic:nvPicPr><pic:blipFill><a:blip r:{how}="{rel}"/></pic:blipFill><pic:spPr><a:xfrm><a:off x="0" y="0"/>'
            '<a:ext cx="3810000" cy="1905000"/></a:xfrm></pic:spPr></pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>')


STYLES = ('<?xml version="1.0" encoding="UTF-8"?><w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
          '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:rPr><w:sz w:val="22"/></w:rPr></w:style>'
          '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/><w:pPr><w:spacing w:before="240" w:after="120"/></w:pPr>'
          '<w:rPr><w:b/><w:color w:val="1F4E79"/><w:sz w:val="36"/></w:rPr></w:style></w:styles>')


def docx(path: pathlib.Path, body: str, rels: list[tuple[str, str, str, bool]] = (), parts: dict[str, bytes | str] = {},
         stored: bool = False) -> None:
    ct = ('<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
          '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
          '<Default Extension="xml" ContentType="application/xml"/><Default Extension="png" ContentType="image/png"/>'
          '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
          '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/></Types>')
    rels_xml = ('<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                f'<Relationship Id="rIdStyles" Type="{REL}styles" Target="styles.xml"/>'
                + "".join(f'<Relationship Id="{i}" Type="{REL}{t}" Target="{tg}"{" TargetMode=\"External\"" if ext else ""}/>' for i, t, tg, ext in rels)
                + "</Relationships>")
    doc = (f'<?xml version="1.0" encoding="UTF-8"?><w:document {W}><w:body>{body}<w:sectPr><w:pgSz w:w="12240" w:h="15840"/>'
           '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440" w:header="720" w:footer="720"/></w:sectPr></w:body></w:document>')
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", ct)
        z.writestr("_rels/.rels", '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   f'<Relationship Id="rId1" Type="{REL}officeDocument" Target="word/document.xml"/></Relationships>')
        z.writestr("word/_rels/document.xml.rels", rels_xml)
        z.writestr("word/document.xml", doc)
        z.writestr("word/styles.xml", STYLES)
        for name, data in parts.items():
            z.writestr(name, data)


def make_samples(roots: pathlib.Path) -> None:
    d = roots / DIR
    d.mkdir(parents=True, exist_ok=True)
    table = "<w:tbl><w:tblPr><w:tblBorders>" + "".join(f'<w:{s} w:val="single" w:sz="4" w:color="888888"/>' for s in ("top", "left", "bottom", "right", "insideH", "insideV")) + "</w:tblBorders></w:tblPr>"
    for row in (("Region", "Units", "Change"), ("North", "1 204", "+4 %"), ("Harbour", "860", "-2 %"), ("Uplands", "2 310", "+11 %")):
        table += "<w:tr>" + "".join(f"<w:tc><w:p><w:r><w:t>{c}</w:t></w:r></w:p></w:tc>" for c in row) + "</w:tr>"
    table += "</w:tbl>"
    text = "The invented figures below show how the three regions did over the season. " * 4
    body = (para("Quarterly report", "Heading1") + para(text) + table + para("") + picture("rIdImg") + para("Figure 1. A made-up gradient.")
            + '<w:p><w:r><w:br w:type="page"/></w:r></w:p>' + para("Second page", "Heading1") + "".join(para(f"Paragraph {i}. {text}") for i in range(1, 6)))
    docx(d / "report.docx", body, [("rIdImg", "image", "media/chart.png", False)], {"word/media/chart.png": png(400, 200)})

    hostile = (para("Hostile sample")
               + para("&lt;script&gt;parent.pwned=1&lt;/script&gt;&lt;img src=x onerror=parent.pwned=1&gt;",
                      rpr=f'<w:rFonts w:ascii="x&lt;/style&gt;&lt;img src={TRAP}font.png onerror=parent.pwned=1&gt;"/>')
               + picture("rIdExt", "link") + picture("rIdExt")
               + '<w:p><w:hyperlink r:id="rIdJs"><w:r><w:t>run a script</w:t></w:r></w:hyperlink> <w:hyperlink r:id="rIdWeb"><w:r><w:t>outside link</w:t></w:r></w:hyperlink></w:p>'
               + '<w:altChunk r:id="rIdHtml"/>'
               + '<w:p><w:r><w:fldChar w:fldCharType="begin"><w:ffData><w:name w:val="Text1"/><w:textInput/></w:ffData></w:fldChar></w:r>'
               '<w:r><w:instrText>FORMTEXT</w:instrText></w:r><w:r><w:fldChar w:fldCharType="separate"/></w:r><w:r><w:t>form field</w:t></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
               + para("End of sample"))
    docx(d / "hostile.docx", hostile, [("rIdExt", "image", TRAP + "tracker.png", True), ("rIdJs", "hyperlink", "javascript:parent.pwned=1", True),
                                       ("rIdWeb", "hyperlink", TRAP + "page", True), ("rIdHtml", "aFChunk", "chunk.html", False)],
         {"word/chunk.html": f'<html><body><form action="{TRAP}f"><input name="q"></form><script>parent.pwned=1</script><img src="{TRAP}a.png" onerror="parent.pwned=1"></body></html>'})
    # unpacks past 200 MiB: zeros deflate to almost nothing
    docx(d / "bomb.docx", para("x"), parts={"word/media/pad.bin": b"\0" * (201 * 1024 * 1024)})
    docx(d / "big.docx", para("x"), parts={"word/media/noise.bin": os.urandom(21 * 1024 * 1024)}, stored=True)
    (d / "broken.docx").write_bytes(os.urandom(40_000))
    # a long real document (about 300 pages); one past the tag limit (1.3 M paragraphs, 45 MB of XML), refused
    # before parsing; and the densest one under it (990 000 empty paragraphs), refused at the node limit
    long_text = "Every line of this invented chapter is filler text for the long document check, written once. "
    docx(d / "long.docx", "".join(para(f"{i}. {long_text * 3}", "Heading1" if i % 40 == 1 else "") for i in range(1, 6001)))
    docx(d / "many.docx", "<w:p><w:r><w:t>x</w:t></w:r></w:p>" * 1_300_000)
    docx(d / "dense.docx", "<w:p/>" * 990_000)
    (d / "notes.txt").write_text("just text\n")
    other = roots / "other/docs"
    other.mkdir(parents=True, exist_ok=True)
    for n in ("report.docx", "hostile.docx", "bomb.docx", "big.docx", "broken.docx", "long.docx", "many.docx", "dense.docx", "notes.txt"):
        shutil.copy(d / n, other / n)


if sys.argv[1:2] == ["samples"]:
    make_samples(pathlib.Path(sys.argv[2]))
    raise SystemExit(0)

from playwright.async_api import async_playwright  # noqa: E402

BASE, DEV_ENV, OUT, ROOTS = sys.argv[2], pathlib.Path(sys.argv[3]), pathlib.Path(sys.argv[4]), pathlib.Path(sys.argv[5])
OUT.mkdir(parents=True, exist_ok=True)
SECRET = next(ln.split("=", 1)[1] for ln in DEV_ENV.read_text().splitlines() if ln.startswith("PANESCOPE_SECRET="))
_pw = sorted((pathlib.Path.home() / ".cache/ms-playwright").glob("chromium-*/chrome-linux*/chrome"))
CHROME = os.environ.get("PANESCOPE_CHROME") or (str(_pw[-1]) if _pw else None)
CSP = "default-src 'none'; img-src data:; style-src 'unsafe-inline'"
LIMIT_S = 20  # a long document shows, and one past the limits is refused, within this many seconds


def ok(cond: bool, what: str) -> None:
    results.append((bool(cond), what))
    print(("PASS " if cond else "FAIL ") + what, flush=True)


async def state_text(page) -> str:
    el = page.locator("[data-viewer-state]")
    await el.first.wait_for(timeout=20_000)
    return (await el.first.inner_text()).replace("\n", " / ")


async def open_file(page, name: str) -> None:
    await page.get_by_role("list", name="Folder contents").get_by_text(name, exact=True).first.click()
    await page.wait_for_function("n => new URLSearchParams(location.search).get('file')?.endsWith(n)", arg=name)


async def back_to_list(page, wide: bool) -> None:
    if not wide:
        await page.get_by_role("button", name="Close file").click()


async def run(width: int, height: int, how: str, p) -> None:
    tag = f"{how}-{width}"
    wide = width >= 1024
    browser = await p.chromium.launch(executable_path=CHROME)
    ctx = await browser.new_context(viewport={"width": width, "height": height},
                                    extra_http_headers={"X-Panescope-Secret": SECRET, "X-Auth-Email": "dev@localhost"})
    await ctx.add_init_script("""window.__longest = 0; try { new PerformanceObserver(l => { for (const e of l.getEntries())
        window.__longest = Math.max(window.__longest, e.duration); }).observe({ type: "longtask", buffered: true }); } catch {}""")
    page = await ctx.new_page()
    js: list[str] = []
    reqs: list[str] = []
    dialogs: list[str] = []
    console: list[str] = []
    ctx.on("request", lambda r: reqs.append(r.url))
    page.on("request", lambda r: r.url.endswith(".js") and js.append(r.url.rsplit("/", 1)[-1]))
    page.on("dialog", lambda d: (dialogs.append(d.message), asyncio.ensure_future(d.dismiss())))
    page.on("console", lambda m: console.append(m.text))

    if how == "projects":
        await page.goto(BASE + "/projects")
        await page.get_by_text("demo-media", exact=True).first.click()
        await page.get_by_role("link", name="Browse files").first.click()
        await page.wait_for_url("**/files**")
        await page.get_by_role("list", name="Folder contents").get_by_text("docs", exact=True).first.click()
    else:
        await page.goto(BASE + "/files?root=other&path=docs")
    await page.get_by_role("list", name="Folder contents").get_by_text("report.docx", exact=True).wait_for()
    await open_file(page, "notes.txt")
    await page.locator(".cm-editor").wait_for()
    ok(not any(f.startswith("docx-") for f in js), f"{tag}: no docx chunk before a .docx is opened (a text file opened)")
    await back_to_list(page, wide)

    # A readable document.
    await open_file(page, "report.docx")
    frame_el = page.locator("iframe[data-viewer=docx]")
    await frame_el.wait_for(timeout=20_000)
    ok(any(f.startswith("docx-") for f in js), f"{tag}: the docx chunk loads with the document")
    ok(await frame_el.get_attribute("sandbox") == "" and await frame_el.get_attribute("src") is None, f"{tag}: frame has an empty sandbox and no src")
    srcdoc = await frame_el.get_attribute("srcdoc") or ""
    ok(srcdoc.find(f'content="{CSP}"') != -1 and srcdoc.find(CSP) < srcdoc.find("<body"), f"{tag}: the frame's page carries its CSP in its head")
    fr = page.frame_locator("iframe[data-viewer=docx]")
    try:
        heading = await fr.get_by_text("Quarterly report").first.inner_text(timeout=10_000)
        cell = await fr.get_by_text("Harbour").first.inner_text(timeout=5_000)
        ok(heading == "Quarterly report" and cell == "Harbour", f"{tag}: heading and table cell readable in the frame")
        img = fr.locator("img").first
        box = await img.bounding_box()
        fbox = await frame_el.bounding_box()
        ok(box is not None and box["width"] > 50 and box["width"] <= fbox["width"], f"{tag}: the picture shows ({box and round(box['width'])} px) inside the frame ({round(fbox['width'])} px)")
        sec = await fr.locator("section.docx").first.bounding_box()
        ok(sec["x"] >= fbox["x"] - 1 and sec["x"] + sec["width"] <= fbox["x"] + fbox["width"] + 1 or wide,
           f"{tag}: the page fits the frame's width ({round(sec['width'])} of {round(fbox['width'])} px)")
    except Exception as e:  # noqa: BLE001
        ok(False, f"{tag}: reading the frame failed: {e}")
    await page.screenshot(path=str(OUT / f"{tag}-1-report.png"))
    await back_to_list(page, wide)

    # The hostile document: nothing acts, nothing is fetched.
    reqs.clear()
    console.clear()
    await open_file(page, "hostile.docx")
    await frame_el.wait_for(timeout=20_000)
    try:
        await fr.get_by_text("End of sample").first.wait_for(timeout=10_000)
        text = await fr.locator("body").inner_text()
        ok("<script>parent.pwned=1</script>" in text and "run a script" in text, f"{tag}: the hostile document's text shows as text")
        await fr.get_by_text("run a script").first.click()
        await fr.get_by_text("outside link").first.click()
    except Exception as e:  # noqa: BLE001
        ok(False, f"{tag}: reading the hostile frame failed: {e}")
    await page.wait_for_timeout(1500)
    pwned = await page.evaluate("() => window.pwned")
    srcdoc = await frame_el.get_attribute("srcdoc") or ""
    outside = [u for u in reqs if not u.startswith(BASE) and not u.startswith("data:") and not u.startswith("about:")]
    ours = [u for u in reqs if u.startswith(BASE)]
    ok(pwned is None and not dialogs, f"{tag}: no script ran (pwned={pwned}, dialogs={dialogs})")
    ok(not outside, f"{tag}: no request outside the panel ({outside})")
    ok(all("/api/files/download" in u and "hostile.docx" in u for u in ours), f"{tag}: the only request is the file's download ({ours})")
    # The page parsed again as the frame parses it: what could run, submit, navigate or fetch.
    acting = await page.evaluate("""s => {
        const d = new DOMParser().parseFromString(s, "text/html"); const out = [];
        for (const el of d.querySelectorAll("*")) {
            const t = el.localName.toLowerCase();
            if (["script","form","input","button","iframe","object","embed","link","base","frame","textarea","select"].includes(t)) out.push(t);
            if (t === "meta" && !d.head.contains(el)) out.push("meta in body");
            for (const a of el.attributes) {
                const n = a.name.toLowerCase(), pic = (n === "src" && t === "img") || (n === "href" && t === "image");
                if (pic ? !a.value.startsWith("data:image/") : /^on|href$|^(src|action|formaction|srcset|background|poster|data)$/.test(n)) out.push(t + "[" + n + "]");
            }
        }
        return out; }""", srcdoc)
    ok(not acting and "javascript:" not in srcdoc, f"{tag}: the frame's page holds no script, form, frame, link target or handler ({acting[:5]})")
    ok(not [m for m in console if "Content Security Policy" in m], f"{tag}: nothing even tried to load ({[m for m in console if 'Content Security Policy' in m][:2]})")
    await page.screenshot(path=str(OUT / f"{tag}-2-hostile.png"))
    await back_to_list(page, wide)

    # A long document shows; one past the node limit ends in "cannot show", both in bounded time.
    for name in ("long.docx", "many.docx", "dense.docx"):
        await page.evaluate("() => { window.__longest = 0; }")
        t0 = await page.evaluate("() => performance.now()")
        await open_file(page, name)
        if name == "long.docx":
            await frame_el.wait_for(timeout=60_000)
            await fr.get_by_text("6000. Every line", exact=False).first.wait_for(timeout=60_000)
            done = "shows"
        else:
            done = await state_text(page)
        secs = (await page.evaluate("() => performance.now()") - t0) / 1000
        longest = await page.evaluate("() => window.__longest") / 1000
        want = "shows" if name == "long.docx" else "Too large to show"
        ok(want in done and secs < LIMIT_S, f"{tag}: {name} → {done.split(' / ')[0]} in {secs:.1f} s (longest pause {longest:.1f} s)")
        await page.screenshot(path=str(OUT / f"{tag}-3-{name}.png"))
        await back_to_list(page, wide)

    # What cannot be shown: plain words and the download.
    for name, want in (("bomb.docx", "unpacks to more than 200 MiB"), ("big.docx", "Files over 20 MiB"), ("broken.docx", "Cannot show this file")):
        await open_file(page, name)
        s = await state_text(page)
        dl = page.locator("a[download]")
        href = await dl.first.get_attribute("href") if await dl.count() else None
        ok(want in s and href and "/api/files/download" in href and name in href, f"{tag}: {name} → \"{s}\", download {bool(href)}")
        await page.screenshot(path=str(OUT / f"{tag}-3-{name}.png"))
        await back_to_list(page, wide)
    await browser.close()


async def main() -> int:
    async with async_playwright() as p:
        for how in ("projects", "files"):
            for w, h in ((1440, 900), (390, 844)):
                await run(w, h, how, p)
    bad = [w for good, w in results if not good]
    print(f"\n{len(results) - len(bad)} of {len(results)} passed")
    return 1 if bad else 0


raise SystemExit(asyncio.run(main()))
