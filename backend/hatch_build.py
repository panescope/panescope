"""Hatch build hook (P30): a wheel without the built SPA is refused.

``bin/build-wheel`` copies ``frontend/dist`` to ``backend/panescope/web/dist`` before it
builds; a bare ``python -m build`` in a source tree has none and stops here instead of
shipping a panel that serves no UI. Editable installs (a development venv, CI's backend job) skip
the check: they serve the SPA from nginx or ``[web] static_dir``.

A metadata hook sets the long description from the README (``readme_path``) and the author from
``[tool.panescope]`` in ``pyproject.toml`` (``authors``): a tree whose two values are still
placeholders builds without an author instead of failing on a placeholder as a mail address.

The hook also writes ``panescope/_build.py`` into the wheel (never into the source tree):
``GIT_HASH`` is the commit the wheel was built from, with ``+dirty`` when the tree had
changes, or None outside a git checkout. ``/api/health`` reports it as ``build``, so
a deployment check can tell a release from a checkout.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import tomllib

from hatchling.builders.hooks.plugin.interface import BuildHookInterface
from hatchling.metadata.plugin.interface import MetadataHookInterface

SPA_INDEX = os.path.join("backend", "panescope", "web", "dist", "index.html")
# The package's long description: README.md at the root, else public/README.md (a source tree that keeps
# the published files there). A source copy with neither builds without one.
README_CANDIDATES = ("README.md", os.path.join("public", "README.md"))


def readme_path(root: str) -> str | None:
    return next((r for r in README_CANDIDATES if os.path.isfile(os.path.join(root, r))), None)


def authors(root: str) -> list[dict[str, str]] | None:
    """``[tool.panescope]`` ``author`` and ``contact`` as the ``authors`` field; None while either is
    missing, empty or an unfilled ``{{…}}`` placeholder."""
    try:
        with open(os.path.join(root, "pyproject.toml"), "rb") as f:
            table = tomllib.load(f).get("tool", {}).get("panescope", {})
    except (OSError, tomllib.TOMLDecodeError):
        return None
    name, mail = table.get("author"), table.get("contact")
    if not all(isinstance(v, str) and v.strip() and "{{" not in v for v in (name, mail)):
        return None
    return [{"name": name.strip(), "email": mail.strip()}]


def missing_spa(root: str) -> str | None:
    """The refusal message when ``root`` has no built SPA, else None."""
    if os.path.isfile(os.path.join(root, SPA_INDEX)):
        return None
    return (f"{SPA_INDEX} not found: the wheel must carry the built SPA. "
            "Run bin/build-wheel, which builds the frontend and copies it there.")


def git_hash(root: str) -> str | None:
    """HEAD of the git checkout at ``root`` (``+dirty`` with uncommitted changes), else None."""
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", root, *args], capture_output=True, text=True,
                              check=True, timeout=30).stdout.strip()
    try:
        if os.path.realpath(git("rev-parse", "--show-toplevel")) != os.path.realpath(root):
            return None  # root is a copy inside some other repo: its HEAD is not ours
        head = git("rev-parse", "HEAD")
        return head + ("+dirty" if git("status", "--porcelain") else "")
    except (OSError, subprocess.SubprocessError):
        return None


class ReadmeMetadataHook(MetadataHookInterface):
    PLUGIN_NAME = "custom"

    def update(self, metadata: dict) -> None:
        rel = readme_path(self.root)
        if rel:
            metadata["readme"] = {"file": rel, "content-type": "text/markdown"}
        metadata["authors"] = authors(self.root) or []


class SpaBuildHook(BuildHookInterface):
    PLUGIN_NAME = "custom"

    def initialize(self, version: str, build_data: dict) -> None:
        if self.target_name != "wheel" or version == "editable":
            return
        msg = missing_spa(self.root)
        if msg:
            raise RuntimeError(msg)
        self._tmp = tempfile.TemporaryDirectory(prefix="panescope-build-")
        info = os.path.join(self._tmp.name, "_build.py")
        with open(info, "w") as f:
            f.write('"""Written by backend/hatch_build.py at build time."""\n'
                    f"GIT_HASH = {git_hash(self.root)!r}\n")
        build_data["force_include"][info] = "panescope/_build.py"

    def finalize(self, version: str, build_data: dict, artifact_path: str) -> None:
        tmp = getattr(self, "_tmp", None)
        if tmp is not None:
            tmp.cleanup()
