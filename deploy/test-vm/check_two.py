"""Two machines (two.sh): the hub's console in headless Chrome, with the hub's device certificate.

    PANESCOPE_TWO_HUB=<hub VM> PANESCOPE_TWO_MEMBER=<member VM> PANESCOPE_TWO_OLD=<wheel> PANESCOPE_TWO_NEW=<wheel> \\
        python3 deploy/test-vm/check_two.py OUT_DIR --socks PORT

two.sh copies into the hub's .work/: `ca.crt`, `laptop.p12`, `p12pass`. Every context goes through the hub's
relay (socks5.py --name hub.test) to https://hub.test:8765 inside the hub; the host is never contacted. Shell
steps run in the guests through ssh.sh (demo on both; root on the member for `ss`). The member is `lab`;
two.sh joined it, started its tmux session `on-lab`, and put `labonly/only-on-lab.md` and a sparse 4 GiB
`labonly/big.bin` in its ~/Projects; its home holds both wheels (OLD, the hub's version, and NEW, another
minor version made by wheel_version.py).

1. The picker lists the hub and lab; lab's Sessions, System, Storage, Files and Projects pages come from lab;
   a terminal on lab takes typing and shows its output; a file of lab is listed, viewed, downloaded, uploaded.
4. lab's service stopped: offline with a last-seen time in the picker and on its page; started: online by
   itself; the hub restarted: lab reconnects by itself.
7. lab on another minor version: "update needed" in the picker, not a link, its page refused; back on the
   hub's version: online.
   Then check_overview.py: the page of all machines, the one list of decisions, the phone pushes (about 13 min).
3. With a terminal on lab open and a download from lab in flight, `panescope hub remove lab` on the hub: the
   terminal's socket closes, the download fails, the link is gone, each within LIMIT s of the command.
One line per check, `ok  ` or `BAD `; exit 0 only when all hold.
"""
import argparse
import asyncio
import os
import pathlib
import subprocess
import sys
import tempfile
import time

HERE = pathlib.Path(__file__).resolve().parent
HUB, MEM = os.environ["PANESCOPE_TWO_HUB"], os.environ["PANESCOPE_TWO_MEMBER"]
OLD, NEW = os.environ["PANESCOPE_TWO_OLD"], os.environ["PANESCOPE_TWO_NEW"]
CACHE = pathlib.Path(os.environ.get("PANESCOPE_TEST_VM_CACHE", pathlib.Path.home() / ".cache/panescope-test-vm"))
WORK = CACHE / "runs" / HUB / ".work"
ORIGIN = "https://hub.test:8765"
M = "lab"
# The unit allows 5 starts in 120 s (StartLimitBurst); the run restarts lab more often than that, so each of its
# restarts clears the count first (reset-failed), as two.sh does.
TERM = '[role=dialog][aria-label^="Terminal on-lab"]'   # the full terminal on lab's pane
LIMIT = 3.0
os.environ["NODE_EXTRA_CA_CERTS"] = str(WORK / "ca.crt")   # before the Playwright driver starts
from playwright.async_api import Error as PwError, async_playwright  # noqa: E402

from check_overview import Overview  # noqa: E402

PAGES = [("sessions", "/sessions", "on-lab"), ("system", "/system", None), ("storage", "/storage", None),
         ("files", "/files?path=labonly", "only-on-lab.md"), ("projects", "/projects", "labonly")]
FETCH = """async (p) => { try { const r = await fetch(p, {cache: 'no-store'});
  return {status: r.status, machine: r.headers.get('x-panescope-machine'), body: await r.text()}; }
  catch (e) { return {status: 0, machine: null, body: String(e)}; } }"""
SLOW_DOWNLOAD = """async (url) => {
  const d = window.__dl = {status: 0, bytes: 0, done: false, error: null, fast: false};
  try {
    const r = await fetch(url, {cache: 'no-store'});
    d.status = r.status;
    const rd = r.body.getReader();
    (async () => {
      try {
        for (;;) {
          const {done, value} = await rd.read();
          if (done) { d.done = true; break; }
          d.bytes += value.length;
          if (!d.fast) await new Promise((res) => setTimeout(res, 100));
        }
      } catch (e) { d.error = String(e); }
    })();
  } catch (e) { d.error = String(e); }
  return d.status; }"""
