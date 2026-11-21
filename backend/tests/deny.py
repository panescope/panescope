"""The private deny list (P47, P59): the loader the privacy tests share.

The patterns name private hosts, people, paths and devices, so they never sit in a tracked or
exported file: they live in ``deploy/secrets/deny-patterns.txt`` (ignored by git), or in the file
``$PANESCOPE_DENY_FILE`` names. Where neither exists (a public checkout), the privacy tests skip and
say so. Format: one regular expression per line, matched case-insensitively; blank lines and lines
starting with ``#`` are ignored. ``frontend/src/test/deny.ts`` reads the same format.

A few exact values that a pattern matches may stand in the tree anyway (say the author's name and
contact address in the package metadata). They are listed, one per line, in ``deny-allow.txt``
beside the deny file, private like it; blank lines and ``#`` lines are ignored. Without that file
nothing is allowed; at most two values of six or more characters. A match is cleared only when it lies
wholly inside an allowed value, so an allowed value never hides the rest of the line or a longer match it
is part of.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ENV = "PANESCOPE_DENY_FILE"
DEFAULT = REPO / "deploy" / "secrets" / "deny-patterns.txt"
ALLOW_NAME = "deny-allow.txt"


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


def allow_file() -> Path:
    return deny_file().with_name(ALLOW_NAME)


MAX_ALLOWED = 2  # the author's name and contact address
MIN_LEN = 6


def parse_allowed(text: str) -> list[str]:
    """The exact values of an allow file, longest first; ValueError on more than MAX_ALLOWED values or one shorter
    than MIN_LEN characters (a short value would clear too much)."""
    vals = {s.strip() for s in text.splitlines() if s.strip() and not s.strip().startswith("#")}
    if len(vals) > MAX_ALLOWED or any(len(v) < MIN_LEN for v in vals):
        raise ValueError(f"the allow file holds at most {MAX_ALLOWED} values of {MIN_LEN} or more characters")
    return sorted(vals, key=lambda s: (-len(s), s))


def load_allowed() -> list[str]:
    """The allowed values, or [] when there is no allow file."""
    f = allow_file()
    return parse_allowed(f.read_text()) if f.is_file() else []


REACH = 1024  # how far past an allowed value a longer match is looked for
LOOKAROUND = ("(?=", "(?!", "(?<=", "(?<!")  # an escaped "\(?=" counts too: fail closed


def hit(pattern: re.Pattern[str], text: str, allowed: list[str]) -> bool:
    """Whether ``pattern`` matches ``text`` outside the allowed values. It matches the untouched text: a
    match is cleared only when it lies wholly inside an occurrence of an allowed value and no longer
    match from the same start runs past that occurrence (within the line, up to REACH characters); the
    search goes on from the next character. So ``Jane Example`` allowed still finds ``examplecorp`` in
    ``Jane Examplecorp``. The match must also be one the pattern finds in the allowed value's own text (a
    lookbehind or ``\\B`` that needs the text around it is not cleared), and a pattern with any lookaround
    (``(?=``, ``(?!``, ``(?<=``, ``(?<!``; a doubly negated one is a lookahead too) is never cleared: the search
    for a longer match cannot show it the text past its end."""
    if any(t in pattern.pattern for t in LOOKAROUND):
        allowed = []
    spans = []
    for a in allowed:
        i = text.find(a)
        while i != -1:
            spans.append((i, i + len(a)))
            i = text.find(a, i + 1)
    pos = 0
    while pos <= len(text):
        m = pattern.search(text, pos)
        if m is None:
            return False
        ends = [b for a, b in spans if a <= m.start() and m.end() <= b
                and pattern.fullmatch(text[a:b], m.start() - a, m.end() - a)]
        if not ends:
            return True
        b = max(ends)
        stop = text.find("\n", b)
        stop = min(len(text) if stop == -1 else stop, b + REACH)
        if any(pattern.fullmatch(text, m.start(), e) for e in range(b + 1, stop + 1)):
            return True
        pos = m.start() + 1
    return False


def skip_reason() -> str:
    return (f"privacy scan skipped: no deny file at {deny_file()} (it is private and not part of a public "
            f"checkout; set {ENV} to run the scan)")
