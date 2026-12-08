"""P33: ``panescope cert`` — the local device CA (profile of D64-D72). Everything runs in a
temp $HOME; the real ~/.config/panescope is never touched."""
import datetime as dt
import io
import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from panescope.cli import cert, main

OPENSSL = shutil.which("openssl")
needs_openssl = pytest.mark.skipif(OPENSSL is None, reason="openssl not installed")
PW_RE = re.compile(r"^  password:  (\S+)", re.M)


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.delenv("PANESCOPE_CONFIG", raising=False)  # the CA folder is ~/.config/panescope/ca
    return h


@pytest.fixture
def ca(home):
    cert.init(out=io.StringIO())
    return home / ".config" / "panescope" / "ca"


def _new(name, days=cert.DEVICE_DAYS):
    out = io.StringIO()
    r = cert.new(name, days, out=out)
    return r, out.getvalue()


def _mode(p: Path) -> int:
    return stat.S_IMODE(os.lstat(p).st_mode)


def _load(p: Path) -> x509.Certificate:
    return x509.load_pem_x509_certificate(p.read_bytes())


def _crl(ca: Path) -> x509.CertificateRevocationList:
    return x509.load_pem_x509_crl((ca / "crl.pem").read_bytes())


def _ext(c, cls):
    return c.extensions.get_extension_for_class(cls)


# ------------------------------------------------------------------ modes and layout

@pytest.mark.parametrize("umask", [0o000, 0o022, 0o077])
def test_modes_whatever_the_umask(home, umask):
    old = os.umask(umask)
    try:
        cert.init(out=io.StringIO())
        _new("alice")
    finally:
        os.umask(old)
    ca = home / ".config" / "panescope" / "ca"
    assert _mode(ca) == 0o700
    assert _mode(ca / "ca.key") == 0o600
    assert _mode(ca / "index.json") == 0o600
    assert _mode(ca / "ca.crt") == 0o644 and _mode(ca / "crl.pem") == 0o644
    for d in ("certs", "devices", "devices/alice"):
        assert _mode(ca / d) == 0o700
    assert _mode(ca / "devices/alice/key.pem") == 0o600
    assert _mode(ca / "devices/alice/alice.p12") == 0o600
    assert not [p for p in ca.rglob("*") if p.name.endswith(".tmp")]


def test_secrets_stay_in_the_ca_dir_and_only_the_password_is_printed(home, capsys):
    assert main(["cert", "init"]) == 0
    assert main(["cert", "new", "alice"]) == 0
    assert main(["cert", "revoke", "alice"]) == 0
    assert main(["cert", "list"]) == 0
    assert main(["cert", "ca-cert"]) == 0
    io_ = capsys.readouterr()
    text = io_.out + io_.err
    ca = home / ".config" / "panescope" / "ca"
    files = [p for p in home.rglob("*") if p.is_file()]
    assert files and all(ca in p.parents for p in files)
    assert "PRIVATE KEY" not in text
    pw = PW_RE.findall(io_.out)
    assert len(pw) == 1 and text.count(pw[0]) == 1
    for p in files:  # the password is never stored
        assert pw[0].encode() not in p.read_bytes()


def test_init_refuses_an_existing_ca(ca):
    with pytest.raises(cert.CertError, match="already exists"):
        cert.init(out=io.StringIO())
    assert main(["cert", "init"]) == 1


def test_init_refuses_a_symlinked_ca_dir(home, tmp_path):
    real = tmp_path / "elsewhere"
    real.mkdir(mode=0o700)
    (home / ".config" / "panescope").mkdir(parents=True)
    (home / ".config" / "panescope" / "ca").symlink_to(real)
    with pytest.raises(cert.CertError):
        cert.init(out=io.StringIO())
    assert list(real.iterdir()) == []


def test_init_uses_an_empty_existing_dir_and_tightens_nothing_else(home):
    d = home / ".config" / "panescope" / "ca"
    d.mkdir(parents=True, mode=0o700)
    cert.init(out=io.StringIO())
    assert (d / "ca.key").exists()


def test_commands_refuse_a_ca_dir_open_to_others(ca):
    os.chmod(ca, 0o755)
    with pytest.raises(cert.CertError, match="group/others"):
        _new("alice")
    assert main(["cert", "list"]) == 1


