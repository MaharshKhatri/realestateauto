"""Michigan Street View + open-data vision underwriter (scripts/mi_auto_underwrite.py): bearing math, the geocode cache and its monthly cap, Street View metadata, the comp
filter, the demolition / retail kills, the ladder, the model-JSON checks, the queue write (lock, protected fields), the dry run's silence and the batch bookkeeping.
Everything uses invented streets and numbers, fake HTTP senders, a fake Anthropic transport, a tmp queue and a tmp cache. Nothing touches the network."""
from __future__ import annotations

import argparse
import json
import socket
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TODAY = date(2026, 11, 28)
FAKE_GOOGLE = "AIzaSyFAKEFAKEFAKE0123456789abcdefgh"
FAKE_ANTHROPIC = "sk-ant-api03-FAKEFAKEFAKEFAKE0123456789"


@pytest.fixture()
def uw(tmp_path, monkeypatch):
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import national_autopilot as na
        import queue_ops as qo  # noqa: F401
        import mi_auto_underwrite as mod
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    drops = tmp_path / "drops"
    drops.mkdir()
    monkeypatch.setattr(na, "DROPS", drops)
    monkeypatch.setattr(na, "QUEUE_PATH", drops / "national_send_queue.json")
    monkeypatch.setattr(na, "PARTNER_QUEUE_PATH", drops / "partner_outreach_queue.json")
    cache = tmp_path / "cache"
    monkeypatch.setattr(mod, "CACHE_DIR", cache)
    monkeypatch.setattr(mod, "GEOCODE_PATH", cache / "geocode.json")
    monkeypatch.setattr(mod, "IMAGE_DIR", cache / "streetview")
    monkeypatch.setattr(mod, "ATTEMPTS_PATH", cache / "mi_uw_attempts.json")
    monkeypatch.setattr(mod, "BATCH_STATE_PATH", cache / "mi_uw_batch.json")
    monkeypatch.setattr(mod, "TRANSPORT", None)
    monkeypatch.setattr(mod, "BATCH_SENDER", None)
    monkeypatch.setenv("AI_LEDGER_PATH", str(tmp_path / "ledger.json"))
    monkeypatch.setenv("WHOLESALING_ENV_FILE", str(tmp_path / "no.env"))
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    mod.na_for_tests = na
    return mod


# ---------------------------------------------------------------------------------------------------------------------------------
# builders (invented data)
# ---------------------------------------------------------------------------------------------------------------------------------
def item(i="T1", *, city="Detroit", ask=60000, **over):
    base = {"id": i, "state": "MI", "status": "queued", "tier": "S", "city": city, "zip": "48201", "street": "100 Example St", "address": f"100 Example St, {city}, MI 48201",
            "ask": ask, "to": "agent@example.com", "agent_name": "Pat Sample", "subject": "100 Example St", "body": "hello"}
    base.update(over)
    return base


def write_queue(uw, items, **extra):
    doc = {"generated_at": "x", "items": items, "hold": ["A-1"], "holds_log": [], **extra}
    uw.na_for_tests.QUEUE_PATH.write_text(json.dumps(doc), encoding="utf-8")
    return doc


def read_queue(uw):
    return json.loads(uw.na_for_tests.QUEUE_PATH.read_text(encoding="utf-8"))


SUBJ = {"parcel_id": "P-1", "street_number": "100", "street_name": "EXAMPLE", "address": "100 EXAMPLE", "property_class": "401", "total_floor_area": 1100,
        "year_built": 1925, "_lat": 42.3500, "_lng": -83.1000}


def comp(pid, price, area=1100, dlat=0.002, days=90, cls="401", **over):
    d = (TODAY - timedelta(days=days)).isoformat()
    row = {"parcel_id": pid, "address": f"{pid} COMPTON AVE", "property_class": cls, "total_floor_area": area, "sale_date": d, "amt_sale_price": price,
           "_lat": 42.3500 + dlat, "_lng": -83.1000}
    row.update(over)
    return row


def three_comps():
    return [comp("C1", 110000), comp("C2", 121000, dlat=0.003), comp("C3", 132000, dlat=0.004)]


GOOD_VISION = {"imagery_usable": True, "imagery_issues": ["none"], "roof": {"score": 2, "notes": "worn shingles"}, "windows": {"score": 1, "notes": "ok"},
               "siding": {"score": 2, "notes": "faded"}, "board_ups": {"score": 0, "notes": "none"}, "block_vacancy": {"score": 1, "notes": "mostly occupied"},
               "rehab_tier": "medium", "retail_condition": False, "summary": "Dated but sound exterior."}


def vision(**over):
    v = json.loads(json.dumps(GOOD_VISION))
    v.update(over)
    return v


def fixture(uw, **over):
    entry = {"geocode": [42.3500, -83.1000], "subject": dict(SUBJ), "comps": three_comps(), "demolition": None, "images": {"status": "OK", "date": "2026-05"}, "vision": vision()}
    entry.update(over)
    return uw.FixtureBackend({"items": {"T1": entry}})


# ---------------------------------------------------------------------------------------------------------------------------------
# bearing, distance, headings
# ---------------------------------------------------------------------------------------------------------------------------------
def test_bearing_math_cardinal_points(uw):
    assert uw.bearing_degrees(42.0, -83.0, 42.01, -83.0) == pytest.approx(0.0, abs=0.01)
    assert uw.bearing_degrees(42.0, -83.0, 42.0, -82.99) == pytest.approx(90.0, abs=0.2)
    assert uw.bearing_degrees(42.0, -83.0, 41.99, -83.0) == pytest.approx(180.0, abs=0.01)
    assert uw.bearing_degrees(42.0, -83.0, 42.0, -83.01) == pytest.approx(270.0, abs=0.2)
    assert uw.bearing_degrees(42.0, -83.0, 42.01, -82.99) == pytest.approx(36.6, abs=0.3)        # north-east: less than 45 at this latitude (atan of cos 42 deg)
    assert 0 <= uw.bearing_degrees(42.0, -83.0, 41.9, -83.2) < 360


def test_headings_face_the_parcel_and_run_along_the_block(uw):
    face, along = uw.headings(42.0, -83.0, 42.01, -83.0)          # parcel due north of the camera
    assert face == 0 and along == 90
    face, along = uw.headings(42.0, -83.0, 42.0, -83.01)          # parcel due west
    assert face in (270, 269, 271) and along == (face + 90) % 360
    face, along = uw.headings(42.0, -83.0, 41.99, -83.0)
    assert face == 180 and along == 270


