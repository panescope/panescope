"""Pane status classifier (D21) — a pure function, no I/O.

Agents (claude | codex | agy) -> working | waiting | idle | unknown.
Everything else             -> running | idle | exited | unknown.

The patterns come from real screens captured from Claude Code 2.1.319, Codex CLI
0.167.0 and Antigravity CLI (agy) 1.4.12/1.5.3; they live, with the expected
status, under ``backend/tests/fixtures/agents/<agent>/`` (see ``capture.py`` there).

How an agent screen is read
---------------------------
All three TUIs draw an *input box* at the bottom, with only footer/status lines
(and for Claude, a list of background agents) below it:

* claude: ``❯ <text>`` between two ``────`` rules;
* agy:    ``> <text>`` between two ``────`` rules;
* codex:  ``› <text>`` at column 0, no rules, a status line below.

Dialogs that ask the user something (permission prompts, numbered choice menus,
trust-folder dialogs, plan approval, questions) *replace* the input box, so:

1. Find the input box (scanning up from the bottom).
2. Look for "asks the user" markers *below* the box, or in the bottom of the
   screen when there is no box -> ``waiting``. Markers above a box are stale
   transcript and ignored (Codex's queued-question notice is the exception: it
   sits right above its box).
3. A spinner / "esc to interrupt" line just above the box -> ``working``.
   (claude: ``✶ Considering… (4s · ↓ 82 tokens)``; codex: ``• Working (9s • esc
   to interrupt)``; agy: a braille spinner ``⣾  Generating...``.)
4. Otherwise the screen alone is ambiguous: Claude hides its spinner while it
   streams answer text, and right after a turn ends the screen looks the same as
   mid-stream. Output recency decides: if the line right above the box is a
   "finished"/"interrupted" marker -> ``idle``; text typed in the box -> ``idle``
   (the user is typing; their keystrokes are the output); an empty box with
   output in the last ``RECENT_S`` seconds -> ``working``; else ``idle``.
"""
from __future__ import annotations

import re

RECENT_S = 3.0          # output newer than this, with no other marker, counts as working
BG_RECENT_S = 5.0       # Claude background-agent timers tick every second
QUIET_S = 60.0          # generic process: no output for this long -> "quiet"
BUSY_CPU = 5.0          # generic process: cpu % above this -> "busy"
BOTTOM = 40             # how many bottom lines to consider at all
NO_BOX_BOTTOM = 25      # where to look for dialog markers when no input box is visible

AGENTS = ("claude", "codex", "agy")

_RULE = re.compile(r"^\s*[─━]{20,}\s*$")

# ---- input boxes ---------------------------------------------------------------
_BOX = {
    "claude": re.compile(r"^❯(?: (.*))?$"),
    "agy": re.compile(r"^>(?: (.*))?$"),
    "codex": re.compile(r"^› (.*)$"),
}
# placeholders shown in an empty box (colours are stripped, so they look like text)
_PLACEHOLDER = {
    "agy": re.compile(r"^[\w-]+ mode: .*\(shift\+tab to cycle\)$"),
    "codex": re.compile(
        r"^(Ask Codex to do anything|Explain this codebase|Summarize recent commits|"
        r"Implement \{feature\}|Find and fix a bug in @filename|Write tests for @filename|"
        r"Improve documentation in @filename|Run /review on my current changes|"
        r"Use /skills to list available skills)$"),
}

