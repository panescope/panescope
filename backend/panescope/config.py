"""Settings: built-in defaults → ``panescope.toml`` → ``PANESCOPE_*`` env (later wins), P18.

The toml is ``$PANESCOPE_CONFIG`` (must exist when set) or
``~/.config/panescope/panescope.toml`` (optional). It is parsed once; unknown keys and
bad values refuse to start, naming the key. Values are resolved on every
``value()`` call so tests can still ``monkeypatch.setenv("PANESCOPE_…")``.

Secrets never come from the toml: ``PANESCOPE_SECRET`` or ``[server] secret_file`` (a file
owned by this user, mode 0600/0400). In ``[auth] mode = "proxy"`` the process refuses to
start when the secret is missing or too short (D8); ``standalone`` does not use it (P37).
"""
from __future__ import annotations

import ipaddress
import os
import re
import socket
import stat
import tomllib
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

MIN_SECRET_LEN = 32
SECRET_ENV = "PANESCOPE_SECRET"
# Names of the secret that no child process inherits (a tmux server and its panes, the terminal bridge's clients).
SECRET_ENV_NAMES = (SECRET_ENV,)
DEFAULT_CONFIG = "~/.config/panescope/panescope.toml"
_OFF = ("0", "false", "no", "off")
_ON = ("1", "true", "yes", "on")


class ConfigError(RuntimeError):
    pass


# --- converters: (raw value from toml or env string, key) -> typed value ----------------

def _str(v: Any, key: str) -> str:
    if not isinstance(v, str):
        raise ConfigError(f"{key}: expected a string")
    return v.strip()


def _opt_str(v: Any, key: str) -> str | None:
    return _str(v, key) or None


def _path(v: Any, key: str) -> str | None:
    s = _str(v, key)
    return os.path.abspath(os.path.expanduser(s)) if s else None


def _set_path(v: Any, key: str) -> str:
    """A path whose key may be left out but not left empty (an empty value would switch a check off)."""
    p = _path(v, key)
    if not p:
        raise ConfigError(f"{key}: empty; name the file or remove the key")
    return p


def _bool(v: Any, key: str) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.strip().lower() in _OFF + _ON:
        return v.strip().lower() in _ON
    raise ConfigError(f"{key}: expected true or false")


def _int(lo: int, hi: int | None = None) -> Callable[[Any, str], int]:
    def conv(v: Any, key: str) -> int:
        if isinstance(v, str):
            try:
                v = int(v.strip())
            except ValueError:
                raise ConfigError(f"{key}: expected an integer") from None
        if isinstance(v, bool) or not isinstance(v, int):
            raise ConfigError(f"{key}: expected an integer")
        if v < lo or (hi is not None and v > hi):
            raise ConfigError(f"{key}: must be in {lo}..{hi if hi is not None else '∞'}")
        return v
    return conv


def _float_pos(v: Any, key: str) -> float:
    try:
        f = float(v.strip() if isinstance(v, str) else v)
    except (TypeError, ValueError):
        raise ConfigError(f"{key}: expected a number") from None
    if isinstance(v, bool) or f <= 0:
        raise ConfigError(f"{key}: expected a positive number")
    return f


def _str_list(v: Any, key: str) -> list[str]:
    """A toml array of strings, or a comma-separated env string."""
    if isinstance(v, str):
        return [x.strip() for x in v.split(",") if x.strip()]
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise ConfigError(f"{key}: expected a list of strings")
    return [x.strip() for x in v if x.strip()]


_IFACE_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}")


def _ifaces(v: Any, key: str) -> list[str]:
    """Network interface names (Linux: at most 15 characters, no ``/`` or blanks)."""
    out = _str_list(v, key)
    for name in out:
        if not _IFACE_RE.fullmatch(name) or ".." in name:
            raise ConfigError(f"{key}: bad interface name {name!r}")
    return out


