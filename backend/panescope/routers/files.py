"""Files REST (D48–D56).

All routes under ``/api/files`` need the D8 secret; mutations also D24 (Origin + JSON;
``POST /api/files/upload`` is the single exemption: Origin + octet-stream, D54) and are
audited with the identity and relative paths (D50). Every client path is relative to
the projects root and validated in ``panescope.files.paths`` (D48); blocking work runs in the
default executor, or, for a path that leads onto a drive marked as slow, in that drive's limited pool
(``slowio``: 503 ``{"detail", "why": "no-answer", "drive"}`` when it does not answer). Errors are ``{"detail": str, ...}``: 409 on a save adds ``current``,
a partial delete adds ``entries``.

Several projects roots (P19): every route takes ``?root=<name>`` (omitted = the first
root; unknown → 404). The router dependency selects it for the request, and every
executor call runs with it selected (executor threads do not inherit the context).
Audit lines carry ``root`` when it is not the first one.

Serving (D56): ``/download`` sends any regular file as an attachment; ``/raw`` sends inline
only the types named by extension in ``ops.RAW_TYPES`` (images, ≤ 20 MiB) and
``ops.RAW_MEDIA_TYPES`` (video and audio a browser plays, no size cap), anything else 415.
Both answer Range requests (206, 416 when unsatisfiable) and carry ``SERVE_HEADERS`` on
every answer. ``/convert`` sends an old Office file's converted copy (``files/convert.py``: LibreOffice
in the sandbox of ``sandbox.py``), whole, as an attachment, with ``SERVE_HEADERS`` too. ``/pdf`` and
``/pdf/page`` give a PDF's page count and one page at a time as a picture (``files/pdf.py``: poppler
in the same sandbox), with ``SERVE_HEADERS``, revalidated on every use (``PDF_HEADERS``: a rewritten
PDF never shows old pages). ``/pdf/open`` sends the PDF itself inline to a tab of its own, for the
browser's own viewer, with a CSP ``sandbox`` and no framing (``PDF_OPEN_HEADERS``). ``/video`` and ``/video/stream`` stream a video the browser cannot play
through ``ffmpeg`` in the same sandbox (``files/video.py``), with ``SERVE_HEADERS`` and no caching.
``/html/hosts``, ``/html/run`` and ``/html/body`` run an HTML file's scripts in a tab of its own, in
an opaque origin the API refuses, with the network blocked (except WebRTC) unless asked (``files/html.py``).
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import os
from functools import partial
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.datastructures import MutableHeaders
from starlette.requests import ClientDisconnect

from .. import sandbox, slowio
from ..files import convert
from ..files import html
from ..files import pdf
from ..files import video
from ..files import ops
from ..files import paths
from ..files.paths import PathError, last_component
from ..security import audit as _audit

log = logging.getLogger("panescope.files")



async def select_root(root: str | None = Query(None, max_length=255)) -> None:
    """P19: validate ``?root=`` and select it for this request's task."""
    try:
        paths.root_named(root)
    except paths.UnknownRoot:
        raise HTTPException(404, "unknown projects root") from None
    paths._ROOT.set(root or None)


@contextlib.asynccontextmanager
async def lifespan(app):
    """Merged into the app lifespan: the converters' folder is emptied at start, and every converter
    still running is killed at stop."""
    for mod in (convert, pdf, video):
        try:
            await asyncio.to_thread(mod.reset)
        except OSError as e:  # never stops the service; the folder is made again on first use
            log.warning("could not empty the converters' folder: %s", e)
    try:
        yield
    finally:
        await sandbox.stop_all()


api = APIRouter(prefix="/api/files", tags=["files"], dependencies=[Depends(select_root)], lifespan=lifespan)


def audit(request: Request, action: str, **details) -> None:
    name = paths.current_root_name()
    if name != paths.roots()[0]["name"]:
        details["root"] = name
    _audit(request, action, **details)

PATH_Q = Query("", max_length=8192)
# D56: on every /download and /raw response (errors and refused ranges included).
SERVE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; sandbox",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "private, max-age=60",
}
UPLOAD_BUFFER = 1 << 20  # bytes handed to the executor per write


class _Fail(Exception):
    def __init__(self, err: ops.FileOpError) -> None:
        self.err = err


def _error(err: ops.FileOpError, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"detail": err.detail, **err.extra}, status_code=err.status, headers=headers)


class _Slow:
    """The first step found that the call leads onto the marked drive ``drive``."""

    def __init__(self, drive: str) -> None:
        self.drive = drive


def _where(at: tuple[str, ...], last: tuple[str, ...], tree: bool) -> tuple[Any, str | None, str]:
    """(the path test or None, the marked drive the client paths lead onto or None, the first path's walked
    form). Touches no marked drive (``slowio.reach``). ``at``: paths followed to the end; ``last``: paths
    whose last part is not followed (the call works on the link itself: mkdir, rename, delete, the upload's
    target). ``tree``: a drive mounted below a ``last`` path counts too (a delete walks the tree). A path
    that fails D48 is left to the call, which refuses it before it touches anything."""
    mk = slowio.marked()
    first = ""
    if mk is None:
        return None, None, first
    for i, (rel, follow) in enumerate([*((r, True) for r in at), *((r, False) for r in last)]):
        try:
            lexical = os.fspath(paths.resolve(rel if follow else paths.parent_rel(rel)))
        except PathError:
            continue
        d, real = slowio.reach(lexical, mk)
        if d is None and not follow and rel:
            real = f"{real.rstrip('/')}/{last_component(rel)}"
            d = mk.test(real) or (mk.below(real) if tree else None)
        if i == 0:
            first = real
        if d is not None:
            return mk, d, first
    return mk, None, first


