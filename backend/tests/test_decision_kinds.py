"""Kinds on the decision page: ``decision`` (the default), ``risk``
and ``flag``; the objection route; expiry; counting. The format tests run on the shared schema;
the route tests on files written by hand, as ``panescope decide post`` would."""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from panescope.config import Settings
from panescope.decisions import schema, store
from panescope.main import create_app
from tests.conftest import ORIGIN, SECRET
from tests.test_decisions_api import H, ID, ID2, POST_H, WHO, decision, put

ID3 = "20261111-140000-0a0b0c"
ID4 = "20261111-150000-0d0e0f"
RISK_FIELDS = {"accepted": "2025-03-04: a shared demo login for the trade fair", "could_affect": "the demo board",
               "protected_by": "the demo holds no data and is wiped each night"}


def ago(**kw) -> str:
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat(timespec="seconds")


def risk(did: str = ID, **over) -> dict:
    return decision(did, kind="risk", **{**RISK_FIELDS, **over})


def flag(did: str = ID3, **over) -> dict:
    f = {"id": did, "created": ago(days=1), "kind": "flag", "asked_by": {"phase": "tooling", "step": "14"},
         "chosen": "Flags live in their own group", "why": "asked for in the last review"}
    f.update(over)
    return f


@pytest.fixture
def api(ddir) -> TestClient:
    return TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN)))


@pytest.fixture
def ddir(tmp_path, monkeypatch):
    from panescope import config
    cfg = tmp_path / "panescope.toml"
    cfg.write_text(f'[paths]\nstate_dir = "{tmp_path / "state"}"\n')
    monkeypatch.setenv("PANESCOPE_CONFIG", str(cfg))
    config.reload()
    d = tmp_path / "state" / "decisions"
    d.mkdir(parents=True)
    yield d
    config.reload()


def putf(d: Path, f: dict) -> None:
    put(d, f, f["id"])


def sha(d: Path, did: str) -> str:
    return hashlib.sha256((d / f"{did}.json").read_bytes()).hexdigest()


def obj(api: TestClient, did: str = ID3, **body):
    return api.post(f"/api/decisions/{did}/object", headers=POST_H, json=body)


# --- the format -------------------------------------------------------------------------

def test_kind_absent_is_a_decision_and_the_bytes_are_untouched(ddir):
    put(ddir, decision())
    before = (ddir / f"{ID}.json").read_bytes()
    got = store.get(ID, ddir)
    assert got["kind"] == "decision" and got["sha256"] == hashlib.sha256(before).hexdigest()
    assert (ddir / f"{ID}.json").read_bytes() == before
    schema.validate_decision(decision(kind="decision"), ID)


@pytest.mark.parametrize("bad", ["Flag", "note", "", None, 1, ["flag"]])
def test_unknown_kind_is_refused(bad):
    with pytest.raises(schema.Invalid, match="kind"):
        schema.validate_decision(decision(kind=bad), ID)


def test_risk_needs_its_three_fields():
    schema.validate_decision(risk(), ID)
    for k in RISK_FIELDS:
        r = risk()
        del r[k]
        with pytest.raises(schema.Invalid, match=k):
            schema.validate_decision(r, ID)
        with pytest.raises(schema.Invalid, match=k):
            schema.validate_decision(risk(**{k: "  "}), ID)
        with pytest.raises(schema.Invalid, match=k):
            schema.validate_decision(risk(**{k: "x" * (schema.RISK_FIELD_MAX + 1)}), ID)
        with pytest.raises(schema.Invalid, match=k):
            schema.validate_decision(risk(**{k: "a‮b"}), ID)
    with pytest.raises(schema.Invalid, match="unknown"):  # the risk fields belong to risks only
        schema.validate_decision(decision(**RISK_FIELDS), ID)


@pytest.mark.parametrize("over", [
    {"options": []}, {"recommendation": "a"}, {"question": "q"}, {"context": "c"}, {"why_otherwise": "w"},
    {"accepted": "x"}, {"option": "a"}, {"extra": 1},
])
def test_a_flag_carries_nothing_else(over):
    with pytest.raises(schema.Invalid):
        schema.validate_decision(flag(**over), ID3)


@pytest.mark.parametrize("over, msg", [
    ({"chosen": " "}, "chosen"), ({"chosen": "x" * (schema.QUESTION_MAX + 1)}, "chosen"),
    ({"why": ""}, "why"), ({"why": "a\x00b"}, "why"), ({"chosen": "a​b"}, "chosen"),
    ({"created": "yesterday"}, "created"), ({"created": "2026-11-11T12:00:00"}, "created"),
    ({"created": ago(minutes=-30)}, "future"),
])
def test_flag_fields_are_checked(over, msg):
    with pytest.raises(schema.Invalid, match=msg):
        schema.validate_decision(flag(**over), ID3)


