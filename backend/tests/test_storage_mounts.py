"""P20 mount auto-detection: mountinfo parsing, rules, config wiring, nightly re-detect."""
import asyncio
import contextlib
import dataclasses
import os

import pytest

from panescope import config
from panescope.storage import mounts as M
from panescope.storage import scheduler as S
from tests.test_storage_scheduler import T0, mk

# A workstation (LVM root, /boot, a data disk, a second disk mounted twice, once under a
# home dir, an ext4 image on a loop device) plus the usual noise.
BOX = """\
22 1 253:0 / / rw,relatime shared:1 - ext4 /dev/mapper/vg-root rw
23 22 0:5 / /dev rw shared:2 - devtmpfs udev rw
24 22 0:21 / /proc rw shared:12 - proc proc rw
25 22 0:22 / /sys rw shared:7 - sysfs sysfs rw
26 22 0:25 / /run rw shared:5 - tmpfs tmpfs rw
27 22 259:2 / /boot rw shared:30 - ext4 /dev/nvme0n1p2 rw
28 27 259:1 / /boot/efi rw shared:31 - vfat /dev/nvme0n1p1 rw
29 22 8:1 / /srv rw shared:32 - ext4 /dev/sda1 rw
30 22 259:5 / /home/alice/media rw shared:33 - ext4 /dev/nvme1n1p1 rw
31 22 259:5 / /media rw shared:33 - ext4 /dev/nvme1n1p1 rw
32 29 7:3 / /srv/vm rw shared:34 - ext4 /dev/loop3 rw
34 22 7:1 / /snap/core22/1663 ro shared:36 - squashfs /dev/loop1 ro
35 22 0:50 / /var/lib/docker/overlay2/abc/merged rw shared:37 - overlay overlay rw
36 26 0:51 / /run/user/2000 rw shared:38 - tmpfs tmpfs rw
37 22 0:52 / /tmp rw shared:39 - tmpfs tmpfs rw
"""


def detect(text, **kw):
    kw.setdefault("is_dir", lambda p: True)
    return M.detect(text, **kw)


def test_this_kind_of_box():
    assert detect(BOX) == ["/", "/srv", "/media", "/srv/vm"]


# A container (docker): overlay root, bind mounts of host directories and files.
CONTAINER = """\
600 500 0:90 / / rw,relatime - overlay overlay rw,lowerdir=/var/lib/docker/overlay2/l/X
601 600 0:91 / /proc rw - proc proc rw
610 600 253:0 /home/u/repo/dist /dist ro,relatime - ext4 /dev/mapper/vg-root rw
611 600 253:0 /home/u/repo/backend /app ro,relatime - ext4 /dev/mapper/vg-root rw
612 600 253:0 /var/lib/docker/containers/abc/resolv.conf /etc/resolv.conf rw - ext4 /dev/mapper/vg-root rw
613 600 253:0 /var/lib/docker/containers/abc/hosts /etc/hosts rw - ext4 /dev/mapper/vg-root rw
614 600 253:0 /home/u/inside.sh /inside.sh ro - ext4 /dev/mapper/vg-root rw
615 600 8:33 / /data rw - ext4 /dev/sdc1 rw
616 600 8:33 /sub /data2 rw - ext4 /dev/sdc1 rw
"""


def test_container_bind_mounts():
    files = {"/etc/resolv.conf", "/etc/hosts", "/inside.sh"}
    out = detect(CONTAINER, is_dir=lambda p: p not in files)
    # files dropped; /data2 lies inside /data (same device, listed at its root)
    assert out == ["/dist", "/app", "/data"]


def test_btrfs_subvolumes_kept():
    text = ("30 1 0:40 /@ / rw - btrfs /dev/nvme0n1p2 rw\n"
            "31 30 0:40 /@home /home rw - btrfs /dev/nvme0n1p2 rw\n")
    assert detect(text) == ["/", "/home"]


def test_is_dir_errors_drop_the_mount():
    def boom(p):
        raise PermissionError(p)
    assert detect(BOX, is_dir=boom) == []


