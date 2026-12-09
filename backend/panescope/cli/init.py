"""``panescope init [--force]`` (P32): a commented ``panescope.toml`` with detected values
and a ``0600`` secret file next to it.

The config path is ``$PANESCOPE_CONFIG`` if set, else ``~/.config/panescope/panescope.toml``
(the same rule as ``config.config_path``); the secret is ``secret`` in the same directory.
Files are created with ``O_CREAT | O_EXCL | O_NOFOLLOW`` and an explicit mode, so there is
no moment where the secret is readable by others whatever the umask, and a symlink at the
target is never followed. Nothing is overwritten without ``--force``; ``--force`` first
renames the old file to ``<name>.bak`` (a ``.bak`` of the secret is forced to ``0600``).

The toml says ``[auth] mode = "standalone"`` (P37), and ``init`` makes sure the
instance CA (``panescope cert init``) and the server certificate (``panescope cert server``)
exist in the CA folder (``cert.ca_dir()``: ``ca/`` beside ``$PANESCOPE_CONFIG`` when set, else
``~/.config/panescope/ca``); an existing CA and server pair are kept as they are. The
origin is ``https://`` and names the bind and port it writes (``origin_for``): Google login
and the Origin rule (D8b, D24, P42) compare it with what the browser sends.

``--address`` (the address the browser will open: an IP, a host name or an ``https://`` URL,
optionally with a port) writes ``bind``, ``port`` and ``origin`` from it and makes the server
certificate name its host, in one go (``address_plan``). Nothing is written when the address
cannot be served from here: an IP that is not this machine's, or a name that does not resolve to
exactly one address of this machine other than loopback. With an existing server certificate
that does not name the host, or with ``--force``, a new one is issued on the existing CA and the
previous pair is kept as ``.bak``.
"""
from __future__ import annotations

import errno
import json
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
from pathlib import Path

from .. import config
from . import cert

TMUX_MIN = (3, 8)  # = tmux.cli.MIN_VERSION (P12); not imported: tmux.cli reads the config at import
SECRET_NAME = "secret"
SECRET_BYTES = 32  # token_urlsafe(32) = 43 characters >= config.MIN_SECRET_LEN
BIND = "127.0.0.1"
PORT = 8765


class InitError(RuntimeError):
    pass


ANOTHER_ADDRESS = "docs/install.md § Another address"


def _url_host(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def _unusable(ip) -> str | None:
    """Why ``ip`` is not an address a browser opens and the panel binds, or None. One rule for a
    typed IP and for the address a name resolves to."""
    import ipaddress
    if isinstance(ip, ipaddress.IPv6Address) and (ip.scope_id or ip.ipv4_mapped is not None):
        return "scoped or IPv4-mapped IPv6 is not accepted"
    if ip.is_unspecified:
        return "the unspecified address (every interface) is not an address a browser opens"
    if ip.is_multicast:
        return "a multicast address is not an address a browser opens"
    if ip == ipaddress.IPv4Address("255.255.255.255"):
        return "the broadcast address is not an address a browser opens"
    return None


def _numeric_v4(h: str) -> bool:
    """Whether the C library reads ``h`` as an IPv4 address (hex, octal or short forms)."""
    try:
        socket.inet_aton(h)
    except OSError:
        return False
    return True


def _norm_host(host: str, given: str) -> str:
    """A host a browser can open and a certificate can name: an IP literal (see ``_unusable``)
    or a DNS name, lower case, no trailing dot. A name the C library reads as an IPv4 address
    (``0x0``, ``017.1``) is refused: a browser opens that address, not the name."""
    import ipaddress
    h = host.strip().rstrip(".").lower() if host else ""
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        ip = None
    if ip is not None:
        why = _unusable(ip)
        if why:
            raise InitError(f"--address {given!r}: {why}")
        return str(ip)
    if not h or not cert.DNS_RE.fullmatch(h) or h.replace(".", "").isdigit() or _numeric_v4(h):
        raise InitError(f"--address {given!r}: not an IP address, a host name or an https:// URL")
    return h


def parse_address(text: str) -> tuple[str, int]:
    """(host, port) from ``--address``: ``host``, ``host:port``, ``[v6]:port``, a bare IPv6
    address, or ``https://host[:port][/]``. The port defaults to ``PORT``."""
    from urllib.parse import urlsplit
    s = (text or "").strip()
    port: str | int | None
    if "://" in s:
        u = urlsplit(s)
        if u.scheme.lower() != "https":
            raise InitError(f"--address {text!r}: the panel serves https://, not {u.scheme}://")
        if u.username is not None or u.password is not None or u.query or u.fragment or u.path not in ("", "/"):
            raise InitError(f"--address {text!r}: only a host and a port (no path, user or query)")
        try:
            port, host = u.port, u.hostname or ""
        except ValueError:
            raise InitError(f"--address {text!r}: not a valid URL") from None
    elif any(c in s for c in "/@?#") or not s:
        raise InitError(f"--address {text!r}: not an IP address, a host name or an https:// URL")
    elif s.startswith("["):
        m = re.fullmatch(r"\[([^\]]+)\](?::(\d{1,5}))?", s)
        if not m:
            raise InitError(f"--address {text!r}: write an IPv6 address with a port as [address]:port")
        host, port = m.group(1), m.group(2)
        if ":" not in host:
            raise InitError(f"--address {text!r}: brackets are for IPv6 addresses only")
    elif s.count(":") == 1:
        host, port = s.split(":")
        if not re.fullmatch(r"\d{1,5}", port):
            raise InitError(f"--address {text!r}: the port is not a number")
    else:
        host, port = s, None  # a host, an IPv4 address or a bare IPv6 address
    port = PORT if port is None else int(port)
    if not 1 <= port <= 65535:
        raise InitError(f"--address {text!r}: the port is not in 1..65535")
    return _norm_host(host, text), port


def _is_local(ip) -> bool:
    """Whether ``ip`` is an address of this machine: a trial bind on it (port 0) succeeds."""
    fam = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
    try:
        with socket.socket(fam, socket.SOCK_STREAM) as s:
            s.bind((str(ip), 0))
    except OSError:
        return False
    return True


def _resolve(host: str) -> list:
    """The distinct addresses ``host`` resolves to (``[]`` when it does not resolve)."""
    import ipaddress
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError):
        return []
    out: list = []
    for info in infos:
        try:
            ip = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
        except ValueError:
            continue
        if ip not in out:
            out.append(ip)
    return out


