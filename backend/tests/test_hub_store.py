"""The hub's state on disk: machine names, the invite string, invites, the machine list."""
import json
import os
import stat
import threading

import pytest

from panescope.hub import handshake as hs
from panescope.hub import invite as inv
from panescope.hub import store as st


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path, clock):
    return st.HubStore(tmp_path / "hub", now=clock)


def key() -> bytes:
    return hs.public_raw(hs.generate())


# --- names ---------------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["labbox", "node7", "gpu2", "x", "a-b-c", "a" * 40, "0box"])
def test_good_names(name):
    assert st.check_name(name) == name


@pytest.mark.parametrize("name", ["", "-x", "Prdt", "a_b", "a.b", "a b", "a/b", "a" * 41, "é", "a\n", " a",
                                  "a\x00", "../x", None, 5])
def test_bad_names(name):
    with pytest.raises(st.NameRefused):
        st.check_name(name)


@pytest.mark.parametrize("name", sorted(st.RESERVED))
def test_reserved_names(name):
    with pytest.raises(st.NameRefused, match="reserved"):
        st.check_name(name)


def test_route_words_are_reserved():
    assert {"api", "ws", "code", "auth", "hub", "m", "assets"} <= st.RESERVED


def test_the_hubs_own_name_is_reserved():
    with pytest.raises(st.NameRefused, match="the hub"):
        st.check_name("hubhost", hub_name="hubhost")
    with pytest.raises(st.NameRefused, match="the hub"):
        st.check_name("hubhost", hub_name="Hubhost")


# --- the invite string ---------------------------------------------------------------------

FP = hs.fingerprint(b"k" * 32)


def test_invite_round_trip():
    i = inv.Invite("https://hub.example.org", "c" * 43, FP)
    s = inv.encode(i)
    assert s.isascii() and " " not in s and "\n" not in s
    assert inv.parse(s) == i
    assert inv.parse("  " + s + "\n") == i                  # pasted with blanks


def test_invite_with_a_ca_pin():
    i = inv.Invite("https://10.0.0.5:8443", "c" * 43, FP, ca=hs.fingerprint(b"c" * 32))
    assert inv.parse(inv.encode(i)) == i


def _raw(obj) -> str:
    import base64
    return inv.PREFIX + base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()


GOOD = {"hub": "https://hub.example.org", "code": "c" * 43, "key": FP}


@pytest.mark.parametrize("bad", [
    "", "x", inv.PREFIX, inv.PREFIX + "!!!", inv.PREFIX + "e30",       # {} only
    "psX1." + inv.encode(inv.Invite(**GOOD))[len(inv.PREFIX):],         # another prefix
    _raw([1]), _raw({**GOOD, "extra": 1}), _raw({k: v for k, v in GOOD.items() if k != "code"}),
    _raw({**GOOD, "hub": "http://hub.example.org"}),                    # TLS always
    _raw({**GOOD, "hub": "https://hub.example.org/path"}),
    _raw({**GOOD, "hub": "https://user@hub.example.org"}),
    _raw({**GOOD, "hub": "https://"}),
    _raw({**GOOD, "hub": 5}),
    _raw({**GOOD, "code": "short"}), _raw({**GOOD, "code": "c" * 43 + "!"}), _raw({**GOOD, "code": 1}),
    _raw({**GOOD, "key": "sha256:short"}), _raw({**GOOD, "key": "md5:" + FP[7:]}),
    _raw({**GOOD, "ca": "nope"}),
    inv.encode(inv.Invite(**GOOD)) + "x" * 5000,                         # too long
])
def test_invite_refused(bad):
    with pytest.raises(ValueError):
        inv.parse(bad)


def test_invite_parse_is_strict_json():
    import base64
    body = b'{"hub":"https://h.example","hub":"https://evil.example","code":"' + b"c" * 43 + b'","key":"' + FP.encode() + b'"}'
    with pytest.raises(ValueError):
        inv.parse(inv.PREFIX + base64.urlsafe_b64encode(body).rstrip(b"=").decode())


# --- the hub key ---------------------------------------------------------------------------

def test_key_is_made_once_with_mode_0600(store):
    k1 = store.key()
    k2 = st.HubStore(store.root).key()
    assert hs.public_raw(k1) == hs.public_raw(k2)
    p = store.root / st.KEY
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert stat.S_IMODE(store.root.stat().st_mode) == 0o700


def test_the_key_file_appears_whole_and_is_never_replaced(store):
    dfd = st.open_dir(store.root, create=True)
    try:
        assert st.create_file(dfd, st.KEY, b"first") is True
        assert st.create_file(dfd, st.KEY, b"second") is False         # the other process's key stays
    finally:
        os.close(dfd)
    assert (store.root / st.KEY).read_bytes() == b"first"
    assert stat.S_IMODE((store.root / st.KEY).stat().st_mode) == 0o600
    assert sorted(os.listdir(store.root)) == [st.KEY]                   # no temp file left behind