def test_network_and_escapes_and_overmount():
    text = BOX + """\
40 22 0:60 / /mnt/nfs rw shared:40 - nfs4 fileserver:/export/home rw
41 22 0:61 /sub /mnt/nfs2 rw shared:41 - nfs4 fileserver:/export/home rw
42 22 0:62 / /mnt/same\\040name rw shared:42 - nfs4 fileserver:/export/home rw
43 22 0:63 / /mnt/zpool rw shared:43 - zfs tank/data rw
44 22 0:64 / /mnt/sshfs rw shared:44 - fuse.sshfs me@host:/ rw
45 22 0:65 / /srv rw shared:45 - tmpfs tmpfs rw
"""
    out = detect(text)
    # nfs: same export + root mounted twice → shortest path; another root is separate
    assert "/mnt/nfs" in out and "/mnt/nfs2" in out and "/mnt/same name" not in out
    assert "/mnt/zpool" in out and "/mnt/sshfs" in out
    # a tmpfs mounted over /srv hides the disk: neither is listed
    assert "/srv" not in out


def test_include_exclude():
    out = detect(BOX, include=["/srv/extra", "/srv"], exclude=["/srv/vm"])
    assert out == ["/", "/srv", "/media", "/srv/extra"]


def test_garbage_lines_ignored():
    assert detect("nonsense\n\n1 2 3\n" + BOX) == detect(BOX)


def test_real_mountinfo_parses():
    out = M.detect()
    assert all(m.startswith("/") for m in out)


# --- config wiring ------------------------------------------------------------------------

@pytest.fixture
def storage_cfg(tmp_path, monkeypatch):
    from panescope.routers import storage as R
    path = tmp_path / "panescope.toml"
    monkeypatch.setenv("PANESCOPE_CONFIG", str(path))
    monkeypatch.delenv("PANESCOPE_STORAGE_MOUNTS", raising=False)
    monkeypatch.delenv("PANESCOPE_STORAGE_WEEKLY", raising=False)
    monkeypatch.delenv("PANESCOPE_STORAGE_SLOW", raising=False)
    real = M.detect
    table = {"text": BOX, "is_dir": lambda p: True}
    monkeypatch.setattr(M, "detect", lambda text=None, include=(), exclude=(), **kw: real(
        table["text"], include=include, exclude=exclude, is_dir=table["is_dir"], **kw))
    monkeypatch.setattr(M, "read_mountinfo", lambda: table["text"])

    def load(text: str, mountinfo: str = BOX, is_dir=None):
        table["text"] = mountinfo
        table["is_dir"] = is_dir or (lambda p: True)
        path.write_text(text)
        config.reload()
        return R.StorageConfig.from_env()
    yield load
    monkeypatch.undo()
    config.reload()


def test_auto_with_weekly_and_include(storage_cfg):
    c = storage_cfg('[storage]\nweekly = ["/media"]\ninclude = ["/data"]\nexclude = ["/srv/vm"]\n')
    assert c.auto and c.mounts == ["/", "/srv", "/data"]
    assert c.weekly == ["/media"]   # an attached weekly drive stays weekly


def test_explicit_mounts_disable_detection(storage_cfg):
    c = storage_cfg('[storage]\nmounts = ["/", "/mnt/x"]\nweekly = ["/mnt/x", "/mnt/y"]\n')
    assert not c.auto and c.mounts == ["/", "/mnt/x"] and c.weekly == ["/mnt/y"]


def test_bad_include_refuses(storage_cfg):
    from panescope.routers.storage import StorageConfigError
    with pytest.raises(StorageConfigError, match="storage.include"):
        storage_cfg('[storage]\ninclude = ["relative/path"]\n')


# --- nightly re-detection ------------------------------------------------------------------

