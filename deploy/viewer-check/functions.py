"""Headless check of the table's functions: one search over all columns, a filter per column,
"go to row" within the filtered rows, statistics on demand, hidden columns, copying a cell; a
file of 1 000 000 rows that stays usable (the longest main-thread pause is measured while it
loads, filters, searches, sorts and counts); a file over 64 MiB read in part with a notice; a
file over 1 000 000 rows cut with a notice; a binary and a non-UTF-8 file over 2 MiB that cannot
be shown; a blank line in a one-column file; typing in the Text view. run.sh drives it (third
argument "functions").

    functions.py samples ROOTS_DIR                  invented files under ROOTS_DIR/{projects,other}
    functions.py run BASE_URL DEV_ENV OUT_DIR ROOTS_DIR

Both the Projects file explorer and the Files view, at 1440 and 390 px (the small files also in
the dark theme). Screenshots go to OUT_DIR; exit 1 on any failed line. The expected numbers are
computed here from the files, with Python's csv module.
"""
import asyncio
import csv
import io
import json
import os
import pathlib
import random
import sys

results: list[tuple[bool, str]] = []
DIR = "projects/demo-media/tables"
CITIES = ["Avalon", "Brightwater", "Cobalt Bay", "Dunmore", "Eastvale", "Fernhill", "Glenrock", "Harrowgate"]
PAUSE_MAX = 500  # ms: the longest main-thread pause a usable table may have (class 1 choice)


def make_samples(roots: pathlib.Path) -> None:
    d = roots / DIR
    d.mkdir(parents=True, exist_ok=True)
    rnd = random.Random(11)
    lines = ["id,name,city,score,note"]
    for i in range(1, 1235):
        note = rnd.choice(["", "plain", '"has, a comma"', '"two\nlines"'])
        lines.append(f"{i},Item {i:04d},{rnd.choice(CITIES)},{rnd.randint(-50, 2000) / 10},{note}")
    (d / "people.csv").write_text("\n".join(lines) + "\n")
    with open(d / "million.csv", "w") as f:  # exactly 1 000 000 rows, about 40 MiB
        f.write("id,name,city,score,flag\n")
        for i in range(1, 1_000_001):
            f.write(f"{i},Item {i:07d},{rnd.choice(CITIES)},{rnd.randint(-5000, 200000) / 100},{rnd.choice('YN')}\n")
    pad = "p" * 100
    with open(d / "huge.csv", "w") as f:  # about 80 MiB, rows of about 125 bytes
        f.write("id,label,pad\n")
        i = 0
        while f.tell() < 80 * 1024 * 1024:
            i += 1
            f.write(f"{i},row {i},{pad}\n")
    with open(d / "long.csv", "w") as f:  # 1 200 000 short rows, about 12 MiB
        f.write("n,v\n")
        for i in range(1, 1_200_001):
            f.write(f"{i},{i % 7}\n")
    (d / "binary.csv").write_bytes(b"a,b\n" + bytes(rnd.randrange(256) for _ in range(3 * 1024 * 1024)))
    (d / "latin1.csv").write_bytes(("name,city\n" + "Zoë,Málaga\n" * 300_000).encode("latin-1"))
    (d / "onecol.csv").write_text("word\nalpha\n\nbeta\n\n")
    other = roots / "other/tables"
    other.mkdir(parents=True, exist_ok=True)
    for n in ("people.csv", "million.csv", "huge.csv", "long.csv", "binary.csv", "latin1.csv", "onecol.csv"):
        os.link(d / n, other / n)


if sys.argv[1:2] == ["samples"]:
    make_samples(pathlib.Path(sys.argv[2]))
    raise SystemExit(0)

from playwright.async_api import async_playwright  # noqa: E402

BASE, DEV_ENV, OUT, ROOTS = sys.argv[2], pathlib.Path(sys.argv[3]), pathlib.Path(sys.argv[4]), pathlib.Path(sys.argv[5])
OUT.mkdir(parents=True, exist_ok=True)
SECRET = next(ln.split("=", 1)[1] for ln in DEV_ENV.read_text().splitlines() if ln.startswith("PANESCOPE_SECRET="))
_pw = sorted((pathlib.Path.home() / ".cache/ms-playwright").glob("chromium-*/chrome-linux*/chrome"))
CHROME = os.environ.get("PANESCOPE_CHROME") or (str(_pw[-1]) if _pw else None)
PAUSES: dict[str, float] = {}