good = True


def line(ok: bool, what: str) -> bool:
    global good
    good = good and ok
    print(f"{'ok  ' if ok else 'BAD '} {what}", flush=True)
    return ok


def ssh(vm: str, user: str, cmd: str, timeout: int = 180) -> tuple[int, str]:
    p = subprocess.run([str(HERE / "ssh.sh"), vm, user, cmd], capture_output=True, text=True, timeout=timeout)
    return p.returncode, (p.stdout + p.stderr).strip()


def mem_conns() -> int:
    _, o = ssh(MEM, "debian", "sudo ss -Htn state established '( dst 192.168.77.1 )'")
    return len([x for x in o.splitlines() if x.strip()])


async def machines(pg) -> dict:
    r = await pg.evaluate(FETCH, "/api/machines")
    if r["status"] != 200:
        return {}
    import json
    return {m["name"]: m for m in json.loads(r["body"])["machines"] if not m["self"]}


async def wait_lab(pg, want, limit: float) -> tuple[bool, float, dict | None]:
    t0 = time.monotonic()
    while time.monotonic() - t0 < limit:
        try:
            m = (await machines(pg)).get(M)
        except PwError:
            m = None
        if want(m):
            return True, time.monotonic() - t0, m
        await asyncio.sleep(0.5)
    return False, limit, m


async def picker_rows(pg) -> dict:
    """Open the header's picker on /sessions: {name: (state, text, is a link)}."""
    await pg.goto(ORIGIN + "/sessions")
    btn = pg.get_by_role("button", name="Machine:")
    await btn.first.click(timeout=15000)
    rows = pg.locator("[role=group][aria-label=Machines] [data-machine]")
    await rows.first.wait_for(timeout=5000)
    got = {}
    for i in range(await rows.count()):
        r = rows.nth(i)
        name = await r.get_attribute("data-machine")
        got[name] = (await r.get_attribute("data-machine-state"), " ".join((await r.inner_text()).split()),
                     await r.evaluate("e => e.tagName === 'A' && !!e.getAttribute('href')"))
    return got


async def open_terminal(pg, sockets: list) -> bool:
    await pg.goto(ORIGIN + f"/m/{M}/sessions")
    await pg.locator('[aria-label^="Open terminal for on-lab"]').first.click(timeout=20000)
    await pg.locator(TERM + " .xterm").first.wait_for(timeout=10000)
    for _ in range(40):
        if any(f"/m/{M}/ws/term/" in s[0] for s in sockets):
            break
        await asyncio.sleep(0.25)
    else:
        return False
    # A socket made is not a socket open, and the terminal drops keys until it is: type only once its badge
    # says "live" and the pane's prompt is in its rows.
    try:
        await pg.locator(TERM).get_by_text("live", exact=True).first.wait_for(state="attached", timeout=20000)
    except PwError:
        return False
    for _ in range(80):
        if "$" in await pg.locator(TERM + " .xterm-rows").first.inner_text():
            return True
        await asyncio.sleep(0.25)
    return False


