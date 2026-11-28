"""Videos the browser cannot play, streamed through ``ffmpeg`` in the sandbox (``panescope/sandbox.py``).

No browser plays an ``.mkv`` or ``.avi`` file, nor some codecs inside the formats it does read. For
those, ``GET /api/files/video`` reads the file's length and codecs with ``ffprobe`` and says how a
stream from a given time will be made, and ``GET /api/files/video/stream`` runs ``ffmpeg`` from that
time and sends fragmented MP4 as it is made. A stream is copied when both the browser (the codecs
the page names from ``canPlayType``) and MP4 take the codec, else encoded to H.264 and AAC on the CPU
(no hardware acceleration, so no GPU is ever touched), at most 1920 × 1080.

Both programs run only inside the sandbox (no network, the one file as ``/in/input``, caps on memory,
processes, CPU time and the files it may write), never outside it; without the sandbox or ``ffmpeg``
the routes say "missing" and nothing runs. Both read the file only through the demuxers named in
``FORMATS``: playlists, concatenation lists and image sequences, which open other files, are refused
before anything is read.

Each player names its stream with an id. At most ``STREAMS`` ids run at once; a new start on a
running id of the same signed-in user replaces that id's ``ffmpeg``, so dragging the seek bar never
runs into the limit. A
stream has no total time limit: it is ended when it has sent nothing for ``IDLE`` seconds (a paused
tab frees its slot, and the page asks again on play), when its request goes away, or at service stop.

A copied stream starts at a keyframe: the plan for a start time names the keyframe at or before it
(``ffprobe``), and that is where the stream really starts. An encoded stream starts at the time asked.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import math
import os
import re
import shutil
from collections import OrderedDict
from collections.abc import Callable, Hashable
from dataclasses import dataclass

from .. import config, sandbox

# The demuxers ffmpeg and ffprobe may use (each name covers its family: "mov" is mov, mp4, m4a, 3gp…,
# "matroska" is matroska and webm). None of them opens another file.
FORMATS = "matroska,avi,mov"
EXTS = frozenset({".mkv", ".avi", ".mp4", ".m4v", ".webm", ".mov"})
# Codecs MP4 carries that a browser may play as they are; the page says which its browser plays.
COPY_VIDEO = frozenset({"h264", "hevc", "vp9", "av1"})
COPY_AUDIO = frozenset({"aac", "mp3", "opus"})
CAN_TOKENS = COPY_VIDEO | COPY_AUDIO
# h264 copied only in the pixel formats browsers decode.
H264_PIX = frozenset({"yuv420p", "yuvj420p"})
STREAMS = 2
IDLE = 60.0                     # seconds a stream may send nothing before it is ended
FIRST_BYTES = 60.0              # seconds to wait for a stream's first bytes
# A copied stream asks ffmpeg for its keyframe plus this much: ffmpeg seeks to the keyframe at or
# before (the time asked, less 3/23 s when the video has B-frames), so this lands on the keyframe.
COPY_NUDGE = 0.15
START_MAX = 10_000_000.0        # seconds
INFO_MAX = 1024 * 1024          # bytes of ffprobe's answer
INFO_KEEP = 256
SYSTEM_PATH = "/usr/local/bin:/usr/bin:/bin"
INPUT_NAME = "input"
# ffprobe: a few seconds; a stream: no total limit in practice (12 h of wall clock, 8 h of CPU time
# per process), ended by the idle rule long before. The whole sandbox: 1.5 GiB and 64 tasks.
INFO_LIMITS = sandbox.Limits(wall=15.0, cpu=20, memory=2 << 30, file_size=16 << 20, disk=64 << 20, entries=100,
                             total_memory=512 << 20, tasks=32)
STREAM_LIMITS = sandbox.Limits(wall=12 * 3600.0, cpu=8 * 3600, memory=4 << 30, file_size=16 << 20,
                               disk=64 << 20, entries=100, total_memory=1536 << 20, tasks=64)
PROBE_SLOTS, PROBE_QUEUE = 2, 8
# ffprobe writes to standard output, which the sandbox does not keep: fixed shell lines put its answer
# and its exit code in /out. Nothing in them comes from the user; $1 is a checked number.
INFO_SCRIPT = ('"$0" -v error -hide_banner -format_whitelist ' + FORMATS + ' -protocol_whitelist file '
               '-show_entries format=duration,format_name:stream=index,codec_type,codec_name,pix_fmt,width,height,'
               'channels:stream_disposition=attached_pic -of json /in/input >/out/info.json 2>/dev/null; '
               'echo $? >/out/code')
KEY_SCRIPT = ('"$0" -v error -hide_banner -format_whitelist ' + FORMATS + ' -protocol_whitelist file '
              '-read_intervals "$1%+#1" -select_streams v:0 -show_entries packet=pts_time,flags -of csv=p=0 '
              '/in/input >/out/key.txt 2>/dev/null; echo $? >/out/code')
ENCODERS_SCRIPT = '"$0" -hide_banner -encoders >/out/enc.txt 2>/dev/null; echo $? >/out/code'


class VideoError(Exception):
    """Why a video gives nothing: ``status`` for the route, ``why`` for the page."""

    def __init__(self, status: int, why: str, detail: str, **extra) -> None:
        super().__init__(detail)
        self.status, self.why, self.detail, self.extra = status, why, detail, extra


@dataclass(frozen=True)
class FF:
    ffmpeg: str
    ffprobe: str


def find_ffmpeg() -> FF | None:
    """``ffmpeg`` and ``ffprobe`` in the system's folders, by real path under ``/usr``."""
    found = {}
    for name in ("ffmpeg", "ffprobe"):
        p = shutil.which(name, path=SYSTEM_PATH)
        if not p:
            return None
        real = os.path.realpath(p)
        if not real.startswith("/usr/"):
            return None
        found[name] = real
    return FF(**found)


