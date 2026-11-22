#!/usr/bin/python3 -IS
"""Panescope's memory helper: "Clear RAM cache" on the System page, the one action that needs root.

Installed by the user, as root, at /usr/local/libexec/panescope-memory (owned by root, mode 0755);
one sudoers file lets the panel's user run exactly this call without a password
(``panescope memory-helper`` prints the commands):

    panescope-memory drop-caches   write 3 to /proc/sys/vm/drop_caches

Any other argument, no argument or more than one is refused (exit 2) before anything is read.

It runs on the system's Python 3 in isolated mode without the ``site`` module (``-IS``: no
environment variables, no user folder, and no ``.pth`` file of any site-packages folder runs as
root), uses the standard library only and imports nothing from Panescope. It reads nothing from its
caller but its one argument: its environment is replaced by one of its own (PATH included), its
folder is /, its umask 022, the file-size limit the caller passed on through sudo is lifted, and it
starts no other program. It runs no ``sync``: only clean pages are dropped anyway, and a ``sync`` against a hung
network mount cannot be killed and would hold the lock for good. The write itself drops only
pages that are clean and not locked; it does not wait for I/O.

One run at a time: an exclusive lock on /run/panescope-memory.lock (a second run answers "busy").
At most one clear every ten minutes, because every clear slows disk reads for everyone on the
machine for a while: a time stamp beside the lock, /run/panescope-memory.last, holds when the last
run started and when it finished, on the kernel's boot clock with the boot's id. A run within ten
minutes of the later of the two answers "too soon" with the time left. The start is written before
the cache is cleared, so a run that is killed half way counts too. Both files are root's, in a
folder only root can write; after a reboot (a new boot id, a fresh /run) the stamp no longer counts.

What the caller can do to a running helper: signal it through its sudo (sudo passes them on) or
freeze or kill its own cgroup. Either ends or holds the helper at worst: the kernel finishes the
write it is in, the lock goes with the process, the stamp is already written. A frozen helper keeps
the lock, so the caller's next run is busy until it thaws it; nobody else is affected.

Output: one JSON line on stdout, {"action", "result", "detail", ...}: "cached_kib_before" and
"cached_kib_after" (the kernel's Cached in /proc/meminfo, KiB) when done, "retry_after_s" when too
soon. Exit status: 0 done, 1 error, 2 usage, 3 busy (another run holds the lock), 4 too soon.
Written for Python 3.8 and newer (the system Python of older distributions).
"""
import errno
import fcntl
import json
import math
import os
import resource
import stat
import sys
import time

ACTIONS = ("drop-caches",)
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}
LOCK = "/run/panescope-memory.lock"
STAMP = "/run/panescope-memory.last"
INTERVAL_S = 600.0           # the least time between two clears
STAMP_MAX = 4096             # bytes read from the stamp

DONE, ERROR, USAGE, BUSY, TOO_SOON = 0, 1, 2, 3, 4
RESULTS = {DONE: "done", ERROR: "error", USAGE: "usage", BUSY: "busy", TOO_SOON: "too soon"}
USAGE_TEXT = "usage: panescope-memory drop-caches (exactly one argument)"


def boot_clock():
    """Seconds since boot, suspend included; it never goes back within one boot."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


class Stop(Exception):
    """Ends a run with an exit status and a plain reason."""

    def __init__(self, code, detail, extra=None):
        Exception.__init__(self, detail)
        self.code = code
        self.detail = detail
        self.extra = extra or {}


class Machine(object):
    """What the helper reads and writes. The defaults are the real machine; the tests pass invented
    /proc files, a lock and a stamp in a folder of their own, and a clock (the helper never takes
    these from its caller)."""

    def __init__(self, proc="/proc", lock=LOCK, stamp=STAMP, interval=INTERVAL_S, clock=boot_clock,
                 need_root=True):
        self.proc = proc
        self.lock = lock
        self.stamp = stamp
        self.interval = interval
        self.clock = clock
        self.need_root = need_root

    def path(self, *parts):
        return os.path.join(self.proc, *parts)


# --- reading /proc ---------------------------------------------------------------------------

def _read(path, limit=1 << 20):
    with open(path, "r", encoding="utf-8", errors="surrogateescape") as f:
        return f.read(limit)


def read_cached(m):
    """The kernel's Cached in KiB, or None."""
    try:
        for line in _read(m.path("meminfo")).splitlines():
            if line.startswith("Cached:"):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def boot_id(m):
    try:
        v = _read(m.path("sys", "kernel", "random", "boot_id"), 64).strip()
    except OSError as e:
        raise Stop(ERROR, "cannot read the boot id (%s); nothing was cleared" % (e.strerror or e))
    if not v:
        raise Stop(ERROR, "the boot id is empty; nothing was cleared")
    return v