def bind_for(host: str) -> str:
    """The ``[server] bind`` for the host the browser opens, or InitError (set it by hand).

    ``localhost`` binds ``127.0.0.1``; a loopback IP binds itself; another IP must be an address
    of this machine (behind NAT it is not) and binds itself; a name must resolve to exactly one
    address, not loopback (Debian maps the machine's own name to 127.0.1.1), of this machine."""
    import ipaddress
    by_hand = (f"run `panescope init` without --address and set [server] bind, origin and the server "
               f"certificate by hand ({ANOTHER_ADDRESS})")
    if host == "localhost":
        return BIND
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if ip.is_loopback:
            return str(ip)
        if not _is_local(ip):
            raise InitError(f"--address {host}: {ip} is not an address of this machine (behind NAT, or "
                            f"forwarded to it?); {by_hand}")
        return str(ip)
    addrs = _resolve(host)
    if not addrs:
        raise InitError(f"--address {host}: the name does not resolve on this machine; {by_hand}")
    if len(addrs) > 1:
        raise InitError(f"--address {host}: the name resolves to more than one address "
                        f"({', '.join(map(str, addrs))}); {by_hand}")
    ip = addrs[0]
    why = _unusable(ip)
    if why:
        raise InitError(f"--address {host}: the name resolves to {ip}: {why}; {by_hand}")
    if ip.is_loopback:
        raise InitError(f"--address {host}: the name resolves to {ip}, a loopback address, so another machine "
                        f"could not reach it; {by_hand}")
    if not _is_local(ip):
        raise InitError(f"--address {host}: the name resolves to {ip}, which is not an address of this "
                        f"machine; {by_hand}")
    return str(ip)


def address_plan(text: str) -> dict:
    """``--address`` → ``{host, bind, port, origin}``; InitError before anything is written."""
    host, port = parse_address(text)
    return {"host": host, "bind": bind_for(host), "port": port,
            "origin": f"https://{_url_host(host)}:{port}"}


def _tmux_version(path: str) -> tuple[int, int] | None:
    try:
        r = subprocess.run([path, "-V"], capture_output=True, text=True, timeout=5,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"(\d+)\.(\d+)", (r.stdout or r.stderr))
    return (int(m.group(1)), int(m.group(2))) if m else None


def find_tmux() -> str | None:
    """The first ``tmux`` >= 3.8 on ``PATH``, then in ``~/.local/bin`` (P12); ``-V`` only,
    which talks to no tmux server."""
    dirs = [d for d in os.environ.get("PATH", "").split(os.pathsep) if d]
    dirs.append(os.path.expanduser("~/.local/bin"))
    seen: set[str] = set()
    for d in dirs:
        p = os.path.join(os.path.abspath(os.path.expanduser(d)), "tmux")
        if p in seen or not (os.path.isfile(p) and os.access(p, os.X_OK)):
            continue
        seen.add(p)
        v = _tmux_version(p)
        if v is not None and v >= TMUX_MIN:
            return p
    return None