def target(name: str) -> None:
    if os.path.splitext(name)[1].lower() not in EXTS:
        raise VideoError(415, "kind", "not a video file (.mkv, .avi, .mp4, .m4v, .webm or .mov)")


def start_time(text: str | None) -> float:
    """A start time as the request writes it: seconds, plain digits with up to three decimals."""
    if text is None or text == "":
        return 0.0
    if not re.fullmatch(r"(0|[1-9][0-9]{0,7})(\.[0-9]{1,3})?", text) or float(text) > START_MAX:
        raise VideoError(422, "start", "start must be a number of seconds")
    return float(text)


def stream_id(text: str | None) -> str:
    if text is None or not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", text):
        raise VideoError(422, "id", "id must be 8 to 64 letters, digits, - or _")
    return text


def can_play(text: str | None) -> frozenset[str]:
    """The codecs the page's browser plays, from ``can`` (comma separated; names it does not know
    are ignored, anything that is not a plain name is refused)."""
    if not text:
        return frozenset()
    parts = text.split(",")
    if len(parts) > 32 or any(not re.fullmatch(r"[a-z0-9]{1,16}", p) for p in parts):
        raise VideoError(422, "can", "can must name codecs, comma separated")
    return frozenset(parts) & CAN_TOKENS


# --- what ffprobe says ----------------------------------------------------------------------------

@dataclass(frozen=True)
class Track:
    index: int
    codec: str
    pix_fmt: str = ""
    width: int = 0
    height: int = 0


@dataclass(frozen=True)
class Info:
    duration: float | None
    video: Track | None
    audio: Track | None


def _int(v, lo: int, hi: int) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi else None


def _name(v) -> str:
    return v if isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_]{1,32}", v) else ""


