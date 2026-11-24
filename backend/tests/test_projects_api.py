"""/api/projects routes (D57–D59): security, shapes, detail confinement, overrides +
audit, and pane / process / container linking with fakes."""
from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from panescope.config import Settings
from panescope.main import create_app
from panescope.projects import classify, docker, git, service
from tests.conftest import ORIGIN, SECRET
from tests.projects_tree import GIT_ENV, build_tree, g, init_repo

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}
DOCKER_CALLS: list = []
MUT = {**GOOD, "Origin": ORIGIN, "X-Auth-Email": "op@example.test"}

ENTRY_KEYS = {"root", "path", "name", "kind", "guess", "override", "hidden", "symlink", "mtime", "markers",
              "readme", "claude_md", "git", "panes", "procs", "containers"}
DETAIL_KEYS = ENTRY_KEYS | {"commits", "changes", "changes_truncated", "top_procs"}

PS = "\n".join(json.dumps(d) for d in [
    {"Names": "alpha-web-1", "State": "running", "Status": "Up 2 hours", "Image": "nginx:1",
     "Labels": "com.docker.compose.project=alpha,com.docker.compose.service=web,"
               "com.docker.compose.project.working_dir={root}/alpha"},
    {"Names": "ml-db-1", "State": "exited", "Status": "Exited (0) 3 days ago", "Image": "pg",
     "Labels": "com.docker.compose.project.working_dir={root}/Teaching/ml101/deploy,x=a,b"},
    {"Names": "other", "State": "running", "Status": "Up", "Image": "busybox", "Labels": "a=b"},
    {"Names": "far", "State": "running", "Status": "Up", "Image": "x",
     "Labels": "com.docker.compose.project.working_dir=/srv/elsewhere"},
]) + "\nnot json\n"


@pytest.fixture
def proot(tmp_path, monkeypatch):
    root = build_tree(tmp_path / "P", tmp_path / "outside")
    import shutil
    shutil.rmtree(root / "alpha" / ".git")
    for k, v in GIT_ENV.items():
        monkeypatch.setenv(k, v)
    init_repo(root / "alpha")
    g(root / "alpha", "add", "-A")
    g(root / "alpha", "commit", "-q", "--amend", "--no-edit")
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", str(root))
    monkeypatch.setenv("PANESCOPE_PROJECTS_STATE", str(tmp_path / "state" / "projects.json"))
    calls = DOCKER_CALLS
    calls.clear()

    async def runner():
        calls.append(1)
        return PS.replace("{root}", str(root))

    cont = docker.Containers(runner=runner)
    monkeypatch.setattr(docker, "_default", cont)
    classify.clear_cache()
    git.clear_cache()
    yield root
    classify.clear_cache()
    git.clear_cache()


@pytest.fixture
def api(proot):
    return TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN)))


def put(c, body, headers=MUT, **kw):
    return c.put("/api/projects/override", json=body, headers=headers, **kw)


# --- security --------------------------------------------------------------------------------

ROUTES = [("GET", "/api/projects", None), ("GET", "/api/projects/detail?path=alpha", None),
          ("PUT", "/api/projects/override", {"path": "Writing", "kind": "collection"})]


@pytest.mark.parametrize("method,path,body", ROUTES)
def test_missing_secret_401(api, method, path, body):
    assert api.request(method, path, json=body, headers={"Origin": ORIGIN}).status_code == 401


@pytest.mark.parametrize("method,path,body", ROUTES)
def test_wrong_secret_403(api, method, path, body):
    r = api.request(method, path, json=body, headers={"X-Panescope-Secret": "x" * 40, "Origin": ORIGIN})
    assert r.status_code == 403


@pytest.mark.parametrize("origin", [None, "https://evil.example", ORIGIN + ".evil", "null"])
def test_put_bad_origin_403(api, proot, origin):
    h = dict(GOOD)
    if origin:
        h["Origin"] = origin
    r = put(api, {"path": "Writing", "kind": "collection"}, headers=h)
    assert r.status_code == 403
    assert not (proot.parent / "state" / "projects.json").exists()


