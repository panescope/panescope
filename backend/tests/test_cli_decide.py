"""``panescope decide post | list | show | withdraw`` on temp directories (the decision page from
the installed package). In process through ``panescope.cli.main``; one test runs ``python -m
panescope.cli decide`` (what the ``panescope`` script calls) in a subprocess. Answers are written by hand, as the backend would."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from panescope import config
from panescope.cli import decide
from panescope.cli import main as cli_main
from panescope.decisions import schema, store

BACKEND = Path(__file__).resolve().parents[1]


def body(**over) -> dict:
    b = {"asked_by": {"phase": "tooling", "step": "4"}, "question": "Which one?", "context": "Some context.",
         "options": [{"key": "a", "label": "First", "pluses": ["quick"], "minuses": []},
                     {"key": "b", "label": "Second", "pluses": [], "minuses": ["slow"]}],
         "recommendation": "a", "why": "quicker", "why_otherwise": "if slow is fine"}
    b.update(over)
    return b


@dataclass
class Result:
    returncode: int
    stdout: str
    stderr: str


def run(d: Path, *args: str, stdin: str | None = None) -> Result:
    """``panescope decide --dir D ARGS`` in process; usage errors come back as exit 2."""
    out, err = io.StringIO(), io.StringIO()
    old_stdin = sys.stdin
    sys.stdin = io.TextIOWrapper(io.BytesIO((stdin or "").encode("utf-8", "surrogatepass")))
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = cli_main(["decide", "--dir", str(d), *args])
            except SystemExit as e:
                rc = e.code if isinstance(e.code, int) else 2
    finally:
        sys.stdin = old_stdin
    return Result(rc, out.getvalue(), err.getvalue())


def write_json(path: Path, obj) -> None:
    path.write_text(json.dumps(obj))


def sha(d: Path, did: str) -> str:
    return hashlib.sha256((d / f"{did}.json").read_bytes()).hexdigest()


def answer_files(d: Path, did: str, option: str = "a", *, audit: bool = True, **over) -> dict:
    """What the backend would write; the command never writes an answer."""
    label = {"a": "First", "b": "Second"}.get(option, "First")
    ans = {"id": did, "option": option, "label": label, "decision_sha256": sha(d, did), "comment": "fine",
           "identity": "op@example.test", "at": "2026-11-11T12:00:00+00:00", **over}
    write_json(d / f"{did}.answer.json", ans)
    if audit:
        with open(d / schema.AUDIT_FILE, "a") as f:
            f.write(json.dumps(schema.audit_record(ans)) + "\n")
    return ans


# --- the CLI, end to end ----------------------------------------------------------------

def test_post_list_show_round_trip(tmp_path):
    d = tmp_path / "decisions"
    r = run(d, "post", "-", stdin=json.dumps(body()))
    assert r.returncode == 0, r.stderr
    did = r.stdout.strip()
    assert schema.ID_RE.fullmatch(did)
    f = d / f"{did}.json"
    assert f.stat().st_mode & 0o777 == 0o600 and d.stat().st_mode & 0o777 == 0o700
    stored = json.loads(f.read_text())
    assert stored["id"] == did and stored["question"] == "Which one?" and "created" in stored
    r = run(d, "list")
    assert r.returncode == 0 and did in r.stdout and "open" in r.stdout
    r = run(d, "show", did, "--json")
    assert r.returncode == 0 and json.loads(r.stdout)["status"] == "open"
    answer_files(d, did)
    r = run(d, "show", did)
    assert r.returncode == 0, r.stderr
    assert "answer: a (First) by op@example.test at 2026-11-11T12:00:00+00:00" in r.stdout
    r = run(d, "list", "--open")
    assert r.returncode == 0 and did not in r.stdout


def test_post_from_a_file(tmp_path):
    src = tmp_path / "d.json"
    write_json(src, body())
    r = run(tmp_path / "dec", "post", str(src))
    assert r.returncode == 0 and schema.ID_RE.fullmatch(r.stdout.strip())


@pytest.mark.parametrize("field", ["answer", "option", "comment", "identity", "at", "answered_by", "status"])
def test_post_with_answer_fields_is_refused(tmp_path, field):
    d = tmp_path / "dec"
    r = run(d, "post", "-", stdin=json.dumps(body(**{field: "a"})))
    assert r.returncode == 2 and "answer fields" in r.stderr
    assert not d.exists() or not list(d.iterdir())


@pytest.mark.parametrize("bad, msg", [
    (body(id="20261111-120000-abcdef"), "set when it is posted"),
    (body(extra=1), "unknown field"),
    (body(recommendation="z"), "recommendation"),
    (body(question="x" * 501), "question"),
    (body(question="  "), "question: empty"),
    (body(context="x" * 8001), "context"),
    (body(question="a\x00b"), "control"),
    (body(options=[{"key": "a", "label": "only", "pluses": [], "minuses": []}]), "options"),
    (body(options=[{"key": "a", "label": "x", "pluses": [], "minuses": []}] * 2), "twice"),
    (body(options=[{"key": "../x", "label": "x", "pluses": [], "minuses": []},
                   {"key": "b", "label": "y", "pluses": [], "minuses": []}]), "key"),
    (body(options=[{"key": "a", "label": "x\ny", "pluses": [], "minuses": []},
                   {"key": "b", "label": "y", "pluses": [], "minuses": []}]), "control"),
    (body(asked_by={"phase": "p"}), "asked_by"),
    ([1, 2], "JSON object"),
])
def test_post_refuses_bad_input(tmp_path, bad, msg):
    with pytest.raises(schema.Invalid, match=msg):
        decide.post(bad, tmp_path)
    assert not list(tmp_path.iterdir())


def test_post_refuses_malformed_and_oversized_input(tmp_path):
    d = tmp_path / "dec"
    r = run(d, "post", "-", stdin="{not json")
    assert r.returncode == 2 and "not JSON" in r.stderr
    r = run(d, "post", "-", stdin=" " * (schema.MAX_FILE + 1))
    assert r.returncode == 2 and "larger than" in r.stderr


# --- show and list on hostile or incomplete files --------------------------------------

def _posted(d: Path) -> str:
    return decide.post(body(), d)


def test_show_answer_without_audit_record_is_not_verified(tmp_path):
    did = _posted(tmp_path)
    answer_files(tmp_path, did, audit=False)
    r = run(tmp_path, "show", did)
    assert r.returncode == decide.NOT_VERIFIED
    assert "answer not verified" in r.stdout and "answer not verified" in r.stderr
    assert "answer: a by" not in r.stdout


def test_show_audit_record_must_match(tmp_path):
    did = _posted(tmp_path)
    ans = answer_files(tmp_path, did, audit=False)
    with open(tmp_path / schema.AUDIT_FILE, "a") as f:  # same answer, another option / identity / time
        for k, v in (("option", "b"), ("identity", "x@y.test"), ("at", "2026-11-11T12:00:01+00:00")):
            f.write(json.dumps(schema.audit_record({**ans, k: v})) + "\n")
        f.write("garbage\n")
    assert run(tmp_path, "show", did).returncode == decide.NOT_VERIFIED


@pytest.mark.parametrize("over", [{"option": "zz"}, {"id": "20990101-000000-000000"}, {"extra": 1}])
def test_show_malformed_answer_is_not_verified(tmp_path, over):
    did = _posted(tmp_path)
    answer_files(tmp_path, did, **over)
    assert run(tmp_path, "show", did).returncode == decide.NOT_VERIFIED


@pytest.mark.parametrize("bad", ["../x", "x", "20261111-120000-ABCDEF", "20261111-120000-abcdef/../y", ""])
def test_show_bad_id(tmp_path, bad):
    r = run(tmp_path, "show", bad)
    assert r.returncode == 2 and "bad decision id" in r.stderr


def test_show_unknown_id(tmp_path):
    r = run(tmp_path, "show", "20261111-120000-abcdef")
    assert r.returncode == 2 and "no decision" in r.stderr


def test_list_skips_malformed_oversized_and_linked_files(tmp_path):
    good = _posted(tmp_path)
    (tmp_path / "20261111-000001-000001.json").write_text("{nope")
    big = {**body(), "id": "20261111-000002-000002", "created": "2026-11-11T00:00:02+00:00",
           "context": "x" * schema.MAX_FILE}
    write_json(tmp_path / "20261111-000002-000002.json", big)
    write_json(tmp_path / "20261111-000003-000003.json", {**body(), "id": "20261111-000009-000009",
                                                          "created": "2026-11-11T00:00:03+00:00"})
    outside = tmp_path.parent / "outside.json"
    write_json(outside, {**body(), "id": "20261111-000004-000004", "created": "2026-11-11T00:00:04+00:00"})
    (tmp_path / "20261111-000004-000004.json").symlink_to(outside)
    os.mkfifo(tmp_path / "20261111-000005-000005.json")
    items, skipped = decide.listing(tmp_path)
    assert [s["id"] for s in items] == [good] and skipped == 5
    r = run(tmp_path, "show", "20261111-000002-000002")
    assert r.returncode == 2 and "larger than" in r.stderr


# --- one resolver -----------------------------------------------------------------------

def test_the_command_and_the_backend_resolve_the_same_directory(tmp_path, monkeypatch):
    cfg = tmp_path / "panescope.toml"
    cfg.write_text(f'[paths]\nstate_dir = "{tmp_path / "state"}"\n')
    monkeypatch.setenv("PANESCOPE_CONFIG", str(cfg))
    config.reload()
    try:
        assert decide.decisions_dir() == schema.decisions_dir() == tmp_path / "state" / "decisions"
        did = decide.post(body(), decide.decisions_dir())
        assert store.get(did)["status"] == "open"  # the backend's store finds what the tool wrote
        cfg.write_text("")
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
        config.reload()
        assert decide.decisions_dir() == schema.decisions_dir() == tmp_path / "xdg" / "panescope" / "decisions"
    finally:
        config.reload()


# --- types, surrogates, invisible characters ----------------------------------------------------------

def _opts(label_a: str = "First", plus: str = "quick") -> list:
    return [{"key": "a", "label": label_a, "pluses": [plus], "minuses": []},
            {"key": "b", "label": "Second", "pluses": [], "minuses": ["slow"]}]


@pytest.mark.parametrize("bad, msg", [
    (body(recommendation=["a"]), "recommendation"),
    (body(recommendation={"a": 1}), "recommendation"),
    (body(recommendation=None), "recommendation"),
    (body(question="q\ud800"), "surrogate"),
    (body(options=_opts(plus="\udfff")), "surrogate"),
    (body(options=_opts(label_a="Fi\u202erst")), "invisible"),
    (body(why="\u2066x\u2069"), "invisible"),
    (body(context="a\u200bb"), "invisible"),
    (body(question="a\u200eb"), "invisible"),
    (body(why_otherwise="\ufeffx"), "invisible"),
    (body(asked_by={"phase": "p\u202d", "step": "1"}), "invisible"),
])
def test_post_refuses_bad_types_surrogates_and_invisible_characters(tmp_path, bad, msg):
    with pytest.raises(schema.Invalid, match=msg):
        decide.post(bad, tmp_path)
    assert not list(tmp_path.iterdir())
    r = run(tmp_path / "cli", "post", "-", stdin=json.dumps(bad))
    assert r.returncode == 2 and "refused" in r.stderr and "Traceback" not in r.stderr, r.stderr


def _hand_written(d: Path, did: str, **over) -> None:
    write_json(d / f"{did}.json", {**body(**over), "id": did, "created": "2026-11-11T00:00:01+00:00"})


@pytest.mark.parametrize("over", [{"recommendation": ["a"]}, {"recommendation": {"a": 1}},
                                  {"question": "q\ud800"}, {"context": "\u202e"}])
def test_list_and_show_skip_a_file_that_crashed_them(tmp_path, over):
    good = _posted(tmp_path)
    bad = "20261111-000001-000001"
    _hand_written(tmp_path, bad, **over)
    r = run(tmp_path, "list")
    assert r.returncode == 0 and good in r.stdout and bad not in r.stdout, r.stderr
    assert f"{bad} skipped" in r.stderr and "Traceback" not in r.stderr
    r = run(tmp_path, "list", "--json")
    assert r.returncode == 0 and [s["id"] for s in json.loads(r.stdout)] == [good]
    r = run(tmp_path, "show", bad)
    assert r.returncode == 2 and "Traceback" not in r.stderr, r.stderr


def test_any_error_on_one_file_is_a_skip(tmp_path, monkeypatch, capsys):
    good = _posted(tmp_path)
    bad = "20261111-000001-000001"
    _hand_written(tmp_path, bad)
    real = schema.load_decision_hashed

    def boom(d, did):
        if did == bad:
            raise TypeError("unexpected")
        return real(d, did)
    monkeypatch.setattr(schema, "load_decision_hashed", boom)
    items, skipped = decide.listing(tmp_path)
    assert [s["id"] for s in items] == [good] and skipped == 1
    assert cli_main(["decide", "--dir", str(tmp_path), "show", bad]) == 2
    assert cli_main(["decide", "--dir", str(tmp_path), "list"]) == 0
    assert f"{bad} skipped" in capsys.readouterr().err


def test_show_answer_carries_the_label_and_the_hash(tmp_path):
    did = _posted(tmp_path)
    answer_files(tmp_path, did, "b")
    r = run(tmp_path, "show", did)
    assert r.returncode == 0, r.stderr
    assert "answer: b (Second) by op@example.test" in r.stdout


def test_show_decision_changed_after_the_answer_is_not_verified(tmp_path):
    did = _posted(tmp_path)
    answer_files(tmp_path, did)
    assert run(tmp_path, "show", did).returncode == 0
    f = tmp_path / f"{did}.json"
    dec = json.loads(f.read_text())
    dec["options"][0]["label"] = "Something else"
    f.write_text(json.dumps(dec))
    r = run(tmp_path, "show", did)
    assert r.returncode == decide.NOT_VERIFIED
    assert "changed" in r.stderr and "answer: a" not in r.stdout


def test_show_answer_without_the_new_fields_is_not_verified(tmp_path):
    did = _posted(tmp_path)
    ans = {"id": did, "option": "a", "comment": "", "identity": "op@example.test", "at": "2026-11-11T12:00:00+00:00"}
    write_json(tmp_path / f"{did}.answer.json", ans)
    with open(tmp_path / schema.AUDIT_FILE, "a") as fh:
        fh.write(json.dumps({"action": schema.AUDIT_ACTION, **{k: ans[k] for k in ("id", "option", "identity", "at")}})
                 + "\n")
    assert run(tmp_path, "show", did).returncode == decide.NOT_VERIFIED


# --- kinds and withdraw -------------------------------------------------------------

RISK = {"accepted": "2025-03-04: a shared demo login", "could_affect": "the demo board", "protected_by": "the demo holds no data"}


def flag_body(**over) -> dict:
    b = {"kind": "flag", "asked_by": {"phase": "tooling", "step": "14"}, "chosen": "Flags apart", "why": "asked"}
    b.update(over)
    return b


def objection_files(d: Path, did: str, *, audit: bool = True, **over) -> dict:
    """What the backend's objection route writes."""
    ans = {"id": did, "objection": True, "decision_sha256": sha(d, did), "comment": "no, not that",
           "identity": "op@example.test", "at": "2026-11-12T12:00:00+00:00", **over}
    write_json(d / f"{did}.answer.json", ans)
    if audit:
        with open(d / schema.AUDIT_FILE, "a") as f:
            f.write(json.dumps(schema.audit_record(ans)) + "\n")
    return ans


