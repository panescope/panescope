"""The two-sided key handshake: each side signs the other's fresh challenge with its stored key."""
import asyncio
import json

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from panescope.hub import handshake as hs
from panescope.hub.handshake import HandshakeError, b64e, hub_handshake, member_handshake
from panescope.hub.transport import memory_pair

HUB = hs.generate()
MEMBER = hs.generate()
STRANGER = hs.generate()


def run(coro, timeout=10):
    async def bounded():
        async with asyncio.timeout(timeout):
            return await coro
    return asyncio.run(bounded())


def known(*keys):
    table = {hs.public_raw(k): f"machine-{i}" for i, k in enumerate(keys)}
    return table.get


async def both(member_key=MEMBER, hub_key_on_member=None, lookup=None, versions=("0.2.0", "0.2.1")):
    a, b = memory_pair()
    hub_key_on_member = hub_key_on_member or hs.public_raw(HUB)

    async def hub_side():
        try:
            return await hub_handshake(a, key=HUB, version=versions[0], lookup=lookup or known(MEMBER))
        except HandshakeError as e:
            await a.close(1008, e.code)
            return e

    async def member_side():
        try:
            return await member_handshake(b, key=member_key, hub_key=hub_key_on_member, version=versions[1])
        except HandshakeError as e:
            await b.close(1008, e.code)
            return e

    return await asyncio.gather(hub_side(), member_side())


class Recorder:
    """A transport end that keeps a copy of everything that passes."""

    def __init__(self, inner):
        self.inner, self.sent, self.got = inner, [], []

    async def send(self, data):
        self.sent.append(data)
        await self.inner.send(data)

    async def recv(self):
        data = await self.inner.recv()
        self.got.append(data)
        return data

    async def close(self, code=1000, reason=""):
        await self.inner.close(code, reason)


def test_both_sides_learn_each_other():
    hub_peer, member_peer = run(both())
    assert hub_peer.key == hs.public_raw(MEMBER)
    assert hub_peer.version == "0.2.1"
    assert hub_peer.record == "machine-0"
    assert member_peer.key == hs.public_raw(HUB)
    assert member_peer.version == "0.2.0"


def test_an_unknown_key_is_refused_before_the_hub_signs_anything():
    async def go():
        a, b = memory_pair()
        rec = Recorder(a)
        task = asyncio.ensure_future(hub_handshake(rec, key=HUB, version="1.0.0", lookup=known(MEMBER)))
        await b.send(json.dumps({"t": "hello", "proto": 1, "version": "1.0.0",
                                 "key": b64e(hs.public_raw(STRANGER)), "challenge": b64e(b"c" * 32)}).encode())
        with pytest.raises(HandshakeError) as e:
            await task
        assert e.value.code == "unknown-key"
        assert rec.sent == []
    run(go())


def test_a_removed_machine_is_refused():
    removed = {hs.public_raw(MEMBER): "prdt"}
    removed.clear()                                  # what removal does to the hub's table
    hub_res, member_res = run(both(lookup=removed.get))
    assert hub_res.code == "unknown-key"
    assert member_res.code == "closed"


def test_a_member_with_the_wrong_hub_key_refuses_the_hub():
    hub_res, member_res = run(both(hub_key_on_member=hs.public_raw(STRANGER)))
    assert member_res.code == "bad-signature"
    assert hub_res.code == "closed"


def test_a_stranger_claiming_a_known_key_fails_the_proof():
    async def go():
        a, b = memory_pair()
        hub = asyncio.ensure_future(hub_handshake(a, key=HUB, version="1.0.0", lookup=known(MEMBER)))
        await b.send(json.dumps({"t": "hello", "proto": 1, "version": "1.0.0",
                                 "key": b64e(hs.public_raw(MEMBER)), "challenge": b64e(b"c" * 32)}).encode())
        challenge = json.loads(await b.recv())
        # Reflect the hub's own signature back as the proof: the signed role differs.
        await b.send(json.dumps({"t": "proof", "sig": challenge["sig"]}).encode())
        with pytest.raises(HandshakeError) as e:
            await hub
        assert e.value.code == "bad-signature"
        # And a signature by the stranger's key over the right transcript fails too.
        a, b = memory_pair()
        hub = asyncio.ensure_future(hub_handshake(a, key=HUB, version="1.0.0", lookup=known(MEMBER)))
        c_m = b"d" * 32
        await b.send(json.dumps({"t": "hello", "proto": 1, "version": "1.0.0",
                                 "key": b64e(hs.public_raw(MEMBER)), "challenge": b64e(c_m)}).encode())
        ch = json.loads(await b.recv())
        c_h = hs.b64d(ch["challenge"], 32)
        sig = STRANGER.sign(hs.transcript("member", hs.public_raw(HUB), hs.public_raw(MEMBER), c_m, c_h,
                                          "1.0.0", "1.0.0"))
        await b.send(json.dumps({"t": "proof", "sig": b64e(sig)}).encode())
        with pytest.raises(HandshakeError) as e:
            await hub
        assert e.value.code == "bad-signature"
    run(go())


