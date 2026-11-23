"""``GET /api/files/video`` and ``/video/stream``: videos the browser cannot play, streamed through ffmpeg
in the sandbox.

Most tests replace the sandbox with a fake that records the jobs, so they run everywhere. Tests marked
``sandbox`` run ffprobe and ffmpeg for real (``pytest -m sandbox``); they need bwrap and ffmpeg. Their
videos are invented and made by ffmpeg itself (the test's own tool, from its built-in test sources).
"""
import asyncio
import contextlib
import json
import logging
import os
import shutil
import socket
import subprocess
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from panescope import sandbox
from panescope.config import Settings
from panescope.files import video
from panescope.main import create_app
from panescope.routers import files as files_routes
from panescope.routers.files import SERVE_HEADERS, VIDEO_HEADERS
from tests.conftest import ORIGIN, SECRET

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "a@example.com"}  # a stream needs a named user
FF =video.FF("/usr/bin/ffmpeg", "/usr/bin/ffprobe")
PROBED = {"streams": [{"index": 0, "codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p",
                       "width": 320, "height": 240},
                      {"index": 1, "codec_type": "audio", "codec_name": "vorbis", "channels": 2}],
          "format": {"format_name": "matroska,webm", "duration": "20.003000"}}


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "root"
    r.mkdir()
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", str(r))
    monkeypatch.setattr(video, "work_dir", lambda: str(tmp_path / "videowork"))
    video._INFO.clear()
    return r


@pytest.fixture
def c(root):
    return TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN)))


class Fake:
    """Stands in for the sandbox's short runs: records each job; ffprobe answers ``info`` (exit
    ``code``) and, for a keyframe, ``key``."""

    def __init__(self, monkeypatch, info=PROBED, code=b"0\n", key="6.003000,K_\n", fail=None):
        self.jobs: list[sandbox.Job] = []
        self.info, self.code, self.key, self.fail = info, code, key, fail
        monkeypatch.setattr(sandbox, "tools", lambda: sandbox.Tools("/x/bwrap", "/x/prlimit", "/x/nice", "/x/systemd-run"))
        monkeypatch.setattr(video, "find_ffmpeg", lambda: FF)
        monkeypatch.setattr(sandbox, "run", self.run)

    def keys(self):
        return [j for j in self.jobs if j.argv[2] == video.KEY_SCRIPT]

    @contextlib.asynccontextmanager
    async def run(self, job, fd, work):
        self.jobs.append(job)
        os.fstat(fd)
        fail = self.fail(job) if callable(self.fail) else self.fail
        if fail:
            raise fail
        d = os.path.join(str(work), f"fake-{len(self.jobs)}")
        out = os.path.join(d, "out")
        os.makedirs(out, exist_ok=True)
        with open(os.path.join(out, "info.json"), "w") as f:
            f.write(self.info if isinstance(self.info, str) else json.dumps(self.info))
        with open(os.path.join(out, "key.txt"), "w") as f:
            f.write(self.key)
        with open(os.path.join(out, "code"), "wb") as f:
            f.write(self.code)
        yield sandbox.Run(dir=d, returncode=0, stderr="")
        shutil.rmtree(d)


def plan(c, path, headers=GOOD, **params):
    return c.get("/api/files/video", params={"path": path, **params}, headers=headers)


def has_video_headers(r):
    return all(r.headers.get(k) == v for k, v in VIDEO_HEADERS.items())


def audits(caplog, action):
    return [r.getMessage() for r in caplog.records if r.name == "panescope.audit" and f" {action} " in r.getMessage()]


# --- the fixed command lines --------------------------------------------------------------------------

def test_the_probe_runs_have_a_fixed_argv():
    assert video.info_job(FF).argv == ("/bin/sh", "-c", video.INFO_SCRIPT, FF.ffprobe)
    assert video.key_job(FF, 7.5).argv == ("/bin/sh", "-c", video.KEY_SCRIPT, FF.ffprobe, "7.500")
    for j in (video.info_job(FF), video.key_job(FF, 1.0)):
        assert j.input_name == "input" and j.limits == video.INFO_LIMITS and j.ro_binds == ()
    for script in (video.INFO_SCRIPT, video.KEY_SCRIPT):
        assert f"-format_whitelist {video.FORMATS} -protocol_whitelist file" in script
        assert "/in/input" in script


def test_a_copied_stream_has_a_fixed_argv():
    inf = video.parse_info(json.dumps(PROBED))
    p = video.plan(inf, frozenset({"h264", "aac"}))
    assert p == video.Plan("copy", "encode")
    job = video.stream_job(FF, inf, p, 6.003)
    assert job.argv == (
        FF.ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-nostats", "-hwaccel", "none", "-threads", "2",
        "-format_whitelist", "matroska,avi,mov", "-protocol_whitelist", "file", "-ss", "6.153", "-i", "/in/input",
        "-map", "0:0", "-map", "0:1", "-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-ac", "2",
        "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-frag_duration", "1000000", "-f", "mp4", "pipe:1")
    assert job.input_name == "input" and job.limits == video.STREAM_LIMITS


