"""D58 git state on real temp repos (branch, detached, ahead/behind, dirty counts,
conflicts, timeout, concurrency cap, cache)."""
from __future__ import annotations

import asyncio
import os
import time

import pytest

from panescope.projects import git
from tests.projects_tree import GIT_ENV, g, init_repo


@pytest.fixture(autouse=True)
def _iso(monkeypatch):
    for k, v in GIT_ENV.items():
        monkeypatch.setenv(k, v)
    git.clear_cache()
    yield
    git.clear_cache()


def summ(p):
    return asyncio.run(git.summary(str(p)))


def test_clean_repo(tmp_path):
    r = init_repo(tmp_path / "r")
    s = summ(r)
    assert s["branch"] == "main" and s["detached"] is False and s["upstream"] is None
    assert s["ahead"] is None and s["behind"] is None
    assert (s["staged"], s["modified"], s["untracked"], s["conflicted"], s["dirty"]) == (0, 0, 0, 0, False)
    lc = s["last_commit"]
    assert lc["subject"] == "first commit" and lc["author"] == "Test" and len(lc["sha"]) == 40
    assert abs(lc["ts"] - time.time()) < 120
    assert set(s) == {"branch", "detached", "upstream", "ahead", "behind", "staged", "modified",
                      "untracked", "conflicted", "dirty", "last_commit"}


def test_dirty_counts(tmp_path):
    r = init_repo(tmp_path / "r")
    (r / "a.txt").write_text("a")
    (r / "b.txt").write_text("b")
    g(r, "add", "a.txt", "b.txt")
    g(r, "commit", "-q", "-m", "two")
    (r / "new.txt").write_text("n")
    g(r, "add", "new.txt")                         # staged (A.)
    (r / "a.txt").write_text("changed")            # modified (.M)
    (r / "b.txt").write_text("bb")
    g(r, "add", "b.txt")
    (r / "b.txt").write_text("bbb")                # staged + modified (MM)
    (r / "u1 with space.txt").write_text("")       # untracked
    (r / "u2.txt").write_text("")
    s = summ(r)
    assert (s["staged"], s["modified"], s["untracked"], s["conflicted"]) == (2, 2, 2, 0)
    assert s["dirty"] is True and s["last_commit"]["subject"] == "two"