def size(kib):
    """A size for a person, written as the card writes it (``formatBytes`` in the SPA): powers of
    1024 up to TiB, one decimal below 100, whole from 100 up, halves rounded up."""
    v, i = kib * 1024.0, 0
    while v >= 1024 and i < len(UNITS) - 1:
        v /= 1024
        i += 1
    if i == 0 or v >= 100:
        return "%d %s" % (math.floor(v + 0.5), UNITS[i])
    return "%.1f %s" % (math.floor(v * 10 + 0.5) / 10, UNITS[i])


UNITS = ("B", "KiB", "MiB", "GiB", "TiB")


def minutes(s, up=True):
    """Whole minutes, rounded up (a wait) or down (a time ago), at least 1."""
    n = max(1, int(math.ceil(s / 60.0) if up else s // 60))
    return "1 minute" if n == 1 else "%d minutes" % n


# --- the lock and the time stamp --------------------------------------------------------------

def take_lock(path):
    """An exclusive lock for the whole run; None when another run holds it."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as e:
        raise Stop(ERROR, "cannot open the lock %s (%s)" % (path, e.strerror or e))
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
        os.close(fd)
        raise Stop(ERROR, "the lock %s is not a file of this user" % path)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        os.close(fd)
        if e.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
            return None
        raise Stop(ERROR, "cannot lock %s (%s)" % (path, e.strerror or e))
    return fd


def _bad_stamp(path, why):
    return Stop(ERROR, "the time stamp %s %s; nothing was cleared (root can remove the file)" % (path, why))


def load_stamp(path):
    """The last run's {"boot_id", "started", "finished"}, or None when there is none. Anything that
    is not a sound stamp of this user is refused: the interval fails closed."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise _bad_stamp(path, "cannot be read (%s)" % (e.strerror or e))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o022:
            raise _bad_stamp(path, "is not a file of this user alone")
        raw = os.read(fd, STAMP_MAX + 1)
    except OSError as e:
        raise _bad_stamp(path, "cannot be read (%s)" % (e.strerror or e))
    finally:
        os.close(fd)
    try:
        v = json.loads(raw.decode("utf-8")) if len(raw) <= STAMP_MAX else None
    except (ValueError, UnicodeDecodeError):
        v = None
    ok = isinstance(v, dict) and isinstance(v.get("boot_id"), str) and _number(v.get("started")) \
        and (v.get("finished") is None or _number(v.get("finished")))
    if not ok:
        raise _bad_stamp(path, "is not a time stamp this helper wrote")
    return v


def _number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x >= 0


def save_stamp(path, value):
    """Written whole or not at all (a new file, then a rename), readable by root alone. A short write
    (a file-size limit, a full disk) leaves the old stamp in place and stops the run."""
    tmp = path + ".tmp"
    data = json.dumps(value, sort_keys=True).encode("utf-8")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            n = os.write(fd, data)
            if n != len(data):
                raise OSError(errno.EFBIG, "only %d of %d bytes written" % (n, len(data)))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except OSError as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise Stop(ERROR, "cannot write the time stamp %s (%s)" % (path, e.strerror or e))


def lift_file_size_limit():
    """sudo passes the caller's resource limits on, and a small RLIMIT_FSIZE would cut the stamp short.
    Root lifts it; an ordinary user (the tests) can raise the soft limit to the hard one only."""
    try:
        _, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
        try:
            resource.setrlimit(resource.RLIMIT_FSIZE, (resource.RLIM_INFINITY, resource.RLIM_INFINITY))
        except (OSError, ValueError):
            resource.setrlimit(resource.RLIMIT_FSIZE, (hard, hard))
    except (OSError, ValueError):
        pass  # the short-write check in save_stamp still holds


def check_interval(m, boot, now):
    """Stop(TOO_SOON) within the interval of the last run's start or end, whichever is later."""
    last = load_stamp(m.stamp)
    if last is None or last["boot_id"] != boot:
        return
    at = max(last["started"], last["finished"] or 0)
    ago = now - at
    if ago < 0:
        raise _bad_stamp(m.stamp, "lies in the future")
    if ago < m.interval:
        left = m.interval - ago
        raise Stop(TOO_SOON, "too soon: the RAM cache was cleared %s ago; it can be cleared again in %s "
                   "(at most once every %s)" % (minutes(ago, up=False) if ago >= 60 else "less than a minute",
                                                minutes(left), minutes(m.interval)),
                   {"retry_after_s": int(math.ceil(left))})


# --- the action --------------------------------------------------------------------------------

def drop_caches(m):
    boot = boot_id(m)
    started = m.clock()
    check_interval(m, boot, started)
    save_stamp(m.stamp, {"boot_id": boot, "started": started, "finished": None})
    before = read_cached(m)
    try:
        fd = os.open(m.path("sys", "vm", "drop_caches"), os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            os.write(fd, b"3\n")
        finally:
            os.close(fd)
    except OSError as e:
        raise Stop(ERROR, "cannot write /proc/sys/vm/drop_caches (%s)" % (e.strerror or e))
    after = read_cached(m)
    detail = "RAM cache cleared"
    if before is not None and after is not None:
        detail += " (%s cached before, %s after)" % (size(before), size(after))
    try:  # the start is in the stamp already, so the interval holds without the end
        save_stamp(m.stamp, {"boot_id": boot, "started": started, "finished": max(started, m.clock())})
    except Stop as e:
        detail += "; " + e.detail
    return detail, {"cached_kib_before": before, "cached_kib_after": after}


# --- the run -----------------------------------------------------------------------------------

def run(argv, m):
    """(exit status, the result object). ``argv`` is everything after the program name."""
    if len(argv) != 1 or argv[0] not in ACTIONS:
        return USAGE, {"action": None, "result": RESULTS[USAGE], "detail": USAGE_TEXT}
    out = {"action": argv[0]}
    try:
        if m.need_root and os.geteuid() != 0:
            raise Stop(ERROR, "must run as root (through sudo)")
        fd = take_lock(m.lock)
        if fd is None:
            raise Stop(BUSY, "busy: the RAM cache is being cleared")
        try:
            detail, extra = drop_caches(m)
        finally:
            os.close(fd)
        code = DONE
        out.update(extra)
    except Stop as e:
        code, detail = e.code, e.detail
        out.update(e.extra)
    out["result"] = RESULTS[code]
    out["detail"] = detail
    return code, out


def std_fds():
    """A closed stdin, stdout or stderr is opened on /dev/null first, so no file the helper opens
    (the lock) lands on one of them."""
    for fd in (0, 1, 2):
        try:
            os.fstat(fd)
        except OSError:
            n = os.open(os.devnull, os.O_RDWR)
            if n != fd:
                os.dup2(n, fd)
                os.close(n)


def main(argv=None, m=None):
    std_fds()
    code, out = run(sys.argv[1:] if argv is None else argv, m or Machine())
    try:
        sys.stdout.write(json.dumps(out, sort_keys=True) + "\n")
        sys.stdout.flush()
    except (OSError, ValueError, AttributeError):  # nobody reads the line; the work is done anyway
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
        except OSError:
            pass
    return code


if __name__ == "__main__":
    os.environ.clear()
    os.environ.update(ENV)
    os.umask(0o022)
    os.chdir("/")
    lift_file_size_limit()
    sys.exit(main())