def _origin(v: Any, key: str) -> str | None:
    s = _str(v, key).rstrip("/")
    if not s:
        return None
    if not s.startswith(("https://", "http://")) or "/" in s.split("://", 1)[1]:
        raise ConfigError(f"{key}: must be a full origin like https://panescope.example.org")
    return s


def _http_url(v: Any, key: str) -> str:
    s = _str(v, key).rstrip("/")
    if not s.startswith(("http://", "https://")):
        raise ConfigError(f"{key}: must be an http(s) URL")
    return s


def _ntfy_server(v: Any, key: str) -> str:
    """An ntfy server's address: scheme, host and port only, as the topic becomes its path."""
    s = _str(v, key).rstrip("/")
    m = re.fullmatch(r"https?://(?:[A-Za-z0-9](?:[A-Za-z0-9.\-]*)|\[[0-9A-Fa-f:.]+\])(?::([0-9]{1,5}))?", s)
    if m is None or (m.group(1) and not 1 <= int(m.group(1)) <= 65535):
        raise ConfigError(f"{key}: must be an address like https://ntfy.sh, without a path")
    return s


def _bind(v: Any, key: str) -> str:
    """An IP literal or ``localhost``. Loopback-only is enforced by ``serve`` (P32)."""
    s = _str(v, key)
    if s == "localhost":
        return s
    try:
        return str(ipaddress.ip_address(s))
    except ValueError:
        raise ConfigError(f"{key}: expected an IP address like 127.0.0.1") from None


def _folder(v: Any, key: str) -> str | None:
    """A folder as decisions match it (``decisions.folders.normalize``: absolute, no ``~``)."""
    from .decisions.folders import BadFolder, normalize  # stdlib only; no config import there
    s = _str(v, key)
    if not s:
        return None
    try:
        return normalize(s, key)
    except BadFolder as e:
        raise ConfigError(str(e)) from None


def _hub_origin(v: Any, key: str) -> str | None:
    """The one hub a member may link to (a pin): an ``https://`` origin (an invite's form, ``hub/invite.py``)."""
    s = _str(v, key).rstrip("/")
    if not s:
        return None
    from .hub.invite import ORIGIN_RE
    m = ORIGIN_RE.fullmatch(s)
    if m is None or (m.group(2) and not 1 <= int(m.group(2)[1:]) <= 65535):
        raise ConfigError(f"{key}: must be the hub's https:// address, like https://hub.example.org")
    return s


# The groups a member may refuse over its link (``member/groups.py``, which checks it matches).
REFUSE_GROUPS = ("sessions", "file-writes", "system-actions", "code")


def _refuse(v: Any, key: str) -> list[str]:
    out = _str_list(v, key)
    for g in out:
        if g not in REFUSE_GROUPS:
            raise ConfigError(f"{key}: unknown group {g!r} (the groups: {', '.join(REFUSE_GROUPS)})")
    return sorted(set(out))


AUTH_MODES = ("proxy", "standalone")


def _auth_mode(v: Any, key: str) -> str:
    """P37: ``proxy`` (D8: secret header, loopback) or ``standalone`` (own TLS + login); no third value."""
    s = _str(v, key)
    if s not in AUTH_MODES:
        raise ConfigError(f"{key}: expected \"proxy\" or \"standalone\" (got {s!r})")
    return s