def test_a_replayed_member_handshake_is_refused():
    async def go():
        # Record a real handshake from the member's side.
        a, b = memory_pair()
        rec = Recorder(b)
        await asyncio.gather(hub_handshake(a, key=HUB, version="1.0.0", lookup=known(MEMBER)),
                             member_handshake(rec, key=MEMBER, hub_key=hs.public_raw(HUB), version="1.0.0"))
        hello, proof = rec.sent
        # Replay it to the hub on a new connection: the hub's new challenge breaks the proof.
        a, b = memory_pair()
        hub = asyncio.ensure_future(hub_handshake(a, key=HUB, version="1.0.0", lookup=known(MEMBER)))
        await b.send(hello)
        await b.recv()
        await b.send(proof)
        with pytest.raises(HandshakeError) as e:
            await hub
        assert e.value.code == "bad-signature"
    run(go())


def test_a_replayed_hub_handshake_is_refused():
    async def go():
        a, b = memory_pair()
        rec = Recorder(a)
        await asyncio.gather(hub_handshake(rec, key=HUB, version="1.0.0", lookup=known(MEMBER)),
                             member_handshake(b, key=MEMBER, hub_key=hs.public_raw(HUB), version="1.0.0"))
        challenge, welcome = rec.sent
        # An impostor replays the hub's old answer to the member: the member's new challenge breaks it.
        a, b = memory_pair()
        member = asyncio.ensure_future(member_handshake(b, key=MEMBER, hub_key=hs.public_raw(HUB),
                                                        version="1.0.0"))
        await a.recv()
        await a.send(challenge)
        with pytest.raises(HandshakeError) as e:
            await member
        assert e.value.code == "bad-signature"
    run(go())


def test_versions_are_signed():
    async def go():
        # A man in the middle that rewrites the member's version breaks the hub's own signature check.
        a, b = memory_pair()
        hub = asyncio.ensure_future(hub_handshake(a, key=HUB, version="1.0.0", lookup=known(MEMBER)))
        c, d = memory_pair()
        member = asyncio.ensure_future(member_handshake(d, key=MEMBER, hub_key=hs.public_raw(HUB),
                                                        version="0.9.0"))
        hello = json.loads(await c.recv())
        hello["version"] = "1.0.0"
        await b.send(json.dumps(hello).encode())
        await c.send(await b.recv())                 # the hub's challenge, signed over "1.0.0"
        with pytest.raises(HandshakeError) as e:
            await member
        assert e.value.code == "bad-signature"
        hub.cancel()
    run(go())


GOOD_HELLO = {"t": "hello", "proto": 1, "version": "1.0.0", "key": b64e(hs.public_raw(MEMBER)),
              "challenge": b64e(b"c" * 32)}


def _hello(**change):
    msg = dict(GOOD_HELLO, **change)
    return json.dumps({k: v for k, v in msg.items() if v is not None}).encode()


@pytest.mark.parametrize("raw", [
    "a text message",
    b"\xff\xfe",
    b"not json",
    b"[]",
    b"x" * (hs.MAX_MSG + 1),
    _hello(t="proof"),
    _hello(extra=1),
    _hello(challenge=None),
    _hello(proto=2),
    _hello(proto=True),
    _hello(proto="1"),
    _hello(version=""),
    _hello(version="1.0.0; rm -rf"),
    _hello(version="9" * 65),
    _hello(version=1),
    _hello(key="not base64!"),
    _hello(key=b64e(b"k" * 31)),
    _hello(key=b64e(b"k" * 33)),
    _hello(challenge=b64e(b"c" * 16)),
    _hello(challenge=b64e(b"c" * 32) + "A"),              # not canonical
    _hello(key=b64e(hs.public_raw(MEMBER)) + "=="),        # padding
    b'{"t":"hello","t":"hello","proto":1,"version":"1","key":"a","challenge":"b"}',
])
def test_a_malformed_hello_is_a_protocol_error(raw):
    async def go():
        a, b = memory_pair()
        hub = asyncio.ensure_future(hub_handshake(a, key=HUB, version="1.0.0", lookup=known(MEMBER)))
        await b.send(raw)
        with pytest.raises(HandshakeError) as e:
            await hub
        assert e.value.code == "protocol"
    run(go())