def test_an_encoded_stream_has_a_fixed_argv():
    inf = video.Info(12.0, video.Track(2, "mpeg4", "yuv420p", 640, 480), video.Track(0, "mp3"))
    p = video.plan(inf, frozenset({"h264", "aac", "mp3"}))
    assert p == video.Plan("encode", "copy")
    assert video.stream_job(FF, inf, p, 7.5).argv == (
        FF.ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-nostats", "-hwaccel", "none", "-threads", "2",
        "-format_whitelist", "matroska,avi,mov", "-protocol_whitelist", "file", "-ss", "7.500", "-i", "/in/input",
        "-map", "0:2", "-map", "0:0", "-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", "-profile:v", "high",
        "-vf", video.SCALE, "-filter_threads", "1", "-threads", "4", "-g", "50",
        "-c:a", "copy",
        "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-frag_duration", "1000000", "-f", "mp4", "pipe:1")
    # from the start: no seek at all
    assert "-ss" not in video.stream_job(FF, inf, p, 0.0).argv


def test_the_format_list_leaves_out_every_reader_of_other_files():
    allowed = set(video.FORMATS.split(","))
    assert allowed == {"matroska", "avi", "mov"}
    assert not allowed & {"hls", "applehttp", "concat", "image2", "image2pipe", "ffconcat", "dash", "tee",
                           "lavfi", "data", "subfile", "playlist", "m3u8"}


@pytest.mark.parametrize("name", ["--help.mkv", "-i.mkv", "-f lavfi x.avi", "a b;$(touch x).mkv", "-ss.mp4"])
def test_a_file_named_like_an_option_never_reaches_the_argv(c, root, monkeypatch, name):
    fake = Fake(monkeypatch)
    (root / "sub").mkdir()
    (root / "sub" / name).write_bytes(b"x")
    assert plan(c, f"sub/{name}", start="7").status_code == 200
    inf = video._INFO[next(iter(video._INFO))]
    jobs = [*fake.jobs, video.stream_job(FF, inf, video.plan(inf, frozenset()), 7.0)]
    for job in jobs:
        assert not any(name in a or "sub/" in a for a in job.argv)
        assert sandbox.build_argv(sandbox.Tools("/b", "/p", "/n", "/s"), job, 3, 4, 5, 6, 7)[-len(job.argv):] == list(job.argv)


# --- the plan route -------------------------------------------------------------------------------