def test_post_list_show_the_kinds(tmp_path):
    d = tmp_path / "dec"
    ids = {}
    for kind, b in (("decision", body()), ("risk", body(kind="risk", **RISK)), ("flag", flag_body())):
        r = run(d, "post", "-", stdin=json.dumps(b))
        assert r.returncode == 0, r.stderr
        ids[kind] = r.stdout.strip()
    assert "kind" not in json.loads((d / f"{ids['decision']}.json").read_text())  # unchanged format
    r = run(d, "list")
    lines = {ln.split()[0]: ln for ln in r.stdout.splitlines()}
    assert "decision" in lines[ids["decision"]] and "risk" in lines[ids["risk"]]
    assert "flag" in lines[ids["flag"]] and "open" in lines[ids["flag"]] and "Flags apart" in lines[ids["flag"]]
    r = run(d, "show", ids["risk"])
    assert r.returncode == 0 and "accepted: 2025-03-04: a shared demo login" in r.stdout and "kind: risk" in r.stdout
    r = run(d, "show", ids["flag"])
    assert r.returncode == 0 and "chosen: Flags apart" in r.stdout and "expires" in r.stdout


@pytest.mark.parametrize("bad, msg", [
    (flag_body(options=[]), "unknown"), (flag_body(recommendation="a"), "unknown"), (flag_body(question="q"), "unknown"),
    (flag_body(chosen=""), "chosen"), (flag_body(why=" "), "why"), (body(kind="note"), "kind"),
    (body(kind="risk"), "missing"), (body(**RISK), "unknown"), (flag_body(objection=True), "answer fields"),
])
def test_post_refuses_bad_kinds(tmp_path, bad, msg):
    with pytest.raises(schema.Invalid, match=msg):
        decide.post(bad, tmp_path)
    assert not list(tmp_path.iterdir())


