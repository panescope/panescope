"""The hub's state on disk: its link key, the list of machines, and the open invites.

Everything lives in ``<state>/hub/`` (``0700``, owned by this user, never a symlink)::

    key.pem        the hub's Ed25519 link key (0600), made the first time it is needed: written and
                   fsync'ed under a temp name, then linked into place unless one is there already
    machines.json  {"v": 1, "machines": [{"name", "key", "added", "last_seen", "version"}]}
    invites.json   {"v": 1, "invites": [{"name", "hash", "expires"}]}
    .lock          flock'ed around every read-modify-write

The server and the ``panescope hub`` commands are two processes on the same files: every change
takes the lock, reads the file again, writes a temp file (0600, fsync) and renames it over the
old one, so a reader sees the old list or the new one, never half of one. A reader re-reads a file
when its (inode, size, mtime) changed, so a machine removed by the command is refused by the
server's next handshake.

An invite keeps only the SHA-256 of its code, lives ``INVITE_TTL`` seconds and is spent by the
first join that names it, whether that join then succeeds or not. A wrong code costs nothing and
locks nothing out (behind a proxy every caller has one address); the code's length is the guard.

A file that cannot be read in full (bad JSON, a wrong shape, a name or key that breaks the rules,
a symlink) fails closed: no key is accepted, and no command writes over it.
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import fcntl
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from . import handshake as hs

log = logging.getLogger("panescope.hub")

KEY = "key.pem"
MACHINES = "machines.json"
INVITES = "invites.json"
LOCK = ".lock"
FORMAT = 1
INVITE_TTL = 15 * 60
MAX_INVITES = 64
MAX_MACHINES = 256
MAX_FILE = 1024 * 1024
MAX_CODE = 256

# The device-name rule (the CA's, ``cli.cert.NAME_RE``): lower case, digits and '-', 1 to 40.
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
# Names that are, or could be mistaken for, a route of the hub or a page of the web app.
RESERVED = frozenset({
    "api", "ws", "code", "auth", "hub", "m", "assets", "static", "index", "favicon",
    "sessions", "system", "storage", "files", "projects", "decisions", "settings",
    "login", "logout", "local", "localhost", "self", "all", "none",
})
_VERSION = re.compile(r"[0-9A-Za-z.+\-]{1,64}")
_B64 = re.compile(r"[A-Za-z0-9_\-]{43}")
_HASH = re.compile(r"[0-9a-f]{64}")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class StoreError(RuntimeError):
    """A file or folder that cannot be used; nothing is accepted or written."""


class NameRefused(ValueError):
    pass


class InviteRefused(Exception):
    """No open invite matches the code (wrong, used or expired: one answer for all three)."""


class Conflict(Exception):
    """The invite matched, but the name or the key is already in the list."""


def check_name(name, hub_name: str | None = None) -> str:
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise NameRefused(f"a machine name is 1 to 40 of a-z, 0-9 and '-', starting with a letter or digit: {name!r}")
    if name in RESERVED:
        raise NameRefused(f"{name!r} is reserved (a route or a page of the panel)")
    if hub_name and name == hub_name.lower():
        raise NameRefused(f"{name!r} is the hub's own name")
    return name


@dataclass(frozen=True)
class Machine:
    name: str
    key: bytes                 # raw Ed25519 public key
    added: int
    last_seen: int | None = None
    version: str | None = None

    def to_json(self) -> dict:
        return {"name": self.name, "key": hs.b64e(self.key), "added": self.added,
                "last_seen": self.last_seen, "version": self.version}


def _code_hash(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def _int(v, what: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        raise StoreError(f"{what}: not a time")
    return v


# --- a private folder and its files (also the member's store, ``member/state.py``) --------

def open_dir(root: Path, create: bool) -> int | None:
    """An fd of ``root`` (0700, this user's, never a symlink), or None when it does not exist and
    ``create`` is false; ``StoreError`` for a folder that cannot be used."""
    root = Path(root)
    if create:
        root.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with contextlib.suppress(FileExistsError):
            os.mkdir(root, 0o700)
    try:
        fd = os.open(root, _DIR_FLAGS)
    except FileNotFoundError:
        if create:
            raise
        return None
    except OSError as e:
        raise StoreError(f"{root} is not a directory (symlinks are refused): {e.strerror}") from None
    st = os.fstat(fd)
    if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077:
        os.close(fd)
        raise StoreError(f"{root} must be owned by this user with mode 0700")
    return fd


def read_file(dfd: int, name: str) -> tuple[tuple, bytes] | None:
    """((dev, inode, size, mtime), bytes) of a regular file of this user, or None when missing."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=dfd)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise StoreError(f"{name}: {e.strerror} (symlinks are refused)") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise StoreError(f"{name} is not a regular file of this user")
        data = os.read(fd, MAX_FILE + 1)
        if len(data) > MAX_FILE:
            raise StoreError(f"{name} is larger than {MAX_FILE} bytes")
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns), data
    finally:
        os.close(fd)


