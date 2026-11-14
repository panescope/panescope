"""Status classifier (D21) against real captured agent screens + synthetic cases."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from panescope.tmux.status import classify

FIX = Path(__file__).parent / "fixtures" / "agents"
CASES = sorted(FIX.glob("*/*.txt"))


def _load(txt: Path):
    meta = json.loads(txt.with_suffix(".json").read_text())
    return txt.read_text().split("\n"), meta


def test_fixtures_present():
    agents = {p.parent.name for p in CASES}
    assert {"claude", "codex", "agy"} <= agents
    for agent in ("claude", "codex", "agy"):
        expected = {json.loads(p.with_suffix(".json").read_text())["expected"]
                    for p in CASES if p.parent.name == agent}
        assert {"working", "waiting", "idle"} <= expected, agent


@pytest.mark.parametrize("txt", CASES, ids=[f"{p.parent.name}/{p.stem}" for p in CASES])
def test_fixture(txt: Path):
    lines, meta = _load(txt)
    status, detail = classify(meta["agent"], lines, meta["seconds_since_output"], None)
    assert status == meta["expected"], f"{detail!r} — {meta['note']}"


@pytest.mark.parametrize("txt", CASES, ids=[f"{p.parent.name}/{p.stem}" for p in CASES])
def test_fixture_robust_to_trailing_blanks_and_padding(txt: Path):
    lines, meta = _load(txt)
    padded = [ln.rstrip() for ln in lines] + ["", "   ", ""]
    assert classify(meta["agent"], padded, meta["seconds_since_output"], None)[0] == meta["expected"]


# Screens that carry their own marker must not depend on recency.
MARKED = [p for p in CASES if p.stem.split("-")[0] in ("waiting", "trust", "question", "plan", "menu")]


@pytest.mark.parametrize("txt", MARKED, ids=[f"{p.parent.name}/{p.stem}" for p in MARKED])
@pytest.mark.parametrize("since", [None, 0.1, 600.0])
def test_waiting_independent_of_recency(txt: Path, since):
    lines, meta = _load(txt)
    assert classify(meta["agent"], lines, since, None)[0] == "waiting"


def test_idle_done_stays_idle_when_old():
    for p in CASES:
        if p.stem.startswith(("idle-done", "interrupted", "typing")):
            lines, meta = _load(p)
            assert classify(meta["agent"], lines, 3600.0, None)[0] == "idle", p
            assert classify(meta["agent"], lines, None, None)[0] == "idle", p


def test_streaming_without_spinner_needs_recency():
    lines, meta = _load(FIX / "claude" / "working-4.txt")
    assert classify("claude", lines, 0.2, None)[0] == "working"
    assert classify("claude", lines, 30.0, None)[0] == "idle"


def test_dead_pane_is_exited_for_any_kind():
    for kind in ("claude", "codex", "agy", "shell", "other", "weird"):
        assert classify(kind, ["$ "], 1.0, {"dead": True})[0] == "exited"


def test_shell_is_idle_at_prompt():
    assert classify("shell", ["alice@demo:~$ "], None, None) == ("idle", "at prompt")
    assert classify("shell", [], 5.0, {"pid": 1, "name": "bash", "cpu": 0.0})[0] == "idle"


@pytest.mark.parametrize("proc,since,detail", [
    (None, None, None),
    (None, 1.0, None),
    ({"pid": 2, "name": "python", "cpu": 97.3}, 1.0, "busy 97% cpu"),
    ({"pid": 2, "name": "python", "cpu": 99.0}, 600.0, "busy 99% cpu"),
    ({"pid": 2, "name": "sleep", "cpu": 0.0}, 120.0, "quiet"),
    (None, 120.0, "quiet"),
    ({"pid": 2, "name": "vim", "cpu": None}, 2.0, None),
])
def test_other_is_running(proc, since, detail):
    assert classify("other", ["anything"], since, proc) == ("running", detail)


@pytest.mark.parametrize("kind", ["claude", "codex", "agy"])
def test_agent_empty_screen(kind):
    assert classify(kind, [], None, None)[0] == "unknown"
    assert classify(kind, ["", "   ", ""], 0.5, None)[0] == "unknown"


@pytest.mark.parametrize("kind", ["claude", "codex", "agy"])
def test_agent_unrecognised_screen(kind):
    junk = ["loading...", "", "some text"]
    assert classify(kind, junk, None, None)[0] == "unknown"
    assert classify(kind, junk, 999.0, None)[0] == "unknown"
    assert classify(kind, junk, 0.5, None)[0] == "working"


def test_unknown_kind():
    assert classify("weird", ["x"], 1.0, None) == ("unknown", None)
    assert classify("", [], None, None) == ("unknown", None)


def test_garbage_input_never_raises():
    assert classify("claude", None, None, None)[0] == "unknown"  # type: ignore[arg-type]
    assert classify("codex", ["\x00\x1b[31m", "›"], -1.0, {"cpu": "x"})[0] in ("idle", "working", "unknown")
    assert classify("other", ["x"], None, {"cpu": "high"}) == ("running", None)


def test_stale_dialog_above_box_is_ignored():
    # a permission question in the scrolled transcript must not make an idle claude "waiting"
    rule = "─" * 80
    screen = [" Do you want to proceed?", " ❯ 1. Yes", "   2. No", "", "● Done.", "",
              "✻ Worked for 3s · done 10:00 PM", rule, "❯ ", rule, "  ⏸ manual mode on"]
    assert classify("claude", screen, 100.0, None) == ("idle", "finished")


def test_claude_spinner_synthetic_narrow():
    rule = "─" * 40
    screen = ["● Read(x)", "", "✢ Pondering… (12s · ↓ 1.2k tokens · esc to interrupt)", "", rule, "❯ ", rule, "  ⏵⏵ accept edits on"]
    st, detail = classify("claude", screen, 30.0, None)
    assert st == "working" and detail.startswith("Pondering")