def _roots(v: Any, key: str) -> list[dict]:
    """P19: ``["~/Projects", {name = "work", path = "/srv/work"}]`` → [{name, path}]."""
    items = [v] if isinstance(v, str) else v
    if not isinstance(items, list) or not items:
        raise ConfigError(f"{key}: expected a non-empty list")
    out: list[dict] = []
    for it in items:
        if isinstance(it, str):
            path = _path(it, key)
            name = None
        elif isinstance(it, dict) and set(it) <= {"name", "path"} and "path" in it:
            path = _path(it["path"], key)
            name = _str(it.get("name", ""), key) or None
        else:
            raise ConfigError(f"{key}: each root is a path or {{name = ..., path = ...}}")
        if not path:
            raise ConfigError(f"{key}: empty path")
        name = name or (os.path.basename(path) or "root")
        if "/" in name or ":" in name or name in (".", "..") or any(ord(c) < 32 for c in name):
            raise ConfigError(f"{key}: bad root name {name!r}")
        if any(r["path"] == path for r in out):
            raise ConfigError(f"{key}: {path} listed twice")
        if any(r["name"] == name for r in out):
            raise ConfigError(f"{key}: two roots named {name!r}; give one a name = ...")
        out.append({"name": name, "path": path})
    return out


# --- schema: "section.key" -> (env var or None, converter, default) ----------------------

SCHEMA: dict[str, tuple[str | None, Callable[[Any, str], Any], Any]] = {
    "instance.name": (None, _opt_str, None),
    "server.origin": ("PANESCOPE_ALLOWED_ORIGIN", _origin, None),
    "server.secret_file": (None, _path, None),
    "server.bind": (None, _bind, "127.0.0.1"),  # P32: read by `panescope serve` only
    "server.port": (None, _int(1, 65535), 8765),
    "auth.mode": (None, _auth_mode, "proxy"),  # P37: missing = proxy (a toml from before standalone mode)
    "auth.google_client_id": (None, _opt_str, None),  # P43: set = built-in Google login (standalone)
    "auth.google_emails": (None, _str_list, []),  # P43 allow-list (D6); re-read live by panescope.oidc
    "auth.google_secret_file": (None, _path, None),  # P43: the client secret, a 0600 file
    # proxy mode: the CA of the client certificates and its revocation list, both or neither
    # (``proxy_cert_files``); set = the certificate in X-Auth-Cert is checked on every request
    "auth.client_ca": (None, _set_path, None),
    "auth.crl": (None, _set_path, None),
    "tls.cert": (None, _path, None),  # P41: unset = the server certificate `panescope cert server` issued
    "tls.key": (None, _path, None),
    "tls.client_ca": (None, _path, None),  # P41: unset = the instance CA (device certificates)
    "paths.state_dir": (None, _path, None),  # P31: unset = ${XDG_STATE_HOME:-~/.local/state}/panescope
    "web.static_dir": (None, _path, None),
    "web.spa": (None, _bool, True),  # P30: serve the packaged SPA when static_dir is unset
    "projects.roots": ("PANESCOPE_PROJECTS_ROOT", _roots, ["~/Projects"]),
    "projects.state_file": ("PANESCOPE_PROJECTS_STATE", _path, None),
    "tmux.bin": ("PANESCOPE_TMUX_BIN", _str, "tmux"),
    "tmux.socket": ("PANESCOPE_TMUX_SOCKET", _opt_str, None),
    "tmux.scope": ("PANESCOPE_TMUX_SCOPE", _opt_str, None),
    # name patterns (shell globs) of tmux servers not offered; the default server is never hidden
    "tmux.hide": (None, _str_list, ["pstest-*", "panescope-dev*"]),
    "storage.enabled": ("PANESCOPE_STORAGE", _bool, True),
    "storage.dir": ("PANESCOPE_STORAGE_DIR", _path, None),
    "storage.mounts": ("PANESCOPE_STORAGE_MOUNTS", _str_list, None),  # set = exact list, no auto-detection (P20)
    "storage.include": (None, _str_list, []),
    "storage.exclude": (None, _str_list, []),
    "storage.weekly": ("PANESCOPE_STORAGE_WEEKLY", _str_list, []),
    # mount paths of drives that may stop answering: in neither scan list (storage/mounts.py slow_test)
    "storage.slow": ("PANESCOPE_STORAGE_SLOW", _str_list, []),
    "storage.hour": ("PANESCOPE_STORAGE_HOUR", _int(0, 23), 4),
    "storage.cap_bytes": ("PANESCOPE_STORAGE_CAP_BYTES", _int(1), None),
    "netdata.url": ("PANESCOPE_NETDATA_URL", _http_url, "http://127.0.0.1:19999"),
    # more network interfaces for the System view, beside those Netdata labels "real" (system/netdata.py)
    "netdata.interfaces": ("PANESCOPE_NETDATA_INTERFACES", _ifaces, []),
    "recorder.enabled": ("PANESCOPE_RECORDER", _bool, True),
    "recorder.db": ("PANESCOPE_RECORDER_DB", _path, None),
    "recorder.cap_bytes": ("PANESCOPE_RECORDER_CAP_BYTES", _int(1), None),
    # "Clear RAM cache" through the root helper (system/memory.py); off: the backend never calls sudo
    "system.memory_actions": ("PANESCOPE_MEMORY_ACTIONS", _bool, False),
    "vscode.enabled": ("PANESCOPE_CODE", _bool, True),
    "vscode.socket": ("PANESCOPE_CODE_SOCKET", _path, None),
    "vscode.install_dir": ("PANESCOPE_CODE_INSTALL_DIR", _path, "~/.local/opt/panescope-code"),
    "vscode.idle_s": ("PANESCOPE_CODE_IDLE_S", _float_pos, 2 * 3600),
    "vscode.systemctl": ("PANESCOPE_CODE_SYSTEMCTL", _str, "systemctl --user"),
    "files.text_max": ("PANESCOPE_TEXT_MAX", _int(1), None),
    "files.upload_max": ("PANESCOPE_UPLOAD_MAX", _int(1), None),
    # the folder decisions without a ``folder`` count as; unset = no folder filter shows them
    "decisions.unfiled_folder": (None, _folder, None),
    # open posts one machine (a decisions certificate) may have, and posts per hour it may make
    "decisions.max_open_per_machine": (None, _int(1, 10_000), 50),
    # this instance is a hub: other machines join it with an invite and keep a link open (panescope/hub)
    "hub.enabled": (None, _bool, False),
    # a hub's phone pushes about its machines (hub/pushes.py): off until the topic file is set, a file with the
    # ntfy topic that only this user can read
    "notify.ntfy_server": (None, _ntfy_server, "https://ntfy.sh"),
    "notify.ntfy_topic_file": (None, _set_path, None),
    # optional pin: only a join for the hub at this https:// address links (the join made with
    # `panescope join` is what makes this instance a member; member/__init__.py)
    "member.hub": (None, _hub_origin, None),
    # groups this member refuses over its link, whatever its hub sends (member/groups.py)
    "member.refuse": (None, _refuse, []),
}


