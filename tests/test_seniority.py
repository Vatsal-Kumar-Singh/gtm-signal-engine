"""Unit tests for the seniority signal (classifier/seniority.py)."""

from classifier import seniority


def test_exec_titles_score_highest():
    for t in ["Chief Revenue Officer", "VP, Demand Generation",
              "Senior Vice President Global Sales", "President, Acme"]:
        level, score = seniority.score(t)
        assert level == "exec" and score == 1.0, t


def test_leader_titles():
    for t in ["Head of Growth", "Director, Sales Operations",
              "Executive Director, Marketing"]:
        level, score = seniority.score(t)
        assert level == "leader" and score == 0.8, t


def test_manager_and_ic_titles():
    assert seniority.score("RevOps Program Manager")[0] == "manager"
    assert seniority.score("Growth Lead")[0] == "manager"
    assert seniority.score("Marketing Coordinator")[0] == "ic"
    assert seniority.score("Sales Associate")[0] == "ic"


def test_director_beats_associate_in_compound_title():
    # "Global Associate Engagement Director" — the senior word should win.
    assert seniority.score("Global Associate Engagement Director")[0] == "leader"


def test_whole_word_not_substring():
    # "headcount"/"leadership" must NOT trip "head"/"lead".
    assert seniority.score("Workforce headcount analytics owner")[0] != "leader"


def test_title_preferred_over_headline_then_fallback():
    assert seniority.score("Coordinator", "Head of Growth at BigCo")[0] == "ic"   # title wins
    assert seniority.score("", "Head of Growth at BigCo")[0] == "leader"          # headline fallback
    assert seniority.score(None, None) == ("unknown", 0.5)
