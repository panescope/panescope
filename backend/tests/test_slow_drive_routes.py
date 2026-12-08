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
from tests.slowfake import HungDrive, bounded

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
BOUND = 30       # a hard bound for each test: code that waits without end fails instead of hanging the suite


@pytest.fixture(autouse=True)
def _hard_bound():
    with bounded(BOUND):
        yield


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


# --- what Projects and the process list read beside the files: docker, argv paths, git ----------

def test_projects_with_a_container_whose_folder_is_on_the_drive(env, monkeypatch):
    """docker's ``working_dir`` label is matched without touching the drive (it is read on the event loop)."""
    c, hang, _ = env
    from panescope.projects import docker
    wd = os.path.join(hang.path, "data", "proj")
    line = ('{"Names":"web1","State":"running","Status":"Up","Image":"img","Labels":'
            f'"com.docker.compose.project.working_dir={wd},com.docker.compose.service=web"}}')

    async def runner():
        return line + "\n"
    monkeypatch.setattr(docker, "_default", docker.Containers(runner=runner, ttl=0))
    assert c.get("/api/projects", headers=GOOD).status_code == 200   # the entry on the drive is read once
    hang.calls.clear()
    (r, dt), (fr, fdt) = while_hung(hang, lambda: c.get("/api/projects", headers=GOOD), lambda: c.get(
        "/api/health", headers=GOOD))
    assert fr.status_code == 200 and fdt < AT_ONCE, fdt
    assert r.status_code == 200 and dt < LIMIT + SLACK, (r.status_code, dt)
    by = {e["name"]: e for e in r.json()["entries"]}
    assert [x["name"] for x in by["data"]["containers"]] == ["web1"]
    only_pool_threads(hang)


def test_a_process_project_from_an_argv_path_into_the_drive(env, tmp_path):
    """A process whose argv names a path under ``<home>/<user>/Projects/<p>`` that leads onto the drive (the
    process list, the Projects procs, swap by process and the recorder all map it): its project is guessed
    from the path's text, the drive is not looked at."""
    from panescope.procs import scan
    _, hang, _ = env
    homes = tmp_path / "homes"
    (homes / "u" / "Projects").mkdir(parents=True)
    (homes / "u" / "Projects" / "far").symlink_to(os.path.join(hang.path, "data"))
    os.symlink(hang.path, homes / "u" / "Projects" / "near")   # a project folder that is the drive itself
    hang.hung = True
    for arg, want in ((f"{homes}/u/Projects/far/proj/train.py", "far"), (f"--out={homes}/u/Projects/near/data/x",
                                                                          "near")):
        got, dt = timed(lambda: scan.project_for(None, ["python", arg], home_base=str(homes)))
        assert got == (want, True) and dt < AT_ONCE, (got, dt)
    assert not hang.calls, hang.calls


def test_branch_is_not_read_through_a_link_into_the_drive(env, tmp_path):
    from panescope.tmux import model
    _, hang, _ = env
    gd = os.path.join(hang.path, "data", "gits")
    os.makedirs(f"{gd}/linked")
    for n in ("linked", "worktree", "head"):
        with open(f"{gd}/{n}/HEAD" if n == "linked" else f"{gd}/{n}.HEAD", "w") as f:
            f.write("ref: refs/heads/main\n")
    a, b, h = tmp_path / "repos" / "a", tmp_path / "repos" / "b", tmp_path / "repos" / "h"
    a.mkdir(parents=True)
    (a / ".git").symlink_to(f"{gd}/linked")                       # .git is a link into the drive
    b.mkdir()
    os.makedirs(f"{gd}/wt")
    os.rename(f"{gd}/worktree.HEAD", f"{gd}/wt/HEAD")
    (b / ".git").write_text(f"gitdir: {gd}/wt\n")                 # a worktree whose gitdir is there
    (h / ".git").mkdir(parents=True)
    (h / ".git" / "HEAD").symlink_to(f"{gd}/head.HEAD")           # a HEAD that is a link there
    hang.calls.clear()
    hang.hung = True
    for repo in (a, b, h):
        got, dt = timed(lambda: model.branch_of(str(repo / "src"), stop=tmp_path))
        assert got is None and dt < AT_ONCE, (repo, got, dt)
    assert not hang.calls, hang.calls
    hang.end()
    (tmp_path / "repos" / "plain" / ".git").mkdir(parents=True)
    (tmp_path / "repos" / "plain" / ".git" / "HEAD").write_text("ref: refs/heads/dev\n")
    assert model.branch_of(str(tmp_path / "repos" / "plain"), stop=tmp_path) == "dev"


