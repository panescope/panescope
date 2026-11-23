"""Headless check of the file viewer: images (fit / actual size), video and audio on /raw with
ranges, and the "cannot show" state with the download. run.sh drives it.

    check.py samples ROOTS_DIR                     invented files under ROOTS_DIR/{projects,other}
    check.py run BASE_URL DEV_ENV OUT_DIR ROOTS_DIR

The Projects file explorer is reached from /projects ("Browse files" on demo-media), the Files
view on the second root ("other"); each at 1440 and 390 px. Playwright's Chromium has no H.264,
so the video is WebM (VP8 with opus sound). Screenshots go to OUT_DIR; exit 1 on any failed line.
"""
import asyncio
import json
import os
import pathlib
import shutil
import subprocess
import sys

results: list[tuple[bool, str]] = []
MEDIA = "projects/demo-media/media"


def make_samples(roots: pathlib.Path) -> None:
    """Small invented files, made with ffmpeg and random bytes; the video is long and dense enough
    (90 s, ~45 MB) that a seek near the end must ask for a later range."""
    d = roots / MEDIA
    d.mkdir(parents=True, exist_ok=True)
    ff = ["ffmpeg", "-loglevel", "error", "-y"]

    def lavfi(src: str) -> list[str]:
        return ["-f", "lavfi", "-i", src]

    def run(*a: str, data: bytes | None = None) -> None:
        subprocess.run([*ff, *a], input=data, check=True)

    run(*lavfi("testsrc2=size=1280x720:rate=30"), *lavfi("sine=frequency=440:sample_rate=48000"), "-t", "90",
        "-c:v", "libvpx", "-b:v", "4M", "-deadline", "realtime", "-cpu-used", "8", "-g", "30",
        "-c:a", "libopus", "-b:a", "64k", str(d / "long.webm"))
    run(*lavfi("sine=frequency=660:sample_rate=48000"), "-t", "30", "-c:a", "libopus", "-b:a", "64k", str(d / "tone.opus"))
    run(*lavfi("testsrc2=size=320x240:rate=25"), "-t", "3", "-c:v", "libvpx-vp9", "-b:v", "300k", str(d / "clip.mkv"))
    run(*lavfi("testsrc2=size=320x240:rate=25"), "-t", "3", "-c:v", "mpeg4", str(d / "clip.avi"))
    run(*lavfi("testsrc2=size=2400x1600"), "-frames:v", "1", str(d / "photo.png"))
    # a real PNG over the 20 MiB /raw limit: noise does not compress
    run("-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "3000x3000", "-i", "-", "-frames:v", "1", str(d / "huge.png"),
        data=os.urandom(3000 * 3000 * 3))
    (d / "broken.webm").write_bytes(os.urandom(300_000))
    (d / "data.bin").write_bytes(os.urandom(50_000))
    (d / "paper.pdf").write_bytes(b"%PDF-1.4 invented\n")
    (d / "big.txt").write_text("x" * 3_000_000 + "\n")
    other = roots / "other/media"
    other.mkdir(parents=True, exist_ok=True)
    for n in ("long.webm", "tone.opus", "broken.webm", "clip.mkv", "photo.png"):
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


def ok(cond: bool, what: str) -> None:
    results.append((bool(cond), what))
    print(("PASS " if cond else "FAIL ") + what, flush=True)