async def _run_on(fn, *args, at: tuple[str, ...] = (), last: tuple[str, ...] = (), tree: bool = False,
                  drive: str | None = None,
                  slow_fn=None, discard=None, with_reach: bool = False, **kw) -> tuple[Any, str | None]:
    """``(fn(*args, **kw), the marked drive it ran on or None)``. With ``at`` or ``last`` (client paths,
    ``_where``), the first step in the shared pool decides where the paths lead: not onto a marked drive, and
    ``fn`` runs there at once, as before; onto one, and ``slow_fn`` (default ``fn``) runs in that drive's pool
    under its limit (``slowio.run``; ``discard`` gets a result that came too late). Without ``at``, ``drive`` says where (the
    drive an earlier call found, or None). ``with_reach``: an unmarked ``fn`` gets ``mk`` and ``real``."""
    root = paths._ROOT.get()
    try:
        if drive is None:
            def first():
                if not at and not last:
                    return paths.call_in_root(root, fn, *args, **kw)
                mk, d, real = paths.call_in_root(root, _where, at, last, tree)
                if d is not None:
                    return _Slow(d)
                extra = {"mk": mk, "real": real} if with_reach and mk is not None else {}
                return paths.call_in_root(root, fn, *args, **kw, **extra)
            res = await asyncio.get_running_loop().run_in_executor(None, first)
            if not isinstance(res, _Slow):
                return res, None
            drive = res.drive
        res = await slowio.run(drive, partial(paths.call_in_root, root, slow_fn or fn, *args, **kw), discard=discard)
        return res, drive
    except PathError as e:
        raise _Fail(ops.FileOpError(422, str(e))) from None
    except ops.FileOpError as e:
        raise _Fail(e) from None
    except slowio.NoAnswer as e:
        raise _Fail(ops.FileOpError(slowio.STATUS, slowio.DETAIL, {"why": "no-answer", "drive": e.drive})) from None


async def _run(fn, *args, **kw) -> Any:
    return (await _run_on(fn, *args, **kw))[0]


async def _call(fn, *args, headers: dict[str, str] | None = None, **kw) -> Any:
    """Run ``fn`` in the executor (or a marked drive's pool, ``_run_on``); its result or the JSON error."""
    try:
        return await _run(fn, *args, **kw)
    except _Fail as f:
        return _error(f.err, headers)


def _close_fd(fds) -> None:
    """``discard`` for a call that opened a file: its descriptor is closed (in the drive's pool)."""
    os.close(fds[0])


async def _open(path: str, limit: int, headers: dict[str, str]):
    """``ops.open_input`` for the converters and viewers: ``(fd, stat, drive)`` or the error response."""
    try:
        (fd, st), drive = await _run_on(ops.open_input, path, limit, at=(path,), discard=_close_fd)
    except _Fail as f:
        return _error(f.err, headers)
    return fd, st, drive


async def _pread(fd: int, n: int, off: int, drive: str | None) -> bytes:
    if drive is None:
        return await asyncio.to_thread(os.pread, fd, n, off)
    return await slowio.run(drive, os.pread, fd, n, off)


def _no_answer(f: _Fail) -> bool:
    return f.err.extra.get("why") == "no-answer"


def _audit_no_answer(request: Request, action: str, f: _Fail, **details) -> None:
    """A change on a marked drive whose call passed the limit may still be done later by its thread: the
    attempt is audited, its outcome unknown."""
    if _no_answer(f):
        audit(request, action, **details, error=slowio.DETAIL, drive=f.err.extra["drive"], outcome="unknown")


# --- read -------------------------------------------------------------------------------

async def _describe(part: ops.SlowChildren) -> dict:
    """Describe a listing's slow entries in their drives' pools, side by side; a drive that does not answer
    gives ``None`` for its entries."""
    root = paths._ROOT.get()
    groups: dict[str, list[str]] = {}
    for name, drive, _link, _reached in part.slow:
        groups.setdefault(drive, []).append(name)

    async def one(drive: str, names: list[str]) -> dict:
        try:
            return await slowio.run(drive, partial(paths.call_in_root, root, ops.describe, part.path, names))
        except slowio.NoAnswer:
            return dict.fromkeys(names)
    out: dict = {}
    for got in await asyncio.gather(*(one(d, n) for d, n in groups.items())):
        out.update(got)
    return out


@api.get("/list")
async def list_dir(path: str = PATH_Q):
    """Entries that lead onto a marked drive whose folder is elsewhere are described in that drive's pool;
    one whose drive does not answer carries ``no_answer`` (the drive) and nothing read from it."""
    try:
        res = await _run(ops.list_dir, path, at=(path,), with_reach=True)
        if isinstance(res, ops.SlowChildren):
            described = await _describe(res)
            res = await _run(ops.list_finish, res, described)
        return res
    except _Fail as f:
        return _error(f.err)


@api.get("/stat")
async def stat(path: str = PATH_Q):
    return await _call(ops.stat_path, path, at=(path,))


@api.get("/text")
async def read_text(path: str = PATH_Q):
    return await _call(ops.read_text, path, at=(path,))


