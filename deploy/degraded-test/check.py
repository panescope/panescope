"""P26: visit every view of the degraded container and report what each shows.

    python3 deploy/degraded-test/check.py OUT_DIR [--port 8790]

Uses Playwright (system Chrome) with the D8 header on every request, desktop and phone
widths. Prints one line per view: missing-dependency cards, key texts, console errors,
horizontal overflow. Screenshots go to OUT_DIR. Exit 1 when a view throws or
overflows; whether each view "works or explains" is judged from the report.
"""
import argparse
import asyncio
import json
import pathlib

from playwright.async_api import async_playwright

HERE = pathlib.Path(__file__).resolve().parent
VIEWS = [
    ("sessions", "/sessions"),
    ("system", "/system"),
    ("storage", "/storage"),
    ("projects", "/projects"),
    ("project-webapp", "/projects?p=webapp"),
    ("files", "/files?path=webapp"),
    ("file-readme", "/files?path=webapp&file=webapp%2FREADME.md"),
]
PROBE = """() => ({
  missing: [...document.querySelectorAll('[data-missing]')].map(e => e.dataset.missing),
  h2: [...document.querySelectorAll('main h2')].map(e => e.innerText).slice(0, 4),
  text: (document.querySelector('main')?.innerText ?? '').replace(/\\s+/g, ' ').slice(0, 220),
  overflow: document.documentElement.scrollWidth > window.innerWidth,
  banner: document.querySelector('[role=alert]')?.innerText.replace(/\\s+/g, ' ').slice(0, 120) ?? null,
})"""


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--port", type=int, default=8790)
    a = ap.parse_args()
    out = pathlib.Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    secret = (HERE / ".work" / "secret").read_text().strip()
    base = f"http://127.0.0.1:{a.port}"
    bad = 0
    async with async_playwright() as p:
        b = await p.chromium.launch(executable_path="/usr/bin/google-chrome", args=["--headless=new"])
        for w, h, tag in ((1280, 900, "desktop"), (390, 844, "phone")):
            ctx = await b.new_context(viewport={"width": w, "height": h}, extra_http_headers={"X-Panescope-Secret": secret, "X-Auth-Email": "dev@localhost"})
            pg = await ctx.new_page()
            errs: list[str] = []
            pg.on("pageerror", lambda e: errs.append(f"pageerror: {e}"))
            pg.on("console", lambda m: m.type == "error" and errs.append(m.text[:200]))
            for name, path in VIEWS:
                errs.clear()
                await pg.goto(base + path)
                await pg.wait_for_timeout(3500)
                await pg.screenshot(path=str(out / f"{tag}-{name}.png"))
                r = await pg.evaluate(PROBE)
                r["errors"] = list(errs)
                if r["overflow"] or any(e.startswith("pageerror") for e in errs):
                    bad += 1
                print(f"{tag:7} {name:15} {json.dumps(r, ensure_ascii=False)}")
            await ctx.close()
        await b.close()
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
