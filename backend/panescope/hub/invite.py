"""The invite: one opaque string the hub prints and the member's join command takes.

It carries the hub's address (an ``https://`` origin), a long random one-time code and the
fingerprint of the hub's link key (``handshake.fingerprint``), and, when the hub serves its own
TLS certificate from its own CA, that CA's fingerprint (``ca``), so the member can verify TLS
without the system's trust. Its form is promised for no longer than the invite lives (15
minutes): nothing outside this module reads its insides.

``encode`` and ``parse`` are pure; ``parse`` refuses anything it would not write.
"""
from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass

PREFIX = "psi1."
MAX_LEN = 1024
_CODE = re.compile(r"[A-Za-z0-9_\-]{32,128}")
_FP = re.compile(r"sha256:[A-Za-z0-9_\-]{43}")
# an https origin: a host name or IP literal and an optional port, nothing after it
ORIGIN_RE = _ORIGIN = re.compile(r"https://(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.\-]{1,253})(:[0-9]{1,5})?")


@dataclass(frozen=True)
class Invite:
    hub: str                  # https://host[:port], no path
    code: str                 # the one-time code, base64url
    key: str                  # sha256:<base64url> of the hub's raw link key
    ca: str | None = None     # sha256:<base64url> of the hub's CA certificate (DER), when pinned


def check(i: Invite) -> Invite:
    m = _ORIGIN.fullmatch(i.hub) if isinstance(i.hub, str) else None
    if m is None:
        raise ValueError("the hub's address must be an https:// origin")
    if m.group(2) and not 1 <= int(m.group(2)[1:]) <= 65535:
        raise ValueError("bad port")
    if not isinstance(i.code, str) or not _CODE.fullmatch(i.code):
        raise ValueError("bad code")
    if not isinstance(i.key, str) or not _FP.fullmatch(i.key):
        raise ValueError("bad key fingerprint")
    if i.ca is not None and (not isinstance(i.ca, str) or not _FP.fullmatch(i.ca)):
        raise ValueError("bad CA fingerprint")
    return i


def encode(i: Invite) -> str:
    check(i)
    obj = {"hub": i.hub, "code": i.code, "key": i.key}
    if i.ca is not None:
        obj["ca"] = i.ca
    raw = json.dumps(obj, separators=(",", ":")).encode()
    return PREFIX + base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _no_duplicates(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("duplicate key")
        out[k] = v
    return out


def parse(s: str) -> Invite:
    """The invite in ``s`` (blanks around it are ignored); ``ValueError`` for anything else."""
    if not isinstance(s, str):
        raise ValueError("not an invite")
    s = s.strip()
    if len(s) > MAX_LEN or not s.startswith(PREFIX):
        raise ValueError("not an invite")
    body = s[len(PREFIX):]
    if not re.fullmatch(r"[A-Za-z0-9_\-]+", body):
        raise ValueError("not an invite")
    try:
        raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
        obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (binascii.Error, UnicodeDecodeError, ValueError, RecursionError):
        raise ValueError("not an invite") from None
    if not isinstance(obj, dict) or not {"hub", "code", "key"} <= set(obj) <= {"hub", "code", "key", "ca"}:
        raise ValueError("not an invite")
    return check(Invite(obj["hub"], obj["code"], obj["key"], obj.get("ca")))