def parse_info(text: str) -> Info:
    """The length and the first video and audio streams (a cover picture is not a video) from
    ``ffprobe``'s JSON. :class:`VideoError` ``broken`` when it names neither."""
    try:
        doc = json.loads(text)
    except ValueError:
        raise VideoError(422, "broken", "ffprobe's answer about this file could not be read") from None
    if not isinstance(doc, dict):
        raise VideoError(422, "broken", "ffprobe's answer about this file could not be read")
    fmt = doc.get("format") if isinstance(doc.get("format"), dict) else {}
    duration = None
    try:
        d = float(fmt.get("duration", ""))
        if math.isfinite(d) and 0 < d <= START_MAX:
            duration = round(d, 3)
    except (TypeError, ValueError):
        pass
    video = audio = None
    streams = doc.get("streams") if isinstance(doc.get("streams"), list) else []
    for s in streams[:1000]:
        if not isinstance(s, dict):
            continue
        idx, codec = _int(s.get("index"), 0, 65535), _name(s.get("codec_name"))
        if idx is None or not codec:
            continue
        disp = s.get("disposition") if isinstance(s.get("disposition"), dict) else {}
        if s.get("codec_type") == "video" and video is None and disp.get("attached_pic") != 1:
            video = Track(idx, codec, _name(s.get("pix_fmt")), _int(s.get("width"), 0, 1 << 16) or 0,
                          _int(s.get("height"), 0, 1 << 16) or 0)
        elif s.get("codec_type") == "audio" and audio is None:
            audio = Track(idx, codec)
    if video is None and audio is None:
        raise VideoError(422, "broken", "ffmpeg found no video or sound in this file")
    return Info(duration, video, audio)


@dataclass(frozen=True)
class Plan:
    video: str | None  # "copy" or "encode"; None without a video stream
    audio: str | None


def plan(info: Info, can: frozenset[str]) -> Plan:
    """Copy a stream only when the browser plays its codec and MP4 carries it; else encode."""
    v = a = None
    if info.video is not None:
        c = info.video.codec
        ok = c in can and c in COPY_VIDEO and (c != "h264" or info.video.pix_fmt in H264_PIX)
        v = "copy" if ok else "encode"
    if info.audio is not None:
        a = "copy" if info.audio.codec in can and info.audio.codec in COPY_AUDIO else "encode"
    return Plan(v, a)


def parse_key(text: str, start: float) -> float | None:
    """The keyframe ffprobe found for ``start`` (its first packet after the seek), when it is a
    keyframe at or before ``start``; ``None`` otherwise (the stream is then encoded from ``start``)."""
    line = text.strip().splitlines()[0] if text.strip() else ""
    m = re.fullmatch(r"(-?[0-9]{1,9}(?:\.[0-9]{1,9})?),K[_A-Z]{0,3}", line.strip())
    if not m:
        return None
    k = float(m.group(1))
    return round(max(k, 0.0), 3) if k <= start + 0.001 else None


# --- the jobs -------------------------------------------------------------------------------------

def info_job(ff: FF) -> sandbox.Job:
    return sandbox.Job(argv=("/bin/sh", "-c", INFO_SCRIPT, ff.ffprobe), input_name=INPUT_NAME, limits=INFO_LIMITS)


def key_job(ff: FF, start: float) -> sandbox.Job:
    return sandbox.Job(argv=("/bin/sh", "-c", KEY_SCRIPT, ff.ffprobe, f"{start:.3f}"), input_name=INPUT_NAME,
                       limits=INFO_LIMITS)


def encoders_job(ff: FF) -> sandbox.Job:
    return sandbox.Job(argv=("/bin/sh", "-c", ENCODERS_SCRIPT, ff.ffmpeg), input_name=INPUT_NAME,
                       limits=INFO_LIMITS)


SCALE = "scale=w='min(1920,iw)':h='min(1080,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2"


