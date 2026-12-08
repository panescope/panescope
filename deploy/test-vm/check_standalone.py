"""P45 (a): the standalone run against the test VM, in headless Chrome.

    PANESCOPE_TEST_VM_WORK=<run dir>/.work python3 deploy/test-vm/check_standalone.py OUT_DIR [--socks PORT]

run.sh copies into the run's .work/ (PANESCOPE_TEST_VM_WORK): `ca.crt` (the instance CA), `laptop.p12` and
`p12pass` (a device certificate from `panescope cert new laptop` and its one-time password).
Every browser context goes through the guest's SOCKS5 relay (socks5.py, forwarded to the host's
127.0.0.1 on the run's `relay` port, read from the run directory's `ports` file unless --socks
names one) to https://localhost:8765 *inside* the guest; the host's own port 8765 is never
contacted. The device certificate is Playwright's `client_certificates` (the .p12, as a person
would import it); Playwright's own TLS hop trusts the instance CA through NODE_EXTRA_CA_CERTS, so
the server certificate is verified, not ignored.

1. With the certificate: every view (deploy/degraded-test VIEWS) loads at desktop and phone
   width, no page error, no horizontal overflow; /api/whoami says cert:laptop, standalone; the
   expiry banner (P58) names the device certificate `soon` (run.sh issues it for 20 days)
   and its renewal command.
2. Without a certificate (and ignoring the server certificate, so only the client side fails):
   the readable refusal page (P49): HTTP 403, "A device certificate is required.", no script.
   With the certificate, as demo: /sessions → "New session" → the dialog names demo's home in its
   hint, takes `~/Projects/webapp`, and POST /api/sessions answers 201; the new session's pane
   sits in /home/demo/Projects/webapp (P9: the SPA takes the home from the instance).
   VS Code (run.sh ran `panescope code install`): /code/?folder=/home/demo/Projects/webapp shows the
   workbench with the project's README.md, and /api/code/status says running, with the commit and folder.
3. Revoke: with /sessions open (its /ws/events websocket, and terminals if any), run
   `panescope cert revoke laptop` in the guest (ssh.sh with the run's VM name, as demo); the next fetch is refused and every open
   websocket is closed, each within 2 s of the command returning; a download in flight (a large
   sparse file in ~/Projects, read slowly by the page until the revoke, then as fast as it comes)
   fails within 2.5 s and never completes; a new context with the same .p12 is refused too.
Exit 0 only when all of these hold. One line per check.
"""
import argparse
import asyncio
import importlib.util
import json
import os
import pathlib
import subprocess
import time

HERE = pathlib.Path(__file__).resolve().parent
if not os.environ.get("PANESCOPE_TEST_VM_WORK"):
    raise SystemExit("check_standalone.py: set PANESCOPE_TEST_VM_WORK to the run's .work/ (run.sh does)")
WORK = pathlib.Path(os.environ["PANESCOPE_TEST_VM_WORK"])  # runs/<VM name>/.work
RUN = WORK.parent
NAME = RUN.name  # the VM's name, for ssh.sh (more than one VM may be up)
ORIGIN = "https://localhost:8765"
LIMIT = 2.0
DL_LIMIT = 2.5  # an HTTP response in flight: the watcher's sweep, then what the path still buffers
BIG = "revoke-test.bin"
BIG_SIZE = 4 << 30
VSCODE_LIMIT = 300  # the first start downloads the VS Code server from Microsoft

spec = importlib.util.spec_from_file_location("degraded_check", HERE.parent / "degraded-test" / "check.py")
degraded = importlib.util.module_from_spec(spec)
spec.loader.exec_module(degraded)

# Must be set before the Playwright driver (node) starts.
os.environ["NODE_EXTRA_CA_CERTS"] = str(WORK / "ca.crt")
from playwright.async_api import Error as PwError, async_playwright  # noqa: E402

SESSION_CWD = """async (name) => { const r = await fetch('/api/sessions', {cache: 'no-store'});
  const s = (await r.json()).sessions.find((x) => x.name === name);
  return s ? s.windows.flatMap((w) => w.panes.map((p) => p.cwd)) : null; }"""

