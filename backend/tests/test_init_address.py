"""``panescope init --address`` and the CA folder beside ``$PANESCOPE_CONFIG``.

Everything runs in a temp $HOME and temp config folders (the ``home`` fixture of test_cli.py);
the user's ~/.config is never read or written. Name resolution and the "is this machine's
address" trial bind are faked where a test needs an address this machine may not hold."""
from __future__ import annotations

import io
import ipaddress
import json
import os
import stat
from pathlib import Path

import pytest
from cryptography import x509

from panescope import config, expiry
from panescope.cli import build_parser, main
from panescope.cli import cert
from panescope.cli import init as init_cmd
from tests.test_cli import _fake_probes, _shape, home  # noqa: F401  (fixtures)


def _mode(p: Path) -> int:
    return stat.S_IMODE(os.lstat(p).st_mode)


def _default(h: Path) -> Path:
    return h / ".config" / "panescope"


def _doctor(capsys) -> tuple[int, dict]:
    capsys.readouterr()  # what earlier commands printed
    rc = main(["doctor", "--json"])
    rep = json.loads(capsys.readouterr().out)
    _shape(rep)
    return rc, {c["id"]: c for c in rep["checks"]} | {"_ids": [c["id"] for c in rep["checks"]]}


def _use(monkeypatch, toml: Path) -> None:
    monkeypatch.setenv("PANESCOPE_CONFIG", str(toml))
    config.reload()


def _sans(p: Path) -> list[str]:
    c = x509.load_pem_x509_certificate(p.read_bytes())
    return [str(g.value) for g in c.extensions.get_extension_for_class(x509.SubjectAlternativeName).value]


@pytest.fixture
def local(monkeypatch):
    """Fake the address checks: ``names`` maps a host name to what it resolves to; ``mine`` is
    the set of this machine's addresses (the trial bind)."""
    names: dict[str, list[str]] = {}
    mine: set[str] = set()
    monkeypatch.setattr(init_cmd, "_resolve", lambda h: [ipaddress.ip_address(a) for a in names.get(h, [])])
    monkeypatch.setattr(init_cmd, "_is_local", lambda ip: str(ip) in mine)
    return names, mine


# --- the address ---------------------------------------------------------------------------

@pytest.mark.parametrize("text,want", [
    ("192.0.2.10", ("192.0.2.10", 8765)), ("192.0.2.10:8443", ("192.0.2.10", 8443)),
    ("localhost", ("localhost", 8765)), ("LocalHost:9000", ("localhost", 9000)),
    ("box.lan.", ("box.lan", 8765)), ("Box.Example.org:443", ("box.example.org", 443)),
    ("https://box.example.org", ("box.example.org", 8765)), ("https://box.example.org:9000/", ("box.example.org", 9000)),
    ("HTTPS://192.0.2.10:8443", ("192.0.2.10", 8443)), ("[fd00::5]:8443", ("fd00::5", 8443)),
    ("fd00::5", ("fd00::5", 8765)), ("https://[fd00::5]", ("fd00::5", 8765)), ("  100.64.0.7 ", ("100.64.0.7", 8765)),
])
def test_parse_address(text, want):
    assert init_cmd.parse_address(text) == want


@pytest.mark.parametrize("text", [
    "", " ", "http://box.example.org", "ftp://box", "https://box.example.org/panel", "https://u@box.example.org",
    "https://box.example.org?x=1", "box.example.org:0", "box.example.org:65536", "box.example.org:http",
    "box/panel", "user@box", "[192.0.2.10]:80", "[fd00::5", "0.0.0.0", "::", "ff02::1", "224.0.0.1",
    "255.255.255.255", "https://255.255.255.255:8443",
    "fe80::1%eth0", "::ffff:192.0.2.10", "127.1", "2130706433", "a b", "bad_name.example", "-box",
])
def test_parse_address_refuses(text):
    with pytest.raises(init_cmd.InitError, match="--address"):
        init_cmd.parse_address(text)