def test_show_flag_objection_verified_or_not(tmp_path):
    did = decide.post(flag_body(), tmp_path)
    objection_files(tmp_path, did)
    r = run(tmp_path, "show", did)
    assert r.returncode == 0, r.stderr
    assert "[objected]" in r.stdout and "objection by op@example.test at 2026-11-12T12:00:00+00:00" in r.stdout
    assert "comment: no, not that" in r.stdout
    assert "objected" in run(tmp_path, "list").stdout
    (tmp_path / schema.AUDIT_FILE).unlink()
    r = run(tmp_path, "show", did)
    assert r.returncode == decide.NOT_VERIFIED and "not verified" in r.stderr and "objection by" not in r.stdout


def test_an_answer_shaped_file_on_a_flag_is_not_verified(tmp_path):
    did = decide.post(flag_body(), tmp_path)
    answer_files(tmp_path, did)
    assert run(tmp_path, "show", did).returncode == decide.NOT_VERIFIED


def test_old_flag_shows_expired(tmp_path):
    did = "20261020-120000-0a0b0c"
    write_json(tmp_path / f"{did}.json", {**flag_body(), "id": did, "created": "2026-10-20T12:00:00+00:00"})
    r = run(tmp_path, "list", "--all")  # a file without a folder
    assert r.returncode == 0 and "expired" in r.stdout
    r = run(tmp_path, "show", did)
    assert r.returncode == 0 and "[expired]" in r.stdout and "accepted" in r.stdout


