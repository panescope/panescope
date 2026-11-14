"""Shared helpers for the projects tests: a throwaway projects root on tmp_path
(never the real ~/Projects) and git helpers that ignore the user's git config."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "t@example.test",
    "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "t@example.test",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
}


def g(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                       env={**os.environ, **GIT_ENV}, timeout=30)
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout


def init_repo(p: Path, *, commit: bool = True, branch: str = "main") -> Path:
    p.mkdir(parents=True, exist_ok=True)
    g(p, "init", "-q", "-b", branch)
    if commit:
        (p / "README.md").write_text("# x\n")
        g(p, "add", "README.md")
        g(p, "commit", "-q", "-m", "first commit")
    return p


def build_tree(root: Path, outside: Path) -> Path:
    """alpha (git+README), beta (pyproject), comp (compose), agents (AGENTS.md),
    wt (.git file), Teaching (collection: ml101 project, notes folder, .hidden dot),
    Writing (folder), Empty (folder), .claude (dot), file.txt (plain file),
    linked → outside/proj (symlink to a dir with package.json), broken (dangling link)."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "alpha" / ".git").mkdir(parents=True)
    (root / "alpha" / "README.md").write_text("# alpha\n")
    (root / "alpha" / "CLAUDE.md").write_text("c\n")
    (root / "beta").mkdir()
    (root / "beta" / "pyproject.toml").write_text("")
    (root / "comp").mkdir()
    (root / "comp" / "docker-compose.yml").write_text("")
    (root / "agents").mkdir()
    (root / "agents" / "AGENTS.md").write_text("")
    (root / "wt").mkdir()
    (root / "wt" / ".git").write_text("gitdir: /nowhere\n")
    (root / "Teaching" / "ml101").mkdir(parents=True)
    (root / "Teaching" / "ml101" / "requirements.txt").write_text("")
    (root / "Teaching" / "notes").mkdir()
    (root / "Teaching" / ".hidden").mkdir()
    (root / "Teaching" / ".hidden" / "Makefile").write_text("")
    (root / "Writing" / "2025").mkdir(parents=True)
    (root / "Writing" / "x.pdf").write_text("")
    (root / "Empty").mkdir()
    (root / ".claude").mkdir()
    (root / ".claude" / "CLAUDE.md").write_text("")
    (root / "file.txt").write_text("")
    (outside / "proj").mkdir(parents=True)
    (outside / "proj" / "package.json").write_text("{}")
    (root / "linked").symlink_to(outside / "proj")
    (root / "broken").symlink_to(outside / "missing")
    return root