def test_projects_answer_at_once_while_a_read_is_stuck(env, monkeypatch):
    """Once a read on the drive has had its limit, later lists do not wait for it again."""
    from panescope.projects import classify
    c, hang, _ = env
    monkeypatch.setattr(slowio, "LIMIT", 2.0)
    classify.clear_cache()
    hang.hung = True
    first, dt0 = timed(lambda: c.get("/api/projects", headers=GOOD))
    assert first.status_code == 200 and dt0 < 2.0 + SLACK, dt0
    for _ in range(4):
        r, dt = timed(lambda: c.get("/api/projects", headers=GOOD))
        assert r.status_code == 200 and dt < 1.0, dt
        assert {e["name"]: e for e in r.json()["entries"]}["data"]["no_answer"] == hang.path
    only_pool_threads(hang)


def test_a_path_outside_that_leads_onto_the_drive_gets_the_usual_refusal(env, tmp_path):
    """A folder the routes refuse anyway (outside the home folder and the roots) is refused as any other there:
    the answer never says that it leads onto a drive."""
    c, hang, _ = env
    out = tmp_path / "outside"
    out.mkdir()
    (out / "lnk").symlink_to(os.path.join(hang.path, "data"))
    hang.hung = True
    for suffix in ("/", "/pr"):
        r1 = c.get("/api/sessions/dirs", params={"path": f"{out}/lnk{suffix}"}, headers=GOOD)
        r2 = c.get("/api/sessions/dirs", params={"path": f"{out}/nothere{suffix}"}, headers=GOOD)
        assert (r1.status_code, r1.json()) == (r2.status_code, r2.json()) == (200, {"dirs": []})
    for sub in ("", "/proj"):
        r3 = c.post("/api/sessions", json={"name": "pstest-slow-b", "cwd": f"{out}/lnk{sub}"}, headers=MUT)
        r4 = c.post("/api/sessions", json={"name": "pstest-slow-b", "cwd": f"{out}/nothere{sub}"}, headers=MUT)
        assert (r3.status_code, r3.json()) == (r4.status_code, r4.json()), (r3.text, r4.text)
        assert r3.status_code == 422 and r3.json()["detail"] == "cwd must be under the home directory"
    assert not hang.calls, hang.calls


# --- a part that does not exist, then ``..`` onto the drive: realpath walks on past it ------------------

def test_a_container_folder_past_a_missing_part_onto_the_drive(env, monkeypatch):
    """``<missing>/../<drive>/…`` as the ``working_dir`` label: matched without touching the drive (on the loop)."""
    c, hang, _ = env
    from panescope.projects import docker
    wd = os.path.join(os.path.dirname(hang.path), "nonexist", "..", os.path.basename(hang.path), "data", "proj")
    line = ('{"Names":"web1","State":"running","Status":"Up","Image":"img","Labels":'
            f'"com.docker.compose.project.working_dir={wd},com.docker.compose.service=web"}}')

    async def runner():
        return line + "\n"
    monkeypatch.setattr(docker, "_default", docker.Containers(runner=runner, ttl=0))
    assert c.get("/api/projects", headers=GOOD).status_code == 200   # the entry on the drive is read once
    hang.calls.clear()
    (r, dt), (fr, fdt) = while_hung(hang, lambda: c.get("/api/projects", headers=GOOD), lambda: c.get(
        "/api/health", headers=GOOD))
    assert fr.status_code == 200 and fdt < AT_ONCE, fdt
    assert r.status_code == 200 and dt < LIMIT + SLACK, (r.status_code, dt)
    assert [x["name"] for x in {e["name"]: e for e in r.json()["entries"]}["data"]["containers"]] == ["web1"]
    only_pool_threads(hang)


def test_a_container_folder_with_dotdot_on_the_drive_is_never_matched_wrong(env):
    """``<drive>/data/../elsewhere`` is not under the entry ``data``: where ``..`` leads on the drive is not looked
    at, so it matches no entry rather than the wrong one."""
    _, hang, root = env
    from panescope.projects import docker
    hang.hung = True
    items = docker.parse_ps('{"Names":"w","Labels":"com.docker.compose.project.working_dir='
                            f'{hang.path}/data/../elsewhere"}}')
    assert docker.Containers.match(items, slowio.realpath(str(root / "data"))) == []
    assert docker.Containers.match(items, slowio.realpath(hang.path)) == []
    assert not hang.calls, hang.calls


def test_a_gitdir_past_a_missing_part_onto_the_drive(env, tmp_path):
    from panescope.tmux import model
    _, hang, _ = env
    os.makedirs(f"{hang.path}/data/gits/wt")
    with open(f"{hang.path}/data/gits/wt/HEAD", "w") as f:
        f.write("ref: refs/heads/main\n")
    repo = tmp_path / "r"
    repo.mkdir()
    (repo / ".git").write_text(f"gitdir: ../nonexist/../{os.path.basename(hang.path)}/data/gits/wt\n")
    hang.calls.clear()
    hang.hung = True
    got, dt = timed(lambda: model.branch_of(str(repo), stop=tmp_path))
    assert got is None and dt < AT_ONCE, (got, dt)
    assert not hang.calls, hang.calls