def _q(s: str) -> str:
    """A TOML basic string (JSON string escapes are valid TOML)."""
    return json.dumps(s, ensure_ascii=False)


def origin_for(bind: str, port: int) -> str:
    """The ``https://`` origin a browser sends for ``bind``:``port``. Loopback is written as
    ``localhost`` (the server certificate names it, and Google accepts ``localhost`` but no IP
    in a web client's redirect URI); another address as itself, IPv6 in brackets."""
    import ipaddress
    addr = ipaddress.ip_address("127.0.0.1" if bind == "localhost" else bind)
    if addr.is_loopback:
        host = "localhost"
    elif isinstance(addr, ipaddress.IPv6Address):
        host = f"[{addr}]"
    else:
        host = str(addr)
    return f"https://{host}:{port}"


def render_toml(*, name: str, secret_file: str, tmux_bin: str | None, roots: list[str],
                bind: str = BIND, port: int = PORT, origin: str | None = None,
                ca: Path | None = None) -> str:
    ca_shown = str(ca or cert.ca_dir())
    if tmux_bin:
        tmux = f"bin = {_q(tmux_bin)}  # tmux >= 3.8 is required\n"
    else:
        tmux = ("# No tmux >= 3.8 was found on PATH or in ~/.local/bin. tmux >= 3.8 is required for the\n"
                "# Sessions view (older control mode can crash the tmux server). Install one\n"
                "# (conda install -c conda-forge tmux, brew install tmux, or a release from\n"
                "# https://github.com/tmux/tmux/releases), then set its path here and restart:\n"
                '# bin = "/path/to/tmux"\n')
    return f"""\
# panescope.toml, written by `panescope init`. The sections, their keys and defaults: Panescope's
# docs/install.md, § Configuration. A bad or unknown key refuses to start, naming the key.

[instance]
name = {_q(name)}

[auth]
# standalone: panescope terminates TLS and checks each browser's client certificate itself.
# proxy: a reverse proxy in front authenticates and sends X-Panescope-Secret.
mode = "standalone"
#
# Google login as a second way in, next to device certificates:
# google_client_id = "….apps.googleusercontent.com"
# google_secret_file = "~/.config/panescope/google-secret"   # mode 0600
# google_emails = ["you@example.com"]
# Redirect URI to register with Google: <origin>/auth/callback

# [tls]   # defaults: the pair `panescope cert server` issued, and the instance CA
# cert = {_q(ca_shown + "/server/cert.pem")}
# key = {_q(ca_shown + "/server/key.pem")}
# client_ca = {_q(ca_shown + "/ca.crt")}

[server]
# Used in mode = "proxy" only: the X-Panescope-Secret header (mode 0600, never in git).
secret_file = {_q(secret_file)}
# standalone may bind any IP address once TLS loads; proxy binds loopback only.
bind = {_q(bind)}
port = {port}
# What the browser sends as Origin: the https URL you open.
origin = {_q(origin or origin_for(bind, port))}

[tmux]
{tmux}
[projects]
roots = [{", ".join(_q(r) for r in roots)}]

# [paths]
# state_dir = "~/.local/state/panescope"   # recorder db, storage scans, projects state

# [netdata]
# url = "http://127.0.0.1:19999"

# [vscode]
# enabled = true
"""


def _create(path: Path, data: bytes, mode: int) -> None:
    """Create ``path`` exclusively with ``mode``; never follows a symlink, never truncates."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    try:
        os.fchmod(fd, mode)  # the umask can only remove bits; make the mode exact
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        os.unlink(path)
        raise
    os.close(fd)


def write_secret(path: Path) -> None:
    """A new random secret at ``path``, ``0600`` from the first byte (O_EXCL, O_NOFOLLOW)."""
    secret = secrets.token_urlsafe(SECRET_BYTES)
    assert len(secret) >= config.MIN_SECRET_LEN
    _create(path, (secret + "\n").encode("ascii"), 0o600)


def _existing(path: Path) -> bool:
    """True for a regular file; InitError for a symlink or anything else at ``path``."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode):
        raise InitError(f"{path} is a symlink; refusing to follow or replace it")
    if not stat.S_ISREG(st.st_mode):
        raise InitError(f"{path} exists and is not a regular file")
    return True


