"""Tree navigation for the storage API (D44, D45, D43): pure functions over parsed TreeFiles.

The API never touches the filesystem with client input: a ``path`` is validated
here and looked up in a stored tree (missing → ``None`` → 404).
"""
from __future__ import annotations

from typing import Any

PATH_MAX = 4096
KIND = {"d": "dir", "f": "file", "m": "mount", "x": "denied", "g": "gave_up"}
OTHER_DIRS_NAME = "other folders"
SMALL_FILES_NAME = "small files"
REMOVED_MAX = 20


class InvalidPath(ValueError):
    pass


def validate_path(mount: str, path: str | None) -> str:
    """D44. ``mount`` must already be a configured mount; returns the path to look up."""
    if path is None or path == "":
        return mount
    if len(path) > PATH_MAX or "\0" in path:
        raise InvalidPath("path too long or contains NUL")
    if path == mount:
        return path
    prefix = "/" if mount == "/" else mount + "/"
    if not path.startswith(prefix):
        raise InvalidPath("path is not inside the mount")
    if "//" in path or "/./" in path or "/../" in path or path.endswith(("/", "/.", "/..")):
        raise InvalidPath("path is not normalized")
    return path


def segments(mount: str, path: str) -> list[str]:
    if path == mount:
        return []
    rest = path[1:] if mount == "/" else path[len(mount) + 1:]
    return rest.split("/")


def find(root: dict, mount: str, path: str) -> dict | None:
    node = root
    for seg in segments(mount, path):
        if node.get("k") != "d":
            return None
        for c in node.get("c", ()):
            if c["n"] == seg:
                node = c
                break
        else:
            return None
    return node


def crumbs(mount: str, path: str) -> list[dict]:
    out = [{"name": mount, "path": mount}]
    cur = mount
    for seg in segments(mount, path):
        cur = ("" if cur == "/" else cur) + "/" + seg
        out.append({"name": seg, "path": cur})
    return out


def _join(parent: str, name: str) -> str:
    return ("" if parent == "/" else parent) + "/" + name


# --- docker virtual children (D43) ------------------------------------------------------

def _virtual(name: str, size: int | None, children: list[dict] | None = None, count: int | None = None) -> dict:
    v: dict[str, Any] = {"name": name, "path": None, "kind": "virtual", "size": size, "files": None,
                         "dirs": None, "mtime": None, "has_children": bool(children)}
    if count is not None:
        v["count"] = count
    if children:
        v["children"] = sorted(children, key=_size_key, reverse=True)
    return v


def docker_children(docker: dict) -> list[dict]:
    containers = [_virtual(c.get("name") or "?", c.get("size")) for c in docker.get("containers", [])]
    img = docker.get("images") or {}
    bc = docker.get("build_cache") or {}
    out = [
        _virtual("containers", sum(c.get("size") or 0 for c in docker.get("containers", [])), containers,
                 count=len(containers)),
        _virtual("images", (img.get("unique_total") or 0) + (img.get("shared_total") or 0),
                 count=img.get("count")),
        _virtual("build cache", bc.get("total") or 0),
    ]
    return sorted(out, key=_size_key, reverse=True)


# --- conversion ---------------------------------------------------------------------------

def _size_key(n: dict) -> int:
    s = n.get("size")
    return -1 if s is None else s


def convert(n: dict, path: str, depth: int, docker: dict | None = None) -> dict:
    """FileNode → TreeNode with children down to ``depth`` (virtual subtrees always whole)."""
    kind = KIND[n["k"]]
    out: dict[str, Any] = {"name": n["n"], "path": path, "kind": kind, "size": n["s"], "files": n["f"],
                           "dirs": n["d"], "mtime": n["t"] or None, "has_children": bool(n.get("c"))}
    if kind in ("denied", "mount", "gave_up"):     # gave_up: a slow drive's folder that hung, size unknown
        out.update(size=None, files=None, dirs=None)
    # Ancestors of the docker root include docker's estimate, so share bars add up (D43).
    if (kind == "dir" and docker and docker.get("total") and docker.get("root")
            and docker["root"].startswith(path.rstrip("/") + "/")):
        out["size"] = (out["size"] or 0) + docker["total"]
    if kind == "denied" and docker and docker.get("root") == path:
        vk = docker_children(docker)
        out["size"] = docker.get("total")
        out["has_children"] = True
        if depth > 0:
            out["children"] = vk
        return out
    if depth > 0 and kind == "dir":
        kids = [convert(c, _join(path, c["n"]), depth - 1, docker) for c in n.get("c", ())]
        od = n.get("od")
        if od:
            kids.append({"name": OTHER_DIRS_NAME, "path": None, "kind": "other_dirs", "size": od[1],
                         "files": od[2], "dirs": None, "mtime": None, "count": od[0], "has_children": False})
        sf = n.get("sf")
        if sf:
            kids.append({"name": SMALL_FILES_NAME, "path": None, "kind": "small_files", "size": sf[1],
                         "files": sf[0], "dirs": 0, "mtime": None, "count": sf[0], "has_children": False})
        kids.sort(key=_size_key, reverse=True)
        if kids:
            out["children"] = kids
    return out


def _key(t: dict) -> str:
    if t["kind"] in ("other_dirs", "small_files"):
        return "~" + t["kind"]
    if t["kind"] == "virtual":
        return "v:" + t["name"]
    return "n:" + t["name"]


def annotate(new: dict, old: dict | None) -> None:
    """Set ``delta`` on ``new`` and its children from the matching ``old`` TreeNode."""
    if old is None or new.get("size") is None or old.get("size") is None:
        new["delta"] = None
    else:
        new["delta"] = new["size"] - old["size"]
    olds = {_key(c): c for c in (old or {}).get("children", ())} if old else {}
    for c in new.get("children", ()):
        annotate(c, olds.get(_key(c)))


def removed(new: dict, old: dict | None) -> list[dict]:
    if not old:
        return []
    have = {_key(c) for c in new.get("children", ())}
    gone = [c for c in old.get("children", ()) if c["path"] is not None and _key(c) not in have]
    gone.sort(key=_size_key, reverse=True)
    return [{"name": c["name"], "size": c["size"] or 0} for c in gone[:REMOVED_MAX]]


def build(mount: str, path: str, tree: dict, depth: int, docker: dict | None = None,
          old_tree: dict | None = None, old_docker: dict | None = None,
          comparing: bool = False) -> tuple[dict, list[dict]] | None:
    """``(node, removed)`` for ``path`` in ``tree`` or None when the path is not in it.
    With ``comparing`` every node gets a ``delta`` (None = new / unknown)."""
    fn = find(tree["root"], mount, path)
    if fn is None:
        return None
    node = convert(fn, path, depth, docker)
    gone: list[dict] = []
    if comparing:
        ofn = find(old_tree["root"], mount, path) if old_tree else None
        old = convert(ofn, path, depth, old_docker) if ofn is not None else None
        annotate(node, old)
        gone = removed(node, old)
    if path == mount:
        node["name"] = mount
    return node, gone
