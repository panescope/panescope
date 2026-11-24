"""Posting and withdrawing over the API (``POST /api/decisions``, ``DELETE /api/decisions/{id}``),
the machine field, the per-machine caps, and a machine's answer.

Through the proxy-mode app: the full-access identity is an email, a machine is a decisions
certificate's subject (``X-Auth-Cert-Subject`` with ``OU=decisions``). The gate's own rules for that
certificate are in ``test_route_security.py``; here are the routes behind it.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from panescope import config
from panescope.cli import decide
from panescope.config import Settings
from panescope.decisions import folders, posting, schema, store
from panescope.main import create_app
from tests.conftest import ORIGIN, SECRET

WHO = "op@example.test"
BOX, OTHER = "build-box", "lab-box"
READ = {"X-Panescope-Secret": SECRET, "X-Auth-Email": WHO}
FULL = {**READ, "Origin": ORIGIN, "Content-Type": "application/json"}


def machine(name: str = BOX, write: bool = True) -> dict:
    h = {"X-Panescope-Secret": SECRET, "X-Auth-Cert-Subject": f"CN={name},OU=decisions,O=panescope"}
    return {**h, "Origin": ORIGIN, "Content-Type": "application/json"} if write else h


def body(**over) -> dict:
    b = {"asked_by": {"phase": "build", "step": "2"}, "question": "Which one?", "context": "",
         "options": [{"key": "a", "label": "First", "pluses": [], "minuses": []},
                     {"key": "b", "label": "Second", "pluses": [], "minuses": []}],
         "recommendation": "a", "why": "", "why_otherwise": "", "folder": "/home/demo/proj"}
    b.update(over)
    return b


def flag(**over) -> dict:
    return {"kind": "flag", "asked_by": {"phase": "build", "step": "2"}, "chosen": "Kept it", "why": "cheap",
            "folder": "/home/demo/proj", **over}


@pytest.fixture
def ddir(tmp_path, monkeypatch) -> Path:
    cfg = tmp_path / "panescope.toml"
    cfg.write_text(f'[paths]\nstate_dir = "{tmp_path / "state"}"\n[decisions]\nmax_open_per_machine = 3\n')
    monkeypatch.setenv("PANESCOPE_CONFIG", str(cfg))
    monkeypatch.setattr(store, "_posted", {})
    config.reload()
    yield tmp_path / "state" / "decisions"
    config.reload()


@pytest.fixture
def api(ddir) -> TestClient:
    return TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN)))


def post(api: TestClient, obj, headers=None):
    return api.post("/api/decisions", headers=headers or FULL, content=json.dumps(obj))


def journal(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "panescope.audit"]


# ------------------------------------------------------------------ posting

def test_a_machine_posts_and_the_server_writes_its_name(api, ddir, caplog):
    with caplog.at_level(logging.INFO, logger="panescope.audit"):
        r = post(api, body(), machine())
    assert r.status_code == 201, r.text
    got = r.json()
    assert got["machine"] == BOX and got["status"] == "open" and got["folder"] == "/home/demo/proj"
    on_disk = json.loads((ddir / f"{got['id']}.json").read_text())
    assert on_disk["machine"] == BOX and (ddir / f"{got['id']}.json").stat().st_mode & 0o777 == 0o600
    assert api.get(f"/api/decisions/{got['id']}", headers=READ).json() == got
    assert api.get("/api/decisions", headers=READ).json()["decisions"][0]["machine"] == BOX
    # audited in the journal, with the machine; never in the answers' audit file
    assert any(m.startswith(f"cert:{BOX} decisions.post ") and got["id"] in m and BOX in m for m in journal(caplog))
    assert not (ddir / schema.AUDIT_FILE).exists()


def test_a_full_access_identity_posts_as_the_local_command_does(api, ddir):
    r = post(api, body())
    assert r.status_code == 201, r.text
    got = r.json()
    assert got["machine"] is None
    assert "machine" not in json.loads((ddir / f"{got['id']}.json").read_text())  # the file a local post writes
    assert decide.state(ddir, got["id"])["question"] == "Which one?"


@pytest.mark.parametrize("headers", [None, machine()])
def test_the_poster_cannot_name_the_machine(api, ddir, headers):
    r = post(api, body(machine=OTHER), headers)
    assert r.status_code == 422 and "machine is set by the panel" in r.json()["detail"]
    with pytest.raises(schema.Invalid, match="machine is set by the panel"):
        decide.post(body(machine=OTHER), ddir)
    assert not ddir.exists() or not [p for p in ddir.iterdir() if p.name.endswith(".json")]


REFUSED = [
    body(id="20261111-120000-abcdef"), body(created="2026-11-11T00:00:00+00:00"), body(extra=1),
    body(answer="a"), body(identity="x"), body(status="answered"), body(recommendation="z"),
    body(question="x" * 501), body(question=" "), body(question="a\x00b"), body(question="a\u202eb"),
    body(question="q\ud800"), body(options=[]), body(asked_by={"phase": "p"}), body(kind="note"),
    body(kind="risk"), body(folder="relative/x"), body(folder="/a\nb"), body(folder=7),
    flag(chosen=""), flag(options=[]), flag(objection=True), [1, 2], "text", None,
]


@pytest.mark.parametrize("bad", REFUSED, ids=range(len(REFUSED)))
@pytest.mark.parametrize("who", ["full", "machine"])
def test_both_doors_refuse_the_same_things(api, ddir, tmp_path, bad, who):
    """The route runs the command's code: the same refusal, the same reason, nothing written."""
    with pytest.raises(schema.Invalid) as e:
        decide.post(bad, tmp_path / "cli", "/home/demo/proj" if not isinstance(bad, dict) or "folder" not in bad
                    else None)
    r = api.post("/api/decisions", headers=FULL if who == "full" else machine(), content=json.dumps(bad))
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == "refused: " + schema._safe(str(e.value))[:300]
    assert not (tmp_path / "cli").exists() or not list((tmp_path / "cli").iterdir())
    assert not ddir.exists() or not [p for p in ddir.iterdir() if p.name.endswith(".json")]