def test_a_session_folder_past_a_missing_part_onto_the_drive(env, tmp_path):
    """Refused at once with the answer any folder outside gets (the drive is outside the home folder here)."""
    c, hang, root = env
    hang.hung = True
    name = os.path.basename(hang.path)
    for cwd in (f"{tmp_path}/nonexist/../{name}/data", f"{root}/nonexist/../data", f"{root}/data/../data/proj"):
        r, dt = timed(lambda: c.post("/api/sessions", json={"name": "pstest-slow-c", "cwd": cwd}, headers=MUT))
        r2 = c.post("/api/sessions", json={"name": "pstest-slow-c", "cwd": f"{tmp_path}/nothere"}, headers=MUT)
        assert (r.status_code, r.json()) == (r2.status_code, r2.json()), (cwd, r.text)
        assert r.status_code == 422 and r.json()["detail"] == "cwd must be under the home directory"
        assert dt < AT_ONCE, (cwd, dt)
    assert not hang.calls, hang.calls


def test_a_projects_root_on_the_drive_is_not_touched_for_a_folder_elsewhere(env, tmp_path):
    """``project_of`` and ``configured_root`` compare real paths: a root on the drive by its walked form."""
    from pathlib import Path

    from panescope.projects import classify
    _, hang, root = env
    (tmp_path / "elsewhere").mkdir()
    hang.calls.clear()
    hang.hung = True
    on = Path(hang.path) / "data"
    for fn in (lambda: classify.project_of(str(tmp_path / "elsewhere"), root=on),
               lambda: classify.project_of(str(root / "proj"), root=on), lambda: classify.configured_root(on)):
        got, dt = timed(fn)
        assert got is None and dt < AT_ONCE, (got, dt)
    assert not hang.calls, hang.calls


# --- the collection guess one level below an ordinary folder: a child that leads onto the drive ------

def _below(tmp_path, hang):
    """A root of ordinary folders whose children lead onto the drive: ``lone`` has only that child, ``mixed``
    has it beside an ordinary project, ``marked`` has a README that is a link to a file on the drive."""
    root = tmp_path / "below"
    for d in ("lone", "mixed/ok", "marked"):
        (root / d).mkdir(parents=True)
    (root / "mixed" / "ok" / "README.md").write_text("# ok\n")
    for d in ("lone", "mixed"):
        (root / d / "inner").symlink_to(os.path.join(hang.path, "data"))   # data has a README: a project
    (root / "marked" / "README.md").symlink_to(os.path.join(hang.path, "data", "README.md"))
    return root


def test_classification_does_not_touch_a_child_that_leads_onto_the_drive(env, tmp_path):
    """Such a child is a folder by its name, of unknown content: ``lone`` stays a folder, ``mixed`` a collection
    that lists it as a folder on the drive, ``marked`` a project whose README is not picked."""
    from panescope.projects import classify
    _, hang, _ = env
    root = _below(tmp_path, hang)
    classify.clear_cache()
    hang.calls.clear()
    hang.hung = True
    cls, dt = timed(lambda: classify.classification(root))
    assert dt < AT_ONCE and not hang.calls, (dt, hang.calls)
    by = cls.by_path
    assert by["lone"].guess == "folder" and by["marked"].guess == "project"
    assert by["marked"].markers == ["README.md"] and by["marked"].readme is None
    assert by["mixed"].guess == "collection" and [c.name for c in by["mixed"].children] == ["inner", "ok"]
    inner = by["mixed/inner"]
    assert (inner.kind, inner.markers, inner.symlink, inner.drive, inner.mtime) == ("folder", [], True, hang.path, 0)
    assert by["mixed/ok"].kind == "project" and by["mixed/ok"].drive is None
    got, dt = timed(lambda: [classify.guess_is_collection(root / d) for d in ("lone", "mixed", "marked")])
    assert got == [False, True, False] and dt < AT_ONCE and not hang.calls, (got, dt, hang.calls)


def test_the_guess_follows_the_child_as_before_when_nothing_is_marked(env, tmp_path, monkeypatch):
    from panescope.projects import classify
    _, hang, _ = env
    root = _below(tmp_path, hang)
    monkeypatch.delenv("PANESCOPE_STORAGE_SLOW")
    classify.clear_cache()
    assert classify.guess_is_collection(root / "lone")
    by = classify.classification(root).by_path
    assert by["lone"].guess == "collection" and by["mixed/inner"].kind == "project"
    assert by["marked"].readme == "marked/README.md"


