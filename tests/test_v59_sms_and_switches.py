"""v5.9 items 6 and 7: no carrier STOP notice on any outbound text (inbound stops still honored silently), and the
METRO_BLAST_ENABLED / AUTO_LOI_ENABLED kill switches default to off."""
import pytest

from engine import kill_switches, sms_gateway, sms_transport


def test_no_outbound_text_gets_the_stop_notice_even_with_the_old_env_flag(monkeypatch):
    monkeypatch.setenv("SMS_APPEND_OPT_OUT", "1")
    assert sms_gateway.APPEND_OPT_OUT is False and sms_transport.append_opt_out() is False


@pytest.mark.parametrize("body", ["Is it still available? Reply STOP to opt out.", "Is it still available? Text STOP to end.",
                                  "Is it still available?"])
def test_a_queued_body_loses_the_old_notice(body):
    assert sms_gateway.strip_opt_out(body) == "Is it still available?"


@pytest.mark.parametrize("text", ["STOP", "Unsubscribe", "cancel", "QUIT", "Don't text me", "please do not text me again",
                                  "stop texting me"])
def test_inbound_stop_words_are_still_stops(text):
    assert sms_gateway.classify_inbound_text(text) == "stop"


def test_the_email_soft_opt_out_line_is_unchanged():
    from engine import human_copy
    assert human_copy.OPT_OUT_LINE == "If you'd rather I not email you again, just let me know."


@pytest.mark.parametrize("name", ["METRO_BLAST_ENABLED", "AUTO_LOI_ENABLED"])
def test_the_kill_switches_default_off_under_the_v59_pin(monkeypatch, name):
    """v5.9's default (off) is what older fixtures run under (conftest pins it); v6.0's live defaults are in test_v60_switches.py."""
    monkeypatch.delenv(name, raising=False)
    assert kill_switches.enabled(name) is False and kill_switches.allow(name, "test") is False
    monkeypatch.setenv(name, "1")
    assert kill_switches.enabled(name) is True
