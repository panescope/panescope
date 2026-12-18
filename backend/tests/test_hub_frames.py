"""The link's frame codec: every frame the peer sends is checked before anything acts on it."""
import struct

import pytest

from panescope.hub import frames as fr
from panescope.hub.frames import Frame, ProtocolError, decode, encode


def test_round_trip_of_every_kind():
    cases = [
        Frame(fr.OPEN, 1, b'{"kind":"http"}'),
        Frame(fr.DATA, 3, b"x" * fr.MAX_DATA),
        Frame(fr.END, 5, b""),
        Frame(fr.RESET, 7, struct.pack(">H", fr.R_CANCEL) + b"gone"),
        Frame(fr.CREDIT, 2, struct.pack(">I", 4096)),
        Frame(fr.DATA, 0xFFFFFFFF, b"a"),
    ]
    for f in cases:
        assert decode(encode(f)) == f


def test_open_header_helpers():
    raw = fr.open_frame(9, {"kind": "ws", "path": "/ws/term"})
    f = decode(raw)
    assert fr.open_header(f) == {"kind": "ws", "path": "/ws/term"}


def test_reset_and_credit_helpers():
    f = decode(fr.reset_frame(4, fr.R_REFUSED, "too many"))
    assert fr.reset_reason(f) == (fr.R_REFUSED, "too many")
    f = decode(fr.credit_frame(4, 123))
    assert fr.credit_amount(f) == 123


@pytest.mark.parametrize("raw", [
    b"",                                     # nothing
    b"\x02\x00\x00",                         # header cut short
    b"\x02\x00\x00\x00",                     # still short
    b"\x09\x00\x00\x00\x01abc",              # unknown type
    b"\x00\x00\x00\x00\x01",                 # type 0 is not a frame
    b"\x02\x00\x00\x00\x00abc",              # stream 0 is reserved
    b"\x02\x00\x00\x00\x01",                 # empty DATA
    b"\x03\x00\x00\x00\x01x",                # END with a payload
    b"\x05\x00\x00\x00\x01\x00\x00\x00",     # CREDIT of 3 bytes
    b"\x05\x00\x00\x00\x01\x00\x00\x00\x00",  # CREDIT of zero
    b"\x05\x00\x00\x00\x01\x80\x00\x00\x00",  # CREDIT past 2**31 - 1
    b"\x04\x00\x00\x00\x01\x00",             # RESET of one byte
    b"\x04\x00\x00\x00\x01\x00\x01\xff\xfe",  # RESET reason not UTF-8
])
def test_malformed_frames_are_protocol_errors(raw):
    with pytest.raises(ProtocolError):
        decode(raw)


def test_oversized_frames_are_refused_before_parsing():
    with pytest.raises(ProtocolError, match="too large"):
        decode(b"\x02\x00\x00\x00\x01" + b"x" * (fr.MAX_DATA + 1))
    with pytest.raises(ProtocolError, match="too large"):
        decode(b"\x02\x00\x00\x00\x01" + b"x" * (10 * 1024 * 1024))
    with pytest.raises(ProtocolError):
        decode(b"\x01\x00\x00\x00\x01" + b"{" + b" " * fr.MAX_HEADER + b"}")
    with pytest.raises(ProtocolError):
        decode(b"\x04\x00\x00\x00\x01\x00\x01" + b"r" * (fr.MAX_REASON + 1))


def test_text_is_not_a_frame():
    with pytest.raises(ProtocolError):
        decode("\x02\x00\x00\x00\x01abc")  # type: ignore[arg-type]


@pytest.mark.parametrize("payload", [
    b"not json",
    b"[1, 2]",                  # not an object
    b'"text"',
    b"\xff\xfe",                # not UTF-8
    b'{"a": NaN}',              # not strict JSON
    b'{"a": 1, "a": 2}',        # duplicate keys
    b'{"a": ' + b"[" * 200 + b"]" * 200 + b"}",  # deep nesting
])
def test_open_header_must_be_a_plain_json_object(payload):
    with pytest.raises(ProtocolError):
        fr.open_header(decode(b"\x01\x00\x00\x00\x01" + payload))


def test_encode_refuses_what_decode_would_refuse():
    with pytest.raises(ValueError):
        encode(Frame(fr.DATA, 1, b"x" * (fr.MAX_DATA + 1)))
    with pytest.raises(ValueError):
        encode(Frame(fr.DATA, 0, b"x"))
    with pytest.raises(ValueError):
        encode(Frame(fr.DATA, 2 ** 32, b"x"))
    with pytest.raises(ValueError):
        fr.open_frame(1, {"x": "y" * fr.MAX_HEADER})
    with pytest.raises(ValueError):
        fr.credit_frame(1, 0)
