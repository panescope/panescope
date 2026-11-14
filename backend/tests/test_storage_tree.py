"""Tree navigation (D44, D45), docker attribution parsing and virtual children (D43)."""
import json
from pathlib import Path

import pytest

from panescope.storage import tree as T
from panescope.storage.scheduler import holding_mount, parse_docker_df, parse_size

FIXTURES = Path(__file__).parent / "fixtures" / "storage"
GB = 10 ** 9


def n(name, size, kids=(), k="d", f=1, d=None, t=100, od=None, sf=None):
    node = {"n": name, "k": k, "s": size, "f": f, "d": len(kids) if d is None else d, "t": t}
    if kids:
        node["c"] = sorted(kids, key=lambda c: -c["s"])
    if od:
        node["od"] = od
    if sf:
        node["sf"] = sf
    return node


def tf(root):
    return {"v": 1, "mount": root["n"], "scan_id": 1, "root": root, "denied_paths": []}


NEW = tf(n("/", 1000, [
    n("home", 600, [n("alice", 500, [n("data", 400)]), n("bob", 100)]),
    n("var", 300, [n("lib", 300, [n("docker", 0, k="x")]), n("log.bin", 50, k="f")], od=[3, 20, 7], sf=[9, 5]),
    n("mnt", 0, k="m"),
    n("new", 100),
]))
OLD = tf(n("/", 800, [
    n("home", 500, [n("alice", 300, [n("data", 250)]), n("gone", 150), n("old2", 50)]),
    n("var", 300, [n("lib", 300, [n("docker", 0, k="x")])], od=[2, 30, 5]),
    n("mnt", 0, k="m"),
]))


# --- path validation (D44) -------------------------------------------------------------------

@pytest.mark.parametrize("mount,path,ok", [
    ("/scratch", None, "/scratch"),
    ("/scratch", "", "/scratch"),
    ("/scratch", "/scratch", "/scratch"),
    ("/scratch", "/scratch/datasets/x y", "/scratch/datasets/x y"),
    ("/", "/", "/"),
    ("/", "/var/lib", "/var/lib"),
    ("/scratch", "/scratch/..", None),
    ("/scratch", "/scratch/../etc", None),
    ("/scratch", "/scratch/a/./b", None),
    ("/scratch", "/scratch//a", None),
    ("/scratch", "/scratch/a/", None),
    ("/scratch", "/scratch/a/.", None),
    ("/scratch", "/scratch\0/a", None),
    ("/scratch", "/scratchx", None),          # prefix but not inside
    ("/scratch", "/srv/a", None),         # another mount's path
    ("/scratch", "/scratch/%2e%2e/etc", "/scratch/%2e%2e/etc"),   # not decoded again: a literal name
    ("/scratch", "mnt/fast/a", None),
    ("/", "//etc", None),
    ("/", "/" + "a" * 4096, None),
])
def test_validate_path(mount, path, ok):
    if ok is None:
        with pytest.raises(T.InvalidPath):
            T.validate_path(mount, path)
    else:
        assert T.validate_path(mount, path) == ok


def test_find_and_crumbs():
    r = NEW["root"]
    assert T.find(r, "/", "/")["n"] == "/"
    assert T.find(r, "/", "/home/alice/data")["s"] == 400
    assert T.find(r, "/", "/home/nope") is None
    assert T.find(r, "/", "/mnt/sub") is None            # cannot descend into a mount node
    assert T.find(r, "/", "/var/log.bin/x") is None      # nor into a file
    assert T.crumbs("/", "/home/alice") == [{"name": "/", "path": "/"}, {"name": "home", "path": "/home"},
                                           {"name": "alice", "path": "/home/alice"}]
    assert T.crumbs("/scratch", "/scratch/a") == [{"name": "/scratch", "path": "/scratch"},
                                                  {"name": "a", "path": "/scratch/a"}]


