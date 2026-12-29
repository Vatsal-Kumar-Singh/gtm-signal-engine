import csv

import pytest

from engine.common import DoNotContact, lead_key, profile_identity, read_leads, write_csv


def test_profile_identity_separates_ids_from_urls():
    assert profile_identity("https://uk.linkedin.com/in/Jane-Doe/?x=1") == (None, "linkedin.com/in/jane-doe")
    assert profile_identity("https://www.linkedin.com/in/ACoAAbC1") == ("ACoAAbC1", None)   # case kept
    assert profile_identity("https://www.linkedin.com/company/acme") == (None, None)
    assert profile_identity(None) == (None, None)


def test_lead_key_falls_back_to_email():
    assert lead_key({"email": " A@B.com "}) == "a@b.com"
    assert lead_key({"name": "Nobody"}) is None


def test_read_accepts_other_tools_headers(tmp_path):
    f = tmp_path / "x.csv"
    f.write_text("\ufeffFirst Name,Last Name,Work Email,Job Title,Company Name\nJo,Doe,jo@x.com,N/A,X\n", encoding="utf-8")
    assert read_leads(f) == [{"first_name": "Jo", "last_name": "Doe", "email": "jo@x.com", "title": None,
                              "company": "X", "name": "Jo Doe"}]


def test_read_refuses_a_file_with_nobody_to_identify(tmp_path):
    f = tmp_path / "x.csv"
    f.write_text("colour\nred\n", encoding="utf-8")
    with pytest.raises(ValueError, match="linkedin_url or email"):
        read_leads(f)


def test_formulas_are_neutralised_and_survive_a_round_trip(tmp_path):
    f = tmp_path / "x.csv"
    write_csv(f, ["email", "name"], [{"email": "a@b.com", "name": '=HYPERLINK("http://evil")'}])
    assert next(csv.DictReader(f.open(encoding="utf-8")))["name"].startswith("'=")
    assert read_leads(f)[0]["name"].startswith("=HYPERLINK")
    assert not list(tmp_path.glob("*.tmp"))


def test_do_not_contact_covers_url_email_and_domain(tmp_path):
    path = tmp_path / "dnc.csv"
    dnc = DoNotContact(path)
    dnc.add({"linkedin_url": "https://www.linkedin.com/in/Jo-Doe/", "email": "Jo@X.com"}, "asked to stop")
    with path.open("a", encoding="utf-8") as fh:
        fh.write("blocked.com,legal,\n")
    again = DoNotContact(path)                                  # a fresh process sees it
    assert again.reason({"linkedin_url": "http://linkedin.com/in/jo-doe"}) == "asked to stop"
    assert again.reason({"email": "jo@x.com"}) == "asked to stop"
    assert again.reason({"email": "any@blocked.com"}) == "legal"
    assert again.reason({"email": "other@x.com"}) is None
