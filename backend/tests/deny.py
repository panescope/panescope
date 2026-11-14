"""The private deny list (P47, P59): the loader the privacy tests share.

The patterns name private hosts, people, paths and devices, so they never sit in a tracked or
exported file: they live in ``deploy/secrets/deny-patterns.txt`` (ignored by git), or in the file
``$PANESCOPE_DENY_FILE`` names. Where neither exists (a public checkout), the privacy tests skip and
say so. Format: one regular expression per line, matched case-insensitively; blank lines and lines
starting with ``#`` are ignored. ``frontend/src/test/deny.ts`` reads the same format.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ENV = "PANESCOPE_DENY_FILE"
DEFAULT = REPO / "deploy" / "secrets" / "deny-patterns.txt"


def deny_file() -> Path:
    return Path(os.environ[ENV]).expanduser() if os.environ.get(ENV) else DEFAULT


def parse(text: str) -> list[str]:
    """The patterns of a deny file, in order; ValueError on an empty list or a bad pattern."""
    pats = [s.strip() for s in text.splitlines() if s.strip() and not s.strip().startswith("#")]
    if not pats:
        raise ValueError("the deny file holds no pattern")
    for p in pats:
        try:
            re.compile(p)
        except re.error as e:
            raise ValueError(f"bad deny pattern {p!r}: {e}") from None
    return pats


def compile_all(pats: list[str]) -> re.Pattern[str]:
    return re.compile("|".join(f"(?:{p})" for p in pats), re.IGNORECASE)


def load() -> re.Pattern[str] | None:
    """The combined pattern, or None when the deny file is absent."""
    f = deny_file()
    if not f.is_file():
        return None
    return compile_all(parse(f.read_text()))


def skip_reason() -> str:
    return (f"privacy scan skipped: no deny file at {deny_file()} (it is private and not part of a public "
            f"checkout; set {ENV} to run the scan)")
