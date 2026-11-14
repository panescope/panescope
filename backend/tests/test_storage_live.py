"""Live (read-only) scan of a small local mount, checked against statvfs (D38).

The mount is ``PANESCOPE_LIVE_MOUNT`` when set, otherwise the ext4 mount with the least data in use
(under 20 GiB, ``/`` excluded), so the test names no path of a particular machine (P57).
"""
import gzip
import io
import json
import os

import pytest

from panescope.storage import scan

MAX_USED = 20 << 30


def _used(mount: str) -> int:
    v = os.statvfs(mount)
    return (v.f_blocks - v.f_bfree) * v.f_frsize


def _pick_mount() -> str | None:
    env = os.environ.get("PANESCOPE_LIVE_MOUNT")
    if env:
        return env
    best = None
    try:
        with open("/proc/self/mountinfo") as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    for line in lines:
        left, _, right = line.partition(" - ")
        fields, rfields = left.split(), right.split()
        if len(fields) < 5 or not rfields or rfields[0] != "ext4" or fields[3] != "/":
            continue
        mount = fields[4].replace("\\040", " ")
        if mount == "/" or not os.access(mount, os.R_OK | os.X_OK):
            continue
        try:
            used = _used(mount)
        except OSError:
            continue
        if used < MAX_USED and (best is None or used < best[0]):
            best = (used, mount)
    return best[1] if best else None


MOUNT = _pick_mount()


@pytest.mark.live
@pytest.mark.skipif(not MOUNT or not os.path.ismount(MOUNT), reason=f"no small ext4 mount to scan ({MOUNT})")
def test_live_scan_matches_statvfs(tmp_path):
    out = io.StringIO()
    dest = tmp_path / "t.json.gz"
    done = scan.run(MOUNT, str(dest), 1, stdout=out)
    used = _used(MOUNT)
    # ext4 metadata (journal, inode tables) is in df's "used" but in no file: allow 2 %
    assert abs(done["scanned"] - used) <= 0.02 * used, (MOUNT, done["scanned"], used)
    with gzip.open(dest) as f:
        tf = json.load(f)
    assert tf["root"]["s"] == done["scanned"] and tf["mount"] == MOUNT
    assert done["nodes"] < 30_000 and dest.stat().st_size < 2 << 20