def test_is_local_is_a_trial_bind():
    assert init_cmd._is_local(ipaddress.ip_address("127.0.0.1"))
    assert not init_cmd._is_local(ipaddress.ip_address("192.0.2.123"))  # TEST-NET-1: never assigned here


@pytest.mark.parametrize("host,bind", [("localhost", "127.0.0.1"), ("127.0.0.1", "127.0.0.1"),
                                       ("127.0.0.2", "127.0.0.2"), ("::1", "::1")])
def test_bind_for_loopback(host, bind):
    assert init_cmd.bind_for(host) == bind


def test_bind_for_ip_and_name(local):
    names, mine = local
    mine.add("192.0.2.10")
    assert init_cmd.bind_for("192.0.2.10") == "192.0.2.10"
    names["box.lan"] = ["192.0.2.10"]
    assert init_cmd.bind_for("box.lan") == "192.0.2.10"


@pytest.mark.parametrize("resolves,why", [
    ([], "does not resolve"), (["127.0.1.1"], "a loopback address"),
    (["192.0.2.10", "fd00::5"], "more than one address"), (["198.51.100.7"], "not an address of this machine"),
])
def test_bind_for_name_that_is_not_local(local, resolves, why):
    names, mine = local
    mine.update({"192.0.2.10", "fd00::5"})
    names["box.lan"] = resolves
    with pytest.raises(init_cmd.InitError, match=why) as e:
        init_cmd.bind_for("box.lan")
    assert "Another address" in str(e.value) and "set [server] bind" in str(e.value)


def test_bind_for_ip_not_on_this_machine():
    with pytest.raises(init_cmd.InitError, match="not an address of this machine"):
        init_cmd.bind_for("192.0.2.123")  # the real trial bind


@pytest.mark.parametrize("resolves,why", [
    (["0.0.0.0"], "unspecified"), (["::"], "unspecified"),
    (["::ffff:192.0.2.10"], "IPv4-mapped"), (["224.0.0.1"], "multicast"),
    (["255.255.255.255"], "broadcast"),
])
def test_bind_for_name_resolving_to_an_unusable_address(local, resolves, why):
    """A name /etc/hosts maps to 0.0.0.0 or ``::``: the trial bind succeeds there on any machine."""
    names, mine = local
    mine.update(resolves)
    names["box.lan"] = resolves
    with pytest.raises(init_cmd.InitError, match=why) as e:
        init_cmd.bind_for("box.lan")
    assert "set [server] bind" in str(e.value)


@pytest.mark.parametrize("host", ["0x0", "0x00000000", "0x0.0x0"])
def test_bind_for_a_hex_name_through_the_real_resolver(host):
    with pytest.raises(init_cmd.InitError, match="resolves to 0.0.0.0: the unspecified"):
        init_cmd.bind_for(host)


@pytest.mark.parametrize("address", ["0x0", "0x00000000", "0x0.0x0", "https://0x0", "0x0:8443", "0xc0a80001",
                                     "017.1"])
def test_init_address_numeric_name_writes_nothing(home, capsys, address):
    assert main(["init", "--address", address]) == 1  # the real resolver and trial bind
    assert "panescope init: --address" in capsys.readouterr().err
    assert not _default(home).exists()


@pytest.mark.parametrize("resolves", [["0.0.0.0"], ["::"]])
def test_init_address_name_resolving_to_every_interface_writes_nothing(home, local, capsys, resolves):
    names, mine = local
    mine.update(resolves)
    names["box.lan"] = resolves
    assert main(["init", "--address", "box.lan"]) == 1
    assert "unspecified" in capsys.readouterr().err
    assert not _default(home).exists()


# --- init --address, then doctor -----------------------------------------------------------

