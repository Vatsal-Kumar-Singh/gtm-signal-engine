import copy
import json
import os
from datetime import datetime, timedelta

import pytest
import requests

from classifier.config import Config, profile
from engine import competitor_leads as cl
from engine.apify import Apify, Run
from engine.common import ROOT, DoNotContact, open_db

DATA = json.loads((ROOT / "examples" / "competitor_leads_demo.json").read_text(encoding="utf-8"))
NOW = datetime.fromisoformat(DATA["now"])


class Fake:
    """Serves the demo data and records what was asked for."""

    def __init__(self, data=None, broken=()):
        self.data, self.broken, self.calls = data or DATA, broken, []

    def run(self, actor, body, max_usd):
        self.calls.append((actor, body, max_usd))
        targets = body.get("targetUrls")
        items = [i for i in self.data[actor] if not targets or i.get("_source") in targets]
        if actor in self.broken:
            return Run(items=items[:1], complete=False, problem=f"{actor} ended FAILED")
        return Run(items=items)

    def actors(self):
        return [c[0] for c in self.calls]


@pytest.fixture
def db():
    return open_db(":memory:", cl.SCHEMA)


def ranked(db, **kw):
    return cl.rank(db, Config(), NOW, DoNotContact(os.devnull), **kw)


def test_end_to_end(db):
    cl.capture(db, Fake(), NOW)
    leads, review, counts = ranked(db)
    assert [x["name"] for x in leads] == ["Priya Example", "Marco Sample", "Lena Placeholder"]
    assert {x["name"]: x["reason"] for x in review} == {
        "Fred Founder": "unclear job title: Founder", "Omar Testcase": "Employee count missing"}
    assert counts["not_a_fit"] == 3                       # competitor staff, engineer, wrong country
    assert leads[0]["last_comment"] and leads[0]["topic"] and leads[0]["last_post_url"]


def test_member_id_and_profile_url_are_one_person(db):
    cl.capture(db, Fake(), NOW)
    rows = db.execute("SELECT * FROM people WHERE name = 'Priya Example'").fetchall()
    assert len(rows) == 1 and rows[0]["member_id"] and rows[0]["url"]
    assert ranked(db)[0][0]["engagements"] == 3


def test_two_records_merge_when_a_link_appears_later(db):
    base = dict.fromkeys(cl._PERSON_FIELDS)
    a = cl.save_person(db, {**base, "member_id": "ACoAA1", "url": None, "name": "Jo"}, NOW)
    b = cl.save_person(db, {**base, "member_id": None, "url": "linkedin.com/in/jo", "title": "Head of Growth"}, NOW)
    assert a != b
    db.execute("UPDATE people SET delivered_at = 'x' WHERE id = ?", (b,))
    merged = cl.save_person(db, {**base, "member_id": "ACoAA1", "url": "linkedin.com/in/jo"}, NOW)
    row = db.execute("SELECT * FROM people").fetchall()
    assert len(row) == 1 and row[0]["id"] == merged
    assert (row[0]["name"], row[0]["title"], row[0]["delivered_at"]) == ("Jo", "Head of Growth", "x")


def test_second_run_pays_only_for_new_activity(db):
    cl.capture(db, Fake(), NOW)
    before = [x["score"] for x in ranked(db)[0]]
    quiet = Fake()
    result = cl.capture(db, quiet, NOW)
    assert set(quiet.actors()) == {cl.POSTS} and result.get("new_comments", 0) == 0
    assert [x["score"] for x in ranked(db)[0]] == before
    busier = copy.deepcopy(DATA)
    busier[cl.POSTS][0]["engagement"]["comments"] += 1
    again = Fake(busier)
    cl.capture(db, again, NOW)
    asked = next(b for a, b, _ in again.calls if a == cl.COMMENTS)["posts"]
    assert asked == [busier[cl.POSTS][0]["linkedinUrl"]]


def test_a_cut_short_scrape_is_reported_and_retried(db):
    result = cl.capture(db, Fake(broken=[cl.COMMENTS]), NOW)
    assert result["problems"] == [f"{cl.COMMENTS} ended FAILED"]
    retry = Fake()
    cl.capture(db, retry, NOW)
    assert cl.COMMENTS in retry.actors()
    assert len(ranked(db)[0]) == 3


def test_quiet_posts_are_not_scraped(db):
    fake = Fake()
    cl.capture(db, fake, NOW)
    asked = next(b for a, b, _ in fake.calls if a == cl.COMMENTS)["posts"]
    assert DATA[cl.POSTS][1]["linkedinUrl"] not in asked


