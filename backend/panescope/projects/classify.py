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

import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .. import slowio
from ..files.paths import projects_root, roots

log = logging.getLogger("panescope.projects")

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
    drive: str | None = None      # the drive marked as slow it lies on ([storage] slow)
    no_answer: bool = False       # that drive did not answer: the entry is a name only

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
    drive: str | None = None          # the root lies on this drive marked as slow
    no_answer: bool = False           # ... which has not answered yet: no entries


# --- scanning -------------------------------------------------------------------------

def _scan_dir(p: Path, inside: str | None = None) -> tuple[list[str], list[str], dict[str, tuple[str, bool]]]:
    """(names of marker entries, non-dot child dir names, the children that lead onto a drive marked as slow
    other than ``inside``: {name: (drive, is a link)}) of ``p``; ([], [], {}) on errors. Such a child is never
    touched (found by ``slowio.reach``, as ``build`` finds its entries): a folder by its name, of unknown content
    (no markers of its own), a marker if its name is one. ``p`` itself on such a drive: not touched, ([], [], {})."""
    markers: list[str] = []
    dirs: list[str] = []
    slow: dict[str, tuple[str, bool]] = {}
    mk = slowio.marked()
    walked = None
    if mk is not None:
        hit, walked = slowio.reach(os.path.abspath(p), mk)
        if hit is not None and hit != inside:
            return markers, dirs, slow
    try:
        with os.scandir(p) as it:
            for e in it:
                n = e.name
                if n in _MARKER_SET or n.startswith("README"):
                    markers.append(n)
                if walked is not None and (hit := _slow_child(e, mk, walked)) is not None and hit[0] != inside:
                    slow[n] = hit
                    if not n.startswith("."):
                        dirs.append(n)
                    continue
                if not n.startswith("."):
                    try:
                        if e.is_dir():
                            dirs.append(n)
                    except OSError:
                        pass
    except OSError:
        pass
    return markers, dirs, slow


def _sorted_markers(names: list[str]) -> list[str]:
    fixed = [m for m in PROJECT_MARKERS if m in names]
    return fixed + sorted(n for n in names if n.startswith("README"))


def marker_names(p: Path) -> list[str]:
    return _sorted_markers(_scan_dir(p)[0])


def has_marker(p: Path) -> bool:
    return bool(_scan_dir(p)[0])


def guess_is_collection(p: Path) -> bool:
    """The pure guess: no marker itself, ≥ 1 non-dot child dir with a marker."""
    markers, dirs, slow = _scan_dir(p)
    if markers:
        return False
    return any(has_marker(p / d) for d in dirs if d not in slow)


def _pick(names: list[str], order: tuple[str, ...], p: Path, prefix: str | None = None,
          skip=()) -> str | None:
    cands = [n for n in order if n in names]
    if prefix:
        cands += sorted(n for n in names if n.startswith(prefix) and n not in order)
    for n in cands:
        if n in skip:   # leads onto a drive marked as slow: never looked at
            continue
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
           symlink: bool, parent: str | None = None, skip=()) -> Entry:
    p = root / rel
    readme = _pick(markers, README_ORDER, p, prefix="README", skip=skip)
    claude = _pick(markers, ("CLAUDE.md", "AGENTS.md"), p, skip=skip)
    return Entry(path=rel, name=name, guess=guess, kind=guess, override=None, symlink=symlink,
                 mtime=_mtime(p), markers=_sorted_markers(markers),
                 readme=f"{rel}/{readme}" if readme else None,
                 claude_md=f"{rel}/{claude}" if claude else None, parent=parent)


def _is_link(p: Path) -> bool:
    try:
        return p.is_symlink()
    except OSError:
        return False


