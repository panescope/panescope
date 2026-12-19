"""``panescope join`` and ``leave``: clear messages for a wrong, used or expired invite, nothing stored
unless every check passed, the stored files, and the doctor's lines."""
import io
import json
import os
import stat

import httpx
import pytest

from panescope import config
from panescope.cli import doctor
from panescope.cli import member as cli_member
from panescope.hub import handshake as hs
from panescope.hub import invite as inv
from panescope.hub.store import StoreError
from panescope.member import join as mj
from panescope.member.state import MemberStore

HUB = "https://hub.example.org"
HUB_KEY = hs.generate()


def invite(ca=None, key=HUB_KEY):
    return inv.encode(inv.Invite(HUB, "c" * 43, hs.fingerprint(hs.public_raw(key)), ca))


def hub(status=200, answer=None, seen=None):
    def handler(request: httpx.Request):
        if seen is not None:
            seen.append(request)
        if answer is not None:
            return httpx.Response(status, json=answer)
        if status != 200:
            return httpx.Response(status, json={"detail": "invite refused" if status == 403 else "taken"})
        body = json.loads(request.content)
        return httpx.Response(200, json={"name": "labbox", "hub_key": hs.b64e(hs.public_raw(HUB_KEY)),
                                         "version": body["version"]})
    return httpx.MockTransport(handler)


@pytest.fixture
def store(tmp_path):
    return MemberStore(tmp_path / "state" / "member")


def test_a_join_stores_the_keys(store):
    seen = []
    res = mj.join(invite(), store, transport=hub(seen=seen))
    j = store.load()
    assert (j.hub, j.name, j.hub_key, j.ca) == (HUB, "labbox", hs.public_raw(HUB_KEY), None) and res.same_minor
    req, = seen
    assert str(req.url) == f"{HUB}/hub/join" and req.headers["content-type"] == "application/json"
    assert not {"origin", "cookie", "sec-fetch-site", "sec-fetch-mode", "sec-fetch-dest"} & set(req.headers)
    sent = json.loads(req.content)
    assert sent["code"] == "c" * 43 and hs.b64d(sent["key"], 32) == hs.public_raw(j.key)
    for name in ("key.pem", "hub.json"):
        assert stat.S_IMODE((store.root / name).stat().st_mode) == 0o600
    assert stat.S_IMODE(store.root.stat().st_mode) == 0o700


@pytest.mark.parametrize("status, words", [
    (404, "no open invite: it expired or was used"),
    (403, "refused the invite: it is wrong, was used already or has expired"),
    (409, "the hub refused: taken"),
    (500, "answered 500"),
])
def test_a_refused_invite_says_why_and_stores_nothing(store, status, words):
    with pytest.raises(mj.JoinError, match=words):
        mj.join(invite(), store, transport=hub(status))
    assert store.load() is None and not store.root.exists()


@pytest.mark.parametrize("answer", [
    {"name": "labbox", "hub_key": hs.b64e(hs.public_raw(hs.generate())), "version": "0.1.0"},   # another key
    {"name": "labbox", "hub_key": "short", "version": "0.1.0"},
    {"name": "../x", "hub_key": hs.b64e(hs.public_raw(HUB_KEY)), "version": "0.1.0"},
    {"name": "labbox", "hub_key": hs.b64e(hs.public_raw(HUB_KEY))},
    {"name": "labbox", "hub_key": hs.b64e(hs.public_raw(HUB_KEY)), "version": "0.1.0", "ca": "x"},
    ["labbox"],
])
def test_a_hub_answer_that_does_not_check_out_stores_nothing(store, answer):
    with pytest.raises(mj.JoinError):
        mj.join(invite(), store, transport=hub(answer=answer))
    assert store.load() is None


def test_the_hubs_key_must_match_the_invite(store):
    with pytest.raises(mj.JoinError, match="does not match the invite"):
        mj.join(invite(key=hs.generate()), store, transport=hub())


@pytest.mark.parametrize("text", ["", "hello", "psi1.", "psi1.!!!", invite()[:-3] + "%%%"])
def test_not_an_invite(store, text):
    with pytest.raises(mj.JoinError, match="not an invite"):
        mj.join(text, store, transport=hub())


def test_a_pinned_ca_is_fetched_and_checked_before_the_code_goes_out(store):
    seen = []

    def fetch(origin, pin, timeout):
        raise ValueError("the hub's TLS certificate does not come from the CA the invite names")
    with pytest.raises(mj.JoinError, match="CA the invite names"):
        mj.join(invite(ca=hs.fingerprint(b"ca")), store, transport=hub(seen=seen), fetch_ca=fetch)
    assert seen == [] and store.load() is None


def test_already_joined_must_leave_first(store):
    mj.join(invite(), store, transport=hub())
    with pytest.raises(mj.JoinError, match="already a member of https://hub.example.org"):
        mj.join(invite(), store, transport=hub())
    assert mj.leave(store)[0] is True and store.load() is None
    assert sorted(os.listdir(store.root)) == []
    assert mj.leave(store) == (False, None)


@pytest.mark.parametrize("damage", ["hub.json", "key.pem"])
def test_a_damaged_join_fails_closed(store, damage):
    mj.join(invite(), store, transport=hub())
    (store.root / damage).write_text("{" if damage == "hub.json" else "not a key")
    with pytest.raises(StoreError):
        store.load()
    assert mj.leave(store)[0] is True and store.load() is None


# --- the commands and the doctor ------------------------------------------------------------

@pytest.fixture
def cfg(tmp_path, monkeypatch):
    path = tmp_path / "panescope.toml"
    monkeypatch.setenv("PANESCOPE_CONFIG", str(path))

    def write(extra=""):
        path.write_text(f'[paths]\nstate_dir = "{tmp_path / "state"}"\n{extra}')
        config.reload()
    write()
    yield write
    config.reload()


