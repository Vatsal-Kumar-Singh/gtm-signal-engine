from classifier.persona import evaluate


def decide(title, headline=None):
    return evaluate(title, headline)["decision"]


def test_strong_titles_pass():
    for title in ("Head of Revenue Operations", "VP Sales", "Director, Demand Generation", "GTM Lead"):
        assert decide(title) == "pass", title


def test_weak_or_empty_is_ambiguous():
    assert decide("Marketing Manager") == "ambiguous"
    assert decide(None) == "ambiguous"


def test_vetoed_titles_fail():
    for title in ("Senior Software Engineer", "Account Executive", "Marketing Intern"):
        assert decide(title) == "fail", title


def test_strong_title_beats_a_veto_word():
    assert decide("Head of Growth", "Former account executive and software engineer") == "pass"


def test_old_role_in_headline_does_not_veto_the_current_title():
    assert decide("Marketing Manager", "Ex-recruiter") == "ambiguous"


def test_context_cancels_a_keyword():
    assert decide("Life coach", "Personal growth and wellbeing") == "fail"
    assert decide("Head of Growth") == "pass"


def test_keywords_match_whole_words():
    assert decide("Microbiologist") == "fail"          # contains "cro"
    assert decide("Internal Growth Lead") == "pass"    # contains "intern"