def _temp(dfd: int, name: str, data: bytes) -> str:
    """A temp file beside ``name`` holding ``data`` (0600, fsync'ed); its name."""
    tmp = f".{name}.{secrets.token_hex(6)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dfd)
    try:
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp, dir_fd=dfd)
        raise
    return tmp


def write_file(dfd: int, name: str, data: bytes) -> None:
    """Replace ``name`` atomically: a reader sees the old file or the new one, never part of one."""
    tmp = _temp(dfd, name, data)
    try:
        os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp, dir_fd=dfd)
        raise
    with contextlib.suppress(OSError):
        os.fsync(dfd)


def create_file(dfd: int, name: str, data: bytes) -> bool:
    """Put ``name`` in place with ``data`` unless it exists (False then). The data is written and
    fsync'ed under a temp name and linked into place, so no reader ever sees an empty file."""
    tmp = _temp(dfd, name, data)
    try:
        os.link(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd, follow_symlinks=False)
    except FileExistsError:
        return False
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp, dir_fd=dfd)
    with contextlib.suppress(OSError):
        os.fsync(dfd)
    return True


class HubStore:
    def __init__(self, root: Path, now: Callable[[], float] = time.time) -> None:
        self.root = Path(root)
        self._now = now
        self._machines: tuple[tuple, list[Machine]] | None = None    # (stat key, list)

    # --- the folder and its files ----------------------------------------------------

    def _dir(self, create: bool) -> int | None:
        return open_dir(self.root, create)

    _read = staticmethod(read_file)
    _write = staticmethod(write_file)

    @contextlib.contextmanager
    def _locked(self):
        dfd = self._dir(create=True)
        try:
            lfd = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dfd)
            try:
                fcntl.flock(lfd, fcntl.LOCK_EX)
                yield dfd
            finally:
                os.close(lfd)
        finally:
            os.close(dfd)

    # --- the link key ----------------------------------------------------------------

    def key(self) -> Ed25519PrivateKey:
        """The hub's link key, made (0600) the first time."""
        dfd = self._dir(create=True)
        try:
            got = self._read(dfd, KEY)
            if got is None:
                pem = hs.private_pem(hs.generate())
                if create_file(dfd, KEY, pem):
                    return hs.load_private(pem)
                got = self._read(dfd, KEY)                # made by the other process meanwhile
            if got is None:
                raise StoreError(f"{KEY} vanished")
            try:
                return hs.load_private(got[1])
            except ValueError as e:
                raise StoreError(f"{KEY}: {e}") from None
        finally:
            os.close(dfd)

    def public_key(self) -> bytes:
        return hs.public_raw(self.key())

    # --- the machine list ------------------------------------------------------------

    @staticmethod
    def _parse_machines(data: bytes) -> list[Machine]:
        try:
            doc = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise StoreError(f"{MACHINES} is not valid JSON") from None
        if not isinstance(doc, dict) or set(doc) != {"v", "machines"} or doc["v"] != FORMAT \
                or isinstance(doc["v"], bool) or not isinstance(doc["machines"], list):
            raise StoreError(f"{MACHINES} has a shape this version does not know")
        if len(doc["machines"]) > MAX_MACHINES:
            raise StoreError(f"{MACHINES} holds more than {MAX_MACHINES} machines")
        out: list[Machine] = []
        names: set[str] = set()
        keys: set[bytes] = set()
        for e in doc["machines"]:
            if not isinstance(e, dict) or set(e) != {"name", "key", "added", "last_seen", "version"}:
                raise StoreError(f"{MACHINES}: an entry has the wrong fields")
            try:
                name = check_name(e["name"])
            except NameRefused as err:
                raise StoreError(f"{MACHINES}: {err}") from None
            k = e["key"]
            if not isinstance(k, str) or not _B64.fullmatch(k):
                raise StoreError(f"{MACHINES}: {name}: bad key")
            try:
                raw = base64.urlsafe_b64decode(k + "=")
            except (binascii.Error, ValueError):
                raise StoreError(f"{MACHINES}: {name}: bad key") from None
            if len(raw) != 32 or hs.b64e(raw) != k:
                raise StoreError(f"{MACHINES}: {name}: bad key")
            v = e["version"]
            if v is not None and (not isinstance(v, str) or not _VERSION.fullmatch(v)):
                raise StoreError(f"{MACHINES}: {name}: bad version")
            if name in names or raw in keys:
                raise StoreError(f"{MACHINES}: a name or a key is listed twice")
            names.add(name)
            keys.add(raw)
            out.append(Machine(name, raw, _int(e["added"], name),
                               None if e["last_seen"] is None else _int(e["last_seen"], name), v))
        return out

    def _load_machines(self, dfd: int) -> list[Machine]:
        got = self._read(dfd, MACHINES)
        if got is None:
            self._machines = None
            return []
        key, data = got
        if self._machines is not None and self._machines[0] == key:
            return list(self._machines[1])
        ms = self._parse_machines(data)
        self._machines = (key, ms)
        return list(ms)

    def _save_machines(self, dfd: int, ms: list[Machine]) -> None:
        body = json.dumps({"v": FORMAT, "machines": [m.to_json() for m in ms]}, indent=1).encode() + b"\n"
        self._write(dfd, MACHINES, body)
        self._machines = None

    def machines(self) -> list[Machine]:
        """Every machine; ``StoreError`` when the list cannot be read."""
        dfd = self._dir(create=False)
        if dfd is None:
            return []
        try:
            return self._load_machines(dfd)
        finally:
            os.close(dfd)

    def get(self, name: str) -> Machine | None:
        return next((m for m in self.machines() if m.name == name), None)

    def by_key(self, raw: bytes) -> Machine | None:
        """The machine holding this public key, or None; a list that cannot be read accepts no key."""
        try:
            ms = self.machines()
        except (OSError, StoreError) as e:
            log.error("hub: the machine list cannot be read, every machine is refused: %s", e)
            return None
        return next((m for m in ms if hmac.compare_digest(m.key, raw)), None)

    def remove(self, name: str) -> bool:
        """Delete the machine (its key with it) and any open invite for that name."""
        with self._locked() as dfd:
            ms = self._load_machines(dfd)
            invites = self._load_invites(dfd)
            keep = [m for m in ms if m.name != name]
            rest = [i for i in invites if i["name"] != name]
            if len(rest) != len(invites):
                self._save_invites(dfd, rest)
            if len(keep) == len(ms):
                return False
            self._save_machines(dfd, keep)
            return True

    def seen(self, name: str, key: bytes, version: str | None) -> None:
        """Record that the machine was seen now (connect and disconnect), if it is still listed."""
        if version is not None and not _VERSION.fullmatch(version):
            version = None
        with self._locked() as dfd:
            ms = self._load_machines(dfd)
            t = int(self._now())
            out, hit = [], False
            for m in ms:
                if m.name == name and hmac.compare_digest(m.key, key):
                    m = Machine(m.name, m.key, m.added, t, version or m.version)
                    hit = True
                out.append(m)
            if hit:
                self._save_machines(dfd, out)

    # --- invites ---------------------------------------------------------------------

    def _load_invites(self, dfd: int) -> list[dict]:
        """The live invites (expired ones are left out)."""
        got = self._read(dfd, INVITES)
        if got is None:
            return []
        try:
            doc = json.loads(got[1].decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise StoreError(f"{INVITES} is not valid JSON") from None
        if not isinstance(doc, dict) or doc.get("v") != FORMAT or not isinstance(doc.get("invites"), list):
            raise StoreError(f"{INVITES} has a shape this version does not know")
        t = self._now()
        out = []
        for e in doc["invites"]:
            if not (isinstance(e, dict) and set(e) == {"name", "hash", "expires"}
                    and isinstance(e["name"], str) and NAME_RE.fullmatch(e["name"])
                    and isinstance(e["hash"], str) and _HASH.fullmatch(e["hash"])
                    and isinstance(e["expires"], int) and not isinstance(e["expires"], bool)):
                raise StoreError(f"{INVITES}: an entry has the wrong fields")
            if e["expires"] > t:
                out.append(e)
        return out

    def _save_invites(self, dfd: int, invites: list[dict]) -> None:
        self._write(dfd, INVITES, json.dumps({"v": FORMAT, "invites": invites}, indent=1).encode() + b"\n")

    def invites(self) -> list[dict]:
        dfd = self._dir(create=False)
        if dfd is None:
            return []
        try:
            return self._load_invites(dfd)
        finally:
            os.close(dfd)

    def invites_open(self) -> bool:
        """Whether any invite is open; a file that cannot be read counts as none (fail closed)."""
        try:
            return bool(self.invites())
        except (OSError, StoreError) as e:
            log.error("hub: the invites cannot be read: %s", e)
            return False

    def invite(self, name: str, hub_name: str | None = None) -> str:
        """A new one-time code for ``name``, valid ``INVITE_TTL`` seconds; it replaces an open
        invite for the same name. Returns the code (kept here only as its hash)."""
        check_name(name, hub_name)
        code = secrets.token_urlsafe(32)
        with self._locked() as dfd:
            if any(m.name == name for m in self._load_machines(dfd)):
                raise NameRefused(f"{name!r} is already a machine of this hub (remove it first)")
            invites = [i for i in self._load_invites(dfd) if i["name"] != name]
            if len(invites) >= MAX_INVITES:
                raise StoreError(f"{MAX_INVITES} open invites already; wait for them to expire")
            invites.append({"name": name, "hash": _code_hash(code),
                            "expires": int(self._now()) + INVITE_TTL})
            self._save_invites(dfd, invites)
        return code

    def join(self, code, key: bytes, version: str) -> Machine:
        """Spend the invite that ``code`` names and add the machine with ``key``.
        ``InviteRefused`` (no such open invite), ``Conflict`` (name or key taken; the invite is
        spent anyway), ``ValueError`` (a bad key or version: nothing is spent)."""
        if not isinstance(key, bytes) or len(key) != 32:
            raise ValueError("bad key")
        if not isinstance(version, str) or not _VERSION.fullmatch(version):
            raise ValueError("bad version")
        if not isinstance(code, str) or not 0 < len(code) <= MAX_CODE:
            raise InviteRefused()
        h = _code_hash(code)
        with self._locked() as dfd:
            ms = self._load_machines(dfd)                  # a broken list refuses before anything is spent
            invites = self._load_invites(dfd)
            hit = None
            for i in invites:
                if hmac.compare_digest(i["hash"], h):
                    hit = i
            if hit is None:
                raise InviteRefused()
            self._save_invites(dfd, [i for i in invites if i is not hit])    # spent first: one use
            if any(m.name == hit["name"] for m in ms):
                raise Conflict(f"{hit['name']!r} is already a machine of this hub")
            if any(hmac.compare_digest(m.key, key) for m in ms):
                raise Conflict("this key already belongs to a machine of this hub")
            if len(ms) >= MAX_MACHINES:
                raise Conflict(f"this hub has {MAX_MACHINES} machines already")
            m = Machine(hit["name"], key, int(self._now()), None, version)
            self._save_machines(dfd, [*ms, m])
            return m