def test_the_api_needs_the_folder(api, ddir):
    b = body()
    del b["folder"]
    r = post(api, b, machine())
    assert r.status_code == 422 and "folder: missing" in r.json()["detail"]


def test_a_windows_folder_is_kept_in_its_stored_form(api, ddir):
    r = post(api, body(folder="/C:/Users/demo/proj"), machine())
    assert r.status_code == 201 and r.json()["folder"] == "/C:/Users/demo/proj"


@pytest.mark.parametrize("given, stored", [
    ("/c:/Users/demo/proj", "/C:/Users/demo/proj"), ("/C:\\Users\\demo\\proj", "/C:/Users/demo/proj"),
    ("/d:\\Users/demo\\proj\\", "/D:/Users/demo/proj"), ("/c:", "/C:"), ("/c:\\", "/C:"),
    ("/C:/Users//demo/./proj", "/C:/Users/demo/proj"),
    # not a drive: a backslash stays an ordinary character of the name
    ("/home/demo/a\\b", "/home/demo/a\\b"), ("/cc:/x", "/cc:/x"), ("/c:x\\y", "/c:x\\y"), ("/1:\\x", "/1:\\x"),
])
def test_a_windows_folder_has_one_form(given, stored):
    assert folders.normalize(given) == stored


def test_both_doors_store_and_find_a_windows_folder_in_one_form(api, ddir, tmp_path):
    one = post(api, body(folder="/c:/Users/demo/proj"), machine()).json()
    two = post(api, body(folder="/C:\\Users\\demo\\proj"), machine()).json()
    assert one["folder"] == two["folder"] == "/C:/Users/demo/proj"
    assert json.loads((ddir / f"{two['id']}.json").read_text())["folder"] == "/C:/Users/demo/proj"
    assert folders.machine_home(two["folder"]) == "/C:/Users/demo"
    for q in ("/C:/Users/demo/proj", "/c:/Users/demo/proj", "/C:%5CUsers%5Cdemo%5Cproj%5Cdeep"):
        r = api.get(f"/api/decisions?machine={BOX}&folder={q}", headers=READ)
        assert sorted(x["id"] for x in r.json()["decisions"]) == sorted([one["id"], two["id"]]), q
    did = decide.post(body(folder="/c:\\Users\\demo\\proj"), tmp_path / "cli")
    assert decide.state(tmp_path / "cli", did)["folder"] == "/C:/Users/demo/proj"