def _backup(path: Path, secret: bool) -> Path:
    bak = path.with_name(path.name + ".bak")
    if os.path.lexists(bak) and not (stat.S_ISREG(m := os.lstat(bak).st_mode) or stat.S_ISLNK(m)):
        raise InitError(f"{bak} exists and is not a regular file")
    os.rename(path, bak)  # replaces a file or symlink at .bak; never follows a symlink at either name
    if secret:
        fd = os.open(bak, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
    return bak


def _config_dir(d: Path) -> None:
    if d.exists() or d.is_symlink():
        if not d.is_dir():
            raise InitError(f"{d} exists and is not a directory")
        return
    d.parent.mkdir(parents=True, exist_ok=True)
    os.mkdir(d, 0o700)
    os.chmod(d, 0o700)


def _names_host(path: Path, host: str) -> bool:
    from .. import expiry
    try:
        return expiry.host_named(host, expiry.cert_names(path))
    except (OSError, ValueError):
        return False


def _ensure_ca(out, host: str | None = None, renew: bool = False) -> str:
    """The instance CA and the server certificate (P37, P41): created when missing, kept
    when present. With ``host`` (``--address``) the certificate names it: an existing one that
    does not, or any with ``renew`` (``--force``), is issued again and the old pair kept as
    ``.bak``. A CA of an older version (clientAuth only) makes ``cert server`` refuse, and so ``init``."""
    import io
    d = cert.ca_dir()
    names = [host] if host else []
    made = []
    if not os.path.lexists(d):
        cert.init(out=io.StringIO())
        made.append(f"Created the CA in {d}")
    srv = d / cert.SERVER_DIR / "cert.pem"
    if not os.path.lexists(srv):
        cert.server(names, out=io.StringIO())
        made.append(f"Issued the server certificate in {d / cert.SERVER_DIR}"
                    + (f", naming {host}" if host else ""))
    elif host and (renew or not _names_host(srv, host)):
        cert.server(names, out=io.StringIO(), keep_bak=True)
        made.append(f"Issued a new server certificate naming {host} in {d / cert.SERVER_DIR} "
                    "(the previous pair is kept as cert.pem.bak and key.pem.bak)")
    return "\n".join(made) or f"Kept the CA and the server certificate in {d}"


def run(force: bool = False, out=None, address: str | None = None) -> int:
    out = out or sys.stdout
    toml_path, _ = config.config_path()
    toml_path = Path(os.path.abspath(toml_path))
    secret_path = toml_path.parent / SECRET_NAME
    try:
        plan = address_plan(address) if address is not None else None  # before anything is written
        _config_dir(toml_path.parent)
        present = [p for p in (toml_path, secret_path) if _existing(p)]
        if present and not force:
            hint = (f"; to serve another address in an existing setup, see {ANOTHER_ADDRESS}"
                    if plan else "")
            raise InitError(", ".join(map(str, present)) + " already exist(s); `panescope init --force` "
                            "replaces them and keeps a .bak" + hint)
        projects = os.path.expanduser("~/Projects")
        where = plan or {"bind": BIND, "port": PORT, "origin": origin_for(BIND, PORT)}
        text = render_toml(
            name=socket.gethostname().split(".")[0] or "panescope",
            secret_file=str(secret_path),
            tmux_bin=find_tmux(),
            roots=["~/Projects" if os.path.isdir(projects) else "~"],
            bind=where["bind"], port=where["port"], origin=where["origin"],
        )
        ca_note = _ensure_ca(out, plan["host"] if plan else None, renew=force)
        backups = [_backup(p, p == secret_path) for p in present]
        write_secret(secret_path)
        _create(toml_path, text.encode("utf-8"), 0o600)
    except (InitError, cert.CertError) as e:
        print(f"panescope init: {e}", file=sys.stderr)
        return 1
    except OSError as e:
        msg = "already exists (created concurrently?)" if e.errno == errno.EEXIST else e.strerror
        print(f"panescope init: {e.filename or ''}: {msg}", file=sys.stderr)
        return 1
    env = "" if os.environ.get("PANESCOPE_CONFIG", "").strip() == "" else f"PANESCOPE_CONFIG={toml_path} "
    print(f"Wrote {toml_path}\nWrote {secret_path} (mode 0600)", file=out)
    for b in backups:
        print(f"Kept the previous file as {b}", file=out)
    print(ca_note, file=out)
    origin = where["origin"]
    print(f"""
Next:
  {env}panescope doctor              # check the config, the TLS files and the optional dependencies
  {env}panescope cert new <device>   # a client certificate (.p12) for each browser
  {env}panescope service install     # the panel on {origin} as a user service
                                     # (or `{env}panescope serve` in the foreground)

Each browser imports the CA once (`panescope cert ca-cert`) and its device .p12, then opens
{origin}. Without a certificate it is refused (mode standalone).""", file=out)
    return 0
