"""Unit tests for the citation verifier (firmographic provenance + verification)."""

from classifier import citations
from classifier.config import Config
from classifier.decision import classify

CFG = Config(judge_mode="off")  # deterministic, no network

# A clean prime-tech IN row with a company_url pointing at its source record.
IN_ROW = {
    "linkedin_url": "https://linkedin.com/in/x", "name": "X", "title": "Head of RevOps",
    "headline": "Head of RevOps", "company": "Contoso", "industry": "Software",
    "emp_count": 2000, "country": "United States",
    "company_url": "https://www.linkedin.com/company/contoso",
}
MATCH = {"https://www.linkedin.com/company/contoso":
         {"name": "Contoso", "emp": 2000, "industry": "Software",
          "source_url": "https://www.linkedin.com/company/contoso"}}


def test_matching_source_verifies_and_stays_in():
    obj = classify(dict(IN_ROW), CFG, companies=MATCH)
    assert obj["verdict"] == "IN"
    claims = {s["claim"]: s["verified"] for s in obj["sources"]}
    assert claims["size"] is True and claims["industry"] is True


def test_headcount_mismatch_downgrades_in_to_review():
    bad = {"https://www.linkedin.com/company/contoso":
           {"name": "Contoso", "emp": 42, "industry": "Software",  # contradicts the 2,000 used
            "source_url": "u"}}
    obj = classify(dict(IN_ROW), CFG, companies=bad)
    assert obj["status"] == "needs_review" and obj["verdict"] == "OUT"
    assert any(f == "citation_mismatch:size" for f in obj.get("flags", []))


def test_wrong_company_match_flagged():
    wrong = {"https://www.linkedin.com/company/contoso":
             {"name": "Fabrikam", "emp": 2000, "industry": "Software", "source_url": "u"}}
    sources, flags = citations.verify(
        {"rules": {"size": {"value": 2000}, "industry": {"value": "Software"}}},
        IN_ROW, wrong)
    assert "citation_mismatch:company_name" in flags


def test_no_corpus_is_a_noop():
    # Without a companies corpus, behaviour is unchanged (no sources, still IN).
    obj = classify(dict(IN_ROW), CFG, companies=None)
    assert obj["verdict"] == "IN" and "sources" not in obj


def test_summary_format():
    s = citations.summary([{"claim": "size", "verified": True}, {"claim": "industry", "verified": False}])
    assert s == "size:ok;industry:MISMATCH"


def test_verification_pass_rate():
    assert citations.verification_pass_rate([{"verified": True}, {"verified": False}]) == 0.5
    assert citations.verification_pass_rate([]) is None
