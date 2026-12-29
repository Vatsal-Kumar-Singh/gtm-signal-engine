"""Unit tests for the multi-model council judge (mocked model calls — no network)."""

import json

import pytest

from classifier import audit, council_judge as cj
from classifier.config import Config

CFG = Config(judge_mode="council", openrouter_api_key="x",
             council_models=("m1", "m2", "m3"), council_agreement_threshold=0.6)


def _mock(votes):
    """Return a fake _call_model that serves canned JSON answers in order."""
    it = iter(votes)

    def fake(model_id, prompt, cfg):
        try:
            return next(it)
        except StopIteration:
            return None
    return fake


def _ans(persona, tier="P1"):
    return json.dumps({"persona_pass": persona, "persona_reason": "r",
                       "industry_tier": tier, "ambiguous": persona is None})


def test_unanimous_pass(monkeypatch, tmp_path):
    monkeypatch.setattr(audit, "AUDIT_LOG_PATH", tmp_path / "a.jsonl")
    monkeypatch.setattr(cj, "_call_model", _mock([_ans(True), _ans(True), _ans(True)]))
    r = cj.adjudicate({"title": "RevOps Lead"}, CFG)
    assert r["persona_pass"] is True and r["council_agreement"] == 1.0 and r["available"]


def test_two_thirds_majority_decides(monkeypatch, tmp_path):
    monkeypatch.setattr(audit, "AUDIT_LOG_PATH", tmp_path / "a.jsonl")
    monkeypatch.setattr(cj, "_call_model", _mock([_ans(True), _ans(True), _ans(False)]))
    r = cj.adjudicate({"title": "X"}, CFG)
    assert r["persona_pass"] is True and round(r["council_agreement"], 2) == 0.67


def test_split_abstains(monkeypatch, tmp_path):
    monkeypatch.setattr(audit, "AUDIT_LOG_PATH", tmp_path / "a.jsonl")
    monkeypatch.setattr(cj, "_call_model", _mock([_ans(True), _ans(False), _ans(None)]))
    r = cj.adjudicate({"title": "Community Manager"}, CFG)
    assert r["persona_pass"] is None and r["ambiguous"] is True


def test_weighted_vote_lets_a_reliable_model_override(monkeypatch, tmp_path):
    monkeypatch.setattr(audit, "AUDIT_LOG_PATH", tmp_path / "a.jsonl")
    # m1 is heavily weighted; it votes True while m2+m3 (light) vote False.
    monkeypatch.setattr(cj, "_model_weights", lambda: {"m1": 1.0, "m2": 0.3, "m3": 0.3})
    monkeypatch.setattr(cj, "_call_model", _mock([_ans(True), _ans(False), _ans(False)]))
    r = cj.adjudicate({"title": "X"}, CFG)
    assert r["persona_pass"] is True            # 1.0 vs 0.6 -> the reliable model wins
    # equal weights would have flipped it to False (2 vs 1):
    monkeypatch.setattr(cj, "_model_weights", lambda: {})
    monkeypatch.setattr(cj, "_call_model", _mock([_ans(True), _ans(False), _ans(False)]))
    assert cj.adjudicate({"title": "X"}, CFG)["persona_pass"] is False


def test_lone_nonabstainer_does_not_carry_the_verdict(monkeypatch, tmp_path):
    # [True, None, None]: only one member had an opinion, two abstained. The abstentions must
    # DILUTE the share (-> abstain), not be dropped (which would fake a 1.0 IN off one model).
    monkeypatch.setattr(audit, "AUDIT_LOG_PATH", tmp_path / "a.jsonl")
    monkeypatch.setattr(cj, "_model_weights", lambda: {})
    monkeypatch.setattr(cj, "_call_model", _mock([_ans(True), _ans(None), _ans(None)]))
    r = cj.adjudicate({"title": "X"}, CFG)
    assert r["persona_pass"] is None and r["ambiguous"] is True
    assert round(r["council_agreement"], 2) == 0.33


def test_too_few_voters_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(audit, "AUDIT_LOG_PATH", tmp_path / "a.jsonl")
    monkeypatch.setattr(cj, "_call_model", _mock([_ans(True), None, None]))
    r = cj.adjudicate({"title": "X"}, CFG)
    assert r["available"] is False and r["persona_pass"] is None


def test_no_keys_unavailable():
    r = cj.adjudicate({"title": "X"}, Config(judge_mode="council", council_models=("m1",)))
    assert r["available"] is False


CFG_RJ = Config(judge_mode="council", openrouter_api_key="x", council_models=("m1", "m2", "m3"),
                council_judge_model="judge", council_agreement_threshold=0.6, council_strong_agreement=0.75)


def test_rationale_judge_overturns_weak_majority(monkeypatch, tmp_path):
    monkeypatch.setattr(audit, "AUDIT_LOG_PATH", tmp_path / "a.jsonl")
    # 2/3 vote PASS (agreement 0.67 < 0.75), then the rationale-judge says FALSE (seller).
    rj = json.dumps({"is_relevant_role": True, "is_decision_maker": False, "is_buyer_not_seller": False,
                     "persona_pass": False, "reason": "sells sales software, not a buyer"})
    monkeypatch.setattr(cj, "_call_model", _mock([_ans(True), _ans(True), _ans(False), rj]))
    r = cj.adjudicate({"title": "Partnerships Lead", "company": "Contoso"}, CFG_RJ)
    assert r["persona_pass"] is False                       # overturned by the rationale-judge
    assert r["rationale_rubric"]["is_buyer_not_seller"] is False
    assert "Rationale-judge" in r["persona_reason"]


def test_rationale_judge_skipped_on_unanimous(monkeypatch, tmp_path):
    monkeypatch.setattr(audit, "AUDIT_LOG_PATH", tmp_path / "a.jsonl")
    # 3/3 PASS (agreement 1.0 >= 0.75) -> no 4th (rationale-judge) call; queue has only 3.
    monkeypatch.setattr(cj, "_call_model", _mock([_ans(True), _ans(True), _ans(True)]))
    r = cj.adjudicate({"title": "Head of RevOps"}, CFG_RJ)
    assert r["persona_pass"] is True and r["rationale_rubric"] is None


def test_audit_chain_written_and_verifies(monkeypatch, tmp_path):
    log = tmp_path / "a.jsonl"
    monkeypatch.setattr(audit, "AUDIT_LOG_PATH", log)
    monkeypatch.setattr(cj, "_call_model", _mock([_ans(True), _ans(True), _ans(True)]))
    r = cj.adjudicate({"title": "RevOps Lead", "company": "Acme"}, CFG)
    assert r["audit_ref"]
    ok, problems = audit.verify_chain(log)
    assert ok, problems
    # tamper detection: corrupt the log -> chain breaks
    log.write_text(log.read_text(encoding="utf-8").replace('"pass"', '"PASS"'), encoding="utf-8")
    ok2, _ = audit.verify_chain(log)
    assert ok2 is False
