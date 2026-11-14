"""P36: the Playwright view pass (deploy/degraded-test/check.py) against the test VM.

    PANESCOPE_TEST_VM_WORK=<run dir>/.work python3 deploy/test-vm/check.py OUT_DIR [--socks PORT]

Runs degraded-test/check.py unchanged, with two differences: the secret is read from
the run's .work/secret (PANESCOPE_TEST_VM_WORK; run.sh copies it out of ~demo/.config/panescope/), and Chrome is
started with the guest's SOCKS5 relay (socks5.py, forwarded to the host's 127.0.0.1:PORT, the
`relay` port in the run directory's `ports` file unless --socks names one) as its proxy, loopback included. So http://127.0.0.1:8765 is the panel *inside* the guest, its Origin
matches the `origin` run.sh sets, and the host's own port 8765 is never contacted.
"""
import asyncio
import importlib.util
import os
import pathlib
import sys

from playwright.async_api import BrowserType

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("degraded_check", HERE.parent / "degraded-test" / "check.py")
degraded = importlib.util.module_from_spec(spec)
spec.loader.exec_module(degraded)
# degraded-test reads HERE/.work/secret: point HERE at the directory holding the run's .work/
if not os.environ.get("PANESCOPE_TEST_VM_WORK"):
    raise SystemExit("check.py: set PANESCOPE_TEST_VM_WORK to the run's .work/ (run.sh does)")
RUN = pathlib.Path(os.environ["PANESCOPE_TEST_VM_WORK"]).parent
degraded.HERE = RUN


def relay_port() -> int:
    for ln in (RUN / "ports").read_text().splitlines():
        k, _, v = ln.partition("=")
        if k == "relay" and v.isdigit():
            return int(v)
    raise SystemExit(f"check.py: no relay port in {RUN / 'ports'}")


if "--socks" not in sys.argv:
    socks = relay_port()
else:
    i = sys.argv.index("--socks")
    socks = int(sys.argv[i + 1])
    del sys.argv[i:i + 2]
_launch = BrowserType.launch


async def _launch_via_socks(self, *a, **kw):
    kw["args"] = [*kw.get("args", []), f"--proxy-server=socks5://127.0.0.1:{socks}",
                  "--proxy-bypass-list=<-loopback>"]
    return await _launch(self, *a, **kw)


BrowserType.launch = _launch_via_socks
sys.argv += ["--port", "8765"]
raise SystemExit(asyncio.run(degraded.main()))
