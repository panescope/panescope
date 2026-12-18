"""The two-sided key handshake that opens every link, and the key helpers.

At the join the member makes an Ed25519 key pair and the hub stores its public half; the
member stores the hub's public key. On every connect, before any frame, four messages run
over the transport (each one binary message holding a JSON object of at most ``MAX_MSG``
bytes, with exactly the keys listed)::

    member -> hub   {"t": "hello", "proto": 1, "version": V_m, "key": K_m, "challenge": C_m}
    hub -> member   {"t": "challenge", "proto": 1, "version": V_h, "challenge": C_h, "sig": S_h}
    member -> hub   {"t": "proof", "sig": S_m}
    hub -> member   {"t": "welcome"}

``K_m`` is the member's raw public key, ``C_m`` and ``C_h`` are 32 fresh random bytes each
(base64url, no padding). ``S_h`` is the hub's signature and ``S_m`` the member's, each over
``transcript(role, ...)``: a fixed context, the signer's role, both public keys, both
challenges and both versions. So each side signs the other's fresh challenge: an old message
replayed into a new handshake fails on the new challenge, a signature cannot be reflected
(the role is signed), and the versions the hub acts on are signed by the member.

The hub looks ``K_m`` up first (``lookup``) and stops at once for a key it does not hold (a
removed machine's key is refused); it signs nothing for an unknown key. Any failure raises
``HandshakeError`` with a short ``code``; the caller closes the transport (code 1008, or
1002 for ``protocol``). The whole exchange has a deadline (``timeout``).

The link carries no session key of its own: what it says is kept private by TLS, which the
member always verifies (the system's trust, or the hub's CA pinned by the invite).
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import re
import secrets
import struct
from dataclasses import dataclass
from typing import Any, Callable

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from .transport import Transport, TransportClosed

PROTO = 1
MAX_MSG = 2048
TIMEOUT = 10.0
CONTEXT = b"panescope link handshake v1\x00"
_VERSION = re.compile(r"[0-9A-Za-z.+\-]{1,64}")
_B64 = re.compile(r"[A-Za-z0-9_\-]+")


class HandshakeError(Exception):
    """``code``: protocol, unknown-key, bad-signature, refused, timeout, closed."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


@dataclass(frozen=True)
class Peer:
    key: bytes            # the peer's raw public key (32 bytes)
    version: str          # the version the peer signed
    record: Any = None    # on the hub: what ``lookup`` returned for the key


# --- keys --------------------------------------------------------------------------------

def generate() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