def test_the_join_command(cfg, monkeypatch, store):
    real = mj.join
    monkeypatch.setattr(mj, "join", lambda text, s, pin: real(text, s, pin=pin, transport=hub()))
    out, err = io.StringIO(), io.StringIO()
    assert cli_member.run_join(invite(), out, err) == 0
    assert "Joined the hub https://hub.example.org as labbox" in out.getvalue()
    assert "links to it within a second or two" in out.getvalue() and "no restart" in out.getvalue()
    assert "[member]" not in out.getvalue() and err.getvalue() == ""         # nothing to paste, nothing to restart
    out, err = io.StringIO(), io.StringIO()
    assert cli_member.run_join(invite(), out, err) == 1 and "run `panescope leave` first" in err.getvalue()


def test_the_join_command_refuses_an_invite_for_another_hub_than_the_pin(cfg, monkeypatch, store):
    cfg('[member]\nhub = "https://other.example.org"\n')
    seen = []
    real = mj.join
    monkeypatch.setattr(mj, "join", lambda text, s, pin: real(text, s, pin=pin, transport=hub(seen=seen)))
    err = io.StringIO()
    assert cli_member.run_join(invite(), io.StringIO(), err) == 1
    assert "this invite is for https://hub.example.org, but [member] hub in panescope.toml is " \
        "https://other.example.org: nothing was sent and the invite still works" in err.getvalue()
    assert seen == [] and store.load() is None
    cfg(f'[member]\nhub = "{HUB}"\n')                                         # a pin that agrees
    assert cli_member.run_join(invite(), io.StringIO(), io.StringIO()) == 0 and len(seen) == 1


def test_the_join_command_with_a_used_invite(cfg, monkeypatch):
    real = mj.join
    monkeypatch.setattr(mj, "join", lambda text, s, pin: real(text, s, pin=pin, transport=hub(403)))
    err = io.StringIO()
    assert cli_member.run_join(invite(), io.StringIO(), err) == 1
    assert err.getvalue().startswith("panescope join: the hub refused the invite")


def test_the_leave_command(cfg, store):
    mj.join(invite(), store, transport=hub())
    out = io.StringIO()
    assert cli_member.run_leave(out, io.StringIO()) == 0
    assert "the keys are deleted" in out.getvalue() and "panescope hub remove labbox" in out.getvalue()
    assert "[member] hub" not in out.getvalue()
    err = io.StringIO()
    assert cli_member.run_leave(io.StringIO(), err) == 1 and "not a member" in err.getvalue()


def test_the_parser_knows_join_and_leave():
    from panescope.cli import build_parser
    assert build_parser().parse_args(["join", "psi1.x"]).invite == "psi1.x"
    assert build_parser().parse_args(["leave"]).cmd == "leave"


def test_doctor_says_nothing_without_the_role(cfg):
    assert doctor._member_check() is None


def test_doctor_lines(cfg, store):
    cfg(f'[member]\nhub = "{HUB}"\n')
    c = doctor._member_check()
    assert c["status"] == "warn" and "has not joined a hub" in c["detail"]
    mj.join(invite(), store, transport=hub())
    c = doctor._member_check()
    assert c["status"] == "ok" and "as labbox (pinned by [member] hub)" in c["detail"] \
        and "system's trust" in c["detail"]
    cfg()                                                                     # no pin: the join alone
    c = doctor._member_check()
    assert c["status"] == "ok" and "as labbox;" in c["detail"] and "pinned" not in c["detail"]
    store.write_status("pinned", "x")
    c = doctor._member_check()
    assert c["status"] == "warn" and "restart" in c["steps"][0]["text"]
    cfg(f'[member]\nhub = "{HUB}"\n')
    store.write_status("offline", "connect failed: refused")
    c = doctor._member_check()
    assert c["status"] == "warn" and "connect failed" in c["detail"]
    cfg(f'[member]\nhub = "https://other.example.org"\nrefuse = ["sessions"]\n')
    c = doctor._member_check()
    assert c["status"] == "warn" and "(joined as labbox)" in c["detail"]
    assert "[member] hub in panescope.toml is https://other.example.org, but this machine joined " \
        "https://hub.example.org: no link runs" in c["detail"] and "Remove [member] hub" in c["steps"][0]["text"]
    cfg(f'[member]\nhub = "{HUB}"\nrefuse = ["sessions", "code"]\n')
    assert "refuses code, sessions" in doctor._member_check()["detail"]


def test_leave_notes_a_pin_that_stays(cfg, store):
    cfg(f'[member]\nhub = "{HUB}"\nrefuse = ["code"]\n')
    mj.join(invite(), store, transport=hub())
    out = io.StringIO()
    assert cli_member.run_leave(out, io.StringIO()) == 0
    assert "[member] hub in panescope.toml still names https://hub.example.org" in out.getvalue()


def test_the_state_folder_is_this_users_alone(store, tmp_path):
    """A join is stored by this user only: the folder 0700 and this user's, never a symlink; one that others
    could write is refused, so nobody else can plant or replace a join."""
    mj.join(invite(), store, transport=hub())
    mj.leave(store)
    os.chmod(store.root, 0o770)
    with pytest.raises(StoreError, match="0700"):
        mj.join(invite(), store, transport=hub())
    with pytest.raises(StoreError, match="0700"):
        store.has_join()
    os.chmod(store.root, 0o700)
    os.rename(store.root, tmp_path / "real")
    os.symlink(tmp_path / "real", store.root)
    with pytest.raises(StoreError, match="symlink"):
        mj.join(invite(), store, transport=hub())