class _ServedFile(FileResponse):
    """A FileResponse whose every answer carries ``SERVE_HEADERS`` (D56): Starlette answers a bad
    or unsatisfiable Range (400, 416) with a bare response of its own."""

    async def __call__(self, scope, receive, send) -> None:
        async def send_with_headers(message) -> None:
            if message["type"] == "http.response.start":
                h = MutableHeaders(raw=list(message.get("headers", [])))
                for k, v in SERVE_HEADERS.items():
                    h[k] = v
                message = {**message, "headers": h.raw}
            await send(message)

        await super().__call__(scope, receive, send_with_headers)


class _SlowReader:
    """What ``FileResponse`` reads a file through, for a file on a marked drive: every read in the drive's pool."""

    def __init__(self, fd: int, drive: str) -> None:
        self.fd, self.drive, self.pos = fd, drive, 0

    async def seek(self, off: int) -> None:
        self.pos = off

    async def read(self, n: int) -> bytes:
        b = await _pread(self.fd, n, self.pos, self.drive)
        self.pos += len(b)
        return b


class _SlowServedFile(_ServedFile):
    """``_ServedFile`` for a file on a marked drive: served from the descriptor opened in the drive's pool
    (``stat_result`` given, so the path is never looked at again), each read there under its limit. A read
    that passes it ends the answer short. The descriptor is closed in the pool at the end."""

    def __init__(self, fd: int, st: os.stat_result, drive: str, **kw) -> None:
        super().__init__("slow-drive-file", stat_result=st, **kw)
        self.fd, self.drive = fd, drive

    @contextlib.asynccontextmanager
    async def _open_file(self):
        yield _SlowReader(self.fd, self.drive)

    async def __call__(self, scope, receive, send) -> None:
        ext = {k: v for k, v in scope.get("extensions", {}).items() if k != "http.response.pathsend"}
        try:
            await super().__call__({**scope, "extensions": ext}, receive, send)
        except slowio.NoAnswer:
            log.info("a file on the slow drive %s stopped answering while it was sent", self.drive)
        finally:
            slowio.close(self.fd, self.drive)


async def _served(path: str, info, slow_open, headers: dict[str, str], media: str | None = None):
    """``/download`` and ``/raw``: a ``_ServedFile`` by path as before, or, on a marked drive, from the open file."""
    try:
        res, drive = await _run_on(info, path, at=(path,), slow_fn=slow_open, discard=_close_fd)
    except _Fail as f:
        return _error(f.err, SERVE_HEADERS)
    if drive is None:
        return _ServedFile(res[0], media_type=media or res[1], headers=headers)
    return _SlowServedFile(res[0], res[1], drive, media_type=media or res[2], headers=headers)


@api.get("/download")
async def download(path: str = PATH_Q):
    name = last_component(path) or "download"
    return await _served(path, ops.download_info, ops.download_open, {
        **SERVE_HEADERS, "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name, safe='')}"},
        media="application/octet-stream")


CONVERT_POLL = 1.0  # seconds between checks that the request is still there


def _slots(app) -> sandbox.Slots:
    s = getattr(app.state, "convert_slots", None)
    if s is None:
        s = app.state.convert_slots = sandbox.Slots(convert.SLOTS, convert.QUEUE)
    return s


def _cross_site(request: Request, headers: dict[str, str] = SERVE_HEADERS) -> JSONResponse | None:
    """Converters start only for the panel's own page (or a typed address), never for another site."""
    if request.headers.get("sec-fetch-site") not in (None, "same-origin", "none"):
        return _error(ops.FileOpError(403, "cross-site request refused"), headers)
    return None


class _Gone(Exception):
    """The request went away while its converter ran; the converter was ended."""


async def _while_connected(request: Request, coro, what: str):
    """Run ``coro`` (which may start a converter) to its end; when the request goes away, or this
    handler is cancelled, it is cancelled and its converter killed (:class:`_Gone`)."""
    task = asyncio.ensure_future(coro)
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=CONVERT_POLL)
            if not task.done() and await request.is_disconnected():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
                log.info("%s stopped: the request went away", what)
                raise _Gone()
        return task.result()
    finally:
        if not task.done():  # this handler was cancelled: the converter goes too
            task.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.shield(task)


@api.get("/convert")
async def convert_file(request: Request, path: str = PATH_Q):
    """Old Office files (``.doc`` → ``.docx``, ``.xls`` → ``.xlsx``), converted by LibreOffice in the
    sandbox and sent whole as an attachment; errors carry ``why`` (``missing`` with ``missing`` =
    ``bwrap`` or ``libreoffice``, ``busy``, ``slow``, ``broken``, ``output-too-large``, ``too-large``,
    ``kind``). Each start of a converter is audited. When the request goes away the converter is
    killed."""
    if (refused := _cross_site(request)) is not None:
        return refused
    try:
        ext, fmt = convert.target(last_component(path) if path else "")
    except convert.ConvertError as e:
        return _error(ops.FileOpError(e.status, e.detail, {"why": e.why}), SERVE_HEADERS)
    res = await _open(path, convert.INPUT_MAX, SERVE_HEADERS)
    if isinstance(res, JSONResponse):
        return res
    fd, st, drive = res
    try:
        key = convert.cache_key(paths.current_root_name(), path, st, ext)
        data = await _while_connected(request, convert.convert(
            ext, fd, key, _slots(request.app),
            lambda: audit(request, "files.convert", path=path, to=fmt.to, bytes=st.st_size)),
            f"conversion of {path!r}")
    except _Gone:
        return Response(status_code=499, headers=SERVE_HEADERS)
    except convert.ConvertError as e:
        return _error(ops.FileOpError(e.status, e.detail, {"why": e.why, **e.extra}), SERVE_HEADERS)
    finally:
        slowio.close(fd, drive)
    stem = os.path.splitext(last_component(path))[0] or "converted"
    return Response(data, media_type="application/octet-stream", headers={
        **SERVE_HEADERS, "Content-Disposition": f"attachment; filename*=UTF-8''{quote(stem + '.' + fmt.to, safe='')}"})


