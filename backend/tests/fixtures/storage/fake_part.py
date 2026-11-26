"""Fake part processes and probes for the slow-drive lane: ``python fake_part.py MODE LOG [ARGS...]``.

* ``probe FLAG MOUNT`` — a probe: waits without a word while FLAG exists (a drive that does not answer),
  else prints sizes as ``stat -f -c '%b %f %a %S %c %d'`` does;
* ``real ARGS`` — scan.py's own ``main(ARGS)`` (a real part or join);
* ``hangon FLAG PREFIX ARGS`` — a real part whose listing of a folder named PREFIX… waits without a word
  while FLAG exists (the drive stops answering inside that folder; ``FLAG.down`` is made then, which the
  probe waits on) and goes on once FLAG is removed;
* ``hangalways PREFIX ARGS`` — a real part that hangs for good, without a word, in a folder named PREFIX…
  (the probe still answers);
* ``chatty SECS ARGS`` — a progress line every 0.2 s for SECS seconds, then a real part (``ARGS``);
* ``lineonce DELAY`` — waits DELAY seconds without a word, prints one progress line, then hangs without a
  word (pid logged);
* ``mute`` — no line, hangs (pid logged);
* ``stubborn`` — ignores SIGTERM, no line, hangs (pid logged): it needs SIGKILL;
* ``stuckchild`` — a child in its group that ignores SIGTERM; the leader ends at once on SIGTERM;
* ``frozen DB`` — takes the database's write lock, then no line, hangs (a part frozen in a write);
* ``fail`` — an error line, exit 1;
* ``scopefail`` — no line, "Failed to start transient scope unit" on stderr, exit 1.
Every start is logged as ``start MODE <time>``.
"""
import os
import signal
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..")))
mode, log = sys.argv[1], sys.argv[2]
args = sys.argv[3:]


def note(s):
    with open(log, "a") as f:
        f.write(s + "\n")


note(f"start {mode} {time.time():.6f}")
if mode == "probe":
    flag = args[0]
    while os.path.exists(flag):
        time.sleep(0.02)
    print("1000 400 300 4096 5000 1000", flush=True)
elif mode == "real":
    from panescope.storage import scan
    sys.exit(scan.main(args))
elif mode in ("hangon", "hangalways"):
    flag, prefix, rest = (args[0], args[1], args[2:]) if mode == "hangon" else (None, args[0], args[1:])
    from panescope.storage import scan
    real = scan.os.scandir

    def slow_scandir(path):
        if os.path.basename(path).startswith(prefix):
            if flag is None:
                time.sleep(300)
            if os.path.exists(flag):
                open(flag + ".down", "w").close()
                note(f"hung {path}")
            while os.path.exists(flag):
                time.sleep(0.02)
        return real(path)

    scan.os.scandir = slow_scandir
    sys.exit(scan.main(rest))
elif mode == "chatty":
    end = time.time() + float(args[0])
    while time.time() < end:
        print('{"t":"progress","path":"/","read":0,"skipped":0,"folders":0,"entries":0}', flush=True)
        time.sleep(0.2)
    from panescope.storage import scan
    sys.exit(scan.main(args[1:]))
elif mode == "lineonce":
    note(f"pid {os.getpid()}")
    time.sleep(float(args[0]))
    print('{"t":"progress","path":"/","read":0,"skipped":0,"folders":0,"entries":0}', flush=True)
    time.sleep(300)
elif mode == "mute":
    note(f"pid {os.getpid()}")
    time.sleep(300)
elif mode == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    note(f"pid {os.getpid()}")
    time.sleep(300)
elif mode == "stuckchild":
    child = subprocess.Popen([sys.executable, "-c", "import signal, time\n"
                              "signal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(300)"])
    note(f"child {child.pid}")
    time.sleep(300)
elif mode == "frozen":
    conn = sqlite3.connect(args[0], isolation_level=None)
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("UPDATE part_rounds SET parts=parts")
    note(f"pid {os.getpid()}")
    time.sleep(300)
elif mode == "fail":
    print('{"t":"error","error":"PartError: something broke"}', flush=True)
    sys.exit(1)
elif mode == "scopefail":
    print("Failed to start transient scope unit: no user manager", file=sys.stderr, flush=True)
    sys.exit(1)
