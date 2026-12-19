"""Numbered streams over one transport, each with its own send allowance.

A ``Link`` multiplexes streams over one transport (a websocket). Either side may open a
stream; the side constructed with ``odd=True`` (the hub) uses odd ids, the other even ids, and
each side's new ids only grow. The hub constructs its link with ``on_open=None``: a member
cannot open anything on the hub, its OPEN gets a RESET.

**The send allowance.** Each stream starts with ``window`` bytes of allowance in each
direction. A sender sends DATA only within the allowance it holds (``Stream.send`` waits when
it runs out); the receiver gives allowance back with CREDIT as its application consumes the
data. So one stream whose reader is slow (a download to a slow browser) stops on its own
allowance while every other stream (a terminal) goes on, and a receiver never buffers more than
``window`` bytes per stream. A peer that sends past its allowance breaks the protocol.

**What closes the link** (``ProtocolError``, websocket code 1002): any frame ``frames.decode``
refuses, a text message, a frame for a stream id that was never opened, an OPEN with the
wrong parity or an id that does not grow, DATA past the allowance, DATA or END after the
peer's END, an allowance that would pass ``2**31 - 1``, and a peer that stops reading while
our control frames pile up (``max_control``). Frames for a stream that was open and is over
(reset by us, or ended both ways) are dropped: they may have crossed our RESET.

**Who owns a stream.** A stream the peer opened is handed to ``on_open(stream)`` in a task of
its own; when that coroutine returns, a stream not yet ended both ways is reset (``R_CANCEL``;
``R_ERROR`` if it raised). A stream opened with ``await link.open(header)`` belongs to the
caller: use it as ``async with`` (reset on leaving unless ended both ways) or call ``reset``.
``link.close()`` resets every stream at once without waiting for the peer, cancels the
handler tasks and closes the transport; it is what removing a machine calls.

The reader never waits on a send: DATA, OPEN and END go through one writer task in the order
they were queued (one chunk per stream at a time, so streams take turns); CREDIT and RESET go
ahead of them. Everything runs on one event loop; nothing here is thread-safe.
"""
from __future__ import annotations

import asyncio
import collections
import logging
from typing import Awaitable, Callable

from . import frames as fr
from .frames import Frame, ProtocolError
from .transport import CLOSE_NORMAL, CLOSE_PROTOCOL, Transport, TransportClosed

log = logging.getLogger("panescope.hub")

WINDOW = 256 * 1024        # the allowance a stream starts with, each way; both ends must agree
MAX_STREAMS = 128          # streams open at once on one link (both directions together)
MAX_CONTROL = 1024         # CREDIT and RESET frames waiting for the writer
GRACE = 5.0                # close() waits this long for cancelled handlers


class StreamReset(Exception):
    """The stream is over: reset by the peer, by us, or because the link closed."""

    def __init__(self, code: int, reason: str = "") -> None:
        super().__init__(f"stream reset ({code}): {reason}" if reason else f"stream reset ({code})")
        self.code = code
        self.reason = reason


