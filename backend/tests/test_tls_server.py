"""P37, P40 (1), P41): ``[auth] mode`` and ``[tls]`` in the schema, ``panescope cert
server``, the standalone ``SSLContext``, and ``init`` creating the CA and server certificate.

Everything runs in a temp $HOME and a temp toml; the user's ~/.config/panescope is never
touched. The handshake tests run uvicorn in-process on 127.0.0.1 (ephemeral port) only.
"""
from __future__ import annotations

import datetime as dt
import io
import ipaddress
import json
import os
import re
import socket
import ssl
import stat
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from panescope import config, tls, tlsctx
from panescope.cli import cert, main



@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir(exist_ok=True)  # the toml fixture may have made it
    monkeypatch.setenv("HOME", str(h))
    if os.environ.get("PANESCOPE_CONFIG") != str(_toml_path(tmp_path)):
        monkeypatch.delenv("PANESCOPE_CONFIG", raising=False)  # the CA folder is ~/.config/panescope/ca
    monkeypatch.setattr(socket, "gethostname", lambda: "box")
    monkeypatch.setattr(socket, "getfqdn", lambda *a: "box.lan.example")
    return h


def _toml_path(tmp_path: Path) -> Path:
    """The toml at the home fixture's default place, so the CA folder beside it (config.ca_dir) is
    ~/.config/panescope/ca whichever of the two fixtures runs first."""
    return tmp_path / "home" / ".config" / "panescope" / "panescope.toml"


@pytest.fixture
def toml(tmp_path, monkeypatch):
    path = _toml_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    def write(text: str):
        path.write_text(text)
        config.reload()
        return path

    monkeypatch.setenv("PANESCOPE_CONFIG", str(path))
    write("")
    yield write
    monkeypatch.undo()
    config.reload()


@pytest.fixture
def ca(home):
    cert.init(out=io.StringIO())
    return home / ".config" / "panescope" / "ca"


def _server(names=(), days=cert.SERVER_DAYS):
    return cert.server(list(names), days, out=io.StringIO())


def _load(p: Path) -> x509.Certificate:
    return x509.load_pem_x509_certificate(p.read_bytes())


def _ext(c, cls):
    return c.extensions.get_extension_for_class(cls)


def _mode(p: Path) -> int:
    return stat.S_IMODE(os.lstat(p).st_mode)


# ------------------------------------------------------------------ config (P37, P41)

def test_auth_mode_missing_is_proxy(toml):
    assert config.auth_mode() == "proxy"
    toml('[auth]\nmode = "standalone"\n')
    assert config.auth_mode() == "standalone"
    toml('[auth]\nmode = "proxy"\n')
    assert config.auth_mode() == "proxy"


@pytest.mark.parametrize("bad", ['"off"', '"none"', '""', '"Standalone"', "true", "1"])
def test_auth_mode_other_values_refuse(toml, bad):
    toml(f"[auth]\nmode = {bad}\n")
    with pytest.raises(config.ConfigError, match="auth.mode"):
        config.validate_all()


def test_auth_mode_has_no_env_override(toml, monkeypatch):
    assert config.SCHEMA["auth.mode"][0] is None  # an env var cannot flip the mode
    toml('[auth]\nmode = "proxy"\n')
    monkeypatch.setenv("PANESCOPE_AUTH_MODE", "standalone")
    assert config.auth_mode() == "proxy"


def test_relay_toml_without_auth_section_resolves_to_proxy(monkeypatch, tmp_path):
    """A relay toml from before standalone mode has no [auth]: it stays proxy (P37)."""
    cfg = tmp_path / "panescope.toml"
    cfg.write_text('[instance]\nname = "demo"\n[server]\norigin = "https://panescope.example.org"\n'
                   '[web]\nspa = false\n[netdata]\nurl = "http://127.0.0.1:19999"\n')
    monkeypatch.setenv("PANESCOPE_CONFIG", str(cfg))
    config.reload()
    try:
        config.validate_all()
        assert config.auth_mode() == "proxy"
        assert "auth.mode" not in config.toml_values()
    finally:
        monkeypatch.undo()
        config.reload()


