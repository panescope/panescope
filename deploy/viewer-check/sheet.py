"""Headless check of the Excel viewer: an invented workbook of two sheets shown as a table, a tab per
sheet, number formats applied, a cell holding HTML shown as its text; a workbook that unpacks past
200 MiB, one over 20 MiB and a broken one end in "cannot show" with the download; the reader's chunk
and worker load only for an .xlsx. run.sh drives it (third argument "sheet").

    sheet.py samples ROOTS_DIR                     invented files under ROOTS_DIR/{projects,other}
    sheet.py run BASE_URL DEV_ENV OUT_DIR ROOTS_DIR

Both the Projects file explorer and the Files view, at 1440 and 390 px, in the light and the dark
theme. Screenshots go to OUT_DIR; exit 1 on any failed line.
"""
import asyncio
import os
import pathlib
import random
import re
import shutil
import sys
import zipfile
from xml.sax.saxutils import escape, quoteattr

results: list[tuple[bool, str]] = []
DIR = "projects/demo-media/sheets"
HTML = '<img src="https://example.invalid/x.png" onerror="window.__hit=1"><b>bold</b><script>window.__hit=2</script>'
CITIES = ["Avalon", "Brightwater", "Cobalt Bay", "Dunmore", "Eastvale"]
NS = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def col(i: int) -> str:
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def write_xlsx(path: pathlib.Path, sheets: list[tuple[str, list[list]]]) -> None:
    """A minimal workbook: str cells as shared strings, (number, style) or numbers as values."""
    strings: list[str] = []
    index: dict[str, int] = {}

    def cell(r: int, c: int, v) -> str:
        ref = f"{col(c)}{r + 1}"
        if isinstance(v, str):
            if v not in index:
                index[v] = len(strings)
                strings.append(v)
            return f'<c r="{ref}" t="s"><v>{index[v]}</v></c>'
        num, style = v if isinstance(v, tuple) else (v, 0)
        return f'<c r="{ref}" s="{style}"><v>{num}</v></c>'

    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("_rels/.rels", f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="{REL}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        rels = [f'<Relationship Id="rId{i + 1}" Type="{REL}/worksheet" Target="worksheets/sheet{i + 1}.xml"/>' for i in range(len(sheets))]
        rels += [f'<Relationship Id="rS" Type="{REL}/sharedStrings" Target="sharedStrings.xml"/>', f'<Relationship Id="rT" Type="{REL}/styles" Target="styles.xml"/>']
        z.writestr("xl/_rels/workbook.xml.rels", f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{"".join(rels)}</Relationships>')
        names = "".join(f'<sheet name={quoteattr(n)} sheetId="{i + 1}" r:id="rId{i + 1}"/>' for i, (n, _) in enumerate(sheets))
        z.writestr("xl/workbook.xml", f'<workbook {NS} xmlns:r="{REL}"><sheets>{names}</sheets></workbook>')
        for i, (_, rows) in enumerate(sheets):
            data = "".join(f'<row r="{r + 1}">' + "".join(cell(r, c, v) for c, v in enumerate(row)) + "</row>" for r, row in enumerate(rows))
            z.writestr(f"xl/worksheets/sheet{i + 1}.xml", f"<worksheet {NS}><sheetData>{data}</sheetData></worksheet>")
        z.writestr("xl/styles.xml", f'<styleSheet {NS}><numFmts count="1"><numFmt numFmtId="164" formatCode="0.0%"/></numFmts>'
                   '<cellXfs count="4"><xf numFmtId="0"/><xf numFmtId="164"/><xf numFmtId="14"/><xf numFmtId="4"/></cellXfs></styleSheet>')
        z.writestr("xl/sharedStrings.xml", f'<sst {NS}>' + "".join(f"<si><t>{escape(s)}</t></si>" for s in strings) + "</sst>")


def make_samples(roots: pathlib.Path) -> None:
    d = roots / DIR
    d.mkdir(parents=True, exist_ok=True)
    rnd = random.Random(11)
    people = [["id", "city", "share", "joined", "amount"]]
    for i in range(1, 251):
        people.append([i, rnd.choice(CITIES), (rnd.randint(0, 1000) / 1000, 1), (44927 + i, 2), (rnd.randint(-500000, 9000000) / 100, 3)])
    people[3][1] = HTML
    write_xlsx(d / "book.xlsx", [("People", people), ("Totals", [["city", "count"]] + [[c, sum(1 for r in people[1:] if r[1] == c)] for c in CITIES])])
    # A real zip whose sheet unpacks to 201 MiB (its directory says so honestly).
    with zipfile.ZipFile(d / "bomb.xlsx", "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        z.writestr("xl/workbook.xml", f"<workbook {NS}/>")
        with z.open("xl/worksheets/sheet1.xml", "w", force_zip64=False) as f:
            chunk = b" " * (1 << 20)
            for _ in range(201):
                f.write(chunk)
    (d / "huge.xlsx").write_bytes(random.Random(3).randbytes(21 * 1024 * 1024))
    (d / "broken.xlsx").write_bytes(b"PK\x03\x04" + random.Random(5).randbytes(4000))
    (d / "notes.txt").write_text("just text\n")
    other = roots / "other/sheets"
    other.mkdir(parents=True, exist_ok=True)
    for n in ("book.xlsx", "bomb.xlsx", "huge.xlsx", "broken.xlsx"):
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


async def open_file(page, name: str) -> None:
    await page.get_by_role("list", name="Folder contents").get_by_text(name, exact=True).first.click()
    await page.wait_for_function("n => new URLSearchParams(location.search).get('file')?.endsWith(n)", arg=name)


async def back_to_list(page, wide: bool) -> None:
    if not wide:
        await page.get_by_role("button", name="Close file").click()


async def cannot(page) -> str:
    s = page.locator("[data-viewer-state]")
    await s.wait_for(timeout=15_000)
    has_dl = await s.locator("a[download]").count() == 1
    return (await s.inner_text()) + (" [download]" if has_dl else " [no download]")


async def run(width: int, height: int, how: str, scheme: str, p) -> None:
    tag = f"{how}-{width}-{scheme}"
    wide = width >= 1024
    browser = await p.chromium.launch(executable_path=CHROME)
    ctx = await browser.new_context(viewport={"width": width, "height": height}, color_scheme=scheme,
                                    extra_http_headers={"X-Panescope-Secret": SECRET, "X-Auth-Email": "dev@localhost"})
    page = await ctx.new_page()
    urls: list[str] = []
    ctx.on("request", lambda r: urls.append(r.url))  # the page and its workers
    js = lambda: [u.rsplit("/", 1)[-1] for u in urls if u.endswith(".js")]  # noqa: E731
    sheetjs = lambda: [f for f in js() if f.startswith("sheet-") or f.startswith("sheet.worker") or f.startswith("book-")]  # noqa: E731
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))

    if how == "projects":
        await page.goto(BASE + "/projects")
        await page.get_by_text("demo-media", exact=True).first.click()
        await page.get_by_role("link", name="Browse files").first.click()
        await page.wait_for_url("**/files**")
        await page.get_by_role("list", name="Folder contents").get_by_text("sheets", exact=True).first.click()
    else:
        await page.goto(BASE + "/files?root=other&path=sheets")
    await page.get_by_role("list", name="Folder contents").get_by_text("book.xlsx", exact=True).wait_for()
    ok(not sheetjs(), f"{tag}: no sheet chunk or worker before a workbook is opened")
    if how == "projects":
        await open_file(page, "notes.txt")
        await page.locator(".cm-editor").wait_for()
        ok(not sheetjs(), f"{tag}: a text file loads no sheet chunk")
        await back_to_list(page, wide)

    await open_file(page, "book.xlsx")
    await page.locator("[data-viewer=sheet] [data-viewer=table] tbody tr").first.wait_for(timeout=15_000)
    got = sheetjs()
    ok(any(f.startswith("sheet-") for f in got) and any(f.startswith("sheet.worker") for f in got) and not any(f.startswith("book-") for f in got),
       f"{tag}: the sheet chunk and its worker load with a workbook, the page-thread reader does not ({got})")
    tabs = await page.eval_on_selector_all('[data-viewer=sheet] [role="tab"]', "ts => ts.map(t => [t.textContent, t.getAttribute('aria-selected')])")
    ok(tabs == [["People", "true"], ["Totals", "false"]], f"{tag}: a tab per sheet {tabs}")
    heads = await page.eval_on_selector_all("[data-viewer=table] thead th", "hs => hs.map(h => h.textContent)")
    ok(heads == ["#", "id", "city", "share", "joined", "amount"], f"{tag}: header {heads}")
    count = await page.locator("[data-table-count]").inner_text()
    ok(count == "250 rows · 5 columns", f"{tag}: row count \"{count}\"")
    first = await page.eval_on_selector_all("[data-viewer=table] tbody tr:first-child td", "ts => ts.slice(1).map(t => t.textContent)")
    ok(first[0] == "1" and re.fullmatch(r"\d+\.\d%", first[2]) and first[3] == "1/2/2023" and re.fullmatch(r"-?\d{1,3}(,\d{3})*\.\d\d", first[4]),
       f"{tag}: number formats applied {first}")
    cell = await page.evaluate("() => [...document.querySelectorAll('[data-viewer=table] tbody td')].map(t => t.textContent).find(t => t.includes('onerror'))")
    nodes = await page.evaluate("() => document.querySelectorAll('[data-viewer=table] tbody img, [data-viewer=table] tbody b, [data-viewer=table] tbody script').length")
    hit = await page.evaluate("() => window.__hit ?? null")
    ok(cell == HTML and nodes == 0 and hit is None, f"{tag}: a cell holding HTML shows as its text (elements {nodes}, script ran {hit})")
    ok(await page.locator('[aria-label="Delimiter"]').count() == 0, f"{tag}: no delimiter choice for a sheet")
    await page.locator("[data-viewer=table] thead button", has_text="amount").click()
    await page.wait_for_function("() => document.querySelector('[data-viewer=table] thead th:nth-child(6)').getAttribute('aria-sort') === 'ascending'")
    await page.wait_for_timeout(150)
    am = await page.eval_on_selector_all("[data-viewer=table] tbody tr", "rs => rs.map(r => r.children[5].textContent)")
    nums = [float(x.replace(",", "")) for x in am]
    ok(nums == sorted(nums) and nums[0] < 0, f"{tag}: sorted by a formatted number column ({am[:3]}…)")
    await page.screenshot(path=str(OUT / f"{tag}-1-people.png"))
    downloads = sum(1 for u in urls if "/api/files/download" in u and "book.xlsx" in u)
    await page.get_by_role("tab", name="Totals").click()
    await page.wait_for_function("() => document.querySelector('[data-table-count]')?.textContent === '5 rows · 2 columns'")
    heads = await page.eval_on_selector_all("[data-viewer=table] thead th", "hs => hs.map(h => h.textContent)")
    again = sum(1 for u in urls if "/api/files/download" in u and "book.xlsx" in u)
    ok(heads == ["#", "city", "count"] and downloads == 1 and again == 1, f"{tag}: the second sheet {heads}, the workbook fetched once ({downloads}, {again})")
    await page.screenshot(path=str(OUT / f"{tag}-2-totals.png"))
    await back_to_list(page, wide)

    await open_file(page, "bomb.xlsx")
    s = await cannot(page)
    ok("unpacks to more than 200 MiB" in s and s.endswith("[download]"), f"{tag}: a zip that unpacks past 200 MiB is refused: {s!r}")
    await page.screenshot(path=str(OUT / f"{tag}-3-bomb.png"))
    await back_to_list(page, wide)

    await open_file(page, "huge.xlsx")
    s = await cannot(page)
    fetched = [u for u in urls if "huge.xlsx" in u and "/api/files/download" in u]
    ok("Too large to show" in s and "Files over 20 MiB" in s and s.endswith("[download]") and not fetched, f"{tag}: over 20 MiB: {s!r}, not fetched ({len(fetched)})")
    await back_to_list(page, wide)

    await open_file(page, "broken.xlsx")
    s = await cannot(page)
    ok("Cannot show this file" in s and s.endswith("[download]"), f"{tag}: a broken workbook: {s!r}")
    await page.screenshot(path=str(OUT / f"{tag}-4-broken.png"))
    outside = sorted({u for u in urls if not u.startswith(BASE) and not u.startswith("blob:") and not u.startswith("data:")})
    ok(not outside, f"{tag}: no request outside the panel {outside[:3]}")
    ok(not errors, f"{tag}: no page errors {errors[:2]}")
    await browser.close()


async def main() -> int:
    async with async_playwright() as p:
        for how in ("projects", "files"):
            for w, h in ((1440, 900), (390, 844)):
                for scheme in ("light", "dark"):
                    await run(w, h, how, scheme, p)
    bad = [w for good, w in results if not good]
    print(f"\n{len(results) - len(bad)} of {len(results)} passed")
    return 1 if bad else 0


raise SystemExit(asyncio.run(main()))