def test_haversine_one_degree_of_latitude_is_about_69_miles(uw):
    assert uw.haversine_miles(42.0, -83.0, 43.0, -83.0) == pytest.approx(69.1, abs=0.3)
    assert uw.haversine_miles(42.0, -83.0, 42.0, -83.0) == 0


# ---------------------------------------------------------------------------------------------------------------------------------
# geocode cache + monthly cap
# ---------------------------------------------------------------------------------------------------------------------------------
class FakeSender:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def __call__(self, url, params, timeout, headers):
        self.calls.append((url, dict(params)))
        r = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(r, Exception):
            raise r
        status, body = r
        return status, body if isinstance(body, bytes) else json.dumps(body).encode()


def geo_ok(lat=42.35, lng=-83.1, ltype="ROOFTOP"):
    return 200, {"status": "OK", "results": [{"geometry": {"location": {"lat": lat, "lng": lng}, "location_type": ltype}}]}


def backend_with(uw, sender, tmp_path, cap=9000):
    http = uw.Http(min_interval=0, sender=sender, sleep=lambda s: None)
    geo = uw.GeoCache(tmp_path / "g.json", cap=cap, today=lambda: TODAY)
    return uw.LiveBackend(http=http, geocache=geo, fetcher=object(), google_key=FAKE_GOOGLE, image_dir=tmp_path / "sv", today=lambda: TODAY), geo


def test_geocode_miss_then_hit_makes_one_request(uw, tmp_path):
    s = FakeSender([geo_ok()])
    be, geo = backend_with(uw, s, tmp_path)
    assert be.geocode(item()) == (42.35, -83.1)
    assert be.geocode(item()) == (42.35, -83.1)
    assert len(s.calls) == 1 and geo.count == 1
    again = uw.GeoCache(tmp_path / "g.json", today=lambda: TODAY)               # persisted
    assert again.get("100 Example St, Detroit, MI 48201")["lat"] == 42.35
    assert FAKE_GOOGLE not in (tmp_path / "g.json").read_text()


def test_geocode_skips_the_network_when_the_item_has_a_point(uw, tmp_path):
    s = FakeSender([geo_ok()])
    be, geo = backend_with(uw, s, tmp_path)
    assert be.geocode(item(lat=42.1, lng=-83.2)) == (42.1, -83.2)
    assert s.calls == [] and geo.count == 0


def test_geocode_monthly_cap_stops_before_the_request(uw, tmp_path):
    s = FakeSender([geo_ok()])
    be, geo = backend_with(uw, s, tmp_path, cap=2)
    be.geocode(item(address="1 A St, Detroit, MI 48201"))
    be.geocode(item(address="2 A St, Detroit, MI 48201"))
    assert geo.room() == 0
    with pytest.raises(uw.GeocodeCapReached):
        be.geocode(item(address="3 A St, Detroit, MI 48201"))
    assert len(s.calls) == 2
    be.geocode(item(address="1 A St, Detroit, MI 48201"))                       # a cache hit still works at the cap
    assert len(s.calls) == 2


def test_geocode_counter_resets_in_a_new_month(uw, tmp_path):
    g = uw.GeoCache(tmp_path / "m.json", cap=5, today=lambda: date(2026, 10, 30))
    g.charge()
    g.charge()
    assert g.count == 2
    g2 = uw.GeoCache(tmp_path / "m.json", cap=5, today=lambda: date(2026, 11, 1))
    assert g2.count == 0 and g2.room() == 5


def test_geocode_zero_results_and_imprecise_answers_are_cached_as_misses(uw, tmp_path):
    s = FakeSender([(200, {"status": "ZERO_RESULTS", "results": []})])
    be, geo = backend_with(uw, s, tmp_path)
    assert be.geocode(item()) is None and be.geocode(item()) is None and len(s.calls) == 1
    s2 = FakeSender([geo_ok(ltype="APPROXIMATE")])
    be2, _ = backend_with(uw, s2, tmp_path / "x")
    assert be2.geocode(item()) is None
    s3 = FakeSender([geo_ok(lat=30.0, lng=-97.0)])                             # a Texas point for a Michigan listing
    be3, _ = backend_with(uw, s3, tmp_path / "y")
    assert be3.geocode(item()) is None


def test_a_denied_key_is_a_code_never_a_message_with_the_key(uw, tmp_path):
    s = FakeSender([(200, {"status": "REQUEST_DENIED", "error_message": f"The provided API key {FAKE_GOOGLE} is invalid"})])
    be, _ = backend_with(uw, s, tmp_path)
    with pytest.raises(uw.UwError) as e:
        be.geocode(item())
    assert e.value.code == "geocode_request_denied" and FAKE_GOOGLE not in str(e.value)
    boom = FakeSender([RuntimeError(f"https://maps.googleapis.com/x?key={FAKE_GOOGLE}")])
    be2, _ = backend_with(uw, boom, tmp_path / "z")
    with pytest.raises(uw.UwError) as e2:
        be2.geocode(item(address="9 B St, Detroit, MI 48201"))
    assert FAKE_GOOGLE not in str(e2.value) and e2.value.code == "http_RuntimeError"


# ---------------------------------------------------------------------------------------------------------------------------------
# Street View
# ---------------------------------------------------------------------------------------------------------------------------------
JPEG = b"\xff\xd8\xff\xe0fakejpeg"


def test_streetview_zero_results_downloads_nothing(uw, tmp_path):
    s = FakeSender([(200, {"status": "ZERO_RESULTS"})])
    be, _ = backend_with(uw, s, tmp_path)
    im = be.images(item(), 42.35, -83.1)
    assert im.status == "ZERO_RESULTS" and im.paths == []
    assert len(s.calls) == 1 and "metadata" in s.calls[0][0]
    assert not (tmp_path / "sv").exists() or not list((tmp_path / "sv").glob("*"))


