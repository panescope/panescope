"""``POST /api/system/memory/drop-caches`` ("Clear RAM cache", ``system/memory.py``): the fixed command
line, nothing from the request in it, one run at a time, every outcome audited, the time limit. ``sudo``
is a fake that records its arguments and answers as the helper would; nothing here runs the real one."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from panescope import config
from panescope import instance as inst_mod
from panescope.config import Settings
from panescope.instance import Instance
from panescope.main import create_app
from panescope.system import memory
from tests.conftest import ORIGIN, SECRET

ROUTE = "/api/system/memory/drop-caches"
MUT = {"X-Panescope-Secret": SECRET, "Origin": ORIGIN, "X-Auth-Email": "op@example.test"}
DONE = {"action": "drop-caches", "result": "done", "detail": "RAM cache cleared (2.9 GiB cached before, 195 MiB after)",
        "cached_kib_before": 3_000_000, "cached_kib_after": 200_000}


class Fake:
    """A fake sudo in tmp: logs its argv (one per line, then ``--``) and its environment, then answers
    from the files ``out`` (stdout), ``err``, ``rc`` and ``sleep``; ``ignore_term`` makes it ignore SIGTERM."""

    def __init__(self, d: Path) -> None:
        self.d = d
        self.sudo = d / "sudo"
        self.sudo.write_text(
            "#!/bin/sh\n"
            f"echo $$ > {d / 'pid'}\n"
            f"for a in \"$@\"; do printf '%s\\n' \"$a\"; done >> {d / 'argv'}\n"
            f"echo -- >> {d / 'argv'}\n"
            f"env > {d / 'env'}\n"
            f"[ -e {d / 'ignore_term'} ] && trap '' TERM\n"
            f"[ -e {d / 'sleep'} ] && {{ s=$(cat {d / 'sleep'}); while [ $s -gt 0 ]; do sleep 0.1; s=$((s-1)); done; }}\n"
            f"cat {d / 'out'} 2>/dev/null\n"
            f"cat {d / 'err'} >&2 2>/dev/null\n"
            f"exit $(cat {d / 'rc'} 2>/dev/null || echo 0)\n")
        self.sudo.chmod(0o755)

    def answer(self, rc: int, out: dict | str | None = None, err: str = "", sleep_s: float = 0) -> None:
        (self.d / "rc").write_text(str(rc))
        (self.d / "out").write_text("" if out is None else (out if isinstance(out, str) else json.dumps(out) + "\n"))
        (self.d / "err").write_text(err)
        if sleep_s:
            (self.d / "sleep").write_text(str(int(sleep_s * 10)))

    def calls(self) -> list[list[str]]:
        p = self.d / "argv"
        if not p.exists():
            return []
        out, cur = [], []
        for line in p.read_text().splitlines():
            if line == "--":
                out.append(cur)
                cur = []
            else:
                cur.append(line)
        return out


READY = {"state": "ready", "detail": "ready", "helper": "", "command": memory.COMMAND}


@pytest.fixture
def fake(tmp_path, monkeypatch):
    f = Fake(tmp_path)
    monkeypatch.setattr(memory, "SUDO", str(f.sudo))
    monkeypatch.setattr(memory, "HELPER", str(tmp_path / "libexec" / "panescope-memory"))
    monkeypatch.setenv("PANESCOPE_MEMORY_ACTIONS", "1")
    monkeypatch.setattr(memory, "_running", False)
    config.reload()
    yield f
    monkeypatch.delenv("PANESCOPE_MEMORY_ACTIONS")
    config.reload()


def app_with(state: dict | None = None):
    async def nothing():
        return {}

    async def memory_probe():
        return dict(state or READY)
    app = create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
    app.state.instance = Instance({k: nothing for k in inst_mod.PROBES}, memory_probe=memory_probe)
    return app


def audit_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "panescope.audit" and "system.drop_caches" in r.getMessage()]


def audited(caplog) -> dict:
    lines = audit_lines(caplog)
    assert len(lines) == 1, lines
    who, action, details = lines[0].split(" ", 2)
    assert (who, action) == ("op@example.test", "system.drop_caches")
    return json.loads(details)


# --- the command line -----------------------------------------------------------------------------

def test_the_command_line_is_fixed_and_the_answer_is_in_bytes(fake, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    fake.answer(0, DONE)
    r = TestClient(app_with()).post(ROUTE, json={}, headers=MUT)
    assert r.status_code == 200
    assert r.json() == {"action": "drop-caches", "result": "done", "detail": DONE["detail"],
                        "cached_before": 3_000_000 * 1024, "cached_after": 200_000 * 1024, "retry_after_s": None}
    assert fake.calls() == [["-n", memory.HELPER, "drop-caches"]]
    assert memory.action_argv() == (str(fake.sudo), "-n", memory.HELPER, "drop-caches")
    a = audited(caplog)
    assert a["result"] == "done" and a["cached_before"] == 3_000_000 * 1024 and a["cached_after"] == 200_000 * 1024


@pytest.mark.parametrize("body", [{"argv": ["swap-in"]}, {"action": "swap-in"}, {"args": "; id"}, [], "x", None])
def test_any_field_in_the_body_is_refused_and_runs_nothing(fake, body):
    fake.answer(0, DONE)
    r = TestClient(app_with()).post(ROUTE, json=body, headers=MUT) if body is not None else \
        TestClient(app_with()).post(ROUTE, headers={**MUT, "Content-Type": "application/json"})
    assert r.status_code == 422
    assert fake.calls() == []


def test_query_headers_and_cookies_never_reach_the_command(fake):
    fake.answer(0, DONE)
    c = TestClient(app_with())
    c.cookies.set("action", "swap-in")
    r = c.post(ROUTE + "?action=swap-in&argv=--x", json={},
               headers={**MUT, "X-Action": "swap-in", "X-Auth-Email": "op@example.test; id"})
    assert r.status_code == 200 and r.json()["result"] == "done"
    assert fake.calls() == [["-n", memory.HELPER, "drop-caches"]]


def test_the_call_is_exec_with_no_shell_no_stdin_and_no_secret(fake, monkeypatch):
    seen = {}
    real = asyncio.create_subprocess_exec

    async def spy(*argv, **kw):
        seen["argv"], seen["kw"] = argv, kw
        return await real(*argv, **kw)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    monkeypatch.setenv("PANESCOPE_SECRET", "s3cret-in-env")
    fake.answer(0, DONE)
    out = asyncio.run(memory.drop_caches(READY))
    assert out["result"] == "done"
    assert seen["argv"] == memory.action_argv()
    assert seen["kw"]["stdin"] == asyncio.subprocess.DEVNULL and seen["kw"]["cwd"] == "/"
    assert "shell" not in seen["kw"]
    assert "PANESCOPE_SECRET" not in seen["kw"]["env"]
    assert "s3cret-in-env" not in (fake.d / "env").read_text()


def test_the_route_needs_the_gates(fake):
    fake.answer(0, DONE)
    c = TestClient(app_with())
    assert c.post(ROUTE, json={}, headers={"Origin": ORIGIN}).status_code == 401
    assert c.post(ROUTE, json={}, headers={**MUT, "Origin": "https://evil.example"}).status_code == 403
    assert c.post(ROUTE, content=b"{}", headers={**MUT, "Content-Type": "text/plain"}).status_code == 415
    assert c.get(ROUTE, headers=MUT).status_code == 405
    assert fake.calls() == []


# --- the outcomes, each audited -------------------------------------------------------------------

@pytest.mark.parametrize("rc, out, err, result, detail", [
    (0, DONE, "", "done", "RAM cache cleared"),
    (3, {"action": "drop-caches", "result": "busy", "detail": "busy: the RAM cache is being cleared"}, "", "busy",
     "busy: the RAM cache is being cleared"),
    (4, {"action": "drop-caches", "result": "too soon", "detail": "too soon: … again in 7 minutes",
         "retry_after_s": 400}, "", "too_soon", "too soon: … again in 7 minutes"),
    (1, None, "sudo: a password is required\n", "refused", "sudo did not run the helper: sudo: a password is required"),
    (1, "", "", "refused", "sudo did not run the helper (exit 1)"),
    (1, {"action": "drop-caches", "result": "error", "detail": "the time stamp … is not a time stamp this helper wrote"},
     "", "error", "the time stamp … is not a time stamp this helper wrote"),
    (2, {"action": None, "result": "usage", "detail": "usage: …"}, "", "error", "usage: …"),
    (0, "not json\n", "", "refused", "sudo did not run the helper (exit 0)"),
])
def test_each_outcome_is_answered_and_audited(fake, caplog, rc, out, err, result, detail):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    fake.answer(rc, out, err)
    r = TestClient(app_with()).post(ROUTE, json={}, headers=MUT)
    assert r.status_code == 200
    d = r.json()
    assert d["result"] == result and d["detail"].startswith(detail), d
    if result == "too_soon":
        assert d["retry_after_s"] == 400
    a = audited(caplog)
    assert a["result"] == result and a["detail"] == d["detail"][:200]


@pytest.mark.parametrize("on, state, result", [(False, READY, "off"), (True, {"state": "missing", "detail": "no helper"},
                                                "missing"), (True, {"state": "off", "detail": "x"}, "missing")])
def test_off_or_not_ready_runs_no_sudo_and_is_audited(fake, caplog, monkeypatch, on, state, result):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    if not on:
        monkeypatch.setenv("PANESCOPE_MEMORY_ACTIONS", "0")
        config.reload()
    fake.answer(0, DONE)
    r = TestClient(app_with(state)).post(ROUTE, json={}, headers=MUT)
    assert r.status_code == 200 and r.json()["result"] == result
    assert fake.calls() == []
    assert audited(caplog)["result"] == result


def test_without_sudo_it_is_refused(fake, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    monkeypatch.setattr(memory, "SUDO", str(fake.d / "no-such-sudo"))
    r = TestClient(app_with()).post(ROUTE, json={}, headers=MUT)
    assert r.json()["result"] == "refused" and r.json()["detail"] == "sudo is not installed"
    assert audited(caplog)["result"] == "refused"


# --- one at a time --------------------------------------------------------------------------------

def test_a_second_request_while_one_runs_is_refused_as_busy(fake, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    fake.answer(0, DONE, sleep_s=1.5)
    app = app_with()

    async def both():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
            first = asyncio.create_task(c.post(ROUTE, json={}, headers=MUT))
            for _ in range(100):  # until the first one's sudo has started
                if (fake.d / "pid").exists():
                    break
                await asyncio.sleep(0.02)
            second = await c.post(ROUTE, json={}, headers=MUT)
            return (await first).json(), second.json()
    first, second = asyncio.run(both())
    assert first["result"] == "done"
    assert second["result"] == "busy" and "this panel" in second["detail"]
    assert len(fake.calls()) == 1
    assert sorted(json.loads(m.split(" ", 2)[2])["result"] for m in audit_lines(caplog)) == ["busy", "done"]
    # and once it has finished, the next one runs
    assert asyncio.run(memory.drop_caches(READY))["result"] == "done" and len(fake.calls()) == 2


def test_a_request_that_goes_away_mid_run_still_finishes_and_is_audited(fake, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    fake.answer(0, DONE, sleep_s=1)
    app = app_with()

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
            req = asyncio.create_task(c.post(ROUTE, json={}, headers=MUT))
            for _ in range(100):
                if (fake.d / "pid").exists():
                    break
                await asyncio.sleep(0.02)
            req.cancel()
            for _ in range(250):
                if audit_lines(caplog):
                    return
                await asyncio.sleep(0.02)
    asyncio.run(go())
    assert audited(caplog)["result"] == "done"
    assert memory._running is False


# --- the time limit -------------------------------------------------------------------------------

def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def test_the_time_limit_stops_the_call_with_sigterm(fake):
    fake.answer(0, DONE, sleep_s=30)
    t0 = time.monotonic()
    out = asyncio.run(memory.drop_caches(READY, timeout=0.5))
    assert out["result"] == "timed_out" and "within 0 seconds" not in out["detail"]
    assert time.monotonic() - t0 < 5
    assert _gone(int((fake.d / "pid").read_text()))
    assert memory._running is False


def test_a_call_that_ignores_sigterm_is_killed_after_the_grace(fake, monkeypatch):
    monkeypatch.setattr(memory, "KILL_GRACE", 0.5)
    (fake.d / "ignore_term").write_text("")
    fake.answer(0, DONE, sleep_s=30)
    signals = []
    real_send = asyncio.subprocess.Process.send_signal

    def send(self, sig):
        signals.append(sig)
        return real_send(self, sig)
    monkeypatch.setattr(asyncio.subprocess.Process, "send_signal", send)
    t0 = time.monotonic()
    out = asyncio.run(memory.drop_caches(READY, timeout=0.5))
    took = time.monotonic() - t0
    assert out["result"] == "timed_out"
    assert 1.0 <= took < 5  # the time limit, then the grace, then SIGKILL
    assert signals == [signal.SIGTERM]  # kill() is the SIGKILL
    assert _gone(int((fake.d / "pid").read_text()))
    assert memory._running is False


def test_a_child_that_keeps_the_pipes_open_after_the_kill_cannot_hold_the_action(fake, monkeypatch):
    """A killed sudo leaves the helper running, and it holds stdout: the wait after the kill is bounded."""
    monkeypatch.setattr(memory, "KILL_GRACE", 0.3)
    (fake.d / "ignore_term").write_text("")
    keep = fake.d / "keep"
    fake.sudo.write_text(fake.sudo.read_text().replace(
        "#!/bin/sh\n", f"#!/bin/sh\n( trap '' TERM; sleep 4; echo done > {keep} ) &\n", 1))
    fake.answer(0, DONE, sleep_s=30)
    t0 = time.monotonic()
    out = asyncio.run(memory.drop_caches(READY, timeout=0.3))
    assert out["result"] == "timed_out" and time.monotonic() - t0 < 3
    assert memory._running is False


def test_the_route_times_out_and_audits_it(fake, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    monkeypatch.setattr(memory, "ACTION_TIMEOUT", 0.5)
    fake.answer(0, DONE, sleep_s=30)
    r = TestClient(app_with()).post(ROUTE, json={}, headers=MUT)
    assert r.json()["result"] == "timed_out"
    assert audited(caplog)["result"] == "timed_out"


def test_the_default_time_limit_is_bounded():
    assert 10 <= memory.ACTION_TIMEOUT <= 300 and 0 < memory.KILL_GRACE <= 10


# --- the answer's parts ---------------------------------------------------------------------------

def test_odd_numbers_from_the_helper_are_dropped():
    d = memory.interpret(0, json.dumps({"result": "done", "detail": "x", "cached_kib_before": "lots",
                                        "cached_kib_after": True}), "")
    assert d["cached_before"] is None and d["cached_after"] is None
    d = memory.interpret(4, json.dumps({"result": "too soon", "detail": "x", "retry_after_s": "soon"}), "")
    assert d["result"] == "too_soon" and d["retry_after_s"] is None


def test_a_long_answer_is_cut(fake):
    d = memory.interpret(1, json.dumps({"result": "error", "detail": "x" * 10_000}), "")
    assert d["result"] == "error" and len(d["detail"]) <= memory.OUT_MAX