WHOAMI = """async () => { try { const r = await fetch('/api/whoami', {cache: 'no-store'});
  return {status: r.status, body: r.ok ? await r.json() : null}; }
  catch (e) { return {status: 0, body: String(e)}; } }"""

# A download the page reads slowly (a person's slow link) until window.__dl.fast is set.
SLOW_DOWNLOAD = """async (path) => {
  const d = window.__dl = {status: 0, bytes: 0, done: false, error: null, fast: false, endedAt: null};
  try {
    const r = await fetch('/api/files/download?path=' + encodeURIComponent(path), {cache: 'no-store'});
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
      d.endedAt = performance.now();
    })();
  } catch (e) { d.error = String(e); }
  return d.status; }"""
DL_STATE = "() => ({...window.__dl, now: performance.now()})"


def line(ok: bool, what: str) -> bool:
    print(f"{'ok  ' if ok else 'BAD '} {what}", flush=True)
    return ok


async def new_session_dialog(pg, out: pathlib.Path) -> bool:
    """A session created through the new-session dialog as demo (P9)."""
    home, want = "/home/demo", "/home/demo/Projects/webapp"
    try:
        await pg.goto(ORIGIN + "/sessions")
        await pg.get_by_role("button", name="New session").first.click()
        dlg = pg.get_by_role("dialog", name="New tmux session")
        hint = await dlg.get_by_text("Must exist under").first.inner_text(timeout=5000)
        inputs = dlg.locator("input")
        await inputs.nth(0).fill("from-dialog")
        await inputs.nth(1).fill("~/Projects/webapp")
        async with pg.expect_response(lambda r: r.url.endswith("/api/sessions") and r.request.method == "POST") as info:
            await dlg.get_by_role("button", name="Create").click()
        resp = await info.value
        await pg.wait_for_timeout(1000)
        await pg.screenshot(path=str(out / "standalone-new-session.png"))
        cwds = await pg.evaluate(SESSION_CWD, "from-dialog")
        ok = f"under {home}." in hint and resp.status == 201 and cwds == [want]
        got = f"hint {hint!r}, POST {resp.status}, pane cwd {cwds}"
    except PwError as e:
        ok, got = False, str(e).splitlines()[0][:160]
    return line(ok, f"new-session dialog as demo: {got}")


async def expiry_banner(pg, out: pathlib.Path) -> bool:
    """P58: the banner for a device certificate ending within 30 days (run.sh's `soon`)."""
    try:
        await pg.goto(ORIGIN + "/sessions")
        b = pg.locator("[data-expiry-warnings]")
        await b.wait_for(timeout=15000)
        text = await b.inner_text()
        await pg.screenshot(path=str(out / "standalone-expiry-banner.png"))
    except PwError as e:
        return line(False, f"expiry banner (P58): {str(e).splitlines()[0][:160]}")
    ok = "Device certificate soon ends" in text and "panescope cert new soon" in text and "laptop" not in text
    return line(ok, f"expiry banner (P58): {json.dumps(text)}")