class Stream:
    """One numbered stream. ``recv``/``send``/``end``/``reset``; see the module's text."""

    def __init__(self, link: Link, sid: int, header: dict, *, local: bool, window: int) -> None:
        self.link = link
        self.id = sid
        self.header = header
        self.local = local
        self._inbox: collections.deque[bytes | bytearray] = collections.deque()
        self._readable = asyncio.Event()
        self._recv_allow = window        # bytes the peer may still send us
        self._consumed = 0               # read by the application, not yet given back
        self._window = window
        self._send_allow = window        # bytes we may still send
        self._sendable = asyncio.Event()
        self._sendable.set()
        self._sending = asyncio.Lock()   # one chunk of this stream in the writer at a time
        self._on_wire = not local        # our OPEN reached the writer's transport
        self.local_end = False           # we sent END
        self.remote_end = False          # the peer sent END
        self.error: StreamReset | None = None
        self._over = asyncio.Event()     # set once reset (by either side, or the link's end)

    async def wait_reset(self) -> StreamReset:
        """Return once the stream is reset (by the peer, by us or by the link's end). The library
        never cancels a handler for a reset: a handler that must stop at once waits on this."""
        await self._over.wait()
        assert self.error is not None
        return self.error

    # --- reading ---------------------------------------------------------------------

    async def recv(self) -> bytes | None:
        """The next chunk, ``None`` after the peer's END; ``StreamReset`` once reset (data
        still buffered then is dropped). Chunks the reader has not taken yet may be joined."""
        while True:
            if self.error:
                raise self.error
            if self._inbox:
                break
            if self.remote_end:
                return None
            self._readable.clear()
            await self._readable.wait()
        chunk = bytes(self._inbox.popleft())
        self._consumed += len(chunk)
        if self._consumed >= self._window // 4 and not self.remote_end and self.error is None:
            give, self._consumed = self._consumed, 0
            self._recv_allow += give
            self.link._control(fr.credit_frame(self.id, give))
        return chunk

    def __aiter__(self):
        return self

    async def __anext__(self) -> bytes:
        chunk = await self.recv()
        if chunk is None:
            raise StopAsyncIteration
        return chunk

    # --- writing ---------------------------------------------------------------------

    async def send(self, data: bytes) -> None:
        """Send ``data``, waiting for allowance as needed; ``StreamReset`` once reset."""
        view = memoryview(bytes(data))
        async with self._sending:
            while view:
                while self._send_allow <= 0:
                    if self.error:
                        raise self.error
                    self._sendable.clear()
                    await self._sendable.wait()
                if self.error:
                    raise self.error
                if self.local_end:
                    raise RuntimeError("send after end")
                n = min(len(view), self._send_allow, fr.MAX_DATA)
                self._send_allow -= n
                await self.link._write(self, fr.data_frame(self.id, view[:n]))
                view = view[n:]

    async def end(self) -> None:
        """Half close: no more DATA from us. The peer may still send until its END."""
        async with self._sending:
            if self.local_end or self.error:
                return
            self.local_end = True
            await self.link._write(self, fr.end_frame(self.id))
            self.link._maybe_done(self)

    def reset(self, code: int = fr.R_CANCEL, reason: str = "") -> None:
        """End the stream both ways at once; the peer is told unless it never heard of it."""
        if self.error or (self.local_end and self.remote_end):
            return
        self._fail(StreamReset(code, reason))
        if self._on_wire and not self.link.closed:
            self.link._control(fr.reset_frame(self.id, code, reason))
        self.link._forget(self)

    @property
    def done(self) -> bool:
        return self.error is not None or (self.local_end and self.remote_end)

    async def __aenter__(self) -> Stream:
        return self

    async def __aexit__(self, *exc) -> None:
        if not self.done:
            self.reset(fr.R_ERROR if exc[0] and exc[0] is not asyncio.CancelledError else fr.R_CANCEL)

    # --- called by the link ----------------------------------------------------------

    def _fail(self, err: StreamReset) -> None:
        if self.error is None:
            self.error = err
        self._inbox.clear()                  # nothing more reaches the reader after a reset
        self._readable.set()
        self._sendable.set()
        self._over.set()

    def _data(self, payload: bytes) -> None:
        if self.remote_end:
            raise ProtocolError(f"DATA after END on stream {self.id}")
        if len(payload) > self._recv_allow:
            raise ProtocolError(f"DATA past the allowance on stream {self.id}")
        self._recv_allow -= len(payload)
        # Join small chunks the reader has not taken yet, so tiny frames cannot make the held
        # memory grow past about one window: any two neighbours hold more than MAX_DATA.
        if self._inbox and len(self._inbox[-1]) + len(payload) <= fr.MAX_DATA:
            last = self._inbox[-1]
            if not isinstance(last, bytearray):
                last = self._inbox[-1] = bytearray(last)
            last += payload
        else:
            self._inbox.append(payload)
        self._readable.set()

    def _credit(self, amount: int) -> None:
        if self._send_allow + amount > fr.MAX_CREDIT:
            raise ProtocolError(f"allowance overflow on stream {self.id}")
        self._send_allow += amount
        self._sendable.set()

    def _end(self) -> None:
        if self.remote_end:
            raise ProtocolError(f"second END on stream {self.id}")
        self.remote_end = True
        self._readable.set()


Handler = Callable[[Stream], Awaitable[None]]


