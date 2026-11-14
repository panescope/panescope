"""P58: certificate expiry warnings (``panescope.expiry``) for ``/api/instance``, ``serve``
and ``doctor``. Everything runs in a temp $HOME and a temp toml (the fixtures of
test_tls_server.py); time is moved by passing ``now``, never by sleeping."""
from __future__ import annotations

import asyncio
import datetime as dt
import io
import ipaddress
import json
import os

import pytest
from cryptography import x509

from panescope import expiry
from panescope import instance as inst_mod
from panescope.cli import cert
from panescope.cli import serve as serve_cmd
from tests.test_tls_server import ca, home, pki, toml  # noqa: F401  (fixtures)

DAY = dt.timedelta(days=1)


@pytest.fixture
def sa(pki, toml):
    toml('[auth]\nmode = "standalone"\n')
    return pki


def _server_end(ca_dir) -> dt.datetime:
    return x509.load_pem_x509_certificate((ca_dir / "server/cert.pem").read_bytes()).not_valid_after_utc


def _crl_end(ca_dir) -> dt.datetime:
    return x509.load_pem_x509_crl((ca_dir / "crl.pem").read_bytes()).next_update_utc


def _rows(ca_dir) -> list[dict]:
    return json.loads((ca_dir / "index.json").read_text())["certs"]


def _device_end(ca_dir, name) -> tuple[str, dt.datetime]:
    r = [r for r in _rows(ca_dir) if r["name"] == name and not r.get("revoked_at")][-1]
    return r["serial"], dt.datetime.fromisoformat(r["not_after"])


def _only(ws, prefix) -> list[dict]:
    return [w for w in ws if w["id"].startswith(prefix)]


LEFT = [(dt.timedelta(days=31), None), (dt.timedelta(days=30), None),
        (dt.timedelta(days=29, hours=1), "in 29 days"), (dt.timedelta(hours=5), "within a day"),
        (-DAY, "ended")]


@pytest.mark.parametrize("left,want", LEFT)
def test_server_certificate(sa, left, want):
    end = _server_end(sa["ca"])
    ws = _only(expiry.warnings(end - left), "server_cert")
    if want is None:
        assert ws == []
        return
    (w,) = ws
    assert set(w) == {"id", "text", "cmd"} and w["id"] == "server_cert"
    assert want in w["text"] and f"{end:%Y-%m-%d}" in w["text"] and "refuse" in w["text"]
    assert w["cmd"] == f"panescope cert server && {expiry.RESTART}"


@pytest.mark.parametrize("left,want", LEFT)
def test_crl(sa, left, want):
    end = _crl_end(sa["ca"])
    ws = _only(expiry.warnings(end - left), "crl")
    if want is None:
        assert ws == []
        return
    (w,) = ws
    assert (want.replace("ended", "ran out")) in w["text"] and w["cmd"] == "panescope cert crl"
    assert "every device is refused" in w["text"]


@pytest.mark.parametrize("left,want", LEFT)
def test_device(sa, left, want):
    serial, end = _device_end(sa["ca"], "alice")
    ws = _only(expiry.warnings(end - left), "device:")
    if want is None:
        assert ws == []
        return
    (w,) = ws  # old-phone is revoked, the server's own index row is not a device
    assert w["id"] == f"device:{serial}" and "Device certificate alice" in w["text"] and want in w["text"]
    assert f"panescope cert revoke {serial}" in w["text"]
    d = "~/.config/panescope/ca/devices/alice"
    assert w["cmd"] == f"mv {d} {d}.{serial} && panescope cert new alice"


def test_order_and_every_kind_at_once(sa):
    far = _crl_end(sa["ca"]) + DAY  # everything has ended
    ws = expiry.warnings(far)
    assert [w["id"].split(":")[0] for w in ws] == ["server_cert", "crl", "device"]
    assert all("ended" in w["text"] or "ran out" in w["text"] for w in ws)
    assert not any("old-phone" in w["text"] for w in ws)


def test_now_is_quiet(sa):
    assert expiry.warnings() == []


def test_renewed_device_is_not_listed(sa):
    ca_dir = sa["ca"]
    old_serial, old_end = _device_end(ca_dir, "alice")
    os.rename(ca_dir / "devices/alice", ca_dir / f"devices/alice.{old_serial}")  # the warning's own command
    cert.new("alice", days=800, out=io.StringIO())
    new_serial, new_end = _device_end(ca_dir, "alice")
    assert new_serial != old_serial and new_end - old_end > 60 * DAY
    assert _only(expiry.warnings(old_end - 10 * DAY), "device:") == []
    assert [w["id"] for w in _only(expiry.warnings(new_end - 10 * DAY), "device:")] == [f"device:{new_serial}"]