def test_streetview_ok_downloads_two_640x480_images_with_computed_headings_and_private_mode(uw, tmp_path):
    meta = (200, {"status": "OK", "pano_id": "PANO1", "date": "2026-06", "location": {"lat": 42.349, "lng": -83.1}})
    s = FakeSender([meta, (200, JPEG), (200, JPEG)])
    be, _ = backend_with(uw, s, tmp_path)
    im = be.images(item("A9"), 42.35, -83.1)
    assert im.status == "OK" and im.date == "2026-06" and len(im.paths) == 2
    img_calls = [c for c in s.calls if c[0].endswith("/streetview")]
    assert len(img_calls) == 2
    assert all(c[1]["size"] == "640x480" and c[1]["pano"] == "PANO1" for c in img_calls)
    face = img_calls[0][1]["heading"]
    assert face in (0, 359, 1) and img_calls[1][1]["heading"] == (face + 90) % 360
    for p in im.paths:
        assert p.stat().st_mode & 0o777 == 0o600
    s2 = FakeSender([meta, (200, JPEG), (200, JPEG)])
    be2, _ = backend_with(uw, s2, tmp_path)
    be2.images(item("A9"), 42.35, -83.1)                                       # cached images: only the (free) metadata call is repeated
    assert len([c for c in s2.calls if c[0].endswith("/streetview")]) == 0


def test_streetview_non_jpeg_body_is_refused(uw, tmp_path):
    s = FakeSender([(200, {"status": "OK", "pano_id": "P", "date": "2026-06", "location": {"lat": 42.35, "lng": -83.1}}), (200, b"<html>quota</html>")])
    be, _ = backend_with(uw, s, tmp_path)
    with pytest.raises(uw.UwError) as e:
        be.images(item(), 42.35, -83.1)
    assert e.value.code == "image_not_jpeg"


def test_purge_images_removes_expired_or_all(uw, tmp_path):
    d = tmp_path / "sv"
    d.mkdir()
    old, new = d / "old.jpg", d / "new.jpg"
    old.write_bytes(JPEG)
    new.write_bytes(JPEG)
    t = time.time()
    import os
    os.utime(old, (t - 31 * 86400, t - 31 * 86400))
    assert uw.purge_images(d, expired_only=True) == 1 and not old.exists() and new.exists()
    assert uw.purge_images(d, expired_only=False) == 1 and not new.exists()


# ---------------------------------------------------------------------------------------------------------------------------------
# comps filter
# ---------------------------------------------------------------------------------------------------------------------------------
SUBJECT = {"parcel_id": "P-1", "lat": 42.35, "lng": -83.10, "sqft": 1000}


def kept(uw, cands):
    comps, drops = uw.filter_comps(SUBJECT, cands, TODAY)
    return {c["address"].split()[0].upper() for c in comps}, drops


def test_nominal_deeds_are_dropped(uw):
    ids, drops = kept(uw, [comp("N1", 100, area=1000), comp("N2", 499, area=1000), comp("G1", 500, area=1000), comp("G2", 90000, area=1000)])
    assert ids == {"G2"}
    assert "N1" not in ids and "N2" not in ids and drops["nominal_deed"] == 2
    # $500 is the boundary: at 500 the price passes the nominal test and fails the renovated $/sqft floor instead
    assert "G1" not in ids and drops["not_renovated_ppsf"] == 1


def test_bulk_package_deeds_are_dropped_even_when_one_parcel_is_outside_the_size_band(uw):
    pkg_a = comp("B1", 90000, area=1000)
    pkg_b = comp("B2", 90000, area=3000)                                        # same price, same day, 2+ parcels: a package deed
    ok = comp("OK1", 95000, area=1000)
    ids, drops = kept(uw, [pkg_a, pkg_b, ok])
    assert ids == {"OK1"} and drops["bulk_deed"] == 2
    other_day = comp("B3", 90000, area=1000, days=200)                          # same price, different day: not a package
    ids2, _ = kept(uw, [pkg_a, other_day])
    assert ids2 == {"B1", "B3"}


def test_square_footage_band_is_plus_minus_twenty_percent(uw):
    cands = [comp("S1", 95000, area=800), comp("S2", 95100, area=1200, dlat=0.0021), comp("S3", 95200, area=799, dlat=0.0022), comp("S4", 95300, area=1201, dlat=0.0023),
             comp("S5", 96000, area=1000, dlat=0.0024)]
    ids, drops = kept(uw, cands)
    assert ids == {"S1", "S2", "S5"} and drops["sqft_band"] == 2


def test_radius_is_three_quarters_of_a_mile(uw):
    near = comp("R1", 95000, area=1000, dlat=0.0105)                           # ~0.72 mi
    far = comp("R2", 95001, area=1000, dlat=0.0115)                            # ~0.79 mi
    ids, drops = kept(uw, [near, far])
    assert ids == {"R1"} and drops["radius"] == 1


def test_recency_prefers_twelve_months_and_never_exceeds_eighteen(uw):
    fresh = [comp(f"F{i}", 95000 + i * 1000, area=1000, dlat=0.001 * i, days=100) for i in range(1, 4)]
    older = comp("O1", 99000, area=1000, dlat=0.0005, days=14 * 30)            # 14 months
    ids, _ = kept(uw, fresh + [older])
    assert ids == {"F1", "F2", "F3"}                                           # three fresh ones are enough: the 14-month sale is left out
    ids2, _ = kept(uw, fresh[:2] + [older])
    assert ids2 == {"F1", "F2", "O1"}                                          # fewer than three fresh: fall back to the 18-month window
    too_old = comp("X1", 99000, area=1000, days=19 * 30)
    ids3, drops3 = kept(uw, fresh[:2] + [too_old])
    assert "X1" not in ids3 and drops3["recency"] == 1


def test_class_subject_and_renovated_floor_are_enforced(uw):
    cands = [comp("P-1", 95000, area=1000), comp("K1", 95000, area=1000, cls="402"), comp("K2", 40000, area=1000, dlat=0.0031), comp("K3", 95500, area=1000, dlat=0.0032)]
    ids, drops = kept(uw, cands)
    assert ids == {"K3"} and drops["subject"] == 1 and drops["class"] == 1 and drops["not_renovated_ppsf"] == 1


def test_arv_is_median_ppsf_times_sqft_capped_at_the_top_comp(uw):
    comps = [{"sold_price": 110000, "sqft": 1000}, {"sold_price": 121000, "sqft": 1000}, {"sold_price": 132000, "sqft": 1000}]
    assert uw.arv_from_comps(comps, 1000) == 121000
    assert uw.arv_from_comps(comps, 1200) == 132000                            # 145,200 capped at the highest comp price
    assert uw.arv_from_comps([], 1000) is None


# ---------------------------------------------------------------------------------------------------------------------------------
# the ladder
# ---------------------------------------------------------------------------------------------------------------------------------
def test_ladder_matches_the_worked_example(uw):
    lad = uw.ladder(205000, 25000, 189900)
    assert lad == {"buyer_max": 118000, "opening": 103000, "ceiling": 110000, "lowball_guard": False}