async def line1(pg, out: pathlib.Path, errs: list, sockets: list) -> None:
    try:
        rows = await picker_rows(pg)
        await pg.screenshot(path=str(out / "two-picker.png"))
        line("" in rows and M in rows and rows[M][2] and "online" in rows[M][1],
             f"line 1: the picker lists the hub and {M}: {rows}")
    except PwError as e:
        line(False, f"line 1: the picker: {str(e).splitlines()[0][:160]}")
    for name, path, want in PAGES:
        api: list = []
        handler = lambda r: f"/m/{M}/api/" in r.url and api.append((r.status, r.headers.get("x-panescope-machine"),  # noqa: E731
                                                                   r.url.split(f"/m/{M}")[1][:60]))
        pg.on("response", handler)
        errs.clear()
        try:
            await pg.goto(ORIGIN + f"/m/{M}" + path)
            await pg.wait_for_timeout(3500)
            await pg.screenshot(path=str(out / f"two-{M}-{name}.png"))
            banner = await pg.locator("[data-machine-banner]").count()
            pick = await pg.locator("[data-machine-pick]").first.get_attribute("data-machine-pick")
            text = await pg.locator("main").first.inner_text()
            # A refusal by the hub carries X-Panescope-Machine (or is a gateway error); any other answer is
            # lab's own, passed through (a 503 "missing" for netdata, which no guest has, is one).
            refused = [a for a in api if a[1] or a[0] in (502, 504)]
            other = [f"{a[0]} {a[2]}" for a in api if a[0] >= 400 and a not in refused]
            extra = ""
            if name == "system":
                h = await pg.evaluate(FETCH, f"/m/{M}/api/health")
                hub_h = await pg.evaluate(FETCH, "/api/health")
                ok_c = '"host":"lab-vm"' in h["body"].replace(" ", "") and '"host":"hub-vm"' in hub_h["body"].replace(" ", "")
                extra = f", /m/{M}/api/health host lab-vm, /api/health host hub-vm: {ok_c}"
            elif want:
                ok_c = want in text
                extra = f", shows {want!r}: {ok_c}"
            else:
                ok_c = True
            pe = [e for e in errs if e.startswith("pageerror")]
            line(banner == 0 and pick == M and api and not refused and not pe and ok_c,
                 f"line 1: {M}'s {name} page through the hub: {len(api)} API answers from {M}, refused {refused}, "
                 f"lab's own non-2xx {other}, banner {banner}, picker shows {pick!r}{extra}, page errors {pe}")
        except PwError as e:
            line(False, f"line 1: {M}'s {name} page: {str(e).splitlines()[0][:160]}")
        pg.remove_listener("response", handler)
    # A terminal on lab, through the hub: typing reaches lab's pane, its output shows in the browser.
    try:
        opened = await open_terminal(pg, sockets)
        await pg.locator(TERM + " .xterm-helper-textarea").first.focus()   # the dialog's terminal, not a preview
        await pg.keyboard.type("echo lab-$((6*7))-ok")
        await pg.keyboard.press("Enter")
        shown = False
        for _ in range(40):
            if "lab-42-ok" in await pg.locator(TERM + " .xterm-rows").first.inner_text():
                shown = True
                break
            await asyncio.sleep(0.25)
        await pg.screenshot(path=str(out / f"two-{M}-terminal.png"))
        _, cap = ssh(MEM, "demo", "tmux capture-pane -p -t on-lab")
        line(opened and shown and "lab-42-ok" in cap,
             f"line 1: a terminal on {M} through the hub (/m/{M}/ws/term/ open: {opened}): typed `echo lab-$((6*7))-ok`, "
             f"lab-42-ok in the browser: {shown}, in {M}'s pane: {'lab-42-ok' in cap}")
    except PwError as e:
        line(False, f"line 1: a terminal on {M}: {str(e).splitlines()[0][:160]}")
    # A file of lab: listed, viewed, downloaded, uploaded.
    try:
        await pg.goto(ORIGIN + f"/m/{M}/files?path=labonly")
        await pg.get_by_text("only-on-lab.md").first.wait_for(timeout=10000)
        listed = True
        await pg.goto(ORIGIN + f"/m/{M}/files?path=labonly&file=labonly%2Fonly-on-lab.md")
        await pg.get_by_text("only on the member").first.wait_for(timeout=10000)
        viewed = True
        async with pg.expect_download() as dl:
            await pg.locator("a[title=Download]").first.click()
        d = await dl.value
        tmp = pathlib.Path(tempfile.mkdtemp(dir=WORK))
        await d.save_as(tmp / "down.md")
        down = (tmp / "down.md").read_text()
        up = tmp / "up-from-browser.txt"
        up.write_text("uploaded through the hub\n")
        await pg.goto(ORIGIN + f"/m/{M}/files?path=labonly")
        await pg.get_by_text("only-on-lab.md").first.wait_for(timeout=10000)
        await pg.locator("input[type=file]").first.set_input_files(str(up))
        await pg.get_by_text("up-from-browser.txt").first.wait_for(timeout=15000)
        # The name shows in the upload's progress row first: the file is on lab only once the upload ends.
        for _ in range(60):
            _, there = ssh(MEM, "demo", "cat ~/Projects/labonly/up-from-browser.txt")
            if there == "uploaded through the hub":
                break
            await asyncio.sleep(0.5)
        await pg.screenshot(path=str(out / f"two-{M}-upload.png"))
        line(listed and viewed and down == "only on the member\n" and there == "uploaded through the hub",
             f"line 1: a file of {M}: listed {listed}, viewed {viewed}, downloaded {down!r}, uploaded and on {M}: {there!r}")
    except PwError as e:
        line(False, f"line 1: a file of {M}: {str(e).splitlines()[0][:160]}")