@pytest.mark.parametrize("change", [{"sig": "AAAA"}, {"proto": 0}, {"extra": 1}, {"t": "welcome"}])
def test_a_malformed_hub_answer_is_refused(change):
    async def go():
        a, b = memory_pair()
        member = asyncio.ensure_future(member_handshake(b, key=MEMBER, hub_key=hs.public_raw(HUB),
                                                        version="1.0.0"))
        await a.recv()
        msg = {"t": "challenge", "proto": 1, "version": "1.0.0", "challenge": b64e(b"h" * 32),
               "sig": b64e(b"s" * 64)}
        msg.update(change)
        await a.send(json.dumps(msg).encode())
        with pytest.raises(HandshakeError) as e:
            await member
        assert e.value.code in ("protocol", "bad-signature")
    run(go())


def test_a_silent_peer_times_out():
    async def go():
        a, b = memory_pair()
        with pytest.raises(HandshakeError) as e:
            await hub_handshake(a, key=HUB, version="1.0.0", lookup=known(MEMBER), timeout=0.05)
        assert e.value.code == "timeout"
        with pytest.raises(HandshakeError) as e:
            await member_handshake(b, key=MEMBER, hub_key=hs.public_raw(HUB), version="1.0.0", timeout=0.05)
        assert e.value.code == "timeout"
    run(go())


def test_each_handshake_uses_fresh_challenges():
    async def go():
        seen = set()
        for _ in range(3):
            a, b = memory_pair()
            rec = Recorder(b)
            await asyncio.gather(hub_handshake(a, key=HUB, version="1.0.0", lookup=known(MEMBER)),
                                 member_handshake(rec, key=MEMBER, hub_key=hs.public_raw(HUB), version="1.0.0"))
            seen.add(json.loads(rec.sent[0])["challenge"])
            seen.add(json.loads(rec.got[0])["challenge"])
        assert len(seen) == 6
    run(go())


def test_key_helpers():
    pem = hs.private_pem(MEMBER)
    assert hs.public_raw(hs.load_private(pem)) == hs.public_raw(MEMBER)
    raw = hs.public_raw(MEMBER)
    assert len(raw) == 32 and hs.public_raw(hs.load_public(raw)) == raw
    fp = hs.fingerprint(raw)
    assert fp.startswith("sha256:") and len(fp) == 7 + 43 and fp != hs.fingerprint(hs.public_raw(HUB))
    with pytest.raises(ValueError):
        hs.load_public(raw[:31])
    other = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    with pytest.raises(ValueError):
        hs.load_private(other)


def test_a_signature_cannot_be_reflected_even_when_both_ends_hold_the_same_key():
    # A machine joined with the hub's own public key: hub and member transcripts then differ
    # in the signed role alone, so the hub's signature handed back as the proof must fail.
    async def go():
        a, b = memory_pair()
        hub = asyncio.ensure_future(hub_handshake(a, key=HUB, version="1.0.0", lookup=known(HUB)))
        await b.send(json.dumps({"t": "hello", "proto": 1, "version": "1.0.0",
                                 "key": b64e(hs.public_raw(HUB)), "challenge": b64e(b"c" * 32)}).encode())
        challenge = json.loads(await b.recv())
        await b.send(json.dumps({"t": "proof", "sig": challenge["sig"]}).encode())
        with pytest.raises(HandshakeError) as e:
            await hub
        assert e.value.code == "bad-signature"
    run(go())


def test_the_member_refuses_its_own_challenge_echoed():
    async def go():
        a, b = memory_pair()
        member = asyncio.ensure_future(member_handshake(b, key=MEMBER, hub_key=hs.public_raw(HUB),
                                                        version="1.0.0"))
        hello = json.loads(await a.recv())
        await a.send(json.dumps({"t": "challenge", "proto": 1, "version": "1.0.0",
                                 "challenge": hello["challenge"], "sig": b64e(b"s" * 64)}).encode())
        with pytest.raises(HandshakeError) as e:
            await member
        assert e.value.code == "protocol" and "echoed" in str(e.value)
    run(go())


def test_a_valid_hello_over_the_size_cap_is_refused():
    async def go():
        raw = json.dumps(GOOD_HELLO).encode() + b" " * hs.MAX_MSG      # valid JSON, too large
        a, b = memory_pair()
        hub = asyncio.ensure_future(hub_handshake(a, key=HUB, version="1.0.0", lookup=known(MEMBER),
                                                  timeout=1))
        await b.send(raw)
        with pytest.raises(HandshakeError) as e:
            await hub
        assert e.value.code == "protocol" and "too large" in str(e.value)
    run(go())


@pytest.mark.parametrize("size", [32, 64])
def test_base64_with_stray_trailing_bits_is_refused(size):
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    good = b64e(bytes(range(size)))
    odd = good[:-1] + alphabet[alphabet.index(good[-1]) ^ 1]     # same bytes, unused bits set
    import base64
    assert base64.urlsafe_b64decode(odd + "=" * (-len(odd) % 4)) == bytes(range(size))
    assert hs.b64d(good, size) == bytes(range(size))
    with pytest.raises(HandshakeError) as e:
        hs.b64d(odd, size)
    assert e.value.code == "protocol"