def _pdf_slots(app) -> sandbox.Slots:
    s = getattr(app.state, "pdf_slots", None)
    if s is None:
        s = app.state.pdf_slots = sandbox.Slots(pdf.SLOTS, pdf.QUEUE)
    return s


# The PDF routes' answers name the file's version (root, path, inode, size and time) as their ETag and
# are revalidated on every use: a page kept by the browser is shown again only while the file is
# unchanged (304), never an old page of a rewritten file.
PDF_HEADERS = {**SERVE_HEADERS, "Cache-Control": "private, no-cache"}


def _pdf_error(e: pdf.PdfError) -> JSONResponse:
    return _error(ops.FileOpError(e.status, e.detail, {"why": e.why, **e.extra}), PDF_HEADERS)


def _unchanged(request: Request, etag: str) -> Response | None:
    """304 when the browser's copy names this version of the file."""
    given = request.headers.get("if-none-match", "")
    if etag in (t.strip().removeprefix("W/") for t in given.split(",")):
        return Response(status_code=304, headers={**PDF_HEADERS, "ETag": etag})
    return None


async def _pdf_open(request: Request, path: str):
    """What both PDF routes check first: the same site, a ``.pdf`` name, then the file opened under the
    confinement of ``/download``. A response when refused, else ``(fd, stat, key, drive)``."""
    if (refused := _cross_site(request, PDF_HEADERS)) is not None:
        return refused
    try:
        pdf.target(last_component(path) if path else "")
    except pdf.PdfError as e:
        return _pdf_error(e)
    res = await _open(path, pdf.INPUT_MAX, PDF_HEADERS)
    if isinstance(res, JSONResponse):
        return res
    fd, st, drive = res
    return fd, st, pdf.file_key(paths.current_root_name(), path, st), drive


@api.get("/pdf")
async def pdf_info(request: Request, path: str = PATH_Q):
    """A PDF's page count and its first page's size in points (``pdfinfo`` in the sandbox). Errors
    carry ``why``: ``missing`` (with ``missing`` = ``bwrap`` or ``poppler``), ``busy``, ``slow``,
    ``memory``, ``broken``, ``encrypted``, ``too-large``, ``kind``. Each start is audited."""
    res = await _pdf_open(request, path)
    if isinstance(res, Response):
        return res
    fd, st, key, drive = res
    etag = f'"{key}"'
    try:
        if (same := _unchanged(request, etag)) is not None:
            return same
        data = await _while_connected(request, pdf.info(
            fd, key, _pdf_slots(request.app),
            lambda: audit(request, "files.pdf", path=path, bytes=st.st_size)), f"reading the PDF {path!r}")
    except _Gone:
        return Response(status_code=499, headers=PDF_HEADERS)
    except pdf.PdfError as e:
        return _pdf_error(e)
    finally:
        slowio.close(fd, drive)
    return JSONResponse(data, headers={**PDF_HEADERS, "ETag": etag})


@api.get("/pdf/page")
async def pdf_page(request: Request, path: str = PATH_Q, page: str | None = Query(None, max_length=16),
                   size: str | None = Query(None, max_length=16)):
    """One page of a PDF as a PNG picture whose longer side is ``size`` pixels (one of ``pdf.SIZES``),
    drawn by ``pdftoppm`` in the sandbox. A page that is not a whole number from 1, or a size not in
    the list, is 422 (``why`` ``page`` or ``size``), a page past the last 416; other errors as ``/pdf``.
    Each start is audited."""
    try:
        n, px = pdf.page_number(page), pdf.page_size(size)
    except pdf.PdfError as e:
        return _pdf_error(e)
    res = await _pdf_open(request, path)
    if isinstance(res, Response):
        return res
    fd, st, key, drive = res
    etag = f'"{key}-{n}-{px}"'
    try:
        if (same := _unchanged(request, etag)) is not None:
            return same
        data = await _while_connected(request, pdf.picture(
            fd, key, n, px, _pdf_slots(request.app),
            lambda: audit(request, "files.pdf", path=path, bytes=st.st_size),
            lambda: audit(request, "files.pdf.page", path=path, page=n, size=px)),
            f"drawing page {n} of {path!r}")
    except _Gone:
        return Response(status_code=499, headers=PDF_HEADERS)
    except pdf.PdfError as e:
        return _pdf_error(e)
    finally:
        slowio.close(fd, drive)
    return Response(data, media_type="image/png",
                    headers={**PDF_HEADERS, "ETag": etag, "Content-Disposition": "inline"})


# "Open original": the PDF itself, inline, in a tab of its own, for the browser's own viewer. The PDF
# never runs as a page there: the viewer parses it in its own process. Measured in Chromium 147 and
# Chrome 151: the viewer shows a PDF under this CSP, `sandbox` included, because Chromium does not apply
# the answer's CSP to the viewer's wrapper page (which runs only the browser's code); a PDF's script
# (submitForm, launchURL, getURL) sends nothing, and a link in the PDF leaves as a cross-site
# navigation, which the gate refuses on /api. The CSP still binds a browser that renders the answer as
# a document of its own. The tab cannot be framed, keeps no opener, and sends no referrer.
PDF_OPEN_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'; sandbox",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "private, no-cache",
}
OPEN_INPUT_MAX = 1 << 62  # as /download: no size limit (the browser's viewer reads it, not the panel)
OPEN_CHUNK = 1 << 20


