from classifier.gates import geo_gate, size_gate, to_int


def test_size_limits_are_inclusive():
    assert size_gate(50, 50, 5000)["pass"] is True
    assert size_gate(5000, 50, 5000)["pass"] is True
    assert size_gate(49, 50, 5000)["pass"] is False
    assert size_gate(5001, 50, 5000)["pass"] is False


def test_open_ended_limits():
    assert size_gate(900000, 1000)["pass"] is True
    assert size_gate(3, None, 100)["pass"] is True
    assert size_gate(None, None, None)["pass"] is True      # no limit set, so nothing is missing


def test_missing_or_nonsense_size_needs_review():
    for value in (None, "", "nan", "inf", "1e9999", float("nan"), True, "many", -5):
        assert size_gate(value, 50, 5000)["pass"] is None, value


def test_headcount_spellings():
    assert [to_int(v) for v in ("12,000", "10K", "1.2M", "1001-5000", "10,001+", 7.9)] == \
        [12000, 10000, 1_200_000, 1001, 10001, 7]


def test_country_aliases_match_both_ways():
    assert geo_gate("USA", ["United States"])["pass"] is True
    assert geo_gate("United Kingdom", ["uk"])["pass"] is True
    assert geo_gate("Germany", ["United States"])["pass"] is False


def test_geo_missing_or_unlimited():
    assert geo_gate("  ", ["United States"])["pass"] is None
    assert geo_gate(None, [])["pass"] is True