def test_ladder_caps_and_guards(uw):
    assert uw.ladder(205000, 25000, 189900, cash_buyer_max=100000)["buyer_max"] == 100000
    assert uw.ladder(205000, 25000, 189900, cash_buyer_max=150000)["buyer_max"] == 118000     # the cap only ever lowers
    low = uw.ladder(205000, 25000, 300000)
    assert low["opening"] == 103000 and low["lowball_guard"] is True                           # 103,000 < 50% of 300,000
    cheap_ask = uw.ladder(205000, 25000, 100000)                                               # opening can never pass 90% of the ask; ceiling never the ask
    assert cheap_ask["opening"] == 90000 and cheap_ask["ceiling"] == 100000
    dead = uw.ladder(50000, 40000, 100000)
    assert dead["buyer_max"] == 0 and dead["opening"] is None and dead["ceiling"] is None


def test_floor_helpers(uw):
    assert uw.floor_1000(118499.99) == 118000 and uw.floor_to(103499, 500) == 103000 and uw.ceil_to(38501, 500) == 39000 and uw.ceil_to(38500, 500) == 38500


# ---------------------------------------------------------------------------------------------------------------------------------
# rehab: the model chooses a scope, the code prices it
# ---------------------------------------------------------------------------------------------------------------------------------
def test_rehab_is_scope_psf_times_sqft_plus_fixed_items_for_light_and_medium_only(uw):
    zero = dict.fromkeys(uw.SCORE_KEYS, 0)
    assert uw.rehab_dollars("medium", 1100, zero) == 38500
    assert uw.rehab_dollars("medium", 1100, {**zero, "roof": 4}) == 38500 + 9000
    assert uw.rehab_dollars("light", 1000, {**zero, "roof": 4, "windows": 5, "siding": 4}) == 15000 + 9000 + 6000 + 5000
    assert uw.rehab_dollars("heavy", 1000, {**zero, "roof": 5}) == 60000
    assert uw.rehab_dollars("gut", 1000, zero) == 85000
    assert uw.rehab_dollars("light", 100, zero) == uw.MIN_REHAB


def test_the_code_can_raise_the_models_scope_never_lower_it(uw):
    zero = dict.fromkeys(uw.SCORE_KEYS, 0)
    assert uw.final_scope("light", zero) == "light"
    assert uw.final_scope("light", {**zero, "roof": 4}) == "medium"
    assert uw.final_scope("light", {**zero, "board_ups": 3}) == "medium"
    assert uw.final_scope("light", {**zero, "board_ups": 4}) == "heavy"
    assert uw.final_scope("gut", zero) == "gut" and uw.final_scope("heavy", {**zero, "roof": 4}) == "heavy"


# ---------------------------------------------------------------------------------------------------------------------------------
# the model's JSON
# ---------------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("mutate", [
    lambda v: v.pop("rehab_tier"),
    lambda v: v.update(rehab_tier="rebuild"),
    lambda v: v.update(roof={"score": 6, "notes": "x"}),
    lambda v: v.update(roof={"score": -1, "notes": "x"}),
    lambda v: v.update(roof={"score": True, "notes": "x"}),
    lambda v: v.update(roof={"score": "3", "notes": "x"}),
    lambda v: v.update(imagery_usable="yes"),
    lambda v: v.update(imagery_issues=["fog"]),
    lambda v: v.update(retail_condition=1),
    lambda v: v.update(summary=None),
])
def test_invalid_model_json_is_refused(uw, mutate):
    v = vision()
    mutate(v)
    with pytest.raises(uw.UwError) as e:
        uw.validate_vision(v)
    assert e.value.code == "bad_model_json"
    with pytest.raises(uw.UwError):
        uw.validate_vision("not an object")


def test_retail_next_to_a_failing_element_is_inconsistent(uw):
    with pytest.raises(uw.UwError) as e:
        uw.validate_vision(vision(retail_condition=True, roof={"score": 4, "notes": "bad"}))
    assert e.value.code == "inconsistent"


def test_model_notes_are_scrubbed_before_they_reach_the_queue(uw):
    ok = uw.validate_vision(vision(summary="Call me at 3135551234 or a@b.com, $90,000 flip http://x.y", roof={"score": 1, "notes": "email x@y.org"}))
    assert "313" not in ok["summary"] and "@" not in ok["summary"] and "$" not in ok["summary"] and "http" not in ok["summary"]
    assert "@" not in ok["notes"]["roof"]


