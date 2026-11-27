"""D57 — the overrides store: ``{"v":1,"overrides":{"Teaching":"collection",…}}``.

* Several roots (P19): ``overrides`` belongs to the first root (so a rollback to a
  single-root build still reads it); other roots are under ``"roots": {name: {…}}``.

* File: ``PANESCOPE_PROJECTS_STATE`` (default ``backend/data/projects.json``, gitignored).
* Keys are relative paths of one or two components (top level, or a child of a
  collection); values ``project | collection | hidden`` (``auto`` = no key). Keys or
  values that do not fit are ignored on load (a hand-edited file cannot inject
  ``..`` paths).
* Written atomically (D53 pattern: temp with ``O_EXCL|O_NOFOLLOW`` in the same dir,
  fsync, ``os.replace``, fsync of the dir). A write drops keys whose directory no
  longer exists and clears the classification and D22 caches.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import threading
from pathlib import Path

from .. import config, slowio
from ..files.paths import PathError, root_named, roots, validate_rel

log = logging.getLogger("panescope.projects.overrides")

KINDS = ("project", "collection", "hidden")
_lock = threading.Lock()


def state_path() -> Path:
    return config.state_path("projects.state_file", "projects.json")


def _key_ok(k: object, v: object) -> bool:
    if not isinstance(k, str) or v not in KINDS:
        return False
    try:
        validate_rel(k)
    except PathError:
        return False
    parts = k.split("/")
    if k == "" or len(parts) > 2 or any(x.startswith(".") for x in parts):
        return False
    return not (len(parts) == 2 and v == "collection")   # collections do not nest


def _read(path: Path) -> dict:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as e:
        log.warning("projects state %s unreadable: %s", path, e)
        return {}
    try:
        data = json.loads(raw)
    except ValueError as e:
        log.warning("projects state %s is not valid JSON: %s", path, e)
        return {}
    return data if isinstance(data, dict) else {}


def _clean(ov: object) -> dict[str, str]:
    return {k: v for k, v in ov.items() if _key_ok(k, v)} if isinstance(ov, dict) else {}


def _is_first(name: str | None) -> bool:
    return not name or name == roots()[0]["name"]


def load(path: Path | None = None, name: str | None = None) -> dict[str, str]:
    """The overrides of root ``name`` (None = the first root)."""
    data = _read(path or state_path())
    if _is_first(name):
        return _clean(data.get("overrides"))
    others = data.get("roots")
    return _clean(others.get(name)) if isinstance(others, dict) else {}


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.panescope-{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        try:
            view = memoryview(data)
            while view:
                n = os.write(fd, view)
                view = view[n:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def _clear_caches() -> None:
    from . import classify
    classify.clear_cache()


def set_override(rel: str, kind: str, *, path: Path | None = None, root: Path | None = None,
                 name: str | None = None) -> dict[str, str]:
    """Set (or with ``kind == "auto"`` delete) one override of root ``name`` (None = the
    first); returns that root's new map. The caller has already checked that ``rel`` is
    an entry and ``kind`` fits its level. Other roots' maps are kept as they are."""
    if kind != "auto" and not _key_ok(rel, kind):
        raise ValueError(f"override {kind!r} not allowed for {rel!r}")
    path = path or state_path()
    root = root or Path(root_named(name)["path"])
    with _lock:
        ov = load(path, name)
        if kind == "auto":
            ov.pop(rel, None)
        else:
            ov[rel] = kind
        kept = {}
        for k, v in sorted(ov.items()):
            try:
                # one on a drive marked as slow is kept unchecked: the check would touch the drive
                if (os.path.isabs(root) and slowio.drive_of(os.fspath(root / k))) or (root / k).is_dir():
                    kept[k] = v
            except OSError:
                pass
        data = _read(path)
        out = {"v": 1, "overrides": _clean(data.get("overrides"))}
        others = {n: _clean(m) for n, m in (data.get("roots") or {}).items()} \
            if isinstance(data.get("roots"), dict) else {}
        if _is_first(name):
            out["overrides"] = kept
        else:
            others[name] = kept
        others = {n: m for n, m in others.items() if m}
        if others:
            out["roots"] = others
        _atomic_write(path, (json.dumps(out, indent=1, sort_keys=True) + "\n").encode())
        _clear_caches()
        return kept