def test_tls_files_defaults_and_overrides(home, toml, tmp_path):
    d = home / ".config" / "panescope" / "ca"
    f = config.tls_files()
    assert (f.cert, f.key, f.client_ca, f.crl) == (d / "server/cert.pem", d / "server/key.pem",
                                                   d / "ca.crt", d / "crl.pem")
    toml(f'[tls]\ncert = "{tmp_path}/le/fullchain.pem"\nkey = "~/le/privkey.pem"\nclient_ca = "{tmp_path}/ca.pem"\n')
    f = config.tls_files()
    assert f.cert == tmp_path / "le/fullchain.pem" and f.key == home / "le/privkey.pem"
    assert f.client_ca == tmp_path / "ca.pem" and f.crl == d / "crl.pem"  # the CRL is always the instance CA's


def test_unknown_tls_key_refuses(toml):
    toml('[tls]\ncrl = "/x"\n')
    with pytest.raises(config.ConfigError, match="tls.crl"):
        config.validate_all()


# ------------------------------------------------------------------ cert server (P41)

def test_server_profile_and_sans(ca):
    r = _server(["panescope.example.org", "192.168.1.5", "fd00::7", "LOCALHOST", "box"])
    c = _load(ca / "server" / "cert.pem")
    cac = _load(ca / "ca.crt")
    c.verify_directly_issued_by(cac)
    san = _ext(c, x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.DNSName) == ["box", "box.lan.example", "localhost", "panescope.example.org"]
    assert san.get_values_for_type(x509.IPAddress) == [ipaddress.ip_address(a) for a in
                                                       ("127.0.0.1", "::1", "192.168.1.5", "fd00::7")]
    assert r["names"][:3] == ["box", "box.lan.example", "localhost"]
    assert list(_ext(c, x509.ExtendedKeyUsage).value) == [ExtendedKeyUsageOID.SERVER_AUTH]
    ku = _ext(c, x509.KeyUsage)
    assert ku.critical and ku.value.digital_signature
    assert not (ku.value.key_cert_sign or ku.value.crl_sign or ku.value.key_encipherment)
    bc = _ext(c, x509.BasicConstraints)
    assert bc.critical and not bc.value.ca
    assert (_ext(c, x509.AuthorityKeyIdentifier).value.key_identifier
            == _ext(cac, x509.SubjectKeyIdentifier).value.digest)  # Python 3.13 needs SKI and AKI
    _ext(c, x509.SubjectKeyIdentifier)
    assert c.subject.rfc4514_string() == "O=panescope,CN=box"
    assert c.not_valid_after_utc - c.not_valid_before_utc == dt.timedelta(days=397)
    assert _mode(ca / "server") == 0o700 and _mode(ca / "server/key.pem") == 0o600
    assert _mode(ca / "server/cert.pem") == 0o644
    assert (ca / "certs" / f"{r['serial']}.pem").read_bytes() == (ca / "server/cert.pem").read_bytes()


def test_short_hostname_from_a_dotted_one(ca, monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "Box.Lan.Example")
    _server()
    san = _ext(_load(ca / "server/cert.pem"), x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.DNSName) == ["box", "box.lan.example", "localhost"]


@pytest.mark.parametrize("bad", ["*.example.org", "a_b.example", "-x.org", "fe80::1%eth0", "", "1.2.3",
                                 "x" * 64 + ".org", "a b"])
def test_server_bad_names_refuse(ca, bad):
    with pytest.raises(cert.CertError, match="--name"):
        _server([bad])
    assert not (ca / "server").exists()


@pytest.mark.parametrize("days,ok", [(1, True), (397, True), (825, True), (826, False), (0, False),
                                     (-1, False), (1100, False)])
def test_server_validity_limits(ca, days, ok):
    if ok:
        _server(days=days)
        c = _load(ca / "server/cert.pem")
        assert c.not_valid_after_utc - c.not_valid_before_utc == dt.timedelta(days=days)
    else:
        with pytest.raises(cert.CertError, match="1..825"):
            _server(days=days)
        assert not (ca / "server").exists()