def _top(root: Path, name: str, link: bool, ov: dict[str, str], drive: str | None = None) -> Entry:
    """One top-level entry with its children (touches the entry's folder)."""
    p = root / name
    markers, dirs, slow = _scan_dir(p, drive)
    kids = {} if markers and ov.get(name) != "collection" else {
        d: ([], [], {}) if d in slow else _scan_dir(p / d, drive) for d in dirs}
    child_markers = {d: k[0] for d, k in kids.items()}
    if markers:
        guess = "project"
    elif any(child_markers.values()):
        guess = "collection"
    else:
        guess = "folder"
    ent = _entry(root, name, name, markers, guess, symlink=link, skip=slow)
    ent.drive = drive
    _apply(ent, ov.get(name), TOP_KINDS)
    if ent.kind == "collection":
        for d in sorted(dirs, key=lambda s: (s.lower(), s)):
            rel = f"{name}/{d}"
            if d in slow:   # a name only: never touched here
                ch = Entry(path=rel, name=d, guess="folder", kind="folder", override=None, symlink=slow[d][1],
                           mtime=0.0, markers=[], readme=None, claude_md=None, parent=name, drive=slow[d][0])
                _apply(ch, ov.get(rel), CHILD_KINDS)
                ent.children.append(ch)
                continue
            cm = child_markers.get(d, [])
            ch = _entry(root, rel, d, cm, "project" if cm else "folder",
                        symlink=_is_link(p / d), parent=name, skip=kids.get(d, ([], [], {}))[2])
            ch.drive = drive
            _apply(ch, ov.get(rel), CHILD_KINDS)
            ent.children.append(ch)
    return ent


def _apply(ent: Entry, o: str | None, kinds: tuple[str, ...]) -> None:
    if o in kinds:
        ent.override = o
        if o != "hidden":
            ent.kind = o


def build(root: Path, overrides: dict[str, str] | None = None, *, inside: str | None = None) -> Classification:
    """Classify ``root`` (uncached). ``overrides``: {rel path: kind}. A top-level entry that leads onto a
    drive marked as slow (a mount point of it, a link into it) other than ``inside`` (the drive whose pool
    this runs in) is not touched here: it is read in that drive's pool (``_slow_top``) and is a name only
    until it answers."""
    ov = overrides or {}
    mk = slowio.marked()
    walked = slowio.reach(os.fspath(root), mk)[1] if mk is not None and os.path.isabs(root) else os.fspath(root)
    entries: list[Entry] = []
    by_path: dict[str, Entry] = {}
    try:
        with os.scandir(root) as it:
            top = []
            for e in it:
                if e.name.startswith("."):
                    continue
                if mk is not None and (hit := _slow_child(e, mk, walked)) is not None and hit[0] != inside:
                    top.append((e.name, hit[1], hit[0]))
                    continue
                try:
                    if not e.is_dir():   # follows symlinks: links to dirs count, broken links don't
                        continue
                    top.append((e.name, e.is_symlink(), inside))
                except OSError:
                    continue
    except OSError:
        top = []
    for name, link, drive in top:
        ent = _top(root, name, link, ov, drive) if drive == inside else _slow_top(root, name, link, ov, drive)
        if ent is None:
            continue
        for ch in ent.children:
            by_path[ch.path] = ch
        entries.append(ent)
        by_path[name] = ent
    entries.sort(key=lambda x: (x.name.lower(), x.name))
    return Classification(root=root, entries=entries, by_path=by_path, ts=time.time(), drive=inside)


def _slow_child(e: os.DirEntry, mk, walked: str) -> tuple[str, bool] | None:
    """(drive, is a link) for an entry that leads onto a marked drive, found without touching it."""
    child = f"{walked.rstrip('/')}/{e.name}"
    if (d := mk.test(child)) is not None:
        return d, False
    try:
        if not e.is_symlink():
            return None
    except OSError:
        return None
    d = slowio.walk(child, mk).drive   # a loop and no drive: ordinary (the kernel gives up on it, ELOOP)
    return None if d is None else (d, True)


# --- entries and roots on a drive marked as slow ------------------------------------------
# Read in the drive's pool (``slowio``), never waited for here: what answered is kept SLOW_TTL seconds and
# used by the next classification; meanwhile the entry is a name only (``no_answer``). A route that wants
# the answer waits for ``pending()`` itself, under the pool's limit.

SLOW_TTL = 60.0
_slow_lock = threading.Lock()
_slow_done: dict[tuple, tuple[float, object]] = {}
_slow_jobs: dict[tuple, object] = {}   # concurrent futures still running


