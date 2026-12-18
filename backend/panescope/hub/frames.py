"""Frames of the link between a hub and a member.

One frame is one binary websocket message::

    byte 0      type (OPEN, DATA, END, RESET, CREDIT)
    bytes 1-4   stream id, unsigned 32-bit, big-endian; 0 is reserved
    bytes 5-    payload

* OPEN: the payload is a JSON object (UTF-8, at most ``MAX_HEADER`` bytes, strict JSON, no
  duplicate keys, nested at most ``MAX_DEPTH`` deep) that says what the stream is for.
* DATA: 1 to ``MAX_DATA`` bytes of the stream's body.
* END: empty; the sender sends no more DATA on this stream (a half close).
* RESET: a 16-bit code and an optional UTF-8 reason of at most ``MAX_REASON`` bytes; the
  stream is over in both directions.
* CREDIT: a 32-bit increment, 1 to ``2**31 - 1``: the sender may now receive that many more
  DATA bytes on the stream.

``decode`` checks all of this and raises ``ProtocolError`` on anything else; a peer that sends
such a frame is broken or hostile, and the link is closed. ``encode`` refuses what ``decode``
would refuse, so a bug on our side fails here and not at the peer.
"""
from __future__ import annotations

import json
import struct
from dataclasses import dataclass

OPEN, DATA, END, RESET, CREDIT = 1, 2, 3, 4, 5
KINDS = frozenset((OPEN, DATA, END, RESET, CREDIT))

HEAD = 5                      # type byte + stream id
MAX_DATA = 32 * 1024          # body bytes per DATA frame
MAX_HEADER = 16 * 1024        # OPEN payload
MAX_DEPTH = 8                 # nesting of the OPEN object
MAX_REASON = 256              # RESET reason bytes
MAX_FRAME = HEAD + max(MAX_DATA, MAX_HEADER)  # a websocket message larger than this is refused
MAX_ID = 2 ** 32 - 1
MAX_CREDIT = 2 ** 31 - 1

# RESET codes. Unknown codes are accepted and passed on: a newer peer may add some.
R_CANCEL = 0        # the sender lost interest (the browser left, the handler ended early)
R_REFUSED = 1       # the receiver will not take this stream (too many open, no handler, switched off)
R_ERROR = 2         # the handler failed
R_LINK = 3          # the link is closing (used locally for every open stream)

_U16 = struct.Struct(">H")
_U32 = struct.Struct(">I")
_HEAD = struct.Struct(">BI")


class ProtocolError(Exception):
    """The peer broke the protocol; the link must be closed."""


@dataclass(frozen=True, slots=True)
class Frame:
    kind: int
    stream: int
    payload: bytes = b""


def _check(kind: int, stream: int, payload: bytes, err: type[Exception]) -> None:
    if kind not in KINDS:
        raise err(f"unknown frame type {kind}")
    if not 1 <= stream <= MAX_ID:
        raise err(f"bad stream id {stream}")
    n = len(payload)
    if kind == DATA:
        if n == 0:
            raise err("empty DATA")
        if n > MAX_DATA:
            raise err("DATA too large")
    elif kind == OPEN:
        if n > MAX_HEADER:
            raise err("OPEN header too large")
    elif kind == END:
        if n:
            raise err("END carries no payload")
    elif kind == CREDIT:
        if n != 4:
            raise err("CREDIT is 4 bytes")
        (amount,) = _U32.unpack(payload)
        if not 1 <= amount <= MAX_CREDIT:
            raise err(f"bad CREDIT {amount}")
    elif kind == RESET:
        if not 2 <= n <= 2 + MAX_REASON:
            raise err("bad RESET length")
        try:
            payload[2:].decode("utf-8")
        except UnicodeDecodeError:
            raise err("RESET reason is not UTF-8") from None


def encode(frame: Frame) -> bytes:
    _check(frame.kind, frame.stream, frame.payload, ValueError)
    return _HEAD.pack(frame.kind, frame.stream) + frame.payload


def decode(raw: bytes) -> Frame:
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        raise ProtocolError("text message on the link")
    raw = bytes(raw)
    if len(raw) > MAX_FRAME:
        raise ProtocolError("frame too large")
    if len(raw) < HEAD:
        raise ProtocolError("frame too short")
    kind, stream = _HEAD.unpack_from(raw)
    payload = raw[HEAD:]
    _check(kind, stream, payload, ProtocolError)
    return Frame(kind, stream, payload)


# --- builders and readers for the payloads ---------------------------------------------

def open_frame(stream: int, header: dict) -> bytes:
    payload = json.dumps(header, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
    return encode(Frame(OPEN, stream, payload))


def data_frame(stream: int, data: bytes) -> bytes:
    return encode(Frame(DATA, stream, bytes(data)))


def end_frame(stream: int) -> bytes:
    return encode(Frame(END, stream))


def reset_frame(stream: int, code: int, reason: str = "") -> bytes:
    r = reason.encode("utf-8")[:MAX_REASON].decode("utf-8", "ignore").encode("utf-8")
    return encode(Frame(RESET, stream, _U16.pack(code & 0xFFFF) + r))


def credit_frame(stream: int, amount: int) -> bytes:
    if not 1 <= amount <= MAX_CREDIT:
        raise ValueError(f"bad CREDIT {amount}")
    return encode(Frame(CREDIT, stream, _U32.pack(amount)))


def credit_amount(frame: Frame) -> int:
    return _U32.unpack(frame.payload)[0]


def reset_reason(frame: Frame) -> tuple[int, str]:
    return _U16.unpack_from(frame.payload)[0], frame.payload[2:].decode("utf-8")


def _no_constants(name: str):
    raise ValueError(f"{name} is not JSON")


def _no_duplicates(pairs: list[tuple[str, object]]) -> dict:
    out: dict = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate key {k!r}")
        out[k] = v
    return out


def _depth(value: object) -> int:
    """Nesting depth, without recursion (the payload is capped, the walk is cheap)."""
    deepest, todo = 0, [(value, 1)]
    while todo:
        v, d = todo.pop()
        if isinstance(v, dict):
            deepest = max(deepest, d)
            todo.extend((x, d + 1) for x in v.values())
        elif isinstance(v, list):
            deepest = max(deepest, d)
            todo.extend((x, d + 1) for x in v)
    return deepest


def open_header(frame: Frame) -> dict:
    """The OPEN frame's JSON object; ``ProtocolError`` unless it is a plain, shallow object."""
    try:
        text = frame.payload.decode("utf-8")
        value = json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_no_constants)
    except (UnicodeDecodeError, ValueError, RecursionError) as e:
        raise ProtocolError(f"bad OPEN header: {e}") from None
    if not isinstance(value, dict):
        raise ProtocolError("OPEN header is not an object")
    if _depth(value) > MAX_DEPTH:
        raise ProtocolError("OPEN header nested too deep")
    return value
