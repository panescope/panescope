"""Files REST (D48–D56).

All routes under ``/api/files`` need the D8 secret; mutations also D24 (Origin + JSON;
``POST /api/files/upload`` is the single exemption: Origin + octet-stream, D54) and are
audited with the identity and relative paths (D50). Every client path is relative to
the projects root and validated in ``panescope.files.paths`` (D48); blocking work runs in the
default executor. Errors are ``{"detail": str, ...}``: 409 on a save adds ``current``,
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
in the sandbox of ``sandbox.py``), whole, as an attachment, with ``SERVE_HEADERS`` too.
"""
from __future__ import annotations

import asyncio
import contextlib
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

from .. import sandbox
from ..files import convert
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
    try:
        await asyncio.to_thread(convert.reset)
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


async def _run(fn, *args, **kw) -> Any:
    try:
        return await asyncio.get_running_loop().run_in_executor(
            None, partial(paths.call_in_root, paths._ROOT.get(), fn, *args, **kw))
    except PathError as e:
        raise _Fail(ops.FileOpError(422, str(e))) from None
    except ops.FileOpError as e:
        raise _Fail(e) from None


async def _call(fn, *args, headers: dict[str, str] | None = None, **kw) -> Any:
    """Run ``fn`` in the executor; return its result or the JSON error response."""
    try:
        return await _run(fn, *args, **kw)
    except _Fail as f:
        return _error(f.err, headers)


# --- read -------------------------------------------------------------------------------

@api.get("/list")
async def list_dir(path: str = PATH_Q):
    return await _call(ops.list_dir, path)


@api.get("/stat")
async def stat(path: str = PATH_Q):
    return await _call(ops.stat_path, path)


@api.get("/text")
async def read_text(path: str = PATH_Q):
    return await _call(ops.read_text, path)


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


@api.get("/download")
async def download(path: str = PATH_Q):
    res = await _call(ops.download_info, path, headers=SERVE_HEADERS)
    if isinstance(res, JSONResponse):
        return res
    p, _size = res
    name = last_component(path) or "download"
    return _ServedFile(p, media_type="application/octet-stream", headers={
        **SERVE_HEADERS, "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name, safe='')}"})


CONVERT_POLL = 1.0  # seconds between checks that the request is still there


def _slots(app) -> sandbox.Slots:
    s = getattr(app.state, "convert_slots", None)
    if s is None:
        s = app.state.convert_slots = sandbox.Slots(convert.SLOTS, convert.QUEUE)
    return s


@api.get("/convert")
async def convert_file(request: Request, path: str = PATH_Q):
    """Old Office files (``.doc`` → ``.docx``, ``.xls`` → ``.xlsx``), converted by LibreOffice in the
    sandbox and sent whole as an attachment; errors carry ``why`` (``missing`` with ``missing`` =
    ``bwrap`` or ``libreoffice``, ``busy``, ``slow``, ``broken``, ``output-too-large``, ``too-large``,
    ``kind``). Each start of a converter is audited. When the request goes away the converter is
    killed."""
    site = request.headers.get("sec-fetch-site")
    if site not in (None, "same-origin", "none"):
        return _error(ops.FileOpError(403, "cross-site request refused"), SERVE_HEADERS)
    try:
        ext, fmt = convert.target(last_component(path) if path else "")
    except convert.ConvertError as e:
        return _error(ops.FileOpError(e.status, e.detail, {"why": e.why}), SERVE_HEADERS)
    res = await _call(ops.open_input, path, convert.INPUT_MAX, headers=SERVE_HEADERS)
    if isinstance(res, JSONResponse):
        return res
    fd, st = res
    try:
        key = convert.cache_key(paths.current_root_name(), path, st, ext)
        task = asyncio.ensure_future(convert.convert(
            ext, fd, key, _slots(request.app),
            lambda: audit(request, "files.convert", path=path, to=fmt.to, bytes=st.st_size)))
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=CONVERT_POLL)
                if not task.done() and await request.is_disconnected():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, convert.ConvertError):
                        await task
                    log.info("conversion of %r stopped: the request went away", path)
                    return Response(status_code=499, headers=SERVE_HEADERS)
            data = task.result()
        finally:
            if not task.done():  # this handler was cancelled: the converter goes too
                task.cancel()
                with contextlib.suppress(BaseException):
                    await asyncio.shield(task)
    except convert.ConvertError as e:
        return _error(ops.FileOpError(e.status, e.detail, {"why": e.why, **e.extra}), SERVE_HEADERS)
    finally:
        os.close(fd)
    stem = os.path.splitext(last_component(path))[0] or "converted"
    return Response(data, media_type="application/octet-stream", headers={
        **SERVE_HEADERS, "Content-Disposition": f"attachment; filename*=UTF-8''{quote(stem + '.' + fmt.to, safe='')}"})


@api.get("/raw")
async def raw(path: str = PATH_Q):
    """Images, video and audio inline, by extension; a player seeks with Range requests."""
    res = await _call(ops.raw_info, path, headers=SERVE_HEADERS)
    if isinstance(res, JSONResponse):
        return res
    p, media = res
    return _ServedFile(p, media_type=media, headers={**SERVE_HEADERS, "Content-Disposition": "inline"})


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
    res = await _call(ops.write_text, body.path, body.content, body.base, body.force)
    if isinstance(res, JSONResponse):
        return res
    audit(request, "files.write", path=body.path, bytes=res["size"], base=body.base, version=res["version"],
          forced=body.force, created=res["created"], real=res["real"])
    return {"version": res["version"], "size": res["size"], "mtime": res["mtime"]}


@api.post("/mkdir", status_code=201)
async def mkdir(request: Request, body: PathBody):
    res = await _call(ops.mkdir, body.path)
    if isinstance(res, JSONResponse):
        return res
    audit(request, "files.mkdir", path=body.path)
    return res


@api.post("/rename")
async def rename(request: Request, body: RenameBody):
    res = await _call(ops.rename, body.src, body.to)
    if isinstance(res, JSONResponse):
        return res
    audit(request, "files.rename", **{"from": body.src, "to": body.to})
    return res


@api.post("/delete")
async def delete(request: Request, body: DeleteBody):
    try:
        res = await _run(ops.delete, body.path, body.confirm)
    except _Fail as f:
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
    try:
        await _run(sink.open)
    except _Fail as f:
        return _error(f.err)
    loop = asyncio.get_running_loop()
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
                await _run(sink.write, data)
        if buf:
            data, buf = bytes(buf), bytearray()
            await _run(sink.write, data)
        res = await _run(sink.commit)
    except _Fail as f:
        await loop.run_in_executor(None, partial(paths.call_in_root, paths._ROOT.get(), sink.abort))
        return _error(f.err)
    except ClientDisconnect:
        await loop.run_in_executor(None, partial(paths.call_in_root, paths._ROOT.get(), sink.abort))
        log.info("upload of %r aborted: client disconnected after %d bytes", sink.rel, total)
        return _error(ops.FileOpError(400, "client disconnected"))
    except BaseException:
        sink.abort()  # cancelled / unexpected: clean up synchronously, it's two syscalls
        raise
    audit(request, "files.upload", path=res["path"], bytes=res["size"], overwrite=bool(overwrite))
    return JSONResponse(res, status_code=201)