# ---- "asks the user" markers (searched only below the box / bottom without a box)
_WAITING = [
    # trust-folder dialogs
    ("trust dialog", re.compile(r"Yes, I trust this folder|Is this a project you created or one you trust"
                                r"|Do you trust the contents of this|Trust this folder\?|Trust and continue")),
    # plan approval (claude ExitPlanMode)
    ("plan approval", re.compile(r"ready to execute\. Would you like to proceed|Here is Claude's plan|Ready to code\?")),
    # permission prompts
    ("permission prompt", re.compile(
        r"Do you want to (?:proceed|create|make|edit|overwrite|delete|run|allow|use|fetch|write|remove)\b"
        r"|Would you like to (?:run|make|apply|allow|proceed|grant)\b"
        r"|Press enter to confirm or esc to cancel"
        r"|Allow access to this (?:file|directory|folder|path)\?|Run this command\?|Requesting permission for"
        r"|Accept this file edit\?|No, reject this change|Yes, run command|Yes, allow access"
        r"|^\s*[❯›>]?\s*\d+\.\s+Yes, proceed")),
    # questions (claude AskUserQuestion, codex request_user_input)
    ("question", re.compile(r"shift\+← to answer|^\s*\? \d+ questions?\b|enter submit\s+\^\] skip"
                            r"|^\s*☐ |Chat about this$")),
    # generic choice menus: a cursor on a numbered option, or a menu footer
    ("choice menu", re.compile(r"^\s*[❯›>]\s*\d+\.\s+\S"
                               r"|Enter to (?:select|confirm)|↑/↓ to navigate|↑/↓ Navigate"
                               r"|enter (?:select|continue|confirm|submit)\s+·?\s*esc|Esc to cancel")),
]

# ---- working markers (searched in the lines just above the box) -------------------
_SPIN_CLAUDE = re.compile(r"^\s*[·✢✳✶✻✽*∗]\s+(\S.*?….*)$")
_SPIN_AGY = re.compile(r"^\s*[⠁-⣿]\s+(\S.*)$")
_ESC_INTERRUPT = re.compile(r"esc to interrupt", re.I)
_CODEX_WORKING = re.compile(r"^\s*[•◦·]\s+(.+?)\s*\((\d+[smh][^)]*?)\s*•\s*esc to interrupt\)", re.I)
_BG_CLAUDE = re.compile(r"Waiting for \d+ background agents?|is waiting on its own background work")
_BG_ROW = re.compile(r"^\s*◯\s+\S.*·\s*↓\s*[\d.]+k?\s+tokens\s*$")

# ---- finished / interrupted markers (the line right above the box) ----------------
_DONE = re.compile(r"^\s*(?:[·✢✳✶✻✽*∗]\s+\S+ for \d+[smh]\b.*|Worked for \d+[smh]\b.*)$")
_INTERRUPTED = re.compile(r"Interrupted · What should|Conversation interrupted|User declined|You canceled")
_CODEX_CENTER = re.compile(r"Agent command center")


def _norm(screen_lines: list[str]) -> list[str]:
    lines = [ln.rstrip().replace(" ", " ") for ln in (screen_lines or [])]
    while lines and not lines[-1]:
        lines.pop()
    return lines[-BOTTOM:]


def _decor(line: str) -> bool:
    """Right-aligned decorations Claude prints above its box (token count, effort)."""
    return not line.strip() or (len(line) - len(line.lstrip()) >= 20)


def _find_box(kind: str, lines: list[str]) -> tuple[int, str] | None:
    """Index of the input-box line and the text typed in it ('' when empty)."""
    rx = _BOX[kind]
    for i in range(len(lines) - 1, -1, -1):
        m = rx.match(lines[i])
        if not m:
            continue
        text = (m.group(1) or "").strip()
        if kind == "codex":
            # a numbered-menu cursor is not the box
            if re.match(r"^\d+\.\s", text) and i + 1 < len(lines) and re.match(r"^\s+\d+\.\s", lines[i + 1]):
                continue
        else:
            # rule right above; then continuation lines (indented) up to a rule below
            if i == 0 or not _RULE.match(lines[i - 1]):
                continue
            j = i + 1
            while j < len(lines) and not _RULE.match(lines[j]):
                if not lines[j].startswith(" ") or not lines[j].strip():
                    break
                j += 1
            if j >= len(lines) or not _RULE.match(lines[j]):
                continue
            text = " ".join([text] + [ln.strip() for ln in lines[i + 1:j]]).strip()
        ph = _PLACEHOLDER.get(kind)
        if ph and ph.match(text):
            text = ""
        return i, text
    return None