@pytest.mark.parametrize("ctype", ["text/plain", "application/x-www-form-urlencoded", "application/octet-stream"])
def test_put_needs_json_415(api, ctype):
    r = api.put("/api/projects/override", content=json.dumps({"path": "Writing", "kind": "collection"}),
                headers={**MUT, "Content-Type": ctype})
    assert r.status_code == 415


# --- list ------------------------------------------------------------------------------------

def test_list_shape(api, proot):
    r = api.get("/api/projects", headers=GOOD)
    assert r.status_code == 200
    d = r.json()
    assert d["root"] == str(proot) and d["ts"] > 0
    by = {e["path"]: e for e in d["entries"]}
    assert list(by) == ["agents", "alpha", "beta", "comp", "Empty", "linked", "Teaching", "Writing", "wt"]
    for e in d["entries"]:
        assert set(e) == ENTRY_KEYS | ({"children"} if e["kind"] == "collection" else set())
        assert e["procs"] is None              # recorder disabled in tests (D59)
    a = by["alpha"]
    assert a["kind"] == a["guess"] == "project" and a["override"] is None and a["hidden"] is False
    assert a["markers"] == [".git", "CLAUDE.md", "README.md"]
    assert a["readme"] == "alpha/README.md" and a["claude_md"] == "alpha/CLAUDE.md"
    assert a["git"]["branch"] == "main" and a["git"]["dirty"] is False
    assert a["git"]["last_commit"]["subject"] == "first commit"
    assert a["panes"] == []
    assert a["containers"] == [{"name": "alpha-web-1", "state": "running", "status": "Up 2 hours",
                                "image": "nginx:1", "service": "web"}]
    assert by["beta"]["git"] is None
    assert by["wt"]["git"] == {"error": by["wt"]["git"]["error"]}   # broken .git file: error, not 500
    assert by["linked"]["symlink"] is True
    c = by["Teaching"]
    assert [x["path"] for x in c["children"]] == ["Teaching/ml101", "Teaching/notes"]
    assert c["children"][0]["containers"][0]["name"] == "ml-db-1"
    assert c["containers"][0]["name"] == "ml-db-1"               # inside the collection too
    assert {x["kind"] for x in c["children"]} == {"project", "folder"}
    assert DOCKER_CALLS == [1]


def test_list_hidden_param(api):
    assert put(api, {"path": "beta", "kind": "hidden"}).status_code == 200
    assert put(api, {"path": "Teaching/notes", "kind": "hidden"}).status_code == 200
    d = api.get("/api/projects", headers=GOOD).json()
    assert "beta" not in [e["path"] for e in d["entries"]]
    c = [e for e in d["entries"] if e["path"] == "Teaching"][0]
    assert [x["path"] for x in c["children"]] == ["Teaching/ml101"]
    d = api.get("/api/projects?hidden=1", headers=GOOD).json()
    b = [e for e in d["entries"] if e["path"] == "beta"][0]
    assert b["hidden"] is True and b["override"] == "hidden" and b["kind"] == "project"
    assert api.get("/api/projects?hidden=yes", headers=GOOD).status_code == 422


# --- detail ----------------------------------------------------------------------------------

def test_detail(api, proot):
    (proot / "alpha" / "new.txt").write_text("")
    r = api.get("/api/projects/detail", params={"path": "alpha"}, headers=GOOD)
    assert r.status_code == 200
    d = r.json()
    assert set(d) == DETAIL_KEYS
    assert [c["subject"] for c in d["commits"]] == ["first commit"]
    assert d["changes"] == [{"path": "new.txt", "status": "??"}] and d["changes_truncated"] is False
    assert d["git"]["untracked"] == 1 and d["top_procs"] == []
    d = api.get("/api/projects/detail", params={"path": "Teaching/ml101"}, headers=GOOD).json()
    assert d["kind"] == "project" and d["commits"] == [] and d["git"] is None
    d = api.get("/api/projects/detail", params={"path": "Teaching"}, headers=GOOD).json()
    assert d["kind"] == "collection" and len(d["children"]) == 2