def test_a_process_project_beside_a_child_that_leads_onto_the_drive(env, tmp_path):
    """The process list's guess (``project_for`` from an argv path) classifies ``<home>/<user>/Projects``: a
    project folder there with a link onto the drive is guessed without touching it."""
    from panescope.procs import scan
    from panescope.projects import classify
    _, hang, _ = env
    p = tmp_path / "homes" / "u" / "Projects" / "p"
    (p / "zz").mkdir(parents=True)
    (p / "ok").mkdir()
    (p / "ok" / "README.md").write_text("# ok\n")
    (p / "inner").symlink_to(os.path.join(hang.path, "data"))
    classify.clear_cache()
    hang.calls.clear()
    hang.hung = True
    got, dt = timed(lambda: scan.project_for(None, ["python", f"{p}/zz/f.py"], home_base=str(tmp_path / "homes")))
    assert got == ("p/zz", True) and dt < AT_ONCE and not hang.calls, (got, dt, hang.calls)


# --- git: never started where it could reach the drive; a killed one never waited for without end ---------

def _fake_git(tmp_path, monkeypatch, body: str = "exit 0"):
    """``git`` replaced by a script that notes the folder it was started in (one line each), then ``body``."""
    from panescope.projects import git
    starts = tmp_path / "git-starts"
    exe = tmp_path / "fake-git"
    exe.write_text(f'#!/bin/sh\necho "$PWD" >> "{starts}"\n{body}\n')
    exe.chmod(0o755)
    monkeypatch.setattr(git, "GIT", str(exe))
    git.clear_cache()
    return starts


def test_no_git_starts_where_it_could_reach_the_drive(env, tmp_path, monkeypatch):
    """``.git`` a link onto the drive, a ``gitdir:`` file there, a worktree whose ``commondir`` and a repo whose
    alternates lead there, a marked drive mounted inside the working tree: no git starts, the entry has no git
    state, and the list answers at once while the drive hangs. An ordinary repo beside them gets its git."""
    c, hang, root = env
    gits = os.path.join(hang.path, "data", "gits")
    os.makedirs(f"{gits}/linked")
    (root / "linked").mkdir()
    (root / "linked" / ".git").symlink_to(f"{gits}/linked")
    (root / "wt").mkdir()
    (root / "wt" / ".git").write_text(f"gitdir: {gits}/wt\n")
    gd = tmp_path / "gd"
    gd.mkdir()
    (gd / "commondir").write_text(f"{gits}/common\n")
    (root / "common").mkdir()
    (root / "common" / ".git").write_text(f"gitdir: {gd}\n")
    (root / "alt" / ".git" / "objects" / "info").mkdir(parents=True)
    (root / "alt" / ".git" / "objects" / "info" / "alternates").write_text(f"{gits}/objects\n")
    cd = tmp_path / "cd"                                   # an ordinary common folder whose alternates lead there
    (cd / "objects" / "info").mkdir(parents=True)
    (cd / "objects" / "info" / "alternates").write_text(f"{gits}/objects\n")
    (tmp_path / "gd2").mkdir()
    (tmp_path / "gd2" / "commondir").write_text("../cd\n")
    (root / "common2").mkdir()
    (root / "common2" / ".git").write_text(f"gitdir: {tmp_path}/gd2\n")
    (root / "mounted" / ".git").mkdir(parents=True)
    (root / "mounted" / "vol").mkdir()
    monkeypatch.setenv("PANESCOPE_STORAGE_SLOW", f"{hang.path},{root}/mounted/vol")
    (root / "plain" / ".git").mkdir(parents=True)
    starts = _fake_git(tmp_path, monkeypatch)
    hang.calls.clear()
    hang.hung = True
    r, dt = timed(lambda: c.get("/api/projects", headers=GOOD))
    assert r.status_code == 200 and dt < AT_ONCE, (r.status_code, dt)
    by = {e["name"]: e for e in r.json()["entries"]}
    for n in ("linked", "wt", "common", "common2", "alt", "mounted"):
        assert by[n]["git"] is None, (n, by[n]["git"])
        d, ddt = timed(lambda: c.get("/api/projects/detail", params={"path": n}, headers=GOOD))
        assert d.status_code == 200 and ddt < AT_ONCE and d.json()["git"] is None and d.json()["commits"] == []
    assert by["plain"]["git"] is not None
    ran = starts.read_text().split()
    assert ran and set(ran) == {os.path.realpath(root / "plain")}, ran
    only_pool_threads(hang)   # the entry on the drive itself is read in its pool


