"""Headless check of the CSV / TSV table: the delimiter found and changed by hand, the header
switch, colours per column, pages with a row count and "go to row", sort (numbers as numbers),
the header and the row numbers fixed while scrolling, and the Table / Text switch (Text greyed
with its reason over 2 MiB). run.sh drives it (third argument "table").

    table.py samples ROOTS_DIR                     invented files under ROOTS_DIR/{projects,other}
    table.py run BASE_URL DEV_ENV OUT_DIR ROOTS_DIR

Both the Projects file explorer and the Files view, at 1440 and 390 px, in the light and the
dark theme. Screenshots go to OUT_DIR; exit 1 on any failed line.
"""
import asyncio
import os
import pathlib
import random
import shutil
import sys

results: list[tuple[bool, str]] = []
DIR = "projects/demo-media/tables"
CITIES = ["Avalon", "Brightwater", "Cobalt Bay", "Dunmore", "Eastvale", "Fernhill", "Glenrock", "Harrowgate"]


def make_samples(roots: pathlib.Path) -> None:
    """Invented tables: 1 234 rows with quoted fields (a delimiter, doubled quotes, a line break
    inside), a semicolon file, a TSV with a byte order mark, a pipe file, one over 2 MiB, a text file."""
    d = roots / DIR
    d.mkdir(parents=True, exist_ok=True)
    rnd = random.Random(7)
    lines = ["id,name,city,score,note"]
    for i in range(1, 1235):
        note = rnd.choice(["", "plain", '"has, a comma"', '"said ""hi"""', '"two\nlines"'])
        lines.append(f"{i},Item {i:04d},{rnd.choice(CITIES)},{rnd.randint(-50, 2000) / 10},{note}")
    (d / "people.csv").write_text("\n".join(lines) + "\n")
    (d / "semi.csv").write_text("land;wert;anteil\nNord;1,5;10\nSüd;22,25;9\nOst;3;100\n")
    (d / "data.tsv").write_text("﻿key\tvalue\tunit\nalpha\t10\tm\nbeta\t9\tm\ngamma\t100\tkm\n", encoding="utf-8")
    (d / "pipe.csv").write_text("a|b|c\n1|2|3\n4|5|6\n")
    row = "x" * 60
    big = ["n,label,pad"] + [f"{i},row {i},{row}" for i in range(1, 40001)]
    (d / "big.csv").write_text("\n".join(big) + "\n")
    (d / "notes.txt").write_text("just text\n")
    other = roots / "other/tables"
    other.mkdir(parents=True, exist_ok=True)
    for n in ("people.csv", "data.tsv", "big.csv", "semi.csv"):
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


async def table(page):
    t = page.locator("[data-viewer=table]")
    await t.wait_for(timeout=15_000)
    await page.locator("[data-viewer=table] tbody tr").first.wait_for(timeout=15_000)
    return t


async def col(page, i: int) -> list[str]:
    return await page.eval_on_selector_all("[data-viewer=table] tbody tr", f"rs => rs.map(r => r.children[{i + 1}]?.textContent ?? '')")


def contrast(fg: str, bg: str) -> float:
    def lum(rgb):
        ch = [v / 255 for v in rgb]
        ch = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in ch]
        return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2]

    def rgb(s):
        return [int(float(x)) for x in s[s.index("(") + 1:s.index(")")].split(",")[:3]]

    a, b = sorted([lum(rgb(fg)), lum(rgb(bg))], reverse=True)
    return (a + 0.05) / (b + 0.05)