@pytest.mark.parametrize("raw, code", [(b"not json", 422), (b"\xff", 422), (b"[" * 100_000, 413),
                                       (json.dumps(body(context="x" * 70_000)).encode(), 413)])
def test_malformed_and_oversized_bodies(api, ddir, raw, code):
    r = api.post("/api/decisions", headers=machine(), content=raw)
    assert r.status_code == code, r.text
    assert "x" * 50 not in r.text  # never echoed


def _raw(app, path: str, headers: dict, length: str | None, chunks: int, size: int = 4096):
    """Send ``chunks`` chunks of ``size`` bytes straight to the ASGI app (no test client in between,
    so a false or missing Content-Length reaches it as sent); returns (status, bytes it pulled)."""
    import asyncio

    pulled = 0
    sent = 0
    status: list[int] = []
    hdrs = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    if length is not None:
        hdrs.append((b"content-length", length.encode()))
    else:
        hdrs.append((b"transfer-encoding", b"chunked"))
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
             "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
             "root_path": "", "headers": hdrs, "client": ("127.0.0.1", 5), "server": ("127.0.0.1", 80)}

    async def receive():
        nonlocal pulled, sent
        if sent >= chunks:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent += 1
        pulled += size
        return {"type": "http.request", "body": b"[" * size, "more_body": sent < chunks}

    async def send(msg):
        if msg["type"] == "http.response.start":
            status.append(msg["status"])

    asyncio.run(app(scope, receive, send))
    return status[0], pulled


def _answer_path(api) -> str:
    r = post(api, body())
    assert r.status_code == 201, r.text
    return f"/api/decisions/{r.json()['id']}/answer"


@pytest.mark.parametrize("who", ["machine", "full"])
@pytest.mark.parametrize("route", ["post", "answer"])
def test_a_body_over_the_cap_is_never_read_whole(api, ddir, who, route):
    from panescope.routers import decisions as router

    h = machine() if who == "machine" else FULL
    path = "/api/decisions" if route == "post" else _answer_path(api)
    many = 10_000  # 40 MB if it were all read
    # a declared length over the cap: refused before a byte is read
    assert _raw(api.app, path, h, str(router.BODY_MAX + 1), many) == (413, 0)
    # no length, and a false one: cut off at the cap
    for length in (None, "10"):
        code, pulled = _raw(api.app, path, h, length, many)
        assert code == 413 and pulled <= router.BODY_MAX + 4096, (length, pulled)
    # a length that is not a number
    assert _raw(api.app, path, h, "1e3", 1)[0] == 400
    assert not list(ddir.glob("*.answer.json"))
    if route == "post":
        assert not ddir.exists() or not list(ddir.glob("*.json"))


def test_a_body_under_the_cap_still_reads_in_chunks(api, ddir):
    raw = json.dumps(body()).encode()
    r = api.post("/api/decisions", headers=machine(), content=iter([raw[:10], raw[10:]]))
    assert r.status_code == 201, r.text


def test_posting_needs_the_origin_and_json(api, ddir):
    h = machine()
    assert api.post("/api/decisions", headers={k: v for k, v in h.items() if k != "Origin"},
                    content=json.dumps(body())).status_code == 403
    assert api.post("/api/decisions", headers={**h, "Content-Type": "text/plain"},
                    content=json.dumps(body())).status_code == 415
    assert not ddir.exists() or not list(ddir.iterdir())


# ------------------------------------------------------------------ caps

def test_a_machine_is_held_to_its_open_posts(api, ddir):
    ids = [post(api, body(), machine()).json()["id"] for _ in range(3)]
    r = post(api, flag(), machine())
    assert r.status_code == 429 and "cap" in r.json()["detail"]
    assert post(api, body(), machine(OTHER)).status_code == 201   # another machine has its own
    assert post(api, body()).status_code == 201                    # full access has none
    # an answer frees a place
    assert api.post(f"/api/decisions/{ids[0]}/answer", headers=FULL, json={"option": "a"}).status_code == 200
    assert post(api, body(), machine()).status_code == 429         # ... but the hour's count holds