def test_nightly_redetect(tmp_path):
    found = [["/", "/mnt/a"]]
    st, sch = mk(tmp_path, ["/"], redetect=lambda: found[0])

    async def go():
        assert await sch.tick(T0) == []
        assert sch.mounts == ["/"]
        night = S.next_daily(T0, 4)
        assert sorted(await sch.tick(night)) == ["/", "/mnt/a"]
        assert sch.mounts == ["/", "/mnt/a"]

        def boom():
            raise OSError("x")
        sch.redetect = boom
        sch.queue.clear()
        await sch.tick(sch.next_nightly)          # failure keeps the old list
        assert sch.mounts == ["/", "/mnt/a"]

    asyncio.run(go())


# --- drives marked as slow ([storage] slow) -----------------------------------------------

DETECT = M.detect

# BOX plus a share on a file server, a bind mount of a folder of it, the same export mounted again (its own
# device number), a second server's share, a local disk mounted inside the share, and a zfs pool.
NET = BOX + """\
50 22 0:70 / /mnt/share rw shared:50 - nfs4 filer.example:/export/team rw
51 22 0:70 /projects /srv/team-projects rw shared:50 - nfs4 filer.example:/export/team rw
52 22 0:71 / /mnt/share-again rw shared:52 - nfs4 filer.example:/export/team rw
53 22 0:72 / /mnt/other rw shared:53 - fuse.sshfs someone@host.example:/data rw
54 50 8:49 / /mnt/share/inner rw shared:54 - ext4 /dev/sdd1 rw
55 22 0:73 / /mnt/pool rw shared:55 - zfs tank/pool rw
"""


@contextlib.contextmanager
def no_drive_calls():
    """Inside, every call that touches a drive raises: the path test must not need one. Restored at once on
    the way out, so nothing else (pytest's report, temp-dir clean-up) ever sees the fence."""
    touched_calls: list = []

    def touched(*a, **k):
        touched_calls.append(a)
        raise AssertionError(f"a drive was touched: {a!r}")
    fenced = [(os, n) for n in ("stat", "lstat", "statvfs", "listdir", "scandir", "access")] + \
             [(os.path, n) for n in ("realpath", "isdir", "exists", "islink", "ismount")]
    real = [(mod, n, getattr(mod, n)) for mod, n in fenced]
    for mod, n in fenced:
        setattr(mod, n, touched)
    try:
        yield touched_calls
    finally:
        for mod, n, f in real:
            setattr(mod, n, f)


@pytest.mark.parametrize("path, drive", [
    ("/mnt/share", "/mnt/share"),
    ("/mnt/share/a/b.txt", "/mnt/share"),
    ("/mnt/share/", "/mnt/share"),
    ("//mnt//share/./a", "/mnt/share"),
    ("/mnt/share/../elsewhere", "/mnt/share"),       # the walk passes through the drive
    ("/mnt/x/../share/a", "/mnt/share"),
    ("/mnt/share/inner/f", "/mnt/share"),            # a disk mounted inside the drive is reached through it
    ("/srv/team-projects/p1", "/mnt/share"),         # a bind mount of a folder of the drive
    ("/mnt/share-again/a", "/mnt/share"),            # the same export mounted again
    ("/mnt/shared/a", None),                         # a longer name is not "under"
    ("/mnt/share-again2", None),
    ("/mnt/other/a", None),
    ("/mnt", None),
    ("/", None),
    ("/mnt/x/..", None),
    ("/../../mnt/x", None),
])
def test_slow_test_text_and_mount_table_only(path, drive):
    with no_drive_calls() as touched:
        try:
            got = M.slow_drive_of(path, ["/mnt/share"], text=NET)
        except AssertionError:
            got = "raised"
    assert touched == [] and got == drive


def test_slow_test_reads_the_mount_table_once(monkeypatch):
    calls = []
    monkeypatch.setattr(M, "read_mountinfo", lambda: calls.append(1) or NET)
    test = M.slow_test(["/mnt/share", "/mnt/other"])
    assert [test(p) for p in ("/mnt/other/x", "/srv/team-projects", "/srv", "/mnt/share")] == \
        ["/mnt/other", "/mnt/share", None, "/mnt/share"]
    assert calls == [1]