def stream_args(info: Info, p: Plan, seek: float) -> tuple[str, ...]:
    """ffmpeg's arguments after the program: fixed values, stream numbers from ffprobe and the seek
    time (a number); the input is always ``/in/input``, the output always standard output."""
    args = ["-nostdin", "-hide_banner", "-v", "error", "-nostats", "-hwaccel", "none", "-threads", "2",
            "-format_whitelist", FORMATS, "-protocol_whitelist", "file"]
    if seek > 0:
        args += ["-ss", f"{seek:.3f}"]
    args += ["-i", f"/in/{INPUT_NAME}"]
    if info.video is not None:
        args += ["-map", f"0:{info.video.index}"]
    if info.audio is not None:
        args += ["-map", f"0:{info.audio.index}"]
    args += ["-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1"]
    if p.video == "copy":
        args += ["-c:v", "copy"]
        if info.video is not None and info.video.codec == "hevc":
            args += ["-tag:v", "hvc1"]
    elif p.video == "encode":
        args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", "-profile:v", "high",
                 "-vf", SCALE, "-filter_threads", "1", "-threads", "4",
                 "-g", "50"]  # a keyframe at least every 50 frames: fragments start often
    if p.audio == "copy":
        args += ["-c:a", "copy"]
    elif p.audio == "encode":
        args += ["-c:a", "aac", "-b:a", "160k", "-ac", "2"]
    args += ["-movflags", "frag_keyframe+empty_moov+default_base_moof", "-frag_duration", "1000000",
             "-f", "mp4", "pipe:1"]
    return tuple(args)


def stream_job(ff: FF, info: Info, p: Plan, start: float) -> sandbox.Job:
    """A copied stream seeks a little past its keyframe (``COPY_NUDGE``) so ffmpeg lands on it."""
    seek = start + COPY_NUDGE if start > 0 and p.video == "copy" else start
    return sandbox.Job(argv=(ff.ffmpeg, *stream_args(info, p, seek)), input_name=INPUT_NAME, limits=STREAM_LIMITS)


# --- the service's folder and what it remembers ------------------------------------------------------

def work_dir() -> str:
    return os.fspath(config.state_dir() / "video")


def reset() -> None:
    """Service start: empty the folder (leftovers of killed runs)."""
    d = work_dir()
    if os.path.lexists(d):
        if os.path.islink(d) or not os.path.isdir(d):
            os.unlink(d)
        else:
            for name in os.listdir(d):
                p = os.path.join(d, name)
                if os.path.isdir(p) and not os.path.islink(p):
                    sandbox._remove_tree(p)
                else:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(p)
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    _INFO.clear()


def file_key(root: str, rel: str, st: os.stat_result) -> str:
    raw = "\0".join([root, rel, str(st.st_dev), str(st.st_ino), str(st.st_size), str(st.st_mtime_ns), "video"])
    return hashlib.sha256(raw.encode("utf-8", "surrogateescape")).hexdigest()


_INFO: OrderedDict[str, Info] = OrderedDict()


def _remember(key: str, info: Info) -> None:
    _INFO[key] = info
    _INFO.move_to_end(key)
    while len(_INFO) > INFO_KEEP:
        _INFO.popitem(last=False)


# --- running ffprobe ------------------------------------------------------------------------------

def _ff() -> FF:
    try:
        sandbox.tools()
    except sandbox.Missing as e:
        raise VideoError(503, "missing", str(e), missing="bwrap") from None
    ff = find_ffmpeg()
    if ff is None:
        raise VideoError(503, "missing", "ffmpeg and ffprobe not found", missing="ffmpeg")
    return ff


async def _sandboxed(slots: sandbox.Slots, job: sandbox.Job, fd: int, read: Callable[[sandbox.Run], object],
                     on_start: Callable[[], None]):
    try:
        async with slots.take():
            on_start()
            async with sandbox.run(job, fd, work_dir()) as run:
                return await asyncio.to_thread(read, run)
    except sandbox.Busy:
        raise VideoError(503, "busy", "the server is reading other videos; try again shortly") from None
    except sandbox.Missing as e:
        raise VideoError(503, "missing", str(e), missing="bwrap") from None
    except sandbox.Failed as e:
        if e.why == "slow":
            raise VideoError(422, "slow", f"ffprobe took longer than {job.limits.wall:g} s") from None
        raise VideoError(422, "broken", f"ffmpeg could not read this file ({e.why})") from None


def _code(run: sandbox.Run) -> bytes:
    return run.read_output("code", 16).strip()


def _read_info(run: sandbox.Run) -> Info:
    if _code(run) != b"0":
        raise VideoError(422, "broken", "ffmpeg could not read this file (or it is a kind it does not open here)")
    try:
        text = run.read_output("info.json", INFO_MAX).decode("utf-8", "replace")
    except sandbox.Failed:
        raise VideoError(422, "broken", "ffprobe's answer about this file was too large") from None
    return parse_info(text)