@pytest.mark.parametrize("address,bind,origin,host", [
    ("192.0.2.10", "192.0.2.10", "https://192.0.2.10:8765", "192.0.2.10"),
    ("box.lan:8443", "192.0.2.10", "https://box.lan:8443", "box.lan"),
    ("https://box.lan", "192.0.2.10", "https://box.lan:8765", "box.lan"),
    ("localhost", "127.0.0.1", "https://localhost:8765", "localhost"),
    ("localhost:9000", "127.0.0.1", "https://localhost:9000", "localhost"),
])
def test_init_address_then_doctor_agrees(home, local, monkeypatch, capsys, address, bind, origin, host):
    names, mine = local
    mine.add("192.0.2.10")
    names["box.lan"] = ["192.0.2.10"]
    assert main(["init", "--address", address]) == 0
    out = capsys.readouterr().out
    assert origin in out
    toml = _default(home) / "panescope.toml"
    _use(monkeypatch, toml)
    config.validate_all()
    assert config.value("server.bind") == bind and config.value("server.origin") == origin
    assert config.value("server.port") == int(origin.rsplit(":", 1)[1])
    assert host in _sans(_default(home) / "ca/server/cert.pem")
    _fake_probes(monkeypatch)
    rc, by = _doctor(capsys)
    assert by["address"]["status"] == "ok", by["address"]
    assert by["address"]["detail"] == f"bind {bind}, origin host {host}, named by the server certificate"
    assert rc == 0 and by["tls"]["status"] == "ok" and by["bind"]["status"] == "ok"


@pytest.mark.parametrize("resolves", [[], ["127.0.1.1"], ["192.0.2.10", "192.0.2.11"], ["198.51.100.7"]])
def test_init_address_name_not_local_writes_nothing(home, local, capsys, resolves):
    names, mine = local
    mine.update({"192.0.2.10", "192.0.2.11"})
    names["box.lan"] = resolves
    assert main(["init", "--address", "box.lan"]) == 1
    err = capsys.readouterr().err
    assert "panescope init: --address box.lan" in err and "Another address" in err
    assert not _default(home).exists()  # no config, no secret, no CA


def test_init_address_ip_not_local_writes_nothing(home, capsys):
    assert main(["init", "--address", "192.0.2.123"]) == 1  # the real trial bind
    assert "not an address of this machine" in capsys.readouterr().err
    assert not _default(home).exists()


def test_init_address_refuses_an_existing_config(home, local, capsys):
    _, mine = local
    mine.add("192.0.2.10")
    assert main(["init"]) == 0
    toml = _default(home) / "panescope.toml"
    before = (toml.read_bytes(), (_default(home) / "ca/server/cert.pem").read_bytes())
    capsys.readouterr()
    assert main(["init", "--address", "192.0.2.10"]) == 1
    err = capsys.readouterr().err
    assert "already exist" in err and "--force" in err and "docs/install.md § Another address" in err
    assert (toml.read_bytes(), (_default(home) / "ca/server/cert.pem").read_bytes()) == before


def test_init_force_address_reissues_on_the_existing_ca(home, local, monkeypatch):
    _, mine = local
    mine.add("192.0.2.10")
    assert main(["init"]) == 0
    ca = _default(home) / "ca"
    ca_crt, old_cert, old_key = (ca / "ca.crt").read_bytes(), (ca / "server/cert.pem").read_bytes(), \
        (ca / "server/key.pem").read_bytes()
    assert main(["init", "--force", "--address", "192.0.2.10"]) == 0
    assert (ca / "ca.crt").read_bytes() == ca_crt  # the same CA: devices keep working
    assert (ca / "server/cert.pem.bak").read_bytes() == old_cert
    assert (ca / "server/key.pem.bak").read_bytes() == old_key and _mode(ca / "server/key.pem.bak") == 0o600
    assert "192.0.2.10" in _sans(ca / "server/cert.pem") and _mode(ca / "server/key.pem") == 0o600
    assert (_default(home) / "panescope.toml.bak").is_file()
    # --force --address localhost: a new certificate too, the .bak replaced
    prev = (ca / "server/cert.pem").read_bytes()
    assert main(["init", "--force", "--address", "localhost"]) == 0
    assert (ca / "server/cert.pem.bak").read_bytes() == prev and (ca / "server/cert.pem").read_bytes() != prev


