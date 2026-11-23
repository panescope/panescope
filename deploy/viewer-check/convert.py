"""Headless check of the old Office files: an invented .doc converted on the server (LibreOffice in the
sandbox) and shown in the Word viewer's sandboxed frame, also under a name that looks like an option;
an .xls shown as a table when LibreOffice has Calc, else the page names what to install; a broken .doc
and one over 50 MiB end in "cannot show" with the download; the converter's chunk loads only for these
files; a request that goes away ends its converter. run.sh drives it (third argument "convert").

    convert.py samples ROOTS_DIR                     invented files under ROOTS_DIR/{projects,other}
    convert.py run BASE_URL DEV_ENV OUT_DIR ROOTS_DIR

Both the Projects file explorer and the Files view, at 1440 and 390 px, in the light and the dark
theme. Screenshots go to OUT_DIR; exit 1 on any failed line. Needs LibreOffice (with Writer) and
bwrap on this machine for the samples and the conversions.
"""
import asyncio
import http.client
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

results: list[tuple[bool, str]] = []
DIR = "projects/demo-media/office"
TEXT = "Invented report for the viewer check"
HTML = f"""<html><body><h1>{TEXT}</h1><p>Avalon counts 3; <b>bold</b> and &lt;script&gt;window.__hit=1&lt;/script&gt; as text.</p>
<table border="1"><tr><td>city</td><td>count</td></tr><tr><td>Cobalt Bay</td><td>5</td></tr></table></body></html>"""
CSV = "city,count\nAvalon,3\nCobalt Bay,5\nDunmore,8\n"


def soffice(src: pathlib.Path, to: str) -> pathlib.Path | None:
    """Our own invented input, converted by LibreOffice outside the sandbox (only to make samples)."""
    with tempfile.TemporaryDirectory() as prof:
        subprocess.run([shutil.which("soffice") or "soffice", f"-env:UserInstallation=file://{prof}", "--headless",
                        "--convert-to", to, "--outdir", str(src.parent), str(src)],
                       capture_output=True, timeout=120, env={"PATH": "/usr/bin:/bin", "HOME": prof})
    out = src.with_suffix("." + to.split(":")[0])
    return out if out.exists() else None


def make_samples(roots: pathlib.Path) -> None:
    d = roots / DIR
    d.mkdir(parents=True, exist_ok=True)
    (d / "report.html").write_text(HTML)
    doc = soffice(d / "report.html", "doc:MS Word 97")
    if doc is None:
        raise SystemExit("convert.py: LibreOffice could not make the .doc sample")
    (d / "report.html").unlink()
    shutil.copy(doc, d / "--outdir=x.doc")
    (d / "book.csv").write_text(CSV)
    xls = soffice(d / "book.csv", "xls:MS Excel 97")
    (d / "book.csv").unlink()
    if xls is None:  # no Calc here: an .xls the server cannot read without it
        (d / "book.xls").write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 2000)
    # A compound-file signature and nothing after it (random bytes would be read as plain text).
    (d / "broken.doc").write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 600)
    with open(d / "huge.doc", "wb") as f:
        f.truncate(50 * 1024 * 1024 + 1)
    (d / "notes.txt").write_text("just text\n")
    other = roots / "other/office"
    other.mkdir(parents=True, exist_ok=True)
    for n in ("report.doc", "book.xls", "broken.doc", "huge.doc"):
        shutil.copy(d / n, other / n)
    shutil.copy(d / "report.doc", other / "abort.doc")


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


def ok(cond: bool, what: str) -> None:
    results.append((bool(cond), what))
    print(("PASS " if cond else "FAIL ") + what, flush=True)


def instance() -> dict:
    req = urllib.request.Request(BASE + "/api/instance?recheck=1", headers=HEADERS)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def converters() -> list[str]:
    """Processes converting right now (their command line names the fixed input)."""
    out = []
    for pid in os.listdir("/proc"):
        if pid.isdigit():
            try:
                cmd = pathlib.Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
            except OSError:
                continue
            if "/in/input." in cmd and ("soffice" in cmd or "bwrap" in cmd):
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