async def state_text(page) -> str:
    el = page.locator("[data-viewer-state]")
    await el.first.wait_for(timeout=10_000)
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
    browser = await p.chromium.launch(executable_path=CHROME, args=["--autoplay-policy=no-user-gesture-required"])
    ctx = await browser.new_context(viewport={"width": width, "height": height},
                                    extra_http_headers={"X-Panescope-Secret": SECRET, "X-Auth-Email": "dev@localhost"})
    page = await ctx.new_page()
    js: list[str] = []
    page.on("request", lambda r: r.url.endswith(".js") and js.append(r.url.rsplit("/", 1)[-1]))
    cdp = await ctx.new_cdp_session(page)
    await cdp.send("Network.enable")
    raw: dict[str, dict] = {}

    def on_req(e):
        u = e["request"]["url"]
        if "/api/files/raw" in u:
            raw[e["requestId"]] = {"url": u, "range": e["request"]["headers"].get("Range"), "bytes": 0, "status": None, "cr": None}

    def on_resp(e):
        if e["requestId"] in raw:
            h = {k.lower(): v for k, v in e["response"]["headers"].items()}
            raw[e["requestId"]].update(status=e["response"]["status"], cr=h.get("content-range"))

    def on_data(e):
        if e["requestId"] in raw:
            raw[e["requestId"]]["bytes"] += e.get("encodedDataLength", 0) or e.get("dataLength", 0)

    cdp.on("Network.requestWillBeSent", on_req)
    cdp.on("Network.responseReceived", on_resp)
    cdp.on("Network.dataReceived", on_data)

    # Reach the media folder: the Projects page's "Browse files", or the other root in the Files view.
    if how == "projects":
        await page.goto(BASE + "/projects")
        await page.get_by_text("demo-media", exact=True).first.click()
        await page.get_by_role("link", name="Browse files").first.click()
        await page.wait_for_url("**/files**")
        await page.get_by_role("list", name="Folder contents").get_by_text("media", exact=True).first.click()
    else:
        await page.goto(BASE + "/files?root=other&path=media")
    await page.get_by_role("list", name="Folder contents").get_by_text("long.webm", exact=True).wait_for()
    ok(not any("MediaViewer" in f or "ImageViewer" in f for f in js), f"{tag}: no viewer chunk before a file is opened")
    await page.screenshot(path=str(OUT / f"{tag}-0-list.png"))

    # 1. An image, fit and actual size.
    await open_file(page, "photo.png")
    img = page.locator("[data-viewer=image] img")
    await img.wait_for()
    await page.wait_for_function("() => document.querySelector('[data-viewer=image] img')?.naturalWidth > 0")
    ok(any("ImageViewer" in f for f in js) and not any("MediaViewer" in f for f in js), f"{tag}: the image chunk loads with the image, the media chunk does not")
    box = await img.bounding_box()
    pane = await page.locator("[data-viewer=image]").bounding_box()
    ok(box["width"] <= pane["width"] + 1, f"{tag}: image fits the pane ({box['width']:.0f} <= {pane['width']:.0f} px)")
    await page.screenshot(path=str(OUT / f"{tag}-1-image-fit.png"))
    await page.get_by_role("button", name="Show the actual size").click()
    await page.locator("[data-viewer=image][data-fit=actual]").wait_for()
    box = await img.bounding_box()
    ok(abs(box["width"] - 2400) < 2, f"{tag}: actual size shows 2400 px wide (got {box['width']:.0f})")
    await page.screenshot(path=str(OUT / f"{tag}-1-image-actual.png"))
    await page.get_by_role("button", name="Fit to the pane").click()
    await back_to_list(page, wide)

    # 2. A video plays; seeking far fetches a later Range, not the whole file.
    raw.clear()
    await open_file(page, "long.webm")
    v = page.locator("[data-viewer=video] video")
    await v.wait_for()
    await page.wait_for_function("() => document.querySelector('video')?.readyState >= 1", timeout=20_000)
    dur = await v.evaluate("v => v.duration")
    ok(80 < dur < 100, f"{tag}: video metadata, duration {dur:.1f} s")
    await v.evaluate("v => { v.muted = true; return v.play(); }")
    await page.wait_for_function("() => document.querySelector('video').currentTime > 0.5", timeout=20_000)
    ok(True, f"{tag}: video plays")
    size = (ROOTS / MEDIA / "long.webm").stat().st_size
    await v.evaluate("v => new Promise(r => { v.addEventListener('seeked', r, { once: true }); v.currentTime = 75; })")
    await page.wait_for_function("() => { const v = document.querySelector('video'); return v.currentTime > 75.3 && v.readyState >= 3; }", timeout=20_000)
    t = await v.evaluate("v => v.currentTime")
    await page.screenshot(path=str(OUT / f"{tag}-2-video-seeked.png"))
    await v.evaluate("v => v.pause()")
    reqs = [r for r in raw.values() if "long.webm" in r["url"]]
    starts = [int(r["range"].split("=")[1].split("-")[0]) for r in reqs if r["range"]]
    total = sum(r["bytes"] for r in reqs)
    late = [r for r in reqs if r["range"] and int(r["range"].split("=")[1].split("-")[0]) > size * 0.6 and r["status"] == 206]
    ok(bool(late), f"{tag}: seek to {t:.1f} s asked a later Range with 206 ({[(r['range'], r['status'], r['cr']) for r in reqs]})")
    ok(total < size * 0.8, f"{tag}: bytes fetched {total} of {size} ({100 * total / size:.0f}%)")
    print(json.dumps({"tag": tag, "starts": starts, "total": total, "size": size}), flush=True)
    await back_to_list(page, wide)

    # 3. A sound plays and seeks.
    await open_file(page, "tone.opus")
    a = page.locator("[data-viewer=audio] audio")
    await a.wait_for()
    await page.wait_for_function("() => document.querySelector('audio')?.readyState >= 1", timeout=20_000)
    await a.evaluate("a => a.play()")
    await page.wait_for_function("() => document.querySelector('audio').currentTime > 0.5", timeout=20_000)
    await a.evaluate("a => new Promise(r => { a.addEventListener('seeked', r, { once: true }); a.currentTime = 20; })")
    at = await a.evaluate("a => a.currentTime")
    ok(at >= 20, f"{tag}: audio plays and seeks to {at:.1f} s (duration {await a.evaluate('a => a.duration'):.1f} s)")
    await page.screenshot(path=str(OUT / f"{tag}-3-audio.png"))
    await a.evaluate("a => a.pause()")
    await back_to_list(page, wide)

    # 7. Files that cannot be shown: plain words and the download. A broken video goes to the server's
    # converter, which cannot read it either (mkv and avi that play: video.py).
    cases = [("broken.webm", "ffmpeg could not read it")]
    if how == "projects":
        cases += [("huge.png", "Files over 20 MiB"),
                  ("data.bin", "Binary file"), ("paper.pdf", "The server could not read it"), ("big.txt", "Files over 2 MiB")]
    for name, want in cases:
        await open_file(page, name)
        s = await state_text(page)
        dl = page.locator("a[download]")
        href = await dl.first.get_attribute("href") if await dl.count() else None
        ok(want in s and href and "/api/files/download" in href and name in href, f"{tag}: {name} → \"{s}\", download {bool(href)}")
        await page.screenshot(path=str(OUT / f"{tag}-7-{name}.png"))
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
