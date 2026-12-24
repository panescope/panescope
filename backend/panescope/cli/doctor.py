"""``panescope doctor [--json]`` (P32, P37): can the panel start, and which optional parts work.

Checks, in order: the config file (every key valid), the auth mode (P37), then by mode:

* ``proxy``: the secret (present, long enough; a ``secret_file`` must be ``0600``/``0400`` and
  ours), the bind address (loopback, as ``serve`` checks it) and, with ``[auth] client_ca`` and ``crl``
  set, the revocation list (readable, signed by that CA, its end) and the CA's own dates (only when it is
  outside them or ends within 30 days); warnings, since a login without a certificate still works;
* ``standalone``: a CA left only in ``~/.config/panescope/ca`` while ``$PANESCOPE_CONFIG`` puts the
  CA folder beside the config (the ``mv`` that fixes it), the TLS files load as ``serve`` loads them (``tlsctx``), the ``[tls] key`` is
  ours and ``0600``/``0400``, the server certificate's expiry (warn 30 days before, P41), the
  CRL's age, the client CA's own dates (as above, but a ``fail`` when it is outside them), the device certificates in the instance CA's index (each one ending within 30 days,
  P58), the origin (``https://``), Google login when configured (P43: client id, secret
  file, allow-list, https origin), the bind (``serve.standalone_host``), and the address (P58):
  ``[server] bind``, the origin's host and the server certificate's names agree, else the three
  edits that fix it;

then the P21 probes worded as the UI's missing-dependency cards (P24, catalog
``panescope.deps``; after a working tmux, whether each server's version can be checked), the memory actions
(off, on but the helper is missing, ready; an installed helper that differs or that someone other than root could
change), the drives marked as slow and each network mount that is not (only when there is one; from the mount
table, never touching a drive), a member's hub (only with a stored join or ``[member] hub``: which hub,
whether the optional pin lets the join link, the groups refused, what the link client last saw), then the user
unit and linger (``panescope.cli.service``).

Exit 1 when the panel cannot start or no browser could use it (a ``fail``: an expired server
certificate, client CA or CRL, an address mismatch), else 0, warnings included.

``--json`` prints one object::

    {"version": str, "config": str, "ok": bool,          # ok = the panel can start
     "checks": [{"id": str, "title": str,
                 "status": "ok" | "warn" | "fail" | "info",
                 "detail": str,
                 "enables": str,                           # optional dependencies only
                 "steps": [{"text": str, "cmd"?: str, "href"?: str}]}]}   # when not ok
"""
from __future__ import annotations

import asyncio
import datetime as dt
import ipaddress
import json
import os
import stat
import sys

from .. import __version__, config, expiry
from ..deps import DEPS
from .serve import BindRefused, loopback_host, standalone_host

STATUSES = ("ok", "warn", "fail", "info")
MODE_TEXT = {
    "proxy": ("proxy: a reverse proxy in front authenticates the browser and adds the X-Panescope-Secret "
              "header; loopback only"),
    "standalone": "standalone: panescope serves TLS and checks each browser's client certificate itself",
}
EXPIRY_WARN_DAYS = expiry.WARN_DAYS  # P41: doctor warns 30 days before the server certificate expires
PROBE_TIMEOUT = 10.0


def _check(id: str, title: str, status: str, detail: str, **extra) -> dict:
    assert status in STATUSES
    return {"id": id, "title": title, "status": status, "detail": detail, **extra}


def _core_checks() -> list[dict]:
    """config, auth mode, then the mode's checks: a ``fail`` means ``serve`` would refuse to start
    (or, for an expired server certificate or CRL, that no browser could get in)."""
    path, explicit = config.config_path()
    out: list[dict] = []
    config.reload()
    try:
        config.validate_all()
    except config.ConfigError as e:
        out.append(_check("config", "Config", "fail", str(e)))
        return out
    where = str(path) if path.exists() else f"{path} (not found: built-in defaults; run `panescope init`)"
    out.append(_check("config", "Config", "ok" if path.exists() else "warn", f"{where}: valid"))

    mode = config.auth_mode()
    google = config.google_enabled()
    detail = MODE_TEXT[mode] + ("; Google login on" if google else "")
    out.append(_check("auth", "Auth mode", "info", detail))
    return out + (_proxy_checks() if mode == "proxy" else _standalone_checks(google))


