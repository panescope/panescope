#!/usr/bin/env python3
"""Capture a tmux pane as a status-classifier fixture.

usage: capture.py <target|raw-file> <agent> <state> <expected> <seconds_since_output> "<note>" [size-if-file]

Writes <agent>/<state>-<n>.txt (plain `capture-pane -p -J`) and a .json sidecar next
to this script. Only ever *reads* panes (capture-pane); never sends keys.

Before a new capture is committed it is rewritten to P57's map:
keep the agent's own interface lines (input box, rules, spinner, dialogs, the status line's
shape) and the line count and width; invent everything else (prose, task, file names, paths,
run and session names, shell prompt, account and plan name, usage figures, URLs). Run in a
scratch folder, not a real project. tests/test_fixture_privacy.py greps the result; free
text it cannot find is checked by reading the whole capture.
"""
import json
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
VERSIONS = {}

SECRET = re.compile(r"(sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|"
                    r"xox[abpr]-[A-Za-z0-9-]{10,}|eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]+)")


def version(agent: str) -> str:
    if agent not in VERSIONS:
        try:
            out = subprocess.run([str(Path.home() / ".local/bin" / agent), "--version"],
                                 capture_output=True, text=True, timeout=20).stdout.strip()
        except Exception:
            out = "?"
        VERSIONS[agent] = out
    return VERSIONS[agent]


def main() -> None:
    target, agent, state, expected, secs, note = sys.argv[1:7]
    if Path(target).is_file():  # an earlier raw capture; size given as 7th arg
        txt = Path(target).read_text()
        size = sys.argv[7] if len(sys.argv) > 7 else "200x50"
    else:
        txt = subprocess.run(["tmux", "capture-pane", "-p", "-J", "-t", target],
                             capture_output=True, text=True, check=True).stdout
        size = subprocess.run(["tmux", "display-message", "-p", "-t", target,
                               "#{pane_width}x#{pane_height}"],
                              capture_output=True, text=True, check=True).stdout.strip()
    txt = SECRET.sub("<redacted>", txt)
    txt = re.sub(r"[\w.+-]+@[\w-]+\.[\w.]+", "user@example.com", txt)
    d = HERE / agent
    d.mkdir(exist_ok=True)
    n = 1
    while (d / f"{state}-{n}.txt").exists():
        n += 1
    (d / f"{state}-{n}.txt").write_text(txt)
    meta = {"agent": agent, "expected": expected,
            "seconds_since_output": None if secs == "none" else float(secs),
            "note": note, "version": version(agent), "size": size}
    (d / f"{state}-{n}.json").write_text(json.dumps(meta, indent=1) + "\n")
    print(f"{agent}/{state}-{n}")


if __name__ == "__main__":
    main()