def test_server_never_outlives_the_ca(ca, monkeypatch):
    late = _load(ca / "ca.crt").not_valid_after_utc - dt.timedelta(days=100)
    monkeypatch.setattr(cert, "_now", lambda: late)
    with pytest.raises(cert.CertError, match="outlive"):
        _server()
    _server(days=99)


def test_pre_g3_ca_is_refused(ca):
    """A CA made by an older version (EKU clientAuth only) would issue a server certificate nobody accepts."""
    with cert.open_ca() as c:
        old = (x509.CertificateBuilder().subject_name(c.cert.subject).issuer_name(c.cert.subject)
               .public_key(c.key.public_key()).serial_number(c.cert.serial_number)
               .not_valid_before(c.cert.not_valid_before_utc).not_valid_after(c.cert.not_valid_after_utc))
        for e in c.cert.extensions:
            if isinstance(e.value, x509.ExtendedKeyUsage):
                old = old.add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), e.critical)
            else:
                old = old.add_extension(e.value, e.critical)
        (ca / "ca.crt").write_bytes(old.sign(c.key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM))
    with pytest.raises(cert.CertError, match="older Panescope") as e:
        _server()
    assert not (ca / "server").exists()
    # in a user's words: no release names, no extension names, and the commands that fix it
    assert not re.search(r"\bG\d", str(e.value)) and "extendedKeyUsage" not in str(e.value)
    assert "panescope cert init" in str(e.value) and "panescope cert new" in str(e.value)


def test_server_row_listed_and_revocable_by_serial_only(ca):
    r = _server()
    cert.new("box", out=io.StringIO())  # a device that happens to share the server's CN
    rows = json.loads((ca / "index.json").read_text())["certs"]
    assert [(x["name"], x.get("kind")) for x in rows] == [("box", "server"), ("box", None)]
    out = io.StringIO()
    cert.list_certs(out=out)
    assert "box (server)" in out.getvalue()
    assert cert.revoke("box", out=io.StringIO()) != [r["serial"]]  # the device, not the server
    assert cert.revoke(r["serial"], out=io.StringIO()) == [r["serial"]]
    crl = x509.load_pem_x509_crl((ca / "crl.pem").read_bytes())
    assert crl.get_revoked_certificate_by_serial_number(int(r["serial"], 16)) is not None


def test_symlinked_server_dir_is_refused_before_any_row(ca, tmp_path):
    (tmp_path / "elsewhere").mkdir(mode=0o700)
    (ca / "server").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(cert.CertError, match="symlink"):
        _server()
    assert json.loads((ca / "index.json").read_text())["certs"] == []
    assert list((tmp_path / "elsewhere").iterdir()) == [] and list((ca / "certs").iterdir()) == []


def test_server_reissue_replaces_the_pair(ca):
    a = _server()
    b = _server(["second.example"])
    assert a["serial"] != b["serial"]
    c = _load(ca / "server/cert.pem")
    assert format(c.serial_number, "X").rjust(len(b["serial"]), "0") == b["serial"]
    key = serialization.load_pem_private_key((ca / "server/key.pem").read_bytes(), None)
    assert key.public_key() == c.public_key()
    assert sorted(p.name for p in (ca / "server").iterdir()) == ["cert.pem", "key.pem"]


def test_cli_cert_server(ca, capsys):
    assert main(["cert", "server", "--name", "panescope.example.org", "--name", "10.0.0.2", "--days", "30"]) == 0
    out = capsys.readouterr().out
    assert "panescope.example.org" in out and "10.0.0.2" in out and "BEGIN" not in out
    assert main(["cert", "server", "--days", "826"]) == 1
    assert "1..825" in capsys.readouterr().err


def test_cli_cert_server_without_ca(home, capsys):
    assert main(["cert", "server"]) == 1
    assert "cert init" in capsys.readouterr().err


# ------------------------------------------------------------------ the SSLContext (P40 (1))

@pytest.fixture
def pki(ca):
    _server()
    dev = cert.new("alice", out=io.StringIO())
    gone = cert.new("old-phone", out=io.StringIO())
    cert.revoke("old-phone", out=io.StringIO())
    return {"ca": ca, "device": dev["dir"], "revoked": gone["dir"]}


