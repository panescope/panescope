"""Headless check of the videos the browser cannot play: an .mkv (VP9 video and opus sound, copied), an .avi and an
.mp4 whose codec the browser lacks (encoded to H.264 and AAC), all through ffmpeg in the sandbox, played
and seeked with the page's own bar; a broken file and a playlist naming another file end in "cannot
show" with the download; the video chunk loads only for these files; a new start on a player replaces
its stream, a third player while two play gets a plain "busy" note and plays on "Try again" once a slot
is free, a paused player's stream is ended after 60 s and asked again on play, leaving a file leaves no
ffmpeg running, and the backend logs no ERROR line meanwhile. run.sh drives it (third argument "video").

    video.py samples ROOTS_DIR                     invented files under ROOTS_DIR/{projects,other}
    video.py run BASE_URL DEV_ENV OUT_DIR ROOTS_DIR

Both the Projects file explorer and the Files view, at 1440 and 390 px, in Playwright's Chromium: where
it reports H.264 (newer builds do) the encoded files must play, else they must end in "this browser does
not play". The installed Google Chrome (PANESCOPE_H264_CHROME, default /usr/bin/google-chrome) plays
them once more at desktop width when it is there.
Screenshots go to OUT_DIR; exit 1 on any failed line. Needs ffmpeg and bwrap on this machine.
"""
import asyncio
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time
import urllib.request

results: list[tuple[bool, str]] = []
DIR = "projects/demo-media/video"


def make_samples(roots: pathlib.Path) -> None:
    """Invented videos from ffmpeg's own test sources (the check's tool, outside the product)."""
    d = roots / DIR
    d.mkdir(parents=True, exist_ok=True)

    def ff(*a: str) -> None:
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", *a], check=True, timeout=600)

    ff("-t", "90", "-c:v", "libvpx-vp9", "-b:v", "600k", "-deadline", "realtime", "-cpu-used", "8", "-g", "50",
       "-c:a", "libopus", "-b:a", "64k", str(d / "clip.mkv"))
    ff("-t", "90", "-c:v", "mpeg4", "-q:v", "5", "-g", "50", "-c:a", "libmp3lame", str(d / "clip.avi"))
    # MPEG-2 video and no sound: no browser plays it, and with nothing it can play it reports an error
    # (with a sound it would play the sound alone, which the page does not guess at)
    ff("-t", "30", "-map", "0:v", "-c:v", "mpeg2video", "-q:v", "5", str(d / "odd.mp4"))
    (d / "broken.mkv").write_bytes(os.urandom(300_000))
    (d / "list.mkv").write_text("#EXTM3U\n#EXT-X-TARGETDURATION:90\n#EXTINF:90,\nclip.mkv\n#EXT-X-ENDLIST\n")
    (d / "notes.txt").write_text("not a video\n")
    other = roots / "other/video"
    other.mkdir(parents=True, exist_ok=True)
    for n in ("clip.mkv", "clip.avi", "broken.mkv", "notes.txt"):
        shutil.copy(d / n, other / n)
    # larger than a browser buffers ahead (~100 MB): its ffmpeg waits on the browser, so it keeps running
    ff("-t", "400", "-c:v", "libvpx-vp9", "-b:v", "2M", "-minrate", "2M", "-maxrate", "2M", "-deadline", "realtime",
       "-cpu-used", "8", "-row-mt", "1", "-threads", "8", "-g", "50", "-c:a", "libopus", "-b:a", "64k", str(other / "long.mkv"))


if sys.argv[1:2] == ["samples"]:
    make_samples(pathlib.Path(sys.argv[2]))
    raise SystemExit(0)

from playwright.async_api import async_playwright  # noqa: E402

BASE, DEV_ENV, OUT, ROOTS = sys.argv[2], pathlib.Path(sys.argv[3]), pathlib.Path(sys.argv[4]), pathlib.Path(sys.argv[5])
OUT.mkdir(parents=True, exist_ok=True)
SECRET = next(ln.split("=", 1)[1] for ln in DEV_ENV.read_text().splitlines() if ln.startswith("PANESCOPE_SECRET="))
HEADERS = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "dev@localhost"}
_pw = sorted((pathlib.Path.home() / ".cache/ms-playwright").glob("chromium-*/chrome-linux*/chrome"))
CHROMIUM = os.environ.get("PANESCOPE_CHROME") or (str(_pw[-1]) if _pw else None)
_gc = os.environ.get("PANESCOPE_H264_CHROME", "/usr/bin/google-chrome")
CHROME = _gc if os.path.exists(_gc) else None