def test_init_force_without_address_keeps_the_server_certificate(home):
    assert main(["init"]) == 0
    srv = _default(home) / "ca/server"
    before = (srv / "cert.pem").read_bytes()
    assert main(["init", "--force"]) == 0
    assert (srv / "cert.pem").read_bytes() == before and not (srv / "cert.pem.bak").exists()


def test_init_address_reissues_a_certificate_that_lacks_the_host(home, local):
    """A CA and server pair left from before (no config): the address must be named."""
    _, mine = local
    mine.add("192.0.2.10")
    cert.init(out=io.StringIO())
    cert.server(out=io.StringIO())
    srv = _default(home) / "ca/server"
    old = (srv / "cert.pem").read_bytes()
    assert main(["init", "--address", "192.0.2.10"]) == 0
    assert (srv / "cert.pem.bak").read_bytes() == old and "192.0.2.10" in _sans(srv / "cert.pem")
    # one that names it is kept
    named = (srv / "cert.pem").read_bytes()
    for f in ("panescope.toml", "secret"):
        (_default(home) / f).unlink()
    assert main(["init", "--address", "192.0.2.10"]) == 0
    assert (srv / "cert.pem").read_bytes() == named


def test_cert_server_keep_bak_refuses_a_symlinked_pair(home, tmp_path):
    cert.init(out=io.StringIO())
    cert.server(out=io.StringIO())
    srv = _default(home) / "ca/server"
    victim = tmp_path / "victim"
    victim.write_text("keep")
    (srv / "key.pem").unlink()
    (srv / "key.pem").symlink_to(victim)
    with pytest.raises(OSError):
        cert.server(out=io.StringIO(), keep_bak=True)
    assert victim.read_text() == "keep" and not (srv / "key.pem.bak").exists()


# --- the CA folder beside $PANESCOPE_CONFIG ------------------------------------------------

def test_ca_folder_without_panescope_config_is_todays(home):
    assert cert.ca_dir() == config.default_ca_dir() == _default(home) / "ca"
    f = config.tls_files()
    assert (f.cert, f.key, f.client_ca, f.crl) == (_default(home) / "ca/server/cert.pem",
                                                   _default(home) / "ca/server/key.pem",
                                                   _default(home) / "ca/ca.crt", _default(home) / "ca/crl.pem")


def test_init_puts_the_ca_beside_panescope_config(home, tmp_path, monkeypatch, capsys):
    toml = tmp_path / "elsewhere" / "p.toml"
    _use(monkeypatch, toml)
    old = os.umask(0o000)
    try:
        assert main(["init"]) == 0
    finally:
        os.umask(old)
    ca = toml.parent / "ca"
    assert cert.ca_dir() == ca
    assert _mode(ca) == 0o700 and _mode(ca / "ca.key") == 0o600 and _mode(ca / "server/key.pem") == 0o600
    assert not _default(home).exists()  # nothing in ~/.config/panescope
    text = toml.read_text()
    assert f'# client_ca = "{ca}/ca.crt"' in text and ".config/panescope/ca" not in text
    assert str(ca) in capsys.readouterr().out
    # cert uses it
    assert main(["cert", "new", "laptop"]) == 0
    assert (ca / "devices/laptop/laptop.p12").is_file() and _mode(ca / "devices/laptop/key.pem") == 0o600
    # tls_files (serve, doctor) use it
    f = config.tls_files()
    assert (f.cert, f.key, f.client_ca, f.crl) == (ca / "server/cert.pem", ca / "server/key.pem", ca / "ca.crt",
                                                   ca / "crl.pem")
    _fake_probes(monkeypatch)
    rc, by = _doctor(capsys)
    assert rc == 0 and by["tls"]["status"] == "ok" and str(ca) in by["tls"]["detail"]
    assert str(ca / "index.json") in by["devices"]["detail"] and "ca_place" not in by["_ids"]


