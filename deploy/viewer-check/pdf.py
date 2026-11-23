"""Headless check of PDFs: the page count from the server and each page as a picture drawn on the server
(poppler in the sandbox); only the pages near the view are asked for, also in a 200,000-page file after a
jump; zoom, fit width and "go to page"; PDFs carrying a script (a JavaScript open action, a
``javascript:`` link, a font shaped like CVE-2024-4367's) give the page pictures only, and nothing runs;
hostile PDFs (decompression bombs, a huge path, extreme page sizes, tiny pages) end in shown pages, pages
that say why they were not drawn, or "cannot show", with the tab responsive; a broken PDF and one over
200 MiB end in "cannot show" with the download; the PDF chunk loads only for PDFs; a request that goes
away ends its drawing. run.sh drives it (third argument "pdf").

    pdf.py samples ROOTS_DIR                     invented files under ROOTS_DIR/{projects,other}
    pdf.py run BASE_URL DEV_ENV OUT_DIR ROOTS_DIR

The Projects file explorer at 1440 px (light) and 390 px (dark), the Files view at both widths. Set
PDF_HOSTILE_DIR to a folder of more hostile PDFs to open them too; run under a memory cap to see
crashes, e.g. PANESCOPE_CHROME naming a script that starts Chromium in a ``systemd-run --user --scope -p
MemoryMax=2G`` scope. Screenshots go to OUT_DIR; exit 1 on any failed line. Needs poppler and bwrap.
"""
import asyncio
import http.client
import json
import os
import pathlib
import shutil
import sys
import time
import urllib.parse
import urllib.request
import zlib

results: list[tuple[bool, str]] = []
DIR = "projects/demo-media/pdf"
LONG = 200_000
PAUSE_MS = 300  # the longest main-thread pause a PDF may cause, shown or refused
LIMIT_S = 90  # the longest a hostile PDF may take to end in a shown or refused state


def pdf(pages: list[bytes] | None = None, *, shared: bytes | None = None, count: int = 0, size=(612, 792),
        extra: list[bytes] = (), catalog: bytes = b"", fonts: bytes = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        compress: bool = False, page_extra: bytes = b"") -> bytes:
    """A PDF written by hand: one content stream per page, or one ``shared`` stream for ``count`` pages."""
    objs: list[bytes] = [b"", b"", fonts]  # 1 catalog, 2 pages, 3 font

    def stream(data: bytes) -> bytes:
        if compress:
            return b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(data) + data + b"\nendstream"
        return b"<< /Length %d >>\nstream\n" % len(data) + data + b"\nendstream"
    box = b"/MediaBox [0 0 %s %s]" % (str(size[0]).encode(), str(size[1]).encode())
    res = b"/Resources << /Font << /F1 3 0 R >> >>" + (b" " + page_extra if page_extra else b"")
    kids: list[int] = []
    if shared is not None:
        objs.append(stream(shared))
        content = len(objs)
        one = b"<< /Type /Page /Parent 2 0 R " + box + b" " + res + b" /Contents %d 0 R >>" % content
        for _ in range(count):  # a page object each (poppler refuses one named twice), one content
            objs.append(one)
            kids.append(len(objs))
    else:
        for c in pages or []:
            objs.append(stream(c))
            objs.append(b"<< /Type /Page /Parent 2 0 R " + box + b" " + res + b" /Contents %d 0 R >>" % len(objs))
            kids.append(len(objs))
    n_extra = len(objs) + 1
    objs += list(extra)
    objs[0] = b"<< /Type /Catalog /Pages 2 0 R " + catalog.replace(b"@X", str(n_extra).encode()) + b">>"
    objs[1] = b"<< /Type /Pages /Kids [" + b" ".join(b"%d 0 R" % k for k in kids) + b"] /Count %d >>" % len(kids)
    out = bytearray(b"%PDF-1.7\n")
    offs = []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    x = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + b"".join(b"%010d 00000 n \n" % o for o in offs)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, x)
    return bytes(out)


def text(s: str, y: int = 600) -> bytes:
    return b"BT /F1 36 Tf 72 %d Td (%s) Tj ET" % (y, s.encode())