def test_the_plan_copies_what_the_browser_plays(c, root, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    fake = Fake(monkeypatch)
    (root / "film.mkv").write_bytes(b"invented")
    r = plan(c, "film.mkv", can="h264,aac,opus")
    assert r.status_code == 200 and has_video_headers(r)
    assert r.json() == {"duration": 20.003, "start": 0.0,
                        "video": {"codec": "h264", "width": 320, "height": 240, "mode": "copy"},
                        "audio": {"codec": "vorbis", "mode": "encode"}}
    assert fake.keys() == []  # from the start: no keyframe to find
    r = plan(c, "film.mkv", can="h264,aac", start="7.5")
    assert r.json()["start"] == 6.003 and r.json()["video"]["mode"] == "copy"
    (key,) = fake.keys()
    assert key.argv[-1] == "7.500"
    assert len(fake.jobs) == 2  # the file's facts are remembered
    assert len(audits(caplog, "files.video")) == 1 and len(audits(caplog, "files.video.keyframe")) == 1
    # a browser without H.264: the video is encoded, from the time asked
    r = plan(c, "film.mkv", can="aac", start="7.5")
    assert r.json()["start"] == 7.5 and r.json()["video"]["mode"] == "encode" and len(fake.keys()) == 1


@pytest.mark.parametrize("key", ["", "N/A,K_\n", "8.003000,K_\n", "6.003000,__\n", "garbage", "6.0,K_;rm\n"])
def test_no_keyframe_at_or_before_means_encoded_from_the_time_asked(c, root, monkeypatch, key):
    Fake(monkeypatch, key=key)
    (root / "film.mkv").write_bytes(b"x")
    r = plan(c, "film.mkv", can="h264,aac", start="7.5")
    assert r.status_code == 200 and r.json()["start"] == 7.5 and r.json()["video"]["mode"] == "encode"


@pytest.mark.parametrize("start", ["abc", "-1", "1e3", " 1", "1 ", "+1", "0x10", "1.2345", "NaN", "inf", "1,5",
                                   "١", "99999999999", "01", "1.", ".5"])
def test_a_start_time_that_is_not_a_number_is_refused(c, root, monkeypatch, start):
    fake = Fake(monkeypatch)
    (root / "film.mkv").write_bytes(b"x")
    r = plan(c, "film.mkv", start=start)
    assert r.status_code == 422 and r.json()["why"] == "start" and has_video_headers(r)
    r = c.get("/api/files/video/stream", params={"path": "film.mkv", "id": "abcdefgh12", "start": start}, headers=GOOD)
    assert r.status_code == 422 and r.json()["why"] == "start" and has_video_headers(r)
    assert fake.jobs == []


def test_a_start_past_the_end_is_416(c, root, monkeypatch):
    Fake(monkeypatch)
    (root / "film.mkv").write_bytes(b"x")
    r = plan(c, "film.mkv", start="20.003")
    assert r.status_code == 416 and r.json()["why"] == "start" and r.json()["duration"] == 20.003


@pytest.mark.parametrize("can", ["h264;aac", "H264", "h264,,aac", "a" * 17, ",".join(["aac"] * 33), "h264 aac"])
def test_a_codec_list_that_is_not_plain_names_is_refused(c, root, monkeypatch, can):
    fake = Fake(monkeypatch)
    (root / "film.mkv").write_bytes(b"x")
    assert plan(c, "film.mkv", can=can).json()["why"] == "can" and fake.jobs == []


@pytest.mark.parametrize("sid", ["short", "a" * 65, "has space1", "dots.are.out", "", "ümlautümlaut"])
def test_a_stream_id_that_is_not_plain_is_refused(c, root, monkeypatch, sid):
    fake = Fake(monkeypatch)
    (root / "film.mkv").write_bytes(b"x")
    r = c.get("/api/files/video/stream", params={"path": "film.mkv", "id": sid}, headers=GOOD)
    assert r.status_code == 422 and fake.jobs == []


@pytest.mark.parametrize("name", ["notes.txt", "x.mkv.txt", "noext", "song.mp3", "list.m3u8", "x.ts"])
def test_other_kinds_are_refused(c, root, monkeypatch, name):
    fake = Fake(monkeypatch)
    (root / name).write_bytes(b"x")
    r = plan(c, name)
    assert r.status_code == 415 and r.json()["why"] == "kind" and has_video_headers(r)
    r = c.get("/api/files/video/stream", params={"path": name, "id": "abcdefgh12"}, headers=GOOD)
    assert r.status_code == 415 and fake.jobs == []


def test_confinement_is_the_download_routes(c, root, tmp_path, monkeypatch):
    fake = Fake(monkeypatch)
    out = tmp_path / "outside"
    out.mkdir()
    (out / "s.mkv").write_bytes(b"x")
    (root / "link.mkv").symlink_to(out / "s.mkv")
    os.mkfifo(root / "fifo.mkv")
    (root / "d.mkv").mkdir()
    for path, status in [("../outside/s.mkv", 422), ("/etc/passwd.mkv", 422), ("missing.mkv", 404),
                         ("fifo.mkv", 415), ("d.mkv", 422)]:
        for r in (plan(c, path), c.get("/api/files/video/stream", params={"path": path, "id": "abcdefgh12"}, headers=GOOD)):
            assert r.status_code == status, (path, r.status_code, r.text)
            assert has_video_headers(r)
    assert plan(c, "x.mkv", root="nope").status_code == 404
    assert plan(c, "x.mkv", headers={}).status_code in (401, 403)
    assert c.get("/api/files/video/stream", params={"path": "x.mkv", "id": "abcdefgh12"}).status_code in (401, 403)
    assert fake.jobs == []
    assert plan(c, "link.mkv").status_code == c.get("/api/files/download", params={"path": "link.mkv"}, headers=GOOD).status_code == 200


def test_cross_site_requests_are_refused(c, root, monkeypatch):
    fake = Fake(monkeypatch)
    (root / "a.mkv").write_bytes(b"x")
    for site in ("cross-site", "same-site", "anything"):
        h = {**GOOD, "Sec-Fetch-Site": site}
        assert plan(c, "a.mkv", headers=h).status_code == 403
        assert c.get("/api/files/video/stream", params={"path": "a.mkv", "id": "abcdefgh12"}, headers=h).status_code == 403
    assert fake.jobs == []
    assert plan(c, "a.mkv", headers={**GOOD, "Sec-Fetch-Site": "same-origin"}).status_code == 200


def test_missing_bwrap_or_ffmpeg_means_missing_and_nothing_runs(c, root, monkeypatch):
    fake = Fake(monkeypatch)
    (root / "a.mkv").write_bytes(b"x")
    monkeypatch.setattr(video, "find_ffmpeg", lambda: None)
    r = plan(c, "a.mkv")
    assert r.status_code == 503 and r.json()["why"] == "missing" and r.json()["missing"] == "ffmpeg"

    def gone():
        raise sandbox.Missing("bwrap (bubblewrap) not found")
    monkeypatch.setattr(sandbox, "tools", gone)
    monkeypatch.setattr(video, "find_ffmpeg", lambda: FF)
    r = plan(c, "a.mkv")
    assert r.status_code == 503 and r.json()["missing"] == "bwrap" and "bubblewrap" in r.json()["detail"]
    r = c.get("/api/files/video/stream", params={"path": "a.mkv", "id": "abcdefgh12"}, headers=GOOD)
    assert r.status_code == 503 and r.json()["missing"] == "bwrap"
    assert fake.jobs == []


@pytest.mark.parametrize("fail,why", [
    (sandbox.Failed("slow", "x"), "slow"), (sandbox.Failed("exit", "exited 1"), "broken"),
    (sandbox.Failed("memory", "x"), "broken"), (sandbox.Missing("the sandbox could not start (x)"), "missing"),
])
def test_failures_say_why(c, root, monkeypatch, fail, why):
    Fake(monkeypatch, fail=fail)
    (root / "a.mkv").write_bytes(b"x")
    r = plan(c, "a.mkv")
    assert r.json()["why"] == why and r.status_code in (422, 503) and has_video_headers(r)


@pytest.mark.parametrize("info", ["", "not json", "[]", '{"streams": []}', '{"streams": [{"codec_type": "subtitle", '
                                  '"index": 0, "codec_name": "ass"}]}', '{"streams": [{"codec_type": "video"}]}'])
def test_no_video_or_sound_is_broken(c, root, monkeypatch, info):
    Fake(monkeypatch, info=info)
    (root / "a.mkv").write_bytes(b"x")
    assert plan(c, "a.mkv").json()["why"] == "broken"


def test_a_failing_ffprobe_is_broken(c, root, monkeypatch):
    Fake(monkeypatch, code=b"1\n")
    (root / "a.mkv").write_bytes(b"x")
    assert plan(c, "a.mkv").json()["why"] == "broken"


def test_parse_info_takes_the_first_real_streams():
    doc = {"streams": [
        {"index": 0, "codec_type": "video", "codec_name": "mjpeg", "disposition": {"attached_pic": 1}},
        {"index": 1, "codec_type": "video", "codec_name": "hevc", "pix_fmt": "yuv420p10le", "width": 3840, "height": 2160},
        {"index": 2, "codec_type": "video", "codec_name": "h264"},
        {"index": 3, "codec_type": "audio", "codec_name": "aac"},
        {"index": "4", "codec_type": "audio", "codec_name": "mp3"},
        {"index": 5, "codec_type": "audio", "codec_name": "a b;c"}],
        "format": {"duration": "nan"}}
    inf = video.parse_info(json.dumps(doc))
    assert inf == video.Info(None, video.Track(1, "hevc", "yuv420p10le", 3840, 2160), video.Track(3, "aac"))
    doc["streams"] = doc["streams"][4:]  # an index that is not a number, a codec name that is not a name
    with pytest.raises(video.VideoError):
        video.parse_info(json.dumps(doc))
    # h264 copied only in a pixel format browsers decode
    h10 = video.Info(1.0, video.Track(0, "h264", "yuv420p10le"), None)
    assert video.plan(h10, frozenset({"h264"})).video == "encode"
    assert video.plan(video.Info(1.0, None, video.Track(0, "flac")), frozenset({"flac", "aac"})).audio == "encode"


def test_probe_needs_both_tools_under_usr(monkeypatch, tmp_path):
    monkeypatch.setattr(video, "find_ffmpeg", lambda: None)
    res = asyncio.run(video.probe())
    assert res["ok"] is False and "ffmpeg" in res["detail"]
    monkeypatch.undo()
    b = tmp_path / "bin"
    b.mkdir()
    for n in ("ffmpeg", "ffprobe"):
        (b / n).write_text("#!/bin/sh\n")
        (b / n).chmod(0o755)
    monkeypatch.setattr(video, "SYSTEM_PATH", str(b))
    assert video.find_ffmpeg() is None  # not under /usr: never taken


def test_probe_reports_lost_encoders_and_never_runs_ffmpeg_outside(monkeypatch):
    monkeypatch.setattr(video, "find_ffmpeg", lambda: video.FF("/usr/bin/true", "/usr/bin/true"))
    seen = []

    @contextlib.asynccontextmanager
    async def run(job, fd, work):
        seen.append(job)
        d = os.path.join(work, "fake")
        os.makedirs(os.path.join(d, "out"))
        with open(os.path.join(d, "out", "enc.txt"), "w") as f:
            f.write(" V..... libx265  x\n A..... libopus x\n")
        yield sandbox.Run(dir=d, returncode=0, stderr="")
    monkeypatch.setattr(sandbox, "run", run)
    monkeypatch.setattr(subprocess, "Popen", None)  # nothing runs outside the (fake) sandbox
    video._ENCODERS.clear()
    res = asyncio.run(video.probe())
    assert res["ok"] is False and "libx264 and aac" in res["detail"]
    assert seen[0].argv == ("/bin/sh", "-c", video.ENCODERS_SCRIPT, "/usr/bin/true")
    asyncio.run(video.probe())
    assert len(seen) == 1  # once per program
    video._ENCODERS.clear()

    def missing(*a, **k):
        raise sandbox.Missing("no bwrap")
    monkeypatch.setattr(sandbox, "run", missing)
    res = asyncio.run(video.probe())
    assert res["ok"] is True and "not checked" in res["note"]
    video._ENCODERS.clear()


# --- stream ids ---------------------------------------------------------------------------------------

def test_a_third_id_is_refused_while_a_new_start_on_a_running_id_replaces_it():
    async def go():
        s = video.Streams(2)
        a = await s.claim("aaaaaaaa")
        b = await s.claim("bbbbbbbb")
        with pytest.raises(video.Busy):
            await s.claim("cccccccc")

        async def owner(entry, sid):  # what a stream's answer does: end on stop, then release
            await entry.stop.wait()
            await asyncio.sleep(0.05)
            s.release(sid, entry)
        t = asyncio.ensure_future(owner(a, "aaaaaaaa"))
        a2 = await s.claim("aaaaaaaa")  # replaces: waits for the old one to end
        assert a.stop.is_set() and a.ended.is_set() and a2 is not a and len(s) == 2
        await t
        with pytest.raises(video.Busy):
            await s.claim("cccccccc")
        s.release("bbbbbbbb", b)
        assert (await s.claim("cccccccc")) is not None and len(s) == 2
        s.release("aaaaaaaa", a)  # a stale release never frees the newer run's slot
        assert len(s) == 2
    asyncio.run(go())


def test_a_start_replaced_while_it_waited_gives_up():
    async def go():
        s = video.Streams(2)
        a = await s.claim("aaaaaaaa")
        first = asyncio.ensure_future(s.claim("aaaaaaaa", wait=0.3))
        await asyncio.sleep(0.01)
        second = asyncio.ensure_future(s.claim("aaaaaaaa", wait=0.3))
        with pytest.raises(video.Replaced):
            await first
        b = await second
        assert a.stop.is_set() and len(s) == 1 and not b.stop.is_set()
    asyncio.run(go())


class FakeLive:
    def __init__(self, chunks=(b"\0\0\0\x18ftyp",), block=False):
        self.first = chunks[0]
        self.rest = list(chunks[1:])
        self.block = block
        self.closed = asyncio.Event()

    async def read(self):
        if self.rest:
            return self.rest.pop(0)
        if self.block:
            await asyncio.Event().wait()
        return b""

    async def close(self):
        self.closed.set()


class Req:
    def __init__(self, app_state=None, gone=False):
        self.headers = {}
        self.state = type("S", (), {})()
        self.state.identity = "a@example.com"  # what the gate sets for a signed-in user
        self.app = type("A", (), {"state": app_state or type("S", (), {})()})()
        self.gone = gone

    async def is_disconnected(self):
        return self.gone


def _route(monkeypatch, root, lives):
    """The stream route with ffprobe faked and each ffmpeg a :class:`FakeLive`."""
    Fake(monkeypatch)
    (root / "film.mkv").write_bytes(b"x")

    async def open_stream(fd, inf, p, start, stop, first_wait=60.0):
        live = FakeLive(block=True)
        lives.append(live)
        return live
    monkeypatch.setattr(video, "open_stream", open_stream)


async def _serve(resp, sent, disconnect: asyncio.Event | None = None, slow: asyncio.Event | None = None):
    """Run a stream's answer as the server would; ``slow``: sending blocks (the browser stopped reading)."""
    async def receive():
        await (disconnect or asyncio.Event()).wait()
        return {"type": "http.disconnect"}

    async def send(msg):
        if slow is not None and msg["type"] == "http.response.body":
            await slow.wait()
        sent.append(msg)
    await resp({"type": "http"}, receive, send)


def test_the_stream_route_limits_ids_and_replaces_a_running_one(root, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    lives = []
    _route(monkeypatch, root, lives)

    async def go():
        files_routes.paths._ROOT.set(None)
        state = type("S", (), {})()
        call = lambda sid, start="0": files_routes.video_stream(  # noqa: E731
            Req(state), path="film.mkv", id=sid, start=start, can="h264,aac")
        a = await call("aaaaaaaa")
        b = await call("bbbbbbbb")
        assert isinstance(a, files_routes._VideoStream) and isinstance(b, files_routes._VideoStream)
        assert {k.lower(): v for k, v in a.headers.items()}["cache-control"] == "no-store"
        assert "content-length" not in a.headers
        sent_a, sent_b = [], []
        ta = asyncio.ensure_future(_serve(a, sent_a))
        tb = asyncio.ensure_future(_serve(b, sent_b))
        await asyncio.sleep(0.05)
        c3 = await call("cccccccc")
        assert c3.status_code == 503 and json.loads(c3.body)["why"] == "busy" and len(lives) == 2
        a2 = await call("aaaaaaaa", "6.003")  # a new start on a running id: the old answer ends, its ffmpeg too
        await asyncio.wait_for(ta, 2)
        assert lives[0].closed.is_set() and isinstance(a2, files_routes._VideoStream) and len(lives) == 3
        assert sent_a[0]["type"] == "http.response.start" and sent_a[1]["body"] == b"\0\0\0\x18ftyp"
        assert not lives[1].closed.is_set()
        tb.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await tb
        assert lives[1].closed.is_set()  # a cancelled answer ends its ffmpeg as well
        assert (await call("cccccccc")).status_code == 200  # b's slot is free again
    asyncio.run(go())
    assert len(audits(caplog, "files.video.stream")) == 4


def test_a_closed_request_ends_its_ffmpeg(root, monkeypatch):
    lives = []
    _route(monkeypatch, root, lives)

    async def go():
        files_routes.paths._ROOT.set(None)
        state = type("S", (), {})()
        resp = await files_routes.video_stream(Req(state), path="film.mkv", id="aaaaaaaa", start="0", can="")
        gone, sent = asyncio.Event(), []
        t = asyncio.ensure_future(_serve(resp, sent, disconnect=gone))
        await asyncio.sleep(0.05)
        assert not lives[0].closed.is_set()
        gone.set()  # the tab closed
        await asyncio.wait_for(t, 2)
        assert lives[0].closed.is_set() and len(state.video_streams) == 0
    asyncio.run(go())


def test_a_stream_that_sends_nothing_for_a_while_is_ended(root, monkeypatch):
    lives = []
    _route(monkeypatch, root, lives)
    monkeypatch.setattr(video, "IDLE", 0.3)
    monkeypatch.setattr(files_routes, "IDLE_CHECK", 0.05)

    monkeypatch.setattr(files_routes, "END_WAIT", 0.5)
    quiet = files_routes._QuietDroppedStream()
    line = logging.LogRecord("uvicorn.error", logging.ERROR, "", 0, "ASGI callable returned without completing response.", None, None)
    other = logging.LogRecord("uvicorn.error", logging.ERROR, "", 0, "Exception in ASGI application\n", None, None)

    async def go():
        files_routes.paths._ROOT.set(None)
        state = type("S", (), {})()
        resp = await files_routes.video_stream(Req(state), path="film.mkv", id="aaaaaaaa", start="0", can="")
        sent = []
        t0 = time.monotonic()

        async def server_task():  # as uvicorn: the app, then its log line, in the request's own task
            await _serve(resp, sent, slow=asyncio.Event())  # the browser never reads
            assert quiet.filter(other)  # only that one line
            return files_routes._DROPPED_ON_PURPOSE.get(), quiet.filter(line)
        t = asyncio.ensure_future(server_task())
        while not lives[0].closed.is_set():
            await asyncio.sleep(0.01)
        # ffmpeg and the slot are freed at IDLE, before the answer gives up on its last chunk
        assert 0.25 < time.monotonic() - t0 < 1 and len(state.video_streams) == 0 and not t.done()
        assert await asyncio.wait_for(t, 3) == (True, False)  # dropped on purpose: the line is not logged
        assert time.monotonic() - t0 > 0.7
        assert not files_routes._DROPPED_ON_PURPOSE.get() and quiet.filter(line)  # any other request still logs it
    asyncio.run(go())


def test_the_same_id_of_another_user_is_its_own_stream(root, monkeypatch):
    lives = []
    _route(monkeypatch, root, lives)

    def req(state, who):
        r = Req(state)
        r.state.identity = who
        return r

    async def go():
        files_routes.paths._ROOT.set(None)
        state = type("S", (), {})()
        call = lambda who: files_routes.video_stream(  # noqa: E731
            req(state, who), path="film.mkv", id="aaaaaaaa", start="0", can="h264,aac")
        a = await call("a@example.com")
        sent_a = []
        ta = asyncio.ensure_future(_serve(a, sent_a))
        await asyncio.sleep(0.05)
        b = await call("b@example.com")  # another user who guessed the id: a slot of its own
        assert isinstance(b, files_routes._VideoStream) and len(state.video_streams) == 2
        await asyncio.sleep(0.05)
        assert not lives[0].closed.is_set() and not ta.done() and not a.done.stop.is_set()
        c = await call("c@example.com")  # a third user: busy, and still nothing of a's ended
        assert c.status_code == 503 and json.loads(c.body)["why"] == "busy" and not lives[0].closed.is_set()
        a2 = await call("a@example.com")  # the same user and id: replaces a's stream
        await asyncio.wait_for(ta, 2)
        assert lives[0].closed.is_set() and isinstance(a2, files_routes._VideoStream) and not lives[1].closed.is_set()
        assert sent_a[-1] == {"type": "http.response.body", "body": b"", "more_body": False}  # ended, not dropped
    asyncio.run(go())


def test_an_identity_that_names_nobody_gets_no_stream(root, monkeypatch):
    lives = []
    _route(monkeypatch, root, lives)

    async def go():
        files_routes.paths._ROOT.set(None)
        state = type("S", (), {})()
        for who in ("unknown", "cert:?", None, ""):
            r = Req(state)
            r.state.identity = who
            resp = await files_routes.video_stream(r, path="film.mkv", id="aaaaaaaa", start="0", can="h264,aac")
            assert resp.status_code == 403 and json.loads(resp.body)["why"] == "identity", who
        assert lives == [] and len(getattr(state, "video_streams", None) or ()) == 0
    asyncio.run(go())


def test_a_request_gone_before_the_first_bytes_ends_ffmpeg(root, monkeypatch):
    Fake(monkeypatch)
    (root / "film.mkv").write_bytes(b"x")
    monkeypatch.setattr(files_routes, "CONVERT_POLL", 0.05)
    cancelled = asyncio.Event()

    async def slow(*a, **k):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise
    monkeypatch.setattr(video, "open_stream", slow)

    async def go():
        files_routes.paths._ROOT.set(None)
        state = type("S", (), {})()
        r = await files_routes.video_stream(Req(state, gone=True), path="film.mkv", id="aaaaaaaa", start="0", can="")
        assert r.status_code == 499 and cancelled.is_set() and len(state.video_streams) == 0
    asyncio.run(go())


# --- the PDF routes are revalidated ------------------------------------------------------------------

def test_serve_headers_unchanged_for_the_other_routes():
    assert SERVE_HEADERS["Cache-Control"] == "private, max-age=60"
    assert VIDEO_HEADERS["Cache-Control"] == "no-store"


# --- real runs --------------------------------------------------------------------------------------

def _tools():
    ff = video.find_ffmpeg()
    if ff is None or shutil.which("bwrap") is None:
        pytest.skip("needs bwrap and ffmpeg")
    return ff


def make_video(path, vcodec: list[str], acodec: list[str], seconds=6, size="320x240", extra=()):
    """A short invented video from ffmpeg's own test sources (the test's tool, outside the product)."""
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=440", "-t", str(seconds), *vcodec, *acodec, *extra, str(path)],
                   check=True, timeout=120)


def _scopes() -> dict[str, list[int]]:
    """The user manager's transient scopes (where every sandbox runs) and the processes in each."""
    out: dict[str, list[int]] = {}
    try:
        with open("/proc/self/cgroup") as f:
            mine = next(ln[3:] for ln in f.read().splitlines() if ln.startswith("0::/"))
    except (OSError, StopIteration):
        return out
    parts = mine.strip("/").split("/")
    if "user@" not in mine:
        return out
    base = os.path.join(sandbox.CGROUP_ROOT, *parts[:next(i for i, p in enumerate(parts) if p.startswith("user@")) + 1])
    for dirpath, dirnames, _ in os.walk(base):
        for d in dirnames:
            if d.startswith("run-") and d.endswith(".scope"):
                with contextlib.suppress(OSError):
                    with open(os.path.join(dirpath, d, "cgroup.procs")) as f:
                        out[os.path.join(dirpath, d)] = [int(x) for x in f.read().split()]
    return out


_BEFORE = set(_scopes())


def ffmpeg_pids() -> list[int]:
    """ffmpeg and ffprobe processes in sandbox scopes made since this module was loaded (by name: a
    sandboxed process's command line cannot be read from outside)."""
    out = []
    for scope, pids in _scopes().items():
        if scope in _BEFORE:
            continue
        for pid in pids:
            with contextlib.suppress(OSError):
                with open(f"/proc/{pid}/status") as f:
                    if f.readline().split()[1:2] in (["ffmpeg"], ["ffprobe"]):
                        out.append(pid)
    return out


def scope_leftovers() -> list[int]:
    """Any process still in a scope made since this module was loaded."""
    return [p for s, pids in _scopes().items() if s not in _BEFORE for p in pids]


class Server:
    """The app under a real uvicorn on a free port, in a thread (a real client can go away)."""

    def __init__(self):
        import uvicorn
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        cfg = uvicorn.Config(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN)), host="127.0.0.1",
                             port=self.port, log_level="warning", lifespan="on")
        self.server = uvicorn.Server(cfg)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        for _ in range(200):
            if self.server.started:
                break
            time.sleep(0.02)

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def stop(self):
        self.server.should_exit = True
        self.thread.join(10)