async def line4(pg, out: pathlib.Path) -> None:
    ssh(MEM, "demo", "systemctl --user stop panescope")
    ok, dt, m = await wait_lab(pg, lambda m: m is not None and not m["online"], 15)
    try:
        rows = await picker_rows(pg)
        await pg.screenshot(path=str(out / "two-picker-offline.png"))
        await pg.goto(ORIGIN + f"/m/{M}/system")
        await pg.locator("[data-machine-banner=offline]").first.wait_for(timeout=10000)
        banner = " ".join((await pg.locator("[data-machine-banner]").first.inner_text()).split())
        await pg.screenshot(path=str(out / f"two-{M}-offline.png"))
    except PwError as e:
        rows, banner = {}, str(e).splitlines()[0][:120]
    r = rows.get(M, (None, "", None))
    line(ok and m and m["last_seen"] and r[0] == "offline" and "offline, last seen" in r[1] and not r[2]
         and "is offline (last seen" in banner,
         f"line 4: {M}'s service stopped: offline after {dt:.1f} s, last_seen {m and m['last_seen']}; picker {r}; "
         f"its page: {banner!r}")
    ssh(MEM, "demo", "systemctl --user reset-failed panescope; systemctl --user start panescope")
    ok, dt, _ = await wait_lab(pg, lambda m: m is not None and m["online"], 30)
    line(ok, f"line 4: {M}'s service started again: online after {dt:.1f} s, nothing done on the hub")
    ssh(HUB, "demo", "systemctl --user reset-failed panescope; systemctl --user restart panescope")
    ok, dt, _ = await wait_lab(pg, lambda m: m is not None and m["online"], 60)
    line(ok, f"line 4: the hub restarted: {M} reconnected by itself after {dt:.1f} s")


async def line7(pg, out: pathlib.Path) -> None:
    rc, _ = ssh(MEM, "demo", f"pipx install --force ./{NEW} >/dev/null 2>&1 && systemctl --user reset-failed panescope && systemctl --user restart panescope")
    _, o = ssh(MEM, "demo", "panescope version")
    ok, dt, m = await wait_lab(pg, lambda m: m is not None and m["online"] and m["update_needed"], 60)
    try:
        rows = await picker_rows(pg)
        await pg.screenshot(path=str(out / "two-picker-update.png"))
        await pg.goto(ORIGIN + f"/m/{M}/sessions")
        await pg.locator("[data-machine-banner=update-needed]").first.wait_for(timeout=10000)
        banner = " ".join((await pg.locator("[data-machine-banner]").first.inner_text()).split())
        await pg.screenshot(path=str(out / f"two-{M}-update-needed.png"))
        h = await pg.evaluate(FETCH, f"/m/{M}/api/health")
    except PwError as e:
        rows, banner, h = {}, str(e).splitlines()[0][:120], {"status": 0, "machine": None}
    r = rows.get(M, (None, "", None))
    line(rc == 0 and ok and r[0] == "update-needed" and "update needed (runs" in r[1] and not r[2]
         and "needs an update" in banner and h["status"] == 409 and h["machine"] == "update-needed",
         f"line 7: {M} on `panescope version` {o!r} (wheel {NEW}): update_needed after {dt:.1f} s, version "
         f"{m and m['version']}; picker {r}; its page: {banner!r}; /m/{M}/api/health {h['status']} {h['machine']}")
    rc, _ = ssh(MEM, "demo", f"pipx install --force ./{OLD} >/dev/null 2>&1 && systemctl --user reset-failed panescope && systemctl --user restart panescope")
    ok, dt, m = await wait_lab(pg, lambda m: m is not None and m["online"] and not m["update_needed"], 60)
    line(rc == 0 and ok, f"line 7: {M} back on the hub's version {m and m['version']}: online after {dt:.1f} s")


