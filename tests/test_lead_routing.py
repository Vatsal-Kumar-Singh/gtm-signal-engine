import os
import time

import pytest
import requests

from classifier.config import Config, profile
from engine import hubspot, lead_routing as lr
from engine.common import ROOT, DoNotContact, open_db, read_leads

BASE = {"name": "Nadia Demo", "title": "Head of Growth", "company": "Tailspin Demo", "company_domain": "tailspin.example",
        "industry": "Software", "emp_count": "320", "country": "United States", "email": "nadia@tailspin.example",
        "linkedin_url": "https://www.linkedin.com/in/nadia-demo"}


def lead(label="clay", **changes):
    return lr.normalize({**BASE, **changes}, label)


@pytest.fixture
def db():
    return open_db(":memory:", lr.SCHEMA)


def run(db, *leads, today="2026-01-05", dnc=None):
    return lr.route(db, list(leads), Config(), dnc or DoNotContact(os.devnull), today)


# ── cleaning and merging ─────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,email,note", [
    (" Jo@X.example ", "jo@x.example", None),
    ("mailto:jo.o'neil+a@x.co.example", "jo.o'neil+a@x.co.example", None),
    ("jo@x", None, "invalid email dropped"), ("jo@@x.com", None, "invalid email dropped"),
    ("a..b@x.com", None, "invalid email dropped"), ("jo@-x.com", None, "invalid email dropped"),
    ("asdf@mailinator.com", None, "disposable email dropped"),
    ("made-up-person@gmail.com", "made-up-person@gmail.com", "personal email"),
    ("info@x.example", "info@x.example", "shared mailbox"), (None, None, None)])
def test_check_email(raw, email, note):
    assert lr.check_email(raw) == (email, note)


def test_company_domain_is_cleaned_and_never_a_mail_provider():
    assert lead(company_domain="https://www.Tailspin.example/about").get("company_domain") == "tailspin.example"
    assert lead(company_domain=None)["company_domain"] == "tailspin.example"          # from the work email
    assert lead(company_domain=None, email="made-up-person@gmail.com")["company_domain"] is None


def test_merge_fills_gaps_and_the_first_file_wins():
    merged = lr.merge([lead(title="Head of Growth", tech_stack=None),
                       lead("paid_ads", title="Growth", linkedin_url=None, tech_stack="HubSpot")])
    assert len(merged) == 1
    assert (merged[0]["title"], merged[0]["tech_stack"], merged[0]["source"]) == ("Head of Growth", "HubSpot", "clay; paid_ads")


def test_a_later_row_can_join_two_records():
    merged = lr.merge([lead(email=None), lead(linkedin_url=None), lead()])
    assert len(merged) == 1 and merged[0]["email"] and merged[0]["linkedin_url"]


def test_shared_email_with_different_profiles_is_reviewed_not_merged(db):
    routed, _ = run(db, lead(), lead(name="Someone Else", linkedin_url="https://www.linkedin.com/in/other-person"))
    assert len(routed["review"]) == 2 and not routed["qualified"]
    assert "share this email" in routed["review"][0]["why"]


def test_a_work_email_replaces_a_personal_one():
    merged = lr.merge([lead(email="made-up-person@gmail.com"), lead()])
    assert merged[0]["email"] == "nadia@tailspin.example" and merged[0]["notes"] == []


def test_same_name_and_company_is_flagged_not_merged():
    merged = lr.merge([lead(email=None), lead(linkedin_url=None)])
    assert len(merged) == 2 and all("possible duplicate" in p["notes"][0] for p in merged)


def test_merge_is_fast_on_a_large_file():
    rows = [lead(email=f"p{i}@x.example", linkedin_url=f"https://www.linkedin.com/in/p{i}", name=f"P {i}") for i in range(8000)]
    start = time.perf_counter()
    assert len(lr.merge(rows)) == 8000
    assert time.perf_counter() - start < 5


# ── scoring and routing ──────────────────────────────────────────────────────

def test_each_route(db):
    routed, counts = run(
        db, lead("paid_ads"),
        lead(name="Low", title="RevOps Coordinator", industry="Retail", tech_stack="Excel", funding_stage="Seed",
             email="low@b.example", linkedin_url=None),
        lead(name="Gap", emp_count=None, email="gap@c.example", linkedin_url=None),
        lead(name="Vague", title="Founder", email="v@d.example", linkedin_url=None),
        lead(name="Small", emp_count=5, email="s@e.example", linkedin_url=None),
        lead(name=None, company=None, email="bad", linkedin_url=None))
    assert {k: {x["name"] for x in v} for k, v in routed.items()} == {
        "qualified": {"Nadia Demo"}, "nurture": {"Low"}, "retry_enrichment": {"Gap"}, "review": {"Vague"},
        "disqualified": {"Small", None}}
    assert counts["rows_read"] == 6