def test_a_git_that_survives_its_kill_gives_its_slot_back(env, tmp_path, monkeypatch):
    """A git waiting in the kernel survives SIGKILL (faked: the kill does nothing, the git sleeps): it is
    waited for ``KILL_WAIT`` at most, its slot comes back, it is counted, and once ``STUCK_MAX`` live no git
    starts. Six lists in a row with five such repos all answer, the later ones at once."""
    import asyncio
    import signal

    from panescope.projects import git
    c, _hang, root = env
    for i in range(5):
        (root / f"r{i}" / ".git").mkdir(parents=True)
    pids = tmp_path / "pids"
    _fake_git(tmp_path, monkeypatch, f'echo $$ >> "{pids}"\nexec sleep 60')
    monkeypatch.setattr(git, "TIMEOUT", 0.3)
    monkeypatch.setattr(git, "KILL_WAIT", 0.3)
    monkeypatch.setattr(asyncio.subprocess.Process, "kill", lambda self: None)
    try:
        times = []
        for _ in range(6):
            r, dt = timed(lambda: c.get("/api/projects", headers=GOOD))
            assert r.status_code == 200, r.text
            times.append(dt)
            by = {e["name"]: e for e in r.json()["entries"]}
            assert all(by[f"r{i}"]["git"]["error"] in ("timeout", "git does not answer") for i in range(5))
            git.clear_cache()
        assert times[0] < 4 * (0.3 + 0.3) + AT_ONCE and max(times[1:]) < AT_ONCE, times
        assert git.stuck() == git.STUCK_MAX
        assert len(pids.read_text().split()) == git.STUCK_MAX   # no git started once the bound was reached
    finally:
        monkeypatch.undo()
        for p in pids.read_text().split() if pids.exists() else []:
            try:
                os.kill(int(p), signal.SIGKILL)
            except ProcessLookupError:
                pass
    end = time.monotonic() + 10
    while git.stuck() and time.monotonic() < end:
        time.sleep(0.05)
    assert git.stuck() == 0   # the ones that ended leave the count
    git._stuck.clear()


# --- Python 3.11's realpath: the code never asks it outside the drive's pool -------------------------------

@pytest.fixture
def realpath311(env, tmp_path, monkeypatch):
    """``A3 -> L3/../B3/../../slowdrive/data``: 3.11's realpath folds the text after the loop ``L3`` onto the
    drive, 3.13's walks on elsewhere, the kernel gives up (``ELOOP``). Under 3.13 the tests put 3.11's in place."""
    import pathlib

    from tests.slowfake import realpath_311, resolve_311
    c, hang, root = env
    (tmp_path / "elsewhere" / "a" / "b").mkdir(parents=True)
    (root / "L3").symlink_to("L3")
    (root / "B3").symlink_to(tmp_path / "elsewhere" / "a" / "b")
    (root / "A3").symlink_to(f"L3/../B3/../../{os.path.basename(hang.path)}/data/a.txt")
    assert realpath_311(root / "A3") == os.path.join(hang.path, "data", "a.txt")
    monkeypatch.setattr(os.path, "realpath", realpath_311)
    monkeypatch.setattr(pathlib.Path, "resolve", resolve_311)
    return c, hang, root


def test_a_save_through_a_loop_runs_in_the_drives_pool(realpath311):
    c, hang, _ = realpath311
    r = check_hung(c, hang, lambda: c.put("/api/files/text", json={"path": "A3", "content": "x", "base": None},
                                          headers=MUT))
    assert r.json() == no_answer(hang)


def test_a_gitdir_through_a_loop_is_not_read(realpath311, tmp_path):
    from panescope.tmux import model
    _, hang, root = realpath311
    (root / "A3").unlink()
    (root / "A3").symlink_to(f"L3/../B3/../../{os.path.basename(hang.path)}/data/gits")
    os.makedirs(f"{hang.path}/data/gits")
    with open(f"{hang.path}/data/gits/HEAD", "w") as f:
        f.write("ref: refs/heads/main\n")
    repo = tmp_path / "r3"
    repo.mkdir()
    (repo / ".git").write_text(f"gitdir: {root}/A3\n")
    hang.calls.clear()
    hang.hung = True
    got, dt = timed(lambda: model.branch_of(str(repo), stop=tmp_path))
    assert got is None and dt < AT_ONCE, (got, dt)
    assert not hang.calls, hang.calls


def test_a_session_folder_through_a_loop_gets_the_answer_it_got_before(env, tmp_path, monkeypatch):
    """A loop names a drive only to be handled in its pool: the answer stays the one any Python gave before,
    in a projects root and in the home folder (the drive it names lies outside it)."""
    from panescope.routers import sessions
    c, hang, root = env
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(sessions, "HOME", home)
    (root / "lp").symlink_to("lp")
    (home / "lp").symlink_to("lp")
    for cwd in (f"{root}/lp", f"{root}/lp/x", f"{home}/lp", f"{home}/lp/x"):
        r = c.post("/api/sessions", json={"name": "pstest-slow-d", "cwd": cwd}, headers=MUT)
        assert (r.status_code, r.json()["detail"]) == (422, "cwd does not exist"), (cwd, r.text)