def test_ahead_behind_and_detail(tmp_path):
    bare = tmp_path / "up.git"
    g(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    seed = init_repo(tmp_path / "seed")
    g(seed, "remote", "add", "origin", str(bare))
    g(seed, "push", "-q", "-u", "origin", "main")
    work = tmp_path / "work"
    g(tmp_path, "clone", "-q", str(bare), str(work))
    for i in range(2):
        (work / f"w{i}").write_text(str(i))
        g(work, "add", ".")
        g(work, "commit", "-q", "-m", f"local {i}")
    (seed / "s").write_text("s")
    g(seed, "add", ".")
    g(seed, "commit", "-q", "-m", "remote one")
    g(seed, "push", "-q")
    g(work, "fetch", "-q")
    s = summ(work)
    assert s["upstream"] == "origin/main" and s["ahead"] == 2 and s["behind"] == 1
    assert s["dirty"] is False
    (work / "w0").write_text("x")
    git.clear_cache()
    d = asyncio.run(git.detail(str(work)))
    assert [c["subject"] for c in d["commits"]] == ["local 1", "local 0", "first commit"]
    assert d["changes"] == [{"path": "w0", "status": ".M"}] and d["changes_truncated"] is False
    assert d["summary"]["ahead"] == 2 and d["summary"]["modified"] == 1


def test_log_limited_to_15(tmp_path):
    r = init_repo(tmp_path / "r")
    for i in range(20):
        g(r, "commit", "-q", "--allow-empty", "-m", f"c{i}")
    d = asyncio.run(git.detail(str(r)))
    assert len(d["commits"]) == 15 and d["commits"][0]["subject"] == "c19"


def test_detached(tmp_path):
    r = init_repo(tmp_path / "r")
    g(r, "checkout", "-q", "--detach")
    s = summ(r)
    assert s["detached"] is True and s["branch"] is None and s["last_commit"] is not None


def test_conflicted_and_rename(tmp_path):
    r = init_repo(tmp_path / "r")
    (r / "f.txt").write_text("base\n")
    g(r, "add", ".")
    g(r, "commit", "-q", "-m", "base")
    g(r, "checkout", "-q", "-b", "other")
    (r / "f.txt").write_text("other\n")
    g(r, "commit", "-q", "-am", "other")
    g(r, "checkout", "-q", "main")
    (r / "f.txt").write_text("main\n")
    g(r, "commit", "-q", "-am", "main")
    subprocess_env = {**os.environ, **GIT_ENV}
    import subprocess
    subprocess.run(["git", "merge", "other"], cwd=r, capture_output=True, env=subprocess_env)
    g(r, "mv", "README.md", "READ ME.md")
    s = summ(r)
    assert s["conflicted"] == 1 and s["staged"] == 1 and s["dirty"]
    d = asyncio.run(git.detail(str(r)))
    assert {"path": "f.txt", "status": "UU"} in d["changes"]
    assert {"path": "READ ME.md", "status": "R."} in d["changes"]


def test_empty_repo(tmp_path):
    r = init_repo(tmp_path / "r", commit=False)
    (r / "x").write_text("")
    s = summ(r)
    assert "error" not in s and s["branch"] == "main" and s["last_commit"] is None and s["untracked"] == 1


def test_not_a_repo_and_missing_git(tmp_path, monkeypatch):
    (tmp_path / "plain").mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    s = summ(tmp_path / "plain")
    assert set(s) == {"error"} and "not a git repository" in s["error"]
    assert summ(tmp_path / "gone") == {"error": "not found"}
    git.clear_cache()
    monkeypatch.setattr(git, "GIT", str(tmp_path / "no-such-git"))
    assert summ(tmp_path / "plain") == {"error": "git not found"}


def _fake_git(tmp_path, body: str):
    p = tmp_path / "fakegit"
    p.write_text("#!/bin/sh\n" + body + "\n")
    p.chmod(0o755)
    return p


def test_timeout_kills(tmp_path, monkeypatch):
    pidfile = tmp_path / "pid"
    fake = _fake_git(tmp_path, f"echo $$ > {pidfile}; exec sleep 30")
    monkeypatch.setattr(git, "GIT", str(fake))
    monkeypatch.setattr(git, "TIMEOUT", 0.3)
    t0 = time.monotonic()
    assert summ(tmp_path) == {"error": "timeout"}
    assert time.monotonic() - t0 < 3
    pid = int(pidfile.read_text())
    with pytest.raises(ProcessLookupError):   # killed and reaped
        os.kill(pid, 0)


def test_concurrency_cap(tmp_path, monkeypatch):
    log = tmp_path / "log"
    fake = _fake_git(tmp_path, f"echo s >> {log}; sleep 0.2; echo e >> {log}")
    monkeypatch.setattr(git, "GIT", str(fake))
    dirs = []
    for i in range(10):
        (tmp_path / f"d{i}").mkdir()
        dirs.append(str(tmp_path / f"d{i}"))

    async def main():
        await asyncio.gather(*(git.run_git(d, "status") for d in dirs))

    asyncio.run(main())
    cur = peak = 0
    for line in log.read_text().split():
        cur += 1 if line == "s" else -1
        peak = max(peak, cur)
    assert peak == git.CONCURRENCY


def test_env_and_args(tmp_path, monkeypatch):
    out = tmp_path / "out"
    fake = _fake_git(tmp_path, f'echo "$GIT_OPTIONAL_LOCKS $GIT_TERMINAL_PROMPT $LC_ALL $*" >> {out}')
    monkeypatch.setattr(git, "GIT", str(fake))
    s = summ(tmp_path)
    assert s["branch"] is None and s["last_commit"] is None
    lines = out.read_text().splitlines()
    assert lines[0] == "0 0 C -c core.fsmonitor=false status --porcelain=v2 --branch -z"
    assert lines[1] == "0 0 C log -1 --format=%H%x1f%ct%x1f%an%x1f%s"


def test_cache_15s(tmp_path, monkeypatch):
    r = init_repo(tmp_path / "r")
    s1 = summ(r)
    (r / "new").write_text("")
    assert summ(r) is s1 or summ(r) == s1      # cached: the new file is not seen yet
    assert summ(r)["untracked"] == 0
    monkeypatch.setattr(git, "CACHE_TTL", 0.0)
    assert summ(r)["untracked"] == 1


def test_parse_status_unit():
    raw = b"\0".join([
        b"# branch.oid abc", b"# branch.head feat/x", b"# branch.upstream origin/feat/x",
        b"# branch.ab +3 -0",
        b"1 M. N... 100644 100644 100644 aaa bbb dir/a b.txt",
        b"2 R. N... 100644 100644 100644 aaa bbb R100 new name", b"old name",
        b"u UU N... 100644 100644 100644 100644 a b c conf.txt",
        b"? un tracked", b"? u2", b"? u3", b"! ignored", b""])
    s = git.parse_status(raw, max_changes=4)
    assert s["branch"] == "feat/x" and s["upstream"] == "origin/feat/x"
    assert (s["ahead"], s["behind"]) == (3, 0)
    assert (s["staged"], s["modified"], s["untracked"], s["conflicted"]) == (2, 0, 3, 1)
    assert s["changes"] == [{"path": "dir/a b.txt", "status": "M."}, {"path": "new name", "status": "R."},
                            {"path": "conf.txt", "status": "UU"}, {"path": "un tracked", "status": "??"}]
    assert s["changes_truncated"] is True
    assert git.parse_status(b"# branch.oid (initial)\0# branch.head main\0")["dirty"] is False


def test_parse_log_unit():
    raw = "a\x1f1700000000\x1fMe\x1fsubj with \x1f? no\nb\x1f17\x1fYou\x1fok\nbad line\n".encode()
    assert git.parse_log(raw) == [{"sha": "a", "ts": 1700000000, "author": "Me", "subject": "subj with \x1f? no"},
                                  {"sha": "b", "ts": 17, "author": "You", "subject": "ok"}]
