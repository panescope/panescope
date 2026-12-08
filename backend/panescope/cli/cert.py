"""``panescope cert`` (P33): a small local CA for device client certificates.

The certificate profile (D64-D72): EC P-256 everywhere; CA 10 years, ``pathlen:0``, ``keyCertSign, cRLSign``,
``extendedKeyUsage=clientAuth, serverAuth`` (P41: OpenSSL and browsers refuse a server
certificate under a CA whose EKU lacks serverAuth; a CA made by an older version is refused by
``cert server``); CRL valid 5 years, regenerated on every revoke; device
certificates ``CN=<name>, O=panescope``, ``CA:FALSE``, ``digitalSignature``, ``clientAuth``
only, 730 days by default and at most 1100 (never past the CA's own expiry). The ``.p12``
holds the device key and certificate only (no CA), PBE-SHA1-3DES with a SHA1 MAC and 2048
iterations (D68), under a human-typeable password printed once and never stored.

The server certificate (P41, ``cert server``): ``CN=<short hostname>, O=panescope``,
``CA:FALSE``, ``digitalSignature``, ``serverAuth`` only, SANs short and full hostname,
``localhost``, ``127.0.0.1``, ``::1`` and each ``--name``; 397 days by default, at most 825.
Its index row has ``"kind": "server"``: listed, revocable by serial, never by name.

Everything lives in the CA folder, ``ca_dir()`` (``0700``): ``ca/`` beside ``$PANESCOPE_CONFIG``
when that is set, else ``~/.config/panescope/ca/``::

    ca.key  ca.crt  crl.pem  index.json  certs/<SERIAL>.pem  devices/<name>/{key.pem,cert.pem,<name>.p12}
    server/{key.pem,cert.pem}

Directories are ``0700`` and every file is written ``0600`` except the public ``ca.crt``,
``crl.pem`` and the issued certificates (``0644``). Every path is opened relative to a
directory fd with ``O_NOFOLLOW``; the CA directory must be a real directory owned by us with
no group/other access, else every command refuses. Writes go to a temp name and are renamed
into place; ``new`` and ``revoke`` hold an exclusive ``flock`` on the CA directory.

The backend reads it through ``config.tls_files`` and ``tlsctx``.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import ipaddress
import json
import os
import re
import secrets
import stat
import sys
from contextlib import contextmanager
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

# The CA folder is decided in one place, config.ca_dir (re-exported: every caller uses cert.ca_dir()).
# config reads no file at import.
from ..config import ca_dir  # noqa: F401

CA_DAYS = 3650           # D67: CA certificate 10 years
CRL_DAYS = 1825          # D67: an expired CRL refuses every certificate, so 5 years
DEVICE_DAYS = 730        # D66 default
MAX_DAYS = 1100          # D66 hard cap
SERVER_DAYS = 397        # P41 default (the CA/Browser limit for public certificates)
SERVER_MAX_DAYS = 825    # P41 hard cap (Apple's limit for privately trusted server certificates)
SERVER_DIR = "server"
DNS_RE = re.compile(r"(?=.{1,253}$)([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)"
                    r"(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\.?")
FIRST_CRL_NUMBER = 1000
ORG = "panescope"
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")  # D66
SCOPES = ("decisions",)  # OU values the panel's gate knows (security.SCOPE_DECISIONS)
SERIAL_RE = re.compile(r"[0-9A-Fa-f]{1,40}")
PW_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # D68: no 0/o, 1/l/i
MAX_INDEX = 4 * 1024 * 1024

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class CertError(RuntimeError):
    pass


def valid_name(name: str) -> str:
    if not NAME_RE.fullmatch(name or ""):
        raise CertError(f"name must match [a-z0-9][a-z0-9-]{{0,39}} (e.g. alice-phone): {name!r}")
    return name


def gen_password() -> str:
    """4 groups of 5 from a 31-letter unambiguous alphabet: ~99 bits, typeable on a phone (D68)."""
    return "-".join("".join(secrets.choice(PW_ALPHABET) for _ in range(5)) for _ in range(4))


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def _hex(serial: int) -> str:
    h = format(serial, "X")
    return h if len(h) % 2 == 0 else "0" + h


# ---------------------------------------------------------------- files, relative to dir fds

def _check_dir_fd(fd: int, label: str) -> None:
    st = os.fstat(fd)
    if st.st_uid != os.getuid():
        raise CertError(f"{label} is not owned by you")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise CertError(f"{label} is accessible by group/others (mode {stat.S_IMODE(st.st_mode):04o}); "
                        f"expected 0700")


def _open_dir(name: str, parent: int, label: str, create: bool = False) -> int:
    """Open ``name`` under ``parent`` as a directory without following a symlink; create it
    ``0700`` if asked. Refuses a directory that is not ours or is group/other accessible."""
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
        else:
            fd = os.open(name, _DIR_FLAGS, dir_fd=parent)
            os.fchmod(fd, 0o700)  # the umask can only remove bits
            _check_dir_fd(fd, label)
            return fd
    try:
        fd = os.open(name, _DIR_FLAGS, dir_fd=parent)
    except FileNotFoundError:
        raise
    except OSError as e:  # ELOOP (a symlink) or ENOTDIR
        raise CertError(f"{label} is not a directory (symlinks are refused): {e.strerror}") from None
    try:
        _check_dir_fd(fd, label)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read(dfd: int, name: str, limit: int = MAX_INDEX) -> bytes:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=dfd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise CertError(f"{name} is not a regular file")
        data = b""
        while chunk := os.read(fd, 65536):
            data += chunk
            if len(data) > limit:
                raise CertError(f"{name} is too large")
        return data
    finally:
        os.close(fd)


def _write(dfd: int, name: str, data: bytes, mode: int, replace: bool = True) -> None:
    """Write ``data`` to a fresh temp file with ``mode`` (exact, whatever the umask), fsync,
    then rename it to ``name`` (``replace=False``: refuse if ``name`` exists)."""
    if not replace:
        try:
            os.lstat(name, dir_fd=dfd)
        except FileNotFoundError:
            pass
        else:
            raise CertError(f"{name} already exists")
    tmp = f".{name}.{secrets.token_hex(6)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode, dir_fd=dfd)
    try:
        os.fchmod(fd, mode)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
        os.close(fd)
        fd = -1
        if replace:
            os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
        else:
            os.link(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd, follow_symlinks=False)  # EEXIST-safe
            os.unlink(tmp, dir_fd=dfd)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp, dir_fd=dfd)
        except FileNotFoundError:
            pass
        raise


def _exists(dfd: int, name: str) -> bool:
    try:
        os.lstat(name, dir_fd=dfd)
        return True
    except FileNotFoundError:
        return False


# ---------------------------------------------------------------- the CA

class CA:
    """An open CA directory (fd held, flock taken). Use ``with open_ca() as ca:``."""

    def __init__(self, fd: int, path: Path):
        self.fd, self.path = fd, path
        try:
            kfd = os.open("ca.key", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            try:
                kst = os.fstat(kfd)
            finally:
                os.close(kfd)
            if kst.st_uid != os.getuid() or stat.S_IMODE(kst.st_mode) & 0o077:
                raise CertError(f"{path}/ca.key must be yours with mode 0600 "
                                f"(is {stat.S_IMODE(kst.st_mode):04o})")
            self.key = serialization.load_pem_private_key(_read(fd, "ca.key"), password=None)
            self.cert = x509.load_pem_x509_certificate(_read(fd, "ca.crt"))
            self.index = json.loads(_read(fd, "index.json"))
        except FileNotFoundError as e:
            raise CertError(f"incomplete CA at {path} (missing {e.filename}); "
                            "move it away and run `panescope cert init`") from None
        except ValueError as e:
            raise CertError(f"unreadable CA file in {path}: {e}") from None
        if not isinstance(self.key, ec.EllipticCurvePrivateKey):
            raise CertError("ca.key is not an EC key")
        if not isinstance(self.index, dict) or not isinstance(self.index.get("certs"), list):
            raise CertError("index.json is malformed")

    # -- index
    def save_index(self) -> None:
        _write(self.fd, "index.json", (json.dumps(self.index, indent=1) + "\n").encode(), 0o600)

    def rows(self) -> list[dict]:
        return self.index["certs"]

    def new_serial(self) -> int:
        used = {int(r["serial"], 16) for r in self.rows()} | {self.cert.serial_number}
        while True:
            s = x509.random_serial_number()  # 159 random bits, positive, never 0
            if s not in used:
                return s

    # -- CRL
    def write_crl(self) -> x509.CertificateRevocationList:
        num = int(self.index.get("crl_number", FIRST_CRL_NUMBER - 1)) + 1
        now = _now()
        b = (x509.CertificateRevocationListBuilder()
             .issuer_name(self.cert.subject)
             .last_update(now)
             .next_update(now + dt.timedelta(days=CRL_DAYS))
             .add_extension(x509.CRLNumber(num), critical=False)
             .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(self.key.public_key()),
                            critical=False))
        for r in self.rows():
            if r.get("revoked_at"):
                b = b.add_revoked_certificate(
                    x509.RevokedCertificateBuilder()
                    .serial_number(int(r["serial"], 16))
                    .revocation_date(dt.datetime.fromisoformat(r["revoked_at"]))
                    .add_extension(x509.CRLReason(x509.ReasonFlags.key_compromise), critical=False)
                    .build())
        crl = b.sign(self.key, hashes.SHA256())
        self.index["crl_number"] = num
        self.save_index()
        _write(self.fd, "crl.pem", crl.public_bytes(serialization.Encoding.PEM), 0o644)
        return crl


@contextmanager
def open_ca(path: Path | None = None):
    path = Path(os.path.abspath(path or ca_dir()))
    try:
        fd = _open_dir(str(path), -1, str(path))
    except FileNotFoundError:
        raise CertError(f"no CA at {path} (panescope cert init)") from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield CA(fd, path)
    finally:
        os.close(fd)  # releases the lock


def ca_name(now: dt.datetime) -> str:
    """P50: ``Panescope Device CA (<host> <YYYY-MM-DD> <4 hex>)``, so a device holding CAs of
    several installs (or of one host, made again) tells them apart. Existing CAs keep theirs."""
    import secrets
    import socket
    host = (socket.gethostname().split(".")[0] or "panescope")[:40]
    return f"Panescope Device CA ({host} {now:%Y-%m-%d} {secrets.token_hex(2)})"


def _ca_cert(key: ec.EllipticCurvePrivateKey, now: dt.datetime) -> x509.Certificate:
    subject = x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, ORG),
                         x509.NameAttribute(NameOID.COMMON_NAME, ca_name(now))])
    pub = key.public_key()
    return (x509.CertificateBuilder()
            .subject_name(subject).issuer_name(subject).public_key(pub)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now).not_valid_after(now + dt.timedelta(days=CA_DAYS))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=False, content_commitment=False,
                                         key_encipherment=False, data_encipherment=False,
                                         key_agreement=False, key_cert_sign=True, crl_sign=True,
                                         encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH,
                                                  ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(pub), critical=False)
            .sign(key, hashes.SHA256()))


def init(path: Path | None = None, out=None) -> Path:
    out = out or sys.stdout
    path = Path(os.path.abspath(path or ca_dir()))
    missing = [p for p in (path.parent, *path.parent.parents) if not os.path.lexists(p)]
    for p in reversed(missing):  # each new parent 0700 (makedirs gives intermediates the umask's mode)
        os.mkdir(p, 0o700)
        os.chmod(p, 0o700)
    if os.path.lexists(path) and (os.path.islink(path) or not os.path.isdir(path) or os.listdir(path)):
        raise CertError(f"{path} already exists; refusing to replace a CA (move it away first)")
    fd = _open_dir(str(path), -1, str(path), create=True)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if os.listdir(fd):
            raise CertError(f"{path} is not empty (created concurrently?)")
        key = ec.generate_private_key(ec.SECP256R1())
        cert = _ca_cert(key, _now())
        _write(fd, "ca.key", key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()), 0o600, replace=False)
        _write(fd, "ca.crt", cert.public_bytes(serialization.Encoding.PEM), 0o644, replace=False)
        _write(fd, "index.json", b'{"certs": []}\n', 0o600, replace=False)
        os.close(_open_dir("certs", fd, f"{path}/certs", create=True))
        os.close(_open_dir("devices", fd, f"{path}/devices", create=True))
        CA(fd, path).write_crl()
    finally:
        os.close(fd)
    print(f"CA created at {path}\n  subject  {cert.subject.rfc4514_string()}\n"
          f"  expires  {cert.not_valid_after_utc:%Y-%m-%d}\n"
          f"  sha256   {cert.fingerprint(hashes.SHA256()).hex(':').upper()}", file=out)
    return path


def _subject(name: str, scope: str | None) -> x509.Name:
    attrs = [x509.NameAttribute(NameOID.COMMON_NAME, name), x509.NameAttribute(NameOID.ORGANIZATION_NAME, ORG)]
    if scope is not None:
        attrs.append(x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, scope))
    return x509.Name(attrs)


def _device_cert(ca: CA, name: str, pub, serial: int, now: dt.datetime, days: int,
                 scope: str | None = None) -> x509.Certificate:
    return (x509.CertificateBuilder()
            .subject_name(_subject(name, scope))
            .issuer_name(ca.cert.subject).public_key(pub).serial_number(serial)
            .not_valid_before(now).not_valid_after(now + dt.timedelta(days=days))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
                                         key_encipherment=False, data_encipherment=False,
                                         key_agreement=False, key_cert_sign=False, crl_sign=False,
                                         encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(pub), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca.key.public_key()),
                           critical=False)
            .sign(ca.key, hashes.SHA256()))


def _check_scope(cert: x509.Certificate, name: str, scope: str | None) -> None:
    """Refuse a certificate the panel would read with another scope or name than asked for."""
    from ..security import SCOPE_FULL, Unreadable, name_scope
    try:
        got = name_scope(cert.subject)
    except Unreadable as e:
        raise CertError(f"the new certificate's subject would be refused: {e}") from None
    cns = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    if got != (scope or SCOPE_FULL) or [c.value for c in cns] != [name]:
        raise CertError(f"the new certificate reads as {got} for {[c.value for c in cns]!r}, "
                        f"not {scope or SCOPE_FULL} for {name!r}")


def make_p12(name: str, key, cert: x509.Certificate, password: str) -> bytes:
    """D68: key + leaf only (no CA), PBE-SHA1-3DES for both, SHA1 MAC, 2048 iterations."""
    enc = (serialization.PrivateFormat.PKCS12.encryption_builder()
           .kdf_rounds(2048)
           .key_cert_algorithm(pkcs12.PBES.PBESv1SHA1And3KeyTripleDESCBC)
           .hmac_hash(hashes.SHA1())
           .build(password.encode()))
    return pkcs12.serialize_key_and_certificates(f"{ORG} {name}".encode(), key, cert, None, enc)


def new(name: str, days: int = DEVICE_DAYS, out=None, scope: str | None = None) -> dict:
    """A device certificate; ``scope="decisions"`` adds ``OU=decisions``: the panel then lets it
    reach the decision routes only (``security.DECISION_ROUTES``)."""
    out = out or sys.stdout
    valid_name(name)
    if scope is not None and scope not in SCOPES:
        raise CertError(f"--scope must be one of {', '.join(SCOPES)} (got {scope!r})")
    if not 1 <= days <= MAX_DAYS:
        raise CertError(f"--days must be 1..{MAX_DAYS} (got {days})")
    with open_ca() as ca:
        now = _now()
        if now + dt.timedelta(days=days) > ca.cert.not_valid_after_utc:
            raise CertError(f"the CA expires on {ca.cert.not_valid_after_utc:%Y-%m-%d}; "
                            f"a {days}-day certificate would outlive it")
        key = ec.generate_private_key(ec.SECP256R1())
        serial = ca.new_serial()
        cert = _device_cert(ca, name, key.public_key(), serial, now, days, scope)
        _check_scope(cert, name, scope)  # read back as the gate reads it, before any file or row
        pem = cert.public_bytes(serialization.Encoding.PEM)
        ddir = _open_dir("devices", ca.fd, f"{ca.path}/devices", create=True)
        try:
            if _exists(ddir, name):
                raise CertError(f"{ca.path}/devices/{name} already exists: revoke the old certificate and "
                                "move that directory away, or pick another name")
            cfd = _open_dir("certs", ca.fd, f"{ca.path}/certs", create=True)
            try:
                # Recorded before any file: a certificate that exists anywhere is in the index.
                row = {"serial": _hex(serial), "name": name,
                       "not_before": cert.not_valid_before_utc.isoformat(),
                       "not_after": cert.not_valid_after_utc.isoformat(), "revoked_at": None}
                if scope is not None:
                    row["scope"] = scope
                ca.rows().append(row)
                ca.save_index()
                _write(cfd, f"{_hex(serial)}.pem", pem, 0o644, replace=False)
            finally:
                os.close(cfd)
            os.mkdir(name, 0o700, dir_fd=ddir)
            dfd = _open_dir(name, ddir, f"{ca.path}/devices/{name}")
            password = gen_password()
            try:
                _write(dfd, "key.pem", key.private_bytes(serialization.Encoding.PEM,
                                                         serialization.PrivateFormat.PKCS8,
                                                         serialization.NoEncryption()), 0o600, replace=False)
                _write(dfd, "cert.pem", pem, 0o644, replace=False)
                _write(dfd, f"{name}.p12", make_p12(name, key, cert, password), 0o600, replace=False)
            finally:
                os.close(dfd)
        finally:
            os.close(ddir)
        d = ca.path / "devices" / name
    if scope is not None:
        print(f"  subject  {cert.subject.rfc4514_string()}\n  serial   {_hex(serial)}\n"
              f"  expires  {cert.not_valid_after_utc:%Y-%m-%d %H:%M} UTC\n"
              f"  scope    {scope}: the decision routes only, nothing else of the panel\n\n"
              f"  cert:  {d}/cert.pem\n  key:   {d}/key.pem (0600)\n"
              f"  .p12:  {d}/{name}.p12\n  password:  {password}      (shown once, not stored)", file=out)
        return {"serial": _hex(serial), "dir": d, "password": password}
    print(f"  subject  {cert.subject.rfc4514_string()}\n  serial   {_hex(serial)}\n"
          f"  expires  {cert.not_valid_after_utc:%Y-%m-%d %H:%M} UTC\n\n"
          f"  .p12:      {d}/{name}.p12\n"
          f"  password:  {password}      (shown once, not stored)\n\n"
          f"  Android:  copy the .p12 to the phone → Settings → Security → Encryption & credentials →\n"
          f"            Install a certificate → VPN & app user certificate.\n"
          f"  Windows:  double-click the .p12 → Current User → password → 'Automatically select'.\n"
          f"  The browser then offers '{ORG} {name}' when the panel asks for a certificate.", file=out)
    return {"serial": _hex(serial), "dir": d, "password": password}


# ---------------------------------------------------------------- the server certificate (P41)

def server_names(extra: list[str] | tuple[str, ...] = ()) -> list[x509.GeneralName]:
    """The SANs, in order, without duplicates: short and full hostname, ``localhost``,
    ``127.0.0.1``, ``::1``, then each ``extra`` (a DNS name or an IP literal; CertError otherwise)."""
    import socket
    host = socket.gethostname()
    fqdn = socket.getfqdn()
    out: list[x509.GeneralName] = []
    seen: set = set()

    def add(n: str, user: bool) -> None:
        n = n.strip()
        try:
            ip = ipaddress.ip_address(n)
        except ValueError:
            ip = None
        if ip is not None:
            if getattr(ip, "scope_id", None):
                raise CertError(f"--name {n!r}: a scoped IPv6 address cannot go into a certificate")
            key, gn = ("ip", ip), x509.IPAddress(ip)
        else:
            dns = n.rstrip(".").lower()
            if not DNS_RE.fullmatch(dns) or dns.replace(".", "").isdigit():
                if user:
                    raise CertError(f"--name {n!r}: not a DNS name or an IP address")
                return  # an odd system hostname is skipped, never fatal
            key, gn = ("dns", dns), x509.DNSName(dns)
        if key not in seen:
            seen.add(key)
            out.append(gn)

    for n in (host.split(".")[0], host, fqdn, "localhost"):
        if n:
            add(n, False)
    add("127.0.0.1", False)
    add("::1", False)
    for n in extra:
        add(n, True)
    return out


def _server_cert(ca: CA, sans: list[x509.GeneralName], pub, serial: int, now: dt.datetime,
                 days: int) -> x509.Certificate:
    dns = [g.value for g in sans if isinstance(g, x509.DNSName)]
    cn = (dns[0] if dns else "panescope")[:64]
    return (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn),
                                     x509.NameAttribute(NameOID.ORGANIZATION_NAME, ORG)]))
            .issuer_name(ca.cert.subject).public_key(pub).serial_number(serial)
            .not_valid_before(now).not_valid_after(now + dt.timedelta(days=days))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
                                         key_encipherment=False, data_encipherment=False,
                                         key_agreement=False, key_cert_sign=False, crl_sign=False,
                                         encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.SubjectAlternativeName(sans), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(pub), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca.key.public_key()),
                           critical=False)
            .sign(ca.key, hashes.SHA256()))


def _ca_allows_server(c: x509.Certificate) -> bool:
    try:
        eku = c.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    except x509.ExtensionNotFound:
        return True
    return ExtendedKeyUsageOID.SERVER_AUTH in eku or ExtendedKeyUsageOID.ANY_EXTENDED_KEY_USAGE in eku


def server(names: list[str] | tuple[str, ...] = (), days: int = SERVER_DAYS, out=None,
           keep_bak: bool = False) -> dict:
    """Issue (or re-issue) the server certificate into ``<ca>/server/``; the previous pair is
    replaced (its certificate stays in ``certs/`` and in the index until it expires). With
    ``keep_bak`` (``init --address``) the previous pair is first copied to ``key.pem.bak`` (``0600``)
    and ``cert.pem.bak``."""
    out = out or sys.stdout
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= SERVER_MAX_DAYS:
        raise CertError(f"--days must be 1..{SERVER_MAX_DAYS} (got {days})")
    sans = server_names(names)
    with open_ca() as ca:
        if not _ca_allows_server(ca.cert):
            raise CertError(f"the CA at {ca.path} comes from an older Panescope that made CAs for device "
                            "certificates only, so browsers would refuse a server certificate signed by it. "
                            "Move that folder away, run `panescope cert init` for a new CA, then issue every "
                            "device a new certificate (`panescope cert new <device>`)")
        now = _now()
        if now + dt.timedelta(days=days) > ca.cert.not_valid_after_utc:
            raise CertError(f"the CA expires on {ca.cert.not_valid_after_utc:%Y-%m-%d}; "
                            f"a {days}-day certificate would outlive it")
        key = ec.generate_private_key(ec.SECP256R1())
        serial = ca.new_serial()
        cert = _server_cert(ca, sans, key.public_key(), serial, now, days)
        pem = cert.public_bytes(serialization.Encoding.PEM)
        cn = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value
        sfd = _open_dir(SERVER_DIR, ca.fd, f"{ca.path}/{SERVER_DIR}", create=True)  # refused before any row
        try:
            cfd = _open_dir("certs", ca.fd, f"{ca.path}/certs", create=True)
            try:
                ca.rows().append({"serial": _hex(serial), "name": cn, "kind": "server",
                                  "not_before": cert.not_valid_before_utc.isoformat(),
                                  "not_after": cert.not_valid_after_utc.isoformat(), "revoked_at": None})
                ca.save_index()
                _write(cfd, f"{_hex(serial)}.pem", pem, 0o644, replace=False)
            finally:
                os.close(cfd)
            if keep_bak:
                for fname, fmode in (("key.pem", 0o600), ("cert.pem", 0o644)):
                    try:
                        prev = _read(sfd, fname)  # O_NOFOLLOW, a regular file only
                    except FileNotFoundError:
                        continue
                    _write(sfd, f"{fname}.bak", prev, fmode)  # a temp file renamed over any old .bak
            _write(sfd, "key.pem", key.private_bytes(serialization.Encoding.PEM,
                                                     serialization.PrivateFormat.PKCS8,
                                                     serialization.NoEncryption()), 0o600)
            _write(sfd, "cert.pem", pem, 0o644)
        finally:
            os.close(sfd)
        d = ca.path / SERVER_DIR
    shown = ", ".join(str(g.value) for g in sans)
    print(f"  subject  {cert.subject.rfc4514_string()}\n  serial   {_hex(serial)}\n"
          f"  expires  {cert.not_valid_after_utc:%Y-%m-%d %H:%M} UTC\n  names    {shown}\n\n"
          f"  cert:  {d}/cert.pem\n  key:   {d}/key.pem (0600)\n\n"
          f"  Each device trusts it after installing the CA once (`panescope cert ca-cert`).", file=out)
    return {"serial": _hex(serial), "dir": d, "names": [str(g.value) for g in sans]}


def _status(r: dict, now: dt.datetime) -> str:
    if r.get("revoked_at"):
        return "revoked"
    return "expired" if dt.datetime.fromisoformat(r["not_after"]) < now else "valid"


def list_certs(out=None) -> int:
    out = out or sys.stdout
    with open_ca() as ca:
        now = _now()
        print(f"{'SERIAL':<42} {'STATUS':<8} {'EXPIRES':<17} NAME", file=out)
        for r in ca.rows():
            name = r["name"] + (" (server)" if r.get("kind") == "server" else "") + \
                (f" ({r['scope']})" if r.get("scope") else "")
            print(f"{r['serial']:<42} {_status(r, now):<8} "
                  f"{dt.datetime.fromisoformat(r['not_after']):%Y-%m-%d %H:%M} {name}", file=out)
    return 0


def revoke(key: str, out=None) -> list[str]:
    """Revoke every unrevoked certificate of a name, or one serial (hex); then a new CRL.
    A key that is both a known name and a known serial is refused as ambiguous."""
    out = out or sys.stdout
    with open_ca() as ca:
        by_name = ([r for r in ca.rows() if r["name"] == key and r.get("kind", "device") == "device"]
                   if NAME_RE.fullmatch(key) else [])
        by_serial = ([r for r in ca.rows() if int(r["serial"], 16) == int(key, 16)]
                     if SERIAL_RE.fullmatch(key) else [])
        if by_name and by_serial:
            raise CertError(f"{key!r} is both a device name and a serial; write the serial in "
                            "upper case to mean the serial")
        rows = by_name or by_serial
        if not rows:
            raise CertError(f"no certificate with name or serial {key!r}")
        todo = [r for r in rows if not r.get("revoked_at")]
        if not todo:
            raise CertError(f"every certificate for {key!r} is already revoked")
        now = _now().isoformat()
        for r in todo:
            r["revoked_at"] = now
        ca.save_index()
        crl = ca.write_crl()
        for r in todo:
            print(f"revoked {r['serial']} ({r['name']})", file=out)
        print(f"CRL {ca.path}/crl.pem: {len(list(crl))} revoked, next update "
              f"{crl.next_update_utc:%Y-%m-%d}. A running server refuses the revoked "
              "certificate on its next request (no restart).", file=out)
        return [r["serial"] for r in todo]


def crl(out=None) -> int:
    out = out or sys.stdout
    with open_ca() as ca:
        c = ca.write_crl()
        print(f"CRL {ca.path}/crl.pem: {len(list(c))} revoked, next update {c.next_update_utc:%Y-%m-%d}. "
              "A running server reads it on the next request (no restart).", file=out)
    return 0


def ca_cert(out=None) -> int:
    out = out or sys.stdout
    with open_ca() as ca:
        out.write(ca.cert.public_bytes(serialization.Encoding.PEM).decode())
    return 0


def run(args) -> int:
    try:
        if args.action == "init":
            init()
        elif args.action == "new":
            new(args.device, args.days, scope=args.scope)
        elif args.action == "server":
            server(args.name or [], args.days)
        elif args.action == "list":
            list_certs()
        elif args.action == "revoke":
            revoke(args.key)
        elif args.action == "crl":
            crl()
        else:
            ca_cert()
    except CertError as e:
        print(f"panescope cert: {e}", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"panescope cert: {e.filename or ''}: {e.strerror}", file=sys.stderr)
        return 1
    return 0