def test_a_new_session_on_the_drive_never_gives_tmux_its_folder(env, tmp_path, monkeypatch):
    """tmux's server changes into a new session's folder itself (a drive that stops answering would hold the
    server): a folder on the drive is reached by the pane's shell instead, ``cd`` first; tmux starts at home."""
    from panescope.routers import sessions
    from panescope.tmux import cli
    c, hang, root = env
    monkeypatch.setattr(sessions, "HOME", tmp_path)   # the drive lies in the home folder here
    seen: list[tuple] = []
    real_new, real_run = cli.new_session, cli.run

    async def new_session(*a, **kw):
        seen.append(("new-session", *a))
        return await real_new(*a, **kw)

    async def run(*a, **kw):
        seen.append(a)
        return await real_run(*a, **kw)
    monkeypatch.setattr(cli, "new_session", new_session)
    monkeypatch.setattr(cli, "run", run)
    r = c.post("/api/sessions", json={"name": "pstest-slow-e", "cwd": f"{root}/data"}, headers=MUT)
    assert r.status_code == 201, r.text
    new = next(s for s in seen if s[0] == "new-session")
    assert new[new.index("-c") + 1] == os.fspath(sessions.HOME)
    assert new[new.index("-e") + 1] == f"PANESCOPE_CWD={hang.path}/data"   # under home: its real path
    keys = [s for s in seen if s[0] == "send-keys"]
    assert keys and keys[0][3:5] == ("-l", 'cd -- "$PANESCOPE_CWD"'), keys
    seen.clear()
    r = c.post("/api/sessions", json={"name": "pstest-slow-f", "cwd": f"{root}/proj"}, headers=MUT)
    assert r.status_code == 201, r.text
    new = next(s for s in seen if s[0] == "new-session")
    assert new[new.index("-c") + 1] == f"{root}/proj" and not any(s[0] == "send-keys" for s in seen)
    assert "-e" not in new
    os.makedirs(f"{hang.path}/data/x\ny")   # a line break would end the typed cd early
    bad = c.post("/api/sessions", json={"name": "pstest-slow-g", "cwd": f"{hang.path}/data/x\ny"}, headers=MUT)
    assert (bad.status_code, bad.json()["detail"]) == (422, "invalid cwd")


# --- the new session's folder never becomes shell text ------------------------------------------------------

HOSTILE = ["A\\'B';touch PWN1;#", "$(touch PWN2)", "`touch PWN3`", '"; touch PWN4; "', "-P", " lead",
           "#(touch PWN5)", "a'b\"c\\d $HOME %s {x}", "ü ç ə"]


def _tm(*args: str) -> str:
    import subprocess

    from panescope.tmux import cli
    return subprocess.run([*cli.base_argv(), *args], capture_output=True, text=True, timeout=5).stdout.strip()


def _pane_path(sid: str) -> str:
    return _tm("display", "-p", "-t", f"{sid}:", "#{pane_current_path}")


def test_a_folder_on_the_drive_is_never_typed_into_the_pane(env, tmp_path, monkeypatch):
    """No byte of the folder's name is typed into the pane (shells quote differently: fish reads ``\\'``
    inside single quotes as an escape): it goes in through the session's environment, the typed line is a
    constant, and the pane's shell still ends in the folder, hostile names included."""
    from panescope.routers import sessions
    from panescope.tmux import cli
    c, hang, root = env
    monkeypatch.setattr(sessions, "HOME", tmp_path)
    typed: list[str] = []
    real_run = cli.run

    async def run(*a, **kw):
        if a and a[0] == "send-keys" and "-l" in a:
            typed.append(a[a.index("-l") + 1])
        return await real_run(*a, **kw)
    monkeypatch.setattr(cli, "run", run)
    old_shell = _tm("show", "-gv", "default-shell")
    _tm("set", "-g", "default-shell", "/bin/sh")   # the test server's own; a user's shell setup can take seconds
    made = {}
    try:
        for i, name in enumerate(HOSTILE):
            os.makedirs(f"{hang.path}/data/{name}")
            r = c.post("/api/sessions", json={"name": f"pstest-slow-h{i}", "cwd": f"{root}/data/{name}"},
                       headers=MUT)
            assert r.status_code == 201, (name, r.text)
            made[r.json()["session"]["id"]] = f"{hang.path}/data/{name}"
        assert typed == ['cd -- "$PANESCOPE_CWD"'] * len(HOSTILE), typed
        end = time.monotonic() + 15
        for sid, want in made.items():
            while _pane_path(sid) != want and time.monotonic() < end:
                time.sleep(0.1)
            assert _pane_path(sid) == want, (sid, want)
        time.sleep(0.3)
        assert not [p for p in tmp_path.rglob("PWN*") if p.name.startswith("PWN")]
    finally:
        _tm("set", "-g", "default-shell", old_shell)
        for sid in made:
            _tm("kill-session", "-t", sid)