class _OpenedPdf(Response):
    """The PDF's bytes from the descriptor that was checked (never the path again), whole, with no
    Range support; it ends, and the descriptor is closed, when the file is sent or the request goes
    away."""

    def __init__(self, fd: int, size: int, name: str, drive: str | None = None) -> None:
        self.status_code, self.media_type, self.background, self.body = 200, "application/pdf", None, None
        self.init_headers({**PDF_OPEN_HEADERS, "Content-Length": str(size),
                           "Content-Disposition": f"inline; filename*=UTF-8''{quote(name, safe='')}"})
        self.fd, self.size, self.drive = fd, size, drive

    async def __call__(self, scope, receive, send) -> None:
        async def pump() -> None:
            await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
            off = 0
            while off < self.size:
                chunk = await _pread(self.fd, min(OPEN_CHUNK, self.size - off), off, self.drive)
                if not chunk:  # the file shrank since it was opened: the answer ends short
                    raise OSError("the file shrank while it was sent")
                off += len(chunk)
                await send({"type": "http.response.body", "body": chunk, "more_body": off < self.size})
            if self.size == 0:
                await send({"type": "http.response.body", "body": b"", "more_body": False})

        async def gone() -> None:
            while (await receive())["type"] != "http.disconnect":
                pass

        tasks = [asyncio.ensure_future(t) for t in (pump(), gone())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            for t in tasks:
                with contextlib.suppress(BaseException):
                    await t
            slowio.close(self.fd, self.drive)
        if tasks[0] in done and not tasks[0].cancelled() and tasks[0].exception() is not None:
            raise tasks[0].exception()


@api.get("/pdf/open")
async def pdf_open(request: Request, path: str = PATH_Q):
    """The original PDF, inline as ``application/pdf``, for the browser's own viewer in a tab of its
    own (``PDF_OPEN_HEADERS``). Only a navigation (``Sec-Fetch-Dest: document`` when the browser sends
    it) from the panel's own site, a ``.pdf`` name, the confinement of ``/download`` (no size limit),
    and a PDF header in the first bytes (415 ``kind`` otherwise). Each open is audited."""
    if (refused := _cross_site(request, PDF_OPEN_HEADERS)) is not None:
        return refused
    dest = request.headers.get("sec-fetch-dest")
    if dest is not None and dest != "document":
        return _error(ops.FileOpError(403, "only a tab of its own opens this", {"why": "dest"}), PDF_OPEN_HEADERS)
    try:
        pdf.target(last_component(path) if path else "")
    except pdf.PdfError as e:
        return _error(ops.FileOpError(e.status, e.detail, {"why": e.why}), PDF_OPEN_HEADERS)
    res = await _open(path, OPEN_INPUT_MAX, PDF_OPEN_HEADERS)
    if isinstance(res, JSONResponse):
        return res
    fd, st, drive = res
    try:
        head = await _pread(fd, pdf.HEADER_WINDOW, 0, drive)
    except slowio.NoAnswer as e:
        slowio.close(fd, drive)
        return _error(ops.FileOpError(slowio.STATUS, slowio.DETAIL, {"why": "no-answer", "drive": e.drive}),
                      PDF_OPEN_HEADERS)
    except BaseException:
        slowio.close(fd, drive)
        raise
    if not pdf.looks_like_pdf(head):
        slowio.close(fd, drive)
        return _error(ops.FileOpError(415, "not a PDF (no %PDF- header in its first bytes)", {"why": "kind"}),
                      PDF_OPEN_HEADERS)
    audit(request, "files.pdf.open", path=path, bytes=st.st_size)
    return _OpenedPdf(fd, st.st_size, last_component(path), drive)


VIDEO_HEADERS = {**SERVE_HEADERS, "Cache-Control": "no-store"}
UNNAMED = ("unknown", "cert:?")  # identities the gate gives when no user or device is named
VIDEO_INPUT_MAX = 1 << 62  # a player reads as it plays: no size limit
IDLE_CHECK = 1.0           # seconds between checks of a stream's last sending
END_WAIT = 5.0             # seconds an ended stream waits to send its last chunk


# A stream ended by the server (a newer start on its id, or IDLE) closes its answer with the last
# chunk, so the browser sees a stream that stops. A browser that stopped reading cannot take that
# chunk (uvicorn sends nothing until the socket drains), so after END_WAIT the answer returns with
# the connection dropped on purpose, and uvicorn's "returned without completing response" for that
# one request is expected, not a fault: this filter drops that line for it alone (the flag lives in
# the request's own context; every other request still logs it).
_DROPPED_ON_PURPOSE: contextvars.ContextVar[bool] = contextvars.ContextVar("panescope_video_dropped", default=False)
_UNCOMPLETED = "ASGI callable returned without completing response"


class _QuietDroppedStream(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not (_DROPPED_ON_PURPOSE.get() and record.getMessage().startswith(_UNCOMPLETED))


def _quiet_dropped_streams() -> None:
    lg = logging.getLogger("uvicorn.error")
    if not any(isinstance(f, _QuietDroppedStream) for f in lg.filters):
        lg.addFilter(_QuietDroppedStream())


def _video_slots(app) -> sandbox.Slots:
    s = getattr(app.state, "video_slots", None)
    if s is None:
        s = app.state.video_slots = sandbox.Slots(video.PROBE_SLOTS, video.PROBE_QUEUE)
    return s


def _video_streams(app) -> video.Streams:
    s = getattr(app.state, "video_streams", None)
    if s is None:
        s = app.state.video_streams = video.Streams(video.STREAMS)
    return s


def _video_error(e: video.VideoError) -> JSONResponse:
    return _error(ops.FileOpError(e.status, e.detail, {"why": e.why, **e.extra}), VIDEO_HEADERS)


async def _video_open(request: Request, path: str):
    """What both video routes check first, as the PDF routes: a response when refused, else ``(fd, stat, key, drive)``."""
    if (refused := _cross_site(request, VIDEO_HEADERS)) is not None:
        return refused
    try:
        video.target(last_component(path) if path else "")
    except video.VideoError as e:
        return _video_error(e)
    res = await _open(path, VIDEO_INPUT_MAX, VIDEO_HEADERS)
    if isinstance(res, JSONResponse):
        return res
    fd, st, drive = res
    return fd, st, video.file_key(paths.current_root_name(), path, st), drive


@api.get("/video")
async def video_plan(request: Request, path: str = PATH_Q, start: str | None = Query(None, max_length=32),
                     can: str | None = Query(None, max_length=256)):
    """How a video the browser cannot play will be streamed from ``start`` (seconds): its length, its
    codecs, whether each stream is copied or encoded for a browser that plays the codecs named in
    ``can``, and the time the stream really starts at (``ffprobe`` in the sandbox). Errors carry
    ``why``: ``missing`` (``missing`` = ``bwrap`` or ``ffmpeg``), ``busy``, ``slow``, ``broken``,
    ``start``, ``can``, ``kind``. Each start of ``ffprobe`` is audited."""
    try:
        s, cans = video.start_time(start), video.can_play(can)
    except video.VideoError as e:
        return _video_error(e)
    res = await _video_open(request, path)
    if isinstance(res, Response):
        return res
    fd, st, key, drive = res
    try:
        data = await _while_connected(request, video.start_plan(
            fd, key, s, cans, _video_slots(request.app),
            lambda: audit(request, "files.video", path=path, bytes=st.st_size),
            lambda: audit(request, "files.video.keyframe", path=path, start=s)), f"reading the video {path!r}")
    except _Gone:
        return Response(status_code=499, headers=VIDEO_HEADERS)
    except video.VideoError as e:
        return _video_error(e)
    finally:
        slowio.close(fd, drive)
    return JSONResponse(data, headers=VIDEO_HEADERS)


class _VideoStream(Response):
    """The stream's answer: the first bytes, then whatever ``ffmpeg`` makes. It ends, and ``ffmpeg``
    with it, when ``ffmpeg`` ends, the request goes away, nothing was sent for ``video.IDLE`` seconds
    (the browser stopped reading), or a newer start on the same id asks it to stop."""

    def __init__(self, live: video.Live, done: "_Done") -> None:
        # As Starlette's StreamingResponse: no body, so no Content-Length (the length is not known).
        self.status_code, self.media_type, self.background, self.body = 200, "video/mp4", None, None
        self.init_headers({**VIDEO_HEADERS, "Content-Disposition": "inline"})
        self.live, self.done = live, done

    async def __call__(self, scope, receive, send) -> None:
        loop = asyncio.get_running_loop()
        last = [loop.time()]
        sent = {"start": False, "end": False}  # the answer's first and last message went out

        async def pump() -> None:
            await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
            sent["start"] = True
            chunk = self.live.first
            while chunk:
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
                last[0] = loop.time()
                chunk = await self.live.read()
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            sent["end"] = True

        async def gone() -> None:
            while (await receive())["type"] != "http.disconnect":
                pass

        async def idle() -> None:
            while loop.time() - last[0] < video.IDLE:
                await asyncio.sleep(IDLE_CHECK)
            log.info("a video stream sent nothing for %g s; ended", video.IDLE)

        tasks = [asyncio.ensure_future(t) for t in (pump(), gone(), idle(), self.done.stop.wait())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            for t in tasks:
                with contextlib.suppress(BaseException):
                    await t
            await self.live.close()
            self.done.release()
        if not sent["end"]:
            # ffmpeg has ended and the slot is free: close the answer itself (a cancelled send wrote
            # nothing: the server writes only after the socket drains). A request that went away
            # takes it at once; END_WAIT bounds a browser that stopped reading.
            async def end() -> None:
                if not sent["start"]:
                    await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                sent["end"] = True
            try:
                await asyncio.wait_for(end(), END_WAIT)
            except asyncio.TimeoutError:
                _quiet_dropped_streams()
                _DROPPED_ON_PURPOSE.set(True)
                log.info("a video stream's browser stopped reading; its connection is dropped")
            except OSError:
                pass


@api.get("/video/stream")
async def video_stream(request: Request, path: str = PATH_Q, id: str | None = Query(None, max_length=64),
                       start: str | None = Query(None, max_length=32), can: str | None = Query(None, max_length=256)):
    """The video as fragmented MP4 made by ``ffmpeg`` in the sandbox from ``start`` (the time
    ``/video`` answered), for player ``id``. At most ``video.STREAMS`` ids at once (503 ``busy``); a
    new start on a running id of the same signed-in user replaces it (409 ``replaced`` to the request
    it replaced, if that had not begun); the same id from another user is another stream. Errors as
    ``/video``, and ``memory``, ``id``. Each start of ``ffmpeg`` is audited."""
    try:
        sid, s, cans = video.stream_id(id), video.start_time(start), video.can_play(can)
    except video.VideoError as e:
        return _video_error(e)
    # The gate set the identity (D24); a stream is the user's own, so a guessed id cannot end another's.
    # An identity that names nobody in particular would be one key shared by several: refused.
    who = getattr(request.state, "identity", None) or "unknown"
    if who in UNNAMED:
        return _video_error(video.VideoError(403, "identity", "a video stream needs a signed-in user or a named device"))
    slot = (who, sid)
    res = await _video_open(request, path)
    if isinstance(res, Response):
        return res
    fd, st, key, drive = res
    streams = _video_streams(request.app)
    entry = None
    try:
        inf = await _while_connected(request, video.info(
            fd, key, _video_slots(request.app), lambda: audit(request, "files.video", path=path, bytes=st.st_size)),
            f"reading the video {path!r}")
        if inf.duration is not None and s >= inf.duration:
            raise video.VideoError(416, "start", f"start is past the end ({inf.duration:g} s)", duration=inf.duration)
        p = video.plan(inf, cans)
        try:
            entry = await streams.claim(slot)
        except video.Busy:
            raise video.VideoError(503, "busy", f"{video.STREAMS} videos are playing already; stop one, or try again shortly") from None
        audit(request, "files.video.stream", path=path, start=s, video=p.video, audio=p.audio)
        live = await _while_connected(request, video.open_stream(fd, inf, p, s, entry.stop), f"the video stream of {path!r}")
    except video.Replaced:
        if entry is not None:
            streams.release(slot, entry)
        return _video_error(video.VideoError(409, "replaced", "a newer start of this player replaced this one"))
    except _Gone:
        if entry is not None:
            streams.release(slot, entry)
        return Response(status_code=499, headers=VIDEO_HEADERS)
    except video.VideoError as e:
        if entry is not None:
            streams.release(slot, entry)
        return _video_error(e)
    except BaseException:
        if entry is not None:
            streams.release(slot, entry)
        raise
    finally:
        slowio.close(fd, drive)  # ffmpeg holds its own copy (bound into the sandbox) while it runs
    return _VideoStream(live, _Done(streams, slot, entry))


class _Done:
    """A stream's slot: ``stop`` set by a newer start on its id; ``release`` frees the slot."""

    def __init__(self, streams: video.Streams, sid: tuple[str, str], entry: video.Entry) -> None:
        self.streams, self.sid, self.entry, self.stop = streams, sid, entry, entry.stop

    def release(self) -> None:
        self.streams.release(self.sid, self.entry)


def _html_error(e: html.HtmlError, headers: dict[str, str]) -> JSONResponse:
    return _error(ops.FileOpError(e.status, e.detail, {"why": e.why}), headers)


async def _html_read(request: Request, path: str, headers: dict[str, str]):
    """An HTML file's bytes for the three ``/html`` routes, or the refusal: the same site (also the
    gate's rule), an ``.html`` or ``.htm`` name, the confinement of ``/download``, at most ``RUN_MAX``."""
    if (refused := _cross_site(request, headers)) is not None:
        return refused
    try:
        html.target(last_component(path) if path else "")
    except html.HtmlError as e:
        return _html_error(e, headers)
    return await _call(html.read, path, headers=headers, at=(path,))


HOSTS_HEADERS = {**html.RUN_HEADERS, "Content-Security-Policy": "default-src 'none'; sandbox"}


@api.get("/html/hosts")
async def html_hosts(request: Request, path: str = PATH_Q):
    """The outside hosts an HTML file names (``hosts``, at most ``html.HOSTS_SHOWN``; ``count`` all of
    them), for the warning before it runs with the network open."""
    data = await _html_read(request, path, HOSTS_HEADERS)
    if isinstance(data, Response):
        return data
    found, count = await asyncio.to_thread(html.hosts, data)
    return JSONResponse({"hosts": found, "count": count, "size": len(data)}, headers=HOSTS_HEADERS)


@api.get("/html/run")
async def html_run(request: Request, path: str = PATH_Q, net: str | None = Query(None, max_length=4)):
    """The run tab: a page of ours (no script) whose one sandboxed frame loads ``/html/body``. Each
    run is audited with ``net``."""
    try:
        open_net = html.net_flag(net)
    except html.HtmlError as e:
        return _html_error(e, html.RUN_HEADERS)
    data = await _html_read(request, path, html.RUN_HEADERS)
    if isinstance(data, Response):
        return data
    audit(request, "files.html.run", path=path, net=open_net, bytes=len(data))
    page = html.run_page(last_component(path), request.query_params.get("root"), path, open_net)
    return Response(page, media_type="text/html; charset=utf-8", headers=html.RUN_HEADERS)


@api.get("/html/body")
async def html_body(request: Request, path: str = PATH_Q, net: str | None = Query(None, max_length=4)):
    """The file itself, for the run page's frame only (``Sec-Fetch-Dest: iframe``; in a tab of its own
    it would be outside that page's ``frame-src``), its scripts sandboxed (``html.body_headers``)."""
    try:
        open_net = html.net_flag(net)
    except html.HtmlError as e:
        return _html_error(e, html.body_headers(False))
    headers = html.body_headers(open_net)
    if request.headers.get("sec-fetch-dest") != "iframe":
        return _error(ops.FileOpError(403, "only the run page's frame loads this", {"why": "frame"}), headers)
    data = await _html_read(request, path, headers)
    if isinstance(data, Response):
        return data
    # the type in the headers: Starlette would add "charset=utf-8" to any text/* media type
    return Response(data, headers={**headers, "Content-Type": html.media_type(data)})


@api.get("/raw")
async def raw(path: str = PATH_Q):
    """Images, video and audio inline, by extension; a player seeks with Range requests."""
    return await _served(path, ops.raw_info, ops.raw_open, {**SERVE_HEADERS, "Content-Disposition": "inline"})


# --- write ------------------------------------------------------------------------------

class WriteBody(BaseModel):
    path: str = Field(max_length=8192)
    content: str
    base: str | None  # required: null = "create, must not exist" (D52)
    force: bool = False


class PathBody(BaseModel):
    path: str = Field(max_length=8192)


class RenameBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    src: str = Field(alias="from", max_length=8192)
    to: str = Field(max_length=8192)


class DeleteBody(BaseModel):
    path: str = Field(max_length=8192)
    confirm: str = Field(max_length=1024)


@api.put("/text")
async def write_text(request: Request, body: WriteBody):
    try:
        res = await _run(ops.write_text, body.path, body.content, body.base, body.force, at=(body.path,))
    except _Fail as f:
        _audit_no_answer(request, "files.write", f, path=body.path, base=body.base, forced=body.force)
        return _error(f.err)
    audit(request, "files.write", path=body.path, bytes=res["size"], base=body.base, version=res["version"],
          forced=body.force, created=res["created"], real=res["real"])
    return {"version": res["version"], "size": res["size"], "mtime": res["mtime"]}


@api.post("/mkdir", status_code=201)
async def mkdir(request: Request, body: PathBody):
    try:
        res = await _run(ops.mkdir, body.path, last=(body.path,))
    except _Fail as f:
        _audit_no_answer(request, "files.mkdir", f, path=body.path)
        return _error(f.err)
    audit(request, "files.mkdir", path=body.path)
    return res


@api.post("/rename")
async def rename(request: Request, body: RenameBody):
    try:
        res = await _run(ops.rename, body.src, body.to, last=(body.src, body.to))
    except _Fail as f:
        _audit_no_answer(request, "files.rename", f, **{"from": body.src, "to": body.to})
        return _error(f.err)
    audit(request, "files.rename", **{"from": body.src, "to": body.to})
    return res


@api.post("/delete")
async def delete(request: Request, body: DeleteBody):
    try:
        res = await _run(ops.delete, body.path, body.confirm, last=(body.path,), tree=True)
    except _Fail as f:
        _audit_no_answer(request, "files.delete", f, path=body.path)
        if "entries" in f.err.extra:  # part-way: some entries are gone, audit that too
            audit(request, "files.delete", path=body.path, type="dir", recursive=True,
                  entries=f.err.extra["entries"], error=f.err.detail)
        return _error(f.err)
    audit(request, "files.delete", path=body.path, type=res["type"], recursive=res["recursive"],
          entries=res["entries"])
    return {"deleted": res["deleted"], "entries": res["entries"]}


@api.post("/upload", status_code=201)
async def upload(request: Request, dir: str = Query("", max_length=8192), name: str = Query(..., max_length=1024),
                 overwrite: int = Query(0, ge=0, le=1)):
    """D54: the raw body is streamed into a temp file next to the target; never held whole."""
    cap = ops.upload_max()
    cl = request.headers.get("content-length")
    if cl is not None:
        try:
            declared = int(cl)
        except ValueError:
            return _error(ops.FileOpError(400, "invalid Content-Length"))
        if declared > cap:
            return _error(ops.FileOpError(413, f"upload larger than {cap} bytes"))
    sink = ops.UploadSink(dir, name, bool(overwrite))
    target = f"{dir}/{name}" if dir else name
    try:
        _, drive = await _run_on(sink.open, at=(dir,), last=(target,), discard=lambda _r: sink.abort())
    except _Fail as f:
        _audit_no_answer(request, "files.upload", f, path=target, overwrite=bool(overwrite))
        return _error(f.err)
    root = paths._ROOT.get()

    async def abort() -> None:
        if drive is None:
            # Shielded: a handler cancelled while it waits here (a link that reports the client gone and
            # cancels it at once) still has its temp file removed; the thread runs to its end either way.
            await asyncio.shield(asyncio.get_running_loop().run_in_executor(
                None, partial(paths.call_in_root, root, sink.abort)))
        else:   # never waited for: the drive's thread may be stuck in the write
            slowio.later(drive, sink.abort)
    total = 0
    buf = bytearray()
    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            total += len(chunk)
            if total > cap:
                raise _Fail(ops.FileOpError(413, f"upload larger than {cap} bytes"))
            buf += chunk
            if len(buf) >= UPLOAD_BUFFER:
                data, buf = bytes(buf), bytearray()
                await _run(sink.write, data, drive=drive)
        if buf:
            data, buf = bytes(buf), bytearray()
            await _run(sink.write, data, drive=drive)
        res = await _run(sink.commit, drive=drive)
    except _Fail as f:
        await abort()
        _audit_no_answer(request, "files.upload", f, path=sink.rel, overwrite=bool(overwrite))
        return _error(f.err)
    except ClientDisconnect:
        await abort()
        log.info("upload of %r aborted: client disconnected after %d bytes", sink.rel, total)
        return _error(ops.FileOpError(400, "client disconnected"))
    except BaseException:
        if drive is None:
            sink.abort()  # cancelled / unexpected: clean up synchronously, it's two syscalls
        else:
            slowio.later(drive, sink.abort)
        raise
    audit(request, "files.upload", path=res["path"], bytes=res["size"], overwrite=bool(overwrite))
    return JSONResponse(res, status_code=201)