def test_open_posts_count_by_the_file_not_by_the_process(ddir):
    """The open cap reads the directory, so a restart does not reset it; answered and expired do not count."""
    ddir.mkdir(parents=True)
    a = posting.post(body(), ddir, machine=BOX, current=False)
    posting.post(body(), ddir, machine=BOX, current=False)
    posting.post(body(), ddir, machine=OTHER, current=False)
    posting.post(body(), ddir, current=False)
    assert posting.open_by(ddir, BOX) == 2
    store.answer(a, "a", "", WHO, ddir)
    assert posting.open_by(ddir, BOX) == 1
    with pytest.raises(store.TooMany):
        store.post(body(), BOX, ddir, cap=1)


def test_the_hourly_cap_stops_a_post_and_withdraw_loop(ddir):
    t = 1000.0
    for i in range(3):
        did = store.post(body(), BOX, ddir, now=t + i)["id"]
        posting.withdraw(ddir, did, BOX)
    with pytest.raises(store.TooMany, match="hour"):
        store.post(body(), BOX, ddir, now=t + 10)
    assert store.post(body(), BOX, ddir, now=t + store.RATE_WINDOW + 10)["machine"] == BOX


def test_the_cap_is_a_config_key(tmp_path, monkeypatch):
    cfg = tmp_path / "p.toml"
    for v, ok in (("0", False), ("-1", False), ('"x"', False), ("1", True), ("50", True)):
        cfg.write_text(f"[decisions]\nmax_open_per_machine = {v}\n")
        monkeypatch.setenv("PANESCOPE_CONFIG", str(cfg))
        config.reload()
        if ok:
            assert config.value("decisions.max_open_per_machine") == int(v)
        else:
            with pytest.raises(config.ConfigError):
                config.value("decisions.max_open_per_machine")
    cfg.write_text("")
    config.reload()
    assert config.value("decisions.max_open_per_machine") == 50
    config.reload()


# ------------------------------------------------------------------ withdrawing

def test_a_machine_withdraws_its_own_posts_only(api, ddir, caplog):
    mine = post(api, body(), machine()).json()["id"]
    theirs = post(api, body(), machine(OTHER)).json()["id"]
    local = post(api, body()).json()["id"]
    with caplog.at_level(logging.INFO, logger="panescope.audit"):
        assert api.delete(f"/api/decisions/{theirs}", headers=machine(write=False) | {"Origin": ORIGIN}).status_code == 403
        assert api.delete(f"/api/decisions/{local}", headers=machine() ).status_code == 403
        r = api.delete(f"/api/decisions/{mine}", headers=machine())
    assert r.status_code == 200 and r.json() == {"id": mine, "withdrawn": True}
    assert not (ddir / f"{mine}.json").exists() and (ddir / "withdrawn" / f"{mine}.json").exists()
    assert (ddir / f"{theirs}.json").exists() and (ddir / f"{local}.json").exists()
    assert [m for m in journal(caplog) if "decisions.withdraw" in m] == [
        f'cert:{BOX} decisions.withdraw {json.dumps({"id": mine, "machine": BOX}, sort_keys=True)}']
    assert not (ddir / schema.AUDIT_FILE).exists()
    assert api.get(f"/api/decisions/{mine}", headers=READ).status_code == 404


def test_full_access_withdraws_any_post_as_the_local_command_does(api, ddir):
    theirs = post(api, body(), machine()).json()["id"]
    local = post(api, body()).json()["id"]
    for did in (theirs, local):
        r = api.delete(f"/api/decisions/{did}", headers=FULL)
        assert r.status_code == 200, r.text
    assert api.get("/api/decisions", headers=READ).json()["decisions"] == []


def test_withdraw_refusals(api, ddir):
    did = post(api, body(), machine()).json()["id"]
    assert api.post(f"/api/decisions/{did}/answer", headers=FULL, json={"option": "a"}).status_code == 200
    r = api.delete(f"/api/decisions/{did}", headers=machine())
    assert r.status_code == 409 and "answered" in r.json()["detail"]
    assert api.delete("/api/decisions/20261111-120000-abcdef", headers=machine()).status_code == 404
    assert api.delete("/api/decisions/x", headers=FULL).status_code == 404
    assert api.delete(f"/api/decisions/{did}", headers={**machine(), "Origin": "https://evil.example"}).status_code == 403