def flate_bomb(mb: int) -> bytes:
    z = zlib.compressobj(9)
    chunk = b"0 0 m " * (1 << 18)
    return b"".join(z.compress(chunk) for _ in range(mb * 1024 * 1024 // len(chunk))) + z.flush()


def make_samples(roots: pathlib.Path) -> None:
    d = roots / DIR
    d.mkdir(parents=True, exist_ok=True)
    (d / "report.pdf").write_bytes(pdf([text("Invented report, page 1"), text("Invented report, page 2"),
                                        text("Invented report, page 3")]))
    (d / "long.pdf").write_bytes(pdf(shared=text("A page of a long invented file"), count=LONG))
    (d / "--scale-to.pdf").write_bytes((d / "report.pdf").read_bytes())
    # scripts: a JavaScript open action, a javascript: link and a font whose matrix carries script text
    js = b"<< /Type /Action /S /JavaScript /JS (window.__hit=1; app.alert\\(1\\); this.submitForm\\('http://192.0.2.1/x'\\);) >>"
    (d / "js-action.pdf").write_bytes(pdf([text("JavaScript open action")], extra=[js], catalog=b"/OpenAction @X 0 R "))
    link = (b"<< /Type /Annot /Subtype /Link /Rect [0 0 612 792] /Border [0 0 0] "
            b"/A << /S /URI /URI (javascript:window.__hit=2) >> >>")
    (d / "js-link.pdf").write_bytes(pdf([text("A javascript: link over the page")], extra=[link],
                                        page_extra=b"/Annots [6 0 R]"))
    cve = (b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica "
           b"/FontMatrix [1 0 0 1 0 (0\\); window.__hit=3; fetch\\('http://192.0.2.1/'\\); \\()] >>")
    (d / "font-matrix.pdf").write_bytes(pdf([text("A font matrix carrying script text")], fonts=cve))
    # hostile: decompression bomb, one huge path, extreme sizes, tiny pages, a lying page count
    (d / "bomb-flate.pdf").write_bytes(pdf([flate_bomb(400)], compress=True))
    path = b"1 w " + b"0 0 m 600 790 l 0 790 l 600 0 l " * 2_000_000 + b"S"
    (d / "huge-path.pdf").write_bytes(pdf([zlib.compress(path, 9)], compress=True))
    (d / "size-1e30.pdf").write_bytes(pdf([text("huge")], size=("1e30", "1e30")))
    (d / "size-thin.pdf").write_bytes(pdf([text("thin")], size=(1, 14400)))
    (d / "tiny-pages.pdf").write_bytes(pdf(shared=b"0 0 m", count=LONG, size=("0.001", "0.001")))
    lie = pdf([text("one page")]).replace(b"/Count 1", b"/Count 2147483647")
    (d / "count-lie.pdf").write_bytes(lie)
    (d / "broken.pdf").write_bytes(b"%PDF-1.7\n" + b"\0" * 600)
    with open(d / "huge.pdf", "wb") as f:
        f.truncate(200 * 1024 * 1024 + 1)
    (d / "notes.txt").write_text("just text\n")
    if os.environ.get("PDF_HOSTILE_DIR"):
        h = d / "hostile"
        h.mkdir(exist_ok=True)
        for f in sorted(pathlib.Path(os.environ["PDF_HOSTILE_DIR"]).rglob("*.pdf")):
            shutil.copy(f, h / f.name)
    other = roots / "other/pdf"
    other.mkdir(parents=True, exist_ok=True)
    for n in ("report.pdf", "long.pdf", "broken.pdf", "huge.pdf", "js-action.pdf", "huge-path.pdf"):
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
HEADERS = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "dev@localhost"}
HOSTILE = ["bomb-flate.pdf", "huge-path.pdf", "size-1e30.pdf", "size-thin.pdf", "tiny-pages.pdf", "count-lie.pdf"]
SAFETY = ["js-action.pdf", "js-link.pdf", "font-matrix.pdf"]
INIT = """window.__longest = 0; try { new PerformanceObserver(l => { for (const e of l.getEntries())
    window.__longest = Math.max(window.__longest, e.duration); }).observe({ type: "longtask", buffered: true }); } catch {}
    window.__gap = 0; let last = performance.now();
    (function tick() { const n = performance.now(); window.__gap = Math.max(window.__gap, n - last); last = n; setTimeout(tick, 10); })();"""


def ok(cond: bool, what: str) -> None:
    results.append((bool(cond), what))
    print(("PASS " if cond else "FAIL ") + what, flush=True)


def instance() -> dict:
    req = urllib.request.Request(BASE + "/api/instance?recheck=1", headers=HEADERS)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def drawing() -> list[str]:
    """Poppler processes running right now (their command line names the fixed input)."""
    out = []
    for pid in os.listdir("/proc"):
        if pid.isdigit():
            try:
                cmd = pathlib.Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
            except OSError:
                continue
            if "/in/input.pdf" in cmd and ("pdftoppm" in cmd or "pdfinfo" in cmd):
                out.append(f"{pid} {cmd[:80]}")
    return out


async def open_file(page, name: str) -> None:
    await page.get_by_role("list", name="Folder contents").get_by_text(name, exact=True).first.click()
    await page.wait_for_function("n => new URLSearchParams(location.search).get('file')?.endsWith(n)", arg=name)


async def back_to_list(page, wide: bool) -> None:
    if not wide:
        await page.get_by_role("button", name="Close file").click()


async def cannot(page) -> str:
    s = page.locator("[data-viewer-state]")
    await s.wait_for(timeout=90_000)
    has_dl = await s.locator("a[download]").count() >= 1
    return (await s.inner_text()) + (" [download]" if has_dl else " [no download]")


async def settled(page) -> str:
    """Wait until the PDF shows (a page picture or a page that says why it is not drawn) or is refused."""
    await page.wait_for_function("""() => document.querySelector('[data-viewer-state]') ||
        document.querySelector('[data-page-state=shown], [data-page-state=failed]')""", timeout=LIMIT_S * 1000, polling=200)
    if await page.locator("[data-viewer-state]").count():
        return "refused: " + (await page.locator("[data-viewer-state]").inner_text()).replace("\n", " ")[:90]
    shown = await page.locator("[data-page-state=shown]").count()
    failed = await page.locator("[data-page-state=failed]").count()
    count = await page.locator("[data-viewer=pdf]").get_attribute("data-pages")
    return f"shows ({count} pages, {shown} drawn, {failed} not drawn)"


def page_requests(urls: list[str], name: str) -> list[int]:
    out = []
    for u in urls:
        if "/api/files/pdf/page" in u and urllib.parse.quote(name) in u:
            out.append(int(urllib.parse.parse_qs(urllib.parse.urlsplit(u).query)["page"][0]))
    return out


async def run(width: int, height: int, how: str, scheme: str, p) -> None:
    tag = f"{how}-{width}-{scheme}"
    wide = width >= 1024
    browser = await p.chromium.launch(executable_path=CHROME)
    ctx = await browser.new_context(viewport={"width": width, "height": height}, color_scheme=scheme, extra_http_headers=HEADERS)
    await ctx.add_init_script(INIT)
    page = await ctx.new_page()
    urls: list[str] = []
    types: dict[str, str] = {}
    dialogs: list[str] = []
    crashed: list[bool] = []
    ctx.on("request", lambda r: urls.append(r.url))
    ctx.on("response", lambda r: "/api/files/pdf" in r.url and types.__setitem__(r.url, r.headers.get("content-type", "")))
    page.on("dialog", lambda d: (dialogs.append(d.message), asyncio.ensure_future(d.dismiss())))
    page.on("crash", lambda _: crashed.append(True))
    js = lambda: [u.rsplit("/", 1)[-1] for u in urls if u.endswith(".js")]  # noqa: E731
    pdfjs = lambda: [f for f in js() if f.startswith("pdf-")]  # noqa: E731
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))

    if how == "projects":
        await page.goto(BASE + "/projects")
        await page.get_by_text("demo-media", exact=True).first.click()
        await page.get_by_role("link", name="Browse files").first.click()
        await page.wait_for_url("**/files**")
        await page.get_by_role("list", name="Folder contents").get_by_text("pdf", exact=True).first.click()
    else:
        await page.goto(BASE + "/files?root=other&path=pdf")
    await page.get_by_role("list", name="Folder contents").get_by_text("report.pdf", exact=True).wait_for()
    ok(not pdfjs(), f"{tag}: no PDF chunk before a PDF is opened")
    if how == "projects":
        await open_file(page, "notes.txt")
        await page.locator(".cm-editor").wait_for()
        ok(not pdfjs(), f"{tag}: a text file loads no PDF chunk")
        await back_to_list(page, wide)

    # 1. A short PDF: page count, pictures, zoom, fit width, go to page.
    for name in ["report.pdf"] + (["--scale-to.pdf"] if how == "projects" else []):
        await open_file(page, name)
        await page.locator("[data-page-slot='1'][data-page-state=shown]").wait_for(timeout=60_000)
        count = await page.get_by_label("Page count").inner_text()
        img = page.locator("[data-page-slot='1'] img")
        nat = await img.evaluate("i => [i.naturalWidth, i.naturalHeight]")
        box = await img.bounding_box()
        ok(count == "of 3" and nat[0] > 0 and box and box["width"] <= width,
           f"{tag}: {name} shows {count}, page 1 drawn on the server ({nat[0]}×{nat[1]} px, shown {box['width']:.0f} px wide)" if box else f"{tag}: {name} no box")
        ok(bool(pdfjs()), f"{tag}: the PDF chunk loads with a PDF ({pdfjs()})")
        dl = [u for u in urls if ("/api/files/download" in u or "/api/files/raw" in u) and ".pdf" in u]
        ok(not dl, f"{tag}: the page never reads the PDF itself ({len(dl)} reads)")
        await page.screenshot(path=str(OUT / f"{tag}-1-{name.strip('-')[:12]}.png"))
        z0 = await page.get_by_label("Zoom", exact=True).inner_text()
        await page.get_by_role("button", name="Zoom in").click()
        await page.get_by_role("button", name="Zoom in").click()
        z1 = await page.get_by_label("Zoom", exact=True).inner_text()
        fit = await page.get_by_role("button", name="Fit to width").get_attribute("aria-pressed")
        await page.get_by_role("button", name="Fit to width").click()
        with __import__("contextlib").suppress(Exception):
            await page.wait_for_function("z => document.querySelector('[aria-label=Zoom]')?.textContent === z", arg=z0, timeout=3000)
        z2 = await page.get_by_label("Zoom", exact=True).inner_text()
        ok(int(z1[:-1]) > int(z0[:-1]) and fit == "false" and z2 == z0, f"{tag}: zoom {z0} → {z1}, fit width → {z2}")
        await page.get_by_label("Page", exact=True).fill("3")
        await page.get_by_label("Page", exact=True).press("Enter")
        await page.locator("[data-page-slot='3'][data-page-state=shown]").wait_for(timeout=60_000)
        top = await page.locator("[data-page-slot='3']").evaluate(
            "e => e.getBoundingClientRect().top - document.querySelector('[data-pdf-pane]').getBoundingClientRect().top")
        ok(await page.get_by_label("Page", exact=True).input_value() == "3" and -2 <= top < height,
           f"{tag}: go to page 3 lands on it (its top {top:.0f} px into the pane)")
        await back_to_list(page, wide)

    # 2. A long PDF: only the pages near the view are asked for, also after a jump.
    await open_file(page, "long.pdf")
    await page.locator("[data-page-slot='1'][data-page-state=shown]").wait_for(timeout=60_000)
    await page.wait_for_timeout(1500)
    first = page_requests(urls, "long.pdf")
    count = await page.get_by_label("Page count").inner_text()
    ok(count == f"of {LONG:,}" and first and max(first) <= 6, f"{tag}: long.pdf {count}: asked for pages {sorted(set(first))} only")
    await page.get_by_label("Page", exact=True).fill("150000")
    await page.get_by_label("Page", exact=True).press("Enter")
    await page.locator("[data-page-slot='150000'][data-page-state=shown]").wait_for(timeout=60_000)
    await page.wait_for_timeout(1500)
    after = page_requests(urls, "long.pdf")[len(first):]
    mounted = await page.locator("[data-page-slot]").count()
    far = [n for n in after if abs(n - 150000) > 30]
    ok(after and not far and mounted <= 24,
       f"{tag}: after a jump to 150,000: asked for {sorted(set(after))[:8]}…, none far away ({far[:5]}), {mounted} slots mounted")
    pane = page.locator("[data-pdf-pane]")
    await pane.evaluate("e => e.scrollBy(0, e.clientHeight * 3)")
    await page.wait_for_timeout(1500)
    shown = await page.get_by_label("Page", exact=True).input_value()
    ok(150002 <= int(shown) <= 150006, f"{tag}: scrolling on from 150,000 names page {shown}")
    await page.screenshot(path=str(OUT / f"{tag}-2-long.png"))
    await back_to_list(page, wide)

    # 3. Scripts in a PDF: pictures only, nothing runs, nothing leaves.
    if how == "projects" or wide:
        for name in SAFETY if how == "projects" else ["js-action.pdf"]:
            await open_file(page, name)
            await page.locator("[data-page-slot='1'][data-page-state=shown]").wait_for(timeout=60_000)
            box = await page.locator("[data-page-slot='1']").bounding_box()
            await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)  # where the link is
            await page.wait_for_timeout(500)
            hit = await page.evaluate("() => window.__hit ?? null")
            ok(hit is None and not dialogs and len(ctx.pages) == 1,
               f"{tag}: {name}: shown as a picture, nothing ran ({hit}, dialogs {dialogs[:1]}, tabs {len(ctx.pages)})")
            await back_to_list(page, wide)
        kinds = sorted(set(types.values()))
        ok(set(kinds) <= {"application/json", "image/png"}, f"{tag}: the PDF routes answered with {kinds} only")

    # 4. Hostile PDFs: shown, a page that says why, or refused; the tab stays responsive.
    if how == "projects":
        names = HOSTILE + [f"hostile/{f.name}" for f in sorted((ROOTS / DIR / "hostile").glob("*.pdf"))]
        for name in names:
            if name.startswith("hostile/"):
                await page.goto(BASE + "/files?" + urllib.parse.urlencode({"path": DIR.split("/", 1)[1] + "/hostile",
                                                                             "file": DIR.split("/", 1)[1] + "/" + name}))
            else:
                await open_file(page, name)
            await page.evaluate("() => { window.__longest = 0; window.__gap = 0; }")
            t0 = time.monotonic()
            try:
                done = await settled(page)
            except Exception as e:  # noqa: BLE001
                done = "crashed" if crashed else f"neither shown nor refused ({str(e).splitlines()[0][:60]})"
            secs = time.monotonic() - t0
            longest = 0 if crashed else await page.evaluate("() => Math.max(window.__longest, window.__gap)")
            ok(not crashed and not done.startswith("neither") and longest < PAUSE_MS and secs < LIMIT_S,
               f"{tag}: {name} → {done} in {secs:.1f} s, longest pause {longest:.0f} ms")
            if crashed:
                crashed.clear()
                page = await ctx.new_page()
                page.on("crash", lambda _: crashed.append(True))
                await page.goto(BASE + "/files?path=" + urllib.parse.quote(DIR.split("/", 1)[1]))
            elif not name.startswith("hostile/"):
                await back_to_list(page, wide)
        await page.goto(BASE + "/files?path=" + urllib.parse.quote(DIR.split("/", 1)[1]))

    # 5. Cannot show: a broken PDF and one over the limit.
    await open_file(page, "broken.pdf")
    s = await cannot(page)
    ok("The server could not read it" in s and s.endswith("[download]"), f"{tag}: a broken PDF: {s!r}")
    await page.screenshot(path=str(OUT / f"{tag}-5-broken.png"))
    await back_to_list(page, wide)
    await open_file(page, "huge.pdf")
    s = await cannot(page)
    sent = [u for u in urls if "pdf%2Fhuge.pdf" in u and any(r in u for r in ("/api/files/pdf", "/api/files/download", "/api/files/raw"))]
    ok("PDFs over 200 MiB" in s and s.endswith("[download]") and not sent, f"{tag}: over 200 MiB: {s!r}, not sent ({len(sent)})")
    outside = sorted({u for u in urls if not u.startswith(BASE) and not u.startswith("blob:") and not u.startswith("data:")})
    ok(not outside, f"{tag}: no request outside the panel {outside[:3]}")
    ok(not errors, f"{tag}: no page errors {errors[:2]}")
    await browser.close()


