"""/api/files routes (D48–D56): path escapes, symlinks, edit safety, serving, mkdir/rename/delete.

Every test builds its own tree under ``tmp_path`` and points ``PANESCOPE_PROJECTS_ROOT`` at it;
the real ~/Projects is never touched. An ``outside`` dir next to the root plays the
"data disk reached through a symlink" and the "must never be touched" roles.
"""
import errno
import logging
import os
import stat

import pytest
from fastapi.testclient import TestClient

from panescope.config import Settings
from panescope.files import ops
from panescope.files.ops import version_of
from panescope.main import create_app
from tests.conftest import ORIGIN, SECRET

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}
MUT = {**GOOD, "Origin": ORIGIN, "X-Auth-Email": "op@example.test"}
MIB = 1 << 20


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "root"
    r.mkdir()
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", str(r))
    monkeypatch.delenv("PANESCOPE_TEXT_MAX", raising=False)
    monkeypatch.delenv("PANESCOPE_UPLOAD_MAX", raising=False)
    return r


@pytest.fixture
def outside(tmp_path):
    o = tmp_path / "outside"
    o.mkdir()
    (o / "secret.txt").write_text("outside secret\n")
    return o


@pytest.fixture
def c(root):
    return TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN)))


def get(c, route, **params):
    return c.get(f"/api/files/{route}", params=params, headers=GOOD)


def put_text(c, path, content, base, force=None):
    body = {"path": path, "content": content, "base": base}
    if force is not None:
        body["force"] = force
    return c.put("/api/files/text", json=body, headers=MUT)


def post(c, route, body):
    return c.post(f"/api/files/{route}", json=body, headers=MUT)


def upload(c, dir, name, data: bytes, overwrite=None, headers=None):
    params = {"dir": dir, "name": name}
    if overwrite is not None:
        params["overwrite"] = overwrite
    return c.post("/api/files/upload", params=params, content=data,
                  headers={**MUT, "Content-Type": "application/octet-stream", **(headers or {})})


def temps(d):
    return [n for n in os.listdir(d) if ".panescope-" in n and n.endswith(".tmp")]


def snapshot(d):
    """Every path + content under ``d`` (to prove a refused request changed nothing)."""
    out = {}
    for dp, dns, fns in os.walk(d):
        for n in dns + fns:
            p = os.path.join(dp, n)
            out[p] = open(p, "rb").read() if os.path.isfile(p) and not os.path.islink(p) else os.path.islink(p)
    return out


# --- path escapes, every route ---------------------------------------------------------------

BAD = ["..", "../outside", "../outside/secret.txt", "a/../../outside", "a/..", ".", "./a", "a/.",
       "/etc/passwd", "/", "a//b", "//", "a/", "a\x00b", "a\x01b", "a\nb", "\x7f", "x" * 256,
       "/".join(["a" * 200] * 21)]


@pytest.fixture
def tree(root, outside):
    (root / "a").mkdir()
    (root / "a" / "f.txt").write_text("hello\n")
    return root


def all_routes(bad):
    """(callable, description) hitting each route with ``bad`` in each path slot."""
    return [
        lambda c: get(c, "list", path=bad),
        lambda c: get(c, "stat", path=bad),
        lambda c: get(c, "text", path=bad),
        lambda c: get(c, "download", path=bad),
        lambda c: get(c, "raw", path=bad),
        lambda c: put_text(c, bad, "x", None, True),
        lambda c: post(c, "mkdir", {"path": bad}),
        lambda c: post(c, "rename", {"from": bad, "to": "a/z"}),
        lambda c: post(c, "rename", {"from": "a/f.txt", "to": bad}),
        lambda c: post(c, "delete", {"path": bad, "confirm": bad.rsplit("/", 1)[-1]}),
        lambda c: upload(c, bad, "u.txt", b"x"),
        lambda c: upload(c, "a", bad, b"x"),
    ]


@pytest.mark.parametrize("bad", BAD)
def test_path_escapes_refused_everywhere(c, tree, outside, bad):
    before_out, before_root = snapshot(outside), snapshot(tree)
    for i, call in enumerate(all_routes(bad)):
        r = call(c)
        # 422 for every invalid path; the upload `name` slot also refuses ('/'-containing) names with 422.
        # A rename/delete/mkdir of the root ("" can't arise here) would be 403.
        assert r.status_code == 422, (i, bad, r.status_code, r.text)
        assert isinstance(r.json()["detail"], (str, list))
    assert snapshot(outside) == before_out
    assert snapshot(tree) == before_root


@pytest.mark.parametrize("raw", ["%2e%2e", "%2e%2e%2foutside", "a%2F..%2F..%2Foutside", "%2Fetc%2Fpasswd",
                                 "a%2F%2Fb", "a%00b", "%2e"])