# ---------------------------------------------------------------------------------------------------------------------------------
# prepare / finalize
# ---------------------------------------------------------------------------------------------------------------------------------
def test_a_clean_parcel_is_underwritten_and_verified(uw):
    be = fixture(uw)
    it = item(ask=100000)
    prep = uw.prepare(it, be, TODAY)
    assert prep.final is None and prep.request["max_tokens"] == uw.MAX_TOKENS and prep.request["effort"] == "medium"
    sys_block = prep.request["system"][0]
    assert sys_block["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    kinds = [b["type"] for b in prep.request["messages"][0]["content"]]
    assert kinds.count("image") == 2
    assert "$" not in json.dumps(prep.facts) and "ask" not in prep.facts                        # the model is never told the ask or any price
    oc = uw.finalize(it, prep, vision(rehab_tier="light"), TODAY)
    f = oc.fields
    assert oc.record_state == "underwritten" and f["arv"] == 121000 and f["rehab"] == 16500
    assert f["buyer_max"] == 68000 and f["opening"] == 53000 and f["ceiling"] == 60000 and f["lowball_guard"] is False
    assert f["arv_verified"] is True and "needs_review" not in f
    assert f["uw_source"] == "mi_auto_underwrite" and f["uw_date"] == "2026-11-28"
    assert len(f["comps"]) == 3 and set(f["comps"][0]) == {"address", "sold_price", "sold_date", "sqft", "distance_mi"}
    assert set(f) <= set(uw.ALLOWED_FIELDS)


def test_arv_verified_needs_three_valid_comps_and_no_model_call_is_made_without_them(uw):
    be = fixture(uw, comps=three_comps()[:2])
    prep = uw.prepare(item(), be, TODAY)
    assert prep.request is None and prep.final.record_state == "needs_comps"
    f = prep.final.fields
    assert f["arv_verified"] is False and f["needs_review"] is True and "arv" not in f and "opening" not in f
    # two good comps plus two nominal deeds is still two
    be2 = fixture(uw, comps=three_comps()[:2] + [comp("N1", 10, dlat=0.0012), comp("N2", 20, dlat=0.0013)])
    assert uw.prepare(item(), be2, TODAY).final.record_state == "needs_comps"


def test_arv_far_above_the_ask_is_not_verified(uw):
    it = item(ask=70000)
    prep = uw.prepare(it, fixture(uw), TODAY)
    f = uw.finalize(it, prep, vision(), TODAY).fields
    assert f["arv"] == 121000 and f["arv_verified"] is False and f["needs_review"] is True      # 121,000 > 1.5 x 70,000


def test_a_lowball_ladder_is_flagged_for_review(uw):
    it = item(ask=160000)
    f = uw.finalize(it, uw.prepare(it, fixture(uw), TODAY), vision(), TODAY).fields
    assert f["lowball_guard"] is True and f["needs_review"] is True and f["arv_verified"] is True


@pytest.mark.parametrize("kind", ["emergency", "pipeline_open", "contracted", "completed"])
def test_demolition_layers_kill_the_parcel(uw, kind):
    prep = uw.prepare(item(), fixture(uw, demolition=kind), TODAY)
    assert prep.request is None and prep.final.record_state == "demo_kill"
    f = prep.final.fields
    assert f["arv_verified"] is False and f["needs_review"] is True
    assert not ({"arv", "rehab", "buyer_max", "opening", "ceiling", "comps"} & set(f))


def test_a_retail_condition_house_is_dead_retail(uw):
    it = item()
    prep = uw.prepare(it, fixture(uw), TODAY)
    clean = vision(retail_condition=True, roof={"score": 0, "notes": "new"}, windows={"score": 0, "notes": "new"}, siding={"score": 1, "notes": "clean"}, rehab_tier="light")
    oc = uw.finalize(it, prep, clean, TODAY)
    assert oc.record_state == "dead_retail" and oc.fields["arv_verified"] is False and oc.fields["needs_review"] is True
    assert not ({"arv", "buyer_max", "opening", "ceiling"} & set(oc.fields))


def test_unusable_imagery_and_old_captures_are_never_underwritten(uw):
    it = item()
    prep = uw.prepare(it, fixture(uw), TODAY)
    oc = uw.finalize(it, prep, vision(imagery_usable=False, imagery_issues=["night"]), TODAY)
    assert oc.record_state == "needs_images" and "arv" not in oc.fields and oc.fields["needs_review"] is True
    old = uw.prepare(it, fixture(uw, images={"status": "OK", "date": "2022-01"}), TODAY)
    assert old.request is None and old.final.record_state == "needs_images"
    none = uw.prepare(it, fixture(uw, images={"status": "ZERO_RESULTS"}), TODAY)
    assert none.request is None and none.final.record_state == "needs_images"


def test_outside_detroit_is_needs_comps_with_no_lookup_at_all(uw):
    class Boom:
        def __getattr__(self, name):
            raise AssertionError(f"{name} must not be called for a suburb")
    prep = uw.prepare(item(city="Warren"), Boom(), TODAY)
    assert prep.final.record_state == "needs_comps" and prep.final.fields["arv_verified"] is False and "arv" not in prep.final.fields


def test_subject_must_match_the_street_number(uw):
    be = fixture(uw, subject={**SUBJ, "street_number": "102", "address": "102 EXAMPLE"}, )
    be.data["T1"]["subject"] = None                                            # the live backend returns None for a parcel whose number differs
    prep = uw.prepare(item(), be, TODAY)
    assert prep.final.record_state == "needs_data"
    assert uw.address_matches("100 Example St", {"street_number": "100", "street_name": "EXAMPLE"})
    assert not uw.address_matches("100 Example St", {"street_number": "102", "street_name": "EXAMPLE"})
    assert not uw.address_matches("100 Example St", {"street_number": "100", "street_name": "OTHER"})


def test_missing_area_falls_back_to_the_listing_or_stops(uw):
    no_area = {**SUBJ, "total_floor_area": None}
    be = fixture(uw, subject=no_area)
    assert uw.prepare(item(), be, TODAY).final.record_state == "needs_data"
    audit = {"raw": {"details": [{"text": ["Total Square Feet Living: 1,100"]}]}}
    prep = uw.prepare(item(audit=audit), fixture(uw, subject=no_area), TODAY)
    assert prep.request is not None and prep.context["sqft_source"] == "listing"


def test_non_residential_class_is_not_underwritten(uw):
    prep = uw.prepare(item(), fixture(uw, subject={**SUBJ, "property_class": "201"}), TODAY)
    assert prep.final.record_state == "needs_data" and prep.request is None


# ---------------------------------------------------------------------------------------------------------------------------------
# the queue write
# ---------------------------------------------------------------------------------------------------------------------------------
def test_write_goes_through_the_queue_lock_and_never_touches_protected_fields(uw, monkeypatch):
    held_item = item("T1", attorney_cleared=True, hand_only="operator hand-handled", to="agent@example.com")
    write_queue(uw, [held_item, item("T2")], hold=["T2"], other_key={"keep": 1})
    before = read_queue(uw)
    na = uw.na_for_tests
    names = []
    real = na.file_lock
    import contextlib

    @contextlib.contextmanager
    def spy(name, timeout=20.0):
        names.append(name)
        with real(name, timeout):
            yield
    monkeypatch.setattr(na, "file_lock", spy)
    it = item("T1", ask=60000)
    oc = uw.finalize(it, uw.prepare(it, fixture(uw), TODAY), vision(), TODAY)
    counts = uw.write_outcomes([oc])
    after = read_queue(uw)
    assert names == ["queue"] and counts["written"] == 1
    a1, b1 = after["items"][0], before["items"][0]
    for k in ("id", "state", "attorney_cleared", "hand_only", "to", "status", "subject", "body"):
        assert a1[k] == b1[k]
    assert a1["arv"] == 121000 and a1["uw_source"] == "mi_auto_underwrite"
    assert after["items"][1] == before["items"][1]                                              # the other item is untouched
    assert after["hold"] == ["T2"] and after["other_key"] == {"keep": 1}                       # the hold list and unknown keys survive
    assert "held" not in a1


def test_a_protected_or_unknown_field_can_never_be_written(uw):
    write_queue(uw, [item("T1")])
    for bad in ("held", "id", "state", "attorney_cleared", "to", "status"):
        with pytest.raises(ValueError):
            uw.write_outcomes([uw.Outcome("T1", "underwritten", {bad: "x"})])
    assert read_queue(uw)["items"][0] == item("T1")


def test_failures_leave_the_item_untouched_and_operator_numbers_are_kept(uw):
    write_queue(uw, [item("T1"), item("T2", arv=250000, rehab_all_in=40000)])
    counts = uw.write_outcomes([uw.Outcome("T1", "failed", code="bad_model_json", touch=False),
                                uw.Outcome("T2", "underwritten", {"arv": 1, "uw_source": uw.SOURCE}),
                                uw.Outcome("T9", "underwritten", {"arv": 1})])
    q = read_queue(uw)
    assert counts == {"written": 0, "untouched": 1, "missing": 1, "operator_kept": 1}
    assert q["items"][0] == item("T1") and q["items"][1]["arv"] == 250000 and "uw_source" not in q["items"][1]
    uw.write_outcomes([uw.Outcome("T2", "underwritten", {"arv": 1, "uw_source": uw.SOURCE})], overwrite_operator=True)
    assert read_queue(uw)["items"][1]["arv"] == 1


def test_queue_is_written_atomically_under_the_real_lock(uw):
    write_queue(uw, [item("T1")])
    with uw.na_for_tests.file_lock("queue"):
        # re-entrant in one thread: a write inside the lock still works
        assert uw.write_outcomes([uw.Outcome("T1", "needs_comps", {"needs_review": True, "record_state": "needs_comps"})])["written"] == 1
    assert not list(uw.na_for_tests.DROPS.glob("*.tmp"))


# ---------------------------------------------------------------------------------------------------------------------------------
# selection / idempotence
# ---------------------------------------------------------------------------------------------------------------------------------
def test_skip_rules(uw):
    s = lambda it, **k: uw.skip_reason(it, TODAY, **k)           # noqa: E731
    assert s(item()) is None
    assert s(item(state="NJ")) == "not_mi" and s(item(status="sent")) == "not_queued"
    assert s(item(arv=200000)) == "operator_numbers" and s(item(arv=200000), overwrite_operator=True) is None
    done = item(uw_source="mi_auto_underwrite", uw_date=(TODAY - timedelta(days=3)).isoformat())
    assert s(done) == "fresh" and s(done, force=True) is None
    stale = item(uw_source="mi_auto_underwrite", uw_date=(TODAY - timedelta(days=7)).isoformat())
    assert s(stale) is None
    assert s(item("Z"), attempts={"Z": {"date": TODAY.isoformat()}}) == "tried_today"
    assert s(item("Z"), attempts={"Z": {"date": (TODAY - timedelta(days=1)).isoformat()}}) is None


def test_select_items_filters_only_and_limit(uw):
    items = [item("A", street="1 Alpha St"), item("B", street="2 Beta St"), item("C", street="3 Beta Ave"), item("N", state="NJ")]
    todo, skipped = uw.select_items(items, TODAY, only="beta", limit=None, force=False, overwrite_operator=False, attempts={})
    assert [i["id"] for i in todo] == ["B", "C"]
    todo2, _ = uw.select_items(items, TODAY, only=None, limit=2, force=False, overwrite_operator=False, attempts={})
    assert [i["id"] for i in todo2] == ["A", "B"]


# ---------------------------------------------------------------------------------------------------------------------------------
# CLI: dry run is silent, live goes through the ledger, keys never printed
# ---------------------------------------------------------------------------------------------------------------------------------
def args(**over):
    base = dict(dry_run=False, live=False, batch=False, wait=0.0, limit=None, only=None, force=False, overwrite_operator=False, offline_fixture=None, purge_images=False, all=False)
    base.update(over)
    return argparse.Namespace(**base)


def block_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network used during a dry run")
    monkeypatch.setattr(socket.socket, "connect", boom)
    monkeypatch.setattr(socket, "getaddrinfo", boom)
    monkeypatch.setattr(socket, "create_connection", boom)


def test_dry_run_makes_no_network_call_and_writes_nothing(uw, monkeypatch, capsys):
    write_queue(uw, [item("T1"), item("T2", city="Warren"), item("T3", arv=1000)])
    before = uw.na_for_tests.QUEUE_PATH.read_bytes()
    block_network(monkeypatch)
    assert uw.main([]) == 0
    out = capsys.readouterr().out
    assert "Michigan items in the queue: 3 (2 in Detroit city)" in out and "geocodes needed: 1" in out and "dry run: no network" in out
    assert uw.na_for_tests.QUEUE_PATH.read_bytes() == before and not uw.GEOCODE_PATH.exists()


def test_dry_run_with_a_fixture_runs_the_whole_pipeline_offline(uw, monkeypatch, capsys, tmp_path):
    write_queue(uw, [item("T1", ask=60000)])
    fx = tmp_path / "fx.json"
    fx.write_text(json.dumps({"items": {"T1": {"geocode": [42.35, -83.1], "subject": SUBJ, "comps": three_comps(), "images": {"status": "OK", "date": "2026-05"}, "vision": vision()}}}))
    before = uw.na_for_tests.QUEUE_PATH.read_bytes()
    block_network(monkeypatch)
    assert uw.main(["--dry-run", "--offline-fixture", str(fx)]) == 0
    out = capsys.readouterr().out
    assert "underwritten" in out and "ARV 121000" in out and "buyer_max 46000" in out and "nothing written" in out
    assert uw.na_for_tests.QUEUE_PATH.read_bytes() == before


def test_live_run_refuses_without_keys_and_names_neither_key_value(uw, capsys):
    write_queue(uw, [item("T1")])
    assert uw.main(["--live"]) == 2
    assert "GOOGLE_MAPS_API_KEY is not set" in capsys.readouterr().out


def fake_anthropic(replies):
    """A Messages API transport that answers with the next canned reply, recording what it was sent."""
    seen = []

    def transport(url, headers, body, timeout):
        seen.append(json.loads(body))
        r = replies.pop(0) if len(replies) > 1 else replies[0]
        msg = {"type": "message", "model": "claude-sonnet-5-5", "stop_reason": "end_turn", "content": [{"type": "text", "text": r if isinstance(r, str) else json.dumps(r)}],
               "usage": {"input_tokens": 2400, "output_tokens": 600, "cache_read_input_tokens": 1300}}
        return 200, {"request-id": "req_x"}, json.dumps(msg).encode()
    transport.seen = seen
    return transport


def test_standard_live_run_end_to_end_with_fakes_and_keys_never_printed(uw, monkeypatch, capsys):
    write_queue(uw, [item("T1", ask=100000), item("T2", city="Warren")])
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", FAKE_GOOGLE)
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_ANTHROPIC)
    tr = fake_anthropic([vision(rehab_tier="light")])
    monkeypatch.setattr(uw, "TRANSPORT", tr)
    rc = uw.run(args(live=True), backend=fixture(uw))
    out = capsys.readouterr()
    assert rc == 0
    assert FAKE_GOOGLE not in out.out + out.err and FAKE_ANTHROPIC not in out.out + out.err
    q = read_queue(uw)
    t1, t2 = q["items"]
    assert t1["arv"] == 121000 and t1["arv_verified"] is True and t1["record_state"] == "underwritten"
    assert t2["record_state"] == "needs_comps" and t2["arv_verified"] is False and "arv" not in t2
    assert len(tr.seen) == 1                                                                   # one model call: the suburb needed none
    body = tr.seen[0]
    assert body["model"] == "claude-sonnet-5-5" and body["output_config"]["effort"] == "medium" and body["output_config"]["format"]["type"] == "json_schema"
    assert body["system"][0]["cache_control"]["ttl"] == "1h"
    assert sum(1 for b in body["messages"][0]["content"] if b["type"] == "image") == 2
    assert FAKE_GOOGLE not in json.dumps(q) and FAKE_ANTHROPIC not in json.dumps(q)
    ledger = json.loads(Path(__import__("os").environ["AI_LEDGER_PATH"]).read_text())
    assert ledger["events"] and ledger["events"][0]["group"] == "underwrite"


