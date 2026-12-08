"""The one-file decision client (``docs/skills/panescope-decide/panescope_decide.py``).

The client runs as a subprocess, with this interpreter and with Python 3.10 when one is installed
(the oldest a machine may have), against the real app under uvicorn with TLS in standalone mode on
127.0.0.1 (an ephemeral port), with decisions certificates of the instance's own CA. Everything lives
in temp folders: the server's $HOME and CA (the fixtures of test_tls_server.py), and the client's own
$HOME with its config. The Windows folder handling and the request-line rules are unit tests.
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

from panescope import config, tls, tlsctx
from panescope.cli import cert
from panescope.config import Settings
from panescope.decisions import store
from panescope.main import create_app
from tests.test_tls_server import ca, home, pki, toml  # noqa: F401  (fixtures)

CLIENT = Path(__file__).resolve().parents[2] / "docs" / "skills" / "panescope-decide" / "panescope_decide.py"
_spec = importlib.util.spec_from_file_location("panescope_decide", CLIENT)
pd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pd)

PY310 = shutil.which("python3.10")
PYTHONS = [pytest.param(sys.executable, id="this-python")] + (
    [pytest.param(PY310, id="python3.10")] if PY310 and PY310 != sys.executable else [])


def question(**over) -> dict:
    q = {"asked_by": {"phase": "shop", "step": "form"}, "question": "Keep the old form?", "context": "",
         "options": [{"key": "keep", "label": "Keep it", "pluses": [], "minuses": []},
                     {"key": "drop", "label": "Drop it", "pluses": [], "minuses": []}],
         "recommendation": "keep", "why": "", "why_otherwise": ""}
    q.update(over)
    return q


class Served:
    """The real app, standalone, TLS, on 127.0.0.1:<ephemeral> (never another address)."""

    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.origin = f"https://localhost:{self.port}"
        http, ws = tls.protocol_classes()
        app = create_app(Settings(secret="", allowed_origin=self.origin, auth_mode="standalone"))
        self.server = uvicorn.Server(uvicorn.Config(app, http=http, ws=ws, lifespan="off", log_level="critical",
                                                    ssl_context_factory=tlsctx.uvicorn_factory()))
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [self.sock]}, daemon=True)

    def __enter__(self):
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            assert self.thread.is_alive() and time.monotonic() < deadline, "uvicorn did not start"
            time.sleep(0.02)
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(10)
        self.sock.close()


class Machine:
    """A client machine: its own $HOME, the config folder (0700), cert.pem, key.pem (0600)."""

    def __init__(self, root: Path, py: str, url: str | None, device: Path | None, server_ca: Path | None):
        self.home, self.py = root / "home", py
        self.dir = self.home / ".config" / "panescope-decide"
        self.dir.mkdir(parents=True)
        self.dir.chmod(0o700)
        self.work = self.home / "work" / "shop"
        self.work.mkdir(parents=True)
        cfg: dict = {}
        if url:
            cfg["url"] = url
        if device:
            self.key = (device / "key.pem").read_text()
            for name in ("cert.pem", "key.pem"):
                shutil.copy(device / name, self.dir / name)
                (self.dir / name).chmod(0o600)
        if server_ca:
            shutil.copy(server_ca, self.dir / "ca.pem")
            cfg["server_ca"] = "ca.pem"
        self.config(cfg)

    def config(self, cfg: dict) -> None:
        p = self.dir / "config.json"
        p.write_text(json.dumps(cfg))
        p.chmod(0o600)

    def run(self, *args: str, stdin: str | None = None, cwd: Path | None = None, env: dict | None = None,
            errors: str = "strict"):
        cwd = cwd or self.work
        e = {"HOME": str(self.home), "PATH": os.environ.get("PATH", ""), "PWD": str(cwd), **(env or {})}
        r = subprocess.run([self.py, str(CLIENT), *args], cwd=cwd, env=e, input=stdin, capture_output=True,
                           text=True, errors=errors, timeout=60)
        if getattr(self, "key", None):  # the key is never printed, whatever happened
            body = "".join(self.key.splitlines()[1:-1])
            assert body[:40] not in r.stdout + r.stderr and "PRIVATE KEY" not in r.stdout + r.stderr
        return r

    def post(self, obj: dict, *args: str) -> str:
        r = self.run("post", "-", *args, stdin=json.dumps(obj))
        assert r.returncode == 0, r.stderr
        return r.stdout.strip()


@pytest.fixture
def panel(pki, toml, tmp_path, monkeypatch):
    toml(f'[auth]\nmode = "standalone"\n[paths]\nstate_dir = "{tmp_path / "state"}"\n'
         '[decisions]\nmax_open_per_machine = 3\n')
    monkeypatch.setattr(store, "_posted", {})
    pki["box"] = cert.new("build-box", out=io.StringIO(), scope="decisions")["dir"]
    pki["lab"] = cert.new("lab-box", out=io.StringIO(), scope="decisions")["dir"]
    with Served() as s:
        s.pki, s.ddir = pki, tmp_path / "state" / "decisions"
        yield s
    config.reload()


@pytest.fixture(params=PYTHONS)
def box(request, panel, tmp_path) -> Machine:
    return Machine(tmp_path / "box", request.param, panel.origin, panel.pki["box"], panel.pki["ca"] / "ca.crt")


def page(panel, did: str, option: str, device: str = "device", comment: str = "") -> httpx.Response:
    """An answer as the page gives it: the browser's full-access certificate (or a machine's)."""
    ctx = ssl.create_default_context(cafile=str(panel.pki["ca"] / "ca.crt"))
    ctx.load_cert_chain(str(panel.pki[device] / "cert.pem"), str(panel.pki[device] / "key.pem"))
    with httpx.Client(verify=ctx, timeout=10) as c:
        return c.post(f"{panel.origin}/api/decisions/{did}/answer", json={"option": option, "comment": comment},
                      headers={"Origin": panel.origin})


# ------------------------------------------------------------------ over HTTPS

def test_post_list_show_answer_withdraw(box, panel):
    did = box.post(question())
    assert pd.ID_RE.fullmatch(did)
    rec = json.loads((panel.ddir / f"{did}.json").read_text())
    assert rec["machine"] == "build-box" and rec["folder"] == str(box.work)

    r = box.run("list", "--open")
    assert r.returncode == 0 and r.stdout.startswith(did) and r.stdout.rstrip().endswith(f"build-box:{box.work}")
    assert box.run("list", cwd=box.home).stdout.startswith(did)          # from the home folder above
    assert box.run("list", "--folder", "/home/elsewhere").stdout == ""
    assert json.loads(box.run("list", "--json").stdout)[0]["id"] == did

    r = box.run("show", did)
    assert r.returncode == 0 and "[open]" in r.stdout and "machine: build-box" in r.stdout
    assert page(panel, did, "drop", comment="two forms is one too many").status_code == 200
    r = box.run("show", did)
    assert r.returncode == 0
    assert "answer: drop (Drop it) by cert:alice at" in r.stdout and "comment: two forms" in r.stdout
    assert "not a person" not in r.stdout
    got = json.loads(box.run("show", did, "--json").stdout)
    assert got["status"] == "answered" and got["answer"]["option"] == "drop" and "scope" not in got["answer"]

    r = box.run("withdraw", did)
    assert r.returncode == 2 and "answered" in r.stderr                 # an answer is final
    other = box.post(question())
    assert box.run("withdraw", other).stdout.strip() == f"withdrawn: {other}"
    assert box.run("show", other).returncode == 2


def test_flag_and_folder_options(box, panel):
    did = box.post({"kind": "flag", "asked_by": {"phase": "shop", "step": "cfg"}, "chosen": "Port 8080",
                    "why": "free"}, "--folder", "/home/demo/proj")
    assert did in box.run("list", "--folder", "/home/demo/proj/sub").stdout  # above, up to the home folder
    assert did in box.run("list", "--folder", "/home/demo/proj/").stdout
    assert did not in box.run("list", "--folder", "/home/demo/other").stdout
    assert did in box.run("list", "--all").stdout
    r = box.run("show", did)
    assert "kind: flag" in r.stdout and "unless the user objects" in r.stdout
    r = box.run("post", "-", "--folder", "/home/demo/b", stdin=json.dumps({**question(), "folder": "/home/demo/a"}))
    assert r.returncode == 2 and "different folders" in r.stderr


def test_a_folder_the_request_line_cannot_carry_is_filtered_here(box, panel):
    odd = box.home / "my shop+1"
    odd.mkdir()
    did = box.run("post", "-", cwd=odd, stdin=json.dumps(question())).stdout.strip()
    near = box.post(question(), "--folder", str(box.home / "my shop"))  # a neighbour, not below
    r = box.run("list", cwd=odd)
    assert r.returncode == 0 and did in r.stdout and near not in r.stdout
    assert did in box.run("list", cwd=box.home).stdout


def test_a_machines_answer_and_an_unverified_one(box, panel):
    did = box.post(question())
    assert page(panel, did, "keep", device="lab").status_code == 200
    r = box.run("show", did)
    assert r.returncode == 0
    assert "by cert:lab-box (a machine's decisions certificate, not a person)" in r.stdout
    assert json.loads(box.run("show", did, "--json").stdout)["answer"]["scope"] == "decisions"

    (panel.ddir / "audit.jsonl").write_text("")                          # the record is gone
    r = box.run("show", did)
    assert r.returncode == 3 and "[unverified]" in r.stdout and "answer not verified" in r.stderr
    assert box.run("show", did, "--json").returncode == 3


def test_a_machine_withdraws_only_its_own(box, panel, tmp_path):
    did = box.post(question())
    lab = Machine(tmp_path / "lab", box.py, panel.origin, panel.pki["lab"], panel.pki["ca"] / "ca.crt")
    r = lab.run("withdraw", did)
    assert r.returncode == 2 and "not a post of this machine" in r.stderr and "revoked" not in r.stderr
    assert did not in lab.run("list", "--folder", str(box.work)).stdout   # machines are kept apart
    assert did in lab.run("list", "--all").stdout


def test_caps(box, panel):
    r = box.run("post", "-", stdin=json.dumps(question(context="x" * 70_000)))
    assert r.returncode == 2 and "larger than 65536" in r.stderr
    for _ in range(3):
        box.post(question())
    r = box.run("post", "-", stdin=json.dumps(question()))
    assert r.returncode == 2 and "cap" in r.stderr and "HTTP 429" in r.stderr
    r = box.run("post", "-", stdin=json.dumps({**question(), "status": "answered"}))
    assert r.returncode == 2 and "refused" in r.stderr
    assert box.run("show", "../etc").returncode == 2 and box.run("show", "20990101-000000-abcdef").returncode == 2


def test_refused_certificates(box, panel, tmp_path):
    cert.revoke("build-box", out=io.StringIO())
    r = box.run("list")
    assert r.returncode == 2 and "refused" in r.stderr and "revoked" in r.stderr, r.stderr
    full = Machine(tmp_path / "full", box.py, panel.origin, panel.pki["device"], panel.pki["ca"] / "ca.crt")
    r = full.run("list")                                                 # full access never goes on a machine
    assert r.returncode == 2 and "not a decisions certificate" in r.stderr


def test_wrong_server_certificate(panel, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    env = {"HOME": str(other), "PANESCOPE_CONFIG": ""}  # unset: the CA in ~/.config/panescope/ca
    subprocess.run([sys.executable, "-c", "import io; from panescope.cli import cert; cert.init(out=io.StringIO()); "
                    "cert.new('build-box', out=io.StringIO(), scope='decisions')"],
                   env={**os.environ, **env}, check=True, timeout=60)
    ours = other / ".config" / "panescope" / "ca"
    stranger = Machine(tmp_path / "s", sys.executable, panel.origin, ours / "devices" / "build-box", panel.pki["ca"] / "ca.crt")
    r = stranger.run("list")                                             # a client certificate of another CA
    assert r.returncode == 2 and ("certificate" in r.stderr), r.stderr
    m = Machine(tmp_path / "m", sys.executable, panel.origin, panel.pki["box"],
                other / ".config" / "panescope" / "ca" / "ca.crt")
    r = m.run("list")
    assert r.returncode == 2 and "not trusted" in r.stderr
    m.config({"url": panel.origin})                                      # the system's CAs only
    r = m.run("list")
    assert r.returncode == 2 and "not trusted" in r.stderr


@pytest.mark.parametrize("url", ["http://localhost:1", "ftp://x", "https://u:p@host", "https://host/panel",
                                 "https://host?x=1", "https://host:99999", "panel.example.org", "https:// x"])
def test_an_address_that_is_not_plain_https_is_refused(panel, tmp_path, url):
    m = Machine(tmp_path / "m", sys.executable, url, panel.pki["box"], None)
    r = m.run("list")
    assert r.returncode == 2 and "url:" in r.stderr


def test_modes(box):
    (box.dir / "key.pem").chmod(0o640)
    r = box.run("list")
    assert r.returncode == 2 and "key.pem: mode 640" in r.stderr and "chmod 600" in r.stderr
    (box.dir / "key.pem").chmod(0o600)
    (box.dir / "config.json").chmod(0o622)
    assert box.run("list").returncode == 2
    (box.dir / "config.json").chmod(0o600)
    box.dir.chmod(0o777)
    assert box.run("list").returncode == 2
    box.dir.chmod(0o700)
    assert box.run("list").returncode == 0


def test_a_broken_or_encrypted_key_is_refused_without_its_content(box):
    (box.dir / "key.pem").write_text("-----BEGIN PRIVATE KEY-----\nnot a key at all\n-----END PRIVATE KEY-----\n")
    r = box.run("list")
    assert r.returncode == 2 and "cannot be loaded" in r.stderr and "not a key at all" not in r.stderr
    from cryptography.hazmat.primitives import serialization
    key = serialization.load_pem_private_key(box.key.encode(), None)
    (box.dir / "key.pem").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                        serialization.BestAvailableEncryption(b"pw")))
    r = box.run("list", stdin="")                                        # never a password prompt
    assert r.returncode == 2 and "encrypted" in r.stderr


def test_config_errors(panel, tmp_path):
    m = Machine(tmp_path / "m", sys.executable, panel.origin, panel.pki["box"], None)
    for cfg, said in [({}, "either"), ({"url": panel.origin, "command": ["x"]}, "either"),
                      ({"url": panel.origin, "extra": 1}, "unknown: extra"), ({"command": "panescope decide"}, "list"),
                      ({"command": ["panescope"], "server_ca": "ca.pem"}, "either")]:
        m.config(cfg)
        r = m.run("list")
        assert r.returncode == 2 and said in r.stderr, (cfg, r.stderr)
    (m.dir / "config.json").unlink()
    assert "no config" in m.run("list").stderr


# ------------------------------------------------------------------ the Panescope machine itself

@pytest.mark.parametrize("py", PYTHONS)
def test_the_local_command(py, tmp_path, monkeypatch):
    cfg = tmp_path / "panescope.toml"
    cfg.write_text(f'[paths]\nstate_dir = "{tmp_path / "state"}"\n')
    m = Machine(tmp_path / "m", py, None, None, None)
    m.config({"command": [sys.executable, "-c", "import sys; from panescope.cli import decide; sys.exit(decide.main())"]})
    env = {"PANESCOPE_CONFIG": str(cfg), "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    r = m.run("post", "-", stdin=json.dumps(question()), env=env)
    assert r.returncode == 0, r.stderr
    did = r.stdout.strip()
    assert json.loads((tmp_path / "state" / "decisions" / f"{did}.json").read_text())["folder"] == str(m.work)
    assert "machine" not in json.loads((tmp_path / "state" / "decisions" / f"{did}.json").read_text())
    assert m.run("show", did, env=env).returncode == 0
    assert m.run("show", "nope", env=env).returncode == 2
    (tmp_path / "state" / "decisions" / f"{did}.answer.json").write_text("{}")
    assert m.run("show", did, env=env).returncode in (2, 3)
    m.config({"command": [str(tmp_path / "missing")]})
    r = m.run("list")
    assert r.returncode == 2 and "cannot run" in r.stderr


# ------------------------------------------------------------------ units

@pytest.mark.parametrize("given, want", [
    (r"C:\Users\Alex\shop", "/C:/Users/Alex/shop"), (r"c:\Users\Alex\shop\\", "/C:/Users/Alex/shop"),
    ("C:/Users/Alex/shop", "/C:/Users/Alex/shop"), ("/c:/Users/Alex/shop", "/C:/Users/Alex/shop"),
    (r"/C:\Users\Alex", "/C:/Users/Alex"), (r"D:\work\..\shop", "/D:/shop"), (r"C:\..\..", "/C:"),
    ("C:", "/C:"), ("C:\\", "/C:"), (r"C:\Users\Alex Smith\my shop", "/C:/Users/Alex Smith/my shop")])
def test_windows_folders(given, want):
    assert pd.server_folder(given, windows=True) == want


@pytest.mark.parametrize("bad", [r"\\server\share\x", r"\\?\C:\x", "shop", r"\Users\x", "C:shop", "/home/x", ""])
def test_windows_folders_refused(bad):
    with pytest.raises(pd.Fail):
        pd.server_folder(bad, windows=True)


@pytest.mark.skipif(not PY310, reason="no python3.10 here")
def test_windows_folders_under_python310():
    code = ("import importlib.util as u, sys; s = u.spec_from_file_location('c', sys.argv[1]); m = u.module_from_spec(s); "
            "s.loader.exec_module(m); print(m.server_folder(sys.argv[2], windows=True))")
    r = subprocess.run([PY310, "-I", "-c", code, str(CLIENT), r"c:\Users\Alex Smith\shop\..\web"],
                       capture_output=True, text=True, timeout=60)
    assert r.stdout.strip() == "/C:/Users/Alex Smith/web", r.stderr


def test_posix_folders():
    assert pd.server_folder("//home/a/./b/../c/", windows=False) == "/home/a/c"
    with pytest.raises(pd.Fail):
        pd.server_folder("home/a", windows=False)


def test_windows_current_folder(monkeypatch):
    monkeypatch.setattr(os, "getcwd", lambda: r"C:\Users\Alex\shop")
    monkeypatch.setenv("PWD", "/somewhere/else")
    assert pd.current_folder(windows=True) == "/C:/Users/Alex/shop"


def test_machine_home_and_rule():
    assert pd.machine_home("/C:/Users/Alex/shop") == "/C:/Users/Alex"
    assert pd.machine_home("/D:/work") is None
    assert pd.connected("/C:/Users/Alex/shop", "/C:/Users/Alex", "/C:/Users/Alex")
    assert not pd.connected("/C:/Users/Alex/shop", "/C:/Users", "/C:/Users/Alex")
    assert not pd.connected("/C:/Users/Alex/shop2", "/C:/Users/Alex/shop", "/C:/Users/Alex")


@pytest.mark.parametrize("method, path", [
    ("GET", "/api/decisions"), ("POST", "/api/decisions"), ("GET", "/api/decisions?machine=box"),
    ("GET", "/api/decisions?machine=box&folder=/C:/Users/Alex/shop"), ("GET", "/api/decisions/20261124-101010-abcdef"),
    ("DELETE", "/api/decisions/20261124-101010-abcdef")])
def test_request_lines_sent(method, path):
    pd.check_line(method, path)


@pytest.mark.parametrize("method, path", [
    ("GET", "/api/decisions?folder=/home/a"), ("GET", "/api/decisions?machine=box&folder=/a%20b"),
    ("GET", "/api/decisions?machine=box&folder=/a/../b"), ("GET", "/api/decisions?machine=box&folder=//a"),
    ("GET", "/api/decisions?machine=box&folder=/a+b"), ("POST", "/api/decisions?machine=box"),
    ("DELETE", "/api/decisions"), ("GET", "/api/decisions/../whoami"), ("GET", "/api/whoami"),
    ("POST", "/api/decisions/20261124-101010-abcdef/answer")])
def test_request_lines_refused(method, path):
    with pytest.raises(pd.Fail):
        pd.check_line(method, path)


def test_an_answer_is_marked_unless_it_is_full_access():
    assert pd.by({"identity": "op@example.test"}) == "op@example.test"
    assert "not a person" in pd.by({"identity": "cert:box", "scope": "decisions"})
    assert "not a person" in pd.by({"identity": "cert:box", "scope": "other"})


def test_one_deadline_for_the_whole_request(monkeypatch, capsys):
    """A verified panel that trickles a byte now and then: each read is in time, the request is not."""
    release = threading.Event()

    class Trickle:
        def __init__(self, *a, **k):
            pass

        def request(self, *a, **k):
            pass

        def getresponse(self):
            while not release.wait(0.05):  # bytes keep coming, no read times out
                pass
            raise OSError("released")

        def close(self):
            pass

    monkeypatch.setattr(pd.http.client, "HTTPSConnection", Trickle)
    monkeypatch.setattr(pd.ssl.SSLContext, "load_cert_chain", lambda *a, **k: None)
    monkeypatch.setattr(pd, "DEADLINE", 0.5)
    cfg = {"host": "panel.example.org", "port": 443, "origin": "https://panel.example.org", "cert": "c",
           "key": "k", "server_ca": None, "machine": "box"}
    monkeypatch.setattr(pd, "load_config", lambda: cfg)
    t = time.monotonic()
    try:
        assert pd.main(["list", "--all"]) == 2
    finally:
        release.set()
    assert time.monotonic() - t < 5
    err = capsys.readouterr().err
    assert err == "decide: https://panel.example.org did not answer within 0.5 seconds\n"


def _fake(monkeypatch, reply, status=200):
    monkeypatch.setattr(pd, "load_config", lambda: {"machine": "box"})
    monkeypatch.setattr(pd, "request", lambda *a, **k: (status, reply))


DID = "20261124-101010-abcdef"


@pytest.mark.parametrize("argv, reply", [
    (["show", DID], {"id": DID, "status": "answered"}),                       # no asked_by
    (["show", DID], {"id": DID, "status": "open", "kind": "question", "asked_by": {"phase": "a", "step": "b"},
                     "question": "q", "options": [{"key": "a"}], "recommendation": "a"}),  # an option without label
    (["list", "--all"], {"decisions": [{"status": "open"}]}),                  # no id
    (["list", "--all"], {"decisions": [{"id": "1", "kind": "question", "status": "open"}]}),
    (["list", "--all"], {"decisions": "nope"}),
    (["list", "--all", "--open"], {"decisions": [{"id": "1"}], "flags": [{"id": "2", "status": "open"}]}),
])
def test_a_reply_of_another_shape_is_one_line(monkeypatch, capsys, argv, reply):
    _fake(monkeypatch, reply)
    assert pd.main(argv) == 2
    out = capsys.readouterr()
    assert out.err == f"decide: {pd.SHAPE}\n" and out.out == ""


def test_an_unverified_reply_of_another_shape_keeps_exit_3(monkeypatch, capsys):
    _fake(monkeypatch, {"id": DID, "status": "unverified"})
    assert pd.main(["show", DID]) == 3
    assert "answer not verified" in capsys.readouterr().err


def test_the_last_resort_is_one_line_without_values(monkeypatch, capsys):
    monkeypatch.setattr(pd, "load_config", lambda: {"machine": "box"})

    def boom(*a):
        raise RuntimeError("-----BEGIN PRIVATE KEY----- secret")
    monkeypatch.setattr(pd, "do_list", boom)
    assert pd.main(["list"]) == 2
    err = capsys.readouterr().err
    assert err == "decide: internal error (RuntimeError)\n"


@pytest.mark.parametrize("detail, hint", [(None, True), ("", True), ("forbidden", True), ("Unauthorized", True),
                                          ("refused: not a post of this machine", False)])
def test_the_revoked_hint_only_without_a_reason(detail, hint):
    msg = str(pd.refused(403, {"detail": detail} if detail is not None else None))
    assert ("may be revoked" in msg) is hint and "HTTP 403" in msg


def test_lone_surrogates_are_refused(box, panel):
    r = box.run("post", "-", stdin='{"asked_by": {"phase": "a", "step": "b"}, "question": "x\\ud800"}')
    assert r.returncode == 2 and r.stderr == "decide: refused: the JSON: lone surrogate (not valid UTF-8)\n"
    odd = Path(os.fsdecode(bytes(box.home) + b"/caf\xe9"))
    odd.mkdir()
    for args, cwd in [(["post", "-"], odd), (["list"], odd), (["post", "-", "--folder", str(odd)], box.work),
                      (["list", "--folder", str(odd)], box.work)]:
        e = {"HOME": str(box.home), "PATH": os.environ.get("PATH", ""), "PWD": os.fsdecode(bytes(cwd))}
        r = subprocess.run([box.py, str(CLIENT), *args], cwd=cwd, env=e, input=json.dumps(question()),
                           capture_output=True, text=True, errors="replace", timeout=60)
        assert r.returncode == 2 and r.stderr == "decide: refused: folder: lone surrogate (not valid UTF-8)\n", (
            args, r.stderr)
    assert not panel.ddir.exists() or not any(panel.ddir.glob("2*.json"))  # nothing was posted


def test_json_output_is_valid_on_a_cp1252_console(box, panel):
    did = box.post(question(question="Keep the old form? \U0001f600 caf\u00e9"))
    env = {"PYTHONIOENCODING": "cp1252"}
    r = box.run("show", did, "--json", env=env)
    assert r.returncode == 0 and r.stdout.isascii()
    assert json.loads(r.stdout)["question"] == "Keep the old form? \U0001f600 caf\u00e9"
    assert json.loads(box.run("list", "--json", env=env).stdout)[0]["question"].endswith("caf\u00e9")
    r = box.run("show", did, env=env, errors="replace")                   # plain text: shown, never a crash
    assert r.returncode == 0 and "Keep the old form?" in r.stdout and "Traceback" not in r.stderr
    r = box.run("list", env=env, errors="replace")
    assert r.returncode == 0 and did in r.stdout


def test_a_bom_in_the_config_and_the_post(box, panel, tmp_path):
    cfg = box.dir / "config.json"
    cfg.write_bytes(b"\xef\xbb\xbf" + cfg.read_bytes())
    post = tmp_path / "q.json"
    post.write_bytes(b"\xef\xbb\xbf" + json.dumps(question()).encode())
    r = box.run("post", str(post))
    assert r.returncode == 0, r.stderr
    assert box.run("show", r.stdout.strip()).returncode == 0


def test_crlf_config_and_pem_files(box, panel):
    for name in ("cert.pem", "key.pem", "ca.pem"):
        p = box.dir / name
        p.write_bytes(p.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
        assert p.read_bytes().count(b"\r\n") > 3
    (box.dir / "config.json").write_bytes(b'{\r\n "url": "%s",\r\n "server_ca": "ca.pem"\r\n}\r\n'
                                          % panel.origin.encode())
    did = box.post(question())
    r = box.run("list")
    assert r.returncode == 0 and did in r.stdout


def test_load_config_on_windows(panel, tmp_path):
    """No mode bits on Windows: the files must exist, whatever their mode."""
    d = tmp_path / "cfg"
    d.mkdir()
    for name in ("cert.pem", "key.pem"):
        shutil.copy(panel.pki["box"] / name, d / name)
        (d / name).chmod(0o666)
    (d / "config.json").write_text('{"url": "https://panel.example.org:8443"}')
    (d / "config.json").chmod(0o666)
    got = pd.load_config(d / "config.json", posix=False)
    assert got["machine"] == "build-box" and got["origin"] == "https://panel.example.org:8443"
    assert got["cert"] == d / "cert.pem" and got["server_ca"] is None
    with pytest.raises(pd.Fail, match="chmod"):
        pd.load_config(d / "config.json", posix=True)
    (d / "config.json").write_text('{"url": "https://panel.example.org", "server_ca": "ca.pem"}')
    with pytest.raises(pd.Fail, match=r"ca\.pem: missing"):
        pd.load_config(d / "config.json", posix=False)
    (d / "config.json").write_text('{"url": "https://panel.example.org"}')
    (d / "key.pem").unlink()
    with pytest.raises(pd.Fail, match=r"key\.pem: missing"):
        pd.load_config(d / "config.json", posix=False)
    with pytest.raises(pd.Fail, match="no config"):
        pd.load_config(d / "nothing.json", posix=False)


def test_config_path_is_under_the_users_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert pd.config_path() == tmp_path / ".config" / "panescope-decide" / "config.json"
    monkeypatch.setattr(pd.Path, "home", classmethod(lambda cls: Path("/C:/Users/Alex")))  # as Windows gives it
    assert pd.config_path() == Path("/C:/Users/Alex/.config/panescope-decide/config.json")


def test_the_client_needs_only_the_standard_library():
    import ast
    tree = ast.parse(CLIENT.read_text())
    mods = {n.name.split(".")[0] for x in ast.walk(tree) if isinstance(x, ast.Import) for n in x.names}
    mods |= {x.module.split(".")[0] for x in ast.walk(tree) if isinstance(x, ast.ImportFrom) and x.module}
    assert mods <= set(sys.stdlib_module_names) | {"__future__"}