def test_flag_dated_in_the_future_is_skipped_never_expired(tmp_path):
    did = "20991020-120000-0a0b0c"
    write_json(tmp_path / f"{did}.json", {**flag_body(), "id": did, "created": "2099-10-20T12:00:00+00:00"})
    r = run(tmp_path, "list")
    assert did not in r.stdout and "future" in r.stderr
    r = run(tmp_path, "show", did)
    assert r.returncode == 2 and "future" in r.stderr and "expired" not in r.stdout


def test_withdraw(tmp_path):
    a, b = decide.post(body(), tmp_path), decide.post(flag_body(), tmp_path)
    before = (tmp_path / f"{a}.json").read_bytes()
    r = run(tmp_path, "withdraw", a)
    assert r.returncode == 0, r.stderr
    assert not (tmp_path / f"{a}.json").exists()
    moved = tmp_path / "withdrawn" / f"{a}.json"
    assert moved.read_bytes() == before and (tmp_path / "withdrawn").stat().st_mode & 0o777 == 0o700
    assert a not in run(tmp_path, "list").stdout and b in run(tmp_path, "list").stdout
    assert store.list_decisions(tmp_path)["decisions"] == []
    assert run(tmp_path, "show", a).returncode == 2
    r = run(tmp_path, "withdraw", a)
    assert r.returncode == 2 and "no decision" in r.stderr
    assert run(tmp_path, "withdraw", b).returncode == 0  # an open flag can be withdrawn too