def test_post_accepts_the_kinds_and_refuses_set_fields():
    schema.validate_post({k: v for k, v in flag().items() if k not in ("id", "created")})
    schema.validate_post({k: v for k, v in risk().items() if k not in ("id", "created")})
    with pytest.raises(schema.Invalid, match="set when it is posted"):
        schema.validate_post(flag())


# --- the list ---------------------------------------------------------------------------

def test_list_counts_decisions_and_risks_and_reports_flags_apart(api, ddir):
    put(ddir, decision())
    put(ddir, risk(ID2), ID2)
    putf(ddir, flag())
    f4 = flag(ID4)   # one clock read: a second flag(ID4) may land in the next second
    putf(ddir, f4)
    r = api.get("/api/decisions", headers=H).json()
    assert r["open"] == 2 and r["flags_open"] == 2
    assert {(x["id"], x["kind"]) for x in r["decisions"]} == {(ID, "decision"), (ID2, "risk")}
    assert [x["id"] for x in r["flags"]] == [ID4, ID3]
    f = r["flags"][0]
    assert f["status"] == "open" and f["chosen"] == flag()["chosen"] and f["why"] == flag()["why"]
    assert f["sha256"] == sha(ddir, ID4) and f["objection"] is None
    assert datetime.fromisoformat(f["expires"]) == datetime.fromisoformat(f4["created"]) + timedelta(days=15)
    g = api.get(f"/api/decisions/{ID2}", headers=H).json()
    assert g["kind"] == "risk" and all(g[k] == v for k, v in RISK_FIELDS.items())


def test_expired_flag_is_not_listed_and_cannot_be_objected(api, ddir):
    putf(ddir, flag(created=ago(days=15, seconds=1)))
    putf(ddir, flag(ID4, created=ago(days=14, hours=23)))
    r = api.get("/api/decisions", headers=H).json()
    assert [x["id"] for x in r["flags"]] == [ID4] and r["flags_open"] == 1
    assert api.get(f"/api/decisions/{ID3}", headers=H).json()["status"] == "expired"
    res = obj(api)
    assert res.status_code == 409 and "expired" in res.json()["detail"]
    assert sorted(p.name for p in ddir.iterdir()) == sorted([f"{ID3}.json", f"{ID4}.json"])  # nothing deleted


def test_flag_created_in_the_future_is_skipped_and_never_expires(api, ddir, caplog):
    putf(ddir, flag(created=ago(days=-20)))
    with caplog.at_level(logging.WARNING, logger="panescope.decisions"):
        r = api.get("/api/decisions", headers=H).json()
    assert r["flags"] == [] and r["flags_open"] == 0
    assert any(f"decision {ID3} skipped" in m and "future" in m for m in caplog.messages)
    assert api.get(f"/api/decisions/{ID3}", headers=H).status_code == 404
    assert obj(api).status_code == 404


# --- the objection ----------------------------------------------------------------------

def test_objection_round_trip(api, ddir, caplog):
    putf(ddir, flag())
    with caplog.at_level(logging.INFO, logger="panescope.audit"):
        r = obj(api, comment="secret-ish words", sha256=sha(ddir, ID3))
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["status"] == "objected" and got["objection"]["identity"] == WHO
    assert got["objection"]["comment"] == "secret-ish words"
    on_disk = json.loads((ddir / f"{ID3}.answer.json").read_text())
    assert on_disk == got["objection"] and on_disk["decision_sha256"] == sha(ddir, ID3)
    recs = [json.loads(x) for x in (ddir / schema.AUDIT_FILE).read_text().splitlines()]
    assert recs == [{"action": "decisions.object", "id": ID3, "decision_sha256": sha(ddir, ID3),
                     "identity": WHO, "at": on_disk["at"]}]
    lines = [r.getMessage() for r in caplog.records if r.name == "panescope.audit"]
    assert any(m.startswith(f"{WHO} decisions.object ") and ID3 in m for m in lines), lines
    assert not any("secret-ish" in m for m in caplog.messages)
    lst = api.get("/api/decisions", headers=H).json()
    assert lst["flags_open"] == 0 and lst["flags"][0]["status"] == "objected"
    assert lst["flags"][0]["objection"] == {"identity": WHO, "at": on_disk["at"]}
    assert obj(api).status_code == 409  # final
    assert len((ddir / schema.AUDIT_FILE).read_text().splitlines()) == 1