@pytest.fixture
def server(root):
    s = Server()
    yield s
    s.stop()


def boxes(data: bytes) -> list[bytes]:
    out, i = [], 0
    while i + 8 <= len(data):
        n = int.from_bytes(data[i:i + 4], "big")
        out.append(data[i + 4:i + 8])
        if n < 8:
            break
        i += n
    return out


@pytest.mark.sandbox
def test_a_real_mkv_is_copied_from_its_keyframe_and_an_avi_encoded(root, server):
    _tools()
    make_video(root / "a.mkv", ["-c:v", "libx264", "-g", "50", "-pix_fmt", "yuv420p"], ["-c:a", "libvorbis"], seconds=12)
    make_video(root / "b.avi", ["-c:v", "mpeg4", "-g", "50"], ["-c:a", "libmp3lame"], seconds=12)
    with httpx.Client(headers=GOOD, timeout=60) as h:
        p = h.get(server.url("/api/files/video"), params={"path": "a.mkv", "start": "7.5", "can": "h264,aac"}).json()
        assert p["video"]["mode"] == "copy" and p["audio"]["mode"] == "encode" and 6.0 <= p["start"] < 6.1
        assert 11.9 < p["duration"] < 12.2
        r = h.get(server.url("/api/files/video/stream"), params={"path": "a.mkv", "id": "aaaaaaaa", "start": p["start"],
                                                                 "can": "h264,aac"})
        assert r.status_code == 200 and r.headers["content-type"] == "video/mp4" and has_video_headers(r)
        assert boxes(r.content)[:3] == [b"ftyp", b"moov", b"moof"]
        q = h.get(server.url("/api/files/video"), params={"path": "b.avi", "start": "7.5", "can": "h264,aac"}).json()
        assert q["video"]["mode"] == "encode" and q["start"] == 7.5
        r = h.get(server.url("/api/files/video/stream"), params={"path": "b.avi", "id": "bbbbbbbb", "start": "7.5",
                                                                 "can": "h264,aac"})
        assert r.status_code == 200 and b"avc1" in r.content[:4096] and b"mp4a" in r.content[:4096]
    assert sandbox.live_count() == 0 and scope_leftovers() == []