def test_convert_kinds_and_depth():
    node, removed = T.build("/", "/", NEW, 1)
    assert node["name"] == "/" and node["path"] == "/" and node["kind"] == "dir" and node["has_children"]
    kids = {c["name"]: c for c in node["children"]}
    assert [c["name"] for c in node["children"]] == ["home", "var", "new", "mnt"]   # size desc, null last
    assert "children" not in kids["home"] and kids["home"]["has_children"] is True
    assert kids["home"]["path"] == "/home"
    assert kids["mnt"]["kind"] == "mount" and kids["mnt"]["size"] is None
    assert kids["new"]["has_children"] is False
    assert "delta" not in node and removed == []
    node2, _ = T.build("/", "/var", NEW, 2)
    kinds = {c["name"]: c for c in node2["children"]}
    assert kinds["other folders"] == {"name": "other folders", "path": None, "kind": "other_dirs", "size": 20,
                                      "files": 7, "dirs": None, "mtime": None, "count": 3, "has_children": False}
    assert kinds["small files"]["kind"] == "small_files" and kinds["small files"]["count"] == 9
    assert kinds["log.bin"]["kind"] == "file" and kinds["log.bin"]["path"] == "/var/log.bin"
    docker = kinds["lib"]["children"][0]       # depth 2 reaches grandchildren
    assert docker["kind"] == "denied" and docker["size"] is None and docker["has_children"] is False


def test_compare_delta_and_removed():
    node, removed = T.build("/", "/", NEW, 2, old_tree=OLD, comparing=True)
    assert node["delta"] == 200
    kids = {c["name"]: c for c in node["children"]}
    assert kids["home"]["delta"] == 100 and kids["new"]["delta"] is None
    assert kids["mnt"]["delta"] is None      # unknown size
    sub = {c["name"]: c for c in kids["home"]["children"]}
    assert sub["alice"]["delta"] == 200 and sub["bob"]["delta"] is None
    var = {c["name"]: c for c in kids["var"]["children"]}
    assert var["other folders"]["delta"] == -10 and var["small files"]["delta"] is None
    assert removed == []
    node, removed = T.build("/", "/home", NEW, 1, old_tree=OLD, comparing=True)
    assert removed == [{"name": "gone", "size": 150}, {"name": "old2", "size": 50}]


def test_compare_path_missing_in_old():
    node, removed = T.build("/", "/new", NEW, 1, old_tree=OLD, comparing=True)
    assert node["delta"] is None and removed == []


def test_compare_without_old_tree_marks_everything_new():
    node, _ = T.build("/", "/", NEW, 1, old_tree=None, comparing=True)
    assert node["delta"] is None and all(c["delta"] is None for c in node["children"])


def test_unknown_path_is_none():
    assert T.build("/", "/nope", NEW, 1) is None


# --- docker (D43) ----------------------------------------------------------------------------

@pytest.mark.parametrize("s,v", [("81.3GB", 81_300_000_000), ("120kB", 120_000), ("0B", 0), ("2.408TB", 2_408 * GB),
                                 ("3.217MB", 3_217_000), ("8.4kB", 8_400), ("23.5MB", 23_500_000),
                                 ("2KiB", 2048), ("", 0), ("N/A", 0), (None, 0), ("12", 0)])
def test_parse_size(s, v):
    assert parse_size(s) == v


def test_parse_docker_df_recorded_fixture():
    d = parse_docker_df((FIXTURES / "docker_df.json").read_text(), "/var/lib/docker")
    assert d["root"] == "/var/lib/docker"
    assert [c["name"] for c in d["containers"]] == ["ci-agent-1", "ci-agent-2", "notebook", "shop-api-1",
                                                    "cache"]
    assert d["containers"][0] == {"name": "ci-agent-1", "image": "ci-agent:22.04", "size": 81_300_000_000}
    assert d["containers"][-1]["size"] == 120_000
    im = d["images"]
    assert im["count"] == 5
    assert im["unique_total"] == 7_310_000_000 + 41_600_000 + 2_540_000_000 + 512_000_000 + 117_000_000
    assert im["shared_total"] == 112_600_000 + 334_200_000     # distinct shared sizes once; "0B" ignored
    assert im["total_reported"] == 7_420_000_000 + 154_000_000 + 2_870_000_000 + 512_000_000 + 117_000_000
    assert d["build_cache"] == {"total": 412_000_000 + 96_200_000 + 31_000 + 8_400,
                                "reclaimable": 412_000_000 + 96_200_000}    # shared or in use: not reclaimable
    cont = sum(c["size"] for c in d["containers"])
    assert d["total"] == cont + im["unique_total"] + im["shared_total"] + d["build_cache"]["total"]