def test_invalid_model_json_leaves_the_queue_untouched_and_is_not_retried_today(uw, monkeypatch, capsys):
    write_queue(uw, [item("T1", ask=60000)])
    before = uw.na_for_tests.QUEUE_PATH.read_bytes()
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_ANTHROPIC)
    monkeypatch.setattr(uw, "TRANSPORT", fake_anthropic([vision(rehab_tier="rebuild")]))
    uw.run(args(live=True), backend=fixture(uw))
    out = capsys.readouterr().out
    assert uw.na_for_tests.QUEUE_PATH.read_bytes() == before
    assert "bad_model_json" in out
    assert json.loads(uw.ATTEMPTS_PATH.read_text())["T1"]["code"] == "bad_model_json"
    todo, skipped = uw.select_items(uw.read_queue_items(), date.today(), only=None, limit=None, force=False, overwrite_operator=False, attempts=json.loads(uw.ATTEMPTS_PATH.read_text()))
    assert todo == [] and skipped == {"tried_today": 1}


def test_a_model_refusal_or_api_failure_leaves_the_queue_untouched(uw, monkeypatch, capsys):
    write_queue(uw, [item("T1", ask=60000)])
    before = uw.na_for_tests.QUEUE_PATH.read_bytes()
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_ANTHROPIC)

    def refusing(url, headers, body, timeout):
        return 200, {}, json.dumps({"type": "message", "model": "claude-sonnet-5-5", "stop_reason": "refusal", "content": [], "usage": {"input_tokens": 100, "output_tokens": 1}}).encode()
    monkeypatch.setattr(uw, "TRANSPORT", refusing)
    uw.run(args(live=True), backend=fixture(uw))
    assert uw.na_for_tests.QUEUE_PATH.read_bytes() == before


