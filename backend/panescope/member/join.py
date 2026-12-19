"""``panescope join INVITE`` and ``panescope leave``: the logic, without printing.

The join: read the invite (``hub/invite.py``); when it pins the hub's own CA, take that CA from the
hub's TLS chain by its fingerprint (``net.fetch_ca``); make a new key; send ``{"code", "key",
"version"}`` to ``POST /hub/join`` over TLS verified against that CA or the system's trust, with no
browser header; check that the hub's key in the answer has the invite's fingerprint; store the key,
the hub's key, the CA and the name the hub gave (``state.py``). Nothing is stored unless every check
passed. A machine that is already joined must leave first: a join never replaces another (two joins
at once: one is stored, the other refused). With ``pin`` (``[member] hub``) an invite for another hub
is refused before anything is sent, and the invite stays good.

The stored join is what turns the member role on: a running panel links within about a second.
"""
from __future__ import annotations

import hmac
import json
from dataclasses import dataclass

from .. import __version__
from ..hub import handshake as hs
from ..hub import invite as inv
from ..hub.registry import same_minor
from ..hub.store import NAME_RE, StoreError
from . import net
from .state import AlreadyJoined, Joined, MemberStore

TIMEOUT = 15.0
MAX_ANSWER = 4096


class JoinError(Exception):
    """A join that did not happen; the message says why in plain words. Nothing was stored."""


@dataclass
class Result:
    joined: Joined
    hub_version: str
    same_minor: bool


def _answer(r, i: inv.Invite) -> tuple[str, bytes, str]:
    if r.status_code == 404:
        raise JoinError(f"{i.hub} has no open invite: it expired or was used (an invite lasts 15 minutes "
                        "and works once), or that address is not a hub. Ask for a new one there: "
                        "panescope hub invite NAME")
    if r.status_code == 403:
        raise JoinError("the hub refused the invite: it is wrong, was used already or has expired. Ask for "
                        "a new one there: panescope hub invite NAME")
    if r.status_code == 409:
        raise JoinError(f"the hub refused: {_detail(r)} (the invite is used up; remove the machine on the hub "
                        "and make a new invite)")
    if r.status_code != 200:
        raise JoinError(f"the hub answered {r.status_code}: {_detail(r)}")
    try:
        doc = json.loads(r.content[:MAX_ANSWER + 1]) if len(r.content) <= MAX_ANSWER else None
    except ValueError:
        doc = None
    if not isinstance(doc, dict) or set(doc) != {"name", "hub_key", "version"}:
        raise JoinError("the hub's answer is not one this version reads")
    name, version = doc["name"], doc["version"]
    if not isinstance(name, str) or not NAME_RE.fullmatch(name) or not isinstance(version, str) \
            or len(version) > 64:
        raise JoinError("the hub's answer is not one this version reads")
    try:
        hub_key = hs.b64d(doc["hub_key"], 32)
    except hs.HandshakeError:
        raise JoinError("the hub's answer is not one this version reads") from None
    if not hmac.compare_digest(hs.fingerprint(hub_key), i.key):
        raise JoinError("the hub's key does not match the invite: nothing was stored. The hub may now list "
                        f"this machine as {name!r}; remove it there (panescope hub remove {name})")
    return name, hub_key, version


def _detail(r) -> str:
    try:
        d = r.json().get("detail")
    except (ValueError, AttributeError):
        d = None
    return str(d)[:200] if d else (r.text[:200] or "no detail")


def join(text: str, store: MemberStore, *, pin: str | None = None, version: str = __version__,
         timeout: float = TIMEOUT, transport=None, fetch_ca=net.fetch_ca) -> Result:
    """``JoinError`` (or ``StoreError``) on any failure; ``pin``: ``[member] hub``; ``transport``: an
    httpx transport (tests)."""
    import httpx
    try:
        i = inv.parse(text)
    except ValueError:
        raise JoinError("that is not an invite: copy the whole line `panescope hub invite` printed") from None
    current = store.load()
    if current is not None:
        raise JoinError(f"this machine is already a member of {current.hub} (as {current.name}); "
                        "run `panescope leave` first")
    if pin is not None and pin != i.hub:
        raise JoinError(f"this invite is for {i.hub}, but [member] hub in panescope.toml is {pin}: nothing "
                        f"was sent and the invite still works. Remove [member] hub (it is optional) or set it "
                        f"to {i.hub}, then run the join again")
    ca = None
    if i.ca is not None:
        try:
            ca = fetch_ca(i.hub, i.ca, timeout)
        except (OSError, ValueError) as e:
            raise JoinError(f"cannot verify {i.hub}: {e}") from None
    key = hs.generate()
    body = json.dumps({"code": i.code, "key": hs.b64e(hs.public_raw(key)), "version": version})
    try:
        with httpx.Client(verify=net.client_context(ca), timeout=timeout, follow_redirects=False,
                          transport=transport, headers={"user-agent": f"panescope/{version}"}) as c:
            r = c.post(f"{i.hub}/hub/join", content=body, headers={"content-type": "application/json"})
    except httpx.ConnectError as e:
        raise JoinError(f"cannot reach {i.hub} with verified TLS: {e}") from None
    except httpx.HTTPError as e:
        raise JoinError(f"the join request to {i.hub} failed: {type(e).__name__}: {e}") from None
    name, hub_key, hub_version = _answer(r, i)
    try:
        joined = store.save(key, i.hub, name, hub_key, ca)
    except AlreadyJoined:
        raise JoinError(f"another join finished first on this machine; this one was not stored. The hub "
                        f"{i.hub} may now list this machine as {name!r}: remove it there "
                        f"(panescope hub remove {name})") from None
    except (OSError, StoreError) as e:
        raise JoinError(f"joined, but the keys cannot be stored ({e}): remove {name!r} on the hub "
                        f"(panescope hub remove {name}) and join again") from None
    return Result(joined, hub_version, same_minor(version, hub_version))


def leave(store: MemberStore) -> tuple[bool, Joined | None]:
    """Delete the stored join and keys: (whether there was a join, the join when it could be read)."""
    try:
        current = store.load()
    except StoreError:
        current = None
    return store.clear(), current
