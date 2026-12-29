import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
import requests

from classifier.config import ProfileError, profile
from engine import linkedin_sequence as ls
from engine import phantombuster as pbm
from engine.common import DoNotContact, open_db, read_leads, write_csv
from engine.phantombuster import NotLaunched, PhantomBuster, Unknown

MON = datetime(2026, 1, 5, 10, tzinfo=timezone.utc)
URL = "https://www.linkedin.com/in/{}"


def person(slug="ann", **kw):
    return {"name": f"{slug.title()} Demo", "linkedin_url": URL.format(slug), "company": "Acme Demo", "score": "80", **kw}


class Phantom:
    """Stands in for PhantomBuster and records exactly what was sent to whom."""

    def __init__(self, behave=None):
        self.sent, self.behave = [], behave or {}

    def launch(self, agent, extra):
        self.last = extra["spreadsheetUrl"]
        mode = self.behave.get(self.last.rsplit("/", 1)[1])
        if mode == "refused":
            raise NotLaunched("launch refused: HTTP 403")
        if mode == "lost":
            raise Unknown("no answer")
        self.sent.append((self.last.rsplit("/", 1)[1], extra["message"]))
        return "run-1"

    def wait(self, run_id):
        slug = self.last.rsplit("/", 1)[1]
        return {"error": (True, [{"profileUrl": self.last, "error": "Can't connect"}]), "empty": (True, []),
                "crash": (False, [{"profileUrl": self.last}]), "other": (True, [{"profileUrl": URL.format("stranger")}]),
                }.get(self.behave.get(slug), (True, [{"profileUrl": self.last}]))


@pytest.fixture
def db():
    return open_db(":memory:", ls.SCHEMA)


@pytest.fixture
def dnc(tmp_path):
    return DoNotContact(tmp_path / "dnc.csv")


def batch(db, dnc, now=MON, answer="yes"):
    rows, _ = ls.draft(db, dnc, now)
    ls.approve(db, [{**r, "approve": answer} for r in rows], dnc, now)
    return rows


def send(db, dnc, client=None, now=MON):
    client = client or Phantom()
    counts, problems = ls.send(db, client, dnc, lambda: now, pause=lambda s: None)
    return client, counts, problems


def connected(db, dnc, *slugs, days=2):
    """People whose request was sent and accepted, ready for message 1 at the returned time."""
    ls.add(db, [person(s) for s in slugs], dnc, MON)
    batch(db, dnc)
    send(db, dnc)
    ls.record_connections(db, [{"profileUrl": URL.format(s)} for s in slugs], MON)
    now = MON + timedelta(days=days)
    ls.record_replies(db, [], now)
    return now


def status(db, slug="ann"):
    return db.execute("SELECT status FROM people WHERE url = ?", (f"linkedin.com/in/{slug}",)).fetchone()[0]


# ── nothing goes out without approval ────────────────────────────────────────

def test_drafts_are_never_sent(db, dnc):
    ls.add(db, [person()], dnc, MON)
    ls.draft(db, dnc, MON)
    client, counts, _ = send(db, dnc)
    assert client.sent == [] and not counts["sent"]


def test_the_approved_text_is_sent_exactly(db, dnc):
    now = connected(db, dnc, "ann")
    row = ls.draft(db, dnc, now)[0][0]
    ls.approve(db, [{**row, "approve": "yes", "text": "My own words,\r\nédited."}], dnc, now)
    assert send(db, dnc, now=now)[0].sent == [("ann", "My own words,\nédited.")]


def test_answers_other_than_yes_send_nothing(db, dnc):
    ls.add(db, [person("a1"), person("b1"), person("c1"), person("d1")], dnc, MON)
    rows, _ = ls.draft(db, dnc, MON)
    counts, problems = ls.approve(db, [{**r, "approve": a} for r, a in zip(rows, ["", "no", "stop", "maybe"])], dnc, MON)
    assert (counts["left_blank"], counts["skipped"], counts["stopped"], len(problems)) == (1, 1, 1, 1)
    assert send(db, dnc)[0].sent == []
    assert dnc.reason(person("c1")) == "stopped by you"


def test_an_old_batch_file_cannot_approve_new_drafts(db, dnc):
    ls.add(db, [person()], dnc, MON)
    old, _ = ls.draft(db, dnc, MON)
    ls.draft(db, dnc, MON)
    _, problems = ls.approve(db, [{**old[0], "approve": "yes"}], dnc, MON)
    assert "not a current draft" in problems[0]