def config_path() -> tuple[Path, bool]:
    """(path, explicit): explicit when ``$PANESCOPE_CONFIG`` names it."""
    p = os.environ.get("PANESCOPE_CONFIG", "").strip()
    return (Path(p).expanduser(), True) if p else (Path(DEFAULT_CONFIG).expanduser(), False)


def default_ca_dir() -> Path:
    """``~/.config/panescope/ca``: the CA folder when ``$PANESCOPE_CONFIG`` is not set."""
    return Path(DEFAULT_CONFIG).expanduser().parent / "ca"


def ca_dir() -> Path:
    """The instance CA's folder (P41), decided here alone: ``ca/`` in the folder of
    ``$PANESCOPE_CONFIG`` when it is set, else ``default_ca_dir()``. Reads the environment only,
    never the toml; ``[tls]`` keys override the server pair and ``client_ca``, never this folder."""
    path, explicit = config_path()
    return Path(os.path.abspath(path)).parent / "ca" if explicit else default_ca_dir()


def shell_path(p: Path | str) -> str:
    """``p`` as a shell word for a printed command: ``~/…`` under ``$HOME``, quoted when needed."""
    import shlex
    s = os.path.abspath(str(p))
    home = os.path.expanduser("~").rstrip("/")
    if home and s.startswith(home + "/"):
        rel = s[len(home) + 1:]
        return "~/" + (rel if shlex.quote(rel) == rel else shlex.quote(rel))
    return shlex.quote(s)


