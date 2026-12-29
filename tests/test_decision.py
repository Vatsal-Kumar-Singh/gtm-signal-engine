from classifier.config import Config, profile
from classifier.decision import classify

CFG = Config(judge_mode="off")
GOOD = {"linkedin_url": "https://www.linkedin.com/in/avery", "name": "Avery", "title": "Head of RevOps",
        "company": "Contoso", "industry": "Software", "emp_count": 400, "country": "United States"}


def run(**changes):
    return classify({**GOOD, **changes}, CFG)


def test_clean_match():
    obj = run()
    assert (obj["verdict"], obj["priority"], obj["status"]) == ("IN", 1, "decided")
    assert "seniority:leader" in obj["flags"]


def test_company_page_is_out_even_with_good_firmographics():
    obj = run(linkedin_url="https://www.linkedin.com/company/acme/")
    assert obj["verdict"] == "OUT" and obj["flags"] == ["org_page"]


def test_missing_data_is_reviewed_only_when_it_could_matter():
    assert run(emp_count=None)["status"] == "needs_review"
    assert run(country=None)["status"] == "needs_review"
    assert run(emp_count=None, country="Japan")["status"] == "decided"
    assert run(emp_count=None, title="Software Engineer")["status"] == "decided"


def test_competitor_staff_are_out_despite_a_perfect_title():
    obj = run(company="Rival Automation")
    assert obj["verdict"] == "OUT" and "competitor:Rival Automation" in obj["flags"]


def test_ambiguous_title_abstains_without_a_judge():
    obj = run(title="Founder")
    assert obj["status"] == "needs_review" and obj["confidence"] <= CFG.needs_review_conf_cap


def test_review_industry_is_never_asserted():
    assert run(industry="Higher Education")["status"] == "needs_review"


def test_size_near_either_limit_is_flagged():
    assert any(f.startswith("size_boundary") for f in run(emp_count=52)["flags"])
    assert any(f.startswith("size_boundary") for f in run(emp_count=4900)["flags"])
    assert not any(f.startswith("size_boundary") for f in run(emp_count=1000)["flags"])


def test_profile_changes_the_outcome():
    assert run(emp_count=20000)["verdict"] == "OUT"
    profile()["icp"]["max_employees"] = None
    assert run(emp_count=20000)["verdict"] == "IN"


def test_judge_can_decide_the_ambiguous_tail(monkeypatch):
    from classifier import gemini
    monkeypatch.setattr(gemini, "_raw_call", lambda *a, **k: '{"persona_pass": true, "persona_reason": "owns sales", '
                                                             '"industry_tier": "P1", "industry_reason": "r", "ambiguous": false}')
    monkeypatch.setattr(gemini, "_cache", {})
    monkeypatch.setattr(gemini, "_save_cache", lambda: None)
    obj = classify({**GOOD, "title": "Founder", "industry": "Retail"}, Config(judge_mode="gemini", gemini_api_key="x"))
    assert (obj["verdict"], obj["priority"]) == ("IN", 1)
    assert "owns sales" in obj["rules"]["persona"]["reason"]
