"""Files, Projects and Sessions on a drive marked as slow (``[storage] slow``) that does not answer.

The drive is faked (``tests/slowfake.py``): a folder marked as slow whose ``os`` calls wait while it "hangs".
Every route family is asked for a path on it while it hangs: the request answers "the drive does not answer"
(503) within the limit, a request for an ordinary path answers at once meanwhile (so the event loop serves),
and every call that touched the drive ran in the drive's own pool, never in the shared one or on the loop.
"""
import importlib
import logging
import os
import threading
import time

import pytest
from fastapi.testclient import TestClient

from panescope.config import Settings
from panescope.main import create_app
from tests.conftest import ORIGIN, SECRET
from tests.slowfake import HungDrive

try:
    slowio = importlib.import_module("panescope.slowio")
except ImportError:   # the code before the limited pool: these tests then fail, as they should
    slowio = None

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}
MUT = {**GOOD, "Origin": ORIGIN}
LIMIT = 0.5      # the pool's limit in these tests
SLACK = 2.5      # a hung request answers within LIMIT + SLACK
AT_ONCE = 1.5    # an ordinary request meanwhile answers within this
WORKERS = getattr(slowio, "WORKERS", 4)


@pytest.fixture
def env(tmp_path, monkeypatch):
    m = tmp_path / "slowdrive"
    data = m / "data"
    (data / "proj").mkdir(parents=True)
    (data / "README.md").write_text("# on the slow drive\n")
    (data / "a.txt").write_text("hello\n")
    (data / "big.bin").write_bytes(os.urandom(1 << 20))
    (data / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 64)
    (data / "doc.pdf").write_bytes(b"%PDF-1.4\n" + b"\0" * 64)
    for n in ("old.doc", "clip.mkv", "page.html"):
        (data / n).write_bytes(b"<html><body>x</body></html>")
    root = tmp_path / "root"
    (root / "proj").mkdir(parents=True)
    (root / "proj" / "README.md").write_text("# proj\n")
    (root / "free.txt").write_text("free\n")
    (root / "data").symlink_to(data)          # a link from an ordinary folder into the slow drive
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", str(root))
    monkeypatch.setenv("PANESCOPE_STORAGE_SLOW", os.path.realpath(m))
    monkeypatch.setenv("PANESCOPE_TMUX_SCOPE", "^pstest-slow-")
    if slowio is not None:
        monkeypatch.setattr(slowio, "LIMIT", LIMIT)
    hang = HungDrive(os.path.realpath(m)).install(monkeypatch)
    with TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))) as c:
        yield c, hang, root
        hang.end()


def timed(fn):
    t = time.monotonic()
    r = fn()
    return r, time.monotonic() - t


def while_hung(hang, hung_req, free_req):
    """``hung_req`` with the drive hung, and ``free_req`` once it waits there: both answers and times."""
    hang.hung = True
    box: dict = {}
    t = threading.Thread(target=lambda: box.setdefault("r", timed(hung_req)), daemon=True)
    t.start()
    end = time.monotonic() + 3
    while hang.waiting == 0 and t.is_alive() and time.monotonic() < end:
        time.sleep(0.01)
    free = timed(free_req)
    t.join(HungDrive.CAP + 10)
    assert "r" in box, "the hung request never answered"
    return box["r"], free


def only_pool_threads(hang):
    bad = {t for t in hang.threads() if not t.startswith("panescope-slow")}
    assert not bad, f"calls on the slow drive ran in {bad}"


def no_answer(hang) -> dict:
    return {"detail": "the drive does not answer", "why": "no-answer", "drive": hang.path}


def free_text(c):
    return lambda: c.get("/api/files/text", params={"path": "free.txt"}, headers=GOOD)


def check_hung(c, hang, req, status=503):
    (r, dt), (fr, fdt) = while_hung(hang, req, free_text(c))
    assert fr.status_code == 200 and fdt < AT_ONCE, (fr.status_code, fdt)
    assert r.status_code == status, (r.status_code, r.text)
    assert dt < LIMIT + SLACK, dt
    only_pool_threads(hang)
    return r