def abort_check() -> None:
    """A drawing whose request goes away is ended (the route checks every second)."""
    u = urllib.parse.urlsplit(BASE)
    conn = http.client.HTTPConnection(u.hostname, u.port, timeout=10)
    conn.request("GET", "/api/files/pdf/page?root=other&path=pdf%2Fhuge-path.pdf&page=1&size=3200", headers=HEADERS)
    seen: list[str] = []
    for _ in range(100):
        seen = [s for s in drawing() if "pdftoppm" in s]
        if seen:
            break
        time.sleep(0.05)
    conn.close()
    time.sleep(3.0)
    left = drawing()
    ok(bool(seen) and not left, f"abort: the drawing ended after its request went away (running at the abort: {len(seen)}, after 3 s: {left})")


async def main() -> int:
    feats = instance()["features"]
    ok(feats.get("bwrap", {}).get("ok") is True and feats.get("poppler", {}).get("ok") is True,
       f"the sandbox and poppler work here: {feats.get('bwrap')} {feats.get('poppler')}")
    async with async_playwright() as p:
        for how in ("projects", "files"):
            for w, h, scheme in ((1440, 900, "light"), (390, 844, "dark")):
                await run(w, h, how, scheme, p)
    abort_check()
    ok(not drawing(), f"no drawing left running ({drawing()})")
    bad = [w for good, w in results if not good]
    print(f"\n{len(results) - len(bad)} of {len(results)} passed")
    return 1 if bad else 0


raise SystemExit(asyncio.run(main()))