def test_objected_flag_stays_listed_after_fifteen_days(api, ddir):
    putf(ddir, flag(created=ago(days=14)))
    assert obj(api).status_code == 200
    f = ddir / f"{ID3}.json"
    # the clock moves on: the same bytes, judged 2 days later
    real = schema._now
    schema._now = lambda: real() + timedelta(days=2)
    try:
        lst = api.get("/api/decisions", headers=H).json()
    finally:
        schema._now = real
    assert [x["status"] for x in lst["flags"]] == ["objected"] and f.exists()


def test_answer_to_a_flag_and_objection_to_a_decision_are_refused(api, ddir):
    putf(ddir, flag())
    put(ddir, decision())
    put(ddir, risk(ID2), ID2)
    r = api.post(f"/api/decisions/{ID3}/answer", headers=POST_H, json={"option": "a"})
    assert r.status_code == 422 and "flag" in r.json()["detail"]
    for did in (ID, ID2):
        r = obj(api, did)
        assert r.status_code == 422 and "flag" in r.json()["detail"]
    assert sorted(p.name for p in ddir.iterdir()) == sorted(f"{x}.json" for x in (ID, ID2, ID3))
    assert api.post(f"/api/decisions/{ID2}/answer", headers=POST_H, json={"option": "a"}).status_code == 200


@pytest.mark.parametrize("body", [{"option": "a"}, {"comment": 1}, {"comment": "x" * 4001}, {"comment": "a\x00b"},
                                  {"identity": "forged"}, {"sha256": "x"}])
def test_objection_body_is_strict(api, ddir, body):
    putf(ddir, flag())
    assert obj(api, **body).status_code == 422
    assert not (ddir / f"{ID3}.answer.json").exists() and not (ddir / schema.AUDIT_FILE).exists()


def test_objection_tied_to_the_hash(api, ddir):
    putf(ddir, flag())
    seen = sha(ddir, ID3)
    putf(ddir, flag(why="rewritten"))
    r = obj(api, sha256=seen)
    assert r.status_code == 409 and "reload" in r.json()["detail"]
    assert obj(api).status_code == 200
    putf(ddir, flag(why="rewritten again"))
    assert api.get(f"/api/decisions/{ID3}", headers=H).json()["status"] == "unverified"


def test_objection_needs_the_gate(api, ddir):
    putf(ddir, flag())
    r = api.post(f"/api/decisions/{ID3}/object", headers={**H, "Content-Type": "application/json"}, json={})
    assert r.status_code == 403
    r = api.post(f"/api/decisions/{ID3}/object", headers={**POST_H, "X-Panescope-Secret": "no"}, json={})
    assert r.status_code in (401, 403)
    assert not (ddir / f"{ID3}.answer.json").exists()


@pytest.mark.parametrize("bad", ["x", "..", "..%2F" + ID3, "a" * 65])
def test_objection_bad_id(api, ddir, bad):
    putf(ddir, flag())
    assert obj(api, bad).status_code in (404, 422)
    assert sorted(p.name for p in ddir.iterdir()) == [f"{ID3}.json"]


def test_forged_objection_is_unverified_and_counts_nowhere(api, ddir):
    putf(ddir, flag())
    forged = {"id": ID3, "objection": True, "decision_sha256": sha(ddir, ID3), "comment": "", "identity": WHO,
              "at": ago(seconds=1)}
    (ddir / f"{ID3}.answer.json").write_text(json.dumps(forged))
    assert api.get(f"/api/decisions/{ID3}", headers=H).json()["status"] == "unverified"
    assert obj(api).status_code == 409
    # an objection-shaped file next to a decision, and an answer record for a flag, verify nothing
    put(ddir, decision())
    (ddir / f"{ID}.answer.json").write_text(json.dumps({**forged, "id": ID, "decision_sha256": sha(ddir, ID)}))
    (ddir / schema.AUDIT_FILE).write_text(json.dumps(schema.audit_record({**forged, "id": ID})) + "\n")
    assert api.get(f"/api/decisions/{ID}", headers=H).json()["status"] == "unverified"
    (ddir / schema.AUDIT_FILE).write_text(json.dumps(schema.audit_record(forged)) + "\n")
    assert api.get(f"/api/decisions/{ID3}", headers=H).json()["status"] == "objected"


def test_withdrawn_decision_is_gone_for_the_backend(api, ddir):
    put(ddir, decision())
    (ddir / "withdrawn").mkdir()
    (ddir / f"{ID}.json").rename(ddir / "withdrawn" / f"{ID}.json")
    assert api.get("/api/decisions", headers=H).json()["decisions"] == []
    assert api.get(f"/api/decisions/{ID}", headers=H).status_code == 404
    assert api.post(f"/api/decisions/{ID}/answer", headers=POST_H, json={"option": "a"}).status_code == 404