def _proxy_checks() -> list[dict]:
    """D8: the secret and the loopback bind (output unchanged since 0.1)."""
    out: list[dict] = []
    env_secret = bool(os.environ.get("PANESCOPE_SECRET", "").strip())
    sf = config.value("server.secret_file")
    mode = ""
    if sf and not env_secret:
        try:
            st = os.lstat(sf)
            mode = f"mode {stat.S_IMODE(st.st_mode):04o}"
        except OSError as e:
            mode = e.strerror or "unreadable"
    try:
        settings = config.load_settings()
    except config.ConfigError as e:
        out.append(_check("secret", "Secret", "fail", str(e)))
    else:
        src = "PANESCOPE_SECRET (environment)" if env_secret else f"{sf} ({mode})"
        out.append(_check("secret", "Secret", "ok", f"{src}, {len(settings.secret)} characters"))
    try:
        host = loopback_host(config.value("server.bind"))
        out.append(_check("bind", "Bind", "ok", f"{host}:{config.value('server.port')} (loopback)"))
    except BindRefused as e:
        out.append(_check("bind", "Bind", "fail", str(e)))
    files = config.proxy_cert_files()
    if files is not None:
        out.append(_proxy_crl(*files))
        ca = _client_ca(*files, refused="warn")
        if ca is not None:
            out.append(ca)
    return out


def _proxy_crl(crl, ca) -> dict:
    """``[auth] crl`` against ``[auth] client_ca``, read as the gate reads them."""
    from ..revocation import Revocation
    title = "Revocation list"
    now = _now()
    error, revoked, end = Revocation(crl, ca, now=lambda: now).state()
    until = f", next update {end:%Y-%m-%d}" if end is not None else ""
    renew = [{"text": "Write the list again on the machine that holds the CA, then copy it here (a running panel "
                      "reads the new file by itself)"}]
    if error is not None:
        return _check("crl", title, "warn", f"{crl}: {error}{until}: every client certificate is refused",
                      steps=renew)
    detail = f"{crl}: signed by the CA in {ca}, {revoked} revoked{until}"
    if _days(end - now) < EXPIRY_WARN_DAYS:
        return _check("crl", title, "warn", detail + " (then every client certificate is refused)", steps=renew)
    return _check("crl", title, "ok", detail)