def test_missing_signals_are_left_out_and_bad_ones_lower_the_score(db):
    def points(**kw):
        return run(db, lead(**kw))[0]
    unknown = points()["qualified"][0]
    good, bad = points(tech_stack="HubSpot; X")["qualified"][0], points(tech_stack="Excel")["qualified"][0]
    assert good["score"] > unknown["score"] > bad["score"]
    assert "uses HubSpot" in good["why"] and "tools" not in unknown["why"]


def test_competitor_lead_score_counts_as_intent(db):
    assert "intent 90%" in run(db, lead(score="90"))[0]["qualified"][0]["why"]
    for junk in ("nan", "abc", "-4"):
        assert "intent" not in run(db, lead(score=junk))[0]["qualified"][0]["why"]


def test_enrichment_is_retried_a_limited_number_of_days(db):
    gap = lambda: lead(emp_count=None)
    for day in (1, 1, 2, 3):                              # twice on one day is one try
        assert run(db, gap(), today=f"2026-01-0{day}")[0]["retry_enrichment"]
    routed, _ = run(db, gap(), today="2026-01-04")
    assert "after 3 tries" in routed["review"][0]["why"]


def test_opted_out_people_are_dropped(db, tmp_path):
    dnc = DoNotContact(tmp_path / "d.csv")
    dnc.add({"email": BASE["email"]}, "asked")
    routed, counts = run(db, lead(), dnc=dnc)
    assert not any(routed.values()) and counts["do_not_contact"] == 1


def test_owners_stay_with_a_company_and_share_the_load(db):
    profile()["routing"]["owners"] = [{"name": "A"}, {"name": "B"}, {"name": "UK", "countries": ["UK"]}]
    def owner(company, **kw):
        return lr.assign_owner(db, lead(company_domain=company, **kw), profile()["routing"]["owners"])
    assert [owner("a.example"), owner("b.example"), owner("a.example"), owner("c.example")] == ["A", "B", "A", "A"]
    assert owner("d.example", country="United Kingdom") == "UK"
    profile()["routing"]["owners"] = [{"name": "B"}]       # A left: their accounts move
    assert owner("a.example") == "B"


# ── HubSpot ──────────────────────────────────────────────────────────────────

class FakeHubSpot:
    def __init__(self, contacts=None, companies=None, fail=()):
        self.contacts, self.companies, self.fail, self.log = contacts or {}, companies or {}, fail, []

    def _do(self, op, *args):
        if op in self.fail:
            raise hubspot.HubSpotError("HTTP 500")
        self.log.append((op, *args))

    def contacts_by_email(self, emails, properties):
        self._do("read")
        return self.contacts

    def companies_by_domain(self, domains):
        self._do("search", tuple(domains))
        return self.companies

    def create(self, kind, props):
        self._do(f"create {kind}", props)
        return f"new-{kind}"

    def update_contact(self, contact, props):
        self._do("update", contact, props)

    def link(self, contact, company):
        self._do("link", contact, company)


def test_hubspot_creates_contact_company_and_link(db):
    profile()["hubspot"]["custom_properties"] = {"score": "gtm_score", "route": "gtm_route"}
    client = FakeHubSpot()
    routed, _ = run(db, lead())
    result = lr.sync_hubspot(db, client, routed)
    assert result["created"] == 1 and not result["problems"]
    props = dict(x[:2] for x in client.log if x[0].startswith("create"))["create contacts"]
    assert props["lifecyclestage"] == "marketingqualifiedlead" and props["gtm_route"] == "qualified"
    assert props["firstname"] == "Nadia" and props["gtm_score"] == str(routed["qualified"][0]["score"])
    assert ("link", "new-contacts", "new-companies") in client.log
    again = FakeHubSpot()                                  # search has not indexed the new company yet
    lr.sync_hubspot(db, again, routed)
    assert not [x for x in again.log if x[0] in ("search", "create companies")]


def test_hubspot_never_overwrites_what_a_person_entered(db):
    have = {"id": "7", "properties": {"email": BASE["email"], "jobtitle": "Chief Growth Officer", "firstname": "Nadia",
                                      "lastname": "Demo", "company": "", "country": "US", "hubspot_owner_id": "1"}}
    client = FakeHubSpot({BASE["email"]: have})
    lr.sync_hubspot(db, client, run(db, lead())[0])
    assert [x for x in client.log if x[0] == "update"] == [("update", "7", {"company": "Tailspin Demo"})]