def test_slow_test_nothing_marked_reads_nothing(monkeypatch):
    def boom():
        raise AssertionError("read")
    monkeypatch.setattr(M, "read_mountinfo", boom)
    assert M.slow_drive_of("/mnt/share/x", []) is None


def test_slow_test_not_mounted_marks_the_path_alone():
    with no_drive_calls() as touched:
        got = [M.slow_drive_of("/mnt/gone/a", ["/mnt/gone"], text=BOX),
               M.slow_drive_of("/mnt/gone2", ["/mnt/gone"], text=BOX),
               M.slow_drive_of("/srv/a", ["/mnt/gone"], text="")]
    assert touched == [] and got == ["/mnt/gone", None, None]


def test_slow_test_root_and_relative():
    assert M.slow_drive_of("/anything", ["/"], text=NET) == "/"
    real = os.getcwd
    try:
        os.getcwd = lambda: "/mnt/share/work"
        inside = M.slow_drive_of("notes.txt", ["/mnt/share"], text=NET)
        os.getcwd = lambda: "/srv"
        outside = M.slow_drive_of("notes.txt", ["/mnt/share"], text=NET)
    finally:
        os.getcwd = real
    assert inside == "/mnt/share" and outside is None


def test_network_mounts_from_the_table_alone():
    with no_drive_calls() as touched:
        got = M.network_mounts(NET), M.network_mounts(BOX)
    assert touched == [] and got == (["/mnt/share", "/srv/team-projects", "/mnt/share-again", "/mnt/other"], [])


def test_slow_drive_leaves_both_lists(storage_cfg):
    c = storage_cfg('[storage]\nslow = ["/mnt/share"]\nweekly = ["/media", "/mnt/share"]\n'
                    'include = ["/mnt/share/inner", "/data"]\n', NET)
    assert c.slow == ("/mnt/share",)
    assert c.mounts == ["/", "/srv", "/srv/vm", "/mnt/other", "/mnt/pool", "/data"]
    assert c.weekly == ["/media"]


def test_slow_drive_leaves_explicit_mounts(storage_cfg):
    c = storage_cfg('[storage]\nslow = ["/mnt/share"]\nmounts = ["/", "/mnt/share", "/srv/team-projects"]\n'
                    'weekly = ["/mnt/share-again", "/media"]\n', NET)
    assert not c.auto and c.mounts == ["/"] and c.weekly == ["/media"]


def test_slow_drive_env_form(storage_cfg, monkeypatch):
    monkeypatch.setenv("PANESCOPE_STORAGE_SLOW", "/mnt/other, /mnt/share")
    c = storage_cfg("", NET)
    assert c.slow == ("/mnt/other", "/mnt/share")
    assert "/mnt/other" not in c.mounts and "/mnt/share" not in c.mounts and "/mnt/share-again" not in c.mounts


def test_bad_slow_refuses(storage_cfg):
    from panescope.routers.storage import StorageConfigError
    with pytest.raises(StorageConfigError, match="storage.slow"):
        storage_cfg('[storage]\nslow = ["mnt/share"]\n', NET)


def test_slow_drive_not_redetected(storage_cfg, monkeypatch, tmp_path):
    from panescope.routers import storage as R
    c = storage_cfg('[storage]\nslow = ["/mnt/share"]\n', BOX)   # not mounted at the start
    assert c.auto and "/mnt/share" not in c.mounts
    st = R.StorageState(dataclasses.replace(c, enabled=True, dir=tmp_path))
    # mounted later: the nightly re-detection sees it, and leaves it (and its bind mount) out
    monkeypatch.setattr(M, "read_mountinfo", lambda: NET)
    monkeypatch.setattr(M, "detect", lambda text=None, include=(), exclude=(), **kw: DETECT(
        NET, include=include, exclude=exclude, is_dir=lambda p: True, **kw))
    found = st.scheduler.redetect()
    assert "/mnt/share" not in found and "/srv/team-projects" not in found and "/mnt/other" in found
    # in no list of the ordinary scheduler; listed (and scanned) only through the slow-drive lane
    assert "/mnt/share" not in st.ordinary_mounts and "/mnt/share" not in st.scheduler.all_mounts
    assert st.slow == ["/mnt/share"] and st.all_mounts[-1] == "/mnt/share" and st.queue_of("/mnt/share") is st.lane