# --- the read routes and the viewers: the file is opened on the drive ------------------------------

OPENS = [
    ("list", {"path": "data"}, {}),
    ("stat", {"path": "data/a.txt"}, {}),
    ("text", {"path": "data/a.txt"}, {}),
    ("download", {"path": "data/a.txt"}, {}),
    ("raw", {"path": "data/pic.png"}, {}),
    ("convert", {"path": "data/old.doc"}, {}),
    ("pdf", {"path": "data/doc.pdf"}, {}),
    ("pdf/page", {"path": "data/doc.pdf", "page": "1", "size": "400"}, {}),
    ("pdf/open", {"path": "data/doc.pdf"}, {}),
    ("video", {"path": "data/clip.mkv"}, {}),
    ("video/stream", {"path": "data/clip.mkv", "id": "player01"}, {}),
    ("html/hosts", {"path": "data/page.html"}, {}),
    ("html/run", {"path": "data/page.html"}, {}),
    ("html/body", {"path": "data/page.html"}, {"Sec-Fetch-Dest": "iframe"}),
]


@pytest.mark.parametrize("route,params,headers", OPENS, ids=[o[0] for o in OPENS])
def test_read_routes_answer_no_answer(env, route, params, headers):
    c, hang, _ = env
    r = check_hung(c, hang, lambda: c.get(f"/api/files/{route}", params=params, headers={**GOOD, **headers}))
    assert r.json() == no_answer(hang)


@pytest.mark.parametrize("route,params", [("text", {"path": "data/a.txt"}), ("list", {"path": "data"}),
                                          ("download", {"path": "data/a.txt"})])
def test_answering_drive_works_in_its_pool(env, route, params):
    c, hang, _ = env
    r = c.get(f"/api/files/{route}", params=params, headers=GOOD)
    assert r.status_code == 200, r.text
    assert hang.calls, "the route did not touch the drive at all"
    only_pool_threads(hang)


# --- the streaming readers: the file opens, then its reads hang ----------------------------------

@pytest.mark.parametrize("route,path,headers", [
    ("download", "data/big.bin", {}),
    ("raw", "data/pic.png", {"Range": "bytes=0-31"}),
])
def test_stream_ends_short_when_reads_hang(env, route, path, headers):
    c, hang, _ = env
    hang.reads_only = True
    r = check_hung(c, hang, lambda: c.get(f"/api/files/{route}", params={"path": path},
                                          headers={**GOOD, **headers}), status=206 if headers else 200)
    assert len(r.content) < int(r.headers["content-length"])


def test_pdf_open_head_read_hangs(env):
    c, hang, _ = env
    hang.reads_only = True
    r = check_hung(c, hang, lambda: c.get("/api/files/pdf/open", params={"path": "data/doc.pdf"}, headers=GOOD))
    assert r.json() == no_answer(hang)


def test_answering_drive_streams_in_full(env):
    c, hang, _ = env
    r = c.get("/api/files/download", params={"path": "data/big.bin"}, headers=GOOD)
    assert r.status_code == 200 and len(r.content) == 1 << 20
    r = c.get("/api/files/raw", params={"path": "data/pic.png"}, headers={**GOOD, "Range": "bytes=0-7"})
    assert r.status_code == 206 and r.content == b"\x89PNG\r\n\x1a\n"
    r = c.get("/api/files/pdf/open", params={"path": "data/doc.pdf"}, headers=GOOD)
    assert r.status_code == 200 and r.content.startswith(b"%PDF-")
    only_pool_threads(hang)
    end = time.monotonic() + 3
    while hang.fds and time.monotonic() < end:   # closed in the pool, not waited for
        time.sleep(0.01)
    assert not hang.fds


# --- the changes: answered, and audited with an unknown outcome -----------------------------------