def test_live_run_stops_when_the_ledger_has_no_room(uw, monkeypatch, capsys):
    write_queue(uw, [item("T1", ask=60000)])
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_ANTHROPIC)
    ac = uw.ac
    rid = ac.reserve(ac.SONNET, "x", "y", 4.49)
    ac.settle(rid, 4.49)
    called = []
    monkeypatch.setattr(uw, "TRANSPORT", lambda *a: called.append(1))
    rc = uw.run(args(live=True), backend=fixture(uw))
    assert rc == 2 and not called and "ledger room" in capsys.readouterr().out


# ---------------------------------------------------------------------------------------------------------------------------------
# batch bookkeeping
# ---------------------------------------------------------------------------------------------------------------------------------
class FakeBatchApi:
    def __init__(self, results):
        self.results, self.created = results, None
        self.requests = []

    def __call__(self, method, url, headers, body, timeout):
        self.requests.append((method, url))
        if method == "POST":
            self.created = json.loads(body)
            return 200, json.dumps({"id": "msgbatch_test", "processing_status": "in_progress"}).encode()
        if url.endswith("/results"):
            lines = []
            for i, req in enumerate(self.created["requests"]):
                msg = {"stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps(self.results[i])}], "usage": {"input_tokens": 2400, "output_tokens": 600}}
                lines.append(json.dumps({"custom_id": req["custom_id"], "result": {"type": "succeeded", "message": msg}}))
            return 200, "\n".join(lines).encode()
        return 200, json.dumps({"id": "msgbatch_test", "processing_status": "ended"}).encode()


def test_batch_submit_ingest_books_real_batch_cost_and_writes_the_queue(uw, monkeypatch, capsys):
    write_queue(uw, [item("T1", ask=60000)])
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_ANTHROPIC)
    api = FakeBatchApi([vision()])
    monkeypatch.setattr(uw, "BATCH_SENDER", api)
    rc = uw.run(args(batch=True, wait=0.0), backend=fixture(uw))
    assert rc == 0
    sub = api.created["requests"][0]["params"]
    assert sub["model"] == "claude-sonnet-5-5" and "fallbacks" not in sub and sub["output_config"]["effort"] == "medium"
    assert sub["system"][0]["cache_control"]["ttl"] == "1h"
    assert read_queue(uw)["items"][0]["arv"] == 121000
    assert not uw.BATCH_STATE_PATH.exists()
    ledger = json.loads(Path(__import__("os").environ["AI_LEDGER_PATH"]).read_text())
    total = round(sum(e["cost"] for e in ledger["events"]), 6)
    assert total == pytest.approx(uw.batch_cost({"input_tokens": 2400, "output_tokens": 600}), abs=1e-6) and 0 < total < 0.02
    assert ledger["open"] == {}


def test_batch_that_cannot_be_created_releases_its_reservation(uw, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_ANTHROPIC)
    prep = uw.prepare(item(), fixture(uw), TODAY)
    with pytest.raises(uw.UwError):
        uw.submit_batch([prep], sender=lambda *a: (400, b"{}"))
    ledger = json.loads(Path(__import__("os").environ["AI_LEDGER_PATH"]).read_text())
    assert round(sum(e["cost"] for e in ledger["events"]), 6) == 0
    assert not uw.BATCH_STATE_PATH.exists()