def test_hubspot_opt_outs_are_not_touched(db):
    have = {"id": "7", "properties": {"email": BASE["email"], "hs_email_optout": "true"}}
    client = FakeHubSpot({BASE["email"]: have})
    result = lr.sync_hubspot(db, client, run(db, lead())[0])
    assert len(result["opted_out"]) == 1 and client.log == [("read",)]


def test_hubspot_failed_lookup_writes_nothing(db):
    client = FakeHubSpot(fail=["read"])
    assert lr.sync_hubspot(db, client, run(db, lead())[0])["problems"] and client.log == []
    client = FakeHubSpot(fail=["search"])                  # unknown company: never create a duplicate
    assert lr.sync_hubspot(db, client, run(db, lead())[0])["problems"]
    assert "create companies" not in [x[0] for x in client.log]


class Resp:
    def __init__(self, status, body=None, headers=None):
        self.status_code, self._b, self.headers, self.content = status, body or {}, headers or {}, b"x"

    def json(self):
        return self._b


def test_hubspot_client_waits_when_rate_limited_and_hides_details(monkeypatch):
    client, queue, slept = hubspot.HubSpot("secret-token"), [Resp(429, headers={"Retry-After": "1"}), Resp(200, {"id": "5"})], []
    monkeypatch.setattr(client._session, "request", lambda *a, **k: queue.pop(0))
    monkeypatch.setattr(hubspot.time, "sleep", slept.append)
    assert client.create("contacts", {}) == "5" and slept == [1.0]
    queue.append(Resp(401, {"category": "INVALID_AUTHENTICATION", "message": "secret-token jo@x.example"}))
    with pytest.raises(hubspot.HubSpotError) as err:
        client.create("contacts", {})
    assert "HUBSPOT_TOKEN" in str(err.value) and "secret" not in str(err.value) and "jo@" not in str(err.value)


def test_hubspot_partial_lookup_is_an_error_unless_not_found(monkeypatch):
    client = hubspot.HubSpot("t")
    reply = {"results": [], "errors": [{"category": "OBJECT_NOT_FOUND"}]}
    monkeypatch.setattr(client._session, "request", lambda *a, **k: Resp(207, reply))
    assert client.contacts_by_email(["a@b.example"], []) == {}
    reply["errors"] = [{"category": "RATE_LIMITS"}]
    with pytest.raises(hubspot.HubSpotError):
        client.contacts_by_email(["a@b.example"], [])


# ── Slack ────────────────────────────────────────────────────────────────────

def test_slack_announces_each_person_once_and_only_after_success(db):
    routed, _ = run(db, lead(name="<!channel> Nadia"))
    sent = []
    def post(status):
        return lambda url, json, timeout: sent.append(json["text"]) or Resp(status)
    assert lr.alert_slack(db, "https://hook", routed["qualified"], "now", post(500))[0] == 0
    assert lr.alert_slack(db, "https://hook", routed["qualified"], "now", post(200)) == (1, None)
    assert lr.alert_slack(db, "https://hook", routed["qualified"], "now", post(200)) == (0, None)
    assert "<!channel>" not in sent[0] and "&lt;!channel&gt;" in sent[0]


def test_slack_error_does_not_leak_the_webhook(db):
    def down(url, **kw):
        raise requests.ConnectionError(f"cannot reach {url}")
    problem = lr.alert_slack(db, "https://hooks/secret", run(db, lead())[0]["qualified"], "now", down)[1]
    assert problem and "secret" not in problem


# ── command line ─────────────────────────────────────────────────────────────

def test_route_command_writes_every_list_and_sends_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(requests.Session, "request", lambda *a, **k: pytest.fail("network used"))
    monkeypatch.setattr(lr.common, "DNC_PATH", tmp_path / "dnc.csv")
    code = lr.main(["route", "--in", f"clay={ROOT / 'examples/lead_routing_clay.csv'}", "--db", str(tmp_path / "s.db"),
                    "--out-dir", str(tmp_path / "out")])
    assert code == 0
    assert {p.stem for p in (tmp_path / "out").iterdir()} == set(lr.ROUTES)
    assert read_leads(tmp_path / "out" / "qualified.csv")[0]["name"] == "Nadia Demo"


def test_live_flags_need_keys(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(lr.common, "load_env", lambda: None)
    monkeypatch.delenv("HUBSPOT_TOKEN", raising=False)
    assert lr.main(["route", "--in", str(ROOT / "examples/lead_routing_ads.csv"), "--hubspot",
                    "--db", str(tmp_path / "s.db"), "--out-dir", str(tmp_path / "o")]) == 2
    assert "HUBSPOT_TOKEN" in capsys.readouterr().err