def _client_ca(crl, ca, refused: str) -> dict | None:
    """The dates of the CA that signed the list, read as the gate reads them. ``None`` while it is in
    date for 30 days more, or when the files do not load (the list's line says so). ``refused``: the
    status once every client certificate is refused."""
    from ..revocation import Revocation
    title = "Client CA"
    now = _now()
    error, end = Revocation(crl, ca, now=lambda: now).ca_state()
    steps = [{"text": f"Put a CA certificate that is in date in {ca}: one renewed with the same key and name keeps "
                      "the device certificates working, a new CA needs a new list and new device certificates"}]
    if error is not None:
        return _check("client_ca", title, refused, f"{ca}: {error}: every client certificate is refused",
                      steps=steps)
    if end is not None and _days(end - now) < EXPIRY_WARN_DAYS:
        return _check("client_ca", title, "warn",
                      f"{ca}: ends {end:%Y-%m-%d} (then every client certificate is refused)", steps=steps)
    return None


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _days(delta: dt.timedelta) -> int:
    return int(delta.total_seconds() // 86400)


def _tls_load() -> dict:
    from .. import tlsctx
    f = config.tls_files()
    try:
        tlsctx.context_from_config()
    except tlsctx.TLSConfigError as e:
        return _check("tls", "TLS files", "fail", str(e), steps=[
            {"text": "Issue the server certificate from the instance CA", "cmd": "panescope cert server"}])
    return _check("tls", "TLS files", "ok",
                  f"cert {f.cert}, key {f.key}, client CA {f.client_ca}, CRL {f.crl}: load")


def _tls_key() -> dict:
    key = config.tls_files().key
    try:
        st = os.lstat(key)
    except OSError as e:
        return _check("tls_key", "TLS key", "fail", f"{key}: {e.strerror}")
    m = stat.S_IMODE(st.st_mode)
    bad = []
    if not stat.S_ISREG(st.st_mode):
        bad.append("not a regular file")
    if st.st_uid != os.getuid():
        bad.append("not owned by this user")
    if m & 0o077:
        bad.append(f"mode {m:04o} (want 0600 or 0400)")
    if bad:
        return _check("tls_key", "TLS key", "warn", f"{key}: " + ", ".join(bad),
                      steps=[{"text": "Make it private", "cmd": f"chmod 600 {key}"}])
    return _check("tls_key", "TLS key", "ok", f"{key}: yours, mode {m:04o}")


def _server_cert() -> dict:
    from cryptography import x509
    path = config.tls_files().cert
    try:
        c = x509.load_pem_x509_certificate(path.read_bytes())
    except (OSError, ValueError) as e:
        return _check("server_cert", "Server certificate", "fail",
                      f"{path}: {getattr(e, 'strerror', None) or e}")
    end = c.not_valid_after_utc
    left = _days(end - _now())
    when = f"expires {end:%Y-%m-%d} UTC"
    renew = [{"text": "Issue a new one (or renew yours and restart)", "cmd": "panescope cert server"}]
    if end <= _now():
        return _check("server_cert", "Server certificate", "fail", f"{path}: expired {end:%Y-%m-%d} UTC",
                      steps=renew)
    if left < EXPIRY_WARN_DAYS:
        return _check("server_cert", "Server certificate", "warn", f"{path}: {when}, in {left} days",
                      steps=renew)
    return _check("server_cert", "Server certificate", "ok", f"{path}: {when} ({left} days)")


def _crl_age() -> dict:
    from cryptography import x509
    path = config.tls_files().crl
    try:
        crl = x509.load_pem_x509_crl(path.read_bytes())
    except (OSError, ValueError) as e:
        return _check("crl", "CRL", "fail", f"{path}: {getattr(e, 'strerror', None) or e}",
                      steps=[{"text": "Write it again", "cmd": "panescope cert crl"}])
    now = _now()
    age = _days(now - crl.last_update_utc)
    nxt = crl.next_update_utc
    detail = f"{path}: {len(list(crl))} revoked, written {age} days ago"
    if nxt is None:
        return _check("crl", "CRL", "ok", detail)
    detail += f", next update {nxt:%Y-%m-%d}"
    if nxt <= now:
        return _check("crl", "CRL", "fail", detail + " (expired: every certificate is refused)",
                      steps=[{"text": "Write it again", "cmd": "panescope cert crl"}])
    if _days(nxt - now) < EXPIRY_WARN_DAYS:
        return _check("crl", "CRL", "warn", detail,
                      steps=[{"text": "Write it again", "cmd": "panescope cert crl"}])
    return _check("crl", "CRL", "ok", detail)


def _devices() -> dict:
    """P58: the device certificates of the instance CA's index; each one ending within 30 days is
    a step (its renewal), the same list as the panel's banner."""
    from . import cert
    now = _now()
    rows, err = expiry.device_rows()
    warn = expiry.devices(now)
    title = "Device certificates"
    if err:
        return _check("devices", title, "warn", warn[0]["text"],
                      steps=[{"text": w["text"], "cmd": w["cmd"]} for w in warn])
    if not rows:
        return _check("devices", title, "info", "none issued yet (panescope cert new <device>)")
    nxt = min(rows, key=lambda r: r["end"])
    detail = (f"{len(rows)} unrevoked in {cert.ca_dir() / 'index.json'}; first to end: "
              f"{nxt['name']}, {expiry.when(nxt['end'], now)}")
    if warn:
        ids = {w["id"] for w in warn}
        names = ", ".join(r["name"] for r in rows if f"device:{r['serial']}" in ids)
        return _check("devices", title, "warn", f"{len(warn)} ending within {EXPIRY_WARN_DAYS} days ({names}); "
                      + detail, steps=[{"text": w["text"], "cmd": w["cmd"]} for w in warn])
    return _check("devices", title, "ok", detail)


def _origin() -> dict:
    origin = config.value("server.origin") or ""
    if origin.startswith("https://"):
        return _check("origin", "Origin", "ok", origin)
    if not origin:
        return _check("origin", "Origin", "fail", "not set: set [server] origin to the https URL you open")
    return _check("origin", "Origin", "warn",
                  f"{origin}: standalone serves https, so the browser's Origin is "
                  "https://…; set [server] origin to the https URL you open")


def _google() -> dict:
    if not config.value("auth.google_client_id"):
        return _check("google", "Google login", "info", "off: device certificates only "
                      "([auth] google_client_id turns it on)")
    bad: list[str] = []
    sf = config.value("auth.google_secret_file")
    try:
        config.google_secret()  # 0600/0400, ours, not empty
    except config.ConfigError as e:
        bad.append(str(e))
    emails = config.value("auth.google_emails") or []
    if not emails:
        bad.append("auth.google_emails is empty (nobody could sign in)")
    origin = config.value("server.origin") or ""
    if not origin.startswith("https://"):
        bad.append(f"[server] origin {origin or '(not set)'} is not https://")
    if bad:
        return _check("google", "Google login", "fail", "; ".join(bad))
    return _check("google", "Google login", "ok",
                  f"client id set, secret {sf} (0600), {len(emails)} allowed email(s), "
                  f"redirect {origin.rstrip('/')}/auth/callback")


def _is_loopback_host(host: str) -> bool:
    if host.rstrip(".").lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _url_host(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def _address(bind_host: str) -> dict | None:
    """P58: ``[server] bind``, the origin's host and the server certificate's names. ``None`` when
    the origin is not an ``https://`` URL (``_origin`` reports that) or the certificate cannot be
    read (``server_cert`` reports that).

    fail: a non-loopback bind with a loopback origin (a browser elsewhere sends another Origin
    and every change is refused); an origin host the certificate does not name (the browser
    refuses the certificate). warn: a loopback bind with a non-loopback origin (only this machine
    reaches it), and a bind on one IP with an origin on another IP."""
    from urllib.parse import urlsplit
    origin = config.value("server.origin") or ""
    if not origin.startswith("https://"):
        return None
    try:
        host = urlsplit(origin).hostname or ""
    except ValueError:
        host = ""
    if not host:
        return _check("address", "Address", "fail", f"[server] origin {origin}: no host")
    path = config.tls_files().cert
    try:
        names = expiry.cert_names(path)
    except (OSError, ValueError):
        return None
    bind_ip = ipaddress.ip_address(bind_host)
    wildcard = bind_ip.is_unspecified
    fails: list[str] = []
    warns: list[str] = []
    if not bind_ip.is_loopback and _is_loopback_host(host):
        fails.append(f"bind {bind_host} is reachable from the network, but the origin names this machine only "
                     f"({host}): a browser on another machine sends another Origin and every change it "
                     "makes is refused")
    if not expiry.host_named(host, names):
        shown = ", ".join(str(g.value) for g in names) or "no names"
        fails.append(f"the server certificate {path} does not name {host} (it names {shown}): "
                     "the browser refuses it")
    if bind_ip.is_loopback and not _is_loopback_host(host):
        warns.append(f"bind {bind_host} is loopback, so only this machine reaches it, but the origin names {host}")
    try:
        origin_ip = ipaddress.ip_address(host)
    except ValueError:
        origin_ip = None
    if origin_ip is not None and not wildcard and not bind_ip.is_loopback and origin_ip != bind_ip:
        warns.append(f"bind {bind_host} and the origin's address {host} differ")
    port = config.value("server.port")
    if not fails and not warns:
        return _check("address", "Address", "ok",
                      f"bind {bind_host}, origin host {host}, named by the server certificate")
    # The three edits for another address: bind, origin, certificate.
    if not _is_loopback_host(host) or bind_ip.is_loopback:
        target = host  # the address the origin names (on a loopback bind: the name the cert lacks)
    elif not wildcard:
        target = bind_host
    else:
        target = "<host-or-ip>"
    try:
        target_ip = ipaddress.ip_address(target)
    except ValueError:
        target_ip = None
    if wildcard or (bind_ip.is_loopback and _is_loopback_host(target)):
        new_bind = bind_host
    else:
        new_bind = str(target_ip) if target_ip is not None else "0.0.0.0"
    cfg, _ = config.config_path()
    steps = [
        {"text": f"In {cfg}, [server]: bind on that address (or 0.0.0.0 for every address)",
         "cmd": f'bind = "{new_bind}"'},
        {"text": f"In {cfg}, [server]: the origin is the URL the browser opens",
         "cmd": f'origin = "https://{_url_host(target)}:{port}"'},
        {"text": "Reissue the server certificate with that name (or put one from elsewhere in [tls] cert / key), "
                 "then restart",
         "cmd": f"panescope cert server --name {target} && {expiry.RESTART}"},
    ]
    return _check("address", "Address", "fail" if fails else "warn", "; ".join(fails + warns), steps=steps)


def _ca_place() -> dict | None:
    """A CA found only in the old place: with ``$PANESCOPE_CONFIG`` set the CA folder is ``ca/``
    beside the config (``config.ca_dir``), so a CA left in ``~/.config/panescope/ca`` is not used.
    ``None`` otherwise."""
    new, old = config.ca_dir(), config.default_ca_dir()
    if new == old or os.path.lexists(new) or not os.path.lexists(old):
        return None
    return _check("ca_place", "CA folder", "warn",
                  f"no CA in {new}, the folder beside the config that PANESCOPE_CONFIG names; a CA is in {old}, "
                  "where Panescope looks only without PANESCOPE_CONFIG",
                  steps=[{"text": "Move it beside the config, then restart",
                          "cmd": f"mv {config.shell_path(old)} {config.shell_path(new)} && {expiry.RESTART}"}])


def _standalone_checks(google: bool) -> list[dict]:
    """P38 (a): what ``serve.prepare`` needs in standalone, plus expiry, file modes and the address."""
    place = _ca_place()
    files = config.tls_files()
    ca = _client_ca(files.crl, files.client_ca, refused="fail")
    out = [*([place] if place else []), _tls_load(), _tls_key(), _server_cert(), _crl_age(), *([ca] if ca else []),
           _devices(), _origin(), _google()]
    try:
        host = standalone_host(config.value("server.bind"))
    except BindRefused as e:
        out.append(_check("bind", "Bind", "fail", str(e)))
    else:
        where = ("loopback" if ipaddress.ip_address(host).is_loopback
                 else "reachable from the network; TLS and a login on every request")
        out.append(_check("bind", "Bind", "ok", f"{host}:{config.value('server.port')} ({where})"))
        addr = _address(host)
        if addr is not None:
            out.append(addr)
    return out


def _dep_check(name: str, res: dict) -> dict:
    dep = DEPS[name]
    detail = res.get("detail") or ""
    if res.get("ok"):
        bits = [str(res[k]) for k in ("version", "bin", "url", "commit") if res.get(k)]
        if res.get("names"):
            bits.append(", ".join(res["names"]))
        if res.get("note"):  # works, but not for everything it enables (LibreOffice without Calc)
            return _check(name, dep["title"], "warn", " · ".join([*bits, str(res["note"])]), enables=dep["enables"],
                          steps=dep["steps"])
        return _check(name, dep["title"], "ok", " · ".join(bits) or "available", enables=dep["enables"])
    status = "info" if res.get("enabled") is False else "warn"
    return _check(name, dep["title"], status, detail or "not available", enables=dep["enables"],
                  steps=dep["steps"])


async def _probe_all() -> dict[str, dict]:
    from ..instance import PROBES  # imports tmux.cli, which reads the (validated) config

    async def one(name: str, probe) -> tuple[str, dict]:
        try:
            return name, await asyncio.wait_for(probe(), PROBE_TIMEOUT)
        except Exception as e:  # a probe never breaks doctor
            return name, {"ok": False, "detail": f"check failed ({type(e).__name__})"}
    return dict(await asyncio.gather(*(one(n, p) for n, p in PROBES.items())))


def _tmux_servers_check() -> dict:
    """Can each tmux server's binary be checked before the panel talks to it (``tmux/servers.py``)? It needs the
    kernel's socket table (netlink sock_diag); without it no server is watched, the default one included."""
    from ..tmux import servers
    try:
        servers.listener_files()
    except servers.ListenersUnavailable as e:
        return _check("tmux_servers", "tmux servers", "warn",
                      f"the kernel's socket table (netlink sock_diag) cannot be read ({e}), so no tmux server's "
                      "version can be checked: no server is watched, the default one included (no live "
                      "sessions, previews or terminals)",
                      steps=[{"text": "Load the kernel's Unix socket diagnostics (needs sudo), then restart",
                              "cmd": "sudo modprobe unix_diag"},
                             {"text": "In a container or sandbox, allow NETLINK_SOCK_DIAG sockets"}])
    return _check("tmux_servers", "tmux servers", "ok",
                  "each server's tmux version can be checked before the panel talks to it")


def _memory_check() -> dict:
    """The memory actions (``system/memory.py``): off, on but the helper is missing, or ready; plus an
    installed helper that differs from this version's copy or that someone other than root could change
    (the file, its folder or any folder above it, up to /)."""
    from ..system import memory
    title = "Memory actions"
    try:
        res = asyncio.run(asyncio.wait_for(memory.probe(), PROBE_TIMEOUT))
    except Exception as e:  # never breaks doctor
        res = {"state": "missing", "detail": f"check failed ({type(e).__name__})"}
    problems = memory.helper_problems()
    install = [{"text": "Print the root commands that install the helper and its sudoers line",
                "cmd": memory.COMMAND},
               {"text": "Turn the action on in panescope.toml, then restart the panel",
                "cmd": "[system]\nmemory_actions = true"}]
    enables = "“Clear RAM cache” on the System page (needs root: a small helper)"
    if problems:
        return _check("memory_actions", title, "warn", f"{res['state']}: " + "; ".join(problems), enables=enables,
                      steps=[{"text": "Install this version's helper again (root commands)", "cmd": memory.COMMAND}])
    if res["state"] == "ready":
        return _check("memory_actions", title, "ok", f"ready: {memory.HELPER}, allowed by sudo; the helper and every "
                      "folder up to / are root's alone", enables=enables)
    if res["state"] == "off":
        return _check("memory_actions", title, "info", res["detail"], enables=enables, steps=install)
    return _check("memory_actions", title, "warn", f"on, but the helper is missing: {res['detail']}",
                  enables=enables, steps=install[:1])


def _slow_drives_check() -> dict | None:
    """``[storage] slow``: the drives marked as slow, and each network mount that is not marked, with the line
    that marks it. From the config and the mount table alone: nothing here touches a drive. ``None`` when there
    is neither."""
    from ..routers.storage import StorageConfigError, slow_mounts
    from ..storage import mounts
    title = "Slow drives"
    try:
        slow = slow_mounts()
    except StorageConfigError as e:
        return _check("slow_drives", title, "fail", f"{e}: the panel refuses to start")
    text = mounts.read_mountinfo()
    marked = mounts.slow_test(slow, text)
    unmarked = [m for m in mounts.network_mounts(text) if marked(m) is None]
    if not slow and not unmarked:
        return None
    points = {e.mountpoint for e in mounts.parse_mountinfo(text)}
    bits = []
    if slow:
        bits.append("marked as slow: " + ", ".join(f"{m} ({'mounted' if m in points else 'not mounted now'})"
                                                    for m in slow))
    if not unmarked:
        return _check("slow_drives", title, "ok", "; ".join(bits))
    bits.append("network mounts not marked as slow: " + ", ".join(unmarked)
                + " (each is scanned in one pass, like a local disk)")
    listed = ", ".join(json.dumps(m) for m in [*slow, *unmarked])
    return _check("slow_drives", title, "info", "; ".join(bits),
                  steps=[{"text": "A drive that may stop answering (its server goes away, a slow link) is better "
                                  "marked: add it in panescope.toml (keep only the ones you mean), then restart "
                                  "the panel",
                          "cmd": f"[storage]\nslow = [{listed}]"}])


def _member_check() -> dict | None:
    """The stored join (``member/state.py``, what makes this machine a member) and ``[member] hub`` (an
    optional pin): which hub, whether the pin lets it link, the groups refused, what the running link
    client last saw. ``None`` when neither is there."""
    from ..hub.store import StoreError
    from ..member import store_from_config
    from ..member.client import pin_mismatch
    title = "Member of a hub"
    hub = config.value("member.hub")
    store = store_from_config()
    try:
        joined = store.load()
    except (OSError, StoreError) as e:
        return _check("member", title, "warn", f"the stored join cannot be read ({e}): no link runs",
                      steps=[{"text": "Leave and join again with a new invite", "cmd": "panescope leave"}])
    if joined is None:
        try:
            store.stamp()                    # a key left without a join, in a form that cannot be used
        except (OSError, StoreError) as e:
            return _check("member", title, "warn", f"no join is stored, but the member's folder holds a file that "
                          f"cannot be used ({e}); the panel ignores it", steps=[
                              {"text": f"Remove that file from {store.root} (the panel never writes it in that form)"}])
    if hub is None and joined is None:
        return None
    if joined is None:
        return _check("member", title, "warn", f"[member] hub is {hub}, but this machine has not joined a hub: "
                      "no link runs (the setting only pins which hub a join may be for)",
                      steps=[{"text": "On that hub, make an invite", "cmd": "panescope hub invite NAME"},
                             {"text": "Then run here the line it prints", "cmd": "panescope join psi1.…"}])
    why = pin_mismatch(hub, joined.hub)
    if why is not None:
        return _check("member", title, "warn", f"{why} (joined as {joined.name})",
                      steps=[{"text": "Remove [member] hub from panescope.toml (it is optional) or set it to the "
                                      "joined hub, then restart the panel", "cmd": f'[member]\nhub = "{joined.hub}"'},
                             {"text": "Or leave that hub", "cmd": "panescope leave"}])
    refuse = config.value("member.refuse")
    bits = [f"{joined.hub} as {joined.name}" + (" (pinned by [member] hub)" if hub else ""),
            "TLS verified against the hub's own CA" if joined.ca else "TLS verified by the system's trust",
            "refuses " + ", ".join(refuse) if refuse else "refuses no group"]
    try:
        st = store.status()
    except (OSError, StoreError) as e:
        bits.append(f"what the panel's link saw cannot be read ({e})")
        return _check("member", title, "warn", "; ".join(bits),
                      steps=[{"text": f"Remove status.json from {store.root}: the panel writes it again as a file"}])
    if st and isinstance(st.get("at"), int):
        when = dt.datetime.fromtimestamp(st["at"]).astimezone().strftime("%Y-%m-%d %H:%M")
        bits.append(f"the panel's link was last {st.get('state')} ({when}"
                    + (f": {st['detail']})" if st.get("detail") else ")"))
    if st and st.get("state") == "offline":
        return _check("member", title, "warn", "; ".join(bits),
                      steps=[{"text": "The hub may be down or have removed this machine; the panel keeps trying, "
                                      "waiting longer each time (at most 5 minutes)"}])
    if st and st.get("state") == "pinned":
        return _check("member", title, "warn", "; ".join(bits),
                      steps=[{"text": "The running panel read another [member] hub when it started: restart it"}])
    if st and st.get("state") == "removed":
        return _check("member", title, "warn", "; ".join(bits),
                      steps=[{"text": "The hub removed this machine: no link runs. Leave, then join again with a "
                                      "new invite if it should come back", "cmd": "panescope leave"}])
    return _check("member", title, "ok", "; ".join(bits))


def _service_checks() -> list[dict]:
    from .service import doctor_checks  # same code as `panescope service status`
    return doctor_checks()


def collect() -> dict:
    checks = _core_checks()
    if all(c["id"] != "config" or c["status"] != "fail" for c in checks):
        features = asyncio.run(_probe_all())
        for n in DEPS:
            if n in features:
                checks.append(_dep_check(n, features[n]))
                if n == "tmux" and features[n].get("ok"):
                    checks.append(_tmux_servers_check())
        checks.append(_memory_check())
        slow = _slow_drives_check()
        if slow is not None:
            checks.append(slow)
        member = _member_check()
        if member is not None:
            checks.append(member)
    checks += _service_checks()
    path, _ = config.config_path()
    return {"version": __version__, "config": str(path),
            "ok": not any(c["status"] == "fail" for c in checks), "checks": checks}


_MARK = {"ok": "ok  ", "warn": "WARN", "fail": "FAIL", "info": "info"}


def render(report: dict) -> str:
    lines = [f"panescope {report['version']} · config {report['config']}", ""]
    for c in report["checks"]:
        lines.append(f"[{_MARK[c['status']]}] {c['title']}: {c['detail']}")
        if c["status"] in ("warn", "fail", "info") and c.get("enables"):
            lines.append(f"       enables {c['enables']}")
        for s in c.get("steps", []) if c["status"] != "ok" else []:
            lines.append(f"       - {s['text']}")
            if s.get("cmd"):
                lines += [f"           {ln}" for ln in s["cmd"].splitlines()]
            if s.get("href"):
                lines.append(f"           {s['href']}")
    lines.append("")
    lines.append("The panel can start." if report["ok"] else "The panel cannot start: fix the FAIL lines above.")
    return "\n".join(lines)


def run(as_json: bool = False) -> int:
    report = collect()
    print(json.dumps(report, indent=2, ensure_ascii=False) if as_json else render(report))
    return 0 if report["ok"] else 1