def test_unfilled_fields_block_approval_and_drafting(db, dnc, capsys):
    now = connected(db, dnc, "ann")
    row = ls.draft(db, dnc, now)[0][0]
    for bad in ("Hi {first_name}", "  "):
        assert ls.approve(db, [{**row, "approve": "yes", "text": bad}], dnc, now)[1]
    ls.add(db, [person("bob", company=None)], dnc, now)
    ls.record_connections(db, [{"profileUrl": URL.format("bob")}], now - timedelta(days=2))
    rows, counts = ls.draft(db, dnc, now)
    assert counts["cannot_fill_template"] == 1 and "Bob" in capsys.readouterr().err
    assert all("{" not in r["text"] for r in rows)


def test_approval_expires(db, dnc):
    ls.add(db, [person()], dnc, MON)
    batch(db, dnc)
    later = MON + timedelta(days=4)
    client, counts, _ = send(db, dnc, now=later)
    assert client.sent == [] and counts["held_approval_expired"] == 1


# ── never twice ──────────────────────────────────────────────────────────────

def test_sending_again_sends_nothing_more(db, dnc):
    ls.add(db, [person()], dnc, MON)
    batch(db, dnc)
    assert len(send(db, dnc)[0].sent) == 1
    batch(db, dnc)
    assert send(db, dnc)[0].sent == [] and status(db) == "invited"


@pytest.mark.parametrize("mode", ["lost", "empty", "crash", "other"])
def test_an_unclear_send_is_never_repeated(db, dnc, mode):
    ls.add(db, [person("ann"), person("bob")], dnc, MON)
    batch(db, dnc)
    _, _, problems = send(db, dnc, Phantom({"ann": mode}))
    assert problems and status(db) == "check"
    assert status(db, "bob") == "new"                      # stopped, rather than carrying on blind
    for day in range(3):
        batch(db, dnc, MON + timedelta(days=day))
        assert "ann" not in [s for s, _ in send(db, dnc, now=MON + timedelta(days=day))[0].sent]


def test_a_crash_mid_send_is_not_resent(db, dnc):
    ls.add(db, [person()], dnc, MON)
    batch(db, dnc)
    class Dies(Phantom):
        def launch(self, agent, extra):
            raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        send(db, dnc, Dies())
    batch(db, dnc)                                         # drafting while it is unclear must not fail
    client, _, problems = send(db, dnc, now=MON + timedelta(hours=1))
    assert client.sent == [] and "resolve" in problems[0] and status(db) == "check"


def test_the_database_refuses_a_second_copy_of_a_step(db, dnc):
    ls.add(db, [person()], dnc, MON)
    batch(db, dnc)
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO messages (person_id, step, text) VALUES (1, 0, 'again')")


def test_resolve(db, dnc):
    ls.add(db, [person("ann"), person("bob")], dnc, MON)
    batch(db, dnc)
    send(db, dnc, Phantom({"ann": "lost"}))
    ls.resolve(db, 1, was_sent=True)
    assert status(db) == "invited"
    send(db, dnc, Phantom({"bob": "lost"}))
    ls.resolve(db, 2, was_sent=False)
    assert status(db, "bob") == "new"
    batch(db, dnc)
    assert [s for s, _ in send(db, dnc)[0].sent] == ["bob"]


def test_a_refused_launch_keeps_the_approval(db, dnc):
    ls.add(db, [person()], dnc, MON)
    batch(db, dnc)
    assert "Nothing was sent" in send(db, dnc, Phantom({"ann": "refused"}))[2][0]
    assert len(send(db, dnc)[0].sent) == 1


def test_two_phantom_errors_stop_the_batch(db, dnc):
    ls.add(db, [person("a1"), person("b1"), person("c1")], dnc, MON)
    batch(db, dnc)
    client, counts, _ = send(db, dnc, Phantom({"a1": "error", "b1": "error"}))
    assert counts["failed"] == 2 and "c1" not in [s for s, _ in client.sent] and status(db, "a1") == "check"


# ── replies ──────────────────────────────────────────────────────────────────

def reply(slug, text="Tell me more", from_me="false"):
    return {"threadUrl": "x", "linkedInUrls": [URL.format(slug)], "message": text, "isLastMessageFromMe": from_me}


def test_a_reply_cancels_an_approved_message(db, dnc):
    now = connected(db, dnc, "ann")
    batch(db, dnc, now)
    assert ls.record_replies(db, [reply("ann")], now)["replied"] == 1
    assert send(db, dnc, now=now)[0].sent == [] and status(db) == "replied"


