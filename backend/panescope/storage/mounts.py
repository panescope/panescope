"""P20 — which filesystems the Storage view scans, from ``/proc/self/mountinfo``.

Kept: block-device sources (``/dev/…``, loop devices included) and network / cluster
filesystems. Dropped: pseudo/virtual types and system trees (``/boot``, ``/snap``,
docker's layers, …). The same device + fs root mounted twice (a bind mount) is kept
once, at its shortest path, in the position of its first appearance; a bind mount of
a sub-tree (fs root not ``/``) of a device that is also listed at its root is dropped
(it lies inside a scanned mount); a local mount point that is not a directory (a
bind-mounted file, as containers have for /etc/hosts) is dropped. Then
``include`` is appended and ``exclude`` removed. Order otherwise follows mountinfo.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Callable

log = logging.getLogger("panescope.storage.mounts")

MOUNTINFO = "/proc/self/mountinfo"

NETWORK_TYPES = frozenset({
    "nfs", "nfs4", "cifs", "smb3", "smbfs", "fuse.sshfs", "sshfs", "ceph", "fuse.ceph",
    "glusterfs", "fuse.glusterfs", "lustre", "beegfs", "gpfs", "zfs", "btrfs", "9p",
    "fuse.rclone", "virtiofs",
})
PSEUDO_TYPES = frozenset({
    "proc", "sysfs", "tmpfs", "devtmpfs", "devpts", "cgroup", "cgroup2", "securityfs",
    "pstore", "bpf", "debugfs", "tracefs", "configfs", "fusectl", "mqueue", "hugetlbfs",
    "autofs", "squashfs", "nsfs", "overlay", "aufs", "binfmt_misc", "efivarfs", "ramfs",
    "rpc_pipefs", "fuse.lxcfs", "fuse.portal", "fuse.gvfsd-fuse", "fuse.snapfuse",
    "iso9660", "udf", "nfsd", "selinuxfs",
})
SKIP_TREES = ("/boot", "/snap", "/var/snap", "/var/lib/docker", "/var/lib/containers",
              "/run", "/proc", "/sys", "/dev")
_OCTAL = re.compile(r"\\([0-7]{3})")


@dataclass(frozen=True)
class MountEntry:
    mountpoint: str
    dev: str        # "major:minor"
    root: str       # root of the mount within its filesystem
    fstype: str
    source: str


def _unescape(s: str) -> str:
    return _OCTAL.sub(lambda m: chr(int(m.group(1), 8)), s)


def parse_mountinfo(text: str) -> list[MountEntry]:
    out: list[MountEntry] = []
    for line in text.splitlines():
        f = line.split(" ")
        try:
            sep = f.index("-", 6)
            out.append(MountEntry(mountpoint=_unescape(f[4]), dev=f[2], root=_unescape(f[3]),
                                  fstype=f[sep + 1], source=_unescape(f[sep + 2])))
        except (ValueError, IndexError):
            continue
    return out


def _under(path: str, tree: str) -> bool:
    return path == tree or path.startswith(tree + "/")


def wanted(e: MountEntry) -> bool:
    if e.fstype in PSEUDO_TYPES or any(_under(e.mountpoint, t) for t in SKIP_TREES):
        return False
    if any(ord(c) < 32 for c in e.mountpoint) or not e.mountpoint.startswith("/"):
        return False
    return e.fstype in NETWORK_TYPES or e.source.startswith("/dev/")


def _safe_is_dir(is_dir: Callable[[str], bool], path: str) -> bool:
    try:
        return is_dir(path)
    except OSError:
        return False


def detect(text: str | None = None, *, include: list[str] = (), exclude: list[str] = (),
           is_dir: Callable[[str], bool] = os.path.isdir) -> list[str]:
    """The mount list (P20). ``text`` defaults to this process's mountinfo. ``is_dir`` is
    only called for block-device mounts (a stat of a dead network mount can hang)."""
    if text is None:
        try:
            with open(MOUNTINFO, encoding="utf-8", errors="surrogateescape") as f:
                text = f.read()
        except OSError as e:
            log.warning("cannot read %s: %s", MOUNTINFO, e)
            text = ""
    every = parse_mountinfo(text)
    # A later mount on the same mount point hides the earlier one (even a tmpfs): keep the last.
    last = {e.mountpoint: e for e in every}
    entries = [e for e in every if last[e.mountpoint] is e and wanted(e)]
    local = [e for e in entries if e.source.startswith("/dev/")]
    whole = {e.dev for e in local if e.root == "/"}
    entries = [e for e in entries
               if not (e.source.startswith("/dev/") and ((e.root != "/" and e.dev in whole) or not _safe_is_dir(is_dir, e.mountpoint)))]
    slots: dict[tuple, int] = {}
    out: list[str] = []
    for e in entries:
        if e.fstype in NETWORK_TYPES and not e.source.startswith("/dev/"):
            key = ("net", e.fstype, e.source, e.root)
        else:
            key = ("dev", e.dev, e.root)
        if key in slots:
            i = slots[key]
            if len(e.mountpoint) < len(out[i]):
                out[i] = e.mountpoint
            continue
        slots[key] = len(out)
        out.append(e.mountpoint)
    for m in include:
        if m not in out:
            out.append(m)
    ex = set(exclude)
    return [m for m in out if m not in ex]