@pytest.mark.parametrize("path", ["", "..", "../P", "/etc", str("/") + "tmp", "nonexistent", "alpha/",
                                  "alpha/src", "./alpha", "Teaching/.hidden", ".claude", "file.txt",
                                  "broken", "Writing/2025", "alpha\x00", "%2e%2e", "Teaching//ml101"])
def test_detail_404_outside_classification(api, path):
    r = api.get("/api/projects/detail", params={"path": path}, headers=GOOD)
    assert r.status_code == 404


def test_detail_needs_path(api):
    assert api.get("/api/projects/detail", headers=GOOD).status_code == 422


# --- override --------------------------------------------------------------------------------

def test_override_and_audit(api, proot, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    r = put(api, {"path": "Writing", "kind": "collection"})
    assert r.status_code == 200
    rep = [e for e in r.json()["entries"] if e["path"] == "Writing"][0]
    assert rep["kind"] == "collection" and rep["guess"] == "folder" and rep["override"] == "collection"
    assert [c["path"] for c in rep["children"]] == ["Writing/2025"]
    audit = [x.getMessage() for x in caplog.records if x.name == "panescope.audit"]
    assert any(a.startswith("op@example.test projects.override") and '"kind": "collection"' in a
               and '"path": "Writing"' in a for a in audit)
    state = json.loads((proot.parent / "state" / "projects.json").read_text())
    assert state == {"v": 1, "overrides": {"Writing": "collection"}}
    assert put(api, {"path": "Writing/2025", "kind": "project"}).status_code == 200
    r = put(api, {"path": "Writing", "kind": "auto"})
    rep = [e for e in r.json()["entries"] if e["path"] == "Writing"][0]
    assert rep["kind"] == "folder" and rep["override"] is None and "children" not in rep


def test_override_hidden_returns_with_hidden_param(api):
    r = put(api, {"path": "beta", "kind": "hidden"}, params={"hidden": "1"})
    assert [e for e in r.json()["entries"] if e["path"] == "beta"][0]["hidden"] is True


@pytest.mark.parametrize("body,code", [
    ({"path": "Teaching/ml101", "kind": "collection"}, 422),   # collections do not nest
    ({"path": "alpha", "kind": "folder"}, 422),
    ({"path": "alpha", "kind": "Project"}, 422),
    ({"path": "alpha"}, 422),
    ({"path": "alpha", "kind": "hidden", "x": 1}, 422),
    ({"path": 5, "kind": "hidden"}, 422),
    ({"path": "nope", "kind": "hidden"}, 404),
    ({"path": "../etc", "kind": "hidden"}, 404),
    ({"path": "/etc", "kind": "hidden"}, 404),
    ({"path": ".claude", "kind": "hidden"}, 404),
    ({"path": "Writing/2025", "kind": "project"}, 404),       # not a collection child (yet)
    ({"path": "x" * 5000, "kind": "hidden"}, 422),
])
def test_override_refused(api, proot, body, code):
    assert put(api, body).status_code == code
    assert not (proot.parent / "state" / "projects.json").exists()


# --- linking ---------------------------------------------------------------------------------

def _lp(pid, project, cpu, rss=100, *, user="me", guessed=False, gpu=None):
    return {"pid": pid, "user": user, "name": "python", "cmdline": "python x", "cpu": cpu, "rss": rss,
            "gpu_mem": gpu, "gpus": [], "start_time": 1.0, "container": None, "pane": None,
            "project": {"name": project, "guessed": guessed} if project else None, "cwd": None}


def test_linking_via_app_state(api, proot):
    panes = {
        "%1": {"id": "%1", "target": "s:0.0", "kind": "claude", "status": "working",
               "cwd": str(proot / "alpha" / "src")},
        "%2": {"id": "%2", "target": "s:1.0", "kind": "shell", "status": "idle",
               "cwd": str(proot / "Teaching" / "ml101")},
        "%3": {"id": "%3", "target": "s:2.0", "kind": "shell", "status": "idle", "cwd": "/tmp"},
        "%4": {"id": "%4", "target": "s:3.0", "kind": "other", "status": "running", "cwd": ""},
    }
    api.app.state.tmux = SimpleNamespace(model=SimpleNamespace(panes=panes))
    procs = [_lp(1, "alpha", 50.0, gpu=1000), _lp(2, "alpha", 25.5, gpu=None), _lp(3, "Teaching/ml101", 1.0),
             _lp(4, "alpha", 99.0, user="bob", guessed=True), _lp(5, "beta", 3.0, user="bob"),
             _lp(6, None, 70.0)]
    procs += [_lp(100 + i, "alpha", float(i)) for i in range(12)]
    asked = []

    class Live:
        def get(self, **kw):
            asked.append(kw)
            return {"ts": 1, "interval": 1, "procs": procs}

    api.app.state.procs = SimpleNamespace(recorder=object(), live=Live())
    me = service.backend_user()
    for p in procs:
        if p["user"] == "me":
            p["user"] = me
    d = api.get("/api/projects", headers=GOOD).json()
    by = {e["path"]: e for e in d["entries"]}
    assert by["alpha"]["panes"] == [{"id": "%1", "target": "s:0.0", "kind": "claude", "status": "working",
                                     "cwd": str(proot / "alpha" / "src")}]
    ml = by["Teaching"]["children"][0]
    assert ml["panes"][0]["id"] == "%2" and by["Teaching"]["panes"] == []
    a = by["alpha"]["procs"]
    assert a["count"] == 14 and a["cpu"] == round(75.5 + sum(range(12)), 2)
    assert a["rss"] == 1400 and a["gpu_mem"] == 1000
    assert ml["procs"] == {"count": 1, "cpu": 1.0, "rss": 100, "gpu_mem": 0}
    assert by["beta"]["procs"] == {"count": 1, "cpu": 3.0, "rss": 100, "gpu_mem": 0}  # not guessed: kept
    assert by["Empty"]["procs"] == {"count": 0, "cpu": 0, "rss": 0, "gpu_mem": 0}
    assert asked[0]["user"] == me
    det = api.get("/api/projects/detail", params={"path": "alpha"}, headers=GOOD).json()
    assert [p["pid"] for p in det["top_procs"]] == [1, 2, 111, 110, 109, 108, 107, 106, 105, 104]
    assert det["procs"]["count"] == 14


def test_pane_links_carry_another_servers_name(api, proot):
    """panes come from every running watcher; one of another server carries its name, the default's none."""
    cwd = str(proot / "alpha" / "src")
    pane = {"id": "%1", "target": "s:0.0", "kind": "shell", "status": "idle", "cwd": cwd}
    api.app.state.tmux = SimpleNamespace(model=SimpleNamespace(panes={"%1": dict(pane)}))
    api.app.state.tmux_servers = SimpleNamespace(_services={
        "other": SimpleNamespace(model=SimpleNamespace(panes={"%1": {**pane, "target": "o:0.0"}}))})
    d = api.get("/api/projects", headers=GOOD).json()
    alpha = next(e for e in d["entries"] if e["path"] == "alpha")
    assert alpha["panes"] == [{**pane}, {**pane, "target": "o:0.0", "server": "other"}]


def test_procs_unavailable_is_null(api):
    api.app.state.procs = SimpleNamespace(recorder=None, live=object())
    assert all(e["procs"] is None for e in api.get("/api/projects", headers=GOOD).json()["entries"])

    class Broken:
        def get(self, **kw):
            raise RuntimeError("boom")

    api.app.state.procs = SimpleNamespace(recorder=object(), live=Broken())
    assert all(e["procs"] is None for e in api.get("/api/projects", headers=GOOD).json()["entries"])


def test_proc_groups_rule():
    procs = [_lp(1, "a", 1, user="me", guessed=True), _lp(2, "a", 1, user="x", guessed=True),
             _lp(3, "a", 1, user="x", guessed=False), _lp(4, None, 1)]
    assert [p["pid"] for p in service._proc_groups(procs, "me")["a"]] == [1, 3]
    assert service._summary([], gpu_known=False)["gpu_mem"] is None


# --- docker ----------------------------------------------------------------------------------

def test_docker_parse_and_match(tmp_path):
    (tmp_path / "proj" / "sub").mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "proj")
    text = "\n".join(json.dumps(d) for d in [
        {"Names": "a", "State": "running", "Status": "Up", "Image": "i",
         "Labels": f"com.docker.compose.project.working_dir={tmp_path}/link,com.docker.compose.service=s"},
        {"Names": "b", "State": "exited", "Status": "Exited", "Image": "j",
         "Labels": f"com.docker.compose.project.working_dir={tmp_path}/proj/sub"},
        {"Names": "c", "State": "running", "Status": "Up", "Image": "k",
         "Labels": f"com.docker.compose.project.working_dir={tmp_path}/projX"},
        {"Names": "d", "Labels": {"com.docker.compose.project.working_dir": f"{tmp_path}/proj"}},
    ])
    items = docker.parse_ps(text)
    real = str((tmp_path / "proj").resolve())
    assert [c["name"] for c in docker.Containers.match(items, real)] == ["a", "b", "d"]
    assert docker.Containers.match(items, real)[0]["service"] == "s"
    assert docker.Containers.match(items, real)[1]["service"] is None
    assert docker.parse_labels("a=1,b=x,y,c=") == {"a": "1", "b": "x,y", "c": ""}