def ok(cond: bool, what: str) -> None:
    results.append((bool(cond), what))
    print(("PASS " if cond else "FAIL ") + what, flush=True)


def num(x: float) -> str:
    s = f"{x:,.4f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def expected() -> dict:
    """The numbers the page must show, from the sample files themselves."""
    d = ROOTS / DIR
    rows = list(csv.reader(io.StringIO((d / "people.csv").read_text(), newline="")))[1:]
    score = [float(r[3]) for r in rows]
    m = list(csv.reader(open(d / "million.csv", newline="")))[1:]
    ms = [float(r[3]) for r in m]
    raw = (d / "huge.csv").open("rb").read(64 * 1024 * 1024)
    return {
        "cobalt": sum(1 for r in rows if any("cobalt" in c.lower() for c in r)),
        "gt150_avalon": sum(1 for r in rows if float(r[3]) > 150 and r[2].lower() == "avalon"),
        "score": {"n": len(score), "min": min(score), "max": max(score), "mean": sum(score) / len(score), "distinct": len(set(r[3] for r in rows))},
        "m": {"min": min(ms), "max": max(ms), "mean": sum(ms) / len(ms), "gt": sum(1 for x in ms if x > 1990), "minraw": min(m, key=lambda r: float(r[3]))[3]},
        "huge_rows": raw[: raw.rfind(b"\n") + 1].count(b"\n") - 1,
        "huge_size": (d / "huge.csv").stat().st_size,
    }


async def open_file(page, name: str) -> None:
    await page.get_by_role("list", name="Folder contents").get_by_text(name, exact=True).first.click()
    await page.wait_for_function("n => new URLSearchParams(location.search).get('file')?.endsWith(n)", arg=name)


async def back_to_list(page, wide: bool) -> None:
    if not wide:
        await page.get_by_role("button", name="Close file").click()


async def table(page, timeout=20_000):
    await page.locator("[data-viewer=table] tbody tr").first.wait_for(timeout=timeout)


async def col(page, i: int) -> list[str]:
    return await page.eval_on_selector_all("[data-viewer=table] tbody tr", f"rs => rs.map(r => r.querySelector('td[data-c=\"{i}\"]')?.textContent ?? '')")


async def count(page) -> str:
    return await page.locator("[data-table-count]").inner_text()


async def pause_reset(page) -> None:
    await page.evaluate("() => { window.__lt.length = 0 }")


async def pause_max(page) -> float:
    return await page.evaluate("() => Math.max(0, ...window.__lt)")


LONGTASKS = "window.__lt = []; new PerformanceObserver(l => { for (const e of l.getEntries()) window.__lt.push(e.duration) }).observe({ type: 'longtask', buffered: true });"


