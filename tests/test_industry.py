from classifier.config import profile
from classifier.industry import exclusion, industry_hit, normalize_company, tier


def accounts():
    return profile()["icp"]["accounts"]


def test_normalize_strips_legal_suffixes():
    assert normalize_company("Acme, Inc.") == "acme"
    assert normalize_company("Contoso Demo Ltd") == "contoso demo"


def test_tier_precedence():
    accounts()["deprioritize"].append("Fabrikam")
    assert tier("Contoso", "Software")["tier"] == "P1"
    assert tier("Contoso", "Retail")["tier"] == "P2"
    assert tier("Fabrikam", "Software")["tier"] == "P2"        # account beats industry
    accounts()["strategic"].append({"name": "Fabrikam", "linkedin": "fabrikam"})
    assert tier("Fabrikam", "Retail")["tier"] == "P1"          # strategic beats everything


def test_slug_matches_when_the_name_differs():
    accounts()["exclude"].append({"name": "Oldname", "linkedin": "https://www.linkedin.com/company/oldname/"})
    assert exclusion("Newname", company_url="https://linkedin.com/company/oldname")[0] == "excluded_account"


def test_short_names_match_whole_words_only():
    accounts()["exclude"].append("Deed")
    assert exclusion("Indeed") is None
    assert exclusion("Deed Inc") == ("excluded_account", "Deed")


def test_watched_competitors_and_own_company_are_excluded():
    assert exclusion("Rival Automation")[0] == "competitor"
    assert exclusion("Example Automation")[0] == "self"
    assert exclusion("Casey Creator Ltd") is None              # creators are not competitors
    assert exclusion(None) is None


def test_industry_lists():
    assert exclusion("X", "Staffing and Recruiting")[0] == "excluded_industry"
    assert industry_hit("Non-Profit Organizations", "review")
    assert industry_hit(None, "review") is None