class Link:
    def __init__(self, transport: Transport, *, odd: bool, on_open: Handler | None = None,
                 window: int = WINDOW, max_streams: int = MAX_STREAMS,
                 max_control: int = MAX_CONTROL) -> None:
        self.transport = transport
        self.odd = odd
        self.on_open = on_open
        self.window = window
        self.max_streams = max_streams
        self.max_control = max_control
        self._streams: dict[int, Stream] = {}
        self._next = 1 if odd else 2           # our next id
        self._peer_last = 0                    # the peer's highest id so far
        self._ctl: collections.deque[bytes] = collections.deque()
        self._data: collections.deque[tuple[Stream, bytes, asyncio.Future]] = collections.deque()
        self._wake = asyncio.Event()
        self._tasks: set[asyncio.Task] = set()
        self.closed = False
        self.close_reason: tuple[int, str] | None = None
        self._writer: asyncio.Task | None = None
        self._cut = False
        self._done = asyncio.Event()                 # close() is through
        self._lost = False                           # the writer found the transport gone

    # --- public ----------------------------------------------------------------------

    @property
    def streams(self) -> list[Stream]:
        return list(self._streams.values())

    async def open(self, header: dict) -> Stream:
        """Open a stream with ``header`` (a JSON object) and return it once OPEN is sent."""
        if self.closed:
            raise StreamReset(fr.R_LINK, "link closed")
        if len(self._streams) >= self.max_streams:
            raise StreamReset(fr.R_REFUSED, "too many streams")
        if self._next > fr.MAX_ID:
            raise StreamReset(fr.R_REFUSED, "stream ids used up; reconnect")
        frame = fr.open_frame(self._next, header)          # ValueError before an id is spent
        s = Stream(self, self._next, header, local=True, window=self.window)
        self._next += 2
        self._streams[s.id] = s
        try:
            await self._write(s, frame)
        except BaseException:
            s.reset(fr.R_CANCEL)
            raise
        return s

    async def run(self) -> tuple[int, str]:
        """Read until the link closes; returns the (websocket code, reason) it closed with."""
        self._writer = asyncio.ensure_future(self._write_loop())
        code, reason = CLOSE_NORMAL, "transport closed"
        peer: tuple[int, str] | None = None
        try:
            while not self.closed:
                raw = await self.transport.recv()
                self._dispatch(fr.decode(raw))
        except TransportClosed as e:
            if e.code is not None:
                code, reason = peer = e.code, e.reason
        except ProtocolError as e:
            code, reason = CLOSE_PROTOCOL, str(e)
            log.warning("link closed: %s", e)
        finally:
            await self.close(code, reason)
        if peer is not None and self._lost:
            # The writer saw the transport go first and closed with a plain code; the peer's
            # own close frame says why.
            self.close_reason = peer
        return self.close_reason or (code, reason)

    async def close(self, code: int = CLOSE_NORMAL, reason: str = "") -> None:
        """Reset every stream now, cancel the handlers, close the transport. Idempotent: a
        second call returns once the first is through."""
        if self.closed:
            if asyncio.current_task() not in self._tasks:    # a handler never waits on its own cancel
                await self._done.wait()
            return
        self.closed = True
        self.close_reason = (code, reason)
        err = StreamReset(fr.R_LINK, reason or "link closed")
        for s in list(self._streams.values()):
            s._fail(err)
        self._streams.clear()
        while self._data:
            _, _, fut = self._data.popleft()
            if not fut.done():
                fut.set_exception(err)
        self._ctl.clear()
        self._wake.set()
        me = asyncio.current_task()
        tasks = [t for t in self._tasks if t is not me]
        if self._writer is not None and self._writer is not me:
            tasks.append(self._writer)
        for t in tasks:
            t.cancel()
        try:                                         # cancelled anywhere here: later callers still return
            await self.transport.close(code, reason)
            if tasks:                                # a handler that ignores cancel is left after GRACE
                await asyncio.wait(tasks, timeout=GRACE)
        finally:
            self._done.set()

    # --- the reader ------------------------------------------------------------------

    def _mine(self, sid: int) -> bool:
        return (sid % 2 == 1) == self.odd

    def _dispatch(self, f: Frame) -> None:
        if f.kind == fr.OPEN:
            self._peer_open(f)
            return
        s = self._streams.get(f.stream)
        if s is None:
            seen = f.stream < self._next if self._mine(f.stream) else f.stream <= self._peer_last
            if not seen:
                raise ProtocolError(f"frame for unknown stream {f.stream}")
            return                                   # over on our side: crossed our RESET
        if f.kind == fr.DATA:
            s._data(f.payload)
        elif f.kind == fr.CREDIT:
            s._credit(fr.credit_amount(f))
        elif f.kind == fr.END:
            s._end()
            self._maybe_done(s)
        elif f.kind == fr.RESET:
            code, reason = fr.reset_reason(f)
            s._fail(StreamReset(code, reason))
            self._forget(s)

    def _peer_open(self, f: Frame) -> None:
        if self._mine(f.stream):
            raise ProtocolError(f"OPEN with our parity: {f.stream}")
        if f.stream <= self._peer_last:
            raise ProtocolError(f"OPEN id does not grow: {f.stream}")
        self._peer_last = f.stream
        header = fr.open_header(f)
        if self.on_open is None:
            self._control(fr.reset_frame(f.stream, fr.R_REFUSED, "opening streams is not allowed"))
            return
        if len(self._streams) >= self.max_streams:
            self._control(fr.reset_frame(f.stream, fr.R_REFUSED, "too many streams"))
            return
        s = Stream(self, f.stream, header, local=False, window=self.window)
        self._streams[s.id] = s
        self._spawn(self._handle(s))

    def _spawn(self, coro) -> None:
        """A task the link keeps a reference to and cancels on close."""
        t = asyncio.ensure_future(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def _handle(self, s: Stream) -> None:
        code = fr.R_CANCEL
        try:
            await self.on_open(s)
        except StreamReset:
            pass
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("stream %d handler failed", s.id)
            code = fr.R_ERROR
        finally:
            if not s.done:
                s.reset(code)

    # --- the writer ------------------------------------------------------------------

    def _control(self, raw: bytes) -> None:
        """Queue a CREDIT or RESET ahead of the data; a peer that lets them pile up is cut."""
        if self.closed:
            return
        if len(self._ctl) >= self.max_control:
            if not self._cut:
                self._cut = True
                self._spawn(self.close(CLOSE_PROTOCOL, "peer is not reading"))
            return
        self._ctl.append(raw)
        self._wake.set()

    async def _write(self, s: Stream, raw: bytes) -> None:
        if self.closed:
            raise StreamReset(fr.R_LINK, "link closed")
        fut = asyncio.get_running_loop().create_future()
        self._data.append((s, raw, fut))
        self._wake.set()
        await fut

    async def _write_loop(self) -> None:
        item: tuple[Stream, bytes, asyncio.Future] | None = None    # the chunk being sent
        try:
            while not self.closed:
                if self._ctl:
                    await self.transport.send(self._ctl.popleft())
                    continue
                if self._data:
                    item = self._data.popleft()
                    s, raw, fut = item
                    if s.error is not None:          # reset while queued: nothing more goes out
                        item = None
                        if not fut.done():
                            fut.set_exception(s.error)
                        continue
                    await self.transport.send(raw)
                    item = None
                    if not s._on_wire:               # our OPEN just went out
                        s._on_wire = True
                        if s.error is not None:      # reset while it was being sent: tell the peer
                            self._control(fr.reset_frame(s.id, s.error.code, s.error.reason))
                    if not fut.done():
                        fut.set_result(None)
                    continue
                self._wake.clear()
                await self._wake.wait()
        except Exception as e:                       # TransportClosed; anything else is a bug
            if not isinstance(e, TransportClosed):
                log.exception("link writer failed")
            self._lost = True
            self._spawn(self.close(CLOSE_NORMAL, "transport closed"))
        finally:
            # Cancelled by close(), or the send failed: whoever waits on the chunk in flight
            # must not wait for ever.
            if item is not None and not item[2].done():
                item[2].set_exception(item[0].error or StreamReset(fr.R_LINK, "link closed"))

    # --- bookkeeping -----------------------------------------------------------------

    def _maybe_done(self, s: Stream) -> None:
        if s.local_end and s.remote_end:
            self._forget(s)

    def _forget(self, s: Stream) -> None:
        if self._streams.get(s.id) is s:
            del self._streams[s.id]