@pytest.mark.sandbox
def test_a_playlist_naming_another_file_is_refused_by_the_format_list(c, root, monkeypatch, tmp_path):
    ff = _tools()
    make_video(root / "real.mkv", ["-c:v", "libx264", "-pix_fmt", "yuv420p"], ["-c:a", "aac"], seconds=2)
    (root / "list.mkv").write_text("#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:10,\nreal.mkv\n"
                                   "#EXTINF:10,\n/usr/share/doc/ffmpeg/copyright\n#EXT-X-ENDLIST\n")
    (root / "cat.avi").write_text("ffconcat version 1.0\nfile real.mkv\n")
    for name in ("list.mkv", "cat.avi"):
        r = plan(c, name)
        assert r.status_code == 422 and r.json()["why"] == "broken", r.text
        # and ffmpeg itself, even when told the file is a real video, refuses it the same way
        fd = os.open(root / name, os.O_RDONLY)
        try:
            inf = video.Info(10.0, video.Track(0, "h264", "yuv420p"), None)
            with pytest.raises(video.VideoError) as e:
                asyncio.run(video.open_stream(fd, inf, video.Plan("encode", None), 0.0, asyncio.Event()))
            assert e.value.why == "broken"
        finally:
            os.close(fd)
    assert ff and sandbox.live_count() == 0 and scope_leftovers() == []


