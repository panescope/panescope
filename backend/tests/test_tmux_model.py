"""Unit tests for process/project helpers and the model's diffing (no tmux needed)."""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from panescope.tmux import model as m
from panescope.tmux import cli


def test_parse_stat_comm_with_spaces_and_parens():
    rest = " ".join(["S", "10", "20", "30", "34816", "4242"] + ["0"] * 13 + ["777"] + ["0"] * 5)
    data = f"123 (we(ird) n)ame) {rest}".encode()
    st = m.parse_stat(data)
    assert st["comm"] == "we(ird) n)ame"
    assert (st["ppid"], st["pgrp"], st["session"], st["tpgid"], st["starttime"]) == (10, 20, 30, 4242, 777)
    assert m.parse_stat(b"garbage") is None


def test_read_stat_self():
    st = m.read_stat(os.getpid())
    assert st and st["ppid"] == os.getppid()


@pytest.mark.parametrize("comm,exe,argv,want", [
    ("claude", "/home/alice/.local/share/claude/versions/2.1.319", ["claude"], "claude"),
    ("2.1.319", "/home/alice/.local/share/claude/versions/2.1.319", ["/x/2.1.319"], "claude"),
    ("node", "/usr/bin/node", ["node", "/usr/lib/node_modules/@anthropic-ai/claude-code/cli.js"], "claude"),
    ("codex", "/home/alice/.codex/packages/standalone/current/bin/codex", ["codex"], "codex"),
    ("node", "/usr/bin/node", ["node", "/usr/bin/codex"], "codex"),
    ("agy", "/home/alice/.local/bin/agy.1794088944263303511.old", ["agy"], "agy"),
    ("agy", "/home/alice/.local/bin/agy", ["/home/alice/.local/bin/agy", "--x"], "agy"),
    ("bash", "/usr/bin/bash", ["-bash"], None),
    ("python", "/usr/bin/python3", ["python", "train.py"], None),
    ("codex-code-mode", "/root/.codex/packages/app-server-daemon/x/bin/codex-code-mode-host", ["x"], None),
])
def test_agent_of(comm, exe, argv, want):
    assert m.agent_of(comm, exe, argv) == want


@pytest.mark.parametrize("comm,argv,want", [
    ("bash", ["-bash"], True), ("bash", ["/bin/bash"], True), ("zsh", ["zsh", "-l"], True),
    ("bash", ["bash", "script.sh"], False), ("python3", ["python3"], False), ("fish", [], True),
])
def test_is_interactive_shell(comm, argv, want):
    assert m.is_interactive_shell(comm, argv) is want


def _mk(p: Path, *files: str) -> Path:
    p.mkdir(parents=True, exist_ok=True)
    for f in files:
        (p / f).write_text("x")
    return p


def test_project_and_collection(tmp_path):
    root = tmp_path / "Projects"
    _mk(root / "alpha" / "src")
    (root / "alpha" / ".git").mkdir()
    _mk(root / "Teaching" / "ml101", "README.md")
    _mk(root / "Teaching" / "notes")            # not a project, but collection has one project child
    _mk(root / "empty" / "sub")                  # no markers anywhere: not a collection
    assert m.project_of(str(root / "alpha" / "src"), root) == {"name": "alpha", "path": str(root / "alpha"), "root": None}
    assert m.project_of(str(root / "Teaching" / "ml101"), root) == {"name": "Teaching/ml101", "path": str(root / "Teaching" / "ml101"), "root": None}
    assert m.project_of(str(root / "Teaching"), root) == {"name": "Teaching", "path": str(root / "Teaching"), "root": None}
    assert m.project_of(str(root / "empty" / "sub"), root) == {"name": "empty", "path": str(root / "empty"), "root": None}
    assert m.project_of(str(tmp_path / "elsewhere"), root) is None
    assert m.project_of(str(root), root) is None
    assert m.is_collection(root / "Teaching") and not m.is_collection(root / "alpha")