def test_parse_docker_df_empty_sections():
    d = parse_docker_df(json.dumps({"Images": None, "Containers": [], "Volumes": [], "BuildCache": []}), None)
    assert d["total"] == 0 and d["containers"] == [] and d["images"]["count"] == 0


def test_holding_mount():
    ms = ["/", "/scratch", "/srv", "/srv/media"]
    assert holding_mount("/var/lib/docker", ms) == "/"
    assert holding_mount("/srv/media/docker", ms) == "/srv/media"
    assert holding_mount("/srvx/docker", ["/srv"]) is None
    assert holding_mount(None, ms) is None


def test_docker_virtual_children():
    docker = parse_docker_df((FIXTURES / "docker_df.json").read_text(), "/var/lib/docker")
    node, _ = T.build("/", "/var/lib", NEW, 1, docker)
    d = node["children"][0]
    assert d["kind"] == "denied" and d["path"] == "/var/lib/docker"
    assert d["size"] == docker["total"] and d["has_children"] and "children" not in d
    node, _ = T.build("/", "/var/lib", NEW, 2, docker)
    d = node["children"][0]
    v = {c["name"]: c for c in d["children"]}
    assert set(v) == {"containers", "images", "build cache"}
    assert all(c["kind"] == "virtual" and c["path"] is None for c in v.values())
    assert v["containers"]["count"] == 5 and v["containers"]["children"][0]["name"] == "ci-agent-1"
    assert v["containers"]["size"] == sum(c["size"] for c in docker["containers"])
    assert v["images"]["size"] == docker["images"]["unique_total"] + docker["images"]["shared_total"]
    # drilling into the docker node itself shows the virtual rows
    node, _ = T.build("/", "/var/lib/docker", NEW, 1, docker)
    assert [c["name"] for c in node["children"]][0] == "containers"
    # compare against a scan with older docker numbers: virtual rows get deltas
    old = json.loads(json.dumps(docker))
    old["containers"][0]["size"] -= GB
    old["total"] -= GB
    node, _ = T.build("/", "/var/lib/docker", NEW, 1, docker, OLD, old, comparing=True)
    assert node["delta"] == GB
    v = {c["name"]: c for c in node["children"]}
    assert v["containers"]["delta"] == GB and v["images"]["delta"] == 0
    assert v["containers"]["children"][0]["delta"] == GB


def test_docker_ignored_when_readable():
    docker = {"root": "/var/lib/docker", "containers": [], "images": {}, "build_cache": {}, "total": 5}
    readable = tf(n("/", 10, [n("var", 10, [n("lib", 10, [n("docker", 10)])])]))
    node, _ = T.build("/", "/var/lib", readable, 1, docker)
    assert node["children"][0]["kind"] == "dir" and node["children"][0]["size"] == 10


def test_docker_estimate_counts_in_ancestors():
    docker = parse_docker_df((FIXTURES / "docker_df.json").read_text(), "/var/lib/docker")
    plain, _ = T.build("/", "/", NEW, 2, None)
    node, _ = T.build("/", "/", NEW, 2, docker)
    assert node["size"] == plain["size"] + docker["total"]
    var = next(c for c in node["children"] if c["name"] == "var")
    pvar = next(c for c in plain["children"] if c["name"] == "var")
    assert var["size"] == pvar["size"] + docker["total"]
    lib = var["children"][0]
    assert lib["size"] >= docker["total"]
    # a sibling not on the docker path is unchanged
    log = next(c for c in var["children"] if c["name"] == "log.bin")
    assert log["size"] == 50
