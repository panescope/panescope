"""The member's state on disk: its key and what it stored about its hub at the join.

Everything lives in ``<state>/member/`` (``0700``, this user's, never a symlink; the helpers of
``hub/store.py``)::

    key.pem      the member's Ed25519 link key (0600)
    hub.json     {"v": 1, "hub", "name", "hub_key", "ca", "joined"}: the hub's https:// address,
                 the name the hub gave this machine, the hub's raw public key (base64url; the only
                 key the link's handshake accepts), the hub's CA certificate (PEM) when the invite
                 pinned one (else null: the system's trust), when it joined
    status.json  what the running link client last saw, for ``panescope doctor``

Writes go to a temp file (0600, fsync) renamed into place. ``key.pem`` is written before
``hub.json``, and ``hub.json`` is removed before ``key.pem``: a member is joined exactly while both
files read in full. A file that cannot be read fails closed (no link). ``clear`` (``panescope leave``,
and a removal the hub announced) deletes all three.
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ..hub import handshake as hs
from ..hub.invite import ORIGIN_RE
from ..hub.store import NAME_RE, StoreError, open_dir, read_file, write_file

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
        """What changes when the join changes (``leave``, a new join): the two files' identities."""
        dfd = open_dir(self.root, create=False)
        if dfd is None:
            return None
        try:
            a, b = read_file(dfd, HUB), read_file(dfd, KEY)
            return None if a is None or b is None else (a[0], b[0])
        finally:
            os.close(dfd)

    def save(self, key: Ed25519PrivateKey, hub: str, name: str, hub_key: bytes, ca: str | None) -> Joined:
        body = {"v": FORMAT, "hub": hub, "name": name, "hub_key": hs.b64e(hub_key), "ca": ca,
                "joined": int(time.time())}
        data = json.dumps(body, indent=1).encode() + b"\n"
        _parse(data)                                   # refuse to write what load would refuse
        dfd = open_dir(self.root, create=True)
        try:
            write_file(dfd, KEY, hs.private_pem(key))
            write_file(dfd, HUB, data)
        finally:
            os.close(dfd)
        return Joined(hub, name, hub_key, ca, body["joined"], key)

    def clear(self) -> bool:
        """Delete the join and the key; True when there was a join."""
        dfd = open_dir(self.root, create=False)
        if dfd is None:
            return False
        try:
            had = read_file(dfd, HUB) is not None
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