def test_serve_uses_the_ca_beside_panescope_config(home, tmp_path, monkeypatch, capsys):
    import uvicorn
    from panescope.cli import serve as serve_cmd
    toml = tmp_path / "cfg" / "panescope.toml"
    _use(monkeypatch, toml)
    assert main(["init"]) == 0
    calls: list = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: calls.append(k))
    monkeypatch.delenv("PANESCOPE_SECRET", raising=False)
    monkeypatch.delenv("PANESCOPE_ALLOWED_ORIGIN", raising=False)
    config.reload()
    assert serve_cmd.run(18765) == 0 and len(calls) == 1
    # the same CA moved to the old place: serve refuses (no TLS files beside the config)
    assert not _default(home).exists()
    _default(home).mkdir(parents=True)
    os.rename(toml.parent / "ca", _default(home) / "ca")
    assert serve_cmd.run(18765) != 0 and len(calls) == 1
    assert str(toml.parent / "ca") in capsys.readouterr().err


def test_expiry_warnings_name_the_ca_beside_panescope_config(home, tmp_path, monkeypatch):
    toml = tmp_path / "my cfg" / "panescope.toml"  # a space: the printed command quotes it
    _use(monkeypatch, toml)
    assert main(["init"]) == 0
    cert.new("phone", days=20, out=io.StringIO())
    config.reload()
    (w,) = [w for w in expiry.warnings() if w["id"].startswith("device:")]
    d = f"'{toml.parent}/ca/devices/phone'"
    serial = w["id"].split(":")[1]
    assert w["cmd"] == f"mv {d} {d}.{serial} && panescope cert new phone"
    assert ".config/panescope" not in w["cmd"]


def test_tls_keys_still_win_beside_panescope_config(home, tmp_path, monkeypatch):
    toml = tmp_path / "cfg" / "panescope.toml"
    _use(monkeypatch, toml)
    assert main(["init"]) == 0
    other = tmp_path / "other"
    text = toml.read_text().replace("# [tls]", "[tls]\n"
                                    f'cert = "{other}/c.pem"\nkey = "{other}/k.pem"\nclient_ca = "{other}/ca.pem"\n#')
    toml.write_text(text)
    config.reload()
    f = config.tls_files()
    assert (f.cert, f.key, f.client_ca) == (other / "c.pem", other / "k.pem", other / "ca.pem")
    assert f.crl == toml.parent / "ca" / "crl.pem"  # the CRL is always the instance CA's (P40)


def test_doctor_names_a_ca_left_in_the_old_place(home, tmp_path, monkeypatch, capsys):
    assert main(["init"]) == 0  # the CA in ~/.config/panescope/ca
    toml = tmp_path / "cfg" / "panescope.toml"
    toml.parent.mkdir()
    os.rename(_default(home) / "panescope.toml", toml)
    _use(monkeypatch, toml)
    _fake_probes(monkeypatch)
    rc, by = _doctor(capsys)
    c = by["ca_place"]
    assert rc == 1 and c["status"] == "warn" and by["tls"]["status"] == "fail"
    assert by["_ids"].index("ca_place") < by["_ids"].index("tls")
    assert str(toml.parent / "ca") in c["detail"] and str(_default(home) / "ca") in c["detail"]
    assert c["steps"][0]["cmd"] == f"mv ~/.config/panescope/ca {toml.parent}/ca && systemctl --user restart panescope"
    os.rename(_default(home) / "ca", toml.parent / "ca")  # the printed move
    rc, by = _doctor(capsys)
    assert rc == 0 and "ca_place" not in by["_ids"]


def test_cert_help_names_the_real_ca_folder(home, tmp_path, monkeypatch):
    def cert_help() -> str:
        sub = next(a for a in build_parser()._actions if a.dest == "cmd")
        return next(c.help for c in sub._choices_actions if c.dest == "cert")
    assert cert_help().endswith(str(_default(home) / "ca"))
    _use(monkeypatch, tmp_path / "cfg" / "panescope.toml")
    assert cert_help().endswith(str(tmp_path / "cfg" / "ca"))