async def run(width: int, height: int, how: str, scheme: str, p, calc: bool) -> None:
    tag = f"{how}-{width}-{scheme}"
    wide = width >= 1024
    browser = await p.chromium.launch(executable_path=CHROME)
    ctx = await browser.new_context(viewport={"width": width, "height": height}, color_scheme=scheme, extra_http_headers=HEADERS)
    page = await ctx.new_page()
    urls: list[str] = []
    ctx.on("request", lambda r: urls.append(r.url))
    js = lambda: [u.rsplit("/", 1)[-1] for u in urls if u.endswith(".js")]  # noqa: E731
    convjs = lambda: [f for f in js() if f.startswith("convert-")]  # noqa: E731
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))

    if how == "projects":
        await page.goto(BASE + "/projects")
        await page.get_by_text("demo-media", exact=True).first.click()
        await page.get_by_role("link", name="Browse files").first.click()
        await page.wait_for_url("**/files**")
        await page.get_by_role("list", name="Folder contents").get_by_text("office", exact=True).first.click()
    else:
        await page.goto(BASE + "/files?root=other&path=office")
    await page.get_by_role("list", name="Folder contents").get_by_text("report.doc", exact=True).wait_for()
    ok(not convjs(), f"{tag}: no converter chunk before an old Office file is opened")
    if how == "projects":
        await open_file(page, "notes.txt")
        await page.locator(".cm-editor").wait_for()
        ok(not convjs(), f"{tag}: a text file loads no converter chunk")
        await back_to_list(page, wide)

    names = ["report.doc"] + (["--outdir=x.doc"] if how == "projects" else [])
    for name in names:
        t0 = time.monotonic()
        await open_file(page, name)
        frame = page.locator("[data-converted=docx] iframe[data-viewer=docx]")
        await frame.wait_for(timeout=90_000)
        took = time.monotonic() - t0
        sandbox_attr = await frame.get_attribute("sandbox")
        doc = await frame.get_attribute("srcdoc") or ""
        conv = [u for u in urls if "/api/files/convert" in u]
        dl = [u for u in urls if "/api/files/download" in u and ".doc" in u]
        ok(sandbox_attr == "" and TEXT in doc and "Cobalt Bay" in doc and "<script>" not in doc and not dl,
           f"{tag}: {name} converted and shown in the Word viewer's empty-sandbox frame in {took:.1f} s "
           f"({len(conv)} convert requests, {len(dl)} downloads)")
        ok(bool(convjs()), f"{tag}: the converter chunk loads with an old Office file ({convjs()})")
        hit = await page.evaluate("() => window.__hit ?? null")
        ok(hit is None, f"{tag}: nothing in the document ran ({hit})")
        await page.screenshot(path=str(OUT / f"{tag}-1-{name.strip('-')[:12]}.png"))
        await back_to_list(page, wide)

    await open_file(page, "book.xls")
    if calc:
        await page.locator("[data-converted=sheet] [data-viewer=table] tbody tr").first.wait_for(timeout=90_000)
        cells = await page.eval_on_selector_all("[data-viewer=table] tbody td", "ts => ts.map(t => t.textContent)")
        ok("Cobalt Bay" in cells, f"{tag}: the .xls converted and shown as a table {cells[:6]}")
    else:
        s = await cannot(page)
        box = await page.locator("[data-missing=libreoffice]").inner_text() if await page.locator("[data-missing=libreoffice]").count() else ""
        ok("Old Excel files (.xls)" in s and "libreoffice-calc" in box and "Calc" in box and s.endswith("[download]"),
           f"{tag}: without LibreOffice Calc the page names what to install, with the download: {s[:160]!r}")
    await page.screenshot(path=str(OUT / f"{tag}-2-xls.png"))
    await back_to_list(page, wide)

    await open_file(page, "broken.doc")
    s = await cannot(page)
    ok("LibreOffice could not convert it" in s and s.endswith("[download]"), f"{tag}: a broken .doc: {s!r}")
    await page.screenshot(path=str(OUT / f"{tag}-3-broken.png"))
    await back_to_list(page, wide)

    await open_file(page, "huge.doc")
    s = await cannot(page)
    fetched = [u for u in urls if "huge.doc" in u and ("/api/files/convert" in u or "/api/files/download" in u)]
    ok("Files over 50 MiB" in s and s.endswith("[download]") and not fetched, f"{tag}: over 50 MiB: {s!r}, not sent ({len(fetched)})")
    outside = sorted({u for u in urls if not u.startswith(BASE) and not u.startswith("blob:") and not u.startswith("data:") and u != "about:srcdoc"})
    ok(not outside, f"{tag}: no request outside the panel {outside[:3]}")
    ok(not errors, f"{tag}: no page errors {errors[:2]}")
    await browser.close()


def abort_check() -> None:
    """A conversion whose request goes away is killed (the route checks every second)."""
    u = urllib.parse.urlsplit(BASE)
    conn = http.client.HTTPConnection(u.hostname, u.port, timeout=10)
    conn.request("GET", "/api/files/convert?root=other&path=office%2Fabort.doc", headers=HEADERS)
    seen: list[str] = []
    for _ in range(60):  # until the converter runs
        seen = converters()
        if seen:
            break
        time.sleep(0.05)
    conn.close()  # the request goes away
    time.sleep(3.0)
    left = converters()
    ok(bool(seen) and not left, f"abort: the converter ended after its request went away (running at the abort: {len(seen)}, after 3 s: {left})")


async def main() -> int:
    feats = instance()["features"]
    calc = ".xls" in (feats.get("libreoffice", {}).get("formats") or [])
    ok(feats.get("bwrap", {}).get("ok") is True, f"the sandbox works here: {feats.get('bwrap')}")
    print(f"LibreOffice: {feats.get('libreoffice')}", flush=True)
    async with async_playwright() as p:
        for how in ("projects", "files"):
            for w, h in ((1440, 900), (390, 844)):
                for scheme in ("light", "dark"):
                    await run(w, h, how, scheme, p, calc)
    abort_check()
    ok(not converters(), f"no converter left running ({converters()})")
    bad = [w for good, w in results if not good]
    print(f"\n{len(results) - len(bad)} of {len(results)} passed")
    return 1 if bad else 0


raise SystemExit(asyncio.run(main()))
