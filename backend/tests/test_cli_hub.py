"""``panescope hub invite | list | remove``."""
import io

import pytest

from panescope import config
from panescope.cli import build_parser
from panescope.cli import hub as hub_cli
from panescope.hub import handshake as hs
from panescope.hub import invite as inv
from panescope.hub import server
from tests.conftest import ORIGIN


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    p = tmp_path / "panescope.toml"
    p.write_text(f'[hub]\nenabled = true\n[paths]\nstate_dir = "{tmp_path / "state"}"\n[instance]\nname = "thehub"\n')
    monkeypatch.setenv("PANESCOPE_CONFIG", str(p))
    config.reload()
    yield p
    config.reload()


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    code = hub_cli.run(build_parser().parse_args(["hub", *argv]), out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_invite_prints_one_join_command(cfg):
    code, out, err = run("invite", "labbox")
    assert code == 0 and err == ""
    line, = [x.strip() for x in out.splitlines() if x.strip().startswith("panescope join ")]
    i = inv.parse(line.split(" ", 2)[2])
    assert i.hub == ORIGIN
    store = server.store_from_config()
    assert i.key == hs.fingerprint(store.public_key())
    m = store.join(i.code, hs.public_raw(hs.generate()), "0.2.0")
    assert m.name == "labbox"


def test_list_and_remove(cfg):
    assert run("list") == (0, "no machines\n", "")
    run("invite", "labbox")
    code, out, _ = run("list")
    assert code == 0 and "labbox" in out and "invited" in out
    store = server.store_from_config()
    i = inv.parse([x for x in run("invite", "box")[1].split() if x.startswith(inv.PREFIX)][0])
    store.join(i.code, hs.public_raw(hs.generate()), "0.2.0")
    code, out, _ = run("list")
    assert "box" in out and "last seen never" in out and "version 0.2.0" in out
    code, out, _ = run("remove", "box")
    assert code == 0 and "removed box" in out
    assert store.get("box") is None
    assert run("remove", "box")[0] == 1
    code, out, _ = run("remove", "labbox")                      # only invited: the invite is cancelled
    assert code == 0 and "cancelled" in out and store.invites() == []


@pytest.mark.parametrize("name", ["API", "hub", "thehub", "a b", "x_y"])
def test_invite_refuses_a_bad_name(cfg, name):
    code, out, err = run("invite", name)
    assert code == 1 and out == "" and "panescope hub invite" in err


def test_invite_warns_when_the_role_is_off(cfg):
    cfg.write_text(cfg.read_text().replace("enabled = true", "enabled = false"))
    config.reload()
    code, out, err = run("invite", "labbox")
    assert code == 0 and "[hub] enabled" in err


def test_a_broken_list_is_reported_not_overwritten(cfg, tmp_path):
    run("invite", "labbox")
    store = server.store_from_config()
    store.join(store.invite("box"), hs.public_raw(hs.generate()), "0.2.0")
    p = store.root / "machines.json"
    p.write_text("broken")
    for argv in (("list",), ("remove", "box"), ("invite", "other")):
        code, _, err = run(*argv)
        assert code == 1 and "machines.json" in err, argv
    assert p.read_text() == "broken"


def test_the_command_is_in_the_parser():
    a = build_parser().parse_args(["hub", "remove", "labbox"])
    assert (a.cmd, a.action, a.name) == ("hub", "remove", "labbox")
    with pytest.raises(SystemExit):
        build_parser().parse_args(["hub"])