def test_two_processes_making_the_key_agree(tmp_path):
    keys, root = [], tmp_path / "hub"

    def make():
        keys.append(hs.public_raw(st.HubStore(root).key()))
    threads = [threading.Thread(target=make) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(keys)) == 1 and sorted(os.listdir(root)) == [st.KEY]


def test_a_folder_others_can_read_is_refused(store):
    store.key()
    os.chmod(store.root, 0o755)
    with pytest.raises(st.StoreError, match="0700"):
        st.HubStore(store.root).key()


# --- invites -------------------------------------------------------------------------------

def test_invite_join_and_one_use(store, clock):
    assert not store.invites_open()
    code = store.invite("labbox")
    assert store.invites_open()
    k = key()
    m = store.join(code, k, "0.2.0")
    assert (m.name, m.key, m.version, m.added) == ("labbox", k, "0.2.0", int(clock.t))
    assert not store.invites_open()
    with pytest.raises(st.InviteRefused):
        store.join(code, key(), "0.2.0")                   # used
    assert [x.name for x in store.machines()] == ["labbox"]


def test_the_code_is_long_and_random(store):
    a, b = store.invite("one"), store.invite("two")
    assert a != b and len(a) >= 43


def test_the_code_is_not_kept_in_clear(store):
    code = store.invite("labbox")
    assert code not in (store.root / st.INVITES).read_text()


def test_an_invite_expires_after_15_minutes(store, clock):
    code = store.invite("labbox")
    clock.t += st.INVITE_TTL - 1
    assert store.invites_open()
    clock.t += 2
    assert not store.invites_open()
    with pytest.raises(st.InviteRefused):
        store.join(code, key(), "0.2.0")
    assert store.machines() == []


@pytest.mark.parametrize("wrong", ["", "x", "c" * 43, None, 7, "c" * 5000])
def test_a_wrong_code_is_refused_and_leaves_the_invite(store, wrong):
    code = store.invite("labbox")
    with pytest.raises(st.InviteRefused):
        store.join(wrong, key(), "0.2.0")
    assert store.join(code, key(), "0.2.0").name == "labbox"     # no lockout: the right code still works


def test_many_wrong_codes_lock_nothing_out(store):
    code = store.invite("labbox")
    for i in range(200):
        with pytest.raises(st.InviteRefused):
            store.join(f"{i:043d}", key(), "0.2.0")
    assert store.join(code, key(), "0.2.0").name == "labbox"


def test_a_new_invite_for_the_same_name_replaces_the_old(store):
    old = store.invite("labbox")
    new = store.invite("labbox")
    with pytest.raises(st.InviteRefused):
        store.join(old, key(), "0.2.0")
    assert store.join(new, key(), "0.2.0").name == "labbox"


def test_no_invite_for_a_machine_that_exists(store):
    store.join(store.invite("labbox"), key(), "0.2.0")
    with pytest.raises(st.NameRefused, match="already"):
        store.invite("labbox")


def test_no_invite_for_a_bad_or_reserved_name(store):
    for name in ("API", "api", "hub", "a b", "hubhost"):
        with pytest.raises(st.NameRefused):
            store.invite(name, hub_name="hubhost")


def test_a_key_joins_once(store):
    k = key()
    store.join(store.invite("one"), k, "0.2.0")
    code = store.invite("two")
    with pytest.raises(st.Conflict):
        store.join(code, k, "0.2.0")
    with pytest.raises(st.InviteRefused):                      # the code was spent on the attempt
        store.join(code, key(), "0.2.0")


def test_an_invite_is_spent_by_a_join_that_ends_in_a_name_conflict(store):
    code = store.invite("labbox")
    dfd = st.open_dir(store.root, create=False)                         # the name taken meanwhile
    try:
        store._save_machines(dfd, [st.Machine("labbox", key(), 1)])
    finally:
        os.close(dfd)
    with pytest.raises(st.Conflict, match="already a machine"):
        store.join(code, key(), "0.2.0")
    assert store.invites() == []
    with pytest.raises(st.InviteRefused):                               # spent on the attempt
        store.join(code, key(), "0.2.0")


def test_an_invite_is_spent_by_a_join_that_finds_the_list_full(store, monkeypatch):
    monkeypatch.setattr(st, "MAX_MACHINES", 1)
    store.join(store.invite("one"), key(), "0.2.0")
    code = store.invite("two")
    with pytest.raises(st.Conflict, match="machines already"):
        store.join(code, key(), "0.2.0")
    with pytest.raises(st.InviteRefused):
        store.join(code, key(), "0.2.0")


def test_join_refuses_a_bad_key_or_version(store):
    code = store.invite("labbox")
    with pytest.raises(ValueError):
        store.join(code, b"short", "0.2.0")
    with pytest.raises(ValueError):
        store.join(code, key(), "0.2.0 ; rm")
    assert store.join(code, key(), "0.2.0").name == "labbox"     # a malformed request spends nothing