def test_a_new_session_is_audited_when_its_keys_fail(env, tmp_path, monkeypatch, caplog):
    """The session exists once tmux made it: a failing ``send-keys`` after that still leaves its audit line."""
    from panescope.routers import sessions
    from panescope.tmux import cli
    c, hang, root = env
    monkeypatch.setattr(sessions, "HOME", tmp_path)
    caplog.set_level(logging.INFO, logger="panescope.audit")
    real_run = cli.run

    async def run(*a, **kw):
        if a and a[0] == "send-keys":
            raise cli.TmuxError("send-keys failed", 1, b"")
        return await real_run(*a, **kw)
    monkeypatch.setattr(cli, "run", run)
    for name, body in (("pstest-slow-k1", {"cwd": f"{root}/data"}), ("pstest-slow-k2", {"preset": "claude"})):
        r = c.post("/api/sessions", json={"name": name, **body}, headers=MUT)
        assert r.status_code == 500, r.text
        audit = [rec.getMessage() for rec in caplog.records if rec.name == "panescope.audit"]
        assert any("tmux.new_session" in a and name in a for a in audit), (name, audit)


# --- two marked drives: a path on the other one is resolved in its own pool ----------------------------------

def test_a_rename_onto_another_marked_drive_sees_its_git_folder(env, tmp_path, monkeypatch):
    """Run in drive A's pool, a rename's target on drive B is resolved all the same (in B's pool): a link
    inside B into a ``.git`` folder is refused as everywhere (D49), never followed by the rename."""
    c, hang, root = env
    b = tmp_path / "driveb"
    (b / "repo" / ".git").mkdir(parents=True)
    (b / "link").symlink_to(b / "repo" / ".git")
    (root / "b").symlink_to(b)
    monkeypatch.setenv("PANESCOPE_STORAGE_SLOW", f"{hang.path},{b}")
    r = c.post("/api/files/rename", json={"from": "data/a.txt", "to": "b/link/x"}, headers=MUT)
    assert (r.status_code, r.json()["detail"]) == (403, "git internals are read-only"), r.text
    assert not (b / "repo" / ".git" / "x").exists() and os.path.exists(f"{hang.path}/data/a.txt")


def test_realpath_of_another_drive_in_a_pool_fails_closed_when_it_does_not_answer(env, tmp_path, monkeypatch):
    """In drive A's pool a path on drive B whose pool is stuck gives ``NoAnswer`` for B, never unresolved text."""
    _c, hang, _root = env
    b = tmp_path / "driveb2"
    b.mkdir()
    monkeypatch.setenv("PANESCOPE_STORAGE_SLOW", f"{hang.path},{b}")
    monkeypatch.setattr(slowio.pool_for(str(b)), "submit", lambda *a, **kw: None)
    with pytest.raises(slowio.NoAnswer) as e:
        slowio.submit(hang.path, slowio.realpath, f"{b}/x").result(timeout=5)
    assert e.value.drive == str(b)
    assert slowio.submit(hang.path, slowio.realpath, f"{hang.path}/data").result(timeout=5) == f"{hang.path}/data"


# --- a listing: a mount point of a marked drive is named by its path, never looked at ---------------------

def test_a_listing_names_a_mount_point_of_a_drive_by_its_path(env):
    from panescope.files import ops
    _c, hang, _root = env

    class Entry:   # a folder entry, not a link: only the path's text can tell it is the drive
        name = os.path.basename(hang.path)

        def is_symlink(self):
            return False
    mk = slowio.marked()
    assert ops._slow_child(Entry(), mk, os.path.dirname(hang.path)) == (hang.path, False, hang.path)
    Entry.name = "elsewhere"
    assert ops._slow_child(Entry(), mk, os.path.dirname(hang.path)) is None


# --- git: the config's values, and links inside the git folder --------------------------------------------

GIT_LINKS = ("HEAD", "index", "packed-refs", "refs", "refs/heads/main", "info/exclude")


