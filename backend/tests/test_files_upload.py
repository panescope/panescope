"""D54 uploads at the ASGI level: streamed (memory stays flat), capped (Content-Length and
chunked), cleanup on disconnect / cancellation.

The TestClient reads a request body fully before handing it to the app, so these tests
drive the ASGI app directly with a ``receive`` that produces the body chunk by chunk.
"""
import asyncio
import os
import tracemalloc

import pytest

from panescope.config import Settings
from panescope.files.ops import version_of
from panescope.main import create_app
from tests.conftest import ORIGIN, SECRET

MIB = 1 << 20
CHUNK = 64 * 1024


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "root"
    r.mkdir()
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", str(r))
    monkeypatch.delenv("PANESCOPE_UPLOAD_MAX", raising=False)
    return r


@pytest.fixture
def app(root):
    return create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))


def temps(d):
    return [n for n in os.listdir(d) if ".panescope-" in n]


class Driver:
    """Feeds ``total`` bytes in ``CHUNK`` pieces; optionally disconnects/raises after ``stop_after`` chunks."""

    def __init__(self, total: int, *, length: bool = True, stop_after: int | None = None, how: str = "disconnect",
                 qs: bytes = b"dir=&name=big.bin", ctype: bytes = b"application/octet-stream",
                 declared: int | None = None):
        self.total, self.length, self.stop_after, self.how = total, length, stop_after, how
        self.qs, self.ctype, self.declared = qs, ctype, declared
        self.sent = 0
        self.chunks = 0
        self.status = None
        self.body = b""

    def scope(self):
        headers = [(b"x-panescope-secret", SECRET.encode()), (b"origin", ORIGIN.encode()),
                   (b"content-type", self.ctype), (b"x-auth-email", b"op@example.test")]
        if self.length:
            headers.append((b"content-length", str(self.declared if self.declared is not None else self.total).encode()))
        else:
            headers.append((b"transfer-encoding", b"chunked"))
        return {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
                "scheme": "http", "path": "/api/files/upload", "raw_path": b"/api/files/upload",
                "query_string": self.qs, "root_path": "", "headers": headers,
                "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8765)}

    async def receive(self):
        if self.stop_after is not None and self.chunks >= self.stop_after:
            if self.how == "cancel":
                raise asyncio.CancelledError()
            return {"type": "http.disconnect"}
        if self.sent >= self.total:
            await asyncio.sleep(3600)  # the app should not ask again once the body is complete
        n = min(CHUNK, self.total - self.sent)
        self.sent += n
        self.chunks += 1
        return {"type": "http.request", "body": b"\x5a" * n, "more_body": self.sent < self.total}

    async def send(self, msg):
        if msg["type"] == "http.response.start":
            self.status = msg["status"]
        elif msg["type"] == "http.response.body":
            self.body += msg.get("body", b"")

    def run(self, app):
        asyncio.run(app(self.scope(), self.receive, self.send))
        return self


def test_upload_50mib_streamed_memory_flat(app, root):
    total = 50 * MIB
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        d = Driver(total).run(app)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert d.status == 201, d.body
    assert (root / "big.bin").stat().st_size == total
    # The handler holds at most ~1 MiB (its write buffer) plus one chunk: far from 50 MiB.
    assert peak < 8 * MIB, f"peak {peak / MIB:.1f} MiB"
    assert temps(root) == []
    print(f"upload 50 MiB: tracemalloc peak {peak / MIB:.2f} MiB")


def test_upload_version_matches_content(app, root):
    d = Driver(3 * CHUNK + 5).run(app)
    assert d.status == 201
    import json
    assert json.loads(d.body)["version"] == version_of((root / "big.bin").read_bytes())


def test_cap_by_content_length_before_reading(app, root, monkeypatch):
    monkeypatch.setenv("PANESCOPE_UPLOAD_MAX", str(100_000))
    d = Driver(100_001).run(app)
    assert d.status == 413 and d.chunks == 0  # refused before a byte was read
    assert os.listdir(root) == []
    assert Driver(100_000).run(app).status == 201


def test_cap_mid_stream_chunked(app, root, monkeypatch):
    monkeypatch.setenv("PANESCOPE_UPLOAD_MAX", str(300_000))
    d = Driver(2 * MIB, length=False).run(app)
    assert d.status == 413
    assert d.chunks <= 300_000 // CHUNK + 1  # stopped reading at the cap
    assert os.listdir(root) == []


def test_cap_mid_stream_lying_content_length(app, root, monkeypatch):
    monkeypatch.setenv("PANESCOPE_UPLOAD_MAX", str(300_000))
    d = Driver(2 * MIB, declared=1000).run(app)
    assert d.status == 413 and os.listdir(root) == []


def test_disconnect_removes_temp(app, root):
    d = Driver(10 * MIB, stop_after=40).run(app)  # ~2.5 MiB written, then the client goes away
    assert d.chunks == 40
    assert os.listdir(root) == []


def test_cancellation_removes_temp(app, root):
    with pytest.raises(asyncio.CancelledError):
        Driver(10 * MIB, stop_after=40, how="cancel").run(app)
    assert os.listdir(root) == []