def test_an_unreadable_post_is_nobodys_to_withdraw_over_the_api(ddir):
    ddir.mkdir(parents=True)
    did = "20261111-120000-abcdef"
    (ddir / f"{did}.json").write_text("{not json")
    with pytest.raises(posting.NotOwner):
        posting.withdraw(ddir, did, BOX)
    assert (ddir / f"{did}.json").exists()


# ------------------------------------------------------------------ a machine's answer

def test_a_machines_answer_carries_its_scope_everywhere(api, ddir, caplog):
    did = post(api, body()).json()["id"]
    with caplog.at_level(logging.INFO, logger="panescope.audit"):
        r = api.post(f"/api/decisions/{did}/answer", headers=machine(), json={"option": "b", "comment": "c"})
    assert r.status_code == 200, r.text
    ans = r.json()["answer"]
    assert r.json()["status"] == "answered" and ans["identity"] == f"cert:{BOX}" and ans["scope"] == "decisions"
    assert json.loads((ddir / f"{did}.answer.json").read_text())["scope"] == "decisions"
    rec = json.loads((ddir / schema.AUDIT_FILE).read_text())
    assert rec["scope"] == "decisions" and rec["identity"] == f"cert:{BOX}"
    assert any('"scope": "decisions"' in m for m in journal(caplog) if "decisions.answer" in m)
    summary = api.get("/api/decisions", headers=READ).json()["decisions"][0]["answer"]
    assert summary["scope"] == "decisions"
    s = decide.state(ddir, did)
    assert s["status"] == "answered" and s["answer"]["scope"] == "decisions"
    assert "not a person" in decide._show_text(s)


def test_a_full_access_answer_writes_no_scope(api, ddir):
    did = post(api, body(), machine()).json()["id"]
    r = api.post(f"/api/decisions/{did}/answer", headers=FULL, json={"option": "a"})
    assert r.status_code == 200 and "scope" not in r.json()["answer"]
    assert "scope" not in json.loads((ddir / schema.AUDIT_FILE).read_text())
    assert "not a person" not in decide._show_text(decide.state(ddir, did))


def test_a_machines_objection_carries_its_scope(api, ddir):
    did = post(api, flag()).json()["id"]
    r = api.post(f"/api/decisions/{did}/object", headers=machine(), json={})
    assert r.status_code == 200 and r.json()["objection"]["scope"] == "decisions"
    assert api.get("/api/decisions", headers=READ).json()["flags"][0]["objection"]["scope"] == "decisions"
    assert "not a person" in decide._show_text(decide.state(ddir, did))


def test_the_scope_is_tied_to_the_audit_record(api, ddir):
    """An answer file whose scope was dropped (or added) no longer matches its record: unverified,
    and ``show`` exits 3, as for any other mismatch."""
    did = post(api, body()).json()["id"]
    assert api.post(f"/api/decisions/{did}/answer", headers=machine(), json={"option": "a"}).status_code == 200
    p = ddir / f"{did}.answer.json"
    a = json.loads(p.read_text())
    del a["scope"]
    p.write_text(json.dumps(a))
    assert api.get(f"/api/decisions/{did}", headers=READ).json()["status"] == "unverified"
    assert decide.main(["--dir", str(ddir), "show", did]) == decide.NOT_VERIFIED
    a["scope"] = "full"
    p.write_text(json.dumps(a))
    assert api.get(f"/api/decisions/{did}", headers=READ).json()["status"] == "unverified"


def test_the_store_refuses_an_unknown_scope(ddir):
    ddir.mkdir(parents=True)
    did = posting.post(body(), ddir, current=False)
    with pytest.raises(store.BadIdentity):
        store.answer(did, "a", "", WHO, ddir, scope="admin")
    assert not (ddir / f"{did}.answer.json").exists() and not (ddir / schema.AUDIT_FILE).exists()


# ------------------------------------------------------------------ machines kept apart

