"""Per-request certificate checks (P40 (2), P42): standalone mode, and proxy mode when ``[auth]
client_ca`` and ``[auth] crl`` are set.

In proxy mode the leaf is the certificate the proxy hands over in ``X-Auth-Cert`` (``security.py``) and
the two files are those keys' (``config.proxy_cert_files``); the proxy's own TLS layer has the same
gaps (a resumed session, an open connection), so the check and the watcher here are the same. What
follows describes standalone mode.

The ``SSLContext`` reads ``crl.pem`` once at start (P40 (1)), and OpenSSL's TLS 1.2
session-ID cache lets a resumed session skip the handshake's checks; keep-alive connections
never re-handshake at all. So every HTTP request and websocket open checks the peer's leaf
here, and this is the authoritative revoke layer:

* the CRL is ``config.tls_files().crl`` (the instance CA's ``crl.pem``), its signature
  verified against the client CA (``[tls] client_ca``), reloaded whenever the stat
  (inode, size, times, mode) of either file changes, so ``panescope cert revoke`` takes effect on
  the next request with no restart or signal;
* a missing, unparsable, badly signed or expired CRL, or an unreadable CA, fails closed:
  every certificate is refused (logged once per change of the files);
* a client CA outside its own dates refuses every certificate too, however long the list and the
  leaf still run; a file holding the same CA twice (renewed with its key) needs one of them in date;
* the leaf must be directly issued by the CA that signed the CRL, be within its validity
  dates (a resumed session can outlive the certificate), allow ``clientAuth``, and its
  serial must not be in the CRL.

``Revocation.check(pem)`` returns ``None`` when the leaf may pass, else the reason.

``SocketWatcher`` is P40 (3): websockets opened with a certificate are registered when the
middleware admits them, and every ``INTERVAL`` the watcher looks at the files; when they
changed (or every ``RECHECK`` seconds, for expiry) it re-runs ``check`` on each open socket's
leaf and closes those that fail (code 1008). From that moment the socket's ``receive`` only
returns ``websocket.disconnect`` and its ``send`` raises, so a revoked peer's frames never
reach the app; an app still running ``GRACE`` seconds later is cancelled. Websockets of a
Google session (``oidc.GoogleAuth``) are registered by session id and closed the
same way when the session ends: logout, expiry, or the email leaving the allow-list.

HTTP requests are registered the same way until their response is complete (a download, a
proxied ``/code`` response, one stalled before its first byte). One that fails the check is
cut at once: from that moment its ``send`` raises and its ``receive`` says disconnect, and the
task serving it is cancelled. When the response had started, the server then closes the
connection without finishing the body (the browser sees a failed download); when it had not,
the client gets a 403.

Neither class is thread-safe: both run on the event loop only (the middleware and the
watcher task), never in a thread.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import time
from functools import lru_cache
from pathlib import Path

from cryptography import x509
from cryptography.x509.oid import ExtendedKeyUsageOID

log = logging.getLogger("panescope.security")

MAX_FILE = 16 * 1024 * 1024  # a CRL or CA bundle larger than this is not ours


@lru_cache(maxsize=64)
def _parse_leaf(pem: str) -> x509.Certificate:
    return x509.load_pem_x509_certificate(pem.encode("ascii"))


def _stat_key(p: Path) -> tuple:
    st = os.stat(p)
    # mode and ctime: a file made readable (chmod, chown) is read again
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_mode)


def _read(p: Path) -> bytes:
    with open(p, "rb") as f:
        data = f.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise ValueError(f"{p}: larger than {MAX_FILE} bytes")
    return data


class Revocation:
    def __init__(self, crl: Path, client_ca: Path, now=None) -> None:
        self.crl_path = Path(crl)
        self.ca_path = Path(client_ca)
        self._now = now or (lambda: dt.datetime.now(dt.timezone.utc))
        self._key: tuple | None = None
        self._ca: x509.Certificate | None = None  # the CA that signed the CRL
        # the (first, last) moment of each certificate of that CA in the file: one name and key, so
        # which of them ``_ca`` is changes nothing but the dates
        self._ca_dates: list[tuple[dt.datetime, dt.datetime]] = []
        self._revoked: frozenset[int] = frozenset()
        self._next_update: dt.datetime | None = None
        self._error: str | None = "not loaded"
        self._generation = 0  # bumped whenever the stat of the CRL or the CA changes

    @classmethod
    def from_config(cls) -> "Revocation":
        from . import config
        f = config.tls_files()
        return cls(f.crl, f.client_ca)

    # -- loading -------------------------------------------------------------------------
    def _refresh(self) -> None:
        try:
            key = (_stat_key(self.crl_path), _stat_key(self.ca_path))
        except OSError as e:
            key = ("missing", str(e))
            if key != self._key:
                self._generation += 1
                self._key, self._ca, self._revoked = key, None, frozenset()
                self._error = f"CRL or client CA unreadable: {e.strerror or e}: {e.filename}"
                log.error("revocation: failing closed: %s", self._error)
            return
        if key == self._key:
            return
        self._key = key
        self._generation += 1
        try:
            self._load()
        except Exception as e:  # noqa: BLE001 - any failure refuses every certificate
            self._ca, self._revoked, self._next_update = None, frozenset(), None
            self._error = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
            log.error("revocation: failing closed: %s", self._error)
        else:
            self._error = None
            log.info("revocation: loaded %s: %d revoked", self.crl_path, len(self._revoked))

    def _load(self) -> None:
        cas = x509.load_pem_x509_certificates(_read(self.ca_path))
        crl = x509.load_pem_x509_crl(_read(self.crl_path))
        signers = [ca for ca in cas if ca.subject == crl.issuer and crl.is_signature_valid(ca.public_key())]
        if not signers:
            raise ValueError(f"{self.crl_path} is not signed by a CA in {self.ca_path}")
        self._ca = signers[0]
        self._ca_dates = [(ca.not_valid_before_utc, ca.not_valid_after_utc) for ca in signers]
        self._revoked = frozenset(r.serial_number for r in crl)
        self._next_update = crl.next_update_utc

    def generation(self) -> int:
        """Re-read the files if they changed; a number that changes whenever they do."""
        self._refresh()
        return self._generation

    def state(self) -> tuple[str | None, int, dt.datetime | None]:
        """(why the list refuses every certificate or None, how many are revoked, the list's end), for
        ``doctor``; the CA's own dates are ``ca_state``."""
        self._refresh()
        error = self._error
        if error is None and (self._next_update is None or self._now() > self._next_update):
            error = "revocation list expired"
        return error, len(self._revoked), self._next_update

    def ca_state(self) -> tuple[str | None, dt.datetime | None]:
        """(why the CA's dates refuse every certificate or None, the end of the CA in date), for
        ``doctor``. ``(None, None)`` while the files fail closed: ``state`` says why."""
        self._refresh()
        if self._error is not None or self._ca is None:
            return None, None
        now = self._now()
        error = self._ca_outside(now)
        return error, None if error else max(last for first, last in self._ca_dates if first <= now)

    def _ca_outside(self, now: dt.datetime) -> str | None:
        """``None``: a certificate of the CA is in date at ``now``. Otherwise what is wrong with it."""
        if any(first <= now <= last for first, last in self._ca_dates):
            return None
        coming = [first for first, _ in self._ca_dates if first > now]
        if coming:
            return f"client CA not valid before {min(coming):%Y-%m-%d %H:%M} UTC"
        return f"client CA ended {max(last for _, last in self._ca_dates):%Y-%m-%d %H:%M} UTC"

    # -- the check -----------------------------------------------------------------------
    def check(self, leaf_pem: str) -> str | None:
        """``None``: the leaf may pass. Otherwise why not (for the log, never the client)."""
        self._refresh()
        if self._error is not None or self._ca is None:
            return f"revocation list unavailable ({self._error})"
        now = self._now()
        if self._next_update is None or now > self._next_update:
            return "revocation list expired"
        outside = self._ca_outside(now)
        if outside is not None:
            return outside
        try:
            leaf = _parse_leaf(leaf_pem)
        except Exception:  # noqa: BLE001
            return "unparsable client certificate"
        try:
            leaf.verify_directly_issued_by(self._ca)
        except Exception:  # noqa: BLE001 - wrong issuer, bad signature, unsupported key
            return "client certificate not issued by the client CA"
        if not leaf.not_valid_before_utc <= now <= leaf.not_valid_after_utc:
            return "client certificate outside its validity dates"
        try:
            eku = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        except x509.ExtensionNotFound:
            eku = None
        if eku is not None and ExtendedKeyUsageOID.CLIENT_AUTH not in eku:
            return "client certificate not for clientAuth"
        if leaf.serial_number in self._revoked:
            return f"client certificate {leaf.serial_number:X} revoked"
        return None

    def device(self, leaf_pem: str) -> str:
        """The device name from the leaf's CN (``cert_device`` rules: one CN, D66 shape, else ``?``)."""
        from .security import _DEVICE_RE
        try:
            cns = _parse_leaf(leaf_pem).subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)
        except Exception:  # noqa: BLE001
            return "?"
        if len(cns) == 1 and isinstance(cns[0].value, str) and _DEVICE_RE.fullmatch(cns[0].value):
            return cns[0].value
        return "?"

    def ca_name(self) -> str | None:
        """The CN of the CA that signed the CRL, for the refusal page (P49); ``None`` while the
        files fail closed. Not a secret: the server certificate a browser sees names the same issuer."""
        self._refresh()
        if self._ca is None:
            return None
        cns = self._ca.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)
        return cns[0].value if len(cns) == 1 and isinstance(cns[0].value, str) else None