@lru_cache(maxsize=1)
def toml_values() -> dict[str, Any]:
    """The toml flattened to ``{"section.key": raw}``; ``{}`` without a file."""
    path, explicit = config_path()
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        if explicit:
            raise ConfigError(f"PANESCOPE_CONFIG={path} does not exist") from None
        return {}
    except OSError as e:
        raise ConfigError(f"{path}: {e.strerror}") from None
    try:
        doc = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"{path}: {e}") from None
    flat: dict[str, Any] = {}
    for section, body in doc.items():
        if not isinstance(body, dict):
            raise ConfigError(f"{path}: unknown key {section!r} (settings live in [sections])")
        for k, v in body.items():
            key = f"{section}.{k}"
            if key not in SCHEMA:
                raise ConfigError(f"{path}: unknown key {key!r}")
            flat[key] = v
    return flat


def reload() -> None:
    """Forget the parsed toml (tests)."""
    toml_values.cache_clear()


def value(key: str) -> Any:
    """Resolve one setting: env (if set and non-empty) → toml → default."""
    env_name, conv, default = SCHEMA[key]
    t = toml_values()  # always parsed: a broken file fails even when env overrides a key
    if env_name:
        raw = os.environ.get(env_name, "")
        if raw.strip():
            return conv(raw, f"{env_name} ({key})")
    if key in t:
        return conv(t[key], key)
    if default is None:
        return None
    return conv(default, key)


def validate_all() -> None:
    """Check every toml value and every set env var (startup); ConfigError on the first bad one.

    Both layers are checked on their own, so a bad toml value shadowed by env still fails."""
    for key, v in toml_values().items():
        SCHEMA[key][1](v, key)
    for key in SCHEMA:
        value(key)
    proxy_cert_files()


def state_dir() -> Path:
    """P31: ``[paths] state_dir``, else ``$XDG_STATE_HOME/panescope`` (absolute values only, per the
    XDG spec), else ``~/.local/state/panescope``. Resolved on each call; nothing is created here."""
    p = value("paths.state_dir")
    if p:
        return Path(p)
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg) if os.path.isabs(xdg) else Path("~/.local/state").expanduser()
    return base / "panescope"


def state_path(key: str, name: str) -> Path:
    """A per-feature path (``recorder.db``, ``storage.dir``, ``projects.state_file``) wins over
    ``state_dir() / name`` (P31)."""
    p = value(key)
    return Path(p) if p else state_dir() / name


def auth_mode() -> str:
    return value("auth.mode")


def proxy_cert_files() -> tuple[Path, Path] | None:
    """Proxy mode: ``([auth] crl, [auth] client_ca)``, or None when neither key is set (the proxy
    alone judges client certificates). ``ConfigError`` for one without the other, or either in
    ``standalone`` (which has ``[tls] client_ca`` and the instance CA's list). The files are not
    read here: a missing or broken list refuses certificates, not the start."""
    crl, ca = value("auth.crl"), value("auth.client_ca")
    if crl is None and ca is None:
        return None
    if auth_mode() != "proxy":
        raise ConfigError(f"{'auth.client_ca' if ca else 'auth.crl'}: only for [auth] mode = \"proxy\" "
                          "(standalone checks certificates against [tls] client_ca and the instance CA's list)")
    if crl is None or ca is None:
        have, lack = ("auth.crl", "auth.client_ca") if ca is None else ("auth.client_ca", "auth.crl")
        raise ConfigError(f"{have} is set but {lack} is not: set both or neither")
    return Path(crl), Path(ca)