def _waiting(region: list[str]) -> str | None:
    for detail, rx in _WAITING:
        if any(rx.search(ln) for ln in region):
            return detail
    return None


def _above_box(kind: str, lines: list[str], box: int, n: int) -> list[str]:
    """The last n content lines above the box (skipping its rule and decorations)."""
    out: list[str] = []
    i = box - 1
    if kind != "codex" and i >= 0 and _RULE.match(lines[i]):
        i -= 1
    while i >= 0 and len(out) < n:
        if not _decor(lines[i]) or (kind == "codex" and lines[i].strip()):
            out.append(lines[i])
        i -= 1
    return out  # nearest first


def _spinner(kind: str, region: list[str]) -> str | None:
    for ln in region:
        if kind == "claude":
            m = _SPIN_CLAUDE.match(ln)
            if m:
                return _short(m.group(1))
        elif kind == "agy":
            m = _SPIN_AGY.match(ln)
            if m:
                return _short(m.group(1))
        elif kind == "codex":
            m = _CODEX_WORKING.match(ln)
            if m:
                return _short(f"{m.group(1)} ({m.group(2).strip()})")
        if _ESC_INTERRUPT.search(ln):
            return "esc to interrupt"
    return None


def _short(s: str, n: int = 48) -> str:
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def _classify_agent(kind: str, lines: list[str], since: float | None) -> tuple[str, str | None]:
    if not lines:
        return "unknown", "empty screen"
    recent = since is not None and since < RECENT_S

    if kind == "codex" and any(_CODEX_CENTER.search(ln) for ln in lines[:6]):
        return "idle", "agent list"

    found = _find_box(kind, lines)
    if found is None:
        w = _waiting(lines[-NO_BOX_BOTTOM:])
        if w:
            return "waiting", w
        spin = _spinner(kind, list(reversed(lines[-12:])))
        if spin:
            return "working", spin
        return ("working", "output") if recent else ("unknown", None)

    box, text = found
    below = lines[box + 1:]
    w = _waiting(below)
    if w:
        return "waiting", w
    above = _above_box(kind, lines, box, 8)
    if kind == "codex":
        w = _waiting([ln for ln in above[:6] if re.search(r"question|shift\+←", ln)])
        if w:
            return "waiting", w

    spin = _spinner(kind, above[:6])
    if spin:
        return "working", spin

    if kind == "claude":
        if any(_BG_CLAUDE.search(ln) for ln in above[:3]):
            return "working", "background agents"
        if any(_BG_ROW.match(ln) for ln in below) and (since is None or since < BG_RECENT_S):
            return "working", "background agents"

    if text:
        return "idle", "typing"
    last = above[0] if above else ""
    if _INTERRUPTED.search(last):
        return "idle", "interrupted"
    if _DONE.match(last):
        return "idle", "finished"
    if recent:
        return "working", "output"
    return "idle", "at prompt"


def classify(kind: str, screen_lines: list[str], seconds_since_output: float | None,
             proc: dict | None) -> tuple[str, str | None]:
    """kind: claude|codex|agy|shell|other; screen_lines: visible screen from
    `capture-pane -p -J` (plain, no escapes), top->bottom; seconds_since_output:
    since last %output for the pane (None = unknown); proc: Pane.proc dict
    (pid,name,cmdline,cpu,rss,gpu_mem) or None, plus proc.get("dead") may be True
    when the pane is dead. Returns (status, detail)."""
    try:
        if proc and proc.get("dead"):
            return "exited", None
        if kind in AGENTS:
            return _classify_agent(kind, _norm(screen_lines), seconds_since_output)
        if kind == "shell":
            return "idle", "at prompt"
        if kind == "other":
            cpu = (proc or {}).get("cpu")
            if isinstance(cpu, (int, float)) and cpu > BUSY_CPU:
                return "running", f"busy {cpu:.0f}% cpu"
            if seconds_since_output is not None and seconds_since_output > QUIET_S:
                return "running", "quiet"
            return "running", None
        return "unknown", None
    except Exception:  # a classifier bug must never break the event loop
        return "unknown", None