def test_context_options(pki, toml):
    ctx = tlsctx.context_from_config()
    assert ctx.verify_mode == ssl.CERT_OPTIONAL  # P49: always; the gate refuses a request without one
    assert ctx.verify_flags & ssl.VERIFY_CRL_CHECK_LEAF
    assert ctx.verify_flags & ssl.VERIFY_X509_STRICT
    assert ctx.options & ssl.OP_NO_TICKET
    assert ctx.num_tickets == 0
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2
    assert ctx.protocol == ssl.PROTOCOL_TLS_SERVER
    stats = ctx.cert_store_stats()
    assert stats["x509_ca"] == 1 and stats["crl"] == 1


@pytest.mark.parametrize("gone", ["server/cert.pem", "server/key.pem", "ca.crt", "crl.pem"])
def test_context_refuses_missing_files(pki, toml, gone):
    (pki["ca"] / gone).unlink()
    with pytest.raises(tlsctx.TLSConfigError, match=str(pki["ca"] / gone)):
        tlsctx.context_from_config()


def test_context_refuses_a_file_without_a_crl_or_ca(pki, toml, tmp_path):
    (pki["ca"] / "crl.pem").write_bytes((pki["ca"] / "ca.crt").read_bytes())  # a cert, not a CRL
    with pytest.raises(tlsctx.TLSConfigError, match="no CRL"):
        tlsctx.context_from_config()
    junk = tmp_path / "junk.pem"
    junk.write_text("not a certificate\n")
    toml(f'[tls]\nclient_ca = "{junk}"\n')
    with pytest.raises(tlsctx.TLSConfigError, match="client_ca"):
        tlsctx.context_from_config()


def test_context_refuses_a_mismatched_pair(pki, toml):
    other = cert.new("bob", out=io.StringIO())["dir"]
    toml(f'[tls]\nkey = "{other}/key.pem"\n')
    with pytest.raises(tlsctx.TLSConfigError, match="cert/key"):
        tlsctx.context_from_config()


# ------------------------------------------------------------------ a real handshake

class _App:
    async def __call__(self, scope, receive, send):
        assert scope["type"] == "http"
        t = scope["extensions"]["tls"]
        body = json.dumps({"name": t["client_cert_name"], "version": t["tls_version"]}).encode()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": body})


class _Served:
    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))  # never 0.0.0.0 or a LAN address
        self.port = self.sock.getsockname()[1]
        cfg = uvicorn.Config(_App(), http=tls.TLSH11Protocol, ws=tls.TLSWebSocketsProtocol, lifespan="off",
                             log_level="critical",
                             ssl_context_factory=tlsctx.uvicorn_factory())
        self.server = uvicorn.Server(cfg)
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


def _client(pki, device=None, **kw) -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=str(pki["ca"] / "ca.crt"))  # checks hostname and serverAuth
    for k, v in kw.items():
        setattr(ctx, k, v)
    if device:
        ctx.load_cert_chain(str(pki[device] / "cert.pem"), str(pki[device] / "key.pem"))
    return ctx


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1"])
def test_handshake_with_issued_server_cert_and_device_cert(pki, toml, host):
    with _Served() as s:
        with httpx.Client(verify=_client(pki, "device"), timeout=5) as c:
            r = c.get(f"https://{host}:{s.port}/").json()
    assert r["name"] == "O=panescope,CN=alice" and r["version"] == 0x0304


def test_handshake_tls12_and_no_session_ticket(pki, toml):
    with _Served() as s:
        ctx = _client(pki, "device", maximum_version=ssl.TLSVersion.TLSv1_2)
        with socket.create_connection(("127.0.0.1", s.port), timeout=5) as raw, \
                ctx.wrap_socket(raw, server_hostname="localhost") as tsock:
            assert tsock.version() == "TLSv1.2"
            tsock.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
            data = b""
            while chunk := tsock.recv(65536):
                data += chunk
            assert b'"CN=alice' in data or b"CN=alice" in data
            assert tsock.session is not None and not tsock.session.has_ticket


