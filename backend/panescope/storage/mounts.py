"""P20 — which filesystems the Storage view scans, from ``/proc/self/mountinfo``.

Kept: block-device sources (``/dev/…``, loop devices included) and network / cluster
filesystems. Dropped: pseudo/virtual types and system trees (``/boot``, ``/snap``,
docker's layers, …). The same device + fs root mounted twice (a bind mount) is kept
once, at its shortest path, in the position of its first appearance; a bind mount of
a sub-tree (fs root not ``/``) of a device that is also listed at its root is dropped
(it lies inside a scanned mount); a local mount point that is not a directory (a
bind-mounted file, as containers have for /etc/hosts) is dropped. A mount for which ``skip``
answers (a drive marked as slow) is dropped before any of that, so it is never stat'ed. Then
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


def read_mountinfo() -> str:
    """This process's mount table as text ("" when unreadable). Reading it never touches a mounted drive."""
    try:
        with open(MOUNTINFO, encoding="utf-8", errors="surrogateescape") as f:
            return f.read()
    except OSError as e:
        log.warning("cannot read %s: %s", MOUNTINFO, e)
        return ""


def detect(text: str | None = None, *, include: list[str] = (), exclude: list[str] = (),
           is_dir: Callable[[str], bool] = os.path.isdir,
           skip: Callable[[str], object] | None = None) -> list[str]:
    """The mount list (P20). ``text`` defaults to this process's mountinfo. ``is_dir`` is
    only called for block-device mounts (a stat of a dead network mount can hang), and never
    for a mount point for which ``skip`` answers something other than ``None`` (:func:`slow_test`):
    those are dropped first."""
    if text is None:
        text = read_mountinfo()
    every = parse_mountinfo(text)
    # A later mount on the same mount point hides the earlier one (even a tmpfs): keep the last.
    last = {e.mountpoint: e for e in every}
    entries = [e for e in every if last[e.mountpoint] is e and wanted(e)]
    if skip is not None:
        entries = [e for e in entries if skip(e.mountpoint) is None]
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


# --- configured mount paths and drives marked as slow ([storage] slow) ----------------------

# Filesystems served over a network or by another machine: a drive that can stop answering. Local pools
# (zfs, btrfs) are in NETWORK_TYPES only because their source is not a /dev path.
REMOTE_TYPES = NETWORK_TYPES - {"zfs", "btrfs"}


class StorageConfigError(RuntimeError):
    pass


def normalize(raw: list[str], what: str) -> list[str]:
    """Configured mount paths (D44): absolute and normalized, else :class:`StorageConfigError` naming ``what``."""
    out: list[str] = []
    for m in raw:
        m = m.strip()
        if not m:
            continue
        if not m.startswith("/") or (m != "/" and m.endswith("/")) or "//" in m or "\0" in m \
                or any(p in (".", "..") for p in m.split("/")):
            raise StorageConfigError(f"{what}: {m!r} is not a normalized absolute path")
        if m not in out:
            out.append(m)
    return out


def _visible(text: str) -> list[MountEntry]:
    every = parse_mountinfo(text)
    last = {e.mountpoint: e for e in every}   # a later mount on the same point hides the earlier one
    return [e for e in every if last[e.mountpoint] is e]


def _remote(e: MountEntry) -> bool:
    return e.fstype in REMOTE_TYPES and not e.source.startswith("/dev/")


def network_mounts(text: str | None = None) -> list[str]:
    """Mount points of remote filesystems (``REMOTE_TYPES``), from the mount table alone."""
    entries = _visible(read_mountinfo() if text is None else text)
    return [e.mountpoint for e in entries if wanted(e) and _remote(e)]


def slow_roots(slow: list[str], text: str | None = None) -> list[tuple[str, str]]:
    """``[(root, marked mount path)]``, deepest first: every path at which a drive marked as slow is entered,
    from the marked paths and the mount table (``text``; default: read now) alone (:func:`slow_test` says
    which mount points count)."""
    marked = [m for m in slow if m]
    if not marked:
        return []
    entries = _visible(read_mountinfo() if text is None else text)
    by_point = {e.mountpoint: e for e in entries}
    roots: list[tuple[str, str]] = [(m, m) for m in marked]   # (root, the marked path it belongs to)
    for m in marked:
        e = by_point.get(m)
        if e is None:
            continue   # not mounted now: its path alone is marked
        for o in entries:
            if o.mountpoint == "/" or _under(m, o.mountpoint):
                continue   # the marked mount itself, or one that holds it
            same_fs = o.dev == e.dev and (e.root == "/" or _under(o.root, e.root))
            if same_fs or (_remote(e) and (o.fstype, o.source) == (e.fstype, e.source)):
                roots.append((o.mountpoint, m))
    roots.sort(key=lambda r: len(r[0]), reverse=True)   # the deepest root names the drive
    return roots


def slow_test(slow: list[str], text: str | None = None) -> Callable[[str], str | None]:
    """The test "is this path under a drive marked as slow", built once from the marked mount paths and the
    mount table (``text``; default: read now). The returned function takes a path and gives the marked mount
    path it lies under, or ``None``. It looks at the path's text and the mount table only: no ``stat``,
    ``realpath`` or ``statvfs``, so it is safe to call before anything touches a drive that does not answer.

    A drive is the marked mount path plus every other mount point the mount table shows for the same
    filesystem (a bind mount of it or of a folder in it: the same device and a filesystem root inside the
    marked one's; the same remote export mounted twice: the same type and source). A mount point that holds
    the marked path (``/`` above all) is never added, though it may show the same filesystem: a bind mount
    on the root filesystem or a btrfs subvolume would otherwise mark every path. The path is walked component
    by component as the kernel would, ``..`` included, so a path that passes through a marked drive counts
    even when it leaves it again (``/drive/../x``); so does a path on another mount nested below a marked
    drive. Symbolic links are not followed: a link from elsewhere into the drive is the caller's to resolve, in a place that may wait."""
    roots = slow_roots(slow, text)
    if not roots:
        return lambda path: None

    def hit(cur: str) -> str | None:
        for root, m in roots:
            if root == "/" or _under(cur, root):
                return m
        return None

    def test(path: str) -> str | None:
        p = os.fspath(path)
        if not isinstance(p, str):
            raise TypeError("a str path is required")
        if not p.startswith("/"):
            p = os.getcwd() + "/" + p
        stack: list[str] = []
        found = hit("/")
        for c in p.split("/"):
            if found is not None:
                return found
            if c in ("", "."):
                continue
            if c == "..":
                if stack:
                    stack.pop()
            else:
                stack.append(c)
            found = hit("/" + "/".join(stack))
        return found
    return test


def slow_drive_of(path: str, slow: list[str], *, text: str | None = None) -> str | None:
    """The marked mount path that ``path`` lies under, or ``None`` (:func:`slow_test` for one path)."""
    return slow_test(slow, text)(path)
