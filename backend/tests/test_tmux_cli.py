"""Unit tests for tmux format parsing and helpers (no tmux needed)."""
import asyncio

import pytest

from panescope.tmux import cli
from panescope.tmux.cli import SEP


def pane_line(**over):
    vals = {
        "session_id": "$1", "session_name": "my sess", "session_created": "1794088969",
        "window_id": "@2", "window_index": "1", "window_name": "win: one", "window_active": "1",
        "window_zoomed_flag": "0", "pane_id": "%7", "pane_index": "2", "pane_width": "150",
        "pane_height": "39", "pane_active": "1", "pane_pid": "1234", "pane_dead": "0",
        "pane_in_mode": "0", "pane_current_command": "bash", "pane_current_path": "/home/x y",
        "pane_title": "t|i:t.le",
    }
    vals.update(over)
    return SEP.join(vals[f] for f in cli.PANE_FIELDS)


def test_parse_panes():
    out = (pane_line() + "\n" + pane_line(pane_id="%8", pane_dead="1") + "\n").encode()
    rows = cli.parse_panes(out)
    assert len(rows) == 2
    r = rows[0]
    assert (r.session_id, r.session_name, r.window_id, r.pane_id) == ("$1", "my sess", "@2", "%7")
    assert (r.width, r.height, r.pane_pid, r.active, r.dead) == (150, 39, 1234, True, False)
    assert r.cwd == "/home/x y" and r.title == "t|i:t.le"
    assert r.target == "my sess:1.2"
    assert rows[1].dead


def test_parse_panes_skips_malformed():
    bad = pane_line() + SEP + "extra"
    out = "\n".join([bad, "garbage", pane_line(pane_id="x7"), pane_line()]).encode()
    assert [r.pane_id for r in cli.parse_panes(out)] == ["%7"]


def test_parse_sessions_and_clients():
    assert cli.parse_sessions(f"$1{SEP}a{SEP}10\n$2{SEP}b b{SEP}11\nbad\n".encode()) == [("$1", "a", 10), ("$2", "b b", 11)]
    clients = cli.parse_clients(
        f"/dev/pts/0{SEP}webapp{SEP}0{SEP}11\nclient-3{SEP}webapp{SEP}1{SEP}12\n"
        f"/dev/pts/4{SEP}panescope-0123456789ab{SEP}0{SEP}13\n/dev/pts/5{SEP}notes{SEP}0{SEP}14\n"
        f"/dev/pts/6{SEP}webapp{SEP}0{SEP}15\n".encode())
    assert len(clients) == 5 and clients[1].control
    assert cli.user_attached(clients) == {"webapp": 2, "notes": 1}


def test_reset_bytes_layout():
    cap = cli.Capture(data=b"row1\nrow2\n", width=10, height=3, cursor_x=4, cursor_y=1, cursor_visible=False)
    b = cli.reset_bytes(cap)
    assert b.startswith(b"\x1b[0m\x1b[H\x1b[2J")
    assert b"row1\x1b[0m\r\nrow2\x1b[0m\r\n" in b
    assert b.endswith(b"\x1b[2;5H\x1b[?25l")


def test_run_rejects_non_str_args():
    with pytest.raises(TypeError):
        asyncio.run(cli.run("list-sessions", 3))  # type: ignore[arg-type]


def test_child_env_strips_tmux(monkeypatch):
    monkeypatch.setenv("TMUX", "/tmp/x,1,2")
    monkeypatch.setenv("TMUX_PANE", "%1")
    env = cli.child_env()
    assert "TMUX" not in env and "TMUX_PANE" not in env


def test_child_env_drops_both_names_of_the_secret(monkeypatch):
    """Both names of the secret (the second: versions before 0.1) never reach a tmux client (or a server it starts)."""
    monkeypatch.setenv("PANESCOPE_SECRET", "s" * 40)
    monkeypatch.setenv("PANEL_SECRET", "o" * 40)
    monkeypatch.setenv("PANESCOPE_ALLOWED_ORIGIN", "https://x.example")
    env = cli.child_env()
    assert "PANESCOPE_SECRET" not in env and "PANEL_SECRET" not in env
    assert env["PANESCOPE_ALLOWED_ORIGIN"] == "https://x.example"  # only the secret goes
