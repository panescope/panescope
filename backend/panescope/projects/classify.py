"""D57 — the one classifier of the projects root, shared with D22 and D31.

* **Markers** (any one makes a *project*): ``.git`` (dir or file), a name starting
  with ``README``, and the names in ``MARKER_NAMES``.
* **Guess** per top-level entry (dirs and symlinks to dirs; dot entries and plain
  files are not listed): marker → ``project``; else ≥ 1 non-dot child dir with a
  marker → ``collection`` (its non-dot child dirs are listed: marker → project,
  else folder); else ``folder``.
* **Overrides** (``overrides.py``) are applied on top: top level
  ``project | collection | hidden``, children of a collection ``project | hidden``.
* The classification of a root is cached ``CACHE_TTL`` (10 s); ``clear_cache()``
  drops it (override writes) and bumps ``generation()`` so other caches keyed on
  project mapping (the tmux model's D22 cache, the recorder's D31 cache) refresh.

Everything here is blocking and cheap (one ``scandir`` per entry, ≈ 30 for
``~/Projects``); it is called from the event loop (tmux model refresh) and from
threads (sampler, recorder, executor), hence the lock.
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..files.paths import projects_root, roots

MARKER_NAMES = ("CLAUDE.md", "AGENTS.md", "pyproject.toml", "setup.py", "requirements.txt",
                "package.json", "Makefile", "Cargo.toml", "go.mod", "docker-compose.yml",
                "docker-compose.yaml", "compose.yml", "compose.yaml")
# The full list as D22 used to expose it (README* is matched by prefix).
PROJECT_MARKERS = (".git", *MARKER_NAMES)
_MARKER_SET = frozenset(PROJECT_MARKERS)
README_ORDER = ("README.md", "README.rst", "README")
CACHE_TTL = 10.0

TOP_KINDS = ("project", "collection", "hidden")
CHILD_KINDS = ("project", "hidden")


@dataclass
class Entry:
    path: str                     # relative to the root, e.g. "Teaching/ml101"
    name: str
    guess: str                    # project | collection | folder
    kind: str                     # after the override
    override: str | None
    symlink: bool
    mtime: float
    markers: list[str]
    readme: str | None            # relative path
    claude_md: str | None         # relative path
    parent: str | None = None     # set on children of a collection
    children: list["Entry"] = field(default_factory=list)

    @property
    def hidden(self) -> bool:
        return self.override == "hidden"

    @property
    def has_git(self) -> bool:
        return ".git" in self.markers


@dataclass
class Classification:
    root: Path
    entries: list[Entry]              # top level, sorted by name (case-insensitive)
    by_path: dict[str, Entry]         # every entry, top level and children
    ts: float


# --- scanning -------------------------------------------------------------------------

def _scan_dir(p: Path) -> tuple[list[str], list[str]]:
    """(names of marker entries, non-dot child dir names) of ``p``; ([], []) on errors."""
    markers: list[str] = []
    dirs: list[str] = []
    try:
        with os.scandir(p) as it:
            for e in it:
                n = e.name
                if n in _MARKER_SET or n.startswith("README"):
                    markers.append(n)
                if not n.startswith("."):
                    try:
                        if e.is_dir():
                            dirs.append(n)
                    except OSError:
                        pass
    except OSError:
        pass
    return markers, dirs


def _sorted_markers(names: list[str]) -> list[str]:
    fixed = [m for m in PROJECT_MARKERS if m in names]
    return fixed + sorted(n for n in names if n.startswith("README"))


def marker_names(p: Path) -> list[str]:
    return _sorted_markers(_scan_dir(p)[0])


def has_marker(p: Path) -> bool:
    return bool(_scan_dir(p)[0])


def guess_is_collection(p: Path) -> bool:
    """The pure guess: no marker itself, ≥ 1 non-dot child dir with a marker."""
    markers, dirs = _scan_dir(p)
    if markers:
        return False
    return any(has_marker(p / d) for d in dirs)


def _pick(names: list[str], order: tuple[str, ...], p: Path, prefix: str | None = None) -> str | None:
    cands = [n for n in order if n in names]
    if prefix:
        cands += sorted(n for n in names if n.startswith(prefix) and n not in order)
    for n in cands:
        try:
            if (p / n).is_file():
                return n
        except OSError:
            pass
    return None


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def _entry(root: Path, rel: str, name: str, markers: list[str], guess: str, *,
           symlink: bool, parent: str | None = None) -> Entry:
    p = root / rel
    readme = _pick(markers, README_ORDER, p, prefix="README")
    claude = _pick(markers, ("CLAUDE.md", "AGENTS.md"), p)
    return Entry(path=rel, name=name, guess=guess, kind=guess, override=None, symlink=symlink,
                 mtime=_mtime(p), markers=_sorted_markers(markers),
                 readme=f"{rel}/{readme}" if readme else None,
                 claude_md=f"{rel}/{claude}" if claude else None, parent=parent)


def _is_link(p: Path) -> bool:
    try:
        return p.is_symlink()
    except OSError:
        return False


def build(root: Path, overrides: dict[str, str] | None = None) -> Classification:
    """Classify ``root`` (uncached). ``overrides``: {rel path: kind}."""
    ov = overrides or {}
    entries: list[Entry] = []
    by_path: dict[str, Entry] = {}
    try:
        with os.scandir(root) as it:
            top = []
            for e in it:
                if e.name.startswith("."):
                    continue
                try:
                    if not e.is_dir():   # follows symlinks: links to dirs count, broken links don't
                        continue
                    top.append((e.name, e.is_symlink()))
                except OSError:
                    continue
    except OSError:
        top = []
    for name, link in top:
        p = root / name
        markers, dirs = _scan_dir(p)
        child_markers = {} if markers and ov.get(name) != "collection" else {
            d: _scan_dir(p / d)[0] for d in dirs}
        if markers:
            guess = "project"
        elif any(child_markers.values()):
            guess = "collection"
        else:
            guess = "folder"
        ent = _entry(root, name, name, markers, guess, symlink=link)
        o = ov.get(name)
        if o in TOP_KINDS:
            ent.override = o
            if o != "hidden":
                ent.kind = o
        if ent.kind == "collection":
            for d in sorted(dirs, key=lambda s: (s.lower(), s)):
                rel = f"{name}/{d}"
                cm = child_markers.get(d, [])
                ch = _entry(root, rel, d, cm, "project" if cm else "folder",
                            symlink=_is_link(p / d), parent=name)
                co = ov.get(rel)
                if co in CHILD_KINDS:
                    ch.override = co
                    if co != "hidden":
                        ch.kind = co
                ent.children.append(ch)
                by_path[rel] = ch
        entries.append(ent)
        by_path[name] = ent
    entries.sort(key=lambda x: (x.name.lower(), x.name))
    return Classification(root=root, entries=entries, by_path=by_path, ts=time.time())


# --- cache ----------------------------------------------------------------------------

_lock = threading.RLock()
_cache: dict[str, tuple[float, Classification]] = {}
_generation = 0


def clear_cache() -> None:
    """Drop cached classifications; bump the generation (D22/D31 caches follow)."""
    global _generation
    with _lock:
        _cache.clear()
        _generation += 1


def generation() -> int:
    return _generation


def _same_root(a: Path, b: Path) -> bool:
    if a == b:
        return True
    try:
        return os.path.realpath(a) == os.path.realpath(b)
    except OSError:
        return False


def configured_root(root: Path) -> dict | None:
    """The configured root (``{name, path}``) that ``root`` is, else None."""
    for r in roots():
        if _same_root(root, Path(r["path"])):
            return r
    return None


def classification(root: Path | None = None) -> Classification:
    """The cached classification of ``root`` (default: ``projects_root()``). Overrides
    apply only to configured projects roots (each has its own, keyed by relative path)."""
    root = projects_root() if root is None else Path(root)
    key = os.fspath(root)
    now = time.monotonic()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_TTL:
            return hit[1]
        ov = None
        conf = configured_root(root)
        if conf is not None:
            from . import overrides
            ov = overrides.load(name=conf["name"])
        cls = build(root, ov)
        _cache[key] = (time.monotonic(), cls)
        if len(_cache) > 64:
            for k in [k for k, v in _cache.items() if now - v[0] >= CACHE_TTL]:
                del _cache[k]
        return cls


# --- D22 / D31 ------------------------------------------------------------------------

def is_collection(p: Path) -> bool:
    """Effective collection test for a directory. A top-level entry of a classified root
    (the configured one, or ``p``'s parent) uses the classification (overrides
    included); any other directory gets the pure guess."""
    p = Path(p)
    try:
        cls = classification(p.parent)
    except OSError:
        return guess_is_collection(p)
    ent = cls.by_path.get(p.name)
    if ent is None or ent.parent is not None:
        return guess_is_collection(p)
    return ent.kind == "collection"


def project_of(cwd: str, root: Path | None = None) -> dict | None:
    """D22: the project a directory belongs to, ``{name, path, root}`` (name = relative
    path, path = absolute lexical ``root/name``, root = the configured root's name or
    None); None outside the root(s) or for a root itself. Without ``root`` every
    configured root is tried, deepest first (P19).
    """
    if not cwd:
        return None
    if root is not None:
        pj = _project_in(cwd, Path(root))
        if pj is not None:
            conf = configured_root(Path(root))
            pj["root"] = conf["name"] if conf else None
        return pj
    for r in sorted(roots(), key=lambda r: len(r["path"]), reverse=True):
        pj = _project_in(cwd, Path(r["path"]))
        if pj is not None:
            pj["root"] = r["name"]
            return pj
    return None


def _project_in(cwd: str, root: Path) -> dict | None:
    """``project_of`` for one root.

    First component below the root; if that entry is (effectively) a collection and the
    second component is a non-dot directory, the project is ``first/second``. Entries
    the classification does not list (dot dirs, a dir created < 10 s ago) map to the
    first component, as before."""
    p = Path(cwd)
    try:
        rel = p.relative_to(root)
    except ValueError:
        try:
            rel = Path(os.path.realpath(cwd)).relative_to(os.path.realpath(root))
        except ValueError:
            return None
    parts = rel.parts
    if not parts:
        return None
    first = root / parts[0]
    ent = classification(root).by_path.get(parts[0])
    if ent is None:
        try:
            if not first.is_dir():
                return None
        except OSError:
            return None
        return {"name": parts[0], "path": str(first)}
    if (len(parts) >= 2 and ent.kind == "collection" and not parts[1].startswith(".")
            and (first / parts[1]).is_dir()):
        return {"name": f"{parts[0]}/{parts[1]}", "path": str(first / parts[1])}
    return {"name": parts[0], "path": str(first)}
