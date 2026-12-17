"""v8.2.3: a Duet row that matches a known buyer brings its new tag / contact instead of being dropped, and buyer's agents from one
brokerage are separate people (scripts/import_duet_buyers.py)."""
from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

_spec = importlib.util.spec_from_file_location("import_duet_buyers_v823",
                                               Path(__file__).resolve().parents[1] / "scripts" / "import_duet_buyers.py")
duet = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(duet)

NOW = datetime(2026, 12, 17, 19, tzinfo=timezone.utc)
TAG = "EXAMPLE_FRONT_TAG"
REG = [{"name": "Robin Sample", "company": "Sample Realty Partners", "email": "", "phone": "+16145550111", "market": "Columbus, OH",
        "tag": "landlord"},
       {"name": "Casey Example", "company": "", "email": "casey@example-homes.com", "phone": "", "market": "Columbus, OH", "tag": ""},
       {"name": "Jordan Demo", "company": "", "email": "jordan@demo-invest.com", "phone": "", "market": "Columbus, OH"}]


def _rows(text):
    return duet.read_rows("Name,Company,Email,Phone,City,Tag\n" + text)


def _plan(text, registry=REG, stop=lambda e, p: False):
    updates = []
    new, c = duet.plan(_rows(text), registry, NOW, suppressed=stop, updates=updates)
    return new, c, updates


def test_agents_of_one_brokerage_are_different_people():
    new, c, _ = _plan("Ann Agent,Sample Realty Partners,ann@samplerealty.com,,Columbus OH,%s\n"
                      "Ben Agent,Sample Realty Partners,ben@samplerealty.com,,Columbus OH,%s\n" % (TAG, TAG))
    assert c["new"] == 2 and c["duplicate"] == 0                 # the old company key dropped Ben as Ann's duplicate
    assert {r["email"] for r in new} == {"ann@samplerealty.com", "ben@samplerealty.com"}


def test_a_phone_match_gets_the_new_email_and_tag(tmp_path):
    path = tmp_path / "verified_buyers.json"
    path.write_text(json.dumps({"buyers": [dict(r) for r in REG]}))
    new, c, updates = _plan("Robin Sample,,robin@samplerealty.com,(614) 555-0111,Columbus OH,%s\n" % TAG)
    assert new == [] and c["updated"] == 1 and c["duplicate"] == 0
    assert duet.merge(updates, path) == 1
    robin = json.loads(path.read_text())["buyers"][0]
    assert robin["email"] == "robin@samplerealty.com" and robin["email_verdict"] == "" and robin["channel"] == "email"
    assert duet.tags_of(robin["tag"]) == ["landlord", TAG]
    # a rerun against the merged registry is a plain duplicate and writes nothing
    _, c2, up2 = _plan("Robin Sample,,robin@samplerealty.com,(614) 555-0111,Columbus OH,%s\n" % TAG,
                       registry=json.loads(path.read_text())["buyers"])
    assert c2["duplicate"] == 1 and c2["updated"] == 0 and up2 == []
    assert duet.merge(updates, path) == 0                       # an old plan re-applied adds nothing either


def test_the_merged_tag_reaches_the_front_of_a_signed_deals_pitches(tmp_path):
    from engine import contract_blast as cb
    path = tmp_path / "verified_buyers.json"
    path.write_text(json.dumps({"buyers": [dict(r) for r in REG]}))
    _, _, updates = _plan("Casey Example,,casey@example-homes.com,,Columbus OH,%s\n" % TAG)
    duet.merge(updates, path)
    casey = json.loads(path.read_text())["buyers"][1]
    assert cb.front_tagged({"front_tags": [TAG]}, casey)


def test_a_second_email_is_an_alternate_never_a_second_person(tmp_path):
    path = tmp_path / "verified_buyers.json"
    path.write_text(json.dumps({"buyers": [dict(r) for r in REG]}))
    new, c, updates = _plan("Jordan Demo,,jordan@other-mail.com,,Columbus OH,\n")
    assert new == [] and c["updated"] == 1
    duet.merge(updates, path)
    jordan = json.loads(path.read_text())["buyers"][2]
    assert jordan["email"] == "jordan@demo-invest.com" and jordan["alt_emails"] == ["jordan@other-mail.com"]
    _, c2, _ = _plan("J Demo,,jordan@other-mail.com,,Columbus OH,\n", registry=json.loads(path.read_text())["buyers"])
    assert c2["duplicate"] == 1 and c2["new"] == 0              # the alternate address dedupes too


def test_a_stopped_contact_is_never_merged():
    new, c, updates = _plan("Robin Sample,,robin@samplerealty.com,(614) 555-0111,Columbus OH,%s\n" % TAG,
                            stop=lambda e, p: e == "robin@samplerealty.com")
    assert c["stopped"] == 1 and c["updated"] == 0 and updates == [] and new == []