def test_commands_refuse_symlinked_subdirs(ca, tmp_path):
    other = tmp_path / "other"
    other.mkdir(mode=0o700)
    shutil.rmtree(ca / "devices")
    (ca / "devices").symlink_to(other)
    with pytest.raises(cert.CertError, match="symlink"):
        _new("alice")
    assert list(other.iterdir()) == []


def test_a_symlinked_ca_key_is_not_followed(ca, tmp_path):
    (ca / "ca.key").unlink()
    (ca / "ca.key").symlink_to(tmp_path / "x")
    assert main(["cert", "list"]) == 1


def test_a_readable_ca_key_is_refused(ca):
    os.chmod(ca / "ca.key", 0o644)
    with pytest.raises(cert.CertError, match="0600"):
        _new("alice")


def test_failed_new_leaves_no_row(ca):
    os.chmod(ca / "certs", 0o755)
    with pytest.raises(cert.CertError):
        _new("alice")
    assert json.loads((ca / "index.json").read_text())["certs"] == []


def test_new_parents_are_0700_under_umask_0(home):
    old = os.umask(0)
    try:
        cert.init(out=io.StringIO())
    finally:
        os.umask(old)
    assert _mode(home / ".config") == 0o700 and _mode(home / ".config" / "panescope") == 0o700


def test_no_ca(home):
    with pytest.raises(cert.CertError, match="no CA"):
        _new("alice")
    assert main(["cert", "crl"]) == 1


# ------------------------------------------------------------------ profile

def test_ca_profile(ca):
    c = _load(ca / "ca.crt")
    key = c.public_key()
    assert isinstance(key, ec.EllipticCurvePublicKey) and key.curve.name == "secp256r1"
    bc = _ext(c, x509.BasicConstraints)
    assert bc.critical and bc.value.ca and bc.value.path_length == 0
    ku = _ext(c, x509.KeyUsage)
    assert ku.critical and ku.value.key_cert_sign and ku.value.crl_sign and not ku.value.digital_signature
    # P41: serverAuth too, or OpenSSL/browsers refuse the server certificate it issues
    assert list(_ext(c, x509.ExtendedKeyUsage).value) == [ExtendedKeyUsageOID.CLIENT_AUTH,
                                                          ExtendedKeyUsageOID.SERVER_AUTH]
    life = c.not_valid_after_utc - c.not_valid_before_utc
    assert life == dt.timedelta(days=3650)
    assert c.subject == c.issuer
    c.verify_directly_issued_by(c)


def test_ca_name_is_unique_per_init(ca, home, monkeypatch):
    """P50: <host> <date> <4 hex>, so CAs of several installs (or one host, made again) differ."""
    import re
    import socket
    c = _load(ca / "ca.crt")
    cn = c.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value
    host = socket.gethostname().split(".")[0][:40]
    day = c.not_valid_before_utc.strftime("%Y-%m-%d")
    assert re.fullmatch(rf"Panescope Device CA \({re.escape(host)} {day} [0-9a-f]{{4}}\)", cn), cn
    now = dt.datetime(2026, 1, 31, tzinfo=dt.timezone.utc)
    monkeypatch.setattr(socket, "gethostname", lambda: "myhost.example.org")
    names = {cert.ca_name(now) for _ in range(20)}
    assert len(names) > 1 and all(re.fullmatch(r"Panescope Device CA \(myhost 2026-01-31 [0-9a-f]{4}\)", n)
                                  for n in names), names


def test_device_profile(ca):
    r, _ = _new("alice")
    c = _load(r["dir"] / "cert.pem")
    cac = _load(ca / "ca.crt")
    c.verify_directly_issued_by(cac)
    assert c.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == "alice"
    assert c.subject.rfc4514_string() == "O=panescope,CN=alice"  # what nginx forwards (D71)
    assert isinstance(c.public_key(), ec.EllipticCurvePublicKey) and c.public_key().curve.name == "secp256r1"
    bc = _ext(c, x509.BasicConstraints)
    assert bc.critical and not bc.value.ca
    ku = _ext(c, x509.KeyUsage)
    assert ku.critical and ku.value.digital_signature
    assert not (ku.value.key_cert_sign or ku.value.crl_sign or ku.value.key_encipherment)
    assert list(_ext(c, x509.ExtendedKeyUsage).value) == [ExtendedKeyUsageOID.CLIENT_AUTH]
    assert (_ext(c, x509.AuthorityKeyIdentifier).value.key_identifier
            == _ext(cac, x509.SubjectKeyIdentifier).value.digest)
    assert c.not_valid_after_utc - c.not_valid_before_utc == dt.timedelta(days=730)
    assert format(c.serial_number, "X").rjust(len(r["serial"]), "0") == r["serial"]
    key = (r["dir"] / "key.pem").read_bytes()
    assert b"BEGIN PRIVATE KEY" in key  # PKCS#8, unencrypted, 0600 in a 0700 dir


