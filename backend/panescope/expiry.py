"""Certificate expiry warnings (P58), standalone mode only.

``warnings(now)`` reads, and only reads, the server certificate (``[tls] cert``), the instance
CA's CRL and the instance CA's ``index.json``. It returns a list of ``{id, text, cmd}`` for each
that ends within ``WARN_DAYS`` (an already expired one included):

* ``server_cert``: the server certificate; browsers refuse the panel once it ends.
* ``crl``: the CRL's next update; once past it, every device certificate is refused (P40).
* ``device:<SERIAL>``: an unrevoked device certificate, unless a later unrevoked certificate of
  the same name exists (it was renewed). An expired one stays listed until it is renewed or
  revoked, so the warning goes away by an action, not by time.
* ``server_cert`` / ``crl`` / ``devices`` with an "unreadable" text when a file cannot be read.

It never raises and touches neither the gate nor the TLS context. ``/api/instance``, ``serve`` (at
start) and ``doctor`` use it; proxy mode gets ``[]`` from ``for_mode``.
"""
from __future__ import annotations

import datetime as dt
import ipaddress
import json
from pathlib import Path

from . import config

WARN_DAYS = 30  # P41/P58: announce 30 days before the end
RESTART = "systemctl --user restart panescope"


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def within(end: dt.datetime, now: dt.datetime) -> bool:
    """Ends within ``WARN_DAYS`` (or has ended): 29 days and 23 hours left warns, 30 days does not."""
    return end - now < dt.timedelta(days=WARN_DAYS)


def when(end: dt.datetime, now: dt.datetime, verbs: tuple[str, str] = ("ends", "ended")) -> str:
    """"ends 2026-12-01 (in 18 days)", "ends 2026-12-01 (within a day)", "ended 2026-11-01"."""
    if end <= now:
        return f"{verbs[1]} {end:%Y-%m-%d}"
    left = int((end - now).total_seconds() // 86400)
    rest = "within a day" if left == 0 else f"in {left} day{'s' if left > 1 else ''}"
    return f"{verbs[0]} {end:%Y-%m-%d} ({rest})"


def _w(id: str, text: str, cmd: str | None) -> dict:
    return {"id": id, "text": text, "cmd": cmd}


def _err(e: Exception) -> str:
    return getattr(e, "strerror", None) or str(e) or type(e).__name__


def _server_renew_cmd(c) -> str:
    """``panescope cert server`` with the ``--name``s the current certificate carries beyond the
    defaults, so renewing keeps the addresses it names; then the restart (the TLS context is
    loaded at start)."""
    from cryptography import x509

    from .cli import cert
    try:
        have = c.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        default = {str(g.value).lower() for g in cert.server_names()}
        extra = [str(g.value) for g in have if isinstance(g, (x509.DNSName, x509.IPAddress))
                 and str(g.value).lower() not in default]
    except Exception:  # noqa: BLE001  (no SAN, odd hostname): renew with the defaults
        extra = []
    names = "".join(f" --name {n}" for n in extra)
    return f"panescope cert server{names} && {RESTART}"


def server_cert(now: dt.datetime) -> list[dict]:
    from cryptography import x509

    from .cli import cert
    path = config.tls_files().cert
    try:
        c = x509.load_pem_x509_certificate(path.read_bytes())
    except (OSError, ValueError) as e:
        return [_w("server_cert", f"Server certificate {path} is unreadable ({_err(e)}).", "panescope doctor")]
    end = c.not_valid_after_utc
    if not within(end, now):
        return []
    ours = path == cert.ca_dir() / cert.SERVER_DIR / "cert.pem"
    tail = "browsers refuse the panel." if end <= now else "after that browsers refuse the panel."
    if ours:
        return [_w("server_cert", f"Server certificate {when(end, now)}: {tail}", _server_renew_cmd(c))]
    return [_w("server_cert", f"Server certificate {path} {when(end, now)}: {tail} "
               "Renew it where it came from, then restart.", RESTART)]


def crl(now: dt.datetime) -> list[dict]:
    from cryptography import x509
    path = config.tls_files().crl
    try:
        c = x509.load_pem_x509_crl(path.read_bytes())
    except (OSError, ValueError) as e:
        return [_w("crl", f"CRL {path} is unreadable ({_err(e)}): every device is refused.",
                   "panescope cert crl")]
    nxt = c.next_update_utc
    if nxt is None or not within(nxt, now):
        return []
    what = "every device is refused" if nxt <= now else "after that every device is refused"
    return [_w("crl", f"CRL {when(nxt, now, ('runs out', 'ran out'))}: {what}.", "panescope cert crl")]


def _index_rows() -> list[dict] | None:
    """The instance CA's index rows; ``None`` without a CA. Raises on an unreadable index."""
    from .cli import cert
    p = cert.ca_dir() / "index.json"
    try:
        with open(p, "rb") as f:
            raw = f.read(cert.MAX_INDEX + 1)
    except FileNotFoundError:
        return None
    if len(raw) > cert.MAX_INDEX:
        raise ValueError("index.json is too large")
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get("certs"), list):
        raise ValueError("index.json is malformed")
    return data["certs"]