def test_docker_cache_and_failures():
    calls = []

    async def ok():
        calls.append(1)
        return json.dumps({"Names": "a", "Labels": "com.docker.compose.project.working_dir=/srv/a"})

    c = docker.Containers(runner=ok)

    async def twice():
        return await c.for_path("/srv/a"), await c.for_path("/srv")

    one, two = asyncio.run(twice())
    assert one[0]["name"] == "a" and two[0]["name"] == "a" and calls == [1]   # cached 60 s

    async def missing():
        raise FileNotFoundError("docker")

    async def slow():
        await asyncio.sleep(30)

    async def bad():
        raise RuntimeError("permission denied")

    for r in (missing, bad):
        assert asyncio.run(docker.Containers(runner=r).for_path("/srv/a")) == []
    c = docker.Containers(runner=slow)
    import panescope.projects.docker as dm
    old = dm.TIMEOUT
    dm.TIMEOUT = -0.9   # wait_for(TIMEOUT + 1) → 0.1 s
    try:
        assert asyncio.run(c.for_path("/srv/a")) == []
    finally:
        dm.TIMEOUT = old


def test_docker_real_runner_missing_binary(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert asyncio.run(docker.Containers().for_path("/srv")) == []


def test_git_error_never_500(api, proot, monkeypatch):
    monkeypatch.setattr(git, "GIT", str(proot / "no-git"))
    d = api.get("/api/projects", headers=GOOD).json()
    assert [e for e in d["entries"] if e["path"] == "alpha"][0]["git"] == {"error": "git not found"}
    r = api.get("/api/projects/detail", params={"path": "alpha"}, headers=GOOD)
    assert r.status_code == 200 and r.json()["git"] == {"error": "git not found"} and r.json()["commits"] == []


def test_docker_format_avoids_size():
    # {{json .}} renders .Size, which makes docker compute disk usage (≈10 s here)
    assert "Size" not in docker.PS_FORMAT and "{{json .}}" not in docker.PS_FORMAT
    sample = (docker.PS_FORMAT.replace("{{json .Names}}", '"n"').replace("{{json .State}}", '"running"')
              .replace("{{json .Status}}", '"Up"').replace("{{json .Image}}", '"i"')
              .replace("{{json .Labels}}", '"com.docker.compose.project.working_dir=/srv/a"'))
    assert docker.parse_ps(sample)[0]["name"] == "n"
