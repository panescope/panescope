"""Builds ``ProjectsList`` / ``ProjectDetail`` from the
classification (D57), git (D58), the tmux model, LiveTop and docker (D59).

Sources are injected (``Sources``) so tests use fakes; ``sources_from_app`` wires the
running app: panes from the ``TmuxModel`` (none → ``[]``), processes from the
the recorder's ``LiveTop`` (recorder disabled → ``procs: null``), containers from
``docker.default()``. Nothing here starts a background task (D63).
"""
from __future__ import annotations

import asyncio
import os
import pwd
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .. import slowio
from ..files.paths import UnknownRoot, root_named, roots
from . import classify, docker, git

TOP_PROCS = 10


def backend_user() -> str:
    try:
        return pwd.getpwuid(os.geteuid()).pw_name
    except KeyError:
        return str(os.geteuid())


@dataclass
class Sources:
    panes: Callable[[], list[dict]] = lambda: []
    # blocking; LiveProc dicts (the recorder's type). None = process data unavailable
    procs: Callable[[], list[dict]] | None = None
    containers: docker.Containers = field(default_factory=docker.default)
    me: str = field(default_factory=backend_user)


class NotFound(Exception):
    pass


# --- linking ------------------------------------------------------------------------------

def _pane_links(panes: list[dict]) -> dict[str, list[dict]]:
    """{absolute project path: [PaneLink]} — D22 (classify-aware, every root) on each pane's cwd."""
    out: dict[str, list[dict]] = {}
    for p in panes:
        cwd = p.get("cwd") or ""
        proj = classify.project_of(cwd) if cwd else None
        if not proj:
            continue
        link = {"id": p.get("id", ""), "target": p.get("target", ""), "kind": p.get("kind") or "other",
                "status": p.get("status") or "unknown", "cwd": cwd}
        if p.get("server") is not None:   # a pane of another server than the default
            link["server"] = p["server"]
        out.setdefault(proj["path"], []).append(link)
    return out


def _proc_groups(procs: list[dict], me: str) -> dict[str, list[dict]]:
    """{project rel path: [LiveProc]} — D59: guessed projects of other users are skipped."""
    out: dict[str, list[dict]] = {}
    for p in procs:
        pj = p.get("project")
        if not pj or not pj.get("name"):
            continue
        if pj.get("guessed") and p.get("user") != me:
            continue
        out.setdefault(pj["name"], []).append(p)
    return out


def _summary(procs: list[dict], gpu_known: bool) -> dict:
    gpu = [p["gpu_mem"] for p in procs if p.get("gpu_mem") is not None]
    return {"count": len(procs), "cpu": round(sum(p.get("cpu") or 0.0 for p in procs), 2),
            "rss": sum(p.get("rss") or 0 for p in procs),
            "gpu_mem": sum(gpu) if (gpu or gpu_known) else None}


# --- building -------------------------------------------------------------------------------

def _entry_dict(e: classify.Entry, r: dict, ctx: dict, *, hidden: bool, children: bool = True) -> dict:
    abs_path = os.path.join(r["path"], e.path)
    procs = ctx["procs"]
    d = {
        "root": r["name"],
        "path": e.path, "name": e.name, "kind": e.kind, "guess": e.guess, "override": e.override,
        "hidden": e.hidden, "symlink": e.symlink, "mtime": e.mtime, "markers": list(e.markers),
        "readme": e.readme, "claude_md": e.claude_md,
        "git": ctx["git"].get(abs_path),
        "panes": ctx["panes"].get(abs_path, []),
        "procs": None if procs is None else _summary(procs.get(_proc_key(r, e.path), []), ctx["gpu_known"]),
        # an entry on a marked drive is matched by its walked path, as docker's wd is: realpath would touch it
        "containers": docker.Containers.match(ctx["containers"], slowio.realpath(abs_path)),
    }
    if e.no_answer:
        d["no_answer"] = e.drive
    if e.kind == "collection" and children:
        d["children"] = [_entry_dict(c, r, ctx, hidden=hidden) for c in e.children
                         if hidden or not c.hidden]
    return d


def _proc_key(r: dict, rel: str) -> str:
    """The recorder's project name of ``rel`` in root ``r`` (``scan.proc_project_name``)."""
    return rel if r["name"] == roots()[0]["name"] else f"{r['name']}:{rel}"


def _shown(cls: classify.Classification, hidden: bool) -> list[classify.Entry]:
    out = []
    for e in cls.entries:
        if e.hidden and not hidden:
            continue
        out.append(e)
        if e.kind == "collection":
            out.extend(c for c in e.children if hidden or not c.hidden)
    return out


async def _context(repos: list[str], src: Sources, started: dict[str, asyncio.Task] | None = None) -> dict:
    """``repos``: absolute paths of the entries whose git summary is needed; ``started``: summaries already
    running (their results are used, and each of them is waited for)."""
    started = started or {}

    async def git_all() -> dict:
        res = await asyncio.gather(*(started.get(p) or git.summary(p) for p in repos))
        await asyncio.gather(*(t for p, t in started.items() if p not in repos))
        return dict(zip(repos, res))

    async def procs() -> list[dict] | None:
        if src.procs is None:
            return None
        try:
            return await asyncio.to_thread(src.procs)
        except Exception:
            return None

    def panes() -> dict:
        try:
            pl = list(src.panes() or [])
        except Exception:
            pl = []
        return _pane_links(pl)

    g, pr, cont, pn = await asyncio.gather(git_all(), procs(), src.containers.items(),
                                           asyncio.to_thread(panes))
    return {"git": g, "procs": None if pr is None else _proc_groups(pr, src.me),
            "raw_procs": pr, "gpu_known": bool(pr) and any(p.get("gpu_mem") is not None for p in pr),
            "containers": cont, "panes": pn}