def device_rows() -> tuple[list[dict], str | None]:
    """(unrevoked device rows with a parsed ``end``, error text). Rows the index cannot parse
    are an error, never skipped silently."""
    try:
        rows = _index_rows()
    except (OSError, ValueError) as e:
        return [], _err(e)
    out: list[dict] = []
    try:
        for r in rows or []:
            if r.get("kind", "device") != "device" or r.get("revoked_at"):
                continue
            end = dt.datetime.fromisoformat(r["not_after"])
            if end.tzinfo is None:
                end = end.replace(tzinfo=dt.timezone.utc)
            out.append({"serial": str(r["serial"]), "name": str(r["name"]), "end": end})
    except (AttributeError, KeyError, TypeError, ValueError) as e:
        return [], f"a row of index.json is malformed ({type(e).__name__})"
    return out, None


def devices(now: dt.datetime) -> list[dict]:
    from .cli import cert
    rows, err = device_rows()
    if err:
        return [_w("devices", f"The device list {cert.ca_dir() / 'index.json'} is unreadable ({err}): "
                              "device certificate expiry is not checked.", "panescope cert list")]
    current: dict[str, int] = {}  # per name, the row that ends last (on a tie, the later-issued one)
    for i, r in enumerate(rows):
        j = current.get(r["name"])
        if j is None or r["end"] >= rows[j]["end"]:
            current[r["name"]] = i
    out = []
    for i, r in sorted(enumerate(rows), key=lambda t: (t[1]["end"], t[1]["name"])):
        if current[r["name"]] != i or not within(r["end"], now):
            continue  # renewed (a later certificate of that name), or not yet near its end
        name, serial = r["name"], r["serial"]
        d = config.shell_path(cert.ca_dir() / "devices" / name)  # the real CA folder, as a shell word
        tail = "it is refused." if r["end"] <= now else "after that it is refused."
        out.append(_w(f"device:{serial}",
                      f"Device certificate {name} {when(r['end'], now)}: {tail} Issue a new one and install its "
                      f".p12 on that device; if the device is gone, `panescope cert revoke {serial}` instead.",
                      f"mv {d} {d}.{serial} && panescope cert new {name}"))
    return out


def warnings(now: dt.datetime | None = None) -> list[dict]:
    """Server certificate, CRL, devices (in that order). Standalone files only; never raises."""
    now = now or _now()
    out: list[dict] = []
    for part in (server_cert, crl, devices):
        try:
            out += part(now)
        except Exception as e:  # noqa: BLE001  an announcement never breaks the page or the start
            out.append(_w(part.__name__, f"Expiry check of {part.__name__} failed ({type(e).__name__}).",
                          "panescope doctor"))
    return out


def for_mode(now: dt.datetime | None = None) -> list[dict]:
    """``warnings`` in standalone; ``[]`` in proxy (the proxy in front owns TLS and login)."""
    return warnings(now) if config.auth_mode() == "standalone" else []


def host_named(host: str, names: list) -> bool:
    """Whether a certificate's SANs (``x509.GeneralName``s) name ``host`` (a DNS name or an IP
    literal). DNS compares case-insensitively; ``*.example.org`` matches exactly one label."""
    from cryptography import x509
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        return any(isinstance(g, x509.IPAddress) and g.value == ip for g in names)
    h = host.rstrip(".").lower()
    for g in names:
        if not isinstance(g, x509.DNSName):
            continue
        n = g.value.rstrip(".").lower()
        if n == h:
            return True
        if n.startswith("*.") and "." in h and h.split(".", 1)[1] == n[2:] and h.split(".", 1)[0]:
            return True
    return False


def cert_names(path: Path) -> list:
    """The SANs of the certificate at ``path`` (``[]`` without the extension). Raises on read errors."""
    from cryptography import x509
    c = x509.load_pem_x509_certificate(Path(path).read_bytes())
    try:
        return list(c.extensions.get_extension_for_class(x509.SubjectAlternativeName).value)
    except x509.ExtensionNotFound:
        return []