def _in_pool(key: tuple, drive: str, fn, *args) -> object | None:
    """The fresh answer of ``fn(*args)`` in ``drive``'s pool for ``key``, or None after starting it there
    (once: a running one is not started again; a full pool starts nothing)."""
    now = time.monotonic()
    with _slow_lock:
        hit = _slow_done.get(key)
        if hit is not None and now - hit[0] < SLOW_TTL:
            return hit[1]
        if key in _slow_jobs:
            return None

    def job():
        try:
            res = fn(*args)
        except Exception as e:   # an error there: the name only, tried again next time
            log.info("could not read %s on the slow drive %s: %s", key[1:], drive, e)
            res = None
        with _slow_lock:
            _slow_jobs.pop(key, None)
            if res is not None:
                _slow_done[key] = (time.monotonic(), res)
                if len(_slow_done) > 256:
                    _slow_done.clear()
        with _lock:
            _cache.pop(key[1], None)   # the root's classification takes the answer next time
        return res
    with _slow_lock:
        if key in _slow_jobs:
            return None
        cf = slowio.submit(drive, job)
        if cf is not None:
            _slow_jobs[key] = cf
    return None


def _slow_top(root: Path, name: str, link: bool, ov: dict[str, str], drive: str) -> Entry:
    ent = _in_pool(("top", os.fspath(root), name, tuple(sorted(ov.items()))), drive, _top, root, name, link, ov, drive)
    if isinstance(ent, Entry):
        return ent
    ent = Entry(path=name, name=name, guess="folder", kind="folder", override=None, symlink=link, mtime=0.0,
                markers=[], readme=None, claude_md=None, drive=drive, no_answer=True)
    _apply(ent, ov.get(name), TOP_KINDS)
    return ent


def pending() -> list:
    """The reads on marked drives still running (concurrent futures)."""
    with _slow_lock:
        return list(_slow_jobs.values())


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
    with _slow_lock:
        _slow_done.clear()


def generation() -> int:
    return _generation


def _same_root(a: Path, b: Path) -> bool:
    if a == b:
        return True
    try:   # a root on a marked drive: its walked form (realpath would touch the drive)
        return slowio.realpath(os.fspath(a)) == slowio.realpath(os.fspath(b))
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
    mk = slowio.marked()
    if mk is not None and os.path.isabs(key) and (d := slowio.reach(key, mk)[0]) is not None:
        return _slow_root(root, d)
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


def _build_configured(root: Path, drive: str) -> Classification:
    ov = None
    conf = configured_root(root)
    if conf is not None:
        from . import overrides
        ov = overrides.load(name=conf["name"])
    return build(root, ov, inside=drive)


def _slow_root(root: Path, drive: str) -> Classification:
    """A root on a marked drive: classified in that drive's pool; no entries until it answers."""
    cls = _in_pool(("root", os.fspath(root)), drive, _build_configured, root, drive)
    if isinstance(cls, Classification):
        return cls
    return Classification(root=root, entries=[], by_path={}, ts=time.time(), drive=drive, no_answer=True)


# --- D22 / D31 ------------------------------------------------------------------------

def is_collection(p: Path) -> bool:
    """Effective collection test for a directory. A top-level entry of a classified root
    (the configured one, or ``p``'s parent) uses the classification (overrides
    included); any other directory gets the pure guess."""
    p = Path(p)
    try:
        cls = classification(p.parent)
    except OSError:
        return _guess_unless_slow(p)
    ent = cls.by_path.get(p.name)
    if ent is None or ent.parent is not None:
        return _guess_unless_slow(p)
    return ent.kind == "collection"


def _slow(p: Path | str) -> bool:
    """``p`` leads onto a drive marked as slow (found without touching it)."""
    return os.path.isabs(p) and slowio.drive_of(os.fspath(p)) is not None


def _guess_unless_slow(p: Path) -> bool:
    return False if _slow(p) else guess_is_collection(p)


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
        if _slow(cwd):
            return None
        try:
            # a root on a marked drive: its walked form; the real cwd (not on one) is never below it
            rel = Path(slowio.realpath(cwd)).relative_to(slowio.realpath(os.fspath(root)))
        except ValueError:
            return None
    parts = rel.parts
    if not parts:
        return None
    first = root / parts[0]
    ent = classification(root).by_path.get(parts[0])
    if ent is None:
        try:
            if not _slow(first) and not first.is_dir():
                return None
        except OSError:
            return None
        return {"name": parts[0], "path": str(first)}
    if (len(parts) >= 2 and ent.kind == "collection" and not parts[1].startswith(".")
            and not _slow(first / parts[1]) and (first / parts[1]).is_dir()):
        return {"name": f"{parts[0]}/{parts[1]}", "path": str(first / parts[1])}
    return {"name": parts[0], "path": str(first)}