async def _classified(rs: list[dict] | None = None, waiting=None) -> list[tuple[dict, classify.Classification]]:
    """Every root's classification (or ``rs``'). Parts on a drive marked as slow are read in its pool
    (``classify``): when one is still being read, the route waits for it until it has had the pool's limit,
    then classifies again; what has not answered by then is a name only (``no_answer``). A read already past
    the limit, or on a drive whose pool is stuck, is not waited for: the answer comes at once. ``waiting``
    is called with the first classification before such a wait (work that can go on meanwhile)."""
    rs = roots() if rs is None else rs

    async def once():
        return await asyncio.gather(*(asyncio.to_thread(classify.classification, Path(r["path"])) for r in rs))
    clss = await once()
    if any(c.no_answer or any(e.no_answer for e in c.entries) for c in clss):
        jobs, left = slowio.young(classify.pending())
        if jobs:
            if waiting is not None:
                waiting(list(zip(rs, clss)))
            await slowio.wait_all(jobs, left)
            clss = await once()
    return list(zip(rs, clss))


def _git_paths(r: dict, entries) -> list[str]:
    """The entries whose git summary is read: never one on a marked drive (git there could wait without end).
    One elsewhere from which git could reach such a drive starts no git either (``git.run_git``): its
    ``git`` is null, as here."""
    return [os.path.join(r["path"], e.path) for e in entries if e.has_git and not e.drive]


async def build_list(src: Sources, *, hidden: bool = False) -> dict:
    """All roots' entries (P19), each with ``root`` (its name); ``root`` at the top
    level stays the first root's path for older clients."""
    started: dict[str, asyncio.Task] = {}

    def waiting(first) -> None:   # the repos known so far get their git while the drive's reads are waited for
        for p in (p for r, cls in first for p in _git_paths(r, _shown(cls, hidden))):
            started.setdefault(p, asyncio.ensure_future(git.summary(p)))
    pairs = await _classified(waiting=waiting)
    repos = [p for r, cls in pairs for p in _git_paths(r, _shown(cls, hidden))]
    ctx = await _context(repos, src, started)
    return {"ts": round(time.time(), 3), "root": pairs[0][0]["path"],
            "roots": [{"name": r["name"], "path": r["path"], **({"no_answer": c.drive} if c.no_answer else {})}
                      for r, c in pairs],
            "entries": [_entry_dict(e, r, ctx, hidden=hidden)
                        for r, cls in pairs for e in cls.entries if hidden or not e.hidden]}


async def build_detail(src: Sources, path: str, root: str | None = None) -> dict:
    """``path`` must be an exact entry of root ``root``'s classification (else NotFound):
    client input never reaches the filesystem otherwise. ``root`` None = the first."""
    try:
        r = root_named(root)
    except UnknownRoot:
        raise NotFound(root) from None
    cls = (await _classified([r]))[0][1]
    e = cls.by_path.get(path) if isinstance(path, str) else None
    if e is None:
        raise NotFound(path)
    entries = [e, *e.children] if e.kind == "collection" else [e]
    abs_path = os.path.join(r["path"], e.path)
    ctx = await _context(_git_paths(r, entries), src)
    commits: list[dict] = []
    changes: list[dict] = []
    truncated = False
    if e.has_git and not e.drive:
        det = await git.detail(abs_path)
        if det is not None and "error" not in det:
            commits, changes, truncated = det["commits"], det["changes"], det["changes_truncated"]
            ctx["git"][abs_path] = det["summary"]
    d = _entry_dict(e, r, ctx, hidden=True)
    mine = (ctx["procs"] or {}).get(_proc_key(r, e.path), [])
    d.update(commits=commits, changes=changes, changes_truncated=truncated,
             top_procs=sorted(mine, key=lambda p: p.get("cpu") or 0.0, reverse=True)[:TOP_PROCS])
    return d


# --- app wiring ------------------------------------------------------------------------------

def sources_from_app(app) -> Sources:
    def panes() -> list[dict]:
        # every running watcher's panes, each carrying its server: None = the default server
        from ..tmux import watched_models
        out = []
        for server, model in watched_models(app):
            panes = list((getattr(model, "panes", None) or {}).values())
            out += [{**p, "server": server} if server is not None else p for p in panes]
        return out

    me = backend_user()
    procs = None
    st = getattr(app.state, "procs", None)
    if st is not None and getattr(st, "recorder", None) is not None and getattr(st, "live", None) is not None:
        live = st.live

        def procs() -> list[dict]:
            # Only the backend user's processes: other users' cwds are unreadable, so
            # their projects are always guessed and D59 skips them anyway.
            return live.get(sort="cpu", limit=1_000_000, user=me, prime=False)["procs"]

    return Sources(panes=panes, procs=procs, me=me)


__all__ = ["Sources", "NotFound", "build_list", "build_detail", "sources_from_app"]
