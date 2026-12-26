"""One phone push through an ntfy server: the fixed text ``TEXT`` and a link, nothing else.

``send`` blocks and is bounded (``DEADLINE``, beside what the resolver takes): the caller runs it in a thread.
It raises ``NotSent``, whose text is safe to log: it names the kind of failure, never the topic, the address
or a word of the server's. The topic is the secret (who has it reads the pushes and can send some): it is
read from its file at every push, a regular file only this user can read, and is kept nowhere.

The server's addresses are tried one after the other while none has taken the request: one that accepts a
connection and then stalls costs ``EACH`` seconds, not the push. Once a request went out whole, no other
address gets it in the same call, so one call never makes two pushes. When it went out whole and nothing says
that it was refused (no answer in time, none that is HTTP, or a status of ``MAYBE``), ``NotSent.unsure`` is
true: the phone may have the push. A redirect is a failure: the request never goes to another host. Proxy
settings of the environment are not used.
"""
from __future__ import annotations

import http.client
import os
import re
import socket
import ssl
import stat
import time
from urllib.parse import urlsplit

TEXT = "A machine needs a look"
DEADLINE = 12.0
EACH = 3.0                # for one address to connect, and again for its TLS handshake
MAYBE = frozenset({500, 504})    # may come after the push was made: a server that could not store it, a proxy that gave up
_TOPIC = re.compile(r"[A-Za-z0-9_-]{1,64}")
_STATUS = re.compile(rb"HTTP/1\.[01] ([0-9]{3})[ \r]")


class NotSent(Exception):
    """No push was made as far as we know (``unsure``: it may have been); the text holds nothing secret."""

    def __init__(self, why: str, unsure: bool = False) -> None:
        super().__init__(why)
        self.unsure = unsure


def read_topic(path: str) -> str:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)    # a FIFO would block
    except OSError as e:
        raise NotSent(f"the topic file cannot be opened ({e.strerror}; symlinks are refused)") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise NotSent("the topic file must be a regular file of this user with mode 0600 or 0400")
        topic = os.read(fd, 200).decode("ascii", "replace").strip()
    finally:
        os.close(fd)
    if not _TOPIC.fullmatch(topic):
        raise NotSent("the topic file does not hold one ntfy topic (1 to 64 letters, digits, '-' or '_')")
    return topic


def _addresses(host: str, port: int) -> list[tuple]:
    """The server's addresses in the resolver's order, each once."""
    return list(dict.fromkeys(a[4][:2] for a in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)))


def _open(addr: tuple, host: str, tls: ssl.SSLContext | None, end: float) -> socket.socket:
    sock = socket.create_connection(addr, min(EACH, max(0.1, end - time.monotonic())))
    if tls is None:
        return sock
    try:
        return tls.wrap_socket(sock, server_hostname=host)       # the timeout bounds the whole handshake
    except BaseException:
        sock.close()
        raise


def _status(sock: socket.socket, end: float) -> int:
    """The status of the answer, whatever the server does until ``end``; the rest of it is not read."""
    got = b""
    while b"\r\n" not in got and len(got) < 1024:
        left = end - time.monotonic()
        if left <= 0:
            raise TimeoutError
        sock.settimeout(left)
        part = sock.recv(256)
        if not part:
            break
        got += part
    m = _STATUS.match(got)
    if m is None:
        raise NotSent("the server gave no HTTP answer")
    return int(m.group(1))


def _send(server: str, topic_file: str, link: str | None, turn: int) -> None:
    topic = read_topic(topic_file)
    u, end = urlsplit(server), time.monotonic() + DEADLINE
    tls = ssl.create_default_context() if u.scheme == "https" else None
    port = u.port or (443 if tls else 80)
    addrs = _addresses(u.hostname, port)
    first = turn % len(addrs) if addrs else 0           # another try starts at another address
    why: Exception = OSError()
    for addr in addrs[first:] + addrs[:first]:
        if time.monotonic() >= end:
            break
        try:
            sock = _open(addr, u.hostname, tls, end)
        except OSError as e:
            why = e
            continue
        conn = http.client.HTTPSConnection(u.hostname, port, context=tls) if tls \
            else http.client.HTTPConnection(u.hostname, port)
        conn.sock = sock                                # connected: http.client dials nothing itself
        try:
            conn.request("POST", f"/{topic}", TEXT.encode(), {
                "Content-Type": "text/plain; charset=utf-8", "User-Agent": "panescope", "Connection": "close",
                **({"Click": link} if link else {})})
            try:
                status = _status(sock, end)
            except NotSent as e:
                raise NotSent(str(e), unsure=True) from None
            except OSError as e:
                raise NotSent(type(e).__name__, unsure=True) from None
        finally:
            conn.close()
        if not 200 <= status < 300:
            raise NotSent(f"HTTP {status}", unsure=status in MAYBE)
        return
    raise why


def send(server: str, topic_file: str, link: str | None, turn: int = 0) -> None:
    """Push ``TEXT`` with ``link`` behind it, or ``NotSent``; ``turn`` counts the tries."""
    try:
        _send(server, topic_file, link, turn)
    except NotSent:
        raise
    except Exception as e:  # noqa: BLE001 - its text may hold the address with the topic
        raise NotSent(type(e).__name__) from None