def ok(cond: bool, what: str) -> None:
    results.append((bool(cond), what))
    print(("PASS " if cond else "FAIL ") + what, flush=True)


def _scopes() -> dict[str, list[int]]:
    """The user manager's transient scopes (every sandbox runs in one) and their processes."""
    with open("/proc/self/cgroup") as f:
        mine = next(ln[3:] for ln in f.read().splitlines() if ln.startswith("0::/"))
    parts = mine.strip("/").split("/")
    i = next(i for i, p in enumerate(parts) if p.startswith("user@"))
    out: dict[str, list[int]] = {}
    for dirpath, dirnames, _ in os.walk(os.path.join("/sys/fs/cgroup", *parts[:i + 1])):
        for d in dirnames:
            if d.startswith("run-") and d.endswith(".scope"):
                try:
                    with open(os.path.join(dirpath, d, "cgroup.procs")) as f:
                        out[os.path.join(dirpath, d)] = [int(x) for x in f.read().split()]
                except OSError:
                    pass
    return out


BEFORE = set(_scopes())


def name(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/status") as f:
            return f.readline().split()[1]
    except (OSError, IndexError):
        return ""


def converters() -> list[int]:
    """ffmpeg and ffprobe in sandbox scopes made since this check began."""
    return [p for s, pids in _scopes().items() if s not in BEFORE for p in pids if name(p) in ("ffmpeg", "ffprobe")]


def leftovers() -> list[int]:
    return [p for s, pids in _scopes().items() if s not in BEFORE for p in pids]


def unsandboxed() -> list[int]:
    """ffmpeg or ffprobe of this user outside any pid namespace (never the product's: it runs them sandboxed)."""
    out = []
    for d in os.listdir("/proc"):
        if d.isdigit() and name(int(d)) in ("ffmpeg", "ffprobe"):
            try:
                with open(f"/proc/{d}/status") as f:
                    st = dict(ln.split(":\t", 1) for ln in f.read().splitlines() if ":\t" in ln)
            except OSError:
                continue
            if st.get("Uid", "").split()[:1] == [str(os.getuid())] and len(st.get("NSpid", "").split()) == 1:
                out.append(int(d))
    return out


async def wait_until(fn, timeout: float, every: float = 0.2) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if fn():
            return True
        await asyncio.sleep(every)
    return bool(fn())


async def open_file(page, n: str) -> None:
    await page.get_by_role("list", name="Folder contents").get_by_text(n, exact=True).first.click()
    await page.wait_for_function("n => new URLSearchParams(location.search).get('file')?.endsWith(n)", arg=n)


async def back_to_list(page, wide: bool) -> None:
    """Leave the file: back to the list on a phone; on a desktop the next file takes the viewer's place."""
    if not wide:
        await page.get_by_role("button", name="Close file").click()
    else:
        await open_file(page, "notes.txt")
    await page.wait_for_function("() => !document.querySelector('[data-viewer=video-stream]')", timeout=10_000)


async def cannot(page) -> str:
    s = page.locator("[data-viewer-state]")
    await s.wait_for(timeout=60_000)
    has_dl = await page.locator("a[download]").count() >= 1
    return (await s.inner_text()).replace("\n", " / ") + (" [download]" if has_dl else " [no download]")


async def player(page) -> dict:
    return await page.evaluate("""() => {
        const p = document.querySelector('[data-viewer=video-stream]'), v = p && p.querySelector('video');
        return p ? { state: p.dataset.state, base: Number(p.dataset.base), pos: Number(p.dataset.position),
                     w: v.videoWidth, t: v.currentTime, src: v.getAttribute('src') } : null; }""")


async def start(page) -> None:
    await page.locator("[data-video-start]").click()
    await page.wait_for_function("""() => { const v = document.querySelector('[data-viewer=video-stream] video');
        return v && v.currentTime > 1 && v.videoWidth > 0; }""", timeout=60_000)


async def seek(page, t: float) -> None:
    await page.evaluate("""t => { const b = document.querySelector('[data-video-seek]');
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(b, String(t));
        b.dispatchEvent(new Event('input', { bubbles: true })); }""", t)
    await page.wait_for_function("""t => { const p = document.querySelector('[data-viewer=video-stream]');
        const v = p.querySelector('video');
        return Math.abs(Number(p.dataset.base) - t) < 5 && v.currentTime > 1 && v.videoWidth > 0; }""", arg=t, timeout=60_000)


async def plays_and_seeks(page, tag: str, n: str, wide: bool) -> None:
    await open_file(page, n)
    await page.locator("[data-viewer=video-stream]").wait_for(timeout=30_000)
    await start(page)
    p = await player(page)
    ok(p["state"] == "playing" and p["w"] > 0 and p["t"] > 1, f"{tag}: {n} plays ({p['w']} px wide, at {p['t']:.1f} s)")
    await seek(page, 61.7)
    p = await player(page)
    src = p["src"] or ""
    ok(56.5 <= p["base"] <= 61.7 and p["pos"] > p["base"] and p["w"] > 0,
       f"{tag}: {n} seeks to 61.7 s: the stream starts at {p['base']} s and plays at {p['pos']:.1f} s")
    ok("/api/files/video/stream" in src and f"start={p['base']}" in src, f"{tag}: {n} plays a stream from where the server said")
    settled = await wait_until(lambda: len(converters()) <= 1, 10)
    ok(settled, f"{tag}: {n} after the seek one ffmpeg runs for this player ({len(converters())})")
    await page.screenshot(path=str(OUT / f"{tag}-{n}.png"))
    await back_to_list(page, wide)
    gone = await wait_until(lambda: not leftovers(), 15)
    ok(gone, f"{tag}: {n} left: nothing of its sandbox runs ({leftovers()})")


async def run(width: int, height: int, how: str, p, exe: str | None, h264: bool) -> None:
    tag = f"{how}-{width}-{'chrome' if h264 else 'chromium'}"
    wide = width >= 1024
    browser = await p.chromium.launch(executable_path=exe, args=["--autoplay-policy=no-user-gesture-required"])
    ctx = await browser.new_context(viewport={"width": width, "height": height}, extra_http_headers=HEADERS)
    page = await ctx.new_page()
    js: list[str] = []
    page.on("request", lambda r: r.url.endswith(".js") and js.append(r.url.rsplit("/", 1)[-1]))
    if how == "projects":
        await page.goto(BASE + "/projects")
        await page.get_by_text("demo-media", exact=True).first.click()
        await page.get_by_role("link", name="Browse files").first.click()
        await page.wait_for_url("**/files**")
        await page.get_by_role("list", name="Folder contents").get_by_text("video", exact=True).first.click()
    else:
        await page.goto(BASE + "/files?root=other&path=video")
    await page.get_by_role("list", name="Folder contents").get_by_text("clip.mkv", exact=True).wait_for()
    ok(not any(f.startswith("video-") for f in js), f"{tag}: the video chunk is not loaded before a video is opened")

    await plays_and_seeks(page, tag, "clip.mkv", wide)  # VP9 video, opus sound: copied
    ok(any(f.startswith("video-") for f in js), f"{tag}: the video chunk loads for an .mkv")
    # newer Playwright Chromium builds report H.264 and AAC: then they must really play the encoded files
    h264 = h264 or await page.evaluate("""() => document.createElement('video')
        .canPlayType('video/mp4; codecs="avc1.640028"') !== ''""")
    if h264:
        await plays_and_seeks(page, tag, "clip.avi", wide)  # MPEG-4 part 2 and MP3: encoded to H.264 and AAC
        if how == "projects":
            await open_file(page, "odd.mp4")  # the browser's own player fails, the converter takes over
            # the browser's own player first: an error sends it to the converter
            await page.wait_for_function("""() => document.querySelector('[data-viewer=video-stream]') ||
                (document.querySelector('[data-viewer=video] video')?.videoWidth > 0)""", timeout=30_000)
            if await page.locator("[data-viewer=video-stream]").count():
                await start(page)
                p_ = await player(page)
                ok(p_["w"] > 0, f"{tag}: odd.mp4 (MPEG-2 video, which the browser lacks) plays through the converter")
            else:
                ok(False, f"{tag}: odd.mp4 played in the browser's own player: the sample does not test the fallback")
            await back_to_list(page, wide)
    else:
        await open_file(page, "clip.avi")
        s = await cannot(page)
        ok("does not play" in s and "H.264" in s and "[download]" in s, f"{tag}: clip.avi in a browser without H.264 → \"{s}\"")
        await back_to_list(page, wide)
    cases = [("broken.mkv", "could not read it")] + ([("list.mkv", "could not read it")] if how == "projects" else [])
    for n, want in cases:
        await open_file(page, n)
        s = await cannot(page)
        ok(want in s and "[download]" in s, f"{tag}: {n} → \"{s}\"")
        await page.screenshot(path=str(OUT / f"{tag}-{n}.png"))
        await back_to_list(page, wide)
    await browser.close()
    ok(await wait_until(lambda: not leftovers(), 15), f"{tag}: nothing left running after the browser closed")


async def limits(p, exe: str | None) -> None:
    """Two players play; a third is refused; a closed tab ends its stream; a paused one is ended after
    60 s and asked again on play."""
    browser = await p.chromium.launch(executable_path=exe, args=["--autoplay-policy=no-user-gesture-required"])
    ctx = await browser.new_context(viewport={"width": 1440, "height": 900}, extra_http_headers=HEADERS)
    pages = []
    for _ in range(3):
        pg = await ctx.new_page()
        await pg.goto(BASE + "/files?root=other&path=video&file=video%2Flong.mkv")
        await pg.locator("[data-viewer=video-stream]").wait_for(timeout=30_000)
        pages.append(pg)
    await start(pages[0])
    await start(pages[1])
    await pages[2].locator("[data-video-start]").click()
    note = pages[2].locator("[data-video-note]")
    await note.wait_for(timeout=60_000)
    s = (await note.inner_text()).replace("\n", " / ")
    ok("busy with two other videos" in s and "broken" not in s and "file" not in s
       and await pages[2].locator("[data-video-retry]").count() == 1
       and await pages[2].locator("[data-viewer-state]").count() == 0,
       f"limits: a third player while two play → a note with Try again, the player kept: \"{s}\"")
    ok(len(converters()) == 2, f"limits: two ffmpeg run ({len(converters())})")
    await pages[1].close()
    ok(await wait_until(lambda: len(converters()) == 1, 10), f"limits: a closed tab ends its ffmpeg ({len(converters())} left)")
    await pages[2].locator("[data-video-retry]").click()  # a slot is free now: Try again plays
    await pages[2].wait_for_function("""() => { const v = document.querySelector('[data-viewer=video-stream] video');
        return v && v.currentTime > 1 && v.videoWidth > 0; }""", timeout=60_000)
    ok(await pages[2].locator("[data-video-note]").count() == 0 and len(converters()) == 2,
       f"limits: Try again after a slot freed plays, the note gone ({len(converters())} ffmpeg)")
    await pages[2].close()
    ok(await wait_until(lambda: len(converters()) == 1, 10), f"limits: that tab closed ends its ffmpeg ({len(converters())} left)")
    pg = pages[0]
    await pg.locator("[data-video-play]").click()  # pause
    before = (await player(pg))["pos"]
    t0 = time.monotonic()
    ended = await wait_until(lambda: not converters(), 100, every=1)
    ok(ended and 55 <= time.monotonic() - t0 <= 95,
       f"limits: a paused player's stream ends after {time.monotonic() - t0:.0f} s of sending nothing")
    await pg.locator("[data-video-play]").click()  # play again: a new stream from where it was
    await pg.wait_for_function("""b => { const p = document.querySelector('[data-viewer=video-stream]');
        return p.dataset.state === 'playing' && Number(p.dataset.position) > b + 0.5; }""", arg=before, timeout=60_000)
    p_ = await player(pg)
    ok(p_["base"] <= before + 0.1 and p_["pos"] > before, f"limits: play after the pause goes on from {before:.1f} s (now {p_['pos']:.1f} s)")
    await browser.close()
    ok(await wait_until(lambda: not leftovers(), 15), f"limits: nothing left running ({leftovers()})")


def instance() -> dict:
    req = urllib.request.Request(BASE + "/api/instance?recheck=1", headers=HEADERS)
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


async def main() -> int:
    feats = instance()["features"]
    ok(feats.get("bwrap", {}).get("ok") is True and feats.get("ffmpeg", {}).get("ok") is True,
       f"the sandbox and ffmpeg work here: {feats.get('bwrap')} {feats.get('ffmpeg')}")
    async with async_playwright() as p:
        for how in ("projects", "files"):
            for w, h in ((1440, 900), (390, 844)):
                await run(w, h, how, p, CHROMIUM, False)
        if CHROME:  # the desktop browser most people use: once, desktop width
            await run(1440, 900, "projects", p, CHROME, True)
        await limits(p, CHROMIUM)
    ok(unsandboxed() == [], f"no ffmpeg or ffprobe ran outside a sandbox ({unsandboxed()})")
    log = OUT / "backend.log"  # run.sh sends the dev backend's output there
    errors = [l for l in log.read_text(errors="replace").splitlines() if l.startswith("ERROR")] if log.exists() else ["no backend.log"]
    ok(not errors, f"the backend logged no ERROR line over replaced, closed and idle-ended streams ({errors[:3]})")
    bad = [w for good, w in results if not good]
    print(f"\n{len(results) - len(bad)} of {len(results)} passed")
    return 1 if bad else 0


raise SystemExit(asyncio.run(main()))