def test_decisions_scope_profile(ca, capsys):
    """``--scope decisions``: the device profile plus exactly one OU=decisions, which the gate reads as the
    decisions scope; the index row and ``list`` name the scope; a revoke by name covers it."""
    from panescope.security import dn_scope, name_scope
    assert main(["cert", "new", "agent-box", "--scope", "decisions"]) == 0
    out = capsys.readouterr().out
    assert "scope    decisions" in out and "Android" not in out
    d = ca / "devices" / "agent-box"
    c = _load(d / "cert.pem")
    c.verify_directly_issued_by(_load(ca / "ca.crt"))
    assert c.subject.rfc4514_string() == "OU=decisions,O=panescope,CN=agent-box"
    assert [a.value for a in c.subject.get_attributes_for_oid(NameOID.ORGANIZATIONAL_UNIT_NAME)] == ["decisions"]
    assert name_scope(c.subject) == "decisions" and dn_scope(c.subject.rfc4514_string()) == "decisions"
    assert list(_ext(c, x509.ExtendedKeyUsage).value) == [ExtendedKeyUsageOID.CLIENT_AUTH]
    assert (d / "key.pem").exists() and _mode(d / "key.pem") == 0o600 and (d / "agent-box.p12").exists()
    rows = json.loads((ca / "index.json").read_text())["certs"]
    assert [(r["name"], r.get("scope")) for r in rows] == [("agent-box", "decisions")]
    _new("alice")  # a plain device keeps its subject and has no scope in its row
    rows = json.loads((ca / "index.json").read_text())["certs"]
    assert "scope" not in rows[1] and name_scope(_load(ca / "devices" / "alice" / "cert.pem").subject) == "full"
    lst = io.StringIO()
    cert.list_certs(out=lst)
    assert re.search(r"valid .* agent-box \(decisions\)$", lst.getvalue(), re.M), lst.getvalue()
    assert re.search(r" alice$", lst.getvalue(), re.M)
    assert cert.revoke("agent-box", out=io.StringIO()) == [rows[0]["serial"]]


@pytest.mark.parametrize("scope", ["agent", "Decisions", "", "decisions,admin"])
def test_unknown_scope_refused(ca, capsys, scope):
    with pytest.raises(cert.CertError, match="--scope"):
        cert.new("agent-box", out=io.StringIO(), scope=scope)
    with pytest.raises(SystemExit) as e:  # argparse: not one of the choices
        main(["cert", "new", "agent-box", "--scope", scope])
    assert e.value.code == 2 and "--scope" in capsys.readouterr().err
    assert json.loads((ca / "index.json").read_text())["certs"] == []
    assert not (ca / "devices" / "agent-box").exists()


@pytest.mark.parametrize("subject", [
    lambda name, scope: x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]),  # the OU dropped
    lambda name, scope: x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name),
                                   x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, "decisions"),
                                   x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, "decisions")]),  # doubled
    lambda name, scope: x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "other"),
                                   x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, "decisions")]),  # another CN
], ids=["dropped", "doubled", "other-cn"])
def test_a_subject_that_reads_otherwise_is_never_written(ca, monkeypatch, subject):
    """The new certificate is read back as the gate reads it before any row or file: a subject that
    would lose its scope (a full-access certificate by mistake) or name another device is refused."""
    monkeypatch.setattr(cert, "_subject", subject)
    with pytest.raises(cert.CertError, match="reads as|would be refused"):
        cert.new("agent-box", out=io.StringIO(), scope="decisions")
    assert json.loads((ca / "index.json").read_text())["certs"] == []
    assert not (ca / "devices" / "agent-box").exists() and not list((ca / "certs").iterdir())


@pytest.mark.parametrize("days", [0, -1, 1101, 5000])
def test_days_out_of_range_refused(ca, days):
    with pytest.raises(cert.CertError, match="1..1100"):
        _new("alice", days)
    assert not (ca / "devices" / "alice").exists()
    assert json.loads((ca / "index.json").read_text())["certs"] == []