# -- P40 (3): open websockets ----------------------------------------------------------------

WS_POLICY_VIOLATION = 1008
_DISCONNECT = {"type": "websocket.disconnect", "code": WS_POLICY_VIOLATION}
_HTTP_DISCONNECT = {"type": "http.disconnect"}
_FORBIDDEN = b'{"detail": "forbidden"}'


class _OpenSocket:
    """One registered websocket, or one HTTP request until its response is complete (``http``)."""
    __slots__ = ("check", "identity", "path", "send", "http", "task", "loop", "revoked", "cancelled",
                 "started", "done")

    def __init__(self, check, identity: str, path: str, send, http: bool = False) -> None:
        self.check, self.identity, self.path, self.send, self.http = check, identity, path, send, http
        self.task = asyncio.current_task()
        self.loop = asyncio.get_running_loop()
        self.revoked = False
        self.cancelled = False
        self.started = False  # HTTP: the response's start went out
        self.done = asyncio.Event()


class SocketWatcher:
    """Closes open websockets whose certificate stops passing ``Revocation.check`` (P40 (3)),
    and those of a Google session that ended (``sessions``: ``oidc.GoogleAuth``); cuts HTTP
    responses in flight for the same reasons.

    The watcher task starts with the first registered socket and ends when none is left, so
    it needs no lifespan; there is one per event loop (uvicorn runs one)."""

    INTERVAL = 0.5     # seconds between looks at the CRL's stat
    RECHECK = 60.0     # full re-check even without a change (a CRL, CA or leaf expiring)
    CLOSE_TIMEOUT = 1.0
    GRACE = 5.0        # then the app of a revoked socket is cancelled

    def __init__(self, revocation: Revocation, sessions=None) -> None:
        self._rev = revocation
        self._sessions = sessions  # has generation() and check(sid)
        self._open: set[_OpenSocket] = set()
        self._tasks: dict[asyncio.AbstractEventLoop, asyncio.Task] = {}  # one watcher per loop
        self._closers: set[asyncio.Task] = set()
        self._gen: tuple | None = None
        self._last_full = 0.0

    def __len__(self) -> int:
        return len(self._open)

    async def serve(self, app, scope, receive, send, leaf: str | None, identity: str,
                    sid: str | None = None) -> None:
        """Run ``app`` for one admitted websocket or HTTP request, registered until it ends (HTTP:
        until its response is complete) by its certificate leaf, or by its Google session id
        ``sid`` (then ``leaf`` is None)."""
        if sid is not None:
            sessions = self._sessions
            check = lambda: sessions.check(sid)  # noqa: E731
        elif leaf is not None:
            check = lambda: self._rev.check(leaf)  # noqa: E731
        else:
            raise ValueError("a connection is registered by a leaf or a session id")
        http = scope.get("type") == "http"
        s = _OpenSocket(check, identity, scope.get("path", ""), send, http)
        from uvicorn.protocols.utils import ClientDisconnected

        if http:
            async def guarded_receive():
                if s.revoked:
                    return dict(_HTTP_DISCONNECT)
                msg = await receive()
                return dict(_HTTP_DISCONNECT) if s.revoked else msg

            async def guarded_send(msg):
                if s.revoked:
                    raise ClientDisconnected()  # not one more byte of a cut response
                kind = msg.get("type")
                if kind == "http.response.start":
                    s.started = True
                await send(msg)
                if kind == "http.response.body" and not msg.get("more_body", False):
                    self._open.discard(s)  # complete: what runs after it (background tasks) is not cut
        else:
            async def guarded_receive():
                msg = await receive()
                return dict(_DISCONNECT) if s.revoked else msg

            async def guarded_send(msg):
                if s.revoked:
                    raise ClientDisconnected()  # an OSError: Starlette turns it into WebSocketDisconnect
                await send(msg)

        self._open.add(s)
        self._ensure_running()
        try:
            await app(scope, guarded_receive, guarded_send)
        except asyncio.CancelledError:
            if not s.cancelled or s.task is None or s.task.uncancel() > 0:
                raise  # not (only) ours: the server is shutting down
            s.cancelled = False
        finally:
            self._open.discard(s)
            s.done.set()
        if s.cancelled and s.task is not None and s.task.cancelling():
            s.task.uncancel()  # the app swallowed our cancel
        if http and s.revoked and not s.started:
            # Cut before its first byte (a stalled upstream): a plain 403 rather than the server's 500.
            # Started: returning leaves the response unfinished, and the server drops the connection.
            try:
                await send({"type": "http.response.start", "status": 403, "headers": [
                    (b"content-type", b"application/json"), (b"content-length", str(len(_FORBIDDEN)).encode())]})
                await send({"type": "http.response.body", "body": _FORBIDDEN})
            except OSError:
                pass  # the client is gone

    def _ensure_running(self) -> None:
        loop = asyncio.get_running_loop()
        t = self._tasks.get(loop)
        if t is None or t.done():
            self._tasks[loop] = loop.create_task(self._run(), name="panescope-revoke-watcher")

    async def _run(self) -> None:
        me = asyncio.current_task()
        loop = asyncio.get_running_loop()
        while True:
            await asyncio.sleep(self.INTERVAL)
            if self._tasks.get(loop) is not me:
                return
            if not any(s.loop is loop for s in self._open):
                del self._tasks[loop]
                return
            try:
                self.sweep()
            except Exception:  # noqa: BLE001 - the watcher must outlive one bad sweep
                log.exception("revocation: websocket sweep failed")

    def sweep(self, force: bool = False) -> int:
        """Close this loop's open sockets that no longer pass; how many were closed."""
        gen = (self._rev.generation(), self._sessions.generation() if self._sessions is not None else None)
        now = time.monotonic()
        if not force and gen == self._gen and now - self._last_full < self.RECHECK:
            return 0
        self._gen, self._last_full = gen, now
        loop = asyncio.get_running_loop()
        n = 0
        for s in list(self._open):
            if s.revoked or s.loop is not loop:
                continue
            why = s.check()
            if why is not None:
                self._revoke(s, why)
                n += 1
        return n

    def _revoke(self, s: _OpenSocket, why: str) -> None:
        s.revoked = True  # before anything awaits: no further frame reaches the app
        log.warning("revocation: %s %s of %s: %s", "cutting the response of" if s.http else "closing websocket",
                    s.path, s.identity, why)
        logging.getLogger("panescope.audit").info(
            "%s %s.revoked %s", s.identity, "http" if s.http else "ws",
            json.dumps({"path": s.path, "reason": why}, sort_keys=True))
        if s.http:  # no close handshake to wait for: end the task serving it now
            if s.task is not None and not s.done.is_set():
                s.cancelled = True
                s.task.cancel()
            return
        t = asyncio.get_running_loop().create_task(self._close(s))
        self._closers.add(t)
        t.add_done_callback(self._closers.discard)

    async def _close(self, s: _OpenSocket) -> None:
        grace = self.GRACE
        try:
            # uvicorn sends the close frame (or a 403 before accept), queues a disconnect for the
            # app's receive and drops the TCP connection after its close timeout.
            await asyncio.wait_for(s.send({"type": "websocket.close", "code": WS_POLICY_VIOLATION}),
                                   self.CLOSE_TIMEOUT)
        except asyncio.TimeoutError:
            grace = 0  # the peer stopped reading: end the app now so uvicorn drops the connection
        except Exception:  # noqa: BLE001 - already closed or client gone
            pass
        try:
            if grace:
                await asyncio.wait_for(s.done.wait(), grace)
            elif not s.done.is_set():
                raise asyncio.TimeoutError
        except asyncio.TimeoutError:
            if not s.done.is_set() and s.task is not None:
                log.warning("revocation: cancelling websocket %s of %s", s.path, s.identity)
                s.cancelled = True
                s.task.cancel()