def test_percent_encoded_escapes_decoded_once_and_refused(c, tree, raw):
    for route in ("list", "stat", "text", "download", "raw"):
        r = c.get(f"/api/files/{route}?path={raw}", headers=GOOD)
        assert r.status_code == 422, (route, raw, r.text)
    r = c.post(f"/api/files/upload?dir={raw}&name=x", content=b"x",
               headers={**MUT, "Content-Type": "application/octet-stream"})
    assert r.status_code == 422


def test_double_encoded_is_a_literal_name(c, tree):
    r = c.get("/api/files/list?path=%252e%252e", headers=GOOD)
    assert r.status_code == 404  # a (missing) dir literally named "%2e%2e", not the parent
    (tree / "%2e%2e").mkdir()
    (tree / "%2e%2e" / "inner").write_text("x")
    r = c.get("/api/files/list?path=%252e%252e", headers=GOOD)
    assert r.status_code == 200 and [e["name"] for e in r.json()["entries"]] == ["inner"]


def test_backslash_is_an_ordinary_name(c, tree):
    (tree / "a\\..").write_text("bs")
    r = get(c, "text", path="a\\..")
    assert r.status_code == 200 and r.json()["content"] == "bs"


def test_root_as_target_403(c, tree):
    assert put_text(c, "", "x", None, True).status_code == 403
    assert post(c, "mkdir", {"path": ""}).status_code == 403
    assert post(c, "rename", {"from": "", "to": "z"}).status_code == 403
    assert post(c, "rename", {"from": "a", "to": ""}).status_code == 403
    assert post(c, "delete", {"path": "", "confirm": ""}).status_code == 403
    assert tree.is_dir() and (tree / "a" / "f.txt").exists()


def test_git_internals_read_only(c, tree, outside):
    git = tree / "repo" / ".git"
    git.mkdir(parents=True)
    (git / "config").write_text("[core]\n")
    (tree / "repo" / "x").write_text("x")
    r = get(c, "text", path="repo/.git/config")
    assert r.status_code == 200 and r.json()["writable"] is False
    assert get(c, "list", path="repo/.git").status_code == 200
    assert put_text(c, "repo/.git/config", "evil", None, True).status_code == 403
    assert put_text(c, "repo/.git/new", "evil", None).status_code == 403
    assert post(c, "mkdir", {"path": "repo/.git/hooks"}).status_code == 403
    assert post(c, "mkdir", {"path": "repo/.git"}).status_code == 403
    assert post(c, "rename", {"from": "repo/x", "to": "repo/.git/x"}).status_code == 403
    assert post(c, "rename", {"from": "repo/.git/config", "to": "repo/config"}).status_code == 403
    assert post(c, "rename", {"from": "repo/.git", "to": "repo/git2"}).status_code == 403
    assert post(c, "delete", {"path": "repo/.git", "confirm": ".git"}).status_code == 403
    assert post(c, "delete", {"path": "repo/.git/config", "confirm": "config"}).status_code == 403
    assert upload(c, "repo/.git", "x", b"x").status_code == 403
    assert upload(c, "repo", ".git", b"x", overwrite=1).status_code == 403
    # A link inside the root leading into a .git dir is refused too (real path checked).
    (tree / "gitlink").symlink_to(git)
    assert put_text(c, "gitlink/config", "evil", None, True).status_code == 403
    assert upload(c, "gitlink", "y", b"y").status_code == 403
    assert (git / "config").read_text() == "[core]\n" and sorted(os.listdir(git)) == ["config"]


# --- symlinks (D49) ---------------------------------------------------------------------------