def test_1100_days_allowed_and_cli_refuses_over(ca, capsys):
    r, _ = _new("alice", 1100)
    c = _load(r["dir"] / "cert.pem")
    assert c.not_valid_after_utc - c.not_valid_before_utc == dt.timedelta(days=1100)
    assert main(["cert", "new", "bob", "--days", "1101"]) == 1
    assert "1..1100" in capsys.readouterr().err


def test_never_outlives_the_ca(home, monkeypatch):
    monkeypatch.setattr(cert, "CA_DAYS", 100)
    cert.init(out=io.StringIO())
    with pytest.raises(cert.CertError, match="outlive"):
        _new("alice", 200)
    _new("alice", 99)


@pytest.mark.parametrize("name", ["", "Alice", "-a", "a_b", "a b", "a/b", "../x", "a" * 41, "é"])
def test_bad_names_refused(ca, name):
    with pytest.raises(cert.CertError, match="must match"):
        _new(name)


def test_existing_device_dir_refused(ca):
    _new("alice")
    with pytest.raises(cert.CertError, match="already exists"):
        _new("alice")
    assert len(json.loads((ca / "index.json").read_text())["certs"]) == 1


def test_serials_unique(ca, monkeypatch):
    first, _ = _new("a1")
    seq = iter([int(first["serial"], 16), int(first["serial"], 16), 0xABCDEF])
    monkeypatch.setattr(cert.x509, "random_serial_number", lambda: next(seq))
    second, _ = _new("a2")
    assert second["serial"] == "ABCDEF"
    serials = [r["serial"] for r in json.loads((ca / "index.json").read_text())["certs"]]
    assert len(set(serials)) == len(serials) == 2


# ------------------------------------------------------------------ CRL and revoke

def test_initial_crl(ca):
    crl = _crl(ca)
    cac = _load(ca / "ca.crt")
    assert crl.is_signature_valid(cac.public_key())
    assert crl.issuer == cac.subject
    assert len(list(crl)) == 0
    assert crl.next_update_utc - crl.last_update_utc == dt.timedelta(days=1825)
    assert crl.extensions.get_extension_for_class(x509.CRLNumber).value.crl_number == cert.FIRST_CRL_NUMBER


def test_revoke_by_name_revokes_every_cert_of_that_name(ca):
    a1, _ = _new("alice")
    (ca / "devices" / "alice").rename(ca / "devices" / "alice.old")  # D66 renewal
    a2, _ = _new("alice")
    b, _ = _new("bob")
    n0 = _crl(ca).extensions.get_extension_for_class(x509.CRLNumber).value.crl_number
    out = io.StringIO()
    assert sorted(cert.revoke("alice", out=out)) == sorted([a1["serial"], a2["serial"]])
    crl = _crl(ca)
    assert crl.is_signature_valid(_load(ca / "ca.crt").public_key())
    revoked = {r.serial_number for r in crl}
    assert revoked == {int(a1["serial"], 16), int(a2["serial"], 16)}
    assert int(b["serial"], 16) not in revoked
    for r in crl:
        assert r.extensions.get_extension_for_class(x509.CRLReason).value.reason == x509.ReasonFlags.key_compromise
    assert crl.extensions.get_extension_for_class(x509.CRLNumber).value.crl_number == n0 + 1
    with pytest.raises(cert.CertError, match="already revoked"):
        cert.revoke("alice", out=io.StringIO())


@pytest.mark.parametrize("case", [str.upper, str.lower])
def test_revoke_by_serial(ca, case):
    a, _ = _new("alice")
    b, _ = _new("bob")
    cert.revoke(case(b["serial"]), out=io.StringIO())
    assert {r.serial_number for r in _crl(ca)} == {int(b["serial"], 16)}
    out = io.StringIO()
    cert.list_certs(out=out)
    lines = {ln.split()[0]: ln.split()[1] for ln in out.getvalue().splitlines()[1:]}
    assert lines == {a["serial"]: "valid", b["serial"]: "revoked"}


def test_revoke_unknown_and_ambiguous(ca, monkeypatch):
    _new("alice")
    with pytest.raises(cert.CertError, match="no certificate"):
        cert.revoke("nobody", out=io.StringIO())
    with pytest.raises(cert.CertError, match="no certificate"):
        cert.revoke("DEADBEEF", out=io.StringIO())
    monkeypatch.setattr(cert.x509, "random_serial_number", lambda: 0xBEEF)
    _new("beef")  # a name that is also the hex of its own serial
    with pytest.raises(cert.CertError, match="both"):
        cert.revoke("beef", out=io.StringIO())
    cert.revoke("BEEF", out=io.StringIO())  # upper case is never a name
    assert {r.serial_number for r in _crl(ca)} == {0xBEEF}