CHANGES = [
    ("files.write", lambda c: c.put("/api/files/text", json={"path": "data/new.txt", "content": "x", "base": None},
                                    headers=MUT)),
    ("files.mkdir", lambda c: c.post("/api/files/mkdir", json={"path": "data/newdir"}, headers=MUT)),
    ("files.rename", lambda c: c.post("/api/files/rename", json={"from": "data/a.txt", "to": "data/b.txt"},
                                      headers=MUT)),
    ("files.delete", lambda c: c.post("/api/files/delete", json={"path": "data/a.txt", "confirm": "a.txt"},
                                      headers=MUT)),
    ("files.upload", lambda c: c.post("/api/files/upload", params={"dir": "data", "name": "up.bin"}, content=b"x" * 10,
                                      headers={**MUT, "Content-Type": "application/octet-stream"})),
]


@pytest.mark.parametrize("action,req", CHANGES, ids=[a for a, _ in CHANGES])
def test_changes_answer_no_answer_and_are_audited(env, caplog, action, req):
    c, hang, _ = env
    caplog.set_level(logging.INFO, logger="panescope.audit")
    r = check_hung(c, hang, lambda: req(c))
    assert r.json() == no_answer(hang)
    audit = [rec.getMessage() for rec in caplog.records if rec.name == "panescope.audit"]
    assert any(action in a and '"outcome": "unknown"' in a for a in audit), audit


def test_delete_of_a_folder_with_the_drive_below(env, tmp_path, monkeypatch):
    """A delete walks the tree: a marked drive mounted below the folder sends it to the drive's pool."""
    c, hang, root = env
    inner = root / "outer" / "drive"
    inner.mkdir(parents=True)
    (inner / "f").write_text("x")
    monkeypatch.setenv("PANESCOPE_STORAGE_SLOW", f"{hang.path},{inner}")
    hang.path = str(inner)
    r = check_hung(c, hang, lambda: c.post("/api/files/delete", json={"path": "outer", "confirm": "outer"},
                                           headers=MUT))
    assert r.json() == no_answer(hang)


# --- a listing of an ordinary folder with an entry on the drive -----------------------------------

def test_listing_describes_the_slow_entry_or_names_it(env):
    c, hang, _ = env
    (r, dt), _free = while_hung(hang, lambda: c.get("/api/files/list", params={"path": ""}, headers=GOOD),
                                free_text(c))
    assert r.status_code == 200 and dt < LIMIT + SLACK
    by = {e["name"]: e for e in r.json()["entries"]}
    assert set(by) == {"data", "free.txt", "proj"}
    assert by["data"]["no_answer"] == hang.path and by["data"]["type"] == "symlink"
    assert "no_answer" not in by["free.txt"]
    only_pool_threads(hang)
    hang.end()
    r = c.get("/api/files/list", params={"path": ""}, headers=GOOD)
    by = {e["name"]: e for e in r.json()["entries"]}
    assert by["data"]["target_type"] == "dir" and "no_answer" not in by["data"]
    assert [e["name"] for e in r.json()["entries"]] == ["data", "proj", "free.txt"]


# --- the pool's bound ---------------------------------------------------------------------------