# A USB disk through a FUSE daemon (ntfs-3g), marked as slow, with a disk mounted inside it.
USB = """\
1 0 8:1 / / rw - ext4 /dev/sda1 rw
2 1 8:17 / /mnt/usb rw - fuseblk /dev/sdb1 rw
3 2 8:33 / /mnt/usb/inner rw - ext4 /dev/sdc1 rw
4 1 8:49 / /mnt/data rw - ext4 /dev/sdd1 rw
"""


def test_detection_never_stats_a_marked_drive(storage_cfg, tmp_path):
    from panescope.routers import storage as R
    seen = []

    def is_dir(p):
        seen.append(p)
        if M.slow_drive_of(p, ["/mnt/usb"], text=USB) is not None:
            raise AssertionError(f"a marked drive was touched: {p}")
        return True
    c = storage_cfg('[storage]\nslow = ["/mnt/usb"]\n', USB, is_dir=is_dir)
    assert c.mounts == ["/", "/mnt/data"] and sorted(seen) == ["/", "/mnt/data"]
    seen.clear()
    st = R.StorageState(dataclasses.replace(c, enabled=True, dir=tmp_path))
    assert st.scheduler.redetect() == ["/", "/mnt/data"] and sorted(seen) == ["/", "/mnt/data"]


def test_detect_skip_drops_before_is_dir():
    seen = []
    out = M.detect(USB, is_dir=lambda p: seen.append(p) or True, skip=lambda p: p.startswith("/mnt/usb") or None)
    assert out == ["/", "/mnt/data"] and seen == ["/", "/mnt/data"]


# The root filesystem on 8:1 with bind mounts of folders of it and of all of it, and btrfs subvolumes of one pool.
SAME_DEV = """\
1 0 8:1 / / rw - ext4 /dev/sda1 rw
2 1 8:1 /srv/share /mnt/share rw - ext4 /dev/sda1 rw
3 1 8:1 /srv/share/sub /mnt/sub rw - ext4 /dev/sda1 rw
4 1 8:1 /srv/www /var/www rw - ext4 /dev/sda1 rw
5 1 8:1 / /mnt/whole rw - ext4 /dev/sda1 rw
10 1 0:40 /@data /data rw - btrfs /dev/sdb1 rw
11 10 0:40 /@data/proj /data/proj rw - btrfs /dev/sdb1 rw
12 1 0:40 /@scratch /scratch rw - btrfs /dev/sdb1 rw
"""


@pytest.mark.parametrize("slow, path, drive", [
    (["/mnt/share"], "/", None),                   # the root filesystem shares the device: not swallowed
    (["/mnt/share"], "/data", None),
    (["/mnt/share"], "/home/u", None),
    (["/mnt/share"], "/var/www/a", None),          # a bind mount of another folder of the same filesystem
    (["/mnt/share"], "/mnt/share/a", "/mnt/share"),
    (["/mnt/share"], "/mnt/sub/a", "/mnt/share"),  # a bind mount of a folder inside the drive
    (["/mnt/share"], "/mnt/whole/x", None),        # a bind mount of the whole filesystem holds more than the drive
    (["/mnt/whole"], "/mnt/share/a", "/mnt/whole"),
    (["/mnt/whole"], "/home/u", None),             # never the root, though it shows the same filesystem
    (["/data/proj"], "/data/x", None),             # a mount that holds the marked one is not marked
    (["/data/proj"], "/scratch/x", None),          # another subvolume of the same pool
    (["/data/proj"], "/data/proj/x", "/data/proj"),
    (["/data"], "/scratch/x", None),
    (["/data"], "/data/proj/x", "/data"),
])
def test_slow_test_same_device_never_swallows_more(slow, path, drive):
    with no_drive_calls() as touched:
        got = M.slow_drive_of(path, slow, text=SAME_DEV)
    assert touched == [] and got == drive