def test_renewal_ending_the_same_second_lists_one(sa):
    ca_dir = sa["ca"]
    old_serial, old_end = _device_end(ca_dir, "alice")
    os.rename(ca_dir / "devices/alice", ca_dir / f"devices/alice.{old_serial}")
    cert.new("alice", out=io.StringIO())
    new_serial, new_end = _device_end(ca_dir, "alice")
    ws = _only(expiry.warnings(max(old_end, new_end) - 10 * DAY), "device:")
    assert len(ws) == 1 and ws[0]["id"] in (f"device:{new_serial}", f"device:{old_serial}")
    if new_end == old_end:
        assert ws[0]["id"] == f"device:{new_serial}"  # a tie: the later-issued one


def test_device_ending_soon_warns_now(sa):
    cert.new("phone", days=20, out=io.StringIO())
    (w,) = _only(expiry.warnings(), "device:")
    assert "Device certificate phone ends" in w["text"] and "(in 19 days)" in w["text"]


def test_renewal_keeps_extra_server_names(sa):
    cert.server(["panescope.example.org", "192.168.1.5"], 10, out=io.StringIO())
    (w,) = _only(expiry.warnings(), "server_cert")
    assert w["cmd"] == f"panescope cert server --name panescope.example.org --name 192.168.1.5 && {expiry.RESTART}"


def test_server_certificate_from_elsewhere(sa, toml, tmp_path):
    other = tmp_path / "le.pem"
    other.write_bytes((sa["ca"] / "server/cert.pem").read_bytes())
    toml(f'[auth]\nmode = "standalone"\n[tls]\ncert = "{other}"\n')
    (w,) = _only(expiry.warnings(_server_end(sa["ca"]) - 3 * DAY), "server_cert")
    assert str(other) in w["text"] and "where it came from" in w["text"] and w["cmd"] == expiry.RESTART


def test_unreadable_files_are_warnings_not_errors(sa):
    (sa["ca"] / "crl.pem").unlink()
    (sa["ca"] / "index.json").write_text("{not json")
    ws = expiry.warnings()
    assert [w["id"] for w in ws] == ["crl", "devices"]
    assert "unreadable" in ws[0]["text"] and "unreadable" in ws[1]["text"]
    (sa["ca"] / "index.json").write_text(json.dumps({"certs": [{"name": "x"}]}))
    assert [w["id"] for w in expiry.warnings()] == ["crl", "devices"]
    (sa["ca"] / "index.json").unlink()  # no CA index: no devices, nothing to say
    assert [w["id"] for w in expiry.warnings()] == ["crl"]


def test_proxy_mode_gives_an_empty_list(pki, toml):
    toml('[auth]\nmode = "proxy"\n')
    far = _crl_end(pki["ca"]) + DAY  # every certificate has ended
    assert expiry.warnings(far)  # the files would warn...
    assert expiry.for_mode(far) == []  # ...but proxy mode announces nothing


def _info():
    async def probe():
        return {"ok": True}
    return asyncio.run(inst_mod.Instance({k: probe for k in inst_mod.PROBES}).info())


def test_instance_carries_warnings(sa):
    assert _info()["warnings"] == []
    cert.new("phone", days=20, out=io.StringIO())
    (w,) = _info()["warnings"]
    assert w["id"].startswith("device:") and "phone" in w["text"]


def test_instance_proxy_has_empty_warnings(pki, toml):
    cert.new("phone", days=20, out=io.StringIO())
    toml('[auth]\nmode = "proxy"\n')
    assert _info()["warnings"] == []


def test_serve_logs_warnings_at_start(sa, toml, monkeypatch, capsys):
    import uvicorn as uv
    monkeypatch.setattr(uv, "run", lambda *a, **k: None)
    monkeypatch.delenv("PANESCOPE_SECRET", raising=False)
    assert serve_cmd.run(18765) == 0
    assert "warning" not in capsys.readouterr().err
    cert.new("phone", days=20, out=io.StringIO())
    assert serve_cmd.run(18765) == 0
    err = capsys.readouterr().err
    assert "panescope: warning: Device certificate phone ends" in err
    assert "Fix: mv ~/.config/panescope/ca/devices/phone" in err


def test_serve_proxy_logs_none(pki, toml, monkeypatch, capsys):
    import uvicorn as uv
    monkeypatch.setattr(uv, "run", lambda *a, **k: None)
    cert.new("phone", days=20, out=io.StringIO())
    toml('[auth]\nmode = "proxy"\n[server]\norigin = "http://127.0.0.1:8765"\n')
    assert serve_cmd.run(18765) == 0
    assert "warning" not in capsys.readouterr().err


@pytest.mark.parametrize("host,ok", [
    ("box", True), ("BOX.lan.example", True), ("localhost", True), ("127.0.0.1", True), ("::1", True),
    ("other", False), ("192.168.1.5", False), ("a.wild.example", True), ("wild.example", False),
    ("a.b.wild.example", False)])
def test_host_named(host, ok):
    names = [x509.DNSName("box"), x509.DNSName("box.lan.example"), x509.DNSName("localhost"),
             x509.DNSName("*.wild.example"),
             x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
             x509.IPAddress(ipaddress.ip_address("::1"))]
    assert expiry.host_named(host, names) is ok