def test_withdraw_refused_once_answered_or_objected(tmp_path):
    a, b = decide.post(body(), tmp_path), decide.post(flag_body(), tmp_path)
    answer_files(tmp_path, a)
    objection_files(tmp_path, b, audit=False)  # even an unverified one: a file is there
    for did in (a, b):
        r = run(tmp_path, "withdraw", did)
        assert r.returncode == 2 and "answered or objected" in r.stderr
        assert (tmp_path / f"{did}.json").exists()
    assert not (tmp_path / "withdrawn").exists()  # a refusal leaves the directory as it found it


def test_withdraw_never_overwrites(tmp_path):
    a = decide.post(body(), tmp_path)
    (tmp_path / "withdrawn").mkdir()
    (tmp_path / "withdrawn" / f"{a}.json").write_text("older")
    r = run(tmp_path, "withdraw", a)
    assert r.returncode == 2 and "already" in r.stderr
    assert (tmp_path / "withdrawn" / f"{a}.json").read_text() == "older" and (tmp_path / f"{a}.json").exists()


@pytest.mark.parametrize("bad", ["../x", "x", "20261111-120000-ABCDEF", "withdrawn/20261111-120000-abcdef", ""])
def test_withdraw_bad_id(tmp_path, bad):
    decide.post(body(), tmp_path)
    r = run(tmp_path, "withdraw", bad)
    assert r.returncode == 2 and "bad decision id" in r.stderr
    assert not (tmp_path / "withdrawn").exists()