def test_the_list_filters_by_machine_and_keeps_folders_apart(api, ddir):
    a = post(api, body(folder="/home/demo/proj"), machine()).json()["id"]
    b = post(api, body(folder="/home/demo/proj/sub"), machine(OTHER)).json()["id"]
    c = post(api, body(folder="/home/demo/proj")).json()["id"]
    w = post(api, body(folder="/C:/Users/demo/proj"), machine()).json()["id"]

    def ids(q: str) -> list[str]:
        r = api.get("/api/decisions" + q, headers=READ)
        assert r.status_code == 200, r.text
        return sorted(x["id"] for x in r.json()["decisions"])

    assert ids("") == sorted([a, b, c, w])
    assert ids(f"?machine={BOX}") == sorted([a, w])
    assert ids("?folder=/home/demo/proj") == [c]                     # a folder alone: this server's
    assert ids(f"?machine={BOX}&folder=/home/demo/proj") == [a]
    assert ids(f"?machine={OTHER}&folder=/home/demo/proj") == [b]    # below it, on that machine
    assert ids(f"?machine={OTHER}&folder=/home/demo/proj/sub/deep") == [b]  # above, up to that machine's home
    s = post(api, body(folder="/srv/data"), machine(OTHER)).json()["id"]
    assert ids(f"?machine={OTHER}&folder=/srv/data/x") == []         # above, and no home to read: not shown
    assert ids(f"?machine={OTHER}&folder=/srv") == [s]
    assert ids(f"?machine={BOX}&folder=/C:/Users/demo/proj/x") == [w]   # above, below the Windows home
    for q in ("?machine=", "?machine=Bad+Name", f"?machine={BOX}&machine={OTHER}", "?machine=" + "a" * 41):
        r = api.get("/api/decisions" + q, headers=READ)
        assert r.status_code == 422 and "invalid machine" in r.json()["detail"], q
    assert api.get(f"/api/decisions?machine={BOX}", headers=machine(write=False)).status_code == 200


@pytest.mark.parametrize("folder, home", [
    ("/home/u/a/b", "/home/u"), ("/Users/u/x", "/Users/u"), ("/C:/Users/u/x", "/C:/Users/u"),
    ("/d:/Users/u", "/d:/Users/u"), ("/root/x", "/root"), ("/srv/x", None), ("/home", None), ("/C:/x", None),
    ("/", None), ("/CC:/Users/u", None),
])
def test_another_machines_home(folder, home):
    assert folders.machine_home(folder) == home


def test_a_machines_post_ignores_the_unfiled_folder():
    dec = {"id": "x", "machine": BOX}
    assert folders.effective(dec, "/home/demo") is None and folders.effective({"id": "x"}, "/home/demo") == "/home/demo"


def test_the_command_lists_a_machines_post_with_all_only(ddir, capsys):
    ddir.mkdir(parents=True)
    did = posting.post(body(folder="/home/demo/proj"), ddir, machine=BOX, current=False)
    assert decide.main(["--dir", str(ddir), "list", "--folder", "/home/demo/proj"]) == 0
    assert did not in capsys.readouterr().out
    assert decide.main(["--dir", str(ddir), "list", "--all"]) == 0
    line = capsys.readouterr().out.strip()
    assert line.startswith(did) and line.endswith(f"{BOX}:/home/demo/proj")
    assert decide.main(["--dir", str(ddir), "show", did]) == 0
    assert f"machine: {BOX}" in capsys.readouterr().out


def test_old_records_keep_working(ddir):
    """A decision and an answer written before the machine and the scope fields read as before."""
    ddir.mkdir(parents=True)
    did = "20261111-120000-abcdef"
    old = {**body(), "id": did, "created": "2026-11-11T12:00:00+00:00"}
    del old["folder"]
    (ddir / f"{did}.json").write_text(json.dumps(old))
    store.answer(did, "a", "", WHO, ddir)
    got = store.get(did, ddir)
    assert got["status"] == "answered" and got["machine"] is None and "scope" not in got["answer"]
    assert store.list_decisions(ddir)["decisions"][0]["answer"] == {
        k: got["answer"][k] for k in ("option", "label", "identity", "at")}
