"""The folder a decision was posted from, and the one rule that connects folders (stdlib only).

Every path goes through ``normalize``: a post's ``folder``, ``--folder``, ``?folder=``,
``[decisions] unfiled_folder`` and the home folder. It requires an absolute path, applies
``os.path.normpath``, folds a leading ``//`` to ``/`` and never resolves symlinks: a folder is
matched as text and never opened, so no client string reaches the file system. A Windows folder has
one form, ``/C:/Users/...`` (``WINDOWS``): a path whose first part is a drive (``/c:``, or ``/C:``
followed by backslashes) gets its letter in upper case and forward slashes, so ``/c:/Users/bob`` and
the backslash form of ``/C:/Users/bob`` are the same folder as ``/C:/Users/bob``. Other paths keep a backslash as an ordinary character.

The rule (``connected``): from a folder F, a decision with folder G is shown when G is F, G lies
below F, or G lies above F and is the home folder or below it. "Below" compares whole path parts,
so ``/home/u/ab`` is not below ``/home/u/a``. A decision without a folder counts as
``unfiled_folder`` (``effective``); without that setting no folder filter shows it.
"""
from __future__ import annotations

import os
import pwd
import re

FOLDER_MAX = 1024
# Invisible format characters that can make shown text differ from stored text: bidi embeddings,
# overrides and isolates, zero-width characters and marks, the BOM (``schema.INVISIBLE`` is this set;
# it lives here so ``config`` can use the normalizer without importing ``schema``).
INVISIBLE = frozenset(range(0x200B, 0x2010)) | frozenset(range(0x202A, 0x202F)) \
    | frozenset(range(0x2066, 0x206A)) | {0xFEFF}


# A folder on a Windows drive, as a client sends it: ``/`` then the drive, then the end or a separator.
WINDOWS = re.compile(r"/([A-Za-z]):(?=[/\\]|$)")


class BadFolder(ValueError):
    """A path that fails the normalizer; the message names the field, never the value."""


def normalize(v: object, name: str = "folder") -> str:
    """The one normalizer: one line, at most FOLDER_MAX characters, no control or invisible format
    characters, no lone surrogates, absolute; a Windows drive's folder in its one form (the module
    doc); ``normpath`` with ``//`` folded to ``/``."""
    if not isinstance(v, str):
        raise BadFolder(f"{name}: expected a string")
    if len(v) > FOLDER_MAX:
        raise BadFolder(f"{name}: longer than {FOLDER_MAX} characters")
    if any(ord(c) < 32 or ord(c) == 127 for c in v):
        raise BadFolder(f"{name}: control characters")
    if any(0xD800 <= ord(c) <= 0xDFFF for c in v):
        raise BadFolder(f"{name}: lone surrogate")
    if any(ord(c) in INVISIBLE for c in v):
        raise BadFolder(f"{name}: invisible format characters")
    if not v.startswith("/"):
        raise BadFolder(f"{name}: must be an absolute path")
    m = WINDOWS.match(v)
    if m:
        v = f"/{m.group(1).upper()}:" + v[m.end():].replace("\\", "/")
    n = os.path.normpath(v)
    if n.startswith("//"):
        n = "/" + n.lstrip("/")
    return n


def below(child: str, parent: str) -> bool:
    """``child`` lies strictly below ``parent`` (both normalized), by whole path parts."""
    if parent == "/":
        return child != "/"
    return child.startswith(parent + "/")


def connected(f: str, g: str | None, home: str | None) -> bool:
    """The rule of the module doc; ``g`` None (no folder) is never connected; ``home`` None: no
    folder above ``f`` is."""
    if g is None:
        return False
    if g == f or below(g, f):
        return True
    return home is not None and below(f, g) and (g == home or below(g, home))


def machine_home(folder: str) -> str | None:
    """The home folder of another machine, from the shape of a folder there: ``/home/<user>``,
    ``/Users/<user>``, ``/<drive>:/Users/<user>`` (a Windows folder as the client stores it) or
    ``/root``; None when ``folder`` lies in none of them (then no folder above it is shown)."""
    p = folder.split("/")
    if len(p) >= 3 and p[1] in ("home", "Users") and p[2]:
        return "/".join(p[:3])
    if len(p) >= 4 and len(p[1]) == 2 and p[1][1] == ":" and p[1][0].isalpha() and p[2] == "Users" and p[3]:
        return "/".join(p[:4])
    if len(p) >= 2 and p[1] == "root":
        return "/root"
    return None


def effective(dec: dict, unfiled: str | None) -> str | None:
    """The folder a decision counts as: its own, else ``unfiled_folder``, else None. Only the
    server's own posts count as ``unfiled_folder``: a folder of the server says nothing about
    another machine's."""
    if "machine" in dec:
        return dec.get("folder")
    return dec.get("folder") or unfiled


def home_folder() -> str:
    """``$HOME`` through the normalizer; the password entry when ``$HOME`` is unset or not absolute."""
    try:
        return normalize(os.environ.get("HOME", ""), "HOME")
    except BadFolder:
        return normalize(pwd.getpwuid(os.getuid()).pw_dir, "home folder")


def current_folder() -> str:
    """The folder as the user sees it: ``$PWD`` when it is absolute and names the same directory as
    ``os.getcwd()`` (a path through a symlink stays as typed), else ``os.getcwd()``."""
    cwd = os.getcwd()
    try:
        p = normalize(os.environ.get("PWD", ""), "PWD")
        if os.path.samefile(p, cwd):
            return p
    except (BadFolder, OSError):
        pass
    return normalize(cwd, "the current folder")


ANY = object()  # ``shown``'s machine: none named


def shown(dec: dict, folder: str | None, home: str, unfiled: str | None, machine: object = ANY) -> bool:
    """Whether a list from ``folder`` (None = all) of ``machine`` shows ``dec``: the CLI and the API
    both ask this. Machines are kept apart: a folder is a folder of one machine, ``machine`` (a
    name, or None for the server itself) when given, else the server's. Only the server's own posts
    count an absent folder as ``unfiled``; another machine's home is read from the folder
    (``machine_home``)."""
    own = dec.get("machine")
    if machine is not ANY and own != machine:
        return False
    if folder is None:
        return True
    if own != (None if machine is ANY else machine):
        return False
    return connected(folder, effective(dec, unfiled), home if own is None else machine_home(folder))
