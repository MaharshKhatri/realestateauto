"""v5.8 item 3: proof of funds. The agent hears it comes with the signed agreement; the top 3 matched buyers are asked for theirs;
files are stored as received under data/pof/ (git-ignored) and attached only with that buyer's written consent."""
from __future__ import annotations

import subprocess
from datetime import datetime, timezone

import pytest

from engine import auto_negotiator as an, deal_ledger as dl, pof, sms_negotiator as neg
from test_v52_autonomous_sms import live, seller_deal  # noqa: F401 - fixture

NOW = datetime(2026, 12, 9, 15, tzinfo=timezone.utc)


@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("POF_DIR", str(tmp_path / "pof"))
    return tmp_path


def test_the_agent_answer_names_the_signed_agreement_and_three_days():
    body = an.compose("POF_REQUEST", state="OH", first="Pat", street="")
    assert "Proof of funds is provided with the signed purchase agreement" in body and "within 3 business days" in body
    assert not any(w in body.lower() for w in ("partner", "lender", "funds are ready", "cash on hand", "pre-approved"))


def test_an_agent_pof_ask_queues_the_top_three_buyers(desk):
    key = dl.upsert("6 Example St", "OH", NOW, city="Dayton", agent_email="agent@example.com")
    with dl.desk_state.edit(dl.path(), {"deals": {}}) as doc:
        deal = doc["deals"][key]
        deal["buyers"] = {"a@b.test": {"interested": True}, "c@b.test": {"anti_circumvention_confirmed": True, "committed_price": 90_000},
                          "d@b.test": {"anti_circumvention_confirmed": True, "committed_price": 95_000},
                          "e@b.test": {"interested": True, "withdrawn": True}, "f@b.test": {"interested": True}}
        dl.apply_message(deal, who="agent@example.com", role="seller", text="Can you send proof of funds?", message_id="<p1>", now=NOW)
    asks = [a for a in dl.doc()["deals"][key]["actions"].values() if a["kind"] == "pof_request"]
    assert [a["to"] for a in asks] == ["d@b.test", "c@b.test", "a@b.test"]
    assert all(a["body"] == pof.BUYER_ASK for a in asks)


def test_files_are_kept_byte_for_byte_and_shared_only_with_consent(desk):
    row = pof.store("Buyer@B.test", "letter.pdf", b"%PDF-1.4 bank letter")
    path = desk / "pof" / row["path"]
    assert path.read_bytes() == b"%PDF-1.4 bank letter" and oct(path.stat().st_mode)[-3:] == "600"
    assert pof.attachments_for("buyer@b.test", "deal1") == []
    pof.record_consent("buyer@b.test", "deal1", "<c1>")
    assert pof.attachments_for("buyer@b.test", "deal1") == [path]
    assert pof.attachments_for("buyer@b.test", "deal2") == []                 # consent is per deal
    path.write_bytes(b"%PDF-1.4 edited")
    assert pof.attachments_for("buyer@b.test", "deal1") == []                 # a changed file is never attached


@pytest.mark.parametrize("text,ok", [("Yes, you can share my proof of funds with the agent.", True),
                                     ("Ok to share it.", True), ("Please don't share my statement with anyone.", False),
                                     ("Here is my POF for your files.", False)])
def test_consent_words(text, ok):
    assert pof.gives_consent(text) is ok


def test_a_buyer_reply_with_consent_is_recorded(desk):
    key = dl.upsert("7 Example St", "OH", NOW, city="Dayton")
    with dl.desk_state.edit(dl.path(), {"deals": {}}) as doc:
        dl.apply_message(doc["deals"][key], who="buyer@b.test", role="buyer", text="Yes, you can share my proof of funds.",
                         message_id="<b1>", now=NOW, queue_buyer_reply=False)
    pof.store("buyer@b.test", "pof.pdf", b"x")
    assert pof.attachments_for("buyer@b.test", key)


def test_the_pof_folder_is_git_ignored():
    out = subprocess.run(["git", "check-ignore", "data/pof/x/letter.pdf"], capture_output=True, text=True)
    assert out.returncode == 0


def test_an_sms_pof_ask_gets_the_agent_answer(live):  # noqa: F811
    seller_deal()
    live.inbound("Do you have proof of funds?")
    assert live.sent and live.sent[-1]["text"].startswith(pof.AGENT_REPLY[:40])


def test_only_the_exact_approved_sentence_is_exempt_from_the_money_guard():
    from engine import outreach_policy
    assert not outreach_policy.copy_error(pof.AGENT_REPLY + " What's the seller's timeline?")
    assert outreach_policy.copy_error("Proof of funds is attached.")
    assert outreach_policy.copy_error("I will provide proof of funds today.")