async def run(width: int, height: int, how: str, scheme: str, big: bool, exp: dict, p) -> None:
    tag = f"fn-{how}-{width}-{scheme}"
    wide = width >= 1024
    browser = await p.chromium.launch(executable_path=CHROME)
    ctx = await browser.new_context(viewport={"width": width, "height": height}, color_scheme=scheme,
                                    extra_http_headers={"X-Panescope-Secret": SECRET, "X-Auth-Email": "dev@localhost"})
    await ctx.grant_permissions(["clipboard-read", "clipboard-write"], origin=BASE)
    await ctx.add_init_script(LONGTASKS)
    page = await ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("dialog", lambda d: asyncio.ensure_future(d.accept()))
    ranges: list[str] = []
    page.on("request", lambda r: "/api/files/download" in r.url and ranges.append(r.headers.get("range") or ""))

    if how == "projects":
        await page.goto(BASE + "/projects")
        await page.get_by_text("demo-media", exact=True).first.click()
        await page.get_by_role("link", name="Browse files").first.click()
        await page.wait_for_url("**/files**")
        await page.get_by_role("list", name="Folder contents").get_by_text("tables", exact=True).first.click()
    else:
        await page.goto(BASE + "/files?root=other&path=tables")
    await page.get_by_role("list", name="Folder contents").get_by_text("people.csv", exact=True).wait_for()

    # The search over all columns.
    await open_file(page, "people.csv")
    await table(page)
    await page.get_by_label("Search all columns").fill("COBALT")
    await page.wait_for_function("n => document.querySelector('[data-table-count]').textContent.startsWith(n + ' of ')", arg=f"{exp['cobalt']:,}")
    rows = await page.eval_on_selector_all("[data-viewer=table] tbody tr", "rs => rs.map(r => [...r.querySelectorAll('td[data-c]')].map(t => t.textContent))")
    ok(all(any("cobalt" in c.lower() for c in r) for r in rows) and len(rows) == min(100, exp["cobalt"]), f"{tag}: search → {await count(page)}, every row has the word")
    await page.screenshot(path=str(OUT / f"{tag}-1-search.png"))
    await page.get_by_label("Search all columns").fill("")

    # Two filters: score greater than 150 and city equals avalon.
    await page.get_by_role("button", name="Filters").click()
    await page.get_by_label("Filter column").select_option("3")
    await page.get_by_label("Filter test").select_option("gt")
    await page.get_by_label("Filter value").fill("150")
    await page.get_by_role("button", name="Add a filter").click()
    await page.get_by_label("Filter column").nth(1).select_option("2")
    await page.get_by_label("Filter test").nth(1).select_option("equals")
    await page.get_by_label("Filter value").nth(1).fill("avalon")
    want = f"{exp['gt150_avalon']:,} of 1,234 rows · 5 columns"
    await page.wait_for_function("w => document.querySelector('[data-table-count]').textContent === w", arg=want)
    sc, city = await col(page, 3), await col(page, 2)
    ok(all(float(x) > 150 for x in sc) and set(city) == {"Avalon"}, f"{tag}: two filters → {want}")
    await page.screenshot(path=str(OUT / f"{tag}-2-filters.png"))

    # Go to row: one the filters hide, one they show.
    nums = await page.eval_on_selector_all("[data-viewer=table] tbody tr", "rs => rs.map(r => +r.dataset.row)")
    hidden_row = next(i for i in range(1, 1235) if i not in nums)
    await page.get_by_label("Go to row").fill(str(hidden_row))
    await page.get_by_role("button", name="Go", exact=True).click()
    msg = page.get_by_text(f"Row {hidden_row:,} is hidden by the filters or the search.")
    await msg.wait_for()
    ok(True, f"{tag}: go to a hidden row says so")
    await page.get_by_label("Go to row").fill(str(nums[-1]))
    await page.get_by_role("button", name="Go", exact=True).click()
    await page.locator(f'tr[data-row="{nums[-1]}"].outline').wait_for()
    ok(await page.locator(f'tr[data-row="{nums[-1]}"]').is_visible(), f"{tag}: go to a shown row {nums[-1]} marks it")
    await page.get_by_role("button", name="Clear filters").click()
    await page.wait_for_function("() => document.querySelector('[data-table-count]').textContent === '1,234 rows · 5 columns'")
    await page.get_by_role("button", name="Filters").click()

    # Statistics of score.
    await page.get_by_role("button", name="Statistics of score").click()
    st = page.locator("[data-table-stats]")
    await page.wait_for_function("() => /mean/.test(document.querySelector('[data-table-stats]')?.textContent ?? '')")
    s = await st.inner_text()
    e = exp["score"]
    parts = [f"{e['n']:,} rows", f"{e['n']:,} numbers", f"{e['distinct']:,} distinct", f"min {num(e['min'])}", f"max {num(e['max'])}", f"mean {num(e['mean'])}"]
    ok(all(x in s for x in parts), f"{tag}: statistics of score ({' · '.join(s.split(chr(10)))}) match {parts}")
    await page.screenshot(path=str(OUT / f"{tag}-3-stats.png"))
    await page.get_by_role("button", name="Close statistics").click()

    # Hide a column.
    await page.get_by_role("button", name="Columns").click()
    await page.get_by_label("Show city").uncheck()
    heads = await page.eval_on_selector_all("[data-viewer=table] thead th", "hs => hs.map(h => h.textContent)")
    ok(heads == ["#", "id", "name", "score", "note"], f"{tag}: city hidden {heads}")
    await page.screenshot(path=str(OUT / f"{tag}-4-hidden.png"))
    await page.get_by_role("button", name="Show all").click()
    await page.get_by_role("button", name="Columns").click()

    # Copy a cell with a line break inside.
    cell = page.locator("[data-viewer=table] tbody td[data-c='4']", has_text="↵").first
    await cell.click()
    await page.locator("[data-table-cell]").wait_for()
    await page.locator("[data-table-cell]").get_by_role("button", name="Copy").click()
    await page.locator("[data-table-cell]").get_by_text("Copied").wait_for()
    clip = await page.evaluate("() => navigator.clipboard.readText()")
    ok(clip == "two\nlines", f"{tag}: the cell's whole value copied ({clip!r})")
    await page.screenshot(path=str(OUT / f"{tag}-5-cell.png"))
    await page.get_by_role("button", name="Clear the selection").click()
    await back_to_list(page, wide)

    # A blank line in a one-column file is a row.
    await open_file(page, "onecol.csv")
    await table(page)
    ok(await col(page, 0) == ["alpha", "", "beta"], f"{tag}: one-column file with a blank line: {await col(page, 0)}")
    await back_to_list(page, wide)

    # Binary and non-UTF-8 files over 2 MiB: cannot show, with the download.
    for name in ("binary.csv", "latin1.csv"):
        await open_file(page, name)
        await page.get_by_text("Binary file").wait_for(timeout=20_000)
        ok(await page.locator("[data-viewer-state] a[download]").count() == 1 and await page.get_by_role("group", name="Table view").count() == 0,
           f"{tag}: {name} cannot be shown, download offered")
        await page.screenshot(path=str(OUT / f"{tag}-6-{name}.png"))
        await back_to_list(page, wide)

    if big:
        # A file over 1 000 000 rows, under 64 MiB: the first 1 000 000.
        await open_file(page, "long.csv")
        await table(page, 60_000)
        note = await page.locator("[data-table-partial]").inner_text()
        ok(await count(page) == "1,000,000 rows · 2 columns" and "only the first 1,000,000 rows are loaded" in note, f"{tag}: long.csv cut at 1,000,000 rows: {note}")
        await back_to_list(page, wide)

        # Over 64 MiB: the first 64 MiB by Range, with the notice.
        ranges.clear()
        await open_file(page, "huge.csv")
        await table(page, 60_000)
        note = await page.locator("[data-table-partial]").inner_text()
        mib = f"{exp['huge_size'] / 1048576:.1f} MiB"
        want = f"{exp['huge_rows']:,} rows"
        ok(ranges == [f"bytes=0-{64 * 1024 * 1024 - 1}"] and await count(page) == f"{want} · 3 columns" and f"only the first 64 MiB of {mib} are loaded ({want})" in note,
           f"{tag}: huge.csv partial ({ranges}, {await count(page)}): {note}")
        await page.screenshot(path=str(OUT / f"{tag}-7-partial.png"))
        await back_to_list(page, wide)

        # 1 000 000 rows: load, search, filter, sort, statistics; the longest pause of each.
        m = exp["m"]
        await pause_reset(page)
        t0 = asyncio.get_event_loop().time()
        await open_file(page, "million.csv")
        await table(page, 60_000)
        PAUSES[f"{tag} load"] = await pause_max(page)
        ok(await count(page) == "1,000,000 rows · 5 columns" and await page.locator("[data-table-partial]").count() == 0,
           f"{tag}: million.csv whole in {asyncio.get_event_loop().time() - t0:.1f} s, longest pause {PAUSES[f'{tag} load']:.0f} ms")

        async def step(what: str, act, cond: str, arg=None) -> None:
            await pause_reset(page)
            t = asyncio.get_event_loop().time()
            await act()
            await page.wait_for_function(cond, arg=arg, timeout=60_000)
            took = asyncio.get_event_loop().time() - t
            # Typing and clicking around while the worker works: the page must answer.
            await page.get_by_label("Go to row").fill("12")
            PAUSES[f"{tag} {what}"] = mx = await pause_max(page)
            ok(mx < PAUSE_MAX, f"{tag}: 1M {what} in {took:.1f} s, longest main-thread pause {mx:.0f} ms")

        await step("search", lambda: page.get_by_label("Search all columns").fill("Item 0424242"),
                   "() => document.querySelector('[data-table-count]').textContent === '1 of 1,000,000 rows · 5 columns'")
        await page.get_by_label("Search all columns").fill("")
        await page.wait_for_function("() => document.querySelector('[data-table-count]').textContent === '1,000,000 rows · 5 columns'", timeout=60_000)

        async def filt():
            await page.get_by_role("button", name="Filters").click()
            await page.get_by_label("Filter column").select_option("3")
            await page.get_by_label("Filter test").select_option("gt")
            await page.get_by_label("Filter value").fill("1990")
        await step("filter", filt, "w => document.querySelector('[data-table-count]').textContent === w", f"{m['gt']:,} of 1,000,000 rows · 5 columns")
        await page.get_by_role("button", name="Clear filters").click()
        await page.wait_for_function("() => document.querySelector('[data-table-count]').textContent === '1,000,000 rows · 5 columns'", timeout=60_000)
        await page.get_by_role("button", name="Filters").click()

        await step("sort", lambda: page.locator("[data-viewer=table] thead button[title='Sort by score']").click(),
                   "v => document.querySelector('[data-viewer=table] tbody tr td[data-c=\"3\"]')?.textContent === v", m["minraw"])
        await page.screenshot(path=str(OUT / f"{tag}-8-million-sorted.png"))
        await step("statistics", lambda: page.get_by_role("button", name="Statistics of score").click(),
                   "() => /mean/.test(document.querySelector('[data-table-stats]')?.textContent ?? '')")
        s = await page.locator("[data-table-stats]").inner_text()
        ok(f"min {num(m['min'])}" in s and f"max {num(m['max'])}" in s and f"mean {num(m['mean'])}" in s, f"{tag}: 1M statistics match ({' · '.join(s.split(chr(10)))})")
        await step("next page", lambda: page.get_by_role("button", name="Next page").click(),
                   "() => document.querySelector('[data-table-range]').textContent.startsWith('101–200')")
        await step("1 000 rows per page", lambda: page.get_by_label("Rows per page").select_option("1000"),
                   "() => document.querySelectorAll('[data-viewer=table] tbody tr').length === 1000")
        await page.get_by_label("Rows per page").select_option("100")
        # The measurement itself: a 120 ms task on the page must be seen.
        await pause_reset(page)
        await page.evaluate("() => setTimeout(() => { const t = performance.now(); while (performance.now() - t < 120); }, 0)")
        await page.wait_for_timeout(300)
        seen = await pause_max(page)
        ok(seen >= 120, f"{tag}: the pause measurement sees a 120 ms task ({seen:.0f} ms)")
        await page.screenshot(path=str(OUT / f"{tag}-9-million-stats.png"))
        await back_to_list(page, wide)

    if how == "projects" and wide and scheme == "light":
        # Typing in the Text view of a CSV near the editor's limit: each key must stay cheap.
        await page.goto(BASE + "/files?root=other&path=tables&file=tables/people.csv&edit=1")
        await page.locator(".cm-editor .cm-tcol0").first.wait_for()
        await page.locator(".cm-content .cm-line").nth(0).click()
        await page.keyboard.press("End")
        await pause_reset(page)
        await page.keyboard.type(',"zz', delay=20)
        await page.keyboard.type('"', delay=20)
        mx = await pause_max(page)
        cls = await page.eval_on_selector_all(".cm-content .cm-line:nth-child(1) [class*=cm-tcol]", "s => s.map(x => [x.className, x.textContent])")
        ok(mx < 100 and any(t == '"zz"' and "cm-tcol5" in c for c, t in cls), f"{tag}: typing in Text recolours the line (longest pause {mx:.0f} ms, {cls[-1]})")
        await page.screenshot(path=str(OUT / f"{tag}-10-text-typing.png"))

    ok(not errors, f"{tag}: no page errors {errors[:2]}")
    await browser.close()


async def main() -> int:
    exp = expected()
    async with async_playwright() as p:
        for how in ("projects", "files"):
            for w, h in ((1440, 900), (390, 844)):
                for scheme in ("light", "dark"):
                    await run(w, h, how, scheme, scheme == "light", exp, p)
    bad = [w for good, w in results if not good]
    (OUT / "pauses.json").write_text(json.dumps(PAUSES, indent=1))
    print(f"\nlongest main-thread pauses (ms): {json.dumps(PAUSES)}")
    print(f"\n{len(results) - len(bad)} of {len(results)} passed")
    return 1 if bad else 0


raise SystemExit(asyncio.run(main()))