def test_no_messages_without_a_recent_reply_check(db, dnc):
    now = connected(db, dnc, "ann")
    db.execute("DELETE FROM checks")
    batch(db, dnc, now)
    assert send(db, dnc, now=now)[1]["held_replies_not_checked_recently"] == 1
    ls.record_replies(db, [], now - timedelta(hours=30))   # an old export does not count
    assert send(db, dnc, now=now)[0].sent == []
    ls.record_replies(db, [], now)
    assert len(send(db, dnc, now=now)[0].sent) == 1


def test_our_own_last_message_is_not_a_reply(db, dnc):
    now = connected(db, dnc, "ann")
    batch(db, dnc, now)
    text = send(db, dnc, now=now)[0].sent[0][1]
    assert not ls.record_replies(db, [reply("ann", text[:80] + "…", "true")], now)
    assert status(db) == "connected"


def test_pause_when_you_wrote_by_hand_or_the_export_is_unclear(db, dnc):
    now = connected(db, dnc, "ann", "bob")
    row = reply("bob")
    del row["isLastMessageFromMe"]
    counts = ls.record_replies(db, [reply("ann", "Great, Tuesday then", "true"), row], now)
    assert counts["written_to_by_hand"] == 1 and counts["unclear"] == 1
    assert status(db) == status(db, "bob") == "check"
    ls.set_status(db, 1, "connected")                      # you looked and resumed: the same message is old news
    assert not ls.record_replies(db, [reply("ann", "Great, Tuesday then", "true")], now)
    assert ls.record_replies(db, [reply("ann", "Actually no")], now)["replied"] == 1


# ── limits and timing ────────────────────────────────────────────────────────

def test_daily_and_weekly_limits(db, dnc):
    profile()["linkedin_sequence"] |= {"daily_connects": 2, "weekly_connects": 3}
    ls.add(db, [person(f"p{i}", score=str(60 + i)) for i in range(6)], dnc, MON)
    batch(db, dnc)
    assert [s for s, _ in send(db, dnc)[0].sent] == ["p5", "p4"]      # best first
    assert batch(db, dnc) == []
    tue = MON + timedelta(days=1)
    batch(db, dnc, tue)
    assert len(send(db, dnc, now=tue)[0].sent) == 1
    assert batch(db, dnc, tue + timedelta(days=1)) == []


@pytest.mark.parametrize("when", [MON.replace(hour=8), MON.replace(hour=17), MON + timedelta(days=5)])
def test_nothing_outside_working_hours(db, dnc, when):
    ls.add(db, [person()], dnc, when)
    batch(db, dnc, when)
    assert send(db, dnc, now=when)[1]["held_outside_hours"] == 1


def test_delays_count_from_acceptance_then_from_the_last_message(db, dnc):
    connected(db, dnc, "ann")
    assert ls.draft(db, dnc, MON + timedelta(hours=20))[0] == []
    now = MON + timedelta(days=2)
    batch(db, dnc, now)
    send(db, dnc, now=now)
    assert ls.draft(db, dnc, now + timedelta(days=3))[0] == []
    assert ls.draft(db, dnc, now + timedelta(days=4))[0][0]["step"] == "message 2"


def test_an_opt_out_after_approval_is_honoured(db, dnc):
    ls.add(db, [person()], dnc, MON)
    batch(db, dnc)
    dnc.add(person(), "asked to stop")
    assert send(db, dnc)[1]["held_do_not_contact"] == 1


def test_unaccepted_requests_end_but_a_late_acceptance_resumes(db, dnc):
    ls.add(db, [person()], dnc, MON)
    batch(db, dnc)
    send(db, dnc)
    late = MON + timedelta(days=22)
    ls.draft(db, dnc, late)
    assert status(db) == "stopped"
    ls.record_connections(db, [{"profileUrl": URL.format("ann")}], late)
    assert status(db) == "connected"


def test_already_connected_people_skip_the_request(db, dnc):
    ls.add(db, [person()], dnc, MON)
    batch(db, dnc)
    ls.record_connections(db, [{"profileUrl": URL.format("ann")}], MON)
    assert send(db, dnc)[0].sent == [] and status(db) == "connected"


def test_add_filters(db, dnc):
    dnc.add(person("opt"), "asked")
    counts = ls.add(db, [person(), person(), person("low", score="10"), person("opt"), {"name": "No Link", "linkedin_url": None}], dnc, MON)
    assert dict(counts) == {"added": 1, "already_added": 1, "below_min_score": 1, "do_not_contact": 1, "no_linkedin_profile": 1}


