"""Every route of the app is sorted for the member's link (``member/groups.py``), and ``[member]``
reads only what it should."""
import pytest
from starlette.routing import Mount, Route, WebSocketRoute, compile_path

from panescope import config
from panescope.config import Settings
from panescope.main import create_app
from panescope.member import groups
from tests.conftest import ORIGIN, SECRET


def walk(routes, prefix: str = "") -> list[str]:
    """Every route as a ``groups.ROUTES`` key; an unknown route type fails rather than being skipped."""
    out: list[str] = []
    for r in routes:
        if hasattr(r, "original_router") and hasattr(r, "include_context"):
            out += walk(r.original_router.routes, prefix + r.include_context.prefix)
        elif isinstance(r, Mount):
            out.append(f"MOUNT {prefix}{r.path}")
        elif isinstance(r, WebSocketRoute) or type(r).__name__ == "APIWebSocketRoute":
            out.append(f"WS {prefix}{r.path}")
        elif isinstance(r, Route) or type(r).__name__ == "APIRoute":
            out += [f"{m} {prefix}{r.path}" for m in sorted(r.methods or ())]
        else:
            raise AssertionError(f"route type {type(r).__name__} at {prefix}: teach walk() and ROUTES about it")
    return out


def _apps(tmp_path, monkeypatch):
    """An app with the packaged pages on, so the pages' routes are walked too; and the same on a hub."""
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "index.html").write_text("<!doctype html>")
    cfg = tmp_path / "panescope.toml"
    plain = f'[web]\nstatic_dir = "{tmp_path / "web"}"\n'
    monkeypatch.setenv("PANESCOPE_CONFIG", str(cfg))
    apps = []
    try:
        for extra in ("", f'[hub]\nenabled = true\n[paths]\nstate_dir = "{tmp_path / "state"}"\n'):
            cfg.write_text(plain + extra)
            config.reload()
            apps.append(create_app(Settings(SECRET, ORIGIN)))
    finally:
        config.reload()
    return apps


def test_every_route_is_sorted(tmp_path, monkeypatch):
    plain, hub = _apps(tmp_path, monkeypatch)
    walked = set(walk(plain.routes)) | set(walk(hub.routes))
    assert walked - set(groups.ROUTES) == set(), "routes without a group: add them to member/groups.py"
    assert set(groups.ROUTES) - walked == set(), "groups.ROUTES names routes the app does not have"


def test_nothing_that_writes_or_acts_is_always_served(tmp_path, monkeypatch):
    """A member that refuses every group is read-only: every route that is not a GET or HEAD, and every
    websocket but the echo, is in a group it can refuse (or never served)."""
    plain, hub = _apps(tmp_path, monkeypatch)
    for key in set(walk(plain.routes)) | set(walk(hub.routes)):
        method, _ = key.split(" ", 1)
        if method in ("GET", "HEAD") or key == "WS /ws/echo":
            continue
        assert groups.ROUTES[key] != groups.ALWAYS, f"{key} writes or acts, but a member cannot refuse it"
    assert groups.ROUTES["WS /ws/term/{n}"] == groups.SESSIONS and groups.ROUTES["WS /ws/events"] == groups.SESSIONS


def test_the_read_only_check_catches_a_write_sorted_as_always(tmp_path, monkeypatch):
    monkeypatch.setitem(groups.ROUTES, "POST /api/files/delete", groups.ALWAYS)
    with pytest.raises(AssertionError, match="POST /api/files/delete"):
        test_nothing_that_writes_or_acts_is_always_served(tmp_path, monkeypatch)


def test_the_guard_catches_a_new_route():
    app = create_app(Settings(SECRET, ORIGIN))
    app.add_api_route("/api/sneaky", lambda: {}, methods=["POST"])
    assert "POST /api/sneaky" in set(walk(app.routes)) - set(groups.ROUTES)
    assert groups.classify("POST", "/api/sneaky") is None         # and the link refuses it meanwhile


def test_each_route_classifies_to_its_own_group():
    for key, group in groups.ROUTES.items():
        method, template = key.split(" ", 1)
        if method == "MOUNT":
            assert groups.classify("GET", template + "/x") == group
            continue
        _, _, conv = compile_path(template)
        sample = template
        for name in conv:
            sample = sample.replace(f"{{{name}:path}}", "x/y").replace(f"{{{name}}}", "7")
        assert groups.classify(method, sample) == group, key


@pytest.mark.parametrize("method, path, group", [
    ("HEAD", "/api/files/raw", "always"), ("GET", "/api/sessions/dirs", "sessions"),
    ("WS", "/ws/term/12", "sessions"), ("WS", "/code/stable-x", "never"), ("POST", "/code/x/upload", "never"),
    ("GET", "/api/files/html/run", "never"), ("DELETE", "/api/panes/3", "sessions"),
    ("POST", "/api/nothing", None), ("WS", "/ws/nothing", None), ("GET", "/api/files/list/", "never"),
])
def test_classify(method, path, group):
    assert groups.classify(method, path) == group


def test_the_groups_are_the_public_names():
    assert config.REFUSE_GROUPS == ("sessions", "file-writes", "system-actions", "code")
    assert groups.GROUPS == set(config.REFUSE_GROUPS)


@pytest.fixture
def toml(tmp_path, monkeypatch):
    cfg = tmp_path / "panescope.toml"
    monkeypatch.setenv("PANESCOPE_CONFIG", str(cfg))

    def write(text):
        cfg.write_text(text)
        config.reload()
    yield write
    config.reload()


def test_the_member_listens_on_nothing_new():
    import panescope.member as member
    assert member.api.routes == []                    # its router only carries the link client's lifespan


def test_member_is_off_by_default(toml):
    toml("")
    assert config.value("member.hub") is None and config.value("member.refuse") == []
    app = create_app(Settings(SECRET, ORIGIN))
    from fastapi.testclient import TestClient
    with TestClient(app):
        assert not hasattr(app.state, "member")


def test_member_keys(toml):
    toml('[member]\nhub = "https://hub.example.org/"\nrefuse = ["sessions", "code", "sessions"]\n')
    assert config.value("member.hub") == "https://hub.example.org"
    assert config.value("member.refuse") == ["code", "sessions"]


@pytest.mark.parametrize("text", [
    '[member]\nhub = "http://hub.example.org"\n', '[member]\nhub = "https://hub.example.org/path"\n',
    '[member]\nhub = "hub.example.org"\n', '[member]\nhub = "https://hub.example.org:99999"\n',
    '[member]\nrefuse = ["session"]\n', '[member]\nrefuse = ["SESSIONS"]\n', '[member]\nrefuse = "files"\n',
    '[member]\nrefuse = [1]\n', '[member]\nname = "x"\n',
])
def test_bad_member_keys_refuse_to_start(toml, text):
    toml(text)
    with pytest.raises(config.ConfigError):
        config.validate_all()