def google_enabled() -> bool:
    """P43: built-in Google login is on in ``standalone`` when ``[auth] google_client_id`` is set;
    a browser without a client certificate may then sign in (P42). Proxy mode ignores the keys
    (oauth2-proxy, P8)."""
    return auth_mode() == "standalone" and bool(value("auth.google_client_id"))


def google_secret() -> str:
    """The client secret from ``[auth] google_secret_file`` (owned by this user, 0600/0400)."""
    path = value("auth.google_secret_file")
    if not path:
        raise ConfigError("auth.google_client_id is set but auth.google_secret_file is not")
    secret = _read_secret_file(path, "auth.google_secret_file")
    if not secret:
        raise ConfigError(f"auth.google_secret_file {path}: empty")
    return secret


@dataclass(frozen=True)
class TLSFiles:
    cert: Path
    key: Path
    client_ca: Path
    crl: Path


def tls_files() -> TLSFiles:
    """P41: ``[tls]`` with its defaults: the server pair from ``panescope cert server`` and the
    instance CA, both under ``ca_dir()``. The CRL is always the instance CA's
    ``crl.pem`` (P40): a ``client_ca`` from elsewhere has no CRL there, so the leaf check refuses
    every certificate (fail closed). Nothing is read or checked here."""
    from .cli import cert  # imports only cryptography; no config at import
    ca = ca_dir()
    def p(key: str, default: Path) -> Path:
        v = value(key)
        return Path(v) if v else default
    return TLSFiles(cert=p("tls.cert", ca / cert.SERVER_DIR / "cert.pem"),
                    key=p("tls.key", ca / cert.SERVER_DIR / "key.pem"),
                    client_ca=p("tls.client_ca", ca / "ca.crt"),
                    crl=ca / "crl.pem")


def instance_name() -> str:
    return value("instance.name") or socket.gethostname().split(".")[0]


# --- the D8 settings object -------------------------------------------------------------

@dataclass(frozen=True)
class Settings:
    """``auth_mode`` (P37) picks the middleware's path. In ``standalone`` the secret plays no part
    and ``secret`` is ``""``; in ``proxy`` it is the D8 secret (at least ``MIN_SECRET_LEN``)."""
    secret: str
    allowed_origin: str
    auth_mode: str = "proxy"

    def __repr__(self) -> str:  # never leak the secret into logs/tracebacks
        return (f"Settings(secret=<{len(self.secret)} chars>, allowed_origin={self.allowed_origin!r}, "
                f"auth_mode={self.auth_mode!r})")


def _read_secret_file(path: str, key: str = "server.secret_file") -> str:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as e:
        raise ConfigError(f"{key} {path}: {e.strerror}") from None
    try:
        st = os.fstat(fd)
        if st.st_uid != os.getuid():
            raise ConfigError(f"{key} {path}: not owned by this user")
        if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077:
            raise ConfigError(f"{key} {path}: must be a regular file with mode 0600 or 0400")
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            fd = -1
            return f.read().strip()
    finally:
        if fd >= 0:
            os.close(fd)


def load_settings() -> Settings:
    """P37: ``proxy`` requires the secret (D8); ``standalone`` neither reads nor requires it."""
    validate_all()
    mode = auth_mode()
    secret = ""
    if mode == "proxy":
        secret = os.environ.get(SECRET_ENV, "").strip()
        if not secret and value("server.secret_file"):
            secret = _read_secret_file(value("server.secret_file"))
        if len(secret) < MIN_SECRET_LEN:
            raise ConfigError(
                f"PANESCOPE_SECRET is missing or shorter than {MIN_SECRET_LEN} characters; refusing to start"
            )
    origin = value("server.origin")
    if not origin:
        raise ConfigError("no origin: set [server] origin in panescope.toml (or PANESCOPE_ALLOWED_ORIGIN)")
    return Settings(secret=secret, allowed_origin=origin, auth_mode=mode)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return load_settings()