def test_git_branch_dir_worktree_detached(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/feature/x\n")
    _mk(repo / "a" / "b")
    assert m.branch_of(str(repo / "a" / "b"), stop=tmp_path) == "feature/x"
    # worktree: .git is a file pointing at the real gitdir (relative path)
    gd = repo / ".git" / "worktrees" / "wt"
    gd.mkdir(parents=True)
    (gd / "HEAD").write_text("0123456789abcdef0123456789abcdef01234567\n")
    wt = _mk(tmp_path / "wt")
    (wt / ".git").write_text("gitdir: ../repo/.git/worktrees/wt\n")
    assert m.branch_of(str(wt), stop=tmp_path) == "0123456"
    assert m.branch_of(str(_mk(tmp_path / "plain")), stop=tmp_path) is None


def test_foreground_and_sampler_on_real_processes():
    """A child in its own session: tpgid of a non-tty process is -1 → the pane pid itself."""
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    try:
        time.sleep(0.2)
        assert m.ProcSampler.foreground(p.pid) == p.pid

        class NoGpu:
            def per_pid(self):
                return None
        s = m.ProcSampler(nvml=NoGpu())
        res = s.sample([("%1", p.pid, False), ("%2", 999999999, False), ("%3", p.pid, True)])
        proc, kind = res["%1"]
        assert proc["pid"] == p.pid and kind == "other" and proc["gpu_mem"] is None
        assert proc["rss"] > 0 and "time.sleep" in proc["cmdline"]
        assert res["%2"] == (None, None) and res["%3"] == (None, None)
    finally:
        p.kill()
        p.wait()


class FakeHub:
    def __init__(self):
        self.snapshots = 0
        self.deltas = []
        self.resets = []

    def publish_snapshot(self): self.snapshots += 1
    def publish_delta(self, pane, ch): self.deltas.append((pane, ch))
    def request_reset(self, pane): self.resets.append(pane)
    def on_output(self, pane, data): pass
    def set_control(self, state): pass
    def subscribed_panes(self): return set()


def _row(**kw):
    base = dict(session_id="$1", session_name="pstest-ev-x", session_created=1, window_id="@1",
                window_index=1, window_name="w", window_active=True, window_zoomed=False, pane_id="%1",
                pane_index=1, width=80, height=24, active=True, pane_pid=1, dead=False, in_mode=False,
                current_command="bash", cwd="/tmp", title="t")
    base.update(kw)
    return cli.PaneRow(**base)


def test_refresh_diffs_structure_vs_deltas(monkeypatch):
    import asyncio
    rows = [_row(), _row(session_id="$9", session_name="panescope-0123456789ab", pane_id="%1"),
            _row(session_id="$2", session_name="other", pane_id="%5")]

    async def lpc(server=None):
        return list(rows), [cli.ClientRow("/dev/pts/1", "pstest-ev-x", False, 1),
                            cli.ClientRow("c", "pstest-ev-x", True, 2),
                            cli.ClientRow("/dev/pts/2", "panescope-0123456789ab", False, 3)]
    monkeypatch.setattr(cli, "list_panes_clients", lpc)
    hub = FakeHub()
    model = m.TmuxModel(hub, scope=m.re.compile("^pstest-ev-"))

    async def go():
        assert await model.refresh() is True
        snap = model.snapshot()
        assert [s["name"] for s in snap["sessions"]] == ["pstest-ev-x"]   # panescope-* and out-of-scope hidden
        assert snap["sessions"][0]["attached"] == 1                         # control + panescope-* clients not counted
        assert snap["sessions"][0]["windows"][0]["panes"][0]["id"] == "%1"
        assert await model.refresh() is False
        rows[0] = _row(title="new title")
        assert await model.refresh() is False
        assert hub.deltas[-1] == ("%1", {"title": "new title"})
        rows[0] = _row(title="new title", width=100)
        assert await model.refresh() is True and hub.resets == ["%1"]
    asyncio.run(go())
    assert hub.snapshots == 2


def test_sampler_tree_rebuild_policy(monkeypatch):
    """The full /proc scan runs on a *stable* new foreground (rate-limited), never on
    a flickering one (date/sleep loop), and at least every TREE_EVERY."""
    scans = []
    monkeypatch.setattr(m, "ppid_children_map", lambda: scans.append(1) or {1: [2]})
    now = [100.0]
    monkeypatch.setattr(m.time, "monotonic", lambda: now[0])

    class NoGpu:
        def per_pid(self):
            return None
    s = m.ProcSampler(nvml=NoGpu())
    fg = {"%1": 1000, "%2": 2000}
    monkeypatch.setattr(s, "foreground", lambda pane_pid, children=None: fg["%1" if pane_pid == 1 else "%2"])
    panes = [("%1", 1, False), ("%2", 2, False)]

    def tick(dt=2.0):
        now[0] += dt
        s.sample(panes)
    s.sample(panes)
    assert len(scans) == 1                      # first sample builds the tree
    for i in range(6):                          # %2 flickers: a new pid on every sample
        fg["%2"] = 3000 + i
        tick()
    assert len(scans) == 1
    fg["%1"] = 1111                             # %1 gets a new, lasting foreground
    fg["%2"] = 3999                             # (%2 keeps flickering)
    tick()
    assert len(scans) == 1                      # seen once: not yet
    fg["%2"] = 4000
    tick()
    assert len(scans) == 2                      # same pid on the next sample → rescan
    tick(); tick()
    assert len(scans) == 2                      # nothing new and stable
    tick(m.ProcSampler.TREE_EVERY)
    assert len(scans) == 3                      # periodic rebuild


def _model_with_pane(monkeypatch, kind):
    import asyncio
    rows = [_row(pane_pid=os.getpid())]

    async def lpc(server=None):
        return list(rows), []
    monkeypatch.setattr(cli, "list_panes_clients", lpc)
    hub = FakeHub()
    model = m.TmuxModel(hub, scope=m.re.compile("^pstest-ev-"))
    model.control.state = "ok"
    asyncio.run(model.refresh())
    model.panes["%1"]["kind"] = kind
    model.panes["%1"]["proc"] = {"pid": os.getpid(), "name": kind, "cmdline": kind, "cpu": 0.0,
                                 "rss": 1, "gpu_mem": None}
    return model, hub


def test_agent_redraw_without_screen_change_is_not_activity(monkeypatch):
    """agy/claude re-send an unchanged screen every ~1.3 s: for agents, last_output only
    moves when the visible screen changed, so status.py sees real recency."""
    import asyncio
    screen = ["╭────╮", "│ >  │", "╰────╯"]
    captures = []

    async def cap(pane_id, server=None):
        captures.append(pane_id)
        return list(screen)
    monkeypatch.setattr(cli, "capture_screen_lines", cap)
    model, hub = _model_with_pane(monkeypatch, "agy")
    seen = []
    monkeypatch.setattr(m, "classify", lambda kind, lines, since, proc: seen.append(since) or ("idle", None))

    async def go():
        model._on_output("%1", b"\x1b[H redraw")
        await model.status_once()                  # first capture: baseline screen
        for _ in range(3):
            model._cap_at["%1"] = 0                # pretend a second passed
            model._on_output("%1", b"\x1b[H redraw")
            await model.status_once()
        assert model.last_output.get("%1") is None and seen[-1] is None
        assert len(captures) == 2                  # baseline + one redraw; then identical bytes skip
        screen[1] = "│ > hello │"
        model._cap_at["%1"] = 0
        model._on_output("%1", b"hello")
        t_out = model._raw_output_at["%1"]
        await model.status_once()
        assert model.last_output["%1"] == t_out and seen[-1] is not None and seen[-1] < 1.0
        assert model.panes["%1"]["last_output"] == t_out
    asyncio.run(go())


def test_shell_output_still_counts_and_is_not_captured(monkeypatch):
    import asyncio

    async def cap(pane_id, server=None):
        raise AssertionError("shell panes are not captured in control mode")
    monkeypatch.setattr(cli, "capture_screen_lines", cap)
    model, _ = _model_with_pane(monkeypatch, "shell")
    model._on_output("%1", b"x")
    assert model.last_output["%1"] > 0
    asyncio.run(model.status_once())


def test_new_foreground_reclassifies_immediately(monkeypatch):
    """Ctrl-C ends `sleep 30`: the sample that sees the shell back re-classifies at once."""
    import asyncio
    model, hub = _model_with_pane(monkeypatch, "other")
    model.panes["%1"]["status"] = "running"

    class Sampler:
        def sample(self, panes):
            return {"%1": ({"pid": 4242, "name": "bash", "cmdline": "bash", "cpu": 0.0, "rss": 1,
                            "gpu_mem": None}, "shell")}
    model._sampler = Sampler()
    asyncio.run(model.sample_once())
    assert model.panes["%1"]["kind"] == "shell" and model.panes["%1"]["status"] == "idle"


def test_output_with_new_tpgid_kicks_the_sampler(monkeypatch):
    import asyncio
    model, _ = _model_with_pane(monkeypatch, "other")
    model.panes["%1"]["proc"]["pid"] = 1000
    monkeypatch.setattr(m, "read_stat", lambda pid: {"tpgid": 2000})   # the tty's new foreground
    monkeypatch.setattr(cli, "capture_screen_lines", lambda p, server=None: None)
    asyncio.run(model.status_once())                  # first look at the pane
    model._sample_kick.clear()
    asyncio.run(model.status_once())
    assert not model._sample_kick.is_set()            # no output since the last check
    model._on_output("%1", b"$ ")
    asyncio.run(model.status_once())
    assert model._sample_kick.is_set()


def test_identical_redraw_bytes_skip_the_capture(monkeypatch):
    """After a redraw left the screen unchanged, the same bytes again need no capture;
    different bytes are captured as usual."""
    import asyncio
    captures = []
    screen = ["> "]

    async def cap(pane_id, server=None):
        captures.append(pane_id)
        return list(screen)
    monkeypatch.setattr(cli, "capture_screen_lines", cap)
    model, _ = _model_with_pane(monkeypatch, "agy")

    async def tick(data):
        model._cap_at["%1"] = 0
        model._on_output("%1", data)
        await model.status_once()
    async def go():
        await tick(b"\x1b[?25l\x1b[24;3H\x1b[?25h")   # baseline capture
        await tick(b"\x1b[?25l\x1b[24;3H\x1b[?25h")   # unchanged screen → remembered as a no-op
        assert len(captures) == 2
        await tick(b"\x1b[?25l\x1b[24;3H\x1b[?25h")
        await tick(b"\x1b[?25l\x1b[24;3H\x1b[?25h")
        assert len(captures) == 2 and model.last_output.get("%1") is None
        screen[0] = "> typed"
        await tick(b"typed")
        assert len(captures) == 3 and model.last_output.get("%1") is not None
    asyncio.run(go())