def test_crl_command_bumps_the_number_and_keeps_entries(ca):
    a, _ = _new("alice")
    cert.revoke("alice", out=io.StringIO())
    n = _crl(ca).extensions.get_extension_for_class(x509.CRLNumber).value.crl_number
    assert main(["cert", "crl"]) == 0
    crl = _crl(ca)
    assert crl.extensions.get_extension_for_class(x509.CRLNumber).value.crl_number == n + 1
    assert {r.serial_number for r in crl} == {int(a["serial"], 16)}


@needs_openssl
def test_openssl_verifies_and_honours_the_crl(ca):
    a, _ = _new("alice")
    b, _ = _new("bob")
    cert.revoke("alice", out=io.StringIO())

    def verify(p):
        return subprocess.run([OPENSSL, "verify", "-CAfile", str(ca / "ca.crt"), "-crl_check",
                               "-CRLfile", str(ca / "crl.pem"), "-purpose", "sslclient", str(p)],
                              capture_output=True, text=True, env={**os.environ, "OPENSSL_CONF": "/dev/null"})
    assert verify(b["dir"] / "cert.pem").returncode == 0
    r = verify(a["dir"] / "cert.pem")
    assert r.returncode != 0 and "revoked" in (r.stdout + r.stderr)


# ------------------------------------------------------------------ the .p12

def test_password_shape():
    for _ in range(50):
        pw = cert.gen_password()
        assert re.fullmatch(r"[abcdefghjkmnpqrstuvwxyz23456789]{5}(-[abcdefghjkmnpqrstuvwxyz23456789]{5}){3}", pw)
    assert len({cert.gen_password() for _ in range(50)}) == 50


def test_p12_has_no_ca_and_needs_the_password(ca):
    r, out = _new("alice")
    pw = PW_RE.findall(out)[0]
    assert pw == r["password"]
    data = (r["dir"] / "alice.p12").read_bytes()
    p = pkcs12.load_pkcs12(data, pw.encode())
    assert p.additional_certs == []
    assert p.cert.certificate == _load(r["dir"] / "cert.pem")
    assert p.cert.friendly_name == b"panescope alice"
    assert p.key.public_key() == p.cert.certificate.public_key()
    with pytest.raises(ValueError):
        pkcs12.load_pkcs12(data, b"wrong")


@needs_openssl
def test_openssl_pkcs12_opens_it_with_the_printed_password(ca):
    r, out = _new("alice")
    pw = PW_RE.findall(out)[0]
    p12 = r["dir"] / "alice.p12"
    env = {**os.environ, "OPENSSL_CONF": "/dev/null", "PW": pw}
    res = subprocess.run([OPENSSL, "pkcs12", "-in", str(p12), "-passin", "env:PW", "-info", "-nokeys"],
                         capture_output=True, text=True, env=env)
    assert res.returncode == 0, res.stderr
    text = res.stdout + res.stderr
    assert "pbeWithSHA1And3-KeyTripleDES-CBC" in text and "MAC: sha1, Iteration 2048" in text
    assert text.count("BEGIN CERTIFICATE") == 1 and "CN=alice" in text.replace(" = ", "=")
    env["PW"] = "wrong-wrong-wrong-wrong"
    bad = subprocess.run([OPENSSL, "pkcs12", "-in", str(p12), "-passin", "env:PW", "-info", "-nokeys"],
                         capture_output=True, text=True, env=env)
    assert bad.returncode != 0


def test_ca_cert_prints_only_the_public_cert(ca, capsys):
    assert main(["cert", "ca-cert"]) == 0
    out = capsys.readouterr().out
    assert out == (ca / "ca.crt").read_text()


def test_revoke_and_crl_need_no_restart(ca):
    """P40: the running server refuses a revoked certificate from the next request."""
    _new("alice")
    for fn in (lambda o: cert.revoke("alice", out=o), lambda o: cert.crl(out=o)):
        out = io.StringIO()
        fn(out)
        text = out.getvalue()
        assert "Reload" not in text and "no restart" in text
