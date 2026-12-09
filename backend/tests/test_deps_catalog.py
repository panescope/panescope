"""P24/P32: ``panescope doctor``'s catalog (``panescope.deps``) says exactly what the UI's
``frontend/src/lib/deps.ts`` says: same features, titles, ``enables`` and install steps."""
import ast
import re
from pathlib import Path

from panescope.deps import DEPS
from panescope.instance import PROBES

TS = Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib" / "deps.ts"
_STR = r'("(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\')'


def _lit(s: str) -> str:
    return ast.literal_eval(s)  # JS and Python agree on these escapes (\n, \", \')


def parse_ts() -> dict:
    body = TS.read_text(encoding="utf-8").split("export const DEPS", 1)[1]
    blocks = re.split(r"^  (\w+): \{$", body, flags=re.M)[1:]  # [key, text, key, text, ...]
    out = {}
    for key, text in zip(blocks[::2], blocks[1::2]):
        title = re.search(r"^    title: " + _STR + ",$", text, re.M)
        enables = re.search(r"^    enables: " + _STR + ",$", text, re.M)
        steps = []
        for obj in re.findall(r"\{ (text: .*?) \}", text):
            fields = re.findall(r"(\w+): " + _STR, obj)
            steps.append({k: _lit(v) for k, v in fields})
        out[key] = {"title": _lit(title.group(1)), "enables": _lit(enables.group(1)), "steps": steps}
    return out


def test_parser_sees_every_feature():
    ts = parse_ts()
    assert len(ts) == 10 and all(d["steps"] for d in ts.values())


def test_catalog_matches_frontend():
    ts = parse_ts()
    assert list(ts) == list(DEPS)
    for k in DEPS:
        assert DEPS[k]["title"] == ts[k]["title"], k
        assert DEPS[k]["enables"] == ts[k]["enables"], k
        assert DEPS[k]["steps"] == ts[k]["steps"], k


def test_netdata_hint_is_the_readme_command():
    """The hint and the README give one command for Netdata, not two that differ."""
    readme = (Path(__file__).resolve().parents[2] / "README.md").read_text(encoding="utf-8")
    m = re.search(r"^(curl [^\n]*netdata-kickstart\.sh[^\n]*)\\\n\s+(sh [^\n]*)$", readme, re.M)
    assert m, "the README's Netdata command"
    want = m.group(1).rstrip() + " " + m.group(2).strip()
    cmds = [s["cmd"] for s in DEPS["netdata"]["steps"] if "kickstart" in s.get("cmd", "")]
    assert cmds == [want]


def test_catalog_covers_every_probe():
    assert set(DEPS) == set(PROBES)