@pytest.mark.sandbox
def test_a_closed_tab_leaves_no_ffmpeg_running(root, server):
    _tools()
    make_video(root / "long.mkv", ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"], ["-c:a", "libvorbis"],
               seconds=60, size="1280x720")
    with httpx.Client(headers=GOOD, timeout=60) as h:
        for sid in ("aaaaaaaa", "bbbbbbbb"):
            with h.stream("GET", server.url("/api/files/video/stream"),
                          params={"path": "long.mkv", "id": sid, "start": "0", "can": ""}) as r:  # encoded: slow to finish
                assert r.status_code == 200
                next(r.iter_bytes())
                assert len(ffmpeg_pids()) >= 1  # running while the tab is open
            # the response is closed: the server sees the client go
    for _ in range(100):
        if not scope_leftovers() and sandbox.live_count() == 0:
            break
        time.sleep(0.1)
    assert scope_leftovers() == [] and sandbox.live_count() == 0


@pytest.mark.sandbox
def test_the_sandbox_caps_hold_for_ffmpeg(root, monkeypatch):
    """Memory, tasks and wall clock: past each, the stream ends and nothing is left."""
    _tools()
    make_video(root / "big.mkv", ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"], ["-c:a", "aac"],
               seconds=12, size="1920x1080")
    inf = video.Info(12.0, video.Track(0, "h264", "yuv420p", 1920, 1080), video.Track(1, "aac"))

    async def drain(limits) -> Exception | None:
        monkeypatch.setattr(video, "STREAM_LIMITS", limits)
        fd = os.open(root / "big.mkv", os.O_RDONLY)
        try:
            live = await video.open_stream(fd, inf, video.Plan("encode", "encode"), 0.0, asyncio.Event())
        except video.VideoError as e:
            return e
        finally:
            os.close(fd)
        try:
            while await live.read():
                await asyncio.sleep(0.2)  # a slow reader: ffmpeg waits on the pipe
            try:
                await live.run.result()
            except (sandbox.Failed, sandbox.Missing) as e:
                return e
            return None
        finally:
            await live.close()

    real = video.STREAM_LIMITS
    base = dict(memory=4 << 30, file_size=16 << 20, disk=64 << 20, entries=100)
    e = asyncio.run(drain(sandbox.Limits(wall=60, cpu=60, total_memory=48 << 20, tasks=64, **base)))
    # ended by the cap: before its first bytes ("memory" or "broken"), or mid-stream by the kernel's
    # kill (SIGKILL, exit 137) where the scope's memory events were not read in time
    assert e is not None and (getattr(e, "why", None) in ("memory", "broken") or "137" in str(e)), e
    e = asyncio.run(drain(sandbox.Limits(wall=60, cpu=60, total_memory=1536 << 20, tasks=4, **base)))
    assert e is not None, "ffmpeg ran with 4 tasks"
    e = asyncio.run(drain(sandbox.Limits(wall=60, cpu=1, total_memory=1536 << 20, tasks=64, **base)))
    assert e is not None, "ffmpeg ran past 1 s of CPU time"
    e = asyncio.run(drain(sandbox.Limits(wall=2.0, cpu=60, total_memory=1536 << 20, tasks=64, **base)))
    assert isinstance(e, sandbox.Failed) and e.why == "slow", e
    # and with the real limits it runs to its end
    assert asyncio.run(drain(real)) is None
    assert sandbox.live_count() == 0 and scope_leftovers() == []