async def info(fd: int, key: str, slots: sandbox.Slots, on_start: Callable[[], None]) -> Info:
    if (hit := _INFO.get(key)) is not None:
        _INFO.move_to_end(key)
        return hit
    ff = _ff()
    res = await _sandboxed(slots, info_job(ff), fd, _read_info, on_start)
    _remember(key, res)  # type: ignore[arg-type]
    return res  # type: ignore[return-value]


async def keyframe(fd: int, start: float, slots: sandbox.Slots, on_start: Callable[[], None]) -> float | None:
    """The keyframe at or before ``start`` (seconds), or ``None`` when ffprobe finds none there."""
    def read(run: sandbox.Run) -> float | None:
        if _code(run) != b"0":
            return None
        try:
            return parse_key(run.read_output("key.txt", 4096).decode("ascii", "replace"), start)
        except sandbox.Failed:
            return None
    return await _sandboxed(slots, key_job(_ff(), start), fd, read, on_start)  # type: ignore[return-value]


async def start_plan(fd: int, key: str, start: float, can: frozenset[str], slots: sandbox.Slots,
                     on_info: Callable[[], None], on_key: Callable[[], None]) -> dict:
    """What the page needs before it plays from ``start``: the length, the codecs, how each stream
    is made, and where the stream really starts (for a copied video, its keyframe; when ffprobe
    finds none at or before ``start``, the video is encoded from ``start`` instead)."""
    inf = await info(fd, key, slots, on_info)
    if inf.duration is not None and start >= inf.duration:
        raise VideoError(416, "start", f"start is past the end ({inf.duration:g} s)", duration=inf.duration)
    p = plan(inf, can)
    real = start
    if start > 0 and p.video == "copy":
        k = await keyframe(fd, start, slots, on_key)
        if k is None:
            p = Plan("encode", p.audio)
        else:
            real = k
    return {"duration": inf.duration, "start": real,
            "video": None if inf.video is None else {"codec": inf.video.codec, "width": inf.video.width,
                                                       "height": inf.video.height, "mode": p.video},
            "audio": None if inf.audio is None else {"codec": inf.audio.codec, "mode": p.audio}}


# --- streams --------------------------------------------------------------------------------------

class Busy(Exception):
    """Every stream slot is taken by another id."""


class Replaced(Exception):
    """A newer start on the same id took this one's place before it began."""


class Entry:
    """One stream id's current run: ``stop`` asks it to end; ``ended`` is set once it has."""

    def __init__(self) -> None:
        self.stop = asyncio.Event()
        self.ended = asyncio.Event()


class Streams:
    """At most ``n`` stream ids at once; a new start on a running id replaces its run. The route keys
    a stream by (signed-in identity, id), so a start can only replace a stream of the same user: a
    guessed id of another user's player gets a slot of its own (or ``Busy``), never theirs."""

    def __init__(self, n: int = STREAMS) -> None:
        self.n = n
        self._live: dict[Hashable, Entry] = {}

    def __len__(self) -> int:
        return len(self._live)

    async def claim(self, sid: Hashable, wait: float = 10.0) -> Entry:
        old = self._live.get(sid)
        if old is None and len(self._live) >= self.n:
            raise Busy()
        entry = self._live[sid] = Entry()
        if old is not None:
            old.stop.set()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(old.ended.wait(), wait)
        if entry.stop.is_set():  # replaced in turn while this one waited
            self.release(sid, entry)
            raise Replaced()
        return entry

    def release(self, sid: Hashable, entry: Entry) -> None:
        if self._live.get(sid) is entry:
            del self._live[sid]
        entry.ended.set()


class Live:
    """A running stream: its sandboxed ``ffmpeg`` and the first bytes it made."""

    def __init__(self, run: sandbox.Stream, first: bytes) -> None:
        self.run, self.first = run, first

    async def read(self) -> bytes:
        return await self.run.read()

    async def close(self) -> None:
        await self.run.close()


