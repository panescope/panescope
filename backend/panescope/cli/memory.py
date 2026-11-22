"""``panescope memory-helper [--remove]``: print the root commands that install (or remove) the memory
helper and its sudoers file. Nothing is run, written or asked for here: the user reads the commands and
runs them as root (or pipes them to ``sh``).

The sudoers file lets the user running this command call the helper with ``drop-caches`` and nothing
else, without a password. It is written beside its final name as ``panescope-memory.new`` (sudo skips
a file with a dot in its name), checked with ``visudo -c`` and only then renamed.
"""
from __future__ import annotations

import hashlib
import os
import pwd
import re
import shlex
import sys

from ..system import memory

# A user name that sudoers takes literally (no %group, no aliases, no quoting needed).
_USER = re.compile(r"[a-z_][a-z0-9_-]{0,31}")


def current_user() -> str | None:
    """The name of the user this process runs as, from its uid (never LOGNAME or USER, which anyone sets)."""
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return None


def sudoers_line(user: str) -> str:
    cmds = ", ".join(f"{memory.HELPER} {a}" for a in memory.ACTIONS)
    return f"{user} ALL=(root) NOPASSWD: {cmds}"


def install_text(user: str, src: str, digest: str) -> str:
    new = memory.SUDOERS + ".new"
    return "\n".join([
        "# The Panescope memory helper lets the panel clear the RAM cache (at most once every 10 minutes).",
        "# These commands need root. Read them, then run them yourself (or pipe this output to sh).",
        f"# The helper: {src} (sha256 {digest}); it runs on /usr/bin/python3.",
        f"# The sudoers line lets {user} run the helper with drop-caches as root, and nothing else, without a password.",
        "set -e",
        "test -x /usr/bin/python3",
        f"sudo install -D -o root -g root -m 0755 {shlex.quote(src)} {memory.HELPER}",
        "# The installed copy must be this version's helper; nothing below runs if it is not.",
        f"printf '%s  %s\\n' {digest} {memory.HELPER} | sha256sum -c -",
        f"printf '%s\\n' {shlex.quote(sudoers_line(user))} | sudo tee {new} >/dev/null",
        f"sudo chmod 0440 {new}",
        f"sudo visudo -c -f {new}",
        f"sudo mv {new} {memory.SUDOERS}",
        "# Then turn the action on in panescope.toml and restart the panel:",
        "#   [system]",
        "#   memory_actions = true",
        f"# To remove the helper again: {memory.COMMAND} --remove",
        "",
    ])


def remove_text() -> str:
    return "\n".join([
        "# Removes the Panescope memory helper and its sudoers file (as root):",
        f"sudo rm -f {memory.SUDOERS}",
        f"sudo rm -f {memory.HELPER}",
        "# Then set [system] memory_actions = false in panescope.toml (or remove the line) and restart the panel.",
        "",
    ])


def run(remove: bool = False) -> int:
    if remove:
        sys.stdout.write(remove_text())
        return 0
    user = current_user()
    if user is None:
        print(f"panescope memory-helper: uid {os.getuid()} has no user name; write the sudoers line by hand",
              file=sys.stderr)
        return 1
    if os.getuid() == 0 or user == "root":
        print("panescope memory-helper: the panel runs as root, so it needs no helper", file=sys.stderr)
        return 1
    if not _USER.fullmatch(user):
        print(f"panescope memory-helper: the user name {user!r} cannot be written into a sudoers line as it is; "
              "write the line by hand", file=sys.stderr)
        return 1
    src = memory.source()
    try:
        digest = hashlib.sha256(src.read_bytes()).hexdigest()
    except OSError as e:
        print(f"panescope memory-helper: {src}: {e.strerror}", file=sys.stderr)
        return 1
    sys.stdout.write(install_text(user, str(src), digest))
    return 0