async def run(width: int, height: int, how: str, scheme: str, p) -> None:
    tag = f"{how}-{width}-{scheme}"
    wide = width >= 1024
    browser = await p.chromium.launch(executable_path=CHROME)
    ctx = await browser.new_context(viewport={"width": width, "height": height}, color_scheme=scheme,
                                    extra_http_headers={"X-Panescope-Secret": SECRET, "X-Auth-Email": "dev@localhost"})
    page = await ctx.new_page()
    js: list[str] = []
    page.on("request", lambda r: r.url.endswith(".js") and js.append(r.url.rsplit("/", 1)[-1]))
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    tbl = lambda: [f for f in js if f.startswith("table-") or f.startswith("table.worker")]  # noqa: E731

    if how == "projects":
        await page.goto(BASE + "/projects")
        await page.get_by_text("demo-media", exact=True).first.click()
        await page.get_by_role("link", name="Browse files").first.click()
        await page.wait_for_url("**/files**")
        await page.get_by_role("list", name="Folder contents").get_by_text("tables", exact=True).first.click()
    else:
        await page.goto(BASE + "/files?root=other&path=tables")
    await page.get_by_role("list", name="Folder contents").get_by_text("people.csv", exact=True).wait_for()
    ok(not tbl(), f"{tag}: no table chunk before a table is opened")
    if how == "projects":
        await open_file(page, "notes.txt")
        await page.locator(".cm-editor").wait_for()
        ok(not tbl(), f"{tag}: a text file loads no table chunk")
        await back_to_list(page, wide)

    # The big table: found delimiter, colours, count, pages, sort, go to row, sticky parts.
    await open_file(page, "people.csv")
    t = await table(page)
    ok(any(f.startswith("table-") for f in js) and any(f.startswith("table.worker") for f in js), f"{tag}: the table chunk and its worker load with a CSV ({tbl()})")
    ok(await t.get_attribute("data-delim") == ",", f"{tag}: comma found")
    count = await page.locator("[data-table-count]").inner_text()
    ok(count == "1,234 rows · 5 columns", f"{tag}: row count \"{count}\"")
    rows = await page.locator("[data-viewer=table] tbody tr").count()
    ok(rows == 100, f"{tag}: a page of 100 rows ({rows})")
    heads = await page.eval_on_selector_all("[data-viewer=table] thead th", "hs => hs.map(h => h.textContent)")
    ok(heads == ["#", "id", "name", "city", "score", "note"], f"{tag}: header {heads}")
    colours = await page.eval_on_selector_all("[data-viewer=table] tbody tr:first-child td", "ts => ts.slice(1).map(t => getComputedStyle(t).color)")
    bg = await page.evaluate("() => { let e = document.querySelector('[data-viewer=table] tbody td:nth-child(2)'); while (e && getComputedStyle(e).backgroundColor === 'rgba(0, 0, 0, 0)') e = e.parentElement; return getComputedStyle(e).backgroundColor; }")
    worst = min(contrast(c, bg) for c in colours)
    ok(len(set(colours)) == 5 and worst >= 4.5, f"{tag}: five column colours, lowest contrast {worst:.2f} on {bg}")
    notes = await col(page, 4)
    ok(any("↵" in n for n in notes) and any('said "hi"' in n for n in notes) and any("has, a comma" in n for n in notes), f"{tag}: quoted fields read (comma, doubled quote, line break)")
    await page.screenshot(path=str(OUT / f"{tag}-1-table.png"))

    # Sticky header and row numbers.
    sc = page.locator("[data-viewer=table] > div.overflow-auto")
    await sc.evaluate("e => { e.scrollTop = 1200; e.scrollLeft = 400; }")
    await page.wait_for_timeout(100)
    pos = await page.evaluate("""() => {
      const s = document.querySelector('[data-viewer=table] > div.overflow-auto').getBoundingClientRect();
      const th = document.querySelector('[data-viewer=table] thead th:nth-child(2)').getBoundingClientRect();
      const num = document.querySelector('[data-viewer=table] tbody tr:nth-child(40) td').getBoundingClientRect();
      return { top: th.top - s.top, left: num.left - s.left };
    }""")
    ok(abs(pos["top"]) < 1.5 and abs(pos["left"]) < 1.5, f"{tag}: header and row numbers stay in place while scrolling ({pos})")
    await page.screenshot(path=str(OUT / f"{tag}-2-scrolled.png"))

    # Sort by score: numbers as numbers, then descending.
    await page.locator("[data-viewer=table] thead button", has_text="score").click()
    await page.wait_for_function("() => document.querySelector('[data-viewer=table] thead th:nth-child(5)').getAttribute('aria-sort') === 'ascending'")
    await page.wait_for_timeout(150)
    sc_ = [float(x) for x in await col(page, 3)]
    ok(sc_ == sorted(sc_) and sc_[0] < 0, f"{tag}: score sorted as numbers ({sc_[:4]}…)")
    await page.locator("[data-viewer=table] thead button", has_text="score").click()
    await page.wait_for_function("() => document.querySelector('[data-viewer=table] thead th:nth-child(5)').getAttribute('aria-sort') === 'descending'")
    await page.wait_for_timeout(150)
    sc_ = [float(x) for x in await col(page, 3)]
    ok(sc_ == sorted(sc_, reverse=True), f"{tag}: and descending ({sc_[:3]}…)")
    await page.screenshot(path=str(OUT / f"{tag}-3-sorted.png"))
    await page.locator("[data-viewer=table] thead button", has_text="score").click()  # back to the file's order

    # Pages and go to row.
    await page.get_by_label("Rows per page").select_option("500")
    await page.wait_for_function("() => document.querySelectorAll('[data-viewer=table] tbody tr').length === 500")
    ok(True, f"{tag}: 500 rows per page")
    await page.get_by_role("button", name="Next page").click()
    await page.wait_for_function("() => document.querySelector('[data-table-range]').textContent === '501–1,000 of 1,234'")
    ok(True, f"{tag}: next page 501–1,000")
    await page.get_by_label("Go to row").fill("1200")
    await page.get_by_role("button", name="Go", exact=True).click()
    await page.locator('tr[data-row="1200"]').wait_for()
    rng = await page.locator("[data-table-range]").inner_text()
    vis = await page.locator('tr[data-row="1200"]').is_visible()
    box = await page.locator('tr[data-row="1200"]').bounding_box()
    scb = await sc.bounding_box()
    ok(rng == "1,001–1,234 of 1,234" and vis and scb["y"] <= box["y"] <= scb["y"] + scb["height"], f"{tag}: go to row 1200 → {rng}, row in view")
    await page.screenshot(path=str(OUT / f"{tag}-4-goto.png"))
    await page.get_by_label("Rows per page").select_option("100")

    # The Text view, with the same colours.
    await page.get_by_role("button", name="Text", exact=True).click()
    await page.locator(".cm-editor .cm-tcol0").first.wait_for()
    tc = await page.eval_on_selector_all(".cm-content .cm-line:nth-child(2) [class*=cm-tcol]", "s => s.map(x => getComputedStyle(x).color)")
    ok(tc[:5] == colours, f"{tag}: text view colours match the table's ({len(tc)} fields on line 2)")
    await page.screenshot(path=str(OUT / f"{tag}-5-text.png"))
    await page.get_by_role("button", name="Table", exact=True).click()
    await table(page)
    await back_to_list(page, wide)

    # TSV with a byte order mark, and the header switch.
    await open_file(page, "data.tsv")
    t = await table(page)
    heads = await page.eval_on_selector_all("[data-viewer=table] thead th", "hs => hs.map(h => h.textContent)")
    ok(await t.get_attribute("data-delim") == "\t" and heads[1] == "key", f"{tag}: TSV, tab found, the byte order mark dropped ({heads})")
    await page.get_by_label("First row is the header").uncheck()
    await page.wait_for_function("() => document.querySelector('[data-table-count]').textContent.startsWith('4 rows')")
    first = (await col(page, 0))[0]
    ok(first == "key", f"{tag}: header off, the first row is data ({first})")
    await page.get_by_label("First row is the header").check()
    await back_to_list(page, wide)

    # Semicolon found; the delimiter changed by hand.
    await open_file(page, "semi.csv")
    t = await table(page)
    ok(await t.get_attribute("data-delim") == ";", f"{tag}: semicolon found")
    await page.get_by_label("Delimiter").select_option(",")
    await page.wait_for_function("() => document.querySelector('[data-viewer=table]').dataset.delim === ','")
    cnt = await page.locator("[data-table-count]").inner_text()
    ok(cnt.endswith("2 columns"), f"{tag}: comma by hand → {cnt}")
    await page.screenshot(path=str(OUT / f"{tag}-6-semi-by-hand.png"))
    await back_to_list(page, wide)

    if how == "projects":
        await open_file(page, "pipe.csv")
        t = await table(page)
        ok(await t.get_attribute("data-delim") == "|", f"{tag}: pipe found")
        await back_to_list(page, wide)

    # Over 2 MiB: the table reads /download; Text is greyed with its reason.
    await open_file(page, "big.csv")
    await table(page)
    cnt = await page.locator("[data-table-count]").inner_text()
    txt = page.get_by_role("button", name="Text", exact=True)
    reason = await page.locator("[data-viewer=table]").inner_text()
    ok(cnt == "40,000 rows · 3 columns", f"{tag}: big.csv {cnt}")
    ok(await txt.is_disabled() and "Text view: files up to 2.0 MiB only" in (await txt.get_attribute("title") or "") and "Text view: files up to" in reason,
       f"{tag}: Text greyed, with the reason shown")
    await page.screenshot(path=str(OUT / f"{tag}-7-big.png"))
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