def private_pem(key: Ed25519PrivateKey) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def load_private(pem: bytes) -> Ed25519PrivateKey:
    key = serialization.load_pem_private_key(pem, password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("not an Ed25519 key")
    return key


def public_raw(key: Ed25519PrivateKey | Ed25519PublicKey) -> bytes:
    pub = key.public_key() if isinstance(key, Ed25519PrivateKey) else key
    return pub.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def load_public(raw: bytes) -> Ed25519PublicKey:
    if len(raw) != 32:
        raise ValueError("an Ed25519 public key is 32 bytes")
    return Ed25519PublicKey.from_public_bytes(raw)


def fingerprint(raw: bytes) -> str:
    """``sha256:`` and the base64url hash of the raw public key (for the invite)."""
    return "sha256:" + b64e(hashlib.sha256(raw).digest())


def b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def b64d(s: object, size: int) -> bytes:
    if not isinstance(s, str) or not _B64.fullmatch(s):
        raise HandshakeError("protocol", "not base64url")
    try:
        b = base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
    except (binascii.Error, ValueError):
        raise HandshakeError("protocol", "not base64url") from None
    if len(b) != size or b64e(b) != s:
        raise HandshakeError("protocol", "wrong length")
    return b


def transcript(role: str, hub_key: bytes, member_key: bytes, member_challenge: bytes,
               hub_challenge: bytes, member_version: str, hub_version: str) -> bytes:
    parts = [role.encode(), hub_key, member_key, member_challenge, hub_challenge,
             member_version.encode(), hub_version.encode()]
    return CONTEXT + b"".join(struct.pack(">H", len(p)) + p for p in parts)


# --- messages ----------------------------------------------------------------------------

def _dump(obj: dict) -> bytes:
    return json.dumps(obj, separators=(",", ":")).encode()


def _no_duplicates(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("duplicate key")
        out[k] = v
    return out


async def _read(t: Transport, kind: str, keys: set[str]) -> dict:
    try:
        raw = await t.recv()
    except TransportClosed:
        raise HandshakeError("closed", f"before {kind}") from None
    if not isinstance(raw, (bytes, bytearray)):
        raise HandshakeError("protocol", "text message")
    if len(raw) > MAX_MSG:
        raise HandshakeError("protocol", "message too large")
    try:
        msg = json.loads(bytes(raw).decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise HandshakeError("protocol", "not JSON") from None
    if not isinstance(msg, dict) or msg.get("t") != kind or set(msg) != keys | {"t"}:
        raise HandshakeError("protocol", f"expected {kind}")
    if "proto" in keys and (type(msg["proto"]) is not int or msg["proto"] != PROTO):
        raise HandshakeError("protocol", f"protocol {msg['proto']!r}, this side speaks {PROTO}")
    if "version" in keys and not (isinstance(msg["version"], str) and _VERSION.fullmatch(msg["version"])):
        raise HandshakeError("protocol", "bad version")
    return msg


async def _send(t: Transport, obj: dict) -> None:
    try:
        await t.send(_dump(obj))
    except TransportClosed:
        raise HandshakeError("closed", "while sending") from None


def _verify(pub: bytes, sig: bytes, data: bytes) -> None:
    try:
        load_public(pub).verify(sig, data)
    except (InvalidSignature, ValueError):
        raise HandshakeError("bad-signature") from None


async def _deadline(coro, timeout: float):
    try:
        async with asyncio.timeout(timeout):
            return await coro
    except TimeoutError:
        raise HandshakeError("timeout") from None


# --- the two sides -----------------------------------------------------------------------

async def member_handshake(t: Transport, *, key: Ed25519PrivateKey, hub_key: bytes, version: str,
                           timeout: float = TIMEOUT) -> Peer:
    """Run the member's side; returns the hub as a ``Peer`` once it said welcome."""
    if not _VERSION.fullmatch(version) or len(hub_key) != 32:
        raise ValueError("bad version or hub key")
    return await _deadline(_member(t, key, hub_key, version), timeout)


async def _member(t: Transport, key: Ed25519PrivateKey, hub_key: bytes, version: str) -> Peer:
    me = public_raw(key)
    c_m = secrets.token_bytes(32)
    await _send(t, {"t": "hello", "proto": PROTO, "version": version, "key": b64e(me), "challenge": b64e(c_m)})
    msg = await _read(t, "challenge", {"proto", "version", "challenge", "sig"})
    c_h = b64d(msg["challenge"], 32)
    if c_h == c_m:
        raise HandshakeError("protocol", "challenge echoed")
    v_h = msg["version"]
    _verify(hub_key, b64d(msg["sig"], 64), transcript("hub", hub_key, me, c_m, c_h, version, v_h))
    sig = key.sign(transcript("member", hub_key, me, c_m, c_h, version, v_h))
    await _send(t, {"t": "proof", "sig": b64e(sig)})
    await _read(t, "welcome", set())
    return Peer(hub_key, v_h)


async def hub_handshake(t: Transport, *, key: Ed25519PrivateKey, version: str,
                        lookup: Callable[[bytes], Any], timeout: float = TIMEOUT) -> Peer:
    """Run the hub's side. ``lookup(raw_key)`` returns the machine's record, or ``None`` for a
    key the hub does not hold. Returns the member as a ``Peer`` after sending welcome."""
    if not _VERSION.fullmatch(version):
        raise ValueError("bad version")
    return await _deadline(_hub(t, key, version, lookup), timeout)


async def _hub(t: Transport, key: Ed25519PrivateKey, version: str, lookup) -> Peer:
    hello = await _read(t, "hello", {"proto", "version", "key", "challenge"})
    k_m = b64d(hello["key"], 32)
    c_m = b64d(hello["challenge"], 32)
    v_m = hello["version"]
    record = lookup(k_m)
    if record is None:
        raise HandshakeError("unknown-key")
    me = public_raw(key)
    c_h = secrets.token_bytes(32)
    sig = key.sign(transcript("hub", me, k_m, c_m, c_h, v_m, version))
    await _send(t, {"t": "challenge", "proto": PROTO, "version": version, "challenge": b64e(c_h),
                    "sig": b64e(sig)})
    proof = await _read(t, "proof", {"sig"})
    _verify(k_m, b64d(proof["sig"], 64), transcript("member", me, k_m, c_m, c_h, v_m, version))
    await _send(t, {"t": "welcome"})
    return Peer(k_m, v_m, record)
