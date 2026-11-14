"""P20 mount auto-detection: mountinfo parsing, rules, config wiring, nightly re-detect."""
import asyncio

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
    real = M.detect
    monkeypatch.setattr(M, "detect", lambda text=None, include=(), exclude=(): real(BOX, include=include,
                                                                                  exclude=exclude,
                                                                                  is_dir=lambda p: True))

    def load(text: str):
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
