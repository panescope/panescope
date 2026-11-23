"""Headless check of TIFF and HEIC: decoded in a worker and drawn on a canvas, fit / actual size, a
page switch for a TIFF with several pages, a turned page put upright, and every hostile or broken
file ending in "cannot show" with the download while the page stays responsive (the longest
main-thread task stays under 300 ms). run.sh drives it (third argument "raster").

    raster.py samples ROOTS_DIR                     invented files under ROOTS_DIR/{projects,other}
    raster.py run BASE_URL DEV_ENV OUT_DIR ROOTS_DIR

Both the Projects file explorer and the Files view, at 1440 and 390 px. Samples are made with
Pillow, ImageMagick (HEIC) and struct; screenshots go to OUT_DIR; exit 1 on any failed line.
"""
import asyncio
import os
import pathlib
import shutil
import struct
import subprocess
import sys
import zlib

results: list[tuple[bool, str]] = []
DIR = "projects/demo-media/pictures"
PAUSE_MAX = 300  # ms


def tiff_bytes(pages: list[tuple[int, int, bytes, int]], loop: bool = False) -> bytes:
    """A little-endian gray TIFF by hand: (width, height, strip bytes, compression) per page."""
    out = bytearray(b"II*\0\0\0\0\0")
    offs = []
    for _, _, data, _ in pages:
        offs.append(len(out))
        out += data
        if len(out) & 1:
            out += b"\0"
    ifds = []
    for i, (w, h, data, cmp) in enumerate(pages):
        tags = [(256, 4, w), (257, 4, h), (258, 3, 8), (259, 3, cmp), (262, 3, 1), (273, 4, offs[i]),
                (277, 3, 1), (278, 4, h), (279, 4, len(data))]
        ifds.append(len(out))
        out += struct.pack("<H", len(tags))
        for tag, typ, v in tags:
            out += struct.pack("<HHI", tag, typ, 1) + (struct.pack("<HH", v, 0) if typ == 3 else struct.pack("<I", v))
        out += b"\0\0\0\0"
    for i, at in enumerate(ifds):
        nxt = ifds[i + 1] if i + 1 < len(ifds) else (at if loop else 0)
        struct.pack_into("<I", out, at + 2 + 9 * 12, nxt)
    struct.pack_into("<I", out, 4, ifds[0])
    return bytes(out)


def tiff_page(w: int, h: int, data: bytes, tags: list[tuple[int, int, list[int] | bytes]]) -> bytes:
    """One page by hand with its own tags: (tag, type, values), type 3 or 4 numbers, 7 bytes."""
    out = bytearray(b"II*\0\0\0\0\0") + data + (b"\0" if len(data) & 1 else b"")
    tags = sorted([(256, 4, [w]), (257, 4, [h]), (273, 4, [8]), (278, 4, [h]), (279, 4, [len(data)]), *tags])
    ifd = len(out)
    extra = ifd + 2 + 12 * len(tags) + 4
    body, tail = bytearray(struct.pack("<H", len(tags))), bytearray()
    for tag, typ, v in tags:
        raw = bytes(v) if typ == 7 else struct.pack("<" + ("H" if typ == 3 else "I") * len(v), *v)
        if len(raw) <= 4:
            body += struct.pack("<HHI", tag, typ, len(v)) + raw.ljust(4, b"\0")
        else:
            body += struct.pack("<HHII", tag, typ, len(v), extra + len(tail))
            tail += raw + (b"\0" if len(raw) & 1 else b"")
    out += body + b"\0\0\0\0" + tail
    struct.pack_into("<I", out, 4, ifd)
    return bytes(out)


