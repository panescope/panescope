"""The member's state on disk: its key and what it stored about its hub at the join.

Everything lives in ``<state>/member/`` (``0700``, this user's, never a symlink; the helpers of
``hub/store.py``)::

    key.pem      the member's Ed25519 link key (0600)
    hub.json     {"v": 1, "hub", "name", "hub_key", "ca", "joined"}: the hub's https:// address,
                 the name the hub gave this machine, the hub's raw public key (base64url; the only
                 key the link's handshake accepts), the hub's CA certificate (PEM) when the invite
                 pinned one (else null: the system's trust), when it joined
    status.json  what the running link client last saw, for ``panescope doctor``

A stored join is what makes this instance a member: a running panel links to the hub it names
within about a second (``member/__init__.py``), with no setting and no restart. So only ``panescope
join``, run by this user, writes a join (``save``); nothing that arrives over the network or the link
can (the link client only deletes one, on a removal its hub announced). The folder is this user's,
``0700`` and never a symlink, the files ``0600`` and this user's.

Writes go to a temp file (0600, fsync) renamed into place. ``key.pem`` is written before
``hub.json``, and ``hub.json`` is removed before ``key.pem``: a member is joined exactly while both
files read in full. ``save``, ``clear`` and ``write_status`` hold an exclusive lock on the folder, and
``save`` never replaces a join: of two joins at once one is stored and the other refused, and a join
and a leave at once never leave half a join. A file that cannot be read fails closed (no link).
``clear`` (``panescope leave``, and a removal the hub announced) deletes all three; for a removal only
while the join stored is still the one the link was made with (``expect``).
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import fcntl
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ..hub import handshake as hs
from ..hub.invite import ORIGIN_RE
from ..hub.store import NAME_RE, StoreError, create_file, open_dir, read_file, write_file

KEY = "key.pem"
HUB = "hub.json"
STATUS = "status.json"
FORMAT = 1
MAX_CA = 16 * 1024


@dataclass(frozen=True)
class Joined:
    hub: str                     # https://host[:port]
    name: str                    # this machine's name on the hub
    hub_key: bytes               # the hub's raw Ed25519 public key
    ca: str | None               # the hub's CA (PEM), or None for the system's trust
    joined: int
    key: Ed25519PrivateKey

    @property
    def label(self) -> str:
        """The hub as the audit log names it: ``host[:port]``."""
        return self.hub.split("://", 1)[1]

    @property
    def link_url(self) -> str:
        return "wss://" + self.label + "/hub/link"


def _parse(data: bytes) -> dict:
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise StoreError(f"{HUB} is not valid JSON") from None
    if not isinstance(doc, dict) or set(doc) != {"v", "hub", "name", "hub_key", "ca", "joined"} \
            or doc["v"] != FORMAT or isinstance(doc["v"], bool):
        raise StoreError(f"{HUB} has a shape this version does not know")
    if not isinstance(doc["hub"], str) or not ORIGIN_RE.fullmatch(doc["hub"]):
        raise StoreError(f"{HUB}: bad hub address")
    if not isinstance(doc["name"], str) or not NAME_RE.fullmatch(doc["name"]):
        raise StoreError(f"{HUB}: bad name")
    k = doc["hub_key"]
    try:
        raw = base64.urlsafe_b64decode(k + "=") if isinstance(k, str) and len(k) == 43 else b""
    except (binascii.Error, ValueError):
        raw = b""
    if len(raw) != 32 or hs.b64e(raw) != k:
        raise StoreError(f"{HUB}: bad hub key")
    doc["hub_key"] = raw
    ca = doc["ca"]
    if ca is not None and not (isinstance(ca, str) and len(ca) <= MAX_CA
                               and ca.startswith("-----BEGIN CERTIFICATE-----")):
        raise StoreError(f"{HUB}: bad CA certificate")
    if isinstance(doc["joined"], bool) or not isinstance(doc["joined"], int) or doc["joined"] < 0:
        raise StoreError(f"{HUB}: bad time")
    return doc


class AlreadyJoined(StoreError):
    """``save`` found a join in place (another ``panescope join`` stored it meanwhile): nothing written."""


def _lock(dfd: int) -> None:
    fcntl.flock(dfd, fcntl.LOCK_EX)              # released when ``dfd`` is closed


class MemberStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def load(self) -> Joined | None:
        """The join, or None when this machine is not joined; ``StoreError`` for files that cannot
        be read in full."""
        dfd = open_dir(self.root, create=False)
        if dfd is None:
            return None
        try:
            got = read_file(dfd, HUB)
            if got is None:
                return None
            doc = _parse(got[1])
            pem = read_file(dfd, KEY)
            if pem is None:
                raise StoreError(f"{HUB} without {KEY}")
            try:
                key = hs.load_private(pem[1])
            except ValueError as e:
                raise StoreError(f"{KEY}: {e}") from None
        finally:
            os.close(dfd)
        return Joined(doc["hub"], doc["name"], doc["hub_key"], doc["ca"], doc["joined"], key)

    def stamp(self) -> tuple | None:
        """What changes when the join changes (``leave``, a new join, half a join): the identities of
        ``hub.json`` and ``key.pem`` (each None when missing), or None without the folder. Cheap: no
        parsing. ``StoreError`` for a folder or file that cannot be used."""
        dfd = open_dir(self.root, create=False)
        if dfd is None:
            return None
        try:
            a, b = read_file(dfd, HUB), read_file(dfd, KEY)
            return (a and a[0], b and b[0])
        finally:
            os.close(dfd)

    def has_join(self) -> bool:
        """Whether a join is stored: ``hub.json`` is there, in whatever form (the link client says when it
        cannot be read). Looks at that one name alone, never at ``key.pem``: a missing ``hub.json`` is no
        join whatever else the folder holds. ``StoreError`` when the folder cannot be used (it cannot say)."""
        dfd = open_dir(self.root, create=False)
        if dfd is None:
            return False
        try:
            os.stat(HUB, dir_fd=dfd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        except OSError as e:
            raise StoreError(f"{HUB}: {e.strerror}") from None
        finally:
            os.close(dfd)
        return True

    def save(self, key: Ed25519PrivateKey, hub: str, name: str, hub_key: bytes, ca: str | None) -> Joined:
        body = {"v": FORMAT, "hub": hub, "name": name, "hub_key": hs.b64e(hub_key), "ca": ca,
                "joined": int(time.time())}
        data = json.dumps(body, indent=1).encode() + b"\n"
        _parse(data)                                   # refuse to write what load would refuse
        dfd = open_dir(self.root, create=True)
        try:
            _lock(dfd)
            got = read_file(dfd, HUB)
            if got is not None:
                raise AlreadyJoined("this machine joined a hub meanwhile; nothing was stored")
            write_file(dfd, KEY, hs.private_pem(key))
            if not create_file(dfd, HUB, data):        # never reached under the lock; never replace a join
                raise AlreadyJoined("this machine joined a hub meanwhile; nothing was stored")
        finally:
            os.close(dfd)
        return Joined(hub, name, hub_key, ca, body["joined"], key)

    def clear(self, expect: tuple | None = None) -> bool:
        """Delete the join and the key; True when there was a join. With ``expect`` (a ``stamp``), only
        that join: when the join stored now is another one (a leave and a new join meanwhile) or none,
        nothing is deleted and the answer is False. The check and the deletion hold the folder's lock,
        so a join stored meanwhile is never deleted."""
        dfd = open_dir(self.root, create=False)
        if dfd is None:
            return False
        try:
            _lock(dfd)
            got = read_file(dfd, HUB)
            if expect is not None:
                key = read_file(dfd, KEY)
                if got is None or (got[0], key and key[0]) != tuple(expect):
                    return False
            had = got is not None
            for name in (HUB, KEY, STATUS):            # hub.json first: no half join is ever read
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=dfd)
            with contextlib.suppress(OSError):
                os.fsync(dfd)
            return had
        finally:
            os.close(dfd)

    def write_status(self, state: str, detail: str = "") -> None:
        dfd = open_dir(self.root, create=False)
        if dfd is None:
            return
        try:
            _lock(dfd)
            if read_file(dfd, HUB) is None:            # never after a leave
                return
            write_file(dfd, STATUS, json.dumps({"state": state, "detail": detail[:300],
                                                "at": int(time.time())}).encode() + b"\n")
        finally:
            os.close(dfd)

    def status(self) -> dict | None:
        dfd = open_dir(self.root, create=False)
        if dfd is None:
            return None
        try:
            got = read_file(dfd, STATUS)
        finally:
            os.close(dfd)
        try:
            doc = json.loads(got[1]) if got else None
        except ValueError:
            return None
        return doc if isinstance(doc, dict) else None