async def vscode_opens(b, proxy, cert, out: pathlib.Path) -> bool:
    """VS Code from the package: run.sh ran `panescope code install`; /code/ opens the workbench on a project
    (the proxy's "Starting VS Code" page reloads itself while the unit starts and the server downloads)."""
    folder = "/home/demo/Projects/webapp"
    ctx = await b.new_context(viewport={"width": 1280, "height": 900}, proxy=proxy, client_certificates=cert)
    pg = await ctx.new_page()
    t0 = time.monotonic()
    try:
        await pg.goto(ORIGIN + "/code/?folder=" + folder, timeout=60000)
        await pg.locator(".monaco-workbench").first.wait_for(timeout=VSCODE_LIMIT * 1000)
        await pg.locator(".monaco-list-row", has_text="README.md").first.wait_for(timeout=60000)
        dt = time.monotonic() - t0
        await pg.screenshot(path=str(out / "standalone-vscode.png"))
        st = await pg.evaluate("""async () => { const r = await fetch('/api/code/status', {cache: 'no-store'});
          return r.ok ? await r.json() : {status: r.status}; }""")
        ok = st.get("running") is True and folder in st.get("folders", []) and bool(st.get("commit"))
        got = f"workbench with README.md of {folder} after {dt:.0f} s; status running {st.get('running')}, " \
              f"commit {st.get('commit')}, folders {st.get('folders')}"
    except PwError as e:
        await pg.screenshot(path=str(out / "standalone-vscode.png"))
        ok, got = False, str(e).splitlines()[0][:160]
    await ctx.close()
    return line(ok, f"VS Code from the package: {got}")


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--socks", type=int, default=None)
    a = ap.parse_args()
    if a.socks is None:
        ports = dict(ln.partition("=")[::2] for ln in (RUN / "ports").read_text().splitlines())
        if not ports.get("relay", "").isdigit():
            raise SystemExit(f"check_standalone.py: no relay port in {RUN / 'ports'}")
        a.socks = int(ports["relay"])
    out = pathlib.Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    proxy = {"server": f"socks5://127.0.0.1:{a.socks}"}
    cert = [{"origin": ORIGIN, "pfxPath": str(WORK / "laptop.p12"),
             "passphrase": (WORK / "p12pass").read_text().strip()}]
    good = True
    async with async_playwright() as p:
        b = await p.chromium.launch(executable_path="/usr/bin/google-chrome", args=["--headless=new"])

        # 1. With the device certificate: every view, desktop and phone.
        bad = 0
        for w, h, tag in ((1280, 900, "desktop"), (390, 844, "phone")):
            ctx = await b.new_context(viewport={"width": w, "height": h}, proxy=proxy, client_certificates=cert)
            pg = await ctx.new_page()
            errs: list[str] = []
            pg.on("pageerror", lambda e: errs.append(f"pageerror: {e}"))
            pg.on("console", lambda m: m.type == "error" and errs.append(m.text[:200]))
            for name, path in degraded.VIEWS:
                errs.clear()
                resp = await pg.goto(ORIGIN + path)
                await pg.wait_for_timeout(3500)
                await pg.screenshot(path=str(out / f"standalone-{tag}-{name}.png"))
                r = await pg.evaluate(degraded.PROBE)
                r["status"] = resp.status if resp else None
                r["errors"] = list(errs)
                if r["status"] != 200 or r["overflow"] or any(e.startswith("pageerror") for e in errs):
                    bad += 1
                print(f"{tag:7} {name:15} {json.dumps(r, ensure_ascii=False)}", flush=True)
            if tag == "desktop":
                who = await pg.evaluate(WHOAMI)
                good &= line(who["status"] == 200 and who["body"] == {"email": "cert:laptop", "via": "cert", "mode": "standalone"},
                             f"whoami with the certificate: {json.dumps(who)}")
            if tag == "desktop":
                good &= await expiry_banner(pg, out)
                good &= await new_session_dialog(pg, out)
            await ctx.close()
        good &= line(bad == 0, f"views with the certificate: {bad} bad of {2 * len(degraded.VIEWS)}")

        # 2. Without a certificate: the readable refusal page (P49).
        ctx = await b.new_context(proxy=proxy, ignore_https_errors=True)
        pg = await ctx.new_page()
        try:
            resp = await pg.goto(ORIGIN + "/sessions", timeout=15000)
            text = await pg.inner_text("body")
            scripts = await pg.locator("script").count()
            await pg.screenshot(path=str(out / "standalone-no-cert.png"))
            ok = resp is not None and resp.status == 403 and "A device certificate is required." in text \
                and "Remove a revoked certificate" in text and scripts == 0
            got = f"HTTP {resp.status if resp else None}, {scripts} scripts, {json.dumps(text[:120])}"
        except PwError as e:
            ok, got = False, str(e).splitlines()[0][:160]
        good &= line(ok, f"without a certificate: the refusal page ({got})")
        await ctx.close()

        # VS Code, installed by run.sh with `panescope code install`.
        good &= await vscode_opens(b, proxy, cert, out)

        # 3. Revoke while /sessions is open.
        ctx = await b.new_context(proxy=proxy, client_certificates=cert)
        pg = await ctx.new_page()
        sockets: dict[str, dict] = {}

        def on_ws(ws):
            rec = sockets.setdefault(f"{ws.url}#{len(sockets)}", {"closed": None})
            ws.on("close", lambda _ws: rec.__setitem__("closed", rec["closed"] or time.monotonic()))
        pg.on("websocket", on_ws)
        await pg.goto(ORIGIN + "/sessions")
        await pg.wait_for_timeout(4000)
        open_ws = {k: v for k, v in sockets.items() if v["closed"] is None}
        who = await pg.evaluate(WHOAMI)
        good &= line(who["status"] == 200 and len(open_ws) > 0,
                     f"before revoke: whoami {who['status']}, open websockets {sorted(k.split('#')[0] for k in open_ws)}")
        mk = subprocess.run([str(HERE / "ssh.sh"), NAME, "demo", f"truncate -s {BIG_SIZE} ~/Projects/{BIG}"],
                            capture_output=True, text=True, timeout=60)
        dl_status = await pg.evaluate(SLOW_DOWNLOAD, BIG)
        await pg.wait_for_timeout(1500)
        dl = await pg.evaluate(DL_STATE)
        good &= line(mk.returncode == 0 and dl_status == 200 and dl["bytes"] > 0 and not dl["done"]
                     and dl["error"] is None,
                     f"before revoke: a {BIG_SIZE >> 30} GiB download in flight: HTTP {dl_status}, "
                     f"{dl['bytes']} bytes read, error {dl['error']} {mk.stderr.strip()}")
        t_start = time.monotonic()
        rv = subprocess.run([str(HERE / "ssh.sh"), NAME, "demo", "panescope cert revoke laptop"],
                            capture_output=True, text=True, timeout=60)
        t0 = time.monotonic()
        page_t0 = await pg.evaluate("() => { window.__dl.fast = true; return performance.now(); }")
        print(f"     revoke: exit {rv.returncode}, {t0 - t_start:.2f} s: {rv.stdout.strip()} {rv.stderr.strip()}", flush=True)
        refused_at = None
        while time.monotonic() - t0 < 5:
            who = await pg.evaluate(WHOAMI)
            if who["status"] != 200:
                refused_at = time.monotonic()
                break
            await asyncio.sleep(0.1)
        while time.monotonic() - t0 < 5 and any(v["closed"] is None for v in open_ws.values()):
            await asyncio.sleep(0.05)
        await pg.screenshot(path=str(out / "standalone-revoked.png"))
        dt = None if refused_at is None else refused_at - t0
        good &= line(rv.returncode == 0 and dt is not None and dt <= LIMIT,
                     f"after revoke: next fetch {who['status']} after "
                     f"{'never' if dt is None else f'{dt:.2f} s'}")
        closes = {k.split("#")[0]: (None if v["closed"] is None else round(v["closed"] - t0, 2)) for k, v in open_ws.items()}
        good &= line(all(c is not None and c <= LIMIT for c in closes.values()),
                     f"after revoke: websockets closed after (s, from the command's return) {json.dumps(closes)}")
        while time.monotonic() - t0 < 10:
            dl = await pg.evaluate(DL_STATE)
            if dl["endedAt"] is not None:
                break
            await asyncio.sleep(0.1)
        dl_dt = None if dl["endedAt"] is None else (dl["endedAt"] - page_t0) / 1000
        good &= line(dl_dt is not None and dl_dt <= DL_LIMIT and dl["error"] is not None and not dl["done"]
                     and dl["bytes"] < BIG_SIZE,
                     f"after revoke: the download failed after {'never' if dl_dt is None else f'{dl_dt:.2f} s'} "
                     f"(read {dl['bytes']} of {BIG_SIZE} bytes, done {dl['done']}, error {dl['error']})")
        subprocess.run([str(HERE / "ssh.sh"), NAME, "demo", f"rm -f ~/Projects/{BIG}"],
                       capture_output=True, text=True, timeout=60)
        await ctx.close()

        ctx = await b.new_context(proxy=proxy, client_certificates=cert)
        pg = await ctx.new_page()
        try:
            resp = await pg.goto(ORIGIN + "/api/whoami", timeout=15000)
            got = f"HTTP {resp.status if resp else None}"
            refused = resp is None or resp.status in (401, 403)
        except PwError as e:
            got, refused = str(e).splitlines()[0][:160], True
        good &= line(refused, f"a new context with the revoked .p12: refused ({got})")
        await ctx.close()
        await b.close()
    return 0 if good else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
