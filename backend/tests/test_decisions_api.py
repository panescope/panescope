"""Decisions REST: list, read, the answer route and its audit.

Decision files are written here by hand, as an agent's ``panescope decide post`` would (the command is
tested in ``test_cli_decide.py``). The gate itself is covered by ``test_route_security.py``.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from panescope import config
from panescope.config import Settings
from panescope.decisions import schema, store
from panescope.main import create_app
from tests.conftest import ORIGIN, SECRET

ID = "20261111-120000-abcdef"
ID2 = "20261111-130000-012345"
WHO = "op@example.test"
H = {"X-Panescope-Secret": SECRET, "X-Auth-Email": WHO}
POST_H = {**H, "Origin": ORIGIN, "Content-Type": "application/json"}


def decision(did: str = ID, **over) -> dict:
    d = {"id": did, "created": "2026-11-11T12:00:00+00:00", "asked_by": {"phase": "tooling", "step": "4"},
         "question": "Which one?", "context": "<b>not html</b>",
         "options": [{"key": "a", "label": "First", "pluses": ["quick"], "minuses": []},
                     {"key": "b", "label": "Second", "pluses": [], "minuses": ["slow"]}],
         "recommendation": "a", "why": "quicker", "why_otherwise": "if slow is fine"}
    d.update(over)
    return d


@pytest.fixture
def ddir(tmp_path, monkeypatch) -> Path:
    cfg = tmp_path / "panescope.toml"
    cfg.write_text(f'[paths]\nstate_dir = "{tmp_path / "state"}"\n')
    monkeypatch.setenv("PANESCOPE_CONFIG", str(cfg))
    config.reload()
    d = tmp_path / "state" / "decisions"
    d.mkdir(parents=True)
    yield d
    config.reload()


@pytest.fixture
def api(ddir) -> TestClient:
    return TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN)))


def put(d: Path, obj, did: str = ID) -> None:
    (d / f"{did}.json").write_text(json.dumps(obj))


def answer(api: TestClient, did: str = ID, **body):
    return api.post(f"/api/decisions/{did}/answer", headers=POST_H, json={"option": "a", **body})


def test_list_get_answer_round_trip(api, ddir, caplog):
    put(ddir, decision())
    put(ddir, decision(ID2), ID2)
    r = api.get("/api/decisions", headers=H)
    assert r.status_code == 200
    assert r.json()["open"] == 2 and [x["id"] for x in r.json()["decisions"]] == [ID2, ID]
    r = api.get(f"/api/decisions/{ID}", headers=H)
    assert r.status_code == 200 and r.json()["status"] == "open" and r.json()["answer"] is None
    assert r.json()["context"] == "<b>not html</b>"  # returned as data; the page renders text
    with caplog.at_level(logging.INFO, logger="panescope.audit"):
        r = answer(api, comment="secret-ish words")
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["status"] == "answered"
    assert got["answer"]["option"] == "a" and got["answer"]["identity"] == WHO
    assert got["answer"]["comment"] == "secret-ish words"
    on_disk = json.loads((ddir / f"{ID}.answer.json").read_text())
    assert on_disk == got["answer"] and (ddir / f"{ID}.answer.json").stat().st_mode & 0o777 == 0o600
    recs = [json.loads(x) for x in (ddir / schema.AUDIT_FILE).read_text().splitlines()]
    assert recs == [{"action": "decisions.answer", "id": ID, "option": "a", "label": "First",
                     "decision_sha256": _sha(ddir), "identity": WHO, "at": got["answer"]["at"]}]
    lines = [r.getMessage() for r in caplog.records if r.name == "panescope.audit"]
    assert any(m.startswith(f"{WHO} decisions.answer ") and ID in m for m in lines), lines
    assert not any("secret-ish" in m for m in caplog.messages)  # P56: no comment text in the log
    r = api.get("/api/decisions", headers=H)
    assert r.json()["open"] == 1
    assert [x["id"] for x in r.json()["decisions"]] == [ID2, ID]  # open first
    assert r.json()["decisions"][1]["answer"] == {"option": "a", "label": got["answer"]["label"], "identity": WHO,
                                                 "at": got["answer"]["at"]}
    assert not [p.name for p in ddir.iterdir() if p.name.endswith(".tmp")]


def test_double_answer_is_refused(api, ddir):
    put(ddir, decision())
    assert answer(api).status_code == 200
    first = (ddir / f"{ID}.answer.json").read_bytes()
    r = answer(api, option="b")
    assert r.status_code == 409
    assert (ddir / f"{ID}.answer.json").read_bytes() == first
    assert len((ddir / schema.AUDIT_FILE).read_text().splitlines()) == 1


def test_answer_file_appearing_in_a_race_is_refused(ddir):
    """The final link is exclusive: an answer file that appears after the check is never replaced."""
    put(ddir, decision())
    real_link = os.link

    def racing_link(src, dst):
        Path(dst).write_text("{}")
        real_link(src, dst)
    import panescope.decisions.store as st
    orig = st.os.link
    st.os.link = racing_link
    try:
        with pytest.raises(store.AlreadyAnswered):
            store.answer(ID, "a", "", WHO, ddir)
    finally:
        st.os.link = orig
    assert (ddir / f"{ID}.answer.json").read_text() == "{}"


@pytest.mark.parametrize("opt", ["c", "A", "", "a ", "../a", "x" * 33])
def test_option_not_posted(api, ddir, opt):
    put(ddir, decision())
    r = answer(api, option=opt)
    assert r.status_code == 422
    assert not (ddir / f"{ID}.answer.json").exists() and not (ddir / schema.AUDIT_FILE).exists()


def test_comment_cap(api, ddir):
    put(ddir, decision())
    put(ddir, decision(ID2), ID2)
    r = answer(api, comment="x" * (schema.COMMENT_MAX + 1))
    assert r.status_code == 422 and not (ddir / f"{ID}.answer.json").exists()
    r = answer(api, comment="a\x00b")
    assert r.status_code == 422
    assert answer(api, ID2, comment="é" * schema.COMMENT_MAX).status_code == 200


@pytest.mark.parametrize("body", [{"comment": "x"}, {"option": "a", "identity": "forged@x"},
                                  {"option": "a", "at": "2020-01-01T00:00:00+00:00"}, {"option": 1}])
def test_answer_body_is_strict(api, ddir, body):
    put(ddir, decision())
    r = api.post(f"/api/decisions/{ID}/answer", headers=POST_H, json=body)
    assert r.status_code == 422 and not (ddir / f"{ID}.answer.json").exists()


@pytest.mark.parametrize("bad", ["x", "..", "20261111-120000-ABCDEF", "20261111-120000-abcdef.answer",
                                 "%2e%2e%2f%2e%2e%2fetc", "..%2F" + ID, "20261111-120000-abcdef%00", "a" * 65])
def test_bad_id(api, ddir, bad):
    put(ddir, decision())
    assert api.get(f"/api/decisions/{bad}", headers=H).status_code in (404, 422)
    r = api.post(f"/api/decisions/{bad}/answer", headers=POST_H, json={"option": "a"})
    assert r.status_code in (404, 422)
    assert sorted(p.name for p in ddir.iterdir()) == [f"{ID}.json"]


def test_bad_id_never_reaches_the_filesystem(ddir):
    for bad in ("../../etc/passwd", "audit", f"{ID}/../{ID}", ID + "\n"):
        with pytest.raises(store.NotFound):
            store.get(bad, ddir)
        with pytest.raises(store.NotFound):
            store.answer(bad, "a", "", WHO, ddir)


def test_unknown_id(api, ddir):
    assert api.get(f"/api/decisions/{ID}", headers=H).status_code == 404
    assert answer(api).status_code == 404
    assert list(ddir.iterdir()) == []


def test_no_route_replaces_a_decision(api):
    """Posting has its own route (``test_decisions_post.py``); nothing writes over a decision."""
    r = api.put(f"/api/decisions/{ID}", headers=POST_H, json=decision())
    assert r.status_code == 405
    r = api.post(f"/api/decisions/{ID}", headers=POST_H, json=decision())
    assert r.status_code == 405


def _symlink_out(p: Path) -> None:
    out = p.parent.parent / "elsewhere.json"
    out.write_text(json.dumps(decision()))
    p.symlink_to(out)


@pytest.mark.parametrize("name, make", [
    ("bad json", lambda p: p.write_text("{nope")),
    ("not utf-8", lambda p: p.write_bytes(b"\xff\xfe")),
    ("deep nesting", lambda p: p.write_text("[" * 100000 + "]" * 100000)),
    ("a list", lambda p: p.write_text("[]")),
    ("unknown field", lambda p: p.write_text(json.dumps(decision(extra=1)))),
    ("answer field", lambda p: p.write_text(json.dumps(decision(option="a")))),
    ("id mismatch", lambda p: p.write_text(json.dumps(decision(ID2)))),
    ("bad recommendation", lambda p: p.write_text(json.dumps(decision(recommendation="z")))),
    ("oversized", lambda p: p.write_text(json.dumps(decision(context="x" * schema.MAX_FILE)))),
    ("huge field", lambda p: p.write_text(json.dumps(decision(question="q" * 10000)))),
    ("symlink", lambda p: _symlink_out(p)),
    ("fifo", lambda p: os.mkfifo(p)),
    ("directory", lambda p: p.mkdir()),
])
def test_malformed_decision_file_is_skipped(api, ddir, caplog, name, make):
    make(ddir / f"{ID}.json")
    put(ddir, decision(ID2), ID2)
    with caplog.at_level(logging.WARNING, logger="panescope.decisions"):
        r = api.get("/api/decisions", headers=H)
    assert r.status_code == 200 and [x["id"] for x in r.json()["decisions"]] == [ID2]
    assert any(f"decision {ID} skipped" in m for m in caplog.messages), caplog.messages
    assert api.get(f"/api/decisions/{ID}", headers=H).status_code == 404
    assert answer(api).status_code == 404
    assert not (ddir / f"{ID}.answer.json").exists()


def test_answer_without_audit_record_is_unverified(api, ddir):
    put(ddir, decision())
    forged = {"id": ID, "option": "b", "label": "Second", "decision_sha256": _sha(ddir), "comment": "",
              "identity": WHO, "at": "2026-11-11T12:00:00+00:00"}
    (ddir / f"{ID}.answer.json").write_text(json.dumps(forged))
    r = api.get(f"/api/decisions/{ID}", headers=H)
    assert r.json()["status"] == "unverified"
    lst = api.get("/api/decisions", headers=H).json()
    assert lst["open"] == 0 and lst["decisions"][0]["status"] == "unverified"
    assert answer(api).status_code == 409  # never overwritten
    (ddir / schema.AUDIT_FILE).write_text(json.dumps(schema.audit_record(forged)) + "\n")
    assert api.get(f"/api/decisions/{ID}", headers=H).json()["status"] == "answered"


def test_malformed_answer_file_is_unverified(api, ddir):
    put(ddir, decision())
    (ddir / f"{ID}.answer.json").write_text("{nope")
    r = api.get(f"/api/decisions/{ID}", headers=H)
    assert r.json()["status"] == "unverified" and r.json()["answer"] is None


def test_missing_directory_is_empty(api, ddir):
    ddir.rmdir()
    assert api.get("/api/decisions", headers=H).json() == {"decisions": [], "open": 0, "flags": [], "flags_open": 0}


def test_answer_needs_origin_and_json(api, ddir):
    put(ddir, decision())
    r = api.post(f"/api/decisions/{ID}/answer", headers={**H, "Content-Type": "application/json"},
                 json={"option": "a"})
    assert r.status_code == 403
    r = api.post(f"/api/decisions/{ID}/answer", headers={**H, "Origin": ORIGIN}, content=b"option=a")
    assert r.status_code == 415
    r = api.post(f"/api/decisions/{ID}/answer", headers={**POST_H, "X-Panescope-Secret": "wrong"}, json={"option": "a"})
    assert r.status_code in (401, 403)
    assert not (ddir / f"{ID}.answer.json").exists()


# --- edge cases-------------------------------------------------------

def _raw(p: Path, text: str) -> None:
    p.write_text(text, encoding="utf-8")


@pytest.mark.parametrize("name, make", [
    ("recommendation a list", lambda p: p.write_text(json.dumps(decision(recommendation=["a"])))),
    ("recommendation an object", lambda p: p.write_text(json.dumps(decision(recommendation={"a": 1})))),
    ("lone surrogate", lambda p: _raw(p, json.dumps(decision(question="q\ud800")))),
    ("surrogate in a point", lambda p: _raw(p, json.dumps(decision(
        options=[{"key": "a", "label": "First", "pluses": ["\udfff"], "minuses": []},
                 {"key": "b", "label": "Second", "pluses": [], "minuses": []}])))),
    ("bidi override", lambda p: p.write_text(json.dumps(decision(
        options=[{"key": "a", "label": "Fi‮rst", "pluses": [], "minuses": []},
                 {"key": "b", "label": "Second", "pluses": [], "minuses": []}])))),
    ("bidi isolate", lambda p: p.write_text(json.dumps(decision(why="⁦x⁩")))),
    ("zero width", lambda p: p.write_text(json.dumps(decision(context="a​b")))),
    ("rtl mark", lambda p: p.write_text(json.dumps(decision(question="a‏b")))),
    ("bom", lambda p: p.write_text(json.dumps(decision(why_otherwise="﻿x")))),
])
def test_malformed_decision_file_is_skipped_too(api, ddir, caplog, name, make):
    make(ddir / f"{ID}.json")
    put(ddir, decision(ID2), ID2)
    with caplog.at_level(logging.WARNING, logger="panescope.decisions"):
        r = api.get("/api/decisions", headers=H)
    assert r.status_code == 200 and [x["id"] for x in r.json()["decisions"]] == [ID2]
    assert r.json()["open"] == 1
    assert any(f"decision {ID} skipped" in m for m in caplog.messages), caplog.messages
    assert api.get(f"/api/decisions/{ID}", headers=H).status_code == 404
    assert answer(api).status_code == 404


def test_any_error_in_one_file_skips_that_file_only(api, ddir, caplog, monkeypatch):
    """Backstop: an unexpected exception while reading one file is a skip with a log line."""
    put(ddir, decision())
    put(ddir, decision(ID2), ID2)
    real = schema.load_decision_hashed

    def boom(d, did):
        if did == ID:
            raise TypeError("unexpected")
        return real(d, did)
    monkeypatch.setattr(schema, "load_decision_hashed", boom)
    with caplog.at_level(logging.WARNING, logger="panescope.decisions"):
        r = api.get("/api/decisions", headers=H)
    assert r.status_code == 200 and [x["id"] for x in r.json()["decisions"]] == [ID2]
    assert any(f"decision {ID} skipped" in m for m in caplog.messages), caplog.messages
    assert api.get(f"/api/decisions/{ID}", headers=H).status_code == 404


def test_any_error_in_an_answer_file_is_unverified(api, ddir, monkeypatch):
    put(ddir, decision())
    (ddir / f"{ID}.answer.json").write_text("{}")

    def boom(d, dec):
        raise TypeError("unexpected")
    monkeypatch.setattr(schema, "load_answer", boom)
    r = api.get(f"/api/decisions/{ID}", headers=H)
    assert r.status_code == 200 and r.json()["status"] == "unverified"
    assert api.get("/api/decisions", headers=H).status_code == 200


@pytest.mark.parametrize("raw", [
    b'{"option": "a", "comment": "x\\ud800y"}',
    b'{"option": "a", "comment": "\\udc00"}',
    b'{"option": "a", "comment": "' + b"x" * 4001 + b'\\ud800"}',
    b'{"option": "a\\ud800"}',
    b'{"option": "' + b"a" * 40 + b'\\ud800"}',
    b'{"option": ["\\ud800"]}',
    b'{"option": "a", "extra": "\\ud800"}',
    b'{"option": "a", "comment": ["\\ud800"]}',
    b'["\\ud800"]',
])
def test_surrogates_in_the_answer_body_are_refused_cleanly(ddir, raw):
    put(ddir, decision())
    app = create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.post(f"/api/decisions/{ID}/answer", headers=POST_H, content=raw)
    assert r.status_code == 422, (r.status_code, r.text)
    assert not (ddir / f"{ID}.answer.json").exists() and not (ddir / schema.AUDIT_FILE).exists()


def test_comment_may_carry_format_characters(api, ddir):
    """The bidi and zero-width ban is for agent-written fields; the user's own comment may
    carry a joiner (emoji) and is shown as plain text."""
    put(ddir, decision())
    r = answer(api, comment="ok \U0001F468‍\U0001F4BB")
    assert r.status_code == 200, r.text


def test_unusable_identity_is_refused_and_nothing_recorded(ddir):
    put(ddir, decision())
    app = create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.post(f"/api/decisions/{ID}/answer", headers={**POST_H, "X-Auth-Email": "x" * 321},
                   json={"option": "a"})
    assert r.status_code == 403, (r.status_code, r.text)
    assert not (ddir / f"{ID}.answer.json").exists() and not (ddir / schema.AUDIT_FILE).exists()


@pytest.mark.parametrize("who", ["x" * 321, "a\x01b", "a\nb", "a\x7fb", "a\ud800", "", "a‮b"])
def test_store_refuses_an_unusable_identity(ddir, who):
    put(ddir, decision())
    with pytest.raises(store.BadIdentity):
        store.answer(ID, "a", "", who, ddir)
    assert sorted(p.name for p in ddir.iterdir()) == [f"{ID}.json"]


def _sha(ddir: Path, did: str = ID) -> str:
    import hashlib
    return hashlib.sha256((ddir / f"{did}.json").read_bytes()).hexdigest()


def test_answer_records_the_label_and_the_hash_of_what_was_shown(api, ddir):
    put(ddir, decision())
    r = api.get(f"/api/decisions/{ID}", headers=H)
    assert r.json()["sha256"] == _sha(ddir)
    r = answer(api, option="b", sha256=_sha(ddir))
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["status"] == "answered" and got["sha256"] == _sha(ddir)
    assert got["answer"]["label"] == "Second" and got["answer"]["decision_sha256"] == _sha(ddir)
    rec = json.loads((ddir / schema.AUDIT_FILE).read_text())
    assert rec["label"] == "Second" and rec["decision_sha256"] == _sha(ddir)
    assert json.loads((ddir / f"{ID}.answer.json").read_text()) == got["answer"]


def test_answer_without_a_hash_still_records_the_hash(api, ddir):
    put(ddir, decision())
    r = answer(api)
    assert r.status_code == 200 and r.json()["answer"]["decision_sha256"] == _sha(ddir)


@pytest.mark.parametrize("sent, code", [("0" * 64, 409), ("x", 422), ("A" * 64, 422), ("0" * 65, 422)])
def test_answer_with_a_hash_that_does_not_match_is_refused(api, ddir, sent, code):
    put(ddir, decision())
    r = answer(api, sha256=sent)
    assert r.status_code == code, r.text
    if code == 409:
        assert "reload" in r.json()["detail"]
    assert not (ddir / f"{ID}.answer.json").exists() and not (ddir / schema.AUDIT_FILE).exists()


def test_decision_rewritten_between_load_and_answer_is_refused(api, ddir):
    put(ddir, decision())
    seen = api.get(f"/api/decisions/{ID}", headers=H).json()["sha256"]
    put(ddir, decision(recommendation="b"))  # an agent rewrites the file
    r = answer(api, sha256=seen)
    assert r.status_code == 409 and "reload" in r.json()["detail"]
    assert not (ddir / f"{ID}.answer.json").exists() and not (ddir / schema.AUDIT_FILE).exists()


def test_decision_rewritten_after_the_answer_is_unverified(api, ddir):
    put(ddir, decision())
    assert answer(api).status_code == 200
    assert api.get(f"/api/decisions/{ID}", headers=H).json()["status"] == "answered"
    put(ddir, decision(options=[{"key": "a", "label": "Something else", "pluses": [], "minuses": []},
                                {"key": "b", "label": "Second", "pluses": [], "minuses": []}]))
    assert api.get(f"/api/decisions/{ID}", headers=H).json()["status"] == "unverified"
    assert api.get("/api/decisions", headers=H).json()["decisions"][0]["status"] == "unverified"