async def line3(pg, out: pathlib.Path, sockets: list) -> None:
    try:
        sockets.clear()
        opened = await open_terminal(pg, sockets)
        st = await pg.evaluate(SLOW_DOWNLOAD, f"/m/{M}/api/files/download?path=labonly%2Fbig.bin")
        await asyncio.sleep(2)
        before = await pg.evaluate("() => ({...window.__dl})")
        conns = mem_conns()
        rc, o = ssh(HUB, "demo", f"panescope hub remove {M}")
        t0 = time.monotonic()
        await pg.evaluate("() => { window.__dl.fast = true; }")
        term = next(s for s in sockets if f"/m/{M}/ws/term/" in s[0])
        t_term = t_dl = t_link = None
        while time.monotonic() - t0 < LIMIT + 2 and None in (t_term, t_dl, t_link):
            now = time.monotonic() - t0
            if t_term is None and term[1] is not None:
                t_term = max(0.0, term[1] - t0)
            d = await pg.evaluate("() => ({...window.__dl})")
            if t_dl is None and (d["error"] or d["done"]):
                t_dl = now
            if t_link is None and mem_conns() == 0:
                t_link = time.monotonic() - t0
            await asyncio.sleep(0.1)
        d = await pg.evaluate("() => ({...window.__dl})")
        await pg.screenshot(path=str(out / f"two-{M}-removed.png"))
        gone = M not in await machines(pg)
        fmt = lambda t: "never" if t is None else f"{t:.2f} s"  # noqa: E731
        line(opened and st == 200 and before["bytes"] > 0 and not before["done"] and conns == 1 and rc == 0
             and t_term is not None and t_term <= LIMIT and t_dl is not None and t_dl <= LIMIT and d["error"]
             and not d["done"] and t_link is not None and t_link <= LIMIT and gone,
             f"line 3: `panescope hub remove {M}` (exit {rc}) with a terminal and a download in flight "
             f"({before['bytes']} bytes read, link connections {conns}): terminal socket closed after {fmt(t_term)}, "
             f"download failed after {fmt(t_dl)} ({(d['error'] or 'no error')[:60]}, completed {d['done']}), "
             f"link gone after {fmt(t_link)}, {M} off the list {gone} (limit {LIMIT} s)")
    except (PwError, StopIteration) as e:
        line(False, f"line 3: the removal: {type(e).__name__} {str(e).splitlines()[0][:160] if str(e) else ''}")


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--socks", type=int, required=True)
    a = ap.parse_args()
    out = pathlib.Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    proxy = {"server": f"socks5://127.0.0.1:{a.socks}"}
    cert = [{"origin": ORIGIN, "pfxPath": str(WORK / "laptop.p12"), "passphrase": (WORK / "p12pass").read_text().strip()}]
    async with async_playwright() as p:
        b = await p.chromium.launch(executable_path="/usr/bin/google-chrome", args=["--headless=new"])
        ctx = await b.new_context(viewport={"width": 1280, "height": 900}, proxy=proxy, client_certificates=cert,
                                  accept_downloads=True)
        pg = await ctx.new_page()
        errs: list[str] = []
        sockets: list[list] = []   # [url, when it closed or None], one per socket the page opened
        pg.on("pageerror", lambda e: errs.append(f"pageerror: {e}"))

        def on_ws(ws):
            s = [ws.url, None]
            sockets.append(s)
            ws.on("close", lambda _: s.__setitem__(1, time.monotonic()))
        pg.on("websocket", on_ws)
        await line1(pg, out, errs, sockets)
        await line4(pg, out)
        await line7(pg, out)
        small = await b.new_context(viewport={"width": 390, "height": 844}, proxy=proxy, client_certificates=cert)
        phone = await small.new_page()
        await phone.goto(ORIGIN + "/machines")
        await Overview(sys.modules[__name__], pg, phone, out).run()
        await small.close()
        await line3(pg, out, sockets)
        await b.close()
    return 0 if good else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