def test_budget_limits_what_is_scraped(db):
    profile()["capture"]["max_cost_usd"] = 0.10
    fake = Fake()
    result = cl.capture(db, fake, NOW)
    asked = next(b for a, b, _ in fake.calls if a == cl.COMMENTS)["posts"]
    assert asked == [DATA[cl.POSTS][2]["linkedinUrl"]]            # only the busiest fits
    assert result["posts_skipped_for_budget"] >= 1
    assert all(m <= 0.10 for *_, m in fake.calls)


def test_company_lookups_skip_people_who_cannot_qualify(db):
    fake = Fake()
    cl.capture(db, fake, NOW)
    asked = " ".join(next(b for a, b, _ in fake.calls if a == cl.COMPANIES)["companies"])
    assert "northwind-demo" in asked and "wingtip-demo" not in asked and "rival-automation" not in asked


def test_new_only_after_delivery(db):
    cl.capture(db, Fake(), NOW)
    leads = ranked(db, new_only=True)[0]
    assert len(ranked(db, new_only=True)[0]) == 3                 # not delivered yet, so still new
    cl.mark_delivered(db, leads, NOW)
    assert ranked(db, new_only=True)[0] == [] and len(ranked(db)[0]) == 3


def test_failed_sheet_push_keeps_leads_new(tmp_path, monkeypatch):
    path = tmp_path / "s.db"
    cl.capture(open_db(path, cl.SCHEMA), Fake(), NOW)
    from engine import sheets
    monkeypatch.setattr(sheets, "push", lambda *a, **k: {"ok": False, "reason": "down"})
    args = ["leads", "--db", str(path), "--out", str(tmp_path / "l.csv"), "--review-out", str(tmp_path / "r.csv"), "--new-only"]
    assert cl.main(args + ["--sheet", "id"]) == 1
    assert len(ranked(open_db(path, cl.SCHEMA), new_only=True)[0]) == 3
    assert cl.main(args) == 0
    assert ranked(open_db(path, cl.SCHEMA), new_only=True)[0] == []


def test_opted_out_people_never_appear(db, tmp_path):
    cl.capture(db, Fake(), NOW)
    dnc = DoNotContact(tmp_path / "d.csv")
    dnc.add({"linkedin_url": "https://www.linkedin.com/in/priya-example-example"}, "asked")
    leads, review, counts = cl.rank(db, Config(), NOW, dnc)
    assert "Priya Example" not in [x["name"] for x in leads + review] and counts["do_not_contact"] == 1


def test_engagement_score_shape():
    cfg = cl.settings("scoring", cl.SCORING_DEFAULTS)
    def ev(text="A thoughtful point about pipelines", days=0, kind="comment"):
        return {"kind": kind, "comment": text, "occurred_at": (NOW - timedelta(days=days)).isoformat(), "seen_at": None}
    score = lambda *e: cl.engagement_score(list(e), cfg, NOW)
    assert score(ev("How much is this for a small team?")) > score(ev()) > score(ev("Congrats!"))
    assert score(ev()) > score(ev(days=14)) > score(ev(days=60))
    assert score(ev(), ev(days=1)) > score(ev())
    assert score(ev()) > score(ev("", kind="reaction"))
    assert score(*[ev()] * 50) <= 1


class _Resp:
    def __init__(self, body, status=200):
        self._b, self.status_code = body, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} for url", response=self)

    def json(self):
        return self._b


def _apify(monkeypatch, *responses):
    client, queue, seen = Apify("secret-token", poll_s=0), list(responses), []
    monkeypatch.setattr(client._session, "request", lambda m, url, **kw: seen.append((url, kw)) or queue.pop(0))
    return client, seen


def test_apify_success_passes_the_ceiling_and_hides_the_token(monkeypatch):
    client, seen = _apify(monkeypatch, _Resp({"data": {"id": "r", "status": "RUNNING"}}),
                          _Resp({"data": {"id": "r", "status": "SUCCEEDED", "defaultDatasetId": "d", "usageTotalUsd": 0.02}}),
                          _Resp([{"a": 1}]))
    run = client.run("x~y", {}, 0.5)
    assert run.complete and run.items == [{"a": 1}] and run.cost_usd == 0.02
    assert seen[0][1]["params"]["maxTotalChargeUsd"] == "0.5000"
    assert "secret-token" not in repr(seen)


def test_apify_problems_are_reported_not_read_as_empty(monkeypatch):
    client, _ = _apify(monkeypatch, _Resp({}, 401))
    run = client.run("x~y", {}, 1)
    assert not run.complete and "APIFY_TOKEN" in run.problem and "secret" not in run.problem
    client, _ = _apify(monkeypatch, _Resp({"data": {"id": "r", "status": "FAILED", "defaultDatasetId": "d"}}), _Resp([]))
    assert not client.run("x~y", {}, 1).complete