def test_batch_failure_rows_become_untouched_items(uw, monkeypatch):
    write_queue(uw, [item("T1", ask=60000)])
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_ANTHROPIC)
    prep = uw.prepare(item(ask=60000), fixture(uw), TODAY)
    state = uw.submit_batch([prep], sender=FakeBatchApi([vision()]))

    def sender(method, url, headers, body, timeout):
        row = {"custom_id": "uw-0000", "result": {"type": "errored", "error": {"type": "x"}}}
        return 200, json.dumps(row).encode()
    res = uw.collect_batch(state, {"results_url": "https://example.invalid/r"}, sender=sender)
    assert res == {"T1": (None, "batch_errored")}


# ---------------------------------------------------------------------------------------------------------------------------------
# estimate, plan, source hygiene
# ---------------------------------------------------------------------------------------------------------------------------------
def test_estimate_for_94_parcels_is_about_a_dollar_standard_and_half_that_in_batch(uw):
    e = uw.estimate(94)
    assert 0.9 <= e["standard"] <= 1.3 and 0.4 <= e["batch"] <= 0.75 and e["batch"] < e["standard"]
    assert uw.estimate(0) == {"standard": 0.0, "batch": 0.0, "per_parcel_standard": 0.0}


def test_plan_counts(uw, tmp_path):
    items = [item("A"), item("B", comps=[{}]), item("C", city="Lansing"), item("D", arv=5), item("E", state="NJ")]
    geo = uw.GeoCache(tmp_path / "g.json", today=lambda: TODAY)
    geo.put("100 Example St, Detroit, MI 48201", {"lat": 1.0, "lng": 2.0})
    todo, skipped = uw.select_items(items, TODAY, only=None, limit=None, force=False, overwrite_operator=False, attempts={})
    p = uw.plan(items, todo, skipped, geo)
    assert p["mi_items"] == 4 and p["already_have_comps"] == 1 and p["operator_arv"] == 1 and p["to_process"] == 3 and p["vision_calls_max"] == 2
    assert p["geocodes_needed"] == 0 and p["outside_detroit_flagged"] == 1


def test_the_script_has_one_queue_writer_and_no_release_or_send_path():
    src = (ROOT / "scripts" / "mi_auto_underwrite.py").read_text(encoding="utf-8")
    assert src.count("atomic_write_json(na.QUEUE_PATH") == 1 and src.count('file_lock("queue")') == 1
    for banned in ("smtplib", "send_item", "cmd_hold", "op_release", "release("):
        assert banned not in src
    assert "data/cache/" in (ROOT / ".gitignore").read_text().splitlines()


# ---------------------------------------------------------------------------------------------------------------------------------
# the live open-data backend against a fake feature server (request shapes; field names were checked live on 2026-11-28)
# ---------------------------------------------------------------------------------------------------------------------------------
class FakeFx:
    def __init__(self, by_layer):
        self.by_layer, self.calls = by_layer, []

    def _post(self, layer, params):
        self.calls.append((layer, dict(params)))
        rows = self.by_layer.get(layer, [])
        if callable(rows):
            rows = rows(params)
        return {"features": [{"attributes": {k: v for k, v in r.items() if not k.startswith("_")}, "centroid": {"x": r.get("_lng"), "y": r.get("_lat")}} for r in rows]}


def live(uw, tmp_path, by_layer):
    be, _ = backend_with(uw, FakeSender([geo_ok()]), tmp_path)
    be.fx = FakeFx(by_layer)
    return be


def test_subject_lookup_matches_the_street_number_and_widens_to_forty_metres(uw, tmp_path):
    other = {**SUBJ, "parcel_id": "P-2", "street_number": 102, "address": "102 EXAMPLE"}
    near = {**SUBJ, "street_number": 100}                                                 # the Assessor returns the number as an integer
    be = live(uw, tmp_path, {"parcels": lambda p: [] if "distance" not in p else [other, near]})
    got = be.subject(42.35, -83.10, item())
    assert got["parcel_id"] == "P-1" and got["_lat"] == 42.35
    assert [c[1].get("distance") for c in be.fx.calls] == [None, 40]
    assert be.fx.calls[0][1]["geometry"] == "-83.1,42.35" and be.fx.calls[0][1]["returnCentroid"] == "true" and be.fx.calls[0][1]["inSR"] == "4326"
    only_other = live(uw, tmp_path / "b", {"parcels": [other]})
    assert only_other.subject(42.35, -83.10, item()) is None                              # the point landed on the neighbour: refused, never guessed


def test_comp_query_asks_for_class_401_priced_recent_sales_within_the_radius(uw, tmp_path):
    be = live(uw, tmp_path, {"parcels": [comp("C1", 100000)]})
    rows = be.comps({"lat": 42.35, "lng": -83.1}, date(2025, 6, 1))
    p = be.fx.calls[0][1]
    assert len(rows) == 1 and rows[0]["_lat"] == pytest.approx(42.352)
    assert "property_class='401'" in p["where"] and "DATE '2025-06-01'" in p["where"] and "amt_sale_price>=1" in p["where"]
    assert p["distance"] == 1300 and p["units"] == "esriSRUnit_Meter" and p["returnCentroid"] == "true"


def test_blight_and_demolition_lookups(uw, tmp_path):
    be = live(uw, tmp_path, {"tickets": [{"amt_balance_due": 100.5}, {"amt_balance_due": 50}], "pipeline": [{"is_emergency_demolition": "No", "demolition_contract_group": "Residential 5"},
                                                                                                         {"is_emergency_demolition": "Yes", "demolition_contract_group": "Emergency 9.1.2026"}]})
    assert be.blight("P-1") == {"unpaid_tickets": 2, "unpaid_balance": 150.5}
    assert be.demolition("P-1") == "emergency"
    assert live(uw, tmp_path / "c", {"pipeline": [{"is_emergency_demolition": "No", "demolition_contract_group": "Residential 5"}]}).demolition("P-1") == "pipeline_open"
    assert live(uw, tmp_path / "d", {"completed": [{"parcel_id": "P-1"}]}).demolition("P-1") == "completed"
    assert live(uw, tmp_path / "e", {"contracted": [{"parcel_id": "P-1"}]}).demolition("P-1") == "contracted"
    assert live(uw, tmp_path / "f", {}).demolition("P-1") is None


def test_a_boundary_lowball_ratio(uw):
    assert uw.ladder(205000, 25000, 230000)["lowball_guard"] is True       # opening 103,000 is 44.8% of the ask
    assert uw.ladder(205000, 25000, 200000)["lowball_guard"] is False      # 51.5%