def make_samples(roots: pathlib.Path) -> None:
    from PIL import Image, ImageDraw

    d = roots / DIR
    d.mkdir(parents=True, exist_ok=True)

    def card(w: int, h: int, colour: tuple[int, int, int], label: str) -> Image.Image:
        im = Image.new("RGB", (w, h), colour)
        dr = ImageDraw.Draw(im)
        dr.rectangle([w // 10, h // 10, w - w // 10, h // 3], fill=(255, 255, 255))
        dr.text((w // 8, h // 8), label, fill=(0, 0, 0))
        return im

    # three pages, three compressions and sizes
    p1, p2, p3 = card(1200, 800, (200, 40, 40), "page one"), card(600, 900, (40, 160, 60), "page two").convert("L"), card(800, 600, (40, 60, 200), "page three")
    p1.save(d / "scan.tif", save_all=True, append_images=[p2, p3], compression="tiff_lzw")
    card(2400, 1600, (230, 160, 20), "deflate").save(d / "one.tif", compression="tiff_deflate")
    card(400, 200, (120, 20, 160), "turned").save(d / "turned.tif", compression="packbits", tiffinfo={274: 6})
    card(9000, 6000, (20, 140, 140), "large").save(d / "large.tif", compression="tiff_deflate")  # 54 MP: over the limit
    png = d / "photo-src.png"
    card(1600, 1200, (30, 90, 170), "heic").save(png)
    subprocess.run(["convert", str(png), "-quality", "60", str(d / "photo.heic")], check=True)
    png.unlink()
    heic = (d / "photo.heic").read_bytes()
    (d / "cut.heic").write_bytes(heic[: len(heic) // 2])
    i = heic.find(b"ispe")  # every image's declared size → 20 000 × 20 000 (under libheif's own limit)
    huge = bytearray(heic)
    while i >= 0:
        struct.pack_into(">II", huge, i + 8, 20000, 20000)
        i = heic.find(b"ispe", i + 4)
    (d / "huge-size.heic").write_bytes(bytes(huge))
    (d / "broken.heic").write_bytes(os.urandom(200_000))
    (d / "broken.tif").write_bytes(b"II*\0" + os.urandom(200_000))
    (d / "huge-size.tif").write_bytes(tiff_bytes([(100_000, 100_000, b"\0" * 64, 1)]))
    (d / "many-pages.tif").write_bytes(tiff_bytes([(1, 1, b"\x80", 1)] * 5000))
    (d / "loop.tif").write_bytes(tiff_bytes([(2, 2, b"\0\0\0\0", 1)], loop=True))
    (d / "bomb.tif").write_bytes(tiff_bytes([(64, 64, zlib.compress(b"\0" * (1 << 30), 9), 8)]))  # 1 GiB of zeros in one strip
    with open(d / "big.tif", "wb") as f:  # over 50 MiB
        f.write(b"II*\0")
        f.write(os.urandom(51 * 1024 * 1024))
    card(1700, 2200, (255, 255, 255), "fax page").convert("1").save(d / "fax.tif", compression="group4")
    card(800, 600, (200, 40, 40), "cmyk").convert("CMYK").save(d / "cmyk.tif", compression="tiff_lzw")
    # A fax page of 7071 x 7071 from 200 KB of zeros (once 4 GB in the decoder), and a JPEG whose
    # tables (tag 347) declare a 20 000 x 20 000 frame for a 64 x 64 page.
    fax = lambda c: [(258, 3, [1]), (259, 3, [c]), (262, 3, [0]), (277, 3, [1])]  # noqa: E731
    (d / "fax-zeros.tif").write_bytes(tiff_page(7071, 7071, b"\0" * 200_000, fax(3)))
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 17, 8, 20000, 20000, 3) + b"\x01\x11\0\x02\x11\0\x03\x11\0"
    tables = b"\xff\xd8\xff\xdb\0\x43\0" + bytes([1] * 64) + sof + b"\xff\xd9"
    strip = b"\xff\xd8\xff\xda\0\x0c\x03\x01\0\x02\0\x03\0\0\x3f\0" + b"\0" * 64 + b"\xff\xd9"
    (d / "tables-sof.tif").write_bytes(tiff_page(64, 64, strip, [(258, 3, [8, 8, 8]), (259, 3, [7]), (262, 3, [6]), (277, 3, [3]), (347, 7, tables)]))
    other = roots / "other/pictures"
    other.mkdir(parents=True, exist_ok=True)
    for n in ("scan.tif", "photo.heic", "turned.tif", "broken.tif", "many-pages.tif", "huge-size.heic"):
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
# The longest main-thread pause: long tasks, and the largest gap between ticks of a 10 ms timer
# (which catches a pause however the browser files it).
LONGTASKS = """window.__lt = []; new PerformanceObserver(l => { for (const e of l.getEntries()) window.__lt.push(e.duration) }).observe({ type: 'longtask', buffered: true });
window.__gap = 0; let __last = performance.now();
setInterval(() => { const n = performance.now(); window.__gap = Math.max(window.__gap, n - __last - 10); __last = n; }, 10);"""
# The canvas's middle pixel, read back through a 2D canvas (the viewer's own is a bitmaprenderer).
PIXEL = """() => { const c = document.querySelector('[data-viewer] canvas'); const t = document.createElement('canvas');
  t.width = c.width; t.height = c.height; const x = t.getContext('2d'); x.drawImage(c, 0, 0);
  return [c.width, c.height, ...x.getImageData(c.width >> 1, Math.floor(c.height * 0.7), 1, 1).data]; }"""


def ok(cond: bool, what: str) -> None:
    results.append((bool(cond), what))
    print(("PASS " if cond else "FAIL ") + what, flush=True)


async def open_file(page, name: str) -> None:
    await page.get_by_role("list", name="Folder contents").get_by_text(name, exact=True).first.click()
    await page.wait_for_function("n => new URLSearchParams(location.search).get('file')?.endsWith(n)", arg=name)


async def back_to_list(page, wide: bool) -> None:
    if not wide:
        await page.get_by_role("button", name="Close file").click()


async def drawn(page, n: int = 1, timeout: int = 40_000) -> list[int]:
    await page.wait_for_function("n => document.querySelector('[data-viewer]')?.dataset.page == n && document.querySelector('[data-viewer]').getAttribute('aria-busy') === 'false'", arg=str(n), timeout=timeout)
    return await page.evaluate(PIXEL)


async def pause(page) -> float:
    return await page.evaluate("() => { const m = Math.max(0, window.__gap, ...window.__lt); window.__lt.length = 0; window.__gap = 0; return m; }")


async def run(width: int, height: int, how: str, p) -> None:
    tag = f"raster-{how}-{width}"
    wide = width >= 1024
    browser = await p.chromium.launch(executable_path=CHROME)
    ctx = await browser.new_context(viewport={"width": width, "height": height},
                                    extra_http_headers={"X-Panescope-Secret": SECRET, "X-Auth-Email": "dev@localhost"})
    await ctx.add_init_script(LONGTASKS)
    page = await ctx.new_page()
    js: list[str] = []
    ctx.on("request", lambda r: js.append(r.url.rsplit("/", 1)[-1].split("?")[0]))
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    names = lambda pre: [f for f in js if f.startswith(pre)]  # noqa: E731

    if how == "projects":
        await page.goto(BASE + "/projects")
        await page.get_by_text("demo-media", exact=True).first.click()
        await page.get_by_role("link", name="Browse files").first.click()
        await page.wait_for_url("**/files**")
        await page.get_by_role("list", name="Folder contents").get_by_text("pictures", exact=True).first.click()
    else:
        await page.goto(BASE + "/files?root=other&path=pictures")
    await page.get_by_role("list", name="Folder contents").get_by_text("scan.tif", exact=True).wait_for()
    ok(not any(names(x) for x in ("tiff", "heic", "Raster", "libheif")), f"{tag}: no TIFF or HEIC code before a file is opened")
    # The measure itself: a 150 ms busy task must be seen.
    await pause(page)
    await page.evaluate("() => setTimeout(() => { const t = performance.now(); while (performance.now() - t < 150); }, 0)")
    await page.wait_for_timeout(300)
    ok(140 <= (pm := await pause(page)) < 400, f"{tag}: the pause measure sees a 150 ms task ({pm:.0f} ms)")

    # A TIFF with three pages: page 1 drawn, fit and actual size, then the page switch.
    await open_file(page, "scan.tif")
    px = await drawn(page)
    ok(px[:2] == [1200, 800] and px[2] > 150 and px[3] < 80 and px[5] == 255, f"{tag}: scan.tif page 1 drawn 1200 × 800, red at the middle ({px})")
    ok(names("tiff-") and names("tiff.worker") and not names("heic") and not names("libheif"), f"{tag}: the tiff chunk and worker load, the heic ones do not ({names('tiff')})")
    c = await page.locator("[data-viewer] canvas").bounding_box()
    pane = await page.locator("[data-viewer]").bounding_box()
    ok(c["width"] <= pane["width"] + 1 and c["height"] <= pane["height"] + 1, f"{tag}: fitted canvas {c['width']:.0f} × {c['height']:.0f} inside the pane {pane['width']:.0f} × {pane['height']:.0f}")
    await page.screenshot(path=str(OUT / f"{tag}-1-scan-fit.png"))
    await page.get_by_role("button", name="Show the actual size").click()
    await page.locator("[data-viewer][data-fit=actual]").wait_for()
    c = await page.locator("[data-viewer] canvas").bounding_box()
    ok(abs(c["width"] - 1200) < 2, f"{tag}: actual size is 1200 px wide (got {c['width']:.0f})")
    await page.get_by_role("button", name="Fit to the pane").click()
    text = await page.get_by_role("group", name="Pages").inner_text()
    ok("Page 1 of 3" in text, f"{tag}: the page switch says \"{text.strip()}\"")
    await page.get_by_role("button", name="Next page").click()
    px = await drawn(page, 2)
    ok(px[:2] == [600, 900] and px[2] == px[3] == px[4], f"{tag}: page 2 drawn 600 × 900 in gray ({px})")
    await page.screenshot(path=str(OUT / f"{tag}-2-scan-page2.png"))
    await page.get_by_role("button", name="Next page").click()
    px = await drawn(page, 3)
    ok(px[:2] == [800, 600] and px[4] > 150, f"{tag}: page 3 drawn 800 × 600, blue ({px})")
    ok(await page.get_by_role("button", name="Next page").is_disabled(), f"{tag}: no next page after the last")
    await page.get_by_role("button", name="Previous page").click()
    await drawn(page, 2)
    ok(True, f"{tag}: back to page 2")
    ok((pm := await pause(page)) < PAUSE_MAX, f"{tag}: scan.tif longest main-thread task {pm:.0f} ms")
    await back_to_list(page, wide)

    # A page stored turned (orientation 6) shows upright: 400 × 200 stored, 200 × 400 drawn.
    await open_file(page, "turned.tif")
    px = await drawn(page)
    ok(px[:2] == [200, 400], f"{tag}: turned.tif drawn upright 200 × 400 ({px[:2]})")
    await back_to_list(page, wide)

    # HEIC.
    await open_file(page, "photo.heic")
    px = await drawn(page)
    ok(px[:2] == [1600, 1200] and px[4] > 120 and px[2] < 90, f"{tag}: photo.heic drawn 1600 × 1200, blue at the middle ({px})")
    ok(names("heic-") and names("heic.worker") and names("libheif"), f"{tag}: the heic chunk, worker and wasm load with it ({names('heic') + names('libheif')})")
    ok(not await page.get_by_role("group", name="Pages").count(), f"{tag}: one image, no page switch")
    await page.screenshot(path=str(OUT / f"{tag}-3-heic.png"))
    ok((pm := await pause(page)) < PAUSE_MAX, f"{tag}: photo.heic longest main-thread task {pm:.0f} ms")
    await back_to_list(page, wide)

    # Files that cannot be shown: plain words, the download, no frozen page.
    cases = [("broken.tif", "may be broken"), ("many-pages.tif", "Too many pages"), ("huge-size.heic", "20,000 × 20,000 pixels")]
    if how == "projects":
        cases += [("one.tif", None), ("big.tif", "Files over 50 MiB"), ("huge-size.tif", "100,000 × 100,000 pixels"), ("loop.tif", "may be broken"),
                  ("broken.heic", "may be broken"), ("cut.heic", "may be broken"), ("large.tif", "Too large to show"), ("bomb.tif", None),
                  ("fax.tif", None), ("cmyk.tif", None), ("fax-zeros.tif", None), ("tables-sof.tif", "20,000 × 20,000 pixels")]
    for name, want in cases:
        await pause(page)  # from here: this file only
        await open_file(page, name)
        if want is None:  # shows: a large deflate page, and the bomb, cut to its own size
            px = await drawn(page)
            ok(px[0] > 0, f"{tag}: {name} drawn {px[:2]}")
        else:
            el = page.locator("[data-viewer-state]").first
            await el.wait_for(timeout=40_000)
            s = (await el.inner_text()).replace("\n", " / ")
            dl = page.locator("[data-viewer-state] a[download]")
            href = await dl.first.get_attribute("href") if await dl.count() else None
            ok(want in s and href and "/api/files/download" in href and name in href, f"{tag}: {name} → \"{s}\", download {bool(href)}")
            ok(not await page.locator("[aria-label='Show the actual size'], [aria-label='Fit to the pane']").count(), f"{tag}: {name} hides the fit switch")
        ok((pm := await pause(page)) < PAUSE_MAX, f"{tag}: {name} longest main-thread task {pm:.0f} ms")
        await page.screenshot(path=str(OUT / f"{tag}-4-{name}.png"))
        await back_to_list(page, wide)
    ok(not errors, f"{tag}: no page errors {errors[:3]}")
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