def _foreign_device(tmp_path) -> Path:
    """A clientAuth certificate from a self-signed CA that is not the instance's."""
    from cryptography.hazmat.primitives.asymmetric import ec
    now = dt.datetime.now(dt.timezone.utc)
    ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Other CA")])
    leaf = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "alice")]))
            .issuer_name(ca_name).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=30))
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
            .sign(ca_key, hashes.SHA256()))
    d = tmp_path / "foreign"
    d.mkdir()
    (d / "cert.pem").write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    (d / "key.pem").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                  serialization.NoEncryption()))
    return d


@pytest.mark.parametrize("device", ["revoked", "foreign"])
def test_handshake_refuses_a_sent_certificate_that_fails(pki, toml, tmp_path, device):
    """P49: CERT_OPTIONAL still verifies a certificate that is sent (CA and CRL) at the TLS layer."""
    pki = {**pki, "foreign": _foreign_device(tmp_path)}
    with _Served() as s:
        with httpx.Client(verify=_client(pki, device), timeout=5) as c, pytest.raises(httpx.TransportError):
            c.get(f"https://127.0.0.1:{s.port}/")


@pytest.mark.filterwarnings("ignore:ssl.TLSVersion.TLSv1_1 is deprecated:DeprecationWarning")
def test_handshake_refuses_tls11(pki, toml):
    with _Served() as s:
        ctx = _client(pki, "device")
        ctx.set_ciphers("DEFAULT:@SECLEVEL=0")  # this client would speak TLS 1.1: the refusal is the server's
        ctx.minimum_version = ssl.TLSVersion.MINIMUM_SUPPORTED
        ctx.maximum_version = ssl.TLSVersion.TLSv1_1
        with socket.create_connection(("127.0.0.1", s.port), timeout=5) as raw, pytest.raises(ssl.SSLError):
            ctx.wrap_socket(raw, server_hostname="localhost").close()


def test_a_certless_client_reaches_the_app(pki, toml):
    """P49: the handshake no longer refuses on its own; the gate (security.py) does."""
    with _Served() as s:
        with httpx.Client(verify=_client(pki), timeout=5) as c:
            assert c.get(f"https://localhost:{s.port}/").json()["name"] is None


# ------------------------------------------------------------------ init (P37)

def test_init_writes_standalone_and_creates_ca_and_server_cert(home, monkeypatch):
    for k in ("PANESCOPE_SECRET", "PANESCOPE_ALLOWED_ORIGIN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.delenv("PANESCOPE_CONFIG", raising=False)
    out = io.StringIO()
    from panescope.cli import init as init_cmd
    assert init_cmd.run(out=out) == 0
    ca = home / ".config" / "panescope" / "ca"
    assert (ca / "ca.crt").is_file() and (ca / "server/cert.pem").is_file()
    assert "Created the CA" in out.getvalue() and "Issued the server certificate" in out.getvalue()
    monkeypatch.setenv("PANESCOPE_CONFIG", str(home / ".config/panescope/panescope.toml"))
    config.reload()
    try:
        config.validate_all()
        assert config.auth_mode() == "standalone"
        tlsctx.context_from_config()  # the defaults point at what init created
    finally:
        config.reload()
    # --force keeps the CA and the server certificate
    before = (ca / "server/cert.pem").read_bytes()
    out = io.StringIO()
    assert init_cmd.run(force=True, out=out) == 0
    assert (ca / "server/cert.pem").read_bytes() == before and "Kept the CA" in out.getvalue()


def test_init_with_a_ca_but_no_server_cert_issues_one(home, monkeypatch):
    monkeypatch.delenv("PANESCOPE_CONFIG", raising=False)
    cert.init(out=io.StringIO())
    from panescope.cli import init as init_cmd
    assert init_cmd.run(out=io.StringIO()) == 0
    assert (home / ".config/panescope/ca/server/cert.pem").is_file()


def test_init_refuses_before_touching_the_ca_when_the_toml_exists(home, monkeypatch):
    monkeypatch.delenv("PANESCOPE_CONFIG", raising=False)
    d = home / ".config" / "panescope"
    d.mkdir(parents=True)
    (d / "panescope.toml").write_text("")
    from panescope.cli import init as init_cmd
    assert init_cmd.run(out=io.StringIO()) == 1
    assert not (d / "ca").exists()