def test_open_invites_are_capped(store):
    for i in range(st.MAX_INVITES):
        store.invite(f"m{i}")
    with pytest.raises(st.StoreError, match="open invites"):
        store.invite("onemore")


def test_concurrent_joins_with_one_code_admit_one(tmp_path, clock):
    s = st.HubStore(tmp_path / "hub", now=clock)
    code = s.invite("labbox")
    results = []

    def go():
        try:
            results.append(st.HubStore(s.root, now=clock).join(code, key(), "0.2.0").name)
        except st.InviteRefused:
            results.append("refused")
    threads = [threading.Thread(target=go) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == ["labbox"] + ["refused"] * 7
    assert [m.name for m in s.machines()] == ["labbox"]


# --- the machine list ----------------------------------------------------------------------

def test_by_key_and_removal(store):
    k = key()
    store.join(store.invite("labbox"), k, "0.2.0")
    assert store.by_key(k).name == "labbox"
    assert store.by_key(key()) is None
    assert store.remove("labbox") is True
    assert store.by_key(k) is None                             # the old key is refused at once
    assert store.remove("labbox") is False
    assert store.machines() == []


def test_removal_seen_by_another_store_object(store):
    """The CLI and the server are two processes: each reads the file again when it changed."""
    k = key()
    store.join(store.invite("labbox"), k, "0.2.0")
    server = st.HubStore(store.root)
    assert server.by_key(k).name == "labbox"
    st.HubStore(store.root).remove("labbox")
    assert server.by_key(k) is None


def test_removal_also_drops_an_open_invite(store):
    code = store.invite("labbox")
    store.remove("labbox")
    with pytest.raises(st.InviteRefused):
        store.join(code, key(), "0.2.0")


def test_seen_updates_last_seen_and_version(store, clock):
    k = key()
    store.join(store.invite("labbox"), k, "0.2.0")
    clock.t += 50
    store.seen("labbox", k, "0.2.1")
    m, = store.machines()
    assert (m.last_seen, m.version) == (int(clock.t), "0.2.1")
    store.seen("labbox", key(), "9.9.9")                          # another key: not this machine
    store.seen("gone", k, "9.9.9")
    m, = store.machines()
    assert m.version == "0.2.1"


def test_the_list_is_written_atomically_with_mode_0600(store, monkeypatch):
    store.join(store.invite("labbox"), key(), "0.2.0")
    p = store.root / st.MACHINES
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    before = p.read_bytes()

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(st.os, "replace", boom)
    with pytest.raises(OSError):
        store.remove("labbox")
    assert p.read_bytes() == before                            # the old list is intact
    assert sorted(x.name for x in store.root.iterdir()) == sorted([st.MACHINES, st.INVITES, st.LOCK])


@pytest.mark.parametrize("content", [
    b"not json", b"[]", b'{"v": 2, "machines": []}', b'{"v": 1}', b'{"v": 1, "machines": [{"name": "x"}]}',
    b'{"v": 1, "machines": [{"name": "API", "key": "AAAA", "added": 1, "last_seen": null, "version": null}]}',
    b"\xff\xfe", b"{" * 100000,
])
def test_a_broken_list_refuses_every_key_and_is_never_overwritten(store, content):
    k = key()
    store.join(store.invite("labbox"), k, "0.2.0")
    p = store.root / st.MACHINES
    p.write_bytes(content)
    assert store.by_key(k) is None                             # fail closed
    with pytest.raises(st.StoreError):
        store.machines()
    with pytest.raises(st.StoreError):
        store.remove("labbox")
    with pytest.raises(st.StoreError):
        store.join(store.invite("other"), key(), "0.2.0")
    assert p.read_bytes() == content


def test_two_machines_with_one_key_in_the_file_is_broken(store):
    k = hs.b64e(key())
    entry = {"key": k, "added": 1, "last_seen": None, "version": None}
    (store.root).mkdir(mode=0o700)
    (store.root / st.MACHINES).write_text(json.dumps(
        {"v": 1, "machines": [{"name": "a", **entry}, {"name": "b", **entry}]}))
    with pytest.raises(st.StoreError):
        store.machines()


def test_a_symlinked_list_is_refused(store, tmp_path):
    store.join(store.invite("labbox"), key(), "0.2.0")
    other = tmp_path / "other.json"
    other.write_bytes((store.root / st.MACHINES).read_bytes())
    (store.root / st.MACHINES).unlink()
    (store.root / st.MACHINES).symlink_to(other)
    with pytest.raises(st.StoreError):
        store.machines()


def test_no_file_means_no_machines(store):
    assert store.machines() == [] and store.by_key(key()) is None and not store.invites_open()
    assert not store.root.exists()                             # reading creates nothing
