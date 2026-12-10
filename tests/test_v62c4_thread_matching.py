"""v6.2c-4 item 3: dotloop notices are matched to their deal by the address in the body and never answered; an agent who writes from a
new thread with another subject is matched to the house (the street in their own words, else their one house). Invented streets only."""
from __future__ import annotations

from datetime import UTC, datetime

from engine import auto_negotiator as an, unanswered

NOW = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)


def rec(street, to="pat@brokerage-example.com", state="MI", mid=None):
    return {"to": to, "account": "pool1", "street": street, "state": state, "track": "deal", "subject": f"{street}",
            "message_id": mid or f"<{street.split()[0]}@ours>", "canonical_property_id": None}


def inb(sender, subject, text, **kw):
    return an.Inbound(mailbox="pool1", folder="inbox", uid=1, message_id="<new@them>", sender=sender, sender_name="", subject=subject,
                      date=NOW, text=text, **kw)


def index(*recs):
    idx = an.ThreadIndex()
    for r in recs:
        idx.add(dict(r))
    return idx


def test_a_dotloop_notice_is_tied_to_the_deal_by_the_address_in_its_body():
    idx = index(rec("14 Example Ave"), rec("9 Sample Rd", to="lee@other-example.com"))
    m = inb("hit-reply@dotloop.com", "You have been invited to a loop",
            "Pat Agent invited you to the loop: 14 Example Ave, Detroit, MI 48201. Review the documents.")
    r = idx.relate(m)
    assert r["notice"] is True and r["street"] == "14 Example Ave" and r["match"] == "notice_body"
    assert unanswered.email_reason(m, r, approvals=[], an_state={}) is None          # no answer is due


def test_a_dotloop_notice_with_no_known_address_is_still_a_notice():
    idx = index(rec("14 Example Ave"))
    r = idx.relate(inb("hit-reply@dotloop.com", "Loop update", "Documents were updated in your loop."))
    assert r["notice"] is True and r["street"] == "" and r["match"] == "notice_unmatched"


def test_no_reply_can_go_to_a_notice():
    idx = index(rec("14 Example Ave"))
    m = inb("hit-reply@dotloop.com", "Loop update", "14 Example Ave, Detroit, MI 48201")
    res = an.send_reply(m, "Hi there,\n\nThanks.", io=None, st={}, idx=idx, now=NOW, dry_run=True)
    assert not res.ok and "notice" in res.problems[0]


def test_a_new_thread_naming_the_street_in_the_body_matches_that_house():
    idx = index(rec("14 Example Ave"), rec("9 Sample Rd"))
    r = idx.relate(inb("pat@brokerage-example.com", "Quick question", "Following up on 9 Sample Rd: the seller wants a call."))
    assert r["street"] == "9 Sample Rd" and r["match"] == "body_street" and not r.get("ambiguous")


def test_a_new_thread_from_an_agent_with_one_house_matches_it():
    idx = index(rec("14 Example Ave"))
    r = idx.relate(inb("pat@brokerage-example.com", "Seller update", "The seller is open to offers now."))
    assert r["street"] == "14 Example Ave" and r["match"] == "sender_one_house"


def test_two_houses_and_no_street_named_is_never_guessed():
    idx = index(rec("14 Example Ave"), rec("9 Sample Rd"))
    assert idx.relate(inb("pat@brokerage-example.com", "Seller update", "The seller is open to offers now.")) is None


def test_another_address_named_is_their_other_listing_not_our_house():
    idx = index(rec("14 Example Ave"))
    assert idx.relate(inb("pat@brokerage-example.com", "New listing", "I also have 77 Other St coming up, cash only.")) is None


def test_quoted_history_never_decides_the_house():
    idx = index(rec("14 Example Ave"), rec("9 Sample Rd"))
    m = inb("pat@brokerage-example.com", "Seller update", "Any news?\nOn Mon, Dec 8 Maharsh wrote:\n> about 9 Sample Rd")
    assert idx.relate(m) is None


def test_a_stranger_is_still_unmatched():
    idx = index(rec("14 Example Ave"))
    r = idx.relate(inb("someone@unknown-example.com", "Hello", "Is 14 Example Ave still for sale?"))
    assert r is None or r.get("match") not in ("sender_one_house", "body_street")      # only the agent's own houses are guessed