def test_no_git_starts_through_a_config_value_or_a_link_in_the_git_folder(env, tmp_path, monkeypatch):
    """A config value names the drive in any spelling git reads (quoted parts, escapes, a comment after it,
    a continued line, any key), or a file of the git folder is a link onto it: no git starts. Ordinary values
    and links elsewhere leave the repo its git."""
    c, hang, root = env
    d = hang.path
    os.makedirs(f"{d}/data/gits")
    inc = "[" + "include" + "]"
    confs = {
        "q1": f'{inc}\n\tpath = "{d}"/incl.cfg\n',
        "q2": f'{inc}\n\tpath = "{d[:3]}"{d[3:]}/incl.cfg ; a comment\n',
        "q3": f'[core]\n\tfsmonitor = sh -c "{d}/x"\n',
        "q4": f'{inc} path = {d}/incl.cfg\n',
        "q5": '[core]\n\tworktree = ../../data/x\n',        # relative: through the link into the drive
        "q6": f'[core]\n\texcludesFile = "{d}\\\n/x"\n',      # a continued line
        "q7": f'[core]\n\tattributesFile = "{d}/\\"x\\""\n',   # an escape inside the quotes
    }
    for n, text in confs.items():
        (root / n / ".git").mkdir(parents=True)
        (root / n / ".git" / "config").write_text(text)
    for i, rel in enumerate(GIT_LINKS):
        link = root / f"l{i}" / ".git" / rel
        link.parent.mkdir(parents=True)
        link.symlink_to(f"{d}/data/gits")
    ok = root / "ok1" / ".git"
    (ok / "refs" / "heads").mkdir(parents=True)
    (ok / "config").write_text('[remote "o"]\n\turl = https://example.test/x.git\n'
                               '[core]\n\texcludesFile = ~/ignore ; mine\n')
    (tmp_path / "elsewhere").write_text("ref: refs/heads/main\n")
    (ok / "HEAD").symlink_to(tmp_path / "elsewhere")
    starts = _fake_git(tmp_path, monkeypatch)
    hang.calls.clear()
    hang.hung = True
    r, dt = timed(lambda: c.get("/api/projects", headers=GOOD))
    assert r.status_code == 200 and dt < AT_ONCE, (r.status_code, dt)
    by = {e["name"]: e for e in r.json()["entries"]}
    for n in (*confs, *(f"l{i}" for i in range(len(GIT_LINKS)))):
        assert by[n]["git"] is None, (n, by[n]["git"])
    assert by["ok1"]["git"] is not None
    assert set(starts.read_text().split()) == {os.path.realpath(root / "ok1")}


def test_a_running_git_counts_toward_the_stuck_bound(env, tmp_path, monkeypatch):
    """One git stuck and three running: a fourth never starts (each running one could get stuck too)."""
    import asyncio
    import signal

    from panescope.projects import git
    pids = tmp_path / "pids"
    _fake_git(tmp_path, monkeypatch, f'echo $$ >> "{pids}"\nexec sleep 30')

    class Stuck:
        returncode = None
    monkeypatch.setattr(git, "_stuck", {Stuck()})
    repos = []
    for i in range(4):
        (tmp_path / f"g{i}" / ".git").mkdir(parents=True)
        repos.append(str(tmp_path / f"g{i}"))

    async def go():
        running = [asyncio.create_task(git.run_git(p, "status", timeout=20)) for p in repos[:3]]
        end = time.monotonic() + 5
        while (not pids.exists() or len(pids.read_text().split()) < 3) and time.monotonic() < end:
            await asyncio.sleep(0.02)
        try:
            with pytest.raises(git.GitStuck):
                await asyncio.wait_for(git.run_git(repos[3], "status", timeout=20), 2)
        finally:
            for t in running:
                t.cancel()
            await asyncio.gather(*running, return_exceptions=True)
    try:
        asyncio.run(go())
        assert len(pids.read_text().split()) == 3
    finally:
        for p in pids.read_text().split() if pids.exists() else []:
            try:
                os.kill(int(p), signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_the_first_list_on_a_hang_runs_git_while_it_waits_for_the_drive(env, tmp_path, monkeypatch):
    """While the list waits for the drive's reads (up to the pool's limit), the repos found so far already
    run their git: the answer comes after the longer of the two, not after both one after the other."""
    c, hang, root = env
    monkeypatch.setattr(slowio, "LIMIT", 2.0)
    (root / "plain" / ".git").mkdir(parents=True)
    _fake_git(tmp_path, monkeypatch, "sleep 1")   # status, then log: 2 s
    hang.hung = True
    r, dt = timed(lambda: c.get("/api/projects", headers=GOOD))
    assert r.status_code == 200, r.text
    by = {e["name"]: e for e in r.json()["entries"]}
    assert by["plain"]["git"] is not None and by["data"].get("no_answer"), by
    assert dt < 3.3, dt   # one after the other: 4 s
