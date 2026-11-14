"""D48/D49 — one root, relative paths, server-side confinement.

Client paths are relative to the projects root, POSIX, ``""`` = the root. A path is
either accepted exactly as given or refused (``PathError`` → 422); nothing is ever
normalised. Because ``..`` cannot be expressed, the only way out of the root is a
symlink that already lives inside it (followed by design, D49).
"""
from __future__ import annotations

import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from .. import config

MAX_COMPONENT = 255   # bytes, UTF-8
MAX_PATH = 4096       # bytes, UTF-8
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_TEMP_NAME = re.compile(r"\.panescope-[^/]*\.tmp$")


class PathError(ValueError):
    """An invalid client path or name (→ 422)."""


class UnknownRoot(PathError):
    """A ``root`` name that is not configured (→ 404)."""


_ROOT: ContextVar[str | None] = ContextVar("panescope_projects_root", default=None)


def roots() -> list[dict]:
    """``[{name, path}]`` from ``[projects] roots`` (P19); the first is the default."""
    return config.value("projects.roots")


def root_named(name: str | None) -> dict:
    """The configured root called ``name``; ``None`` / ``""`` = the first. UnknownRoot otherwise."""
    rs = roots()
    if not name:
        return rs[0]
    for r in rs:
        if r["name"] == name:
            return r
    raise UnknownRoot("unknown projects root")


def projects_root() -> Path:
    """The selected projects root (``use_root``), else the first configured one.

    Resolved on every call (cheap), so tests can point it at a ``tmp_path`` with
    ``monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", …)``.
    Returned as given (absolute, lexical; not realpath'd: the root itself may be a link).
    """
    return Path(root_named(_ROOT.get())["path"])


def current_root_name() -> str:
    return root_named(_ROOT.get())["name"]


@contextmanager
def use_root(name: str | None):
    """Select the root for ``projects_root()`` in this context (validated first)."""
    root_named(name)
    token = _ROOT.set(name or None)
    try:
        yield
    finally:
        _ROOT.reset(token)


def call_in_root(name: str | None, fn, /, *args, **kw):
    """``fn(*args, **kw)`` with ``name`` selected — for executor threads, which do not
    inherit the caller's context."""
    with use_root(name):
        return fn(*args, **kw)


def root_of_path(path: str) -> tuple[dict, str] | None:
    """(root, rel) for an absolute lexical path inside a configured root; the deepest
    root wins when roots nest. None outside every root."""
    best = None
    for r in roots():
        base = r["path"].rstrip("/") or "/"
        if path == base:
            rel = ""
        elif path.startswith(base.rstrip("/") + "/"):
            rel = path[len(base.rstrip("/")) + 1:]
        else:
            continue
        if best is None or len(base) > len(best[0]["path"]):
            best = (r, rel)
    return best


def validate_rel(rel: str) -> str:
    """Return ``rel`` unchanged if it is a valid relative path (D48), else raise PathError."""
    if not isinstance(rel, str):
        raise PathError("path must be a string")
    if rel == "":
        return rel
    if _CONTROL.search(rel):
        raise PathError("path contains a control character")
    try:
        total = len(rel.encode("utf-8"))
    except UnicodeEncodeError:
        raise PathError("path is not valid UTF-8") from None
    if total > MAX_PATH:
        raise PathError(f"path longer than {MAX_PATH} bytes")
    if rel.startswith("/"):
        raise PathError("path must be relative to the projects root")
    for part in rel.split("/"):
        if part == "":
            raise PathError("path has an empty component")
        if part in (".", ".."):
            raise PathError("path has a '.' or '..' component")
        if len(part.encode("utf-8")) > MAX_COMPONENT:
            raise PathError(f"path component longer than {MAX_COMPONENT} bytes")
    return rel


def name_ok(name: str) -> str:
    """Validate a single new name (D54: upload, mkdir). Return it unchanged or raise PathError."""
    if not isinstance(name, str) or name == "":
        raise PathError("name is empty")
    if "/" in name:
        raise PathError("name may not contain '/'")
    validate_rel(name)  # control chars, '.', '..', length
    if _TEMP_NAME.search(name):
        raise PathError("name may not end in '.panescope-*.tmp' (reserved for temp files)")
    return name


def resolve(rel: str) -> Path:
    """Lexical ``root / rel`` (validated); the filesystem is not touched."""
    validate_rel(rel)
    root = projects_root()
    return root / rel if rel else root


def real(rel: str) -> Path:
    """The real path of ``rel`` (every symlink followed, D49)."""
    return Path(os.path.realpath(resolve(rel)))


def is_git_internal(rel: str) -> bool:
    """True when a component is exactly ``.git`` (writes there are refused, D49)."""
    return ".git" in rel.split("/") if rel else False


def parent_rel(rel: str) -> str:
    return rel.rsplit("/", 1)[0] if "/" in rel else ""


def last_component(rel: str) -> str:
    return rel.rsplit("/", 1)[-1]


def is_outside(p: Path | str) -> bool:
    """True when a real path is outside the (real) root."""
    root = os.path.realpath(projects_root())
    s = os.fspath(p)
    return not (s == root or s.startswith(root.rstrip("/") + "/"))