def _stream_failed(e: Exception) -> VideoError:
    if isinstance(e, sandbox.Busy):   # earlier runs are stuck on a drive that does not answer
        return VideoError(503, "busy", "the server is reading other videos; try again shortly")
    if isinstance(e, sandbox.Missing):
        return VideoError(503, "missing", str(e), missing="bwrap")
    if isinstance(e, sandbox.Failed) and e.why == "memory":
        return VideoError(422, "memory", f"ffmpeg needed more than {STREAM_LIMITS.total_memory >> 20} MiB")
    if isinstance(e, sandbox.Failed) and e.why == "slow":
        return VideoError(422, "slow", "ffmpeg ran past its time limit")
    return VideoError(422, "broken", "ffmpeg could not convert this file")


async def open_stream(fd: int, inf: Info, p: Plan, start: float, stop: asyncio.Event,
                      first_wait: float = FIRST_BYTES) -> Live:
    """Start ``ffmpeg`` and wait for its first bytes: a :class:`Live` stream, or :class:`VideoError`
    (it is ended then). ``stop`` set meanwhile ends it too (:class:`Replaced`)."""
    ff = _ff()
    run = sandbox.Stream(stream_job(ff, inf, p, start), fd, work_dir())
    try:
        await run.start()
        reading = asyncio.ensure_future(run.read())
        stopping = asyncio.ensure_future(stop.wait())
        try:
            await asyncio.wait({reading, stopping}, timeout=first_wait, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stopping.cancel()
            if not reading.done():
                reading.cancel()
        if stop.is_set():
            raise Replaced()
        if not reading.done() or reading.cancelled():
            raise VideoError(422, "slow", f"ffmpeg sent nothing in {first_wait:g} s")
        first = reading.result()
        if not first:
            try:
                await run.result()
            except (sandbox.Missing, sandbox.Failed, sandbox.Busy) as e:
                raise _stream_failed(e) from None
            raise VideoError(422, "broken", "ffmpeg made nothing from this file at this time")
        return Live(run, first)
    except sandbox.Missing as e:
        await run.close()
        raise _stream_failed(e) from None
    except BaseException:
        await run.close()
        raise


# --- the dependency check ---------------------------------------------------------------------------

_ENCODERS: dict[tuple, dict] = {}


async def _encoders(ff: FF) -> dict:
    """Does this ffmpeg have the libx264 and aac encoders? Asked inside the sandbox (never outside),
    once per ffmpeg program."""
    st = os.stat(ff.ffmpeg)
    k = (ff.ffmpeg, st.st_mtime_ns, st.st_size)
    if k in _ENCODERS:
        return _ENCODERS[k]
    import tempfile
    with tempfile.TemporaryDirectory(prefix="panescope-ffmpeg-probe-") as work:
        empty = os.path.join(work, INPUT_NAME)
        open(empty, "wb").close()
        fd = os.open(empty, os.O_RDONLY | os.O_CLOEXEC)
        try:
            async with sandbox.run(encoders_job(ff), fd, work) as run:
                text = run.read_output("enc.txt", INFO_MAX).decode("utf-8", "replace")
        finally:
            os.close(fd)
    names = {ln.split()[1] for ln in text.splitlines() if len(ln.split()) > 1}
    lost = [n for n in ("libx264", "aac") if n not in names]
    res = {"ok": not lost, "bin": ff.ffmpeg}
    if lost:
        res["detail"] = "ffmpeg lacks the " + " and ".join(lost) + " encoder" + ("s" if len(lost) > 1 else "")
    _ENCODERS[k] = res
    return res


async def probe() -> dict:
    ff = await asyncio.to_thread(find_ffmpeg)
    if ff is None:
        return {"ok": False, "detail": "ffmpeg and ffprobe not found in /usr/local/bin, /usr/bin or /bin"}
    try:
        return dict(await _encoders(ff))
    except (sandbox.Missing, sandbox.Failed, sandbox.Busy, OSError) as e:
        # Without the sandbox nothing converts anyway (the bwrap line says why); ffmpeg itself is there.
        return {"ok": True, "bin": ff.ffmpeg, "note": f"its encoders were not checked ({e})"}