# ── settings, files and commands ─────────────────────────────────────────────

def test_template_typos_are_caught_up_front():
    profile()["linkedin_sequence"]["messages"][0]["text"] = "Hi {frist_name}"
    with pytest.raises(ProfileError, match="frist_name"):
        ls.check_settings(ls.settings("linkedin_sequence", ls.DEFAULTS))


def test_batch_file_survives_excel(tmp_path):
    path = tmp_path / "b.csv"
    write_csv(path, ["id", "text"], [{"id": 1, "text": "Hi José, “quoted”\nline two"}])
    assert path.read_bytes()[:3] == b"\xef\xbb\xbf"
    assert ls.read_rows(path)[0]["text"] == "Hi José, “quoted”\nline two"
    path.write_bytes("id,text\n1,José".encode("cp1252"))
    with pytest.raises(ValueError, match="CSV UTF-8"):
        ls.read_rows(path)


def test_send_without_live_never_calls_phantombuster(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(requests.Session, "request", lambda *a, **k: pytest.fail("network used"))
    monkeypatch.setattr(ls.common, "DNC_PATH", tmp_path / "dnc.csv")
    leads, files = tmp_path / "l.csv", ["--db", str(tmp_path / "s.db")]
    write_csv(leads, ["name", "linkedin_url"], [person()])
    b = ["--batch", str(tmp_path / "b.csv")]
    assert ls.main(["add", "--in", str(leads), *files]) == 0
    assert ls.main(["draft", *b, *files]) == 0
    rows = [{**r, "approve": "yes"} for r in ls.read_rows(tmp_path / "b.csv")]
    write_csv(tmp_path / "b.csv", ls.BATCH_COLUMNS, rows)
    assert ls.main(["approve", *b, *files]) == 0
    assert ls.main(["send", *files]) == 0
    assert open_db(tmp_path / "s.db", ls.SCHEMA).execute("SELECT status FROM messages").fetchone()[0] == "approved"
    assert ls.main(["status", "--out", str(tmp_path / "st.csv"), *files]) == 0
    assert read_leads(tmp_path / "st.csv")[0]["name"] == "Ann Demo"


# ── PhantomBuster client ─────────────────────────────────────────────────────

class Resp:
    def __init__(self, status, body=None):
        self.status_code, self._b = status, body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError("bad")

    def json(self):
        if self._b is None:
            raise ValueError
        return self._b


def test_launch_uses_a_single_use_argument_and_sorts_errors(monkeypatch):
    client, seen = PhantomBuster("secret"), []
    def answer(value):
        def post(url, **kw):
            seen.append(kw["json"])
            if isinstance(value, Exception):
                raise value
            return value
        monkeypatch.setattr(client._session, "post", post)
    answer(Resp(200, {"containerId": 9}))
    assert client.launch("a", {"message": "hi"}) == "9"
    assert seen[0]["bonusArgument"] == {"message": "hi"} and "argument" not in seen[0]
    for value, error in [(Resp(403), NotLaunched), (requests.ConnectTimeout(), NotLaunched), (Resp(500), Unknown),
                         (requests.ReadTimeout(), Unknown), (Resp(200, {}), Unknown), (Resp(200), Unknown)]:
        answer(value)
        with pytest.raises(error):
            client.launch("a", {})


def test_wait_and_latest_read_results(monkeypatch):
    client = PhantomBuster("k", poll_s=0)
    runs = [{"status": "running"}, requests.ConnectionError(), {"status": "finished", "exitCode": 0, "endType": "finished"}]
    listing = {"containers": [{"id": "old", "status": "finished", "exitCode": 0, "endedAt": 1767600000000},
                              {"id": "bad", "status": "finished", "exitCode": 1, "endedAt": 1767700000000}]}
    def get(url, params, timeout):
        if url.endswith("fetch-all"):
            return Resp(200, listing)
        if url.endswith("result-object"):
            return Resp(200, {"resultObject": json.dumps([{"profileUrl": params["id"]}])})
        value = runs.pop(0)
        if isinstance(value, Exception):
            raise value
        return Resp(200, value)
    monkeypatch.setattr(client._session, "get", get)
    assert client.wait("r") == (True, [{"profileUrl": "r"}])
    rows, when = client.latest("agent")
    assert rows == [{"profileUrl": "old"}] and when.year == 2026      # a failed run is not a reply check
    runs.append({"status": "launch error"})
    with pytest.raises(NotLaunched):
        client.wait("r")
    client._timeout = 0
    with pytest.raises(Unknown):
        client.wait("r")