def test_withdraw_waits_for_the_backend_lock(tmp_path):
    """An answer being written holds the directory lock; a withdraw meanwhile waits, then refuses."""
    import threading
    a = decide.post(body(), tmp_path)
    got = {}
    with schema.locked(tmp_path):
        t = threading.Thread(target=lambda: got.update(rc=cli_main(["decide", "--dir", str(tmp_path), "withdraw", a])))
        t.start()
        t.join(0.5)
        assert t.is_alive()  # blocked on the lock
        answer_files(tmp_path, a)
    t.join(10)
    assert got["rc"] == 2 and (tmp_path / f"{a}.json").exists()


# --- the installed command: config, no push, no answer writer ------------------------------------

def test_the_command_finds_the_state_dir_from_the_config(tmp_path):
    """No --dir: the instance's config names the state dir, as for every other command."""
    cfg = tmp_path / "panescope.toml"
    cfg.write_text(f'[paths]\nstate_dir = "{tmp_path / "state"}"\n')
    env = {**os.environ, "PANESCOPE_CONFIG": str(cfg)}

    def px(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-m", "panescope.cli", "decide", *args], input=stdin, cwd=BACKEND,
                              capture_output=True, text=True, timeout=60, env=env)
    r = px("post", "-", stdin=json.dumps(body()))
    assert r.returncode == 0, r.stderr
    did = r.stdout.strip()
    d = tmp_path / "state" / "decisions"
    assert (d / f"{did}.json").exists()
    answer_files(d, did, "b")
    r = px("show", did)
    assert r.returncode == 0 and "answer: b (Second) by op@example.test" in r.stdout, r.stderr
    r = px("list", "--open")
    assert r.returncode == 0 and did not in r.stdout
    (d / schema.AUDIT_FILE).unlink()
    assert px("show", did).returncode == decide.NOT_VERIFIED


def test_the_product_command_has_no_push(tmp_path):
    src = (BACKEND / "panescope" / "cli" / "decide.py").read_text().lower()
    for word in ("ntfy", "topic", "urllib", "socket", "http.client", "requests"):
        assert word not in src, word
    assert run(tmp_path, "post", "-", "--no-push", stdin=json.dumps(body())).returncode == 2
    assert run(tmp_path, "push-setup").returncode == 2
    assert not tmp_path.exists() or not any(tmp_path.glob("*.json"))


def test_the_command_has_no_answer_write_path():
    """Importing the command pulls in the shared schema only, never the backend's answer writer."""
    code = ("import sys, panescope.cli.decide as t; "
            "print('panescope.decisions.store' in sys.modules, any('answer' in n for n in dir(t)))")
    r = subprocess.run([sys.executable, "-c", code], cwd=BACKEND, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["False", "False"]


def test_panescope_help_names_decide(capsys):
    with pytest.raises(SystemExit):
        cli_main(["--help"])
    assert "decide" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli_main(["decide", "--help"])
    out = capsys.readouterr().out
    assert all(w in out for w in ("post", "list", "show", "withdraw")) and "push" not in out


def test_unreadable_directory_and_bad_config_are_one_line_exit_2(tmp_path, monkeypatch, capsys):
    """No traceback for a --dir that is a file, or for a config that is missing."""
    from panescope.cli import decide
    f = tmp_path / "a-file"
    f.write_text("x")
    args = decide.argparse.Namespace(dir=f, decide_cmd="list", open=False, json=False)
    assert decide.run(args) == 2
    assert "decide:" in capsys.readouterr().err
    monkeypatch.setenv("PANESCOPE_CONFIG", str(tmp_path / "missing.toml"))
    config.reload()  # the parsed toml is cached; without this the test passed only after another test's reload
    args = decide.argparse.Namespace(dir=None, decide_cmd="list", open=False, json=False)
    assert decide.run(args) == 2
    assert "decide:" in capsys.readouterr().err
