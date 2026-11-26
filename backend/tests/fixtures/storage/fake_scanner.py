"""Fake scanner for scheduler tests: ``python fake_scanner.py MODE LOG MOUNT OUT SCAN_ID``.

* ``slow``  — log start/end with fine timestamps, sleep 0.3 s, then run the real scanner;
* ``hang``  — one progress line, a ``sleep`` child in the same process group (pid logged), hang;
* ``stubborn`` — ignore SIGTERM, one progress line, hang (needs SIGKILL);
* ``fail``  — a line on stderr, exit 3;
* ``nodone`` — exit 0 without a summary;
* ``ticking`` — a progress line every 0.1 s for 1.5 s, then the real scanner (busy, never silent);
* ``mute`` — no line at all, hang (pid logged).
"""
import json
import os
import signal
import subprocess
import sys
import time

# backend/ (three levels up): the scheduler no longer sets the scan's cwd (P31)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..")))
mode, log, mount, out, sid = sys.argv[1:6]


def note(s):
    with open(log, "a") as f:
        f.write(s + "\n")


def progress():
    print(json.dumps({"t": "progress", "dirs": 5, "files": 7, "bytes": 1234, "path": mount + "/x"}), flush=True)


if mode == "slow":
    note(f"start {mount} {time.time():.6f}")
    time.sleep(0.3)
    from panescope.storage import scan
    scan.run(mount, out, int(sid), progress_every=0.0, mounts_below=set())
    note(f"end {mount} {time.time():.6f}")
elif mode == "hang":
    child = subprocess.Popen(["sleep", "300"])
    note(f"child {child.pid}")
    progress()
    time.sleep(300)
elif mode == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    note(f"pid {os.getpid()}")
    progress()
    time.sleep(300)
elif mode == "fail":
    print("boom: something broke", file=sys.stderr, flush=True)
    sys.exit(3)
elif mode == "nodone":
    progress()
elif mode == "ticking":
    end = time.time() + 1.5
    while time.time() < end:
        progress()
        time.sleep(0.1)
    from panescope.storage import scan
    scan.run(mount, out, int(sid), progress_every=0.0, mounts_below=set())
elif mode == "mute":
    note(f"pid {os.getpid()}")
    time.sleep(300)