def test_the_pool_holds_at_most_its_threads(env):
    c, hang, _ = env
    hang.hung = True
    answers: list = []

    def one():
        answers.append(timed(lambda: c.get("/api/files/text", params={"path": "data/a.txt"}, headers=GOOD)))
    ts = [threading.Thread(target=one, daemon=True) for _ in range(WORKERS * 2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(HungDrive.CAP + 10)
    assert len(answers) == len(ts)
    assert all(r.status_code == 503 for r, _ in answers), [r.status_code for r, _ in answers]
    assert all(dt < LIMIT + SLACK for _, dt in answers), [dt for _, dt in answers]
    assert hang.max_waiting <= WORKERS, hang.max_waiting
    # every thread is stuck now: the next request is refused at once
    r, dt = timed(lambda: c.get("/api/files/stat", params={"path": "data/a.txt"}, headers=GOOD))
    assert r.status_code == 503 and dt < LIMIT, dt
    r, dt = timed(free_text(c))
    assert r.status_code == 200 and dt < AT_ONCE
    only_pool_threads(hang)


# --- Projects --------------------------------------------------------------------------------------

def test_projects_name_the_slow_entry(env):
    c, hang, _ = env
    (r, dt), (fr, fdt) = while_hung(hang, lambda: c.get("/api/projects", headers=GOOD), free_text(c))
    assert r.status_code == 200 and dt < LIMIT + SLACK, (r.status_code, dt)
    assert fr.status_code == 200 and fdt < AT_ONCE
    by = {e["name"]: e for e in r.json()["entries"]}
    assert by["data"]["no_answer"] == hang.path
    assert by["proj"]["kind"] == "project" and "no_answer" not in by["proj"]
    only_pool_threads(hang)


def test_project_detail_of_the_slow_entry(env):
    c, hang, _ = env
    (r, dt), (fr, fdt) = while_hung(hang, lambda: c.get("/api/projects/detail", params={"path": "data"}, headers=GOOD),
                                    free_text(c))
    assert r.status_code == 200 and dt < LIMIT + SLACK, (r.status_code, dt)
    assert fr.status_code == 200 and fdt < AT_ONCE
    assert r.json()["no_answer"] == hang.path and r.json()["commits"] == []
    only_pool_threads(hang)


def test_projects_read_the_slow_entry_when_it_answers(env):
    c, hang, _ = env
    r = c.get("/api/projects", headers=GOOD)
    by = {e["name"]: e for e in r.json()["entries"]}
    assert by["data"]["kind"] == "project" and "no_answer" not in by["data"], by["data"]
    assert by["data"]["git"] is None
    assert hang.calls
    only_pool_threads(hang)


def test_projects_root_on_the_drive(env, monkeypatch):
    c, hang, _ = env
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", os.path.join(hang.path, "data"))
    (r, dt), (fr, fdt) = while_hung(hang, lambda: c.get("/api/projects", headers=GOOD),
                                    lambda: c.get("/api/files/stat", params={"path": ""}, headers=GOOD))
    assert r.status_code == 200 and dt < LIMIT + SLACK, (r.status_code, dt)
    assert r.json()["roots"][0]["no_answer"] == hang.path and r.json()["entries"] == []
    only_pool_threads(hang)


# --- Sessions: the new session's folder and the suggestions --------------------------------------

def test_new_session_on_the_drive(env):
    c, hang, root = env
    r = check_hung(c, hang, lambda: c.post("/api/sessions", json={"name": "pstest-slow-a", "cwd": f"{root}/data"},
                                           headers=MUT))
    assert r.json() == no_answer(hang)


def test_suggestions_in_a_folder_on_the_drive(env):
    c, hang, root = env
    r = check_hung(c, hang, lambda: c.get("/api/sessions/dirs", params={"path": f"{root}/data/"}, headers=GOOD))
    assert r.json() == no_answer(hang)


def test_suggestions_leave_out_what_does_not_answer(env):
    c, hang, root = env
    r = check_hung(c, hang, lambda: c.get("/api/sessions/dirs", params={"path": f"{root}/"}, headers=GOOD),
                   status=200)
    assert r.json() == {"dirs": [f"{root}/proj"]}
    hang.end()
    r = c.get("/api/sessions/dirs", params={"path": f"{root}/"}, headers=GOOD)
    assert r.json() == {"dirs": [f"{root}/data", f"{root}/proj"]}
    only_pool_threads(hang)


def test_nothing_marked_touches_no_pool(env, monkeypatch):
    """Without a marked drive every path is handled as before: nothing runs in a slow pool."""
    c, hang, root = env
    monkeypatch.delenv("PANESCOPE_STORAGE_SLOW")
    assert c.get("/api/files/text", params={"path": "data/a.txt"}, headers=GOOD).status_code == 200
    assert c.get("/api/files/list", params={"path": ""}, headers=GOOD).status_code == 200
    assert hang.calls and not any(t.startswith("panescope-slow") for t in hang.threads())