def test_symlinked_dir_outside_read_and_write(c, root, outside, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    (root / "data").symlink_to(outside)
    r = get(c, "list", path="data")
    assert r.status_code == 200
    body = r.json()
    assert body["real"] == str(outside.resolve()) and [e["name"] for e in body["entries"]] == ["secret.txt"]
    r = get(c, "text", path="data/secret.txt")
    assert r.status_code == 200 and r.json()["real"] == str((outside / "secret.txt").resolve())
    st = get(c, "stat", path="data").json()
    assert st == {**st, "type": "symlink", "target": str(outside), "target_type": "dir", "outside": True,
                  "path": "data", "name": "data"}
    # writes land in the target (D49: "read and write")
    assert put_text(c, "data/new.txt", "n", None).status_code == 200
    assert (outside / "new.txt").read_text() == "n"
    assert upload(c, "data", "up.bin", b"\x00\x01").status_code == 201
    assert (outside / "up.bin").read_bytes() == b"\x00\x01"
    assert post(c, "mkdir", {"path": "data/sub"}).status_code == 201 and (outside / "sub").is_dir()
    assert post(c, "rename", {"from": "data/new.txt", "to": "data/sub/new.txt"}).status_code == 200
    assert (outside / "sub" / "new.txt").read_text() == "n"
    r = post(c, "delete", {"path": "data/sub", "confirm": "sub"})
    assert r.status_code == 200 and r.json() == {"deleted": "data/sub", "entries": 2}
    assert not (outside / "sub").exists() and (root / "data").is_symlink()
    audit = [rec.getMessage() for rec in caplog.records if rec.name == "panescope.audit"]
    assert any("files.write" in a and '"path": "data/new.txt"' in a for a in audit)


def test_save_through_symlinked_final_component_writes_target(c, root, outside):
    tgt = outside / "target.txt"
    tgt.write_text("v1")
    (root / "f.txt").symlink_to(tgt)
    t = get(c, "text", path="f.txt").json()
    assert t["content"] == "v1" and t["real"] == str(tgt.resolve())
    r = put_text(c, "f.txt", "v2", t["version"])
    assert r.status_code == 200, r.text
    assert (root / "f.txt").is_symlink() and os.readlink(root / "f.txt") == str(tgt)
    assert tgt.read_text() == "v2"
    assert temps(outside) == [] and temps(root) == []


def test_delete_and_rename_touch_only_the_link(c, root, outside):
    tgt = outside / "target.txt"
    tgt.write_text("keep")
    (root / "f.txt").symlink_to(tgt)
    assert post(c, "rename", {"from": "f.txt", "to": "g.txt"}).status_code == 200
    assert (root / "g.txt").is_symlink() and tgt.read_text() == "keep"
    r = post(c, "delete", {"path": "g.txt", "confirm": "g.txt"})
    assert r.status_code == 200 and r.json()["entries"] == 1
    assert not os.path.lexists(root / "g.txt") and tgt.read_text() == "keep"
    # a link to a directory: only the link goes, never the directory's contents
    (outside / "d").mkdir()
    (outside / "d" / "x").write_text("x")
    (root / "ldir").symlink_to(outside / "d")
    r = post(c, "delete", {"path": "ldir", "confirm": "ldir"})
    assert r.status_code == 200 and r.json() == {"deleted": "ldir", "entries": 1}
    assert (outside / "d" / "x").read_text() == "x"


def test_recursive_delete_never_follows_links(c, root, outside, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    d = root / "d"
    (d / "sub").mkdir(parents=True)
    (d / "a").write_text("a")
    (d / "sub" / "b").write_text("b")
    (d / "ln").symlink_to(outside)
    (d / "sub" / "lnf").symlink_to(outside / "secret.txt")
    r = post(c, "delete", {"path": "d", "confirm": "d"})
    assert r.status_code == 200 and r.json() == {"deleted": "d", "entries": 6}  # a, b, lnf, sub, ln, d
    assert not d.exists() and (outside / "secret.txt").read_text() == "outside secret\n"
    audit = [rec.getMessage() for rec in caplog.records if rec.name == "panescope.audit"]
    assert any("op@example.test files.delete" in a and '"entries": 6' in a and '"recursive": true' in a
               and '"path": "d"' in a for a in audit)


def test_planted_symlink_at_temp_name_is_not_followed(c, root, outside, monkeypatch):
    (root / "f.txt").write_text("v1")
    victim = outside / "victim"
    victim.write_text("untouched")
    (root / ".f.txt.panescope-deadbeef.tmp").symlink_to(victim)
    hexes = iter(["deadbeef", "cafebabe"])
    monkeypatch.setattr(ops.secrets, "token_hex", lambda n: next(hexes))
    r = put_text(c, "f.txt", "v2", version_of(b"v1"))
    assert r.status_code == 200, r.text
    assert (root / "f.txt").read_text() == "v2" and victim.read_text() == "untouched"
    assert (root / ".f.txt.panescope-deadbeef.tmp").is_symlink()  # left alone, not ours


def test_mkdir_and_upload_never_replace_a_symlink(c, root, outside):
    (root / "ln").symlink_to(outside / "secret.txt")
    (root / "lnd").symlink_to(outside)
    assert post(c, "mkdir", {"path": "ln"}).status_code == 409
    assert post(c, "mkdir", {"path": "lnd"}).status_code == 409
    assert upload(c, "", "ln", b"x").status_code == 409
    assert upload(c, "", "ln", b"x", overwrite=1).status_code == 409
    assert upload(c, "", "lnd", b"x", overwrite=1).status_code == 409
    assert (root / "ln").is_symlink() and (outside / "secret.txt").read_text() == "outside secret\n"


def test_dangling_symlink_listed(c, root):
    (root / "dead").symlink_to(root / "nowhere")
    e = get(c, "list", path="").json()["entries"][0]
    assert e["type"] == "symlink" and e["target_type"] == "missing" and e["outside"] is False


# --- reading ---------------------------------------------------------------------------------

def test_list_order_shape_and_truncation(c, root, monkeypatch):
    for n in ("b.txt", "A.txt", ".hid"):
        (root / n).write_text(n)
    for n in ("zdir", "Bdir"):
        (root / n).mkdir()
    (root / "ldir").symlink_to(root / "zdir")
    r = get(c, "list", path="")
    body = r.json()
    assert r.status_code == 200 and body["path"] == "" and body["real"] is None and body["truncated"] is False
    assert [e["name"] for e in body["entries"]] == ["Bdir", "ldir", "zdir", ".hid", "A.txt", "b.txt"]
    f = next(e for e in body["entries"] if e["name"] == "A.txt")
    assert f["type"] == "file" and f["size"] == 5 and f["hidden"] is False and len(f["mode"]) == 9
    d = next(e for e in body["entries"] if e["name"] == "zdir")
    assert d["type"] == "dir" and d["size"] is None
    assert next(e for e in body["entries"] if e["name"] == ".hid")["hidden"] is True
    monkeypatch.setattr(ops, "LIST_MAX", 3)
    body = get(c, "list", path="").json()
    assert body["truncated"] is True and [e["name"] for e in body["entries"]] == ["Bdir", "ldir", "zdir"]
    assert get(c, "list", path="A.txt").status_code == 422
    assert get(c, "list", path="missing").status_code == 404


def test_stat(c, root):
    (root / "f").write_text("abc")
    s = get(c, "stat", path="f").json()
    assert s["path"] == "f" and s["name"] == "f" and s["type"] == "file" and s["size"] == 3
    assert get(c, "stat", path="").json()["type"] == "dir"
    assert get(c, "stat", path="nope").status_code == 404


def test_text_shapes_and_refusals(c, root):
    (root / "x.py").write_text("print(1)\n")
    (root / "d").mkdir()
    t = get(c, "text", path="x.py").json()
    assert t == {"path": "x.py", "content": "print(1)\n", "version": version_of(b"print(1)\n"), "size": 9,
                 "mtime": t["mtime"], "real": None, "writable": True, "language": "python"}
    assert get(c, "text", path="d").status_code == 422
    assert get(c, "text", path="nope").status_code == 404
    assert get(c, "download", path="d").status_code == 422


def test_text_binary_and_utf8(c, root):
    (root / "nul").write_bytes(b"abc\x00def")
    (root / "bad").write_bytes(b"caf\xe9\n")  # latin-1, invalid UTF-8
    (root / "late_nul").write_bytes(b"a" * 9000 + b"\x00")  # NUL after 8 KiB is valid UTF-8 → text
    assert get(c, "text", path="nul").status_code == 415
    assert get(c, "text", path="bad").status_code == 415
    r = get(c, "text", path="late_nul")
    assert r.status_code == 200 and r.json()["size"] == 9001


def test_text_fifo_refused_without_blocking(c, root):
    os.mkfifo(root / "pipe")
    assert get(c, "text", path="pipe").status_code == 415
    assert get(c, "download", path="pipe").status_code == 415


def test_crlf_and_bom_preserved_byte_exact(c, root):
    raw = b"\xef\xbb\xbfline1\r\nline2\r\n\r\n"
    (root / "w.txt").write_bytes(raw)
    t = get(c, "text", path="w.txt").json()
    assert t["content"] == raw.decode("utf-8") and t["content"].startswith("﻿") and "\r\n" in t["content"]
    r = put_text(c, "w.txt", t["content"] + "line3\r\n", t["version"])
    assert r.status_code == 200
    assert (root / "w.txt").read_bytes() == raw + b"line3\r\n"


def test_text_limit_exact_boundary(c, root):
    cap = 2 * MIB
    assert ops.text_max() == cap == 2_097_152
    (root / "ok").write_bytes(b"a" * cap)
    (root / "big").write_bytes(b"a" * (cap + 1))
    r = get(c, "text", path="ok")
    assert r.status_code == 200 and r.json()["size"] == cap
    assert get(c, "text", path="big").status_code == 413
    assert put_text(c, "new_ok", "b" * cap, None).status_code == 200
    assert (root / "new_ok").stat().st_size == cap
    assert put_text(c, "new_big", "b" * (cap + 1), None).status_code == 413
    assert not (root / "new_big").exists()
    assert put_text(c, "new_big2", "é" * (cap // 2) + "x", None).status_code == 413  # bytes, not chars


def test_download_headers_and_range(c, root):
    (root / "réport <1>.html").write_bytes(b"<script>alert(1)</script>")
    r = get(c, "download", path="réport <1>.html")
    assert r.status_code == 200 and r.content == b"<script>alert(1)</script>"
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-disposition"] == "attachment; filename*=UTF-8''r%C3%A9port%20%3C1%3E.html"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-security-policy"] == ops_csp()
    assert r.headers["cache-control"] == "private, max-age=60"
    r = c.get("/api/files/download", params={"path": "réport <1>.html"}, headers={**GOOD, "Range": "bytes=0-7"})
    assert r.status_code == 206 and r.content == b"<script>"
    r = get(c, "download", path="missing")
    assert r.status_code == 404 and r.headers["x-content-type-options"] == "nosniff"


def ops_csp():
    return "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; sandbox"


@pytest.mark.parametrize("name,ctype", [("a.png", "image/png"), ("b.JPG", "image/jpeg"), ("c.gif", "image/gif"),
                                        ("d.webp", "image/webp"), ("e.avif", "image/avif"), ("f.bmp", "image/bmp"),
                                        ("g.ico", "image/x-icon"), ("h.svg", "image/svg+xml")])
def test_raw_images_inline(c, root, name, ctype):
    (root / name).write_bytes(b"<svg onload=alert(1)/>" if name.endswith("svg") else b"\x89PNG....")
    r = get(c, "raw", path=name)
    assert r.status_code == 200 and r.headers["content-type"].split(";")[0] == ctype
    assert r.headers["content-security-policy"] == ops_csp()
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "private, max-age=60"
    assert "attachment" not in r.headers.get("content-disposition", "")


def test_raw_refuses_non_images_and_large(c, root, monkeypatch):
    (root / "x.html").write_text("<script>")
    (root / "png_named.txt").write_bytes(b"\x89PNG")  # sniffing never applies
    (root / "noext").write_bytes(b"\x89PNG")
    for n in ("x.html", "png_named.txt", "noext"):
        r = get(c, "raw", path=n)
        assert r.status_code == 415 and r.headers["content-security-policy"] == ops_csp()
    (root / "big.png").write_bytes(b"\x00" * 101)
    monkeypatch.setattr(ops, "RAW_MAX", 100)
    assert get(c, "raw", path="big.png").status_code == 413
    assert get(c, "raw", path="").status_code == 422


MEDIA = [("a.mp4", "video/mp4"), ("b.M4V", "video/mp4"), ("c.webm", "video/webm"), ("d.mov", "video/quicktime"),
         ("e.mp3", "audio/mpeg"), ("f.m4a", "audio/mp4"), ("g.aac", "audio/aac"), ("h.wav", "audio/wav"),
         ("i.flac", "audio/flac"), ("j.ogg", "audio/ogg"), ("k.opus", "audio/ogg")]


def assert_serve_headers(r):
    assert r.headers["content-security-policy"] == ops_csp(), (r.status_code, r.headers)
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "private, max-age=60"


@pytest.mark.parametrize("name,ctype", MEDIA)
def test_raw_media_inline_no_cap(c, root, monkeypatch, name, ctype):
    monkeypatch.setattr(ops, "RAW_MAX", 4)  # the image cap does not apply to video and audio
    (root / name).write_bytes(b"0123456789")
    r = get(c, "raw", path=name)
    assert r.status_code == 200 and r.content == b"0123456789"
    assert r.headers["content-type"].split(";")[0] == ctype and r.headers["accept-ranges"] == "bytes"
    assert r.headers["content-disposition"] == "inline"
    assert_serve_headers(r)


def raw_range(c, path, rng):
    return c.get("/api/files/raw", params={"path": path}, headers={**GOOD, "Range": rng})


def test_raw_media_ranges(c, root):
    data = bytes(range(256)) * 4096  # 1 MiB
    (root / "v.webm").write_bytes(data)
    for rng, start, end in [("bytes=0-0", 0, 1), ("bytes=1000-1999", 1000, 2000), ("bytes=1048000-", 1048000, MIB),
                            ("bytes=-100", MIB - 100, MIB), ("bytes=5-99999999", 5, MIB)]:
        r = raw_range(c, "v.webm", rng)
        assert r.status_code == 206 and r.content == data[start:end], rng
        assert r.headers["content-range"] == f"bytes {start}-{end - 1}/{MIB}"
        assert r.headers["content-type"] == "video/webm" and r.headers["content-disposition"] == "inline"
        assert_serve_headers(r)
    r = raw_range(c, "v.webm", "bytes=0-1,10-11")
    assert r.status_code == 206 and r.headers["content-type"].startswith("multipart/byteranges")
    assert_serve_headers(r)
    for bad, status in [("bytes=2000000-", 416), ("bytes=zz", 400), ("pages=0-1", 400)]:
        r = raw_range(c, "v.webm", bad)
        assert r.status_code == status, bad
        assert_serve_headers(r)
    r = raw_range(c, "missing.mp4", "bytes=0-1")
    assert r.status_code == 404
    assert_serve_headers(r)


def test_download_refused_ranges_keep_headers(c, root):
    (root / "f.bin").write_bytes(b"abc")
    for rng, status in [("bytes=10-20", 416), ("bytes=zz", 400)]:
        r = c.get("/api/files/download", params={"path": "f.bin"}, headers={**GOOD, "Range": rng})
        assert r.status_code == status
        assert_serve_headers(r)


def test_raw_refuses_unlisted_types(c, root):
    for n in ("x.mkv", "x.avi", "x.mp4.txt", "mp4", "x.mpeg", "x.ogv", "x.html"):
        (root / n).write_bytes(b"x")
        r = get(c, "raw", path=n)
        assert r.status_code == 415, n
        assert_serve_headers(r)
    (root / "d.mp4").mkdir()
    assert get(c, "raw", path="d.mp4").status_code == 422
    os.mkfifo(root / "fifo.mp3")
    r = get(c, "raw", path="fifo.mp3")
    assert r.status_code == 415
    assert_serve_headers(r)


def test_raw_media_by_extension_never_sniffed(c, root):
    """A video name on other content is served as that video type, inert under nosniff and the sandbox."""
    (root / "page.mp4").write_bytes(b"<html><script>alert(1)</script>")
    r = get(c, "raw", path="page.mp4")
    assert r.status_code == 200 and r.headers["content-type"] == "video/mp4"
    assert_serve_headers(r)


@pytest.mark.parametrize("bad", BAD)
@pytest.mark.parametrize("ext", [".mp4", ".mp3", ".webm"])
def test_raw_media_escapes_refused(c, tree, outside, bad, ext):
    (outside / f"secret{ext}").write_bytes(b"outside")
    before = snapshot(outside)
    r = get(c, "raw", path=f"{bad}/secret{ext}")
    assert r.status_code == 422, (bad, r.status_code)
    assert_serve_headers(r)
    assert snapshot(outside) == before


def test_raw_media_through_symlinks_follows_d49(c, root, outside):
    """Links follow the same rule as every read route (D49): a link is read through, and the type
    comes from the name asked for, never from the target's name."""
    (outside / "clip.mp4").write_bytes(b"0123456789")
    (outside / "notes.txt").write_bytes(b"text")
    (root / "clip.mp4").symlink_to(outside / "clip.mp4")
    (root / "notes.mp4").symlink_to(outside / "notes.txt")
    (root / "clip.txt").symlink_to(outside / "clip.mp4")
    r = raw_range(c, "clip.mp4", "bytes=2-4")
    assert r.status_code == 206 and r.content == b"234"
    assert get(c, "raw", path="notes.mp4").headers["content-type"] == "video/mp4"
    assert get(c, "raw", path="clip.txt").status_code == 415
    (root / "dangling.mp4").symlink_to(outside / "gone.mp4")
    r = get(c, "raw", path="dangling.mp4")
    assert r.status_code == 404
    assert_serve_headers(r)


# --- edit safety (D52/D53) ---------------------------------------------------------------------

def test_conflict_same_size_and_mtime_restored(c, root):
    f = root / "a.txt"
    f.write_bytes(b"aaaa")
    t = get(c, "text", path="a.txt").json()
    st = f.stat()
    f.write_bytes(b"bbbb")  # someone else edits; same size ...
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))  # ... and the same mtime
    r = put_text(c, "a.txt", "mine", t["version"])
    assert r.status_code == 409
    body = r.json()
    assert body["detail"] == "changed" and body["current"]["version"] == version_of(b"bbbb")
    assert body["current"]["size"] == 4 and body["current"]["mtime"] == st.st_mtime
    assert f.read_bytes() == b"bbbb"


def test_conflict_create_and_vanished(c, root):
    (root / "e.txt").write_text("exists")
    r = put_text(c, "e.txt", "x", None)
    assert r.status_code == 409 and r.json()["current"]["version"] == version_of(b"exists")
    r = put_text(c, "gone.txt", "x", version_of(b"was here"))
    assert r.status_code == 409 and r.json() == {"detail": "changed", "current": None}
    assert not (root / "gone.txt").exists()


def test_force_overwrite_audited(c, root, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    (root / "f.txt").write_text("disk")
    r = put_text(c, "f.txt", "mine", "0" * 32, force=True)
    assert r.status_code == 200 and r.json()["version"] == version_of(b"mine")
    assert set(r.json()) == {"version", "size", "mtime"}
    assert (root / "f.txt").read_text() == "mine"
    audit = [rec.getMessage() for rec in caplog.records if rec.name == "panescope.audit"]
    line = next(a for a in audit if "files.write" in a)
    assert line.startswith("op@example.test files.write ")
    assert '"forced": true' in line and '"path": "f.txt"' in line and '"bytes": 4' in line
    assert str(root) not in line  # relative paths only (no real path when no link was involved)


def test_mode_kept_and_new_file_mode(c, root):
    f = root / "s.sh"
    f.write_text("#!/bin/sh\n")
    f.chmod(0o750)
    r = put_text(c, "s.sh", "#!/bin/sh\necho\n", version_of(b"#!/bin/sh\n"))
    assert r.status_code == 200 and stat.S_IMODE(f.stat().st_mode) == 0o750
    umask = os.umask(0)
    os.umask(umask)
    assert put_text(c, "n.txt", "n", None).status_code == 200
    assert stat.S_IMODE((root / "n.txt").stat().st_mode) == 0o666 & ~umask


def test_failing_write_leaves_old_file_and_no_temp(c, root, monkeypatch):
    f = root / "f.txt"
    f.write_text("old")

    def boom(*a, **k):
        raise OSError(errno.EIO, "I/O error")
    monkeypatch.setattr(ops.os, "replace", boom)
    r = put_text(c, "f.txt", "new", version_of(b"old"))
    assert r.status_code == 500
    monkeypatch.undo()
    assert f.read_text() == "old" and temps(root) == []


def test_failing_fsync_leaves_no_temp(c, root, monkeypatch):
    (root / "f.txt").write_text("old")
    monkeypatch.setattr(ops.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError(errno.ENOSPC, "full")))
    r = put_text(c, "f.txt", "new", version_of(b"old"))
    assert r.status_code == 507
    monkeypatch.undo()
    assert (root / "f.txt").read_text() == "old" and temps(root) == []


def test_not_owned_refused(c, root, monkeypatch):
    (root / "f.txt").write_text("theirs")
    real_uid = os.geteuid()
    monkeypatch.setattr(ops.os, "geteuid", lambda: real_uid + 4242)
    assert get(c, "text", path="f.txt").json()["writable"] is False
    r = put_text(c, "f.txt", "mine", None, force=True)
    assert r.status_code == 403
    assert upload(c, "", "f.txt", b"x", overwrite=1).status_code == 403
    monkeypatch.undo()
    assert (root / "f.txt").read_text() == "theirs"


def test_write_to_dir_and_missing_parent(c, root):
    (root / "d").mkdir()
    assert put_text(c, "d", "x", None, True).status_code == 422
    r = put_text(c, "nope/x.txt", "x", None)
    assert r.status_code == 404
    assert put_text(c, "d/x.txt", "x", None).status_code == 200


def test_write_body_validation(c, root):
    r = c.put("/api/files/text", json={"path": "x", "content": "y"}, headers=MUT)  # base is required
    assert r.status_code == 422


# --- mkdir / rename / delete (D55) ---------------------------------------------------------------

def test_mkdir(c, root, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    r = post(c, "mkdir", {"path": "new"})
    assert r.status_code == 201 and r.json() == {"path": "new"} and (root / "new").is_dir()
    assert post(c, "mkdir", {"path": "new"}).status_code == 409
    assert post(c, "mkdir", {"path": "a/b"}).status_code == 404  # one level only
    assert post(c, "mkdir", {"path": "x.panescope-0123abcd.tmp"}).status_code == 422
    audit = [rec.getMessage() for rec in caplog.records if rec.name == "panescope.audit"]
    assert any(a.startswith("op@example.test files.mkdir") and '"path": "new"' in a for a in audit)


def test_rename(c, root, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    (root / "a.txt").write_text("a")
    (root / "b.txt").write_text("b")
    (root / "d").mkdir()
    assert post(c, "rename", {"from": "a.txt", "to": "b.txt"}).status_code == 409
    assert post(c, "rename", {"from": "a.txt", "to": "d"}).status_code == 409
    assert post(c, "rename", {"from": "a.txt", "to": "nope/a.txt"}).status_code == 404
    assert post(c, "rename", {"from": "missing", "to": "x"}).status_code == 404
    assert post(c, "rename", {"from": "d", "to": "d/inner"}).status_code == 422
    r = post(c, "rename", {"from": "a.txt", "to": "d/c.txt"})
    assert r.status_code == 200 and r.json() == {"path": "d/c.txt"} and (root / "d" / "c.txt").read_text() == "a"
    audit = [rec.getMessage() for rec in caplog.records if rec.name == "panescope.audit"]
    assert any("files.rename" in a and '"from": "a.txt"' in a and '"to": "d/c.txt"' in a for a in audit)

    def exdev(*a):
        raise OSError(errno.EXDEV, "Invalid cross-device link")
    monkeypatch.setattr(ops, "_renameat2_noreplace", exdev)
    r = post(c, "rename", {"from": "b.txt", "to": "d/b.txt"})
    assert r.status_code == 409 and "different disk" in r.json()["detail"]
    assert (root / "b.txt").exists()


def test_rename_fallback_without_renameat2(c, root, monkeypatch):
    (root / "a").write_text("a")
    (root / "b").write_text("b")
    monkeypatch.setattr(ops, "_renameat2_noreplace", lambda *a: (_ for _ in ()).throw(OSError(errno.ENOSYS, "x")))
    assert post(c, "rename", {"from": "a", "to": "b"}).status_code == 409
    assert post(c, "rename", {"from": "a", "to": "c"}).status_code == 200 and (root / "c").read_text() == "a"


def test_delete_confirm_and_missing(c, root):
    (root / "f.txt").write_text("x")
    assert post(c, "delete", {"path": "f.txt", "confirm": "F.txt"}).status_code == 422
    assert post(c, "delete", {"path": "f.txt", "confirm": "f.txt "}).status_code == 422
    assert post(c, "delete", {"path": "f.txt", "confirm": ""}).status_code == 422
    assert (root / "f.txt").exists()
    r = post(c, "delete", {"path": "f.txt", "confirm": "f.txt"})
    assert r.status_code == 200 and r.json() == {"deleted": "f.txt", "entries": 1}
    assert post(c, "delete", {"path": "f.txt", "confirm": "f.txt"}).status_code == 404


def test_delete_partial_failure_reports_count(c, root, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    d = root / "d"
    (d / "locked").mkdir(parents=True)
    (d / "a").write_text("a")
    (d / "locked" / "x").write_text("x")
    (d / "locked").chmod(0o500)  # can't unlink inside
    try:
        r = post(c, "delete", {"path": "d", "confirm": "d"})
    finally:
        (d / "locked").chmod(0o700)
    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    assert r.status_code == 500 and "entries" in r.json() and "part-way" in r.json()["detail"]
    audit = [rec.getMessage() for rec in caplog.records if rec.name == "panescope.audit"]
    assert any("files.delete" in a and '"error"' in a for a in audit)


# --- uploads (D54), basic: the streaming / cap / disconnect tests are in test_files_upload.py -------

def test_upload_basic_and_no_clobber(c, root, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    (root / "d").mkdir()
    r = upload(c, "d", "f.bin", b"\x00\xffdata")
    assert r.status_code == 201
    assert r.json() == {"path": "d/f.bin", "version": version_of(b"\x00\xffdata"), "size": 6,
                        "mtime": r.json()["mtime"]}
    assert (root / "d" / "f.bin").read_bytes() == b"\x00\xffdata"
    r = upload(c, "d", "f.bin", b"other")
    assert r.status_code == 409 and (root / "d" / "f.bin").read_bytes() == b"\x00\xffdata"
    (root / "d" / "f.bin").chmod(0o640)
    r = upload(c, "d", "f.bin", b"other", overwrite=1)
    assert r.status_code == 201 and (root / "d" / "f.bin").read_bytes() == b"other"
    assert stat.S_IMODE((root / "d" / "f.bin").stat().st_mode) == 0o640
    assert upload(c, "", "d", b"x", overwrite=1).status_code == 409  # never replaces a dir
    assert upload(c, "missing", "x", b"x").status_code == 404
    assert upload(c, "d/f.bin", "x", b"x").status_code == 422  # dir is a file
    assert upload(c, "", "empty", b"").status_code == 201 and (root / "empty").read_bytes() == b""
    assert temps(root) == [] and temps(root / "d") == []
    audit = [rec.getMessage() for rec in caplog.records if rec.name == "panescope.audit"]
    assert any(a.startswith("op@example.test files.upload") and '"path": "d/f.bin"' in a
               and '"overwrite": true' in a and '"bytes": 5' in a for a in audit)


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "../x", "x.panescope-0123abcd.tmp", ".a.panescope-1.tmp",
                                  "a\x01", "a\x00", "x" * 256])
def test_upload_name_refusals(c, root, name):
    r = upload(c, "", name, b"x")
    assert r.status_code == 422
    assert os.listdir(root) == []


def test_upload_name_missing_and_overwrite_bounds(c, root):
    r = c.post("/api/files/upload", params={"dir": ""}, content=b"x",
               headers={**MUT, "Content-Type": "application/octet-stream"})
    assert r.status_code == 422
    assert upload(c, "", "x", b"x", overwrite=2).status_code == 422


def test_upload_noclobber_race(c, root, monkeypatch):
    """The name appears between the check and the commit: os.link refuses, nothing is clobbered."""
    orig = ops.UploadSink.commit

    def commit(self):
        (root / "late").write_text("theirs")
        return orig(self)
    monkeypatch.setattr(ops.UploadSink, "commit", commit)
    r = upload(c, "", "late", b"mine")
    assert r.status_code == 409 and (root / "late").read_text() == "theirs" and temps(root) == []


def test_noclobber_fallbacks(tmp_path, monkeypatch):
    tmp, final = tmp_path / "t", tmp_path / "f"
    tmp.write_text("x")

    def nolink(*a, **k):
        raise OSError(errno.EPERM, "no hard links")
    monkeypatch.setattr(ops.os, "link", nolink)
    ops._commit_noclobber(str(tmp), str(final))  # renameat2(RENAME_NOREPLACE)
    assert final.read_text() == "x" and not tmp.exists()
    tmp.write_text("y")
    with pytest.raises(FileExistsError):
        ops._commit_noclobber(str(tmp), str(final))
    monkeypatch.setattr(ops, "_renameat2_noreplace", lambda *a: (_ for _ in ()).throw(OSError(errno.EINVAL, "x")))
    with pytest.raises(FileExistsError):
        ops._commit_noclobber(str(tmp), str(final))
    final.unlink()
    ops._commit_noclobber(str(tmp), str(final))  # check + os.replace
    assert final.read_text() == "y"
